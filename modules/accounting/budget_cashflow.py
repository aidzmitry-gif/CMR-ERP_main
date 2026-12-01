"""Cash budget actuals and projections using the organization's payment calendar."""

from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal

from modules.accounting import (
    expenses,
    supplier_expense_calendar,
    supplier_expense_claims,
    supplier_expense_payment_plans,
    supplier_plan_bank,
)
from modules.finance import supplier_cashflow
from modules.finance.schemas import money_str


def _flow(inflow, outflow):
    return {"inflow": money_str(inflow), "outflow": money_str(-outflow) if outflow else "0.00",
            "net": money_str(inflow - outflow)}


def _signed_totals(rows):
    return tuple(
        sum((Decimal(row["amount"]) for row in rows if row["direction"] == side), Decimal(0))
        for side in ("debit", "credit")
    )


def _scope(rows, first_day):
    external, other = [], []
    for row in rows:
        # The ledger report treats opening entries on day one as opening balance.
        if row["opening_adjustment"] and row["posting_date"] == first_day:
            continue
        if (row["currency"] == "BYN" and not row["opening_adjustment"]
            and row["activity"] in supplier_cashflow.EXTERNAL and row["amount"] is not None):
            external.append(row)
        else:
            other.append(row)
    return external, other


async def snapshot(session, org_id, first, last, today, *, include_customer_expectations=False, closing=False):
    """The information cutoff is today, even for an earlier posting period."""
    cutoff = None if closing else supplier_expense_calendar.day_cutoff(today)
    _, _, _, actual, future = await supplier_cashflow.ledger_cash(
        session, org_id, today, first, last, cutoff, include_opening_balance=False, include_opening_adjustments=True,
    )
    first_day = first.isoformat()
    actual_rows, actual_excluded = _scope(actual, first_day)
    future_rows, future_excluded = _scope(future, first_day)
    await supplier_plan_bank.link_cash_movements(
        session, org_id, [*actual_rows, *future_rows], first=first, last=last, known_before=cutoff,
    )
    await supplier_cashflow.link_direct_bank_payments(
        session, org_id, actual_rows, as_of=min(today, last), known_before=cutoff,
    )
    await supplier_cashflow.link_direct_bank_payments(
        session, org_id, future_rows, as_of=last, known_before=cutoff,
    )
    await supplier_expense_claims.link_cash_movements(
        session, org_id, actual_rows, first=first, last=min(today, last), known_before=cutoff,
    )
    await supplier_expense_claims.link_cash_movements(
        session, org_id, future_rows, first=max(first, today + timedelta(days=1)), last=last, known_before=cutoff,
    )
    actual_in, actual_out = _signed_totals(actual_rows)
    future_in, future_out = _signed_totals(future_rows)

    plans = []
    planning_available = True
    buyers = None
    if last > today:
        planning_available = await supplier_expense_calendar.schema_ready(
            session,
        ) and await supplier_expense_payment_plans.schema_ready(session)
        if planning_available:
            calendar = await supplier_expense_payment_plans.plan_snapshot(
                session, org_id, today, known_before=cutoff, include_customer_groups=include_customer_expectations,
            )
            start = max(first, today + timedelta(days=1))
            candidates = await supplier_cashflow.payment_items(session, org_id, calendar["payment_plans"], cutoff)
            plans = [
                row for row in candidates if row["status"] in {"approved", "requires_reconciliation"}
                and start <= date.fromisoformat(row["cash_on"]) <= last
            ]
            if include_customer_expectations:
                buyers, _ = await supplier_cashflow.confirmed_customer_projection(
                    session, org_id, today, start, last, cutoff, calendar["customer_groups"],
                )
    approved = [row for row in plans
                if row["status"] == "approved" and row["cash_currency"] == "BYN" and row["cash_amount"] is not None]
    approved_ids = {row["plan_id"] for row in approved}
    scheduled = sum((Decimal(row["cash_amount"]) for row in approved), Decimal(0))
    inflow = actual_in + future_in
    outflow = actual_out + future_out + scheduled
    result = {
        "currency": "BYN", "actual_as_of": min(today, last).isoformat() if first <= today else None,
        "actual": _flow(actual_in, actual_out) if first <= today else None,
        "registered_future": _flow(future_in, future_out),
        "approved_supplier_outflow": _flow(Decimal(0), scheduled)["outflow"],
        "forecast": _flow(inflow, outflow) if first <= today or future_rows or approved else None,
        "projection_basis": "posted_ledger_and_approved_supplier_plans" if last > today and planning_available else "posted_ledger",
        "supplier_schedule_available": planning_available,
        "actual_sources": actual_rows, "registered_future_sources": future_rows,
        "approved_supplier_sources": approved,
        "other_movements": [*actual_excluded, *future_excluded],
        "other_supplier_items": [row for row in plans if row["plan_id"] not in approved_ids],
        "requires_reconciliation": (
            any(row["currency"] == "BYN" and row["activity"] == "unclassified" and not row["opening_adjustment"]
                for row in actual_excluded + future_excluded)
            or any(row.get("supplier_reconciliation_required") for row in actual_rows + future_rows)
            or any(row["status"] == "requires_reconciliation" or row["cash_currency"] is None for row in plans)
        ),
    }
    if include_customer_expectations and last > today:
        buyers = buyers or {"coverage": "unavailable", "items": []}
        expected = [row for row in buyers["items"] if row["status"] == "expected"]
        amount = sum((Decimal(row["expected_amount"]) for row in expected), Decimal(0))
        alternative = None
        if buyers["coverage"] != "unavailable":
            alternative = _flow(inflow + amount, outflow) if expected else result["forecast"]
        result["customer_expectations"] = {
            **buyers,
            "inflow": money_str(amount) if buyers["coverage"] != "unavailable" else None,
            "forecast": alternative,
        }
    return result


def matches_report(snapshot, report):
    """Check BYN cash totals and both source groups against the ledger."""
    movements = [row for row in report["cash_movements"] if row["currency"] == "BYN"]
    external = [
        row for row in movements if row["cash_activity"] in supplier_cashflow.EXTERNAL
    ]
    expected_external = Counter(
        (row["entry_id"], row["line_id"], row["account"], row["currency"], row["side"],
         row["amount"], row["date"], row["cash_activity"])
        for row in external
    )
    expected_other = Counter(
        (row["entry_id"], row["line_id"], row["account"], row["side"],
         row["amount"], row["date"], row["cash_activity"] or "unclassified")
        for row in movements if row["cash_activity"] not in supplier_cashflow.EXTERNAL
    )
    expected_other.update(
        (row["entry_id"], row["line_id"], row["account"], row["side"], row["amount"], row["date"], "opening_adjustment")
        for row in report["cash_opening_adjustment_movements"] if row["currency"] == "BYN"
    )
    actual_external = Counter(
        (row["entry_id"], row["line_id"], row["account"], row["currency"], row["direction"],
         row["amount"], row["posting_date"], row["activity"])
        for row in snapshot["actual_sources"]
    )
    actual_other = Counter(
        (row["entry_id"], row["line_id"], row["account"], row["direction"], row["amount"], row["posting_date"],
         "opening_adjustment" if row["opening_adjustment"] else row["activity"])
        for row in snapshot["other_movements"] if row["currency"] == "BYN"
    )
    inflow = sum((Decimal(row["amount"]) for row in external if row["side"] == "debit"), Decimal(0))
    outflow = sum((Decimal(row["amount"]) for row in external if row["side"] == "credit"), Decimal(0))
    return (actual_external == expected_external and actual_other == expected_other
            and snapshot.get("actual") == _flow(inflow, outflow))


def first_mismatched_month(rows, months, report):
    """Reconcile each closed month's cash articles against the ledger dates."""
    by_code = {row["code"]: row["months"] for row in rows}
    if len(by_code) != len(rows) or by_code.keys() != expenses.CASHFLOW_ARTICLES.keys():
        return months[0]

    expected = defaultdict(Decimal)
    for movement in report["cash_movements"]:
        activity = movement["cash_activity"]
        if movement["currency"] != "BYN" or activity not in supplier_cashflow.EXTERNAL:
            continue
        inflow = movement["side"] == "debit"
        direction = "inflow" if inflow else "outflow"
        amount = Decimal(movement["amount"])
        expected[movement["date"][:7], f"budget_cash_{activity}_{direction}"] += amount if inflow else -amount

    for month in months:
        if any(cells.get(month[5:], {}).get("actual") != money_str(expected[month, code])
               for code, cells in by_code.items()):
            return month
    return None
