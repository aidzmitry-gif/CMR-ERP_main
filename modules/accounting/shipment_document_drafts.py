"""Immutable, source-bound preparation versions for TN and TTN drafts."""

import hashlib
import json
import re
from datetime import timezone
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import Field, field_validator, model_validator
from sqlalchemy import select

from core.domain.models import Counterparty
from modules.accounting import contract_snapshot
from modules.accounting.models import Organization, ShipmentPreparationDraft
from modules.accounting.schemas import Input

_COMMON_FIELDS = (
    "document_number",
    "document_date",
)
_CONTRACT_FIELDS = (
    "contract_source",
    "contract_id",
    "contract_number",
    "contract_title",
    "contract_version",
)
_TTN_FIELDS = ("carrier", "vehicle_registration", "driver", "route", "loading_point", "unloading_point")
_ITEM_FIELDS = ("unit", "unit_price", "vat_basis")
_RECIPIENT_FIELDS = ("recipient_counterparty_id", "recipient_counterparty_revision")
_MAX_PAYLOAD_BYTES = 2_000_000


class ShipmentDocumentDraftInput(Input):
    kind: Literal["tn", "ttn"]
    request_key: UUID
    expected_revision: int = Field(ge=0, strict=True)
    source_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    fields: dict

    @field_validator("fields")
    @classmethod
    def bounded_fields(cls, value):
        allowed = set(_COMMON_FIELDS) | set(_CONTRACT_FIELDS) | set(_TTN_FIELDS) | set(_RECIPIENT_FIELDS) | {"items"}
        if not isinstance(value, dict) or set(value) - allowed:
            raise ValueError("Draft contains unsupported TN/TTN fields")
        for key, item in value.items():
            if key == "items":
                if not isinstance(item, list) or len(item) > 10000:
                    raise ValueError("Invalid shipment item draft")
                seen = set()
                for row in item:
                    if not isinstance(row, dict) or set(row) - ({"line_no"} | set(_ITEM_FIELDS)):
                        raise ValueError("Invalid shipment item draft")
                    line_no = row.get("line_no")
                    if isinstance(line_no, bool) or not isinstance(line_no, int) or line_no <= 0 or line_no in seen:
                        raise ValueError("Shipment draft line references must be unique positive integers")
                    seen.add(line_no)
                    for field in _ITEM_FIELDS:
                        _bounded_text(row.get(field, ""), field, 500)
            elif key in _RECIPIENT_FIELDS or key in {"contract_id", "contract_version"}:
                if type(item) is not int or item <= 0:
                    raise ValueError(f"{key} must be a positive integer")
            elif key == "contract_source":
                if item != "sales":
                    raise ValueError("Shipment contract must be selected from issued sales contracts")
            else:
                _bounded_text(item, key, 500 if key in {"contract_number", "contract_title"} else 1000)
        try:
            encoded = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ValueError("Draft fields must contain plain text only") from exc
        if len(encoded) > _MAX_PAYLOAD_BYTES:
            raise ValueError("Draft exceeds 2 MB")
        return value

    @model_validator(mode="after")
    def kind_fields_match(self):
        if self.kind == "tn" and any(key in self.fields for key in _TTN_FIELDS):
            raise ValueError("TTN-only fields cannot be stored on a TN draft")
        return self


def _bounded_text(value, name: str, max_length: int) -> str:
    if not isinstance(value, str) or len(value) > max_length or "\x00" in value:
        raise ValueError(f"{name} must be plain text no longer than {max_length} characters")
    return value


def source_name(organization_id: int, source_key: str, kind: str) -> str:
    try:
        key = str(UUID(str(source_key)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise HTTPException(409, "TN/TTN draft source is not a verified shipment for this organization") from exc
    source = f"wms:physical-shipment:{organization_id}:{key}:tn-ttn:{kind}"
    if kind not in {"tn", "ttn"} or len(source) > 160:
        raise HTTPException(409, "TN/TTN draft source is not a verified shipment for this organization")
    return source


async def registry_summaries(session, organization_id: int, source_keys: list[str]) -> dict[str, list[dict]]:
    """Return only the latest saved TN/TTN identity for each verified source key."""
    if not source_keys:
        return {}
    if len(source_keys) > 100 or len(set(source_keys)) != len(source_keys):
        raise HTTPException(422, "Shipment source keys must be unique and bounded")

    names: dict[str, tuple[str, str]] = {}
    for raw_key in source_keys:
        try:
            key = str(UUID(str(raw_key)))
        except (TypeError, ValueError, AttributeError) as exc:
            raise HTTPException(422, "Shipment source key must be a UUID") from exc
        for kind in ("tn", "ttn"):
            names[source_name(organization_id, key, kind)] = (key, kind)

    rows = await session.scalars(select(ShipmentPreparationDraft).where(
        ShipmentPreparationDraft.organization_id == organization_id,
        ShipmentPreparationDraft.source.in_(names),
    ).order_by(ShipmentPreparationDraft.source, ShipmentPreparationDraft.revision.desc(),
               ShipmentPreparationDraft.id.desc()))
    latest: dict[str, ShipmentPreparationDraft] = {}
    for row in rows:
        latest.setdefault(row.source, row)

    result = {str(UUID(str(key))): [] for key in source_keys}
    for source, row in latest.items():
        identity = names.get(source)
        payload = row.payload
        if (identity is None or not isinstance(payload, dict) or payload.get("kind") != identity[1]
                or not isinstance(payload.get("fields"), dict) or type(row.revision) is not int
                or row.revision <= 0 or not isinstance(row.actor, str) or row.created_at is None):
            raise HTTPException(409, "Saved TN/TTN draft history is inconsistent; manual review is required")
        fields = payload["fields"]
        number = fields.get("document_number", "")
        document_date = fields.get("document_date", "")
        if not isinstance(number, str) or not isinstance(document_date, str):
            raise HTTPException(409, "Saved TN/TTN draft has an invalid document identity")
        key, kind = identity
        result[key].append({
            "kind": kind,
            "number": number.strip() or None,
            "date": document_date.strip() or None,
            "revision": row.revision,
            "saved_by": row.actor,
            "saved_at": _timestamp(row.created_at),
            "status": "preparation_draft",
        })
    for documents in result.values():
        documents.sort(key=lambda item: (item["kind"], item["revision"]))
    return result


def _verified_recipient_identity(organization_id: int, snapshot: dict, document, owner,
                                 binding, counterparty, issuance) -> dict:
    """Check the invoice's captured MDM buyer against the shipment ownership chain."""
    document_id = snapshot.get("document_id")
    version = snapshot.get("document_version")
    content_sha256 = snapshot.get("content_sha256")
    if (type(snapshot.get("organization_id")) is not int
            or snapshot["organization_id"] != organization_id
            or type(document_id) is not int or document_id <= 0
            or type(version) is not int or version <= 0
            or not isinstance(content_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", content_sha256)):
        raise HTTPException(409, "Shipment source does not identify one exact invoice version")

    if (document is None or document.kind != "invoice" or document.version != version
            or document.content_sha256 != content_sha256 or owner is None
            or owner.organization_id != organization_id or binding is None
            or binding.organization_id != organization_id):
        raise HTTPException(409, "Shipment invoice ownership or version does not match its verified source")
    if issuance is None:
        raise HTTPException(409, "Shipment invoice has no immutable CRM issuance receipt")

    invoice_snapshot = document.snapshot_json
    if not isinstance(invoice_snapshot, dict):
        raise HTTPException(409, "Shipment invoice has no immutable buyer snapshot")
    buyer = invoice_snapshot.get("buyer")
    buyer_id = buyer.get("counterparty_id") if isinstance(buyer, dict) else None
    buyer_revision = buyer.get("revision") if isinstance(buyer, dict) else None
    if (invoice_snapshot.get("deal_id") != document.deal_id
            or buyer_id != binding.counterparty_id
            or type(buyer_id) is not int or buyer_id <= 0
            or type(buyer_revision) is not int or buyer_revision <= 0):
        raise HTTPException(409, "Shipment invoice is not bound to an exact counterparty directory record")
    if counterparty is not None and counterparty.id != buyer_id:
        raise HTTPException(409, "The source invoice buyer does not match its directory record")
    directory_current = bool(
        counterparty is not None and counterparty.is_active and counterparty.merged_into_id is None
    )
    if directory_current:
        name = counterparty.legal_name or counterparty.name
        unp = counterparty.unp or ""
        revision = counterparty.revision
    else:
        name = buyer.get("name")
        unp = buyer.get("unp") or ""
        revision = buyer_revision
        if not isinstance(name, str) or not isinstance(unp, str):
            raise HTTPException(409, "Shipment invoice buyer snapshot has invalid directory facts")
    return {
        "reference": "core.counterparties",
        "id": buyer_id,
        "name": name,
        "unp": unp,
        "revision": revision,
        "directory_current": directory_current,
        "source_document_id": document.id,
        "source_document_version": document.version,
    }


async def _verified_invoice_recipient(session, organization_id: int, receipt: dict):
    """Read the buyer and product data from the exact issued CRM invoice."""
    snapshot = receipt.get("snapshot") if isinstance(receipt, dict) else None
    if not isinstance(snapshot, dict):
        raise HTTPException(409, "Verified shipment invoice snapshot is required")
    document_id = snapshot.get("document_id")
    if (type(snapshot.get("organization_id")) is not int
            or snapshot["organization_id"] != organization_id
            or type(document_id) is not int or document_id <= 0
            or type(snapshot.get("document_version")) is not int
            or snapshot["document_version"] <= 0
            or not isinstance(snapshot.get("content_sha256"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", snapshot["content_sha256"])):
        raise HTTPException(409, "Shipment source does not identify one exact invoice version")

    from modules.sales.accounting_ownership import DealOwnership
    from modules.sales.client_document_register import DealClientBinding
    from modules.sales.invoice_issuance import verified_receipt
    from modules.sales.models import DealDocument

    document = await session.get(DealDocument, document_id, populate_existing=True)
    owner = await session.get(DealOwnership, document.deal_id) if document is not None else None
    binding = await session.get(DealClientBinding, document.deal_id) if document is not None else None
    if document is None:
        raise HTTPException(409, "Shipment invoice ownership or version does not match its verified source")
    try:
        issuance = await verified_receipt(session, document, organization_id)
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(409, "Shipment invoice buyer snapshot is not verifiable") from exc
    invoice_snapshot = document.snapshot_json
    buyer = invoice_snapshot.get("buyer") if isinstance(invoice_snapshot, dict) else None
    buyer_id = buyer.get("counterparty_id") if isinstance(buyer, dict) else None
    counterparty = None
    if type(buyer_id) is int and buyer_id > 0:
        counterparty = await session.scalar(select(Counterparty).where(
            Counterparty.id == buyer_id,
        ).execution_options(populate_existing=True))
    recipient = _verified_recipient_identity(
        organization_id, snapshot, document, owner, binding, counterparty, issuance,
    )
    return snapshot, document, invoice_snapshot, recipient


async def verified_shipment_recipient(session, organization_id: int, receipt: dict) -> dict:
    """Resolve the shipment recipient from the immutable issued CRM invoice."""
    _, _, _, recipient = await _verified_invoice_recipient(session, organization_id, receipt)
    return recipient


async def verified_shipment_invoice(session, organization_id: int, receipt: dict, *, include_contract=False) -> dict:
    """Read the buyer and product data from the exact issued CRM invoice."""
    snapshot, document, invoice_snapshot, recipient = await _verified_invoice_recipient(session, organization_id, receipt)
    invoice_lines = invoice_snapshot.get("lines")
    if not isinstance(invoice_lines, list) or not invoice_lines:
        raise HTTPException(409, "Shipment invoice has no frozen product lines")
    lines = {}
    for row in invoice_lines:
        number = row.get("line_no") if isinstance(row, dict) else None
        if type(number) is not int or number <= 0 or number in lines:
            raise HTTPException(409, "Shipment invoice has ambiguous product lines")
        fields = ("line_no", "sku_code", "name", "unit", "gross_unit", "price", "vat_rate", "vat_basis",
                  "currency", "tnved_code", "unit_physical", "qty", "net", "tax", "total")
        lines[number] = {field: row.get(field) for field in fields}
        if "edi_gtin" in row:
            lines[number]["edi_gtin"] = row["edi_gtin"]
    for row in snapshot["lines"]:
        line = lines.get(row["line_no"])
        if line is None or line["sku_code"] != row["sku_code"]:
            raise HTTPException(409, "Shipment product does not match the frozen invoice line")
    result = {"source_recipient": recipient, "source_invoice_lines": lines,
              "source_invoice_amount": invoice_snapshot.get("amount"),
              "source_invoice_currency": invoice_snapshot.get("currency")}
    if include_contract:
        from modules.sales.reservation_source import SalesReservationSource

        basis = await SalesReservationSource.shipment_transaction_basis(session, document, include_contract_date=True)
        result["source_contract_basis"] = basis
    return result


def _normalize_request_fields(raw: dict, kind: str, package: dict) -> dict:
    allowed = set(_COMMON_FIELDS) | set(_CONTRACT_FIELDS) | set(_RECIPIENT_FIELDS) | ({"items"} if kind == "tn" else set(_TTN_FIELDS) | {"items"})
    if set(raw) - allowed:
        raise HTTPException(422, "Draft contains fields that do not belong to this document kind")
    fields = {key: raw.get(key, "") for key in _COMMON_FIELDS}
    if kind == "ttn":
        fields.update({key: raw.get(key, "") for key in _TTN_FIELDS})
    for key, value in fields.items():
        try:
            fields[key] = _bounded_text(value, key, 1000).strip()
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    for key in _RECIPIENT_FIELDS:
        value = raw.get(key)
        if type(value) is not int or value <= 0:
            raise HTTPException(409, "Select the recipient from the active counterparty directory")
        fields[key] = value

    if raw.get("contract_source") != "sales":
        raise HTTPException(409, "Select an issued sales contract from the contract directory")
    for key in ("contract_id", "contract_version"):
        value = raw.get(key)
        if type(value) is not int or value <= 0:
            raise HTTPException(409, "Select a current sales contract from the contract directory")
        fields[key] = value
    fields["contract_source"] = "sales"
    for key in ("contract_number", "contract_title"):
        try:
            fields[key] = _bounded_text(raw.get(key), key, 500).strip()
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if not fields[key]:
            raise HTTPException(409, "Select a current sales contract from the contract directory")

    source_lines = package.get("prefilled", {}).get("items")
    if not isinstance(source_lines, list) or not source_lines:
        raise HTTPException(409, "Verified shipment lines are required")
    requested = raw.get("items", [])
    if not isinstance(requested, list):
        raise HTTPException(422, "Invalid shipment item draft")
    by_line = {}
    for row in requested:
        if not isinstance(row, dict) or set(row) - ({"line_no"} | set(_ITEM_FIELDS)):
            raise HTTPException(422, "Invalid shipment item draft")
        line_no = row.get("line_no")
        if isinstance(line_no, bool) or not isinstance(line_no, int) or line_no in by_line:
            raise HTTPException(422, "Shipment draft line references must be unique integers")
        by_line[line_no] = row
    fields["items"] = []
    source_numbers = set()
    for source_line in source_lines:
        line_no = source_line.get("line_no")
        if isinstance(line_no, bool) or not isinstance(line_no, int) or line_no <= 0 or line_no in source_numbers:
            raise HTTPException(409, "Verified shipment line identities are invalid")
        source_numbers.add(line_no)
        item = by_line.pop(line_no, {})
        normalized = {"line_no": line_no}
        for key in _ITEM_FIELDS:
            try:
                normalized[key] = _bounded_text(item.get(key, ""), key, 500).strip()
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        fields["items"].append(normalized)
    if by_line:
        raise HTTPException(409, "Draft contains an item that is not in the verified shipment")
    return fields


async def _directory_snapshots(session, organization_id: int, recipient_id: int,
                               recipient_revision: int) -> tuple[dict, dict]:
    organization = await session.scalar(select(Organization).where(
        Organization.id == organization_id,
    ).with_for_update())
    if organization is None:
        raise HTTPException(404, "Accounting organization was not found")
    counterparty = await session.scalar(select(Counterparty).where(
        Counterparty.id == recipient_id,
    ).with_for_update())
    if counterparty is None or not counterparty.is_active or counterparty.merged_into_id is not None:
        raise HTTPException(409, "Select an active recipient from the counterparty directory")
    if counterparty.revision != recipient_revision:
        raise HTTPException(409, "Recipient directory entry changed; select it again before saving")
    sender = {
        "reference": "accounting.organization",
        "id": organization.id,
        "name": organization.name,
        "unp": organization.unp,
    }
    recipient = {
        "reference": "core.counterparties",
        "id": counterparty.id,
        "name": counterparty.legal_name or counterparty.name,
        "unp": counterparty.unp or "",
        "revision": counterparty.revision,
    }
    return sender, recipient


def _materialize_fields(request_fields: dict, sender: dict, recipient: dict) -> dict:
    contract = {
        "reference": "sales.deal_document",
        "source": request_fields["contract_source"],
        "id": request_fields["contract_id"],
        "number": request_fields["contract_number"],
        "title": request_fields["contract_title"],
        "version": request_fields["contract_version"],
    }
    fields = {key: value for key, value in request_fields.items()
              if key not in {*_RECIPIENT_FIELDS, *_CONTRACT_FIELDS}}
    fields["contract_reference"] = contract["number"]
    fields["contract_identity"] = contract
    fields["sender_identity"] = sender
    fields["sender_legal_entity"] = sender["name"]
    fields["recipient_identity"] = recipient
    fields["recipient_legal_entity"] = recipient["name"]
    return fields


def _blank_fields(package: dict, kind: str, sender: dict) -> dict:
    fields = {key: "" for key in _COMMON_FIELDS}
    prefilled = package.get("prefilled", {})
    contract = prefilled.get("contract_identity")
    fields["contract_reference"] = contract["number"] if contract else ""
    recipient = prefilled.get("recipient_identity")
    if kind == "ttn":
        fields.update({key: "" for key in _TTN_FIELDS})
    fields.update({
        "sender_identity": sender,
        "sender_legal_entity": sender["name"],
        "recipient_identity": recipient,
        "recipient_legal_entity": recipient.get("name", "") if isinstance(recipient, dict) else "",
        "contract_identity": contract,
    })
    fields["items"] = [
        {"line_no": line["line_no"], **{key: line.get(key) or "" for key in _ITEM_FIELDS}}
        for line in package.get("prefilled", {}).get("items", [])
    ]
    return fields


def _flatten(value, prefix="") -> dict[str, object]:
    result = {}
    if isinstance(value, dict):
        for key, item in value.items():
            result.update(_flatten(item, f"{prefix}.{key}" if prefix else str(key)))
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, dict) and isinstance(item.get("line_no"), int):
                line = item["line_no"]
                result.update(_flatten({key: child for key, child in item.items() if key != "line_no"}, f"{prefix}.line_{line}"))
            else:
                result.update(_flatten(item, f"{prefix}.{len(result)}"))
    else:
        result[prefix] = value
    return result


def _timestamp(value) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _history(rows) -> list[dict]:
    output = []
    previous = {}
    for row in rows:
        fields = row.payload.get("fields", {})
        flat = _flatten(fields)
        before = _flatten(previous)
        changes = [
            {"field": key, "before": before.get(key), "after": flat.get(key)}
            for key in sorted(before.keys() | flat.keys())
            if before.get(key) != flat.get(key)
            and (bool(before.get(key)) or bool(flat.get(key)))
        ]
        output.append({
            "id": row.id,
            "revision": row.revision,
            "actor": row.actor,
            "created_at": _timestamp(row.created_at),
            "fields": fields,
            "changes": changes,
        })
        previous = fields
    return output


async def attach_history(session, organization_id: int, source_key: str, kind: str, package: dict) -> dict:
    source = source_name(organization_id, source_key, kind)
    organization = await session.scalar(select(Organization).where(Organization.id == organization_id))
    if organization is None:
        raise HTTPException(404, "Accounting organization was not found")
    sender = {
        "reference": "accounting.organization",
        "id": organization.id,
        "name": organization.name,
        "unp": organization.unp,
    }
    rows = (await session.scalars(select(ShipmentPreparationDraft).where(
        ShipmentPreparationDraft.organization_id == organization_id,
        ShipmentPreparationDraft.source == source,
    ).order_by(ShipmentPreparationDraft.revision))).all()
    if any(
        not isinstance(row.payload, dict)
        or row.payload.get("kind") != kind
        or not isinstance(row.payload.get("fields"), dict)
        or not isinstance(row.payload.get("basis"), dict)
        for row in rows
    ):
        raise HTTPException(409, "Saved TN/TTN draft history is inconsistent; manual review is required")
    history = _history(rows)
    package.update({
        "saved_revision": rows[-1].revision if rows else 0,
        "saved_fields": rows[-1].payload["fields"] if rows else _blank_fields(package, kind, sender),
        "saved_by": rows[-1].actor if rows else None,
        "saved_at": _timestamp(rows[-1].created_at) if rows else None,
        "history": history,
    })
    latest_fields = rows[-1].payload["fields"] if rows else package["saved_fields"]
    source_recipient = package.get("prefilled", {}).get("recipient_identity")
    package["directory_identity_status"] = (
        "source_mismatch" if rows and isinstance(source_recipient, dict)
        and isinstance(latest_fields.get("recipient_identity"), dict)
        and latest_fields["recipient_identity"].get("id") != source_recipient.get("id")
        else "verified" if isinstance(latest_fields.get("sender_identity"), dict)
        and isinstance(latest_fields.get("recipient_identity"), dict)
        else "legacy_unbound" if rows else "recipient_required"
    )
    if package["directory_identity_status"] == "source_mismatch":
        package["blockers"].append(
            "Историческая редакция связана с другим контрагентом; новая редакция будет привязана к покупателю исходного счёта."
        )
    if any(row.payload.get("source_digest") != package["source"]["digest"] for row in rows):
        package["source_history_current"] = False
        package["blockers"].append("Сохранённая редакция связана с другой версией акта; продолжение сохранения заблокировано.")
    else:
        package["source_history_current"] = True
    return package


async def save(session, organization_id: int, source_key: str, package: dict,
               data: ShipmentDocumentDraftInput, actor: str) -> ShipmentPreparationDraft:
    """Append one draft version; caller holds the organization lock and transaction."""
    source = source_name(organization_id, source_key, data.kind)
    current_digest = package.get("source", {}).get("digest")
    if data.source_digest != current_digest:
        raise HTTPException(409, "Verified shipment changed; reload the draft before saving")
    request_fields = _normalize_request_fields(data.fields, data.kind, package)
    command = {
        "source": source,
        "kind": data.kind,
        "request_key": str(data.request_key),
        "expected_revision": data.expected_revision,
        "source_digest": current_digest,
        "fields": request_fields,
    }
    digest = hashlib.sha256(json.dumps(command, ensure_ascii=False, sort_keys=True,
                                       separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    replay = await session.scalar(select(ShipmentPreparationDraft).where(
        ShipmentPreparationDraft.organization_id == organization_id,
        ShipmentPreparationDraft.request_key == str(data.request_key),
    ))
    if replay is not None:
        if replay.source != source or replay.command_digest != digest or replay.actor != actor:
            raise HTTPException(409, "Draft request key already belongs to another command")
        return replay

    head = await session.scalar(select(ShipmentPreparationDraft).where(
        ShipmentPreparationDraft.organization_id == organization_id,
        ShipmentPreparationDraft.source == source,
    ).order_by(ShipmentPreparationDraft.revision.desc()).limit(1))
    revision = head.revision if head else 0
    if revision != data.expected_revision:
        raise HTTPException(409, "TN/TTN draft changed; reload history before saving another version")
    source_contract = package["prefilled"].get("contract_identity")
    if source_contract is not None and (
        request_fields["contract_id"], request_fields["contract_version"], request_fields["contract_number"],
    ) != (source_contract["id"], source_contract["version"], source_contract["number"]):
        raise HTTPException(409, "Используйте договор из сохранённого комплекта исходного счёта.")
    frozen_items = {line["line_no"]: line for line in package["prefilled"]["items"]}
    sourced_items = []
    for item in request_fields["items"]:
        normalized = dict(item)
        for key in _ITEM_FIELDS:
            frozen = frozen_items[item["line_no"]].get(key)
            if frozen is None:
                continue
            if item[key] and item[key] != frozen:
                raise HTTPException(409, "Единица, цена и основание НДС берутся из выпущенного счёта.")
            normalized[key] = frozen
        sourced_items.append(normalized)
    source_recipient = package.get("prefilled", {}).get("recipient_identity")
    if (not isinstance(source_recipient, dict)
            or request_fields["recipient_counterparty_id"] != source_recipient.get("id")):
        raise HTTPException(409, "Recipient must be the exact buyer bound to the source invoice")
    if source_recipient.get("directory_current") is not True:
        raise HTTPException(409, "The source invoice buyer is no longer an active directory record")
    if request_fields["recipient_counterparty_revision"] != source_recipient.get("revision"):
        raise HTTPException(409, "Recipient directory entry changed; reload before saving")
    sender, recipient = await _directory_snapshots(
        session, organization_id,
        request_fields["recipient_counterparty_id"],
        request_fields["recipient_counterparty_revision"],
    )
    recipient = {
        **recipient,
        "directory_current": True,
        "source_document_id": source_recipient["source_document_id"],
        "source_document_version": source_recipient["source_document_version"],
    }
    contract = await contract_snapshot.verified_contract_snapshot(session, organization_id, {
        "counterparty_id": str(recipient["id"]),
        "contract_source": request_fields["contract_source"],
        "contract_id": str(request_fields["contract_id"]),
        "contract": request_fields["contract_number"],
        "contract_title": request_fields["contract_title"],
        "contract_version": str(request_fields["contract_version"]),
    })
    contract_facts = contract_snapshot.sales_result(contract)
    if (contract_facts["number"] != request_fields["contract_number"]
            or contract_facts["version"] != request_fields["contract_version"]):
        raise HTTPException(409, "Contract directory record changed; select it again")
    verified_fields = {
        **request_fields,
        "items": sourced_items,
        "contract_number": contract_facts["number"],
        "contract_title": contract_facts["title"],
        "contract_version": contract_facts["version"],
    }
    fields = _materialize_fields(verified_fields, sender, recipient)
    payload = {
        "kind": data.kind,
        "source_digest": current_digest,
        "fields": fields,
        "request_fields": request_fields,
        "basis": package,
    }
    encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    if len(encoded.encode("utf-8")) > _MAX_PAYLOAD_BYTES:
        raise HTTPException(422, "Draft exceeds 2 MB")
    row = ShipmentPreparationDraft(
        organization_id=organization_id,
        source=source,
        revision=revision + 1,
        request_key=str(data.request_key),
        command_digest=digest,
        payload=payload,
        actor=actor,
    )
    session.add(row)
    await session.flush()
    return row
