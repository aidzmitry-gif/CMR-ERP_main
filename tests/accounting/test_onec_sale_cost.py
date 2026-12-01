"""Verify the quarter-close path on two realizations from a training 1C export."""
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text

from core.domain.models import SyncLink, User
from modules.accounting import onec_sale_cost, service
from modules.accounting.models import Entry
from tests.accounting.test_closing_policy import policy_body
from tests.accounting.test_postgres import pg_book, pg_factory  # noqa: F401
from tests.integration.test_invoice_issuance_postgres import issuance_pg  # noqa: F401


async def test_quarter_records_pending_and_confirmed_zero_cost_exactly_once(issuance_pg, pg_book):  # noqa: F811
    api, factory = issuance_pg
    org = pg_book[0]
    root = f"/accounting/organizations/{org}"
    quarter = root + "/quarters/2026-Q3"
    api.headers["X-User"] = "tester"
    fixture = Path(__file__).parent / "fixtures" / "onec_sale_cost_sep_2026.json"
    export = onec_sale_cost.Export.model_validate_json(fixture.read_text(encoding="utf-8-sig"))
    calculated, zero = export.results
    assert [service.digest(case) for case in export.results] == [
        "c2ceef4cb846b2a65e52508253379a4483f31a2a8027dac20998881d1fcbc762",
        "44cd2b6f9bc06796260f8627ac3c73bda40418af72633b40ee02856f72ddf24d",
    ]

    async with factory.begin() as db:
        db.add(User(username="tester", full_name="Training director", role="director"))
        db.add(SyncLink(
            entity_type="organization", entity_id=org, system="1c", origin="1c", direction="in",
            state="synced", external_ref=str(calculated.sale.organization),
        ))
        for table in ("accounting.account", "accounting.policy"):
            await db.execute(text(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), (SELECT max(id) FROM {table}))"))
    for code, category in [
        ("62.01", "asset"), ("41.01", "asset"), ("90.01.1", "income"), ("90.04.1", "expense"),
        ("99", "income"), ("84", "equity"),
    ]:
        result = await api.post(root + "/accounts", json={
            "code": code, "title": f"Training account {code}", "category": category,
            "required_dimensions": ["department"] if code == "99" else [], "valid_from": "2026-01-01",
            "currency_tracking": False, "quantity_tracking": False, "cash": False,
            "normative_ref": "Training only",
        })
        assert result.status_code == 201, result.text
    settings = policy_body()
    settings.update(effective_from="2026-06-01", normative_verified=True)
    settings["financial_closing"]["monthly_accounts"] = ["90.01.1", "90.04.1"]
    result = await api.post(root + "/policies", json=settings)
    assert result.status_code == 201, result.text

    async def load(packet):
        async with factory.begin() as db:
            return await onec_sale_cost.apply_export(db, org, packet)

    async def get(path, **params):
        result = await api.get(path, params=params)
        assert result.status_code == 200, result.text
        return result.json()

    async def readiness():
        return await get(quarter + "/financial-closing-readiness", automatic_evidence=True)

    assert await load(onec_sale_cost.Export(observations=export.observations)) == []
    initial = await readiness()
    assert [row["status"] for row in initial["months"]] == ["ready", "ready", "blocked"]
    missing_issue = zero.model_copy(update={"zero_inventory_issue": None})
    with pytest.raises(service.AccountingError, match="нулевой себестоимости"):
        await load(onec_sale_cost.Export(results=[missing_issue]))

    [zero_entry] = await load(onec_sale_cost.Export(results=[zero]))
    interim = await get(root + "/reports", start="2026-07-01", end="2026-09-30")
    assert {row["number"]: row["cost"] for row in interim["onec_sales"]} == {
        calculated.sale.number: None, zero.sale.number: "0.00",
    }
    blocked = await readiness()
    assert blocked["status"] == "blocked"
    denied = await api.post(quarter + "/financial-closing-confirm", json={
        "request_key": str(uuid4()), "expected_basis_digest": blocked.get("basis_digest") or "0" * 64,
        "automatic_evidence": True,
    })
    assert denied.status_code == 422 and "есть препятствия" in denied.json()["detail"], denied.text

    [calculated_entry] = await load(onec_sale_cost.Export(results=[calculated]))
    ready = await readiness()
    assert ready["status"] == "ready", ready
    command = {
        "request_key": str(uuid4()), "expected_basis_digest": ready["basis_digest"], "automatic_evidence": True,
    }
    closed = await api.post(quarter + "/financial-closing-confirm", json=command)
    assert closed.status_code == 201, closed.text
    receipt = closed.json()
    assert receipt["active"] is True
    assert [row["status"] for row in (await readiness())["months"]] == ["closed"] * 3
    path = f"{quarter}/financial-closing-history/{receipt['receipt_id']}/report"
    saved = await get(path)
    assert saved["report"]["pnl"] == {"income": "800.00", "expenses": "40.00", "profit": "760.00"}
    assert {row["number"]: (row["cost"], row["entry_id"]) for row in saved["report"]["onec_sales"]} == {
        calculated.sale.number: ("40.00", calculated_entry), zero.sale.number: ("0.00", zero_entry),
    }
    assert await load(export) == [calculated_entry, zero_entry]
    replay = await api.post(quarter + "/financial-closing-confirm", json=command)
    assert replay.status_code == 201 and replay.json() == receipt, replay.text
    assert await get(path) == saved
    async with factory() as db:
        assert await db.scalar(select(func.count(Entry.id)).where(
            Entry.organization_id == org, Entry.operation == onec_sale_cost.OPERATION,
        )) == 2
