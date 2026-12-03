"""Partial customer service acts post frozen revenue and VAT once."""
import asyncio
from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select

from core.domain.reference import Currency, Unit
from modules.accounting.models import Account, Entry, Line, Policy
from modules.sales.customer_services import CustomerService, CustomerServicePrice, price_facts
from modules.sales.models import Deal
from modules.sales.service_performances import ServicePerformance
from tests.integration.test_invoice_issuance_postgres import issuance_pg, pg_factory  # noqa: F401
from tests.test_invoice_issuance import create, seed


def _service_price(service_id: int, request_key: str) -> CustomerServicePrice:
    return CustomerServicePrice(
        service_id=service_id,
        revision=1,
        currency="BYN",
        state="active",
        effective_from=date(2026, 8, 1),
        gross_unit=Decimal("14.99"),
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
