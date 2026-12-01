"""Reproducible reports from immutable lines, not present-day payment statuses."""
from __future__ import annotations

import json
from calendar import monthrange
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import select

from modules.accounting import opening_import
from modules.accounting.inventory_quantity_reporting import report_events
from modules.accounting.models import (
    Entry,
    Inbox,
    Line,
    ManualDocument,
    ManualDocumentVoid,
    Period,
    SourceControl,
)
from modules.accounting.service import AccountingError, lock_organization


def money(value):
    return format(value, ".2f")


def _trial_bucket(trial, account, title, dimensions, currency, *, off_balance=False):
    key = (account, json.dumps(dimensions, sort_keys=True), currency)
    return trial.setdefault(key, {
        "account": account, "title": title, "dimensions": dimensions, "currency": currency,
        "off_balance": off_balance,
        "opening": Decimal(0), "debit": Decimal(0), "credit": Decimal(0),
        "original_opening": Decimal(0), "original_debit": Decimal(0), "original_credit": Decimal(0),
        "quantity_opening": Decimal(0), "quantity_debit": Decimal(0), "quantity_credit": Decimal(0),
    })


async def report(session, org_id, start, end, *, verified_closed_cost_months=()):
    from modules.accounting.closing_commands import authenticated_entries
    from modules.accounting.fx_revaluation import valuation_currencies
    from modules.accounting.onec_ledger_replay import verified_lines
    from modules.accounting.onec_sale_cost import (
        OPERATION,
        PREFIX,
        REVENUE,
        REVERSAL,
        Correction,
        observed_sale,
        verified_storno,
    )

    if end < start:
        raise AccountingError("End precedes start")
    # Hold the same lock as all ledger/period writers for one coherent report.
    # A multi-query READ COMMITTED report must not mix old amounts with a new close.
    await lock_organization(session, org_id)
    technical = await authenticated_entries(session, org_id)
    valuation = await valuation_currencies(session, org_id, end)
    rows = (await session.execute(select(Entry, Line).join(Line, Line.entry_id == Entry.id).where(
        Entry.organization_id == org_id, Entry.posting_date <= end
    ).order_by(Entry.posting_date, Entry.id, Line.id))).all()
    storno_by_line = await verified_storno(session, org_id, rows)
    historical_by_line = await verified_lines(session, org_id, rows, end)
    opening_sources = await opening_import.sources_for_entries(session, org_id, {
        entry.id for entry, _ in rows if entry.opening
    })
    trial = {}
    balances = defaultdict(lambda: Decimal("0"))
    pnl = defaultdict(lambda: Decimal("0"))
    cash = defaultdict(lambda: Decimal("0"))
    movements = []
    opening_movements = []
    pnl_movements = []
    onec_sales = []
    cash_movements = []
    cash_opening_adjustment_movements = []
    cash_valuation_movements = []
    balance_movements = []
    cash_ledger = defaultdict(lambda: Decimal("0"))
    cash_activities = {name: defaultdict(lambda: Decimal("0"))
                       for name in ("operating", "investing", "financing")}
    for entry, line in rows:
        if entry.operation in {"period_close", "period_reopen"} and entry.id not in technical:
            raise AccountingError("Technical financial entry has no verified receipt")
        signed = line.amount if line.side == "debit" else -line.amount
        position_currency = valuation.get(line.id, line.currency)
        bucket = _trial_bucket(trial, line.account_code, line.account_title, line.dimensions, position_currency,
                               off_balance=line.category == "off_balance")
        before = entry.posting_date < start or (entry.opening and entry.posting_date <= start)
        historical = historical_by_line.get(line.id)
        storno = historical if historical and historical[1] < 0 else storno_by_line.get(line.id)
        turnover_side, turnover_amount = storno[:2] if storno else (line.side, line.amount)
        column = "opening" if before else turnover_side
        sign = -1 if before and line.side == "credit" else 1
        bucket[column] += signed if before else turnover_amount
        bucket["original_" + column] += (historical[3] if historical and not before
                                         else sign * (line.original_amount or Decimal("0")))
        bucket["quantity_" + column] += (historical[4] if historical and not before
                                         else sign * (line.quantity or Decimal("0")))
        balances[line.category] += signed
        is_pnl_movement = (
            entry.id not in technical and not before and not entry.opening
            and line.category in {"income", "expense"}
        )
        if is_pnl_movement:
            pnl[line.category] += signed
        movement = {
                "entry_id": entry.id, "source": entry.source, "date": str(entry.posting_date),
                "account": line.account_code, "title": line.account_title,
                "line_id": line.id, "currency": position_currency,
                **({"ledger_currency": line.currency, "valuation_only": True} if line.id in valuation else {}),
                **({"storno": {"side": turnover_side, "amount": money(turnover_amount), "native_line": storno[2]}}
                   if storno else {}),
                "side": line.side, "amount": money(line.amount), "dimensions": line.dimensions,
            }
        source = opening_sources.get(entry.id)
        if source is not None:
            movement["opening_import"] = {
                **source,
                "detail_path": f"/accounting/organizations/{org_id}/imports/{source['receipt_id']}",
            }
        (opening_movements if before else movements).append(movement)
        if line.category != "off_balance":
            balance_movements.append({
                **movement,
                "category": line.category,
                "period_bucket": "opening" if before else "movement",
            })
        if is_pnl_movement:
            pnl_movements.append({**movement, "category": line.category})
            if (line.account_code == REVENUE and "onec_number" in line.dimensions
                    and (entry.operation, line.side) in {(OPERATION, "credit"), (REVERSAL, "debit")}):
                onec_sales.append({
                    "state": "confirmed", "source": entry.source, "entry_id": entry.id,
                    **{key.removeprefix("onec_"): value for key, value in line.dimensions.items()
                       if key.startswith("onec_")},
                })
        if line.cash:
            if before:
                cash["opening"] += signed
            elif line.id in valuation:
                cash["exchange_rate_effect"] += signed
                cash_valuation_movements.append(movement)
            else:
                cash["movement"] += signed
                if entry.opening:
                    cash["opening_adjustment"] += signed
                    cash_ledger["opening_adjustment_net"] += signed
                    cash_ledger["opening_adjustment_count"] += 1
                    cash_opening_adjustment_movements.append(movement)
                else:
                    cash[line.cash_activity or "unclassified"] += signed
                    cash_movements.append({**movement, "cash_activity": line.cash_activity})
                    activity = line.cash_activity
                    if activity in cash_activities:
                        bucket = cash_activities[activity]
                        bucket["net"] += signed
                        bucket["inflow" if signed > 0 else "outflow"] += abs(signed)
                        cash_ledger["external_net"] += signed
                        cash_ledger["external_inflow" if signed > 0 else "external_outflow"] += abs(signed)
                    elif activity == "internal":
                        cash_ledger["internal_net"] += signed
                        cash_ledger["internal_count"] += 1
                    else:
                        cash_ledger["unclassified_net"] += signed
                        cash_ledger["unclassified_inflow" if signed > 0 else "unclassified_outflow"] += abs(signed)
                        cash_ledger["unclassified_count"] += 1
    for event in await report_events(session, org_id, end):
        bucket = _trial_bucket(trial, event["account"], event["title"], event["dimensions"], "BYN")
        before = event["posting_date"] < start
        column = "opening" if before else event["side"]
        direction = -1 if before and event["side"] == "credit" else 1
        bucket["quantity_" + column] += direction * event["quantity"]
    for bucket in trial.values():
        for prefix in ("", "original_", "quantity_"):
            bucket[prefix + "closing"] = (
                bucket[prefix + "opening"] + bucket[prefix + "debit"] - bucket[prefix + "credit"]
            )
        for key, value in list(bucket.items()):
            if isinstance(value, Decimal):
                bucket[key] = format(value, ".6f") if key.startswith("quantity_") else money(value)
    periods = (await session.scalars(select(Period).where(
        Period.organization_id == org_id, Period.month <= end.strftime("%Y-%m")
    ))).all()
    pending = (await session.scalars(select(Inbox.id).where(
        Inbox.organization_id == org_id, Inbox.month <= end.strftime("%Y-%m"),
        Inbox.entry_id.is_(None),
    ))).all()
    final = (any(p.month == end.strftime("%Y-%m") for p in periods)
             and all(p.closed for p in periods) and not pending)
    primary_pending = (await session.scalars(select(SourceControl.source).where(
        SourceControl.organization_id == org_id, SourceControl.month <= end.strftime("%Y-%m"),
        SourceControl.entry_id.is_(None),
    ))).all()
    for source in primary_pending:
        if source.startswith(PREFIX):
            sale = await observed_sale(session, org_id, source)
            if sale is not None and start <= sale.day <= end:
                onec_sales.append({"state": "awaiting_cost", "source": source, "number": sale.number,
                                   "revenue": money(sale.revenue), "cost": None, "gross_profit": None,
                                   **({"original": str(sale.original)} if isinstance(sale, Correction) else {})})
    manual_pending = (await session.scalars(select(ManualDocument.id).where(
        ManualDocument.organization_id == org_id, ManualDocument.posting_date <= end,
        ManualDocument.entry_id.is_(None),
        ~select(ManualDocumentVoid.id).where(ManualDocumentVoid.document_id == ManualDocument.id).exists(),
    ))).all()
    from modules.accounting.bank_import import pending_count

    bank_pending = await pending_count(session, org_id, end)
    final = final and not primary_pending and not manual_pending and not bank_pending
    review_items = []
    # Review every complete month in monthly, quarterly and annual reports.
    # Partial ranges must not inspect source records beyond their end date.
    month_last = end.replace(day=monthrange(end.year, end.month)[1])
    if start.day == 1 and end == month_last:
        from modules.accounting.closing_controls import snapshot as closing_snapshot

        month = start
        grouped = {}
        while month <= end:
            month_id = month.strftime("%Y-%m")
            controls = await closing_snapshot(session, org_id, month_id)
            items = list(controls["review_items"])
            if controls["period"]["closed"] and month_id in verified_closed_cost_months:
                # A new quarterly receipt can certify legacy costs without changing the monthly receipt.
                items = [item for item in items if item["code"] != "inventory_late_cost_provisional"]
            if not controls["period"]["closed"]:
                items.append({"code": "reporting_period_open", "count": 1,
                              "message": "Не все месяцы отчёта закрыты."})
            for item in items:
                if item["code"] not in grouped:
                    grouped[item["code"]] = {**item, "count": 0, "months": []}
                grouped[item["code"]]["count"] += item["count"]
                grouped[item["code"]]["months"].append(month.strftime("%Y-%m"))
            if month == end.replace(day=1):
                break
            month = month.replace(year=month.year + 1, month=1) if month.month == 12 else month.replace(month=month.month + 1)
        review_items = list(grouped.values())
        final = final and not review_items
    else:
        final = False
        review_items.append({"code": "partial_period_review", "count": 1,
                             "message": "Диапазон включает неполный месяц; проверки закрытия всего месяца к нему не применены."})
    # Unclosed income/expense account balances remain an explicit current result.
    current_result = -balances["income"] - balances["expense"]
    assets, liabilities, equity = balances["asset"], -balances["liability"], -balances["equity"]
    difference = assets - liabilities - equity - current_result
    cash_closing = cash["opening"] + cash["movement"] + cash.get("exchange_rate_effect", Decimal("0"))
    return {
        "organization_id": org_id, "from": str(start), "to": str(end),
        "status": "closed_periods" if final else "preliminary",
        "review_items": review_items,
        "statutory_certified": False,
        "pending_documents": len(pending) + len(primary_pending) + len(manual_pending) + bank_pending,
        "trial_balance": list(trial.values()),
        "movements": movements,
        "opening_movements": opening_movements,
        "pnl_movements": pnl_movements,
        **({"onec_sales": onec_sales} if onec_sales else {}),
        "cash_movements": cash_movements,
        "cash_opening_adjustment_movements": cash_opening_adjustment_movements,
        "cash_valuation_movements": cash_valuation_movements,
        "balance_movements": balance_movements,
        "balance": {"assets": money(assets), "liabilities": money(liabilities),
                    "equity": money(equity), "current_result": money(current_result),
                    "difference": money(difference)},
        "pnl": {"income": money(-pnl["income"]), "expenses": money(pnl["expense"]),
                "profit": money(-pnl["income"] - pnl["expense"])},
        "cashflow": {**{k: money(v) for k, v in cash.items()},
                     "closing": money(cash_closing)},
        "cashflow_ledger": {
            "opening": money(cash["opening"]),
            "external_inflow": money(cash_ledger["external_inflow"]),
            "external_outflow": money(cash_ledger["external_outflow"]),
            "external_net": money(cash_ledger["external_net"]),
            "internal_net": money(cash_ledger["internal_net"]),
            "internal_count": int(cash_ledger["internal_count"]),
            "unclassified_inflow": money(cash_ledger["unclassified_inflow"]),
            "unclassified_outflow": money(cash_ledger["unclassified_outflow"]),
            "unclassified_net": money(cash_ledger["unclassified_net"]),
            "unclassified_count": int(cash_ledger["unclassified_count"]),
            "opening_adjustment_net": money(cash_ledger["opening_adjustment_net"]),
            "opening_adjustment_count": int(cash_ledger["opening_adjustment_count"]),
            "closing": money(cash_closing),
            **({"exchange_rate_effect": money(cash["exchange_rate_effect"])} if cash_valuation_movements else {}),
            "activities": {name: {key: money(bucket[key]) for key in ("inflow", "outflow", "net")}
                           for name, bucket in cash_activities.items()},
        },
    }
