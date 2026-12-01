from copy import deepcopy

import pytest

from scripts.verify_onec_ledger_import import EMPTY_REF, review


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
