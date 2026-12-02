# ruff: noqa: F811 -- imported pytest fixtures
import asyncio
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from modules.accounting.additional_expense_auto_post import ACTOR, EVENT_TYPE
from modules.accounting.closing_commands import checksum
from modules.accounting.models import Audit, Entry, Line, Policy
from tests.accounting.test_additional_expense_sources import expense
from tests.accounting.test_postgres import pg_book, pg_factory  # noqa: F401
from tests.accounting.test_procurement_receipt_drafts import source_options
from tests.integration.test_invoice_issuance_postgres import issuance_pg  # noqa: F401


@pytest.mark.asyncio
async def test_fifo_ready_expense_auto_post_and_storno_are_quantity_neutral(issuance_pg, pg_book):
    api, factory = issuance_pg
    api.headers["X-User"] = "tester"
    org = pg_book[0]
    services = api._transport.app.state.core.services
    bus = services.event_bus
    principal = {"X-Expected-Principal": "tester"}
    expense_path = f"/procurement/organizations/{org}/additional-expenses"

    async with factory() as session:
        for table in ("account", "policy"):
            await session.execute(text(
                f"SELECT setval(pg_get_serial_sequence('accounting.{table}', 'id'), "
                f"(SELECT max(id) FROM accounting.{table}))"
            ))
        policy = Policy(
            organization_id=org, effective_from=date(2026, 8, 1), reference="Synthetic FIFO expense automation",
            inventory_method="fifo", allocation_basis="direct_cost", depreciation_method="straight_line",
            normative_reference="Synthetic only", normative_verified=True, approved_by="tester",
            late_cost_allocation={"basis": "quantity", "rounding": "largest_remainder_cent"},
            document_posting={"purchase": {}, "auto_post_additional_expenses": True},
        )
        session.add(policy)
        await session.commit()
        policy_id = policy.id
        receipt_path, options = await source_options(api, session, pg_book)
    options["policy_id"] = policy_id
    receipt_preview = await api.post(receipt_path + "/preview", json=options)
    assert receipt_preview.status_code == 200, receipt_preview.text
    receipt_confirmed = await api.post(
        receipt_path + "/confirm", json={**options, "digest": receipt_preview.json()["digest"]},
    )
    assert receipt_confirmed.status_code == 201, receipt_confirmed.text
    receipt_id = int(receipt_path.rsplit("/", 1)[1])

    document = expense(receipt_id, invoice_reference="AUTO-CARRIER", amount="50.00")
    saved = await api.post(expense_path, json={"key": "fifo-auto-carrier", "document": document}, headers=principal)
    assert saved.status_code == 201, saved.text
    expense_id = saved.json()["id"]
    async with factory() as session:
        source = await services.procurement_source.additional_expense_source(session, org, expense_id, 1)
    event = {
        "organization_id": org, "expense_id": expense_id, "source_digest": checksum(source),
        "command": {
            "allocation": {
                "expected_version": 1, "policy_id": policy_id, "posting_date": document["operation_date"],
                "capitalizable_amount_byn": "50.00", "excluded_amount_byn": "0.00",
                "classification_evidence": "Synthetic verified expense policy",
            },
            "accounts": {"settlement_account": "60", "excluded_costs": []},
        },
    }
    async with factory.begin() as session:
        bus.emit(session, EVENT_TYPE, event)
        bus.emit(session, EVENT_TYPE, event)

    async def relay():
        return await bus.relay_pending(factory, services, event_types={EVENT_TYPE})

    await asyncio.gather(relay(), relay())
    await relay()
    posted = await api.get(f"{expense_path}/{expense_id}")
    assert posted.status_code == 200, posted.text
    assert posted.json()["posted"] is True
    posting = posted.json()["posting"]
    source_key = f"procurement:additional-expense:{expense_id}"
    async with factory() as session:
        entries = (await session.scalars(select(Entry).where(
            Entry.organization_id == org, Entry.source == source_key,
        ))).all()
        assert len(entries) == 1 and entries[0].id == posting["entry_id"]
        lines = (await session.execute(select(Line.account_code, Line.side, Line.amount).where(
            Line.entry_id == entries[0].id,
        ))).all()
        assert set(lines) == {
            ("41.2", "debit", Decimal("50.00")), ("60", "credit", Decimal("50.00")),
        }
        audits = (await session.scalars(select(Audit).where(
            Audit.organization_id == org, Audit.actor == ACTOR, Audit.action == "additional_expense_auto_posted",
        ))).all()
        assert [audit.detail["expense_id"] for audit in audits] == [expense_id]

    async def inventory_quantity():
        async with factory() as session:
            return (await session.execute(text(
                "SELECT count(*), COALESCE(sum(CASE WHEN kind = 'in' THEN qty ELSE -qty END), 0) "
                "FROM wms.stock_movement"
            ))).one()

    quantity_before = await inventory_quantity()
    accounting_path = f"/accounting/organizations/{org}/additional-expenses"
    reversal_path = f"{accounting_path}/{expense_id}/reversal"
    reversal = {
        "posting_date": "2026-10-10", "policy_id": policy_id,
        "document_reference": "AUTO-CARRIER-STORNO", "reason": "Synthetic carrier correction",
    }
    preview = await api.post(reversal_path + "-preview", json=reversal)
    assert preview.status_code == 200, preview.text
    correction = preview.json()["posting"]
    assert correction["correction_of"] == posting["entry_id"]
    assert {
        (row["account"], row["side"], Decimal(row["amount"]), row["quantity"])
        for row in correction["lines"]
    } == {
        ("41.2", "credit", Decimal("50.00"), None),
        ("60", "debit", Decimal("50.00"), None),
    }
    command = {
        **reversal, "request_key": str(uuid4()), "expected_basis_digest": preview.json()["basis_digest"],
    }
    confirmed = await api.post(reversal_path + "-confirm", json=command, headers=principal)
    assert confirmed.status_code == 201, confirmed.text
    existing = await api.get(reversal_path)
    repeated = await api.post(reversal_path + "-confirm", json=command, headers=principal)
    assert existing.status_code == 200 and repeated.status_code == 201
    assert existing.json() == repeated.json() == confirmed.json()
    async with factory() as session:
        reversal_lines = (await session.execute(select(Line.account_code, Line.side, Line.amount).where(
            Line.entry_id == confirmed.json()["entry_id"],
        ))).all()
    assert set(reversal_lines) == {
        ("60", "debit", Decimal("50.00")), ("41.2", "credit", Decimal("50.00")),
    }
    assert await inventory_quantity() == quantity_before
