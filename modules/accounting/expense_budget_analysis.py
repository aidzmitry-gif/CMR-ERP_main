"""Compare approved expense budgets with ledger entries and scheduled outflows."""

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select

from modules.accounting import (
    budget_cashflow,
    expenses,
    service,
    supplier_expense_calendar,
)
from modules.accounting.models import Period
from modules.finance.schemas import money_str


def approval_identity(approval):
    if approval is None:
        return None
    body = {key: value for key, value in approval.items() if key != "approval_digest"}
    if expenses.digest(body) != approval["approval_digest"]:
        raise service.AccountingError("Нарушена целостность утверждённого бюджета.")
    return {key: approval[key] for key in ("budget_id", "budget_revision", "approval_digest")}


def _plan_cells(approval, month):
    if approval is None:
        return {}
    return {line["article_id"]: line for line in approval["budget"]["lines"] if line["months"][month - 1] is not None}


async def month_closed_as_of(session, org_id, month_end: date, as_of: date) -> bool:
    if as_of < month_end:
        return False
    return bool(await session.scalar(select(Period.closed).where(
        Period.organization_id == org_id, Period.month == month_end.strftime("%Y-%m"),
    )))


async def _planned_expenses(session, org_id, first, last, cashflow):
    if not cashflow["supplier_schedule_available"]:
        return [], False
    candidates = [
        item for item in [*cashflow["approved_supplier_sources"], *cashflow["other_supplier_items"]]
        if first <= date.fromisoformat(item["cash_on"]) <= last
    ]
    origin_ids = {item["expense_entry_id"] for item in candidates
                  if item["status"] == "approved" and item["currency"] == item["cash_currency"] == "BYN"}
    catalog = await expenses.catalog(session, org_id)
    classified = await expenses.classify_supplier_expense_articles(session, org_id, origin_ids, catalog)
    recognized = []
    for item in candidates:
        match = classified.get(item["expense_entry_id"])
        if match and item["status"] == "approved" and item["currency"] == item["cash_currency"] == "BYN":
            article, evidence = match
            recognized.append({
                "article_id": article["id"], "article_title": article["title"],
                "plan_id": item["plan_id"], "revision": item["revision"],
                "cash_on": item["cash_on"], "contract_due_on": item["contract_due_on"],
                "amount": item["cash_amount"], "expense_source": item["expense_source"],
                "article_basis": evidence,
            })
    return recognized, len(recognized) == len(candidates)


def _sources(items):
    result = defaultdict(list)
    for row in items:
        result[row["article_id"]].append(row)
    return result


def _forecast_amount(fact, future_posted, plans, *, basis, closed):
    if closed:
        return fact
    if basis != "cash" or not (fact is not None or future_posted or plans):
        return None
    return (fact or Decimal(0)) + sum(
        (Decimal(source["amount"]) for source in [*future_posted, *plans]), Decimal(0),
    )


def _plan_fact(plan, fact, *, signed=False):
    variance = fact - plan if fact is not None and plan is not None else None
    return {
        "plan": money_str(plan) if plan is not None else None,
        "actual": money_str(fact) if fact is not None else None,
        "variance": money_str(variance) if variance is not None else None,
        "variance_percent": money_str(variance * 100 / (abs(plan) if signed else plan))
        if variance is not None and plan else None,
    }


def _income_plan(snapshot, lines, month):
    sources = {row["kind"]: row for row in snapshot["rows"]}
    plans = {line["article_snapshot"]["code"].removeprefix("budget_"): line for line in lines}
    for kind in sorted(sources.keys() | plans.keys()):
        line = plans.get(kind)
        row = sources.get(kind, {
            "kind": kind, "actual": "0.00" if snapshot["actual_as_of"] else None,
            "registered_future": "0.00", "actual_sources": [], "registered_future_sources": [],
        })
        plan = Decimal(line["months"][month - 1]) if line else None
        actual = Decimal(row["actual"]) if row["actual"] is not None else None
        forecast = None
        if snapshot["forecast_basis"] == "closed_month_fact":
            forecast = actual
        elif snapshot["forecast_basis"] == "registered_only" and (
            actual is not None or row["registered_future_sources"]
        ):
            forecast = (actual or Decimal(0)) + Decimal(row["registered_future"])
        yield {
            **row, **_plan_fact(plan, actual),
            "forecast": money_str(forecast) if forecast is not None else None,
            "article_id": line["article_id"] if line else None,
            "article_title": line["article_snapshot"]["title"] if line else expenses.INCOME_ARTICLES["budget_" + kind],
        }


async def month_analysis(
    session, org_id, year, month, basis, revision=None, *, include_income=False, include_customer_expectations=False,
):
    approval = await expenses.approved_budget(session, org_id, year, "BYN", basis, revision=revision)
    if revision is not None and approval is None:
        return None
    today = supplier_expense_calendar.today()
    if basis == "bdds":
        return await _cashflow_budget(
            session, org_id, year, (month,), approval, today,
            include_customer_expectations=include_customer_expectations,
        )
    cashflow = None
    if basis == "cash":
        first, last = expenses._month_bounds(year, month)
        cashflow = await budget_cashflow.snapshot(
            session, org_id, first, last, today, include_customer_expectations=include_customer_expectations,
        )
    result = await _month_analysis(
        session, org_id, year, month, basis, approval, approval_identity(approval),
        today, include_income=include_income, cashflow=cashflow,
    )
    if cashflow is not None:
        result["cashflow"] = cashflow
    if basis == "bdr":
        _set_scenario_baseline(result, org_id, today, [result])
    return result


async def _month_analysis(session, org_id, year, month, basis, approval, identity, today, *,
                          include_income=False, cashflow=None):
    budget = _plan_cells(approval, month)
    income_plan = []
    if basis == "bdr":
        income_plan = [line for line in budget.values() if line["article_snapshot"]["group"].get("budget_income")]
        budget = {key: line for key, line in budget.items() if not line["article_snapshot"]["group"].get("budget_income")}
    first, last = expenses._month_bounds(year, month)
    as_of = min(today, last) if first <= today else None
    closed = await month_closed_as_of(session, org_id, last, today)
    actual = await expenses.actuals(
        session, org_id, year, month, "accrual" if basis == "bdr" else basis, through=as_of, include_sources=True,
    ) if as_of is not None else None
    actual_rows = {row["article_id"]: row for row in actual["rows"]} if actual else {}
    actual_evidence = _sources(actual["sources"] if actual else [])
    known_future = []
    posted_rows = []
    recognized_plans = []
    forecast_basis = "closed_month_fact" if closed else "unavailable"
    forecast_unmatched = None
    future_start = max(first, today + timedelta(days=1))
    if not closed and basis == "cash" and future_start <= last:
        posted = await expenses.actuals(
            session, org_id, year, month, "cash", from_on=future_start, include_sources=True,
        )
        known_future = posted["sources"]
        posted_rows = posted["rows"]
        recognized_plans, all_matched = await _planned_expenses(session, org_id, future_start, last, cashflow)
        forecast_basis = "booked_outflows_and_approved_supplier_plans"
        forecast_unmatched = posted["unmatched_lines"] > 0 or not all_matched or bool(
            actual and actual["unmatched_lines"],
        )
    by_posted = _sources(known_future)
    by_plan = _sources(recognized_plans)
    titles = {row["article_id"]: row["article_title"] for row in [*posted_rows, *recognized_plans]}
    rows = []
    for key in sorted(set(budget) | set(actual_rows) | set(by_posted) | set(by_plan)):
        plan = Decimal(budget[key]["months"][month - 1]) if key in budget else None
        fact = Decimal(actual_rows[key]["amount"]) if key in actual_rows else None
        if fact is None and as_of is not None and (closed or actual["coverage"] == "complete") and not actual["unmatched_lines"]:
            fact = Decimal(0)
        forecast = _forecast_amount(
            fact, by_posted[key], by_plan[key],
            basis=basis if forecast_basis != "unavailable" else None, closed=closed,
        )
        title = budget[key]["article_snapshot"]["title"] if key in budget else (
            actual_rows.get(key, {}).get("article_title") or titles.get(key)
        )
        rows.append({
            "article_id": key, "article_title": title,
            **_plan_fact(plan, fact),
            "forecast": money_str(forecast) if forecast is not None else None,
            "actual_sources": actual_evidence[key],
            "registered_future_sources": by_posted[key], "approved_payment_plans": by_plan[key],
        })

    totals = {}
    for field in ("plan", "actual", "forecast"):
        values = [Decimal(row[field]) for row in rows if row[field] is not None]
        totals[field] = money_str(sum(values)) if values else None
    result = {
        "year": year, "month": month, "basis": basis, "currency": "BYN",
        "actual_as_of": as_of.isoformat() if as_of else None,
        "actual_coverage": "complete" if closed and actual and not actual["unmatched_lines"] else (
            actual["coverage"] if actual else "period_not_started"
        ),
        "actual_unmatched_lines": actual["unmatched_lines"] if actual else None,
        "closed": closed, "forecast_basis": forecast_basis, "forecast_requires_review": forecast_unmatched,
        "approval": identity,
        "rows": rows, "totals": totals,
    }
    if include_income or basis == "bdr":
        from modules.accounting import budget_income

        income = await budget_income.snapshot(session, org_id, first, last, as_of, closed)
        result["income"] = income
        if basis == "bdr":
            income["rows"] = list(_income_plan(income, income_plan, month))
            planned_income = sum((Decimal(line["months"][month - 1]) for line in income_plan), Decimal(0)) if income_plan else None
            earned = Decimal(income["actual"]) if income["actual"] is not None else None
            income.update(_plan_fact(planned_income, earned))
            planned_profit = planned_income - Decimal(totals["plan"]) if planned_income is not None and totals["plan"] is not None else None
            actual_profit = Decimal(income["actual_profit"]) if income["actual_profit"] is not None else None
            result["financial_result"] = {
                **_plan_fact(planned_profit, actual_profit, signed=True),
                "forecast": income["actual_profit"] if closed else None,
                "actual_basis": "posted_profit_and_loss",
            }
            if income["has_registered_future"] and not closed:
                _apply_registered_accruals(result, [income])
    return result


def _sum_known(items, field):
    amounts = [Decimal(item[field]) for item in items if item[field] is not None]
    return sum(amounts, Decimal(0)) if amounts else None


def _set_scenario_baseline(result, org_id, today, months):
    if result["closed"]:
        return
    result["scenario_baseline"] = {
        "as_of": today.isoformat(),
        "digest": expenses.digest({
            "organization_id": org_id, "as_of": today.isoformat(), "approval": result["approval"],
            "months": [(row["year"], row["month"], row["closed"], row["income"]["accrual_digest"]) for row in months],
        }),
    }


def _apply_registered_accruals(result, incomes):
    """Aggregate booked accruals independently of budget article attribution."""
    future_income = _sum_known(incomes, "registered_future")
    future_expense = _sum_known(incomes, "expense_registered_future")
    projected_income = (_sum_known(incomes, "actual") or Decimal(0)) + future_income
    projected_expense = (_sum_known(incomes, "expense_actual") or Decimal(0)) + future_expense
    result["registered_accruals"] = {
        "basis": "posted_profit_and_loss",
        "income": money_str(projected_income),
        "expenses": money_str(projected_expense),
        "financial_result": money_str(projected_income - projected_expense),
        "future_income": money_str(future_income),
        "future_expenses": money_str(future_expense),
        "future_expense_sources": [source for item in incomes for source in item["expense_registered_future_sources"]],
    }
    result["financial_result"]["forecast"] = result["registered_accruals"]["financial_result"]
    result["financial_result"]["forecast_basis"] = "registered_only"


def _rollup_rows(months, *, income=False):
    by_key = defaultdict(list)
    for month, result in months.items():
        for row in result["income"]["rows"] if income else result["rows"]:
            by_key[row["kind"] if income else row["article_id"]].append((month, row))
    rows = []
    for key, grouped in sorted(by_key.items()):
        parts = [row for _, row in grouped]
        label = next((row for row in parts if row["plan"] is not None), parts[-1])
        forecast = _sum_known(parts, "forecast")
        rows.append({
            "article_id": label["article_id"], "article_title": label["article_title"],
            **({"kind": key} if income else {}),
            **_plan_fact(_sum_known(parts, "plan"), _sum_known(parts, "actual")),
            "forecast": money_str(forecast) if forecast is not None else None,
            "months": [month for month, _ in grouped],
        })
    return rows


def _rollup(items, *, signed=False):
    forecast = _sum_known(items, "forecast")
    return {
        **_plan_fact(_sum_known(items, "plan"), _sum_known(items, "actual"), signed=signed),
        "forecast": money_str(forecast) if forecast is not None else None,
    }


def _planned_flow(rows):
    def planned(direction):
        cells = [Decimal(row["plan"]) for row in rows
                 if row["direction"] == direction and row["plan"] is not None]
        return sum(cells, Decimal(0)) if cells else None

    inflow, outflow = planned("inflow"), planned("outflow")
    return {
        "inflow": money_str(inflow) if inflow is not None else None,
        "outflow": money_str(outflow) if outflow is not None else None,
        "net": money_str(inflow + outflow) if inflow is not None and outflow is not None else None,
    }


def _cashflow_rows(cashflow, lines, months):
    plan_by_code = {line["article_snapshot"]["code"]: line for line in lines}
    movements = defaultdict(list)
    for kind, key in (("actual", "actual_sources"), ("future", "registered_future_sources")):
        for row in cashflow[key]:
            direction = "inflow" if row["direction"] == "debit" else "outflow"
            value = Decimal(row["amount"])
            code = f"budget_cash_{row['activity']}_{direction}"
            movements[code, int(row["posting_date"][5:7]), kind].append(value if direction == "inflow" else -value)
    started = int(cashflow["actual_as_of"][5:7]) if cashflow["actual_as_of"] else 0
    rows = []
    for code, title in expenses.CASHFLOW_ARTICLES.items():
        line = plan_by_code.get(code)
        direction = code.rsplit("_", 1)[1]
        parts = {}
        for month in months:
            cell = line["months"][month - 1] if line else None
            plan = Decimal(cell) if cell is not None else None
            actual = sum(movements[code, month, "actual"], Decimal(0)) if month <= started else None
            registered = movements[code, month, "future"]
            forecast = (actual or Decimal(0)) + sum(registered, Decimal(0)) if actual is not None or registered else None
            parts[f"{month:02}"] = {
                **_plan_fact(plan, actual, signed=True),
                "forecast": money_str(forecast) if forecast is not None else None,
            }
        rows.append({
            "article_id": line["article_id"] if line else None, "code": code, "direction": direction,
            "article_title": line["article_snapshot"]["title"] if line else title,
            **_rollup(list(parts.values()), signed=True),
            "months": parts,
        })
    return rows


async def _cashflow_budget(session, org_id, year, months, approval, today, *,
                           include_customer_expectations=False, closing=False):
    identity = approval_identity(approval)
    first, _ = expenses._month_bounds(year, months[0])
    _, last = expenses._month_bounds(year, months[-1])
    cashflow = await budget_cashflow.snapshot(
        session, org_id, first, last, today, include_customer_expectations=include_customer_expectations,
        closing=closing,
    )
    rows = _cashflow_rows(cashflow, approval["budget"]["lines"] if approval else [], months)
    plan = _planned_flow(rows)
    actual = cashflow["actual"]
    forecast = cashflow["forecast"]
    totals = _plan_fact(Decimal(plan["net"]) if plan["net"] is not None else None,
                        Decimal(actual["net"]) if actual else None, signed=True)
    totals["forecast"] = forecast["net"] if forecast else None
    period_names = [f"{year}-{month:02}" for month in months]
    closed = set((await session.scalars(select(Period.month).where(
        Period.organization_id == org_id, Period.month.in_(period_names), Period.closed.is_(True),
    ))).all()) == set(period_names)
    return {
        "basis": "bdds", "currency": "BYN", "year": year, "approval": identity, "closed": closed,
        **({"month": months[0]} if len(months) == 1 else {}),
        "rows": rows, "totals": totals, "months": period_names,
        "cashflow": {**cashflow, "plan": plan, "row_forecast_basis": "posted_movements",
                     "unallocated_forecast_outflow": cashflow["approved_supplier_outflow"]},
    }


async def quarter_analysis(session, org_id, quarter, months, basis, revision=None, *, as_of=None,
                           include_customer_expectations=False, closing=False):
    """Use one approved version and one date for all three month sections."""
    year = int(quarter[:4])
    approval = await expenses.approved_budget(session, org_id, year, "BYN", basis, revision=revision)
    if revision is not None and approval is None:
        return None
    today = as_of if as_of is not None else supplier_expense_calendar.today()
    if basis == "bdds":
        result = await _cashflow_budget(
            session, org_id, year, tuple(int(month[5:]) for month in months), approval, today,
            include_customer_expectations=include_customer_expectations, closing=closing,
        )
        return {**result, "quarter": quarter}
    identity = approval_identity(approval)
    cashflow = None
    if basis == "cash":
        first, _ = expenses._month_bounds(year, int(months[0][5:]))
        _, last = expenses._month_bounds(year, int(months[-1][5:]))
        cashflow = await budget_cashflow.snapshot(
            session, org_id, first, last, today, include_customer_expectations=include_customer_expectations,
        )
    results = {
        month: await _month_analysis(session, org_id, year, int(month[5:]), basis, approval, identity, today, cashflow=cashflow)
        for month in months
    }
    started = [item for item in results.values() if item["actual_as_of"] is not None]
    closed = all(item["closed"] for item in results.values())
    coverage = "period_not_started" if not started else "complete" if (
        len(started) == len(results) and all(item["actual_coverage"] == "complete" for item in started)
    ) else "partial"
    result = {
        "quarter": quarter, "basis": basis, "currency": "BYN", "approval": identity, "closed": closed,
        "actual_as_of": started[-1]["actual_as_of"] if started else None, "actual_coverage": coverage,
        "forecast_requires_review": any(item["forecast_requires_review"] for item in results.values()),
        "forecast_basis": "closed_quarter_fact" if closed else (
            "booked_outflows_and_approved_supplier_plans" if any(
                item["forecast_basis"] == "booked_outflows_and_approved_supplier_plans" for item in results.values()
            ) else "unavailable"
        ),
        "rows": _rollup_rows(results), "totals": _rollup([item["totals"] for item in results.values()]),
        "months": results,
    }
    if cashflow is not None:
        result["cashflow"] = cashflow
    elif basis == "bdr":
        if not closed:
            result["totals"]["forecast"] = None
            for row in result["rows"]:
                row["forecast"] = None
        incomes = [item["income"] for item in results.values()]
        future = _sum_known(incomes, "registered_future")
        registered = any(item["forecast_basis"] == "registered_only" for item in incomes)
        income = _rollup(incomes)
        if registered:
            income["forecast"] = money_str((_sum_known(incomes, "actual") or Decimal(0)) + future)
        elif not closed:
            income["forecast"] = None
        income_rows = _rollup_rows(results, income=True)
        for row in income_rows:
            parts = [item for month in row["months"] for item in results[month]["income"]["rows"]
                     if item["kind"] == row["kind"]]
            if registered and (row["actual"] is not None or any(part["registered_future_sources"] for part in parts)):
                row["forecast"] = money_str((_sum_known(parts, "actual") or Decimal(0))
                                            + _sum_known(parts, "registered_future"))
            elif not closed:
                row["forecast"] = None
        result["income"] = {
            **income, "registered_future": money_str(future),
            "forecast_basis": "closed_quarter_fact" if closed else "registered_only" if registered else "unavailable",
            "rows": income_rows,
        }
        profits = [item["financial_result"] for item in results.values()]
        # Net plan is a comparison of the two quarter totals, not of the months
        # where both happened to contain a cell.
        planned_income = _sum_known(incomes, "plan")
        planned_expenses = _sum_known([item["totals"] for item in results.values()], "plan")
        plan = planned_income - planned_expenses if planned_income is not None and planned_expenses is not None else None
        fact = _sum_known(profits, "actual")
        result["financial_result"] = {
            **_plan_fact(plan, fact, signed=True),
            "forecast": money_str(fact) if closed else None,
            "actual_basis": "posted_profit_and_loss",
        }
        if not closed and any(item["has_registered_future"] for item in incomes):
            _apply_registered_accruals(result, incomes)
        _set_scenario_baseline(result, org_id, today, results.values())
    return result
