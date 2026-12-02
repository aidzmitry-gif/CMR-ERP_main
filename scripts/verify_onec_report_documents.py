"""Verify report-to-archive document editions on a PostgreSQL copy, without posting."""

import argparse
import asyncio
import hashlib
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from uuid import UUID

from sqlalchemy import or_, select, text, tuple_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.domain.document_source import DocumentSourceRevision  # noqa: E402
from core.domain.models import SyncLink  # noqa: E402
from core.services.native_document_stage import BOUND  # noqa: E402
from modules.accounting import onec_ledger_close, service  # noqa: E402
from modules.accounting.closing_commands import checksum  # noqa: E402
from modules.accounting.models import Audit  # noqa: E402
from modules.sales.document_registry import ACCOUNTING_OPERATIONS  # noqa: E402
from scripts.verify_onec_ledger_import import _postgres_target, load_verified  # noqa: E402

HEADER_FIELDS = ("Ref_Key", "DataVersion", "Date", "Posted", "DeletionMark", "Организация_Key")


async def verify_document_revisions(session, org_id, quarter, receipt_id, report_digest, proof_input):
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


async def verify_target(org, quarter, receipt_id, digest, headers):
    engine = create_async_engine(_postgres_target("ONEC_REPORT_COPY_DB_URL"), hide_parameters=True)
    try:
        async with async_sessionmaker(engine).begin() as session:
            await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            return await verify_document_revisions(session, org, quarter, receipt_id, digest, headers)
    finally:
        await engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--org", type=int, required=True)
    parser.add_argument("--quarter", required=True)
    parser.add_argument("--receipt", type=int, required=True)
    parser.add_argument("--report-digest", required=True)
    parser.add_argument("--headers", type=Path, required=True,
                        help="Reviewed JSON envelope containing book_digest, organization_ref and 1C headers")
    parser.add_argument("--headers-sha256", required=True)
    args = parser.parse_args()
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        headers = load_verified(args.headers, args.headers_sha256)
        result = asyncio.run(verify_target(args.org, args.quarter, args.receipt, args.report_digest, headers))
    except (OSError, KeyError, TypeError, ValueError, SQLAlchemyError, service.AccountingError) as error:
        parser.exit(1, f"Report-to-archive verification rejected: {type(error).__name__}\n")
    summary = {key: value for key, value in result.items() if key != "bindings"}
    print(json.dumps({**summary, "proof_digest": checksum(result)}, indent=2))
    return 0 if result["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
