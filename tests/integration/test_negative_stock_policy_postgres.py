import asyncio
import os
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from core.db.base import Base
from core.runtime.app import create_app
from core.runtime.deps import get_session
from core.services.auth import CurrentUser
from modules.accounting.gateway import AccountingService
from modules.wms.invoice_reservations import invoice_availability
from modules.wms.models import StockMovement
from modules.wms.warehouse_catalog import WarehouseStockPolicyUpdate, update_stock_policy
from tests.test_invoice_physical_shipments import endpoint, request
from tests.test_warehouse_execution_mode import document_path, prepared


@pytest_asyncio.fixture
async def pg_book_api():
    target=os.environ.get("NEGATIVE_STOCK_TEST_PG_URL")
    if not target:
        pytest.skip("Set owned local NEGATIVE_STOCK_TEST_PG_URL for PostgreSQL checks")
    url=make_url(target)
    assert url.host=="127.0.0.1" and url.database=="postgres" and url.port
    engine=create_async_engine(url)
    async with engine.begin() as connection:
        for schema in sorted({t.schema for t in Base.metadata.tables.values() if t.schema}):
            assert schema.replace("_","").isalnum()
            await connection.execute(text('CREATE SCHEMA IF NOT EXISTS "'+schema+'"'))
        await connection.run_sync(Base.metadata.create_all)
    factory=async_sessionmaker(engine,expire_on_commit=False)
    app=create_app()
    app.state.core.services.db.session_factory=factory
    async def sessions():
        async with factory() as session:
            yield session
    app.dependency_overrides[get_session]=sessions
    async with AsyncClient(transport=ASGITransport(app=app),base_url="http://test",headers={"X-User":"allocator","X-User-Roles":"director"}) as api:
        yield factory,api,app.state.core
    async with engine.begin() as connection:
        for schema in sorted({t.schema for t in Base.metadata.tables.values() if t.schema}):
            await connection.execute(text('DROP SCHEMA "'+schema+'" CASCADE'))
        await connection.run_sync(Base.metadata.drop_all)
    await engine.dispose()

async def wait_for_book_lock(factory, blocker):
    pid = await blocker.scalar(text("SELECT pg_backend_pid()"))
    async with factory() as observer:
        for _ in range(100):
            blocked = await observer.scalar(text(
                "SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE :pid=ANY(pg_blocking_pids(pid)))"
            ), {"pid": pid})
            if blocked:
                return
            await asyncio.sleep(0.05)
    raise AssertionError("The outbound request never waited for the PostgreSQL book lock")


@pytest.mark.parametrize("wms", [False, True])
async def test_two_competing_shipments_do_not_overdraw(pg_book_api, wms):
    factory, api, _ = pg_book_api
    async with factory() as session:
        org, facts, _ = await prepared(api, session, wms)
        session.add(StockMovement(
            organization_id=org, sku_code="A", warehouse="W", kind="out", qty=9, reason="shipment",
        ))
        await session.commit()
    path = endpoint(org, facts["document_id"]) if wms else document_path(org, facts)
    first = await request(api, org, facts, preview_path=path + "/preview")
    second = {**first, "source_key": str(uuid4())}

    async with factory() as blocker:
        await AccountingService().lock_event_organization(blocker, org)
        tasks = [asyncio.create_task(api.post(path, json=body)) for body in (first, second)]
        try:
            await wait_for_book_lock(factory, blocker)
            await blocker.rollback()
            results = await asyncio.wait_for(asyncio.gather(*tasks), 20)
            assert sorted(result.status_code for result in results) == [201, 409], [result.text for result in results]
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    async with factory.begin() as session:
        state = await invoice_availability(session, org, ["A"])
        assert next(row for row in state["rows"] if row["warehouse"] == "W")["physical"] == "0.00"

async def test_policy_switch_serializes_with_outbound_guard(pg_book_api):
    factory, api, core = pg_book_api
    async with factory() as session:
        org, facts, warehouse = await prepared(api, session, False)
        warehouse.prohibit_negative_stock = False
        warehouse_id = warehouse.id
        session.add(StockMovement(
            organization_id=org, sku_code="A", warehouse="W", kind="out", qty=10, reason="shipment",
        ))
        await session.commit()
    path = document_path(org, facts)
    body = await request(api, org, facts, preview_path=path + "/preview")

    async with factory() as setter:
        await update_stock_policy(
            org, warehouse_id,
            WarehouseStockPolicyUpdate(expected_prohibit_negative_stock=False, prohibit_negative_stock=True),
            session=setter, core=core, user=CurrentUser("allocator", ["director"]),
        )
        pending = asyncio.create_task(api.post(path, json=body))
        try:
            await wait_for_book_lock(factory, setter)
            await setter.commit()
            result = await asyncio.wait_for(pending, 20)
            assert result.status_code == 409, result.text
            assert result.json()["detail"]["code"] == "stock_shortage", result.text
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
    async with factory.begin() as session:
        state = await invoice_availability(session, org, ["A"])
        assert next(row for row in state["rows"] if row["warehouse"] == "W")["physical"] == "0.00"

async def test_additive_policy_migration_default_and_downgrade_guard(pg_book_api):
    import importlib.util

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy.exc import DBAPIError
    factory,api,core=pg_book_api
    async with factory() as session:
        _, _, warehouse = await prepared(api, session, False)
        wid=warehouse.id
        await session.commit()
    path=__import__("pathlib").Path("migrations/versions/0194_warehouse_negative_stock_policy.py")
    spec=importlib.util.spec_from_file_location("policy_migration_118",path)
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    async with factory() as session:
        await session.execute(text("ALTER TABLE wms.warehouse_directory DROP COLUMN prohibit_negative_stock"))
        connection=await session.connection()
        def upgrade(conn):
            module.op=Operations(MigrationContext.configure(conn))
            module.upgrade()
        await connection.run_sync(upgrade)
        assert await session.scalar(text("SELECT prohibit_negative_stock FROM wms.warehouse_directory WHERE id=:id"),{"id":wid}) is True
        await session.execute(text("UPDATE wms.warehouse_directory SET prohibit_negative_stock=false WHERE id=:id"),{"id":wid})
        await session.commit()
    async with factory() as session:
        connection=await session.connection()
        def downgrade(conn):
            module.op=Operations(MigrationContext.configure(conn))
            module.downgrade()
        with pytest.raises(DBAPIError) as caught:
            await connection.run_sync(downgrade)
        assert "Disable negative-stock exceptions before removing the policy" in str(caught.value)
        await session.rollback()
        assert await session.scalar(text("SELECT prohibit_negative_stock FROM wms.warehouse_directory WHERE id=:id"),{"id":wid}) is False
