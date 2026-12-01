"""Read-only BDR scenario on top of one verified ledger snapshot."""

from collections import defaultdict
from datetime import date
from decimal import Decimal

from modules.accounting import expense_budget_analysis, expenses
from modules.accounting.expense_schemas import ShipmentAssumption
from modules.accounting.quarter_closing import quarter_months
from modules.finance.schemas import money_str


class ScenarioOutOfPeriod(ValueError):
    pass


def _totals(income, expense):
    return {
        "income": money_str(income),
        "expenses": money_str(expense),
        "financial_result": money_str(income - expense),
    }


def _deduce_baseline(income, actual, registered):
    return Decimal(income[actual] or "0") + Decimal(income[registered])


def _summarize(monthly):
    return {
        key: _totals(
            sum((Decimal(row[key]["income"]) for row in monthly.values()), Decimal(0)),
            sum((Decimal(row[key]["expenses"]) for row in monthly.values()), Decimal(0)),
        )
        for key in ("registered", "assumptions", "projected")
    }


async def preview(session, org_id, command):
    year = int(command.period[:4])
    if "-Q" in command.period:
        result = await expense_budget_analysis.quarter_analysis(
            session, org_id, command.period, quarter_months(command.period), "bdr", revision=command.revision,
        )
        if result is None:
            return None
        months = result["months"]
    else:
        month = int(command.period[5:])
        result = await expense_budget_analysis.month_analysis(session, org_id, year, month, "bdr", revision=command.revision)
        if result is None:
            return None
        months = {command.period: result}
    if result["closed"]:
        raise ScenarioOutOfPeriod("Сценарий недоступен для закрытого периода.")
    baseline = result["scenario_baseline"]
    if baseline["digest"] != command.baseline_digest:
        raise expenses.Conflict("Основание прогноза изменилось. Обновите БДР и пересмотрите допущения.")
    as_of = date.fromisoformat(baseline["as_of"])
    inputs = defaultdict(list)
    for row in sorted(command.assumptions, key=lambda item: (item.accrual_date, item.id)):
        period = row.accrual_date.isoformat()[:7]
        if period not in months or row.accrual_date <= as_of or months[period]["closed"]:
            raise ScenarioOutOfPeriod("Дата начисления должна быть после даты среза в открытом месяце выбранного периода.")
        inputs[period].append(row)

    monthly = {}
    for period, item in months.items():
        income = item["income"]
        estimated_income = estimated_expense = Decimal(0)
        details = []
        for row in inputs[period]:
            if isinstance(row, ShipmentAssumption):
                estimated_income += Decimal(row.revenue)
                estimated_expense += Decimal(row.cost)
            else:
                estimated_expense += Decimal(row.amount)
            details.append(row.model_dump(mode="json"))
        booked_income = _deduce_baseline(income, "actual", "registered_future")
        booked_expense = _deduce_baseline(income, "expense_actual", "expense_registered_future")
        monthly[period] = {
            "actual_as_of": item["actual_as_of"],
            "actual_financial_result": item["financial_result"]["actual"],
            "registered": _totals(booked_income, booked_expense),
            "assumptions": _totals(estimated_income, estimated_expense),
            "projected": _totals(booked_income + estimated_income, booked_expense + estimated_expense),
            "assumption_sources": details,
        }
    return {
        "period": command.period, "currency": "BYN", "scenario_baseline": baseline, "approval": result["approval"],
        "basis": "registered_plus_explicit_assumptions", "totals": _summarize(monthly), "months": monthly,
    }
