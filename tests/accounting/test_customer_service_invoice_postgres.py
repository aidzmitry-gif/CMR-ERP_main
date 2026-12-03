"""A stock invoice that also contains an independently priced customer service."""
import json
from copy import deepcopy
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from core.domain.installation import PlatformInstallation
from core.domain.models import OutboxEvent, User
from core.domain.reference import Currency, Unit
from modules.accounting.models import Account, Organization, Policy
from modules.accounting.shipment_source_valuation import calculate
from modules.sales.catalog_price_models import CatalogPriceAccessGrant
from modules.sales.invoice_issuance import InvoiceIssuanceReceipt, verified_receipt
from modules.sales.models import Deal, DealDocument, DealItem
from modules.sales.reservation_source import SalesReservationSource
from modules.wms.invoice_reservations import InvoiceReservation, InvoiceReservationRelease
from modules.wms.models import ReservationVersion, StockMovement
from tests.accounting.test_invoice_settlements import bank
from tests.integration.test_invoice_issuance_postgres import issuance_pg, pg_factory  # noqa: F401
from tests.test_invoice_cancellation import cancel_request
from tests.test_invoice_issuance import create, seed


async def _ensure_service_catalog_access(factory, organization_id):
    async with factory.begin() as session:
        organization = await session.get(Organization, organization_id)
        assert organization is not None

        issuer = await session.scalar(select(User).where(User.username == "issuer"))
        if issuer is None:
            issuer = User(
                username="issuer",
                full_name="Synthetic service price publisher",
                role="director",
                status="active",
            )
            session.add(issuer)
            await session.flush()
        assert issuer.role == "director" and issuer.status == "active"

        installation = await session.get(PlatformInstallation, 1)
        if installation is None:
            session.add(PlatformInstallation(
                id=1,
                revision=1,
                organization_id=organization.id,
                organization_unp=organization.unp,
                request_id="synthetic-service-catalog",
                command_digest="0" * 64,
                actor="issuer",
            ))
        else:
            assert installation.organization_id == organization.id and installation.revision == 1

        price_grant = await session.scalar(select(CatalogPriceAccessGrant).where(
            CatalogPriceAccessGrant.organization_id == organization.id,
            CatalogPriceAccessGrant.user_id == issuer.id,
        ))
        if price_grant is None:
            session.add(CatalogPriceAccessGrant(
                organization_id=organization.id,
                user_id=issuer.id,
                authority="director",
                is_active=True,
            ))
        else:
            assert price_grant.authority == "director" and price_grant.is_active

        currency = await session.scalar(select(Currency).where(Currency.code == "BYN"))
        if currency is None:
            session.add(Currency(code="BYN", title="BYN", is_active=True))
        else:
            assert currency.is_active


async def _create_service(api, organization_id, unit_id, code, title):
    response = await api.post(f"/sales/organizations/{organization_id}/customer-services", json={
        "code": code,
        "title": title,
        "unit_id": unit_id,
        "expected_installation_revision": 1,
    })
    assert response.status_code == 201, response.text
    return response.json()


async def _publish_service_quote(
    api, organization_id, card, *, quantity, as_of, expected_revision, gross_unit, request_key,
):
    service_id = card["id"]
    effective_from = date(2026, 8, 1)
    published = await api.post(
        f"/sales/organizations/{organization_id}/customer-services/{service_id}/prices",
        json={
            "currency": "BYN",
            "expected_revision": expected_revision,
            "expected_installation_revision": 1,
            "effective_from": effective_from.isoformat(),
            "state": "active",
            "gross_unit": gross_unit,
            "vat_rate": "20.00",
            "vat_basis": "Synthetic VAT Terms",
            "source_evidence": "Synthetic price approved for issue",
            "request_key": request_key,
        },
    )
    assert published.status_code == 201, published.text
    assert published.json()["revision"] == expected_revision + 1

    listed = await api.get(
        f"/sales/organizations/{organization_id}/customer-services",
        params={
            "currency": "BYN",
            "as_of": as_of.isoformat(),
            "expected_installation_revision": 1,
            "q": card["code"],
        },
    )
    assert listed.status_code == 200, listed.text
    service, = [item for item in listed.json()["items"] if item["id"] == service_id]
    price = service["price"]
    assert price == published.json()
    assert price["gross_unit"] == gross_unit

    quoted = await api.post(
        f"/sales/organizations/{organization_id}/customer-services/{service_id}/quote",
        json={
            "currency": "BYN",
            "as_of": as_of.isoformat(),
            "quantity": quantity,
            "price_id": price["id"],
            "price_digest": price["content_digest"],
            "expected_installation_revision": 1,
        },
    )
    assert quoted.status_code == 200, quoted.text
    quote = quoted.json()
    assert quote["requires_stock"] is False
    assert quote["price"] == price
    return {
        "service_id": service_id,
        "quantity": quantity,
        "price_id": quote["price"]["id"],
        "price_digest": quote["price"]["content_digest"],
    }, quote




async def test_pg_invoice_service_freezes_price_without_reserving_stock(issuance_pg):  # noqa: F811
    api, factory = issuance_pg
    async with factory() as session:
        ids, base = await seed(api, session, suffix="service-invoice", wms_enabled=True, reserve_access=True)
        if await session.scalar(select(Currency.id).where(Currency.code == "BYN")) is None:
            session.add(Currency(code="BYN", title="BYN"))
        unit = Unit(code="R480-hr", title="Учебный час")
        session.add(unit)
        deal = await session.get(Deal, ids["deal"])
        deal.counterparty_id = ids["buyer"]
        await session.flush()
        unit_id = unit.id
        await session.commit()

    today = datetime.now(ZoneInfo("Europe/Minsk")).date()
    await _ensure_service_catalog_access(factory, ids["org"])
    card = await _create_service(api, ids["org"], unit_id, "DIAGNOSTICS", "Диагностика")
    selection, _ = await _publish_service_quote(
        api, ids["org"], card, quantity="10.00", as_of=today,
        expected_revision=0, gross_unit="100.00", request_key="service-price-r480-v1",
    )
    body = {**base, "document_date": today.isoformat(), "valid_until": (today + timedelta(days=2)).isoformat(),
            "service_lines": [selection]}
    preview_url = f"/sales/deals/{ids['deal']}/invoice-preview"
    preview = await api.post(preview_url, json=body)
    assert preview.status_code == 200, preview.text
    quoted = preview.json()
    goods, service_line = quoted["lines"]
    assert goods["total"] == "240.00" and quoted["amount"] == "1240.00"
    assert (service_line["net"], service_line["tax"], service_line["total"]) == ("833.33", "166.67", "1000.00")
    assert service_line["service"]["unit_title"] == "Учебный час" and "sku_code" not in service_line
    assert {row["sku_code"] for row in quoted["availability"]["rows"]} == {ids["code"]}
    assert (await api.post(preview_url, json={**body, "service_lines": [selection, selection]})).status_code == 422

    issue = {**body, "request_key": "mixed-service-invoice-r480", "expected_document_version": quoted["document_version"],
             "expected_basis_digest": quoted["basis_digest"], "evidence": "Synthetic complete physical journal",
             "journal_complete": True, "allocations": [{"line_no": 1, "warehouse": "W", "qty": "2.00"}]}
    forged = await create(api, ids, {**issue, "allocations": [*issue["allocations"],
                                                            {"line_no": 2, "warehouse": "W", "qty": "10.00"}]})
    assert forged.status_code == 422 and "только для товаров" in forged.text

    async with factory.begin() as session:
        (await session.get(Unit, unit_id)).title = "Уточнённый учебный час"
    stale = await create(api, ids, issue)
    assert stale.status_code == 409, stale.text
    async with factory() as session:
        assert not await session.scalar(select(DealDocument.id).where(DealDocument.deal_id == ids["deal"]))
        assert not await session.scalar(select(func.count()).select_from(ReservationVersion))

    fresh = await api.post(preview_url, json=body)
    assert fresh.status_code == 200, fresh.text
    issue["expected_basis_digest"] = fresh.json()["basis_digest"]
    issued = await create(api, ids, issue)
    assert issued.status_code == 201, issued.text
    doc_id = issued.json()["document"]["id"]
    async with factory() as session:
        doc = await session.get(DealDocument, doc_id)
        receipt = await verified_receipt(session, doc, ids["org"])
        snapshot = deepcopy(doc.snapshot_json)
        service_line = snapshot["lines"][1]
        assert service_line["service"]["unit_title"] == "Уточнённый учебный час"
        assert service_line["service_price_version"]["id"] == selection["price_id"]
        assert snapshot["items"] == snapshot["lines"]
        assert "Товар или услуга" in doc.original_html and "DIAGNOSTICS" in doc.original_html
        assert await session.scalar(select(func.count()).select_from(ReservationVersion)) == 1
        assert await session.scalar(select(func.count()).select_from(StockMovement)) == 1
        source = SalesReservationSource()
        identity = {"organization_id": ids["org"], "expected_version": doc.version,
                    "expected_content_sha256": doc.content_sha256}
        shipping = await source.invoice_shipping_source(
            session, doc_id, **identity, operation="historical_claim", read_only=True,
        )
        physical = [{"line_no": 1, "sku_code": ids["code"], "qty": "2.00"}]
        assert shipping["lines"] == physical
        commercial = await source.invoice_shipment_valuation_source(session, doc_id, **identity)
        assert commercial["amount"] == "1240.00"
        assert calculate(commercial, physical, [])["totals"] == {"net": "200.00", "tax": "40.00", "gross": "240.00"}
        with pytest.raises(ValueError, match="не совпадает"):
            calculate(commercial, [{"line_no": 2, "sku_code": None, "qty": "1.00"}], [])
        reservation = receipt.reservation_digest
    options = await api.get(f"/sales/deals/{ids['deal']}/contract/invoice-options")
    assert options.status_code == 200, options.text
    contract, = options.json()["options"]
    assert contract["scope"] == "invoice" and contract["contract_amount"] == "1240.00"
    assert [row["name"] for row in contract["lines"]] == ["Exact goods", "Диагностика"]
    contracted = await api.post(f"/sales/deals/{ids['deal']}/documents", json={
        "kind": "contract", "contract_invoice": {"document_id": doc_id, "version": contract["version"]},
        "expected_invoice_review": contract["review_token"], "request_key": "mixed-service-contract-r480",
    })
    assert contracted.status_code == 201, contracted.text
    async with factory() as session:
        frozen_contract = await session.get(DealDocument, contracted.json()["id"])
        assert frozen_contract.snapshot_json["items"][1]["service_id"] == card["id"]

    # Submit matching lines to the independent guard and then change one fact in both copies.
    guard = text("SELECT sales.assert_service_invoice_lines(CAST(:snapshot AS jsonb), :org, 'stock', :reservation)")
    async with factory() as session:
        args = {"org": ids["org"], "reservation": reservation}
        await session.execute(guard, {**args, "snapshot": json.dumps(snapshot)})
        await session.rollback()
        with pytest.raises(IntegrityError, match="Invalid mixed service invoice scope"):
            await session.execute(guard, {**args, "snapshot": json.dumps({**snapshot, "lines": snapshot["lines"][:1]})})
        await session.rollback()
        for field, value, reason in (
            ("unit", "wrong", "organization and unit"), ("gross_unit", "999.00", "price is stale"),
            ("sku_code", ids["code"], "identity or quantity"), ("net", "830.00", "amounts do not match"),
            ("service_price_version", {**service_line["service_price_version"], "content_digest": "0" * 64},
             "price is stale"),
        ):
            false_snapshot = deepcopy(snapshot)
            for key in ("lines", "items"):
                false_snapshot[key][1][field] = value
            with pytest.raises(IntegrityError, match=reason):
                await session.execute(guard, {**args, "snapshot": json.dumps(false_snapshot)})
            await session.rollback()
    await _publish_service_quote(
        api, ids["org"], card, quantity="10.00", as_of=today,
        expected_revision=1, gross_unit="110.00", request_key="service-price-r480-v2",
    )
    async with factory() as session:
        with pytest.raises(IntegrityError, match="price is stale"):
            await session.execute(guard, {**args, "snapshot": json.dumps(snapshot)})
        await session.rollback()
    replay = await create(api, ids, issue)
    assert replay.status_code == 200 and replay.json()["replayed"]
    async with factory() as session:
        assert (await session.get(DealDocument, doc_id)).snapshot_json == snapshot
        assert await session.scalar(select(func.count()).select_from(InvoiceIssuanceReceipt)) == 1


async def test_pg_service_only_invoice_payment_cancel_and_replace(issuance_pg):  # noqa: F811
    api, factory = issuance_pg
    today = datetime.now(ZoneInfo("Europe/Minsk")).date()
    async with factory() as session:
        ids, base = await seed(api, session, suffix="svc-only")
        if await session.scalar(select(Currency.id).where(Currency.code == "BYN")) is None:
            session.add(Currency(code="BYN", title="BYN"))
        unit = Unit(code="svc-hour", title="Час")
        session.add(unit)
        deal = await session.get(Deal, ids["deal"])
        deal.counterparty_id = ids["buyer"]
        policy = Policy(organization_id=ids["org"], effective_from=date(2026, 1, 1), reference="TEST ONLY",
                        inventory_method="specific", allocation_basis="direct_cost", depreciation_method="straight_line",
                        normative_reference="synthetic fixture", normative_verified=True, approved_by="issuer")
        session.add(policy)
        for code, cash in (("51", True), ("62", False)):
            session.add(Account(organization_id=ids["org"], code=code, title="Synthetic", category="asset",
                                valid_from=date(2026, 1, 1), required_dimensions=[], currency_tracking=True,
                                quantity_tracking=False, cash=cash, normative_ref="synthetic"))
        await session.flush()
        book = (ids["org"], policy.id)
        unit_id = unit.id
        original_stock_movements = await session.scalar(select(func.count()).select_from(StockMovement))
        await session.commit()
    await _ensure_service_catalog_access(factory, ids["org"])
    card = await _create_service(api, ids["org"], unit_id, "SERVICE-H", "Ремонт аккумулятора")
    selection, _ = await _publish_service_quote(
        api, ids["org"], card, quantity="10.00", as_of=today,
        expected_revision=0, gross_unit="100.00", request_key="service-price-r481-v1",
    )
    valid_until = (today + timedelta(days=2)).isoformat()
    body = {**base, "reserve_mode": "service", "pricing": [], "service_lines": [selection], "valid_until": valid_until}
    preview_url = f"/sales/deals/{ids['deal']}/invoice-preview"
    wrong = await api.post(preview_url, json=body)
    assert wrong.status_code == 422 and "В сделке есть товары" in wrong.text
    async with factory.begin() as session:
        await session.delete(await session.get(DealItem, ids["item"]))
    assert (await api.post(preview_url, json={**body, "service_lines": []})).status_code == 422
    assert (await api.post(preview_url, json={**body, "pricing": base["pricing"]})).status_code == 422
    valid = await api.post(preview_url, json=body)
    assert valid.status_code == 200, valid.text
    preview = valid.json()
    assert preview["availability"] is None and preview["amount"] == "1000.00"
    issue = {**body, "request_key": "service-only-original-r481", "allocations": [],
             "expected_document_version": preview["document_version"], "expected_basis_digest": preview["basis_digest"]}
    assert (await create(api, ids, {**issue, "unreserved_confirmed": True})).status_code == 422
    result = await create(api, ids, issue)
    assert result.status_code == 201, result.text
    invoice = result.json()["document"]
    assert invoice["reserve_mode"] == "service" and result.json()["reservation_digest"] is None
    doc_id = invoice["id"]
    selection_url = f"/sales/deals/{ids['deal']}/contract/invoice-options"
    options = await api.get(selection_url)
    assert options.status_code == 200, options.text
    option, = options.json()["options"]
    assert option["contract_amount"] == "1000.00"
    assert option["lines"] == [{"name": "Ремонт аккумулятора", "unit": "svc-hour", "quantity": "10.00"}]
    async with factory() as session:
        saved = await session.get(DealDocument, doc_id)
        original = (saved.original_html, saved.content_sha256, saved.snapshot_json)
        assert "<th>Услуга</th>" in saved.original_html and "Счёт на услуги." in saved.original_html
        assert await verified_receipt(session, saved, ids["org"])
        with pytest.raises(ValueError):
            await SalesReservationSource().invoice_shipping_source(session, doc_id,
                organization_id=ids["org"], expected_version=saved.version, expected_content_sha256=saved.content_sha256)
        await session.rollback()
    prefix = f"/sales/organizations/{ids['org']}/invoices/{doc_id}"
    incoming = await bank(api, book, doc_id, "service-only-bank", amount="1000.00")
    payment = {"bank_entry_id": incoming, "source_key": "service-only-bank", "amount": "1000.00",
               "evidence": "Synthetic service invoice payment"}
    allocation = await api.post(prefix + "/settlements", json=payment)
    assert allocation.status_code == 201, allocation.text
    assert (await api.post(prefix + "/settlements", json=payment)).json() == allocation.json()
    money = (await api.get(prefix + "/money-basis")).json()
    assert money["money_state"] == "funds_held" and "funds_not_fully_refunded" in money["blockers"]
    outgoing = await bank(api, book, doc_id, "service-only-refund", amount="1000.00", direction="payment")
    refunded = await api.post(prefix + "/settlements", json={**payment, "bank_entry_id": outgoing,
                              "source_key": "service-only-refund", "refund_of": allocation.json()["id"]})
    assert refunded.status_code == 201, refunded.text
    path, cancel_body = await cancel_request(api, ids["org"], {"document_id": doc_id,
        "version": invoice["version"], "content_sha256": invoice["content_sha256"]})
    cancelled = await api.post(path, json=cancel_body)
    assert cancelled.status_code == 201, cancelled.text
    assert cancelled.json()["stock_outcome"] == "no_stock_release" and cancelled.json()["release_id"] is None
    assert (await api.post(path, json=cancel_body)).json() == cancelled.json()
    revision = await api.post(f"/sales/documents/{doc_id}/revision", json={
        "reason": "Corrected service price", "request_key": "service-only-replacement-draft"})
    assert revision.status_code == 201, revision.text
    child_id = revision.json()["id"]
    assert revision.json()["reserve_mode"] == "service"
    replacement_price, _ = await _publish_service_quote(
        api, ids["org"], card, quantity="10.00", as_of=today,
        expected_revision=1, gross_unit="110.00", request_key="service-price-r481-v2",
    )
    replacement_body = dict(body, service_lines=[replacement_price])
    changed_quantity = await api.post(preview_url, json={**replacement_body, "document_id": child_id,
        "service_lines": [dict(replacement_price, quantity="9.00")]})
    assert changed_quantity.status_code == 422 and "совпадать с исходным" in changed_quantity.text
    prepared = await api.post(preview_url, json={**replacement_body, "document_id": child_id})
    assert prepared.status_code == 200, prepared.text
    candidate = prepared.json()
    replacement = await api.post(f"/sales/documents/{child_id}/issue", json={**replacement_body,
        "request_key": "service-only-replacement-issue", "allocations": [],
        "expected_document_version": candidate["document_version"], "expected_basis_digest": candidate["basis_digest"]})
    assert replacement.status_code == 200, replacement.text
    assert replacement.json()["document"]["amount"] == 1100.0
    async with factory() as session:
        old = await session.get(DealDocument, doc_id)
        assert (old.original_html, old.content_sha256, old.snapshot_json) == original
        assert old.superseded_by_id == child_id
        assert await session.scalar(select(func.count()).select_from(StockMovement)) == original_stock_movements
        for model in (ReservationVersion, InvoiceReservation, InvoiceReservationRelease):
            assert not await session.scalar(select(func.count()).select_from(model))
        assert not await session.scalar(select(OutboxEvent).where(OutboxEvent.event_type == "sales.stock.reserved"))
