"""Receive a returned lot against its posted shipment and restore its book value once."""

from datetime import date, datetime
from decimal import Decimal
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from modules.accounting import shipment_auto_post
from modules.accounting.models import AccessGrant, Entry, Line, ShipmentAccountingReceipt
from modules.accounting.shipment_return_posting import ShipmentReturnAccountingReceipt
from modules.sales.models import ContractTemplate
from modules.wms.models import StockMovement
from tests.accounting.test_postgres import pg_factory  # noqa: F401
from tests.integration._invoice_issue_quarter import (
    _actor,
    _issued_snapshot,
    _one_native_partial,
    _post_receipt_lot_costs,
    _q3_policy,
    _world,
    seed_shipment_accounts,
)
from tests.integration.test_invoice_issuance_postgres import issuance_pg  # noqa: F401


async def test_partial_return_restores_original_lot_value_once(issuance_pg):  # noqa: F811
    api, factory = issuance_pg
    today = datetime.now(ZoneInfo("Europe/Minsk")).date().isoformat()
    arrival = date(2026, 9, 2)
    world = await _world(api, factory, mode="wms", accountant=True, arrival_date=arrival.isoformat())
    org = world["ids"]["org"]
    _actor(api, world, "wms")
    core = api._transport.app.state.core
    invoice = await _issued_snapshot(factory, world)
    core.config = core.config.model_copy(update={
        "seller_name": invoice["seller"]["name"], "seller_unp": invoice["seller"]["unp"],
    })
    async with factory.begin() as session:
        session.add(ContractTemplate(code="return-source", name="Synthetic original shipment contract",
                                     body="<p>{{number}}</p><p>{{total}}</p>"))
    deal = f"/sales/deals/{world['ids']['deal']}"
    linked = await api.patch(deal, json={"counterparty_id": invoice["buyer"]["counterparty_id"]})
    assert linked.status_code == 200, linked.text
    prepared = await api.post(deal + "/contract", json={"template_code": "return-source"})
    assert prepared.status_code == 201, prepared.text
    contract_id = prepared.json()["id"]
    approved = await api.post(f"/sales/documents/{contract_id}/decide", json={"approved": True})
    assert approved.status_code == 200, approved.text
    package = await api.post(deal + "/send-package", json={
        "invoice_id": world["document_id"], "contract_id": contract_id,
    })
    assert package.status_code == 200 and not package.json()["sent"], package.text
    await seed_shipment_accounts(factory, org)
    policy_id = await _q3_policy(api, factory, org, auto_shipments=True, inventory_method="fifo")
    await _post_receipt_lot_costs(api, factory, org, policy_id, [world], on=arrival)

    _actor(api, world, "wms")
    endpoint, issue = await _one_native_partial(api, world)
    response = await api.post(endpoint, json={**issue, "operation_date": today})
    assert response.status_code == 201, response.text
    act = response.json()
    await core.event_bus.relay_pending(factory, core.services, event_types=[shipment_auto_post.EVENT_TYPE])
    async with factory.begin() as session:
        shipment = (await session.scalars(select(ShipmentAccountingReceipt).where(
            ShipmentAccountingReceipt.organization_id == org,
            ShipmentAccountingReceipt.act_digest == act["digest"],
        ))).one()
        assert shipment.actor == shipment_auto_post.ACTOR
        cost, = shipment.snapshot["costs"]
        assert Decimal(cost["issue_cost_byn"]) == Decimal("40.00")
        grant = (await session.scalars(select(AccessGrant).where(
            AccessGrant.organization_id == org,
            AccessGrant.subject == world["accountant_username"],
        ))).one()
        grant.role = "chief"
        stock_before = await session.scalar(select(func.count()).select_from(StockMovement))
        entries_before = await session.scalar(select(func.count()).select_from(Entry))

    source_key = act["source_key"]
    accounting = f"/accounting/organizations/{org}/shipments/{source_key}"
    warehouse = f"/wms/organizations/{org}/shipments/{source_key}"
    _actor(api, world, "accounting")
    original = await api.get(accounting + "/return-basis")
    assert original.status_code == 200, original.text
    basis = original.json()
    assert basis["act_digest"] == act["digest"]
    assert basis["accounting_entry_id"] == shipment.anchor_entry_id
    line, = basis["lines"]
    lot, = line["lots"]
    identity = {key: lot[key] for key in ("line_source", "lot", "receipt_line_id")}
    history = await api.post(accounting + "/return-reconciliation", json={
        "request_key": str(uuid4()), "act_digest": act["digest"], "cutoff_date": today,
        "attestation_reason": "Synthetic reconciliation before receiving the returned lot",
        "evidence_refs": ["test:return-history"],
        "lots": [{**identity, "confirmed_return_quantity": "0"}],
    })
    assert history.status_code == 201, history.text
    baseline = history.json()["record"]

    _actor(api, world, "wms")
    intake_key = str(uuid4())
    intake_path = warehouse + "/return-intakes"
    intake = await api.post(intake_path, json={
        "request_key": intake_key, "warehouse_id": lot["warehouse_id"], "act_digest": act["digest"],
        "custody_reference": "Synthetic partial return", "evidence_refs": ["test:return-intake"],
        "baseline_record_id": baseline["record_id"], "baseline_record_digest": baseline["record_digest"],
        "lots": [{**identity, "accepted_quantity": "2.00"}],
    })
    assert intake.status_code == 201, intake.text
    assert not intake.json()["stock_effect"] and not intake.json()["accounting_effect"]
    quality_path = f"{intake_path}/{intake_key}/quality"
    pending = await api.get(quality_path)
    assert pending.status_code == 200, pending.text
    pending_line, = pending.json()["lines"]
    quality = await api.post(quality_path, json={
        "request_key": str(uuid4()), "warehouse_id": lot["warehouse_id"],
        "expected_intake_digest": intake.json()["receipt"]["record_digest"], "expected_state": "pending",
        "decision_reason": "Synthetic quality control for the returned lot", "evidence_refs": ["test:return-qc"],
        "lines": [{
            **identity, "intake_line_id": pending_line["intake_line_id"],
            "source_movement_id": lot["source_movement_id"], "expected_quantity": "2.00",
            "ready_for_available_stock_quantity": "2.00", "rework_quantity": "0",
            "return_to_supplier_quantity": "0", "writeoff_quantity": "0",
        }],
    })
    assert quality.status_code == 201, quality.text
    assert not quality.json()["stock_effect"] and not quality.json()["accounting_effect"]

    _actor(api, world, "accounting")
    posting = f"{accounting}/return-intakes/{intake_key}/accounting"
    command = {"request_key": str(uuid4()), "posting_date": today}
    preview = await api.post(posting + "/preview", json=command)
    assert preview.status_code == 200, preview.text
    assert preview.json()["totals"]["restored_cost_byn"] == "20.00"
    confirmation = {**command, "expected_basis_digest": preview.json()["basis_digest"]}
    first = await api.post(posting + "/confirm", json=confirmation)
    assert first.status_code == 201, first.text
    returned = first.json()["receipt"]
    assert returned["replayed"] is False
    replay = await api.post(posting + "/confirm", json=confirmation)
    assert replay.status_code == 201 and replay.json()["replayed"], replay.text
    assert replay.json()["receipt"] == {**returned, "replayed": True}
    async with factory() as session:
        entry = await session.get(Entry, returned["posting_entry_id"])
        restored, = returned["lines"]
        inventory = await session.get(Line, restored["accounting_line_id"])
        assert (entry.operation, inventory.entry_id, inventory.side) == ("customer_return", entry.id, "debit")
        assert (inventory.quantity, inventory.amount) == (Decimal(2), Decimal("20.00"))
        assert inventory.dimensions["lot"] == f"return:{restored['quality_line_id']}"
        assert await session.scalar(select(func.count()).select_from(Entry)) == entries_before + 1
        assert await session.scalar(select(func.count()).select_from(StockMovement)) == stock_before
        assert await session.scalar(select(func.count()).select_from(ShipmentReturnAccountingReceipt)) == 1

    _actor(api, world, "wms")
    admission_path = f"{intake_path}/{intake_key}/admission"
    available = await api.get(admission_path)
    assert available.status_code == 200 and available.json()["admission_eligible"], available.text
    admission_command = {
        "request_key": str(uuid4()), "warehouse_id": lot["warehouse_id"], "expected_state": "quality_final",
        "expected_quality_digest": quality.json()["quality_decision"]["decision_digest"],
        "expected_accounting_digest": returned["digest"],
    }
    admitted = await api.post(admission_path, json=admission_command)
    assert admitted.status_code == 201, admitted.text
    origin, = admitted.json()["admission"]["lines"]
    assert (origin["lot"], origin["accounting_line_id"], origin["quantity"]) == (
        inventory.dimensions["lot"], inventory.id, "2.00",
    )
    admitted_again = await api.post(admission_path, json=admission_command)
    assert admitted_again.status_code == 201 and admitted_again.json()["replayed"], admitted_again.text
    assert admitted_again.json()["admission"] == admitted.json()["admission"]
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(Entry)) == entries_before + 1
        assert await session.scalar(select(func.count()).select_from(StockMovement)) == stock_before + 1
