import asyncio
import hashlib
import json
import sys
from contextlib import contextmanager
from copy import deepcopy
from datetime import date, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError

from modules.accounting import (
    onec_historical_chart,
    onec_ledger_close,
    onec_ledger_intake,
    onec_ledger_replay,
    onec_vat_rehearsal,
    opening_import,
    reports,
    service,
)
from modules.accounting.closing_commands import checksum
from modules.accounting.models import (
    AccessGrant,
    Account,
    Audit,
    Entry,
    FinancialQuarterCloseReceipt,
    Line,
    OpeningImportReceipt,
    Organization,
    Period,
    Policy,
)
from modules.accounting.onec_ledger_source import EMPTY_REF, review
from modules.accounting.schemas import AccountInput, CloseInput, ImportInput, LineInput
from scripts import verify_onec_ledger_import
from scripts.verify_onec_ledger_import import apply_cutover, preview_target, register_cutover_chart
from tests.accounting.test_postgres import pg_factory  # noqa: F401
from tests.integration.test_invoice_issuance_postgres import issuance_pg  # noqa: F401

SOURCE_DEPARTMENT = "00000000-0000-0000-0000-000000000033"


def test_preview_cli_checks_map_and_keeps_opening_command_private(
    ledger_package, tmp_path, monkeypatch, capsys,
):
    args = ["verify_onec_ledger_import.py", "--preview-org", "42"]

    def stage(name, data):
        path = tmp_path / (name + ".json")
        path.write_bytes(data)
        args.extend(("--" + name, str(path), "--" + name + "-sha256", hashlib.sha256(data).hexdigest()))

    for name in ("book", "closing", "opening", "currencies"):
        stage(name, json.dumps(ledger_package.get(name, {})).encode())
    output = tmp_path / "prepared-opening.json"
    args.extend(("--opening-command-out", str(output)))
    department_map = {
        "source_digest": checksum(ledger_package),
        "organization_unp": ledger_package["opening"]["organizationUNP"],
        "departments": {SOURCE_DEPARTMENT: "Учебное подразделение"},
    }
    command = {"positions": ["Проверочные данные"]}
    calls = []

    async def preview(organization, package, currencies, *, department_map, inventory_sku_map, include_opening_command):
        assert organization == 42 and package == ledger_package and currencies == {} and include_opening_command
        assert inventory_sku_map is None
        calls.append(department_map)
        return {"status": "compatible", "opening_command": command}

    monkeypatch.setattr(verify_onec_ledger_import, "preview_target", preview)
    monkeypatch.setattr(sys, "argv", args)

    stage("department-map", b'{"departments":{"ref":"one","ref":"two"}}')
    with pytest.raises(SystemExit) as duplicate:
        verify_onec_ledger_import.main()
    assert duplicate.value.code == 1 and calls == [] and not output.exists()

    del args[-4:]
    stage("department-map", json.dumps(department_map).encode())
    verify_onec_ledger_import.main()
    assert calls == [department_map]
    assert json.loads(capsys.readouterr().out) == {"status": "compatible"}
    assert json.loads(output.read_text(encoding="utf-8")) == command

    with pytest.raises(SystemExit) as overwrite:
        verify_onec_ledger_import.main()
    assert overwrite.value.code == 1
    assert json.loads(output.read_text(encoding="utf-8")) == command
    output.unlink()

    fdopen = verify_onec_ledger_import.os.fdopen

    @contextmanager
    def failed_output(*args, **kwargs):
        with fdopen(*args, **kwargs) as file:
            yield file
            file.truncate(1)
            raise OSError("Synthetic write failure")

    with monkeypatch.context() as fault:
        fault.setattr(verify_onec_ledger_import.os, "fdopen", failed_output)
        with pytest.raises(SystemExit) as incomplete:
            verify_onec_ledger_import.main()
    assert incomplete.value.code == 1 and not output.exists()
    verify_onec_ledger_import.main()
    assert json.loads(output.read_text(encoding="utf-8")) == command


@pytest.fixture
def workbook():
    dr = {"account": "41.ДР ", "accountRef": "source-inventory", "dimensions": [[None, "", None]]}
    cr = {"account": "90.04.1", "accountRef": "source-cost", "dimensions": [["product", "SKU", "A"]]}
    for side in (dr, cr):
        side.update(foreignAmount=None, quantity=None, currencyRef=None, departmentRef=None, activityRef=None)
    dr["departmentRef"] = SOURCE_DEPARTMENT
    closing = {
        "recorderType": "Document_Costing", "recorder": "f281c809-7913-4a05-87cf-2b9781d9e556",
        "line": 2, "period": "2026-07-31T23:59:59", "bynCents": -714,
        "sides": {"Dr": dr, "Cr": cr},
    }
    recorded = {key: deepcopy(closing[key]) for key in ("line", "period", "bynCents", "sides")}
    recorded["sides"]["Dr"].update(dimensions=[[EMPTY_REF, "", None]], account="41.ДР")
    extra = {**closing, "line": 1, "bynCents": 1000, "recorderType": "Document_Sale"}
    book = {
        "ledger": [extra, closing],
        "accountMetaByRef": {
            "source-inventory": {"Code": "41.ДР ", "Ref_Key": "source-inventory", "OffBalance": False,
                                 "Валютный": False, "Количественный": False},
            "source-cost": {"Code": "90.04.1", "Ref_Key": "source-cost", "OffBalance": False},
        },
        "monthDrCr": [["2026-07", side, "onBalance", 286] for side in ("Dr", "Cr")],
    }
    certificate = {
        "sourceOperations": [{"recorderType": closing["recorderType"], "recorder": closing["recorder"],
                              "class": "costing", "month": "2026-07", "lines": [recorded]}],
        "months": {"2026-07": {"operations": {
            "costing": {"documents": 1, "lines": 1, "negativeLines": 1, "signedPostingCents": -714},
        }}},
    }
    return book, certificate


def test_preflight_retains_signed_cents_and_certifies_only_exact_closing(workbook):
    book, certificate = workbook
    result = review(book, certificate, deepcopy(book))
    month = result["months"]["2026-07"]
    assert result["certified_closing_documents"] == 1
    assert result["source_lines"] == 2 and result["replay_matches_source"]
    assert month["signed_turnover_cents"] == {"Dr.onBalance": 286, "Cr.onBalance": 286}
    assert month["original_closing"]["costing"] == {"entries": 1, "signed_cents": -714}
    assert book["ledger"][1]["sides"]["Dr"]["account"] == "41.ДР "


def test_preflight_rejects_duplicate_or_flipped_storno(workbook):
    book, certificate = workbook
    replay = deepcopy(book)
    replay["ledger"].append(replay["ledger"][1])
    with pytest.raises(ValueError, match="Duplicate"):
        review(book, certificate, replay)
    replay["ledger"].pop()
    line = replay["ledger"][1]
    line["sides"]["Dr"], line["sides"]["Cr"] = line["sides"]["Cr"], line["sides"]["Dr"]
    line["bynCents"] *= -1
    for total in replay["monthDrCr"]:
        total[3] = 1714
    with pytest.raises(ValueError, match="Replayed ERP rows differ"):
        review(book, certificate, replay)


def test_preflight_rejects_changed_analytics_even_with_matching_totals(workbook):
    book, certificate = workbook
    certificate["sourceOperations"][0]["lines"][0]["sides"]["Cr"]["dimensions"][0][2] = "B"
    with pytest.raises(ValueError, match="analytics changed"):
        review(book, certificate)


def test_preflight_checks_opening_plus_turnover_against_saved_closing(workbook):
    book, certificate = workbook
    controls = certificate["months"]["2026-07"]
    controls["closingWithAllSourceMovementsCents"] = {"41.ДР ": 386}
    controls["closingWithoutCurrentMonthResultTransferCents"] = {"41.ДР ": 386}
    opening = {"cutover": "2026-07-01", "positions": [{
        "scope": "balance", "accountCode": "41.ДР ", "amountBynCents": 100,
    }]}
    month = review(book, certificate, opening=opening)["months"]["2026-07"]
    assert month["verified_ending_balances_cents"] == {"41.ДР ": 386}
    opening["positions"][0]["amountBynCents"] = 101
    with pytest.raises(ValueError, match="differ from the 1C closing balances"):
        review(book, certificate, opening=opening)


@pytest.fixture
def ledger_package(workbook):
    book, closing = workbook
    unp = "123456789"
    controls = closing["months"]["2026-07"]
    controls["closingWithAllSourceMovementsCents"] = {"41.ДР ": 286}
    controls["closingWithoutCurrentMonthResultTransferCents"] = {"41.ДР ": 286}
    positions = [
        {"scope": "balance", "accountCode": code, "accountRef": reference, "amountBynCents": cents,
         "foreignAmountCents": 0, "quantityMilliunits": 0, "currencyRef": None, "dimensions": [],
         "departmentRef": None, "activityRef": None}
        for code, reference, cents in (("90.04.1", "source-cost", 100), ("84", "source-equity", -100))
    ]
    return {
        "book": {"source": book, "scope": {"authorizedUNP": unp, "through": "2026-07-31"}},
        "closing": closing,
        "opening": {"organizationUNP": unp, "cutover": "2026-07-01", "positions": positions},
    }


async def seed_destination_chart(session, org_id, start, *, expense_category="expense", expense_valid_from=None):
    policy = Policy(
        organization_id=org_id, effective_from=start, reference="Rehearsal",
        inventory_method="specific", allocation_basis="direct_cost", depreciation_method="straight_line",
        normative_reference="Training", normative_verified=True, approved_by="tester",
    )
    session.add(policy)
    for code, category, valid_from in (
        ("90.04.1", expense_category, expense_valid_from or start),
        ("84", "equity", start),
    ):
        session.add(Account(
            organization_id=org_id, code=code, valid_from=valid_from, title=code, category=category,
            cash=False, currency_tracking=False, quantity_tracking=False,
            required_dimensions=[], normative_ref="Training",
        ))
    await session.flush()
    return policy.id


def historical_chart(package):
    return {"source_digest": checksum(package), "accounts": [{
        "source_ref": "source-inventory", "code": "41.ДР ", "title": "Synthetic historical inventory",
        "category": "asset", "valid_from": package["opening"]["cutover"], "cash": False,
        "currency_tracking": False, "quantity_tracking": False, "required_dimensions": [],
        "normative_ref": "Reviewed source chart for the test",
    }]}


async def test_cutover_rejects_missing_analytics_on_historical_movement(pg_factory, ledger_package):  # noqa: F811
    package = ledger_package
    digest = checksum(package)
    start = date.fromisoformat(package["opening"]["cutover"])
    chart = historical_chart(package)
    version, = chart["accounts"]
    version["required_dimensions"] = ["department"]
    async with pg_factory.begin() as session:
        org = Organization(name="Operator cutover", unp=package["opening"]["organizationUNP"])
        session.add(org)
        await session.flush()
        org_id = org.id
        policy_id = await seed_destination_chart(session, org_id, start)
        await onec_historical_chart.register(session, org_id, package, digest, chart)
        command = onec_ledger_replay._opening_command(package["opening"], policy_id, {})
        await opening_import.confirm(session, org_id, command, "tester")

    async with pg_factory.begin() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        session.info["accounting_read_only_snapshot"] = True
        with pytest.raises(service.MissingPostingAnalytics) as error:
            await onec_ledger_replay.preview_destination(session, org_id, package, digest, {})
    assert (error.value.code, error.value.missing) == (version["code"], ["department"])
    assert "onec_department" in error.value.available_dimensions

    with pytest.raises(service.MissingPostingAnalytics):
        async with pg_factory.begin() as session:
            await onec_ledger_replay.book_cutover(session, org_id, package, digest, {}, "0" * 64)
    async with pg_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Entry)) == 1
        assert await session.scalar(select(func.count()).select_from(Line)) == 2


async def test_cutover_preview_reports_missing_and_incompatible_historical_accounts_before_apply(
    pg_factory, ledger_package, monkeypatch,  # noqa: F811
):
    package = ledger_package
    digest = checksum(package)
    start = date.fromisoformat(package["opening"]["cutover"])
    chart = historical_chart(package)
    missing_code = chart["accounts"][0]["code"]
    async with pg_factory.begin() as session:
        org = Organization(name="Historical chart blockers", unp=package["opening"]["organizationUNP"])
        session.add(org)
        await session.flush()
        org_id = org.id
        await seed_destination_chart(
            session, org_id, start,
            expense_category="off_balance", expense_valid_from=start - timedelta(days=1),
        )

    db_url = pg_factory.kw["bind"].url.render_as_string(hide_password=False)
    monkeypatch.setenv("ONEC_PREFLIGHT_DB_URL", db_url)
    monkeypatch.setenv("ONEC_CUTOVER_DB_URL", db_url)

    preview = await preview_target(org_id, package, {})
    assert preview["status"] == "blocked"
    assert preview["blockers"] == ["historical_chart_accounts"]
    assert preview["account_blockers"] == [
        {"account_code": missing_code, "reason": "missing"},
        {"account_code": "90.04.1", "reason": "off_balance_mismatch"},
    ]
    with pytest.raises(service.AccountingError):
        await apply_cutover(org_id, package, {}, "0" * 64)
    async with pg_factory() as session:
        source = await onec_ledger_intake.admit(session, org_id, package, digest)
        with pytest.raises(service.AccountingError, match="отсутствует исходный счёт"):
            await onec_ledger_replay.book_source(session, org_id, source["receipt_id"], digest, {})
        assert await session.scalar(select(func.count()).select_from(Entry)) == 0
        assert await session.scalar(select(func.count()).select_from(Line)) == 0
        await session.rollback()

    async with pg_factory.begin() as session:
        session.add(Account(
            organization_id=org_id, code="90.04.1", valid_from=start,
            title="90.04.1", category="expense", cash=False,
            currency_tracking=False, quantity_tracking=False,
            required_dimensions=[], normative_ref="Training",
        ))
        await onec_historical_chart.register(session, org_id, package, digest, chart)

    initial = await preview_target(org_id, package, {}, include_opening_command=True)
    assert initial["status"] == "compatible"
    async with pg_factory.begin() as session:
        await opening_import.confirm(
            session, org_id, ImportInput.model_validate(initial["opening_command"]), "tester",
        )
    ready = await preview_target(org_id, package, {})
    assert ready["status"] == "compatible" and ready["opening_already_confirmed"]
    booked = await apply_cutover(org_id, package, {}, ready["plan_sha256"])
    assert (booked["entries"], booked["lines"]) == (2, 4)


async def test_verified_book_is_staged_once_and_keeps_source_rows(pg_factory, ledger_package):  # noqa: F811
    package = ledger_package
    digest = checksum(package)
    async with pg_factory.begin() as session:
        org = Organization(name="Rehearsal", unp=package["opening"]["organizationUNP"])
        other = Organization(name="Other company", unp="987654321")
        session.add_all([org, other])
        await session.flush()
        org_id, other_id = org.id, other.id

    async def stage(payload, fingerprint=digest, organization=org_id):
        async with pg_factory.begin() as session:
            return await onec_ledger_intake.admit(session, organization, payload, fingerprint)

    with pytest.raises(service.AccountingError, match="выбранному юрлицу"):
        await stage(package, organization=other_id)
    with pytest.raises(service.AccountingError, match="контрольная сумма"):
        await stage(package, "0" * 64)
    first, repeated = await asyncio.gather(stage(package), stage(deepcopy(package)))
    assert first == repeated and first["posted"] is False
    changed = deepcopy(package)
    changed["book"]["scope"]["source_revision"] = "changed"
    with pytest.raises(service.AccountingError, match="уже принят другой пакет"):
        await stage(changed, checksum(changed))

    async with pg_factory() as session:
        assert await onec_ledger_intake.read_source(session, org_id, first["receipt_id"], digest) == (first, package)
        with pytest.raises(service.AccountingError, match="Квитанция"):
            await onec_ledger_intake.read_source(session, other_id, first["receipt_id"], digest)
        assert await session.scalar(select(func.count(Audit.id)).where(Audit.action == onec_ledger_intake.ACTION)) == 1
        assert await session.scalar(select(func.count(Entry.id))) == 0
        with pytest.raises(DBAPIError, match="immutable"):
            await session.execute(update(Audit).where(Audit.id == first["receipt_id"]).values(actor="changed"))

    start = date.fromisoformat(first["cutover"])
    async with pg_factory.begin() as session:
        await seed_destination_chart(session, org_id, start)
        await onec_historical_chart.register(session, org_id, package, digest, historical_chart(package))
    async with pg_factory.begin() as session:
        session.info["accounting_read_only_snapshot"] = True
        with pytest.raises(service.AccountingError, match="requires repeatable read"):
            await onec_ledger_replay.preview_destination(session, org_id, package, digest, {})
    async with pg_factory.begin() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        session.info["accounting_read_only_snapshot"] = True
        preview = await onec_ledger_replay.preview_destination(session, org_id, package, digest, {})
        assert preview["status"] == "compatible" and preview["read_only"]
        assert (preview["source_entries"], preview["source_lines"], preview["opening_rows"]) == (2, 4, 2)
        assert await session.scalar(select(func.count(Entry.id))) == 0
    async with pg_factory.begin() as session:
        posted = await onec_ledger_replay.book_source(session, org_id, first["receipt_id"], digest, {})
        assert (posted["entries"], posted["lines"], posted["opening_lines"]) == (2, 4, 2)
    async with pg_factory.begin() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        through = date.fromisoformat(first["through"])
        posted_rows = (await session.execute(
            select(Entry, Line)
            .join(Line, Line.entry_id == Entry.id)
            .where(
                Entry.organization_id == org_id,
                Entry.operation == onec_ledger_replay.OPERATION,
                Entry.posting_date <= through,
            )
            .order_by(Entry.id, Line.id)
        )).all()
        assert len(posted_rows) == posted["lines"]
        counts_before = (
            await session.scalar(select(func.count(Entry.id)).where(Entry.organization_id == org_id)),
            await session.scalar(select(func.count(Line.id)).join(Entry).where(Entry.organization_id == org_id)),
        )
        with pytest.raises(service.AccountingError, match="Состав исторической проводки ERP отличается"):
            await onec_ledger_replay.verified_lines(session, org_id, posted_rows[:-1], through)
        assert counts_before == (
            await session.scalar(select(func.count(Entry.id)).where(Entry.organization_id == org_id)),
            await session.scalar(select(func.count(Line.id)).join(Entry).where(Entry.organization_id == org_id)),
        )
    async with pg_factory.begin() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        session.info["accounting_read_only_snapshot"] = True
        blocked = await onec_ledger_replay.preview_destination(session, org_id, package, digest, {})
        assert blocked["status"] == "blocked" and blocked["blockers"] == ["existing_postings"]
        assert blocked["posted_since_cutover"] == blocked["historical_posted_since_cutover"] == 2
    async with pg_factory.begin() as session:
        assert await onec_ledger_replay.book_source(session, org_id, first["receipt_id"], digest, {}) == posted
        end = date.fromisoformat(first["through"])
        rendered = await reports.report(session, org_id, start, end)
        opening = await opening_import.read_receipt(session, org_id, posted["opening_receipt_id"])
        assert opening["control_totals"]["line_count"] == len(rendered["opening_movements"]) == 2
        stock = next(row for row in rendered["trial_balance"] if row["account"] == "41.ДР ")
        assert (stock["debit"], stock["credit"], stock["closing"]) == ("2.86", "0.00", "2.86")
        with pytest.raises(service.ClosingSourceBlocked) as hold:
            await service.validate_close_sources(session, org_id, "2026-07")
        assert "выполненные операции закрытия" in hold.value.message


async def test_cutover_refuses_normally_closed_cutover_month_without_partial_writes(
    pg_factory, ledger_package, monkeypatch,  # noqa: F811
):
    """A normal July close remains intact if an operator later tries a 1C cutover."""
    from core.domain.models import User

    package = ledger_package
    digest = checksum(package)
    start = date.fromisoformat(package["opening"]["cutover"])
    actor = "closed-period-cutover-reviewer"

    async with pg_factory.begin() as session:
        org = Organization(name="Closed-month cutover rehearsal", unp=package["opening"]["organizationUNP"])
        session.add_all((org, User(username=actor, full_name="Cutover reviewer", role="director")))
        await session.flush()
        org_id = org.id
        await seed_destination_chart(session, org_id, start)
        await onec_historical_chart.register(session, org_id, package, digest, historical_chart(package))

    monkeypatch.setenv(
        "ONEC_PREFLIGHT_DB_URL", pg_factory.kw["bind"].url.render_as_string(hide_password=False),
    )
    monkeypatch.setenv(
        "ONEC_CUTOVER_DB_URL", pg_factory.kw["bind"].url.render_as_string(hide_password=False),
    )
    initial_preview = await preview_target(org_id, package, {}, include_opening_command=True)
    assert initial_preview["status"] == "compatible"
    assert initial_preview["opening_already_confirmed"] is False
    async with pg_factory.begin() as session:
        opening_receipt = await opening_import.confirm(
            session, org_id, ImportInput.model_validate(initial_preview["opening_command"]), actor,
        )
    open_preview = await preview_target(org_id, package, {})
    assert open_preview["status"] == "compatible"
    assert open_preview["opening_already_confirmed"] is True
    plan = open_preview["plan_sha256"]

    # This is the ordinary month-close service while only the opening balance is posted.
    # The approved historical 1C operations have not entered the destination.
    async with pg_factory.begin() as session:
        period = await service.period_for(session, org_id, "2026-07")
        closed = await service.close_period(
            session,
            org_id,
            "2026-07",
            CloseInput(
                expected_generation=period.generation,
                evidence={
                    step: "Reviewed the July source records before 1C cutover"
                    for step in service.CLOSE_STEPS
                },
            ),
            actor,
        )
        assert closed.closed is True and closed.closed_generation == closed.generation
        closed_generation = closed.closed_generation

    preview = await preview_target(org_id, package, {})
    assert preview["status"] == "blocked"
    assert preview["blockers"] == ["closed_periods"]
    assert preview["closed_months"] == ["2026-07"]

    with pytest.raises(service.AccountingError, match="Состояние книги изменилось"):
        await apply_cutover(org_id, package, {}, plan)

    expected_actions = (
        onec_ledger_intake.ACTION,
        "opening_import_confirmed",
        "period_closed",
        onec_ledger_intake.CUTOVER_BOOKED_ACTION,
        onec_ledger_replay.ACTION,
        onec_ledger_close.ACTION,
        onec_vat_rehearsal.ACTION,
    )
    async with pg_factory() as session:
        assert await opening_import.read_receipt(session, org_id, opening_receipt["receipt_id"]) == opening_receipt
        entries = (await session.scalars(select(Entry).where(
            Entry.organization_id == org_id,
        ).order_by(Entry.id))).all()
        lines = (await session.scalars(select(Line).join(Entry).where(
            Entry.organization_id == org_id,
        ).order_by(Line.id))).all()
        assert [row.id for row in entries] == opening_receipt["entry_ids"]
        assert len(lines) == opening_receipt["control_totals"]["line_count"]

        periods = (await session.scalars(select(Period).where(
            Period.organization_id == org_id,
        ).order_by(Period.month))).all()
        assert [(row.month, row.closed, row.closed_generation) for row in periods] == [
            ("2026-07", True, closed_generation),
        ]

        audits = (await session.scalars(select(Audit).where(
            Audit.organization_id == org_id, Audit.action.in_(expected_actions),
        ).order_by(Audit.id))).all()
        counts = {action: sum(row.action == action for row in audits) for action in expected_actions}
        assert counts == {
            onec_ledger_intake.ACTION: 0,
            "opening_import_confirmed": 1,
            "period_closed": 1,
            onec_ledger_intake.CUTOVER_BOOKED_ACTION: 0,
            onec_ledger_replay.ACTION: 0,
            onec_ledger_close.ACTION: 0,
            onec_vat_rehearsal.ACTION: 0,
        }
        assert await session.scalar(select(func.count(FinancialQuarterCloseReceipt.id)).where(
            FinancialQuarterCloseReceipt.organization_id == org_id,
            FinancialQuarterCloseReceipt.quarter == "2026-Q3",
        )) == 0


@pytest.mark.parametrize("department", [None, "Учебное подразделение"], ids=["legacy", "department-map"])
async def test_operator_cutover_rolls_back_after_writes_and_allows_one_concurrent_retry(
    pg_factory, issuance_pg, ledger_package, monkeypatch, department,  # noqa: F811
):
    from core.domain.models import Sku
    from modules.sales.reservation_source import SalesReservationSource
    from modules.wms.invoice_reservations import (
        Allocation,
        ReserveInput,
        invoice_availability,
        reserve,
    )
    from modules.wms.models import ReceiptLine, ReservationVersion, StockMovement
    from modules.wms.origin_tracking import available_origin_quantities
    from tests.reservation_source import invoice
    from tests.test_catalog_origin_choices import _accepted_qc_origin

    api, factory = issuance_pg
    package = ledger_package
    digest = checksum(package)
    start = date.fromisoformat(package["opening"]["cutover"])
    async with pg_factory.begin() as session:
        org = Organization(name="Operator cutover", unp=package["opening"]["organizationUNP"])
        session.add(org)
        await session.flush()
        org_id = org.id
        policy_id = await seed_destination_chart(session, org_id, start)

    chart = historical_chart(package)
    version, = chart["accounts"]
    department_map = None
    changed_map = None
    if department is not None:
        version["required_dimensions"] = ["department"]
        department_map = {"source_digest": digest, "organization_unp": package["opening"]["organizationUNP"],
                          "departments": {SOURCE_DEPARTMENT: department}}
        # This source reference appears only in movements, so the opening command alone cannot bind it.
        changed_map = {**department_map, "departments": {SOURCE_DEPARTMENT: "Другое подразделение"}}
        api.headers["X-User"] = "seller"
        sku_code = "CUTOVER-WMS-" + package["opening"]["organizationUNP"]
        async with factory.begin() as session:
            sku = Sku(code=sku_code, title="Учебный остаток", unit="шт")
            session.add_all((sku, AccessGrant(organization_id=org_id, subject="seller", role="chief")))
            await session.flush()
            sku_id = sku.id
        warehouses = (("CUTOVER-A", "8.00"), ("CUTOVER-A", "7.00"), ("CUTOVER-B", "9.00"))
        async with factory() as session:
            warehouse_a_first, warehouse_a_second, warehouse_b = [
                await _accepted_qc_origin(api, session, org_id, sku_id, quantity, warehouse_name=name)
                for name, quantity in warehouses
            ]
        reservation = ReserveInput(
            evidence="Синтетическая проверка сохранности оперативного склада",
            journal_complete=True,
            allocations=[
                Allocation(
                    line_no=1, warehouse="CUTOVER-A", qty="4.00",
                    origin_slices=[{
                        "source_movement_id": warehouse_a_first["source_movement_id"],
                        "receipt_line_id": warehouse_a_first["receipt_line_id"], "qty": "4.00",
                    }],
                ),
                Allocation(
                    line_no=1, warehouse="CUTOVER-B", qty="2.00",
                    origin_slices=[{
                        "source_movement_id": warehouse_b["source_movement_id"],
                        "receipt_line_id": warehouse_b["receipt_line_id"], "qty": "2.00",
                    }],
                ),
            ],
        )
        async with factory.begin() as session:
            await service.lock_organization(session, org_id)
            doc = await invoice(session, 771001, [{"sku_code": sku_code, "qty": "6.00"}], org_id)
            reservation_source = await SalesReservationSource().invoice_reservation(session, doc.id)
            await reserve(session, org_id, reservation_source, reservation, "cutover-check")

        async def wms_snapshot():
            async with factory.begin() as session:
                await service.lock_organization(session, org_id)
                availability = await invoice_availability(session, org_id, [sku_code])
                physical = {
                    row["warehouse"]: (row["physical"], row["reserved"], row["free"])
                    for row in availability["rows"]
                }
                origins = {}
                for item in (warehouse_a_first, warehouse_a_second, warehouse_b):
                    name = item["warehouse"]["name"]
                    free = await available_origin_quantities(
                        session, organization_id=org_id, warehouse_id=item["warehouse"]["id"],
                        warehouse=name, sku_code=sku_code,
                    )
                    line = await session.get(ReceiptLine, item["receipt_line_id"])
                    assert line is not None
                    origins[item["source_movement_id"]] = (
                        line.batch_ref, format(free[item["source_movement_id"]], ".2f"),
                    )
                movement_count = await session.scalar(select(func.count()).select_from(StockMovement).where(
                    StockMovement.organization_id == org_id, StockMovement.sku_code == sku_code,
                ))
                reservation_count = await session.scalar(select(func.count()).select_from(ReservationVersion).where(
                    ReservationVersion.organization_id == org_id,
                    ReservationVersion.sku_code == sku_code,
                ))
                return physical, origins, movement_count, reservation_count

        wms_before = await wms_snapshot()
        assert wms_before == (
            {"CUTOVER-A": ("15.00", "4.00", "11.00"), "CUTOVER-B": ("9.00", "2.00", "7.00")},
            {
                warehouse_a_first["source_movement_id"]: (warehouse_a_first["batch_ref"], "4.00"),
                warehouse_a_second["source_movement_id"]: (warehouse_a_second["batch_ref"], "7.00"),
                warehouse_b["source_movement_id"]: (warehouse_b["batch_ref"], "7.00"),
            },
            3,
            2,
        )
    with pytest.raises(ValidationError, match="code"):
        AccountInput.model_validate({key: value for key, value in version.items() if key != "source_ref"})
    with pytest.raises(ValidationError, match="account"):
        LineInput(account=version["code"], side="debit", amount="1.00")
    db_url = pg_factory.kw["bind"].url.render_as_string(hide_password=False)
    monkeypatch.setenv("ONEC_CUTOVER_DB_URL", db_url)
    monkeypatch.setenv("ONEC_PREFLIGHT_DB_URL", db_url)
    with pytest.raises(service.AccountingError, match="другого пакета"):
        await register_cutover_chart(org_id, package, {**chart, "source_digest": "0" * 64})
    trimmed = {**chart, "accounts": [{**version, "code": version["code"].rstrip()}]}
    with pytest.raises(service.AccountingError, match="отличается от проверенного источника"):
        await register_cutover_chart(org_id, package, trimmed)
    ordinary = {**chart, "accounts": [{**version, "code": "90.04.1", "source_ref": "source-cost"}]}
    with pytest.raises(service.AccountingError, match="Цифровые счета"):
        await register_cutover_chart(org_id, package, ordinary)
    ordinary["accounts"][0]["code"] += " "
    with pytest.raises(service.AccountingError, match="Цифровые счета"):
        await register_cutover_chart(org_id, package, ordinary)
    wrong_tracking = {**chart, "accounts": [{**version, "quantity_tracking": True}]}
    with pytest.raises(service.AccountingError, match="количественный учёт"):
        await register_cutover_chart(org_id, package, wrong_tracking)
    registered, chart_retry = await asyncio.gather(
        register_cutover_chart(org_id, package, chart), register_cutover_chart(org_id, package, chart),
    )
    assert registered == chart_retry
    version_id = registered["account_ids"][version["source_ref"]]
    changed = {**chart, "accounts": [{**version, "title": "Changed account title"}]}
    with pytest.raises(service.AccountingError, match="Действующая версия"):
        await register_cutover_chart(org_id, package, changed)

    async def preview(mapping=department_map, *, include_opening=False):
        return await preview_target(org_id, package, {}, department_map=mapping,
                                    include_opening_command=include_opening)

    async def apply(plan, payload=package, *, mapping=department_map):
        async with pg_factory.begin() as session:
            return await onec_ledger_replay.book_cutover(session, org_id, payload, checksum(payload), {}, plan,
                                                        department_map=mapping)

    if department_map is not None:
        with pytest.raises(service.AccountingError, match="другому пакету или юрлицу"):
            await preview({**department_map, "organization_unp": "987654321"})
        with pytest.raises(service.AccountingError, match="другому пакету или юрлицу"):
            await preview({**department_map, "source_digest": "0" * 64})
        with pytest.raises(service.AccountingError, match="ссылку вне пакета"):
            await preview({**department_map, "departments": {EMPTY_REF: department}})
    initial = await preview(include_opening=True)
    assert initial["status"] == "compatible" and not initial["opening_already_confirmed"]
    with pytest.raises(service.AccountingError, match="примите начальные остатки"):
        await apply(initial["plan_sha256"])

    async with pg_factory.begin() as session:
        command = ImportInput.model_validate(initial["opening_command"])
        assert command == onec_ledger_replay._opening_command(package["opening"], policy_id, {})
        opening = await opening_import.confirm(session, org_id, command, "tester")
    prepared = await preview()
    assert prepared["opening_already_confirmed"]
    plan = prepared["plan_sha256"]
    assert plan != initial["plan_sha256"]
    if changed_map is not None:
        assert (await preview(changed_map))["plan_sha256"] != plan
        with pytest.raises(service.AccountingError, match="Состояние книги изменилось"):
            await apply(plan, mapping=changed_map)
    with pytest.raises(service.AccountingError, match="Состояние книги изменилось"):
        await apply(initial["plan_sha256"])

    post_prepared = onec_ledger_replay._post_prepared

    async def fail_after_book_entries(*args):
        result = await post_prepared(*args)
        assert (result["entries"], result["lines"]) == (2, 4)
        raise RuntimeError("Synthetic interruption after ledger flush")

    with monkeypatch.context() as fault:
        fault.setattr(onec_ledger_replay, "_post_prepared", fail_after_book_entries)
        with pytest.raises(RuntimeError, match="interruption after ledger flush"):
            await apply(plan)

    actions = (onec_ledger_intake.ACTION, onec_ledger_replay.ACTION, onec_ledger_intake.CUTOVER_BOOKED_ACTION)
    async with pg_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Entry)) == 1
        assert await session.scalar(select(func.count()).select_from(Line)) == 2
        assert await session.scalar(select(func.count()).select_from(Audit).where(Audit.action.in_(actions))) == 0
    if department_map is not None:
        assert await wms_snapshot() == wms_before
    assert (await preview())["plan_sha256"] == plan

    first, retry = await asyncio.wait_for(asyncio.gather(apply(plan), apply(plan)), timeout=30)
    if department_map is not None:
        assert await wms_snapshot() == wms_before
    assert first == retry
    assert first["opening_receipt_id"] == opening["receipt_id"]
    assert (first["entries"], first["lines"], first["opening_lines"]) == (2, 4, 2)
    assert await register_cutover_chart(org_id, package, chart) == registered
    if changed_map is not None:
        with pytest.raises(service.AccountingError, match="изменилась карта подразделений"):
            await apply(plan, mapping=changed_map)

    revised = deepcopy(package)
    revised["book"]["scope"]["source_revision"] = "re-exported"
    assert checksum(revised) != digest
    revised_map = {**department_map, "source_digest": checksum(revised)} if department_map else None
    with pytest.raises(service.AccountingError, match="уже зарегистрирован другой перенос 1С"):
        await apply(plan, revised, mapping=revised_map)
    with pytest.raises(service.AccountingError, match="уже зарегистрирован другой перенос 1С"):
        await apply(initial["plan_sha256"])

    async with pg_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Entry)) == 3
        assert await session.scalar(select(func.count()).select_from(Line)) == 6
        assert await session.scalar(select(func.count()).select_from(OpeningImportReceipt)) == 1
        account = await session.get(Account, version_id)
        assert account is not None and account.code == version["code"]
        historical_lines = (await session.scalars(select(Line).where(Line.account_id == version_id))).all()
        assert len(historical_lines) == 2 and all(
            item.account_code == version["code"]
            and item.dimensions["onec_account"] == version["source_ref"]
            and item.dimensions["onec_department"] == SOURCE_DEPARTMENT
            and item.dimensions.get("department") == department
            for item in historical_lines
        )
        booked = await onec_ledger_replay.booked_source(session, org_id, first["receipt_id"], digest)
        assert booked.get("departments") == (department_map["departments"] if department_map else None)
        assert await session.scalar(select(func.count(Audit.id)).where(Audit.action == onec_historical_chart.ACTION)) == 1
        receipts = (await session.execute(select(Audit.action, func.count()).where(Audit.action.in_(actions))
                                          .group_by(Audit.action))).all()
        assert dict(receipts) == dict.fromkeys(actions, 1)
