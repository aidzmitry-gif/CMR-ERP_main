"""Verify expanded bank, settlement and other balance analytics from 1C."""

import json
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import select

from modules.accounting.models import Line
from modules.accounting.onec_ledger_source import EMPTY_REF

ZERO = (0, 0, 0)
MEASURES = ("openingNet", "turnoverDr", "turnoverCr", "closingNet")
EMPTY = (None, "", EMPTY_REF)


def _key(parts, chart):
    account, currency, department, activity, dims = parts
    settings = {row["ExtDimensionType_Key"]: row["TurnoversOnly"] for row in chart[account]["ExtDimensionTypes"]}
    balance_dims = []
    for kind, label, value in dims:
        if kind in EMPTY or settings[kind]:
            continue
        balance_dims.append((kind, "", None) if value in EMPTY else (kind, label, value))
    return account, currency or EMPTY_REF, department or EMPTY_REF, activity or EMPTY_REF, tuple(balance_dims)


def _line_key(row, chart):
    metadata = row.dimensions
    numbered = sorted((int(name.removeprefix("onec_analytic_")), json.loads(value))
                      for name, value in metadata.items() if name.startswith("onec_analytic_"))
    return _key((metadata["onec_account"], metadata.get("onec_currency"), metadata.get("onec_department"),
                 metadata.get("onec_activity"), [value for _, value in numbered]), chart)


def _sum(left, right):
    return tuple(a + b for a, b in zip(left, right, strict=True))


def _signed(values, factor):
    return tuple(value * factor for value in values)


def _measures(amount, foreign, quantity):
    scaled = tuple((value or Decimal(0)) * scale for value, scale in (
        (amount, 100), (foreign, 100), (quantity, 1000),
    ))
    if any(value != int(value) for value in scaled):
        raise ValueError("ERP value cannot be expressed in the 1C trial-balance unit")
    return tuple(map(int, scaled))


def _expanded(groups, chart):
    return {
        "debit_cents": sum(values[0] for key, values in groups.items()
                           if values[0] > 0 and not chart[key[0]]["OffBalance"]),
        "credit_cents": sum(-values[0] for key, values in groups.items()
                            if values[0] < 0 and not chart[key[0]]["OffBalance"]),
    }


def reconcile(opening_rows, postings, chart, control, months):
    balances = defaultdict(lambda: ZERO)
    for row in opening_rows:
        key = _line_key(row, chart)
        amount = _measures(row.amount, row.original_amount, row.quantity)
        balances[key] = _sum(balances[key], _signed(amount, 1 if row.side == "debit" else -1))
    turnover_by_month = defaultdict(lambda: defaultdict(lambda: ZERO))
    for entry, row, (side, amount, _, foreign, quantity) in postings:
        month = entry.posting_date.strftime("%Y-%m")
        if month in months:
            target = turnover_by_month[month]
            key = _line_key(row, chart), side
            target[key] = _sum(target[key], _measures(amount, foreign, quantity))
    snapshots = []
    for month in months:
        month_control = control["months"][month]["analyticalRows"]
        expected = {}
        for row in month_control:
            key = _key(row["key"], chart)
            values = tuple(tuple(row[measure]) for measure in MEASURES)
            if not any(value != ZERO for value in values):
                continue
            source = chart[key[0]]
            if key in expected or source["Code"] != row["accountCode"] or source["OffBalance"] != row["offBalance"]:
                raise ValueError(f"{month}: ambiguous account in the source balance analytics")
            expected[key] = values
        turnover = turnover_by_month[month]
        observed = {}
        ending_balances = {}
        for key in balances.keys() | {key for key, _ in turnover}:
            opening = balances[key]
            debit, credit = turnover[key, "debit"], turnover[key, "credit"]
            ending = _sum(_sum(opening, debit), _signed(credit, -1))
            values = (opening, debit, credit, ending)
            if any(value != ZERO for value in values):
                observed[key] = values
            if ending != ZERO:
                ending_balances[key] = ending
        if observed != expected:
            differences = sum(observed.get(key) != expected.get(key) for key in observed.keys() | expected.keys())
            raise ValueError(f"{month}: {differences} balance analytics differ from the 1C trial balance")
        snapshots.append({"month": month, "analytical_rows": len(observed), "opening": _expanded(balances, chart),
                          "closing": _expanded(ending_balances, chart)})
        balances = defaultdict(lambda: ZERO, ending_balances)
    return snapshots


async def verified_balances(session, opening_entry_ids, postings, payload, control, months):
    opening_chart = {row["Ref_Key"]: row for row in payload["opening"]["accounts"].values()}
    chart = opening_chart | payload["book"]["source"]["accountMetaByRef"]
    opening = (await session.scalars(select(Line).where(Line.entry_id.in_(opening_entry_ids)))).all()
    return reconcile(opening, postings, chart, control, months)
