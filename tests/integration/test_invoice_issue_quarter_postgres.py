"""Accepted native invoice, physical issue, automatic posting, and quarter report path."""

from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import event, func, select, text

from core.domain.installation import PlatformInstallation
from core.domain.models import OutboxEvent, User
from core.runtime.deps import get_session
from modules.accounting import shipment_auto_post
from modules.accounting.models import (
    AccessGrant,
    Entry,
    FinancialQuarterCloseReceipt,
    Line,
    Organization,
    ShipmentAccountingReceipt,
)
from modules.hr.models import Employee
from modules.sales.models import ContractTemplate, Deal, DealDocument
from modules.wms.invoice_shipments import CargoConfirmation
from modules.wms.models import WarehouseDirectory, WarehouseEmployeeAccess
from tests.accounting.test_postgres import pg_factory  # noqa: F401
from tests.accounting.test_trade_settlement_report import bank
from tests.integration.test_invoice_issuance_postgres import issuance_pg  # noqa: F401
from tests.test_invoice_physical_shipments import counts as shipment_counts
from tests.test_invoice_physical_shipments import shipment_request


@pytest.mark.asyncio
async def test_mixed_warehouse_reconciliation_is_read_only_after_issue(issuance_pg):  # noqa: F811
    from tests.integration._invoice_issue_quarter import _actor, _preview, _slice, _world

    api, factory = issuance_pg
    world = await _world(api, factory, mode="wms")
    _actor(api, world, "wms")
    endpoint, identity, basis = await _preview(api, world, "wms")
    assert {row["mode"] for row in basis["origin_policy"]["warehouses"]} == {"receipt_bound_v1", "legacy"}
    strict = next(row for row in basis["lines"] if row["origin_mode"] == "receipt_bound_v1")
    legacy = next(row for row in basis["lines"] if row["origin_mode"] == "legacy")
    facts = {"version": identity["expected_version"], "content_sha256": identity["expected_content_sha256"]}
    command = shipment_request(facts, basis, [
        {"line_no": strict["line_no"], "warehouse": strict["warehouse"], "qty": "4.00",
         "origin_slices": [_slice(strict["reserved_origin_slices"][0], "4.00")]},
        {"line_no": legacy["line_no"], "warehouse": legacy["warehouse"], "qty": "1.00"},
    ])
    original = deepcopy(command)
    app = api._transport.app

    async def counts():
        async with factory() as session:
            return [*await shipment_counts(session), await session.scalar(select(func.count()).select_from(OutboxEvent))]

    async def reconcile():
        previous = app.dependency_overrides[get_session]
        statements, commits, rollbacks = [], [], []

        def capture(_conn, _cursor, sql, _parameters, _context, _many):
            statements.append(sql.lstrip().split(None, 1)[0].upper())

        def committed(_conn):
            commits.append(True)

        def rolled_back(_conn):
            rollbacks.append(True)

        async def observed_session():
            async with factory() as session:
                # The reconciliation may lock the organization row while reading the original act.
                connection = (await session.connection()).sync_connection
                event.listen(connection, "before_cursor_execute", capture)
                event.listen(connection, "commit", committed)
                event.listen(connection, "rollback", rolled_back)
                try:
                    yield session
                finally:
                    event.remove(connection, "before_cursor_execute", capture)
                    event.remove(connection, "commit", committed)
                    event.remove(connection, "rollback", rolled_back)

        app.dependency_overrides[get_session] = observed_session
        try:
            response = await api.post(endpoint + "/reconcile", json=command)
        finally:
            app.dependency_overrides[get_session] = previous
        assert "SELECT" in statements and set(statements) <= {"SELECT", "SHOW"}
        assert not commits and rollbacks
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "private, no-store"
        assert command == original
        return response.json()

    before = await counts()
    absent = await reconcile()
    assert absent["state"] == "not_observed"
    assert absent["source_key"] == command["source_key"]
    assert len(absent["command_digest"]) == 64
    assert await counts() == before

    issued = await api.post(endpoint, json=command)
    assert issued.status_code == 201, issued.text
    act = issued.json()
    assert act["request_hash"] == absent["command_digest"]
    after_issue = await counts()
    assert after_issue != before

    async with factory.begin() as session:
        installation = (await session.scalars(select(PlatformInstallation).where(
            PlatformInstallation.id == 1, PlatformInstallation.organization_id == world["ids"]["org"],
        ))).one()
        installation.revision += 1
    assert await counts() == after_issue

    found = await reconcile()
    assert found["state"] == "found"
    assert found["command_digest"] == act["request_hash"]
    assert found["act"] == act
    assert await counts() == after_issue
    replay = await api.post(endpoint, json=command)
    assert replay.status_code == 201 and replay.json() == act, replay.text
    assert await counts() == after_issue


@pytest.mark.asyncio
async def test_weighted_average_valuation_uses_pool_cost_and_keeps_later_shipment_lot(issuance_pg, monkeypatch):  # noqa: F811
    from modules.accounting.schemas import LineInput
    from tests.integration._invoice_issue_quarter import (
        _accepted_origin,
        _one_native_partial,
        _post_receipt_lot_costs,
        _q3_policy,
        _slice,
        _world,
        seed_shipment_accounts,
    )
    from tests.test_invoice_issuance import seed as seed_invoice

    api, factory = issuance_pg
    early_date, late_date = date(2026, 9, 1), date(2026, 9, 2)
    valid_until = (datetime.now(ZoneInfo("Europe/Minsk")).date() + timedelta(days=2)).isoformat()

    async def seed_valid_invoice(*args, **kwargs):
        seeded_ids, base = await seed_invoice(*args, **kwargs)
        return seeded_ids, {**base, "valid_until": valid_until}

    later = await _world(api, factory, mode="wms", arrival_date=late_date.isoformat(), purchase_net_amount="200.00",
                         seed_sale=seed_valid_invoice)
    ids = later["ids"]
    org = ids["org"]
    async with factory() as session:
        earlier_origin = await _accepted_origin(
            api, session, ids, "10.00", arrival_date=early_date.isoformat(), net_amount="100.00", wms_enabled=True,
            source_dates=(early_date.isoformat(), early_date.isoformat()),
        )
    await seed_shipment_accounts(factory, org)
    policy_id = await _q3_policy(api, factory, org, inventory_method="weighted_average")
    early_lots = await _post_receipt_lot_costs(api, factory, org, policy_id,
                                             [{"ids": ids, "origin": earlier_origin}], on=early_date)
    late_lots = await _post_receipt_lot_costs(api, factory, org, policy_id, [later], on=late_date)
    earlier_lot = early_lots[earlier_origin["receipt_line_id"]]
    later_lot = late_lots[later["origin"]["receipt_line_id"]]
    assert earlier_lot != later_lot

    deal = ids["deal"]
    async with factory.begin() as session:
        (await session.get(Deal, deal)).counterparty_id = ids["buyer"]
        session.add(ContractTemplate(code="weighted-shipment", name="Synthetic weighted shipment contract",
                                     body="<p>{{number}}</p><p>{{items}}</p><p>{{total}}</p>"))
    contract = await api.post(f"/sales/deals/{deal}/contract", json={
        "template_code": "weighted-shipment", "contract_date": early_date.isoformat(),
        "contract_invoice": {"document_id": later["document_id"], "version": later["identity"]["expected_version"]},
    })
    assert contract.status_code == 201, contract.text
    approved = await api.post(f"/sales/documents/{contract.json()['id']}/decide", json={"approved": True})
    assert approved.status_code == 200, approved.text
    package = await api.post(f"/sales/deals/{deal}/send-package")
    assert package.status_code == 200 and package.json()["invoice_id"] == later["document_id"], package.text

    endpoint, command = await _one_native_partial(api, later, "4.00")
    command["operation_date"] = "2026-09-03"
    assert command["lines"][0]["origin_slices"] == [_slice(later["origin"], "4.00")]
    issued = await api.post(endpoint, json=command)
    assert issued.status_code == 201, issued.text

    async def ledger_state():
        async with factory() as session:
            entries = await session.scalar(select(func.count()).select_from(Entry).where(Entry.organization_id == org))
            receipts = await session.scalar(select(func.count()).select_from(ShipmentAccountingReceipt).where(
                ShipmentAccountingReceipt.organization_id == org,
            ))
            return entries, receipts

    before = await ledger_state()
    url = f"/accounting/organizations/{org}/shipments/{command['source_key']}/source-valuation"
    preview = await api.get(url)
    assert preview.status_code == 200 and preview.headers["cache-control"] == "private, no-store", preview.text
    report = preview.json()
    assert report["act_id"] == issued.json()["act_id"]
    cost = report["cost_basis"]
    assert (cost["status"], cost["code"], cost["method"], cost["total_byn"]) == (
        "preview", "weighted_average_preview", "weighted_average", "60.00",
    )
    pool, = cost["pools"]
    assert (pool["pool_quantity"], pool["pool_value_byn"], pool["quantity"]) == ("20.000000", "300.00", "4.000000")
    lot, = pool["lots"]
    assert (lot["lot"], lot["quantity"], lot["amount_byn"]) == (later_lot, "4", "60.00")
    plan = cost["posting_plan"]
    assert plan["posted"] is False and plan["confirmation_available"] is False
    evidence, = plan["costs"]
    assert evidence["inventory_layers"] == [lot]
    assert evidence["warehouse_sources"][0]["receipt_line_id"] == later["origin"]["receipt_line_id"]
    assert plan["mapping"][0]["cost_byn"] == "60.00"
    entries = [line for page in plan["postings"] for line in page["posting"]["lines"]]
    credit, = [line for line in entries if line["account"] == "41.2" and line["side"] == "credit"]
    expense, = [line for line in entries if line["account"] == "90.4" and line["side"] == "debit"]
    assert (Decimal(credit["quantity"]), credit["dimensions"]["lot"]) == (Decimal("4"), later_lot)
    assert Decimal(credit["amount"]) == Decimal(expense["amount"]) == Decimal("60.00")
    assert (await api.get(url)).json() == report
    assert await ledger_state() == before and before[1] == 0

    async def invalid_ledger_analytics(*args):
        LineInput(account="62", side="debit", amount="1", dimensions={"counterparty": "А" * 201})

    with monkeypatch.context() as patch:
        patch.setattr(shipment_auto_post, "prepare_weighted_preview", invalid_ledger_analytics)
        unavailable = await api.get(url)
    assert unavailable.status_code == 200 and unavailable.json()["cost_basis"]["total_byn"] == "60.00"
    assert unavailable.json()["cost_basis"]["posting_plan_code"] == "weighted_average_posting_plan_unverified"
    assert "posting_plan" not in unavailable.json()["cost_basis"]

    earlier_endpoint, earlier_command = await _one_native_partial(api, later, "1.00")
    earlier_command["operation_date"] = late_date.isoformat()
    earlier_issued = await api.post(earlier_endpoint, json=earlier_command)
    assert earlier_issued.status_code == 201, earlier_issued.text
    held = await api.get(url)
    assert held.status_code == 200 and held.json()["cost_basis"] == {
        "status": "blocked", "code": "earlier_shipment_pending",
    }, held.text
    assert await ledger_state() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("method, cogs, gross_profit", [
    ("specific", "80.00", "360.00"),
    ("weighted_average", "60.00", "380.00"),
])
async def test_second_invoice_waybill_to_quarter_close_preserves_first_reserve(issuance_pg, method, cogs, gross_profit):  # noqa: F811
    import runpy

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy.exc import DBAPIError

    from modules.sales.accounting_ownership import DealOwnership
    from modules.sales.client_document_register import DealClientBinding, preview_snapshot
    from tests.integration._invoice_issue_quarter import (
        _accepted_origin,
        _actor,
        _cargo_issue_payload,
        _issued_snapshot,
        _one_native_partial,
        _post_receipt_lot_costs,
        _preview,
        _q3_policy,
        _slice,
        _world,
        seed_shipment_accounts,
    )
    from tests.test_catalog_invoice_issuance import _catalog_body, _publish_catalog_price
    from tests.test_invoice_issuance import command as invoice_command
    from tests.test_invoice_issuance import create as issue_invoice
    from tests.test_invoice_issuance import seed as seed_invoice

    api, factory = issuance_pg
    arrival = date(2026, 9, 2)
    day = "2026-09-03"
    today = datetime.now(ZoneInfo("Europe/Minsk")).date()
    valid_until = (today + timedelta(days=2)).isoformat()

    async def seed_valid_invoice(*args, **kwargs):
        seeded_ids, base = await seed_invoice(*args, **kwargs)
        return seeded_ids, {**base, "valid_until": valid_until}

    first = await _world(api, factory, mode="wms", accountant=True, arrival_date=arrival.isoformat(),
                         seed_sale=seed_valid_invoice)
    ids = first["ids"]
    org, deal, first_id = ids["org"], ids["deal"], first["document_id"]
    first_original = await _issued_snapshot(factory, first)
    old_endpoint, _, first_reserve = await _preview(api, first, "wms")
    async with factory() as session:
        origin = await _accepted_origin(
            api, session, ids, "10.00", arrival_date=arrival.isoformat(), net_amount="200.00", wms_enabled=True,
        )
        price = await _publish_catalog_price(session, ids, gross_unit="132.00")
        buyer = await session.get(Deal, deal)
        buyer.counterparty_id = ids["buyer"]
        session.add(ContractTemplate(code="second-invoice", name="Synthetic second invoice contract",
            body="<p>{{number}}</p><p>{{items}}</p><p>{{total}}</p>"))
        await session.commit()
        added = await api.post(f"/sales/deals/{deal}/items", json={
            "sku_id": ids["sku"], "qty": "4.00", "request_key": str(uuid4()),
            "catalog_context": {"organization_id": org, "installation_revision": 1},
            "catalog_price_selection": {"version_id": price.id, "content_digest": price.content_digest,
                                        "currency": "BYN", "selected_on": "2026-09-01"},
        })
        assert added.status_code == 201, added.text
        item_id = added.json()["id"]
        base = _catalog_body({**first["base"], "pricing": [{"item_id": item_id}], "additional": True}, price)
    issue, _ = await invoice_command(api, ids, base, key="second-shipment-invoice")
    issue["allocations"] = [{
        "line_no": 1, "warehouse": origin["warehouse_name"], "qty": "4.00",
        "origin_slices": [_slice(origin, "4.00")],
    }]
    created = await issue_invoice(api, ids, issue)
    assert created.status_code == 201, created.text
    issued = created.json()
    second_id = issued["document"]["id"]
    identity = {"expected_version": issued["document_version"], "expected_content_sha256": issued["content_sha256"]}
    second = {**first, "document_id": second_id, "identity": identity, "origin": origin}
    contract_date = "2026-09-01"
    prepared_contract = await api.post(f"/sales/deals/{deal}/contract", json={
        "template_code": "second-invoice", "contract_date": contract_date,
        "contract_invoice": {"document_id": second_id, "version": identity["expected_version"]},
    })
    assert prepared_contract.status_code == 201, prepared_contract.text
    contract = prepared_contract.json()
    contract_id = contract["id"]
    approval = await api.post(f"/sales/documents/{contract_id}/decide", json={"approved": True})
    assert approval.status_code == 200, approval.text
    async with factory() as session:
        saved_contract = await session.get(DealDocument, contract_id)
        assert saved_contract.contract_date == contract_date
        assert saved_contract.snapshot_json["invoice_basis"] == {
            "document_id": second_id, "version": identity["expected_version"],
        }
        assert saved_contract.amount == Decimal("528.00")
    package_url = f"/sales/deals/{deal}/send-package"
    incorrect_pair = await api.post(package_url, json={"invoice_id": first_id, "contract_id": contract_id})
    assert incorrect_pair.status_code == 409, incorrect_pair.text
    # The existing Kanban action sends no choice of invoice or contract.
    prepared = await api.post(package_url)
    assert prepared.status_code == 200, prepared.text
    package = prepared.json()
    assert (package["invoice_id"], package["contract_id"], package["sent"]) == (second_id, contract_id, False)
    assert package["invoice_number"] == issued["document"]["number"]
    assert package["contract_number"] == contract["number"]
    assert (await api.post(package_url)).json() == package
    saved_package = await api.get(package["render_url"])
    assert saved_package.status_code == 200, saved_package.text
    assert package["invoice_number"] in saved_package.text and package["contract_number"] in saved_package.text
    await seed_shipment_accounts(factory, org)
    policy = await _q3_policy(api, factory, org, auto_shipments=True, buyer_receipts=True, inventory_method=method)
    from modules.accounting.models import Account

    bank_provider = "synthetic-q3-buyer-bank"
    bank_external_account = "q3-buyer-current-account"
    async with factory() as session:
        cash_account = await session.scalar(select(Account).where(
            Account.organization_id == org, Account.code == "51",
        ))
        assert cash_account is not None and cash_account.cash
        cash_account_id = cash_account.id
    mapping = await api.post(f"/accounting/organizations/{org}/bank-account-mappings", json={
        "provider": bank_provider, "external_account": bank_external_account, "currency": "BYN",
        "valid_from": "2026-07-01", "ledger_account_id": cash_account_id, "dimensions": {},
        "evidence": "Synthetic trusted buyer bank mapping for the quarter acceptance path",
    })
    assert mapping.status_code == 201, mapping.text
    policies = await api.get(f"/accounting/organizations/{org}/policies")
    assert policies.status_code == 200, policies.text
    approved_policy = next(row for row in policies.json() if row["id"] == policy)
    for field in ("id", "organization_id", "approved_by"):
        approved_policy.pop(field)
    approved_policy.update(
        effective_from="2026-09-01", reference="Synthetic Q3 trusted BYN buyer statement policy",
        document_posting={
            **approved_policy["document_posting"],
            "trusted_byn_statement_mapping_ids": [mapping.json()["mapping_id"]],
        },
    )
    trusted_policy = await api.post(f"/accounting/organizations/{org}/policies", json=approved_policy)
    assert trusted_policy.status_code == 201, trusted_policy.text
    policy = trusted_policy.json()["id"]
    posted_lots = await _post_receipt_lot_costs(api, factory, org, policy, [first, second], on=arrival)

    endpoint, shipment = await _one_native_partial(api, second)
    assert shipment["lines"][0]["origin_slices"] == [_slice(origin, "4.00")]
    shipment["operation_date"] = day
    preview = await api.post(endpoint + "/cargo-preview", json=shipment)
    assert preview.status_code == 200, preview.text
    cargo = await api.post(endpoint + "/cargo-confirm", json={
        "shipment": shipment, "request_key": str(uuid4()), "expected_revision": 0,
        "expected_cargo_digest": preview.json()["cargo_digest"], "gross_mass_kg": "12.550", "places": 2,
    })
    assert cargo.status_code == 201, cargo.text
    book = f"/accounting/organizations/{org}"
    accounting_endpoint = endpoint.replace("/wms/", "/accounting/", 1).replace("/physical-shipments", "/document-shipments")
    registration_url = accounting_endpoint + "/paper-waybill"
    cargo_url = f"{endpoint}/cargo/{shipment['source_key']}"
    print_url = f"{accounting_endpoint}/cargo/{shipment['source_key']}/paper-preview"
    handoff_office = print_url.removesuffix("/paper-preview") + "/paper-print-handoff"
    handoff_stock = cargo_url + "/paper-print-handoff"
    async with factory.begin() as session:
        blank_owner = (await session.get(Organization, org)).unp
        warehouse_id = await session.scalar(select(WarehouseDirectory.id).where(
            WarehouseDirectory.organization_id == org, WarehouseDirectory.name == origin["warehouse_name"],
        ))
        office = User(username="q395-office-" + uuid4().hex[:8], full_name="Учебный офис-менеджер",
                      role="assistant", status="active")
        session.add(office)
        stock_headers = {}
        printer_id = None
        for role, name, can_ship in (
            ("printer", "Учебный сотрудник печати", False),
            ("shipper", "Учебный кладовщик", True),
        ):
            employee = Employee(full_name=name, status="active")
            session.add(employee)
            await session.flush()
            account = User(username=f"q395-{role}-" + uuid4().hex[:8], full_name=name, role="warehouse",
                           status="active", employee_id=employee.id)
            session.add_all([
                account, AccessGrant(organization_id=org, subject=account.username, role="reader"),
                WarehouseEmployeeAccess(warehouse_id=warehouse_id, employee_id=employee.id, can_read=True,
                                        can_ship=can_ship),
            ])
            await session.flush()
            stock_headers[role] = {"X-User": account.username, "X-User-Roles": "warehouse"}
            if not can_ship:
                printer_id = account.id
        office_id = office.id
        office_headers = {"X-User": office.username, "X-User-Roles": "assistant"}
    assert printer_id is not None
    office_appointment = await api.put(f"{book}/paper-waybill-operators/{office_id}", json={
        "expected_revision": 0, "appointed": True, "request_key": str(uuid4()),
    })
    assert office_appointment.status_code == 200 and office_appointment.json()["appointed"], office_appointment.text
    blank = {"kind": "ttn", "series": "AB", "number": "000134", "document_date": day}
    checked = await api.post(f"{book}/paper-waybill-blank-checks", json={
        **blank,
        "owner_unp": blank_owner, "result": "confirmed", "request_key": str(uuid4()),
        "source_reference": "Synthetic blank check for the second invoice",
    }, headers=office_headers)
    assert checked.status_code == 201, checked.text
    original_cargo = cargo.json()
    before_packaging = await _issued_snapshot(factory, second)
    async with factory() as session:
        before_stock = await shipment_counts(session)
        before_entries = await session.scalar(select(func.count()).select_from(Entry))
    preparation = await api.get(endpoint + "/cargo-preparation", headers=stock_headers["shipper"])
    assert preparation.status_code == 200, preparation.text
    assert preparation.json()["open_cargo"] == [{
        "confirmation_id": original_cargo["confirmation_id"], "source_key": shipment["source_key"],
        "revision": 1, "packaging": {"gross_mass_kg": "12.550", "places": 2},
    }]
    ready = await api.get(cargo_url, headers=stock_headers["shipper"])
    assert ready.status_code == 200 and ready.json()["may_correct_packaging"], ready.text
    printer_view = await api.get(cargo_url, headers=stock_headers["printer"])
    assert printer_view.status_code == 200 and not printer_view.json()["may_correct_packaging"], printer_view.text
    correction = {
        "confirmation_id": original_cargo["confirmation_id"], "confirmation_digest": original_cargo["digest"],
        "execution_context": ready.json()["execution_context"], "request_key": str(uuid4()),
        "gross_mass_kg": "13.250", "places": 3, "correction_reason": "Повторное взвешивание",
    }
    correction_url = cargo_url + "/packaging"
    denied = await api.post(correction_url, headers=stock_headers["printer"], json={
        **correction, "request_key": str(uuid4()), "execution_context": printer_view.json()["execution_context"],
    })
    assert denied.status_code == 403, denied.text

    written = await api.post(correction_url, json=correction, headers=stock_headers["shipper"])
    assert written.status_code == 201, written.text
    revised = written.json()
    recovered = await api.get(cargo_url, headers=stock_headers["shipper"])
    assert recovered.status_code == 200 and recovered.json()["request_key"] == correction["request_key"], recovered.text
    assert recovered.json()["state"] == "needs_document" and not recovered.json()["may_issue"]
    repeated = await api.post(correction_url, json=correction, headers=stock_headers["shipper"])
    assert repeated.status_code == 201 and repeated.json() == revised, repeated.text
    stale = await api.post(correction_url, json={**correction, "request_key": str(uuid4())}, headers=stock_headers["shipper"])
    assert stale.status_code == 409 and stale.json()["detail"] == "cargo_confirmation_revision_changed", stale.text
    assert revised["revision"] == 2 and revised["previous_digest"] == original_cargo["digest"]
    assert revised["cargo"] == original_cargo["cargo"] and revised["digest"] != original_cargo["digest"]
    assert revised["packaging"] == {"gross_mass_kg": "13.250", "places": 3}
    reviewed = await api.get(accounting_endpoint + "/cargo", params={**identity, "source_key": shipment["source_key"]},
                             headers={"X-User": second["accountant_username"], "X-User-Roles": "accountant"})
    assert reviewed.status_code == 200, reviewed.text
    reviewed_cargo, = reviewed.json()["items"]
    for view in (recovered.json(), reviewed_cargo):
        assert view["state"] == "needs_document"
        assert all(view[field] == revised[field] for field in ("confirmation_id", "digest", "revision", "packaging"))
    async with factory() as session:
        assert await shipment_counts(session) == before_stock
        assert await session.scalar(select(func.count()).select_from(Entry)) == before_entries
        assert await session.scalar(select(func.count()).select_from(CargoConfirmation).where(
            CargoConfirmation.organization_id == org, CargoConfirmation.document_id == second_id,
            CargoConfirmation.source_key == shipment["source_key"],
        )) == 2
    assert await _issued_snapshot(factory, second) == before_packaging
    confirmation = {"confirmation_id": revised["confirmation_id"], "confirmation_digest": revised["digest"]}
    transport = {"vehicle": "Учебный фургон", "driver": "Учебный водитель", "carrier": "Учебный перевозчик",
                 "trip": "УЧ-134", "loading": "Учебный склад", "destination": "Склад покупателя"}
    dispatch = await api.post(handoff_office, json={
        **confirmation, "expected_revision": 0, "request_key": str(uuid4()),
        "selection": {"assignee_id": printer_id, "layout": "appendix", "draft": {**transport, "blank": blank}},
    }, headers=office_headers)
    assert dispatch.status_code == 200 and dispatch.json()["state"] == "ready", dispatch.text
    current = await api.get(handoff_stock, headers=stock_headers["printer"])
    assert current.status_code == 200 and current.json() == {
        "revision": dispatch.json()["revision"], "layout": "appendix", "kind": "ttn", "series": "AB", "number": "000134",
    }, current.text
    assert (await api.get(handoff_stock, headers=stock_headers["shipper"])).status_code == 404
    handoff_copy = await api.get(f"{handoff_stock}/{current.json()['revision']}", headers=stock_headers["printer"])
    assert handoff_copy.status_code == 200, handoff_copy.text
    assert "AB 000134" in handoff_copy.text and "528,00" in handoff_copy.text and contract["number"] in handoff_copy.text

    registered = await api.post(registration_url, json={
        **identity, "source_key": shipment["source_key"], "request_key": str(uuid4()),
        "cargo_confirmation_id": confirmation["confirmation_id"],
        "expected_cargo_confirmation_digest": confirmation["confirmation_digest"], "kind": "ttn",
        "series": blank["series"], "number": blank["number"], "registered_date": day, "transport": transport,
        "signed_original_reference": "Synthetic original for the second invoice",
    }, headers=office_headers)
    assert registered.status_code == 201 and registered.json()["actor"] == office_headers["X-User"], registered.text
    paper = registered.json()
    basis = paper["snapshot"]["contract_basis"]
    assert (basis["status"], basis["contract_id"], basis["contract_date"]) == ("verified", contract_id, contract_date)
    assert paper["snapshot"]["goods_amounts"]["totals"] == {
        "gross": "528.00", "net": "440.00", "tax": "88.00",
    }
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(ShipmentAccountingReceipt)) == 0
        assert await session.scalar(text(
            "SELECT count(*) FROM wms.physical_shipment_act WHERE document_id = :invoice"
        ), {"invoice": second_id}) == 0
    shipment["paper_waybill"] = {
        "registration_id": paper["registration_id"], "digest": paper["digest"],
    }
    _actor(api, second, "wms")
    wrong = await api.post(old_endpoint, json=shipment)
    assert wrong.status_code == 409, wrong.text
    issuing = await api.get(cargo_url, headers=stock_headers["shipper"])
    assert issuing.status_code == 200 and issuing.json()["may_issue"], issuing.text
    denied_issue = await api.get(cargo_url, headers=stock_headers["printer"])
    assert denied_issue.status_code == 200 and not denied_issue.json()["may_issue"], denied_issue.text
    issue_payload = _cargo_issue_payload(issuing.json())
    issue_result = await api.post(cargo_url + "/issue", json=issue_payload, headers=stock_headers["shipper"])
    assert issue_result.status_code == 201 and issue_result.json()["state"] == "issued", issue_result.text
    repeated = await api.post(cargo_url + "/issue", json=issue_payload, headers=stock_headers["shipper"])
    assert repeated.status_code == 200 and repeated.json() == issue_result.json()
    act = await api.get(f"{endpoint}/by-key/{shipment['source_key']}", headers=stock_headers["shipper"])
    assert act.status_code == 200 and act.json()["act_id"] == issue_result.json()["act_id"], act.text
    assert act.json()["snapshot"]["document_id"] == second_id
    assert act.json()["snapshot"]["actor"] == stock_headers["shipper"]["X-User"]
    assert await _issued_snapshot(factory, first) == first_original
    _, _, retained = await _preview(api, first, "wms")
    assert retained["reservation_digest"] == first_reserve["reservation_digest"]
    assert retained["remaining_digest"] == first_reserve["remaining_digest"]

    async with factory() as session:
        # Registration-backed issue must commit the act and posting together.
        saved, = (await session.scalars(select(ShipmentAccountingReceipt))).all()
        assert saved.actor == shipment_auto_post.ACTOR and saved.act_digest == act.json()["digest"]
        assert saved.command["recognition_basis"] == f"sales:package:{package['package_id']}"
        assert saved.snapshot["commercial"] == [
            {"line_no": 1, "net_byn": "440.00", "vat_byn": "88.00", "gross_byn": "528.00"},
        ]
        lines = (await session.scalars(select(Line).where(Line.entry_id == saved.anchor_entry_id))).all()
        inventory_credit, = [line for line in lines if line.account_code == "41.2" and line.side == "credit"]
        assert inventory_credit.dimensions["lot"] == posted_lots[origin["receipt_line_id"]]
        assert (inventory_credit.quantity, inventory_credit.amount) == (Decimal("4"), Decimal(cogs))
        cost, = saved.snapshot["costs"]
        assert cost["method"] == method
        if method == "weighted_average":
            assert (cost["book_quantity"], cost["book_value_byn"]) == ("20.000000", "300.00")
            physical_source, = cost["warehouse_sources"]
            assert physical_source["receipt_line_id"] == origin["receipt_line_id"]
            assert physical_source["source_movement_id"] == origin["source_movement_id"]
        receivable, = [line for line in lines if line.account_code == "62"]
        assert receivable.dimensions["settlement_document"] == f"sales:document:{second_id}"
        assert receivable.dimensions["contract"] == contract["number"]
        assert receivable.dimensions["contract_id"] == str(contract_id)
        settlement_dimensions = dict(receivable.dimensions)
        assert sum(line.amount for line in lines if line.side == "debit") == sum(
            line.amount for line in lines if line.side == "credit"
        )
        assert await session.scalar(text(
            "SELECT count(*) FROM wms.physical_shipment_act WHERE document_id = :invoice"
        ), {"invoice": first_id}) == 0
        entry_id = saved.anchor_entry_id
    core = api._transport.app.state.core
    assert await core.event_bus.relay_pending(factory, core.services, event_types=[shipment_auto_post.EVENT_TYPE]) == 1
    async with factory() as session:
        assert (await session.scalars(select(ShipmentAccountingReceipt.anchor_entry_id))).all() == [entry_id]
    profit = await api.get(f"/accounting/organizations/{org}/reports/shipment-profit",
        params={"start": day, "end": day, "deal_id": deal})
    assert profit.status_code == 200, profit.text
    row, = profit.json()["rows"]
    assert row["entry_id"] == entry_id and row["physical_act_id"] == act.json()["act_id"]
    assert (row["revenue_net_byn"], row["cogs_byn"], row["gross_profit_byn"]) == ("440.00", cogs, gross_profit)

    from modules.accounting.models import BankImportReceipt
    from modules.sales.invoice_settlements import InvoiceSettlement

    invoice_snapshot = await _issued_snapshot(factory, second)
    statement_line = {
        "provider": bank_provider, "account_code": bank_external_account,
        "external_id": f"q3-buyer-receipt-{uuid4()}", "direction": "receipt", "operation_date": day,
        "amount": "60.00", "currency": "BYN", "counterparty_name": invoice_snapshot["buyer"]["name"],
        "counterparty_identifier": invoice_snapshot["buyer"]["unp"],
        "purpose": f"Invoice {issued['document']['number']} от "
                   f"{date.fromisoformat(invoice_snapshot['document_date']).strftime('%d.%m.%Y')}",
        "source_kind": "file", "source_reference": "synthetic-q3-buyer-statement.csv",
    }
    statement_url = f"/accounting/organizations/{org}/bank-statement/sources"
    before_intake = await api.post(statement_url, json={
        "line": statement_line, "evidence": "Synthetic exact-reference BYN buyer statement row",
    })
    assert before_intake.status_code == 201, before_intake.text
    intake = before_intake.json()
    automatic_result = intake["automatic_result"]
    assert (automatic_result["status"], automatic_result["automatic"]) == ("allocated", True)
    statement_id, bank_entry_id = intake["source_transaction_id"], automatic_result["entry_id"]

    async with factory() as session:
        imported_receipt = await session.scalar(select(BankImportReceipt).where(
            BankImportReceipt.organization_id == org,
            BankImportReceipt.source_transaction_id == statement_id,
        ))
        allocation = await session.scalar(select(InvoiceSettlement).where(
            InvoiceSettlement.organization_id == org,
            InvoiceSettlement.source_key == f"bank-byn-source:{statement_id}",
        ))
        assert imported_receipt is not None and imported_receipt.entry_id == bank_entry_id
        assert imported_receipt.amount == Decimal("60.00")
        assert allocation is not None and allocation.document_id == second_id
        assert allocation.bank_entry_id == bank_entry_id and allocation.amount == Decimal("60.00")
        assert await session.scalar(select(func.count(BankImportReceipt.entry_id)).where(
            BankImportReceipt.organization_id == org,
        )) == 1
        assert await session.scalar(select(func.count(InvoiceSettlement.id)).where(
            InvoiceSettlement.organization_id == org,
        )) == 1

    duplicate_intake = await api.post(statement_url, json={
        "line": statement_line, "evidence": "Synthetic exact-reference BYN buyer statement row",
    })
    assert duplicate_intake.status_code == 201, duplicate_intake.text
    assert duplicate_intake.json()["source_transaction_id"] == statement_id
    assert duplicate_intake.json()["automatic_result"] == automatic_result
    payment_summary = await api.get(f"/sales/organizations/{org}/invoices/{second_id}/payment-summary")
    assert payment_summary.status_code == 200 and payment_summary.json()["net_received"] == "60.00"
    receivable = await api.get(f"/sales/organizations/{org}/invoices/{second_id}/posted-receivable")
    assert receivable.status_code == 200 and receivable.json()["amount"] == "468.00", receivable.text

    ambiguous_line = {
        **statement_line, "external_id": f"q3-ambiguous-buyer-receipt-{uuid4()}",
        "operation_date": "2026-10-01", "amount": "1.00",
        "purpose": f"Invoice {first_original['number']}; Invoice {issued['document']['number']}",
    }
    async with factory() as session:
        entries_before_ambiguous = await session.scalar(select(func.count(Entry.id)).where(
            Entry.organization_id == org,
        ))
    ambiguous = await api.post(statement_url, json={
        "line": ambiguous_line, "evidence": "Synthetic statement row mentioning two issued invoices",
    })
    assert ambiguous.status_code == 201, ambiguous.text
    assert ambiguous.json()["automatic_result"]["status"] == "review"
    assert "entry_id" not in ambiguous.json()["automatic_result"]
    async with factory() as session:
        assert await session.scalar(select(func.count(BankImportReceipt.entry_id)).where(
            BankImportReceipt.organization_id == org,
        )) == 1
        assert await session.scalar(select(func.count(InvoiceSettlement.id)).where(
            InvoiceSettlement.organization_id == org,
        )) == 1
        assert await session.scalar(select(func.count(Entry.id)).where(
            Entry.organization_id == org,
        )) == entries_before_ambiguous

    payment = await bank(api, (org, policy), f"sales:document:{second_id}", source="second-invoice-receipt",
        day=day, amount="264.00", dimensions=settlement_dimensions)
    sale = f"/sales/organizations/{org}/invoices"
    allocated = await api.post(f"{sale}/{second_id}/settlements", json={
        "bank_entry_id": payment, "source_key": "second-invoice-receipt",
        "amount": "264.00", "evidence": "Synthetic payment for the second shipment",
    })
    assert allocated.status_code == 201, allocated.text
    for document_id, net_received in ((first_id, "0.00"), (second_id, "324.00")):
        summary = await api.get(f"{sale}/{document_id}/payment-summary")
        assert summary.status_code == 200, summary.text
        assert summary.json()["net_received"] == net_received

    invoice_original_url = f"/sales/organizations/{org}/deals/{deal}/documents/{second_id}/original"
    invoice_original = await api.get(invoice_original_url)
    assert invoice_original.status_code == 200, invoice_original.text
    assert invoice_original.headers["etag"] == f'"{identity["expected_content_sha256"]}"'
    print_identity = {
        "kind": "ttn", **confirmation,
        "registration_id": paper["registration_id"], "registration_digest": paper["digest"],
    }
    _actor(api, second, "document")
    before_close_sheet = await api.get(print_url, params=print_identity)
    assert before_close_sheet.status_code == 200, before_close_sheet.text
    assert "AB 000134" in before_close_sheet.text and "528,00" in before_close_sheet.text
    assert contract["number"] in before_close_sheet.text
    _actor(api, second, "wms")

    quarter = f"/accounting/organizations/{org}/quarters/2026-Q3/financial-closing"
    query = {"automatic_evidence": True}
    missing_vat = await api.get(quarter + "-readiness", params=query)
    assert missing_vat.status_code == 200 and missing_vat.json()["status"] == "blocked", missing_vat.text
    september = missing_vat.json()["months"][2]
    assert [issue["code"] for issue in september["automatic_issues"]] == ["output_vat_register"]
    assert september["source_document"] == {
        "kind": "output_vat_register", "month": "2026-09",
        "detail_path": f"/accounting/organizations/{org}/output-vat-lines?start=2026-09-01&end=2026-09-30&review=unregistered",
    }
    missing_lines = await api.get(september["source_document"]["detail_path"])
    assert missing_lines.status_code == 200, missing_lines.text
    vat_line, = missing_lines.json()["rows"]
    assert (vat_line["entry_id"], vat_line["amount"], vat_line["register_id"]) == (entry_id, "88.00", None)
    vat_endpoint = f"/accounting/organizations/{org}/output-vat-register"
    vat_command = {
        "request_key": str(uuid4()), "entry_id": vat_line["entry_id"], "line_id": vat_line["line_id"],
        "expected_entry_digest": vat_line["entry_digest"], "tax_period": "2026-09",
        "invoice_reference": issued["document"]["number"], "tax_treatment": "standard",
        "eschf_status": "provided", "eschf_identifier": "SYNTHETIC-SALE-Q3",
        "treatment_basis": "Synthetic rate evidence from the issued invoice",
        "evidence": "Teaching record for the exact posted invoice, without external submission",
    }
    vat_pending = {**vat_command, "eschf_status": "pending", "eschf_identifier": None}
    principal = {"X-Expected-Principal": api.headers["X-User"]}
    vat_review = await api.post(vat_endpoint + "/preview", json=vat_pending)
    assert vat_review.status_code == 200, vat_review.text
    pending = await api.post(vat_endpoint + "/confirm",
        json={**vat_pending, "digest": vat_review.json()["digest"]}, headers=principal)
    assert pending.status_code == 201, pending.text
    pending_readiness = await api.get(quarter + "-readiness", params=query)
    assert pending_readiness.status_code == 200 and pending_readiness.json()["status"] == "blocked"
    september = pending_readiness.json()["months"][2]
    assert [issue["code"] for issue in september["automatic_issues"]] == ["output_vat_evidence"]
    assert september["source_document"]["kind"] == "output_vat_evidence"
    pending_lines = await api.get(september["source_document"]["detail_path"])
    pending_line, = pending_lines.json()["rows"]
    assert pending_line["register_id"] == pending.json()["id"] and pending_line["register_needs_evidence"]
    assert (pending_line["register_invoice_reference"], pending_line["register_treatment_basis"],
            pending_line["register_export_evidence"]) == (
        vat_pending["invoice_reference"], vat_pending["treatment_basis"], None,
    )

    vat_command.update(request_key=str(uuid4()), finalizes_id=pending.json()["id"])
    changed_treatment = await api.post(vat_endpoint + "/preview", json={**vat_command, "tax_treatment": "exempt"})
    assert changed_treatment.status_code == 422
    vat_review = await api.post(vat_endpoint + "/preview", json=vat_command)
    assert vat_review.status_code == 200 and vat_review.json()["register_available"], vat_review.text
    final_command = {**vat_command, "digest": vat_review.json()["digest"]}
    vat_registered = await api.post(vat_endpoint + "/confirm",
        json=final_command, headers=principal)
    assert vat_registered.status_code == 201, vat_registered.text
    assert vat_registered.json()["finalizes_id"] == pending.json()["id"] and not vat_registered.json()["posted"]
    replayed_vat = await api.post(vat_endpoint + "/confirm", json=final_command, headers=principal)
    assert replayed_vat.status_code == 201 and replayed_vat.json() == vat_registered.json()
    original_vat = await api.get(f"{vat_endpoint}/{vat_pending['request_key']}")
    assert original_vat.status_code == 200 and original_vat.json() == pending.json()
    vat_register = await api.get(vat_endpoint, params={"start": "2026-09-01", "end": "2026-09-30"})
    assert vat_register.status_code == 200, vat_register.text
    current_vat, = vat_register.json()["rows"]
    assert current_vat["id"] == vat_registered.json()["id"]
    assert vat_register.json()["totals_by_treatment"] == {"standard": "88.00"}

    readiness = await api.get(quarter + "-readiness", params=query)
    assert readiness.status_code == 200 and readiness.json()["status"] == "ready", readiness.text
    command = {
        "request_key": str(uuid4()), "expected_basis_digest": readiness.json()["basis_digest"],
        "automatic_evidence": True,
    }
    closed = await api.post(quarter + "-confirm", json=command)
    assert closed.status_code == 201, closed.text
    receipt = closed.json()
    assert receipt["report"]["balance"]["difference"] == "0.00"
    assert receipt["report"]["pnl"]["profit"] == gross_profit
    assert receipt["report"]["cashflow"]["closing"] == "324.00"

    async def closing_counts():
        async with factory() as session:
            return (await session.execute(select(
                select(func.count()).select_from(Entry).where(Entry.organization_id == org).scalar_subquery(),
                select(func.count()).select_from(FinancialQuarterCloseReceipt).where(
                    FinancialQuarterCloseReceipt.organization_id == org,
                ).scalar_subquery(),
            ))).one()

    before_recovery = await closing_counts()
    peer = "quarter-peer-" + uuid4().hex[:8]
    async with factory.begin() as session:
        session.add(AccessGrant(organization_id=org, subject=peer, role="chief"))
    status_url = f"{quarter}-status/{command['request_key']}"
    recovered = await api.get(status_url)
    assert recovered.status_code == 200 and recovered.json() == receipt, recovered.text
    assert recovered.headers["cache-control"] == "private, no-store"
    assert recovered.json()["actor"] == api.headers["X-User"] and recovered.json()["active"]
    peer_result = await api.get(status_url, headers={"X-User": peer})
    assert peer_result.status_code == 404, peer_result.text
    reader_result = await api.get(status_url, headers=stock_headers["printer"])
    assert reader_result.status_code == 403, reader_result.text

    replay = await api.post(quarter + "-confirm", json=command)
    assert replay.status_code == 201 and replay.json() == receipt
    assert await closing_counts() == before_recovery
    archived = await api.get(f"{quarter}-history/{receipt['receipt_id']}/report")
    assert archived.status_code == 200, archived.text
    archived_report = archived.json()
    assert archived_report["receipt_id"] == receipt["receipt_id"] and archived_report["digest"] == receipt["digest"]
    assert set(archived_report["automatic_checks"]) == {"2026-07", "2026-08", "2026-09"}
    recorded_vat, = archived_report["output_vat"]["rows"]
    assert not recorded_vat["register_needs_evidence"]
    assert (recorded_vat["line_id"], recorded_vat["register_id"], recorded_vat["amount"]) == (
        vat_line["line_id"], vat_registered.json()["id"], "88.00",
    )
    for section in ("balance", "pnl", "cashflow"):
        assert archived_report["report"][section] == receipt["report"][section]
    report = archived_report["report"]
    balance_line, = [line for line in report["balance_movements"]
                     if line["entry_id"] == entry_id and line["account"] == "62"]
    sales_lines = [line for line in report["pnl_movements"] if line["entry_id"] == entry_id]
    operating_line, = [line for line in report["cash_movements"] if line["entry_id"] == payment]
    assert (balance_line["side"], balance_line["amount"]) == ("debit", "528.00")
    assert sorted((line["account"], line["category"], line["side"], line["amount"]) for line in sales_lines) == [
        ("90.1", "income", "credit", "528.00"), ("90.2", "income", "debit", "88.00"),
        ("90.4", "expense", "debit", cogs),
    ]
    assert (operating_line["side"], operating_line["amount"], operating_line["cash_activity"]) == (
        "debit", "264.00", "operating",
    )

    journal_url = f"/accounting/organizations/{org}/entries"
    for posting_id, report_lines in ((entry_id, [balance_line, *sales_lines]), (payment, [operating_line])):
        journal_entry = await api.get(f"{journal_url}/{posting_id}")
        assert journal_entry.status_code == 200, journal_entry.text
        journal = journal_entry.json()
        assert journal["id"] == posting_id
        for report_line in report_lines:
            stored_line, = [line for line in journal["lines"] if line["id"] == report_line["line_id"]]
            assert report_line["source"] == journal["source"]
            assert report_line["date"] == journal["posting_date"]
            assert report_line["account"] == stored_line["account_code"]
            for field in ("side", "amount", "dimensions"):
                assert report_line[field] == stored_line[field]
        settlement_line, = [line for line in journal["lines"] if line["account_code"] == "62"]
        assert settlement_line["dimensions"]["settlement_document"] == f"sales:document:{second_id}"

    shipment_package = await api.get(f"{journal_url}/{entry_id}/shipment-package")
    assert shipment_package.status_code == 200, shipment_package.text
    journal_package = shipment_package.json()
    assert journal_package["anchor_entry_id"] == entry_id
    assert journal_package["act_digest"] == act.json()["digest"]
    assert journal_package["snapshot"]["act"]["act_id"] == act.json()["act_id"]
    assert journal_package["snapshot"]["act"]["snapshot"]["document_id"] == second_id
    assert await _issued_snapshot(factory, first) == first_original
    _, _, after_close_reserve = await _preview(api, first, "wms")
    assert after_close_reserve["reservation_digest"] == first_reserve["reservation_digest"]
    assert after_close_reserve["remaining_digest"] == first_reserve["remaining_digest"]
    reopened_invoice = await api.get(invoice_original_url)
    assert reopened_invoice.status_code == 200, reopened_invoice.text
    assert reopened_invoice.headers["etag"] == invoice_original.headers["etag"]
    assert reopened_invoice.content == invoice_original.content
    closed_profit = await api.get(f"/accounting/organizations/{org}/reports/shipment-profit",
        params={"start": day, "end": day, "deal_id": deal})
    assert closed_profit.status_code == 200, closed_profit.text
    assert closed_profit.json()["rows"] == [row]
    _actor(api, second, "document")
    reopened_sheet = await api.get(print_url, params=print_identity)
    assert reopened_sheet.status_code == 200, reopened_sheet.text
    assert reopened_sheet.content == before_close_sheet.content
    assert (await api.get(handoff_stock, headers=stock_headers["printer"])).status_code == 409

    migration = runpy.run_path("migrations/versions/0388_weighted_shipment_cost.py")

    def apply_migration(connection, action):
        with Operations.context(MigrationContext.configure(connection)):
            migration[action]()

    definition = text("""
        SELECT ARRAY[
            pg_get_functiondef('accounting.validate_shipment_costs(integer)'::regprocedure),
            pg_get_functiondef('accounting.monetary_resale_return_basis(integer,integer,text,integer,integer)'::regprocedure)
        ]
    """)
    weighted_validator = text("SELECT to_regprocedure('accounting.validate_weighted_shipment_costs(integer)') IS NOT NULL")
    async with factory() as session:
        connection = await session.connection()
        installed = await session.scalar(definition)
        assert await session.scalar(weighted_validator)
        if method == "weighted_average":
            with pytest.raises(DBAPIError, match="Cannot downgrade weighted-average shipment history"):
                async with connection.begin_nested():
                    await connection.run_sync(apply_migration, "downgrade")
            assert await session.scalar(weighted_validator)
        else:
            await connection.run_sync(apply_migration, "downgrade")
            assert not await session.scalar(weighted_validator)
            await connection.run_sync(apply_migration, "upgrade")
        assert await session.scalar(definition) == installed

    if method == "weighted_average":
        _actor(api, second, "wms")
        october_day = "2026-10-01"
        async with factory() as session:
            october_deal = Deal(number="ERP-OCTOBER", title="Synthetic October shipment",
                                counterparty="Synthetic buyer", counterparty_id=ids["buyer"])
            session.add(october_deal)
            await session.flush()
            october_deal_id = october_deal.id
            session.add_all([
                DealOwnership(deal_id=october_deal_id, organization_id=org, snapshot={},
                              evidence="Synthetic ownership", actor="issuer"),
                DealClientBinding(deal_id=october_deal_id, organization_id=org, counterparty_id=ids["buyer"],
                                  snapshot=await preview_snapshot(session, org, october_deal, ids["buyer"]),
                                  evidence="Synthetic exact binding", actor="issuer"),
            ])
            await session.commit()
        october_deal_path = f"/sales/deals/{october_deal_id}"
        october_ids = {**ids, "deal": october_deal_id}
        october_item = await api.post(october_deal_path + "/items", json={
            "sku_id": ids["sku"], "qty": "2.00", "request_key": str(uuid4()),
            "catalog_context": {"organization_id": org, "installation_revision": 1},
            "catalog_price_selection": {"version_id": price.id, "content_digest": price.content_digest,
                                        "currency": "BYN", "selected_on": october_day},
        })
        assert october_item.status_code == 201, october_item.text
        october_base = _catalog_body({**first["base"], "document_date": october_day,
                                      "pricing": [{"item_id": october_item.json()["id"]}]}, price)
        october_invoice, _ = await invoice_command(api, october_ids, october_base, key="october-shipment-invoice")
        october_invoice["allocations"] = [{
            "line_no": 1, "warehouse": origin["warehouse_name"], "qty": "2.00",
            "origin_slices": [_slice(origin, "2.00")],
        }]
        october_issued = await issue_invoice(api, october_ids, october_invoice)
        assert october_issued.status_code == 201, october_issued.text
        october_document = october_issued.json()
        october_id = october_document["document"]["id"]
        october_world = {**second, "ids": october_ids, "document_id": october_id, "identity": {
            "expected_version": october_document["document_version"],
            "expected_content_sha256": october_document["content_sha256"],
        }}
        october_contract = await api.post(october_deal_path + "/contract", json={
            "template_code": "second-invoice", "contract_date": october_day,
            "contract_invoice": {"document_id": october_id, "version": october_document["document_version"]},
        })
        assert october_contract.status_code == 201, october_contract.text
        october_contract_id = october_contract.json()["id"]
        october_approved = await api.post(f"/sales/documents/{october_contract_id}/decide", json={"approved": True})
        assert october_approved.status_code == 200, october_approved.text
        october_package = await api.post(october_deal_path + "/send-package", json={
            "invoice_id": october_id, "contract_id": october_contract_id,
        })
        assert october_package.status_code == 200 and october_package.json()["invoice_id"] == october_id, october_package.text

        october_endpoint, following_command = await _one_native_partial(api, october_world, "2.00")
        following_command["operation_date"] = october_day
        following_act = await api.post(october_endpoint, json=following_command)
        assert following_act.status_code == 201, following_act.text
        assert await core.event_bus.relay_pending(factory, core.services, event_types=[shipment_auto_post.EVENT_TYPE]) == 1
        async with factory() as session:
            following = await session.scalar(select(ShipmentAccountingReceipt).where(
                ShipmentAccountingReceipt.act_digest == following_act.json()["digest"],
            ))
            assert following is not None
            following_cost, = following.snapshot["costs"]
            assert (following_cost["method"], following_cost["book_quantity"], following_cost["book_value_byn"],
                    following_cost["issue_cost_byn"]) == ("weighted_average", "16.000000", "240.00", "30.00")
            assert following_cost["inventory_dimensions"]["lot"] == posted_lots[origin["receipt_line_id"]]


@pytest.mark.asyncio
async def test_electronic_waybill_rejection_then_acceptance_allows_exact_issue(issuance_pg, monkeypatch):  # noqa: F811
    from hashlib import sha256

    from tests.integration._invoice_issue_quarter import (
        _actor,
        _cargo_issue_payload,
        _one_native_partial,
        _world,
    )

    api, factory = issuance_pg
    world = await _world(api, factory, mode="wms", accountant=True)
    _actor(api, world, "wms")
    endpoint, shipment = await _one_native_partial(api, world)
    preview = await api.post(endpoint + "/cargo-preview", json=shipment)
    assert preview.status_code == 200, preview.text
    confirmed = await api.post(endpoint + "/cargo-confirm", json={
        "shipment": shipment, "request_key": str(uuid4()), "expected_revision": 0,
        "expected_cargo_digest": preview.json()["cargo_digest"], "gross_mass_kg": "12.550", "places": 2,
    })
    assert confirmed.status_code == 201, confirmed.text
    cargo = confirmed.json()
    electronic_url = endpoint.replace("/wms/", "/accounting/", 1).replace(
        "/physical-shipments", "/document-shipments",
    ) + "/electronic-waybill"
    command = {
        **world["identity"], "source_key": shipment["source_key"],
        "cargo_confirmation_id": cargo["confirmation_id"],
        "expected_cargo_confirmation_digest": cargo["digest"],
    }

    class LocalOperator:
        name = "synthetic-loopback"
        training_only = True

        def __init__(self):
            self.replies = {}

        async def verified_reply(self, attempt):
            return self.replies.get(attempt["request_key"])

        def result(self, attempt, decision, **changes):
            document_id = attempt["snapshot"]["message_identity"]["document_id"]
            self.replies[attempt["request_key"]] = {
                "organization_id": attempt["organization_id"], "attempt_key": attempt["request_key"],
                "attempt_digest": attempt["digest"], "reference": f"TEST-{attempt['submission_id']}",
                "decision": decision,
                **({"evidence": {
                    "message_type": "BLRAPN", "code": "2550", "subject_type": "BLRWBL",
                    "subject_document_id": document_id,
                    "message_sha256": sha256(f"Synthetic receipt for {document_id}".encode()).hexdigest(),
                }} if decision == "accepted" else {}),
                **changes,
            }

    operator = LocalOperator()
    services = api._transport.app.state.core.services
    monkeypatch.setattr(services, "electronic_waybill_operator", operator, raising=False)
    _actor(api, world, "document")

    async def stage(request):
        response = await api.post(electronic_url, json=request)
        assert response.status_code == 201, response.text
        return response.json()

    async def check(attempt):
        return await api.post(f"{electronic_url}/{attempt['submission_id']}/check", json={
            **world["identity"], "expected_attempt_digest": attempt["digest"],
        })

    rejected_attempt = await stage({
        **command, "request_key": str(uuid4()), "document_number": "EDO-TEST-001",
    })
    operator.result(rejected_attempt, "rejected", reason="Synthetic processing refusal")
    rejected_response = await check(rejected_attempt)
    assert rejected_response.status_code == 200 and rejected_response.json()["decision"] == "rejected"
    rejected = rejected_response.json()

    _actor(api, world, "wms")
    denied = await api.post(endpoint, json={
        **shipment, "electronic_waybill": {"receipt_id": rejected["receipt_id"], "digest": rejected["digest"]},
    })
    assert denied.status_code == 409
    assert denied.json()["detail"] == "electronic_waybill_acceptance_required"
    async with factory() as session:
        assert await session.scalar(text(
            "SELECT count(*) FROM wms.physical_shipment_act WHERE document_id = :document_id"
        ), {"document_id": world["document_id"]}) == 0

    _actor(api, world, "document")
    accepted_attempt = await stage({
        **command, "request_key": str(uuid4()), "document_number": "EDO-TEST-002",
    })
    operator.result(accepted_attempt, "accepted")
    accepted_response = await check(accepted_attempt)
    assert accepted_response.status_code == 200 and accepted_response.json()["decision"] == "accepted"
    accepted = accepted_response.json()

    _actor(api, world, "wms")
    cargo_url = f"{endpoint}/cargo/{shipment['source_key']}"
    recovered_response = await api.get(cargo_url)
    assert recovered_response.status_code == 200, recovered_response.text
    recovered = recovered_response.json()
    assert recovered["release"] == {"electronic_waybill": {
        "receipt_id": accepted["receipt_id"], "digest": accepted["digest"],
    }}
    issue = _cargo_issue_payload(recovered)
    released = await api.post(cargo_url + "/issue", json=issue)
    assert released.status_code == 201, released.text
    replay = await api.post(cargo_url + "/issue", json=issue)
    assert replay.status_code == 200, replay.text
    assert replay.json() == released.json()

    async with factory() as session:
        links = (await session.execute(text(
            "SELECT electronic_waybill_receipt_id, paper_waybill_id FROM wms.physical_shipment_act"
        ))).all()
    assert links == [(accepted["receipt_id"], None)]


@pytest.mark.asyncio
async def test_stale_second_electronic_waybill_does_not_consume_number_or_issue(issuance_pg, monkeypatch):  # noqa: F811
    from hashlib import sha256

    from tests.integration._invoice_issue_quarter import (
        _actor,
        _cargo_issue_payload,
        _one_native_partial,
        _world,
    )

    api, factory = issuance_pg
    world = await _world(api, factory, mode="wms", accountant=True)
    _actor(api, world, "wms")
    endpoint, first_shipment = await _one_native_partial(api, world)
    _, stale_shipment = await _one_native_partial(api, world)

    async def confirm_cargo(shipment):
        preview = await api.post(endpoint + "/cargo-preview", json=shipment)
        assert preview.status_code == 200, preview.text
        response = await api.post(endpoint + "/cargo-confirm", json={
            "shipment": shipment, "request_key": str(uuid4()), "expected_revision": 0,
            "expected_cargo_digest": preview.json()["cargo_digest"], "gross_mass_kg": "12.550", "places": 2,
        })
        assert response.status_code == 201, response.text
        return response.json()

    first_cargo = await confirm_cargo(first_shipment)
    stale_cargo = await confirm_cargo(stale_shipment)
    electronic_url = endpoint.replace("/wms/", "/accounting/", 1).replace(
        "/physical-shipments", "/document-shipments",
    ) + "/electronic-waybill"

    class LocalOperator:
        name = "synthetic-partial-issue"
        training_only = True

        def result(self, attempt):
            return {
                "organization_id": attempt["organization_id"], "attempt_key": attempt["request_key"],
                "attempt_digest": attempt["digest"], "reference": f"TEST-{attempt['submission_id']}",
                "decision": "accepted", "evidence": {
                    "message_type": "BLRAPN", "code": "2550", "subject_type": "BLRWBL",
                    "subject_document_id": attempt["snapshot"]["message_identity"]["document_id"],
                    "message_sha256": sha256(
                        f"Synthetic receipt for {attempt['snapshot']['message_identity']['document_id']}".encode()
                    ).hexdigest(),
                },
            }

        async def verified_reply(self, attempt):
            return self.result(attempt)

    operator = LocalOperator()
    monkeypatch.setattr(api._transport.app.state.core.services, "electronic_waybill_operator", operator, raising=False)
    _actor(api, world, "accounting")

    async def submit(shipment, cargo, number):
        request = {
            **world["identity"], "source_key": shipment["source_key"], "request_key": str(uuid4()),
            "cargo_confirmation_id": cargo["confirmation_id"],
            "expected_cargo_confirmation_digest": cargo["digest"], "document_number": number,
        }
        return await api.post(electronic_url, json=request)

    async def accept(staged, number):
        assert staged.status_code == 201, staged.text
        attempt = staged.json()
        assert attempt["snapshot"]["document_number"] == number
        checked = await api.post(f"{electronic_url}/{attempt['submission_id']}/check", json={
            **world["identity"], "expected_attempt_digest": attempt["digest"],
        })
        assert checked.status_code == 200 and checked.json()["decision"] == "accepted"
        return checked.json()["receipt_id"]

    async def issue(shipment):
        _actor(api, world, "wms")
        cargo_url = f"{endpoint}/cargo/{shipment['source_key']}"
        cargo_read = await api.get(cargo_url)
        assert cargo_read.status_code == 200, cargo_read.text
        payload = _cargo_issue_payload(cargo_read.json())
        issued = await api.post(cargo_url + "/issue", json=payload)
        assert issued.status_code == 201, issued.text
        replay = await api.post(cargo_url + "/issue", json=payload)
        assert replay.status_code == 200 and replay.json() == issued.json()

    first_number = "EDO-PARTIAL-001"
    first_receipt = await accept(await submit(first_shipment, first_cargo, first_number), first_number)
    await issue(first_shipment)

    _actor(api, world, "accounting")
    second_number = "EDO-PARTIAL-002"
    stale_response = await submit(stale_shipment, stale_cargo, second_number)
    assert stale_response.status_code == 409, stale_response.text
    assert stale_response.json()["detail"]["code"] == "electronic_waybill_stale_cargo"
    assert "номер электронной ТТН‑1 не присвоен" in stale_response.json()["detail"]["message"]
    async with factory() as session:
        assert await session.scalar(text(
            "SELECT count(*) FROM wms.electronic_waybill_submission WHERE cargo_confirmation_id=:id"
        ), {"id": stale_cargo["confirmation_id"]}) == 0
        assert await session.scalar(text(
            "SELECT count(*) FROM wms.physical_shipment_act WHERE document_id=:id"
        ), {"id": world["document_id"]}) == 1

    _actor(api, world, "wms")
    endpoint, fresh_shipment = await _one_native_partial(api, world)
    fresh_cargo = await confirm_cargo(fresh_shipment)
    _actor(api, world, "accounting")
    fresh_receipt = await accept(await submit(fresh_shipment, fresh_cargo, second_number), second_number)
    await issue(fresh_shipment)

    async with factory() as session:
        links = (await session.execute(text(
            "SELECT electronic_waybill_receipt_id, paper_waybill_id FROM wms.physical_shipment_act "
            "WHERE document_id=:id ORDER BY id"
        ), {"id": world["document_id"]})).all()
    assert links == [(first_receipt, None), (fresh_receipt, None)]


@pytest.mark.asyncio
@pytest.mark.parametrize("mixed_waybill", [False, True], ids=("paper", "paper-then-electronic"))
async def test_two_partial_tn_cargos_reprepare_second_after_first_issue(  # noqa: F811
    issuance_pg, monkeypatch, mixed_waybill,  # noqa: F811
):
    from hashlib import sha256

    from modules.sales.invoice_settlements import InvoiceSettlement
    from tests.integration._invoice_issue_quarter import (
        _actor,
        _cargo_issue_payload,
        _issued_snapshot,
        _one_native_partial,
        _post_receipt_lot_costs,
        _q3_policy,
        _world,
        seed_shipment_accounts,
    )

    api, factory = issuance_pg
    day = "2026-09-03"
    world = await _world(
        api, factory, mode="wms", accountant=True, arrival_date="2026-09-02", unit_price_net="100.02",
    )
    org = world["ids"]["org"]
    invoice = await _issued_snapshot(factory, world)
    core = api._transport.app.state.core
    core.config = core.config.model_copy(update={
        "seller_name": invoice["seller"]["name"], "seller_unp": invoice["seller"]["unp"],
    })
    contract_code = "q3-partial-tn-" + uuid4().hex[:8]
    async with factory.begin() as session:
        deal = await session.get(Deal, world["ids"]["deal"])
        deal.counterparty_id = invoice["buyer"]["counterparty_id"]
        session.add(ContractTemplate(
            code=contract_code, name="Synthetic partial TN contract",
            body="<p>{{number}}</p><p>{{seller.unp}} — {{buyer.unp}}</p><p>{{total}}</p>",
        ))
        owner_unp = (await session.get(Organization, org)).unp
    contract = await api.post(f"/sales/deals/{world['ids']['deal']}/contract", json={
        "template_code": contract_code, "contract_date": "2026-09-01",
    })
    assert contract.status_code == 201, contract.text
    decided = await api.post(f"/sales/documents/{contract.json()['id']}/decide", json={"approved": True})
    assert decided.status_code == 200, decided.text
    package = await api.post(f"/sales/deals/{world['ids']['deal']}/send-package", json={
        "invoice_id": world["document_id"], "contract_id": contract.json()["id"],
    })
    assert package.status_code == 200 and package.json()["contract_id"] == contract.json()["id"], package.text
    await seed_shipment_accounts(factory, org)
    policy_id = await _q3_policy(api, factory, org, auto_shipments=True, inventory_method="weighted_average")
    lots = await _post_receipt_lot_costs(api, factory, org, policy_id, [world], on=date(2026, 9, 2))
    origin_lot = lots[world["origin"]["receipt_line_id"]]

    async with factory.begin() as session:
        office = User(
            username="q3-paper-office-" + uuid4().hex[:8], full_name="Synthetic paper TN office manager",
            role="assistant", status="active",
        )
        session.add(office)
    office_headers = {"X-User": office.username, "X-User-Roles": "assistant"}
    book = f"/accounting/organizations/{org}"
    appointment = await api.put(f"{book}/paper-waybill-operators/{office.id}", json={
        "expected_revision": 0, "appointed": True, "request_key": str(uuid4()),
    })
    assert appointment.status_code == 200 and appointment.json()["appointed"], appointment.text

    class LocalOperator:
        name = "synthetic-loopback"
        training_only = True

        def __init__(self):
            self.replies = {}

        async def verified_reply(self, attempt):
            return self.replies.get(attempt["request_key"])

        def result(self, attempt, decision, **changes):
            document_id = attempt["snapshot"]["message_identity"]["document_id"]
            self.replies[attempt["request_key"]] = {
                "organization_id": attempt["organization_id"], "attempt_key": attempt["request_key"],
                "attempt_digest": attempt["digest"], "reference": f"TEST-{attempt['submission_id']}",
                "decision": decision,
                **({"evidence": {
                    "message_type": "BLRAPN", "code": "2550", "subject_type": "BLRWBL",
                    "subject_document_id": document_id,
                    "message_sha256": sha256(f"Synthetic receipt for {document_id}".encode()).hexdigest(),
                }} if decision == "accepted" else {}),
                **changes,
            }

    operator = LocalOperator()
    monkeypatch.setattr(core.services, "electronic_waybill_operator", operator, raising=False)

    async def prepare(number, *, electronic=False):
        _actor(api, world, "wms")
        endpoint, shipment = await _one_native_partial(api, world)
        assert shipment["lines"][0]["qty"] == "4.00"
        shipment["operation_date"] = day
        preview = await api.post(endpoint + "/cargo-preview", json=shipment)
        assert preview.status_code == 200, preview.text
        confirmation = await api.post(endpoint + "/cargo-confirm", json={
            "shipment": shipment, "request_key": str(uuid4()), "expected_revision": 0,
            "expected_cargo_digest": preview.json()["cargo_digest"],
            "gross_mass_kg": "12.550", "places": 2,
        })
        assert confirmation.status_code == 201, confirmation.text
        cargo = confirmation.json()
        root = endpoint.replace("/wms/", "/accounting/", 1).replace(
            "/physical-shipments", "/document-shipments",
        )
        if electronic:
            electronic_url = root + "/electronic-waybill"
            command = {
                **world["identity"], "source_key": shipment["source_key"],
                "cargo_confirmation_id": cargo["confirmation_id"],
                "expected_cargo_confirmation_digest": cargo["digest"],
            }
            _actor(api, world, "document")

            async def stage(document_number):
                submitted = await api.post(electronic_url, json={
                    **command, "request_key": str(uuid4()), "document_number": document_number,
                })
                assert submitted.status_code == 201, submitted.text
                return submitted.json()

            async def check(attempt):
                return await api.post(f"{electronic_url}/{attempt['submission_id']}/check", json={
                    **world["identity"], "expected_attempt_digest": attempt["digest"],
                })

            rejected_attempt = await stage("EDO-TTN-REJECTED")
            operator.result(rejected_attempt, "rejected", reason="Synthetic processing refusal")
            rejected_response = await check(rejected_attempt)
            assert rejected_response.status_code == 200, rejected_response.text
            rejected = rejected_response.json()
            assert rejected["decision"] == "rejected"

            _actor(api, world, "wms")
            denied = await api.post(endpoint, json={
                **shipment, "electronic_waybill": {
                    "receipt_id": rejected["receipt_id"], "digest": rejected["digest"],
                },
            })
            assert denied.status_code == 409, denied.text
            assert denied.json()["detail"] == "electronic_waybill_acceptance_required"

            _actor(api, world, "document")
            accepted_attempt = await stage("EDO-TTN-ACCEPTED")
            operator.result(accepted_attempt, "accepted")
            accepted_response = await check(accepted_attempt)
            assert accepted_response.status_code == 200, accepted_response.text
            accepted = accepted_response.json()
            assert accepted["decision"] == "accepted"

            _actor(api, world, "wms")
            recovered = await api.get(f"{endpoint}/cargo/{shipment['source_key']}")
            assert recovered.status_code == 200, recovered.text
            assert recovered.json()["release"] == {"electronic_waybill": {
                "receipt_id": accepted["receipt_id"], "digest": accepted["digest"],
            }}
            return endpoint, shipment, root, cargo, accepted

        blank = {"kind": "tn", "series": "AB", "number": number}
        _actor(api, world, "accounting")
        checked = await api.post(f"{book}/paper-waybill-blank-checks", json={
            **blank, "owner_unp": owner_unp, "document_date": day, "result": "confirmed",
            "source_reference": f"Synthetic R263 TN {number}", "request_key": str(uuid4()),
        }, headers=office_headers)
        assert checked.status_code == 201, checked.text
        registration = await api.post(root + "/paper-waybill", json={
            **world["identity"], **blank, "source_key": shipment["source_key"], "request_key": str(uuid4()),
            "cargo_confirmation_id": cargo["confirmation_id"],
            "expected_cargo_confirmation_digest": cargo["digest"], "registered_date": day,
            "signed_original_reference": f"Synthetic original TN {number}",
        }, headers=office_headers)
        assert registration.status_code == 201, registration.text
        return endpoint, shipment, root, cargo, registration.json()

    first = await prepare("000263")
    second = await prepare("000264")
    second_url = f"{second[2]}/cargo/{second[1]['source_key']}/paper-preview"
    second_params = {
        "kind": "tn", "confirmation_id": second[3]["confirmation_id"],
        "confirmation_digest": second[3]["digest"],
        "registration_id": second[4]["registration_id"], "registration_digest": second[4]["digest"],
    }
    second_print_before_issue = await api.get(second_url, params=second_params)
    assert second_print_before_issue.status_code == 200, second_print_before_issue.text
    assert "с НДС 480,10 BYN" in second_print_before_issue.text
    assert second[4]["snapshot"]["goods_amounts"]["totals"] == {
        "gross": "480.10", "net": "400.08", "tax": "80.02",
    }

    _actor(api, world, "wms")
    first_cargo = await api.get(f"{first[0]}/cargo/{first[1]['source_key']}")
    assert first_cargo.status_code == 200 and first_cargo.json()["may_issue"], first_cargo.text
    first_issue = await api.post(
        f"{first[0]}/cargo/{first[1]['source_key']}/issue",
        json=_cargo_issue_payload(first_cargo.json()),
    )
    assert first_issue.status_code == 201 and first_issue.json()["state"] == "issued", first_issue.text

    invoice_id = world["document_id"]
    invoice_path = f"/sales/organizations/{org}/invoices/{invoice_id}"
    async with factory() as session:
        [buyer_line] = (await session.scalars(select(Line).join(Entry).where(
            Entry.organization_id == org, Entry.operation == "inventory_sale",
            Line.account_code == "62", Line.side == "debit",
        ))).all()
        assert buyer_line.dimensions["settlement_document"] == f"sales:document:{invoice_id}"
        settlement_dimensions = dict(buyer_line.dimensions)
    payment_source = "first-partial-invoice-payment"
    bank_entry_id = await bank(
        api, (org, policy_id), f"sales:document:{invoice_id}", source=payment_source,
        day=day, amount="480.10", dimensions=settlement_dimensions,
    )
    allocation = await api.post(f"{invoice_path}/settlements", json={
        "bank_entry_id": bank_entry_id, "source_key": payment_source, "amount": "480.10",
        "evidence": "Synthetic proceeds from the first partial delivery",
    })
    assert allocation.status_code == 201, allocation.text
    payment_before_cancellation = await api.get(f"{invoice_path}/payment-summary")
    assert payment_before_cancellation.status_code == 200, payment_before_cancellation.text
    payment_snapshot = payment_before_cancellation.json()
    assert payment_snapshot["net_received"] == "480.10"

    _actor(api, world, "accounting")
    second_print_after_issue = await api.get(second_url, params=second_params)
    assert second_print_after_issue.status_code == 200, second_print_after_issue.text
    assert second_print_after_issue.content == second_print_before_issue.content
    accounting_rows = await api.get(second[2] + "/cargo", params={
        **world["identity"], "source_key": second[1]["source_key"],
    })
    assert accounting_rows.status_code == 200, accounting_rows.text
    accounting_row, = accounting_rows.json()["items"]
    assert accounting_row["state"] == "blocked" and accounting_row["release"] is None
    assert "остаток" in accounting_row["cargo_block_reason"].lower()

    _actor(api, world, "wms")
    second_cargo = await api.get(f"{second[0]}/cargo/{second[1]['source_key']}")
    assert second_cargo.status_code == 200, second_cargo.text
    assert not second_cargo.json()["may_issue"] and not second_cargo.json()["may_correct_packaging"]
    stale_issue = await api.post(
        f"{second[0]}/cargo/{second[1]['source_key']}/issue",
        json=_cargo_issue_payload(second_cargo.json()),
    )
    assert stale_issue.status_code == 409, stale_issue.text
    async with factory() as session:
        existing_acts = (await session.scalars(text(
            "SELECT id FROM wms.physical_shipment_act WHERE document_id = :invoice ORDER BY id",
        ), {"invoice": world["document_id"]})).all()
    assert existing_acts == [first_issue.json()["act_id"]]

    _actor(api, world, "accounting")
    cancelled = await api.post(f"{second[2]}/paper-waybill/{second[4]['registration_id']}/cancel", json={
        **world["identity"], "request_key": str(uuid4()), "expected_registration_digest": second[4]["digest"],
        "reason": "Остаток счёта уменьшился после первой выдачи",
    })
    assert cancelled.status_code == 201, cancelled.text
    cancelled_rows = await api.get(second[2] + "/cargo", params={
        **world["identity"], "source_key": second[1]["source_key"],
    })
    assert cancelled_rows.status_code == 200, cancelled_rows.text
    obsolete, = cancelled_rows.json()["items"]
    assert obsolete["state"] == "blocked" and obsolete["paper"]["state"] == "cancelled"
    cancelled_print = await api.get(second_url, params=second_params)
    assert cancelled_print.status_code == 409, cancelled_print.text
    _actor(api, world, "wms")
    after_cancellation = await api.get(f"{invoice_path}/payment-summary")
    assert after_cancellation.status_code == 200 and after_cancellation.json() == payment_snapshot, after_cancellation.text

    replacement = await prepare("000265", electronic=mixed_waybill)
    if not mixed_waybill:
        replacement_url = f"{replacement[2]}/cargo/{replacement[1]['source_key']}/paper-preview"
        replacement_params = {
            "kind": "tn", "confirmation_id": replacement[3]["confirmation_id"],
            "confirmation_digest": replacement[3]["digest"],
            "registration_id": replacement[4]["registration_id"],
            "registration_digest": replacement[4]["digest"],
        }
        replacement_print = await api.get(replacement_url, params=replacement_params)
        assert replacement_print.status_code == 200, replacement_print.text
        assert "с НДС 480,09 BYN" in replacement_print.text
        assert replacement[4]["snapshot"]["goods_amounts"]["totals"] == {
            "gross": "480.09", "net": "400.08", "tax": "80.01",
        }
    _actor(api, world, "wms")
    ready = await api.get(f"{replacement[0]}/cargo/{replacement[1]['source_key']}")
    assert ready.status_code == 200 and ready.json()["may_issue"], ready.text
    if mixed_waybill:
        assert ready.json()["release"] == {"electronic_waybill": {
            "receipt_id": replacement[4]["receipt_id"], "digest": replacement[4]["digest"],
        }}
    second_issue_path = f"{replacement[0]}/cargo/{replacement[1]['source_key']}/issue"
    second_command = _cargo_issue_payload(ready.json())
    second_issue = await api.post(second_issue_path, json=second_command)
    assert second_issue.status_code == 201 and second_issue.json()["state"] == "issued", second_issue.text
    repeated = await api.post(second_issue_path, json=second_command)
    assert repeated.status_code == 200 and repeated.json() == second_issue.json(), repeated.text
    async with factory() as session:
        all_acts = (await session.scalars(text(
            "SELECT id FROM wms.physical_shipment_act WHERE document_id = :invoice ORDER BY id",
        ), {"invoice": world["document_id"]})).all()
        waybill_links = (await session.execute(text(
            "SELECT electronic_waybill_receipt_id, paper_waybill_id "
            "FROM wms.physical_shipment_act WHERE document_id = :invoice ORDER BY id",
        ), {"invoice": world["document_id"]})).all()
    assert all_acts == [first_issue.json()["act_id"], second_issue.json()["act_id"]]
    assert waybill_links == (
        [(None, first[4]["registration_id"]), (replacement[4]["receipt_id"], None)]
        if mixed_waybill
        else [(None, first[4]["registration_id"]), (None, replacement[4]["registration_id"])]
    )

    async def postings():
        async with factory() as session:
            return (await session.scalars(select(ShipmentAccountingReceipt).where(
                ShipmentAccountingReceipt.organization_id == org,
            ).order_by(ShipmentAccountingReceipt.id))).all()

    first_posting, second_posting = await postings()
    expected_amounts = [(first_posting, "480.10", "80.02"), (second_posting, "480.09", "80.01")]
    assert [row.snapshot["act"]["act_id"] for row, _, _ in expected_amounts] == all_acts
    entry_ids = [row.anchor_entry_id for row, _, _ in expected_amounts]
    assert len(set(entry_ids)) == 2
    async with factory() as session:
        for posting, gross, vat in expected_amounts:
            assert posting.actor == shipment_auto_post.ACTOR
            assert posting.snapshot["commercial"] == [{
                "line_no": 1, "net_byn": "400.08", "vat_byn": vat, "gross_byn": gross,
            }]
            assert (await session.scalars(select(Entry.id).where(
                Entry.organization_id == org, Entry.source == posting.source,
                Entry.operation == "inventory_sale",
            ))).all() == [posting.anchor_entry_id]
            inventory_line, = (await session.scalars(select(Line).where(
                Line.entry_id == posting.anchor_entry_id, Line.account_code == "41.2", Line.side == "credit",
            ))).all()
            assert (inventory_line.quantity, inventory_line.amount, inventory_line.dimensions["lot"]) == (
                Decimal("4.00"), Decimal("40.00"), origin_lot,
            )
    assert await core.event_bus.relay_pending(factory, core.services, event_types=[shipment_auto_post.EVENT_TYPE]) == 2
    assert [row.anchor_entry_id for row in await postings()] == entry_ids

    final_payment = await api.get(f"{invoice_path}/payment-summary")
    assert final_payment.status_code == 200 and final_payment.json() == payment_snapshot, final_payment.text
    final_receivable = await api.get(f"{invoice_path}/posted-receivable")
    assert final_receivable.status_code == 200 and final_receivable.json()["amount"] == "480.09", final_receivable.text
    async with factory() as session:
        [settlement] = (await session.scalars(select(InvoiceSettlement).where(
            InvoiceSettlement.organization_id == org,
        ))).all()
        assert (settlement.document_id, settlement.bank_entry_id, settlement.amount) == (
            invoice_id, bank_entry_id, Decimal("480.10"),
        )

    _actor(api, world, "accounting")
    vat_rows = await api.get(f"{book}/output-vat-lines", params={
        "start": "2026-09-01", "end": "2026-09-30", "review": "unregistered",
    })
    assert vat_rows.status_code == 200, vat_rows.text
    assert {row["entry_id"]: row["amount"] for row in vat_rows.json()["rows"]} == {
        row.anchor_entry_id: vat for row, _, vat in expected_amounts
    }
    principal = {"X-Expected-Principal": api.headers["X-User"]}
    vat_register = f"{book}/output-vat-register"
    for row in vat_rows.json()["rows"]:
        evidence = {
            "request_key": str(uuid4()), "entry_id": row["entry_id"], "line_id": row["line_id"],
            "expected_entry_digest": row["entry_digest"], "tax_period": "2026-09",
            "invoice_reference": invoice["number"], "tax_treatment": "standard",
            "eschf_status": "provided", "eschf_identifier": f"SYNTHETIC-TN-{row['line_id']}",
            "treatment_basis": "Synthetic VAT evidence for the corresponding partial delivery",
            "evidence": "Exact invoice and partial delivery in the isolated quarter rehearsal",
        }
        preview = await api.post(vat_register + "/preview", json=evidence)
        assert preview.status_code == 200, preview.text
        registered = await api.post(
            vat_register + "/confirm", json={**evidence, "digest": preview.json()["digest"]}, headers=principal,
        )
        assert registered.status_code == 201, registered.text

    _actor(api, world, "wms")
    quarter = f"{book}/quarters/2026-Q3/financial-closing"
    readiness = await api.get(quarter + "-readiness", params={"automatic_evidence": True})
    assert readiness.status_code == 200 and readiness.json()["status"] == "ready", readiness.text
    command = {
        "request_key": str(uuid4()), "expected_basis_digest": readiness.json()["basis_digest"],
        "automatic_evidence": True,
    }
    closed = await api.post(quarter + "-confirm", json=command)
    assert closed.status_code == 201, closed.text
    receipt = closed.json()
    archive_path = f"{quarter}-history/{receipt['receipt_id']}/report"
    archive = await api.get(archive_path)
    assert archive.status_code == 200, archive.text
    saved_report = archive.json()
    assert saved_report["digest"] == receipt["digest"]
    assert saved_report["report"]["balance"]["difference"] == "0.00"
    assert saved_report["report"]["cashflow"]["closing"] == "480.10"
    pnl = saved_report["report"]["pnl"]
    assert (pnl["income"], pnl["expenses"], pnl["profit"]) == ("800.16", "80.00", "720.16")
    assert {row["entry_id"]: row["amount"] for row in saved_report["output_vat"]["rows"]} == {
        row.anchor_entry_id: vat for row, _, vat in expected_amounts
    }
    replay = await api.post(quarter + "-confirm", json=command)
    assert replay.status_code == 201 and replay.json() == receipt, replay.text
    assert (await api.get(archive_path)).json() == saved_report
    assert [row.anchor_entry_id for row in await postings()] == entry_ids
