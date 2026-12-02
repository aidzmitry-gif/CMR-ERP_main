"""Ambiguous source rows must not overwrite an existing stock projection."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select

from core.domain.models import Sku
from modules.integrations.models import StockItem
from modules.integrations.service import sync_1c


def stock_row(code, warehouse, quantity):
    return {"sku_code": code, "title": "Synthetic", "warehouse": warehouse,
            "qty_available": quantity, "qty_reserved": 0, "qty_forecast": quantity,
            "price": 10, "cost": 7}


def gateway(rows, available=True):
    return SimpleNamespace(stock_source_available=available, fetch_stock=AsyncMock(return_value=rows),
                           fetch_counterparties=AsyncMock(return_value=[]))


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("same", [False, True])
async def test_duplicate_stock_key_is_never_written(session, existing, reverse, same):
    session.add(Sku(code="DUP", title="Synthetic", unit="шт"))
    if existing:
        session.add(StockItem(sku_code="DUP", warehouse="W1", qty_available=7,
                              qty_reserved=2, qty_forecast=9, price=12, cost=8))
    await session.commit()
    original = await session.scalar(select(StockItem).where(StockItem.sku_code == "DUP"))
    before = (original.qty_available, original.qty_reserved, original.qty_forecast,
              original.price, original.cost, original.updated_at) if original else None
    rows = [stock_row("DUP", "W1", 1), stock_row("DUP", "W1", 1 if same else 2)]
    if reverse:
        rows.reverse()
    summary = await sync_1c(session, Mock(), gateway(rows))
    await session.commit()
    assert (summary["stock"], summary["stock_unknown"]) == (0, 2)
    after = await session.scalar(select(StockItem).where(StockItem.sku_code == "DUP"))
    if existing:
        assert (after.qty_available, after.qty_reserved, after.qty_forecast,
                after.price, after.cost, after.updated_at) == before
    else:
        assert after is None


async def test_ambiguous_pair_does_not_block_an_unrelated_valid_row(session):
    session.add_all([Sku(code=code, title="Synthetic", unit="шт") for code in ("DUP", "VALID")])
    session.add(StockItem(sku_code="DUP", warehouse="W1", qty_available=7,
                          qty_reserved=2, qty_forecast=9, price=12, cost=8))
    await session.commit()
    rows = [stock_row("DUP", "W1", 1), stock_row("VALID", "W2", 3), stock_row("DUP", "W1", 2)]
    summary = await sync_1c(session, Mock(), gateway(rows))
    await session.commit()
    assert (summary["stock"], summary["stock_unknown"]) == (1, 2)
    entries = {(x.sku_code, x.warehouse): x for x in (await session.scalars(select(StockItem))).all()}
    assert entries[("DUP", "W1")].qty_available == 7
    assert entries[("VALID", "W2")].qty_available == 3


async def test_same_sku_on_distinct_warehouses_is_not_a_duplicate(session):
    session.add(Sku(code="MULTI", title="Synthetic", unit="шт"))
    await session.commit()
    rows = [stock_row("MULTI", "W1", 1), stock_row("MULTI", "W2", 2)]
    summary = await sync_1c(session, Mock(), gateway(rows))
    await session.commit()
    assert (summary["stock"], summary["stock_unknown"]) == (2, 0)
    values = {(x.warehouse, x.qty_available) for x in (await session.scalars(select(StockItem))).all()}
    assert values == {("W1", 1), ("W2", 2)}


@pytest.mark.parametrize("available", [False, True])
async def test_empty_unhashable_warehouse_remains_unknown(session, available):
    session.add(Sku(code="EXISTING", title="Synthetic", unit="шт"))
    session.add(StockItem(sku_code="EXISTING", warehouse="W1", qty_available=7,
                          qty_reserved=2, qty_forecast=9, price=12, cost=8))
    await session.commit()
    row = stock_row("EXISTING", [], 1)
    summary = await sync_1c(session, Mock(), gateway([row], available=available))
    await session.commit()
    assert (summary["stock"], summary["stock_unknown"]) == (0, 1)
    stock, = (await session.scalars(select(StockItem))).all()
    assert (stock.warehouse, stock.qty_available, stock.qty_reserved, stock.qty_forecast,
            stock.price, stock.cost) == ("W1", 7, 2, 9, 12, 8)
