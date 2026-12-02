"""Test concurrent dated rates in an isolated migrated PostgreSQL database."""
import asyncio
from datetime import date
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select

from core.domain.models import AuditLog, OutboxEvent
from core.domain.reference import CurrencyRate
from core.services import nbrb
from core.services.nbrb_sync import sync_currency
from tests.accounting.test_postgres import pg_factory  # noqa: F401

pytestmark = pytest.mark.integration


async def test_concurrent_rate_fetch_and_reference_sync(pg_factory, monkeypatch):  # noqa: F811
    day = date(2026, 9, 2)
    calls = []
    provider = "http://127.0.0.1:1/exrates/rates"
    monkeypatch.setattr(nbrb, "URL", provider)
    expected = {
        "currency": "USD", "date": day.isoformat(), "official_rate": "3.1234",
        "scale": 10, "rate": "0.31234", "source": "NBRB",
    }

    async def handle(request):
        calls.append(request)
        await asyncio.sleep(0.05)
        return httpx.Response(200, json={"Cur_Abbreviation": "USD", "Date": str(day),
                                        "Cur_OfficialRate": "3.1234", "Cur_Scale": 10})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        async def fetch():
            async with pg_factory.begin() as session:
                return await nbrb.quote(session, "USD", day, client=client)

        assert await asyncio.gather(fetch(), fetch()) == [expected, expected]
        assert len(calls) == 1
        assert calls[0].url.copy_with(query=None) == httpx.URL(f"{provider}/USD")
        assert calls[0].url.params == httpx.QueryParams(parammode=2, ondate=day.isoformat())

    async def sync():
        async with pg_factory.begin() as session:
            return await sync_currency(session, "USD", day)

    assert await asyncio.gather(sync(), sync()) == [expected, expected]
    async with pg_factory() as session:
        key = f"nbrb:USD:{day}"
        evidence = (await session.execute(select(AuditLog).where(
            AuditLog.action == nbrb.ACTION, AuditLog.entity_ref == key,
        ))).scalar_one()
        assert evidence.detail == expected
        assert evidence.actor == "nbrb"
        notification = (await session.execute(select(OutboxEvent).where(
            OutboxEvent.event_type == nbrb.QUOTE_AVAILABLE,
        ))).scalar_one()
        assert notification.payload == {
            "currency": "USD", "rate_date": day.isoformat(), "audit_id": evidence.id,
            "actor": "nbrb", "entity_ref": key,
        }
        stored_rate = (await session.execute(select(CurrencyRate.rate).where(
            CurrencyRate.currency_code == "USD", CurrencyRate.start_date == day,
        ))).scalar_one()
        assert stored_rate == Decimal("0.312340")
