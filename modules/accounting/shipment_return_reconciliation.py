"""Append-only documentary snapshots of historical goods returns by shipment lot.

These records reconcile evidence only. They do not create warehouse movement,
accounting entries, customer refunds, or posting-ready return commands.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import BeforeValidator, Field, field_validator, model_validator
from sqlalchemy import (
    JSON,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    func,
    select,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from core.db.base import Base
from modules.accounting import service, shipment_commands, shipment_return_basis
from modules.accounting.models import ShipmentAccountingReceipt
from modules.accounting.schemas import Input

_MINSK = ZoneInfo("Europe/Minsk")
_QUANTITY_RE = re.compile(r"^[0-9]{1,18}(?:\.[0-9]{1,6})?$")
EvidenceReference = Annotated[str, Field(min_length=1, max_length=500)]


def _exact_quantity(value):
    if not isinstance(value, str) or not _QUANTITY_RE.fullmatch(value):
        raise ValueError("Use a non-negative decimal quantity string with at most six decimal places")
    try:
        quantity = Decimal(value)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("Invalid quantity") from exc
    if not quantity.is_finite():
        raise ValueError("Quantity must be finite")
    return quantity


DocumentaryQuantity = Annotated[
    Decimal,
    BeforeValidator(_exact_quantity),
    Field(ge=0, max_digits=24, decimal_places=6),
]


class CoveredLot(Input):
    line_source: str = Field(min_length=1, max_length=200)
    lot: str = Field(min_length=1, max_length=200)
    receipt_line_id: int = Field(gt=0, strict=True)
    confirmed_return_quantity: DocumentaryQuantity


class ReconciliationCommand(Input):
    request_key: UUID
    expected_previous_record_id: int | None = Field(default=None, gt=0, strict=True)
    act_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    cutoff_date: date
    attestation_reason: str = Field(min_length=1, max_length=1000)
    evidence_refs: list[EvidenceReference] = Field(min_length=1, max_length=50)
    lots: list[CoveredLot] = Field(min_length=1, max_length=10_000)

    @field_validator("evidence_refs", mode="before")
    @classmethod
    def normalize_evidence_refs(cls, values):
        if not isinstance(values, list):
            return values
        normalized = []
        for value in values:
            if not isinstance(value, str):
                raise ValueError("Evidence references must be text")
            reference = value.strip()
            if not reference or len(reference) > 500:
                raise ValueError("Evidence references must be nonblank and at most 500 characters")
            normalized.append(reference)
        return normalized

    @model_validator(mode="after")
    def unique_coverage_and_evidence(self):
        identities = [(row.line_source, row.lot, row.receipt_line_id) for row in self.lots]
        if len(set(identities)) != len(identities):
            raise ValueError("A shipment lot may be covered only once")
        if len(set(self.evidence_refs)) != len(self.evidence_refs):
            raise ValueError("Evidence references must be unique")
        return self


class ShipmentReturnReconciliation(Base):
    """Immutable attestation linked to the exact posted shipment and ledger anchor."""

    __tablename__ = "shipment_return_reconciliation"
    __table_args__ = (
        UniqueConstraint("organization_id", "request_key", name="uq_return_reconcile_request"),
        CheckConstraint("organization_id > 0 AND shipment_receipt_id > 0 AND anchor_entry_id > 0",
                        name="return_reconcile_positive_anchors"),
        CheckConstraint("issue_date <= cutoff_date", name="return_reconcile_cutoff_after_issue"),
        CheckConstraint("length(act_digest) = 64 AND length(ledger_basis_digest) = 64 "
                        "AND length(request_digest) = 64 AND length(record_digest) = 64",
                        name="return_reconcile_digest_lengths"),
        Index("ix_return_reconcile_source_id", "organization_id", "source", "id"),
        Index("ix_return_reconcile_source_cutoff_id", "organization_id", "source", "cutoff_date", "id"),
        {"schema": "accounting"},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("accounting.organization.id", ondelete="RESTRICT"))
    shipment_receipt_id: Mapped[int] = mapped_column(
        ForeignKey("accounting.shipment_accounting_receipt.id", ondelete="RESTRICT"),
    )
    source: Mapped[str] = mapped_column(String(160))
    request_key: Mapped[str] = mapped_column(String(36))
    request_digest: Mapped[str] = mapped_column(String(64))
    previous_record_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounting.shipment_return_reconciliation.id", ondelete="RESTRICT"), nullable=True,
    )
    previous_record_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    issue_date: Mapped[date] = mapped_column(Date)
    cutoff_date: Mapped[date] = mapped_column(Date)
    act_digest: Mapped[str] = mapped_column(String(64))
    anchor_entry_id: Mapped[int] = mapped_column(ForeignKey("accounting.entry.id", ondelete="RESTRICT"))
    ledger_basis_digest: Mapped[str] = mapped_column(String(64))
    actor: Mapped[str] = mapped_column(String(256))
    snapshot: Mapped[dict] = mapped_column(JSON)
    record_digest: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(value) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _units(value, *, zero_ok=False) -> int:
    try:
        quantity = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise service.AccountingError("Количество партии не подтверждено.") from exc
    if not quantity.is_finite() or quantity < 0 or (quantity == 0 and not zero_ok):
        raise service.AccountingError("Количество партии не подтверждено.")
    scaled = quantity * 1_000_000
    if scaled != scaled.to_integral_value():
        raise service.AccountingError("Точность количества партии превышает шесть знаков.")
    return int(scaled)


def _issue_date(receipt) -> date:
    snapshot = receipt.get("snapshot")
    value = snapshot.get("operation_date") if isinstance(snapshot, dict) else None
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _command_json(data: ReconciliationCommand) -> dict:
    return data.model_dump(mode="json")


def _command_digest(data: ReconciliationCommand, actor: str) -> str:
    return _digest({"actor": actor, "command": _command_json(data)})


def _build_coverage(basis: dict, data: ReconciliationCommand, issued_on: date, *, today: date | None = None):
    if data.act_digest != basis.get("act_digest"):
        raise service.AccountingError("Digest исходного акта не совпадает.")
    today = today or datetime.now(_MINSK).date()
    if not issued_on or data.cutoff_date < issued_on or data.cutoff_date > today:
        raise service.AccountingError("Дата сверки должна быть от даты акта до сегодняшней даты по Минску.")

    expected = {}
    units_by_identity = {}
    unit_by_identity = {}
    for line in basis.get("lines", []):
        unit = str(line.get("unit", "")).strip().lower().rstrip(".")
        for lot in line.get("lots", []):
            try:
                identity = (lot["line_source"], lot["lot"], lot["receipt_line_id"])
                shipped_units = _units(lot["shipped_quantity"])
            except (KeyError, TypeError) as exc:
                raise service.AccountingError("Состав исходных партий не подтверждён.") from exc
            if (not isinstance(identity[0], str) or not isinstance(identity[1], str)
                    or type(identity[2]) is not int or identity in expected):
                raise service.AccountingError("Идентичность исходной партии неоднозначна.")
            expected[identity] = lot
            units_by_identity[identity] = shipped_units
            unit_by_identity[identity] = unit

    supplied = {
        (row.line_source, row.lot, row.receipt_line_id): row.confirmed_return_quantity
        for row in data.lots
    }
    if not expected:
        raise service.AccountingError("В исходном акте нет подтверждённых партий для сверки.")
    if set(supplied) - set(expected):
        raise service.AccountingError("Указана партия, которой нет в точном исходном акте.")
    if set(expected) - set(supplied):
        raise service.AccountingError("Нужна явная запись по каждой партии, включая подтверждённый ноль.")

    result = []
    for identity in sorted(expected):
        returned_units = _units(supplied[identity], zero_ok=True)
        shipped_units = units_by_identity[identity]
        if returned_units > shipped_units:
            raise service.AccountingError("Подтверждённый возврат превышает количество отгрузки по партии.")
        if unit_by_identity[identity] in {"шт", "штука"} and returned_units % 1_000_000:
            raise service.AccountingError("Количество возврата в штуках должно быть целым.")
        lot = expected[identity]
        result.append({
            "line_source": identity[0],
            "lot": identity[1],
            "receipt_line_id": identity[2],
            "shipped_quantity": shipment_return_basis._quantity(shipped_units),
            "confirmed_return_quantity": shipment_return_basis._quantity(returned_units),
            "documentary_remaining_quantity": shipment_return_basis._quantity(shipped_units - returned_units),
            "quantity_status": "confirmed",
        })
    return result


def unknown_lots(basis: dict) -> list[dict]:
    return [
        {
            "line_source": lot["line_source"],
            "lot": lot["lot"],
            "receipt_line_id": lot["receipt_line_id"],
            "shipped_quantity": lot["shipped_quantity"],
            "confirmed_return_quantity": None,
            "documentary_remaining_quantity": None,
            "quantity_status": "unknown",
        }
        for line in basis.get("lines", [])
        for lot in line.get("lots", [])
    ]


def _record(row) -> dict:
    snapshot = row.snapshot
    return {
        "record_id": row.id,
        "request_key": row.request_key,
        "request_digest": row.request_digest,
        "previous_record_id": row.previous_record_id,
        "previous_record_digest": row.previous_record_digest,
        "record_digest": row.record_digest,
        "source_key": snapshot["source_key"],
        "act_id": snapshot["act_id"],
        "act_digest": row.act_digest,
        "issue_date": row.issue_date.isoformat(),
        "cutoff_date": row.cutoff_date.isoformat(),
        "ledger_anchor": {
            "shipment_receipt_id": row.shipment_receipt_id,
            "entry_id": row.anchor_entry_id,
            "basis_digest": row.ledger_basis_digest,
        },
        "actor": row.actor,
        "attestation_reason": snapshot["attestation_reason"],
        "evidence_refs": snapshot["evidence_refs"],
        "lots": snapshot["coverage"],
        "recorded_at": row.created_at.isoformat() if row.created_at else None,
    }


async def append(session, organization_id: int, receipt: dict, basis: dict,
                 data: ReconciliationCommand, actor: str) -> dict:
    """Append one complete act snapshot; duplicate commands replay before stale CAS."""
    if not actor or len(actor) > 256:
        raise service.AccountingError("Нельзя подтвердить сверку без установленной личности.")
    source = f"wms:physical-shipment:{organization_id}:{receipt['source_key']}"
    saved = await session.scalar(
        select(ShipmentAccountingReceipt)
        .where(ShipmentAccountingReceipt.organization_id == organization_id,
               ShipmentAccountingReceipt.source == source)
        .with_for_update()
    )
    if saved is None:
        raise service.AccountingError("Сначала подтвердите бухгалтерское проведение исходной отгрузки.")
    await shipment_commands.verify_saved(session, saved)
    if (saved.act_digest != receipt.get("digest") or basis.get("act_digest") != saved.act_digest
            or saved.snapshot.get("act", {}).get("snapshot") != receipt.get("snapshot")):
        raise service.AccountingError("Ledger anchor или digest не относится к точному исходному акту.")

    request_digest = _command_digest(data, actor)
    existing = await session.scalar(select(ShipmentReturnReconciliation).where(
        ShipmentReturnReconciliation.organization_id == organization_id,
        ShipmentReturnReconciliation.request_key == str(data.request_key),
    ))
    if existing is not None:
        if (existing.source == source and existing.shipment_receipt_id == saved.id
                and existing.actor == actor and existing.request_digest == request_digest):
            return {"record": _record(existing), "replayed": True}
        raise service.AccountingError("Идентификатор команды уже использован с другим содержимым.")

    # Keep 0231-only installations usable while the 0232 migration is pending.
    # The new table is migration-owned; this read never creates runtime schema.
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        intake_table_ready = await session.scalar(text(
            "SELECT to_regclass('wms.shipment_return_intake') IS NOT NULL"
        ))
    elif dialect == "sqlite":
        intake_table_ready = await session.scalar(text(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shipment_return_intake'"
        )) is not None
    else:
        intake_table_ready = False
    if intake_table_ready:
        from modules.wms.return_intake import ShipmentReturnIntake

        native_intake = await session.scalar(select(ShipmentReturnIntake.id).where(
            ShipmentReturnIntake.organization_id == organization_id,
            ShipmentReturnIntake.source_key == receipt["source_key"],
        ).limit(1))
        if native_intake is not None:
            raise service.AccountingError(
                "Историческая сверка заморожена после начала физической приёмки возврата."
            )

    latest = await session.scalar(select(ShipmentReturnReconciliation).where(
        ShipmentReturnReconciliation.organization_id == organization_id,
        ShipmentReturnReconciliation.source == source,
    ).order_by(ShipmentReturnReconciliation.id.desc()).limit(1))
    latest_id = latest.id if latest is not None else None
    if data.expected_previous_record_id != latest_id:
        raise service.AccountingError("История сверки изменилась; перечитайте её и повторите с новым основанием.")

    issued_on = _issue_date(receipt)
    if issued_on is None:
        raise service.AccountingError("Дата исходного акта не подтверждена.")
    coverage = _build_coverage(basis, data, issued_on)
    command = _command_json(data)
    snapshot = {
        "source_key": receipt["source_key"],
        "act_id": receipt["act_id"],
        "act_digest": receipt["digest"],
        "issue_date": issued_on.isoformat(),
        "cutoff_date": data.cutoff_date.isoformat(),
        "ledger_anchor": {
            "shipment_receipt_id": saved.id,
            "entry_id": saved.anchor_entry_id,
            "basis_digest": saved.basis_digest,
        },
        "actor": actor,
        "command": command,
        "attestation_reason": data.attestation_reason,
        "evidence_refs": data.evidence_refs,
        "coverage": coverage,
    }
    previous_digest = latest.record_digest if latest is not None else None
    record_digest = _digest({
        "snapshot": snapshot,
        "request_digest": request_digest,
        "previous_record_id": latest_id,
        "previous_record_digest": previous_digest,
    })
    row = ShipmentReturnReconciliation(
        organization_id=organization_id,
        shipment_receipt_id=saved.id,
        source=source,
        request_key=str(data.request_key),
        request_digest=request_digest,
        previous_record_id=latest_id,
        previous_record_digest=previous_digest,
        issue_date=issued_on,
        cutoff_date=data.cutoff_date,
        act_digest=saved.act_digest,
        anchor_entry_id=saved.anchor_entry_id,
        ledger_basis_digest=saved.basis_digest,
        actor=actor,
        snapshot=snapshot,
        record_digest=record_digest,
    )
    session.add(row)
    await session.flush()
    return {"record": _record(row), "replayed": False}


async def read_history(session, organization_id: int, receipt: dict, basis: dict,
                       *, as_of: date | None = None, before_id: int | None = None, limit: int = 10) -> dict:
    """Return immutable attestation snapshots, never infer values between cutoffs."""
    source = f"wms:physical-shipment:{organization_id}:{receipt['source_key']}"
    source_criteria = [
        ShipmentReturnReconciliation.organization_id == organization_id,
        ShipmentReturnReconciliation.source == source,
    ]
    # Freeze the read head before paging. A concurrent commit can then neither
    # turn an unknown result into an attested page nor mix revisions in one read.
    latest_id = await session.scalar(select(func.max(ShipmentReturnReconciliation.id)).where(
        ShipmentReturnReconciliation.organization_id == organization_id,
        ShipmentReturnReconciliation.source == source,
    ))
    if latest_id is None:
        return _unknown_history(basis, as_of)
    criteria = [*source_criteria, ShipmentReturnReconciliation.id <= latest_id]
    if as_of is not None:
        criteria.append(ShipmentReturnReconciliation.cutoff_date == as_of)
    latest_matching_id = await session.scalar(select(func.max(ShipmentReturnReconciliation.id)).where(*criteria))
    if latest_matching_id is None:
        return _unknown_history(basis, as_of, latest_recorded_id=latest_id)
    page_criteria = list(criteria)
    if before_id is not None:
        page_criteria.append(ShipmentReturnReconciliation.id < before_id)
    summary_rows = (await session.execute(select(
        ShipmentReturnReconciliation.id,
        ShipmentReturnReconciliation.request_key,
        ShipmentReturnReconciliation.previous_record_id,
        ShipmentReturnReconciliation.previous_record_digest,
        ShipmentReturnReconciliation.record_digest,
        ShipmentReturnReconciliation.act_digest,
        ShipmentReturnReconciliation.issue_date,
        ShipmentReturnReconciliation.cutoff_date,
        ShipmentReturnReconciliation.actor,
        ShipmentReturnReconciliation.snapshot["attestation_reason"].as_string().label("attestation_reason"),
        ShipmentReturnReconciliation.created_at,
    ).where(*page_criteria).order_by(ShipmentReturnReconciliation.id.desc()).limit(limit + 1))).all()
    has_more = len(summary_rows) > limit
    summary_rows = summary_rows[:limit]
    summaries = [_record_summary(row) for row in summary_rows]
    selected = None
    if summary_rows:
        selected_row = await session.get(ShipmentReturnReconciliation, summary_rows[0].id)
        selected = _record(selected_row)
    return {
        "status": "attested",
        "scope": "exact_cutoff_snapshot" if as_of is not None else "latest_recorded_snapshot",
        "requested_cutoff_date": as_of.isoformat() if as_of is not None else None,
        "latest_recorded_record_id": latest_id,
        "latest_matching_record_id": latest_matching_id,
        "history_available": True,
        "selected_record": selected,
        "records": summaries,
        "has_more": has_more,
        "next_before_id": summary_rows[-1].id if has_more and summary_rows else None,
        "unknown_lots": [],
        "quantity_semantics": (
            "The latest recorded snapshot applies only to its explicit cutoff; an exact-date query "
            "returns only records at that date. Unrecorded dates remain unknown and no global live "
            "availability is implied."
        ),
    }


def _unknown_history(basis: dict, as_of: date | None, *, latest_recorded_id=None) -> dict:
    return {
        "status": "unknown",
        "scope": "exact_cutoff_snapshot" if as_of is not None else "latest_recorded_snapshot",
        "requested_cutoff_date": as_of.isoformat() if as_of is not None else None,
        "latest_recorded_record_id": latest_recorded_id,
        "latest_matching_record_id": None,
        "history_available": latest_recorded_id is not None,
        "selected_record": None,
        "records": [],
        "has_more": False,
        "next_before_id": None,
        "unknown_lots": unknown_lots(basis),
        "quantity_semantics": (
            "No attestation exists for this exact snapshot scope; documented return and remaining "
            "quantities are unknown, and no global live availability is implied."
        ),
    }


def _record_summary(row) -> dict:
    """Keep paged history small; a page's first record carries full lot coverage."""
    return {
        "record_id": row.id,
        "request_key": row.request_key,
        "previous_record_id": row.previous_record_id,
        "previous_record_digest": row.previous_record_digest,
        "record_digest": row.record_digest,
        "act_digest": row.act_digest,
        "issue_date": row.issue_date.isoformat(),
        "cutoff_date": row.cutoff_date.isoformat(),
        "actor": row.actor,
        "attestation_reason": row.attestation_reason,
        "recorded_at": row.created_at.isoformat() if row.created_at else None,
    }

