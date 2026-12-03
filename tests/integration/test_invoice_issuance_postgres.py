"""Actual issuance against the frozen proposal in a fresh test-owned PostgreSQL DB."""

import asyncio
from copy import deepcopy
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from core.domain.models import OutboxEvent, Sku
from core.runtime.app import create_app
from core.runtime.deps import get_session
from modules.accounting.models import AccessGrant
from modules.sales import documents
from modules.sales.accounting_ownership import DealOwnership
from modules.sales.client_document_register import DealClientBinding, preview_snapshot
from modules.sales.document_branding import DocumentBrandingRevision
from modules.sales.invoice_issuance import InvoiceIssuanceReceipt, verified_receipt
from modules.sales.mail_models import OutgoingEmail
from modules.sales.models import Deal, DealDocument, DealItem
from modules.wms.models import ReservationVersion, StockMovement, Task
from tests.accounting.test_postgres import pg_factory  # noqa: F401
from tests.test_document_failure_paths import exercise_legacy_package_invoice_selection
from tests.test_invoice_issuance import command, create, erp_money_flow, physical_profile, seed
from tests.test_sales_contract import exercise_contract_invoice_selection


@pytest_asyncio.fixture
async def issuance_pg(pg_factory):  # noqa: F811
    factory = pg_factory
    async with factory() as session:
        conn = await session.connection()
        tables = {Sku.__table__, DealItem.__table__, OutgoingEmail.__table__, DocumentBrandingRevision.__table__}
        pending = list(tables)
        while pending:
            for fk in pending.pop().foreign_keys:
                target = fk.column.table
                if target not in tables:
                    tables.add(target)
                    pending.append(target)
        await conn.run_sync(lambda c: Sku.metadata.create_all(c, tables=list(tables), checkfirst=True))
        await session.commit()
    app = create_app()
    app.state.core.services.db.session_factory = factory

    async def request_session():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_session] = request_session
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"X-User": "issuer", "X-User-Roles": "director"},
    ) as client:
        yield client, factory


async def test_pg_repeat_order_uses_current_catalog_price_and_keeps_original_invoice(issuance_pg):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from core.domain.installation import CrmRepeatOrderSource
    from core.domain.models import Counterparty, User
    from modules.hr.models import Employee
    from modules.sales.models import CrmClient
    from tests.test_catalog_invoice_issuance import (
        _catalog_body,
        _grant_invoice_access,
        _publish_catalog_price,
    )

    api, factory = issuance_pg
    today = datetime.now(ZoneInfo("Europe/Minsk")).date()
    async with factory() as session:
        ids, base = await seed(api, session)
        old_price = await _publish_catalog_price(session, ids, gross_unit="100.00")
    await _grant_invoice_access(api, ids)
    original_command, preview = await command(api, ids, _catalog_body(base, old_price))
    assert preview["amount"] == "200.00"
    issued = await create(api, ids, original_command)
    assert issued.status_code == 201, issued.text
    invoice_id = issued.json()["document"]["id"]

    seller = "repeat-order-seller"
    async with factory() as session:
        document = await session.get(DealDocument, invoice_id)
        original = deepcopy(document.snapshot_json), document.original_html, document.content_sha256
        current_price = await _publish_catalog_price(
            session, ids, expected_revision=1, gross_unit="125.00", effective_from=today,
        )
        employee = Employee(full_name="Synthetic repeat order seller", department="Продажи", status="active")
        session.add(employee)
        await session.flush()
        buyer = await session.get(Counterparty, ids["buyer"])
        client = CrmClient(
            name=buyer.name, name_key=buyer.name.casefold(), unp=buyer.unp, counterparty_id=buyer.id,
            owner_id=employee.id, request_key=str(uuid4()), request_hash="0" * 64, created_by=seller,
        )
        session.add_all([
            client,
            User(
                username=seller, full_name=employee.full_name, employee_id=employee.id,
                role="sales", department="Продажи", deal_visibility="own", status="active",
            ),
            AccessGrant(organization_id=ids["org"], subject=seller, role="reader"),
        ])
        await session.flush()
        source = await session.get(Deal, ids["deal"])
        source.crm_client_id = client.id
        source.counterparty_id = buyer.id
        source.owner_id = employee.id
        client_id = client.id
        await session.commit()

    headers = {"X-User": seller, "X-User-Roles": "sales"}
    source_path = f"/sales/deals/{ids['deal']}"
    context = await api.get(source_path + "/repeat-order-context", headers=headers)
    assert context.status_code == 200, context.text
    scope = context.json()
    body = {**scope, "request_key": str(uuid4())}
    repeat_path = source_path + "/repeat-order"
    created, replay = await asyncio.gather(
        api.post(repeat_path, json=body, headers=headers),
        api.post(repeat_path, json=body, headers=headers),
    )
    assert created.status_code == replay.status_code == 201, (created.text, replay.text)
    target_id = created.json()["id"]
    assert target_id != ids["deal"] and replay.json()["id"] == target_id
    assert (created.json()["crm_client_id"], created.json()["funnel"], created.json()["stage"]) == (
        client_id, "repeat_clients", "rp_request",
    )

    target_path = f"/sales/deals/{target_id}"
    scope_query = {
        "expected_organization_id": scope["organization_id"],
        "expected_installation_revision": scope["installation_revision"],
    }
    history = await api.get(
        target_path + "/repeat-last-order", params={**scope_query, "repeat_context_version": "1"}, headers=headers,
    )
    assert history.status_code == 200, history.text
    envelope = history.json()
    assert (envelope["source"]["id"], envelope["target"]["id"]) == (ids["deal"], target_id)
    source_item, = envelope["items"]
    assert (source_item["id"], source_item["sku_id"]) == (ids["item"], ids["sku"])
    price_context = await api.get(
        target_path + "/catalog-price-context", params={**scope_query, "context_version": "2"}, headers=headers,
    )
    assert price_context.status_code == 200, price_context.text
    selection = {
        "version_id": current_price.id, "content_digest": current_price.content_digest,
        "currency": "BYN", "selected_on": today.isoformat(),
    }
    add_command = {
        "sku_id": ids["sku"], "qty": source_item["qty"], "request_key": str(uuid4()),
        "catalog_context": {
            **envelope["catalog_context"], "version": 2, "expected_principal": price_context.json()["current_principal"],
        },
        "repeat_context": {
            "version": 1, "source": envelope["source"], "target": envelope["target"], "source_item": source_item,
        },
        "catalog_price_selection": selection,
    }
    stale = await api.post(target_path + "/items/catalog-v2", headers=headers, json={
        **add_command, "catalog_price_selection": {**selection, "version_id": old_price.id,
                                                    "content_digest": old_price.content_digest},
    })
    assert stale.status_code == 409, stale.text
    added = await api.post(target_path + "/items/catalog-v2", headers=headers, json=add_command)
    assert added.status_code == 201, added.text
    assert added.json()["catalog_price"]["gross_unit"] == "125.00"
    assert added.json()["catalog_price"]["version_id"] == current_price.id
    item_replay = await api.post(target_path + "/items/catalog-v2", headers=headers, json=add_command)
    assert item_replay.status_code == 201 and item_replay.json() == added.json(), item_replay.text

    async with factory() as session:
        attempts = await session.scalars(select(CrmRepeatOrderSource.deal_id).where(
            CrmRepeatOrderSource.source_deal_id == ids["deal"],
        ))
        assert attempts.all() == [target_id]
        items = await session.scalars(select(DealItem.id).where(DealItem.deal_id == target_id))
        assert items.all() == [added.json()["id"]]
        document = await session.get(DealDocument, invoice_id)
        assert (document.snapshot_json, document.original_html, document.content_sha256) == original


async def test_pg_contract_invoice_selection_and_cancelled_approval(issuance_pg):
    api, factory = issuance_pg
    async with factory() as session:
        await exercise_contract_invoice_selection(api, session, cancel=True)


async def test_pg_selected_contract_invoice_keeps_original_quantity(issuance_pg):
    api, factory = issuance_pg
    async with factory() as session:
        await exercise_contract_invoice_selection(api, session, changed_quantity=True)


async def test_pg_legacy_contract_package_requires_exact_invoice(issuance_pg):
    api, factory = issuance_pg
    async with factory() as session:
        await exercise_legacy_package_invoice_selection(api, session)


async def test_pg_physical_profile_patch_stale_issue_and_frozen_replay(issuance_pg):
    client, factory = issuance_pg
    async with factory() as session:
        ids, base = await seed(client, session, qty="3", suffix=uuid4().hex[:8], reserve_access=True)
    path = f"/system/sku/{ids['code']}"
    first = await client.patch(path, json={"attributes": {"unit_physical": physical_profile()}})
    assert first.status_code == 200, first.text
    stale_command, stale_preview = await command(client, ids, base, key=uuid4().hex)
    line = stale_preview["lines"][0]
    assert (line["net_mass_total_g"], line["packed_mass_total_g"],
            line["estimated_packages"], line["total"]) == (1500, 1650, 2, "360.00")
    changed = await client.patch(path, json={
        "attributes": {"unit_physical": physical_profile(net=600, packed=650)}})
    assert changed.status_code == 200, changed.text
    stale = await create(client, ids, stale_command)
    assert stale.status_code == 409, stale.text
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(InvoiceIssuanceReceipt)) == 0
    restored = await client.patch(path, json={"attributes": {"unit_physical": physical_profile()}})
    assert restored.status_code == 200, restored.text
    current_command, current_preview = await command(client, ids, base, key=uuid4().hex)
    assert current_preview["lines"][0]["net_mass_total_g"] == 1500
    issued = await create(client, ids, current_command)
    assert issued.status_code == 201, issued.text
    async with factory() as session:
        doc = await session.get(DealDocument, issued.json()["document"]["id"])
        receipt = await verified_receipt(session, doc, ids["org"])
        frozen, original = deepcopy(doc.snapshot_json), doc.original_html
        content_sha, receipt_digest = doc.content_sha256, receipt.snapshot_digest
    assert receipt_digest == documents.digest(frozen)
    edited = await client.patch(path, json={
        "attributes": {"unit_physical": physical_profile(net=None, packed=None, package=None)}})
    assert edited.status_code == 200, edited.text
    replay = await create(client, ids, current_command)
    assert replay.status_code == 200 and replay.json()["replayed"], replay.text
    async with factory() as session:
        doc = await session.get(DealDocument, issued.json()["document"]["id"])
        receipt = await verified_receipt(session, doc, ids["org"])
        assert doc.snapshot_json == frozen and doc.original_html == original
        assert doc.content_sha256 == content_sha and receipt.snapshot_digest == receipt_digest


async def test_pg_concurrent_unit_and_profile_patches_serialize_coherent_sku(issuance_pg):
    client, factory = issuance_pg
    async with factory() as session:
        ids, _ = await seed(client, session, suffix=uuid4().hex[:8])
    async with factory() as holder:
        await holder.scalar(select(Sku).where(Sku.id == ids["sku"]).with_for_update())
        holder_pid = await holder.scalar(text("SELECT pg_backend_pid()"))
        path = f"/system/sku/{ids['code']}"
        unit_task = asyncio.create_task(client.patch(path, json={"unit": "компл"}))
        profile_task = asyncio.create_task(client.patch(path, json={
            "attributes": {"unit_physical": physical_profile()}}))
        try:
            for _ in range(500):
                async with factory() as observer:
                    blocked = await observer.scalar(text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE datname = current_database() AND pid <> :holder "
                        "AND wait_event_type = 'Lock' AND query ILIKE '%FROM sku%' "
                        "AND query ILIKE '%FOR UPDATE%'"
                    ), {"holder": holder_pid})
                if blocked == 2:
                    break
                if unit_task.done() or profile_task.done():
                    pytest.fail("A SKU PATCH finished before the held row lock was released")
                await asyncio.sleep(0.02)
            else:
                pytest.fail("Both SKU PATCH requests did not wait on the PostgreSQL row lock")
        finally:
            await holder.commit()
            try:
                unit_result, profile_result = await asyncio.wait_for(
                    asyncio.gather(unit_task, profile_task, return_exceptions=True), timeout=20)
            except TimeoutError:
                unit_task.cancel()
                profile_task.cancel()
                await asyncio.gather(unit_task, profile_task, return_exceptions=True)
                raise
    assert not isinstance(unit_result, BaseException) and not isinstance(profile_result, BaseException)
    assert sorted([unit_result.status_code, profile_result.status_code]) == [200, 422], (
        unit_result.text, profile_result.text)
    async with factory() as session:
        sku = await session.get(Sku, ids["sku"])
        if sku.unit == "компл":
            assert "unit_physical" not in sku.attributes
        else:
            assert sku.unit == "шт" and sku.attributes["unit_physical"] == physical_profile()
        assert await session.scalar(select(func.count()).select_from(OutboxEvent).where(
            OutboxEvent.event_type == "reference.sku.changed")) == 1


async def test_pg_long_author_issue_reserve_delivery_and_truncate_guard(issuance_pg):
    from core.services.eventbus import OutboxEventBus
    from modules.accounting.gateway import AccountingService
    from modules.sales.reservation_source import SalesReservationSource
    from modules.wms.events import on_stock_reserved
    from tests.test_catalog_invoice_issuance import _grant_invoice_access

    client, factory = issuance_pg
    async with factory() as session:
        ids, base = await seed(client, session, suffix=uuid4().hex[:8], wms_enabled=True)
        # Exercise the maximum username accepted by the persisted CRM identity.
        actor = "issuer-" + "x" * 121
        session.add(AccessGrant(organization_id=ids["org"], subject=actor, role="chief"))
        await session.commit()
    client.headers["X-User"] = actor
    await _grant_invoice_access(client, ids, username=actor)
    cmd, _ = await command(client, ids, base, key=uuid4().hex)
    issued = await create(client, ids, cmd)
    assert issued.status_code == 201, issued.text
    doc_id = issued.json()["document"]["id"]
    async with factory() as session:
        assert (await session.get(DealDocument, doc_id)).issued_by == actor
        assert (await session.get(InvoiceIssuanceReceipt, doc_id)).actor == actor
        for sql in ("TRUNCATE sales.invoice_issuance_receipt", "DELETE FROM sales.invoice_issuance_receipt"):
            with pytest.raises(DBAPIError, match="immutable"):
                await session.execute(text(sql))
            await session.rollback()
        assert await session.get(InvoiceIssuanceReceipt, doc_id) is not None
    bus = OutboxEventBus()
    bus.subscribe("sales.stock.reserved", on_stock_reserved)
    services = create_app().state.core.services
    services.accounting = AccountingService()
    services.sales_source = SalesReservationSource()
    assert await bus.relay_pending(factory, services, event_types=("sales.stock.reserved",)) == 1
    assert await bus.relay_pending(factory, services, event_types=("sales.stock.reserved",)) == 0
    replay = await create(client, ids, cmd)
    assert replay.status_code == 200 and replay.json()["replayed"]
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(Task)) == 1
        assert await session.scalar(select(func.count()).select_from(ReservationVersion)) == 1
        assert await session.scalar(select(func.count()).select_from(StockMovement)) == 1


async def test_pg_erp_invoice_bank_receipt_refund_and_reconciliation(issuance_pg):
    client, factory = issuance_pg
    async with factory() as session:
        await erp_money_flow(client, session)


async def test_pg_invoice_logo_freezes_with_verified_receipt(issuance_pg):
    from tests.test_sales_contract import _logo_original_flow

    client, factory = issuance_pg
    async with factory() as session:
        await _logo_original_flow(client, session)


async def test_pg_stored_reservation_rejects_nan_at_database_boundary(issuance_pg):
    from decimal import Decimal

    _, factory = issuance_pg
    async with factory() as session:
        session.add(ReservationVersion(organization_id=1, source="invalid-nan", version=1,
            sku_code="A", warehouse="W", qty=Decimal("NaN"), evidence="Synthetic invalid", actor="tester"))
        with pytest.raises(DBAPIError, match="wms_reservation_valid"):
            await session.flush()
        await session.rollback()
        assert await session.scalar(select(func.count()).select_from(ReservationVersion)) == 0


async def test_pg_concurrent_same_key_produces_one_receipt_and_sql_immutability(issuance_pg):
    client, factory = issuance_pg
    async with factory() as session:
        ids, base = await seed(client, session, suffix=uuid4().hex[:8], reserve_access=True)
    cmd, _ = await command(client, ids, base, key=uuid4().hex)
    first, second = await asyncio.gather(create(client, ids, cmd), create(client, ids, cmd))
    assert sorted([first.status_code, second.status_code]) == [200, 201], (first.text, second.text)
    doc_id = first.json()["document"]["id"]
    assert second.json()["document"]["id"] == doc_id
    async with factory() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(InvoiceIssuanceReceipt)
                .where(InvoiceIssuanceReceipt.document_id == doc_id)
            )
            == 1
        )
        with pytest.raises(DBAPIError, match="immutable"):
            await session.execute(
                text("UPDATE sales.invoice_issuance_receipt SET actor=actor WHERE document_id=:id"),
                {"id": doc_id},
            )
        await session.rollback()


async def test_pg_parallel_invoices_cannot_overissue_same_org_stock(issuance_pg):
    client, factory = issuance_pg
    async with factory() as session:
        ids, base = await seed(client, session, physical="3", suffix=uuid4().hex[:8], reserve_access=True)
        other = Deal(
            number=uuid4().hex, title="Competing invoice", counterparty="Ignored", amount=0
        )
        session.add(other)
        await session.flush()
        line = DealItem(deal_id=other.id, sku_id=ids["sku"], qty=2)
        session.add(line)
        session.add(
            DealOwnership(
                deal_id=other.id,
                organization_id=ids["org"],
                snapshot={},
                evidence="Synthetic",
                actor="issuer",
            )
        )
        await session.flush()
        session.add(
            DealClientBinding(
                deal_id=other.id,
                organization_id=ids["org"],
                counterparty_id=ids["buyer"],
                snapshot=await preview_snapshot(session, ids["org"], other, ids["buyer"]),
                evidence="Synthetic",
                actor="issuer",
            )
        )
        await session.commit()
        second_ids = {**ids, "deal": other.id, "item": line.id}
    first_cmd, _ = await command(client, ids, base, key=uuid4().hex)
    other_base = {
        **base,
        "pricing": [
            {"item_id": second_ids["item"], "unit_price_net": "100.00", "vat_rate": "20.00"}
        ],
    }
    second_cmd, _ = await command(client, second_ids, other_base, key=uuid4().hex)
    results = await asyncio.gather(
        create(client, ids, first_cmd), create(client, second_ids, second_cmd)
    )
    assert sorted(r.status_code for r in results) == [201, 409], [r.text for r in results]
    async with factory() as session:
        assert (
            await session.scalar(
                select(func.sum(ReservationVersion.qty)).where(
                    ReservationVersion.organization_id == ids["org"]
                )
            )
            == 2
        )

@pytest.mark.parametrize("mixed_legacy", [False, True])
async def test_pg_concurrent_expiry_ticks_emit_one_reminder(issuance_pg, monkeypatch, mixed_legacy):
    from datetime import date, datetime, time, timezone

    from core.domain.models import OutboxEvent
    from modules.sales.reserve import tick_invoice_reserve

    client, factory = issuance_pg
    legacy_deal_id = None
    async with factory() as setup:
        ids, base = await seed(client, setup, suffix=uuid4().hex[:8], reserve_access=True)
        if mixed_legacy:
            legacy = Deal(number=uuid4().hex, title="Synthetic legacy", counterparty="Synthetic")
            setup.add(legacy)
            await setup.flush()
            legacy_deal_id = legacy.id
            setup.add(DealOwnership(deal_id=legacy.id, organization_id=ids["org"],
                snapshot={}, evidence="Synthetic mixed sweep", actor="issuer"))
            setup.add(DealDocument(deal_id=legacy.id, kind="invoice", number="LEGACY",
                status="draft", reserve_status="reserved", valid_until=date(2099, 1, 1)))
            await setup.commit()
    cmd, _ = await command(client, ids, base, key=uuid4().hex)
    issued = await create(client, ids, cmd)
    assert issued.status_code == 201, issued.text
    doc_id = issued.json()["document"]["id"]
    async with factory() as read:
        doc = await read.get(DealDocument, doc_id)
        moment = datetime.combine(doc.valid_until, time(12), timezone.utc)
    monkeypatch.setattr("modules.sales.reserve._utcnow", lambda: moment)
    services = client._transport.app.state.core.services
    ready, release, started = asyncio.Event(), asyncio.Event(), asyncio.Event()
    pids = {}

    async def first():
        async with factory() as session:
            pids["first"] = await session.scalar(text("select pg_backend_pid()"))
            if mixed_legacy:
                await services.accounting.lock_event_organization(session, ids["org"])
            else:
                await tick_invoice_reserve(session, services)
            await session.flush()
            ready.set()
            await asyncio.wait_for(release.wait(), 15)
            if mixed_legacy:
                from modules.sales.documents import lock_deal
                await lock_deal(session, legacy_deal_id)
            await session.commit()

    async def second():
        async with factory() as session:
            pids["second"] = await session.scalar(text("select pg_backend_pid()"))
            started.set()
            await tick_invoice_reserve(session, services)
            await session.commit()

    first_task = asyncio.create_task(first())
    second_task = None
    try:
        await asyncio.wait_for(ready.wait(), 15)
        second_task = asyncio.create_task(second())
        await asyncio.wait_for(started.wait(), 15)
        async with factory() as observer:
            for _ in range(100):
                blockers = await observer.scalar(text("select pg_blocking_pids(:pid)"), {"pid": pids["second"]})
                if pids["first"] in blockers:
                    break
                await asyncio.sleep(.02)
            else:
                pytest.fail("Second expiry tick did not wait on the first PostgreSQL transaction")
        assert pids["first"] != pids["second"]
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(first_task, *([second_task] if second_task else [])), 20)
    async with factory() as check:
        assert await check.scalar(select(func.count()).select_from(OutboxEvent).where(
            OutboxEvent.event_type == "sales.invoice.expiring")) == 1
        doc = await check.get(DealDocument, doc_id)
        assert doc.status == "issued" and doc.reserve_status == "reserved" and doc.reminded_at is not None


async def test_pg_concurrent_cancelled_replacement_replay_uses_current_original(issuance_pg, monkeypatch):
    from tests.test_document_concurrency import test_concurrent_revision_and_issue_cannot_duplicate

    api, factory = issuance_pg
    async with factory() as session:
        ids, base = await seed(api, session, reserve_access=True)
    await test_concurrent_revision_and_issue_cannot_duplicate((api, factory, ids, base), monkeypatch)
