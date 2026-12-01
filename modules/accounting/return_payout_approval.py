"""Approval of an exact customer return credit before recording bank payments."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field
from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    cast,
    func,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, aliased, mapped_column

from core.db.base import Base
from core.services.auth import (
    EffectiveIdentityLookupError,
    get_current_user,
    resolve_effective_dev_user,
    resolve_effective_oidc_user,
)
from core.services.config import get_settings
from modules.accounting import service
from modules.accounting.models import BankImportReceipt, Entry
from modules.accounting.routes import member
from modules.accounting.schemas import Input, Money
from modules.accounting.shipment_return_posting import (
    ShipmentReturnAccountingReceipt,
    _digest,
    _saved_record,
)


class ReturnPayoutRequest(Base):
    __tablename__ = "return_payout_request"
    __table_args__ = (
        UniqueConstraint("organization_id", "request_key", name="uq_return_payout_org_request_key"),
        Index("uq_return_payout_active_receipt", "receipt_id", unique=True,
              postgresql_where=text("state IN ('pending', 'approved')"),
              sqlite_where=text("state IN ('pending', 'approved')")),
        Index("uq_return_payout_active_advance", "advance_entry_id", unique=True,
              postgresql_where=text("advance_entry_id IS NOT NULL AND state IN ('pending','approved')"),
              sqlite_where=text("advance_entry_id IS NOT NULL AND state IN ('pending','approved')")),
        CheckConstraint("(receipt_id IS NULL) <> (advance_entry_id IS NULL)", name="return_payout_exactly_one_source"),
        CheckConstraint("amount > 0 AND length(reason) > 0 AND length(request_digest) = 64 "
                        "AND length(receipt_digest) = 64", name="return_payout_request_facts"),
        CheckConstraint("(state = 'pending' AND director IS NULL AND decided_at IS NULL "
                        "AND decision_reason IS NULL AND last_payment_entry_id IS NULL) OR "
                        "(state IN ('approved', 'rejected', 'fulfilled') AND director IS NOT NULL "
                        "AND director <> requester AND decided_at IS NOT NULL AND decision_reason IS NOT NULL "
                        "AND (last_payment_entry_id IS NOT NULL) = (state = 'fulfilled'))",
                        name="return_payout_request_state"),
        {"schema": "accounting"},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("accounting.organization.id", ondelete="RESTRICT"))
    receipt_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounting.shipment_return_accounting_receipt.id", ondelete="RESTRICT"), index=True,
    )
    advance_entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounting.bank_import_receipt.entry_id", ondelete="RESTRICT", name="fk_return_payout_advance_entry"),
    )
    receipt_digest: Mapped[str] = mapped_column(String(64))
    request_key: Mapped[str] = mapped_column(String(36))
    request_digest: Mapped[str] = mapped_column(String(64))
    amount: Mapped[Decimal] = mapped_column(Numeric(20, 2))
    reason: Mapped[str] = mapped_column(String(1000))
    requester: Mapped[str] = mapped_column(String(200))
    state: Mapped[str] = mapped_column(String(16), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    director: Mapped[str | None] = mapped_column(String(200))
    decision_reason: Mapped[str | None] = mapped_column(String(1000))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_payment_entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounting.bank_import_receipt.entry_id", ondelete="RESTRICT"),
    )


class PayoutRequestInput(Input):
    request_key: UUID
    amount: Money = Field(gt=0)
    currency: Literal["BYN", "USD", "EUR"] | None = None
    reason: str = Field(min_length=1, max_length=1000)


class PayoutDecisionInput(Input):
    decision: Literal["approved", "rejected"]
    expected_request_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    reason: str = Field(min_length=1, max_length=1000)


router = APIRouter(tags=["Заявки на выплату по возврату товара"])
PATH = "/organizations/{org_id}/customer-return-accounting/{receipt_id}/payout-requests"
ADVANCE_PATH = "/organizations/{org_id}/fx-customer-advances/{advance_entry_id}/payout-requests"


async def _return_credit(session, org_id, receipt_id, *, for_update=False):
    source = select(ShipmentReturnAccountingReceipt).where(
        ShipmentReturnAccountingReceipt.organization_id == org_id, ShipmentReturnAccountingReceipt.id == receipt_id,
    )
    receipt = await session.scalar(source.with_for_update() if for_update else source)
    if receipt is None:
        raise HTTPException(404, "Квитанция возврата не найдена.")
    saved = await _saved_record(session, receipt)
    credit = saved.get("return_credit") or saved.get("foreign_return_credit")
    if credit is None:
        raise service.AccountingError("По этому возврату нет суммы к выплате покупателю.")
    if "currency" in credit:
        ready = session.get_bind().dialect.name == "postgresql" and await session.scalar(text("""
            SELECT to_regprocedure('accounting.return_payout_request_limit(json)') IS NOT NULL AND EXISTS (
                SELECT 1 FROM pg_trigger WHERE tgrelid = 'accounting.return_payout_request'::regclass
                    AND tgname = 'protect_return_payout_request' AND tgenabled IN ('O', 'A'))
        """))
        if not ready:
            raise HTTPException(503, "Для валютной заявки нужна защита миграции 0249.")
    return receipt, credit


async def _credit_remaining(session, org_id, credit):
    if "currency" in credit:
        from modules.accounting.fx_settlement_preview import read_position

        nominal, *_ = await read_position(session, org_id, date.max, credit["account"],
                                         credit["dimensions"], credit["currency"])
        remaining = -nominal
        if "advance_entry_id" in credit:
            if remaining < 0:
                raise service.AccountingError("Сверьте остаток валютного аванса покупателя.")
            paid, _, _ = await _advance_paid(session, org_id, credit["advance_entry_id"])
            split = BankImportReceipt.snapshot["foreign_settlement"]["excess_advance"]
            payment = aliased(BankImportReceipt)
            prior = select(func.coalesce(func.sum(payment.amount), 0)).where(
                payment.organization_id == org_id,
                payment.snapshot["foreign_settlement"]["advance_payout"]["approval"]["request_id"].as_integer()
                == ReturnPayoutRequest.id,
            ).correlate(ReturnPayoutRequest).scalar_subquery()
            others = await session.scalar(select(func.sum(ReturnPayoutRequest.amount - prior)).join(
                BankImportReceipt, BankImportReceipt.entry_id == ReturnPayoutRequest.advance_entry_id,
            ).where(
                ReturnPayoutRequest.organization_id == org_id, BankImportReceipt.organization_id == org_id,
                ReturnPayoutRequest.advance_entry_id != credit["advance_entry_id"],
                ReturnPayoutRequest.state.in_(("pending", "approved")),
                cast(split["advance_dimensions"], JSONB) == credit["dimensions"],
                split["advance_account"].as_string() == credit["account"], split["currency"].as_string() == credit["currency"],
            )) or Decimal("0")
            return max(Decimal("0"), min(Decimal(credit["amount_original"]) - paid, remaining - others))
        if not 0 <= remaining <= Decimal(credit["amount_original"]):
            raise service.AccountingError("Сверьте остаток валютного обязательства по возврату.")
        return remaining

    from modules.accounting.return_credit_bank import _prior_payouts

    paid, _, _ = await _prior_payouts(session, org_id, credit["invoice_id"],
                                    credit_reference=credit["dimensions"]["settlement_document"])
    return Decimal(credit["amount_byn"]) - paid


async def advance_approval_schema_ready(session):
    return session.get_bind().dialect.name == "postgresql" and await session.scalar(text("""
        SELECT CASE WHEN to_regclass('accounting.return_payout_request') IS NULL THEN false ELSE
          to_regprocedure('accounting.verify_advance_payout_request(accounting.return_payout_request)') IS NOT NULL
          AND EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid=to_regclass('accounting.return_payout_request')
              AND tgname='protect_return_payout_request' AND tgenabled IN ('O','A')) END
    """))


async def advance_payment_schema_ready(session):
    return await advance_approval_schema_ready(session) and await session.scalar(text("""
        SELECT to_regprocedure('accounting.verify_fx_advance_payment(accounting.bank_import_receipt,accounting.entry,
            finance.bank_transaction,accounting.line,jsonb,jsonb)') IS NOT NULL
          AND (SELECT count(*) FROM pg_trigger WHERE tgenabled IN ('O','A') AND (
              (tgrelid='accounting.bank_import_receipt'::regclass AND tgname IN
                   ('guard_bank_import_receipt','verify_return_payout_commit'))
              OR (tgrelid='accounting.line'::regclass AND tgname='require_foreign_customer_advance_receipt')
              OR (tgrelid='accounting.entry'::regclass AND tgname='require_foreign_bank_posting_receipt')
          ))=4
    """))


async def _advance_credit(session, org_id, entry_id):
    from modules.accounting import fx_bank_posting

    if not await advance_approval_schema_ready(session):
        raise HTTPException(503, "Для заявки на возврат аванса нужна защита миграции 0291.")
    await service.lock_organization(session, org_id)
    entry = await session.get(Entry, entry_id)
    if entry is None or entry.organization_id != org_id or entry.rule_version != fx_bank_posting.RULE:
        raise HTTPException(404, "Квитанция поступления аванса не найдена.")
    receipt = await fx_bank_posting.authenticated_receipt(session, entry)
    split = receipt.snapshot["foreign_settlement"].get("excess_advance")
    if not split:
        raise HTTPException(404, "В этой квитанции нет аванса из валютной переплаты.")
    return receipt, {"advance_entry_id": entry_id, "account": split["advance_account"],
                     "dimensions": split["advance_dimensions"], "currency": split["currency"],
                     "amount_original": split["advance_original"], "amount_byn": split["advance_byn"]}


async def _active_request(session, org_id, receipt_id, *, advance=False):
    field = ReturnPayoutRequest.advance_entry_id if advance else ReturnPayoutRequest.receipt_id
    return await session.scalar(select(ReturnPayoutRequest).where(
        ReturnPayoutRequest.organization_id == org_id, field == receipt_id,
        ReturnPayoutRequest.state.in_(("pending", "approved")),
    ).with_for_update())


def _amount_key(currency):
    return "amount_byn" if currency == "BYN" else "amount_original"


def _anchor(row):
    if row.advance_entry_id is not None:
        return {"advance_entry_id": row.advance_entry_id}
    return {"receipt_id": row.receipt_id}


def _request_digest(row, currency="BYN"):
    return _digest({"organization_id": row.organization_id, **_anchor(row),
                    "receipt_digest": row.receipt_digest, "request_key": row.request_key,
                    _amount_key(currency): format(row.amount, ".2f"), "reason": row.reason, "requester": row.requester,
                    **({"currency": currency} if currency != "BYN" else {})})


def _approval_digest(row):
    return _digest({"request_id": row.id, "request_digest": row.request_digest, "director": row.director,
                    "reason": row.decision_reason, "decision": "approved"})


async def _payments(session, row, currency="BYN"):
    advance = row.advance_entry_id is not None
    proof = BankImportReceipt.snapshot
    payout_proof = proof["foreign_settlement"]["advance_payout"] if advance else proof["return_payout"]
    payments = (await session.execute(select(BankImportReceipt, Entry).join(Entry, Entry.id == BankImportReceipt.entry_id).where(
        BankImportReceipt.organization_id == row.organization_id,
        payout_proof["approval"]["request_id"].as_integer() == row.id,
    ).order_by(Entry.id))).all()
    total = Decimal("0")
    entry_ids = []
    for payment, entry in payments:
        payout = payment.snapshot["foreign_settlement"]["advance_payout"] if advance else payment.snapshot["return_payout"]
        expected_anchor = (payout["advance_entry_id"], payout["advance_digest"]) if advance else (
            payout["return_receipt_id"], payout["return_digest"],
        )
        if (entry.organization_id != row.organization_id or entry.digest != payment.digest
                or expected_anchor != (row.advance_entry_id or row.receipt_id, row.receipt_digest)
                or payout["approval"]["digest"] != _approval_digest(row)
                or payout.get("currency", "BYN") != currency or Decimal(payout[_amount_key(currency)]) != payment.amount):
            raise service.AccountingError("Банковская запись не совпадает с одобренной заявкой.")
        total += payment.amount
        entry_ids.append(entry.id)
    if (total > row.amount or (row.state == "fulfilled" and (total != row.amount or row.last_payment_entry_id not in entry_ids))):
        raise service.AccountingError("Сумма выплат не совпадает с одобренной заявкой.")
    return total, entry_ids


def _utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


async def _read(session, row, currency):
    if row.request_digest != _request_digest(row, currency):
        raise service.AccountingError("Основание заявки на возврат изменилось.")
    paid, entries = await _payments(session, row, currency)
    state = "partially_paid" if row.state == "approved" and paid else row.state
    return {"id": row.id, **_anchor(row), "request_key": row.request_key,
            "request_digest": row.request_digest, "state": state, **_amounts(currency, row.amount, row.amount - paid, paid),
            "reason": row.reason, "requester": row.requester, "created_at": _utc(row.created_at),
            "director": row.director, "decided_at": _utc(row.decided_at), "decision_reason": row.decision_reason,
            "payment_entry_ids": entries}


def _amounts(currency, amount, remaining, paid=None):
    if currency == "BYN":
        return {"amount_byn": format(amount, ".2f"), "remaining_byn": format(remaining, ".2f"),
                **({"paid_byn": format(paid, ".2f")} if paid is not None else {})}
    return {"currency": currency, "amount_original": format(amount, ".2f"),
            "remaining_original": format(remaining, ".2f"),
            **({"paid_original": format(paid, ".2f")} if paid is not None else {})}


@router.get(PATH)
async def payout_requests(org_id: int, receipt_id: int, ctx=Depends(member), user=Depends(get_current_user)):
    return await _requests(org_id, receipt_id, ctx, user)


@router.get(ADVANCE_PATH)
async def advance_payout_requests(org_id: int, advance_entry_id: int, ctx=Depends(member), user=Depends(get_current_user)):
    return await _requests(org_id, advance_entry_id, ctx, user, advance=True)


async def _requests(org_id, receipt_id, ctx, user, *, advance=False):
    session, actor, book_role = ctx
    if advance:
        _, credit = await _advance_credit(session, org_id, receipt_id)
    else:
        _, credit = await _return_credit(session, org_id, receipt_id)
    currency = credit.get("currency", "BYN")
    remaining = await _credit_remaining(session, org_id, credit)
    field = ReturnPayoutRequest.advance_entry_id if advance else ReturnPayoutRequest.receipt_id
    items = (await session.scalars(select(ReturnPayoutRequest).where(
        ReturnPayoutRequest.organization_id == org_id, field == receipt_id,
    ).order_by(ReturnPayoutRequest.id))).all()
    director = await _is_scoped_director(session, user, book_role)
    return {
        "credit": {field.key: receipt_id, **_amounts(currency, Decimal(credit[_amount_key(currency)]), remaining),
                   **({"recognized_byn": credit["amount_byn"]} if currency != "BYN" else {})},
        "can_create": book_role in {"accountant", "chief"} and remaining > 0
            and not any(row.state in {"pending", "approved"} for row in items),
        "items": [{**(await _read(session, row, currency)),
                   "can_decide": director and row.state == "pending" and row.requester != actor}
                  for row in items],
    }


@router.post(PATH, status_code=201)
async def request_payout(org_id: int, receipt_id: int, data: PayoutRequestInput, ctx=Depends(member)):
    return await _request(org_id, receipt_id, data, ctx)


@router.post(ADVANCE_PATH, status_code=201)
async def request_advance_payout(org_id: int, advance_entry_id: int, data: PayoutRequestInput, ctx=Depends(member)):
    return await _request(org_id, advance_entry_id, data, ctx, advance=True)


async def _request(org_id, receipt_id, data, ctx, *, advance=False):
    session, actor, _ = ctx
    if advance:
        receipt, credit = await _advance_credit(session, org_id, receipt_id)
    else:
        receipt, credit = await _return_credit(session, org_id, receipt_id, for_update=True)
    currency = credit.get("currency", "BYN")
    if (data.currency or "BYN") != currency:
        raise HTTPException(409, f"Укажите валюту обязательства покупателя: {currency}.")
    anchor = {"advance_entry_id" if advance else "receipt_id": receipt_id}
    row = ReturnPayoutRequest(organization_id=org_id, **anchor, receipt_digest=receipt.digest,
                              request_key=str(data.request_key), amount=data.amount, reason=data.reason,
                              requester=actor, state="pending")
    row.request_digest = _request_digest(row, currency)
    existing = await session.scalar(select(ReturnPayoutRequest).where(
        ReturnPayoutRequest.organization_id == org_id, ReturnPayoutRequest.request_key == row.request_key,
    ))
    if existing is not None:
        if existing.request_digest != row.request_digest:
            raise HTTPException(409, "Ключ заявки уже использован с другими данными.")
        return await _read(session, existing, currency)
    if await _active_request(session, org_id, receipt_id, advance=advance) is not None:
        raise HTTPException(409, "По этому возврату уже есть незавершённая заявка.")
    if data.amount > await _credit_remaining(session, org_id, credit):
        raise HTTPException(409, "Сумма заявки превышает остаток к возврату покупателю.")
    session.add(row)
    await session.flush()
    service.audit(session, org_id, actor, "return_payout_requested", {"request_id": row.id, **anchor})
    return await _read(session, row, currency)


async def _is_scoped_director(session, user, book_role):
    if book_role != "chief":
        return False
    try:
        if user.keycloak_user_id:
            user = await resolve_effective_oidc_user(user, session)
        elif get_settings().auth_mode == "dev":
            user = await resolve_effective_dev_user(user, session)
    except EffectiveIdentityLookupError as exc:
        raise HTTPException(403, "Роль директора не подтверждена.") from exc
    return bool(set(user.roles).intersection({"director", "Директор"}))


@router.post(PATH + "/{request_id}/decision")
async def decide_payout(org_id: int, receipt_id: int, request_id: int, data: PayoutDecisionInput,
                       ctx=Depends(member), user=Depends(get_current_user)):
    return await _decision(org_id, receipt_id, request_id, data, ctx, user)


@router.post(ADVANCE_PATH + "/{request_id}/decision")
async def decide_advance_payout(org_id: int, advance_entry_id: int, request_id: int, data: PayoutDecisionInput,
                               ctx=Depends(member), user=Depends(get_current_user)):
    return await _decision(org_id, advance_entry_id, request_id, data, ctx, user, advance=True)


async def _decision(org_id, receipt_id, request_id, data, ctx, user, *, advance=False):
    session, actor, book_role = ctx
    if not await _is_scoped_director(session, user, book_role):
        raise HTTPException(403, "Решение по заявке принимает директор.")
    if advance:
        receipt, credit = await _advance_credit(session, org_id, receipt_id)
    else:
        receipt, credit = await _return_credit(session, org_id, receipt_id, for_update=True)
    currency = credit.get("currency", "BYN")
    field = ReturnPayoutRequest.advance_entry_id if advance else ReturnPayoutRequest.receipt_id
    row = await session.scalar(select(ReturnPayoutRequest).where(ReturnPayoutRequest.id == request_id,
        ReturnPayoutRequest.organization_id == org_id, field == receipt_id).with_for_update())
    if row is None:
        raise HTTPException(404, "Заявка на выплату не найдена.")
    if row.requester == actor:
        raise HTTPException(403, "Заявку должен согласовать другой сотрудник с ролью директора.")
    if row.request_digest != data.expected_request_digest or row.receipt_digest != receipt.digest:
        raise HTTPException(409, "Откройте актуальную заявку перед принятием решения.")
    if row.state != "pending":
        current = "approved" if row.state == "fulfilled" else row.state
        if current != data.decision or row.director != actor or row.decision_reason != data.reason:
            raise HTTPException(409, "По заявке уже сохранено решение.")
        return await _read(session, row, currency)
    if data.decision == "approved" and row.amount > await _credit_remaining(session, org_id, credit):
        raise HTTPException(409, "Доступная сумма к возврату изменилась. Отклоните заявку и создайте новую.")
    row.state = data.decision
    row.director = actor
    row.decision_reason = data.reason
    row.decided_at = datetime.now(timezone.utc)
    await session.flush()
    service.audit(session, org_id, actor, "return_payout_decided", {"request_id": row.id, "decision": data.decision})
    return await _read(session, row, currency)


async def prepare_bank_payment(session, org_id, payout):
    currency = payout.get("currency", "BYN")
    advance = "advance_entry_id" in payout
    source_id = payout["advance_entry_id"] if advance else payout["return_receipt_id"]
    source_digest = payout["advance_digest"] if advance else payout["return_digest"]
    row = await _active_request(session, org_id, source_id, advance=advance)
    if row is None or row.state != "approved" or row.receipt_digest != source_digest:
        raise service.AccountingError("Сначала получите одобрение директора по заявке на выплату.")
    if row.request_digest != _request_digest(row, currency):
        raise service.AccountingError("Основание заявки на возврат изменилось.")
    paid, _ = await _payments(session, row, currency)
    remaining = row.amount - paid - Decimal(payout[_amount_key(currency)])
    if remaining < 0:
        raise service.AccountingError("Сумма выплаты превышает остаток одобренной заявки.")
    remaining_key = "remaining_byn" if currency == "BYN" else "remaining_original"
    return {"request_id": row.id, "digest": _approval_digest(row), remaining_key: format(remaining, ".2f")}


async def _advance_paid(session, org_id, entry_id, *, through=None):
    from modules.accounting.fx_bank_posting import authenticated_receipt

    entries = (await session.scalars(select(Entry).join(BankImportReceipt, BankImportReceipt.entry_id == Entry.id).where(
        BankImportReceipt.organization_id == org_id,
        BankImportReceipt.snapshot["foreign_settlement"]["advance_payout"]["advance_entry_id"].as_integer() == entry_id,
    ).order_by(Entry.id))).all()
    original, book, evidence = Decimal("0"), Decimal("0"), []
    for entry in entries:
        if through is not None and entry.posting_date > through:
            raise service.AccountingError("По этому авансу уже есть более поздняя выплата.")
        receipt = await authenticated_receipt(session, entry)
        original += receipt.amount
        book += Decimal(receipt.snapshot["foreign_settlement"]["allocated_book_amount"])
        evidence.append({"entry_id": receipt.entry_id, "digest": receipt.digest})
    return original, book, evidence


async def prepare_advance_payment(session, org_id, request_id, data, source):
    from zoneinfo import ZoneInfo

    row = await session.scalar(select(ReturnPayoutRequest).where(
        ReturnPayoutRequest.organization_id == org_id, ReturnPayoutRequest.id == request_id,
        ReturnPayoutRequest.advance_entry_id.is_not(None), ReturnPayoutRequest.state == "approved",
    ).with_for_update())
    if row is None:
        raise service.AccountingError("Сначала получите одобрение директора по заявке на возврат аванса.")
    anchor, credit = await _advance_credit(session, org_id, row.advance_entry_id)
    decided = row.decided_at.astimezone(ZoneInfo("Europe/Minsk")).date()
    if data.posting_date < max(anchor.posting_date, decided):
        raise service.AccountingError("Выплата по выписке не может предшествовать авансу или решению директора.")
    if (source["direction"] != "payment" or source["currency"] != credit["currency"]
            or source["payer_unp"] != credit["dimensions"]["counterparty_unp"]
            or data.settlement_account != credit["account"] or data.settlement_dimensions != credit["dimensions"]):
        raise service.AccountingError("Сверьте получателя, валюту и аналитику выплаты с исходным авансом.")
    paid, book, prior = await _advance_paid(session, org_id, anchor.entry_id, through=data.posting_date)
    original_left = Decimal(credit["amount_original"]) - paid
    book_left = Decimal(credit["amount_byn"]) - book
    amount = Decimal(source["amount"])
    if amount > original_left or book_left < 0:
        raise service.AccountingError("Сумма выплаты превышает остаток исходного аванса.")
    payout = {"advance_entry_id": anchor.entry_id, "advance_digest": anchor.digest, "currency": credit["currency"],
              "amount_original": format(amount, ".2f"), "before_original": format(original_left, ".2f"),
              "before_byn": format(book_left, ".2f"), "prior_payments": prior}
    return {**payout, "approval": await prepare_bank_payment(session, org_id, payout)}


async def finish_bank_payment(session, org_id, payout, entry_id):
    currency = payout.get("currency", "BYN")
    remaining_key = "remaining_byn" if currency == "BYN" else "remaining_original"
    if Decimal(payout["approval"][remaining_key]):
        return
    advance = "advance_entry_id" in payout
    source_id = payout["advance_entry_id"] if advance else payout["return_receipt_id"]
    row = await _active_request(session, org_id, source_id, advance=advance)
    if row is None or row.id != payout["approval"]["request_id"] or row.state != "approved":
        raise service.AccountingError("Одобренная заявка на выплату изменилась.")
    paid, _ = await _payments(session, row, currency)
    if paid != row.amount:
        raise service.AccountingError("Банковские записи не покрывают одобренную заявку.")
    row.state = "fulfilled"
    row.last_payment_entry_id = entry_id
    await session.flush()
