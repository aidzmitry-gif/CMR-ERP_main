"""Keep verified historical 1C document editions attached to saved reports."""

import hashlib
import json
from collections import Counter, defaultdict
from uuid import UUID

from sqlalchemy import or_, select, text, tuple_

from core.domain.document_source import DocumentSourceRevision
from core.domain.models import SyncLink
from core.services.native_document_stage import BOUND
from modules.accounting import onec_ledger_close, service
from modules.accounting.closing_commands import checksum
from modules.accounting.models import Audit

ACTOR = "system:onec-report-documents"
ACTION = "onec_report_document_editions"

HEADER_FIELDS = ("Ref_Key", "DataVersion", "Date", "Posted", "DeletionMark", "Организация_Key")


async def verify_document_revisions(session, org_id, quarter, receipt_id, report_digest, proof_input):
    from modules.sales.document_registry import ACCOUNTING_OPERATIONS

    reports = {}
    for kind in ("cashflow", "vat"):
        rows = await onec_ledger_close.saved_report_sources(session, org_id, quarter, receipt_id, report_digest, kind, None)
        if rows is not None:
            reports[kind] = rows
    if not reports:
        raise service.AccountingError("Сохранённые строки ДДС или НДС не найдены.")

    receipt = await session.scalar(select(Audit.detail).where(
        Audit.id == receipt_id, Audit.organization_id == org_id, Audit.action == onec_ledger_close.ACTION,
        Audit.actor == onec_ledger_close.ACTOR,
    ))
    if receipt is None or receipt["snapshot"]["source_digest"] != proof_input["book_digest"]:
        raise service.AccountingError("Версии документов относятся к другому пакету книги 1С.")
    source_headers = proof_input["headers"]
    org_ref = proof_input["organization_ref"]
    if str(UUID(org_ref)) != org_ref:
        raise ValueError("Invalid 1C organization reference")
    links = (await session.execute(select(SyncLink.entity_id, SyncLink.external_ref).where(
        SyncLink.entity_type == "organization", SyncLink.system == "1c", SyncLink.origin == "1c",
        SyncLink.direction == "in", SyncLink.state == "synced",
        or_(SyncLink.entity_id == org_id, SyncLink.external_ref == org_ref),
    ))).all()
    if links != [(org_id, org_ref)]:
        raise service.AccountingError("Организация отчёта не совпадает с источником документов 1С.")

    document_keys = {(row["recorder_type"], row["recorder"]) for rows in reports.values() for row in rows
                     if row["recorder_type"] not in ACCOUNTING_OPERATIONS}
    expected = {}
    for entity, source in source_headers["source"]["sets"].items():
        for header in source["rows"]:
            key = entity, header["Ref_Key"]
            if key not in document_keys or header["Организация_Key"] != org_ref:
                continue
            if key in expected or not header["DataVersion"]:
                raise ValueError("Duplicate or missing 1C document version")
            expected[key] = {field: header[field] for field in HEADER_FIELDS}

    organization_hash = hashlib.sha256(org_ref.encode()).hexdigest()
    revisions = defaultdict(list)
    lookup = sorted((*key, header["DataVersion"]) for key, header in expected.items())
    archive = DocumentSourceRevision
    for offset in range(0, len(lookup), 300):
        batch = lookup[offset:offset + 300]
        rows = (await session.scalars(select(archive).where(
            archive.organization_sha256 == organization_hash, archive.source_scope == BOUND,
            tuple_(archive.entity, archive.source_guid, archive.data_version).in_(batch),
        ))).all()
        for row in rows:
            revisions[row.entity, row.source_guid].append(row)

    outcomes, versions = {}, {}
    for key in document_keys:
        matches = revisions[key]
        if key not in expected:
            outcomes[key] = "missing_source_header"
        elif expected[key]["Posted"] is not True or expected[key]["DeletionMark"] is not False:
            outcomes[key] = "source_not_posted"
        elif not matches:
            outcomes[key] = "edition_not_in_archive"
        elif len(matches) != 1:
            outcomes[key] = "ambiguous_edition"
        else:
            row, = matches
            values = json.loads(row.source_text)
            if (hashlib.sha256(row.source_text.encode()).hexdigest() != row.source_sha
                    or any(values.get(field) != value for field, value in expected[key].items())):
                outcomes[key] = "edition_integrity_conflict"
                continue
            outcomes[key] = "matched"
            versions[key] = {"namespace": row.namespace, "revision_no": row.revision_no,
                             "source_sha256": row.source_sha, "data_version": row.data_version}

    bindings, summary = [], {}
    for kind, rows in reports.items():
        counts = Counter()
        for row in rows:
            key = row["recorder_type"], row["recorder"]
            status = "ledger_only" if key[0] in ACCOUNTING_OPERATIONS else outcomes[key]
            counts[status] += 1
            if status == "matched":
                bindings.append({"report_kind": kind, **row, "edition": versions[key]})
        summary[kind] = dict(counts)
    return {"organization_id": org_id, "quarter": quarter, "receipt_id": receipt_id, "report_digest": report_digest,
            "source_evidence_digest": checksum(proof_input), "summary": summary,
            "complete": all(status in {"matched", "ledger_only"} for counts in summary.values() for status in counts),
            "bindings": bindings}


async def _saved(session, org_id, quarter, receipt_id, report_digest):
    stored = (await session.scalars(select(Audit.detail).where(
        Audit.organization_id == org_id, Audit.action == ACTION, Audit.actor == ACTOR,
        Audit.detail["receipt_id"].as_integer() == receipt_id,
    ))).one_or_none()
    if stored is None:
        return None
    result = stored["snapshot"]
    if (checksum(result) != stored["digest"] or not result["complete"]
            or (result["organization_id"], result["quarter"], result["receipt_id"], result["report_digest"])
            != (org_id, quarter, receipt_id, report_digest)):
        raise service.AccountingError("Ведомость редакций 1С не совпадает с сохранённым отчётом.")
    return result


async def record_document_revisions(session, org_id, quarter, receipt_id, report_digest, proof_input):
    await service.lock_organization(session, org_id)
    saved = await _saved(session, org_id, quarter, receipt_id, report_digest)
    if saved is not None:
        if saved["source_evidence_digest"] != checksum(proof_input):
            raise service.AccountingError("На отчёт уже сохранена ведомость по другому пакету редакций 1С.")
        return saved
    result = await verify_document_revisions(session, org_id, quarter, receipt_id, report_digest, proof_input)
    if result["complete"]:
        operator = await session.scalar(text("select current_user"))
        session.add(Audit(organization_id=org_id, actor=ACTOR, action=ACTION, detail={
            "receipt_id": receipt_id, "snapshot": result, "digest": checksum(result), "operator": operator,
        }))
        await session.flush()
    return result


async def archived_line_ids(session, org_id, quarter, receipt_id, report_digest, kind):
    report = await _saved(session, org_id, quarter, receipt_id, report_digest)
    return {item["line_id"] for item in report["bindings"] if item["report_kind"] == kind} if report else set()


async def archived_report_document(session, org_id, quarter, receipt_id, report_digest, kind, line_id, org_ref):
    rows = await onec_ledger_close.saved_report_sources(session, org_id, quarter, receipt_id, report_digest, kind, None)
    row = next((item for item in rows or () if item["line_id"] == line_id), None)
    if row is None:
        return None
    report = await _saved(session, org_id, quarter, receipt_id, report_digest)
    if report is None:
        return None
    bindings = [item for item in report["bindings"] if item["report_kind"] == kind and item["line_id"] == line_id]
    if not bindings:
        return None
    if len(bindings) != 1 or any(bindings[0].get(key) != value for key, value in row.items()):
        raise service.AccountingError("Привязка документа 1С не совпадает со строкой отчёта.")
    edition = bindings[0]["edition"]
    archive = DocumentSourceRevision
    document = await session.scalar(select(archive).where(
        archive.organization_sha256 == hashlib.sha256(org_ref.encode()).hexdigest(), archive.source_scope == BOUND,
        archive.entity == row["recorder_type"], archive.source_guid == row["recorder"],
        archive.namespace == edition["namespace"], archive.revision_no == edition["revision_no"],
        archive.data_version == edition["data_version"], archive.source_sha == edition["source_sha256"],
    ))
    if document is None:
        raise service.AccountingError("Сохранённая редакция документа 1С не найдена в архиве.")
    return document
