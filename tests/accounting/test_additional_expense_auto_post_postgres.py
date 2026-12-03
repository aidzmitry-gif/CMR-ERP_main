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
from modules.accounting import additional_expense_auto_post, service
from modules.accounting.additional_expense_auto_post import (
    ACTOR,
    EVENT_TYPE,
    POLICY_EVENT,
    QUOTE_RECOVERY,
    REGISTRATION_EVENT,
    registration_recovery_tick,
)
from modules.accounting.closing_commands import checksum
from modules.accounting.expense_models import ExpenseArticle, ExpenseGroup
from modules.accounting.models import Account, Audit, Entry, Line, Policy
from modules.procurement.supplier_contracts import SupplierContract
from tests.accounting.test_additional_expense_sources import expense
from tests.accounting.test_expense_worker_reopen_quarter_postgres import _close_quarter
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


async def _seed_expense_quarter(factory, org, article_titles):
    initial = date(2026, 7, 1)
    async with factory.begin() as session:
        for table in ("account", "policy"):
            await session.execute(text(
                f"SELECT setval(pg_get_serial_sequence('accounting.{table}', 'id'), "
                f"(SELECT max(id) FROM accounting.{table}))"
            ))
        for code, category in (("44", "expense"), ("84", "equity"), ("99", "income"), ("18", "asset")):
            session.add(Account(
                organization_id=org, code=code, title=code, category=category, valid_from=initial,
                required_dimensions=[], currency_tracking=False, quantity_tracking=False,
                cash=False, normative_ref="Synthetic only",
            ))
        contract = SupplierContract(
            organization_id=org, supplier_id=1, number="AUTO-Q3", title="Synthetic service agreement",
            signed_on=initial, evidence="Synthetic agreement", created_by="tester", is_active=True,
        )
        group = ExpenseGroup(organization_id=org, code="PERIOD", title="Period expenses")
        session.add_all([contract, group])
        await session.flush()
        articles = [
            ExpenseArticle(organization_id=org, group_id=group.id, code=code, title=title)
            for code, title in article_titles.items()
        ]
        session.add_all(articles)
        await session.flush()
        article_ids = {article.code: article.id for article in articles}
        session.add(Policy(
            organization_id=org, effective_from=initial, reference="Synthetic quarterly accounting",
            inventory_method="specific", allocation_basis="direct_cost", depreciation_method="straight_line",
            normative_reference="Synthetic only", normative_verified=True, approved_by="tester",
            document_posting={
                "purchase": {"default_settlement_account": "60", "vat_account": "18"},
                "auto_post_additional_expenses": True,
                "additional_expense_accounts": {str(article_id): "44" for article_id in article_ids.values()},
            },
            financial_closing={
                "monthly_accounts": ["44"], "result_account": "99", "retained_earnings_account": "84",
                "year_end_month": 12, "result_dimensions": {}, "retained_dimensions": {},
                "opening_balance_treatment": "include", "reference": "Synthetic evidence",
            },
        ))
        return contract.id, article_ids


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery", ["policy-recovery", "later-document-held"])
async def test_registered_expense_recovery_closes_q3_from_saved_report(issuance_pg, pg_book, recovery):
    api, factory = issuance_pg
    api.headers.update({"X-User": "tester", "X-Expected-Principal": "tester"})
    services = api._transport.app.state.core.services
    org = pg_book[0]
    accounting = f"/accounting/organizations/{org}"
    expense_path = f"/procurement/organizations/{org}/additional-expenses"
    quarter_path = f"{accounting}/quarters/2026-Q3"
    contract_id, articles = await _seed_expense_quarter(factory, org, {"SERVICE": "Services"})
    article_id = articles["SERVICE"]

    async def set_expense_policy(day, enabled):
        from modules.accounting.schemas import PolicyInput

        async with factory() as session:
            initial = await session.scalar(select(Policy).where(
                Policy.organization_id == org, Policy.effective_from == date(2026, 7, 1),
            ))
            rule = PolicyInput.model_validate(initial, from_attributes=True).model_dump(
                mode="json", exclude_none=True,
            )
        rule["effective_from"] = day
        rule["document_posting"]["auto_post_additional_expenses"] = enabled
        response = await api.post(accounting + "/policies", json=rule)
        assert response.status_code == 201, response.text
        return response.json()["id"]

    await set_expense_policy("2026-09-01", False)
    dated_policy = None
    later_document = recovery == "later-document-held"
    if later_document:
        dated_policy = await set_expense_policy("2026-09-12", True)
        assert await services.event_bus.relay_pending(factory, services, event_types={POLICY_EVENT}) == 1

    source = expense(
        supplier="supplier1", contract="AUTO-Q3", invoice_reference="ERP-Q3-SERVICE", amount="100.00",
        expense_scope="period", receipt_lines=[],
        expense_lines=[{
            "line_number": 1, "description": "Service in September", "evidence": "Synthetic original",
            "net_amount": "100.00", "input_vat": "0.00",
        }],
        registration={
            "supplier_id": 1, "supplier_unp": "190000001", "contract_id": contract_id,
            "expense_articles_by_line": {"1": article_id},
        },
    )
    if later_document:
        source.update(operation_date="2026-09-10", document_date="2026-09-12")
    created = await api.post(expense_path, json={"key": "quarter-auto-expense", "document": source})
    assert created.status_code == 201, created.text
    expense_id = created.json()["id"]
    original_revision = created.json()["revisions"]

    async with factory() as session:
        original_event = await session.scalar(select(OutboxEvent).where(
            OutboxEvent.event_type == REGISTRATION_EVENT,
            OutboxEvent.payload["expense_id"].as_integer() == expense_id,
        ))
        assert original_event is not None and original_event.version == 1
        assert original_event.payload["posting_date"] == source["operation_date"]
        original_event_id = original_event.id

    if later_document:
        assert await OutboxEventBus().relay_pending(
            factory, services, event_types={REGISTRATION_EVENT},
        ) == 1
        async with factory.begin() as session:
            service.audit(session, org, ACTOR, "additional_expense_auto_held", {
                "expense_id": expense_id, "version": 1, "event_id": original_event_id,
                "reason": additional_expense_auto_post.POLICY_HOLD_REASON,
                "dependency": {"kind": additional_expense_auto_post.POLICY_DEPENDENCY},
            })
    else:
        assert await services.event_bus.relay_pending(
            factory, services, event_types={REGISTRATION_EVENT},
        ) == 1

    held = await api.get(f"{expense_path}/{expense_id}")
    assert held.status_code == 200 and held.json()["automation"]["state"] == "held", held.text
    assert held.json()["revisions"] == original_revision

    readiness_path = quarter_path + "/financial-closing-readiness?automatic_evidence=true"
    pending = await api.get(readiness_path)
    assert pending.status_code == 200, pending.text
    september = pending.json()["months"][2]
    assert september["status"] == "blocked" and september["source_document"]["id"] == expense_id
    assert "Правила учёта" in september["blocker"]
    source_path = september["source_document"]["detail_path"]
    assert source_path == f"{accounting}/additional-expenses/{expense_id}/source/1"
    source_before = await api.get(source_path)
    assert source_before.status_code == 200 and source_before.json()["entry_id"] is None
    stale_close = {
        "request_key": str(uuid4()), "expected_basis_digest": pending.json()["basis_digest"],
        "automatic_evidence": True, "include_expense_plan_fact": True,
    }
    denied = await api.post(quarter_path + "/financial-closing-confirm", json=stale_close)
    assert denied.status_code == 422 and "есть препятствия" in denied.text, denied.text

    if not later_document:
        dated_policy = await set_expense_policy("2026-09-05", True)
        assert await OutboxEventBus().relay_pending(factory, services, event_types={POLICY_EVENT}) == 1

    async def recover_registration():
        async with factory.begin() as session:
            await registration_recovery_tick()(session, services)

    await asyncio.gather(recover_registration(), recover_registration())
    queued = await api.get(f"{expense_path}/{expense_id}")
    assert queued.status_code == 200 and queued.json()["automation"]["state"] == "queued", queued.text
    assert queued.json()["revisions"] == original_revision

    async with factory() as session:
        registration_events = (await session.scalars(select(OutboxEvent).where(
            OutboxEvent.event_type == REGISTRATION_EVENT,
            OutboxEvent.payload["expense_id"].as_integer() == expense_id,
        ).order_by(OutboxEvent.id))).all()
    assert len(registration_events) == 2
    assert registration_events[0].payload == registration_events[1].payload
    assert registration_events[0].id == original_event_id

    assert await services.event_bus.relay_pending(factory, services, event_types={REGISTRATION_EVENT}) == 1
    posted = await api.get(f"{expense_path}/{expense_id}")
    assert posted.status_code == 200 and posted.json()["automation"]["state"] == "posted", posted.text
    entry_id = posted.json()["posting"]["entry_id"]
    assert posted.json()["revisions"] == original_revision
    resolved = await api.get(source_path)
    assert resolved.status_code == 200 and resolved.json()["entry_id"] == entry_id, resolved.text

    async with factory() as session:
        [entry] = (await session.scalars(select(Entry).where(
            Entry.organization_id == org, Entry.source == f"procurement:additional-expense:{expense_id}",
        ))).all()
        assert (entry.id, entry.source_version, entry.policy_id) == (entry_id, 1, dated_policy)
        if later_document:
            assert (entry.operation_date, entry.document_date, entry.posting_date) == (
                date(2026, 9, 10), date(2026, 9, 12), date(2026, 9, 12),
            )
        lines = (await session.scalars(select(Line).where(Line.entry_id == entry_id))).all()
        assert {(line.account_code, line.side, line.amount) for line in lines} == {
            ("44", "debit", Decimal("100.00")), ("60", "credit", Decimal("100.00")),
        }

    closed, report_url, archived, command = await _close_quarter(api, accounting)
    assert [(month["month"], month["previously_closed"]) for month in closed["months"]] == [
        ("2026-07", False), ("2026-08", False), ("2026-09", False),
    ]
    report = archived["report"]
    assert report["status"] == "closed_periods"
    assert report["pnl"]["profit"] == "-100.00" and report["balance"]["difference"] == "0.00"
    assert archived["expense_plan_fact"]["accrual"]["months"]["2026-09"]["amount"] == "100.00"
    repeat = await api.post(quarter_path + "/financial-closing-confirm", json=command)
    assert repeat.status_code == 201 and repeat.json() == closed, repeat.text
    assert (await api.get(report_url)).json() == archived

    async with factory() as session:
        entries = (await session.scalars(select(Entry).where(
            Entry.organization_id == org, Entry.source == f"procurement:additional-expense:{expense_id}",
        ))).all()
        assert [row.id for row in entries] == [entry_id]
    assert await services.event_bus.relay_pending(factory, services, event_types={REGISTRATION_EVENT}) == 0
