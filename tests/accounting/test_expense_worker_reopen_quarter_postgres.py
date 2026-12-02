# ruff: noqa: F811 -- imported pytest fixtures
import asyncio
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text

from core.domain.models import Counterparty, OutboxEvent, Sku
from core.runtime.app import create_app
from core.services.db import Database
from modules.accounting.additional_expense_auto_post import ACTOR, REGISTRATION_EVENT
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

pytestmark = pytest.mark.integration


async def _wait_for_posting(api, path):
    async with asyncio.timeout(15):
        while True:
            response = await api.get(path)
            assert response.status_code == 200, response.text
            state = response.json()["automation"]["state"]
            if state == "posted":
                return response
            assert state == "queued", response.text
            await asyncio.sleep(0.2)


async def _close_quarter(api, root):
    quarter = root + "/quarters/2026-Q3/financial-closing"
    readiness = await api.get(quarter + "-readiness", params={"automatic_evidence": True})
    assert readiness.status_code == 200 and readiness.json()["status"] == "ready", readiness.text
    command = {
        "request_key": str(uuid4()), "expected_basis_digest": readiness.json()["basis_digest"],
        "include_expense_plan_fact": True, "automatic_evidence": True,
    }
    closed = await api.post(quarter + "-confirm", json=command)
    assert closed.status_code == 201, closed.text
    report_url = f"{quarter}-history/{closed.json()['receipt_id']}/report"
    report = await api.get(report_url)
    assert report.status_code == 200 and report.json()["report"]["balance"]["difference"] == "0.00", report.text
    return closed.json(), report_url, report.json(), command


@pytest.mark.asyncio
async def test_carrier_duty_order_vat_quarter_recovers_worker_and_reverses_archive(issuance_pg, pg_book, monkeypatch):
    api, factory = issuance_pg
    api.headers.update({"X-User": "tester", "X-Expected-Principal": "tester"})
    org, _ = pg_book
    root = f"/accounting/organizations/{org}"
    procurement = f"/procurement/organizations/{org}/additional-expenses"

    async with factory() as session:
        for table in ("account", "policy"):
            await session.execute(text(
                f"SELECT setval(pg_get_serial_sequence('accounting.{table}', 'id'), "
                f"(SELECT max(id) FROM accounting.{table}))"
            ))
        receipt_path, receipt_options = await source_options(api, session, pg_book)
        for code, category in (
            ("18", "asset"), ("44", "expense"), ("90.2", "income"), ("68.2", "liability"),
            ("90.1", "income"), ("90.4", "expense"), ("84", "equity"), ("99", "income"),
        ):
            session.add(Account(
                organization_id=org, code=code, title=code, category=category, valid_from=date(2026, 7, 1),
                required_dimensions=[], currency_tracking=False, quantity_tracking=False,
                cash=False, normative_ref="Synthetic only",
            ))
        policy = Policy(
            organization_id=org, effective_from=date(2026, 7, 1), reference="Synthetic fifo carrier",
            inventory_method="fifo", allocation_basis="direct_cost", depreciation_method="straight_line",
            normative_reference="Synthetic test only", normative_verified=True, approved_by="tester",
            late_cost_allocation={"basis": "received_value", "rounding": "largest_remainder_cent"},
        )
        policy.financial_closing = {
            **policy_body()["financial_closing"], "monthly_accounts": ["90.1", "90.2", "90.4", "44"],
            "result_dimensions": {},
        }
        group = ExpenseGroup(organization_id=org, code="period", title="Period costs")
        agreement = SupplierContract(
            organization_id=org, supplier_id=1, number="ITEMIZED-CARRIER", title="Synthetic carrier agreement",
            signed_on=date(2026, 1, 1), evidence="Synthetic agreement", is_active=True, created_by="tester",
        )
        session.add_all([group, agreement])
        await session.flush()
        article = ExpenseArticle(organization_id=org, group_id=group.id, code="delivery", title="Delivery")
        session.add(article)
        await session.flush()
        policy.document_posting = {
            "auto_post_additional_expenses": True,
            "purchase": {"default_settlement_account": "60", "vat_account": "18"},
            "additional_expense_accounts": {str(article.id): "44"},
        }
        session.add(policy)
        await session.commit()
        policy_id, article_id, agreement_id = policy.id, article.id, agreement.id

    receipts = await api.get(receipt_path.rsplit("/", 1)[0])
    assert receipts.status_code == 200, receipts.text
    document = receipts.json()[0]["revisions"][-1]["document"]
    base_item = document["items"][0]
    document["items"] = [
        {**base_item, "lot": "LOT-A", "quantity": "20.00", "net_amount": "4000.00",
         "lot_metadata": {"measured_packed_unit_mass_g": 10000}},
        {**base_item, "lot": "LOT-B", "quantity": "10.00", "net_amount": "2000.00",
         "lot_metadata": {"measured_packed_unit_mass_g": 10000}},
    ]
    updated = await api.put(receipt_path, json={"key": "two-carrier-lots", "expected_version": 1,
                                                "document": document})
    assert updated.status_code == 200, updated.text
    receipt_options = {
        **receipt_options, "expected_version": 2, "policy_id": policy_id,
        "inventory_accounts": ["41.2", "41.2"],
    }
    receipt_preview = await api.post(receipt_path + "/preview", json=receipt_options)
    assert receipt_preview.status_code == 200, receipt_preview.text
    receipt = await api.post(receipt_path + "/confirm", json={
        **receipt_options, "digest": receipt_preview.json()["digest"],
    })
    assert receipt.status_code == 201, receipt.text
    receipt_id = int(receipt_path.rsplit("/", 1)[1])
    lots = [{"receipt_id": receipt_id, "version": 2, "line_number": number} for number in (1, 2)]

    async with factory() as session:
        warehouse = await session.get(WarehouseDirectory, 1)
        sku = await session.get(Sku, 1)
        buyer = await session.get(Counterparty, 1)
    sale = {
        "source": "synthetic-itemized-sale", "source_version": 1, "policy_id": policy_id,
        "document_date": "2026-09-11", "operation_date": "2026-09-11", "posting_date": "2026-09-11",
        "account": "41.2", "warehouse": warehouse.name, "sku": sku.code, "lot": "LOT-A", "quantity": "10",
        "expense_account": "90.4", "explanation": "Synthetic carrier lot sale",
        "warehouse_identity": {"id": warehouse.id, "name": warehouse.name, "title": warehouse.title},
        "sku_identity": {"id": sku.id, "code": sku.code, "title": sku.title, "unit": sku.unit},
        "net_amount": "10800.00", "vat_rate": "0", "vat_basis": "Synthetic example",
        "buyer_account": "62", "revenue_account": "90.1", "vat_revenue_account": "90.2",
        "vat_payable_account": "68.2",
        "buyer_dimensions": {
            "counterparty_id": str(buyer.id), "counterparty": buyer.legal_name or buyer.name,
            "counterparty_unp": buyer.unp, "counterparty_revision": str(buyer.revision),
            "contract": "synthetic-contract", "settlement_document": "sale-1",
        },
    }
    sale_preview = await api.post(root + "/sales/posting-preview", json=sale)
    assert sale_preview.status_code == 200, sale_preview.text
    sold = await api.post(root + "/sales/confirm", json={
        **sale, "digest": sale_preview.json()["digest"], "basis_digest": sale_preview.json()["cost"]["basis_digest"],
    })
    assert sold.status_code == 201, sold.text

    async with factory.begin() as session:
        deal = Deal(number="TRAIN-0108", title="Synthetic carrier order", counterparty="Synthetic customer")
        session.add(deal)
        await session.flush()
        session.add(DealOwnership(
            deal_id=deal.id, organization_id=org, actor="tester", snapshot={}, evidence="Synthetic ownership",
        ))
        issued = datetime(2026, 9, 1, 12)
        order = DealDocument(deal_id=deal.id, kind="order", number="0108", status="posted", posted_at=issued)
        session.add(order)
        await session.flush()
        order.original_html = "<p>Synthetic order for the carrier act</p>"
        order.content_sha256 = sales_digest(order.original_html)
        order.snapshot_json = {
            "document_id": order.id, "version": order.version, "kind": order.kind,
            "deal_id": deal.id, "number": order.number, "amount": str(order.amount),
        }
        order.issued_at, order.issued_by = issued, "tester"
        order_id = order.id

    reference = "УЧ-РХ-001"
    source = expense(
        invoice_reference=reference, amount="1360.00", expense_scope="itemized_inventory", receipt_lines=lots,
        expense_lines=[
            {"line_number": 1, "description": "Inbound freight", "evidence": "Synthetic measured weight",
             "net_amount": "600.00", "input_vat": "120.00",
             "inventory_allocation": {"basis": "weight", "targets": lots}},
            {"line_number": 2, "description": "Duty charged by carrier", "evidence": "Synthetic acquisition cost",
             "net_amount": "400.00", "input_vat": "0.00",
             "inventory_allocation": {"basis": "received_value", "targets": lots}},
            {"line_number": 3, "description": "Delivery to customer", "evidence": "Synthetic customer order 0108",
             "net_amount": "200.00", "input_vat": "40.00"},
        ],
        document_date="2026-09-30", operation_date="2026-09-30", supplier="supplier1", contract="ITEMIZED-CARRIER",
        registration={
            "supplier_id": 1, "supplier_unp": "190000001", "contract_id": agreement_id,
            "period_allocations_by_line": {"3": [{"article_id": article_id, "sales_document_id": order_id,
                                                    "amount": "200.00"}]},
        },
    )
    command = {"key": "r5-carrier-act", "document": source}
    saved = await api.post(procurement, json=command)
    assert saved.status_code == 201 and saved.json()["automation"]["state"] == "queued", saved.text
    expense_id = saved.json()["id"]
    readiness_url = root + "/quarters/2026-Q3/financial-closing-readiness"
    queued = await api.get(readiness_url, params={"automatic_evidence": "true"})
    assert queued.status_code == 200 and queued.json()["status"] == "blocked", queued.text
    september = queued.json()["months"][2]
    assert september["month"] == "2026-09" and september["status"] == "blocked", queued.text
    assert "в очереди на проведение" in september["blocker"], queued.text
    assert september["source_document"]["id"] == expense_id and "automatic_checks" not in september
    async with factory() as session:
        pending_events = (await session.scalars(select(OutboxEvent).where(
            OutboxEvent.event_type == REGISTRATION_EVENT,
            OutboxEvent.payload["organization_id"].as_integer() == org,
            OutboxEvent.payload["expense_id"].as_integer() == expense_id,
        ))).all()
        assert len(pending_events) == 1 and pending_events[0].processed_at is None
        pending_id = pending_events[0].id

    async def isolated_rates(_services):
        await asyncio.Event().wait()

    url = factory.kw["bind"].url
    assert url.host == "127.0.0.1" and url.database.startswith("acc_test_")

    def new_runtime():
        app = create_app()
        services = app.state.core.services
        services.db = Database(SimpleNamespace(database_url=url.render_as_string(hide_password=False)))
        return app, services

    expense_entries = select(func.count(Entry.id)).where(
        Entry.organization_id == org, Entry.source == f"procurement:additional-expense:{expense_id}",
    )
    expense_packages = text("""
        SELECT count(*) FROM accounting.late_pool_package
        WHERE organization_id=:org AND preview->>'expense_id'=:expense
    """).bindparams(org=org, expense=str(expense_id))
    with monkeypatch.context() as isolated:
        isolated.delenv("AIOS_DISABLE_ASYNC_WRITERS", raising=False)
        isolated.setenv("AIOS_SALES_EMAIL_ENABLED", "0")
        isolated.setattr("core.runtime.app.sync_nbrb", isolated_rates)
        posting_written = asyncio.Event()

        async def pause_before_delivery_commit(_payload, ctx):
            if ctx.event_id != pending_id:
                return
            await ctx.session.flush()
            assert await ctx.session.scalar(expense_entries) == 1
            assert await ctx.session.scalar(expense_packages) == 1
            posting_written.set()
            await asyncio.Event().wait()

        interrupted, interrupted_services = new_runtime()
        interrupted_services.event_bus.subscribe(REGISTRATION_EVENT, pause_before_delivery_commit)
        async with interrupted.router.lifespan_context(interrupted):
            await asyncio.wait_for(posting_written.wait(), timeout=15)
        async with factory() as session:
            assert (await session.get(OutboxEvent, pending_id)).processed_at is None
            assert await session.scalar(expense_entries) == 0
            assert await session.scalar(expense_packages) == 0
        after_interruption = await api.get(readiness_url, params={"automatic_evidence": "true"})
        assert after_interruption.status_code == 200 and after_interruption.json() == queued.json(), (
            after_interruption.text
        )

        runtime, runtime_services = new_runtime()
        async with runtime.router.lifespan_context(runtime):
            assert runtime.state.async_writers_disabled is False
            assert runtime_services.db.session_factory is not factory
            async with AsyncClient(transport=ASGITransport(app=runtime), base_url=str(api.base_url),
                                   headers=api.headers) as restarted:
                posted = await _wait_for_posting(restarted, f"{procurement}/{expense_id}")
    entry_id = posted.json()["posting"]["entry_id"]
    async with factory() as session:
        assert (await session.get(OutboxEvent, pending_id)).processed_at is not None
        assert await session.scalar(expense_entries) == 1
        assert await session.scalar(expense_packages) == 1
    replay = await api.post(procurement, json=command)
    assert replay.status_code == 201 and replay.json()["posting"]["entry_id"] == entry_id, replay.text

    source_url = root + f"/entries/{entry_id}/additional-expense-source"
    recorded = await api.get(source_url, params={"position_on": "2026-09-30"})
    assert recorded.status_code == 200, recorded.text
    allocation = recorded.json()["allocation"]
    assert [(row["expense_line_number"], row["line_number"], row["amount_byn"])
            for row in allocation["row_apportionment"]] == [
        (1, 1, "400.00"), (1, 2, "200.00"), (2, 1, "266.67"), (2, 2, "133.33"),
    ]
    position = allocation["position"]
    assert (position["inventory_byn"], position["sold_byn"]) == ("666.66", "333.34"), position
    assert position["sales"] == [{"entry_id": sold.json()["id"], "amount_byn": "333.34"}]
    async with factory() as session:
        entry = await session.get(Entry, entry_id)
        lines = (await session.scalars(select(Line).where(Line.entry_id == entry_id))).all()
        assert entry.actor == ACTOR
        vat_lines = [line for line in lines if line.account_code == "18"]
        assert sorted(line.amount for line in vat_lines) == [Decimal("40.00"), Decimal("120.00")]
        assert sum(line.amount for line in lines if line.side == "debit") == Decimal("1360.00")
        payable, = [line for line in lines if line.account_code == "60"]
        assert (payable.side, payable.amount) == ("credit", Decimal("1360.00"))
        expense_line, = [line for line in lines if line.account_code == "44"]
        assert (expense_line.amount, expense_line.dimensions["sales_document_id"]) == (
            Decimal("200.00"), str(order_id),
        )

    quarter = root + "/quarters/2026-Q3/financial-closing"
    blocked = await api.get(quarter + "-readiness", params={"automatic_evidence": True})
    assert blocked.status_code == 200 and blocked.json()["status"] == "blocked", blocked.text
    assert [issue["code"] for issue in blocked.json()["months"][2]["automatic_issues"]] == ["input_vat_register"]
    async with factory() as session:
        posted_entry = await session.get(Entry, entry_id)
        vat_ids = (await session.scalars(select(Line.id).where(
            Line.entry_id == entry_id, Line.account_code == "18",
        ))).all()
    worksheet = await api.get(root + "/input-vat-lines", params={"start": "2026-09-01", "end": "2026-09-30"})
    assert worksheet.status_code == 200, worksheet.text
    candidates = {row["line_id"]: row for row in worksheet.json()["rows"] if row["entry_id"] == entry_id}
    assert set(candidates) == set(vat_ids)
    for row in candidates.values():
        assert row["source_invoice_reference"] == reference and row["currency"] == "BYN"
        assert row["register_invoice_reference"] is None and row["register_eschf_identifier"] is None
        assert row["deduction_status"] == "not_assessed"
    vat_path = root + "/input-vat-register"
    for line_id in vat_ids:
        vat = {
            "request_key": str(uuid4()), "entry_id": entry_id, "line_id": line_id,
            "expected_entry_digest": posted_entry.digest, "tax_period": "2026-09",
            "invoice_reference": reference, "deduction_status": "eligible", "eschf_status": "provided",
            "eschf_identifier": "SYNTH-MIXED-Q3", "right_basis": "Synthetic input VAT allowance",
            "evidence": "Synthetic mixed row invoice",
        }
        vat_preview = await api.post(vat_path + "/preview", json=vat)
        assert vat_preview.status_code == 200, vat_preview.text
        registered = await api.post(vat_path + "/confirm", json={**vat, "digest": vat_preview.json()["digest"]})
        assert registered.status_code == 201, registered.text

    first, first_archive, original_report, first_command = await _close_quarter(api, root)
    september = original_report["expense_plan_fact"]["accrual"]["months"]["2026-09"]
    assert original_report["report"]["pnl"]["profit"] == "8266.66"
    assert september["amount"] == "200.00"
    original_sources = {row["line_id"]: row for row in september["sources"]}
    assert len(original_sources) == 1
    archived = await api.get(first_archive)
    assert archived.status_code == 200 and archived.json() == original_report, archived.text

    reopening = root + "/periods/2026-09/financial-reopening"
    reopen_preview = await api.get(reopening + "-preview")
    assert reopen_preview.status_code == 200, reopen_preview.text
    reopened = await api.post(reopening + "-confirm", json={
        "request_key": str(uuid4()), "reason": "Synthetic correction after quarterly close",
        "expected_basis_digest": reopen_preview.json()["basis_digest"],
    })
    assert reopened.status_code == 201, reopened.text

    reversal_path = root + f"/additional-expenses/{expense_id}/reversal"
    reversal = {
        "posting_date": "2026-09-30", "policy_id": policy_id, "document_reference": reference + "-STORNO",
        "reason": "Synthetic mixed row reversal",
        "vat": {
            "eschf_status": "provided", "eschf_identifier": "SYNTH-MIXED-Q3-STORNO",
            "right_basis": "Synthetic correction basis", "evidence": "Synthetic correction document for input VAT",
        },
    }
    reversal_preview = await api.post(reversal_path + "-preview", json=reversal)
    assert reversal_preview.status_code == 200, reversal_preview.text
    reversal_command = {
        **reversal, "request_key": str(uuid4()),
        "expected_basis_digest": reversal_preview.json()["basis_digest"],
    }
    reversal_entry = await api.post(reversal_path + "-confirm", json=reversal_command)
    assert reversal_entry.status_code == 201, reversal_entry.text

    second, _, updated_report, second_command = await _close_quarter(api, root)
    assert (second["receipt_id"], second["digest"]) != (first["receipt_id"], first["digest"])
    updated_month = updated_report["expense_plan_fact"]["accrual"]["months"]["2026-09"]
    assert updated_report["report"]["pnl"]["profit"] == "8800.00"
    assert updated_report["input_vat"]["totals_by_status"] == {"eligible": "0.00"}
    assert updated_month["amount"] == "0.00"
    assert {row["line_id"]: row for row in updated_month["sources"] if row["entry_id"] == entry_id} == original_sources
    credits = {
        row["period_expense_source"]["ledger_line_id"]: row
        for row in updated_month["sources"] if row["entry_id"] == reversal_entry.json()["entry_id"]
    }
    assert len(updated_month["sources"]) == 2 * len(original_sources) and credits.keys() == original_sources.keys()
    for line_id, credit in credits.items():
        original = original_sources[line_id]
        assert credit["amount"] == f"-{original['amount']}"
        assert credit["article_id"] == original["article_id"] and credit["line_id"] != line_id
        assert credit["period_expense_source"] == original["period_expense_source"]
    archived_again = await api.get(first_archive)
    assert archived_again.status_code == 200 and archived_again.json() == original_report, archived_again.text
    repeated_close = await api.post(quarter + "-confirm", json=second_command)
    assert repeated_close.status_code == 201 and repeated_close.json() == second, repeated_close.text
