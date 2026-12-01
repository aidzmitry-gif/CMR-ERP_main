from copy import deepcopy
from datetime import date
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import select

from modules.accounting.models import Account, Line, OpeningImportReceipt
from modules.accounting.schemas import OPENING_RECORDED_VALUATION


async def test_opening_import_protocol_preview_confirm_and_list(client, db, book, posting, opening_package):
    prefix = f"/accounting/organizations/{book[0]}"
    data = opening_package([posting("opening", "51", "80", "100.00", opening=True)], batch="protocol-1")

    preview = await client.post(prefix + "/imports/preview", json=data)
    assert preview.status_code == 200, preview.text
    preview_body = preview.json()
    assert preview_body["confirmed"] is False
    assert preview_body["control_totals"] == {
        "entry_count": 1, "line_count": 2, "debit_byn": "100.00", "credit_byn": "100.00",
    }
    assert preview_body["source_digest"] == "a" * 64
    assert len(preview_body["command_digest"]) == 64

    confirmed = await client.post(prefix + "/imports/confirm", json=data)
    assert confirmed.status_code == 200, confirmed.text
    body = confirmed.json()
    assert body["confirmed"] is True
    assert body["control_totals"]["debit_byn"] == "100.00"
    assert body["entry_ids"]
    assert body["snapshot"]["entries"][0]["entry_id"] == body["entry_ids"][0]

    replay = await client.post(prefix + "/imports/confirm", json=data)
    assert replay.status_code == 200
    assert replay.json()["receipt_id"] == body["receipt_id"]
    assert await db.scalar(select(OpeningImportReceipt.id)) == body["receipt_id"]

    listed = await client.get(prefix + "/imports")
    assert listed.status_code == 200
    assert listed.json()[0]["request_key"] == data["request_key"]


async def test_large_opening_posting_stays_intact_in_v2(client, db, book, posting, opening_package):
    prefix = f"/accounting/organizations/{book[0]}/imports"
    opening = posting("full-opening", "51", "80", "1.00", opening=True)
    package = opening_package([opening.model_copy(update={"lines": opening.lines * 910})])
    legacy = await client.post(f"{prefix}/preview", json=package)
    assert legacy.status_code == 422
    package.update(protocol_version="opening-balance-v2", expected_off_balance_debit_byn="0.00",
                   expected_off_balance_credit_byn="0.00")

    preview = await client.post(f"{prefix}/preview", json=package)
    assert preview.status_code == 200, preview.text
    assert preview.json()["control_totals"]["line_count"] == 1820
    assert await db.scalar(select(OpeningImportReceipt.id)) is None

    first = await client.post(f"{prefix}/confirm", json=package)
    assert first.status_code == 200, first.text
    assert len(first.json()["entry_ids"]) == 1
    second = await client.post(f"{prefix}/confirm", json=package)
    assert second.status_code == 200, second.text
    assert second.json()["receipt_id"] == first.json()["receipt_id"]
    assert second.json()["entry_ids"] == first.json()["entry_ids"]
    assert await db.scalar(select(OpeningImportReceipt.id)) == first.json()["receipt_id"]
    assert len((await db.scalars(select(Line.id))).all()) == 1820


async def test_opening_v2_validates_separate_off_balance_totals(client, db, book, posting, opening_package):
    prefix = f"/accounting/organizations/{book[0]}/imports"
    ordinary = posting("opening-balance", "51", "80", "100.00", opening=True)
    off_balance = posting("opening-off-balance", opening=True, lines=[
        {"account": "003", "side": "debit", "amount": "5.44"},
    ])
    package = opening_package([ordinary, off_balance])
    package.update(
        protocol_version="opening-balance-v2",
        expected_debit_byn="100.00",
        expected_off_balance_debit_byn="5.44",
        expected_off_balance_credit_byn="0.00",
    )
    forged = dict(package, expected_debit_byn="99.00", expected_credit_byn="99.00",
                  expected_off_balance_debit_byn="6.44", expected_off_balance_credit_byn="1.00")
    denied = await client.post(f"{prefix}/confirm", json=forged)
    assert denied.status_code == 422
    assert "account categories" in denied.text
    assert await db.scalar(select(OpeningImportReceipt.id)) is None

    confirmed = await client.post(f"{prefix}/confirm", json=package)
    assert confirmed.status_code == 200, confirmed.text
    receipt = confirmed.json()
    assert receipt["control_totals"] == {
        "entry_count": 2, "line_count": 3, "debit_byn": "100.00", "credit_byn": "100.00",
        "off_balance_debit_byn": "5.44", "off_balance_credit_byn": "0.00",
    }
    read = await client.get(f"{prefix}/{receipt['receipt_id']}")
    assert read.status_code == 200, read.text
    assert read.json()["control_totals"] == receipt["control_totals"]


async def test_opening_v2_preserves_separate_quantity_and_value(client, db, book, posting, opening_package):
    db.add_all([
        Account(organization_id=book[0], code="41.01", title="Synthetic stock", category="asset",
                valid_from=date(2026, 1, 1), required_dimensions=["sku", "warehouse"],
                currency_tracking=False, quantity_tracking=True, cash=False, normative_ref="synthetic"),
        Account(organization_id=book[0], code="80.01", title="Synthetic equity", category="equity",
                valid_from=date(2026, 1, 1), required_dimensions=[],
                currency_tracking=False, quantity_tracking=True, cash=False, normative_ref="synthetic"),
    ])
    await db.commit()
    prefix = f"/accounting/organizations/{book[0]}/imports"
    dimensions = {"sku": "SYNTHETIC", "warehouse": "warehouse1"}
    entry = posting("opening-inventory", opening=True, lines=[
        {"account": "41.01", "side": "debit", "amount": "0.00", "quantity": "7", "dimensions": dimensions},
        {"account": "41.01", "side": "debit", "amount": "0.01", "dimensions": dimensions},
        {"account": "80.01", "side": "credit", "amount": "0.01"},
    ])
    package = opening_package([entry])
    assert (await client.post(f"{prefix}/confirm", json=package)).status_code == 422
    package.update(protocol_version="opening-balance-v2", expected_off_balance_debit_byn="0.00",
                   expected_off_balance_credit_byn="0.00")
    confirmed = await client.post(f"{prefix}/confirm", json=package)
    assert confirmed.status_code == 200, confirmed.text
    inventory = (await db.scalars(select(Line).where(Line.account_code == "41.01").order_by(Line.id))).all()
    assert [(row.amount, row.quantity, row.dimensions) for row in inventory] == [
        (0, 7, dimensions), (Decimal("0.01"), None, dimensions),
    ]
    equity = await db.scalar(select(Line).where(Line.account_code == "80.01"))
    assert (equity.amount, equity.quantity) == (Decimal("0.01"), None)


async def test_opening_v2_preserves_recorded_foreign_valuation_without_inventing_rate(
    client, db, book, posting, opening_package,
):
    prefix = f"/accounting/organizations/{book[0]}/imports"
    entry = posting("opening-fx", opening=True, lines=[
        {"account": "62", "side": "debit", "amount": "84.29", "currency": "USD",
         "original_amount": "30.00", "rate_source": OPENING_RECORDED_VALUATION},
        {"account": "80", "side": "credit", "amount": "84.29"},
    ])
    package = opening_package([entry])
    assert (await client.post(f"{prefix}/confirm", json=package)).status_code == 422
    package.update(protocol_version="opening-balance-v2", expected_off_balance_debit_byn="0.00",
                   expected_off_balance_credit_byn="0.00")
    confirmed = await client.post(f"{prefix}/confirm", json=package)
    assert confirmed.status_code == 200, confirmed.text
    line = await db.scalar(select(Line).where(Line.currency == "USD"))
    assert (line.amount, line.original_amount) == (Decimal("84.29"), Decimal("30.00"))
    assert (line.rate, line.rate_scale, line.rate_date, line.rate_source) == (
        None, None, None, OPENING_RECORDED_VALUATION,
    )


async def test_opening_import_rejects_control_total_and_cutover_mismatch(client, book, posting, opening_package):
    prefix = f"/accounting/organizations/{book[0]}"
    invalid_total = opening_package([posting("opening", "51", "80", opening=True)], batch="bad-total")
    invalid_total["expected_debit_byn"] = "101.00"
    response = await client.post(prefix + "/imports/preview", json=invalid_total)
    assert response.status_code == 422

    first = posting("opening-a", "51", "80", opening=True)
    second = posting("opening-b", "51", "80", posting_date="2026-10-01",
                    document_date="2026-10-01", operation_date="2026-10-01", opening=True)
    mixed = opening_package([first, second], batch="mixed-cutover")
    response = await client.post(prefix + "/imports/preview", json=mixed)
    assert response.status_code == 422


async def test_opening_import_same_package_cannot_use_another_request_key(client, book, posting, opening_package):
    prefix = f"/accounting/organizations/{book[0]}"
    data = opening_package([posting("opening", "51", "80", opening=True)], batch="duplicate-package")
    assert (await client.post(prefix + "/imports/confirm", json=data)).status_code == 200
    other_key = deepcopy(data)
    other_key["request_key"] = str(uuid4())
    response = await client.post(prefix + "/imports/confirm", json=other_key)
    assert response.status_code == 422


async def test_opening_import_rejects_second_package_for_same_cutover(client, db, book, posting, opening_package):
    prefix = f"/accounting/organizations/{book[0]}"
    first = opening_package([posting("opening-first", "51", "80", opening=True)], batch="first")
    second = opening_package([posting("opening-second", "51", "80", opening=True)], batch="second")
    accepted = await client.post(prefix + "/imports/confirm", json=first)
    assert accepted.status_code == 200, accepted.text

    preview = await client.post(prefix + "/imports/preview", json=second)
    confirm = await client.post(prefix + "/imports/confirm", json=second)
    assert preview.status_code == 422
    assert confirm.status_code == 422
    assert "cutover date" in confirm.text
    receipts = (await db.scalars(select(OpeningImportReceipt))).all()
    assert len(receipts) == 1
    assert receipts[0].id == accepted.json()["receipt_id"]


async def test_accepted_opening_import_freezes_manual_opening_entries(client, book, posting, opening_package):
    prefix = f"/accounting/organizations/{book[0]}"
    package = opening_package([posting("package-opening", "51", "80", opening=True)])
    accepted = await client.post(prefix + "/imports/confirm", json=package)
    assert accepted.status_code == 200, accepted.text

    extra = posting("manual-extra-opening", "51", "80", opening=True)
    response = await client.post(prefix + "/entries", json=extra.model_dump(mode="json"))
    assert response.status_code == 422
    assert "frozen after the accepted import" in response.text

    replay = await client.post(prefix + "/imports/confirm", json=package)
    assert replay.status_code == 200
    assert replay.json()["receipt_id"] == accepted.json()["receipt_id"]


async def test_opening_import_rejects_unlisted_existing_opening_entries(client, book, posting, opening_package):
    prefix = f"/accounting/organizations/{book[0]}"
    extra = posting("manual-opening-outside-package", "51", "80", opening=True)
    manual = await client.post(prefix + "/entries", json=extra.model_dump(mode="json"))
    assert manual.status_code == 201, manual.text

    package = opening_package([posting("package-opening", "51", "80", opening=True)])
    preview = await client.post(prefix + "/imports/preview", json=package)
    confirm = await client.post(prefix + "/imports/confirm", json=package)
    assert preview.status_code == 422
    assert confirm.status_code == 422
    assert "omits existing opening entries" in confirm.text


async def test_opening_import_can_include_identical_existing_opening_entry(client, book, posting, opening_package):
    prefix = f"/accounting/organizations/{book[0]}"
    entry = posting("manual-opening-in-package", "51", "80", opening=True)
    manual = await client.post(prefix + "/entries", json=entry.model_dump(mode="json"))
    assert manual.status_code == 201, manual.text

    package = opening_package([entry])
    accepted = await client.post(prefix + "/imports/confirm", json=package)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["entry_ids"] == [manual.json()["id"]]


async def test_opening_import_rejects_duplicate_entry_identity(client, book, posting, opening_package):
    prefix = f"/accounting/organizations/{book[0]}"
    entry = posting("same-opening", "51", "80", opening=True)
    package = opening_package([entry, entry])
    response = await client.post(prefix + "/imports/preview", json=package)
    assert response.status_code == 422
    assert "distinct posting identities" in response.text
