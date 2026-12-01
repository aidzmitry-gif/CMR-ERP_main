"""CRM-FIN-Q3-001 G03a2: bounded picker DTO contract on an isolated database."""

from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select, update

from core.domain.installation import PlatformInstallation
from core.domain.models import OutboxEvent, Sku
from core.domain.reference import NomenclatureCategory
from core.services.shipping_payload import canonical_hash
from modules.accounting.models import AccessGrant, Organization
from modules.sales.models import Deal, DealItem, DealItemRequest
from modules.sales.schemas import DealItemCreate
from modules.wms.models import ReservationVersion, StockMovement, WarehouseDirectory


async def _native_seed(api, session):
    api.headers["X-User"] = "seller"
    api.headers["X-User-Roles"] = "director"
    organization = Organization(name="Учебная организация", unp="999000301")
    other = Organization(name="Другая организация", unp="999000302")
    sku = Sku(code="NATIVE-A", title="Проверенный товар", unit="шт")
    archived = Sku(code="NATIVE-OLD", title="Архив", unit="шт", is_active=False)
    session.add_all([organization, other, sku, archived])
    await session.flush()
    main = WarehouseDirectory(organization_id=organization.id, name="MAIN", title="Основной",
                              created_by="seller")
    foreign = WarehouseDirectory(organization_id=other.id, name="FOREIGN", title="Чужой",
                                 created_by="seller")
    session.add_all([main, foreign,
        AccessGrant(organization_id=organization.id, subject="seller", role="reader"),
        PlatformInstallation(id=1, revision=1, organization_id=organization.id,
                             organization_unp=organization.unp, request_id="synthetic",
                             command_digest="0" * 64, actor="seller"),
        StockMovement(organization_id=organization.id, sku_code=sku.code, warehouse="MAIN",
                      kind="in", qty="10", reason="receipt"),
        ReservationVersion(organization_id=organization.id, source="test", version=1,
                           sku_code=sku.code, warehouse="MAIN", qty="2", evidence="synthetic", actor="seller"),
        StockMovement(organization_id=other.id, sku_code=sku.code, warehouse="FOREIGN",
                      kind="in", qty="99", reason="receipt"),
    ])
    await session.commit()
    return organization.id, sku.id, archived.id, {"id": main.id, "name": main.name, "title": main.title}, {"id": foreign.id, "name": foreign.name, "title": foreign.title}


async def _grant_catalog_access(session, organization_id, warehouse_ids, *, can_select=True):
    from core.domain.models import User
    from modules.hr.models import Employee
    from modules.wms.models import WarehouseEmployeeAccess

    user = await session.scalar(select(User).where(User.username == "seller"))
    if user is None:
        employee = Employee(full_name="Synthetic catalog seller", status="active")
        session.add(employee)
        await session.flush()
        user = User(
            username="seller",
            full_name="Synthetic catalog seller",
            email=None,
            employee_id=employee.id,
            role="director",
            status="active",
        )
        session.add(user)
        await session.flush()
    existing = set((await session.scalars(select(WarehouseEmployeeAccess.warehouse_id).where(
        WarehouseEmployeeAccess.employee_id == user.employee_id,
        WarehouseEmployeeAccess.warehouse_id.in_(warehouse_ids),
    ))).all()) if warehouse_ids else set()
    session.add_all(
        WarehouseEmployeeAccess(
            warehouse_id=warehouse_id,
            employee_id=user.employee_id,
            can_read=True,
            can_select=can_select,
            can_reserve=False,
        )
        for warehouse_id in warehouse_ids if warehouse_id not in existing
    )
    await session.commit()


async def _catalog_item_seed(api, session):
    organization_id, sku_id, _, _, _ = await _native_seed(api, session)
    deal = Deal(number="CATALOG-ITEM-" + uuid4().hex[:8], title="Synthetic item request",
                counterparty="Synthetic buyer")
    session.add(deal)
    await session.commit()
    return organization_id, deal.id, sku_id


def _catalog_context(organization_id, revision=1):
    return {"organization_id": organization_id, "installation_revision": revision}


def _availability_body(org_id, sku_ids, warehouse=None, revision=1):
    return {"expected_organization_id": org_id, "expected_organization_revision": revision,
            "sku_ids": sku_ids, "warehouse": warehouse, "warehouse_query": ""}


async def test_native_catalog_list_then_selected_warehouse_is_observational(api, session):
    org, sku_id, _, warehouse, _ = await _native_seed(api, session)
    await _grant_catalog_access(session, org, [warehouse["id"]])
    listed = await api.post("/sales/catalog-availability", json=_availability_body(org, [sku_id]))
    assert listed.status_code == 200, listed.text
    assert listed.headers["cache-control"] == "private, no-store"
    assert listed.json()["availability"] is None and listed.json()["selected_warehouse"] is None
    assert listed.json()["warehouses"]["items"] == [{**warehouse, "is_active": True}]
    selected = await api.post("/sales/catalog-availability", json=_availability_body(org, [sku_id], warehouse))
    assert selected.status_code == 200, selected.text
    body = selected.json()
    assert body["organization"]["id"] == org and body["organization"]["revision"] == 1
    assert body["selected_warehouse"] == warehouse
    assert body["availability"]["source"] == "wms_physical"
    assert body["availability"]["rows"] == [{
        "sku_id": sku_id, "sku_code": "NATIVE-A", "warehouse": "MAIN",
        "prohibit_negative_stock": True, "physical": "10.00", "reserved": "2.00", "free": "8.00"}]
    assert set(body["availability"]["basis_by_warehouse"]) == {"MAIN"}
    assert len((await session.execute(select(ReservationVersion))).scalars().all()) == 1


async def test_native_catalog_rejects_invalid_or_archived_sku_before_gateway(api, session, monkeypatch):
    org, sku_id, archived_id, warehouse, _ = await _native_seed(api, session)
    await _grant_catalog_access(session, org, [warehouse["id"]])
    gateway = api._transport.app.state.core.services.wms_reservations
    from unittest.mock import AsyncMock
    spy = AsyncMock(wraps=gateway.invoice_availability)
    monkeypatch.setattr(gateway, "invoice_availability", spy)
    for ids, status in [([sku_id, archived_id], 409), ([sku_id, 999999], 409),
                        ([sku_id, sku_id], 422), ([2147483648], 422), (list(range(1, 102)), 422)]:
        response = await api.post("/sales/catalog-availability", json=_availability_body(org, ids, warehouse))
        assert response.status_code == status, response.text
    spy.assert_not_awaited()


async def test_native_catalog_rejects_foreign_warehouse_and_stale_revision(api, session):
    org, sku_id, _, warehouse, foreign = await _native_seed(api, session)
    await _grant_catalog_access(session, org, [warehouse["id"]])
    stale = await api.post("/sales/catalog-availability", json=_availability_body(org, [sku_id], warehouse, revision=2))
    assert stale.status_code == 409
    rejected = await api.post("/sales/catalog-availability", json=_availability_body(org, [sku_id], foreign))
    assert rejected.status_code == 403
    wrong_org = await api.post("/sales/catalog-availability", json=_availability_body(org + 1, [sku_id], warehouse))
    assert wrong_org.status_code == 409


async def test_native_catalog_rechecks_context_after_lock_and_before_response(api, session, monkeypatch):
    org, sku_id, _, warehouse, _ = await _native_seed(api, session)
    await _grant_catalog_access(session, org, [warehouse["id"]])
    import modules.sales.routes as sales_routes
    original = sales_routes.current_instance
    for stale_at in (2, 3):
        calls = 0
        async def changed(*args):
            nonlocal calls
            calls += 1
            result = await original(*args)
            return {**result, "revision": 2} if calls == stale_at else result
        monkeypatch.setattr(sales_routes, "current_instance", changed)
        response = await api.post("/sales/catalog-availability", json=_availability_body(org, [sku_id], warehouse))
        assert response.status_code == 409 and calls >= stale_at
    monkeypatch.setattr(sales_routes, "current_instance", original)


async def test_picker_excludes_archived_and_demo_skus(api, session):
    session.add_all([
        Sku(code="LIVE", title="Рабочий товар", unit="шт"),
        Sku(code="OLD", title="Архивный товар", unit="шт", is_active=False),
        Sku(code="DEMO", title="Позиция (демо)", unit="шт"),
    ])
    await session.commit()
    rows = (await api.get("/sales/skus?for_picker=1")).json()
    assert [row["code"] for row in rows] == ["LIVE"]
    ordinary_fields = {"id", "code", "title", "unit", "category_id", "category_name", "voltage_v", "capacity_ah"}
    assert set(rows[0]) == ordinary_fields | {"category_path"}
    assert rows[0]["category_path"] == []
    assert rows[0]["voltage_v"] is None and rows[0]["capacity_ah"] is None
    ordinary = (await api.get("/sales/skus")).json()
    assert {row["code"] for row in ordinary} == {"LIVE", "OLD", "DEMO"}
    assert all(set(row) == ordinary_fields for row in ordinary)


async def test_picker_explicit_and_inherited_measures(api, session):
    parent = NomenclatureCategory(code="BAT", name="Батареи", attributes={"voltage_v": "12", "capacity_ah": "45"})
    session.add(parent)
    await session.flush()
    child = NomenclatureCategory(code="LFP", name="LiFePO4", parent_id=parent.id, attributes={"capacity": "32000mAh"})
    session.add(child)
    await session.flush()
    session.add_all([
        Sku(code="INHERITED", title="Наследуемый", unit="шт", category_id=child.id),
        Sku(code="OWN", title="Свой", unit="шт", category_id=child.id,
            attributes={"voltage": "3.2В", "capacity_ah": "5"}),
    ])
    await session.commit()
    rows = {row["code"]: row for row in (await api.get("/sales/skus?for_picker=1")).json()}
    assert (rows["INHERITED"]["category_id"], rows["INHERITED"]["category_name"]) == (child.id, "LiFePO4")
    assert rows["INHERITED"]["category_path"] == [{"id": parent.id, "name": parent.name},
                                                  {"id": child.id, "name": child.name}]
    assert (rows["INHERITED"]["voltage_v"], rows["INHERITED"]["capacity_ah"]) == (12, 32)
    assert (rows["OWN"]["voltage_v"], rows["OWN"]["capacity_ah"]) == (3.2, 5)


async def test_picker_rejects_ambiguous_or_invalid_measures(api, session):
    attrs = [
        {"voltage": "24kV", "capacity": "10"},
        {"voltage_v": "0", "capacity_ah": "-1"},
        {"voltage_v": "NaN", "capacity_ah": "inf"},
        {"voltage": "АКБ 48V", "capacity": "3Wh"},
        {"voltage_v": "9" * 400, "capacity_ah": "9" * 400},
        {"voltage_v": "0." + "0" * 400 + "1", "capacity_ah": "0." + "0" * 400 + "1"},
    ]
    session.add_all(Sku(code=f"BAD-{i}", title="Товар 48V 100Ah", unit="шт", attributes=attr)
                    for i, attr in enumerate(attrs))
    await session.commit()
    rows = (await api.get("/sales/skus?for_picker=1")).json()
    assert len(rows) == 6
    assert all(row["voltage_v"] is None and row["capacity_ah"] is None for row in rows)


async def test_picker_skips_inactive_category(api, session):
    category = NomenclatureCategory(code="OLD-CAT", name="Старая группа", is_active=False,
                                    attributes={"voltage_v": 24})
    session.add(category)
    await session.flush()
    session.add(Sku(code="OLD-GROUP", title="Товар группы", unit="шт", category_id=category.id))
    await session.commit()
    assert (await api.get("/sales/skus?for_picker=1")).json() == []


@pytest.mark.parametrize("broken", ["inactive_parent", "cycle"])
async def test_picker_falls_back_to_leaf_when_category_path_is_broken(api, session, broken):
    parent = NomenclatureCategory(code="PARENT", name="Не показывать", is_active=broken != "inactive_parent")
    session.add(parent)
    await session.flush()
    child = NomenclatureCategory(code="CHILD", name="Подгруппа", parent_id=parent.id)
    session.add(child)
    await session.flush()
    if broken == "cycle":
        parent.parent_id = child.id
    session.add(Sku(code="SKU", title="Товар подгруппы", unit="шт", category_id=child.id))
    await session.commit()
    response = await api.get("/sales/skus?for_picker=1")
    assert response.status_code == 200, response.text
    assert response.json()[0]["category_path"] == [{"id": child.id, "name": child.name}]


def test_deal_item_catalog_context_is_strict_and_requires_uuid_request():
    legacy = DealItemCreate.model_validate({"sku_id": 1, "qty": "1.00"})
    assert "catalog_context" not in legacy.model_fields_set
    valid = DealItemCreate.model_validate({
        "sku_id": 1, "qty": "1.00", "request_key": str(uuid4()),
        "catalog_context": _catalog_context(9),
    })
    assert valid.catalog_context.model_dump(mode="json") == {
        "organization_id": 9, "installation_revision": 1,
    }
    invalid_requests = [
        {"sku_id": 1, "catalog_context": None},
        {"sku_id": 1, "catalog_context": _catalog_context(9)},
        {"sku_id": 1, "request_key": str(uuid4()), "catalog_context": {}},
        {"sku_id": 1, "request_key": str(uuid4()),
         "catalog_context": {**_catalog_context(9), "unexpected": True}},
        {"sku_id": 1, "request_key": str(uuid4()),
         "catalog_context": {"organization_id": True, "installation_revision": 1}},
        {"sku_id": 1, "request_key": str(uuid4()),
         "catalog_context": {"organization_id": "9", "installation_revision": 1}},
        {"sku_id": 1, "request_key": str(uuid4()),
         "catalog_context": {"organization_id": 9, "installation_revision": False}},
        {"sku_id": 1, "request_key": str(uuid4()),
         "catalog_context": {"organization_id": 9, "installation_revision": 0}},
    ]
    for request in invalid_requests:
        with pytest.raises(ValidationError):
            DealItemCreate.model_validate(request)


async def test_contextual_item_add_hashes_scope_replays_once_and_rejects_context_removal(api, session):
    organization_id, deal_id, sku_id = await _catalog_item_seed(api, session)
    key = str(uuid4())
    body = {"sku_id": sku_id, "qty": "2.50", "request_key": key,
            "catalog_context": _catalog_context(organization_id)}
    path = f"/sales/deals/{deal_id}/items"
    first = await api.post(path, json=body)
    assert first.status_code == 201, first.text
    receipt = await session.get(DealItemRequest, key)
    assert receipt.request_hash == canonical_hash({
        "deal_id": deal_id, "sku_id": sku_id, "qty": "2.50",
        "catalog_context": _catalog_context(organization_id),
    })
    replay = await api.post(path, json={**body, "qty": 2.5})
    assert replay.status_code == 201 and replay.json() == first.json(), replay.text
    removed_context = {key: value for key, value in body.items() if key != "catalog_context"}
    assert (await api.post(path, json=removed_context)).status_code == 409
    assert await session.scalar(select(func.count()).select_from(DealItem)) == 1
    assert await session.scalar(select(func.count()).select_from(DealItemRequest)) == 1
    assert await session.scalar(select(func.count()).select_from(OutboxEvent).where(
        OutboxEvent.event_type == "sales.item.changed")) == 1


async def test_contextual_item_exact_replay_survives_blank_unit_but_new_add_is_blocked(api, session):
    organization_id, deal_id, sku_id = await _catalog_item_seed(api, session)
    path = f"/sales/deals/{deal_id}/items"
    body = {
        "sku_id": sku_id, "qty": "2.50", "request_key": str(uuid4()),
        "catalog_context": _catalog_context(organization_id),
    }
    first = await api.post(path, json=body)
    assert first.status_code == 201, first.text

    sku = await session.get(Sku, sku_id)
    await session.execute(update(Sku).where(Sku.id == sku_id).values(unit="\ufeff")
                          .execution_options(synchronize_session=False))
    await session.commit()
    assert sku.unit == "шт"  # The identity map is intentionally stale until the route refreshes it.

    replay = await api.post(path, json=body)
    assert replay.status_code == 201 and replay.json() == first.json(), replay.text
    before_items = await session.scalar(select(func.count()).select_from(DealItem))
    before_receipts = await session.scalar(select(func.count()).select_from(DealItemRequest))
    before_events = await session.scalar(select(func.count()).select_from(OutboxEvent).where(
        OutboxEvent.event_type == "sales.item.changed"))
    rejected = await api.post(path, json={**body, "request_key": str(uuid4()), "qty": "3.00"})
    assert rejected.status_code == 409 and "NATIVE-A" in rejected.text, rejected.text
    assert await session.scalar(select(func.count()).select_from(DealItem)) == before_items == 1
    assert await session.scalar(select(func.count()).select_from(DealItemRequest)) == before_receipts == 1
    assert await session.scalar(select(func.count()).select_from(OutboxEvent).where(
        OutboxEvent.event_type == "sales.item.changed")) == before_events == 1

    valid_sku = Sku(code="NATIVE-UNITED", title="Рабочий товар", unit="шт")
    session.add(valid_sku)
    await session.flush()
    valid_sku_id = valid_sku.id
    await session.commit()
    valid = await api.post(path, json={**body, "sku_id": valid_sku_id,
                                       "request_key": str(uuid4())})
    assert valid.status_code == 201, valid.text
    listed = await api.get("/sales/skus?for_picker=1")
    assert listed.status_code == 200, listed.text
    rows = {row["code"]: row for row in listed.json()}
    assert rows["NATIVE-A"]["unit"] == "\ufeff"
    assert rows["NATIVE-UNITED"]["unit"] == "шт"


async def test_context_change_and_revoked_membership_are_checked_before_replay(api, session):
    organization_id, deal_id, sku_id = await _catalog_item_seed(api, session)
    key = str(uuid4())
    body = {"sku_id": sku_id, "qty": "1.00", "request_key": key,
            "catalog_context": _catalog_context(organization_id)}
    path = f"/sales/deals/{deal_id}/items"
    first = await api.post(path, json=body)
    assert first.status_code == 201, first.text

    installation = await session.get(PlatformInstallation, 1)
    installation.revision = 2
    await session.commit()
    stale = await api.post(path, json=body)
    assert stale.status_code == 409, stale.text
    await session.rollback()

    installation = await session.get(PlatformInstallation, 1)
    installation.revision = 1
    grant = await session.scalar(select(AccessGrant).where(
        AccessGrant.organization_id == organization_id, AccessGrant.subject == "seller",
    ))
    await session.delete(grant)
    await session.commit()
    denied = await api.post(path, json=body)
    assert denied.status_code == 403, denied.text
    await session.rollback()
    assert await session.scalar(select(DealItemRequest.request_key).where(
        DealItemRequest.request_key == key)) == key
    assert await session.scalar(select(DealItem.id).where(DealItem.deal_id == deal_id)) == first.json()["id"]
    assert await session.scalar(select(func.count()).select_from(OutboxEvent).where(
        OutboxEvent.event_type == "sales.item.changed")) == 1


async def test_contextual_item_add_requires_persisted_installation(api, session):
    organization_id, deal_id, sku_id = await _catalog_item_seed(api, session)
    installation = await session.get(PlatformInstallation, 1)
    await session.delete(installation)
    await session.commit()
    response = await api.post(f"/sales/deals/{deal_id}/items", json={
        "sku_id": sku_id, "qty": "1.00", "request_key": str(uuid4()),
        "catalog_context": _catalog_context(organization_id),
    })
    assert response.status_code == 409, response.text
    await session.rollback()
    assert await session.scalar(select(func.count()).select_from(DealItem)) == 0
    assert await session.scalar(select(func.count()).select_from(DealItemRequest)) == 0


async def test_catalog_warehouse_cursor_returns_stable_pages_after_fifty(api, session):
    organization_id, sku_id, _, main_warehouse, _ = await _native_seed(api, session)
    extra_warehouses = [WarehouseDirectory(
        organization_id=organization_id, name=f"PAGE-{index:03d}", title=f"Склад {index:03d}",
        created_by="seller",
    ) for index in range(50)]
    session.add_all(extra_warehouses)
    await session.flush()
    await session.commit()
    await _grant_catalog_access(
        session,
        organization_id,
        [main_warehouse["id"], *(warehouse.id for warehouse in extra_warehouses)],
    )
    path = "/sales/catalog-availability"
    base = _availability_body(organization_id, [sku_id])
    first = await api.post(path, json={**base, "warehouse_cursor": None})
    assert first.status_code == 200, first.text
    page1 = first.json()["warehouses"]
    assert set(page1) == {"items", "truncated", "next_cursor"}
    assert len(page1["items"]) == 50 and page1["truncated"] is True
    assert page1["next_cursor"] == {
        "name": page1["items"][-1]["name"], "id": page1["items"][-1]["id"],
    }
    second = await api.post(path, json={**base, "warehouse_cursor": page1["next_cursor"]})
    assert second.status_code == 200, second.text
    page2 = second.json()["warehouses"]
    assert len(page2["items"]) == 1 and page2["truncated"] is False
    assert page2["next_cursor"] is None
    rows = page1["items"] + page2["items"]
    keys = [(row["name"], row["id"]) for row in rows]
    assert keys == sorted(keys) and len(set(keys)) == 51


async def test_catalog_warehouse_cursor_opt_in_preserves_legacy_shape_and_filters(api, session):
    organization_id, sku_id, _, warehouse, _ = await _native_seed(api, session)
    await _grant_catalog_access(session, organization_id, [warehouse["id"]])
    path = "/sales/catalog-availability"
    base = _availability_body(organization_id, [sku_id])
    legacy = await api.post(path, json=base)
    assert legacy.status_code == 200, legacy.text
    assert set(legacy.json()["warehouses"]) == {"items", "truncated"}
    assert legacy.json()["warehouses"]["items"] == [{**warehouse, "is_active": True}]

    filtered = await api.post(path, json={**base, "warehouse_query": "MAIN", "warehouse_cursor": None})
    assert filtered.status_code == 200, filtered.text
    assert filtered.json()["warehouses"]["items"] == [{**warehouse, "is_active": True}]
    assert filtered.json()["warehouses"]["next_cursor"] is None

    invalid_cursors = [
        {"name": "MAIN", "id": 1, "extra": True},
        {"name": "MAIN", "id": True},
        {"name": "MAIN", "id": "1"},
        {"name": 1, "id": 1},
        {"name": "", "id": 1},
    ]
    for cursor in invalid_cursors:
        response = await api.post(path, json={**base, "warehouse_cursor": cursor})
        assert response.status_code == 422, response.text
