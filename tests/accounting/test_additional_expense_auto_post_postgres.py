# ruff: noqa: F811 -- imported pytest fixtures
import asyncio
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from httpx import AsyncClient, MockTransport, Response
from sqlalchemy import select, text

from core.domain.models import OutboxEvent
from core.domain.reference import Currency
from core.services import nbrb
from core.services.eventbus import OutboxEventBus
from modules.accounting.additional_expense_auto_post import (
    ACTOR,
    EVENT_TYPE,
    QUOTE_RECOVERY,
    REGISTRATION_EVENT,
    registration_recovery_tick,
)
from modules.accounting.closing_commands import checksum
from modules.accounting.expense_models import ExpenseArticle, ExpenseGroup
from modules.accounting.models import Audit, Entry, Line, Policy
from modules.procurement.supplier_contracts import SupplierContract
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


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", ["notification", "startup"])
async def test_foreign_period_expense_waits_for_exact_nbrb_quote_and_posts_once(issuance_pg, pg_book, resume):
    api, factory = issuance_pg
    api.headers.update({"X-User": "tester", "X-Expected-Principal": "tester"})
    org, _ = pg_book
    services = api._transport.app.state.core.services
    bus = services.event_bus
    day = date(2026, 9, 10)
    signed_on = date(2026, 9, 11)
    async with factory.begin() as session:
        await session.execute(text("""
            SELECT setval(pg_get_serial_sequence('accounting.policy', 'id'), (SELECT max(id) FROM accounting.policy))
        """))
        session.add_all((Currency(code="USD", title="Synthetic USD"), Currency(code="EUR", title="Synthetic EUR")))
        group = ExpenseGroup(organization_id=org, code="fx-period", title="Synthetic period expenses")
        contract = SupplierContract(
            organization_id=org, supplier_id=1, number="FX-QUOTE", title="Synthetic carrier agreement",
            signed_on=date(2026, 1, 1), evidence="Synthetic agreement", is_active=True, created_by="tester",
        )
        session.add_all((group, contract))
        await session.flush()
        article = ExpenseArticle(organization_id=org, group_id=group.id, code="fx-delivery", title="Delivery")
        session.add(article)
        await session.flush()
        session.add(Policy(
            organization_id=org, effective_from=date(2026, 7, 1), reference="Synthetic currency expense automation",
            inventory_method="specific", allocation_basis="direct_cost", depreciation_method="straight_line",
            normative_reference="Synthetic only", normative_verified=True, approved_by="tester",
            document_posting={"purchase": {"default_settlement_account": "60"}, "auto_post_additional_expenses": True,
                              "additional_expense_accounts": {str(article.id): "90.4"}},
            currency_revaluation={"monetary_accounts": ["60"], "gain_account": "90.1", "loss_account": "90.4",
                                  "reference": "Synthetic monetary account policy"},
        ))
        article_id, contract_id = article.id, contract.id

    expense_path = f"/procurement/organizations/{org}/additional-expenses"
    command = {"key": "fx-period-expense", "document": expense(
        invoice_reference="SYNTHETIC-FX-EXPENSE", document_date=signed_on.isoformat(), operation_date=day.isoformat(),
        currency="USD", expense_scope="period", receipt_lines=[], supplier="supplier1", contract="FX-QUOTE",
        expense_lines=[{"line_number": 1, "description": "Delivery", "evidence": "Synthetic carrier act",
                        "net_amount": "100.00", "input_vat": "0.00"}],
        registration={"supplier_id": 1, "supplier_unp": "190000001", "contract_id": contract_id,
                      "expense_articles_by_line": {"1": article_id}},
    )}
    saved = await api.post(expense_path, json=command)
    assert saved.status_code == 201 and saved.json()["automation"]["state"] == "queued", saved.text
    expense_id = saved.json()["id"]
    path = f"{expense_path}/{expense_id}"
    expense_entries = select(Entry).where(
        Entry.organization_id == org, Entry.source == f"procurement:additional-expense:{expense_id}",
    )
    expense_audits = select(Audit).where(Audit.organization_id == org, Audit.actor == ACTOR,
                                        Audit.detail["expense_id"].as_integer() == expense_id)
    registrations = select(OutboxEvent).where(OutboxEvent.event_type == REGISTRATION_EVENT,
                                              OutboxEvent.payload["organization_id"].as_integer() == org,
                                              OutboxEvent.payload["expense_id"].as_integer() == expense_id)

    async def relay(*event_types):
        return await bus.relay_pending(factory, services, event_types=set(event_types))

    async def cache_quote(code, on):
        def fake_provider(request):
            assert request.url.params["ondate"] == on.isoformat() and request.url.path.endswith(f"/{code}")
            return Response(200, json={"Cur_Abbreviation": code, "Date": on.isoformat(),
                                       "Cur_OfficialRate": "320.00", "Cur_Scale": 100})

        async with AsyncClient(transport=MockTransport(fake_provider)) as provider, factory.begin() as session:
            await nbrb.quote(session, code, on, client=provider)
            return (await nbrb.cached_quote(session, code, on))["audit_id"]

    assert await relay(REGISTRATION_EVENT) == 1
    waiting = await api.get(path)
    assert waiting.status_code == 200 and waiting.json()["automation"]["state"] == "waiting", waiting.text
    async with factory() as session:
        assert await nbrb.quotes_requested(session, ["USD"], day)
        hold = (await session.scalars(expense_audits.where(Audit.action == "additional_expense_auto_held"))).one()
        assert hold.detail["dependency"] == {"kind": "nbrb_quote", "currency": "USD", "rate_date": day.isoformat()}
        original_event = (await session.scalars(registrations)).one()
        assert original_event.processed_at is not None
        original_id = original_event.id
        assert (await session.scalars(expense_entries)).all() == []

    await cache_quote("EUR", day)
    await cache_quote("USD", signed_on)
    assert await relay(nbrb.QUOTE_AVAILABLE) == 2
    assert await relay(REGISTRATION_EVENT) == 0
    async with factory() as session:
        assert await session.scalar(expense_entries) is None
        assert (await session.scalars(registrations)).one().id == original_id
    assert (await api.get(path)).json()["automation"]["state"] == "waiting"

    quote_id = await cache_quote("USD", day)
    if resume == "startup":
        old_worker = OutboxEventBus()
        assert await old_worker.relay_pending(factory, services, event_types={nbrb.QUOTE_AVAILABLE}) == 1
        async with factory.begin() as session:
            await registration_recovery_tick()(session, services)
    else:
        async with factory.begin() as session:
            notification = await session.scalar(select(OutboxEvent).where(
                OutboxEvent.event_type == nbrb.QUOTE_AVAILABLE,
                OutboxEvent.payload["audit_id"].as_integer() == quote_id,
            ))
            bus.emit(session, nbrb.QUOTE_AVAILABLE, notification.payload)
        assert await relay(nbrb.QUOTE_AVAILABLE) == 2
    assert await relay(REGISTRATION_EVENT) == 1
    repeated = await api.post(expense_path, json=command)
    assert repeated.status_code == 201 and repeated.json()["id"] == expense_id, repeated.text
    await relay(nbrb.QUOTE_AVAILABLE, REGISTRATION_EVENT)
    posted = await api.get(path)
    assert posted.status_code == 200 and posted.json()["automation"]["state"] == "posted", posted.text

    async with factory() as session:
        entry = (await session.scalars(expense_entries)).one()
        assert entry.id == posted.json()["posting"]["entry_id"] and entry.posting_date == signed_on
        lines = (await session.scalars(select(Line).where(Line.entry_id == entry.id))).all()
        assert {(line.account_code, line.side, line.amount) for line in lines} == {
            ("90.4", "debit", Decimal("320.00")), ("60", "credit", Decimal("320.00")),
        }
        settlement = next(line for line in lines if line.account_code == "60")
        assert settlement.currency == "USD" and settlement.original_amount == Decimal("100.00")
        assert settlement.rate_date == day and settlement.rate_scale == 100
        assert settlement.rate_source == f"НБРБ (запись №{quote_id})"
        applied = (await session.scalars(expense_audits.where(Audit.action == "additional_expense_auto_posted"))).one()
        assert applied.detail["entry_id"] == entry.id
        recovered = (await session.scalars(expense_audits.where(Audit.action == QUOTE_RECOVERY))).all()
        assert [(row.detail["quote_audit_id"], row.detail["queued"]) for row in recovered] == (
            [(quote_id, True)] if resume == "startup" else []
        )
        assert len((await session.scalars(registrations)).all()) == 2
