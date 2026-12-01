import asyncio
from copy import deepcopy

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import DBAPIError

from modules.accounting import onec_ledger_intake, service
from modules.accounting.closing_commands import checksum
from modules.accounting.models import Audit, Entry, Organization
from modules.accounting.onec_ledger_source import EMPTY_REF, review
from tests.accounting.test_postgres import pg_factory  # noqa: F401


@pytest.fixture
def workbook():
    dr = {"account": "41.ДР ", "accountRef": "source-inventory", "dimensions": [[None, "", None]]}
    cr = {"account": "90.04.1", "accountRef": "source-cost", "dimensions": [["product", "SKU", "A"]]}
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
            "source-inventory": {"Code": "41.ДР ", "Ref_Key": "source-inventory", "OffBalance": False},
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


async def test_verified_book_is_staged_once_and_keeps_source_rows(pg_factory, workbook):  # noqa: F811
    book, closing = workbook
    unp = "123456789"
    controls = closing["months"]["2026-07"]
    controls["closingWithAllSourceMovementsCents"] = {"41.ДР ": 386}
    controls["closingWithoutCurrentMonthResultTransferCents"] = {"41.ДР ": 386}
    package = {
        "book": {"source": book, "scope": {"authorizedUNP": unp, "through": "2026-07-31"}},
        "closing": closing,
        "opening": {"organizationUNP": unp, "cutover": "2026-07-01", "positions": [{
            "scope": "balance", "accountCode": "41.ДР ", "amountBynCents": 100,
        }]},
    }
    digest = checksum(package)
    async with pg_factory.begin() as session:
        org = Organization(name="Rehearsal", unp=unp)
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
