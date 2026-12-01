from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from core.domain.models import User
from modules.accounting import onec_ledger_close, onec_ledger_intake, onec_ledger_replay, service
from modules.accounting.closing_commands import checksum
from modules.accounting.models import (
    AccessGrant,
    Account,
    Audit,
    Entry,
    Organization,
    Period,
    Policy,
)
from modules.accounting.onec_ledger_source import CLOSING_CLASSES
from tests.accounting.test_postgres import pg_factory  # noqa: F401
from tests.integration.test_invoice_issuance_postgres import issuance_pg  # noqa: F401


def _quarter_source(unp, *, historical_vat=False):
    deb = {"account": "41", "accountRef": "source-inventory", "dimensions": []}
    cr = {"account": "90.04.1", "accountRef": "source-cost", "dimensions": []}
    for row in (deb, cr):
        row.update(currencyRef=None, foreignAmount=None, quantity=None, departmentRef=None, activityRef=None)
    accounts = {side["accountRef"]: {
        "Ref_Key": side["accountRef"], "Code": side["account"], "OffBalance": False,
    } for side in (deb, cr)}
    ledger, operations, months, turnover = [], [], {}, []
    for i, month in enumerate(("2026-07", "2026-08", "2026-09"), 1):
        monthly = {}
        for kind in sorted(CLOSING_CLASSES):
            posting = {"recorderType": "Document_" + kind, "recorder": str(uuid4()), "line": 1,
                       "period": month + "-28T00:00:00", "bynCents": 100, "sides": {"Dr": deb, "Cr": cr}}
            ledger.append(posting)
            operations.append({"month": month, "class": kind, "recorder": posting["recorder"],
                               "recorderType": posting["recorderType"], "lines": [posting]})
            monthly[kind] = {"documents": 1, "lines": 1, "negativeLines": 0, "signedPostingCents": 100}
        months[month] = {"operations": monthly, "closingWithAllSourceMovementsCents": {"41": 100 + i * 500},
                         "closingWithoutCurrentMonthResultTransferCents": {"41": i * 500}}
        turnover.extend([month, side, "onBalance", 500] for side in ("Dr", "Cr"))
    positions = [
        {"scope": "balance", "accountCode": code, "accountRef": key, "amountBynCents": amount,
         "foreignAmountCents": 0, "quantityMilliunits": 0, "currencyRef": None, "dimensions": [],
         "departmentRef": None, "activityRef": None}
        for code, key, amount in (("41", "source-inventory", 100), ("84", "source-equity", -100))
    ]
    if historical_vat:
        vat_debit = {**deb, "account": "90.02", "accountRef": "source-output-vat"}
        vat_credit = {**cr, "account": "68.02.1", "accountRef": "source-vat-payable"}
        for side in (vat_debit, vat_credit):
            accounts[side["accountRef"]] = {"Ref_Key": side["accountRef"], "Code": side["account"], "OffBalance": False}
        ledger.append({"recorderType": "Document_sale", "recorder": str(uuid4()), "line": 1,
                       "period": "2026-07-28T00:00:00", "bynCents": 100,
                       "sides": {"Dr": vat_debit, "Cr": vat_credit}})
        for item in turnover:
            if item[0] == "2026-07":
                item[3] += 100
        positions.append({**positions[0], "accountCode": "18", "accountRef": "source-input-vat"})
        positions[1]["amountBynCents"] = -200
    return {
        "book": {"scope": {"authorizedUNP": unp, "through": "2026-09-30"},
                 "source": {"ledger": ledger, "accountMetaByRef": accounts, "monthDrCr": turnover}},
        "closing": {"months": months, "sourceOperations": operations},
        "opening": {"organizationUNP": unp, "cutover": "2026-07-01", "positions": positions},
    }


@pytest.mark.parametrize("historical_vat", (False, True), ids=("saved-report", "holds-unlinked-vat"))
async def test_historical_quarter_closes_without_reposting_and_reopens_saved_report(issuance_pg, historical_vat):  # noqa: F811
    api, factory = issuance_pg
    start = date(2026, 7, 1)
    unp = "123456789"
    api.headers["X-User"] = "historical-reviewer"
    async with factory.begin() as session:
        org = Organization(name="Rehearsal", unp=unp)
        session.add_all((org, User(username="historical-reviewer", full_name="Rehearsal reviewer", role="director")))
        await session.flush()
        org_id = org.id
        session.add(AccessGrant(organization_id=org_id, subject="historical-reviewer", role="chief"))
        session.add(Policy(
            organization_id=org_id, effective_from=start, reference="Rehearsal", inventory_method="specific",
            allocation_basis="direct_cost", depreciation_method="straight_line", normative_reference="Fixture",
            normative_verified=True, approved_by="historical-reviewer",
        ))
        for code, category in (("41", "asset"), ("90.04.1", "expense"), ("84", "equity"),
                               ("18", "asset"), ("90.02", "expense"), ("68.02.1", "liability")):
            session.add(Account(
                organization_id=org_id, code=code, valid_from=start, title=code, category=category, cash=False,
                currency_tracking=False, quantity_tracking=False, required_dimensions=[], normative_ref="Fixture",
            ))
    package = _quarter_source(unp, historical_vat=historical_vat)
    digest = checksum(package)
    async with factory.begin() as session:
        source = await onec_ledger_intake.admit(session, org_id, package, digest)
        key = source["receipt_id"]
        with pytest.raises(service.AccountingError, match="проведите"):
            await onec_ledger_close.finalize(session, org_id, "2026-Q3", key, digest)
        booked = await onec_ledger_replay.book_source(session, org_id, key, digest, {})

    if historical_vat:
        with pytest.raises(service.AccountingError, match=r"output_vat_register \(1\), непроведённых"):
            async with factory.begin() as session:
                await onec_ledger_close.finalize(session, org_id, "2026-Q3", key, digest)
        async with factory() as session:
            assert not await session.scalar(select(Audit.id).where(Audit.action == onec_ledger_close.ACTION))
            assert not await session.scalar(select(Period.id).where(Period.organization_id == org_id, Period.closed))
        return

    async with factory.begin() as session:
        closed = await onec_ledger_close.finalize(session, org_id, "2026-Q3", key, digest)
    first = await api.get(closed["report_path"])
    assert first.status_code == 200 and first.json()["report"]["status"] == "closed_periods"
    assert first.headers["Cache-Control"] == "private, no-store"
    assert first.json()["months"][-1]["closing_balances_cents"] == {"41": 1600}
    missing = await api.get(closed["report_path"].replace("2026-Q3", "2026-Q4"))
    assert missing.status_code == 404
    async with factory.begin() as session:
        assert await onec_ledger_close.finalize(session, org_id, "2026-Q3", key, digest) == closed
        assert await session.scalar(select(func.count(Entry.id)).where(Entry.organization_id == org_id)) == booked["entries"] + 1
        periods = (await session.scalars(select(Period).where(Period.organization_id == org_id))).all()
        assert len(periods) == 3 and all(period.closed and period.closed_generation == period.generation for period in periods)
        with pytest.raises(service.AccountingError, match="новая сверка"):
            await onec_ledger_close.require_reopening_supported(session, org_id, "2026-08")
    assert (await api.get(closed["report_path"])).json() == first.json()
