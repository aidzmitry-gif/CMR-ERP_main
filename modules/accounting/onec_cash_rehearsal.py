"""Verify the historical cash statement against recorded ERP lines and balances."""

import json
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from itertools import chain

from sqlalchemy import select

from modules.accounting import onec_cash_source, onec_ledger_replay, service
from modules.accounting.models import Line
from modules.accounting.onec_cash_source import ACCOUNTS, BANK_ACCOUNTS, BANK_DIMENSION
from modules.accounting.onec_ledger_source import EMPTY_REF


def _check_trial_balance(snapshot, report):
    observed = defaultdict(Counter)
    keys = ("opening", "debit", "credit", "closing")
    for row in report["trial_balance"]:
        account = row["account"]
        if account in ACCOUNTS:
            for key in keys:
                observed[account][key] += int(Decimal(row[key]) * 100)
    months = snapshot["months"]
    for account in ACCOUNTS:
        expected = (
            months[0]["opening_cents"][account],
            sum(month["accounts"][account]["debitCents"] for month in months),
            sum(month["accounts"][account]["creditCents"] for month in months),
            months[-1]["closing_cents"][account],
        )
        if tuple(observed[account][key] for key in keys) != expected:
            raise service.AccountingError("Обороты денежных счетов ERP расходятся с проверенным отчётом 1С.")


async def _bind_opening(session, entry_ids, source):
    observed = defaultdict(list)
    rows = (await session.scalars(select(Line).where(
        Line.entry_id.in_(entry_ids), Line.account_code.in_(BANK_ACCOUNTS),
    ).order_by(Line.id))).all()
    for row in rows:
        dimensions = [json.loads(value) for key, value in row.dimensions.items() if key.startswith("onec_analytic_")]
        banks = [val for _, label, val in dimensions if label == BANK_DIMENSION and val]
        if len(banks) != 1:
            raise service.AccountingError("В банковском остатке ERP отсутствует уникальная ссылка на счёт 1С.")
        observed[row.account_code, banks[0], row.dimensions.get("onec_currency", EMPTY_REF)].append(row)
    for group in source:
        key = group["account"], group["bankAccountRef"], group["currencyRef"] or EMPTY_REF
        rows = observed.pop(key, [])
        cents = sum(int(row.amount * 100) * (1 if row.side == "debit" else -1) for row in rows)
        nominal = sum((row.original_amount or Decimal(0)) * (1 if row.side == "debit" else -1) for row in rows)
        if not rows or cents != group["bynCents"] or nominal != Decimal(group["foreignAmount"] or 0):
            raise service.AccountingError("Остаток банковского счёта в ERP отличается от 1С.")
        group["erp_lines"] = [{"entry_id": row.entry_id, "line_id": row.id} for row in rows]
    if observed:
        raise service.AccountingError("В ERP есть начальные банковские остатки без исходной ссылки.")


async def verified_report(session, org_id, months, end, source_digest, payload, package, opening_receipt, report):
    try:
        snapshot = onec_cash_source.reconcile(payload["book"]["source"], payload["opening"], package, months)
    except (KeyError, TypeError, ValueError, InvalidOperation) as error:
        raise service.AccountingError("Сверка денежных счетов 1С не пройдена.") from error
    _check_trial_balance(snapshot, report)
    claims = ((row["recorder_type"], row["recorder"], row)
              for row in chain(snapshot["details"], snapshot["transit_lines"]))
    await onec_ledger_replay.bind_control_lines(session, org_id, end, source_digest, claims)
    snapshot["opening_lines"] = [dict(row) for row in snapshot["opening_lines"]]
    await _bind_opening(session, opening_receipt["entry_ids"], snapshot["opening_lines"])
    return snapshot
