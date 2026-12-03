"""Verify signed 1C turnover and identify certified prior closing operations."""

import argparse
import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from modules.accounting.onec_ledger_source import review  # noqa: E402


def load_verified(path, expected_digest, *, object_pairs_hook=None):
    return parse_verified_json(
        path.read_bytes(), expected_digest, source=path.name, object_pairs_hook=object_pairs_hook,
    )


def parse_verified_json(contents, expected_digest, *, source, object_pairs_hook=None):
    if hashlib.sha256(contents).hexdigest() != expected_digest:
        raise ValueError(f"Incorrect SHA-256 for {source}")
    return json.loads(contents, object_pairs_hook=object_pairs_hook)


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("The department map contains repeated fields")
    return result


async def stage_in_rehearsal(organization, package, currencies=None, *, close_quarter=None, historical_vat=None,
                             historical_cash=None, historical_trial=None, department_map=None):
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from modules.accounting.closing_commands import checksum
    from modules.accounting.onec_ledger_close import finalize
    from modules.accounting.onec_ledger_intake import admit
    from modules.accounting.onec_ledger_replay import book_source
    from modules.accounting.onec_vat_rehearsal import register

    if department_map is not None and currencies is None:
        raise ValueError("A department map requires rehearsal posting")
    target = make_url(os.environ["ONEC_REHEARSAL_DB_URL"])
    if target.drivername != "postgresql+psycopg" or target.host != "127.0.0.1":
        raise ValueError("The rehearsal database must use local PostgreSQL")
    engine = create_async_engine(target, hide_parameters=True)
    factory = async_sessionmaker(engine)
    try:
        async with factory.begin() as session:
            receipt = await admit(session, organization, package, checksum(package))
            if currencies is None:
                return receipt
            booked = await book_source(session, organization, receipt["receipt_id"], receipt["digest"], currencies,
                                       department_map=department_map)
        if close_quarter is None:
            return booked
        if historical_vat is not None:
            async with factory.begin() as session:
                await register(session, organization, close_quarter, receipt["receipt_id"], receipt["digest"],
                               historical_vat)
        async with factory.begin() as session:
            closed = await finalize(session, organization, close_quarter, receipt["receipt_id"], receipt["digest"],
                                    historical_cash=historical_cash, historical_trial=historical_trial)
        return {**booked, "historical_close": closed}
    finally:
        await engine.dispose()


def _postgres_target(variable):
    from sqlalchemy.engine import make_url

    target = make_url(os.environ[variable])
    if target.drivername != "postgresql+psycopg" or not target.host or not target.database or target.query:
        raise ValueError("An explicit PostgreSQL destination without URL overrides is required")
    return target


async def preview_target(organization, package, currencies, *, department_map=None, inventory_sku_map=None,
                         include_opening_command=False):
    from sqlalchemy import text
    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from modules.accounting.closing_commands import checksum
    from modules.accounting.onec_ledger_replay import preview_destination

    engine = create_async_engine(_postgres_target("ONEC_PREFLIGHT_DB_URL"), hide_parameters=True)
    try:
        async with async_sessionmaker(engine).begin() as session:
            await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            session.info["accounting_read_only_snapshot"] = True
            return await preview_destination(
                session, organization, package, checksum(package), currencies,
                department_map=department_map, inventory_sku_map=inventory_sku_map,
                include_opening_command=include_opening_command,
            )
    except SQLAlchemyError as error:
        raise ValueError("Destination database could not be checked read-only") from error
    finally:
        await engine.dispose()


async def apply_cutover(organization, package, currencies, plan_sha256, *, department_map=None,
                        inventory_sku_map=None):
    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from modules.accounting.closing_commands import checksum
    from modules.accounting.onec_ledger_replay import book_cutover

    engine = create_async_engine(_postgres_target("ONEC_CUTOVER_DB_URL"), hide_parameters=True)
    try:
        async with async_sessionmaker(engine).begin() as session:
            return await book_cutover(session, organization, package, checksum(package), currencies, plan_sha256,
                                      department_map=department_map, inventory_sku_map=inventory_sku_map)
    except SQLAlchemyError as error:
        raise ValueError("Historical cutover transaction was not confirmed") from error
    finally:
        await engine.dispose()


async def register_cutover_chart(organization, package, chart):
    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from modules.accounting.closing_commands import checksum
    from modules.accounting.onec_historical_chart import register

    engine = create_async_engine(_postgres_target("ONEC_CUTOVER_DB_URL"), hide_parameters=True)
    try:
        async with async_sessionmaker(engine).begin() as session:
            return await register(session, organization, package, checksum(package), chart)
    except SQLAlchemyError as error:
        raise ValueError("Historical chart registration was not confirmed") from error
    finally:
        await engine.dispose()


async def close_cutover(organization, package, quarter, receipt_id, plan_sha256, *, vat, cash, trial):
    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from modules.accounting.closing_commands import checksum
    from modules.accounting.onec_ledger_close import finalize
    from modules.accounting.onec_vat_rehearsal import register

    if any(control is None for control in (vat, cash, trial)):
        raise ValueError("Closing a cutover requires all three historical controls")
    digest = checksum(package)
    engine = create_async_engine(_postgres_target("ONEC_CUTOVER_DB_URL"), hide_parameters=True)
    try:
        async with async_sessionmaker(engine).begin() as session:
            await register(session, organization, quarter, receipt_id, digest, vat, cutover_plan=plan_sha256)
            return await finalize(
                session, organization, quarter, receipt_id, digest,
                historical_cash=cash, historical_trial=trial, cutover_plan=plan_sha256,
            )
    except SQLAlchemyError as error:
        raise ValueError("Historical closing transaction was not confirmed") from error
    finally:
        await engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--book", type=Path, required=True)
    parser.add_argument("--book-sha256", required=True)
    parser.add_argument("--closing", type=Path, required=True)
    parser.add_argument("--closing-sha256", required=True)
    parser.add_argument("--replay", type=Path)
    parser.add_argument("--replay-sha256")
    parser.add_argument("--opening", type=Path)
    parser.add_argument("--opening-sha256")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--stage-org", type=int, help="Record the verified source in the marked rehearsal database")
    mode.add_argument("--preview-org", type=int, help="Check the book in ONEC_PREFLIGHT_DB_URL without updating it")
    mode.add_argument("--register-chart-org", type=int, help="Register reviewed source account versions before cutover")
    mode.add_argument("--apply-org", type=int, help="Book a reviewed cutover in ONEC_CUTOVER_DB_URL")
    mode.add_argument("--finalize-org", type=int, help="Reconcile and close an already booked cutover in ONEC_CUTOVER_DB_URL")
    parser.add_argument("--historical-chart", type=Path, help="Reviewed account versions bound to the exact source digest")
    parser.add_argument("--historical-chart-sha256")
    parser.add_argument("--source-receipt-id", type=int, help="Receipt of the booked cutover")
    parser.add_argument("--plan-sha256", help="Exact plan_sha256 from the read-only preview after opening balances")
    parser.add_argument("--rehearsal-currencies", "--currencies", type=Path, help="Verified 1C reference-to-ISO map")
    parser.add_argument("--rehearsal-currencies-sha256", "--currencies-sha256")
    parser.add_argument("--department-map", type=Path,
                        help="Reviewed source_digest, organization_unp and 1C-reference-to-ERP departments map")
    parser.add_argument("--department-map-sha256")
    parser.add_argument("--inventory-sku-map", type=Path,
                        help="Reviewed source_digest, organization_unp, namespace and sku_ids from the target catalog")
    parser.add_argument("--inventory-sku-map-sha256")
    parser.add_argument("--opening-command-out", type=Path,
                        help="Save the prepared opening import command to a new file in a private directory")
    parser.add_argument("--close-quarter", help="Certify the booked 1C quarter and save its ERP trial balance")
    parser.add_argument("--historical-vat", type=Path, help="Record reconciled 1C VAT registers before closing")
    parser.add_argument("--historical-vat-sha256")
    parser.add_argument("--historical-cash", type=Path, help="Reconcile and save the bank cash report before closing")
    parser.add_argument("--historical-cash-sha256")
    parser.add_argument("--historical-trial", type=Path, help="Reconcile and save the P&L against the 1C trial balance")
    parser.add_argument("--historical-trial-sha256")
    args = parser.parse_args()
    if bool(args.replay) != bool(args.replay_sha256):
        parser.error("--replay and --replay-sha256 are required together")
    if bool(args.opening) != bool(args.opening_sha256):
        parser.error("--opening and --opening-sha256 are required together")
    organization = next((value for value in (
        args.preview_org, args.apply_org, args.finalize_org, args.stage_org, args.register_chart_org,
    ) if value is not None), None)
    if organization is not None and (organization < 1 or args.opening is None or args.replay is not None):
        parser.error("The destination modes require a positive organization ID and --opening")
    registering_chart = args.register_chart_org is not None
    if bool(args.historical_chart) != registering_chart or bool(args.historical_chart_sha256) != registering_chart:
        parser.error("--register-chart-org requires --historical-chart and its SHA-256")
    if (bool(args.rehearsal_currencies) != bool(args.rehearsal_currencies_sha256)
            or (args.rehearsal_currencies is not None and (organization is None or registering_chart))):
        parser.error("--currencies requires its SHA-256 and an organization using a ledger mode")
    if (args.preview_org is not None or args.apply_org is not None) and args.rehearsal_currencies is None:
        parser.error("--preview-org and --apply-org require --currencies")
    if (bool(args.department_map) != bool(args.department_map_sha256)
            or (args.department_map is not None and args.rehearsal_currencies is None)):
        parser.error("--department-map requires its SHA-256 and --currencies in a posting or preview mode")
    if (bool(args.inventory_sku_map) != bool(args.inventory_sku_map_sha256)
            or (args.inventory_sku_map is not None and args.preview_org is None and args.apply_org is None)):
        parser.error("--inventory-sku-map requires its SHA-256 and --preview-org or --apply-org")
    if args.opening_command_out is not None and args.preview_org is None:
        parser.error("--opening-command-out requires --preview-org")
    if bool(args.plan_sha256) != (args.apply_org is not None or args.finalize_org is not None):
        parser.error("Use --plan-sha256 with --apply-org or --finalize-org")
    if args.finalize_org is not None:
        if (not args.source_receipt_id or args.source_receipt_id < 1 or not args.close_quarter
                or not all((args.historical_vat, args.historical_cash, args.historical_trial))
                or args.rehearsal_currencies is not None):
            parser.error("--finalize-org requires --source-receipt-id, --close-quarter and all three historical controls")
    elif args.source_receipt_id is not None:
        parser.error("--source-receipt-id requires --finalize-org")
    elif args.close_quarter and (args.rehearsal_currencies is None or args.stage_org is None):
        parser.error("--close-quarter requires --stage-org and --currencies, or --finalize-org")
    if (bool(args.historical_vat) != bool(args.historical_vat_sha256)
            or (args.historical_vat and not args.close_quarter)):
        parser.error("--historical-vat requires its SHA-256 and --close-quarter")
    if (bool(args.historical_cash) != bool(args.historical_cash_sha256)
            or (args.historical_cash and not args.close_quarter)):
        parser.error("--historical-cash requires its SHA-256 and --close-quarter")
    if (bool(args.historical_trial) != bool(args.historical_trial_sha256)
            or (args.historical_trial and not args.close_quarter)):
        parser.error("--historical-trial requires its SHA-256 and --close-quarter")
    try:
        book = load_verified(args.book, args.book_sha256)
        certificate = load_verified(args.closing, args.closing_sha256)
        replay = load_verified(args.replay, args.replay_sha256)["source"] if args.replay else None
        opening = load_verified(args.opening, args.opening_sha256) if args.opening else None
        department_map = (
            load_verified(args.department_map, args.department_map_sha256, object_pairs_hook=_unique_fields)
            if args.department_map else None
        )
        if args.department_map and department_map is None:
            raise ValueError("An explicit department map must be a JSON object")
        inventory_sku_map = None
        if args.inventory_sku_map:
            inventory_sku_map = load_verified(
                args.inventory_sku_map, args.inventory_sku_map_sha256, object_pairs_hook=_unique_fields,
            )
            if not isinstance(inventory_sku_map, dict):
                raise ValueError("An explicit inventory SKU map must be a JSON object")
        if opening and opening["organizationUNP"] != book["scope"]["authorizedUNP"]:
            raise ValueError("Opening balances and ledger represent different organizations")
        if organization is None:
            result = review(book["source"], certificate, replay, opening=opening)
        elif registering_chart:
            if sys.platform == "win32":
                asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
            chart = load_verified(args.historical_chart, args.historical_chart_sha256)
            result = asyncio.run(register_cutover_chart(
                organization, {"book": book, "closing": certificate, "opening": opening}, chart,
            ))
            result["accounts"] = len(result.pop("account_ids"))
        elif args.preview_org is not None or args.apply_org is not None:
            if sys.platform == "win32":
                asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
            currencies = load_verified(args.rehearsal_currencies, args.rehearsal_currencies_sha256)
            package = {"book": book, "closing": certificate, "opening": opening}
            if args.preview_org is not None:
                result = asyncio.run(preview_target(
                    organization, package, currencies, department_map=department_map,
                    inventory_sku_map=inventory_sku_map,
                    include_opening_command=args.opening_command_out is not None,
                ))
                command = result.pop("opening_command", None)
                if command is not None:
                    data = json.dumps(command, ensure_ascii=False, indent=2) + "\n"
                    file = os.open(args.opening_command_out, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    try:
                        with os.fdopen(file, "w", encoding="utf-8") as output:
                            output.write(data)
                    except OSError:
                        args.opening_command_out.unlink(missing_ok=True)
                        raise
            else:
                result = asyncio.run(apply_cutover(organization, package, currencies, args.plan_sha256,
                                                   department_map=department_map, inventory_sku_map=inventory_sku_map))
        else:
            from modules.accounting.onec_ledger_close import HistoricalReportPending

            if sys.platform == "win32":
                asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
            currencies = (load_verified(args.rehearsal_currencies, args.rehearsal_currencies_sha256)
                          if args.rehearsal_currencies else None)
            historical_vat = (load_verified(args.historical_vat, args.historical_vat_sha256)
                              if args.historical_vat else None)
            historical_cash = (load_verified(args.historical_cash, args.historical_cash_sha256)
                               if args.historical_cash else None)
            historical_trial = (load_verified(args.historical_trial, args.historical_trial_sha256)
                                if args.historical_trial else None)
            try:
                package = {"book": book, "closing": certificate, "opening": opening}
                if args.finalize_org is not None:
                    result = asyncio.run(close_cutover(
                        args.finalize_org, package, args.close_quarter, args.source_receipt_id, args.plan_sha256,
                        vat=historical_vat, cash=historical_cash, trial=historical_trial,
                    ))
                else:
                    result = asyncio.run(stage_in_rehearsal(
                        args.stage_org, package, currencies,
                        close_quarter=args.close_quarter, historical_vat=historical_vat,
                        historical_cash=historical_cash, historical_trial=historical_trial,
                        department_map=department_map,
                    ))
            except HistoricalReportPending as error:
                parser.exit(1, f"{error}\n")
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.exit(1, f"Ledger preflight rejected: {type(error).__name__}\n")
    print(json.dumps(result, indent=2))
    if args.preview_org is not None and result["status"] == "blocked":
        raise SystemExit(2)


if __name__ == "__main__":
    main()
