"""SQLite contract tests for exact deal -> invoice -> physical-act attribution.

The WMS source gateway is a narrow fixture here; these tests prove the accounting
query/route identity contract, not the PostgreSQL WMS verifier or full runtime.
"""

# ruff: noqa: F811 -- pytest fixtures imported by name

import hashlib
from copy import deepcopy
from datetime import date, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from core.domain.models import User
from core.services.auth import CurrentUser, get_current_user
from core.services.crm_access import CrmAccess
from modules.accounting import models, service, shipment_commands, shipment_preview, shipment_profit
from modules.sales.accounting_ownership import DealOwnership
from modules.sales.models import Deal, DealDocument
from modules.wms.invoice_reservations import InvoiceReservation, _digest
from modules.wms.invoice_shipments import PhysicalShipmentAct
from tests.accounting.conftest import book, client, db, posting  # noqa: F401
from tests.accounting.test_inventory_cost import move
from tests.accounting.test_shipment_preview import fixture as shipment_fixture
from tests.accounting.test_shipment_profit import posted

_PATTERN_SOURCE_KEY = r"Aa%_Z\tail"


async def _wms_tables(session):
    connection = await session.connection()
    await connection.run_sync(lambda sync: InvoiceReservation.__table__.create(sync, checkfirst=True))
    await connection.run_sync(lambda sync: PhysicalShipmentAct.__table__.create(sync, checkfirst=True))


def _document_html(document_id):
    return f"<p>Frozen legacy invoice {document_id}</p>"


def _entry_with_source(entry, source):
    values = {column.key: getattr(entry, column.key) for column in models.Entry.__table__.columns
              if column.key != "id"}
    values["source"] = source
    return models.Entry(**values)


async def _add_deal_and_invoice(session, org_id, deal_id, document_id, *, owner_org=None):
    deal = await session.get(Deal, deal_id)
    if deal is None:
        deal = Deal(id=deal_id, number=f"D-{deal_id}", title=f"Synthetic deal {deal_id}",
                    counterparty=f"Synthetic buyer {deal_id}")
        session.add(deal)
        await session.flush()
        owner_org = org_id if owner_org is None else owner_org
        session.add(DealOwnership(
            deal_id=deal_id, organization_id=owner_org,
            snapshot={"deal_id": deal_id, "organization_id": owner_org},
            evidence="Synthetic ownership fixture", actor="tester",
        ))
    html = _document_html(document_id)
    digest = hashlib.sha256(html.encode()).hexdigest()
    doc = DealDocument(
        id=document_id, deal_id=deal_id, kind="invoice", number=f"INV-{document_id}",
        status="posted", amount="48.00", version=1, reserve_status="reserved",
        original_html=html, content_sha256=digest,
        snapshot_json={"document_id": document_id, "items": [{"sku_code": "SKU", "qty": "3.00"}]},
        issued_at=datetime(2026, 9, 1), issued_by="legacy-import",
    )
    session.add(doc)
    session.add(InvoiceReservation(
        document_id=document_id, organization_id=org_id, digest="a" * 64,
        snapshot={"document_id": document_id, "organization_id": org_id, "version": 1,
                  "content_sha256": digest}, actor="tester",
    ))
    return doc


async def _add_physical_act(session, org_id, doc, *, operation_date, source_key=None,
                            act_id=None, snapshot=None):
    source_key = source_key or str(uuid4())
    request_hash = hashlib.sha256(f"{org_id}:{doc.id}:{source_key}".encode()).hexdigest()
    base = deepcopy(snapshot) if snapshot is not None else {
        "organization_id": org_id, "document_id": doc.id, "operation_date": operation_date.isoformat(),
        "lines": [{"source": f"line-{doc.id}", "line_no": 1, "warehouse": "W",
                   "sku_code": "SKU", "qty": "3.00"}],
    }
    base.update({
        "organization_id": org_id,
        "document_id": doc.id,
        "document_version": doc.version,
        "content_sha256": doc.content_sha256,
        "reservation_digest": "b" * 64,
        "source_key": source_key,
        "request_hash": request_hash,
        "actor": "tester",
        "operation_date": operation_date.isoformat(),
    })
    act_digest = _digest(base)
    act = PhysicalShipmentAct(
        **({"id": act_id} if act_id is not None else {}),
        organization_id=org_id, document_id=doc.id, document_version=doc.version,
        content_sha256=doc.content_sha256, reservation_digest="b" * 64,
        source_key=source_key, request_hash=request_hash, operation_date=operation_date,
        actor="tester", snapshot=base, digest=act_digest,
    )
    session.add(act)
    return act


async def _matches_accounting_receipt(session, saved, act):
    snapshot = deepcopy(saved.snapshot)
    snapshot["act"].update({
        "source_key": act.source_key,
        "request_hash": act.request_hash,
        "digest": act.digest,
        "snapshot": deepcopy(act.snapshot),
    })
    command = deepcopy(saved.command)
    command["expected_act_digest"] = act.digest
    basis = {
        "act_digest": act.digest,
        "inputs": command,
        "costs": snapshot["costs"],
        "mapping": snapshot["mapping"],
        "commercial": snapshot["commercial"],
    }
    await session.execute(models.ShipmentAccountingReceipt.__table__.update().where(
        models.ShipmentAccountingReceipt.id == saved.id,
    ).values(snapshot=snapshot, command=command, act_digest=act.digest,
             basis_digest=hashlib.sha256(shipment_preview.canonical(basis).encode()).hexdigest()))


class _ReadOnlyWmsSource:
    async def accounting_shipment_source(self, session, organization_id, key, sales_source):
        act = await session.scalar(select(PhysicalShipmentAct).where(
            PhysicalShipmentAct.organization_id == organization_id,
            PhysicalShipmentAct.source_key == key,
        ).execution_options(populate_existing=True))
        if act is None:
            return None
        document = await session.get(DealDocument, act.document_id, populate_existing=True)
        owner = await session.get(DealOwnership, document.deal_id, populate_existing=True) if document else None
        if (document is None or document.kind != "invoice" or document.status not in
                {"posted", "paid", "cancelled", "issued"} or not document.issued_at
                or document.version != act.document_version
                or document.content_sha256 != act.content_sha256
                or owner is None or owner.organization_id != organization_id):
            raise HTTPException(409, "Synthetic WMS source identity is invalid")
        return {"receipt": {
            "act_id": act.id, "source_key": act.source_key, "request_hash": act.request_hash,
            "digest": act.digest, "snapshot": act.snapshot,
        }}


async def _deal_report_world(session, book_data, posting_data):
    await _wms_tables(session)
    org_id = book_data[0]
    saved = await posted(session, book_data, posting_data)
    await move(session, book_data, posting_data, "deal-second-partial-lot", "3", "30.00", lot="lot2")
    second_act = deepcopy(saved.snapshot["act"])
    second_act["source_key"] = str(uuid4())
    second_act["snapshot"]["operation_date"] = "2026-09-02"
    second_act["digest"] = hashlib.sha256(shipment_preview.canonical(
        second_act["snapshot"]).encode()).hexdigest()
    second_command = deepcopy(saved.command)
    second_command.update(expected_act_digest=second_act["digest"], posting_date="2026-09-02")
    for allocation in second_command["allocations"]:
        allocation["lot"] = "lot2"
    for line in second_command["commercial_lines"]:
        line["net_amount"] = "5.00"
    second_source = f"wms:physical-shipment:{org_id}:{second_act['source_key']}"
    session.add(models.SourceControl(organization_id=org_id, source=second_source,
                                     version=1, month="2026-09"))
    await session.commit()
    second_data = shipment_preview.ShipmentPlanInput(**second_command)
    second_plan = await shipment_preview.prepare(session, org_id, second_act, second_data)
    second_saved = await shipment_commands.confirm(
        session, org_id, second_act, second_data, second_plan["basis_digest"], "tester")
    await session.commit()
    target_a = await _add_deal_and_invoice(session, org_id, 501, 27)
    target_b = await _add_deal_and_invoice(session, org_id, 501, 28)
    neighbor = await _add_deal_and_invoice(session, org_id, 502, 29)
    await session.flush()
    first = await _add_physical_act(
        session, org_id, target_a, operation_date=date(2026, 9, 1),
        source_key=saved.source.rsplit(":", 1)[1],
        snapshot=saved.snapshot["act"]["snapshot"],
    )
    await _matches_accounting_receipt(session, saved, first)
    second = await _add_physical_act(
        session, org_id, target_a, operation_date=date(2026, 9, 2),
        source_key=second_saved.source.rsplit(":", 1)[1], snapshot=second_saved.snapshot["act"]["snapshot"],
    )
    await _matches_accounting_receipt(session, second_saved, second)
    # A shipment from a second invoice remains visible as an explicit coverage gap.
    await _add_physical_act(session, org_id, target_b, operation_date=date(2026, 9, 3),
                            snapshot=first.snapshot)
    await _add_physical_act(session, org_id, neighbor, operation_date=date(2026, 9, 4),
                            snapshot=first.snapshot)
    await session.commit()
    return saved, second_saved


async def test_deal_report_uses_exact_invoice_and_act_identity_before_pagination(client, db, book, posting):
    saved, second_saved = await _deal_report_world(db, book, posting)
    services = client.test_app.state.core.services
    services.wms_reservations = _ReadOnlyWmsSource()
    services.sales_source = object()

    response = await client.get(
        f"/accounting/organizations/{book[0]}/reports/shipment-profit",
        params={"start": "2026-09-01", "end": "2026-09-30", "deal_id": 501, "limit": 1},
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert len(result["rows"]) == 1
    assert result["rows"][0]["deal_id"] == 501
    assert result["rows"][0]["document_id"] == 27
    assert result["rows"][0]["physical_act_id"] is not None
    assert result["rows"][0]["receipt_id"] == second_saved.id
    assert result["physical_acts_in_period"] == 3
    assert result["unposted_physical_acts"] == 1
    assert result["has_more"] is True
    assert result["page_subtotal"]["gross_profit_byn"] == result["rows"][0]["gross_profit_byn"]
    assert response.headers["cache-control"] == "private, no-store"

    next_page = await client.get(
        f"/accounting/organizations/{book[0]}/reports/shipment-profit",
        params={"start": "2026-09-01", "end": "2026-09-30", "deal_id": 501, "limit": 1, "offset": 1},
    )
    assert next_page.status_code == 200, next_page.text
    assert len(next_page.json()["rows"]) == 1
    assert next_page.json()["rows"][0]["receipt_id"] == saved.id
    assert next_page.json()["has_more"] is False

    general = await client.get(
        f"/accounting/organizations/{book[0]}/reports/shipment-profit",
        params={"start": "2026-09-01", "end": "2026-09-30", "include_coverage": True, "limit": 1},
    )
    assert general.status_code == 200, general.text
    assert general.json()["physical_coverage"] == {"registered_acts": 4, "matched_postings": 2}
    assert len(general.json()["rows"]) == 1 and general.json()["has_more"]
    assert all("deal_id" not in row for row in general.json()["rows"])
    assert general.json()["page_subtotal"] == result["page_subtotal"]

    shorter = await client.get(
        f"/accounting/organizations/{book[0]}/reports/shipment-profit",
        params={"start": "2026-09-01", "end": "2026-09-02", "include_coverage": True, "limit": 1, "offset": 1},
    )
    assert shorter.status_code == 200, shorter.text
    assert shorter.json()["physical_coverage"] == {"registered_acts": 2, "matched_postings": 2}
    assert shorter.json()["rows"][0]["receipt_id"] == saved.id

    neighbor = await client.get(
        f"/accounting/organizations/{book[0]}/reports/shipment-profit",
        params={"start": "2026-09-01", "end": "2026-09-30", "deal_id": 502},
    )
    assert neighbor.status_code == 200, neighbor.text
    assert neighbor.json()["rows"] == []
    assert neighbor.json()["physical_acts_in_period"] == 1
    assert neighbor.json()["unposted_physical_acts"] == 1


async def test_deal_report_rejects_orphan_entries_instead_of_calling_them_unposted(db, book, posting):
    await _deal_report_world(db, book, posting)
    missing = await db.scalar(select(PhysicalShipmentAct).where(
        PhysicalShipmentAct.document_id == 28,
    ).order_by(PhysicalShipmentAct.operation_date).limit(1))
    assert missing is not None
    source = f"wms:physical-shipment:{book[0]}:{missing.source_key}"
    db.add(models.SourceControl(organization_id=book[0], source=source, version=1,
                                month="2026-09", entry_id=None))
    # The existence of a source-control row without an anchor is not an orphaned
    # financial posting; an actual linked entry is. Reuse the existing saved entry
    # only under the exact missing source to simulate a corrupted partial commit.
    saved = await db.scalar(select(models.ShipmentAccountingReceipt).where(
        models.ShipmentAccountingReceipt.source == f"wms:physical-shipment:{book[0]}:b5b089ab-0000-4000-8000-000000000001"))
    assert saved is not None
    entry = await db.get(models.Entry, saved.anchor_entry_id)
    orphan_values = {column.key: getattr(entry, column.key) for column in models.Entry.__table__.columns
                     if column.key != "id"}
    orphan_values["source"] = source
    orphan = models.Entry(**orphan_values)
    db.add(orphan)
    await db.commit()
    core = SimpleNamespace(services=SimpleNamespace(
        wms_reservations=_ReadOnlyWmsSource(), sales_source=object()))
    with pytest.raises(service.AccountingError, match="without a complete receipt"):
        await shipment_profit.report(db, book[0], date(2026, 9, 1), date(2026, 9, 30),
                                     deal_id=501, core=core)


async def test_deal_report_orphan_scan_uses_literal_case_sensitive_source_prefix(db, book, posting):
    core, source, anchor = await _patterned_unposted_act(db, book, posting)
    for neighbor in _pattern_source_lookalikes(source):
        db.add(_entry_with_source(anchor, neighbor))
    await db.commit()

    report = await shipment_profit.report(db, book[0], date(2026, 9, 1), date(2026, 9, 30),
                                          deal_id=501, core=core)
    assert report["unposted_physical_acts"] == 1
    assert report["unlinked_source_coverage"] == "unknown_not_scanned"


@pytest.mark.parametrize("suffix", ["", ":part:2"], ids=["exact-root", "exact-part"])
async def test_deal_report_orphan_scan_detects_exact_root_and_part_sources(db, book, posting, suffix):
    core, source, anchor = await _patterned_unposted_act(db, book, posting)
    db.add(_entry_with_source(anchor, source + suffix))
    await db.commit()

    with pytest.raises(service.AccountingError, match="without a complete receipt"):
        await shipment_profit.report(db, book[0], date(2026, 9, 1), date(2026, 9, 30),
                                     deal_id=501, core=core)


async def _patterned_unposted_act(db, book, posting):
    await _deal_report_world(db, book, posting)
    act = await db.scalar(select(PhysicalShipmentAct).where(PhysicalShipmentAct.document_id == 28))
    assert act is not None
    source_key = _PATTERN_SOURCE_KEY
    request_hash = "f" * 64
    snapshot = deepcopy(act.snapshot)
    snapshot.update(source_key=source_key, request_hash=request_hash)
    act_digest = _digest(snapshot)
    await db.execute(PhysicalShipmentAct.__table__.update().where(
        PhysicalShipmentAct.id == act.id,
    ).values(source_key=source_key, request_hash=request_hash, snapshot=snapshot, digest=act_digest))
    await db.commit()
    db.expire_all()
    source = f"wms:physical-shipment:{book[0]}:{source_key}"
    anchor = await db.scalar(select(models.Entry).where(models.Entry.organization_id == book[0]).limit(1))
    assert anchor is not None
    core = SimpleNamespace(services=SimpleNamespace(
        wms_reservations=_ReadOnlyWmsSource(), sales_source=object()))
    return core, source, anchor


def _pattern_source_lookalikes(source):
    assert source.endswith(":" + _PATTERN_SOURCE_KEY)
    return [
        source.replace(_PATTERN_SOURCE_KEY, r"AaXxZ\tail") + ":part:2",
        source.replace(_PATTERN_SOURCE_KEY, r"aa%_Z\tail") + ":part:2",
        source.replace(_PATTERN_SOURCE_KEY, r"Aa%_Z\\tail") + ":part:2",
    ]


async def _pattern_source_fixture(db, book, posting):
    receipt, raw = await shipment_fixture(db, book, posting)
    original_source = f"wms:physical-shipment:{book[0]}:{receipt['source_key']}"
    source_key = _PATTERN_SOURCE_KEY
    source = f"wms:physical-shipment:{book[0]}:{source_key}"
    receipt["source_key"] = source_key
    receipt["digest"] = hashlib.sha256(
        shipment_preview.canonical(receipt["snapshot"]).encode()).hexdigest()
    raw["expected_act_digest"] = receipt["digest"]
    await db.execute(models.SourceControl.__table__.update().where(
        models.SourceControl.organization_id == book[0],
        models.SourceControl.source == original_source,
    ).values(source=source))
    return receipt, raw, source


async def test_verify_saved_uses_literal_case_sensitive_source_prefix(db, book, posting):
    receipt, raw, source = await _pattern_source_fixture(db, book, posting)

    anchor = await db.scalar(select(models.Entry).where(models.Entry.organization_id == book[0]).limit(1))
    assert anchor is not None
    for neighbor in _pattern_source_lookalikes(source):
        db.add(_entry_with_source(anchor, neighbor))
    await db.commit()

    data = shipment_preview.ShipmentPlanInput(**raw)
    plan = await shipment_preview.prepare(db, book[0], receipt, data)
    saved = await shipment_commands.confirm(db, book[0], receipt, data, plan["basis_digest"], "tester")
    await db.commit()
    assert saved.source == source
    await shipment_commands.verify_saved(db, saved)

    anchor = await db.get(models.Entry, saved.anchor_entry_id, populate_existing=True)
    assert anchor is not None
    db.add(_entry_with_source(anchor, source + ":part:2"))
    await db.commit()
    saved = await db.get(models.ShipmentAccountingReceipt, saved.id, populate_existing=True)
    with pytest.raises(service.AccountingError, match="incomplete or extra pages"):
        await shipment_commands.verify_saved(db, saved)


@pytest.mark.parametrize("suffix", ["", ":part:2"], ids=["exact-root", "exact-part"])
async def test_confirm_uses_literal_case_sensitive_source_prefix(db, book, posting, suffix):
    receipt, raw, source = await _pattern_source_fixture(db, book, posting)
    anchor = await db.scalar(select(models.Entry).where(models.Entry.organization_id == book[0]).limit(1))
    assert anchor is not None
    db.add(_entry_with_source(anchor, source + suffix))
    await db.commit()

    data = shipment_preview.ShipmentPlanInput(**raw)
    plan = await shipment_preview.prepare(db, book[0], receipt, data)
    with pytest.raises(service.AccountingError, match="without a complete receipt"):
        await shipment_commands.confirm(db, book[0], receipt, data, plan["basis_digest"], "tester")


async def test_deal_report_rejects_cross_organization_act_and_issued_invoice_without_receipt(db, book, posting):
    await _deal_report_world(db, book, posting)
    target_invoice = await db.get(DealDocument, 27, populate_existing=True)
    await _add_physical_act(db, book[0] + 1, target_invoice,
                            operation_date=date(2026, 9, 5))
    await db.commit()
    core = SimpleNamespace(services=SimpleNamespace(
        wms_reservations=_ReadOnlyWmsSource(), sales_source=object()))
    with pytest.raises(service.AccountingError, match="Physical shipment source identity"):
        await shipment_profit.report(db, book[0], date(2026, 9, 1), date(2026, 9, 30),
                                     deal_id=501, core=core)

    await db.execute(DealDocument.__table__.update().where(DealDocument.id == 27)
                     .values(status="issued"))
    await db.commit()
    with pytest.raises(service.AccountingError, match="no verified issuance receipt"):
        await shipment_profit.report(db, book[0], date(2026, 9, 1), date(2026, 9, 30),
                                     deal_id=501, core=core)


async def test_direct_deal_id_boolean_is_rejected(db, book):
    core = SimpleNamespace(services=SimpleNamespace())
    with pytest.raises(service.AccountingError, match="authorized exact deal"):
        await shipment_profit.report(db, book[0], date(2026, 9, 1), date(2026, 9, 30),
                                     deal_id=True, core=core)


async def test_filtered_route_keeps_book_acl_and_masks_missing_foreign_or_invisible_deals(
    client, db, book, monkeypatch,
):
    await _wms_tables(db)
    await _add_deal_and_invoice(db, book[0], 601, 60, owner_org=book[0] + 1)
    await db.commit()
    url = f"/accounting/organizations/{book[0]}/reports/shipment-profit"
    missing = await client.get(url, params={"start": "2026-09-01", "end": "2026-09-30", "deal_id": 602})
    foreign = await client.get(url, params={"start": "2026-09-01", "end": "2026-09-30", "deal_id": 601})
    assert missing.status_code == foreign.status_code == 404
    assert missing.json()["detail"] == foreign.json()["detail"]

    invisible = Deal(id=603, number="D-603", title="Invisible synthetic deal", counterparty="Synthetic buyer",
                     owner_id=71)
    db.add(invisible)
    await db.flush()
    db.add(DealOwnership(deal_id=603, organization_id=book[0],
                         snapshot={"deal_id": 603, "organization_id": book[0]},
                         evidence="Synthetic ownership fixture", actor="tester"))
    await db.commit()

    async def own_access(session, effective):
        return CrmAccess("own", employee_id=99)

    monkeypatch.setattr("modules.sales.access.get_deal_access_for_user", own_access)
    hidden = await client.get(url, params={"start": "2026-09-01", "end": "2026-09-30", "deal_id": 603})
    assert hidden.status_code == missing.status_code == 404
    assert hidden.json()["detail"] == missing.json()["detail"]

    db.add(User(username="bookkeeper", full_name="Synthetic bookkeeper",
                role="accountant", status="active"))
    db.add(models.AccessGrant(organization_id=book[0], subject="bookkeeper", role="accountant"))
    await db.commit()
    client.test_app.dependency_overrides[get_current_user] = lambda: CurrentUser("bookkeeper", ["accountant"])
    denied = await client.get(url, params={"start": "2026-09-01", "end": "2026-09-30", "deal_id": 601})
    assert denied.status_code == 403
