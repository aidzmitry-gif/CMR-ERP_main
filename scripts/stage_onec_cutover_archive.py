"""Extend the held 1C document archive for a verified book cutover."""

import argparse
import asyncio
import hashlib
import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from uuid import UUID

from sqlalchemy import or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.domain.models import SyncLink  # noqa: E402
from core.services.native_document_stage import (  # noqa: E402
    DocumentStageConflict,
    merge_cutover_archive,
)
from modules.accounting import onec_ledger_intake, onec_ledger_replay, service  # noqa: E402
from scripts.verify_onec_ledger_import import _postgres_target, load_verified  # noqa: E402


async def apply_archive(organization, book_receipt, book_digest, plan_sha256, archive):
    if not plan_sha256:
        raise ValueError("A confirmed cutover plan is required")
    start = date.fromisoformat(archive["period_start"])
    end = date.fromisoformat(archive["period_end"])
    corrections = archive["expected_previous"]
    previous = {(item["entity"], item["source_guid"]): item["sha256"] for item in corrections}
    if len(previous) != len(corrections):
        raise DocumentStageConflict("EXPECTED_PREVIOUS_SCOPE")
    engine = create_async_engine(_postgres_target("ONEC_CUTOVER_DB_URL"), hide_parameters=True)
    try:
        async with async_sessionmaker(engine).begin() as session:
            await service.lock_organization(session, organization)
            receipt, _ = await onec_ledger_intake.read_booked_source(
                session, organization, book_receipt, book_digest, cutover_plan=plan_sha256,
            )
            await onec_ledger_replay.booked_source(session, organization, book_receipt, book_digest)
            if (start.isoformat() != receipt["cutover"]
                    or end != date.fromisoformat(receipt["through"]) + timedelta(days=1)):
                raise DocumentStageConflict("ARCHIVE_BOOK_PERIOD_MISMATCH")
            links = (await session.execute(select(SyncLink.entity_id, SyncLink.external_ref).where(
                SyncLink.entity_type == "organization", SyncLink.system == "1c", SyncLink.origin == "1c",
                SyncLink.direction == "in", SyncLink.state == "synced",
                or_(SyncLink.entity_id == organization, SyncLink.external_ref == archive["organization_ref"]),
            ).with_for_update(read=True))).all()
            refs = [ref for owner, ref in links if owner == organization]
            if len(refs) != 1 or refs[0] != archive["organization_ref"]:
                raise DocumentStageConflict("ARCHIVE_ORGANIZATION_BINDING")
            ref = refs[0]
            if not isinstance(ref, str) or str(UUID(ref)) != ref or sum(link == ref for _, link in links) != 1:
                raise DocumentStageConflict("ARCHIVE_ORGANIZATION_BINDING")
            actor = await session.scalar(text("select current_user"))
            return await session.run_sync(lambda sync: merge_cutover_archive(
                sync, archive["namespace"], archive["rows"], actor=actor,
                entity_scopes=archive["entity_scopes"], organization_sha256=hashlib.sha256(ref.encode()).hexdigest(),
                period_start=datetime.combine(start, datetime.min.time()), period_end=datetime.combine(end, datetime.min.time()),
                expected_previous=previous,
            ))
    finally:
        await engine.dispose()
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--archive-sha256", required=True)
    parser.add_argument("--org", required=True, type=int)
    parser.add_argument("--book-receipt-id", required=True, type=int)
    parser.add_argument("--book-digest", required=True)
    parser.add_argument("--plan-sha256", required=True)
    args = parser.parse_args()
    if min(args.org, args.book_receipt_id) < 1:
        parser.error("Organization and receipt IDs must be positive")
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        archive = load_verified(args.archive, args.archive_sha256)
        result = asyncio.run(apply_archive(args.org, args.book_receipt_id, args.book_digest, args.plan_sha256, archive))
    except DocumentStageConflict as error:
        parser.exit(1, f"Archive cutover rejected: {error}\n")
    except (OSError, KeyError, TypeError, ValueError, SQLAlchemyError) as error:
        parser.exit(1, f"Archive cutover rejected: {type(error).__name__}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
