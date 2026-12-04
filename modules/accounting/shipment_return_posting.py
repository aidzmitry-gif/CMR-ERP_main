"""Verified accounting posting for intact, physically received customer returns.

The ledger reversal is evidence for a later WMS admission. It does not create a
physical stock movement, release picking availability, or pay a refund.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import Field, ValidationError
from sqlalchemy import (
    JSON,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    event,
    func,
    or_,
    select,
    text,
)
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.schema import conv

from core.db.base import Base
from core.runtime.deps import get_core
from core.services import nbrb
from modules.accounting import (
    automatic_shipments,
    fx_return_journal,
    fx_return_settlement,
    fx_revaluation,
    fx_shipment_posting,
    sales,
    service,
    shipment_commands,
    shipment_return_basis,
    shipment_return_reconciliation,
    shipment_return_split,
    trade_settlement_report,
)
from modules.accounting.models import (
    Entry,
    Line,
    Policy,
    ShipmentAccountingReceipt,
    SourceControl,
)
from modules.accounting.routes import _shipment_return_context, member
from modules.accounting.schemas import (
    CurrencyRevaluationPolicyInput,
    DocumentPostingPolicyInput,
    Input,
    LineInput,
    PostingInput,
)
from modules.accounting.shipment_preview import CommercialLine, FrozenCommercialLine
from modules.accounting.shipment_source_valuation import _cumulative, _proportion, signed_cost_units
from modules.accounting.shipment_source_valuation import _text as _signed_text
from modules.wms.return_intake import ShipmentReturnIntake, ShipmentReturnIntakeLine, _load_receipt
from modules.wms.return_quality import (
    ShipmentReturnQualityDecision,
    ShipmentReturnQualityDecisionLine,
    _quality_record,
)

_MINSK = ZoneInfo("Europe/Minsk")
_MAX_PAGES = 100
_MAX_LINES_PER_PAGE = 1000


def _digest(value) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _cents(value) -> int:
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < 0:
        raise service.AccountingError("Сумма возврата не подтверждена.")
    scaled = amount * 100
    if scaled != scaled.to_integral_value():
        raise service.AccountingError("Сумма возврата должна быть выражена в точных BYN-копейках.")
    return int(scaled)


def _text_cents(value: int) -> str:
    if type(value) is not int or value < 0:
        raise service.AccountingError("Сумма возврата не подтверждена.")
    return f"{value // 100}.{value % 100:02}"


def _quantity_units(value, *, zero_ok=False) -> int:
    return shipment_return_reconciliation._units(value, zero_ok=zero_ok)


def _date(value: str | date) -> date:
    try:
        return value if isinstance(value, date) else date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise service.AccountingError("Дата финансового проведения не подтверждена.") from exc


class ReturnPostingPreviewCommand(Input):
    request_key: UUID
    posting_date: date


class ReturnPostingConfirmCommand(ReturnPostingPreviewCommand):
    expected_basis_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class ShipmentReturnAccountingReceipt(Base):
    """Immutable ledger package for one exact WMS quality decision."""

    __tablename__ = "shipment_return_accounting_receipt"
    __table_args__ = (
        UniqueConstraint("organization_id", "request_key", name="uq_return_accounting_request"),
        UniqueConstraint("organization_id", "source", name="uq_return_accounting_source"),
        UniqueConstraint("quality_decision_id", name="uq_return_accounting_quality"),
        UniqueConstraint("anchor_entry_id", name="uq_return_accounting_anchor"),
        CheckConstraint("organization_id > 0 AND shipment_receipt_id > 0 AND intake_id > 0 "
                        "AND quality_decision_id > 0 AND baseline_record_id > 0 AND anchor_entry_id > 0",
                        name="return_accounting_positive_anchors"),
        CheckConstraint("length(act_digest) = 64 AND length(intake_digest) = 64 "
                        "AND length(quality_digest) = 64 AND length(baseline_record_digest) = 64 "
                        "AND length(request_digest) = 64 "
                        "AND length(basis_digest) = 64 AND length(digest) = 64",
                        name="return_accounting_digest_lengths"),
        Index("ix_return_accounting_source_id", "organization_id", "source_key", "id"),
        {"schema": "accounting"},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(
        ForeignKey("accounting.organization.id", ondelete="RESTRICT"),
    )
    shipment_receipt_id: Mapped[int] = mapped_column(
        ForeignKey("accounting.shipment_accounting_receipt.id", ondelete="RESTRICT"),
    )
    intake_id: Mapped[int] = mapped_column(ForeignKey("wms.shipment_return_intake.id", ondelete="RESTRICT"))
    quality_decision_id: Mapped[int] = mapped_column(
        ForeignKey("wms.shipment_return_quality_decision.id", ondelete="RESTRICT"),
    )
    baseline_record_id: Mapped[int] = mapped_column(
        ForeignKey("accounting.shipment_return_reconciliation.id", ondelete="RESTRICT"),
    )
    source_key: Mapped[str] = mapped_column(String(36))
    intake_request_key: Mapped[str] = mapped_column(String(36))
    source: Mapped[str] = mapped_column(String(160))
    act_digest: Mapped[str] = mapped_column(String(64))
    intake_digest: Mapped[str] = mapped_column(String(64))
    quality_digest: Mapped[str] = mapped_column(String(64))
    baseline_record_digest: Mapped[str] = mapped_column(String(64))
    request_key: Mapped[str] = mapped_column(String(36))
    request_digest: Mapped[str] = mapped_column(String(64))
    basis_digest: Mapped[str] = mapped_column(String(64))
    document_date: Mapped[date] = mapped_column(Date)
    operation_date: Mapped[date] = mapped_column(Date)
    posting_date: Mapped[date] = mapped_column(Date)
    policy_id: Mapped[int] = mapped_column(ForeignKey("accounting.policy.id", ondelete="RESTRICT"))
    anchor_entry_id: Mapped[int] = mapped_column(ForeignKey("accounting.entry.id", ondelete="RESTRICT"))
    snapshot: Mapped[dict] = mapped_column(JSON)
    digest: Mapped[str] = mapped_column(String(64))
    actor: Mapped[str] = mapped_column(String(256))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ShipmentReturnAccountingLine(Base):
    """Exact returned quantity linked to a monetary debit or a sealed zero-cost origin."""

    __tablename__ = "shipment_return_accounting_line"
    __table_args__ = (
        UniqueConstraint("receipt_id", "quality_line_id", name="uq_return_accounting_line_quality"),
        UniqueConstraint("quality_line_id", name="uq_return_accounting_line_source"),
        UniqueConstraint("accounting_line_id", name="uq_return_accounting_line_ledger"),
        UniqueConstraint("receipt_id", "internal_lot_id", name="uq_return_accounting_internal_lot"),
        CheckConstraint("quantity > 0 AND quantity < 1000000000000 "
                        "AND ((accounting_line_id IS NOT NULL AND restored_cost_byn > 0) "
                        "OR (accounting_line_id IS NULL AND restored_cost_byn = 0 "
                        "AND original_cogs_byn = 0 AND late_cogs_byn = 0)) "
                        "AND original_cogs_byn >= 0 AND late_cogs_byn > '-Infinity' AND late_cogs_byn < 'Infinity' "
                        "AND restored_cost_byn = original_cogs_byn + late_cogs_byn",
                        name=conv("ck_return_line_quantity_locator_0350")),
        CheckConstraint("internal_lot_id = 'return:' || CAST(quality_line_id AS TEXT)",
                        name="return_accounting_internal_lot"),
        Index("ix_return_accounting_line_receipt", "receipt_id", "id"),
        Index("ix_return_accounting_line_warehouse_sku", "warehouse_id", "sku_code", "id"),
        {"schema": "accounting"},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    receipt_id: Mapped[int] = mapped_column(
        ForeignKey("accounting.shipment_return_accounting_receipt.id", ondelete="RESTRICT"),
    )
    quality_line_id: Mapped[int] = mapped_column(
        ForeignKey("wms.shipment_return_quality_decision_line.id", ondelete="RESTRICT"),
    )
    intake_line_id: Mapped[int] = mapped_column(
        ForeignKey("wms.shipment_return_intake_line.id", ondelete="RESTRICT"),
    )
    accounting_entry_id: Mapped[int] = mapped_column(
        ForeignKey("accounting.entry.id", ondelete="RESTRICT"),
    )
    accounting_line_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounting.line.id", ondelete="RESTRICT"),
    )
    line_no: Mapped[int] = mapped_column()
    line_source: Mapped[str] = mapped_column(String(200))
    original_lot: Mapped[str] = mapped_column(String(200))
    receipt_line_id: Mapped[int] = mapped_column(ForeignKey("wms.receipt_line.id", ondelete="RESTRICT"))
    source_movement_id: Mapped[int] = mapped_column(ForeignKey("wms.stock_movement.id", ondelete="RESTRICT"))
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("wms.warehouse_directory.id", ondelete="RESTRICT"))
    warehouse: Mapped[str] = mapped_column(String(128))
    sku_code: Mapped[str] = mapped_column(String(64))
    unit: Mapped[str] = mapped_column(String(16))
    quantity: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    internal_lot_id: Mapped[str] = mapped_column(String(64))
    original_cogs_byn: Mapped[Decimal] = mapped_column(Numeric(20, 2))
    late_cogs_byn: Mapped[Decimal] = mapped_column(Numeric(20, 2))
    restored_cost_byn: Mapped[Decimal] = mapped_column(Numeric(20, 2))


def _immutable(*args):
    raise ValueError("Return accounting receipts are immutable")


for _model in (ShipmentReturnAccountingReceipt, ShipmentReturnAccountingLine):
    event.listen(_model, "before_update", _immutable)
    event.listen(_model, "before_delete", _immutable)


router = APIRouter(tags=["Проведение возвратов клиентов"])
RETURN_POSTING_PATH = "/organizations/{org_id}/shipments/{key}/return-intakes/{intake_key}/accounting"


async def _require_schema(session):
    if session.get_bind().dialect.name != "postgresql":
        raise HTTPException(503, "Проведение возврата доступно после миграции 0234")
    ready = await session.scalar(text(
        "SELECT to_regclass('accounting.shipment_return_accounting_receipt') IS NOT NULL "
        "AND to_regclass('accounting.shipment_return_accounting_line') IS NOT NULL"
    ))
    if ready is not True:
        raise HTTPException(503, "Сначала примените миграцию проведения возвратов 0234")


async def _foreign_return_schema_ready(session, *, split=False):
    return await session.scalar(text("""
        SELECT count(*)=4 AND current_setting('session_replication_role')='origin' FROM pg_trigger
        WHERE tgenabled IN ('O','A') AND (tgrelid,tgname) IN (
            ('accounting.entry'::regclass,'require_fx_return_entry_package'),
            ('accounting.entry'::regclass,'guard_fx_return_correction'),
            ('accounting.shipment_return_accounting_receipt'::regclass,'require_fx_return_receipt_package'),
            ('accounting.line'::regclass,'guard_final_fx_return_line')
        ) AND (NOT :split OR to_regprocedure('accounting.fx_return_debt_account(jsonb,text)') IS NOT NULL)
    """), {"split": split})


async def _split_return_schema_ready(session):
    return await session.scalar(text("""
        SELECT count(*)=4 AND current_setting('session_replication_role')='origin'
               AND to_regprocedure('accounting.verify_split_return_journal(integer)') IS NOT NULL
        FROM pg_trigger
        WHERE tgenabled IN ('O','A') AND (tgrelid,tgname) IN (
            ('accounting.entry'::regclass,'require_split_return_entry_package'),
            ('accounting.shipment_return_accounting_receipt'::regclass,'require_split_return_receipt_package'),
            ('accounting.shipment_return_accounting_line'::regclass,'guard_split_return_line_negative'),
            ('accounting.line'::regclass,'guard_final_split_return_line')
        )
    """))


def _command_json(data: ReturnPostingPreviewCommand) -> dict:
    return data.model_dump(mode="json")


def _command_digest(org_id: int, source_key: str, intake_key: str, actor: str,
                    data: ReturnPostingPreviewCommand) -> str:
    return _digest({
        "organization_id": org_id,
        "source_key": source_key,
        "intake_request_key": intake_key,
        "actor": actor,
        "command": _command_json(data),
    })


def _line_payload(row: ShipmentReturnAccountingLine) -> dict:
    return {
        "quality_line_id": row.quality_line_id,
        "intake_line_id": row.intake_line_id,
        "line_no": row.line_no,
        "line_source": row.line_source,
        "original_lot": row.original_lot,
        "receipt_line_id": row.receipt_line_id,
        "source_movement_id": row.source_movement_id,
        "warehouse_id": row.warehouse_id,
        "warehouse": row.warehouse,
        "sku_code": row.sku_code,
        "unit": row.unit,
        "quantity": shipment_return_basis._quantity(int(row.quantity * 1_000_000)),
        "internal_lot_id": row.internal_lot_id,
        "original_cogs_byn": _text_cents(_cents(row.original_cogs_byn)),
        "late_cogs_byn": _signed_text(signed_cost_units(str(row.late_cogs_byn))),
        "restored_cost_byn": _text_cents(_cents(row.restored_cost_byn)),
        "accounting_entry_id": row.accounting_entry_id,
        "accounting_line_id": row.accounting_line_id,
    }


async def _posting_lines(session, receipt_id: int) -> list[ShipmentReturnAccountingLine]:
    return (await session.scalars(select(ShipmentReturnAccountingLine).where(
        ShipmentReturnAccountingLine.receipt_id == receipt_id,
    ).order_by(ShipmentReturnAccountingLine.id))).all()


def _returned_expense_amounts(trace, quantity):
    by_entry = defaultdict(int)
    for source in trace["sources"]:
        by_entry[source["expense_entry_id"]] += signed_cost_units(source["amount_byn"])
    full = _quantity_units(trace["shipped_quantity"])
    prior = _quantity_units(trace["previous_return_quantity"], zero_ok=True)
    current = _quantity_units(quantity)
    total = sum(by_entry.values())
    restored = signed_cost_units(trace["returned_late_cogs_byn"])
    if "split_original_byn" in trace:
        expected = shipment_return_basis.split_return_delta({
            "original_cogs_byn": trace["split_original_byn"], "posted_late_cost_byn": _signed_text(total),
        }, prior, current, full)
    else:
        expected = _proportion(total, prior + current, full) - _proportion(total, prior, full)
    if prior + current > full or total != signed_cost_units(trace["whole_lot_late_cogs_byn"]) or expected != restored:
        raise service.AccountingError("Доля расходов не сходится с количеством и суммой проведённого возврата.")
    if trace.get("physical_freight_basis") == shipment_return_split.PHYSICAL_FREIGHT_RULE:
        values = {}
        previous = _cents(trace["split_original_byn"])
        for source in trace["sources"]:
            entry = source["expense_entry_id"]
            after = _cents(source["after_cogs_byn"])
            if (entry in values or previous != _cents(source["before_cogs_byn"])
                    or after-previous != by_entry[entry]):
                raise service.AccountingError("История себестоимости по актам доставки не сходится.")
            part = (_proportion(after, prior + current, full) - _proportion(after, prior, full)
                    - _proportion(previous, prior + current, full) + _proportion(previous, prior, full))
            values[entry] = _signed_text(part)
            previous = after
        return values
    if len(by_entry) == 1:
        return {next(iter(by_entry)): _signed_text(restored)}
    # Aggregate rounding does not establish ownership of a shared penny. Only expose
    # separate amounts when each source is exact at both cumulative boundaries.
    if any(amount * boundary % full for amount in by_entry.values() for boundary in (prior, prior + current)):
        return {}
    return {entry: _signed_text(amount * current // full) for entry, amount in by_entry.items()}


async def returns_linked_to_expense(session, organization_id: int, expense_entry_id: int, *, on: date | None = None):
    """Return verified physical/accounting references recorded when the goods were returned."""
    from sqlalchemy import cast
    from sqlalchemy.dialects.postgresql import JSONB

    if session.get_bind().dialect.name != "postgresql" or not await session.scalar(
        text("SELECT to_regclass('accounting.shipment_return_accounting_receipt') IS NOT NULL")
    ):
        return []
    query = select(ShipmentReturnAccountingReceipt).where(
        ShipmentReturnAccountingReceipt.organization_id == organization_id,
        cast(ShipmentReturnAccountingReceipt.snapshot, JSONB).contains({
            "late_cost_attribution": [{"sources": [{"expense_entry_id": expense_entry_id}]}]
        }))
    if on is not None:
        query = query.where(ShipmentReturnAccountingReceipt.posting_date <= on)
    rows = await session.scalars(query.order_by(ShipmentReturnAccountingReceipt.posting_date,
                                                ShipmentReturnAccountingReceipt.id))
    result = []
    for row in rows:
        record = await _saved_record(session, row)
        lines = {line["quality_line_id"]: line for line in record["lines"]}
        for trace in record["late_cost_attribution"]:
            source_entries = {source["expense_entry_id"] for source in trace["sources"]}
            if expense_entry_id not in source_entries:
                continue
            line = lines[trace["quality_line_id"]]
            if Decimal(trace["returned_late_cogs_byn"]) != Decimal(line["late_cogs_byn"]):
                raise service.AccountingError("Надбавка по источнику отличается от проведённого возврата.")
            result.append({
                "receipt_id": row.id, "shipment_receipt_id": row.shipment_receipt_id,
                "intake_id": row.intake_id, "quality_line_id": line["quality_line_id"],
                "posting_date": record["posting_date"], "return_entry_id": line["accounting_entry_id"],
                "return_line_id": line["accounting_line_id"], "original_lot": line["original_lot"],
                "returned_lot": line["internal_lot_id"], "quantity": line["quantity"],
                "total_late_cogs_byn": line["late_cogs_byn"],
                "expense_amount_byn": _returned_expense_amounts(trace, line["quantity"]).get(expense_entry_id),
                "expense_entry_ids": sorted(source_entries),
            })
    return result


async def _verify_page(session, page: dict, organization_id: int, source: str, index: int):
    expected_source = source if index == 0 else f"{source}:part:{index + 1}"
    entry = await session.get(Entry, page.get("entry_id"))
    posting = PostingInput.model_validate(page.get("posting"))
    if (entry is None or entry.organization_id != organization_id or entry.source != expected_source
            or entry.operation != "customer_return" or entry.digest != page.get("digest")
            or posting.source != expected_source or service.digest(posting) != page.get("digest")):
        raise service.AccountingError("Сохранённая страница проведения возврата повреждена.")
    lines = (await session.scalars(select(Line).where(Line.entry_id == entry.id).order_by(Line.id))).all()
    actual = PostingInput(
        **{name: getattr(entry, name) for name in PostingInput.model_fields if name != "lines"},
        lines=[LineInput(
            account=line.account_code,
            **{name: getattr(line, name) for name in LineInput.model_fields if name != "account"},
        ) for line in lines],
    )
    if actual.model_dump() != posting.model_dump():
        raise service.AccountingError("Проводки страницы возврата изменились.")
    return lines


def _verify_return_credit(snapshot: dict, lines: list[Line]) -> None:
    credit = snapshot["return_credit"]
    receivable = snapshot["receivable"]
    gross = _cents(snapshot["totals"]["gross_byn"])
    before = _cents(receivable["amount_byn"])
    applied = _cents(credit["applied_to_debt_byn"])
    liability = _cents(credit["amount_byn"])
    identity = credit["dimensions"]
    posted_liability = 0
    posted_debt_reduction = 0
    for line in lines:
        if line.account_code == credit["account"]:
            if (line.side != "credit" or line.category != "liability" or line.cash
                    or line.currency != "BYN" or line.quantity is not None
                    or any(line.dimensions.get(key) != value for key, value in identity.items())):
                raise service.AccountingError("Проводка обязательства не соответствует квитанции возврата.")
            posted_liability += _cents(line.amount)
        if line.account_code == receivable["account"]:
            if (line.side != "credit" or line.category != "asset" or line.cash or line.currency != "BYN"
                    or any(line.dimensions.get(key) != receivable[key]
                           for key in ("counterparty", "contract", "settlement_document"))):
                raise service.AccountingError("Погашение долга не соответствует исходному счёту.")
            posted_debt_reduction += _cents(line.amount)
    if (liability <= 0 or before < 0 or applied != min(gross, before) or gross != applied + liability
            or before - applied != _cents(receivable["after_posting_byn"])
            or posted_liability != liability or posted_debt_reduction != applied):
        raise service.AccountingError("Суммы долга и обязательства не соответствуют проводкам возврата.")


def _foreign_return_credit(snapshot: dict) -> dict | None:
    basis = snapshot.get("fx_return_basis")
    if basis is None:
        return None
    settlement = basis["settlement"]
    nominal = _cents(settlement["refund_liability_original"])
    if not nominal:
        return None
    invoice_ref = settlement["invoice_ref"]
    invoice_id = int(invoice_ref.rsplit(":", 1)[1])
    reference = f"{service.RETURN_CREDIT_PREFIX}{invoice_id}:{snapshot['quality_decision_id']}"
    lines = [line for page in snapshot["pages"] for line in page["posting"]["lines"]
             if line["dimensions"].get("settlement_document") == reference]
    if not lines:
        raise service.AccountingError("В квитанции нет точного валютного обязательства.")
    account, dimensions = lines[0]["account"], lines[0]["dimensions"]
    currency = settlement["currency"]
    if (currency not in {"USD", "EUR"} or dimensions.get("original_settlement_document") != invoice_ref
            or any(line["account"] != account or line["dimensions"] != dimensions
                   or line["currency"] not in {"BYN", currency} for line in lines)
            or any(line["side"] != "credit" or line["original_amount"] is None
                   for line in lines if line["currency"] == currency)
            or sum(_cents(line["original_amount"]) for line in lines if line["currency"] == currency) != nominal
            or sum(_cents(line["amount"]) * (1 if line["side"] == "credit" else -1) for line in lines)
            != _cents(settlement["refund_liability_byn"])):
        raise service.AccountingError("Валютное обязательство расходится с проводками возврата.")
    return {"invoice_id": invoice_id, "invoice_version": int(dimensions["original_invoice_version"]),
            "account": account, "dimensions": dimensions, "currency": currency,
            "amount_original": settlement["refund_liability_original"], "amount_byn": settlement["refund_liability_byn"]}


async def _saved_record(session, row: ShipmentReturnAccountingReceipt, *, verify=True) -> dict:
    if (not isinstance(row.snapshot, dict)
            or row.snapshot.get("organization_id") != row.organization_id
            or row.snapshot.get("shipment_receipt_id") != row.shipment_receipt_id
            or row.snapshot.get("quality_decision_id") != row.quality_decision_id
            or row.snapshot.get("source_key") != row.source_key
            or row.snapshot.get("intake_request_key") != row.intake_request_key
            or row.snapshot.get("request_key") != row.request_key
            or row.snapshot.get("act_digest") != row.act_digest
            or row.snapshot.get("intake_digest") != row.intake_digest
            or row.snapshot.get("quality_digest") != row.quality_digest
            or row.snapshot.get("baseline_record_id") != row.baseline_record_id
            or row.snapshot.get("baseline_record_digest") != row.baseline_record_digest
            or row.snapshot.get("request_digest") != row.request_digest
            or row.snapshot.get("basis_digest") != row.basis_digest
            or row.snapshot.get("posting_date") != row.posting_date.isoformat()
            or row.snapshot.get("operation_date") != row.operation_date.isoformat()
            or row.snapshot.get("document_date") != row.document_date.isoformat()
            or row.snapshot.get("policy_id") != row.policy_id
            or row.snapshot.get("actor") != row.actor
            or row.digest != _digest({"snapshot": row.snapshot, "request_digest": row.request_digest})):
        raise service.AccountingError("Сохранённая квитанция возврата повреждена.")
    pages = row.snapshot.get("pages")
    if not isinstance(pages, list) or not pages or pages[0].get("entry_id") != row.anchor_entry_id:
        raise service.AccountingError("В квитанции возврата отсутствует ledger anchor.")
    if verify:
        verified_lines = []
        for index, page in enumerate(pages):
            verified_lines.extend(await _verify_page(session, page, row.organization_id, row.source, index))
        if "return_credit" in row.snapshot:
            _verify_return_credit(row.snapshot, verified_lines)
        if any(field in row.snapshot for field in ("split_cogs", "quantity_origins", "monetary_resale_origins")):
            try:
                await session.execute(text("SELECT accounting.verify_split_return_journal(:receipt)"), {"receipt": row.id})
            except DBAPIError as exc:
                if getattr(exc.orig, "sqlstate", None) not in {"P0001", "P0002", "P0003"}:
                    raise
                raise service.AccountingError("Проводки возврата не совпадают с подтверждёнными статьями и партией.") from exc
        control = await session.scalar(select(SourceControl).where(
            SourceControl.organization_id == row.organization_id,
            SourceControl.source == row.source,
        ))
        if control is None or control.version != 1 or control.entry_id != row.anchor_entry_id:
            raise service.AccountingError("SourceControl проведения возврата не совпадает с anchor.")
    stored_lines = await _posting_lines(session, row.id)
    payloads = [_line_payload(line) for line in stored_lines]
    if row.snapshot.get("return_lines") != payloads:
        raise service.AccountingError("Строки возврата не совпадают с неизменяемым снимком.")
    if verify:
        for line in stored_lines:
            if line.accounting_line_id is None:
                if ("quantity_origins" not in row.snapshot or line.accounting_entry_id != row.anchor_entry_id
                        or any((line.original_cogs_byn, line.late_cogs_byn, line.restored_cost_byn))):
                    raise service.AccountingError("Количество возврата не подтверждено исходной партией.")
                continue
            entry_line = await session.get(Line, line.accounting_line_id)
            if (entry_line is None or entry_line.entry_id != line.accounting_entry_id
                    or entry_line.side != "debit" or entry_line.category != "asset"
                    or entry_line.cash or entry_line.quantity != line.quantity
                    or entry_line.amount != line.restored_cost_byn
                    or entry_line.dimensions.get("lot") != line.internal_lot_id
                    or entry_line.dimensions.get("return_quality_line_id") != str(line.quality_line_id)):
                raise service.AccountingError("Ledger-строка возврата не подтверждает будущую приёмку.")
    foreign_credit = _foreign_return_credit(row.snapshot)
    return {
        "receipt_id": row.id,
        "request_key": row.request_key,
        "request_digest": row.request_digest,
        "source": row.source,
        "source_key": row.source_key,
        "act_digest": row.act_digest,
        "shipment_receipt_id": row.shipment_receipt_id,
        "intake_id": row.intake_id,
        "intake_request_key": row.intake_request_key,
        "intake_digest": row.intake_digest,
        "quality_decision_id": row.quality_decision_id,
        "quality_digest": row.quality_digest,
        "baseline_record_id": row.baseline_record_id,
        "baseline_record_digest": row.baseline_record_digest,
        "posting_entry_id": row.anchor_entry_id,
        "posting_entry_ids": [page["entry_id"] for page in pages],
        "document_date": row.document_date.isoformat(),
        "operation_date": row.operation_date.isoformat(),
        "posting_date": row.posting_date.isoformat(),
        "policy_id": row.policy_id,
        "basis_digest": row.basis_digest,
        "commercial_lines": row.snapshot["commercial_lines"],
        "totals": row.snapshot["totals"],
        "receivable": row.snapshot["receivable"],
        **({"return_credit": row.snapshot["return_credit"]} if "return_credit" in row.snapshot else {}),
        **({"foreign_return_credit": foreign_credit} if foreign_credit is not None else {}),
        "lines": payloads,
        **({"late_cost_attribution": row.snapshot["late_cost_attribution"]}
           if "late_cost_attribution" in row.snapshot else {}),
        **({"split_cogs": row.snapshot["split_cogs"]} if "split_cogs" in row.snapshot else {}),
        **({"quantity_origins": row.snapshot["quantity_origins"]} if "quantity_origins" in row.snapshot else {}),
        **({"embedded_expense_reversals": row.snapshot["embedded_expense_reversals"]}
           if "embedded_expense_reversals" in row.snapshot else {}),
        "digest": row.digest,
        "actor": row.actor,
        "recorded_at": row.created_at.isoformat() if row.created_at else None,
        "physical_stock_movement_created": False,
        "sellable_stock_released": False,
        "bank_payment_created": False,
        "refund_effect": False,
        "receipt_semantics": (
            "This ledger package reverses the verified sale for intact WMS return lines and restores "
            "their book cost. Each listed inventory journal line is only an admission candidate; "
            "physical stock and sellable availability remain unchanged until a separate WMS command."
        ),
    }


async def _verify_baseline(session, organization_id: int, intake: ShipmentReturnIntake, basis: dict) -> dict:
    row = await session.get(shipment_return_reconciliation.ShipmentReturnReconciliation, intake.baseline_record_id)
    source = f"wms:physical-shipment:{organization_id}:{intake.source_key}"
    if (row is None or row.organization_id != organization_id or row.source != source
            or row.act_digest != intake.act_digest or row.record_digest != intake.baseline_record_digest
            or row.cutoff_date != intake.baseline_cutoff_date
            or not isinstance(row.snapshot, dict)
            or row.snapshot.get("source_key") != intake.source_key
            or row.snapshot.get("act_digest") != intake.act_digest
            or row.snapshot.get("cutoff_date") != row.cutoff_date.isoformat()
            or row.record_digest != shipment_return_reconciliation._digest({
                "snapshot": row.snapshot,
                "request_digest": row.request_digest,
                "previous_record_id": row.previous_record_id,
                "previous_record_digest": row.previous_record_digest,
            })):
        raise service.AccountingError("Документальная исходная сверка приёмки повреждена.")
    expected = {
        (lot["line_source"], lot["lot"], lot["receipt_line_id"]): lot
        for line in basis.get("lines", []) for lot in line.get("lots", [])
    }
    coverage = row.snapshot.get("coverage")
    supplied = {
        (item.get("line_source"), item.get("lot"), item.get("receipt_line_id")): item
        for item in coverage if isinstance(item, dict)
    } if isinstance(coverage, list) else {}
    if not expected or set(supplied) != set(expected):
        raise service.AccountingError("Cutover-сверка не покрывает точные партии этого акта.")
    for identity, item in supplied.items():
        if (_quantity_units(item.get("shipped_quantity"))
                != _quantity_units(expected[identity]["shipped_quantity"])):
            raise service.AccountingError("Cutover-сверка не совпадает с исходным количеством партии.")
        if _quantity_units(item.get("confirmed_return_quantity"), zero_ok=True) != 0:
            raise service.AccountingError(
                "Есть положительный исторический возврат без проверенной native бухгалтерской квитанции; "
                "повторное финансовое проведение остановлено."
            )
    return row.snapshot


def _quality_units(basis: dict, intake_lines: list[ShipmentReturnIntakeLine]) -> dict[int, str]:
    by_identity = {}
    for basis_line in basis.get("lines", []):
        unit = str(basis_line.get("unit", "")).strip().lower().rstrip(".")
        for lot in basis_line.get("lots", []):
            identity = (lot.get("line_source"), lot.get("lot"), lot.get("receipt_line_id"))
            if identity in by_identity:
                raise service.AccountingError("Единица исходной партии неоднозначна.")
            by_identity[identity] = unit
    result = {}
    for line in intake_lines:
        unit = by_identity.get((line.line_source, line.lot, line.receipt_line_id))
        if not unit:
            raise service.AccountingError("Строка приёмки отсутствует в точной базе акта.")
        result[line.id] = unit
    return result


def _line_no_by_source(basis: dict) -> dict[str, int]:
    result = {}
    for line in basis.get("lines", []):
        for lot in line.get("lots", []):
            source = lot.get("line_source")
            if source in result and result[source] != line.get("line_no"):
                raise service.AccountingError("Строка физического акта сопоставлена нескольким позициям счёта.")
            if not isinstance(source, str) or type(line.get("line_no")) is not int:
                raise service.AccountingError("Номер строки исходного счёта не подтверждён.")
            result[source] = line["line_no"]
    return result


def _mapping_by_identity(saved: ShipmentAccountingReceipt, selected_lots: list) -> dict:
    groups = defaultdict(list)
    for row in saved.snapshot.get("mapping", []):
        identity = (row.get("line_source"), row.get("lot"))
        if not all(isinstance(value, str) and value for value in identity):
            raise service.AccountingError("Сохранённое распределение себестоимости повреждено.")
        groups[identity].append(row)
    result = {}
    for _, lot in selected_lots:
        identity = (lot["line_source"], lot["lot"])
        rows = groups.get(identity, [])
        if not rows:
            raise service.AccountingError("Для принятой партии нет точного распределения исходной себестоимости.")
        if lot.get("late_cost_status") == "requires_split_posting" or lot.get("booked_return_groups"):
            accounts = {row["account"] for row in rows}
            if len(accounts) != 1:
                raise service.AccountingError("Для возвращаемой партии требуется один исходный счёт запасов.")
            result[(identity[0], identity[1], lot["receipt_line_id"])] = {"inventory_account": next(iter(accounts))}
            continue
        signature = {
            (row.get("account"), row.get("expense_account"),
             _digest(row.get("expense_dimensions") or {}))
            for row in rows
        }
        if len(signature) != 1:
            raise service.AccountingError(
                "В исходной партии несколько аналитик COGS; точный возврат этой модели не подтверждён."
            )
        account, expense_account, _ = next(iter(signature))
        if not isinstance(account, str) or not isinstance(expense_account, str):
            raise service.AccountingError("Счета партии не подтверждены исходной проводкой.")
        result[(identity[0], identity[1], lot["receipt_line_id"])] = {
            "inventory_account": account,
            "expense_account": expense_account,
            "expense_dimensions": dict(rows[0].get("expense_dimensions") or {}),
        }
    return result


def _inventory_templates(saved: ShipmentAccountingReceipt, selected_lots: list, mappings: dict) -> dict:
    candidates = []
    for page in saved.snapshot.get("pages", []):
        for line in page.get("posting", {}).get("lines", []):
            if line.get("side") == "credit" and line.get("quantity") is not None:
                candidates.append(line)
    result = {}
    for sku, lot in selected_lots:
        identity = (lot["line_source"], lot["lot"], lot["receipt_line_id"])
        mapping = mappings[identity]
        matches = []
        for line in candidates:
            dimensions = line.get("dimensions") or {}
            if (line.get("account") == mapping["inventory_account"]
                    and dimensions.get("warehouse") == lot.get("warehouse")
                    and dimensions.get("sku") == sku
                    and dimensions.get("lot") == lot.get("lot")):
                matches.append(line)
        unique = {
            (row["account"], _digest(row.get("dimensions") or {}), row.get("quantity"), row.get("amount")):
            row for row in matches
        }
        if (lot.get("late_cost_status") == "requires_split_posting" or lot.get("booked_return_groups")) and matches and len({
            _digest(row["dimensions"]) for row in matches
        }) == 1:
            result[identity] = matches[0]
            continue
        if len(unique) != 1:
            raise service.AccountingError("Исходный inventory account/analytics не совпадает с партией.")
        result[identity] = next(iter(unique.values()))
    return result


def _commercial_terms(saved: ShipmentAccountingReceipt, basis: dict) -> dict[int, FrozenCommercialLine]:
    rows = saved.command.get("commercial_lines") if isinstance(saved.command, dict) else None
    basis_lines = {line["line_no"]: line for line in basis.get("lines", [])}
    result = {}
    for row in rows or []:
        try:
            if not isinstance(row, dict) or type(row.get("line_no")) is not int:
                raise ValueError("Commercial line number is invalid")
            frozen = basis_lines.get(row["line_no"])
            if frozen is None:
                raise ValueError("Commercial line is not in the verified return basis")
            if "vat_amount" in row:
                model = FrozenCommercialLine.model_validate(row)
            else:
                commercial = CommercialLine.model_validate(row)
                model = FrozenCommercialLine.model_validate({
                    **commercial.model_dump(mode="json"),
                    "vat_amount": frozen["vat_byn"],
                })
        except ValueError as exc:
            raise service.AccountingError("Сохранённая коммерческая строка исходной проводки повреждена.") from exc
        if model.line_no in result:
            raise service.AccountingError("Номер коммерческой строки исходной проводки повторяется.")
        if (_cents(model.net_amount) != _cents(frozen["net_byn"])
                or _cents(model.vat_amount) != _cents(frozen["vat_byn"])
                or _cents(model.net_amount) + _cents(model.vat_amount) != _cents(frozen["gross_byn"])):
            raise service.AccountingError(
                "Суммы commercial snapshot не совпадают с подтверждённой суммой выданного счёта."
            )
        result[model.line_no] = model
    if not result or set(result) != {line["line_no"] for line in basis.get("lines", [])}:
        raise service.AccountingError("Счета коммерческого реверса не покрывают строки исходной отгрузки.")
    buyer_accounts = {row.buyer_account for row in result.values()}
    buyer_analytics = {
        tuple(row.buyer_dimensions.get(key) for key in (
            "counterparty", "counterparty_id", "contract", "contract_id", "contract_version",
            "settlement_document",
        ))
        for row in result.values()
    }
    if len(buyer_accounts) != 1 or len(buyer_analytics) != 1:
        raise service.AccountingError(
            "По строкам исходной реализации различаются счета/аналитики покупателя; "
            "проведение полного возврата заблокировано."
        )
    if any(row.buyer_dimensions.get("settlement_document") != f"sales:document:{basis['invoice_id']}"
           for row in result.values()):
        raise service.AccountingError("Покупательская аналитика не указывает на исходный выпущенный счёт.")
    return result


async def _current_receivable(session, organization_id: int, invoice_id: int, posting_date: date,
                              terms: dict[int, FrozenCommercialLine]) -> dict:
    buyer_account = next(iter(terms.values())).buyer_account
    buyer_dimensions = next(iter(terms.values())).buyer_dimensions
    balance = await trade_settlement_report.invoice_receivable(
        session, organization_id, invoice_id, "BYN", posting_date,
    )
    status = balance.get("status")
    if status not in {"open", "settled"} or balance.get("amount") is None:
        raise service.AccountingError("По исходному счёту нет подтверждённого остатка дебиторской задолженности.")
    reference = Line.dimensions["settlement_document"].as_string()
    counterparty = Line.dimensions["counterparty"].as_string()
    contract = Line.dimensions["contract"].as_string()
    exact_scope = (
        Entry.organization_id == organization_id,
        Line.account_code == buyer_account,
        reference == buyer_dimensions["settlement_document"],
        counterparty == buyer_dimensions["counterparty"],
        contract == buyer_dimensions["contract"],
        Line.currency == "BYN",
        Line.category == "asset",
        Line.cash.is_(False),
    )
    future_entry = await session.scalar(select(Entry.id).join(Line, Line.entry_id == Entry.id).where(
        *exact_scope,
        Entry.posting_date > posting_date,
    ).limit(1))
    if future_entry is not None:
        raise service.AccountingError(
            "По точному счёту покупателя уже есть будущая проводка; финансовый возврат требует её сверки."
        )
    rows = (await session.execute(select(Entry, Line).join(Line, Line.entry_id == Entry.id).where(
        *exact_scope,
        Entry.posting_date <= posting_date,
    ).order_by(Entry.posting_date, Entry.id, Line.id))).all()
    position = sum((line.amount if line.side == "debit" else -line.amount for _, line in rows), Decimal("0"))
    amount = Decimal(balance["amount"])
    if not rows or position != amount or position < 0 or (position == 0) != (status == "settled"):
        raise service.AccountingError("Остаток по точному счёту и аналитикам не совпадает с реестром дебиторской задолженности.")
    return {
        "status": status,
        "amount_byn": format(position, ".2f"),
        "account": buyer_account,
        "counterparty": buyer_dimensions["counterparty"],
        "contract": buyer_dimensions["contract"],
        "settlement_document": buyer_dimensions["settlement_document"],
    }


def _identity(line) -> tuple[str, str, int]:
    return line["line_source"], line["lot"], line["receipt_line_id"]


def _snapshot_from_old_receipt(row: ShipmentReturnAccountingReceipt, line_rows: list[ShipmentReturnAccountingLine],
                               expected_source: str) -> dict:
    snap = row.snapshot
    payloads = [_line_payload(line) for line in line_rows]
    if (not isinstance(snap, dict) or row.organization_id <= 0 or row.source_key == ""
            or row.source != expected_source or snap.get("source") != row.source
            or snap.get("source_key") != row.source_key
            or snap.get("act_digest") != row.act_digest
            or snap.get("quality_decision_id") != row.quality_decision_id
            or snap.get("request_key") != row.request_key
            or snap.get("request_digest") != row.request_digest
            or snap.get("basis_digest") != row.basis_digest
            or snap.get("return_lines") != payloads
            or row.digest != _digest({"snapshot": snap, "request_digest": row.request_digest})):
        raise service.AccountingError("Предыдущее native проведение возврата повреждено.")
    return snap


async def _prior_postings(session, organization_id: int, source_key: str, shipment_receipt_id: int,
                          act_digest: str) -> dict:
    prefix = f"accounting:shipment-return:{organization_id}:{source_key}:"
    receipts = (await session.scalars(select(ShipmentReturnAccountingReceipt).where(
        ShipmentReturnAccountingReceipt.organization_id == organization_id,
        ShipmentReturnAccountingReceipt.source_key == source_key,
    ).order_by(ShipmentReturnAccountingReceipt.id))).all()
    rows_by_source = {}
    entry_sources = set()
    prior_quantity = defaultdict(int)
    prior_original_cost = defaultdict(int)
    prior_late_cost = defaultdict(int)
    prior_late_traces = defaultdict(list)
    prior_split_cogs = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    prior_split_rows = defaultdict(list)
    prior_commercial = defaultdict(lambda: [0, 0, 0])
    prior_original = defaultdict(lambda: [0, 0, 0])
    for row in receipts:
        if row.shipment_receipt_id != shipment_receipt_id or row.act_digest != act_digest:
            raise service.AccountingError("Предыдущее проведение относится к другому исходному акту.")
        lines = await _posting_lines(session, row.id)
        verified = await _saved_record(session, row)
        traces = {trace["quality_line_id"]: trace for trace in verified.get("late_cost_attribution", ())}
        split_cogs = {split["quality_line_id"]: split["groups"] for split in verified.get("split_cogs", ())}
        snap = _snapshot_from_old_receipt(row, lines, prefix + str(row.quality_decision_id))
        for page in snap["pages"]:
            entry_sources.add(page["posting"]["source"])
        rows_by_source[row.source] = row
        for line in lines:
            identity = (line.line_source, line.original_lot, line.receipt_line_id)
            prior_quantity[identity] += _quantity_units(line.quantity)
            prior_original_cost[identity] += _cents(line.original_cogs_byn)
            prior_late_cost[identity] += signed_cost_units(str(line.late_cogs_byn))
            groups = split_cogs.get(line.quality_line_id, ())
            if groups:
                prior_split_rows[identity].append((row.id, line.quality_line_id))
            for part in groups:
                amounts = prior_split_cogs[identity][shipment_return_split.group_key(part)]
                amounts[0] += signed_cost_units(part["original_byn"])
                amounts[1] += signed_cost_units(part["adjusted_byn"])
            if trace := traces.get(line.quality_line_id):
                prior_late_traces[identity].append((trace, line.quantity))
        for item in snap["commercial_lines"]:
            totals = prior_commercial[item["line_no"]]
            totals[0] += _cents(item["net_byn"])
            totals[1] += _cents(item["vat_byn"])
            totals[2] += _cents(item["gross_byn"])
            if any(field in item for field in _ORIGINAL_FIELDS):
                amounts = prior_original[item["line_no"]]
                for index, field in enumerate(_ORIGINAL_FIELDS):
                    amounts[index] += _cents(item[field])
    orphan_entries = set((await session.scalars(select(Entry.source).where(
        Entry.organization_id == organization_id,
        Entry.source.like(prefix + "%"),
    ))).all()) - entry_sources
    if orphan_entries:
        raise service.AccountingError("Найдена ledger-проводка возврата без неизменяемой квитанции.")
    orphan_controls = set((await session.scalars(select(SourceControl.source).where(
        SourceControl.organization_id == organization_id,
        SourceControl.source.like(prefix + "%"),
    ))).all()) - set(rows_by_source)
    if orphan_controls:
        raise service.AccountingError("Найден незавершённый SourceControl возврата без квитанции.")
    return {
        "receipts": receipts,
        "prior_quantity": prior_quantity,
        "prior_original_cost": prior_original_cost,
        "prior_late_cost": prior_late_cost,
        "prior_late_traces": prior_late_traces,
        "prior_split_cogs": prior_split_cogs,
        "prior_split_rows": prior_split_rows,
        "prior_commercial": prior_commercial,
        "prior_original": prior_original,
        "entry_sources": entry_sources,
    }


async def _compensate_overlapping_split_history(session, org, basis, current_lines, prior):
    selected = {(row["line_source"], row["lot"], row["receipt_line_id"]) for row in current_lines}
    compensated = set()
    for line in basis["lines"]:
        for lot in line["lots"]:
            reversed_sources = lot.get("reversed_late_cost_sources", ())
            if lot.get("physical_freight_group") or not (
                    lot.get("late_cost_status") == "requires_split_posting" and len(lot["late_cost_sources"]) == 1
                    and len(reversed_sources) == 1):
                continue
            identity = (lot["line_source"], lot["lot"], lot["receipt_line_id"])
            if identity not in selected:
                continue
            if not await session.scalar(text("""
                    SELECT to_regprocedure('accounting.compensated_split_return_history(integer,integer,integer,integer)')
                        IS NOT NULL
            """)):
                continue
            source, = reversed_sources
            historical = defaultdict(lambda: [0, 0])
            receipt_ids, quality_ids = zip(*prior["prior_split_rows"].get(identity, ()), strict=True) if (
                identity in prior["prior_split_rows"]
            ) else ((), ())
            try:
                batch = (await session.scalars(text("""
                    SELECT accounting.compensated_split_return_history(:org,r.receipt_id,r.quality_id,:correction)
                    FROM unnest(CAST(:receipts AS integer[]),CAST(:qualities AS integer[])) r(receipt_id,quality_id)
                """), {"org": org, "receipts": list(receipt_ids), "qualities": list(quality_ids),
                        "correction": source["reversed_by"]})).all()
                for groups in batch:
                    for group in groups:
                        amounts = historical[shipment_return_split.group_key(group)]
                        amounts[0] += signed_cost_units(group["original_byn"])
                        amounts[1] += signed_cost_units(group["adjusted_byn"])
            except DBAPIError as exc:
                if getattr(exc.orig, "sqlstate", None) != "P0001":
                    raise
                raise service.AccountingError("История распределённых возвратов не прошла сверку после сторно.") from exc
            prior["prior_split_cogs"][identity] = historical
            compensated.add(identity)
    return compensated


async def _compensate_weighted_reversal_return_history(session, org, shipment_id, cutoff, selected_lots, prior):
    """Use the verified, repriced weighted return groups as the cumulative boundary."""
    candidates = []
    candidate_movement_by_identity = {}
    for sku, lot in selected_lots:
        identity = _identity(lot)
        if not prior["prior_quantity"].get(identity, 0):
            continue
        matched_reversal = False
        for source in lot.get("late_cost_sources", ()):
            dimensions = source.get("split_inventory_dimensions")
            if (not isinstance(dimensions, dict) or source.get("weighted_reversal_of") is None
                    or source.get("shipment_receipt_id") != shipment_id
                    or source.get("split_line_source") != lot["line_source"]
                    or source.get("split_receipt_line_id") != lot["receipt_line_id"]
                    or source.get("split_source_movement_id") != lot["source_movement_id"]
                    or (dimensions.get("lot"), dimensions.get("warehouse"), dimensions.get("sku"))
                    != (lot["lot"], lot["warehouse"], sku)):
                continue
            matched_reversal = True
            break
        if not matched_reversal:
            continue
        previous_movement = candidate_movement_by_identity.setdefault(identity, lot["source_movement_id"])
        if previous_movement != lot["source_movement_id"]:
            raise service.AccountingError(
                "Партия возврата неоднозначна по строке поступления и движению склада."
            )
        candidates.append((identity, lot))
    if not candidates or session.get_bind().dialect.name != "postgresql":
        return
    available = await session.scalar(text("""
        SELECT to_regprocedure(
            'accounting.weighted_reversal_prior_return_groups(integer,integer,text,text,integer,integer,date,integer)'
        ) IS NOT NULL
    """))
    if not available:
        return

    seen = set()
    for identity, lot in candidates:
        if identity in seen:
            continue
        seen.add(identity)
        try:
            async with session.begin_nested():
                groups = await session.scalar(text("""
                    SELECT accounting.weighted_reversal_prior_return_groups(
                        :org,:shipment,:physical,:lot,:receipt_line,:movement,:cutoff,NULL
                    )
                """), {
                    "org": org,
                    "shipment": shipment_id,
                    "physical": lot["line_source"],
                    "lot": lot["lot"],
                    "receipt_line": lot["receipt_line_id"],
                    "movement": lot["source_movement_id"],
                    "cutoff": cutoff,
                })
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) not in {"P0001", "P0002", "P0003"}:
                raise
            raise service.AccountingError(
                "История частичного возврата не подтверждена после сторно доставки."
            ) from exc
        if groups is None:
            continue
        if not isinstance(groups, list) or not groups:
            raise service.AccountingError("Сторно не вернуло проверенные статьи предыдущего возврата.")

        historical = defaultdict(lambda: [0, 0])
        for group in groups:
            try:
                key = shipment_return_split.group_key(group)
                original = signed_cost_units(group["original_byn"])
                adjusted = signed_cost_units(group["adjusted_byn"])
            except (KeyError, TypeError, ValueError) as exc:
                raise service.AccountingError(
                    "Статьи предыдущего возврата не совпадают с проверенным сторно."
                ) from exc
            historical[key][0] += original
            historical[key][1] += adjusted

        original_total = sum(amounts[0] for amounts in historical.values())
        adjusted_total = sum(amounts[1] for amounts in historical.values())
        if original_total != prior["prior_original_cost"].get(identity, 0):
            raise service.AccountingError(
                "Исходная стоимость предыдущего возврата не совпадает с проведённым документом."
            )
        prior["prior_split_cogs"][identity] = historical
        prior["prior_late_cost"][identity] = adjusted_total - original_total


async def _earlier_intakes(session, organization_id: int, source_key: str, current: ShipmentReturnIntake,
                           posted_quality_ids: set[int], posting_date: date):
    prior = (await session.scalars(select(ShipmentReturnIntake).where(
        ShipmentReturnIntake.organization_id == organization_id,
        ShipmentReturnIntake.source_key == source_key,
        ShipmentReturnIntake.id < current.id,
    ).order_by(ShipmentReturnIntake.id))).all()
    for intake in prior:
        if intake.accepted_on > current.accepted_on:
            raise service.AccountingError("Фактическая дата более ранней приёмки не может следовать за текущей.")
        decision = await session.scalar(select(ShipmentReturnQualityDecision).where(
            ShipmentReturnQualityDecision.organization_id == organization_id,
            ShipmentReturnQualityDecision.intake_id == intake.id,
        ))
        if decision is None or decision.id not in posted_quality_ids:
            raise service.AccountingError(
                "Сначала завершите контроль и бухгалтерское проведение более ранней физической приёмки возврата."
            )
        saved = await session.scalar(select(ShipmentReturnAccountingReceipt).where(
            ShipmentReturnAccountingReceipt.organization_id == organization_id,
            ShipmentReturnAccountingReceipt.quality_decision_id == decision.id,
        ))
        if saved is None or saved.posting_date > posting_date:
            raise service.AccountingError("Дата проведения должна следовать за каждым ранее проведённым возвратом.")


_BYN_FIELDS = ("net_byn", "vat_byn", "gross_byn")
_ORIGINAL_FIELDS = ("net_original", "vat_original", "gross_original")


def _return_delta(source, fields, previous_units, current_units, full_units, prior_amounts):
    net, _, gross = fields
    net_units, gross_units = _cents(source[net]), _cents(source[gross])
    previous = _cumulative(previous_units, full_units, net_units, gross_units)
    target = _cumulative(previous_units + current_units, full_units, net_units, gross_units)
    if tuple(prior_amounts.get(source["line_no"], (0, 0, 0))) != previous:
        raise service.AccountingError("Кумулятивная сумма не сходится с предыдущими проведёнными возвратами.")
    delta = [after - before for before, after in zip(previous, target, strict=True)]
    if delta[0] + delta[1] != delta[2] or any(value < 0 for value in delta):
        raise service.AccountingError("Кумулятивный реверс суммы продажи не сошёлся.")
    return dict(zip(fields, map(_text_cents, delta), strict=True))


def _cumulative_return_amounts(basis: dict, current_lines: list[dict], prior: dict, *, zero_origins=None) -> tuple[list[dict], list[dict]]:
    source_to_line = _line_no_by_source(basis)
    original_by_line = {line["line_no"]: line for line in basis.get("lines", [])}
    current_qty_by_line = defaultdict(int)
    current_qty_by_identity = defaultdict(int)
    current_by_quality_id = {}
    line_by_identity = {}
    for item in current_lines:
        identity = (item["line_source"], item["lot"], item["receipt_line_id"])
        line_no = source_to_line.get(item["line_source"])
        if line_no is None:
            raise service.AccountingError("Строка физической приёмки не сопоставлена исходному счёту.")
        quantity_units = _quantity_units(item["expected_quantity"])
        current_qty_by_line[line_no] += quantity_units
        current_qty_by_identity[identity] += quantity_units
        current_by_quality_id[item["intake_line_id"]] = item
        line_by_identity[identity] = line_no

    cumulative_money = []
    for line_no, current_units in sorted(current_qty_by_line.items()):
        source_line = original_by_line[line_no]
        previous_units = sum(
            quantity for identity, quantity in prior["prior_quantity"].items()
            if line_by_identity.get(identity, source_to_line.get(identity[0])) == line_no
        )
        full_units = _quantity_units(source_line["shipped_quantity"])
        if previous_units + current_units > full_units:
            raise service.AccountingError("Native проведённый возврат превысил количество исходной строки отгрузки.")
        money = _return_delta(source_line, _BYN_FIELDS, previous_units, current_units, full_units,
                              prior["prior_commercial"])
        if basis.get("currency") in {"USD", "EUR"}:
            money.update(_return_delta(source_line, _ORIGINAL_FIELDS, previous_units, current_units, full_units,
                                       prior["prior_original"]))
        cumulative_money.append({
            "line_no": line_no,
            **money,
            "previous_quantity": shipment_return_basis._quantity(previous_units),
            "quantity": shipment_return_basis._quantity(current_units),
        })

    cumulative_costs = []
    for item in current_lines:
        identity = (item["line_source"], item["lot"], item["receipt_line_id"])
        basis_lot = next((lot for line in basis.get("lines", []) for lot in line.get("lots", [])
                          if (lot["line_source"], lot["lot"], lot["receipt_line_id"]) == identity), None)
        if basis_lot is None:
            raise service.AccountingError("Партия контроля отсутствует в verified исходной себестоимости.")
        split_posting = basis_lot.get("late_cost_status") == "requires_split_posting" or bool(basis_lot.get("booked_return_groups"))
        prior_units = prior["prior_quantity"].get(identity, 0)
        current_units = current_qty_by_identity[identity]
        full_units = _quantity_units(basis_lot["shipped_quantity"])
        if prior_units + current_units > full_units:
            raise service.AccountingError("Native проведённый возврат превысил количество исходной партии.")
        original_total = _cents(basis_lot["original_cogs_byn"])
        late_total = signed_cost_units(basis_lot.get("posted_late_cost_byn", "0.00"))
        target_original = _proportion(original_total, prior_units + current_units, full_units)
        previous_original = _proportion(original_total, prior_units, full_units)
        if split_posting:
            previous_late = (
                shipment_return_basis.split_return_delta(basis_lot, 0, prior_units, full_units) if prior_units else 0
            )
            target_late = previous_late + shipment_return_basis.split_return_delta(
                basis_lot, prior_units, current_units, full_units)
        else:
            target_late = _proportion(late_total, prior_units + current_units, full_units)
            previous_late = _proportion(late_total, prior_units, full_units)
        prior_late = prior["prior_late_cost"].get(identity, 0)
        reversed_expenses = {source["expense_entry_id"] for source in basis_lot.get("reversed_late_cost_sources", ())}
        removed_late = 0
        if reversed_expenses:
            for trace, qty in prior["prior_late_traces"].get(identity, ()):
                affected = reversed_expenses & {source["expense_entry_id"] for source in trace["sources"]}
                if not affected:
                    continue
                shares = _returned_expense_amounts(trace, qty)
                if not affected <= shares.keys():
                    raise service.AccountingError("Для сторно доли предыдущего возврата требуется сверка округления.")
                removed_late += sum(signed_cost_units(shares[expense]) for expense in affected)
        prior_late -= removed_late
        embedded_reversals = basis_lot.get("embedded_expense_reversals", [])
        prior_original = prior["prior_original_cost"].get(identity, 0) - sum(
            signed_cost_units(row["previous_returns_byn"]) for row in embedded_reversals)
        if prior_original != previous_original or prior_late != previous_late:
            raise service.AccountingError(
                "Verified поздний COGS партии изменился после предыдущего возврата; "
                "нужна отдельная сверка стоимости до следующего проведения."
            )
        original_delta = target_original - previous_original
        late_delta = target_late - previous_late
        source_facts = {}
        physical_group = basis_lot.get("physical_freight_group")
        if resale_basis := basis_lot.get("monetary_resale_basis"):
            source_facts["monetary_resale_basis"] = resale_basis
        if split_posting:
            historical = prior.get("prior_split_cogs", {}).get(identity, {})
            if physical_group and removed_late:
                key = shipment_return_split.group_key(physical_group)
                if set(historical) != {key}:
                    raise service.AccountingError("Статья ранее возвращённой партии не совпадает со сторно доставки.")
                original, adjusted = historical[key]
                historical = {key: (original, adjusted - removed_late)}
            source_facts["split_cogs_groups"] = shipment_return_split.split_cost_groups(
                basis_lot, prior_units, current_units, full_units, historical,
                compensated_history=identity in prior.get("compensated_split_identities", ()),
            )
        if embedded_reversals:
            source_facts["embedded_expense_reversals"] = embedded_reversals
        sources = basis_lot.get("late_cost_sources", [])
        if sources or physical_group:
            physical_reversals = basis_lot.get("reversed_late_cost_sources", []) if physical_group else []
            if sum(signed_cost_units(s["amount_byn"]) for s in sources) != late_total:
                raise service.AccountingError("Суммы исходных расходов не сходятся с надбавкой партии.")
            # Preserve the actual cumulative rounding boundary. Multiple expense entries can
            # share the rounding penny; individual refund amounts cannot be inferred from the sum.
            source_facts["late_cost_basis"] = {
                "sources": sources, "shipped_quantity": basis_lot["shipped_quantity"],
                "previous_return_quantity": shipment_return_basis._quantity(prior_units),
                "whole_lot_late_cogs_byn": _signed_text(late_total),
                "returned_late_cogs_byn": _signed_text(late_delta),
                **({"split_original_byn": basis_lot["original_cogs_byn"]} if split_posting else {}),
                **({"physical_freight_basis": shipment_return_split.PHYSICAL_FREIGHT_RULE}
                   if physical_group else {}),
                **({"physical_freight_reversals": physical_reversals} if physical_reversals else {}),
            }
        origin = (zero_origins or {}).get(identity)
        if (origin is not None and late_total == original_delta == late_delta == 0
                and (original_total == 0 or origin.get("kind") == "rounded_purchase_return")
                and not basis_lot.get("late_cost_sources") and not embedded_reversals):
            source_facts = {"quantity_origin": origin}
        elif original_delta + late_delta <= 0:
            raise service.AccountingError(
                "Нулевая/неположительная стоимость возврата требует отдельного zero-value правила."
            )
        cumulative_costs.append({
            **item,
            **source_facts,
            "line_no": source_to_line[item["line_source"]],
            "quantity": shipment_return_basis._quantity(current_units),
            "original_cogs_byn": _text_cents(original_delta),
            "late_cogs_byn": _signed_text(late_delta),
            "restored_cost_byn": _text_cents(original_delta + late_delta),
            "previous_quantity": shipment_return_basis._quantity(prior_units),
        })
    return cumulative_money, cumulative_costs


def _reverse_side(line: LineInput) -> LineInput:
    return line.model_copy(update={"side": "credit" if line.side == "debit" else "debit"})


def _build_blocks(commercial_rows, terms_by_line, cost_lines, templates, mappings, *, debt_units, return_credit):
    blocks = []
    for item in commercial_rows:
        net = Decimal(item["net_byn"])
        vat = Decimal(item["vat_byn"])
        if net + vat != Decimal(item["gross_byn"]):
            raise service.AccountingError("Коммерческий реверс не совпадает с замороженной суммой.")
        if not (net or vat):
            continue
        terms = terms_by_line[item["line_no"]].model_copy(update={
            "net_amount": net,
            "vat_amount": vat,
        })
        sale_lines, actual_vat, gross = sales.commercial_lines(terms, frozen_vat=vat)
        if actual_vat != vat or gross != Decimal(item["gross_byn"]):
            raise service.AccountingError("Не удалось повторить точные сумму и НДС исходной строки.")
        buyer, *other = [_reverse_side(line) for line in sale_lines]
        gross_units = _cents(gross)
        applied = min(debt_units, gross_units)
        debt_units -= applied
        credit_units = gross_units - applied
        block = [buyer.model_copy(update={"amount": Decimal(_text_cents(applied))})] if applied else []
        if credit_units:
            if return_credit is None:
                raise service.AccountingError("Счёт обязательства перед покупателем не подтверждён.")
            block.append(LineInput(account=return_credit["account"], side="credit",
                                   amount=_text_cents(credit_units),
                                   dimensions={**buyer.dimensions, **return_credit["dimensions"]}))
        blocks.append(block + other)

    posting_costs = []
    for row in cost_lines:
        internal_lot = f"return:{row['quality_line_id']}"
        if len(internal_lot) > 64:
            raise service.AccountingError("Не удалось построить ограниченный internal lot identity возврата.")
        if "quantity_origin" in row:
            posting_costs.append({**row, "internal_lot_id": internal_lot})
            continue
        identity = (row["line_source"], row["lot"], row["receipt_line_id"])
        template = templates.get(identity)
        mapping = mappings.get(identity)
        if template is None or mapping is None:
            raise service.AccountingError("Нет exact исходной inventory/COGS аналитики для принятой партии.")
        dimensions = dict(template["dimensions"])
        dimensions.update({
            "lot": internal_lot,
            "original_lot": row["lot"],
            "original_line_source": row["line_source"],
            "original_receipt_line_id": str(row["receipt_line_id"]),
            "original_source_movement_id": str(row["source_movement_id"]),
            "return_quality_line_id": str(row["quality_line_id"]),
        })
        amount = Decimal(row["restored_cost_byn"])
        quantity = Decimal(row["quantity"])
        block = [LineInput(
            account=template["account"], side="debit", amount=amount, dimensions=dimensions, quantity=quantity,
        )]
        if groups := row.get("split_cogs_groups"):
            expense_lines = [LineInput(
                account=group["account"], side="credit" if signed > 0 else "debit",
                amount=Decimal(abs(signed)).scaleb(-2), dimensions=group["dimensions"],
            ) for group in groups if (signed := signed_cost_units(group["adjusted_byn"]))]
            if sum(signed_cost_units(group["adjusted_byn"]) for group in groups) != _cents(amount):
                raise service.AccountingError("Статьи себестоимости не покрывают возвращаемый остаток.")
            block.extend(expense_lines)
            expense = {}
        else:
            block.append(LineInput(
                account=mapping["expense_account"], side="credit", amount=amount,
                dimensions=mapping["expense_dimensions"],
            ))
            expense = {"expense_account": mapping["expense_account"], "expense_dimensions": mapping["expense_dimensions"]}
        blocks.append(block)
        posting_costs.append({
            **row,
            "internal_lot_id": internal_lot,
            "inventory_account": template["account"],
            "inventory_dimensions": dimensions,
            **expense,
        })
    if not blocks:
        raise service.AccountingError("Нет положительной бухгалтерской суммы для проведения возврата.")
    return blocks, posting_costs


def _page_postings(blocks, *, source, document_date, operation_date, posting_date, policy_id,
                   basis_digest, explanation, has_return_credit=False, rule=None):
    pages, page = [], []
    for block in blocks:
        if not block or len(block) > _MAX_LINES_PER_PAGE:
            raise service.AccountingError("Недопустимый размер блока бухгалтерских проводок возврата.")
        if len(page) + len(block) > _MAX_LINES_PER_PAGE:
            pages.append(page)
            page = []
        page.extend(block)
    if page:
        pages.append(page)
    if len(pages) > _MAX_PAGES:
        raise service.AccountingError("Количество страниц проведения возврата превысило лимит 100.")
    result = []
    for index, lines in enumerate(pages):
        posting = PostingInput(
            source=source if index == 0 else f"{source}:part:{index + 1}",
            source_version=1,
            operation="customer_return",
            document_date=document_date,
            operation_date=operation_date,
            posting_date=posting_date,
            policy_id=policy_id,
            rule_version=f"{rule or ('shipment-return-v2' if has_return_credit else 'shipment-return-v1')}:{basis_digest}",
            explanation=explanation,
            lines=lines,
        )
        result.append({"posting": posting.model_dump(mode="json"), "digest": service.digest(posting)})
    return result


async def _prepare(session, organization_id: int, key: UUID, intake_key: UUID,
                   data: ReturnPostingPreviewCommand, actor: str, core):
    await _require_schema(session)
    source_key, intake_request_key = str(key), str(intake_key)
    today = datetime.now(_MINSK).date()
    if data.posting_date != today:
        raise service.AccountingError("Операционный возврат проводится текущей датой по Минску; backdate не поддержан.")

    document, basis = await _shipment_return_context(
        organization_id, key, (session, actor, "accountant"), core, data.posting_date,
    )
    foreign = basis["currency"] in {"USD", "EUR"}
    if (basis["currency"] != "BYN" and not foreign) or basis["act_digest"] != document["receipt"].get("digest"):
        raise service.AccountingError("Для возврата не подтверждена исходная отгрузка.")
    act = document["receipt"]
    source = f"wms:physical-shipment:{organization_id}:{source_key}"
    saved = await session.scalar(select(ShipmentAccountingReceipt).where(
        ShipmentAccountingReceipt.organization_id == organization_id,
        ShipmentAccountingReceipt.source == source,
    ).with_for_update())
    if saved is None:
        raise service.AccountingError("Сначала проведите исходную физическую отгрузку.")
    await shipment_commands.verify_saved(session, saved)
    if saved.act_digest != act["digest"] or saved.snapshot.get("act", {}).get("snapshot") != act["snapshot"]:
        raise service.AccountingError("Ledger anchor не относится к текущей версии исходного акта.")

    intake = await session.scalar(select(ShipmentReturnIntake).where(
        ShipmentReturnIntake.organization_id == organization_id,
        ShipmentReturnIntake.source_key == source_key,
        ShipmentReturnIntake.request_key == intake_request_key,
    ).with_for_update())
    if intake is None:
        raise service.AccountingError("Физическая приёмка возврата не найдена.")
    if (intake.act_id != act.get("act_id") or intake.act_digest != act["digest"]
            or intake.status != "pending_control"):
        raise service.AccountingError("Физическая приёмка относится к другой версии отгрузки.")
    intake_snapshot = await _load_receipt(session, intake)
    if data.posting_date < intake.accepted_on:
        raise service.AccountingError("Дата проводки не может предшествовать фактической приёмке возврата.")

    intake_lines = (await session.scalars(select(ShipmentReturnIntakeLine).where(
        ShipmentReturnIntakeLine.intake_id == intake.id,
    ).order_by(ShipmentReturnIntakeLine.id))).all()
    if not intake_lines:
        raise service.AccountingError("Приёмка возврата не содержит подтверждённых физических строк.")
    decision = await session.scalar(select(ShipmentReturnQualityDecision).where(
        ShipmentReturnQualityDecision.organization_id == organization_id,
        ShipmentReturnQualityDecision.intake_id == intake.id,
    ).with_for_update())
    if decision is None or decision.status != "final":
        raise service.AccountingError("До бухгалтерского проведения завершите контроль каждой принятой партии.")
    quality_units = _quality_units(basis, intake_lines)
    quality = await _quality_record(session, decision, intake_lines, quality_units)
    quality_source_rows = (await session.scalars(select(ShipmentReturnQualityDecisionLine).where(
        ShipmentReturnQualityDecisionLine.decision_id == decision.id,
    ).order_by(ShipmentReturnQualityDecisionLine.id))).all()
    quality_id_by_intake_line = {row.intake_line_id: row.id for row in quality_source_rows}
    if (len(quality_id_by_intake_line) != len(intake_lines)
            or set(quality_id_by_intake_line) != {line.id for line in intake_lines}):
        raise service.AccountingError("QC-ledger provenance does not cover exact intake lines.")
    if (decision.intake_digest != intake.record_digest or decision.source_key != source_key
            or decision.intake_request_key != intake_request_key or decision.warehouse_id != intake.warehouse_id
            or decision.warehouse != intake.warehouse):
        raise service.AccountingError("QC-квитанция относится к другой приёмке.")
    if (decision.decided_at is None
            or decision.decided_at.astimezone(_MINSK).date() > data.posting_date):
        raise service.AccountingError("Дата бухгалтерского проведения должна быть не раньше финального решения QC.")

    baseline_snapshot = await _verify_baseline(session, organization_id, intake, basis)
    source_receipt = await session.scalar(select(ShipmentReturnAccountingReceipt).where(
        ShipmentReturnAccountingReceipt.organization_id == organization_id,
        ShipmentReturnAccountingReceipt.quality_decision_id == decision.id,
    ))
    if source_receipt is not None:
        raise service.AccountingError("Эта QC-квитанция уже имеет окончательное бухгалтерское проведение.")

    prior = await _prior_postings(session, organization_id, source_key, saved.id, act["digest"])
    prior_quality_ids = {row.quality_decision_id for row in prior["receipts"]}
    await _earlier_intakes(session, organization_id, source_key, intake, prior_quality_ids, data.posting_date)

    current_lines = quality["lines"]
    if set(line["intake_line_id"] for line in current_lines) != {line.id for line in intake_lines}:
        raise service.AccountingError("QC-снимок не покрывает каждую физическую строку приёмки.")
    for line in current_lines:
        if (Decimal(line["ready_for_available_stock_quantity"]) != Decimal(line["expected_quantity"])
                or Decimal(line["rework_quantity"]) != 0
                or Decimal(line["return_to_supplier_quantity"]) != 0
                or Decimal(line["writeoff_quantity"]) != 0):
            raise service.AccountingError(
                "0234 проводит только возврат, где вся принятая строка отнесена к готовой к stock admission; "
                "rework, supplier return и writeoff требуют отдельной модели."
            )

    current_quality = []
    intake_line_by_id = {line.id: line for line in intake_lines}
    for item in current_lines:
        line = intake_line_by_id[item["intake_line_id"]]
        if (line.line_source != item["line_source"] or line.lot != item["lot"]
                or line.receipt_line_id != item["receipt_line_id"]
                or line.source_movement_id != item["source_movement_id"]
                or Decimal(line.accepted_quantity) != Decimal(item["expected_quantity"])):
            raise service.AccountingError("Строка QC изменила точное физическое происхождение.")
        current_quality.append({**item, "quality_line_id": quality_id_by_intake_line[line.id],
                                "warehouse": line.warehouse, "warehouse_id": line.warehouse_id,
                                "sku_code": line.sku_code, "unit": quality_units[line.id]})

    if not foreign:
        prior["compensated_split_identities"] = await _compensate_overlapping_split_history(
            session, organization_id, basis, current_quality, prior,
        )
    selected_keys = {(item["line_source"], item["lot"], item["receipt_line_id"]) for item in current_quality}
    selected_lots = [(line["sku"], lot) for line in basis["lines"] for lot in line["lots"]
                     if (lot["line_source"], lot["lot"], lot["receipt_line_id"]) in selected_keys]
    if not foreign:
        await _compensate_weighted_reversal_return_history(
            session, organization_id, saved.id, data.posting_date, selected_lots, prior,
        )
    zero_origins = {}
    zero_candidates = [lot for _, lot in selected_lots if lot["original_cogs_byn"] == "0.00"
                       and not lot.get("late_cost_sources")]
    if not foreign and zero_candidates and await session.scalar(text("""
        SELECT to_regprocedure('accounting.quantity_customer_return_origin(integer,integer,text,integer,integer)') IS NOT NULL
    """)):
        for lot in zero_candidates:
            origin = await session.scalar(text("""
                SELECT accounting.quantity_customer_return_origin(:org,:shipment,:physical,:line,:movement)
            """), {"org": organization_id, "shipment": saved.id, "physical": lot["line_source"],
                   "line": lot["receipt_line_id"], "movement": lot["source_movement_id"]})
            if origin is not None:
                zero_origins[lot["line_source"], lot["lot"], lot["receipt_line_id"]] = origin
    if not foreign and await session.scalar(text("""
        SELECT to_regprocedure(
            'accounting.rounded_purchase_return_origin(integer,integer,text,integer,integer,numeric,date,integer)'
        ) IS NOT NULL
    """)):
        quality_by_source = {_identity(item): item for item in current_quality}
        for _, lot in selected_lots:
            identity = _identity(lot)
            reversed_sources = [
                {key: source[key] for key in ("expense_entry_id", "reversed_by")}
                for source in lot.get("reversed_late_cost_sources", ())
            ]
            if (identity in zero_origins or not lot.get("primary_source_line") or lot.get("late_cost_sources")
                    or lot.get("embedded_expense_reversals")):
                continue
            prior_units = prior["prior_quantity"].get(identity, 0)
            current_quantity = quality_by_source[identity]["expected_quantity"]
            current_units = _quantity_units(current_quantity)
            total = _cents(lot["original_cogs_byn"])
            full = _quantity_units(lot["shipped_quantity"])
            if _proportion(total, prior_units, full) != _proportion(total, prior_units + current_units, full):
                continue
            origin = await session.scalar(text("""
                SELECT accounting.rounded_purchase_return_origin(:org,:shipment,:physical,:line,:movement,
                    CAST(:quantity AS numeric),:posting_date,NULL)
            """), {"org": organization_id, "shipment": saved.id, "physical": lot["line_source"],
                   "line": lot["receipt_line_id"], "movement": lot["source_movement_id"],
                   "quantity": current_quantity, "posting_date": data.posting_date})
            if origin is not None and origin.get("physical_freight_reversals", []) == reversed_sources:
                zero_origins[identity] = origin
    cumulative_money, cumulative_costs = _cumulative_return_amounts(basis, current_quality, prior, zero_origins=zero_origins)
    split_posting = any(row.get("split_cogs_groups") for row in cumulative_costs)
    if split_posting and (foreign or not await _split_return_schema_ready(session)):
        raise service.AccountingError("Для проведения по статьям возврата требуется проверенная схема PostgreSQL.")
    cost_keys = {_identity(row) for row in cumulative_costs if "quantity_origin" not in row}
    monetary_lots = [(sku, lot) for sku, lot in selected_lots if _identity(lot) in cost_keys]
    mappings = _mapping_by_identity(saved, monetary_lots)
    templates = _inventory_templates(saved, monetary_lots, mappings)
    if foreign:
        totals = {
            field: _text_cents(sum(_cents(line[field]) for line in cumulative_money))
            for field in (*_BYN_FIELDS, *_ORIGINAL_FIELDS)
        }
        totals["restored_cost_byn"] = _text_cents(sum(_cents(line["restored_cost_byn"]) for line in cumulative_costs))
        settlement = await fx_return_settlement.preview(
            session, organization_id, basis, totals, data.posting_date, for_posting=True,
        )
        policy, accounts_for_sale = await automatic_shipments.effective_settings(session, organization_id, data.posting_date)
        settings = CurrencyRevaluationPolicyInput.model_validate(policy.currency_revaluation)
        accounts, _, _, _ = await fx_revaluation.validate_policy_accounts(
            session, organization_id, data.posting_date, settings,
        )
        quote = settlement["rate"]
        if quote is None and _cents(settlement["debt_reduction_original"]):
            quote = await nbrb.cached_quote(session, basis["currency"], data.posting_date)
            if quote is None:
                raise service.AccountingError("Нужен сохранённый курс НБРБ на дату проводки валютного возврата.")
        fx_basis = saved.snapshot["fx_basis"]
        buyer = fx_shipment_posting.buyer_dimensions(fx_basis["valuation"]["transaction_basis"])
        dimensions = {**buyer, "settlement_document": settlement["invoice_ref"]}
        credit_account = accounts_for_sale.return_credit_account
        if _cents(settlement["refund_liability_original"]) and (
            credit_account not in settings.monetary_accounts or credit_account == settings.customer_advance_account
        ):
            raise service.AccountingError("Настройте отдельный валютный счёт обязательства по возврату покупателю.")
        credit_dimensions = {
            **buyer, "original_settlement_document": settlement["invoice_ref"],
            "settlement_document": f"{service.RETURN_CREDIT_PREFIX}{basis['invoice_id']}:{decision.id}",
            "original_invoice_version": str(basis["invoice_version"]),
        }
        commercial_blocks = fx_return_journal.commercial_blocks(
            cumulative_money, fx_basis["draft_lines"], settlement, settlement["account"],
            dimensions, credit_account, credit_dimensions, quote, settings,
            max_lines_per_page=_MAX_LINES_PER_PAGE,
        )
        inventory_blocks, posting_costs = _build_blocks(
            [], {}, cumulative_costs, templates, mappings, debt_units=0, return_credit=None,
        )
        expected_categories = defaultdict(set)
        source_categories = {"sales_revenue": "income", "vat_on_revenue": "income", "vat_payable": "liability"}
        for line in fx_basis["draft_lines"]:
            if line["role"] in source_categories:
                expected_categories[line["account"]].add(source_categories[line["role"]])
        for line in posting_costs:
            expected_categories[line["inventory_account"]].add("asset")
            expected_categories[line["expense_account"]].add("expense")
        expected_categories[settlement["account"]].add("asset")
        for position in settlement.get("debt_positions", ()):
            expected_categories[position["account"]].add("asset")
        expected_categories[credit_account].add("liability")
        expected_categories[settings.gain_account].add("income")
        expected_categories[settings.loss_account].add("expense")
        blocks = commercial_blocks + inventory_blocks
        used_accounts = set()
        for block in blocks:
            for line in block:
                account = accounts.get(line.account)
                if (account is None or account.cash or set(account.required_dimensions) - line.dimensions.keys()
                        or account.quantity_tracking != (line.quantity is not None)
                        or (line.currency != "BYN" and not account.currency_tracking)
                        or expected_categories[line.account] != {account.category}):
                    raise service.AccountingError(f"Сверьте счёт {line.account} и его аналитику для валютного возврата.")
                used_accounts.add(line.account)

        source = f"accounting:shipment-return:{organization_id}:{source_key}:{decision.id}"
        evidence = {
            "organization_id": organization_id, "actor": actor,
            "source_key": source_key, "act_digest": act["digest"], "shipment_receipt_id": saved.id,
            "shipment_receipt_basis_digest": saved.basis_digest, "original_basis_digest": _digest(basis),
            "intake_id": intake.id, "intake_digest": intake.record_digest,
            "intake_request_key": intake_request_key, "quality_decision_id": decision.id,
            "quality_digest": decision.decision_digest, "baseline_record_id": intake.baseline_record_id,
            "baseline_record_digest": intake.baseline_record_digest, "request_key": str(data.request_key),
            "posting_date": data.posting_date.isoformat(), "prior_receipt_ids": [row.id for row in prior["receipts"]],
            "command_digest": _command_digest(organization_id, source_key, intake_request_key, actor, data),
            "policy_id": policy.id, "source": source, "journal_quote": quote,
            "journal_account_versions": {code: accounts[code].id for code in sorted(used_accounts)},
            "journal_lines_digest": _digest([line.model_dump(mode="json") for block in blocks for line in block]),
            "settlement": settlement, "totals": totals, "commercial_lines": cumulative_money,
            "return_lines": posting_costs, "journal_purpose": "review",
        }
        basis_digest = _digest(evidence)
        postings = _page_postings(
            blocks, source=source, document_date=intake.accepted_on,
            operation_date=intake.accepted_on, posting_date=data.posting_date, policy_id=policy.id,
            basis_digest=basis_digest, explanation=f"Валютный возврат по контролю WMS {intake.id}, акт {act['act_id']}",
            rule=fx_return_journal.RULE,
        )
        return {
            **evidence, "fx_return_basis": evidence, "basis_digest": basis_digest,
            "document_date": intake.accepted_on.isoformat(), "operation_date": intake.accepted_on.isoformat(),
            "status": "fx_valuation", "currency": basis["currency"],
            "confirmation_available": await _foreign_return_schema_ready(session, split="debt_positions" in settlement),
            "postings": postings,
            "stock_movement_created": False, "refund_created": False, "sellable_release_enabled": False,
        }

    terms_by_line = _commercial_terms(saved, basis)
    receivable = await _current_receivable(session, organization_id, basis["invoice_id"],
                                           data.posting_date, terms_by_line)
    gross_units = sum(_cents(row["gross_byn"]) for row in cumulative_money)
    debt_before = _cents(receivable["amount_byn"])
    applied_to_debt = min(gross_units, debt_before)
    credit_units = gross_units - applied_to_debt

    policy = await session.scalar(select(Policy).where(
        Policy.organization_id == organization_id,
        Policy.effective_from <= data.posting_date,
    ).order_by(Policy.effective_from.desc(), Policy.id.desc()).limit(1))
    if policy is None:
        raise service.AccountingError("Нет действующей утверждённой политики бухгалтерского учёта.")

    return_credit = None
    if credit_units:
        try:
            settings = DocumentPostingPolicyInput.model_validate(policy.document_posting or {}).sales
        except ValidationError as exc:
            raise service.AccountingError("Настройки проводок в действующей учётной политике повреждены.") from exc
        account = settings.return_credit_account if settings else None
        if not account or not sales.belongs(account, "62") or account == receivable["account"]:
            raise service.AccountingError(
                "В действующей учётной политике не настроен счёт обязательства перед покупателем."
            )
        return_credit = {
            "account": account,
            "amount_byn": _text_cents(credit_units),
            "applied_to_debt_byn": _text_cents(applied_to_debt),
            "invoice_id": basis["invoice_id"],
            "invoice_version": basis["invoice_version"],
            "dimensions": {
                "counterparty": receivable["counterparty"],
                "contract": receivable["contract"],
                "original_settlement_document": receivable["settlement_document"],
                "settlement_document": f"{service.RETURN_CREDIT_PREFIX}{basis['invoice_id']}:{decision.id}",
                "original_invoice_version": str(basis["invoice_version"]),
            },
        }

    source = f"accounting:shipment-return:{organization_id}:{source_key}:{decision.id}"
    command_digest = _command_digest(organization_id, source_key, intake_request_key, actor, data)
    blocks, posting_costs = _build_blocks(
        cumulative_money, terms_by_line, cumulative_costs, templates, mappings,
        debt_units=applied_to_debt, return_credit=return_credit,
    )
    basis_facts = {
        "organization_id": organization_id,
        "source_key": source_key,
        "source": source,
        "shipment_receipt_id": saved.id,
        "shipment_receipt_basis_digest": saved.basis_digest,
        "act_digest": act["digest"],
        "intake_id": intake.id,
        "intake_request_key": intake_request_key,
        "intake_digest": intake.record_digest,
        "quality_decision_id": decision.id,
        "quality_digest": decision.decision_digest,
        "baseline_record_id": intake.baseline_record_id,
        "baseline_record_digest": intake.baseline_record_digest,
        "prior_receipt_ids": [row.id for row in prior["receipts"]],
        "command": _command_json(data),
        "actor": actor,
        "invoice_id": basis["invoice_id"],
        "invoice_version": basis["invoice_version"],
        "policy_id": policy.id,
        "receivable": receivable,
        **({"return_credit": return_credit} if return_credit else {}),
        "commercial_lines": cumulative_money,
        "return_lines": posting_costs,
        "original_basis_digest": _digest(basis),
    }
    basis_digest = _digest(basis_facts)
    explanation = f"Бухгалтерский возврат по контролю WMS {intake.id}, акт {act['act_id']}"
    postings = _page_postings(
        blocks,
        source=source,
        document_date=intake.accepted_on,
        operation_date=intake.accepted_on,
        posting_date=data.posting_date,
        policy_id=policy.id,
        basis_digest=basis_digest,
        explanation=explanation,
        has_return_credit=return_credit is not None,
        rule=shipment_return_split.RULE if split_posting else None,
    )
    for page in postings:
        posting = PostingInput.model_validate(page["posting"])
        accounts, _ = await service.validate_posting(
            session, organization_id, posting, customer_return=True,
        )
        for line in posting.lines:
            account = accounts[line.account]
            if account.cash:
                raise service.AccountingError("Проведение возврата не может затрагивать кассу или банк.")
            if return_credit and line.account == return_credit["account"] and (
                account.category != "liability" or account.quantity_tracking or line.side != "credit"
            ):
                raise service.AccountingError("Счёт обязательства по возврату несовместим с учётной политикой.")
            if line.quantity is not None and (
                account.category != "asset" or not account.quantity_tracking or line.side != "debit"
            ):
                raise service.AccountingError("Возвратная inventory-строка не подтверждает debit количественного актива.")
    return {
        **basis_facts,
        "intake_snapshot": intake_snapshot,
        "baseline_snapshot": baseline_snapshot,
        "quality_record": quality,
        "quality_lines": current_quality,
        "postings": postings,
        "basis_digest": basis_digest,
        "command_digest": command_digest,
        "operation_date": intake.accepted_on.isoformat(),
        "document_date": intake.accepted_on.isoformat(),
        "posting_date": data.posting_date.isoformat(),
        "policy_id": policy.id,
        "anchor_entry_id": None,
        "status": "preview",
        "posted": False,
        "receivable_after_byn": _text_cents(debt_before - applied_to_debt),
        "physical_stock_movement_created": False,
        "sellable_stock_released": False,
        "bank_payment_created": False,
        "refund_effect": False,
    }


def _preview_response(plan: dict) -> dict:
    return {
        "status": plan["status"],
        "source_key": plan["source_key"],
        "act_digest": plan["act_digest"],
        "shipment_receipt_id": plan["shipment_receipt_id"],
        "intake_id": plan["intake_id"],
        "intake_request_key": plan["intake_request_key"],
        "intake_digest": plan["intake_digest"],
        "quality_decision_id": plan["quality_decision_id"],
        "quality_digest": plan["quality_digest"],
        "baseline_record_id": plan["baseline_record_id"],
        "baseline_record_digest": plan["baseline_record_digest"],
        "request_key": plan["command"]["request_key"],
        "posting_date": plan["posting_date"],
        "policy_id": plan["policy_id"],
        "basis_digest": plan["basis_digest"],
        "receivable": {
            **plan["receivable"],
            "after_posting_byn": plan["receivable_after_byn"],
        },
        **({"return_credit": plan["return_credit"]} if "return_credit" in plan else {}),
        "commercial_lines": plan["commercial_lines"],
        "return_lines": plan["return_lines"],
        "totals": {
            "net_byn": _text_cents(sum(_cents(item["net_byn"]) for item in plan["commercial_lines"])),
            "vat_byn": _text_cents(sum(_cents(item["vat_byn"]) for item in plan["commercial_lines"])),
            "gross_byn": _text_cents(sum(_cents(item["gross_byn"]) for item in plan["commercial_lines"])),
            "restored_cost_byn": _text_cents(sum(_cents(item["restored_cost_byn"]) for item in plan["return_lines"])),
        },
        "postings": plan["postings"],
        "basis": "verified_posted_invoice_and_ledger_plus_wms_intake_quality",
        "refund_created": False,
        "stock_movement_created": False,
        "sellable_release_enabled": False,
    }


async def _save(session, core, plan: dict, data: ReturnPostingConfirmCommand, actor: str) -> dict:
    source = plan["source"]
    if await session.scalar(select(Entry.id).where(
        Entry.organization_id == plan["organization_id"],
        or_(Entry.source == source, Entry.source.like(source + ":part:%")),
    ).limit(1)):
        raise service.AccountingError("Найдена orphan-проводка возврата без квитанции; автоматическое принятие запрещено.")
    control = await session.scalar(select(SourceControl).where(
        SourceControl.organization_id == plan["organization_id"], SourceControl.source == source,
    ).with_for_update())
    if control is not None:
        raise service.AccountingError("SourceControl для этой команды уже существует без квитанции возврата.")
    event_bus = getattr(core.services, "event_bus", None)
    control = SourceControl(
        organization_id=plan["organization_id"], source=source,
        version=1, month=data.posting_date.strftime("%Y-%m"), entry_id=None,
    )
    session.add(control)
    await session.flush()

    page_rows = []
    posted_return_lines = {}
    for index, page in enumerate(plan["postings"]):
        posting = PostingInput.model_validate(page["posting"])
        entry = await service.post(
            session, plan["organization_id"], posting, actor, event_bus, customer_return=True,
        )
        if entry.digest != page["digest"]:
            raise service.AccountingError("Сохранённая ledger-страница отличается от подтверждённого preview.")
        page_rows.append({**page, "entry_id": entry.id})
        rows = (await session.scalars(select(Line).where(Line.entry_id == entry.id).order_by(Line.id))).all()
        for line in rows:
            raw_id = (line.dimensions or {}).get("return_quality_line_id")
            if raw_id is not None:
                try:
                    quality_line_id = int(raw_id)
                except (ValueError, TypeError) as exc:
                    raise service.AccountingError("Возвратная inventory-строка имеет неверный source-line ID.") from exc
                if quality_line_id in posted_return_lines:
                    raise service.AccountingError("К QC-строке создано несколько accounting inventory lines.")
                posted_return_lines[quality_line_id] = (entry.id, line)
    expected_quality_ids = {row["quality_line_id"] for row in plan["return_lines"] if "quantity_origin" not in row}
    if set(posted_return_lines) != expected_quality_ids:
        raise service.AccountingError("Проводка не создала одну точную accounting line на каждую QC-строку.")
    control.entry_id = page_rows[0]["entry_id"]

    return_lines = []
    for row in plan["return_lines"]:
        entry_id, line = posted_return_lines.get(row["quality_line_id"], (control.entry_id, None))
        return_lines.append({
            "quality_line_id": row["quality_line_id"],
            "intake_line_id": row["intake_line_id"],
            "line_no": row["line_no"],
            "line_source": row["line_source"],
            "original_lot": row["lot"],
            "receipt_line_id": row["receipt_line_id"],
            "source_movement_id": row["source_movement_id"],
            "warehouse_id": row["warehouse_id"],
            "warehouse": row["warehouse"],
            "sku_code": row["sku_code"],
            "unit": row["unit"],
            "quantity": row["quantity"],
            "internal_lot_id": row["internal_lot_id"],
            "original_cogs_byn": row["original_cogs_byn"],
            "late_cogs_byn": row["late_cogs_byn"],
            "restored_cost_byn": row["restored_cost_byn"],
            "accounting_entry_id": entry_id,
            "accounting_line_id": line.id if line is not None else None,
        })
    fx_basis = plan.get("fx_return_basis")
    if fx_basis is None:
        amounts = {
            "totals": _preview_response(plan)["totals"],
            "receivable": {**plan["receivable"], "after_posting_byn": plan["receivable_after_byn"]},
            **({"return_credit": plan["return_credit"]} if "return_credit" in plan else {}),
        }
    else:
        amounts = {"totals": fx_basis["totals"], "receivable": fx_basis["settlement"], "fx_return_basis": fx_basis}
    snapshot = {
        "organization_id": plan["organization_id"],
        "source_key": plan["source_key"],
        "source": source,
        "shipment_receipt_id": plan["shipment_receipt_id"],
        "act_digest": plan["act_digest"],
        "intake_id": plan["intake_id"],
        "intake_request_key": plan["intake_request_key"],
        "intake_digest": plan["intake_digest"],
        "quality_decision_id": plan["quality_decision_id"],
        "quality_digest": plan["quality_digest"],
        "baseline_record_id": plan["baseline_record_id"],
        "baseline_record_digest": plan["baseline_record_digest"],
        "request_key": str(data.request_key),
        "request_digest": _digest({
            "command_digest": plan["command_digest"],
            "expected_basis_digest": data.expected_basis_digest,
        }),
        "basis_digest": plan["basis_digest"],
        "document_date": plan["document_date"],
        "operation_date": plan["operation_date"],
        "posting_date": plan["posting_date"],
        "policy_id": plan["policy_id"],
        "actor": actor,
        "command": {**data.model_dump(mode="json")},
        "commercial_lines": plan["commercial_lines"],
        **amounts,
        "pages": page_rows,
        "return_lines": return_lines,
        "source_control": {"source": source, "version": 1, "month": data.posting_date.strftime("%Y-%m")},
        "refund_effect": False,
        "physical_stock_movement_created": False,
        "sellable_stock_released": False,
    }
    if attribution := [{"quality_line_id": line["quality_line_id"], **line["late_cost_basis"]}
                       for line in plan["return_lines"] if "late_cost_basis" in line]:
        snapshot["late_cost_attribution"] = attribution
    if split_cogs := [{"quality_line_id": line["quality_line_id"], "groups": line["split_cogs_groups"]}
                      for line in plan["return_lines"] if line.get("split_cogs_groups")]:
        snapshot["split_cogs"] = split_cogs
    if quantity_origins := [{"quality_line_id": line["quality_line_id"], "origin": line["quantity_origin"]}
                            for line in plan["return_lines"] if "quantity_origin" in line]:
        snapshot["quantity_origins"] = quantity_origins
    if corrections := [{"quality_line_id": line["quality_line_id"], "sources": line["embedded_expense_reversals"]}
                       for line in plan["return_lines"] if "embedded_expense_reversals" in line]:
        snapshot["embedded_expense_reversals"] = corrections
    if resale_origins := [{"quality_line_id": line["quality_line_id"], "basis": line["monetary_resale_basis"]}
                          for line in plan["return_lines"] if "monetary_resale_basis" in line]:
        snapshot["monetary_resale_origins"] = resale_origins
    request_digest = snapshot["request_digest"]
    digest = _digest({"snapshot": snapshot, "request_digest": request_digest})
    row = ShipmentReturnAccountingReceipt(
        organization_id=plan["organization_id"],
        shipment_receipt_id=plan["shipment_receipt_id"],
        intake_id=plan["intake_id"],
        quality_decision_id=plan["quality_decision_id"],
        baseline_record_id=plan["baseline_record_id"],
        source_key=plan["source_key"],
        intake_request_key=plan["intake_request_key"],
        source=source,
        act_digest=plan["act_digest"],
        intake_digest=plan["intake_digest"],
        quality_digest=plan["quality_digest"],
        baseline_record_digest=plan["baseline_record_digest"],
        request_key=str(data.request_key),
        request_digest=request_digest,
        basis_digest=plan["basis_digest"],
        document_date=date.fromisoformat(plan["document_date"]),
        operation_date=date.fromisoformat(plan["operation_date"]),
        posting_date=data.posting_date,
        policy_id=plan["policy_id"],
        anchor_entry_id=page_rows[0]["entry_id"],
        snapshot=snapshot,
        digest=digest,
        actor=actor,
    )
    session.add(row)
    await session.flush()
    for item in return_lines:
        session.add(ShipmentReturnAccountingLine(
            receipt_id=row.id,
            quality_line_id=item["quality_line_id"],
            intake_line_id=item["intake_line_id"],
            accounting_entry_id=item["accounting_entry_id"],
            accounting_line_id=item["accounting_line_id"],
            line_no=item["line_no"],
            line_source=item["line_source"],
            original_lot=item["original_lot"],
            receipt_line_id=item["receipt_line_id"],
            source_movement_id=item["source_movement_id"],
            warehouse_id=item["warehouse_id"],
            warehouse=item["warehouse"],
            sku_code=item["sku_code"],
            unit=item["unit"],
            quantity=Decimal(item["quantity"]),
            internal_lot_id=item["internal_lot_id"],
            original_cogs_byn=Decimal(item["original_cogs_byn"]),
            late_cogs_byn=Decimal(item["late_cogs_byn"]),
            restored_cost_byn=Decimal(item["restored_cost_byn"]),
        ))
    await session.flush()
    saved = await _saved_record(session, row)
    return {**saved, "replayed": False}


@router.post(RETURN_POSTING_PATH + "/preview")
async def preview_return_posting(
    org_id: int, key: UUID, intake_key: UUID, data: ReturnPostingPreviewCommand,
    response: Response, ctx=Depends(member), core=Depends(get_core),
):
    response.headers["Cache-Control"] = "private, no-store"
    session, actor, role = ctx
    if role == "reader":
        raise HTTPException(403, "Accounting editor access required")
    await _require_schema(session)
    source_key, intake_request_key = str(key), str(intake_key)
    existing_request = await session.scalar(select(ShipmentReturnAccountingReceipt).where(
        ShipmentReturnAccountingReceipt.organization_id == org_id,
        ShipmentReturnAccountingReceipt.request_key == str(data.request_key),
    ))
    if existing_request is not None:
        record = await _saved_record(session, existing_request)
        if (existing_request.source_key != source_key
                or existing_request.intake_request_key != intake_request_key
                or existing_request.actor != actor
                or existing_request.snapshot.get("command", {}).get("posting_date") != data.posting_date.isoformat()
                or existing_request.snapshot.get("command", {}).get("request_key") != str(data.request_key)):
            raise HTTPException(409, "Идентификатор возврата уже использован с другим документом или содержимым.")
        return {"status": "posted", "receipt": record, "replayed": True}
    quality_existing = await session.scalar(select(ShipmentReturnAccountingReceipt).where(
        ShipmentReturnAccountingReceipt.organization_id == org_id,
        ShipmentReturnAccountingReceipt.source_key == source_key,
        ShipmentReturnAccountingReceipt.intake_request_key == intake_request_key,
    ))
    if quality_existing is not None:
        raise HTTPException(409, "Эта физическая приёмка уже проведена другой командой.")
    try:
        plan = await _prepare(session, org_id, key, intake_key, data, actor, core)
        if plan["status"] == "fx_valuation":
            return {name: value for name, value in plan.items() if name != "fx_return_basis"}
        return _preview_response(plan)
    except HTTPException:
        raise
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        raise HTTPException(409, str(exc) if isinstance(exc, service.AccountingError)
                            else "Не удалось подтвердить акт, QC, account analytics и COGS возврата.") from exc


@router.post(RETURN_POSTING_PATH + "/confirm", status_code=201)
async def confirm_return_posting(
    org_id: int, key: UUID, intake_key: UUID, data: ReturnPostingConfirmCommand,
    response: Response, ctx=Depends(member), core=Depends(get_core),
):
    response.headers["Cache-Control"] = "private, no-store"
    session, actor, role = ctx
    if role == "reader":
        raise HTTPException(403, "Accounting editor access required")
    await _require_schema(session)
    await service.lock_organization(session, org_id)
    source_key, intake_request_key = str(key), str(intake_key)
    existing = await session.scalar(select(ShipmentReturnAccountingReceipt).where(
        ShipmentReturnAccountingReceipt.organization_id == org_id,
        ShipmentReturnAccountingReceipt.request_key == str(data.request_key),
    ).with_for_update())
    if existing is not None:
        record = await _saved_record(session, existing)
        expected_request_digest = _digest({
            "command_digest": _command_digest(
                org_id, source_key, intake_request_key, actor, ReturnPostingPreviewCommand(
                    request_key=data.request_key, posting_date=data.posting_date,
                ),
            ),
            "expected_basis_digest": data.expected_basis_digest,
        })
        if (existing.source_key != source_key or existing.intake_request_key != intake_request_key
                or existing.actor != actor or existing.request_digest != expected_request_digest
                or existing.basis_digest != data.expected_basis_digest):
            raise HTTPException(409, "Идентификатор проведения уже использован с другим содержимым.")
        return {"status": "posted", "receipt": {**record, "replayed": True}, "replayed": True}

    try:
        preview_data = ReturnPostingPreviewCommand(request_key=data.request_key, posting_date=data.posting_date)
        plan = await _prepare(session, org_id, key, intake_key, preview_data, actor, core)
        foreign = plan["status"] == "fx_valuation"
        if foreign and not plan["confirmation_available"]:
            raise HTTPException(503, "Для проведения валютного возврата требуется защита проводок миграции 0248.")
        if data.expected_basis_digest != plan["basis_digest"]:
            raise HTTPException(409, "Основание изменилось после preview; перечитайте расчёт возврата.")
        if await session.scalar(select(ShipmentReturnAccountingReceipt.id).where(
            ShipmentReturnAccountingReceipt.organization_id == org_id,
            ShipmentReturnAccountingReceipt.quality_decision_id == plan["quality_decision_id"],
        ).limit(1)) is not None:
            raise HTTPException(409, "Эта QC-квитанция уже проведена.")
        record = await _save(session, core, plan, data, actor)
        if "split_cogs" in record:
            try:
                await session.execute(text("""
                    SET CONSTRAINTS accounting.require_split_return_entry_package,
                                    accounting.require_split_return_receipt_package IMMEDIATE
                """))
            except DBAPIError as exc:
                if getattr(exc.orig, "sqlstate", None) not in {"P0001", "P0002", "P0003"}:
                    raise
                raise service.AccountingError("Требуется сверка статьи и количества в журнале возврата.") from exc
        if foreign:
            try:
                await session.execute(text("""
                    SET CONSTRAINTS accounting.require_fx_return_entry_package,
                                    accounting.require_fx_return_receipt_package IMMEDIATE
                """))
            except DBAPIError as exc:
                if getattr(exc.orig, "sqlstate", None) not in {"P0001", "P0002", "P0003"}:
                    raise
                raise service.AccountingError("Сверьте исходную отгрузку, контроль товара и расчёт валютного возврата.") from exc
        return {"status": "posted", "receipt": record, "replayed": False}
    except HTTPException:
        raise
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        raise HTTPException(409, str(exc) if isinstance(exc, service.AccountingError)
                            else "Не удалось провести точный возврат по подтверждённому ledger basis.") from exc
