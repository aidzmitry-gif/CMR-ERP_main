"""PostgreSQL acceptance for exact-act self-pickup and shared delivery claims."""

import asyncio
from datetime import date, timedelta
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from core.domain.models import AuditLog, OutboxEvent, User
from core.runtime.app import create_app
from core.runtime.deps import get_session
from core.services.logistics import PICKUP_RECEIPT_RECORDED
from modules.accounting.models import AccessGrant, Entry
from modules.hr.models import Employee
from modules.sales.deal_receiving import DealReceivingMethod
from modules.wms.invoice_reservations import ReserveInput, reserve
from modules.wms.invoice_shipments import PhysicalShipmentAct
from modules.wms.models import StockMovement, WarehouseDirectory, WarehouseEmployeeAccess
from modules.wms.reservation_events import apply
from tests.accounting.test_postgres import pg_factory  # noqa: F401
from tests.test_invoice_physical_shipments import endpoint, ensure_installation, request
from tests.test_invoice_stock_allocation import setup


async def prepared_multi_warehouse(api, session):
    org, facts, allocation, actor = await setup(api, session, create_warehouse=False)
    await ensure_installation(session, org)
    session.add_all([
        WarehouseDirectory(organization_id=org, name="W", title="Synthetic W", created_by=actor, wms_enabled=True),
        WarehouseDirectory(organization_id=org, name="W2", title="Synthetic W2", created_by=actor, wms_enabled=True),
        StockMovement(organization_id=org, sku_code="A", warehouse="W2", kind="in", qty="10", reason="receipt"),
    ])
    await session.flush()
    await grant_shipment_access(session, org, "allocator", warehouse_names=("W", "W2"))
    allocation = ReserveInput.model_validate({
        **allocation.model_dump(),
        "allocations": [
            {"line_no": 1, "warehouse": "W", "qty": "2.00"},
            {"line_no": 2, "warehouse": "W2", "qty": "3.00"},
        ],
    })
    await reserve(session, org, facts, allocation, actor)
    await apply(session, 1, [("A", "W", Decimal("2")), ("A", "W2", Decimal("3"))],
                organization_id=org, release=False)
    await session.commit()
    return org, facts

async def grant_shipment_access(
    session, organization_id, username, *, warehouse_names=("W",), can_read=True, can_ship=True,
):
    warehouses = (await session.scalars(select(WarehouseDirectory).where(
        WarehouseDirectory.organization_id == organization_id,
        WarehouseDirectory.name.in_(warehouse_names),
    ))).all()
    assert {warehouse.name for warehouse in warehouses} == set(warehouse_names)
    employee = Employee(full_name=f"Synthetic {username}", status="active")
    session.add(employee)
    await session.flush()
    user = User(username=username, full_name=f"Synthetic {username}", email=None,
                employee_id=employee.id, role="director", status="active")
    accesses = [WarehouseEmployeeAccess(
        warehouse_id=warehouse.id,
        employee_id=employee.id,
        can_read=can_read,
        can_ship=can_ship,
    ) for warehouse in warehouses]
    session.add_all([user, *accesses])
    await session.flush()
    return accesses

@pytest.mark.integration
async def test_pickup_receipt_uses_exact_issued_act_and_shared_claim(pg_factory):  # noqa: F811
    app = create_app()
    app.state.core.services.db.session_factory = pg_factory

    async def sessions():
        async with pg_factory() as session:
            yield session

    async def effects():
        async with pg_factory() as session:
            static_counts = [
                await session.scalar(select(func.count()).select_from(model))
                for model in (StockMovement, PhysicalShipmentAct, Entry)
            ]
            other_events = await session.scalar(select(func.count()).select_from(OutboxEvent).where(
                OutboxEvent.event_type != PICKUP_RECEIPT_RECORDED,
            ))
            return [*static_counts, other_events]

    async def enable_second_warehouse(can_ship):
        async with pg_factory() as session:
            access = await session.scalar(select(WarehouseEmployeeAccess).join(WarehouseDirectory).where(
                WarehouseDirectory.organization_id == org, WarehouseDirectory.name == "W2",
                WarehouseEmployeeAccess.employee_id == clerk_employee_id,
            ))
            access.can_ship = can_ship
            await session.commit()

    app.dependency_overrides[get_session] = sessions
    headers = {"X-User": "allocator", "X-User-Roles": "director"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=headers) as api:
        clerk_headers = {"X-User": "pickup-warehouse", "X-User-Roles": "warehouse"}

        async def read_pickup(path):
            return await api.get(path, headers=clerk_headers)

        async def save_pickup(path, data):
            return await api.put(path, json=data, headers=clerk_headers)

        async with pg_factory() as session:
            org, facts = await prepared_multi_warehouse(api, session)
            grants = await grant_shipment_access(session, org, "pickup-warehouse", warehouse_names=("W", "W2"))
            clerk_employee_id = grants[0].employee_id
            clerk = await session.scalar(select(User).where(User.username == "pickup-warehouse"))
            clerk.role = "warehouse"
            session.add(AccessGrant(organization_id=org, subject="pickup-warehouse", role="reader"))
            await session.commit()
        issue = endpoint(org, facts["document_id"])
        issue_body = await request(api, org, facts, [
            {"line_no": 1, "warehouse": "W", "qty": "1.00"},
            {"line_no": 2, "warehouse": "W2", "qty": "2.50"},
        ])
        issued = await api.post(issue, json=issue_body)
        assert issued.status_code == 201, issued.text
        act = issued.json()
        pickup_path = f"{issue}/by-key/{act['source_key']}/pickup-receipt"
        lines = [{"line_no": 1, "received": "0.00"}, {"line_no": 2, "received": "1.25"}]
        payload = {
            "expected_act_digest": act["digest"], "delivered_on": issue_body["operation_date"],
            "receipt_reference": "Учебный акт приёмки № 14, подпись получателя",
            "recipient_name": "Учебный представитель покупателя",
            "lines": lines,
        }
        no_method = await save_pickup(pickup_path, payload)
        assert no_method.status_code == 409 and "Самовывоз" in no_method.json()["detail"]
        assert (await read_pickup(pickup_path)).status_code == 404
        async with pg_factory() as session:
            session.add(DealReceivingMethod(deal_id=facts["deal_id"], method="pickup", revision=1))
            await session.commit()

        await enable_second_warehouse(False)
        denied = await save_pickup(pickup_path, payload)
        assert denied.status_code == 403, denied.text
        assert (await read_pickup(pickup_path)).status_code == 403
        await enable_second_warehouse(True)
        before = await effects()

        wrong_date = (date.fromisoformat(issue_body["operation_date"]) - timedelta(days=1)).isoformat()
        for changes, code in [
            ({"expected_act_digest": "0" * 64}, 409),
            ({"delivered_on": wrong_date}, 422),
            ({"recipient_name": " "}, 422),
            ({"lines": [lines[1]]}, 422),
            ({"lines": [lines[0], {**lines[1], "received": "2.51"}]}, 422),
        ]:
            result = await save_pickup(pickup_path, {**payload, **changes})
            assert result.status_code == code, result.text
        assert await effects() == before

        saved = await save_pickup(pickup_path, payload)
        assert saved.status_code == 200, saved.text
        assert saved.headers["cache-control"] == "private, no-store"
        assert saved.json()["act_id"] == act["act_id"]
        assert saved.json()["lines"] == [{**lines[0], "issued": "1.00"}, {**lines[1], "issued": "2.50"}]
        loaded = await read_pickup(pickup_path)
        assert loaded.status_code == 200 and loaded.json() == saved.json()
        assert loaded.headers["cache-control"] == "private, no-store"
        replay = await save_pickup(pickup_path, {**payload, "lines": lines[::-1]})
        assert replay.json() == saved.json()
        register = await api.get(
            f"/sales/organizations/{org}/deals/{facts['deal_id']}/document-register/{facts['document_id']}/delivery-shipments",
        )
        assert register.status_code == 200, register.text
        assert register.json()["quantity_coverage"] == "partial"
        assert [line["received"] for line in register.json()["acceptance"]["lines"]] == ["0.00", "1.25"]
        assert register.json()["shipments"] == []
        changed = await save_pickup(pickup_path, {**payload, "receipt_reference": "Другое основание"})
        assert changed.status_code == 409, changed.text
        assert await effects() == before
        async with pg_factory() as session:
            event = (await session.scalars(select(OutboxEvent).where(
                OutboxEvent.event_type == PICKUP_RECEIPT_RECORDED,
            ))).one()
            assert event.payload == {
                "deal_id": facts["deal_id"], "act_id": act["act_id"],
                "receipt_id": saved.json()["receipt_id"], "entity_ref": f"physical-act:{act['act_id']}",
            }

        exact = {"organization_id": org, "document_id": facts["document_id"], "expected_version": facts["version"],
                 "expected_content_sha256": facts["content_sha256"]}
        shipment = await api.post("/logistics/shipments", json={
            "invoice": exact, "source_key": "mixed-pickup-test", "customer": "Учебный покупатель",
        })
        assert shipment.status_code == 201, shipment.text
        shipment_path = f"/logistics/shipments/{shipment.json()['id']}"
        assert (await api.patch(shipment_path, json={"status": "delivered"})).status_code == 200
        assert (await api.put(shipment_path + "/delivery-confirmation", json={
            "delivered_on": payload["delivered_on"], "receipt_reference": "Учебная отметка доставки",
        })).status_code == 200
        candidates = await api.get(shipment_path + "/delivery-issue-candidates")
        assert candidates.status_code == 200 and candidates.json()["acts"] == []
        other_path = shipment_path + "/delivery-quantities"
        already_recorded = await api.put(other_path, json={"acts": [{"act_id": act["act_id"], "lines": lines}]})
        assert already_recorded.status_code == 409, already_recorded.text

        partial = await api.post(issue, json=await request(api, org, facts, [{"line_no": 1, "warehouse": "W", "qty": "1.00"}]))
        assert partial.status_code == 201, partial.text
        partial = partial.json()
        assert set(partial["snapshot"]["physical"]) == {"W", "W2"}
        partial_path = f"{issue}/by-key/{partial['source_key']}/pickup-receipt"
        await enable_second_warehouse(False)
        confirmed = await save_pickup(partial_path, {
            **payload, "expected_act_digest": partial["digest"], "lines": [{"line_no": 1, "received": "1.00"}],
        })
        assert confirmed.status_code == 200, confirmed.text
        assert (await read_pickup(partial_path)).json() == confirmed.json()
        await enable_second_warehouse(True)

        remaining = await api.post(issue, json=await request(api, org, facts, [{"line_no": 2, "warehouse": "W2", "qty": "0.50"}]))
        assert remaining.status_code == 201, remaining.text
        remaining = remaining.json()
        later_pickup = f"{issue}/by-key/{remaining['source_key']}/pickup-receipt"
        later_lines = [{"line_no": 2, "received": "0.50"}]
        results = await asyncio.gather(
            save_pickup(later_pickup, {**payload, "expected_act_digest": remaining["digest"], "lines": later_lines}),
            api.put(other_path, json={"acts": [{"act_id": remaining["act_id"], "lines": later_lines}]}),
        )
        assert sorted(result.status_code for result in results) == [200, 409], [result.text for result in results]
        async with pg_factory() as session:
            claims = await session.scalar(select(func.count()).select_from(AuditLog).where(
                AuditLog.action == "logistics.shipment.receipt_issue_claim",
            ))
            assert claims == 3
            receiving = await session.get(DealReceivingMethod, facts["deal_id"])
            receiving.method, receiving.revision = "courier", 2
            await session.commit()
        assert (await read_pickup(pickup_path)).json() == saved.json()
        assert (await save_pickup(pickup_path, payload)).json() == saved.json()
