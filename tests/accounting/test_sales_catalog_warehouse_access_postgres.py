"""Warehouse ACL filtering must happen before catalog pagination."""

import pytest

from modules.wms.models import WarehouseDirectory
from tests.test_crm_fin_catalog_contract import (
    _availability_body,
    _grant_catalog_access,
    _native_seed,
)

pytest_plugins = ("tests.integration.test_invoice_issuance_postgres",)
pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_pg_sales_catalog_read_filter_precedes_limit_and_cursor(issuance_pg):
    api, factory = issuance_pg
    async with factory() as session:
        organization_id, sku_id, _, _, _ = await _native_seed(api, session)
        hidden = [
            WarehouseDirectory(
                organization_id=organization_id,
                name=f"A-HIDDEN-{index:03d}",
                title=f"Закрытый склад {index:03d}",
                created_by="seller",
            )
            for index in range(60)
        ]
        readable = [
            WarehouseDirectory(
                organization_id=organization_id,
                name=f"Z-READ-{index:03d}",
                title=f"Доступный склад {index:03d}",
                created_by="seller",
            )
            for index in range(51)
        ]
        session.add_all([*hidden, *readable])
        await session.flush()
        readable_ids = [warehouse.id for warehouse in readable]
        await session.commit()
        await _grant_catalog_access(
            session, organization_id, readable_ids, can_select=False,
        )

    api.headers["X-User"] = "seller"
    api.headers["X-User-Roles"] = "director"
    path = "/sales/catalog-availability"
    body = _availability_body(organization_id, [sku_id])

    first = await api.post(path, json={**body, "warehouse_cursor": None})
    assert first.status_code == 200, first.text
    first_result = first.json()
    assert first_result["availability"] is None
    assert first_result["selected_warehouse"] is None
    first_page = first_result["warehouses"]
    assert set(first_page) == {"items", "truncated", "next_cursor"}
    assert [warehouse["name"] for warehouse in first_page["items"]] == [
        f"Z-READ-{index:03d}" for index in range(50)
    ]
    assert all(warehouse["is_active"] is True for warehouse in first_page["items"])
    assert first_page["truncated"] is True
    assert first_page["next_cursor"] == {
        "name": first_page["items"][-1]["name"],
        "id": first_page["items"][-1]["id"],
    }

    second = await api.post(
        path, json={**body, "warehouse_cursor": first_page["next_cursor"]},
    )
    assert second.status_code == 200, second.text
    second_page = second.json()["warehouses"]
    assert set(second_page) == {"items", "truncated", "next_cursor"}
    assert [warehouse["name"] for warehouse in second_page["items"]] == ["Z-READ-050"]
    assert second_page["truncated"] is False
    assert second_page["next_cursor"] is None

    pages = first_page["items"] + second_page["items"]
    assert len({(warehouse["name"], warehouse["id"]) for warehouse in pages}) == 51
