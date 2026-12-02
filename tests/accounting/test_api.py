from datetime import date
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from core.domain.models import User
from core.runtime.core import Core
from core.services.auth import CurrentUser, get_current_user
from core.services.eventbus import OutboxEventBus
from modules.accounting import service
from modules.accounting.models import AccessGrant, Account, Inbox
from modules.accounting.module import AccountingModule, get_module
from modules.accounting.schemas import CloseInput, PostingInput


async def test_organization_setup_accounts_policy_and_permissions(client, db, book):
    created = await client.post("/accounting/organizations", json={"name": "Pilot", "unp": "123456789"})
    assert created.status_code == 201, created.text
    org = created.json()["id"]
    prefix = f"/accounting/organizations/{org}"
    assert len((await client.get("/accounting/organizations")).json()) == 2
    account = dict(code="51", title="Банк", category="asset", valid_from="2026-01-01",
                   cash=True, normative_ref="test")
    assert (await client.post(prefix + "/accounts", json=account)).status_code == 201
    assert (await client.post(prefix + "/accounts", json=account)).status_code == 409
    assert len((await client.get(prefix + "/accounts?on=2026-09-01")).json()) == 1
    policy = dict(effective_from="2026-01-01", reference="test", inventory_method="fifo",
                  allocation_basis="direct_cost", depreciation_method="straight_line",
                  normative_reference="test", normative_verified=False)
    assert (await client.post(prefix + "/policies", json=policy)).status_code == 201
    assert len((await client.get(prefix + "/policies")).json()) == 1
    assert (await client.put(prefix + "/members", json={"subject": "tester", "role": "reader"})).status_code == 422
    assert (await client.put(prefix + "/members", json={"subject": "reader", "role": "reader"})).status_code == 200
    assert (await client.put(prefix + "/members", json={"subject": "reader", "role": "accountant"})).status_code == 200
    assert (await client.put(prefix + "/members", json={"subject": "reader", "role": "reader"})).status_code == 200
    db.add(User(username="reader", full_name="Synthetic reader", role="finance", status="active"))
    await db.commit()
    client.test_app.dependency_overrides[get_current_user] = lambda: CurrentUser("reader", ["finance"])
    assert (await client.get(prefix + "/accounts?on=2026-09-01")).status_code == 200
    assert (await client.post(prefix + "/accounts", json=account)).status_code == 403
    assert (await client.post("/accounting/organizations", json={"name": "No", "unp": "111111111"})).status_code == 403
    client.test_app.dependency_overrides[get_current_user] = lambda: CurrentUser("anonymous", ["director"])
    assert (await client.get("/accounting/organizations")).status_code == 403
    client.test_app.dependency_overrides[get_current_user] = lambda: CurrentUser("tester", ["Гость"])
    assert (await client.get("/accounting/organizations")).status_code == 403


async def test_entry_card_shows_immutable_correction_history_with_actor_and_changes(client, db, book, posting):
    original = await service.post(db, book[0], posting("accountant-note"), "tester")
    corrected = await service.post(db, book[0], posting(
        "accountant-note", source_version=2, correction_of=original.id,
        amount="120.00", explanation="Corrected approved amount",
    ), "tester")
    await db.commit()
    base = f"/accounting/organizations/{book[0]}/entries"
    before = (await client.get(f"{base}/{original.id}")).json()
    after = (await client.get(f"{base}/{corrected.id}")).json()
    assert before["actor"] == after["actor"] == "tester"
    assert before["created_at"] and after["created_at"]
    assert before["corrections"] == [{
        "id": corrected.id, "source_version": 2, "actor": "tester",
        "created_at": after["created_at"], "posting_date": "2026-09-01",
    }]
    assert before["changes"] is None
    assert after["correction_of"] == original.id
    assert after["changes"]["posting_changed"] is True
    assert after["changes"]["before_lines"][0]["amount"] == "100.00"
    assert after["changes"]["after_lines"][0]["amount"] == "120.00"
    assert {item["field"] for item in after["changes"]["fields"]} == {"source_version", "explanation"}
    assert (await client.get(f"/accounting/organizations/999/entries/{corrected.id}")).status_code == 403


async def test_platform_accountant_requires_separate_book_access_grant(client, db, book):
    org_id = book[0]
    prefix = f"/accounting/organizations/{org_id}"
    db.add(User(username="accountant", full_name="Synthetic accountant", role="accountant", status="active"))
    await db.commit()
    client.test_app.dependency_overrides[get_current_user] = lambda: CurrentUser("accountant", ["accountant"])

    assert (await client.get(prefix + "/accounts?on=2026-09-01")).status_code == 403

    db.add(AccessGrant(organization_id=org_id, subject="accountant", role="reader"))
    await db.commit()
    assert (await client.get(prefix + "/accounts?on=2026-09-01")).status_code == 200
    assert (await client.post(prefix + "/accounts", json={
        "code": "76", "title": "Расчеты", "category": "asset", "valid_from": "2026-01-01",
        "cash": False, "normative_ref": "test",
    })).status_code == 403


async def test_preview_import_inbox_closing_and_reopening(client, db, book, posting, opening_package):
    prefix = f"/accounting/organizations/{book[0]}"
    batch = opening_package([posting("opening", "51", "80", opening=True)], batch="opening-1")
    assert (await client.post(prefix + "/imports/preview", json=batch)).status_code == 200
    result = await client.post(prefix + "/imports/confirm", json=batch)
    assert result.status_code == 200, result.text
    assert (await client.post(prefix + "/imports/confirm", json=batch)).json()["entry_ids"] == result.json()["entry_ids"]
    data = posting("event").model_dump(mode="json")
    assert (await client.post(prefix + "/preview", json=data)).status_code == 200
    row = await service.receive(db, book[0], "event-key", "2026-09", data)
    row_id = row.id
    assert (await service.receive(db, book[0], "event-key", "2026-09", data)).id == row_id
    with pytest.raises(service.AccountingError, match="conflict"):
        await service.receive(db, book[0], "event-key", "2026-10", data)
    await db.commit()
    assert len((await client.get(prefix + "/inbox")).json()) == 1
    assert (await client.post(prefix + f"/inbox/{row_id}/confirm")).status_code == 200
    assert (await client.get(prefix + "/inbox")).json() == []
    assert (await client.post(prefix + "/inbox/99999/confirm")).status_code == 422
    entries = await client.get(prefix + "/entries?start=2026-09-01&end=2026-09-30")
    assert len(entries.json()) == 2
    assert (await client.get(prefix + "/entries/99999")).status_code == 404
    periods = (await client.get(prefix + "/periods")).json()
    closing = dict(expected_generation=periods[0]["generation"],
                   evidence={k: "checked" for k in service.CLOSE_STEPS})
    assert (await client.post(prefix + "/periods/2026-13/close", json=closing)).status_code == 422
    assert (await client.post(prefix + "/periods/2026-09/close", json=closing)).status_code == 200
    assert (await client.post(prefix + "/periods/2026-09/close", json=closing)).status_code == 422
    report = await client.get(prefix + "/reports?start=2026-09-01&end=2026-09-30")
    assert report.json()["status"] == "closed_periods"
    assert (await client.get(prefix + "/reports?start=2026-09-01&end=2026-10-31")).json()["status"] == "preliminary"
    assert (await client.post(prefix + "/periods/2026-09/reopen", json={"reason": "Control correction"})).status_code == 200
    assert (await client.get(prefix + "/reports?start=2026-09-30&end=2026-09-01")).status_code == 422


async def test_report_pnl_uses_posted_income_and_net_expenses_for_the_period(client, db, book, posting):
    org_id = book[0]
    for source, debit, credit, amount in (
        ("sale", "62", "90.1", "1000.00"),
        ("cost", "90.4", "41", "600.00"),
        ("freight", "90.4", "60", "50.00"),
        ("freight-adjustment", "60", "90.4", "10.00"),
    ):
        await service.post(db, org_id, posting(source, debit, credit, amount), "tester")
    await service.post(db, org_id, posting("next-month-sale", "62", "90.1", "900.00",
                                           posting_date="2026-10-01"), "tester")
    await db.commit()

    url = f"/accounting/organizations/{org_id}/reports"
    report = await client.get(url, params={"start": "2026-09-01", "end": "2026-09-30"})
    assert report.status_code == 200, report.text
    assert report.json()["pnl"] == {"income": "1000.00", "expenses": "640.00", "profit": "360.00"}

    empty = await client.get(url, params={"start": "2026-08-01", "end": "2026-08-31"})
    assert empty.status_code == 200, empty.text
    assert empty.json()["pnl"] == {"income": "0.00", "expenses": "0.00", "profit": "0.00"}


async def test_closed_report_stays_preliminary_when_vat_evidence_is_unresolved(client, db, book, posting):
    prefix = f"/accounting/organizations/{book[0]}"
    db.add(Account(organization_id=book[0], code="18", title="Входной НДС", category="asset",
                   valid_from=date(2026, 1, 1), required_dimensions=[], currency_tracking=False,
                   quantity_tracking=False, cash=False, normative_ref="synthetic"))
    await db.flush()
    payload = posting("unregistered-vat", debit="18", credit="60", amount="10.00",
                      posting_date="2026-09-01", document_date="2026-09-01", operation_date="2026-09-01")
    await service.post(db, book[0], payload, "tester")
    await db.commit()
    periods = (await client.get(prefix + "/periods")).json()
    close = {"expected_generation": periods[0]["generation"],
             "evidence": {step: "Synthetic reviewed control" for step in service.CLOSE_STEPS}}
    assert (await client.post(prefix + "/periods/2026-09/close", json=close)).status_code == 200
    report = (await client.get(prefix + "/reports?start=2026-09-01&end=2026-09-30")).json()
    assert report["status"] == "preliminary"
    assert any(item["code"] == "input_vat_register" for item in report["review_items"])


async def test_fail_closed_policy_periods_and_sources(db, book, posting):
    with pytest.raises(service.AccountingError, match="not found"):
        await service.lock_organization(db, 99999)
    with pytest.raises(service.AccountingError, match="policy"):
        await service.post(db, book[0], posting(policy_id=99999), "tester")
    with pytest.raises(service.AccountingError, match="precede"):
        await service.post(db, book[0], posting(document_date="2026-10-01"), "tester")
    await service.post(db, book[0], posting(), "tester")
    with pytest.raises(service.AccountingError, match="latest"):
        await service.post(db, book[0], posting(source_version=2), "tester")
    with pytest.raises(service.AccountingError, match="reference"):
        await service.post(db, book[0], posting("correction", correction_of=99999), "tester")
    with pytest.raises(service.AccountingError, match="Opening"):
        await service.post(db, book[0], posting("opening", opening=True), "tester")
    with pytest.raises(service.AccountingError, match="changed"):
        await service.close_period(db, book[0], "2026-09", CloseInput(expected_generation=0, evidence={}), "tester")
    with pytest.raises(service.AccountingError, match="Evidence"):
        await service.close_period(db, book[0], "2026-09", CloseInput(expected_generation=1, evidence={}), "tester")
    await service.receive(db, book[0], "pending", "2026-09", posting("pending").model_dump(mode="json"))
    with pytest.raises(service.AccountingError, match="Unposted"):
        await service.close_period(db, book[0], "2026-09", CloseInput(
            expected_generation=1, evidence={k: "test" for k in service.CLOSE_STEPS}), "tester")
    await db.rollback()


async def test_analytics_and_tracking_validation(db, book, posting):
    db.add(Account(organization_id=book[0], code="10", title="Материалы", category="asset",
                   valid_from=date(2026, 1, 1), required_dimensions=["sku"], currency_tracking=False,
                   quantity_tracking=True, cash=False, normative_ref="test"))
    await db.flush()
    item = posting(debit="10").model_dump(mode="json")
    with pytest.raises(service.AccountingError, match="analytics"):
        await service.post(db, book[0], PostingInput.model_validate(item), "tester")
    item["lines"][0]["dimensions"] = {"sku": "test"}
    with pytest.raises(service.AccountingError, match="quantity"):
        await service.post(db, book[0], PostingInput.model_validate(item), "tester")
    item["lines"][0]["quantity"] = "1.25"
    await service.post(db, book[0], PostingInput.model_validate(item), "tester")


async def test_event_adapter_and_registration(db, book, posting):
    from modules.accounting import (
        additional_expense_auto_post,
        expense_routes,
        routes,
        shipment_auto_post,
        shipment_return_posting,
    )
    from modules.accounting.return_payout_approval import router as payout_router
    from modules.accounting.stock_issue_source import router as stock_issue_router
    from modules.accounting.supplier_expense_payment_plans import router as payment_plan_router

    bus = OutboxEventBus()
    config = SimpleNamespace(accounting_cost_review_time="", accounting_onec_cost_intake=False)
    core = Core(SimpleNamespace(config=config, event_bus=bus))
    module = get_module()
    assert isinstance(module, AccountingModule)
    module.register(core)
    assert [route.prefix for route in core.routers] == ["/accounting"] * 7
    assert [route.router for route in core.routers[:-1]] == [
        routes.router, shipment_return_posting.router, payout_router, payment_plan_router,
        expense_routes.router, stock_issue_router,
    ]
    assert [widget.key for widget in core.widgets] == ["accounting"]
    assert [item.reference.key for item in core.references] == ["accounting.chart"]
    assert len(core.tick_hooks) == 2
    recovery_events = {additional_expense_auto_post.REGISTRATION_EVENT, shipment_auto_post.EVENT_TYPE}
    assert recovery_events <= core.outbox_recovery_organization_event_types <= core.outbox_recovery_event_types
    shipment_router = core.routers[-1].router
    prefix = "/organizations/{org}/invoices/{document}/document-shipments"
    assert {(route.path.removeprefix(prefix), method) for route in shipment_router.routes
            if route.path.startswith(prefix) for method in route.methods} == {
        ("", "POST"), ("/preview", "POST"), ("/by-key/{key}", "GET"), ("/history", "POST"),
        ("/cargo", "GET"), ("/cargo/{key}/paper-blank-options", "GET"), ("/cargo/{key}/paper-preview", "GET"),
        ("/cargo/{key}/paper-preview", "POST"), ("/cargo/{key}/paper-print-handoff", "GET"),
        ("/cargo/{key}/paper-print-handoff", "POST"), ("/paper-waybill", "POST"),
        ("/paper-waybill/{registration_id}/cancel", "POST"), ("/paper-waybill/{registration_id}/route-events", "POST"),
        ("/paper-waybill/{registration_id}/route-events", "GET"),
        ("/paper-waybill/{registration_id}/route-events/{event_id}/print", "GET"),
        ("/electronic-waybill", "POST"), ("/electronic-waybill/{submission_id}/check", "POST"), ("/reconcile", "POST"),
    }
    ctx = SimpleNamespace(session=db)
    with pytest.raises(service.AccountingError, match="organization"):
        await bus.dispatch("accounting.posting.requested", {"organization_id": None}, ctx)
    await bus.dispatch("accounting.posting.requested", dict(organization_id=book[0], event_key="evt", month="2026-09",
                                                           posting=posting().model_dump(mode="json")), ctx)
    assert await db.scalar(select(Inbox.id)) is not None


async def test_chart_catalogue_is_read_only_and_does_not_certify_current_law(client):
    catalog = (await client.get("/accounting/catalog")).json()
    assert catalog["current_normative_verified"] is False
    assert catalog["chart_codes_verified"] is False
    assert catalog["version"] == "BY-MF50-official-2022-12-28-current-primary-review-required"
    assert catalog["current_revision_reference"] == "2022-12-28"
    assert catalog["verified_through"] == "2022-12-28 по доступному официальному PDF; редакция 2026 года требует первичной сверки"
    review = catalog["normative_review"]
    assert review["status"] == "official_source_through_2022_current_primary_review_required"
    assert review["checked_at"] == "2026-09-21"
    assert review["verified_through"] == "2022-12-28 по доступному официальному PDF; редакция 2026 года не подтверждена"
    assert review["source_access"] == "official_minfin_pdf_and_registry_record_access_limited"
    assert review["evidence"] == [{
        "document": "Постановление Минфина № 50",
        "url": "https://www.minfin.gov.by/upload/accounting/acts/postmf_290611_50.pdf",
        "source_kind": "official_pdf",
        "coverage": "Полный доступный PDF; перечень изменений заканчивается 28.12.2022. Он подтверждает только историческую транскрипцию справочника.",
        "full_text_verified": True,
    }]
    assert "полный текст последующего изменения № 126" in review["blocking_reasons"][1]
    amendments = catalog["known_amendments"]
    assert [(item["document"], item["impact_on_chart"], item["full_text_verified"]) for item in amendments] == [
        ("Постановление Минфина № 73", "unknown", False),
        ("Постановление Минфина № 126", "unknown", False),
    ]
    assert amendments[0]["source_kind"] == "non_primary_discovery"
    assert amendments[1]["chart_appendix_verified"] is False
    assert amendments[1]["source_kind"] == "official_registry_access_limited"
    assert amendments[1]["source_url"] == "https://etalonline.by/document/?regnum=W22544278"
    accounts = (await client.get("/accounting/catalog/accounts")).json()
    assert len(accounts) == len(catalog["accounts"])
    assert len({row["code"] for row in accounts}) == len(accounts)
    cost_subaccount = next(row for row in accounts if row["code"] == "90.4")
    assert cost_subaccount["parent"] == "90"
    assert cost_subaccount["normative_code"] == "90-4"
    assert next(row for row in accounts if row["code"] == "10.10")["normative_code"] == "10-10"
    assert next(row for row in accounts if row["code"] == "003")["normative_code"] == "003"
    assert next(row for row in accounts if row["code"] == "003")["off_balance"] is True
    assert (await client.post("/accounting/catalog/accounts", json={})).status_code == 405
