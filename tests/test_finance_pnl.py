"""Finance events and the boundary of the retired P&L endpoint."""
from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from core.services.eventbus import EventContext, OutboxEventBus
from modules.accounting.models import Entry
from modules.finance.models import Payment


def _ctx(session):
    return EventContext(session=session, services=SimpleNamespace(event_bus=OutboxEventBus()))


# ───────────────────────── HR: payroll ─────────────────────────


async def test_payroll_accrued_creates_pending_payment(session):
    """hr.payroll.accrued → Payment(kind=payroll, status=pending)."""
    from modules.finance.events import on_payroll_accrued

    await on_payroll_accrued(
        {
            "employee_id": 1,
            "employee_name": "Иванов И.И.",
            "period": "2026-06",
            "amount_byn": "3500.00",
            "entity_ref": "payroll:42",
        },
        _ctx(session),
    )
    await session.commit()
    p = (await session.execute(select(Payment).where(Payment.kind == "payroll"))).scalars().one()
    assert p.status == "pending"
    assert p.amount == Decimal("3500.00")
    assert p.entity_ref == "payroll:42"
    assert "Иванов" in (p.description or "")


async def test_payroll_paid_closes_by_entity_ref(session):
    """hr.payroll.paid → находит Payment по entity_ref и переводит в paid."""
    from modules.finance.events import on_payroll_accrued, on_payroll_paid

    ctx = _ctx(session)
    await on_payroll_accrued(
        {
            "employee_id": 2,
            "employee_name": "Петров П.П.",
            "period": "2026-06",
            "amount_byn": "2000.00",
            "entity_ref": "payroll:55",
        },
        ctx,
    )
    await session.commit()

    await on_payroll_paid(
        {"employee_id": 2, "period": "2026-06", "amount_byn": "2000.00", "entity_ref": "payroll:55"},
        ctx,
    )
    await session.commit()

    p = (
        await session.execute(select(Payment).where(Payment.entity_ref == "payroll:55"))
    ).scalars().one()
    assert p.status == "paid"


async def test_payroll_paid_missing_entity_ref_is_noop(session):
    """hr.payroll.paid без совпадающего entity_ref — тихо игнорируем."""
    from modules.finance.events import on_payroll_paid

    await on_payroll_paid(
        {"employee_id": 99, "period": "2026-06", "amount_byn": "0", "entity_ref": "payroll:9999"},
        _ctx(session),
    )
    await session.commit()
    rows = (await session.execute(select(Payment))).scalars().all()
    assert len(rows) == 0


async def test_deal_handoff_and_replay_leave_revenue_to_the_accounting_ledger(session):
    from modules.finance.events import on_deal_handoff

    old_payment = Payment(ref="legacy", amount=Decimal("500.00"), status="pending",
                          kind="revenue_recognized", entity_ref="deal:20")
    session.add(old_payment)
    await session.commit()
    ctx = _ctx(session)
    payload = {"deal_id": 20, "amount": "12000.50", "number": "СД-20"}
    await on_deal_handoff(payload, ctx)
    await session.commit()
    await on_deal_handoff(payload, ctx)
    await session.commit()

    assert (await session.scalars(select(Payment))).one().id == old_payment.id
    await session.refresh(old_payment)
    assert old_payment.amount == Decimal("500.00") and old_payment.status == "pending"
    assert await session.scalar(select(func.count()).select_from(Entry)) == 0


@pytest.mark.parametrize("extra_params", [{}, {"format": "csv"}], ids=["json", "csv"])
async def test_legacy_pnl_requires_an_organization_ledger(session, api, extra_params):
    session.add(Payment(ref="legacy-revenue", amount=Decimal("100000.00"),
                        status="pending", kind="revenue_recognized"))
    await session.commit()

    response = await api.get("/finance/pnl", params={
        "period_from": "2000-01-01", "period_to": "2099-12-31", **extra_params,
    })
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "legacy_pnl_requires_organization_ledger"
    assert detail["api"] == "/accounting/organizations/{org_id}/reports?start={start}&end={end}"
    assert response.headers["Cache-Control"] == "private, no-store"


async def test_pnl_bad_date_returns_400(session, api):
    """Некорректная дата → 400."""
    r = await api.get("/finance/pnl?period_from=bad&period_to=2026-12-31")
    assert r.status_code == 400
