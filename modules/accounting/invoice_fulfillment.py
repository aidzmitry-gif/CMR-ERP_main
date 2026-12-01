"""Ledger evidence for invoice cancellation; never an external-coverage claim."""
import hashlib
import json

from fastapi import HTTPException
from sqlalchemy import case, cast, column, func, literal, or_, select
from sqlalchemy.dialects.postgresql import JSONB

from modules.accounting.models import Entry, Inbox, Line, SourceControl


async def correction_chain(session, organization_id, rows, *, as_of=None, known_before=None):
    """Include accounting corrections and ancestors of the selected ledger entries."""
    scope = [Entry.organization_id == organization_id]
    if as_of is not None:
        scope.append(Entry.posting_date <= as_of)
    if known_before is not None:
        scope.append(Entry.created_at < known_before)
    entries = {row.id: row for row in rows}
    missing = set()
    frontier = set(entries)
    while frontier:
        parents = {entries[key].correction_of for key in frontier
                   if entries[key].correction_of is not None} - entries.keys()
        related = (await session.scalars(select(Entry).where(
            *scope,
            or_(Entry.id.in_(parents), Entry.correction_of.in_(frontier)),
        ).order_by(Entry.id).execution_options(populate_existing=True))).all()
        missing.update(parents - {row.id for row in related})
        frontier = {row.id for row in related} - entries.keys()
        entries.update({row.id: row for row in related})
    return entries, missing


async def snapshot(session, organization_id, document_id):
    """Caller authorizes and holds the organization lock through final commit.

    Discover all exact source/settlement matches, including manual entries and
    both directions of correction chains. A zero net balance cannot erase them.
    Consumers must separately establish legacy coverage and classify evidence;
    this function cannot issue a no-shipment certificate.
    """
    if type(document_id) is not int or document_id <= 0:
        raise HTTPException(422, "An exact positive invoice ID is required")
    facts = {"organization_id": organization_id, "document_id": document_id,
             "scope": "accounting_issue", "coverage_complete": False,
             "coverage_basis": "exact_local_ledger_references",
             **await _invoice_proof(session, organization_id, {f"sales:document:{document_id}"})}
    encoded = _canonical_facts(facts)
    return {"facts": json.loads(encoded), "digest": hashlib.sha256(encoded.encode()).hexdigest()}


async def work_contact_invoice_digest(session, organization_id, document_ids):
    """Fingerprint exact local invoice evidence under the organization write lock."""
    targets = {f"sales:document:{document_id}" for document_id in document_ids}
    payload = {"organization_id": organization_id, "invoices": sorted(targets)}
    if targets:
        payload["proof"] = await _invoice_proof(session, organization_id, targets)
    return hashlib.sha256(_canonical_facts(payload).encode()).hexdigest()


def _canonical_facts(facts):
    return json.dumps(facts, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


async def _invoice_proof(session, organization_id, targets):
    matched = select(Line.entry_id).where(
        Line.dimensions["settlement_document"].as_string().in_(sorted(targets)),
    )
    rows = (await session.scalars(select(Entry).where(
        Entry.organization_id == organization_id,
        or_(Entry.source.in_(sorted(targets)), Entry.id.in_(matched)),
    ).order_by(Entry.id).execution_options(populate_existing=True))).all()
    entries, missing = await correction_chain(session, organization_id, rows)
    lines = (await session.scalars(select(Line).where(
        Line.entry_id.in_(entries),
    ).order_by(Line.entry_id, Line.id).execution_options(populate_existing=True))).all() if entries else []
    # Preserve actual persisted fields, not just the stored posting hash: this
    # also invalidates a review if legacy SQL changed an analytical dimension.
    def fields(row):
        return {column.name: getattr(row, column.name) for column in row.__table__.columns}

    controls = (await session.scalars(select(SourceControl).where(
        SourceControl.organization_id == organization_id,
        or_(SourceControl.source.in_(sorted(targets)), SourceControl.entry_id.in_(entries)),
    ).order_by(SourceControl.id).execution_options(populate_existing=True))).all()
    queue_query = select(Inbox).where(
        Inbox.organization_id == organization_id,
    )
    if session.get_bind().dialect.name == "postgresql":
        payload = cast(Inbox.payload, JSONB)
        items = payload["lines"]
        queued_line = func.jsonb_array_elements(case(
            (func.jsonb_typeof(items) == "array", items),
            else_=literal([], type_=JSONB),
        )).table_valued(column("value", JSONB))
        has_invoice_line = select(literal(1)).select_from(queued_line).where(
            queued_line.c.value["dimensions"]["settlement_document"].as_string().in_(sorted(targets)),
        ).correlate(Inbox).exists()
        queue_query = queue_query.where(or_(
            Inbox.entry_id.in_(entries),
            payload["source"].as_string().in_(sorted(targets)),
            payload["correction_of"].as_string().in_([str(entry_id) for entry_id in entries]),
            has_invoice_line,
        ))
    queued = (await session.scalars(
        queue_query.order_by(Inbox.id).execution_options(populate_existing=True),
    )).all()

    def relevant_queue(row):
        if row.entry_id in entries:
            return True
        payload = row.payload
        if not isinstance(payload, dict):
            return False
        source = payload.get("source")
        if isinstance(source, str) and source in targets:
            return True
        correction = payload.get("correction_of")
        if type(correction) is int and correction > 0 and correction in entries:
            return True
        items = payload.get("lines")
        return isinstance(items, list) and any(
            isinstance(item, dict) and isinstance(item.get("dimensions"), dict)
            and isinstance(item["dimensions"].get("settlement_document"), str)
            and item["dimensions"]["settlement_document"] in targets for item in items
        )

    return {"missing_correction_ids": sorted(missing),
            "source_controls": [fields(row) for row in controls],
            "inbox": [fields(row) for row in queued if relevant_queue(row)],
            "entries": [fields(entries[key]) for key in sorted(entries)],
            "lines": [fields(line) for line in lines]}
