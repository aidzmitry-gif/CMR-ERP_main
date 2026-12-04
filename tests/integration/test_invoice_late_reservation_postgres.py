from tests.accounting.test_postgres import pg_factory  # noqa: F401
from tests.integration.test_invoice_issuance_postgres import issuance_pg  # noqa: F401
from tests.test_invoice_late_reservation import late_reservation_flow
from tests.test_invoice_physical_shipments import configure_shipment_fixture


async def test_pg_later_reservation(issuance_pg):  # noqa: F811
    api, factory = issuance_pg
    async with factory() as session:
        ids, doc_id, digest = await late_reservation_flow(api, session, concurrent=True, wms_enabled=True)
        await configure_shipment_fixture(api, session, ids["org"])
    from sqlalchemy import func, select

    from core.services.eventbus import OutboxEventBus
    from modules.wms.events import on_stock_reserved
    from modules.wms.models import ReservationVersion, StockMovement, Task

    bus = OutboxEventBus()
    bus.subscribe("sales.stock.reserved", on_stock_reserved)
    services = api._transport.app.state.core.services
    assert await bus.relay_pending(factory, services, event_types=("sales.stock.reserved",)) == 1
    assert await bus.relay_pending(factory, services, event_types=("sales.stock.reserved",)) == 0
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(Task)) == 1
        assert await session.scalar(select(func.count()).select_from(ReservationVersion)) == 1
        assert await session.scalar(select(func.count()).select_from(StockMovement)) == 1
    from datetime import date
    from uuid import uuid4

    from modules.wms.invoice_reservations import invoice_availability
    from modules.wms.invoice_shipments import PhysicalShipmentAct

    endpoint = f"/wms/organizations/{ids['org']}/invoices/{doc_id}/physical-shipments"
    identity = {"expected_version": 1, "expected_content_sha256": digest}
    for remaining in ("1.00", "0.00"):
        response = await api.post(endpoint + "/preview", json=identity)
        assert response.status_code == 200, response.text
        basis = response.json()
        body = {**identity, "source_key": str(uuid4()), "operation_date": date.today().isoformat(),
                "execution_context": basis["execution_context"],
                "expected_reservation_digest": basis["reservation_digest"],
                "expected_remaining_digest": basis["remaining_digest"],
                "expected_physical_digest": basis["physical_digest"],
                "evidence": "Synthetic partial on-order shipment",
                "lines": [{"line_no": 1, "warehouse": "W", "qty": "1.00"}]}
        created = await api.post(endpoint, json=body)
        assert created.status_code == 201, created.text
        replay = await api.post(endpoint, json=body)
        assert replay.status_code == 201 and replay.json() == created.json(), replay.text
        async with factory() as session:
            from core.services.auth import CurrentUser
            await services.accounting.source_member(session, ids["org"], CurrentUser("issuer", ["director"]))
            available = await invoice_availability(session, ids["org"], [ids["code"]])
            row = next(r for r in available["rows"] if r["warehouse"] == "W")
            assert row["physical"] == remaining and row["reserved"] == remaining and row["free"] == "0.00"
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(PhysicalShipmentAct)) == 2
        assert await session.scalar(select(func.count()).select_from(StockMovement)) == 3


async def test_pg_same_sku_invoice_progress_keeps_other_purchase_and_reserve_unchanged(issuance_pg):  # noqa: F811
    from datetime import date, timedelta
    from decimal import Decimal
    from uuid import uuid4

    from sqlalchemy import delete, func, select

    from core.domain.models import User
    from modules.accounting.models import AccessGrant
    from modules.hr.models import Employee
    from modules.procurement.expected_reservations import ReservationCreate, create_expected
    from modules.procurement.models import PurchaseOrder, PurchaseOrderLine
    from modules.procurement.ownership import PurchaseOwnership
    from modules.sales.invoice_issuance import InvoiceLateReservationReceipt
    from modules.sales.models import Deal
    from modules.wms.models import StockMovement
    from tests.integration._invoice_issue_quarter import (
        _accepted_origin,
        _slice,
        grant_shipment_access,
    )
    from tests.test_catalog_invoice_issuance import (
        _catalog_body,
        _grant_invoice_access,
        _publish_catalog_price,
    )
    from tests.test_invoice_issuance import create as issue_invoice
    from tests.test_invoice_issuance import seed as seed_invoice
    from tests.test_invoice_physical_shipments import endpoint as shipment_endpoint
    from tests.test_invoice_physical_shipments import request as shipment_request

    api, factory = issuance_pg
    async with factory() as session:
        ids, base = await seed_invoice(
            api, session, qty="2.00", physical="0.00", suffix=f"-progress-{uuid4().hex[:8]}",
            wms_enabled=True, reserve_access=True,
        )
        await session.execute(delete(StockMovement).where(StockMovement.organization_id == ids["org"]))
        base["reserve_mode"] = "on_order"
        base["valid_until"] = (date.today() + timedelta(days=5)).isoformat()
        await session.commit()

    async def issue_on_order(item_id, request_key, *, additional, catalog_price=None):
        if catalog_price is None:
            payload = {
                **base,
                "pricing": [{"item_id": item_id, "unit_price_net": "100.00", "vat_rate": "20.00"}],
                "additional": additional,
            }
        else:
            payload = _catalog_body({
                **base, "pricing": [{"item_id": item_id}], "additional": additional,
            }, catalog_price)
        preview = await api.post(f"/sales/deals/{ids['deal']}/invoice-preview", json=payload)
        assert preview.status_code == 200, preview.text
        issued = await issue_invoice(api, ids, {
            **payload,
            "request_key": request_key,
            "expected_document_version": preview.json()["document_version"],
            "expected_basis_digest": preview.json()["basis_digest"],
            "allocations": [],
            "unreserved_confirmed": True,
        })
        assert issued.status_code == 201, issued.text
        return issued.json()

    first = await issue_on_order(ids["item"], f"first-{uuid4().hex[:8]}", additional=False)
    async with factory() as session:
        price = await _publish_catalog_price(session, ids, gross_unit="120.00")
    added = await api.post(f"/sales/deals/{ids['deal']}/items", json={
        "sku_id": ids["sku"], "qty": "3.00", "request_key": str(uuid4()),
        "catalog_context": {"organization_id": ids["org"], "installation_revision": 1},
        "catalog_price_selection": {
            "version_id": price.id, "content_digest": price.content_digest,
            "currency": "BYN", "selected_on": base["document_date"],
        },
    })
    assert added.status_code == 201, added.text
    second = await issue_on_order(
        added.json()["id"], f"second-{uuid4().hex[:8]}", additional=True, catalog_price=price,
    )
    first_id = first["document"]["id"]
    second_id = second["document"]["id"]
    assert first_id != second_id

    seller_name = f"progress-sales-{uuid4().hex[:8]}"
    async with factory.begin() as session:
        employee = Employee(full_name="Synthetic invoice progress seller", status="active")
        session.add(employee)
        await session.flush()
        session.add_all([
            User(
                username=seller_name, full_name=employee.full_name, employee_id=employee.id,
                role="sales", deal_visibility="own", status="active",
            ),
            AccessGrant(organization_id=ids["org"], subject=seller_name, role="reader"),
        ])
        deal = await session.get(Deal, ids["deal"])
        deal.owner_id = employee.id

        orders = {}
        for document_id, quantity in ((first_id, "2.00"), (second_id, "3.00")):
            order = PurchaseOrder(
                number=f"PO-PROGRESS-{uuid4().hex[:8]}", supplier="Synthetic supplier", status="ordered",
            )
            session.add(order)
            await session.flush()
            line = PurchaseOrderLine(order_id=order.id, sku_code=ids["code"], qty=Decimal(quantity))
            session.add_all([
                line,
                PurchaseOwnership(
                    organization_id=ids["org"], kind="order", source_id=order.id,
                    snapshot={}, evidence="Synthetic invoice-specific PO", actor="issuer",
                ),
            ])
            await session.flush()
            await create_expected(session, ids["org"], "issuer", ReservationCreate(
                order_id=order.id, order_line_id=line.id, deal_id=ids["deal"],
                document_id=document_id, qty=quantity, request_key=str(uuid4()),
                evidence="Synthetic invoice-specific expected supply",
            ))
            orders[document_id] = order.id

    seller_headers = {"X-User": seller_name, "X-User-Roles": "sales"}
    progress_root = f"/sales/organizations/{ids['org']}/deals/{ids['deal']}/document-register"

    async def progress(document_id):
        response = await api.get(f"{progress_root}/{document_id}/shipment-progress", headers=seller_headers)
        assert response.status_code == 200, response.text
        assert response.headers["Cache-Control"] == "private, no-store"
        result = response.json()
        assert (result["document_id"], result["document_version"]) == (document_id, 1)
        return result

    def assert_invoice(data, document_id, status, quantities):
        assert data["status"] == status and data["act_ids"] == []
        line, = data["lines"]
        assert line["sku_code"] == ids["code"]
        assert [line[key] for key in ("ordered", "issued", "remaining", "reserved", "released")] == quantities
        order, = data["inbound_supply"]
        item, = order["items"]
        assert (order["order_id"], item["sku_code"], item["quantity"]) == (
            orders[document_id], ids["code"], quantities[0],
        )

    first_before = await progress(first_id)
    second_before = await progress(second_id)
    assert_invoice(first_before, first_id, "unreserved", ["2.00", "0.00", "2.00", "0.00", "0.00"])
    assert_invoice(second_before, second_id, "unreserved", ["3.00", "0.00", "3.00", "0.00", "0.00"])

    async with factory.begin() as session:
        session.add(StockMovement(
            organization_id=ids["org"], sku_code=ids["code"], warehouse="W",
            kind="in", qty=Decimal("2.00"), reason="receipt",
        ))
    async with factory() as session:
        await configure_shipment_fixture(api, session, ids["org"])
        early_origin = await _accepted_origin(api, session, ids, "2.00", wms_enabled=True, arrival_date="2026-09-02")
        selected_origin = await _accepted_origin(api, session, ids, "2.00", wms_enabled=True, arrival_date="2026-09-03")
        await grant_shipment_access(session, ids["org"], selected_origin["warehouse_name"], username="issuer")
    warehouse = selected_origin["warehouse_name"]
    reservation_url = f"/sales/deals/{ids['deal']}/documents/{first_id}/reservation"
    reservation_identity = {
        "organization_id": ids["org"],
        "expected_document_version": first["document_version"],
        "expected_content_sha256": first["content_sha256"],
    }
    preview_body = {**reservation_identity, "origin_requests": [{"line_no": 1, "warehouse": warehouse}]}
    denied_preview = await api.post(reservation_url + "-preview", json=preview_body, headers=seller_headers)
    assert denied_preview.status_code == 403, denied_preview.text
    await _grant_invoice_access(api, ids, (warehouse,), can_select=True, username=seller_name)
    origin_preview = await api.post(reservation_url + "-preview", json=preview_body, headers=seller_headers)
    assert origin_preview.status_code == 200, origin_preview.text
    origin, = origin_preview.json()["origin_previews"]
    choices = origin["origin_choices"]
    assert choices["policy"] == "receipt_bound_v1" and choices["certified"] is True
    assert {(row["receipt_line_id"], row["source_movement_id"], row["free"]) for row in choices["choices"]} == {
        (row["receipt_line_id"], row["source_movement_id"], "2.00") for row in (early_origin, selected_origin)
    }
    metadata = origin["origin_metadata"]
    assert metadata["schema_version"] == 2 and metadata["origin_choices_digest"] == choices["digest"]
    assert {row["receipt_id"]: row["arrival_date"] for row in metadata["rows"]} == {
        early_origin["receipt_id"]: "2026-09-02", selected_origin["receipt_id"]: "2026-09-03",
    }
    reserve_body = {
        **reservation_identity,
        "request_key": str(uuid4()),
        "allocations": [{
            "line_no": 1, "warehouse": warehouse, "qty": "2.00",
            "origin_slices": [_slice(selected_origin, "2.00")],
        }],
        "evidence": "Synthetic arrival checked before late reserve",
        "journal_complete": True,
    }
    mismatched_slice = {**_slice(selected_origin, "2.00"), "source_movement_id": early_origin["source_movement_id"]}
    rejected = await api.post(reservation_url, headers=seller_headers, json={
        **reserve_body, "allocations": [{**reserve_body["allocations"][0], "origin_slices": [mismatched_slice]}],
    })
    assert rejected.status_code == 409, rejected.text
    assert await progress(first_id) == first_before

    async def reservation_receipt_count():
        async with factory() as session:
            return await session.scalar(select(func.count()).select_from(InvoiceLateReservationReceipt).where(
                InvoiceLateReservationReceipt.organization_id == ids["org"],
                InvoiceLateReservationReceipt.document_id == first_id,
                InvoiceLateReservationReceipt.request_key == reserve_body["request_key"],
            ))

    assert await reservation_receipt_count() == 0
    reconcile_url = reservation_url + "/reconcile"
    not_observed = await api.post(reconcile_url, json=reserve_body, headers=seller_headers)
    assert not_observed.status_code == 200, not_observed.text
    assert not_observed.headers["Cache-Control"] == "private, no-store"
    unseen = not_observed.json()
    assert (
        unseen["version"], unseen["state"], unseen["request_key"], unseen["retry_allowed"],
        unseen["reservation"], unseen["current_document"],
    ) == (1, "not_observed", reserve_body["request_key"], False, None, None)
    assert len(unseen["request_hash"]) == 64
    assert await reservation_receipt_count() == 0

    reserved = await api.post(reservation_url, json=reserve_body, headers=seller_headers)
    assert reserved.status_code == 201, reserved.text
    assert reserved.json()["document"]["id"] == first_id
    assert await reservation_receipt_count() == 1
    found = await api.post(reconcile_url, json=reserve_body, headers=seller_headers)
    assert found.status_code == 200, found.text
    assert found.headers["Cache-Control"] == "private, no-store"
    reconciled = found.json()
    assert (
        reconciled["version"], reconciled["state"], reconciled["request_key"],
        reconciled["request_hash"], reconciled["retry_allowed"],
    ) == (1, "found", reserve_body["request_key"], unseen["request_hash"], False)
    assert (
        reconciled["reservation"]["document_id"],
        reconciled["reservation"]["document_version"],
        reconciled["reservation"]["content_sha256"],
        reconciled["reservation"]["status_at_reservation"],
        reconciled["reservation"]["reservation_digest"],
        reconciled["current_document"]["id"],
    ) == (
        first_id, first["document_version"], first["content_sha256"], "issued",
        reserved.json()["reservation_digest"], first_id,
    )
    assert await reservation_receipt_count() == 1
    repeated = await api.post(reservation_url, json=reserve_body, headers=seller_headers)
    assert repeated.status_code == 200 and repeated.json() == {**reserved.json(), "replayed": True}, repeated.text
    changed_command = await api.post(reservation_url, headers=seller_headers, json={
        **reserve_body, "evidence": reserve_body["evidence"] + " (changed after lost response)",
    })
    assert changed_command.status_code == 409, changed_command.text
    assert await reservation_receipt_count() == 1
    core = api._transport.app.state.core
    assert await core.event_bus.relay_pending(
        factory, core.services, event_types={"sales.stock.reserved"},
    ) == 1

    first_reserved = await progress(first_id)
    assert first_reserved["status"] == "confirmed"
    line, = first_reserved["lines"]
    assert [line[key] for key in ("ordered", "issued", "remaining", "reserved", "released")] == [
        "2.00", "0.00", "2.00", "2.00", "0.00",
    ]
    assert all(row["order_id"] == orders[first_id] for row in first_reserved["inbound_supply"])
    assert await progress(second_id) == second_before

    identity = {
        "document_id": first_id,
        "version": first["document_version"],
        "content_sha256": first["content_sha256"],
    }
    body = await shipment_request(api, ids["org"], identity, lines=[{
        "line_no": 1, "warehouse": warehouse, "qty": "1.00",
        "origin_slices": [_slice(selected_origin, "1.00")],
    }])
    issue_url = shipment_endpoint(ids["org"], first_id)
    issued_act = await api.post(issue_url, json=body)
    assert issued_act.status_code == 201, issued_act.text
    shipped_line, = issued_act.json()["snapshot"]["lines"]
    assert shipped_line["origin_slices"] == [_slice(selected_origin, "1.00")]
    replay = await api.post(issue_url, json=body)
    assert replay.status_code == 201 and replay.json() == issued_act.json(), replay.text

    first_after_issue = await progress(first_id)
    assert first_after_issue["status"] == "confirmed"
    assert first_after_issue["act_ids"] == [issued_act.json()["act_id"]]
    line, = first_after_issue["lines"]
    assert [line[key] for key in ("ordered", "issued", "remaining", "reserved", "released")] == [
        "2.00", "1.00", "1.00", "1.00", "0.00",
    ]
    assert all(row["order_id"] == orders[first_id] for row in first_after_issue["inbound_supply"])
    assert await progress(second_id) == second_before
