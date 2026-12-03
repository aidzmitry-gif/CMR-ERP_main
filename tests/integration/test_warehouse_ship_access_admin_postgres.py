"""PostgreSQL acceptance for warehouse-scoped physical-shipment access."""

from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from core.domain.models import User
from core.runtime.app import create_app
from core.runtime.deps import get_session
from modules.accounting.models import AccessGrant, Audit
from modules.wms.invoice_shipments import PhysicalShipmentAct, PhysicalShipmentLine
from modules.wms.models import StockMovement, WarehouseDirectory, WarehouseEmployeeAccess
from modules.wms.reservation_events import ReservationEventState, ReservationPick
from tests.accounting.test_postgres import pg_factory  # noqa: F401
from tests.integration.test_pickup_receipts_postgres import (
    grant_shipment_access,
    prepared_multi_warehouse,
)
from tests.test_invoice_physical_shipments import endpoint, request

pytestmark = pytest.mark.integration


async def test_director_grants_and_revokes_warehouse_ship_access(pg_factory):  # noqa: F811
    async with pg_factory() as session:
        conn = await session.connection()
        tables = [
            ReservationEventState.__table__,
            ReservationPick.__table__,
            PhysicalShipmentAct.__table__,
            PhysicalShipmentLine.__table__,
        ]
        await conn.run_sync(
            lambda connection: PhysicalShipmentAct.metadata.create_all(
                connection, tables=tables, checkfirst=True,
            )
        )
        await session.commit()

    app = create_app()
    app.state.core.services.db.session_factory = pg_factory

    async def sessions():
        async with pg_factory() as session:
            yield session

    app.dependency_overrides[get_session] = sessions
    async with (
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                    headers={"X-User": "allocator", "X-User-Roles": "director"}) as api,
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                    headers={"X-User": "warehouse-ship-target", "X-User-Roles": "warehouse"}) as worker,
    ):
        async with pg_factory() as session:
            org, facts = await prepared_multi_warehouse(api, session)
            accesses = await grant_shipment_access(
                session, org, "warehouse-ship-target", warehouse_names=("W", "W2"),
            )
            employee_id = accesses[0].employee_id
            target = await session.scalar(select(User).where(User.username == "warehouse-ship-target"))
            target.role = "warehouse"
            session.add(AccessGrant(organization_id=org, subject=target.username, role="reader"))
            warehouses = (await session.scalars(select(WarehouseDirectory).where(
                WarehouseDirectory.organization_id == org,
                WarehouseDirectory.name.in_(("W", "W2")),
            ))).all()
            warehouse_ids = {row.name: row.id for row in warehouses}
            grants = {row.warehouse_id: row for row in accesses}
            assert set(warehouse_ids) == {"W", "W2"}
            assert set(grants) == set(warehouse_ids.values())
            for name, warehouse_id in warehouse_ids.items():
                grants[warehouse_id].can_read = True
                grants[warehouse_id].can_select = False
                grants[warehouse_id].can_reserve = False
                grants[warehouse_id].can_ship = name == "W"
                grants[warehouse_id].can_receive = name == "W2"
            await session.commit()

        async def current_rights():
            async with pg_factory() as session:
                rows = (await session.execute(
                    select(WarehouseDirectory.name, WarehouseEmployeeAccess)
                    .join(WarehouseEmployeeAccess,
                          WarehouseEmployeeAccess.warehouse_id == WarehouseDirectory.id)
                    .where(
                        WarehouseDirectory.organization_id == org,
                        WarehouseEmployeeAccess.employee_id == employee_id,
                        WarehouseDirectory.name.in_(("W", "W2")),
                    )
                )).all()
                return {
                    name: (grant.can_read, grant.can_select, grant.can_reserve,
                           grant.can_ship, grant.can_receive)
                    for name, grant in rows
                }

        async def audit_count(request_key):
            async with pg_factory() as session:
                return await session.scalar(select(func.count()).select_from(Audit).where(
                    Audit.organization_id == org,
                    Audit.action == "wms.warehouse.ship_access.v1",
                    Audit.detail["request_key"].as_string() == request_key,
                ))

        initial_rights = await current_rights()
        assert initial_rights == {
            "W": (True, False, False, True, False),
            "W2": (True, False, False, False, True),
        }
        shipment_url = endpoint(org, facts["document_id"])
        admin_url = (
            f"/wms/organizations/{org}/warehouses/{warehouse_ids['W2']}"
            f"/employees/{employee_id}/ship-access"
        )
        initial = await api.get(admin_url)
        assert initial.status_code == 200, initial.text
        assert initial.json() == {
            "warehouse_id": warehouse_ids["W2"],
            "employee_id": employee_id,
            "can_ship": False,
            "revision": 0,
        }

        shipment = await request(worker, org, facts, [
            {"line_no": 2, "warehouse": "W2", "qty": "1.00"},
        ])
        denied = await worker.post(shipment_url, json=shipment)
        assert denied.status_code == 403, denied.text
        async with pg_factory() as session:
            assert await session.scalar(select(func.count()).select_from(PhysicalShipmentAct)) == 0
            assert await session.scalar(select(func.count()).select_from(StockMovement).where(
                StockMovement.organization_id == org,
                StockMovement.warehouse == "W2",
                StockMovement.kind == "out",
            )) == 0

        grant_command = {
            "request_key": str(uuid4()),
            "expected_revision": initial.json()["revision"],
            "can_ship": True,
        }
        granted = await api.put(admin_url, json=grant_command)
        assert granted.status_code == 200, granted.text
        assert granted.json()["can_ship"] is True
        grant_replay = await api.put(admin_url, json=grant_command)
        assert grant_replay.status_code == 200 and grant_replay.json() == granted.json()
        assert await audit_count(grant_command["request_key"]) == 1
        assert (await api.get(admin_url)).json()["can_ship"] is True
        granted_rights = await current_rights()
        assert granted_rights["W"] == initial_rights["W"]
        assert granted_rights["W2"] == (True, False, False, True, True)

        issued = await worker.post(shipment_url, json=shipment)
        assert issued.status_code == 201, issued.text
        replay = await worker.post(shipment_url, json=shipment)
        assert replay.status_code == 201 and replay.json() == issued.json()
        act_id = issued.json()["act_id"]
        async with pg_factory() as session:
            acts = (await session.scalars(select(PhysicalShipmentAct).where(
                PhysicalShipmentAct.organization_id == org,
                PhysicalShipmentAct.source_key == shipment["source_key"],
            ))).all()
            assert len(acts) == 1
            lines = (await session.scalars(select(PhysicalShipmentLine).where(
                PhysicalShipmentLine.act_id == act_id,
            ))).all()
            assert len(lines) == 1 and lines[0].warehouse == "W2"
            movements = (await session.scalars(select(StockMovement).where(
                StockMovement.organization_id == org,
                StockMovement.kind == "out",
                StockMovement.doc_ref == f"physical-act:{act_id}",
            ))).all()
            assert len(movements) == 1
            assert (movements[0].warehouse, movements[0].qty) == ("W2", 1)

        revoke_command = {
            "request_key": str(uuid4()),
            "expected_revision": granted.json()["revision"],
            "can_ship": False,
        }
        revoked = await api.put(admin_url, json=revoke_command)
        assert revoked.status_code == 200 and revoked.json()["can_ship"] is False, revoked.text
        revoke_replay = await api.put(admin_url, json=revoke_command)
        assert revoke_replay.status_code == 200 and revoke_replay.json() == revoked.json()
        assert await audit_count(revoke_command["request_key"]) == 1

        stale_grant = await api.put(admin_url, json=grant_command)
        assert stale_grant.status_code == 200 and stale_grant.json() == granted.json()
        current = await api.get(admin_url)
        assert current.status_code == 200 and current.json()["can_ship"] is False
        assert await current_rights() == initial_rights
        assert await audit_count(grant_command["request_key"]) == 1

        next_shipment = await request(worker, org, facts, [
            {"line_no": 2, "warehouse": "W2", "qty": "1.00"},
        ])
        denied_after_revoke = await worker.post(shipment_url, json=next_shipment)
        assert denied_after_revoke.status_code == 403, denied_after_revoke.text
        async with pg_factory() as session:
            assert await session.scalar(select(func.count()).select_from(PhysicalShipmentAct).where(
                PhysicalShipmentAct.organization_id == org,
            )) == 1
            assert await session.scalar(select(func.count()).select_from(StockMovement).where(
                StockMovement.organization_id == org,
                StockMovement.warehouse == "W2",
                StockMovement.kind == "out",
            )) == 1
