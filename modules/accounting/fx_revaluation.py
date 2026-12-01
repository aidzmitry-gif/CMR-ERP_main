"""Reviewed foreign-currency revaluation for explicitly configured books.

The workflow deliberately requires the organisation policy and the exact rate
evidence in the command.  It does not read a demo rate, add a commercial
reserve or silently choose a gain/loss account.  The preview is a pure basis
calculation; confirmation writes one immutable correction-aware ledger package.
"""
from __future__ import annotations

import hashlib
import json
from calendar import monthrange
from collections import defaultdict
from datetime import date
from decimal import Decimal
from fractions import Fraction
from uuid import uuid5

from pydantic import ValidationError
from sqlalchemy import or_, select

from core.domain.reference import Currency
from modules.accounting import service
from modules.accounting.models import (
    Account,
    Entry,
    FxRevaluationReceipt,
    Line,
    ManualDocument,
    ManualDocumentRevision,
    Period,
    Policy,
)
from modules.accounting.schemas import (
    CurrencyRevaluationPolicyInput,
    FxRateInput,
    FxRevaluationConfirmInput,
    FxRevaluationInput,
    LineInput,
    PostingInput,
)


def _canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def _source_fact(entry, line) -> dict:
    return {
        "entry_id": entry.id, "line_id": line.id, "entry_digest": entry.digest,
        "account": line.account_code, "dimensions": line.dimensions, "currency": line.currency,
        "side": line.side, "original_amount": format(line.original_amount, "f"),
        "amount": format(line.amount, "f"), "posting_date": entry.posting_date.isoformat(),
    }


def _month_bounds(month: str) -> tuple[date, date]:
    try:
        first = date.fromisoformat(month + "-01")
    except ValueError as exc:
        raise service.AccountingError("Month must be YYYY-MM") from exc
    if first.strftime("%Y-%m") != month:
        raise service.AccountingError("Month must be YYYY-MM")
    return first, first.replace(day=monthrange(first.year, first.month)[1])


def _round_cents(value: Fraction) -> Decimal:
    """Round an exact rational amount to BYN cents, half-up, context-free."""
    sign = -1 if value < 0 else 1
    value = abs(value)
    whole, remainder = divmod(value.numerator, value.denominator)
    cents = whole + int(2 * remainder >= value.denominator)
    return (Decimal(cents) / Decimal("100")) * sign


def _converted(original: Decimal, rate: Decimal, rate_scale: int) -> Decimal:
    return _round_cents(Fraction(original) * Fraction(rate) * 100 / rate_scale)


def _dimensions(value: dict, *, label: str) -> dict[str, str]:
    if not isinstance(value, dict):
        raise service.AccountingError(f"{label} must be an object")
    result = {}
    for key, item in value.items():
        if not isinstance(key, str) or not key.strip() or not isinstance(item, str) or not item.strip():
            raise service.AccountingError(f"{label} contains an invalid analytical identifier")
        result[key] = item
    return result


async def validate_policy_accounts(session, org_id: int, effective_date: date,
                                  settings: CurrencyRevaluationPolicyInput):
    accounts = await service.accounts_on(session, org_id, effective_date)
    monetary = []
    for code in settings.monetary_accounts:
        account = accounts.get(code)
        if account is None:
            raise service.AccountingError(f"Currency revaluation account {code} is not effective for this organization")
        if (account.category not in {"asset", "liability"} or not account.currency_tracking
                or account.quantity_tracking or (account.cash and account.category != "asset")):
            raise service.AccountingError(
                f"Currency revaluation account {code} must be a currency-tracked asset or noncash liability"
            )
        monetary.append(account)
    if settings.customer_advance_account is not None:
        advance = accounts.get(settings.customer_advance_account)
        if (advance is None or advance.code.split(".", 1)[0] != "62" or advance.category != "liability" or advance.cash
                or not advance.currency_tracking or advance.quantity_tracking):
            raise service.AccountingError("Foreign customer advance requires an effective noncash liability account")
    gain = accounts.get(settings.gain_account)
    loss = accounts.get(settings.loss_account)
    if gain is None or gain.category != "income" or gain.cash or gain.currency_tracking or gain.quantity_tracking:
        raise service.AccountingError("Currency gain account must be an effective noncash BYN income account")
    if loss is None or loss.category != "expense" or loss.cash or loss.currency_tracking or loss.quantity_tracking:
        raise service.AccountingError("Currency loss account must be an effective noncash BYN expense account")
    gain_dimensions = _dimensions(settings.gain_dimensions, label="Currency gain analytics")
    loss_dimensions = _dimensions(settings.loss_dimensions, label="Currency loss analytics")
    if set(gain.required_dimensions) != set(gain_dimensions):
        raise service.AccountingError(f"Currency gain account {gain.code} requires its exact configured analytics")
    if set(loss.required_dimensions) != set(loss_dimensions):
        raise service.AccountingError(f"Currency loss account {loss.code} requires its exact configured analytics")
    return accounts, monetary, gain, loss


async def validate_policy(session, org_id: int, effective_date: date,
                          settings: CurrencyRevaluationPolicyInput):
    """Validate a policy before it is persisted."""
    await validate_policy_accounts(session, org_id, effective_date, settings)


def _rate_map(rates: list[FxRateInput], last: date, posting_date: date):
    result = {}
    for rate in rates:
        if rate.currency == "BYN":
            raise service.AccountingError("BYN does not need an FX revaluation rate")
        if rate.currency in result:
            raise service.AccountingError(f"Duplicate FX rate for {rate.currency}")
        if rate.rate_date > posting_date or rate.rate_date > last:
            raise service.AccountingError("FX rate date cannot be after the revaluation posting date")
        result[rate.currency] = rate
    return result


def _side(delta: Decimal) -> str:
    # Both asset and liability buckets use debit-positive ledger balances.
    return "debit" if delta > 0 else "credit"


def _counterpart(delta: Decimal, gain_account: Account, loss_account: Account):
    # A signed debit increase is offset by income; a credit increase by expense.
    # Liability balances already carry a minus sign, so do not invert twice.
    gain = delta > 0
    return gain_account if gain else loss_account, ("credit" if gain else "debit")


async def _policy(session, org_id: int, month: str, data: FxRevaluationInput):
    first, last = _month_bounds(month)
    if data.posting_date < first or data.posting_date > last:
        raise service.AccountingError("FX revaluation posting date must belong to the selected period")
    policy = await session.scalar(select(Policy).where(
        Policy.organization_id == org_id, Policy.id == data.policy_id,
    ))
    if policy is None or policy.effective_from > first or policy.currency_revaluation is None:
        raise service.AccountingError("The saved currency revaluation policy is not available for this period")
    versions = (await session.scalars(select(Policy).where(
        Policy.organization_id == org_id, Policy.effective_from <= data.posting_date,
    ).order_by(Policy.effective_from.desc()))).all()
    if any(row.effective_from > first and row.currency_revaluation != policy.currency_revaluation
           for row in versions):
        raise service.AccountingError("Currency revaluation policy changed within this period; reconcile policy versions")
    settings = CurrencyRevaluationPolicyInput.model_validate(policy.currency_revaluation)
    accounts, monetary, gain, loss = await validate_policy_accounts(session, org_id, data.posting_date, settings)
    return first, last, policy, settings, accounts, monetary, gain, loss


async def authenticated_receipt(session, entry):
    receipt = await session.scalar(select(FxRevaluationReceipt).where(
        FxRevaluationReceipt.organization_id == entry.organization_id, FxRevaluationReceipt.entry_id == entry.id,
    ))
    if receipt is None or receipt.digest != _receipt_digest(receipt):
        raise service.AccountingError("Prior FX valuation receipt is missing or damaged")
    try:
        if entry.rule_version == "fx-revaluation-v4":
            prior = await session.scalar(select(Entry.id).where(
                Entry.organization_id == entry.organization_id, Entry.source == entry.source,
                Entry.operation == "fx_revaluation", Entry.source_version < entry.source_version,
            ).order_by(Entry.source_version.desc()).limit(1))
            if prior != entry.correction_of or (prior is not None and prior >= entry.id):
                raise ValueError("FX valuation refers to a different predecessor")
        document = PostingInput.model_validate(receipt.snapshot["posting_document"])
        adjustments = receipt.snapshot["adjustments"]
        if (service.digest(document) != entry.digest or receipt.snapshot["digest"] != entry.digest
                or len(document.lines) != 2 * len(adjustments)):
            raise ValueError("Posting evidence mismatch")
        actual = (await session.scalars(select(Line).where(Line.entry_id == entry.id).order_by(Line.id))).all()
        if len(actual) != len(document.lines):
            raise ValueError("Ledger line count mismatch")
        for line, expected in zip(actual, document.lines, strict=True):
            reconstructed = LineInput(account=line.account_code, **{
                key: getattr(line, key) for key in LineInput.model_fields if key != "account"
            })
            if reconstructed != expected:
                raise ValueError("Ledger line evidence mismatch")
        positions = list(zip(actual[::2], adjustments, strict=True))
        for line, adjustment in positions:
            if (line.account_code != adjustment["account"] or line.dimensions != adjustment["dimensions"]
                    or line.currency != "BYN" or line.amount != abs(Decimal(adjustment["delta"]))):
                raise ValueError("Currency position evidence mismatch")
            if line.cash and (
                entry.rule_version != "fx-cash-revaluation-v1"
                or line.cash_activity is not None or line.category != "asset"
            ):
                raise ValueError("Cash valuation evidence mismatch")
    except (KeyError, ValueError, TypeError, ArithmeticError) as exc:
        raise service.AccountingError("Prior FX valuation evidence does not match its ledger") from exc
    return receipt, positions


async def _prior_valuations(session, org_id, as_of, balances, foreign_entry_ids, attribution=None, *,
                            known_before=None):
    """Attribute actual BYN adjustments using their immutable currency receipts."""
    from modules.accounting import fx_service_valuation

    history = select(Entry).where(Entry.organization_id == org_id, Entry.posting_date <= as_of)
    if known_before is not None:
        history = history.where(Entry.created_at < known_before)
    entries = (await session.scalars(history.where(Entry.operation == "fx_revaluation").order_by(Entry.id))).all()
    frontier = set(foreign_entry_ids) | {entry.id for entry in entries}
    visited = set(frontier)
    while frontier:
        corrections = (await session.scalars(history.where(Entry.correction_of.in_(frontier)))).all()
        service_reversals = await fx_service_valuation.reversal_scopes(session, org_id, [
            entry.id for entry in corrections if entry.rule_version == service.FOREIGN_SERVICE_REVERSAL_RULE
        ])
        for correction in corrections:
            if (correction.operation != "fx_revaluation" and correction.id not in service_reversals
                    and await session.scalar(select(Line.id).where(
                Line.entry_id == correction.id, Line.currency == "BYN",
                Line.account_code.in_({key[0] for key in balances}),
            ).limit(1)) is not None):
                raise service.AccountingError("Foreign monetary history has an unattributed BYN correction; reconcile its currency position")
        frontier = {entry.id for entry in corrections} - visited
        visited.update(frontier)
    evidence = []
    for entry in entries:
        receipt, positions = await authenticated_receipt(session, entry)
        for line, adjustment in positions:
            key = (line.account_code, _canonical(line.dimensions), adjustment["currency"])
            if attribution is not None:
                attribution[line.id] = key[2]
            if key in balances:
                # Preserve the actual side, including old v1 liabilities.
                balances[key]["book"] += line.amount if line.side == "debit" else -line.amount
                balances[key]["line_ids"].append(line.id)
        evidence.append({"receipt_id": receipt.id, "receipt_digest": receipt.digest,
                         "entry_id": entry.id, "entry_digest": entry.digest})
    from modules.accounting import (
        fx_bank_posting,
        fx_return_settlement,
        fx_shipment_carry,
    )

    await fx_bank_posting.settlement_adjustments(
        session, org_id, as_of, balances, attribution, _position_key, known_before=known_before,
    )
    await fx_shipment_carry.adjustments(
        session, org_id, as_of, balances, attribution, _position_key, known_before=known_before,
    )
    await fx_service_valuation.attribute_carrying_lines(
        session, org_id, as_of, balances, attribution, _position_key, known_before=known_before,
    )
    await fx_return_settlement.adjustments(
        session, org_id, as_of, balances, attribution, _position_key, known_before=known_before,
    )
    return evidence


async def valuation_currencies(session, org_id, as_of, *, known_before=None):
    """Verified report attribution; the actual ledger currency remains BYN."""
    attribution = {}
    await _prior_valuations(session, org_id, as_of, {}, set(), attribution, known_before=known_before)
    return attribution


async def _has_old_monetary_balance(session, org_id, account, as_of, projected):
    """Check earlier debt separately from advances even when both use the same code."""
    rows = (await session.execute(select(Entry, Line).join(Line, Line.entry_id == Entry.id).where(
        Entry.organization_id == org_id, Entry.posting_date <= as_of,
        Line.account_code == account, Line.currency != "BYN", Line.cash.is_(False),
    ))).all()
    balances, entry_ids = {}, set()
    for entry, line in rows:
        if line.dimensions.get("settlement_document", "").startswith(service.FOREIGN_CUSTOMER_ADVANCE_PREFIX):
            continue
        if line.original_amount is None:
            return True
        key = (account, _canonical(line.dimensions), line.currency)
        bucket = balances.setdefault(key, {"original": Decimal("0"), "book": Decimal("0"), "line_ids": []})
        sign = 1 if line.side == "debit" else -1
        bucket["original"] += sign * line.original_amount
        bucket["book"] += sign * line.amount
        bucket["line_ids"].append(line.id)
        entry_ids.add(entry.id)
    if not balances:
        return False
    await _prior_valuations(session, org_id, as_of, balances, entry_ids)
    return any(bucket["original"] or bucket["book"] + (projected or {}).get(key, Decimal("0"))
               for key, bucket in balances.items())


async def closing_review(session, org_id: int, month: str, *, projected=None, projected_scopes=()) -> dict | None:
    """Verify current month-end positions against immutable valuation receipts."""
    from modules.accounting.fx_bank_posting import is_statement_byn_cash

    first, last = _month_bounds(month)
    policies = (await session.scalars(select(Policy).where(
        Policy.organization_id == org_id, Policy.effective_from <= last,
    ).order_by(Policy.effective_from.desc(), Policy.id.desc()))).all()
    policy = next((row for row in policies if row.effective_from <= first), None)
    settings = policy.currency_revaluation if policy else None
    advance = settings.get("customer_advance_account") if settings else None
    if advance and any(advance in (older.currency_revaluation or {}).get("monetary_accounts", ())
                       for older in policies if older.effective_from < policy.effective_from):
        try:
            needs_review = await _has_old_monetary_balance(session, org_id, advance, last, projected)
        except service.AccountingError:
            needs_review = True
        if needs_review:
            return {"blocker": f"Сверьте прежние валютные расчёты по счёту {advance}: он теперь используется для авансов."}
    active_versions = [row for row in policies if row.effective_from > first]
    configured = set(settings["monetary_accounts"]) if settings else set()
    considered = configured.union(*(row.currency_revaluation["monetary_accounts"]
                                   for row in active_versions if row.currency_revaluation))
    rows = (await session.execute(select(Entry, Line).join(Line, Line.entry_id == Entry.id).where(
        Entry.organization_id == org_id, Entry.posting_date <= last,
        Line.currency != "BYN", or_(Line.cash.is_(True), Line.account_code.in_(considered)),
    ).order_by(Entry.id, Line.id))).all()
    if not rows:
        return None
    balances = {}
    sources = {"cash": [], "noncash": []}
    for entry, line in rows:
        scope = "cash" if line.cash else "noncash"
        if scope == "noncash" and line.dimensions.get("settlement_document", "").startswith(
            service.FOREIGN_CUSTOMER_ADVANCE_PREFIX
        ):
            return {"blocker": "Счёт валютных авансов покупателей включён в список переоцениваемых счетов."}
        key = (line.account_code, _canonical(line.dimensions), line.currency)
        if line.original_amount is None:
            return {"blocker": "В валютной позиции не сохранена сумма в исходной валюте."}
        bucket = balances.setdefault(key, {"scope": scope, "original": Decimal("0"),
                                          "book": Decimal("0"), "line_ids": []})
        if bucket["scope"] != scope:
            return {"blocker": "Сверьте историю признака денежных средств валютного счёта."}
        sign = 1 if line.side == "debit" else -1
        bucket["original"] += sign * line.original_amount
        bucket["book"] += sign * line.amount
        bucket["line_ids"].append(line.id)
        if line.account_code in configured:
            sources[scope].append(_source_fact(entry, line))

    attribution = {}
    try:
        valuations = await _prior_valuations(session, org_id, last, balances,
                                             {entry.id for entry, _ in rows}, attribution)
    except service.AccountingError:
        return {"blocker": "Сверьте историю валютных переоценок и связанные проводки."}
    if projected:
        for key, bucket in balances.items():
            bucket["book"] += projected.get(key, Decimal("0"))
    open_positions = {key: bucket for key, bucket in balances.items() if bucket["original"] or bucket["book"]}
    if not open_positions:
        return None
    cash_positions = {key[:2] for key, bucket in open_positions.items() if bucket["scope"] == "cash"}
    if cash_positions:
        byn_cash = (await session.execute(select(Entry, Line).join(Line, Entry.id == Line.entry_id).where(
            Entry.organization_id == org_id, Entry.posting_date <= last,
            Line.cash.is_(True), Line.currency == "BYN",
            Line.account_code.in_({position[0] for position in cash_positions}),
        ))).all()
        for entry, line in byn_cash:
            if (line.id not in attribution and (line.account_code, _canonical(line.dimensions)) in cash_positions
                    and not await is_statement_byn_cash(session, entry, line)):
                return {"blocker": "Сверьте движение в BYN на валютном денежном счёте за этот период."}
    if (not settings or any(key[0] not in configured for key in open_positions)
            or not policy.normative_verified
            or any(row.currency_revaluation != settings or not row.normative_verified for row in active_versions)):
        return {"blocker": "Сверьте валютные счета и версию учётной политики за весь месяц."}

    expected_settings = CurrencyRevaluationPolicyInput.model_validate(settings).model_dump(mode="json")
    known_receipts = {row.id: row for row in await session.scalars(select(FxRevaluationReceipt).where(
        FxRevaluationReceipt.organization_id == org_id, FxRevaluationReceipt.month <= month,
    ).order_by(FxRevaluationReceipt.source_version.desc()))}
    scope_by_id = {receipt.id: receipt.command.get("scope", "noncash") for receipt in known_receipts.values()}
    verified = {}
    missing = []
    first_missing = None
    for scope, name in (("cash", "денежных средств"), ("noncash", "расчётов")):
        positions = {key: bucket for key, bucket in open_positions.items() if bucket["scope"] == scope}
        if not positions:
            continue
        receipt = next((row for row in known_receipts.values()
                        if row.month == month and scope_by_id[row.id] == scope
                        and row.command.get("posting_date") == last.isoformat()), None)
        blocker = {"blocker": f"Подтвердите актуальную переоценку {name} на {last:%d.%m.%Y}."}
        if receipt is None:
            if first_missing is None:
                first_missing = blocker
            missing.append({"scope": scope, "currencies": sorted({row["currency"] for row in sources[scope]})})
            continue
        if scope in projected_scopes:
            # A prior planned posting changes the history bound to this receipt even if amounts net to zero.
            return blocker
        basis = receipt.snapshot.get("basis", {})
        if (receipt.digest != _receipt_digest(receipt) or receipt.command_digest != _digest(receipt.command)
                or receipt.snapshot.get("basis_digest") != _digest(basis)
                or receipt.snapshot.get("digest") != receipt.command.get("digest")
                or receipt.snapshot.get("entry_id") != receipt.entry_id
                or basis.get("organization_id") != org_id or basis.get("month") != month
                or basis.get("policy_id") != receipt.command.get("policy_id")
                or basis.get("policy_settings") != expected_settings
                or basis.get("source_lines") != sources[scope]):
            return blocker
        scope_history = [row for row in valuations if scope_by_id.get(row["receipt_id"]) == scope]
        if receipt.entry_id is None:
            if (basis.get("posting") is not None or basis.get("adjustments")
                    or receipt.snapshot["digest"] != _digest({"basis": receipt.snapshot["basis_digest"], "posting": None})):
                return blocker
        elif not any(row["receipt_id"] == receipt.id for row in scope_history):
            return blocker
        before_receipt = [row for row in scope_history if row["receipt_id"] != receipt.id]
        recorded_before = [row for row in basis.get("prior_valuations", [])
                           if scope_by_id.get(row["receipt_id"]) == scope]
        if recorded_before != before_receipt:
            return blocker
        rates = _rate_map([FxRateInput.model_validate(row) for row in receipt.command["rates"]], last, last)
        if basis.get("rates") != [rates[code].model_dump(mode="json") for code in sorted(rates)]:
            return blocker
        for (_, _, currency), bucket in positions.items():
            rate = rates.get(currency)
            if (rate is None or rate.rate_date != last
                    or bucket["book"] != _converted(bucket["original"], rate.rate, rate.rate_scale)):
                return blocker
        verified[scope] = {"receipt_id": receipt.id, "receipt_digest": receipt.digest, "entry_id": receipt.entry_id}
    if first_missing is not None:
        return {**first_missing, "as_of": last.isoformat(), "missing": missing}
    return {"as_of": last.isoformat(), "receipts": verified}


def _position_key(row):
    return row["account"], _canonical(row["dimensions"]), row["currency"]


def accumulate_adjustments(projected, adjustments):
    for row in adjustments:
        projected[_position_key(row)] += Decimal(row["delta"])


def adjustment_effects(plan):
    return [{name: value for name, value in row.items() if name != "line_ids"} for row in plan["adjustments"]]


async def _fixed_movement_evidence(session, org_id, entry, line, *, automatic_bank_accounts=None):
    from modules.accounting import fx_bank_posting
    from modules.accounting.closing_commands import actual_posting

    if (entry.opening or entry.correction_of is not None or not line.cash or line.original_amount is None
            or line.rate_date != entry.operation_date or not line.rate_source
            or line.cash_activity not in {"operating", "investing", "financing"}):
        raise service.AccountingError(f"Later cash entry {entry.id} on {entry.posting_date} requires individual reconciliation")
    if entry.rule_version == service.FOREIGN_BANK_RULE:
        receipt = await fx_bank_posting.authenticated_receipt(session, entry)
        if automatic_bank_accounts is not None:
            await fx_bank_posting.require_automatic_cash_movement(
                session, receipt, line, automatic_bank_accounts.get(entry.id),
            )
        return {"statement_transaction_id": receipt.source_transaction_id, "statement_digest": receipt.source_digest,
                "bank_receipt_id": receipt.entry_id, "bank_receipt_digest": receipt.basis_digest}
    evidence = (await session.execute(select(ManualDocument, ManualDocumentRevision).join(
        ManualDocumentRevision, (ManualDocumentRevision.document_id == ManualDocument.id)
        & (ManualDocumentRevision.version == ManualDocument.version),
    ).where(ManualDocument.organization_id == org_id, ManualDocument.entry_id == entry.id))).one_or_none()
    if entry.operation != "manual" or entry.rule_version != "manual-v1" or evidence is None:
        raise service.AccountingError(f"Later cash entry {entry.id} on {entry.posting_date} requires individual reconciliation")
    document, revision = evidence
    try:
        reviewed = PostingInput.model_validate(revision.posting)
        posting = await actual_posting(session, entry)
    except ValidationError as exc:
        raise service.AccountingError(f"Сверьте данные позднего валютного документа № {document.id}.") from exc
    if (document.post_digest != entry.digest or revision.digest != entry.digest
            or service.digest(reviewed) != entry.digest or posting != reviewed
            or len(posting.lines) != 2 or sum(bool(item.cash_activity) for item in posting.lines) != 1):
        raise service.AccountingError(
            f"Later cash entry {entry.id} on {entry.posting_date} lacks a verified fixed-rate document"
        )
    return {"document_id": document.id, "document_version": document.version, "document_digest": revision.digest}


async def _project_fixed_movements(session, org_id, balances, rates, movements, valuation_effects, *,
                                   automatic_bank_accounts=None):
    """Verify the posted documentary source and recalculate carrying balances after the cutoff."""
    positions = {
        key: (bucket["original"], _converted(bucket["original"], rates[key[2]].rate, rates[key[2]].rate_scale))
        for key, bucket in balances.items()
    }
    pending = iter(sorted(valuation_effects.items()))
    checkpoint = next(pending, None)

    def apply_valuation(on, effects):
        for key, delta in effects.items():
            if key not in positions:
                continue
            original, book = positions[key]
            book += delta
            if book < 0 or (original == 0 and book != 0):
                raise service.AccountingError(f"Later cash position on {on} needs settlement reconciliation")
            positions[key] = original, book

    projection = []
    for entry, line, key in movements:
        while checkpoint is not None and checkpoint[0] < entry.posting_date:
            apply_valuation(*checkpoint)
            checkpoint = next(pending, None)
        evidence = await _fixed_movement_evidence(
            session, org_id, entry, line, automatic_bank_accounts=automatic_bank_accounts,
        )
        original, book = positions[key]
        sign = 1 if line.side == "debit" else -1
        original += sign * line.original_amount
        book += sign * line.amount
        if original < 0 or book < 0 or (original == 0 and book != 0):
            raise service.AccountingError(
                f"Later cash entry {entry.id} on {entry.posting_date} needs settlement reconciliation"
            )
        positions[key] = original, book
        projection.append({
            **_source_fact(entry, line), **evidence, "original_balance": format(original, "f"),
            "book_balance": format(book, "f"), "rate": format(line.rate, "f"), "rate_scale": line.rate_scale,
            "rate_date": line.rate_date.isoformat(), "rate_source": line.rate_source,
        })
    while checkpoint is not None:
        apply_valuation(*checkpoint)
        checkpoint = next(pending, None)
    return projection


async def _automatic_cash_projection(session, org_id, month, balances, rates, movements, monetary_accounts):
    if await session.scalar(select(Period.id).where(
        Period.organization_id == org_id, Period.month > month, Period.closed.is_(True),
    ).limit(1)) is not None:
        raise service.AccountingError("Сначала переоткройте более поздние закрытые месяцы для валютной сверки.")
    bank_advance_accounts = {}
    for entry, line, _ in movements:
        policy = await session.scalar(select(Policy).where(
            Policy.organization_id == org_id, Policy.effective_from <= entry.posting_date,
        ).order_by(Policy.effective_from.desc()).limit(1))
        later_settings = policy.currency_revaluation if policy is not None else None
        later_monetary = later_settings.get("monetary_accounts") if isinstance(later_settings, dict) else None
        if (policy is None or policy.id != entry.policy_id or not policy.normative_verified
                or not isinstance(later_monetary, list)):
            raise service.AccountingError(f"Сверьте учётную политику поздней валютной проводки № {entry.id}.")
        if entry.operation == "bank_settlement" and entry.rule_version == service.FOREIGN_BANK_RULE:
            if line.account_code not in later_monetary:
                raise service.AccountingError(f"Сверьте позднюю банковскую операцию № {entry.id}.")
            advance = later_settings.get("customer_advance_account")
            if isinstance(advance, str) and advance not in later_monetary:
                bank_advance_accounts[entry.id] = advance
            continue
        if entry.operation != "manual" or entry.rule_version != "manual-v1" or line.side != "debit":
            raise service.AccountingError(f"Сверьте позднюю валютную проводку № {entry.id} за {entry.posting_date:%d.%m.%Y}.")
        counterpart = await session.scalar(select(Line).where(Line.entry_id == entry.id, Line.id != line.id).limit(1))
        if (counterpart is None or counterpart.cash or counterpart.currency != "BYN"
                or counterpart.account_code in monetary_accounts or counterpart.account_code in later_monetary):
            raise service.AccountingError(f"Сверьте расчёты по поздней валютной проводке № {entry.id}.")
    projection = await _project_fixed_movements(session, org_id, balances, rates, movements, {},
                                                automatic_bank_accounts=bank_advance_accounts)
    result = {}
    for fact, (entry, _, _) in zip(projection, movements, strict=True):
        group = "later_bank_movements" if entry.rule_version == service.FOREIGN_BANK_RULE else "later_cash_inflows"
        result.setdefault(group, []).append({**fact, "policy_id": entry.policy_id})
    return result


async def _dependent_input(session, org_id, receipt, request_key, evidence):
    period = await session.scalar(select(Period).where(
        Period.organization_id == org_id, Period.month == receipt.month,
    ).execution_options(populate_existing=True))
    if period is None:
        raise service.AccountingError("Later cash valuation period is missing")
    return FxRevaluationInput(
        request_key=request_key, policy_id=receipt.command["policy_id"],
        posting_date=receipt.command["posting_date"], rates=receipt.command["rates"],
        expected_generation=period.generation, scope="cash", evidence=evidence,
    )


async def _plan_recalculations(session, org_id, data, balances, adjustments, receipts, later_effects):
    projected = defaultdict(Decimal)
    accumulate_adjustments(projected, adjustments)
    steps = []
    review = []
    for on, receipt in sorted(receipts.items()):
        link = {"parent_request_key": str(data.request_key), "source_receipt_id": receipt.id,
                "source_receipt_digest": receipt.digest}
        request_key = str(uuid5(data.request_key, f"cash-revaluation:{receipt.id}"))
        evidence = f"Cash correction {data.correction_reference}; recalculation of receipt {receipt.id}"
        child = await _dependent_input(session, org_id, receipt, request_key, evidence)
        plan = await _preview(session, org_id, receipt.month, child, recalculation=link, projected=projected)
        if (not plan["confirmation_available"]
                or plan["basis"]["policy_settings"] != receipt.snapshot["basis"]["policy_settings"]
                or any(_position_key(row) not in balances for row in plan["adjustments"])):
            raise service.AccountingError(f"Later cash valuation receipt {receipt.id} requires individual reconciliation")
        for row in plan["adjustments"]:
            key = _position_key(row)
            delta = Decimal(row["delta"])
            projected[key] += delta
            later_effects[on][key] += delta
        steps.append({
            **link, "request_key": request_key, "month": receipt.month, "posting_date": on.isoformat(),
            "evidence": evidence, "adjustments": adjustment_effects(plan),
            "source_lines_digest": _digest(plan["basis"]["source_lines"]),
        })
        review.append({
            "request_key": request_key, "posting_date": on.isoformat(),
            "source_receipt": {"id": receipt.id, "request_key": receipt.request_key, "digest": receipt.digest},
            "positions": plan["basis"]["reviewed_positions"],
        })
    return steps, review


async def preview(session, org_id: int, month: str, data: FxRevaluationInput, *, projected=None,
                  verify_later_cash=False) -> dict:
    """Build a deterministic, non-posting package for the selected month."""
    return await _preview(session, org_id, month, data, projected=projected,
                          verify_later_cash=verify_later_cash)


async def _preview(session, org_id, month, data, *, recalculation=None, projected=None,
                   verify_later_cash=False):
    from modules.accounting.fx_bank_posting import is_statement_byn_cash

    org = await service.lock_organization(session, org_id)
    first, last, policy, settings, accounts, monetary, gain, loss = await _policy(session, org_id, month, data)
    correction_reference = data.correction_reference
    if correction_reference is not None:
        if data.scope != "cash" or data.posting_date != last or correction_reference.strip() != correction_reference:
            raise service.AccountingError("Cash correction requires a reference and the last day of the selected month")
        if await session.scalar(select(Period.id).where(
            Period.organization_id == org_id, Period.month > month, Period.closed.is_(True),
        ).limit(1)) is not None:
            raise service.AccountingError("Reopen later closed periods before correcting cash valuation")
    period = await session.scalar(select(Period).where(
        Period.organization_id == org_id, Period.month == month,
    ).execution_options(populate_existing=True))
    if period and period.closed:
        raise service.AccountingError("Reopen the period before calculating an FX revaluation")
    rates = _rate_map(data.rates, last, data.posting_date)
    active = set((await session.scalars(select(Currency.code).where(
        Currency.code.in_(list(rates)), Currency.is_active.is_(True),
    ))).all())
    if active != set(rates):
        raise service.AccountingError(f"Unknown or inactive FX currency: {sorted(set(rates) - active)}")

    cash_scope = data.scope == "cash"
    account_map = {account.code: account for account in monetary if account.cash == cash_scope}
    if cash_scope and not account_map:
        raise service.AccountingError("Configure explicit cash accounts in the FX policy first")
    rows = (await session.execute(select(Entry, Line).join(Line, Line.entry_id == Entry.id).where(
        Entry.organization_id == org_id,
        Entry.posting_date <= data.posting_date,
        Line.account_code.in_(account_map),
        Line.currency != "BYN",
    ).order_by(Entry.id, Line.id))).all()
    balances: dict[tuple[str, str, str], dict] = {}
    source_lines = []
    for entry, line in rows:
        if not cash_scope and line.dimensions.get("settlement_document", "").startswith(
            service.FOREIGN_CUSTOMER_ADVANCE_PREFIX
        ):
            raise service.AccountingError("Foreign customer advance cannot be revalued as monetary debt")
        if line.original_amount is None:
            raise service.AccountingError("Foreign monetary history is missing its original amount")
        if line.currency not in rates:
            raise service.AccountingError(f"An explicit FX rate is required for {line.currency}")
        account = account_map.get(line.account_code)
        if account is None:
            raise service.AccountingError(f"Currency account {line.account_code} is not in the policy")
        if cash_scope and (not line.cash or set(line.dimensions) != set(account.required_dimensions)):
            raise service.AccountingError("Cash valuation requires exact cash-account analytics")
        key = (line.account_code, _canonical(line.dimensions), line.currency)
        bucket = balances.setdefault(key, {
            "account": line.account_code,
            "dimensions": line.dimensions,
            "currency": line.currency,
            "original": Decimal("0"),
            "book": Decimal("0"),
            "line_ids": [],
        })
        sign = 1 if line.side == "debit" else -1
        bucket["original"] += line.original_amount * sign
        bucket["book"] += line.amount * sign
        bucket["line_ids"].append(line.id)
        source_lines.append(_source_fact(entry, line))

    attribution = {} if cash_scope else None
    prior_valuations = await _prior_valuations(session, org_id, data.posting_date, balances,
                                              {entry.id for entry, _ in rows}, attribution)
    later_movements = []
    later_effects = defaultdict(lambda: defaultdict(Decimal))
    later_receipts = {}
    if cash_scope and balances:
        cash_keys = {key[:2] for key in balances}
        other_lines = (await session.execute(select(Entry, Line).join(
            Line, Line.entry_id == Entry.id,
        ).where(
            Entry.organization_id == org_id, Line.account_code.in_(account_map),
            (Line.currency == "BYN") | (Entry.posting_date > data.posting_date),
        ).order_by(Entry.posting_date, Entry.id, Line.id))).all()
        if recalculation is not None:
            other_lines = [(entry, line) for entry, line in other_lines if entry.posting_date <= data.posting_date]
        last_posting = max((entry.posting_date for entry, _ in other_lines), default=data.posting_date)
        later_attribution = (await valuation_currencies(session, org_id, last_posting)
                             if last_posting > data.posting_date else {})
        for entry, line in other_lines:
            position = (line.account_code, _canonical(line.dimensions))
            if position not in cash_keys:
                continue
            if (line.currency == "BYN" and line.id not in attribution and line.id not in later_attribution
                    and await is_statement_byn_cash(session, entry, line)):
                continue
            if entry.posting_date <= data.posting_date and line.id not in attribution:
                raise service.AccountingError("Cash position has an unsupported BYN movement")
            later_currency = later_attribution.get(line.id, line.currency)
            key = (*position, later_currency)
            if entry.posting_date > data.posting_date and (later_currency == "BYN" or key in balances):
                if correction_reference is None and not (verify_later_cash and line.currency != "BYN"):
                    raise service.AccountingError("Cash position has a later movement; review an explicit correction")
                if line.currency == "BYN":
                    if line.id not in later_attribution:
                        raise service.AccountingError(
                            f"Later cash entry {entry.id} on {entry.posting_date} requires individual reconciliation"
                        )
                    later_effects[entry.posting_date][key] += line.amount if line.side == "debit" else -line.amount
                else:
                    later_movements.append((entry, line, key))
        if recalculation is None:
            confirmations = (await session.scalars(select(FxRevaluationReceipt).where(
                FxRevaluationReceipt.organization_id == org_id, FxRevaluationReceipt.month >= month,
            ).order_by(FxRevaluationReceipt.source_version.desc()))).all()
            for receipt in confirmations:
                if (receipt.command.get("scope") != "cash"
                        or receipt.command.get("posting_date", "") <= data.posting_date.isoformat()):
                    continue
                if (receipt.digest != _receipt_digest(receipt) or receipt.command_digest != _digest(receipt.command)
                        or receipt.snapshot["basis_digest"] != _digest(receipt.snapshot["basis"])):
                    raise service.AccountingError("Later cash valuation receipt is damaged")
                if any(_position_key(row) in balances for row in receipt.snapshot["basis"]["source_lines"]):
                    if correction_reference is None:
                        raise service.AccountingError("Cash position has a later valuation; review an explicit correction")
                    later_receipts.setdefault(date.fromisoformat(receipt.command["posting_date"]), receipt)
            if set(later_effects) - later_receipts.keys():
                raise service.AccountingError("Later cash revaluation has no matching date and position in its receipt")
    later_cash = (await _automatic_cash_projection(session, org_id, month, balances, rates,
                  later_movements, set(settings.monetary_accounts))
                  if verify_later_cash and correction_reference is None and later_movements else {})
    posting_lines: list[LineInput] = []
    adjustments = []
    reviewed_positions = []
    for key in sorted(balances):
        bucket = balances[key]
        rate = rates[bucket["currency"]]
        if cash_scope and rate.rate_date != data.posting_date:
            raise service.AccountingError("Cash valuation requires a documented rate for the posting date")
        desired = _converted(bucket["original"], rate.rate, rate.rate_scale)
        book = bucket["book"] + (projected.get(key, Decimal("0")) if projected is not None else Decimal("0"))
        delta = desired - book
        if correction_reference is not None or recalculation is not None:
            reviewed_positions.append({
                "account": bucket["account"], "dimensions": bucket["dimensions"], "currency": bucket["currency"],
                "original_balance": format(bucket["original"], "f"), "book_balance": format(book, ".2f"),
                "revalued_balance": format(desired, ".2f"), "delta": format(delta, ".2f"),
                "rate": rate.model_dump(mode="json"),
            })
        if delta == 0:
            continue
        account = account_map[bucket["account"]]
        counterpart, counterpart_side = _counterpart(delta, gain, loss)
        monetary_side = _side(delta)
        amount = abs(delta)
        posting_lines.extend([
            LineInput(account=account.code, side=monetary_side, amount=amount,
                      dimensions=bucket["dimensions"]),
            LineInput(account=counterpart.code, side=counterpart_side, amount=amount,
                      dimensions=(settings.gain_dimensions if counterpart is gain else settings.loss_dimensions)),
        ])
        adjustments.append({
            "account": account.code, "dimensions": bucket["dimensions"], "currency": bucket["currency"],
            "original_balance": format(bucket["original"], "f"), "book_balance": format(book, "f"),
            "revalued_balance": format(desired, "f"), "delta": format(delta, "f"),
            "line_ids": bucket["line_ids"], "rate": rate.model_dump(mode="json"),
            "counterpart": counterpart.code, "monetary_side": monetary_side,
            "counterpart_side": counterpart_side,
        })

    previous = await session.scalar(select(FxRevaluationReceipt).where(
        FxRevaluationReceipt.organization_id == org_id, FxRevaluationReceipt.month == month,
    ).order_by(FxRevaluationReceipt.source_version.desc()).limit(1))
    source_version = (previous.source_version + 1) if previous else 1
    source = f"accounting:fx-revaluation:{org_id}:{month}"
    if recalculation is not None:
        source = f"{source}:cash-recalculation:{data.posting_date}"
    correction_of = await session.scalar(select(Entry.id).where(
        Entry.organization_id == org_id, Entry.source == source, Entry.operation == "fx_revaluation",
    ).order_by(Entry.source_version.desc()).limit(1))
    posting = PostingInput(
        source=source, source_version=source_version,
        operation="fx_revaluation", document_date=data.posting_date, operation_date=data.posting_date,
        posting_date=data.posting_date, policy_id=policy.id,
        rule_version="fx-cash-revaluation-v1" if cash_scope else "fx-revaluation-v4",
        explanation=(data.evidence if recalculation is not None else
                     f"FX cash correction for {month}, source document {correction_reference}"
                     if correction_reference is not None else f"FX revaluation for {month}: reviewed documented rates"),
        lines=posting_lines,
        correction_of=correction_of,
    ) if posting_lines else None
    if posting is not None:
        await service.validate_posting(session, org_id, posting, fx_revaluation=True)
    basis = {
        "organization_id": org_id, "month": month, "first": first.isoformat(), "last": last.isoformat(),
        "policy_id": policy.id, "policy_reference": policy.reference,
        "policy_settings": settings.model_dump(mode="json"), "period_generation": period.generation if period else 0,
        "organization_generation": org.generation, "source_version": source_version,
        "correction_of": correction_of, "rates": [rates[key].model_dump(mode="json") for key in sorted(rates)],
        "source_lines": source_lines, "prior_valuations": prior_valuations, "adjustments": adjustments,
        "posting": posting.model_dump(mode="json") if posting else None,
        "evidence": data.evidence,
    }
    if cash_scope:
        basis["scope"] = data.scope
    basis.update(later_cash)
    if recalculation is not None:
        basis["recalculation"] = recalculation
        basis["reviewed_positions"] = reviewed_positions
    if correction_reference is not None:
        steps, review = await _plan_recalculations(
            session, org_id, data, balances, adjustments, later_receipts, later_effects,
        )
        basis["correction"] = {
            "reference": correction_reference,
            "later_cash_projection": await _project_fixed_movements(
                session, org_id, balances, rates, later_movements, later_effects,
            ),
            "review": {"positions": reviewed_positions, "later_revaluations": review},
        }
        if steps:
            basis["correction"]["later_revaluations"] = steps
    basis_digest = _digest(basis)
    return {
        "organization_id": org_id, "month": month, "policy_id": policy.id,
        "period_generation": basis["period_generation"], "source_version": source_version,
        "basis_digest": basis_digest, "source_line_count": len(source_lines),
        "adjustments": adjustments, "posting_document": posting.model_dump(mode="json") if posting else None,
        "digest": service.digest(posting) if posting else _digest({"basis": basis_digest, "posting": None}),
        "status": "preview_only", "confirmation_available": bool(policy.normative_verified),
        "normative_verified": policy.normative_verified, "statutory_certified": False,
        "basis": basis,
    }


def serialize(row: FxRevaluationReceipt) -> dict:
    return {
        "id": row.id, "organization_id": row.organization_id, "request_key": row.request_key,
        "month": row.month, "source_version": row.source_version, "command": row.command,
        "command_digest": row.command_digest, "snapshot": row.snapshot, "digest": row.digest,
        "entry_id": row.entry_id, "actor": row.actor, "created_at": row.created_at,
        "status": "recorded", "statutory_certified": False,
    }


def _receipt_digest(row: FxRevaluationReceipt) -> str:
    return _digest({
        "organization_id": row.organization_id, "request_key": row.request_key,
        "kind": "fx_revaluation", "month": row.month, "source_version": row.source_version,
        "command": row.command,
        "command_digest": row.command_digest, "snapshot": row.snapshot, "entry_id": row.entry_id,
        "actor": row.actor,
    })


async def confirm(session, org_id: int, month: str, data: FxRevaluationConfirmInput,
                 actor: str, event_bus=None, *, verify_later_cash=False):
    await service.lock_organization(session, org_id)
    command = _confirmation_command(month, data)
    command_digest = _digest(command)
    existing = await session.scalar(select(FxRevaluationReceipt).where(
        FxRevaluationReceipt.organization_id == org_id,
        FxRevaluationReceipt.request_key == str(data.request_key),
    ))
    if existing is not None:
        if existing.command_digest != command_digest or existing.snapshot.get("digest") != data.digest:
            raise service.AccountingError("FX revaluation request key was reused with different content")
        return existing
    plan = await preview(session, org_id, month, data, verify_later_cash=verify_later_cash)
    if plan["basis_digest"] != data.basis_digest or plan["digest"] != data.digest:
        raise service.AccountingError("FX revaluation basis changed; review it again")
    steps = plan["basis"].get("correction", {}).get("later_revaluations", [])
    if not steps:
        return await _record(session, org_id, month, data, actor, event_bus, plan)
    async with session.begin_nested():
        receipt = await _record(session, org_id, month, data, actor, event_bus, plan)
        review = plan["basis"]["correction"]["review"]["later_revaluations"]
        for step, checkpoint in zip(steps, review, strict=True):
            await _record_dependent(session, org_id, step, checkpoint, actor, event_bus)
    return receipt


def _confirmation_command(month, data):
    return {"month": month, **data.model_dump(
        mode="json", exclude={"scope"} if data.scope == "noncash" else None,
    )}


async def _record_dependent(session, org_id, step, checkpoint, actor, event_bus):
    receipt = await session.get(FxRevaluationReceipt, step["source_receipt_id"])
    if receipt is None or receipt.organization_id != org_id or receipt.digest != step["source_receipt_digest"]:
        raise service.AccountingError("Dependent cash valuation receipt changed")
    data = await _dependent_input(session, org_id, receipt, step["request_key"], step["evidence"])
    link = {key: step[key] for key in ("parent_request_key", "source_receipt_id", "source_receipt_digest")}
    plan = await _preview(session, org_id, receipt.month, data, recalculation=link)
    if (adjustment_effects(plan) != step["adjustments"]
            or plan["basis"]["reviewed_positions"] != checkpoint["positions"]
            or _digest(plan["basis"]["source_lines"]) != step["source_lines_digest"]):
        raise service.AccountingError("Dependent cash valuation basis changed; review it again")
    confirmation = FxRevaluationConfirmInput(
        **data.model_dump(), basis_digest=plan["basis_digest"], digest=plan["digest"],
    )
    return await _record(session, org_id, receipt.month, confirmation, actor, event_bus, plan)


async def _record(session, org_id, month, data, actor, event_bus, plan):
    if not plan["confirmation_available"]:
        raise service.AccountingError(
            "FX revaluation requires a normatively verified policy before confirmation"
        )
    period = await service.period_for(session, org_id, month)
    if period.generation != data.expected_generation:
        raise service.AccountingError("FX revaluation data changed after review; calculate it again")
    entry = None
    if plan["posting_document"] is not None:
        entry = await service.post(session, org_id, PostingInput.model_validate(plan["posting_document"]),
                                   actor, event_bus, fx_revaluation=True)
    snapshot = {**plan, "confirmation": {"actor": actor, "evidence": data.evidence},
                "posted": entry is not None, "entry_id": entry.id if entry else None}
    command = _confirmation_command(month, data)
    row = FxRevaluationReceipt(
        organization_id=org_id, request_key=str(data.request_key), month=month,
        source_version=plan["source_version"], command=command, command_digest=_digest(command),
        snapshot=snapshot, digest="", entry_id=entry.id if entry else None, actor=actor,
    )
    row.digest = _receipt_digest(row)
    session.add(row)
    await session.flush()
    service.audit(session, org_id, actor, "fx_revaluation_recorded", {
        "receipt_id": row.id, "month": month, "entry_id": row.entry_id, "digest": row.digest,
    })
    return row
