"""Supplier expense balances, contractual terms and recorded bank movements."""

import re
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import Field
from sqlalchemy import and_, func, null, select, text

from modules.accounting import opening_import, service, trade_settlement_report
from modules.accounting.models import (
    BankImportReceipt,
    Entry,
    Line,
    PeriodExpenseReversal,
    SettlementOffsetReceipt,
    SourceBinding,
    SupplierExpensePaymentTerm,
)
from modules.accounting.schemas import Input
from modules.finance.models import BankTransaction

EXPENSE_SOURCE = re.compile(r"procurement:additional-expense:([1-9][0-9]*)")
MINSK = ZoneInfo("Europe/Minsk")
PAYABLE_OPERATIONS = {
    "inventory_late_cost", "fx_revaluation", "period_expense_reversal", "pool_expense_reversal",
    "period_expense_allocation", "settlement_offset", "bank_settlement",
}


class PaymentTermInput(Input):
    request_key: UUID
    expected_revision: int = Field(ge=0, strict=True)
    effective_on: date
    due_on: date
    evidence: str = Field(min_length=1, max_length=700)


def today():
    return datetime.now(MINSK).date()


def day_cutoff(on):
    return datetime.combine(on + timedelta(days=1), time.min, MINSK)


def term_snapshot(term):
    return {"expense_entry_id": term.expense_entry_id, "revision": term.revision,
            "effective_on": term.effective_on.isoformat(), "due_on": term.due_on.isoformat(),
            "evidence": term.evidence, "actor": term.actor, "recorded_at": term.recorded_at.isoformat()}


async def schema_ready(session):
    return session.get_bind().dialect.name == "postgresql" and await session.scalar(text("""
        SELECT to_regprocedure('accounting.supplier_expense_calendar_origin(integer,integer)') IS NOT NULL
    """))


async def _require_schema(session):
    if not await schema_ready(session):
        raise service.AccountingError("Supplier expense calendar requires its verified accounting schema")


async def record_term(session, org_id, entry_id, data, actor):
    await service.lock_organization(session, org_id)
    await _require_schema(session)
    request_key = str(data.request_key)
    previous_request = await session.scalar(select(SupplierExpensePaymentTerm).where(
        SupplierExpensePaymentTerm.organization_id == org_id, SupplierExpensePaymentTerm.request_key == request_key,
    ))
    expected = (entry_id, data.expected_revision + 1, data.effective_on, data.due_on, data.evidence, actor)
    if previous_request is not None:
        saved = (previous_request.expense_entry_id, previous_request.revision, previous_request.effective_on,
                 previous_request.due_on, previous_request.evidence, previous_request.actor)
        if saved != expected:
            raise service.AccountingError("Request key is already bound to another supplier expense term")
        return previous_request
    origin = await session.scalar(select(Entry).where(
        Entry.id == entry_id, Entry.organization_id == org_id,
        text("accounting.supplier_expense_calendar_origin(:org,:entry)").bindparams(org=org_id, entry=entry_id),
    ))
    if origin is None:
        raise service.AccountingError("Select an exact posted supplier expense from this organization")
    if not origin.posting_date <= data.effective_on <= today():
        raise service.AccountingError("Term evidence date must be between expense posting and today")
    reversed_on = await session.scalar(select(Entry.posting_date).where(
        Entry.organization_id == org_id, Entry.correction_of == entry_id,
        Entry.operation.in_((service.PERIOD_EXPENSE_REVERSAL, service.POOL_EXPENSE_REVERSAL)),
    ))
    if reversed_on is not None and reversed_on <= data.effective_on:
        raise service.AccountingError("Supplier term effective date follows cancellation of the expense")
    current = await session.scalar(select(SupplierExpensePaymentTerm).where(
        SupplierExpensePaymentTerm.expense_entry_id == entry_id,
    ).order_by(SupplierExpensePaymentTerm.revision.desc()).limit(1))
    if (current.revision if current else 0) != data.expected_revision:
        raise service.AccountingError("Supplier expense term changed; reload the document")
    if current is not None and current.effective_on > data.effective_on:
        raise service.AccountingError("Effective date precedes the previous term revision")
    row = SupplierExpensePaymentTerm(
        organization_id=org_id, expense_entry_id=entry_id, revision=data.expected_revision + 1,
        request_key=request_key, effective_on=data.effective_on, due_on=data.due_on, evidence=data.evidence, actor=actor,
    )
    session.add(row)
    await session.flush()
    return row


def _origin(movement):
    if movement["operation"] == "inventory_late_cost" and movement["side"] == "credit":
        match = EXPENSE_SOURCE.fullmatch(movement["source"])
        if match is not None:
            return {"entry_id": movement["entry_id"], "expense_id": int(match[1]),
                    "source_version": movement["source_version"]}
    return None


def _money(amount):
    return f"{amount:.2f}"


def _status(term, as_of):
    if term is None:
        return "undated"
    if term.due_on < as_of:
        return "overdue"
    return "due_today" if term.due_on == as_of else "upcoming"


def _payments(group, bank, offsets, first_entry, first_operation, first_booking, *, registered_tax_id=None):
    rows = []
    supplier = (group["counterparty"] or "").strip().lower()
    document = group.get("document_number", group["document"])
    bank_ids = set()
    for movement in group["movements"]:
        if movement["kind"] not in {"bank_payment", "advance_offset"}:
            continue
        is_offset = movement["kind"] == "advance_offset"
        offset = offsets.get(movement["entry_id"]) if is_offset else None
        bank_entry = offset.bank_entry_id if offset else movement["entry_id"]
        receipt, source = bank.get(bank_entry, (None, None))
        alias = (movement.get("dimensions", {}).get("settlement_document_number") or "").strip()
        if source is None:
            status = "journal_only"
        elif (source.direction != "payment" or (source.payer_name or "").strip().lower() != supplier
              or not supplier or source.currency not in {"BYN", "USD", "EUR"}
              or receipt.amount != source.amount or receipt.source_ext_id != source.ext_id
              or receipt.operation_date != source.occurred_on
              or source.occurred_on is None or source.occurred_on > receipt.posting_date
              or movement["entry_id"] <= first_entry or movement["date"] < first_booking
              or (alias and alias != document)):
            status = "statement_conflict"
        elif is_offset and (offset is None or offset.target_account != group["account"]
              or offset.target_snapshot.get("dimensions") != movement["dimensions"]
              or offset.source_snapshot.get("digest") != receipt.digest
              or offset.amount != Decimal(movement["amount_byn"]) or source.currency != "BYN"
              or offset.posting_date.isoformat() != movement["date"] or offset.posting_date < receipt.posting_date
              or offset.operation_date < max(first_operation, source.occurred_on)):
            status = "statement_conflict"
        elif not is_offset and (receipt.posting_date.isoformat() != movement["date"]
              or source.occurred_on < first_operation or receipt.settlement_account != group["account"]
              or (source.currency == "BYN" and Decimal(movement["amount_byn"]) != source.amount)
              or (registered_tax_id is not None and not receipt.command.get("supplier_payment_plan")
                  and (not registered_tax_id or (source.payer_unp or "").strip() != registered_tax_id))):
            status = "statement_conflict"
        else:
            status = "statement_recorded"
            if taxid := (source.payer_unp or "").strip():
                bank_ids.add(taxid)
        rows.append((movement, receipt, source, status))
    return rows, len(bank_ids) > 1


async def future_statement_context(session, org_id, on, expense_ids, *, known_before=None, include_direct=False):
    """Find dates, conflicts and optionally verified direct payments beyond the cutoff."""
    if not expense_ids:
        return {}, {}, {}
    query = select(func.max(BankImportReceipt.posting_date)).join(
        BankTransaction, BankTransaction.id == BankImportReceipt.source_transaction_id,
    ).where(BankImportReceipt.organization_id == org_id, BankImportReceipt.posting_date > on,
            BankTransaction.direction == "payment")
    if known_before is not None:
        query = query.where(BankImportReceipt.created_at < known_before)
    last = await session.scalar(query)
    if last is None:
        return {}, {}, {}
    snapshot = await calendar(session, org_id, last, known_before=known_before, include_settled=True)
    dates = {}
    conflicts = {}
    direct_entry_ids = set()
    on_label = on.isoformat()
    for payable in snapshot["payables"]:
        candidates = expense_ids.intersection(origin["entry_id"] for origin in payable["source_candidates"])
        if not candidates:
            continue
        pending_conflicts = [row for row in payable.get("reconciliation_bank_payments", ())
                             if row["posting_date"] > on_label]
        if include_direct and payable["source"] is not None:
            direct_entry_ids.update(
                payment["entry_id"] for payment in payable["payments"]
                if payment["posting_date"] > on_label and payment["evidence_status"] == "statement_recorded"
                and not payment.get("settlement_kind")
            )
        paid_through = max(
            (date.fromisoformat(payment["posting_date"]) for payment in payable["payments"]
             if payment["bank_source_id"] is not None and not payment.get("settlement_kind")),
            default=on,
        )
        horizon = max(paid_through, max((date.fromisoformat(row["posting_date"]) for row in pending_conflicts), default=on))
        if horizon <= on:
            continue
        for entry_id in candidates:
            dates[entry_id] = max(dates.get(entry_id, on), horizon)
            if pending_conflicts:
                conflicts[entry_id] = pending_conflicts
    direct = await _direct_cash_matches(session, org_id, snapshot["payables"], direct_entry_ids, known_before)
    return dates, conflicts, direct


async def _direct_cash_matches(session, org_id, payables, entry_ids, known_before):
    if not entry_ids:
        return {}
    query = select(Entry, Line, BankImportReceipt).join(Line, Line.entry_id == Entry.id).join(
        BankImportReceipt, BankImportReceipt.entry_id == Entry.id,
    ).where(
        Entry.organization_id == org_id, BankImportReceipt.organization_id == org_id,
        Entry.id.in_(entry_ids), Entry.operation == "bank_settlement",
        Line.cash.is_(True), Line.side == "credit",
    )
    if known_before is not None:
        query = query.where(Entry.created_at < known_before, BankImportReceipt.created_at < known_before)
    by_entry = defaultdict(list)
    for entry, line, receipt in (await session.execute(query)).all():
        if receipt.command.get("supplier_payment_plan"):
            continue
        amount = line.amount if line.currency == "BYN" else line.original_amount
        by_entry[entry.id].append({
            "bank_source_id": receipt.source_transaction_id, "posting_date": entry.posting_date.isoformat(),
            "currency": line.currency, "amount": _money(amount) if amount is not None else None,
        })
    return direct_bank_payment_matches(payables, {
        entry_id: rows[0] for entry_id, rows in by_entry.items() if len(rows) == 1
    })


def direct_bank_payment_matches(payables, movements):
    """Bind a cash credit to one reconciled supplier document."""
    matches = {}
    seen = set()
    ambiguous = set()
    for payable in payables:
        ambiguous.update(row["entry_id"] for row in payable.get("reconciliation_bank_payments", ()))
        source = payable["source"]
        for payment in payable["payments"]:
            entry_id = payment["entry_id"]
            movement = movements.get(entry_id)
            if movement is None or payment.get("settlement_kind"):
                continue
            if entry_id in seen:
                ambiguous.add(entry_id)
            seen.add(entry_id)
            bank_source_id = payment["bank_source_id"]
            if (source is not None and payment["evidence_status"] == "statement_recorded"
                    and bank_source_id is not None and payment["settled_original"] is not None
                    and movement.get("bank_source_id", bank_source_id) == bank_source_id
                    and payment["posting_date"] == movement["posting_date"]
                    and payment["cash_currency"] == movement["currency"]
                    and payment["cash_amount"] == movement["amount"]):
                matches[entry_id] = (source, {
                    "bank_source_id": bank_source_id, "amount": payment["settled_original"],
                    "currency": payable["currency"],
                })
    return {entry_id: match for entry_id, match in matches.items() if entry_id not in ambiguous}


async def _unassigned_byn_payments(session, org_id, as_of, known_before=None):
    """Find liability debits a legacy document-number alias may refer to."""
    rows = await session.execute(text("""
        SELECT expense.id, matches.entry_ids
        FROM accounting.entry expense JOIN accounting.line position ON position.entry_id=expense.id
        JOIN LATERAL (
            SELECT array_agg(DISTINCT posting.id ORDER BY posting.id) AS entry_ids
            FROM accounting.entry posting JOIN accounting.line debit ON debit.entry_id=posting.id
            WHERE posting.organization_id=expense.organization_id AND posting.posting_date<=:as_of
              AND (CAST(:known AS timestamptz) IS NULL OR posting.created_at<:known)
              AND debit.side='debit' AND debit.category='liability' AND debit.account_code ~ '^60([.]|$)'
              AND debit.currency='BYN'
              AND accounting.period_expense_reference(debit.dimensions::jsonb,position.dimensions::jsonb)
              AND ROW(debit.account_code,btrim(debit.dimensions->>'counterparty'),btrim(debit.dimensions->>'contract'),
                      btrim(debit.dimensions->>'settlement_document')) IS DISTINCT FROM
                  ROW(position.account_code,btrim(position.dimensions->>'counterparty'),btrim(position.dimensions->>'contract'),
                      btrim(position.dimensions->>'settlement_document'))
        ) matches ON matches.entry_ids IS NOT NULL
        WHERE expense.organization_id=:org AND expense.posting_date<=:as_of
          AND (CAST(:known AS timestamptz) IS NULL OR expense.created_at<:known)
          AND expense.operation='inventory_late_cost'
          AND position.side='credit' AND position.category='liability' AND position.account_code ~ '^60([.]|$)'
          AND position.currency='BYN'
    """), {"org": org_id, "as_of": as_of, "known": known_before})
    return dict(rows.all())


def _unpaid_group_candidates(movements, charges, reversed_entries, full_reversals, book):
    """Show a book balance for repeated numbers only when every movement is known."""
    by_line = {movement["line_id"]: movement for _, movement in charges}
    reversed_lines = {}
    for movement in movements:
        if movement["line_id"] in by_line:
            continue
        original_line = (full_reversals or {}).get(movement["line_id"])
        if original_line not in by_line or original_line in reversed_lines:
            return None
        reversed_lines[original_line] = movement
    if ({by_line[line_id]["entry_id"] for line_id in reversed_lines}
            != reversed_entries.intersection(origin["entry_id"] for origin, _ in charges)):
        return None
    remaining = sum(Decimal(movement["amount_byn"]) for line_id, movement in by_line.items()
                    if line_id not in reversed_lines)
    if remaining != book:
        return None
    candidates = []
    for origin, movement in charges:
        row = {**origin, "posting_date": movement["date"], "amount_byn": movement["amount_byn"]}
        if reversal := reversed_lines.get(movement["line_id"]):
            row.update(reversal_entry_id=reversal["entry_id"], reversal_posting_date=reversal["date"],
                       outstanding_byn="0.00")
        candidates.append(row)
    return candidates


def _payable(group, as_of, reversed_entries, terms, bank, offsets, unassigned, operation_dates, returns, *,
             include_settled=False, registered_tax_ids=None, full_reversals=None, peer_balances=None):
    charges = [(origin, movement) for movement in group["movements"]
               if (origin := _origin(movement)) is not None]
    origins = [origin for origin, _ in charges]
    if not origins:
        return None
    foreign = group.get("foreign_supplier_expense_balances", {})
    book = -Decimal(group["closing_byn"])
    origin_entries = [origin["entry_id"] for origin in origins]
    registered_tax_id = (registered_tax_ids or {}).get(origin_entries[0]) if len(origin_entries) == 1 else None
    rows, conflicting_taxids = _payments(
        group, bank, offsets, min(origin_entries), min(operation_dates[entry] for entry in origin_entries),
        min(movement["date"] for _, movement in charges), registered_tax_id=registered_tax_id)
    unassigned_ids = sorted({entry_id for origin in origins for entry_id in unassigned.get(origin["entry_id"], [])})
    unresolved = (conflicting_taxids or bool(unassigned_ids)
                  or any(status != "statement_recorded" for _, _, _, status in rows))
    verified_returns = [
        receipt for movement in group["movements"]
        if (receipt := returns.get(movement["entry_id"])) is not None
        and movement["kind"] == "bank_receipt" and receipt["expense_entry_id"] in origin_entries
    ]
    return_entries = {row["entry_id"] for row in verified_returns}
    unexplained = any(
        movement["operation"] not in PAYABLE_OPERATIONS
        or (movement["kind"] == "bank_receipt" and movement["entry_id"] not in return_entries)
        or (movement["operation"] == "inventory_late_cost" and _origin(movement) is None)
        for movement in group["movements"]
    )
    settled = group["balance_kind"] == "settled"
    if settled and len(origins) == 1 and not unresolved and not unexplained and not include_settled:
        return None
    exact_source = None
    if not unexplained and not unresolved:
        if (len(origins) == 1 and origins[0]["entry_id"] not in reversed_entries
                and (len(foreign) == 1 if foreign else group["currencies"] == ["BYN"])):
            exact_source = origins[0]
        elif peer_balances and not foreign and group["currencies"] == ["BYN"]:
            matching = [origin for origin in origins if peer_balances.get(origin["entry_id"]) == book]
            if len(matching) == 1:
                exact_source = matching[0]
    if settled and exact_source is not None and not include_settled:
        return None
    if group["balance_kind"] != "payable" and not (include_settled and settled):
        exact_source = None
    exact = exact_source is not None
    term = terms.get(exact_source["entry_id"]) if exact else None
    currency, amount = (next(iter(foreign.items())) if foreign else ("BYN", _money(book))) if exact else (None, None)
    # A reused number makes payment attribution ambiguous, but the balance of
    # distinct, unpaid BYN charges is known when there are no competing movements.
    if (len(origins) > 1 and len({origin["expense_id"] for origin in origins}) == len(origins)
            and not unresolved and group["balance_kind"] == "payable" and group["currencies"] == ["BYN"]
            and not foreign):
        candidates = _unpaid_group_candidates(group["movements"], charges, reversed_entries, full_reversals, book)
        if candidates is not None:
            currency, amount = "BYN", _money(book)
            origins = candidates
    payments = []
    for movement, receipt, source, status in rows:
        is_offset = movement["kind"] == "advance_offset"
        payments.append({
            "entry_id": movement["entry_id"], "posting_date": movement["date"],
            "bank_source_id": receipt.source_transaction_id if receipt else None,
            "evidence_status": "statement_conflict" if conflicting_taxids else status,
            "cash_currency": source.currency if source and not is_offset else None,
            "cash_amount": _money(source.amount) if source and not is_offset else None,
            **({"settlement_kind": "supplier_advance"} if is_offset else {}),
            "bank_date": source.occurred_on.isoformat() if source and source.occurred_on else None,
            "settled_original": (movement.get("original_amount") if foreign else movement["amount_byn"]) if exact else None,
        })
    disputed = {row["entry_id"] for row in payments if row["evidence_status"] == "statement_conflict"
                and not row.get("settlement_kind")}
    disputed.update(unassigned_ids)
    bank_conflicts = [
        {"entry_id": entry_id, "bank_source_id": bank[entry_id][0].source_transaction_id,
         "posting_date": bank[entry_id][0].posting_date.isoformat()}
        for entry_id in sorted(disputed.intersection(bank))
    ]
    return {
        "key": group["key"], "supplier": group["counterparty"], "contract": group["contract"],
        "document_number": group.get("document_number", group["document"]),
        "source": exact_source, "source_candidates": origins,
        "currency": currency, "outstanding": amount, "book_amount_byn": _money(book),
        "term": term_snapshot(term) if term else None,
        "status": _status(term, as_of) if exact else "requires_reconciliation",
        "overdue_days": max((as_of - term.due_on).days, 0) if term else None,
        "payments": payments, "unassigned_payment_entry_ids": unassigned_ids,
        **({"reconciliation_bank_payments": bank_conflicts} if bank_conflicts else {}),
        **({"payment_returns": verified_returns} if verified_returns else {}),
    }


def _source_movements(group):
    return [{key: move[key] for key in ("entry_id", "line_id", "date", "side", "amount_byn")}
            for move in group["movements"]]


async def _uncovered_supplier_positions(session, org_id, rows, covered, *, known_before=None):
    positions = [row for row in rows if row["account"].split(".", 1)[0] == "60"
                 and row["category"] == "liability"]
    partial_debits = defaultdict(list)
    for row in positions:
        if not row["analytics_complete"] and Decimal(row["closing_byn"]) > 0:
            partial_debits[row["account"]].append(row)

    result = []
    dimensions = ("counterparty", "contract", "document")
    for row in positions:
        if row["key"] in covered or Decimal(row["closing_byn"]) >= 0:
            continue
        unmatched = [debit for debit in partial_debits[row["account"]]
                     if all(not row[field] or not debit[field] or row[field] == debit[field] for field in dimensions)]
        currency = "BYN" if row["currencies"] == ["BYN"] else None
        book = _money(-Decimal(row["closing_byn"]))
        result.append({
            "reason": "ledger_only_supplier_debt", "account": row["account"],
            "supplier": row["counterparty"], "contract": row["contract"],
            "document_number": row["document"], "contract_due_on": None,
            "currency": currency, "amount": book if currency is not None and not unmatched else None,
            "book_amount_byn": book,
            "term_status": "requires_reconciliation" if unmatched else "undated",
            "source_movements": _source_movements(row),
            "unassigned_debit_movements": [movement for debit in unmatched for movement in _source_movements(debit)],
        })
    opening_sources = await opening_import.sources_for_entries(
        session, org_id, {movement["entry_id"] for row in result for movement in row["source_movements"]
                          if movement["side"] == "credit"}, known_before=known_before,
    )
    for row in result:
        for movement in row["source_movements"]:
            if origin := opening_sources.get(movement["entry_id"]):
                movement["opening_import"] = origin
    return result


async def calendar(session, org_id, as_of, *, known_before=None, include_settled=False, include_uncovered=False,
                   include_customer_groups=False):
    await service.lock_organization(session, org_id)
    await _require_schema(session)
    if known_before is None:
        settlement = await trade_settlement_report.report(session, org_id, as_of, as_of)
    else:
        groups, _, _ = await trade_settlement_report.document_groups(
            session, org_id, as_of, as_of, known_before=known_before,
        )
        settlement = {"rows": groups, "osv_reconciliation": {"status": "historical_cutoff"}}
    entry_cutoff = (Entry.created_at < known_before) if known_before is not None else True
    term_cutoff = (SupplierExpensePaymentTerm.recorded_at < known_before) if known_before is not None else True
    bank_cutoff = (BankImportReceipt.created_at < known_before) if known_before is not None else True
    reversed_entries = set((await session.scalars(select(PeriodExpenseReversal.original_entry_id)
        .join(Entry, Entry.id == PeriodExpenseReversal.entry_id)
        .where(PeriodExpenseReversal.organization_id == org_id, Entry.posting_date <= as_of, entry_cutoff))).all())
    pool_reversed_entries = set(await session.scalars(select(Entry.correction_of).where(
        Entry.organization_id == org_id, Entry.operation == service.POOL_EXPENSE_REVERSAL,
        Entry.posting_date <= as_of, entry_cutoff)))
    reversed_entries.update(pool_reversed_entries)
    # A posted immutable receipt already passed the database reversal verifier.
    # Match the exact debit and credit again before using them in the calendar.
    full_reversals = dict((await session.execute(text("""
        SELECT debit.id, credit.id
        FROM accounting.pool_expense_reversal r
        JOIN accounting.entry e ON e.id=r.entry_id AND e.organization_id=r.organization_id
        JOIN accounting.entry original ON original.id=r.original_entry_id
          AND original.organization_id=r.organization_id
        JOIN accounting.line credit ON credit.entry_id=original.id
          AND credit.id=(r.basis->>'supplier_line_id')::integer
        JOIN accounting.line debit ON debit.entry_id=e.id AND debit.account_code=credit.account_code
          AND debit.dimensions::jsonb=credit.dimensions::jsonb AND debit.amount=credit.amount
        WHERE r.organization_id=:org AND e.correction_of=original.id
          AND e.operation='pool_expense_reversal' AND e.rule_version='pool-expense-reversal-v2'
          AND r.basis->'supplier_payments'='{}'::jsonb
          AND e.posting_date<=:as_of AND (CAST(:known AS timestamptz) IS NULL OR e.created_at<:known)
          AND credit.account_code ~ '^60([.]|$)' AND credit.amount>0
          AND credit.side='credit' AND debit.side='debit'
          AND credit.currency='BYN' AND debit.currency='BYN'
          AND credit.category='liability' AND debit.category='liability' AND NOT credit.cash AND NOT debit.cash
    """), {"org": org_id, "as_of": as_of, "known": known_before})).all()) if pool_reversed_entries else {}
    terms = {}
    for row in (await session.scalars(select(SupplierExpensePaymentTerm).where(
        SupplierExpensePaymentTerm.organization_id == org_id, SupplierExpensePaymentTerm.effective_on <= as_of,
        term_cutoff,
    ).order_by(SupplierExpensePaymentTerm.revision))).all():
        terms[row.expense_entry_id] = row
    owned_payments = await session.execute(select(BankImportReceipt, BankTransaction)
        .join(BankTransaction, BankTransaction.id == BankImportReceipt.source_transaction_id)
        .join(SourceBinding, and_(SourceBinding.source_type == "finance_bank_transaction",
                                SourceBinding.source_id == BankTransaction.id,
                                SourceBinding.organization_id == BankImportReceipt.organization_id,
                                SourceBinding.ownership == "own"))
        .where(BankImportReceipt.organization_id == org_id, BankImportReceipt.posting_date <= as_of,
               BankTransaction.direction == "payment", bank_cutoff))
    bank = {receipt.entry_id: (receipt, source) for receipt, source in owned_payments}
    offsets = {row.entry_id: row for row in (await session.scalars(select(SettlementOffsetReceipt).join(
        Entry, Entry.id == SettlementOffsetReceipt.entry_id,
    ).where(SettlementOffsetReceipt.organization_id == org_id, Entry.organization_id == org_id,
            Entry.posting_date <= as_of, Entry.rule_version == "settlement-offset-v1", entry_cutoff,
            SettlementOffsetReceipt.kind == "supplier_advance", SettlementOffsetReceipt.digest == Entry.digest))).all()}
    unassigned = await _unassigned_byn_payments(session, org_id, as_of, known_before)
    tax_id = null()
    if bank and await session.scalar(text("""
        SELECT to_regprocedure('accounting.supplier_plan_registered_tax_id(integer,integer)') IS NOT NULL
    """)):
        tax_id = func.accounting.supplier_plan_registered_tax_id(Entry.organization_id, Entry.id)
    expense_origins = (await session.execute(select(Entry.id, Entry.operation_date, tax_id).where(
        Entry.organization_id == org_id, Entry.operation == "inventory_late_cost",
        Entry.posting_date <= as_of, entry_cutoff,
    ))).all()
    operation_dates = {entry_id: operation_date for entry_id, operation_date, _ in expense_origins}
    registered_tax_ids = {entry_id: unp for entry_id, _, unp in expense_origins if unp is not None}
    peer_balances = {}
    if full_reversals:
        peer_ids = sorted({
            movement["entry_id"] for group in settlement["rows"]
            if any(move["line_id"] in full_reversals for move in group["movements"])
            for movement in group["movements"]
            if _origin(movement) is not None and movement["entry_id"] not in reversed_entries
        })
        if peer_ids and await session.scalar(text("""
            SELECT to_regprocedure('accounting.supplier_peer_balance(integer,integer,date,timestamptz)') IS NOT NULL
        """)):
            peer_balances = dict((await session.execute(text("""
                SELECT candidate, accounting.supplier_peer_balance(:org,candidate,:on,:known)
                FROM unnest(CAST(:candidates AS integer[])) AS candidate
            """), {"org": org_id, "candidates": peer_ids, "on": as_of, "known": known_before})).all())
    from modules.accounting import supplier_plan_bank

    returns = await supplier_plan_bank.payment_returns(session, org_id, as_of=as_of, known_before=known_before)
    payables = [
        row for group in settlement["rows"]
        if group["account"].split(".")[0] == "60" and group["category"] == "liability"
        and (row := _payable(
            group, as_of, reversed_entries, terms, bank, offsets, unassigned, operation_dates, returns,
            include_settled=include_settled, registered_tax_ids=registered_tax_ids, full_reversals=full_reversals,
            peer_balances=peer_balances,
        )) is not None
    ]
    payables.sort(key=lambda row: (row["term"] is None, row["term"]["due_on"] if row["term"] else "", row["key"]))
    claims = [
        {**row, "currency": "BYN", "outstanding": row["outstanding_byn"]}
        for row in settlement.get("supplier_claims", {}).get("rows", []) if row["status"] == "open"
    ]
    totals = defaultdict(Decimal)
    for row in payables:
        if row["currency"] is not None:
            totals[row["currency"]] += Decimal(row["outstanding"])
    result = {
        "organization_id": org_id, "as_of": as_of.isoformat(), "payables": payables, "supplier_claims": claims,
        "payable_totals_by_currency": {currency: _money(amount) for currency, amount in sorted(totals.items())},
        "ledger_reconciliation": settlement["osv_reconciliation"]["status"],
    }
    if include_uncovered or known_before is not None:
        covered = {row["key"] for row in payables}
        result["uncovered_supplier_positions"] = await _uncovered_supplier_positions(
            session, org_id, settlement["rows"], covered, known_before=known_before,
        )
    if include_customer_groups:
        result["customer_groups"] = [
            row for row in settlement["rows"] if row["account"].split(".", 1)[0] == "62" and row["category"] == "asset"
        ]
    return result
