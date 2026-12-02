"""Receipt-driven CRM closure on exact delivery and self-pickup quantities."""

import hashlib
from datetime import datetime
from decimal import Decimal

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from core.domain.models import OutboxEvent, User
from core.runtime.app import create_app
from core.runtime.deps import get_session
from core.services.auth import CurrentUser
from core.services.eventbus import EventContext
from core.services.logistics import DELIVERY_QUANTITIES_RECORDED, PICKUP_RECEIPT_RECORDED
from modules.accounting.gateway import AccountingService
from modules.accounting.models import AccessGrant
from modules.accounting.service import lock_organization
from modules.hr.models import Employee
from modules.sales.deal_receiving import DealReceivingMethod
from modules.sales.events import on_delivery_quantities_recorded, on_pickup_receipt_recorded
from modules.sales.models import Deal, DealDocument, DealStageEvent
from modules.sales.reservation_source import SalesReservationSource
from modules.wms.invoice_reservations import ReserveInput, reserve
from modules.wms.models import StockMovement, WarehouseDirectory
from modules.wms.reservation_events import apply
from tests.accounting.test_postgres import pg_factory  # noqa: F401
from tests.reservation_source import invoice as seed_invoice
from tests.test_invoice_physical_shipments import (
    configure_shipment_fixture,
    endpoint,
    request,
)
from tests.test_invoice_physical_shipments import (
    prepared as default_prepared,
)


async def _prepared_with_items(api, session, items):
    api.headers["X-User"] = "allocator"
    response = await api.post(
        "/accounting/organizations",
        json={"name": "Allocation test", "unp": "999999978"},
    )
    assert response.status_code == 201, response.text
    org = response.json()["id"]
    session.add(WarehouseDirectory(
        organization_id=org,
        name="W",
        title="Synthetic WMS warehouse",
        created_by="allocator",
        wms_enabled=True,
    ))
    await session.flush()
    await seed_invoice(session, 1, items, org)
    session.add(StockMovement(
        organization_id=org,
        sku_code="A",
        warehouse="W",
        kind="in",
        qty="10",
        reason="receipt",
    ))
    await session.commit()

    actor = await AccountingService().source_member(
        session, org, CurrentUser("allocator", ["director"]),
    )
    facts = await SalesReservationSource().invoice_reservation(session, 1)
    allocation = ReserveInput(
        allocations=[
            {"line_no": 1, "warehouse": "W", "qty": "2.00"},
            {"line_no": 2, "warehouse": "W", "qty": "3.00"},
        ],
        journal_complete=True,
        evidence="Synthetic complete journal",
    )
    await configure_shipment_fixture(api, session, org)
    await reserve(session, org, facts, allocation, actor)
    await apply(
        session,
        facts["document_id"],
        [("A", "W", Decimal("2")), ("A", "W", Decimal("3"))],
        organization_id=org,
        release=False,
    )
    await session.commit()
    return org, facts


async def prepared(api, session, *, items=None):
    if items is None:
        return await default_prepared(api, session)
    return await _prepared_with_items(api, session, items)


async def prepare_delivery_quantities(api, org, facts, *, confirm=True):
    identity = {
        "organization_id": org,
        "document_id": facts["document_id"],
        "expected_version": facts["version"],
        "expected_content_sha256": facts["content_sha256"],
    }
    shipment_paths = []
    for key in ("main-delivery", "other-delivery"):
        response = await api.post(
            "/logistics/shipments",
            json={"invoice": identity, "source_key": key, "customer": "Synthetic"},
        )
        assert response.status_code == 201, response.text
        shipment_paths.append(f"/logistics/shipments/{response.json()['id']}")

    body = await request(api, org, facts, [
        {"line_no": 1, "warehouse": "W", "qty": "1.00"},
        {"line_no": 2, "warehouse": "W", "qty": "2.50"},
    ])
    act = await api.post(endpoint(org, facts["document_id"]), json=body)
    assert act.status_code == 201, act.text
    for path in shipment_paths:
        response = await api.patch(path, json={"status": "delivered"})
        assert response.status_code == 200, response.text
        if confirm:
            response = await api.put(path + "/delivery-confirmation", json={
                "delivered_on": body["operation_date"],
                "receipt_reference": "Synthetic recipient document",
            })
            assert response.status_code == 200, response.text
    return [path + "/delivery-quantities" for path in shipment_paths], act.json()["act_id"]


async def second_invoice(core, factory, org, first):
    async with factory() as session:
        await lock_organization(session, org)
        html = "<p>Second synthetic original</p>"
        document = DealDocument(
            id=2, deal_id=first["deal_id"], number="DELIVERY-SECOND", kind="invoice", status="posted",
            reserve_status="reserved", amount=100, original_html=html,
            content_sha256=hashlib.sha256(html.encode()).hexdigest(),
            issued_at=datetime(2026, 9, 1), snapshot_json={"items": [{"sku_code": "A", "qty": "1"}]},
        )
        session.add(document)
        await session.flush()
        source = await core.services.sales_source.invoice_reservation(session, document.id)
        await reserve(session, org, source, ReserveInput(
            allocations=[{"line_no": 1, "warehouse": "W", "qty": "1.00"}], journal_complete=True,
            evidence="Synthetic separate invoice reserve",
        ), "allocator")
        await apply(session, source["document_id"], [("A", "W", Decimal("1"))], organization_id=org, release=False)
        await session.commit()
    return source

async def final_delivery(api, org, facts):
    exact = {"organization_id": org, "document_id": facts["document_id"], "expected_version": facts["version"],
             "expected_content_sha256": facts["content_sha256"]}
    created = await api.post("/logistics/shipments", json={
        "invoice": exact, "source_key": "second-invoice", "customer": "Synthetic",
    })
    assert created.status_code == 201, created.text
    path = f"/logistics/shipments/{created.json()['id']}"
    body = await request(api, org, facts)
    issue = await api.post(endpoint(org, facts["document_id"]), json=body)
    assert issue.status_code == 201, issue.text
    status = await api.patch(path, json={"status": "delivered"})
    assert status.status_code == 200, status.text
    proof = await api.put(path + "/delivery-confirmation", json={
        "delivered_on": body["operation_date"], "receipt_reference": "Synthetic second invoice receipt",
    })
    assert proof.status_code == 200, proof.text
    return path + "/delivery-quantities", issue.json()["act_id"]

@pytest.mark.parametrize("mixed", [False, True], ids=["delivery", "delivery-and-pickup"])
async def test_crm_closes_after_all_exact_invoice_lines_are_accepted(pg_factory, mixed):  # noqa: F811
    app = create_app()
    core = app.state.core
    core.services.db.session_factory = pg_factory

    async def sessions():
        async with pg_factory() as session:
            yield session

    async def stage(deal_id):
        async with pg_factory() as session:
            return (await session.get(Deal, deal_id)).stage

    async def relay(event_type):
        return await core.event_bus.relay_pending(pg_factory, core.services, event_types={event_type})

    async def register(api, doc_id):
        path = f"/sales/organizations/{org}/deals/{deal_id}/document-register/{doc_id}/delivery-shipments"
        response = await api.get(path, headers={"X-User": "receipt-seller", "X-User-Roles": "sales"})
        assert response.status_code == 200, response.text
        assert response.headers["Cache-Control"] == "private, no-store"
        assert "recipient_name" not in response.text and "receipt_reference" not in response.text
        assert response.json()["document_id"] == doc_id
        return response.json()

    async def accept(api, path, act_id, quantities):
        response = await api.put(path, json={"acts": [{
            "act_id": act_id, "lines": [{"line_no": line, "received": qty} for line, qty in enumerate(quantities, 1)],
        }]})
        assert response.status_code == 200, response.text

    async def pickup(api, issue_path, act, operation_date, quantities):
        response = await api.put(f"{issue_path}/by-key/{act['source_key']}/pickup-receipt", json={
            "expected_act_digest": act["digest"], "delivered_on": operation_date,
            "receipt_reference": "Учебный акт, подписанный получателем",
            "recipient_name": "Учебный получатель",
            "lines": [{"line_no": line, "received": qty} for line, qty in enumerate(quantities, 1)],
        })
        assert response.status_code == 200, response.text
        return response.json()

    app.dependency_overrides[get_session] = sessions
    headers = {"X-User": "allocator", "X-User-Roles": "director"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=headers) as api:
        async with pg_factory() as session:
            org, first = await prepared(api, session, items=[
                {"sku_code": "A", "qty": "2", "name": "Учебная батарея", "unit": "шт."},
                {"sku_code": "A", "qty": "3", "name": "Учебный кабель", "unit": "м"},
            ] if mixed else None)
            if mixed:
                employee = Employee(full_name="Учебный продавец", status="active")
                session.add(employee)
                await session.flush()
                session.add_all([
                    User(username="receipt-seller", full_name=employee.full_name, employee_id=employee.id,
                         role="sales", status="active", deal_visibility="all"),
                    AccessGrant(organization_id=org, subject="receipt-seller", role="reader"),
                    DealReceivingMethod(deal_id=first["deal_id"], method="pickup", revision=1),
                ])
                await session.commit()
        deal_id = first["deal_id"]
        second = await second_invoice(core, pg_factory, org, first)
        (first_path, tail_path), partial_id = await prepare_delivery_quantities(api, org, first)
        assert await relay("logistics.shipment.delivered") == 2
        assert await stage(deal_id) == "new"
        await accept(api, first_path, partial_id, ["1.00", "2.50"])
        assert await relay(DELIVERY_QUANTITIES_RECORDED) == 1
        assert await stage(deal_id) == "new"
        if mixed:
            first_view = await register(api, first["document_id"])
            assert first_view["quantity_coverage"] == "partial"
            assert first_view["acceptance"] == {
                "lines": [
                    {"line_no": 1, "name": "Учебная батарея", "unit": "шт.", "ordered": "2.00", "received": "1.00"},
                    {"line_no": 2, "name": "Учебный кабель", "unit": "м", "ordered": "3.00", "received": "2.50"},
                ],
                "pickup_receipts": [], "has_non_stock_items": False,
            }
            assert (await register(api, second["document_id"]))["quantity_coverage"] == "unknown"

        tail_issue = endpoint(org)
        tail_request = await request(api, org, first, [
            {"line_no": 1, "warehouse": "W", "qty": "1.00"},
            {"line_no": 2, "warehouse": "W", "qty": "0.50"},
        ])
        tail = await api.post(tail_issue, json=tail_request)
        assert tail.status_code == 201, tail.text
        if mixed:
            assert await relay(PICKUP_RECEIPT_RECORDED) == 0
            pickup_tail = await pickup(api, tail_issue, tail.json(), tail_request["operation_date"], ["1.00", "0.50"])
            assert await relay(PICKUP_RECEIPT_RECORDED) == 1
            first_view = await register(api, first["document_id"])
            assert first_view["quantity_coverage"] == "full"
            assert [line["received"] for line in first_view["acceptance"]["lines"]] == ["2.00", "3.00"]
            assert first_view["acceptance"]["pickup_receipts"] == [{
                "act_id": pickup_tail["act_id"], "received_on": tail_request["operation_date"],
            }]
        else:
            await accept(api, tail_path, tail.json()["act_id"], ["1.00", "0.50"])
            assert await relay(DELIVERY_QUANTITIES_RECORDED) == 1
        assert await stage(deal_id) == "new"

        event_type = PICKUP_RECEIPT_RECORDED if mixed else DELIVERY_QUANTITIES_RECORDED
        handler = on_pickup_receipt_recorded if mixed else on_delivery_quantities_recorded
        if mixed:
            issue_path = endpoint(org, second["document_id"])
            issue_request = await request(api, org, second)
            issued = await api.post(issue_path, json=issue_request)
            assert issued.status_code == 201, issued.text
            assert await relay(event_type) == 0
            assert await stage(deal_id) == "new"
            result = await pickup(api, issue_path, issued.json(), issue_request["operation_date"], ["1.00"])
            assert await pickup(api, issue_path, issued.json(), issue_request["operation_date"], ["1.00"]) == result
            second_view = await register(api, second["document_id"])
            assert second_view["quantity_coverage"] == "full" and second_view["shipments"] == []
            assert second_view["acceptance"]["lines"] == [
                {"line_no": 1, "name": "A", "unit": None, "ordered": "1.00", "received": "1.00"},
            ]
            assert second_view["acceptance"]["pickup_receipts"] == [{
                "act_id": result["act_id"], "received_on": issue_request["operation_date"],
            }]
            async with pg_factory() as session:
                await handler({
                    "deal_id": deal_id, "act_id": result["act_id"],
                    "entity_ref": f"physical-act:{result['act_id']}", "receipt_id": result["receipt_id"] + 1,
                }, EventContext(session, core.services))
                await session.commit()
            assert await stage(deal_id) == "new"
            logistics = core.services.logistics
            core.services.logistics = None
            try:
                with pytest.raises(HTTPException) as unavailable:
                    await relay(event_type)
                assert unavailable.value.status_code == 503
            finally:
                core.services.logistics = logistics
            async with pg_factory() as session:
                pending_event = await session.scalar(select(OutboxEvent).where(
                    OutboxEvent.event_type == event_type,
                    OutboxEvent.payload["receipt_id"].as_integer() == result["receipt_id"],
                ))
                assert pending_event is not None and pending_event.processed_at is None
            assert await stage(deal_id) == "new"
        else:
            path, act_id = await final_delivery(api, org, second)
            await accept(api, path, act_id, ["1.00"])
            await accept(api, path, act_id, ["1.00"])
        assert await relay(event_type) == 1
        assert await stage(deal_id) == "won"
        async with pg_factory() as session:
            history = (await session.scalars(select(DealStageEvent).where(DealStageEvent.deal_id == deal_id))).all()
            assert [(row.from_stage, row.to_stage, row.changed_by) for row in history] == [("new", "won", "logistics")]
            latest = await session.scalar(select(OutboxEvent).where(
                OutboxEvent.event_type == event_type,
            ).order_by(OutboxEvent.id.desc()).limit(1))
            event_id, payload = latest.id, latest.payload
        reopened = await api.patch(f"/sales/deals/{deal_id}", json={"stage": "qual"})
        assert reopened.status_code == 200, reopened.text
        async with pg_factory() as session:
            await handler(payload, EventContext(session, core.services, event_id=event_id))
            await session.commit()
        assert await stage(deal_id) == "qual"
