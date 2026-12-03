"""Verify that an automatically posted supplier act reaches the quarter archive."""

import asyncio
from contextlib import suppress
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import select, text

from core.domain.models import Counterparty, Sku
from core.runtime.app import _background_loop
from modules.accounting.additional_expense_auto_post import ACTOR
from modules.accounting.expense_models import ExpenseArticle, ExpenseGroup
from modules.accounting.models import Account, Entry, Line, Policy
from modules.procurement.supplier_contracts import SupplierContract
from modules.sales.accounting_ownership import DealOwnership
from modules.sales.documents import digest as sales_digest
from modules.sales.models import Deal, DealDocument
from modules.wms.models import WarehouseDirectory
from tests.accounting.test_additional_expense_sources import expense
from tests.accounting.test_closing_policy import policy_body
from tests.accounting.test_postgres import pg_book, pg_factory  # noqa: F401
from tests.accounting.test_procurement_receipt_drafts import source_options
from tests.integration.test_invoice_issuance_postgres import issuance_pg  # noqa: F401


async def _seed_book(session, org):
    for code, category in (
        ("18", "asset"), ("44", "expense"), ("68.2", "liability"), ("84", "equity"),
        ("90.1", "income"), ("90.2", "income"), ("90.4", "expense"), ("99", "income"),
    ):
        session.add(Account(
            organization_id=org, code=code, title=code, category=category, valid_from=date(2026, 7, 1),
            required_dimensions=[], currency_tracking=False, quantity_tracking=False,
            cash=False, normative_ref="Synthetic only",
        ))
    group = ExpenseGroup(organization_id=org, code="period", title="Period costs")
    contract = SupplierContract(
        organization_id=org, supplier_id=1, number="ITEMIZED-CARRIER", title="Synthetic carrier agreement",
        signed_on=date(2026, 1, 1), evidence="Synthetic agreement", is_active=True, created_by="tester",
    )
    session.add_all((group, contract))
    await session.flush()
    shares = []
    for index, code, amount in ((1, "delivery", "11.00"), (2, "handling", "9.01")):
        article = ExpenseArticle(organization_id=org, group_id=group.id, code=code, title=code)
        deal = Deal(number=f"MIXED-DEAL-{index}", title="Synthetic order expense", counterparty=f"Buyer {index}")
        session.add_all((article, deal))
        await session.flush()
        session.add(DealOwnership(
            deal_id=deal.id, organization_id=org, actor="tester", snapshot={}, evidence="Synthetic ownership",
        ))
        issued = datetime(2026, 9, 10, 12)
        order = DealDocument(
            deal_id=deal.id, kind="order", number=f"MIXED-ORDER-{index}", status="posted",
            issued_at=issued, issued_by="tester", posted_at=issued,
        )
        session.add(order)
        await session.flush()
        order.original_html = "<p>Synthetic order original</p>"
        order.content_sha256 = sales_digest(order.original_html)
        order.snapshot_json = {
            "document_id": order.id, "version": order.version, "kind": order.kind, "deal_id": deal.id,
            "number": order.number, "amount": str(order.amount),
        }
        shares.append({
            "article_id": article.id, "sales_document_id": order.id, "deal_id": deal.id, "amount": amount,
        })
    policy = Policy(
        organization_id=org, effective_from=date(2026, 7, 1), reference="Synthetic FIFO",
        inventory_method="fifo", allocation_basis="direct_cost", depreciation_method="straight_line",
        normative_reference="Synthetic test only", normative_verified=True, approved_by="tester",
        late_cost_allocation={"basis": "received_value", "rounding": "largest_remainder_cent"},
        financial_closing={
            **policy_body()["financial_closing"],
            "monthly_accounts": ["90.1", "90.2", "90.4", "44"], "result_dimensions": {},
        },
        document_posting={
            "auto_post_additional_expenses": True,
            "purchase": {"default_settlement_account": "60", "vat_account": "18"},
            "additional_expense_accounts": {str(share["article_id"]): "44" for share in shares},
        },
    )
    session.add(policy)
    await session.flush()
    return policy.id, contract.id, shares


async def _post_inventory(api, factory, receipt, options, accounting, policy_id):
    response = await api.get(receipt.rsplit("/", 1)[0])
    assert response.status_code == 200, response.text
    document = response.json()[0]["revisions"][-1]["document"]
    item = document["items"][0]
    document["items"] = [
        {**item, "lot": "LOT-A", "quantity": "10.00", "net_amount": "200.00"},
        {**item, "lot": "LOT-B", "quantity": "8.00", "net_amount": "160.00"},
    ]
    updated = await api.put(receipt, json={"key": "two-lots", "expected_version": 1, "document": document})
    assert updated.status_code == 200, updated.text
    options.update(expected_version=2, policy_id=policy_id, inventory_accounts=["41.2", "41.2"])
    preview = await api.post(receipt + "/preview", json=options)
    assert preview.status_code == 200, preview.text
    received = await api.post(receipt + "/confirm", json={**options, "digest": preview.json()["digest"]})
    assert received.status_code == 201, received.text

    async with factory() as session:
        warehouse = await session.get(WarehouseDirectory, 1)
        sku = await session.get(Sku, 1)
        buyer = await session.get(Counterparty, 1)
        sale = {
            "source": "synthetic-expense-quarter-sale", "source_version": 1, "policy_id": policy_id,
            "document_date": "2026-09-11", "operation_date": "2026-09-11", "posting_date": "2026-09-11",
            "account": "41.2", "warehouse": warehouse.name, "sku": sku.code, "lot": "LOT-A", "quantity": "4",
            "expense_account": "90.4", "explanation": "Synthetic first lot sale",
            "warehouse_identity": {"id": warehouse.id, "name": warehouse.name, "title": warehouse.title},
            "sku_identity": {"id": sku.id, "code": sku.code, "title": sku.title, "unit": sku.unit},
            "net_amount": "300.00", "vat_rate": "0", "vat_basis": "Synthetic example",
            "buyer_account": "62", "revenue_account": "90.1", "vat_revenue_account": "90.2",
            "vat_payable_account": "68.2", "buyer_dimensions": {
                "counterparty_id": str(buyer.id), "counterparty": buyer.legal_name or buyer.name,
                "counterparty_unp": buyer.unp, "counterparty_revision": str(buyer.revision),
                "contract": "synthetic-contract", "settlement_document": "sale-1",
            },
        }
    checked = await api.post(accounting + "/sales/posting-preview", json=sale)
    assert checked.status_code == 200, checked.text
    sold = await api.post(accounting + "/sales/confirm", json={
        **sale, "digest": checked.json()["digest"], "basis_digest": checked.json()["cost"]["basis_digest"],
    })
    assert sold.status_code == 201, sold.text


async def _archive_quarter(api, accounting, entry, vat_line):
    path = accounting + "/quarters/2026-Q3/financial-closing"
    query = {"automatic_evidence": True}
    blocked = await api.get(path + "-readiness", params=query)
    assert blocked.status_code == 200, blocked.text
    september = next(row for row in blocked.json()["months"] if row["month"] == "2026-09")
    assert [issue["code"] for issue in september["automatic_issues"]] == ["input_vat_register"]
    vat = {
        "request_key": str(uuid4()), "entry_id": entry.id, "line_id": vat_line.id,
        "expected_entry_digest": entry.digest, "tax_period": "2026-09", "invoice_reference": "TRANSPORT-1",
        "deduction_status": "eligible", "eschf_status": "provided", "eschf_identifier": "SYNTH-MIXED-Q3",
        "right_basis": "Synthetic input VAT allowance", "evidence": "Synthetic mixed row invoice",
    }
    vat_url = accounting + "/input-vat-register"
    checked = await api.post(vat_url + "/preview", json=vat)
    assert checked.status_code == 200, checked.text
    registered = await api.post(vat_url + "/confirm", json={**vat, "digest": checked.json()["digest"]})
    assert registered.status_code == 201, registered.text
    readiness = await api.get(path + "-readiness", params=query)
    assert readiness.status_code == 200 and readiness.json()["status"] == "ready", readiness.text
    command = {
        "request_key": str(uuid4()), "expected_basis_digest": readiness.json()["basis_digest"],
        "automatic_evidence": True, "include_expense_plan_fact": True,
    }
    closed = await api.post(path + "-confirm", json=command)
    assert closed.status_code == 201, closed.text
    replay = await api.post(path + "-confirm", json=command)
    assert replay.status_code == 201 and replay.json() == closed.json(), replay.text
    report = await api.get(f"{path}-history/{closed.json()['receipt_id']}/report")
    assert report.status_code == 200, report.text
    assert report.json()["report"]["balance"]["difference"] == "0.00"
    return report.json()


async def test_two_orders_and_two_lots_are_pinned_to_the_posted_expense_revision(issuance_pg, pg_book):  # noqa: F811
    api, factory = issuance_pg
    org = pg_book[0]
    api.headers.update({"X-User": "tester", "X-Expected-Principal": "tester"})
    accounting = f"/accounting/organizations/{org}"
    procurement = f"/procurement/organizations/{org}/additional-expenses"
    async with factory() as session:
        for table in ("accounting.account", "accounting.policy"):
            await session.execute(text(
                f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), (SELECT max(id) FROM {table}))"
            ))
        receipt, options = await source_options(api, session, pg_book)
        policy_id, contract_id, shares = await _seed_book(session, org)
        supplier = await session.get(Counterparty, 1)
        supplier_name, supplier_unp = supplier.name, supplier.unp
        await session.commit()
    await _post_inventory(api, factory, receipt, options, accounting, policy_id)
    receipt_id = int(receipt.rsplit("/", 1)[1])
    lots = [{"receipt_id": receipt_id, "version": 2, "line_number": number} for number in (1, 2)]
    orders = [{key: value for key, value in share.items() if key != "deal_id"} for share in shares]
    storage_article = orders[1]["article_id"]
    document = expense(
        amount="94.01", expense_scope="itemized_inventory", receipt_lines=lots,
        supplier=supplier_name, contract="ITEMIZED-CARRIER", document_date="2026-09-12", operation_date="2026-09-12",
        expense_lines=[
            {"line_number": 1, "description": "Freight", "evidence": "Synthetic freight",
             "net_amount": "70.01", "input_vat": "0.00", "inventory_allocation": {
                "basis": "manual", "targets": [
                    {**lot, "amount": amount} for lot, amount in zip(lots, ("28.00", "22.00"), strict=True)
                ],
             }},
            {"line_number": 2, "description": "Storage", "evidence": "Synthetic storage",
             "net_amount": "20.00", "input_vat": "4.00"},
        ],
        registration={
            "supplier_id": 1, "supplier_unp": supplier_unp, "contract_id": contract_id,
            "expense_articles_by_line": {"2": storage_article},
            "period_allocations_by_line": {"1": [
                {**order, "amount": amount} for order, amount in zip(orders, ("9.00", "11.01"), strict=True)
            ]},
        },
    )
    unavailable_article = 99_999
    held_document = deepcopy(document)
    held_document["registration"]["period_allocations_by_line"]["1"][1]["article_id"] = unavailable_article
    created = await api.post(procurement, json={"key": "same-row-lots-and-orders", "document": held_document})
    assert created.status_code == 201, created.text
    expense_id = created.json()["id"]
    detail = f"{procurement}/{expense_id}"
    assert created.json()["automation"]["state"] == "queued"
    revision = deepcopy(held_document)
    revised_orders = deepcopy(orders)
    revised_orders[1]["article_id"] = unavailable_article
    revision["registration"]["period_allocations_by_line"]["1"] = revised_orders
    order_command = {"expected_version": 1, "document": revision}
    amount_edit = await api.put(detail, json=order_command)
    assert amount_edit.status_code == 200 and amount_edit.json()["version"] == 2, amount_edit.text
    assert amount_edit.json()["automation"]["state"] == "queued"
    assert [part["amount"] for part in revised_orders] == ["11.00", "9.01"]
    assert revised_orders[1]["article_id"] == unavailable_article
    revision["expense_lines"][0]["inventory_allocation"]["targets"] = [
        {**lot, "amount": amount} for lot, amount in zip(lots, ("30.00", "20.00"), strict=True)
    ]
    lot_command = {"expected_version": 2, "document": revision}
    revised_lots = await api.put(detail, json=lot_command)
    assert revised_lots.status_code == 200 and revised_lots.json()["version"] == 3, revised_lots.text
    assert revised_lots.json()["automation"]["state"] == "queued"
    lot_replay = await api.put(detail, json=lot_command)
    assert lot_replay.status_code == 200 and lot_replay.json() == revised_lots.json(), lot_replay.text

    services = api._transport.app.state.core.services
    worker = asyncio.create_task(_background_loop(services))
    try:
        async with asyncio.timeout(15):
            while True:
                status = await api.get(detail)
                assert status.status_code == 200, status.text
                state = status.json()["automation"]["state"]
                if state == "held":
                    break
                assert state == "queued", status.text
                await asyncio.sleep(0.2)
    finally:
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker
    assert status.json()["version"] == 3 and status.json()["posting"] is None
    assert status.json()["automation"] == {
        "state": "held", "reason": f"Строка 1: статья расходов №{unavailable_article} недоступна.",
    }
    revisions = status.json()["revisions"]
    assert [row["version"] for row in revisions] == [1, 2, 3]
    assert [
        [(part["amount"], part["article_id"]) for part in row["document"]["registration"]
         ["period_allocations_by_line"]["1"]]
        for row in revisions
    ] == [
        [("9.00", orders[0]["article_id"]), ("11.01", unavailable_article)],
        [("11.00", orders[0]["article_id"]), ("9.01", unavailable_article)],
        [("11.00", orders[0]["article_id"]), ("9.01", unavailable_article)],
    ]
    assert [
        [target["amount"] for target in row["document"]["expense_lines"][0]
         ["inventory_allocation"]["targets"]]
        for row in revisions
    ] == [["28.00", "22.00"], ["28.00", "22.00"], ["30.00", "20.00"]]
    async with factory() as session:
        assert await session.scalar(select(Entry.id).where(
            Entry.organization_id == org, Entry.source == f"procurement:additional-expense:{expense_id}",
        )) is None

    revision["registration"]["period_allocations_by_line"]["1"][1]["article_id"] = orders[1]["article_id"]
    correction_command = {"expected_version": 3, "document": revision}
    corrected = await api.put(detail, json=correction_command)
    assert corrected.status_code == 200 and corrected.json()["version"] == 4, corrected.text
    assert corrected.json()["automation"]["state"] == "queued"
    worker = asyncio.create_task(_background_loop(services))
    try:
        async with asyncio.timeout(15):
            while True:
                status = await api.get(detail)
                assert status.status_code == 200, status.text
                state = status.json()["automation"]["state"]
                if state == "posted":
                    break
                assert state == "queued", status.text
                await asyncio.sleep(0.2)
    finally:
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker
    posting = status.json()["posting"]
    assert posting["version"] == 4
    before_repair = deepcopy(status.json()["revisions"][2]["document"])
    after_repair = status.json()["revisions"][3]["document"]
    before_repair["registration"]["period_allocations_by_line"]["1"][1]["article_id"] = orders[1]["article_id"]
    assert before_repair == after_repair
    repeat = await api.put(detail, json=correction_command)
    assert repeat.status_code == 200 and repeat.json() == status.json(), repeat.text

    async with factory() as session:
        [entry] = (await session.scalars(select(Entry).where(
            Entry.organization_id == org, Entry.source == f"procurement:additional-expense:{expense_id}",
        ))).all()
        assert (entry.id, entry.source_version, entry.actor) == (posting["entry_id"], 4, ACTOR)
        lines = (await session.scalars(select(Line).where(Line.entry_id == entry.id))).all()
        assert sorted((line.account_code, line.side, line.amount) for line in lines) == sorted(
            (account, side, Decimal(amount)) for account, side, amount in (
                ("18", "debit", "4.00"), ("41.2", "debit", "18.00"), ("41.2", "debit", "20.00"),
                ("90.4", "debit", "12.00"), ("44", "debit", "11.00"), ("44", "debit", "9.01"),
                ("44", "debit", "20.00"), ("60", "credit", "94.01"),
            )
        )
        [vat_line] = [line for line in lines if line.account_code == "18"]
    archive = await _archive_quarter(api, accounting, entry, vat_line)
    assert archive["report"]["pnl"]["profit"] == "167.99"
    [archived_entry] = archive["late_cost_reviews"]["2026-09"]["entries"]
    assert (archived_entry["entry_id"], archived_entry["source_version"]) == (entry.id, 4)
    assert {(line["dimensions"]["lot"], line["amount"]) for line in archived_entry["lines"]
            if line["account"] == "41.2"} == {("LOT-A", "18.00"), ("LOT-B", "20.00")}
    source_rows = archive["expense_plan_fact"]["accrual"]["months"]["2026-09"]["sources"]
    assert all(row["entry_id"] == entry.id and row["period_expense_source"]["source_version"] == 4
               for row in source_rows)
    assert sorted((
        row["period_expense_source"]["line_number"], row["article_id"], row["amount"],
        row["period_expense_source"].get("sales_document_id") or "",
    ) for row in source_rows) == sorted([
        (1, share["article_id"], share["amount"], str(share["sales_document_id"])) for share in shares
    ] + [(2, storage_article, "20.00", "")])
