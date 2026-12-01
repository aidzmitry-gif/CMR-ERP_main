"""Atomic opening-balance import with durable source and control-total evidence."""
from __future__ import annotations

import hashlib
import json
from datetime import date
from decimal import Decimal
from itertools import batched
from uuid import UUID

from sqlalchemy import select

from modules.accounting import service
from modules.accounting.models import Entry, OpeningImportReceipt
from modules.accounting.schemas import ImportInput


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def package_command_digest(data: ImportInput) -> str:
    command = data.model_dump(mode="json")
    # The request key is transport idempotency, not package content.  A second
    # key for the same source package must be rejected as a duplicate package.
    command.pop("request_key", None)
    return _digest(command)


def _control_totals(data: ImportInput) -> dict[str, str | int]:
    totals = {
        "entry_count": len(data.entries),
        "line_count": sum(len(entry.lines) for entry in data.entries),
        "debit_byn": format(data.expected_debit_byn, "f"),
        "credit_byn": format(data.expected_credit_byn, "f"),
    }
    if data.protocol_version == "opening-balance-v2":
        totals["off_balance_debit_byn"] = format(data.expected_off_balance_debit_byn, "f")
        totals["off_balance_credit_byn"] = format(data.expected_off_balance_credit_byn, "f")
    return totals


def _entry_snapshot(data: ImportInput, entry_ids: list[int] | None = None) -> list[dict]:
    return [
        {
            "source": entry.source,
            "source_version": entry.source_version,
            "operation": entry.operation,
            "posting_date": entry.posting_date.isoformat(),
            "digest": service.digest(entry),
            **({"entry_id": entry_ids[index]} if entry_ids is not None else {}),
        }
        for index, entry in enumerate(data.entries)
    ]


def _receipt_payload(data: ImportInput, entry_ids: list[int]) -> dict:
    return {
        "organization_id": None,
        "request_key": str(data.request_key),
        "batch": data.batch,
        "protocol_version": data.protocol_version,
        "source_system": data.source_system,
        "source_digest": data.source_digest,
        "cutover_date": data.cutover_date.isoformat(),
        "control_totals": _control_totals(data),
        "evidence": data.evidence,
        "entries": _entry_snapshot(data, entry_ids),
    }


def _result(receipt: OpeningImportReceipt) -> dict:
    totals = {
        "entry_count": receipt.entry_count,
        "line_count": receipt.line_count,
        "debit_byn": format(receipt.debit_total, "f"),
        "credit_byn": format(receipt.credit_total, "f"),
    }
    if receipt.protocol_version == "opening-balance-v2":
        snapshot_totals = receipt.snapshot["control_totals"]
        totals["off_balance_debit_byn"] = snapshot_totals["off_balance_debit_byn"]
        totals["off_balance_credit_byn"] = snapshot_totals["off_balance_credit_byn"]
    return {
        "organization_id": receipt.organization_id,
        "receipt_id": receipt.id,
        "request_key": receipt.request_key,
        "batch": receipt.batch,
        "protocol_version": receipt.protocol_version,
        "source_system": receipt.source_system,
        "source_digest": receipt.source_digest,
        "command_digest": receipt.command_digest,
        "cutover_date": receipt.cutover_date.isoformat(),
        "control_totals": totals,
        "evidence": receipt.evidence,
        "entry_ids": receipt.entry_ids,
        "snapshot": receipt.snapshot,
        "digest": receipt.digest,
        "actor": receipt.actor,
        "created_at": receipt.created_at,
        "confirmed": True,
    }


async def _existing(session, org_id: int, request_key: UUID, command_digest: str,
                    cutover_date: date) -> OpeningImportReceipt | None:
    receipt = await session.scalar(select(OpeningImportReceipt).where(
        OpeningImportReceipt.organization_id == org_id,
        OpeningImportReceipt.request_key == str(request_key),
    ))
    if receipt is not None:
        if receipt.command_digest != command_digest:
            raise service.AccountingError("Opening import request key was reused with different content")
        return receipt
    duplicate = await session.scalar(select(OpeningImportReceipt).where(
        OpeningImportReceipt.organization_id == org_id,
        OpeningImportReceipt.command_digest == command_digest,
    ))
    if duplicate is not None:
        raise service.AccountingError("Opening import package was already accepted with another request key")
    same_cutover = await session.scalar(select(OpeningImportReceipt).where(
        OpeningImportReceipt.organization_id == org_id,
        OpeningImportReceipt.cutover_date == cutover_date,
    ))
    if same_cutover is not None:
        raise service.AccountingError("Opening import already exists for this organization and cutover date")
    return None


async def _ensure_complete_opening_set(session, org_id: int, data: ImportInput) -> None:
    package_keys = {(entry.source, entry.source_version, entry.operation) for entry in data.entries}
    existing_keys = (await session.execute(select(
        Entry.source, Entry.source_version, Entry.operation,
    ).where(Entry.organization_id == org_id, Entry.opening.is_(True)))).all()
    if any(tuple(row) not in package_keys for row in existing_keys):
        raise service.AccountingError("Opening import omits existing opening entries for this organization")


async def _validate_entries(session, org_id: int, data: ImportInput) -> None:
    historical_opening = data.protocol_version == "opening-balance-v2"
    for entry in data.entries:
        await service.preview_posting(session, org_id, entry, historical_opening=historical_opening)
    if historical_opening:
        accounts = await service.accounts_on(session, org_id, data.cutover_date)
        off_balance = {"debit": Decimal("0"), "credit": Decimal("0")}
        for entry in data.entries:
            for line in entry.lines:
                if accounts[line.account].category == "off_balance":
                    off_balance[line.side] += line.amount
        if (off_balance["debit"], off_balance["credit"]) != (
            data.expected_off_balance_debit_byn, data.expected_off_balance_credit_byn,
        ):
            raise service.AccountingError("Off-balance totals do not match the effective account categories")


async def preview(session, org_id: int, data: ImportInput) -> dict:
    await service.lock_organization(session, org_id)
    command_digest = package_command_digest(data)
    existing = await _existing(session, org_id, data.request_key, command_digest, data.cutover_date)
    if existing is not None:
        return {**_result(existing), "command_digest": command_digest, "already_confirmed": True}
    await _ensure_complete_opening_set(session, org_id, data)
    await _validate_entries(session, org_id, data)
    return {
        "organization_id": org_id,
        "request_key": str(data.request_key),
        "batch": data.batch,
        "protocol_version": data.protocol_version,
        "source_system": data.source_system,
        "source_digest": data.source_digest,
        "cutover_date": data.cutover_date.isoformat(),
        "command_digest": command_digest,
        "control_totals": _control_totals(data),
        "entries": _entry_snapshot(data),
        "balanced": True,
        "evidence": data.evidence,
        "confirmed": False,
    }


async def confirm(session, org_id: int, data: ImportInput, actor: str, event_bus=None) -> dict:
    await service.lock_organization(session, org_id)
    command_digest = package_command_digest(data)
    existing = await _existing(session, org_id, data.request_key, command_digest, data.cutover_date)
    if existing is not None:
        return _result(existing)
    await _ensure_complete_opening_set(session, org_id, data)
    await _validate_entries(session, org_id, data)
    historical_opening = data.protocol_version == "opening-balance-v2"
    entry_ids = [
        (await service.post(session, org_id, entry, actor, event_bus, historical_opening=historical_opening)).id
        for entry in data.entries
    ]
    payload = _receipt_payload(data, entry_ids)
    payload["organization_id"] = org_id
    receipt = OpeningImportReceipt(
        organization_id=org_id,
        request_key=str(data.request_key),
        batch=data.batch,
        protocol_version=data.protocol_version,
        source_system=data.source_system,
        source_digest=data.source_digest,
        cutover_date=data.cutover_date,
        entry_count=len(data.entries),
        line_count=sum(len(entry.lines) for entry in data.entries),
        debit_total=Decimal(data.expected_debit_byn),
        credit_total=Decimal(data.expected_credit_byn),
        command_digest=command_digest,
        evidence=data.evidence,
        entry_ids=entry_ids,
        snapshot=payload,
        digest=_digest(payload),
        actor=actor,
    )
    session.add(receipt)
    await session.flush()
    service.audit(session, org_id, actor, "opening_import_confirmed", {
        "receipt_id": receipt.id,
        "request_key": receipt.request_key,
        "command_digest": command_digest,
        "source_digest": data.source_digest,
        "entry_ids": entry_ids,
    })
    return _result(receipt)


async def list_receipts(session, org_id: int) -> list[dict]:
    await service.lock_organization(session, org_id)
    rows = (await session.scalars(select(OpeningImportReceipt).where(
        OpeningImportReceipt.organization_id == org_id,
    ).order_by(OpeningImportReceipt.id.desc()).limit(100))).all()
    return [_result(row) for row in rows]


async def read_receipt(session, org_id: int, receipt_id: int) -> dict | None:
    await service.lock_organization(session, org_id)
    receipt = await session.scalar(select(OpeningImportReceipt).where(
        OpeningImportReceipt.organization_id == org_id,
        OpeningImportReceipt.id == receipt_id,
    ))
    if receipt is None or not receipt.entry_ids:
        return None
    sources = await sources_for_entries(session, org_id, set(receipt.entry_ids))
    if len(sources) != receipt.entry_count or any(
        source["receipt_id"] != receipt.id or source["digest"] != receipt.digest for source in sources.values()
    ):
        return None
    return _result(receipt)


def _receipt_entries(receipt: OpeningImportReceipt) -> dict[int, dict]:
    snapshot = receipt.snapshot
    if (not isinstance(snapshot, dict) or snapshot.get("organization_id") != receipt.organization_id
            or snapshot.get("source_system") != receipt.source_system
            or snapshot.get("source_digest") != receipt.source_digest
            or snapshot.get("cutover_date") != receipt.cutover_date.isoformat()
            or receipt.digest != _digest(snapshot)):
        return {}
    entries = snapshot.get("entries")
    if (not isinstance(entries, list) or not all(isinstance(item, dict) for item in entries)
            or len(entries) != receipt.entry_count or [item.get("entry_id") for item in entries] != receipt.entry_ids):
        return {}
    return {item["entry_id"]: item for item in entries if isinstance(item.get("entry_id"), int)}


async def sources_for_entries(session, org_id: int, entry_ids: set[int], *, known_before=None) -> dict[int, dict]:
    """Read the accepted import of each exact opening entry visible at the cutoff."""
    sources = {}
    snapshots = {}
    for batch in batched(sorted(entry_ids), 400):
        query = select(Entry, OpeningImportReceipt).join(
            OpeningImportReceipt, OpeningImportReceipt.cutover_date == Entry.posting_date,
        ).where(
            Entry.organization_id == org_id, Entry.id.in_(batch), Entry.opening.is_(True),
            OpeningImportReceipt.organization_id == org_id,
        )
        if known_before is not None:
            query = query.where(OpeningImportReceipt.created_at < known_before)
        for entry, receipt in (await session.execute(query)).all():
            if receipt.id not in snapshots:
                snapshots[receipt.id] = _receipt_entries(receipt)
            exact_entry = {
                "entry_id": entry.id, "source": entry.source, "source_version": entry.source_version,
                "operation": entry.operation, "posting_date": entry.posting_date.isoformat(), "digest": entry.digest,
            }
            if snapshots[receipt.id].get(entry.id) == exact_entry:
                sources[entry.id] = {"receipt_id": receipt.id, "digest": receipt.digest,
                                     "cutover_date": receipt.cutover_date.isoformat(), "source_system": receipt.source_system}
    return sources
