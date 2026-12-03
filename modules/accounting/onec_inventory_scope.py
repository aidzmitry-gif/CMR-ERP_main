"""Use confirmed 1C item identity to scope operational inventory valuation."""

import json
from uuid import UUID

from sqlalchemy import select

from core.domain.models import CatalogSourceIdentity, CatalogSourceRevision, Sku
from core.services.native_catalog_import import NOMENCLATURE
from modules.accounting import onec_ledger_intake, service
from modules.accounting.closing_commands import checksum
from modules.accounting.models import Audit, Entry, Line

ACTION = "onec_inventory_sku_scope"


async def validate_map(session, payload, digest, supplied, *, for_posting=False):
    if supplied is None:
        return None
    invalid = service.AccountingError("Карта товаров 1С не подтверждена для этого пакета и каталога ERP.")
    if (
        not isinstance(supplied, dict)
        or set(supplied) != {"source_digest", "organization_unp", "namespace", "sku_ids"}
        or supplied["source_digest"] != digest
        or supplied["organization_unp"] != payload["opening"]["organizationUNP"]
    ):
        raise invalid
    namespace, sku_ids = supplied["namespace"], supplied["sku_ids"]
    if (not isinstance(namespace, str) or not 1 <= len(namespace) <= 64
            or namespace != namespace.strip() or not namespace.isprintable()
            or not isinstance(sku_ids, dict) or not sku_ids):
        raise invalid
    try:
        if any(str(UUID(ref)) != ref or UUID(ref).int == 0 or type(sku_id) is not int or sku_id <= 0
               for ref, sku_id in sku_ids.items()):
            raise invalid
    except (AttributeError, TypeError, ValueError):
        raise invalid from None
    rows = list(payload["opening"]["positions"])
    rows.extend(side for posting in payload["book"]["source"]["ledger"]
                for side in posting["sides"].values() if side is not None)
    source_refs = {value for row in rows for _, entity, value in row["dimensions"] if entity == NOMENCLATURE}
    items = await _catalog_items(session, namespace, sku_ids, for_posting=for_posting)
    if not sku_ids.keys() <= source_refs or {ref: item[0] for ref, item in items.items()} != sku_ids:
        raise invalid
    return {"namespace": namespace, "sku_ids": dict(sku_ids), "sku_codes": {ref: item[1] for ref, item in items.items()}}


async def _catalog_items(session, namespace, refs, *, for_posting=False):
    query = select(
        CatalogSourceIdentity.source_guid, Sku.id, Sku.code, CatalogSourceIdentity.holds,
        CatalogSourceRevision.holds,
    ).join(Sku, Sku.id == CatalogSourceIdentity.sku_id).join(
        CatalogSourceRevision,
        (CatalogSourceRevision.identity_id == CatalogSourceIdentity.id)
        & (CatalogSourceRevision.revision_no == CatalogSourceIdentity.revision_no)
        & (CatalogSourceRevision.source_sha == CatalogSourceIdentity.source_sha)
        & (CatalogSourceRevision.target_sha == CatalogSourceIdentity.target_sha),
    ).where(
        CatalogSourceIdentity.namespace == namespace, CatalogSourceIdentity.entity == NOMENCLATURE,
        CatalogSourceIdentity.kind == "sku", CatalogSourceIdentity.source_guid.in_(refs),
    )
    if for_posting:
        query = query.order_by(CatalogSourceIdentity.source_guid).with_for_update(read=True)
    rows = await session.execute(query)
    return {ref: (sku_id, code) for ref, sku_id, code, identity_holds, revision_holds in rows
            if identity_holds == revision_holds == []}


def _unresolved(line):
    dimensions = line.dimensions or {}
    return (line.account_code.split(".")[0] in {"10", "41"} and bool(dimensions.get("sku"))
            and (not dimensions.get("warehouse") or not dimensions.get("lot")))


def _line_identity(entry, line):
    return checksum([entry.id, entry.digest, line.id, line.account_code, line.dimensions])


async def record_scope(session, org_id, receipt_id, source_digest, mapping, entry_ids):
    """Freeze the actual posted lines under the same transaction as the book receipt."""
    rows = await session.execute(select(Entry, Line).join(Line, Line.entry_id == Entry.id).where(
        Entry.organization_id == org_id, Entry.id.in_(entry_ids),
    ))
    sku_ids = mapping["sku_ids"]
    anchored = {}
    for entry, line in rows:
        if _unresolved(line) and (ref := line.dimensions["sku"]) in sku_ids:
            tagged_refs = {value for key, raw in line.dimensions.items() if key.startswith("onec_analytic_")
                           for _, entity, value in (json.loads(raw),) if entity == NOMENCLATURE and value}
            if tagged_refs == {ref}:
                anchored[str(line.id)] = [ref, sku_ids[ref], mapping["sku_codes"][ref], _line_identity(entry, line)]
    if not anchored:
        return
    snapshot = {
        "organization_id": org_id, "receipt_id": receipt_id, "source_digest": source_digest,
        "namespace": mapping["namespace"], "lines": anchored, "booked_through_entry_id": max(entry_ids),
    }
    service.audit(session, org_id, onec_ledger_intake.ACTOR, ACTION,
                  {"snapshot": snapshot, "digest": checksum(snapshot)})


async def valuation_rows(session, org_id, sku_code, rows, *, before_entry_id=None):
    """Exclude an incomplete row only when it is proven to concern a different item."""
    candidate_ids = {str(line.id) for _, line in rows if _unresolved(line)}
    if not candidate_ids:
        return rows
    scopes = (await session.scalars(select(Audit.detail).where(
        Audit.organization_id == org_id, Audit.actor == onec_ledger_intake.ACTOR, Audit.action == ACTION,
    ))).all()
    if not scopes:
        return rows
    # SKU code is the catalog's stable natural key. A repeat can use an archived card.
    selected = select(Sku.id).where(Sku.code == sku_code)
    if before_entry_id is None:
        selected = selected.where(Sku.is_active.is_(True))
    selected_id = await session.scalar(selected)
    if selected_id is None:
        return rows
    exclusions = {}
    seen = set()
    for scope in scopes:
        snapshot = scope["snapshot"]
        if snapshot["organization_id"] != org_id or checksum(snapshot) != scope["digest"]:
            raise service.AccountingError("Контрольная сумма складской аналитики 1С изменилась.")
        if before_entry_id is not None and snapshot["booked_through_entry_id"] >= before_entry_id:
            continue
        lines = snapshot["lines"]
        intersection = candidate_ids & lines.keys()
        if intersection & seen:
            raise service.AccountingError("Для строки книги 1С зарегистрированы разные складские подтверждения.")
        seen.update(intersection)
        foreign = {line_id: lines[line_id] for line_id in intersection
                   if lines[line_id][1] != selected_id and lines[line_id][2] != sku_code}
        if not foreign:
            continue
        if before_entry_id is None:
            current = await _catalog_items(session, snapshot["namespace"], {item[0] for item in foreign.values()})
            foreign = {line_id: item for line_id, item in foreign.items() if current.get(item[0]) == tuple(item[1:3])}
        # A saved posting is verified using the catalog codes attested before its registration.
        exclusions.update({line_id: item[3] for line_id, item in foreign.items()})
    return [(entry, line) for entry, line in rows
            if str(line.id) not in exclusions or _line_identity(entry, line) != exclusions[str(line.id)]]
