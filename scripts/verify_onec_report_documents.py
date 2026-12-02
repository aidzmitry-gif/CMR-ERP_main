"""Verify report-to-archive document editions on a PostgreSQL copy, without posting."""

import argparse
import asyncio
import json
import sys
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from modules.accounting import onec_report_documents, service  # noqa: E402
from modules.accounting.closing_commands import checksum  # noqa: E402
from scripts.verify_onec_ledger_import import (  # noqa: E402
    _postgres_target,
    load_verified,
    parse_verified_json,
)


def expected_scope(cashflow, vat):
    if cashflow is None and vat is None:
        return None
    expected = {}
    for kind, counts in (("cashflow", cashflow), ("vat", vat)):
        if counts is None or min(counts) < 0 or not sum(counts):
            raise ValueError("Both reports need non-negative counts and at least one row")
        expected[kind] = {
            outcome: count for outcome, count in zip(("matched", "ledger_only"), counts, strict=True)
            if count
        }
    return expected


async def verify_target(org, quarter, receipt_id, digest, headers, *, record=False, expected_summary=None):
    engine = create_async_engine(_postgres_target("ONEC_REPORT_COPY_DB_URL"), hide_parameters=True)
    try:
        async with async_sessionmaker(engine).begin() as session:
            if record:
                result = await onec_report_documents.record_document_revisions(
                    session, org, quarter, receipt_id, digest, headers,
                )
            else:
                await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                result = await onec_report_documents.verify_document_revisions(
                    session, org, quarter, receipt_id, digest, headers,
                )
            if expected_summary is None:
                return result
            matches = result["summary"] == expected_summary
            if record and not matches:
                await session.rollback()
            return {**result, "complete": result["complete"] and matches,
                    "expected_summary": expected_summary, "scope_matches": matches,
                    "proof_digest": checksum(result)}
    finally:
        await engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--org", type=int, required=True)
    parser.add_argument("--quarter", required=True)
    parser.add_argument("--receipt", type=int, required=True)
    parser.add_argument("--report-digest", required=True)
    parser.add_argument("--headers", type=Path, required=True,
                        help="Reviewed JSON envelope, or - to read the exact bytes from standard input")
    parser.add_argument("--headers-sha256", required=True)
    for kind in ("cashflow", "vat"):
        parser.add_argument(
            f"--expect-{kind}", type=int, nargs=2, metavar=("MATCHED", "LEDGER_ONLY"),
            help="Independently checked counts for this report. Provide both reports together.",
        )
    parser.add_argument("--record", action="store_true", help="Record the complete verification on the selected copy")
    args = parser.parse_args()
    try:
        expected_summary = expected_scope(args.expect_cashflow, args.expect_vat)
    except ValueError as error:
        parser.error(str(error))
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        if args.headers == Path("-"):
            headers = parse_verified_json(sys.stdin.buffer.read(), args.headers_sha256, source="standard input")
        else:
            headers = load_verified(args.headers, args.headers_sha256)
        result = asyncio.run(verify_target(
            args.org, args.quarter, args.receipt, args.report_digest, headers,
            record=args.record, expected_summary=expected_summary,
        ))
    except (OSError, KeyError, TypeError, ValueError, SQLAlchemyError, service.AccountingError) as error:
        parser.exit(1, f"Report-to-archive verification rejected: {type(error).__name__}\n")
    summary = {key: value for key, value in result.items() if key != "bindings"}
    summary["proof_digest"] = result.get("proof_digest") or checksum(result)
    print(json.dumps(summary, indent=2))
    return 0 if result["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
