"""A code-only mirror must not invent master identity or a SKU unit."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from sqlalchemy import func, select

from core.domain.models import CatalogSourceIdentity, CatalogSourceRevision, Sku
from core.domain.reference import SkuVersion
from modules.integrations.client import OneCClient
from modules.integrations.models import StockItem
from modules.integrations.service import sync_1c


async def test_verified_stock_does_not_create_unknown_sku(session):
    row = {"sku_code": "UNKNOWN-SKU", "title": "Synthetic unknown", "warehouse": "Synthetic warehouse",
           "qty_available": 2, "qty_reserved": 0, "qty_forecast": 2, "price": 10}
    client = SimpleNamespace(stock_source_available=True, fetch_counterparties=AsyncMock(return_value=[]),
                             fetch_stock=AsyncMock(return_value=[row]))
    summary = await sync_1c(session, Mock(), client)
    await session.commit()
    assert (summary["stock"], summary["stock_unknown"]) == (0, 1)
    for model in (Sku, StockItem, CatalogSourceIdentity, CatalogSourceRevision, SkuVersion):
        assert await session.scalar(select(func.count()).select_from(model)) == 0


@pytest.mark.parametrize("existing", [False, True])
async def test_duplicate_codes_do_not_create_or_merge_catalog_identity(api, session, monkeypatch, existing):
    code = "DUPLICATE-1C-CODE"
    if existing:
        session.add(Sku(code=code, title="Existing synthetic", unit="кг", attributes={"brand": "A"}))
        await session.commit()
    rows = [{"Ref_Key": str(UUID(int=1)), "Code": code, "Description": "Synthetic 1"},
            {"Ref_Key": str(UUID(int=2)), "Code": code, "Description": "Synthetic 2"}]
    client = OneCClient("https://onec.example")
    monkeypatch.setattr(client, "_get_all", lambda entity, *a, **k: rows if entity.startswith("Catalog_") else [])
    monkeypatch.setattr(client, "fetch_counterparties", AsyncMock(return_value=[]))
    summary = await sync_1c(session, Mock(), client)
    await session.commit()
    assert (summary["stock"], summary["stock_unknown"], summary["stock_source_available"]) == (0, 2, False)
    skus = list(await session.scalars(select(Sku).where(Sku.code == code)))
    if existing:
        assert len(skus) == 1
        assert (skus[0].title, skus[0].unit, skus[0].attributes) == ("Existing synthetic", "кг", {"brand": "A"})
    else:
        assert not skus
        picker = await api.get("/sales/skus?for_picker=1")
        assert picker.status_code == 200 and all(row["code"] != code for row in picker.json())
    for model in (StockItem, CatalogSourceIdentity, CatalogSourceRevision, SkuVersion):
        assert await session.scalar(select(func.count()).select_from(model)) == 0
