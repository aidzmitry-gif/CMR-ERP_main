"""Partial customer service acts post frozen revenue and VAT once."""
import asyncio
from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select

from core.domain.models import Counterparty
from core.domain.reference import Currency, Unit
from modules.accounting import bank_import
from modules.accounting.models import Account, Entry, Line, Policy
from modules.accounting.trade_settlement_report import invoice_receivables
from modules.sales.customer_services import CustomerService, CustomerServicePrice, price_facts
from modules.sales.models import Deal, DealItem
from modules.sales.service_performances import ServicePerformance
from tests.accounting.test_fx_bank_quarter_boundaries_postgres import (
    configured_book,
    save_synthetic_rate,
)
from tests.accounting.test_fx_bank_quarter_boundaries_postgres import (
    source as bank_source,
)
from tests.integration.test_invoice_issuance_postgres import issuance_pg, pg_factory  # noqa: F401
from tests.test_invoice_issuance import create, seed


def _service_price(
    service_id: int,
    request_key: str,
    *,
    currency: str = "BYN",
    gross_unit: str = "14.99",
) -> CustomerServicePrice:
    return CustomerServicePrice(
        service_id=service_id,
        revision=1,
        currency=currency,
        state="active",
        effective_from=date(2026, 8, 1),
        gross_unit=Decimal(gross_unit),
        vat_rate=Decimal("20.00"),
        vat_basis="Synthetic VAT Terms",
        source_evidence="Synthetic approved price",
        actor="fixture",
        request_key=request_key,
        request_digest="1" * 64,
    )


@pytest.mark.integration
async def test_two_partial_service_acts_post_revenue_and_vat_once(issuance_pg):  # noqa: F811
    api, factory = issuance_pg
    suffix = uuid4().hex[:8]

    async with factory() as session:
        ids, base = await seed(api, session, suffix=f"service-acts-{suffix}", reserve_access=True)
        if await session.scalar(select(Currency.id).where(Currency.code == "BYN")) is None:
            session.add(Currency(code="BYN", title="BYN"))
        unit = Unit(code=f"svc-{suffix}", title="Учебный час")
        session.add(unit)
        deal = await session.get(Deal, ids["deal"])
        deal.counterparty_id = ids["buyer"]
        await session.flush()

        service = CustomerService(
            organization_id=ids["org"], code=f"SERVICE-{suffix}", title="Диагностика",
            unit_id=unit.id, actor="fixture",
        )
        session.add(service)
        await session.flush()
        price = _service_price(service.id, f"service-price-{suffix}")
        session.add(price)
        session.add(Policy(
            organization_id=ids["org"], effective_from=date(2026, 1, 1), reference="TEST ONLY",
            inventory_method="specific", allocation_basis="direct_cost", depreciation_method="straight_line",
            normative_reference="synthetic fixture", normative_verified=True, approved_by="issuer",
            document_posting={"purchase": {}, "sales": {
                "buyer_account": "62", "revenue_account": "90.1", "vat_revenue_account": "90.2",
                "vat_payable_account": "68.2", "expense_account": "90.4",
            }},
        ))
        for code, category in (
            ("62", "asset"), ("90.1", "income"), ("90.2", "income"), ("68.2", "liability"),
        ):
            session.add(Account(
                organization_id=ids["org"], code=code, title="Synthetic", category=category,
                valid_from=date(2026, 1, 1), required_dimensions=["contract_id"] if code == "62" else [],
                currency_tracking=True, quantity_tracking=False, cash=False, normative_ref="synthetic",
            ))
        await session.flush()
        selection = {
            "service_id": service.id, "quantity": "3.00", "price_id": price.id,
            "price_digest": price_facts(service, price)["content_digest"],
        }
        await session.commit()

    tomorrow = datetime.now(ZoneInfo("Europe/Minsk")).date() + timedelta(days=1)
    body = {**base, "service_lines": [selection], "valid_until": tomorrow.isoformat()}
    preview = await api.post(f"/sales/deals/{ids['deal']}/invoice-preview", json=body)
    assert preview.status_code == 200, preview.text
    basis = preview.json()
    issue = await create(api, ids, {
        **body, "request_key": f"service-acts-issue-{suffix}", "expected_document_version": 1,
        "expected_basis_digest": basis["basis_digest"],
        "allocations": [{"line_no": 1, "warehouse": "W", "qty": "2.00"}],
        "evidence": "Synthetic complete physical journal", "journal_complete": True,
    })
    assert issue.status_code == 201, issue.text
    invoice = issue.json()["document"]
    invoice_id = invoice["id"]

    options = await api.get(f"/sales/deals/{ids['deal']}/contract/invoice-options")
    assert options.status_code == 200, options.text
    option, = options.json()["options"]
    agreement = await api.post(f"/sales/deals/{ids['deal']}/documents", json={
        "kind": "contract",
        "contract_invoice": {"document_id": invoice_id, "version": invoice["version"]},
        "expected_invoice_review": option["review_token"], "request_key": f"service-acts-contract-{suffix}",
    })
    assert agreement.status_code == 201, agreement.text
    approval = await api.post(
        f"/sales/documents/{agreement.json()['id']}/decide", json={"approved": True},
    )
    assert approval.status_code == 200, approval.text

    endpoint = f"/sales/organizations/{ids['org']}/invoices/{invoice_id}/service-performances"
    exact_invoice = {
        "expected_version": invoice["version"], "expected_content_sha256": invoice["content_sha256"],
    }
    first_act = {
        **exact_invoice, "request_key": str(uuid4()), "act_number": f"ACT-1-{suffix}",
        "performed_on": "2026-09-02", "evidence": "Synthetic signed service act",
        "lines": [{"line_no": 2, "quantity": "1.00"}],
    }
    first_responses = await asyncio.gather(
        api.post(endpoint, json=first_act), api.post(endpoint, json=first_act),
    )
    assert [response.status_code for response in first_responses] == [201, 201], [
        response.text for response in first_responses
    ]
    first, replay = sorted((response.json() for response in first_responses), key=lambda row: row["replayed"])
    assert first["replayed"] is False
    assert replay == {**first, "replayed": True}
    assert first["totals"] == {"net": "12.49", "tax": "2.50", "gross": "14.99"}

    second_act = {
        **exact_invoice, "request_key": str(uuid4()), "act_number": f"ACT-2-{suffix}",
        "performed_on": "2026-09-03", "evidence": "Synthetic signed service act",
        "lines": [{"line_no": 2, "quantity": "2.00"}],
    }
    second_response = await api.post(endpoint, json=second_act)
    assert second_response.status_code == 201, second_response.text
    second = second_response.json()
    assert second["totals"] == {"net": "24.99", "tax": "4.99", "gross": "29.98"}

    september = await api.get(
        f"/accounting/organizations/{ids['org']}/reports",
        params={"start": "2026-09-01", "end": "2026-09-30"},
    )
    assert september.status_code == 200, september.text
    assert september.json()["pnl"] == {"income": "37.48", "expenses": "0.00", "profit": "37.48"}

    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(ServicePerformance)) == 2
        assert await session.scalar(select(func.count()).select_from(Entry).where(
            Entry.operation == "customer_service_sale",
        )) == 2
        journal = (await session.execute(
            select(Line.account_code, Line.side, func.sum(Line.amount))
            .join(Entry, Entry.id == Line.entry_id)
            .where(Entry.operation == "customer_service_sale")
            .group_by(Line.account_code, Line.side)
        )).all()
        assert set(journal) == {
            ("62", "debit", Decimal("44.97")),
            ("90.1", "credit", Decimal("44.97")),
            ("90.2", "debit", Decimal("7.49")),
            ("68.2", "credit", Decimal("7.49")),
        }


@pytest.mark.integration
async def test_usd_service_act_applies_advance_and_posts_once_before_exact_receipt(issuance_pg):  # noqa: F811
    api, factory = issuance_pg
    suffix = uuid4().hex[:8]
    sales_settings = {
        "buyer_account": "62", "revenue_account": "90.1", "vat_revenue_account": "90.2",
        "vat_payable_account": "68.2", "expense_account": "90.4",
    }

    async with factory() as session:
        ids, base = await seed(api, session, suffix=f"usd-service-{suffix}", reserve_access=True)
        deal = await session.get(Deal, ids["deal"])
        deal.counterparty_id = ids["buyer"]
        await session.delete(await session.get(DealItem, ids["item"]))
        for code, category, cash in (
            ("51", "asset", True), ("60", "liability", False), ("62", "asset", False),
            ("90.1", "income", False), ("90.2", "income", False), ("68.2", "liability", False),
        ):
            session.add(Account(
                organization_id=ids["org"], code=code, title="Synthetic USD service",
                category=category, valid_from=date(2026, 1, 1), required_dimensions=[],
                currency_tracking=True, quantity_tracking=False, cash=cash, normative_ref="Synthetic",
            ))
        await session.flush()
        await configured_book(
            session, (ids["org"],), customer_advance=True, seed_foreign_position=False,
            document_posting={"purchase": {}, "sales": sales_settings},
        )
        unit = Unit(code=f"usd-{suffix}", title="Учебный час")
        session.add(unit)
        await session.flush()
        service = CustomerService(
            organization_id=ids["org"], code=f"USD-SERVICE-{suffix}", title="Диагностика",
            unit_id=unit.id, actor="fixture",
        )
        session.add(service)
        await session.flush()
        price = _service_price(
            service.id, f"usd-service-price-{suffix}", currency="USD", gross_unit="100.00",
        )
        session.add(price)
        await session.flush()
        selection = {
            "service_id": service.id, "quantity": "1.00", "price_id": price.id,
            "price_digest": price_facts(service, price)["content_digest"],
        }
        await save_synthetic_rate(session, date(2026, 9, 3), "320.00")
        await save_synthetic_rate(session, date(2026, 9, 4), "350.00")
        await save_synthetic_rate(session, date(2026, 9, 5), "350.00")
        await session.commit()

    profile = await api.post(f"/accounting/organizations/{ids['org']}/seller-profiles", json={
        "source_key": "synthetic-fx-seller", "expected_revision": 1, "effective_from": "2026-01-01",
        "currency": "USD", "address": "Synthetic address", "account": "TEST FX ACCOUNT",
        "bank": "TEST BANK", "bik": "TEST BIK", "director": "Synthetic director",
        "evidence": "Synthetic approved seller", "confirmed": True,
    })
    assert profile.status_code == 201, profile.text
    deal_path = f"/sales/deals/{ids['deal']}"
    valid_until = (datetime.now(ZoneInfo("Europe/Minsk")).date() + timedelta(days=2)).isoformat()
    body = {
        **base, "currency": "USD", "reserve_mode": "service", "pricing": [],
        "service_lines": [selection], "valid_until": valid_until,
    }
    quote = await api.post(deal_path + "/invoice-preview", json=body)
    assert quote.status_code == 200, quote.text
    assert quote.json()["amount"] == "100.00"
    issued = await create(api, ids, {
        **body, "request_key": f"usd-service-issue-{suffix}", "expected_document_version": 1,
        "expected_basis_digest": quote.json()["basis_digest"], "allocations": [],
    })
    assert issued.status_code == 201, issued.text
    invoice = issued.json()["document"]
    options = await api.get(deal_path + "/contract/invoice-options")
    assert options.status_code == 200, options.text
    option, = options.json()["options"]
    contract = await api.post(deal_path + "/documents", json={
        "kind": "contract", "contract_invoice": {"document_id": invoice["id"], "version": invoice["version"]},
        "expected_invoice_review": option["review_token"], "request_key": f"usd-service-contract-{suffix}",
    })
    assert contract.status_code == 201, contract.text
    approval = await api.post(f"/sales/documents/{contract.json()['id']}/decide", json={"approved": True})
    assert approval.status_code == 200, approval.text

    async with factory() as session:
        buyer = await session.get(Counterparty, ids["buyer"])
        payer_unp = buyer.unp
        advance = await bank_source(
            session, ids["org"], amount="40.00", on=date(2026, 9, 3), payer_unp=payer_unp,
        )
        advance_digest = bank_import._digest(bank_import.source_snapshot(advance))

    receipt_path = (
        f"/sales/organizations/{ids['org']}/invoices/{invoice['id']}/foreign-receipt"
    )
    advance_command = {
        "source_transaction_id": advance.id, "source_digest": advance_digest, "request_key": str(uuid4()),
    }
    advance_preview = await api.post(receipt_path + "/preview", json=advance_command)
    assert advance_preview.status_code == 200, advance_preview.text
    assert advance_preview.json()["receipt_allocation"] == {
        "invoice_id": invoice["id"], "currency": "USD",
        "debt": "0.00", "advance": "40.00", "debt_after": "0.00",
    }
    advance_details = advance_preview.json()
    advance_confirmation = {
        **advance_command, "basis_digest": advance_details["basis_digest"], "digest": advance_details["digest"],
    }
    posted_advance = await api.post(receipt_path + "/confirm", json=advance_confirmation)
    assert posted_advance.status_code == 201, posted_advance.text
    advance_replay = await api.post(receipt_path + "/confirm", json=advance_confirmation)
    assert advance_replay.status_code == 201 and advance_replay.json() == posted_advance.json()

    payment_summary_path = f"/sales/organizations/{ids['org']}/invoices/{invoice['id']}/payment-summary"
    advance_summary = await api.get(payment_summary_path)
    assert advance_summary.status_code == 200, advance_summary.text
    assert advance_summary.headers["cache-control"] == "private, no-store"
    initial_cash = advance_summary.json()
    assert (initial_cash["status"], initial_cash["currency"], initial_cash["received"]) == (
        "confirmed", "USD", "40.00",
    )

    act = {
        "expected_version": invoice["version"], "expected_content_sha256": invoice["content_sha256"],
        "request_key": str(uuid4()), "act_number": f"USD-SVC-ACT-{suffix}", "performed_on": "2026-09-04",
        "evidence": "Synthetic signed USD service act", "lines": [{"line_no": 1, "quantity": "1.00"}],
    }
    act_preview = await api.post(
        f"/sales/organizations/{ids['org']}/invoices/{invoice['id']}/service-performances/foreign-preview",
        json=act,
    )
    assert act_preview.status_code == 200, act_preview.text
    valuation = act_preview.json()["valuation"]
    totals = valuation["totals"]
    assert (totals["advance_applied"], totals["debt"], totals["gross_byn"]) == (
        "40.00", "60.00", "338.00",
    )
    assert (totals["net_byn"], totals["vat_byn"]) == ("281.67", "56.33")

    act_path = f"/sales/organizations/{ids['org']}/invoices/{invoice['id']}/service-performances"
    simultaneous = await asyncio.gather(api.post(act_path, json=act), api.post(act_path, json=act))
    assert [response.status_code for response in simultaneous] == [201, 201], [
        response.text for response in simultaneous
    ]
    posted_act, replayed_act = sorted((response.json() for response in simultaneous), key=lambda row: row["replayed"])
    assert posted_act["replayed"] is False
    assert replayed_act == {**posted_act, "replayed": True}
    assert posted_act["valuation_totals"] == totals

    performed_summary = await api.get(payment_summary_path)
    assert performed_summary.status_code == 200, performed_summary.text
    assert performed_summary.json()["received"] == "40.00"

    async with factory() as session:
        debt = await invoice_receivables(
            session, ids["org"], {invoice["id"]: "USD"}, date(2026, 9, 4),
        )
        assert debt[invoice["id"]] == {"status": "open", "amount": "60.00"}
        performances = await session.scalar(
            select(func.count()).select_from(ServicePerformance).where(
                ServicePerformance.document_id == invoice["id"],
            )
        )
        sales_entries = await session.scalar(
            select(func.count()).select_from(Entry).where(
                Entry.organization_id == ids["org"], Entry.operation == "customer_service_sale",
            )
        )
        assert performances == 1
        assert sales_entries == 1
        final_payment = await bank_source(
            session, ids["org"], amount="60.00", on=date(2026, 9, 5), payer_unp=payer_unp,
        )
        payment_digest = bank_import._digest(bank_import.source_snapshot(final_payment))

    payment_command = {
        "source_transaction_id": final_payment.id, "source_digest": payment_digest, "request_key": str(uuid4()),
    }
    payment_preview = await api.post(receipt_path + "/preview", json=payment_command)
    assert payment_preview.status_code == 200, payment_preview.text
    assert payment_preview.json()["receipt_allocation"] == {
        "invoice_id": invoice["id"], "currency": "USD",
        "debt": "60.00", "advance": "0.00", "debt_after": "0.00",
    }
    payment_details = payment_preview.json()
    payment_posted = await api.post(receipt_path + "/confirm", json={
        **payment_command, "basis_digest": payment_details["basis_digest"], "digest": payment_details["digest"],
    })
    assert payment_posted.status_code == 201, payment_posted.text

    paid_summary = await api.get(payment_summary_path)
    assert paid_summary.status_code == 200, paid_summary.text
    final_cash = paid_summary.json()
    assert (final_cash["status"], final_cash["received"], final_cash["net_received"]) == (
        "confirmed", "100.00", "100.00",
    )

    async with factory() as session:
        debt = await invoice_receivables(
            session, ids["org"], {invoice["id"]: "USD"}, date(2026, 9, 5),
        )
        assert debt[invoice["id"]] == {"status": "settled", "amount": "0.00"}
        assert await session.scalar(
            select(func.count()).select_from(ServicePerformance).where(
                ServicePerformance.document_id == invoice["id"],
            )
        ) == 1
        assert await session.scalar(
            select(func.count()).select_from(Entry).where(
                Entry.organization_id == ids["org"], Entry.operation == "customer_service_sale",
            )
        ) == 1
