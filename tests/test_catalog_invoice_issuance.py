"""Catalog gross-price invoices use the existing immutable ERP issuance path."""

from copy import deepcopy
from datetime import date
from decimal import Context, Decimal, localcontext
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, event, func, select, update

from core.domain.installation import PlatformInstallation
from core.domain.models import OutboxEvent, Sku, User
from core.domain.reference import Currency
from core.services.auth import CurrentUser, get_current_user
from modules.accounting.models import AccessGrant, Account, Organization, Policy
from modules.hr.models import Employee
from modules.sales import documents, invoice_issuance
from modules.sales.accounting_ownership import DealOwnership
from modules.sales.catalog_price_store import PricePublicationCommand, publish_price
from modules.sales.client_document_register import DealClientBinding, preview_snapshot
from modules.sales.invoice_issuance import (
    InvoiceIssuanceReceipt,
    canonical_request,
    verified_receipt,
)
from modules.sales.models import Deal, DealDocument, DealItem
from modules.sales.schemas import (
    InvoiceCatalogPrice,
    InvoiceCreate,
    InvoiceIssuanceReconcileIn,
    InvoicePreviewInput,
)
from modules.wms.invoice_reservations import InvoiceReservation
from modules.wms.models import (
    ReservationVersion,
    StockMovement,
    WarehouseDirectory,
    WarehouseEmployeeAccess,
)
from tests.accounting.test_invoice_settlements import bank
from tests.test_catalog_origin_choices import (
    _accepted_qc_origin,
    _grant_catalog_access,
    _source_selection_group,
    _strict_warehouse,
)
from tests.test_invoice_issuance import command as legacy_command
from tests.test_invoice_issuance import create as create_invoice
from tests.test_invoice_issuance import no_issue, physical_profile, seed


def _legacy_on_order_wire():
    return {
        "reserve_mode": "on_order",
        "organization_id": 101,
        "currency": "BYN",
        "document_date": "2026-09-01",
        "valid_until": "2026-09-06",
        "pricing": [{"item_id": 17, "unit_price_net": "100.00", "vat_rate": "20.00"}],
        "pricing_evidence": "Legacy negotiated net price",
        "request_key": "legacy-net-key-1",
        "expected_document_version": 2,
        "expected_basis_digest": "a" * 64,
        "allocations": [],
        "evidence": None,
        "journal_complete": None,
        "unreserved_confirmed": True,
    }


def _reconciliation_sql_trace(session):
    engine = session.bind.sync_engine
    trace = {"statements": [], "commits": 0, "rollbacks": 0}

    def statement(_connection, _cursor, sql, _parameters, _context, _many):
        trace["statements"].append(sql)

    def commit(_connection):
        trace["commits"] += 1

    def rollback(_connection):
        trace["rollbacks"] += 1

    event.listen(engine, "before_cursor_execute", statement)
    event.listen(engine, "commit", commit)
    event.listen(engine, "rollback", rollback)
    return trace, lambda: (
        event.remove(engine, "before_cursor_execute", statement),
        event.remove(engine, "commit", commit),
        event.remove(engine, "rollback", rollback),
    )


def _assert_reconciliation_has_no_writes(trace):
    mutating = {"INSERT", "UPDATE", "DELETE", "MERGE", "CREATE", "ALTER", "DROP", "REPLACE"}
    writes = [sql for sql in trace["statements"] if sql.lstrip().split(None, 1)[0].upper() in mutating]
    assert not writes, writes
    assert trace["commits"] == 0
    assert trace["rollbacks"] >= 1


def _assert_reconciled_result_matches_issuance(reconciled, issued):
    original = issued.json()
    for key in ("status", "organization_id", "document_version", "content_sha256", "reservation_digest", "replayed"):
        assert reconciled["receipt"][key] == original[key]
    document_keys = (
        "id", "kind", "number", "status", "amount", "reserve_status", "reserve_mode",
        "version", "original_state", "content_sha256", "issued_at",
    )
    for key in document_keys:
        assert reconciled["receipt"]["document"][key] == original["document"][key]
    assert "payment_terms" not in reconciled["receipt"]["document"]


def _catalog_body(base, version, *, source_note="Published price snapshot"):
    return {
        **base,
        "pricing": [{
            "item_id": base["pricing"][0]["item_id"],
            "catalog_price_version_id": version.id,
            "catalog_price_digest": version.content_digest,
        }],
        "pricing_evidence": source_note,
    }


async def _publish_catalog_price(
    session, ids, *, expected_revision=0, sku_id=None, gross_unit="100.00",
    vat_rate="20.00", vat_basis="Synthetic 20% VAT basis",
    source_evidence="Synthetic published catalog price", state="active",
    effective_from=date(2026, 1, 1), request_key=None, currency="BYN",
):
    organization = await session.get(Organization, ids["org"])
    assert organization is not None
    installation = await session.get(PlatformInstallation, 1)
    if installation is None:
        installation = PlatformInstallation(
            id=1, revision=1, organization_id=organization.id,
            organization_unp=organization.unp, request_id="synthetic-invoice-price",
            command_digest="0" * 64, actor="synthetic-publisher",
        )
        session.add(installation)
    else:
        installation.revision = 1
        installation.organization_id = organization.id
        installation.organization_unp = organization.unp
        installation.request_id = "synthetic-invoice-price"
        installation.command_digest = "0" * 64
        installation.actor = "synthetic-publisher"
    if await session.scalar(select(Currency).where(Currency.code == currency)) is None:
        session.add(Currency(code=currency, title=f"Synthetic {currency}", is_active=True))
    await session.flush()
    sku_id = ids["sku"] if sku_id is None else sku_id
    fields = {
        "organization_id": organization.id,
        "sku_id": sku_id,
        "currency": currency,
        "expected_revision": expected_revision,
        "expected_installation_revision": 1,
        "effective_from": effective_from,
        "state": state,
        "gross_unit": gross_unit,
        "vat_rate": vat_rate,
        "vat_basis": vat_basis,
        "source_evidence": source_evidence,
        "request_key": request_key or f"invoice-price-{organization.id}-{sku_id}-{expected_revision + 1}-{uuid4().hex[:8]}",
    }
    if state == "withdrawn":
        fields.update(gross_unit=None, vat_rate=None, vat_basis=None)
    version = await publish_price(
        session, PricePublicationCommand(**fields), actor="synthetic:catalog-publisher",
    )
    await session.commit()
    return version


async def _catalog_issue_command(api, ids, body, *, key="catalog-issue-key-1"):
    cmd, preview = await legacy_command(api, ids, body, key=key)
    return cmd, preview


async def _grant_invoice_access(api, ids, warehouse_names=("W",), *, can_select=False, can_ship=False,
                                username="issuer"):
    """Explicit test-only issuer grant for these synthetic invoice warehouses."""
    factory = api._transport.app.state.core.services.db.session_factory
    async with factory() as access_session:
        user = await access_session.scalar(select(User).where(User.username == username))
        if user is None:
            employee = Employee(full_name="Synthetic invoice issuer", status="active")
            access_session.add(employee)
            await access_session.flush()
            user = User(
                username=username, full_name="Synthetic invoice issuer",
                employee_id=employee.id, role="director", status="active",
            )
            access_session.add(user)
            await access_session.flush()
        assert user.status == "active" and type(user.employee_id) is int
        employee = await access_session.get(Employee, user.employee_id)
        assert employee is not None and employee.status == "active"
        warehouses = (await access_session.scalars(select(WarehouseDirectory).where(
            WarehouseDirectory.organization_id == ids["org"],
            WarehouseDirectory.name.in_(warehouse_names),
            WarehouseDirectory.is_active.is_(True),
        ).order_by(WarehouseDirectory.id))).all()
        assert {row.name for row in warehouses} == set(warehouse_names)
        for warehouse in warehouses:
            grant = await access_session.scalar(select(WarehouseEmployeeAccess).where(
                WarehouseEmployeeAccess.employee_id == user.employee_id,
                WarehouseEmployeeAccess.warehouse_id == warehouse.id,
            ))
            if grant is None:
                access_session.add(WarehouseEmployeeAccess(
                    employee_id=user.employee_id,
                    warehouse_id=warehouse.id,
                    can_read=True,
                    can_select=can_select,
                    can_reserve=True,
                    can_ship=can_ship,
                ))
            else:
                assert grant.can_read is True and grant.can_reserve is True, (
                    "Explicit invoice fixture must not restore a revoked warehouse grant"
                )
                if can_select:
                    assert grant.can_select is True, "Explicit fixture must not restore selection access"
                else:
                    grant.can_select = False
                if can_ship:
                    assert grant.can_ship is True, "Explicit fixture must not restore shipment access"
        await access_session.commit()


async def test_catalog_gross_physical_profile_stale_and_frozen_replay(api, session):
    ids, base = await seed(api, session, qty="3")
    await _grant_invoice_access(api, ids)
    sku = await session.get(Sku, ids["sku"])
    sku.attributes = {"unit_physical": physical_profile()}
    await session.commit()
    version = await _publish_catalog_price(session, ids)
    body = _catalog_body(base, version)
    old_cmd, old_preview = await _catalog_issue_command(api, ids, body)
    line = old_preview["lines"][0]
    assert (line["net_mass_total_g"], line["packed_mass_total_g"], line["estimated_packages"]) == (1500, 1650, 2)
    assert (line["net"], line["tax"], line["total"]) == ("250.00", "50.00", "300.00")
    sku.attributes = {"unit_physical": physical_profile(net=600, packed=650)}
    await session.commit()
    stale = await create_invoice(api, ids, old_cmd)
    assert stale.status_code == 409, stale.text
    await no_issue(session)
    cmd, preview = await _catalog_issue_command(api, ids, body)
    assert preview["basis_digest"] != old_preview["basis_digest"]
    assert preview["lines"][0]["net_mass_total_g"] == 1800
    issued = await create_invoice(api, ids, cmd)
    assert issued.status_code == 201, issued.text
    doc = await session.get(DealDocument, issued.json()["document"]["id"])
    receipt = await verified_receipt(session, doc, ids["org"])
    frozen = deepcopy(doc.snapshot_json)
    saved = frozen["items"][0]
    assert saved["unit_physical"] == physical_profile(net=600, packed=650)
    assert (saved["net_mass_total_g"], saved["packed_mass_total_g"], saved["estimated_packages"]) == (1800, 1950, 2)
    assert (saved["net"], saved["tax"], saved["total"]) == ("250.00", "50.00", "300.00")
    original, content_sha, receipt_digest = doc.original_html, doc.content_sha256, receipt.snapshot_digest
    sku.attributes = {"unit_physical": physical_profile(net=None, packed=None, package=None)}
    await session.commit()
    replay = await create_invoice(api, ids, cmd)
    assert replay.status_code == 200 and replay.json()["replayed"] is True, replay.text
    await session.refresh(doc)
    assert doc.snapshot_json == frozen and doc.original_html == original
    assert doc.content_sha256 == content_sha and receipt.snapshot_digest == receipt_digest == documents.digest(frozen)


@pytest.mark.asyncio
async def test_catalog_gross_invoice_freezes_sku_master_fields_and_price_on_replay(api, session):
    ids, base = await seed(api, session, qty="2", physical="10")
    await _grant_invoice_access(api, ids)
    sku = await session.get(Sku, ids["sku"])
    sku.unit = "шт"
    sku.weight_kg = 1.25
    sku.tnved_code = "8507600000"
    sku.attributes = {"unit_physical": physical_profile(net=400, packed=450, package=1)}
    await session.commit()
    version = await _publish_catalog_price(
        session, ids, gross_unit="100.00", vat_rate="20.00",
        vat_basis="Frozen synthetic VAT basis", source_evidence="Frozen synthetic gross price",
    )
    command, preview = await _catalog_issue_command(
        api, ids, _catalog_body(base, version, source_note="Frozen synthetic gross price"),
        key="catalog-master-price-replay-1",
    )
    assert preview["price_mode"] == "catalog_gross_v1"
    assert preview["amount"] == "200.00"
    assert (preview["lines"][0]["gross_unit"], preview["lines"][0]["net"],
            preview["lines"][0]["tax"], preview["lines"][0]["total"]) == (
        "100.00", "166.67", "33.33", "200.00",
    )

    issued = await create_invoice(api, ids, command)
    assert issued.status_code == 201, issued.text
    original_id = issued.json()["document"]["id"]
    doc = await session.get(DealDocument, original_id)
    receipt = await verified_receipt(session, doc, ids["org"])
    frozen = deepcopy(doc.snapshot_json)
    original_html = doc.original_html
    content_sha = doc.content_sha256
    receipt_digest = receipt.snapshot_digest
    item = frozen["items"][0]
    assert frozen["price_mode"] == "catalog_gross_v1"
    assert (item["unit"], item["weight_kg"], item["tnved_code"], item["master_source"]) == (
        "шт", "1.25", "8507600000", "sku_current",
    )
    assert item["unit_physical"] == physical_profile(net=400, packed=450, package=1)
    assert (item["net_mass_total_g"], item["packed_mass_total_g"], item["estimated_packages"]) == (800, 900, 2)
    assert (item["gross_unit"], item["vat_rate"], item["vat_basis"], item["net"], item["tax"], item["total"]) == (
        "100.00", "20.00", "Frozen synthetic VAT basis", "166.67", "33.33", "200.00",
    )
    assert item["catalog_price_version"] == {
        "id": version.id,
        "content_digest": version.content_digest,
        "revision": version.revision,
        "organization_id": ids["org"],
        "sku_id": ids["sku"],
        "currency": "BYN",
        "effective_from": "2026-01-01",
        "source_evidence": "Frozen synthetic gross price",
    }
    assert doc.amount == Decimal("200.00")
    assert "Цена с НДС" in original_html and "100.00" in original_html and "Exact goods" in original_html
    assert content_sha == documents.digest(original_html)
    assert receipt_digest == documents.digest(frozen)

    sku.title = "Changed synthetic SKU title"
    sku.unit = "уп"
    sku.weight_kg = 9.5
    sku.tnved_code = "8507900000"
    sku.attributes = {"unit_physical": {
        "unit": "уп", "net_mass_g": 900, "packed_mass_g": 950, "units_per_package": 3,
    }}
    await session.commit()
    current_price = await _publish_catalog_price(
        session, ids, expected_revision=1, gross_unit="125.00",
        source_evidence="Published price after the first invoice",
    )
    next_deal = Deal(
        number="ERP-NEXT", title="Synthetic repeat order",
        counterparty="Synthetic CRM display name", counterparty_id=ids["buyer"],
    )
    session.add(next_deal)
    await session.flush()
    next_item = DealItem(deal_id=next_deal.id, sku_id=sku.id, qty=Decimal("2"))
    session.add_all([
        next_item,
        DealOwnership(
            deal_id=next_deal.id, organization_id=ids["org"], snapshot={},
            evidence="Synthetic ownership for the next order", actor="issuer",
        ),
        DealClientBinding(
            deal_id=next_deal.id, organization_id=ids["org"], counterparty_id=ids["buyer"],
            snapshot=await preview_snapshot(session, ids["org"], next_deal, ids["buyer"]),
            evidence="Synthetic exact binding for the next order", actor="issuer",
        ),
    ])
    await session.commit()
    next_ids = {**ids, "deal": next_deal.id, "item": next_item.id}
    next_base = {**base, "pricing": [{"item_id": next_item.id}]}
    next_body = _catalog_body(next_base, current_price)
    before_qty_change = await api.post(f"/sales/deals/{next_deal.id}/invoice-preview", json=next_body)
    assert before_qty_change.status_code == 200, before_qty_change.text
    first_preview = before_qty_change.json()
    assert first_preview["amount"] == "250.00"
    assert first_preview["lines"][0]["net_mass_total_g"] == 1800
    assert first_preview["lines"][0]["packed_mass_total_g"] == 1900
    next_item.qty = Decimal("3")
    await session.commit()
    next_command, next_preview = await _catalog_issue_command(
        api, next_ids, next_body, key="catalog-master-price-new-order",
    )
    assert next_preview["amount"] == "375.00"
    assert next_preview["lines"][0]["net_mass_total_g"] == 2700
    assert next_preview["lines"][0]["packed_mass_total_g"] == 2850
    next_issued = await create_invoice(api, next_ids, next_command)
    assert next_issued.status_code == 201, next_issued.text
    next_id = next_issued.json()["document"]["id"]
    assert next_id != original_id
    next_doc = await session.get(DealDocument, next_id)
    next_line = next_doc.snapshot_json["items"][0]
    assert (next_line["unit"], next_line["weight_kg"], next_line["tnved_code"]) == (
        "уп", "9.5", "8507900000",
    )
    assert (
        next_line["net_mass_total_g"], next_line["packed_mass_total_g"], next_line["estimated_packages"],
    ) == (2700, 2850, 1)
    assert (next_line["gross_unit"], next_line["net"], next_line["tax"], next_line["total"]) == (
        "125.00", "312.50", "62.50", "375.00",
    )
    assert next_line["catalog_price_version"]["id"] == current_price.id != version.id
    assert next_doc.amount == Decimal("375.00")
    assert next_doc.content_sha256 == documents.digest(next_doc.original_html)

    replay = await create_invoice(api, ids, command)
    assert replay.status_code == 200 and replay.json()["replayed"] is True, replay.text
    assert replay.json()["document"]["id"] == original_id
    await session.refresh(doc)
    current_receipt = await verified_receipt(session, doc, ids["org"])
    assert doc.snapshot_json == frozen and doc.original_html == original_html
    assert doc.content_sha256 == content_sha == documents.digest(original_html)
    assert current_receipt.snapshot_digest == receipt_digest == documents.digest(frozen)


def test_catalog_price_dto_is_strict_and_old_net_model_hash_is_frozen():
    wire = _legacy_on_order_wire()
    data = InvoiceCreate.model_validate({**wire, "kind": "invoice"})
    assert data.model_dump(mode="json", exclude={"kind", "document_id"}) == wire
    assert type(data.pricing[0]).__name__ == "InvoicePrice"
    assert documents.digest(canonical_request(42, None, data)) == "a9b14a1e03d8819ffa38212bae33be3fd5cfd2f6dc98f153cc7c603f1d77b617"

    catalog = InvoicePreviewInput.model_validate({
        "organization_id": 101,
        "currency": "BYN",
        "document_date": "2026-09-01",
        "valid_until": "2026-09-06",
        "pricing": [{"item_id": 17, "catalog_price_version_id": 3, "catalog_price_digest": "b" * 64}],
        "pricing_evidence": "Published price snapshot",
    })
    assert type(catalog.pricing[0]) is InvoiceCatalogPrice
    assert catalog.model_dump(mode="json")["pricing"] == [{
        "item_id": 17, "catalog_price_version_id": 3, "catalog_price_digest": "b" * 64,
    }]
    for invalid in (
        {"item_id": True, "catalog_price_version_id": 3, "catalog_price_digest": "b" * 64},
        {"item_id": "17", "catalog_price_version_id": 3, "catalog_price_digest": "b" * 64},
        {"item_id": 0, "catalog_price_version_id": 3, "catalog_price_digest": "b" * 64},
        {"item_id": 17, "catalog_price_version_id": False, "catalog_price_digest": "b" * 64},
        {"item_id": 17, "catalog_price_version_id": "3", "catalog_price_digest": "b" * 64},
        {"item_id": 17, "catalog_price_version_id": 0, "catalog_price_digest": "b" * 64},
        {"item_id": 17, "catalog_price_version_id": 3, "catalog_price_digest": "B" * 64},
    ):
        with pytest.raises(ValidationError):
            InvoiceCatalogPrice.model_validate(invalid)
    with pytest.raises(ValidationError, match="exactly one"):
        InvoicePreviewInput.model_validate({
            "organization_id": 101, "currency": "BYN",
            "document_date": "2026-09-01", "valid_until": "2026-09-06",
            "pricing": [
                {"item_id": 17, "catalog_price_version_id": 3, "catalog_price_digest": "b" * 64},
                {"item_id": 17, "catalog_price_version_id": 4, "catalog_price_digest": "c" * 64},
            ],
            "pricing_evidence": "Published price snapshot",
        })


@pytest.mark.asyncio
async def test_catalog_gross_10_by_100_freezes_gross_line_and_supports_unreserved_issue(api, session, tmp_path):
    ids, base = await seed(api, session, qty="10", physical="10")
    await _grant_invoice_access(api, ids)
    version = await _publish_catalog_price(
        session, ids, gross_unit="100.00", vat_rate="20.00",
        vat_basis="Approved synthetic VAT 20%", source_evidence="Approved synthetic gross price",
    )
    body = _catalog_body(base, version)
    cmd, preview = await _catalog_issue_command(api, ids, body, key="catalog-stock-key-1")
    assert preview["price_mode"] == "catalog_gross_v1"
    assert preview["amount"] == "1000.00"
    line = preview["lines"][0]
    assert (line["gross_unit"], line["qty"], line["net"], line["tax"], line["total"]) == (
        "100.00", "10.00", "833.33", "166.67", "1000.00",
    )
    assert "price" not in line
    assert line["vat_rate"] == "20.00" and line["vat_basis"] == "Approved synthetic VAT 20%"
    assert line["algorithm"] == "gross_net_first_half_up_v1"
    assert line["catalog_price_version"] == {
        "id": version.id,
        "content_digest": version.content_digest,
        "revision": version.revision,
        "organization_id": ids["org"],
        "sku_id": ids["sku"],
        "currency": "BYN",
        "effective_from": "2026-01-01",
        "source_evidence": "Approved synthetic gross price",
    }
    issued = await create_invoice(api, ids, cmd)
    assert issued.status_code == 201, issued.text
    doc = await session.get(DealDocument, issued.json()["document"]["id"])
    assert isinstance(doc.original_html, str)
    assert doc.amount == Decimal("1000.00")
    assert doc.snapshot_json["price_mode"] == "catalog_gross_v1"
    assert "Цена с НДС" in doc.original_html and "100.00" in doc.original_html
    issued_html = tmp_path / "catalog-invoice-1000.html"
    issued_html.write_text(doc.original_html, encoding="utf-8")
    print(f"Issued catalog invoice HTML: {issued_html}")

    # The same existing issue path also records catalog gross facts for an explicitly unreserved invoice.
    order_ids, order_base = await seed(api, session, qty="2", physical="10", suffix="-order")
    order_version = await _publish_catalog_price(session, order_ids, gross_unit="100.00", vat_rate="20.00")
    order_body = {**_catalog_body(order_base, order_version), "reserve_mode": "on_order"}
    order_preview = await api.post(f"/sales/deals/{order_ids['deal']}/invoice-preview", json=order_body)
    assert order_preview.status_code == 200, order_preview.text
    order_cmd = {
        **order_body,
        "request_key": "catalog-order-key-1",
        "expected_document_version": order_preview.json()["document_version"],
        "expected_basis_digest": order_preview.json()["basis_digest"],
        "allocations": [],
        "evidence": None,
        "journal_complete": None,
        "unreserved_confirmed": True,
    }
    order_issued = await create_invoice(api, order_ids, order_cmd)
    assert order_issued.status_code == 201, order_issued.text
    assert order_issued.json()["document"]["reserve_status"] == "unreserved"
    order_doc = await session.get(DealDocument, order_issued.json()["document"]["id"])
    assert order_doc.snapshot_json["price_mode"] == "catalog_gross_v1"


@pytest.mark.asyncio
async def test_catalog_gross_125_by_3_rounds_once_at_line_level(api, session):
    ids, base = await seed(api, session, qty="3", physical="10")
    version = await _publish_catalog_price(session, ids, gross_unit="125.00", vat_rate="20.00")
    preview = await api.post(
        f"/sales/deals/{ids['deal']}/invoice-preview", json=_catalog_body(base, version),
    )
    assert preview.status_code == 200, preview.text
    line = preview.json()["lines"][0]
    assert (line["gross_unit"], line["qty"], line["net"], line["tax"], line["total"]) == (
        "125.00", "3.00", "312.50", "62.50", "375.00",
    )
    assert preview.json()["amount"] == "375.00"


@pytest.mark.asyncio
async def test_catalog_fractional_quantity_zero_vat_and_overflow(api, session):
    ids, base = await seed(api, session, qty="1.25", physical="10")
    version = await _publish_catalog_price(
        session, ids, gross_unit="10.00", vat_rate="0.00", vat_basis="No VAT in synthetic example",
    )
    preview = await api.post(
        f"/sales/deals/{ids['deal']}/invoice-preview", json=_catalog_body(base, version),
    )
    assert preview.status_code == 200, preview.text
    line = preview.json()["lines"][0]
    assert (line["qty"], line["net"], line["tax"], line["total"]) == (
        "1.25", "12.50", "0.00", "12.50",
    )
    huge = await _publish_catalog_price(
        session, ids, expected_revision=1, gross_unit="999999999999.99", vat_rate="20.00",
    )
    rejected = await api.post(
        f"/sales/deals/{ids['deal']}/invoice-preview", json=_catalog_body(base, huge),
    )
    assert rejected.status_code == 422, rejected.text

    # Corrupt legacy and catalog source quantities must fail before either branch quantizes them.
    for bad_qty in (Decimal("Infinity"), Decimal("1000000000000.00")):
        await session.execute(update(DealItem).where(DealItem.id == ids["item"]).values(qty=bad_qty))
        await session.commit()
        legacy_invalid = await api.post(f"/sales/deals/{ids['deal']}/invoice-preview", json=base)
        catalog_invalid = await api.post(
            f"/sales/deals/{ids['deal']}/invoice-preview", json=_catalog_body(base, version),
        )
        assert legacy_invalid.status_code == 422, legacy_invalid.text
        assert catalog_invalid.status_code == 422, catalog_invalid.text
        await no_issue(session)


@pytest.mark.asyncio
async def test_catalog_price_requires_exact_scope_digest_active_and_effective_version(api, session):
    ids, base = await seed(api, session)
    unavailable = _catalog_body(base, type("Missing", (), {"id": 999999, "content_digest": "0" * 64})())
    absent = await api.post(f"/sales/deals/{ids['deal']}/invoice-preview", json=unavailable)
    assert absent.status_code == 409, absent.text

    active = await _publish_catalog_price(session, ids)
    wrong_digest = _catalog_body(base, type("WrongDigest", (), {"id": active.id, "content_digest": "f" * 64})())
    assert (await api.post(f"/sales/deals/{ids['deal']}/invoice-preview", json=wrong_digest)).status_code == 409

    other_sku = Sku(code="OTHER-CATALOG-PRICE", title="Other synthetic goods", unit="шт")
    session.add(other_sku)
    await session.commit()
    foreign_scope = await _publish_catalog_price(
        session, ids, sku_id=other_sku.id, request_key=f"other-sku-{ids['org']}-1",
    )
    wrong_scope = _catalog_body(base, foreign_scope)
    assert (await api.post(f"/sales/deals/{ids['deal']}/invoice-preview", json=wrong_scope)).status_code == 409

    future = await _publish_catalog_price(
        session, ids, expected_revision=1, effective_from=date(2026, 12, 1),
        request_key=f"future-{ids['org']}-price",
    )
    future_body = _catalog_body(base, future)
    assert (await api.post(f"/sales/deals/{ids['deal']}/invoice-preview", json=future_body)).status_code == 409

    wrong_currency = await _publish_catalog_price(
        session, ids, currency="USD", request_key=f"usd-{ids['org']}-price",
    )
    wrong_currency_body = _catalog_body(base, wrong_currency)
    assert (await api.post(
        f"/sales/deals/{ids['deal']}/invoice-preview", json=wrong_currency_body,
    )).status_code == 409

    foreign_ids, _ = await seed(api, session, suffix="-foreign-price-org")
    foreign_org_price = await _publish_catalog_price(
        session, foreign_ids, request_key=f"foreign-{foreign_ids['org']}-price",
    )
    foreign_org_body = _catalog_body(base, foreign_org_price)
    assert (await api.post(
        f"/sales/deals/{ids['deal']}/invoice-preview", json=foreign_org_body,
    )).status_code == 409

    withdrawn = await _publish_catalog_price(
        session, ids, expected_revision=2, state="withdrawn", gross_unit=None,
        vat_rate=None, vat_basis=None,
    )
    withdrawn_body = _catalog_body(base, withdrawn)
    assert (await api.post(f"/sales/deals/{ids['deal']}/invoice-preview", json=withdrawn_body)).status_code == 409


@pytest.mark.asyncio
async def test_catalog_price_change_after_preview_conflicts_without_issue_artifacts(api, session):
    ids, base = await seed(api, session)
    await _grant_invoice_access(api, ids)
    version = await _publish_catalog_price(session, ids, gross_unit="100.00")
    cmd, preview = await _catalog_issue_command(api, ids, _catalog_body(base, version))
    newer = await _publish_catalog_price(
        session, ids, expected_revision=1, gross_unit="125.00", request_key=f"new-{ids['org']}-price",
    )
    assert newer.revision == 2
    stale = await create_invoice(api, ids, cmd)
    assert stale.status_code == 409, stale.text
    await no_issue(session)
    assert preview["amount"] == "200.00"


@pytest.mark.asyncio
async def test_catalog_issue_replay_after_new_publication_returns_frozen_original(api, session):
    ids, base = await seed(api, session)
    await _grant_invoice_access(api, ids)
    version = await _publish_catalog_price(session, ids, gross_unit="100.00")
    cmd, _ = await _catalog_issue_command(api, ids, _catalog_body(base, version))
    issued = await create_invoice(api, ids, cmd)
    assert issued.status_code == 201, issued.text
    doc = await session.get(DealDocument, issued.json()["document"]["id"])
    receipt = await verified_receipt(session, doc, ids["org"])
    frozen = deepcopy(doc.snapshot_json)
    original_html, content_sha = doc.original_html, doc.content_sha256
    await _publish_catalog_price(
        session, ids, expected_revision=1, gross_unit="125.00", request_key=f"after-{ids['org']}-issue",
    )
    replay = await create_invoice(api, ids, cmd)
    assert replay.status_code == 200 and replay.json()["replayed"] is True, replay.text
    await session.refresh(doc)
    assert doc.snapshot_json == frozen and doc.original_html == original_html
    assert doc.content_sha256 == content_sha
    assert (await verified_receipt(session, doc, ids["org"])).snapshot_digest == documents.digest(frozen)
    assert receipt.response["document"]["content_sha256"] == content_sha


@pytest.mark.asyncio
async def test_unitless_catalog_sku_blocks_fresh_invoice_preview_and_issue(api, session):
    ids, base = await seed(api, session)
    await _grant_invoice_access(api, ids)
    version = await _publish_catalog_price(session, ids)
    body = _catalog_body(base, version)
    cmd, _ = await _catalog_issue_command(api, ids, body, key="unitless-first-issue")

    sku = await session.get(Sku, ids["sku"])
    sku.unit = "\u0085"
    await session.commit()

    preview = await api.post(f"/sales/deals/{ids['deal']}/invoice-preview", json=body)
    assert preview.status_code == 422 and ids["code"] in preview.text, preview.text
    issue = await create_invoice(api, ids, cmd)
    assert issue.status_code == 422 and ids["code"] in issue.text, issue.text
    await no_issue(session)


@pytest.mark.asyncio
async def test_issued_catalog_invoice_exact_replay_survives_unit_becoming_blank(api, session):
    ids, base = await seed(api, session)
    await _grant_invoice_access(api, ids)
    version = await _publish_catalog_price(session, ids)
    cmd, _ = await _catalog_issue_command(
        api, ids, _catalog_body(base, version), key="unitless-replay-original",
    )
    issued = await create_invoice(api, ids, cmd)
    assert issued.status_code == 201, issued.text
    doc = await session.get(DealDocument, issued.json()["document"]["id"])
    receipt = await verified_receipt(session, doc, ids["org"])
    receipt_digest = receipt.snapshot_digest
    frozen = deepcopy(doc.snapshot_json)
    original_html, content_sha = doc.original_html, doc.content_sha256

    sku = await session.get(Sku, ids["sku"])
    sku.unit = "  "
    await session.commit()
    replay = await create_invoice(api, ids, cmd)
    assert replay.status_code == 200 and replay.json()["replayed"] is True, replay.text
    assert replay.json()["document"]["id"] == doc.id
    await session.refresh(doc)
    await session.refresh(receipt)
    assert doc.snapshot_json == frozen
    assert doc.original_html == original_html and doc.content_sha256 == content_sha
    assert receipt.snapshot_digest == receipt_digest
    assert (await verified_receipt(session, doc, ids["org"])).snapshot_digest == receipt_digest


@pytest.mark.asyncio
async def test_catalog_invoice_rejects_hybrid_and_incomplete_mixed_coverage(api, session):
    ids, base = await seed(api, session)
    version = await _publish_catalog_price(session, ids)
    body = _catalog_body(base, version)
    forged = {**body, "pricing": [{**body["pricing"][0], "gross_unit": "1.00", "unit_price_net": "0.01"}]}
    assert (await api.post(f"/sales/deals/{ids['deal']}/invoice-preview", json=forged)).status_code == 422
    with pytest.raises(ValidationError):
        InvoiceCatalogPrice.model_validate({
            "item_id": ids["item"], "catalog_price_version_id": version.id,
            "catalog_price_digest": version.content_digest, "unit_price_net": "0.01",
        })
    mixed = InvoicePreviewInput.model_validate({
        "organization_id": ids["org"], "currency": "BYN",
        "document_date": "2026-09-01", "valid_until": "2026-09-06",
        "pricing": [
            {"item_id": ids["item"], "catalog_price_version_id": version.id,
             "catalog_price_digest": version.content_digest},
            {"item_id": ids["item"] + 100, "unit_price_net": "1.00", "vat_rate": "20.00"},
        ],
        "pricing_evidence": "Synthetic",
    })
    assert len(mixed.pricing) == 2
    incomplete = await api.post(f"/sales/deals/{ids['deal']}/invoice-preview", json=mixed.model_dump(mode="json"))
    assert incomplete.status_code == 422, incomplete.text


@pytest.mark.asyncio
async def test_catalog_invoice_stale_deal_quantity_conflicts_before_capture(api, session):
    ids, base = await seed(api, session, qty="2")
    await _grant_invoice_access(api, ids)
    version = await _publish_catalog_price(session, ids)
    cmd, _ = await _catalog_issue_command(api, ids, _catalog_body(base, version))
    item = await session.get(DealItem, ids["item"])
    item.qty = Decimal("3.00")
    await session.commit()
    stale = await create_invoice(api, ids, cmd)
    assert stale.status_code == 409, stale.text
    await no_issue(session)


@pytest.mark.asyncio
async def test_catalog_gross_issue_settles_exact_1000_through_existing_bank_path(api, session):
    ids, base = await seed(api, session, qty="10", physical="10")
    await _grant_invoice_access(api, ids)
    version = await _publish_catalog_price(session, ids, gross_unit="100.00")
    cmd, _ = await _catalog_issue_command(api, ids, _catalog_body(base, version), key="bank-catalog-1000")
    issued = await create_invoice(api, ids, cmd)
    assert issued.status_code == 201, issued.text
    doc_id = issued.json()["document"]["id"]

    policy = Policy(
        organization_id=ids["org"], effective_from=date(2026, 1, 1), reference="TEST ONLY",
        inventory_method="specific", allocation_basis="direct_cost", depreciation_method="straight_line",
        normative_reference="synthetic fixture", normative_verified=True, approved_by="issuer",
    )
    session.add(policy)
    for code, cash in (("51", True), ("62", False)):
        session.add(Account(
            organization_id=ids["org"], code=code, title="Synthetic", category="asset",
            valid_from=date(2026, 1, 1), required_dimensions=[], currency_tracking=True,
            quantity_tracking=False, cash=cash, normative_ref="synthetic",
        ))
    await session.commit()
    entry = await bank(api, (ids["org"], policy.id), doc_id, "catalog-gross-1000", amount="1000.00")
    settlement = await api.post(
        f"/sales/organizations/{ids['org']}/invoices/{doc_id}/settlements",
        json={"bank_entry_id": entry, "source_key": "catalog-gross-1000", "amount": "1000.00",
              "evidence": "Synthetic exact gross invoice settlement"},
    )
    assert settlement.status_code == 201, settlement.text
    held = await api.get(f"/sales/organizations/{ids['org']}/invoices/{doc_id}/settlements")
    assert held.status_code == 200 and held.json()["net_received"] == "1000.00", held.text


@pytest.mark.asyncio
async def test_legacy_net_issue_original_and_replay_survive_catalog_publication(api, session):
    ids, base = await seed(api, session)
    await _grant_invoice_access(api, ids)
    cmd, preview = await legacy_command(api, ids, base, key="legacy-net-replay-1")
    assert preview["amount"] == "240.00"
    issued = await create_invoice(api, ids, cmd)
    assert issued.status_code == 201, issued.text
    doc = await session.get(DealDocument, issued.json()["document"]["id"])
    frozen = deepcopy(doc.snapshot_json)
    original_html, content_sha = doc.original_html, doc.content_sha256
    line = frozen["lines"][0]
    assert line["price"] == "100.00" and "gross_unit" not in line
    assert "price_mode" not in frozen and "Цена нетто" in original_html
    await _publish_catalog_price(session, ids, gross_unit="125.00")
    replay = await create_invoice(api, ids, cmd)
    assert replay.status_code == 200 and replay.json()["replayed"] is True, replay.text
    await session.refresh(doc)
    assert doc.snapshot_json == frozen and doc.original_html == original_html and doc.content_sha256 == content_sha


async def _mixed_seed(api, session, *, catalog_first=False, suffix="mixed"):
    ids, base = await seed(api, session, qty="3", suffix=suffix)
    second_sku = Sku(code=f"{ids['code']}-SECOND", title="Second exact goods", unit="шт")
    session.add(second_sku)
    await session.flush()
    second = DealItem(deal_id=ids["deal"], sku_id=second_sku.id, qty=Decimal("3.00"))
    session.add_all([second, StockMovement(organization_id=ids["org"], sku_code=second_sku.code,
        warehouse="W", kind="in", qty=Decimal("10.00"), reason="receipt")])
    await session.flush()
    first_item, second_item, second_sku_id = ids["item"], second.id, second_sku.id
    await session.commit()
    catalog_item = first_item if catalog_first else second_item
    net_item = second_item if catalog_first else first_item
    ids = {**ids, "sku": ids["sku"] if catalog_first else second_sku_id,
           "catalog_item": catalog_item, "net_item": net_item}
    version = await _publish_catalog_price(session, ids, gross_unit="100.00")
    version_id, digest = version.id, version.content_digest
    listed = await api.get(f"/sales/deals/{ids['deal']}/items")
    assert listed.status_code == 200, listed.text
    item = next(row for row in listed.json() if row["id"] == catalog_item)
    selected = await api.post(f"/sales/deals/{ids['deal']}/items/{catalog_item}/catalog-price", json={
        "catalog_context": {"organization_id": ids["org"], "installation_revision": 1},
        "catalog_price_selection": {"version_id": version_id, "content_digest": digest,
                                    "currency": "BYN", "selected_on": "2026-08-15"},
        "request_key": str(uuid4()), "expected_edit_token": item["edit_token"],
    })
    assert selected.status_code == 200, selected.text
    base["pricing"] = [{"item_id": net_item, "unit_price_net": "100.00", "vat_rate": "20.00"},
                       {"item_id": catalog_item, "catalog_price_version_id": version_id,
                        "catalog_price_digest": digest}]
    return ids, base


async def _mixed_command(api, ids, base, *, reserve_mode="stock"):
    body = {**base, "reserve_mode": reserve_mode}
    response = await api.post(f"/sales/deals/{ids['deal']}/invoice-preview", json=body)
    assert response.status_code == 200, response.text
    preview = response.json()
    command = {**body, "request_key": str(uuid4()), "expected_document_version": preview["document_version"],
               "expected_basis_digest": preview["basis_digest"], "allocations": []}
    if reserve_mode == "stock":
        command.update(allocations=[{"line_no": row["line_no"], "warehouse": "W", "qty": row["qty"]}
                                    for row in preview["lines"]],
                       evidence="Synthetic complete journal", journal_complete=True)
    else:
        command["unreserved_confirmed"] = True
    return command, preview


async def _item_facts(session, deal_id):
    rows = (await session.scalars(select(DealItem).where(DealItem.deal_id == deal_id)
                                  .order_by(DealItem.id).execution_options(populate_existing=True))).all()
    return [(row.id, row.sku_id, row.qty, row.unit_price, row.catalog_price_version_id,
             row.catalog_price_selected_on) for row in rows]


@pytest.mark.parametrize("catalog_first", [False, True], ids=["net_first", "catalog_first"])
@pytest.mark.parametrize("reserve_mode", ["stock", "on_order"])
async def test_mixed_660_preserves_both_item_orders_original_and_replay(api, session, catalog_first, reserve_mode):
    ids, base = await _mixed_seed(api, session, catalog_first=catalog_first)
    if reserve_mode == "stock":
        await _grant_invoice_access(api, ids)
    before = await _item_facts(session, ids["deal"])
    base["pricing"].reverse()  # Request order is independent of the actual saved item-ID order.
    cmd, preview = await _mixed_command(api, ids, base, reserve_mode=reserve_mode)
    assert preview["price_mode"] == "mixed_v1" and preview["amount"] == "660.00"
    assert [row["item_id"] for row in preview["lines"]] == [row[0] for row in before]
    assert (preview["lines"][0]["item_id"] == ids["catalog_item"]) is catalog_first
    by_item = {row["item_id"]: row for row in preview["lines"]}
    net, gross = by_item[ids["net_item"]], by_item[ids["catalog_item"]]
    assert (net["price"], net["net"], net["tax"], net["total"]) == ("100.00", "300.00", "60.00", "360.00")
    assert (gross["gross_unit"], gross["net"], gross["tax"], gross["total"]) == ("100.00", "250.00", "50.00", "300.00")
    assert "gross_unit" not in net and "price" not in gross
    assert gross["catalog_price_selected_on"] == "2026-08-15" != preview["document_date"]
    assert sum(Decimal(row["net"]) for row in preview["lines"]) == Decimal("550.00")
    assert sum(Decimal(row["tax"]) for row in preview["lines"]) == Decimal("110.00")
    issued = await create_invoice(api, ids, cmd)
    assert issued.status_code == 201, issued.text
    doc_id = issued.json()["document"]["id"]
    doc = await session.get(DealDocument, doc_id)
    frozen, html, sha = deepcopy(doc.snapshot_json), doc.original_html, doc.content_sha256
    receipt_digest = (await verified_receipt(session, doc, ids["org"])).snapshot_digest
    assert "100.00 без НДС" in html and "100.00 с НДС" in html and "660.00" in html
    assert "<th>Цена</th>" in html and len(frozen["lines"]) == 2
    assert await _item_facts(session, ids["deal"]) == before
    await _publish_catalog_price(session, ids, expected_revision=1, gross_unit="125.00")
    replay = await create_invoice(api, ids, cmd)
    assert replay.status_code == 200 and replay.json()["replayed"] is True, replay.text
    doc = await session.get(DealDocument, doc_id, populate_existing=True)
    assert (doc.snapshot_json, doc.original_html, doc.content_sha256) == (frozen, html, sha)
    assert (await verified_receipt(session, doc, ids["org"])).snapshot_digest == receipt_digest
    assert await _item_facts(session, ids["deal"]) == before


@pytest.mark.parametrize("invalid,status", [("hybrid", 422), ("duplicate", 422), ("missing", 422), ("net_bypass", 409)])
async def test_mixed_rejects_invalid_composition_without_artifacts(api, session, invalid, status):
    ids, body = await _mixed_seed(api, session)
    before = await _item_facts(session, ids["deal"])
    if invalid == "hybrid":
        body["pricing"][1]["unit_price_net"] = "1.00"
    elif invalid == "duplicate":
        body["pricing"].append(dict(body["pricing"][0]))
    elif invalid == "missing":
        body["pricing"].pop(0)
    else:
        body["pricing"][1] = {"item_id": ids["catalog_item"], "unit_price_net": "1.00", "vat_rate": "20.00"}
    response = await api.post(f"/sales/deals/{ids['deal']}/invoice-preview", json=body)
    assert response.status_code == status, response.text
    await no_issue(session)
    assert await _item_facts(session, ids["deal"]) == before


@pytest.mark.parametrize("invalid", ["digest", "currency", "organization", "sku", "future", "withdrawn", "superseded"])
async def test_mixed_catalog_scope_and_current_applicability_rollback(api, session, invalid):
    ids, body = await _mixed_seed(api, session)
    await _grant_invoice_access(api, ids)
    cmd, _ = await _mixed_command(api, ids, body)
    before = await _item_facts(session, ids["deal"])
    if invalid == "digest":
        cmd["pricing"][1]["catalog_price_digest"] = "f" * 64
    elif invalid == "currency":
        currency = await session.scalar(select(Currency).where(Currency.code == "USD"))
        if currency is None:
            session.add(Currency(code="USD", title="Synthetic USD", is_active=True))
        else:
            currency.is_active = True
        await session.commit()
        usd_profile = await api.post(f"/accounting/organizations/{ids['org']}/seller-profiles", json={
            "source_key": "mixed-usd-seller", "expected_revision": 1, "effective_from": "2026-01-02",
            "currency": "USD", "address": "USD seller address", "account": "SYNTHETIC USD ACCOUNT",
            "bank": "TEST BANK", "bik": "TEST BIK", "director": "Synthetic director",
            "evidence": "Synthetic confirmed USD requisites", "confirmed": True,
        })
        assert usd_profile.status_code == 201, usd_profile.text
        assert usd_profile.json()["seller"]["currency"] == "USD"
        cmd["currency"] = "USD"
    elif invalid in {"organization", "sku"}:
        other_ids, _ = await seed(api, session, suffix="foreign")
        foreign = await _publish_catalog_price(session, other_ids if invalid == "organization" else ids,
                                               sku_id=other_ids["sku"])
        cmd["pricing"][1].update(catalog_price_version_id=foreign.id, catalog_price_digest=foreign.content_digest)
    else:
        changes = {"expected_revision": 1}
        if invalid == "future":
            changes["effective_from"] = date(2026, 10, 1)
        elif invalid == "withdrawn":
            changes["state"] = "withdrawn"
        else:
            changes["gross_unit"] = "125.00"
        newer = await _publish_catalog_price(session, ids, **changes)
        if invalid == "future":
            cmd["pricing"][1].update(catalog_price_version_id=newer.id, catalog_price_digest=newer.content_digest)
    response = await create_invoice(api, ids, cmd)
    assert response.status_code == 409, response.text
    if invalid == "currency":
        assert response.json()["detail"] == "Catalog price changed or is unavailable; preview again"
    await no_issue(session)
    assert await _item_facts(session, ids["deal"]) == before


@pytest.mark.parametrize("changed", ["quantity", "seller_profile"])
async def test_mixed_stale_preview_rolls_back_before_capture(api, session, changed):
    ids, body = await _mixed_seed(api, session)
    await _grant_invoice_access(api, ids)
    cmd, _ = await _mixed_command(api, ids, body)
    if changed == "quantity":
        await session.execute(update(DealItem).where(DealItem.id == ids["net_item"]).values(qty=Decimal("4.00")))
        await session.commit()
    else:
        changed_profile = await api.post(f"/accounting/organizations/{ids['org']}/seller-profiles", json={
            "source_key": "mixed-second-seller", "expected_revision": 1, "effective_from": "2026-01-02",
            "currency": "BYN", "address": "Changed address", "account": "NEW ACCOUNT", "bank": "TEST BANK",
            "bik": "TEST BIK", "director": "Director", "evidence": "Synthetic revised profile", "confirmed": True,
        })
        assert changed_profile.status_code == 201, changed_profile.text
    response = await create_invoice(api, ids, cmd)
    assert response.status_code == 409, response.text
    await no_issue(session)


@pytest.mark.parametrize("overflow", [False, True], ids=["low_decimal_context", "aggregate_limit"])
async def test_mixed_net_precision_and_invoice_limit(api, session, overflow):
    ids, body = await _mixed_seed(api, session)
    body["pricing"][0]["unit_price_net"] = "999999999999.99" if overflow else "123456789.12"
    with localcontext(Context(prec=6)):
        response = await api.post(f"/sales/deals/{ids['deal']}/invoice-preview", json=body)
    if overflow:
        assert response.status_code == 422, response.text
        await no_issue(session)
    else:
        assert response.status_code == 200, response.text
        preview = response.json()
        net = next(row for row in preview["lines"] if row["item_id"] == ids["net_item"])
        assert (net["net"], net["tax"], net["total"]) == ("370370367.36", "74074073.47", "444444440.83")
        assert preview["amount"] == "444444740.83"


async def test_stock_issue_binds_exact_saved_multiwarehouse_sources_and_replays_original(api, session):
    ids, base = await seed(api, session, qty="6.00", suffix="-saved-origin-multi")
    await _publish_catalog_price(session, ids)
    await _strict_warehouse(session, ids["org"], "ISSUE-B", wms_enabled=True)
    await _strict_warehouse(session, ids["org"], "ISSUE-A", wms_enabled=True)
    await _grant_invoice_access(api, ids, ("ISSUE-A", "ISSUE-B"), can_select=True)
    origin_b = await _accepted_qc_origin(
        api, session, ids["org"], ids["sku"], "4.00", warehouse_name="ISSUE-B", wms_enabled=True,
    )
    origin_a = await _accepted_qc_origin(
        api, session, ids["org"], ids["sku"], "2.00", warehouse_name="ISSUE-A", wms_enabled=True,
    )
    group_b = await _source_selection_group(
        api, session, ids["org"], ids["sku"], "4.00", warehouse_name="ISSUE-B",
        wms_enabled=True, origin=origin_b,
    )
    group_a = await _source_selection_group(
        api, session, ids["org"], ids["sku"], "2.00", warehouse_name="ISSUE-A",
        wms_enabled=True, origin=origin_a,
    )
    groups = [
        {name: value for name, value in group.items() if name != "origin"}
        for group in (group_b, group_a)
    ]
    items = await api.get(f"/sales/deals/{ids['deal']}/items")
    assert items.status_code == 200, items.text
    bound = await api.post(f"/sales/deals/{ids['deal']}/items/{ids['item']}/origin-selection", json={
        "catalog_context": {"organization_id": ids["org"], "installation_revision": 1},
        "origin_selection": {"warehouses": groups},
        "request_key": str(uuid4()),
        "expected_edit_token": items.json()[0]["edit_token"],
    })
    assert bound.status_code == 200, bound.text
    selection = bound.json()["origin_selection"]
    assert [row["warehouse"] for row in selection["snapshot"]["warehouses"]] == ["ISSUE-A", "ISSUE-B"]
    await _grant_invoice_access(api, ids, ("ISSUE-A", "ISSUE-B"))
    factory = api._transport.app.state.core.services.db.session_factory
    async with factory() as verify_session:
        issuer = await verify_session.scalar(select(User).where(User.username == "issuer"))
        assert issuer is not None and type(issuer.employee_id) is int
        reserve_grants = (await verify_session.scalars(select(WarehouseEmployeeAccess).join(
            WarehouseDirectory, WarehouseDirectory.id == WarehouseEmployeeAccess.warehouse_id,
        ).where(
            WarehouseEmployeeAccess.employee_id == issuer.employee_id,
            WarehouseDirectory.organization_id == ids["org"],
            WarehouseDirectory.name.in_(["ISSUE-A", "ISSUE-B"]),
        ).execution_options(populate_existing=True))).all()
        assert len(reserve_grants) == 2 and all(
            row.can_read is True and row.can_select is False and row.can_reserve is True
            for row in reserve_grants
        )

    preview_response = await api.post(f"/sales/deals/{ids['deal']}/invoice-preview", json=base)
    assert preview_response.status_code == 200, preview_response.text
    preview = preview_response.json()
    assert set(preview["availability"]["basis_by_warehouse"]) == {"ISSUE-A", "ISSUE-B"}
    line = preview["lines"][0]
    assert line["origin_selection_version"] == 1
    assert line["origin_selection_digest"] == selection["selection_digest"]
    allocations = [{
        "line_no": line["line_no"], "warehouse": group["warehouse"], "qty": group["qty"],
        "origin_slices": group["origin_slices"],
    } for group in groups]
    command = {
        **base,
        "request_key": f"origin-stock-{uuid4().hex}",
        "expected_document_version": preview["document_version"],
        "expected_basis_digest": preview["basis_digest"],
        "allocations": allocations,
        "evidence": "Synthetic allocation by saved source selection",
        "journal_complete": True,
    }
    await no_issue(session)
    wrong = deepcopy(command)
    wrong["request_key"] = f"origin-wrong-{uuid4().hex}"
    wrong["allocations"][0]["origin_slices"][0]["receipt_line_id"] += 100000
    rejected = await create_invoice(api, ids, wrong)
    assert rejected.status_code == 409, rejected.text
    await no_issue(session)
    invalid_shapes = [
        allocations[:1],
        [allocations[0], allocations[0], allocations[1]],
    ]
    for invalid in invalid_shapes:
        changed = deepcopy(command)
        changed["request_key"] = f"origin-allocation-shape-{uuid4().hex}"
        changed["allocations"] = invalid
        rejected = await create_invoice(api, ids, changed)
        assert rejected.status_code == 409, rejected.text
        assert rejected.json()["detail"] == "Invoice allocation differs from the saved source selection"
        await no_issue(session)

    unauthorized_extra = deepcopy(command)
    unauthorized_extra["request_key"] = f"origin-extra-deny-{uuid4().hex}"
    unauthorized_extra["allocations"] = allocations + [{
        "line_no": line["line_no"], "warehouse": "EXTRA-WAREHOUSE", "qty": "1.00",
        "origin_slices": allocations[0]["origin_slices"],
    }]
    denied_extra = await create_invoice(api, ids, unauthorized_extra)
    assert denied_extra.status_code == 403, denied_extra.text
    assert denied_extra.json()["detail"] == "Нет доступа к выбранному складу"
    await no_issue(session)

    await _grant_invoice_access(api, ids, ("W",))
    authorized_extra = deepcopy(command)
    authorized_extra["request_key"] = f"origin-extra-auth-{uuid4().hex}"
    authorized_extra["allocations"] = allocations + [{
        "line_no": line["line_no"], "warehouse": "W", "qty": "1.00",
        "origin_slices": allocations[0]["origin_slices"],
    }]
    rejected_extra = await create_invoice(api, ids, authorized_extra)
    assert rejected_extra.status_code == 409, rejected_extra.text
    assert rejected_extra.json()["detail"] == "Invoice allocation differs from the saved source selection"
    await no_issue(session)

    issued = await create_invoice(api, ids, command)
    assert issued.status_code == 201, issued.text
    document_id = issued.json()["document"]["id"]
    doc = await session.get(DealDocument, document_id, populate_existing=True)
    reservation = await session.get(InvoiceReservation, document_id, populate_existing=True)
    assert doc is not None and reservation is not None
    frozen = deepcopy(doc.snapshot_json)
    frozen_html = doc.original_html
    frozen_sha = doc.content_sha256
    receipt = await verified_receipt(session, doc, ids["org"])
    receipt_facts = (
        receipt.request_key, receipt.request_hash, receipt.snapshot_digest,
        receipt.reservation_digest, deepcopy(receipt.response), receipt.actor, receipt.created_at,
    )
    reservation_facts = (
        reservation.digest, deepcopy(reservation.snapshot),
        deepcopy(reservation.execution_modes), reservation.actor,
    )
    saved_line = frozen["items"][0]
    assert saved_line["origin_selection_version"] == 1
    assert saved_line["origin_selection_digest"] == selection["selection_digest"]
    saved_allocations = reservation.snapshot["allocations"]
    assert [(row["warehouse"], row["qty"]) for row in saved_allocations] == [
        ("ISSUE-A", "2.00"), ("ISSUE-B", "4.00"),
    ]
    assert reservation.snapshot["command"]["allocations"] == saved_allocations
    for row, group in zip(saved_allocations, (groups[1], groups[0]), strict=True):
        assert row["origin_slices"] == group["origin_slices"]
    before_replay = (
        reservation.digest,
        await session.scalar(select(func.count()).select_from(ReservationVersion)),
        await session.scalar(select(func.count()).select_from(OutboxEvent).where(
            OutboxEvent.event_type.in_(["sales.invoice.issued", "sales.stock.reserved"]))),
    )
    item = await session.get(DealItem, ids["item"], populate_existing=True)
    assert item is not None
    item.origin_selection = {"corrupt-after-issue": True}
    await session.commit()
    replay = await create_invoice(api, ids, command)
    assert replay.status_code == 200, replay.text
    assert replay.json() == {**issued.json(), "replayed": True}
    current_reservation = await session.get(InvoiceReservation, document_id, populate_existing=True)
    assert current_reservation is not None
    await session.refresh(doc)
    await session.refresh(current_reservation)
    current_receipt = await verified_receipt(session, doc, ids["org"])
    assert (doc.snapshot_json, doc.original_html, doc.content_sha256) == (
        frozen, frozen_html, frozen_sha,
    )
    assert (
        current_receipt.request_key, current_receipt.request_hash, current_receipt.snapshot_digest,
        current_receipt.reservation_digest, current_receipt.response,
        current_receipt.actor, current_receipt.created_at,
    ) == receipt_facts
    assert (
        current_reservation.digest, current_reservation.snapshot,
        current_reservation.execution_modes, current_reservation.actor,
    ) == reservation_facts
    assert (
        current_reservation.digest,
        await session.scalar(select(func.count()).select_from(ReservationVersion)),
        await session.scalar(select(func.count()).select_from(OutboxEvent).where(
            OutboxEvent.event_type.in_(["sales.invoice.issued", "sales.stock.reserved"]))),
    ) == before_replay
    assert doc.snapshot_json == frozen


async def test_on_order_issue_does_not_read_or_capture_saved_origin_selection(api, session):
    ids, base = await seed(api, session, qty="2.00", suffix="-origin-on-order")
    await _publish_catalog_price(session, ids)
    origin = await _accepted_qc_origin(
        api, session, ids["org"], ids["sku"], "2.00", warehouse_name="ONORDER-ORIGIN",
    )
    await _grant_catalog_access(
        session, ids["org"], [origin["warehouse"]["id"]], username="issuer",
    )
    group = await _source_selection_group(
        api, session, ids["org"], ids["sku"], "2.00",
        warehouse_name="ONORDER-ORIGIN", origin=origin,
    )
    wire_group = {name: value for name, value in group.items() if name != "origin"}
    items = await api.get(f"/sales/deals/{ids['deal']}/items")
    bound = await api.post(f"/sales/deals/{ids['deal']}/items/{ids['item']}/origin-selection", json={
        "catalog_context": {"organization_id": ids["org"], "installation_revision": 1},
        "origin_selection": {"warehouses": [wire_group]},
        "request_key": str(uuid4()),
        "expected_edit_token": items.json()[0]["edit_token"],
    })
    assert bound.status_code == 200, bound.text
    on_order = {**base, "reserve_mode": "on_order"}
    preview_response = await api.post(f"/sales/deals/{ids['deal']}/invoice-preview", json=on_order)
    assert preview_response.status_code == 200, preview_response.text
    preview = preview_response.json()
    assert preview["reserve_mode"] == "on_order" and preview["availability"] is None
    assert "origin_selection_version" not in preview["lines"][0]
    assert "origin_selection_digest" not in preview["lines"][0]

    item = await session.get(DealItem, ids["item"], populate_existing=True)
    assert item is not None and item.origin_selection is not None
    original_selection = deepcopy(item.origin_selection)
    item.origin_selection = {"corrupt-on-order": True}
    await session.commit()
    command = {
        **on_order,
        "request_key": f"origin-on-order-{uuid4().hex}",
        "expected_document_version": preview["document_version"],
        "expected_basis_digest": preview["basis_digest"],
        "allocations": [], "evidence": None, "journal_complete": None,
        "unreserved_confirmed": True,
    }
    issued = await create_invoice(api, ids, command)
    assert issued.status_code == 201, issued.text
    document_id = issued.json()["document"]["id"]
    doc = await session.get(DealDocument, document_id, populate_existing=True)
    assert doc is not None and doc.reserve_mode == "on_order"
    assert "origin_selection_version" not in doc.snapshot_json["items"][0]
    assert "origin_selection_digest" not in doc.snapshot_json["items"][0]
    assert await session.get(InvoiceReservation, document_id) is None
    assert await session.scalar(select(func.count()).select_from(ReservationVersion)) == 0

    item.origin_selection = original_selection
    await session.commit()
    replay = await create_invoice(api, ids, command)
    assert replay.status_code == 200
    assert replay.json() == {**issued.json(), "replayed": True}


def test_invoice_issuance_reconcile_source_document_pair_is_strict():
    command = _legacy_on_order_wire()
    assert InvoiceIssuanceReconcileIn.model_validate({
        "source": "create", "document_id": None, "command": command,
    }).document_id is None
    assert InvoiceIssuanceReconcileIn.model_validate({
        "source": "draft", "document_id": 17, "command": command,
    }).document_id == 17
    for invalid in (
        {"source": "create", "document_id": 17, "command": command},
        {"source": "draft", "document_id": None, "command": command},
        {"source": "arbitrary-url", "document_id": None, "command": command},
        {"source": "create", "document_id": None, "command": {**command, "request_key": "short"}},
    ):
        with pytest.raises(ValidationError):
            InvoiceIssuanceReconcileIn.model_validate(invalid)


@pytest.mark.asyncio
async def test_catalog_invoice_reconcile_create_not_observed_and_found_is_read_only(api, session):
    ids, base = await seed(api, session, suffix="-reconcile-create")
    await _grant_invoice_access(api, ids)
    command, _ = await legacy_command(api, ids, base, key="reconcile-create-key-001")
    reconcile_url = f"/sales/deals/{ids['deal']}/invoice-issuance/reconcile"
    payload = {"source": "create", "document_id": None, "command": command}

    trace, stop = _reconciliation_sql_trace(session)
    try:
        unseen = await api.post(reconcile_url, json=payload)
    finally:
        stop()
    assert unseen.status_code == 200, unseen.text
    assert unseen.json() == {"state": "not_observed", "receipt": None, "current_document": None}
    assert unseen.headers.get("cache-control") == "private, no-store"
    _assert_reconciliation_has_no_writes(trace)

    issued = await create_invoice(api, ids, command)
    assert issued.status_code == 201, issued.text
    trace, stop = _reconciliation_sql_trace(session)
    try:
        found = await api.post(reconcile_url, json=payload)
    finally:
        stop()
    assert found.status_code == 200, found.text
    assert found.headers.get("cache-control") == "private, no-store"
    body = found.json()
    assert body["state"] == "found"
    _assert_reconciled_result_matches_issuance(body, issued)
    assert body["current_document"]["id"] == issued.json()["document"]["id"]
    assert body["current_document"]["status"] == "issued"
    _assert_reconciliation_has_no_writes(trace)


@pytest.mark.asyncio
async def test_catalog_invoice_reconcile_draft_is_bound_to_exact_document(api, session):
    ids, base = await seed(api, session, suffix="-reconcile-draft")
    await _grant_invoice_access(api, ids)
    draft = DealDocument(deal_id=ids["deal"], kind="invoice", number="SYNTHETIC-DRAFT", status="draft")
    session.add(draft)
    await session.commit()
    draft_id = draft.id
    command, _ = await legacy_command(api, ids, base, doc_id=draft_id, key="reconcile-draft-key-001")
    issued = await api.post(f"/sales/documents/{draft_id}/issue", json=command)
    assert issued.status_code == 200, issued.text
    reconcile_url = f"/sales/deals/{ids['deal']}/invoice-issuance/reconcile"
    exact = await api.post(reconcile_url, json={
        "source": "draft", "document_id": draft_id, "command": command,
    })
    assert exact.status_code == 200, exact.text
    assert exact.json()["state"] == "found"
    _assert_reconciled_result_matches_issuance(exact.json(), issued)
    wrong_draft = await api.post(reconcile_url, json={
        "source": "draft", "document_id": draft_id + 100000, "command": command,
    })
    assert wrong_draft.status_code == 409
    assert wrong_draft.headers.get("cache-control") == "private, no-store"


@pytest.mark.asyncio
async def test_catalog_invoice_reconcile_rejects_same_key_with_changed_command(api, session):
    ids, base = await seed(api, session, suffix="-reconcile-hash")
    await _grant_invoice_access(api, ids)
    command, _ = await legacy_command(api, ids, base, key="reconcile-hash-key-001")
    issued = await create_invoice(api, ids, command)
    assert issued.status_code == 201, issued.text
    changed = {**command, "expected_basis_digest": "c" * 64}
    response = await api.post(f"/sales/deals/{ids['deal']}/invoice-issuance/reconcile", json={
        "source": "create", "document_id": None, "command": changed,
    })
    assert response.status_code == 409
    assert response.headers.get("cache-control") == "private, no-store"


@pytest.mark.asyncio
async def test_catalog_invoice_reconcile_rejects_tampered_saved_response(api, session):
    ids, base = await seed(api, session, suffix="-reconcile-response")
    await _grant_invoice_access(api, ids)
    command, _ = await legacy_command(api, ids, base, key="reconcile-response-key-001")
    issued = await create_invoice(api, ids, command)
    assert issued.status_code == 201, issued.text
    await session.execute(
        update(InvoiceIssuanceReceipt)
        .where(InvoiceIssuanceReceipt.document_id == issued.json()["document"]["id"])
        .values(response={"status": "issued"})
    )
    await session.commit()
    response = await api.post(f"/sales/deals/{ids['deal']}/invoice-issuance/reconcile", json={
        "source": "create", "document_id": None, "command": command,
    })
    assert response.status_code == 409
    assert response.headers.get("cache-control") == "private, no-store"


@pytest.mark.asyncio
async def test_catalog_invoice_reconcile_omits_unverified_response_extras(api, session):
    ids, base = await seed(api, session, suffix="-reconcile-extra")
    await _grant_invoice_access(api, ids)
    command, _ = await legacy_command(api, ids, base, key="reconcile-extra-key-001")
    issued = await create_invoice(api, ids, command)
    assert issued.status_code == 201, issued.text
    altered = issued.json()
    altered["document"]["payment_terms"] = "Unverified synthetic value"
    await session.execute(
        update(InvoiceIssuanceReceipt)
        .where(InvoiceIssuanceReceipt.document_id == altered["document"]["id"])
        .values(response=altered)
    )
    await session.commit()
    response = await api.post(f"/sales/deals/{ids['deal']}/invoice-issuance/reconcile", json={
        "source": "create", "document_id": None, "command": command,
    })
    assert response.status_code == 200, response.text
    _assert_reconciled_result_matches_issuance(response.json(), issued)


@pytest.mark.asyncio
async def test_catalog_invoice_reconcile_rolls_back_on_materialization_failure(api, session, monkeypatch):
    ids, base = await seed(api, session, suffix="-reconcile-fault")
    await _grant_invoice_access(api, ids)
    command, _ = await legacy_command(api, ids, base, key="reconcile-fault-key-001")
    issued = await create_invoice(api, ids, command)
    assert issued.status_code == 201, issued.text

    def fail_materialization(*_args):
        raise RuntimeError("synthetic reconciliation materialization failure")

    monkeypatch.setattr(invoice_issuance, "_reconciliation_response_matches", fail_materialization)
    trace, stop = _reconciliation_sql_trace(session)
    try:
        response = await api.post(f"/sales/deals/{ids['deal']}/invoice-issuance/reconcile", json={
            "source": "create", "document_id": None, "command": command,
        })
    finally:
        stop()
    assert response.status_code == 500
    assert response.headers.get("cache-control") == "private, no-store"
    _assert_reconciliation_has_no_writes(trace)


@pytest.mark.asyncio
async def test_catalog_invoice_reconcile_rejects_issuer_anchor_mismatch(api, session):
    ids, base = await seed(api, session, suffix="-reconcile-actor")
    await _grant_invoice_access(api, ids)
    command, _ = await legacy_command(api, ids, base, key="reconcile-actor-key-001")
    issued = await create_invoice(api, ids, command)
    assert issued.status_code == 201, issued.text
    await session.execute(
        update(DealDocument)
        .where(DealDocument.id == issued.json()["document"]["id"])
        .values(issued_by="different-synthetic-issuer")
    )
    await session.commit()
    response = await api.post(f"/sales/deals/{ids['deal']}/invoice-issuance/reconcile", json={
        "source": "create", "document_id": None, "command": command,
    })
    assert response.status_code == 409
    assert response.headers.get("cache-control") == "private, no-store"


@pytest.mark.asyncio
async def test_catalog_invoice_reconcile_allows_another_current_authorized_actor(api, session):
    ids, base = await seed(api, session, suffix="-reconcile-other-actor")
    await _grant_invoice_access(api, ids)
    command, _ = await legacy_command(api, ids, base, key="reconcile-other-actor-key-001")
    issued = await create_invoice(api, ids, command)
    assert issued.status_code == 201, issued.text
    session.add(AccessGrant(organization_id=ids["org"], subject="second-authorized", role="chief"))
    await session.commit()
    app = api._transport.app
    app.dependency_overrides[get_current_user] = lambda: CurrentUser("second-authorized", ["director"])
    try:
        response = await api.post(f"/sales/deals/{ids['deal']}/invoice-issuance/reconcile", json={
            "source": "create", "document_id": None, "command": command,
        })
    finally:
        app.dependency_overrides.pop(get_current_user, None)
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "found"
    assert response.json()["receipt"]["document"]["id"] == issued.json()["document"]["id"]


@pytest.mark.asyncio
async def test_catalog_invoice_reconcile_rechecks_current_book_membership_and_private_errors(api, session):
    ids, base = await seed(api, session, suffix="-reconcile-access")
    await _grant_invoice_access(api, ids)
    command, _ = await legacy_command(api, ids, base, key="reconcile-access-key-001")
    issued = await create_invoice(api, ids, command)
    assert issued.status_code == 201, issued.text
    issuer = await session.scalar(select(User).where(User.username == "issuer"))
    issuer.status = "inactive"
    await session.commit()
    url = f"/sales/deals/{ids['deal']}/invoice-issuance/reconcile"
    inactive = await api.post(url, json={"source": "create", "document_id": None, "command": command})
    assert inactive.status_code == 403
    assert inactive.headers.get("cache-control") == "private, no-store"
    issuer.status = "active"
    await session.commit()
    await session.execute(delete(AccessGrant).where(
        AccessGrant.organization_id == ids["org"], AccessGrant.subject == "issuer",
    ))
    await session.commit()
    response = await api.post(url, json={"source": "create", "document_id": None, "command": command})
    assert response.status_code == 403
    assert response.headers.get("cache-control") == "private, no-store"


@pytest.mark.asyncio
async def test_catalog_invoice_reconcile_allows_only_current_own_deal(api, session):
    ids, base = await seed(api, session, suffix="-reconcile-own")
    await _grant_invoice_access(api, ids)
    issuer = await session.scalar(select(User).where(User.username == "issuer"))
    employee = await session.get(Employee, issuer.employee_id)
    deal = await session.get(Deal, ids["deal"])
    issuer_id = issuer.id
    issuer.deal_visibility = "own"
    employee_id = employee.id
    deal.owner_id = employee_id
    await session.commit()
    command, _ = await legacy_command(api, ids, base, key="reconcile-own-key-001")
    issued = await create_invoice(api, ids, command)
    assert issued.status_code == 201, issued.text
    await session.execute(update(User).where(User.id == issuer_id).values(role="sales"))
    await session.commit()
    api.headers["X-User-Roles"] = "sales"
    url = f"/sales/deals/{ids['deal']}/invoice-issuance/reconcile"
    allowed = await api.post(url, json={"source": "create", "document_id": None, "command": command})
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["state"] == "found"
    await session.execute(update(Deal).where(Deal.id == ids["deal"]).values(owner_id=employee_id + 100000))
    await session.commit()
    denied = await api.post(url, json={"source": "create", "document_id": None, "command": command})
    assert denied.status_code == 404
    assert denied.headers.get("cache-control") == "private, no-store"
