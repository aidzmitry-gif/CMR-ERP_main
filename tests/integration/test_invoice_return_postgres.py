"""Receive a returned lot against its posted shipment and restore its book value once."""

from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select

from core.domain.models import User
from modules.accounting import shipment_auto_post
from modules.accounting.models import (
    AccessGrant,
    BankImportReceipt,
    Entry,
    Line,
    Policy,
    ShipmentAccountingReceipt,
)
from modules.accounting.shipment_return_posting import ShipmentReturnAccountingReceipt
from modules.finance.models import BankTransaction
from modules.hr.models import Employee
from modules.sales.models import ContractTemplate, Deal
from modules.wms.models import ReceiptLine, StockMovement
from tests.accounting.test_bank_import import command as bank_import_command
from tests.accounting.test_bank_import import map_source
from tests.accounting.test_postgres import pg_factory  # noqa: F401
from tests.accounting.test_trade_settlement_report import bank
from tests.integration._invoice_issue_quarter import (
    _accepted_origin,
    _actor,
    _cargo_issue_payload,
    _issued_snapshot,
    _one_native_partial,
    _post_receipt_lot_costs,
    _q3_policy,
    _world,
    seed_shipment_accounts,
)
from tests.integration.test_invoice_issuance_postgres import issuance_pg  # noqa: F401


async def _post_embedded_inventory_expense(api, factory, world, policy_id, *, reference, supplier, amount):
    from modules.accounting.late_cost_receipts import PoolLateCostCommand
    from tests.accounting.test_additional_expense_sources import expense

    org = world["ids"]["org"]
    procurement_principal = _actor(api, world, "wms")
    async with factory() as session:
        policy = await session.get(Policy, policy_id)
        assert policy is not None
        assert (policy.document_posting or {}).get("auto_post_additional_expenses") is not True
    document = expense(
        world["origin"]["receipt_id"],
        invoice_reference=reference,
        document_date="2026-09-10",
        operation_date="2026-09-10",
        supplier=supplier,
        contract=f"{reference}-contract",
        amount=amount,
    )
    saved = await api.post(
        f"/procurement/organizations/{org}/additional-expenses",
        json={"key": f"return-embedded-expense-{uuid4()}", "document": document},
        headers={"X-Expected-Principal": procurement_principal},
    )
    assert saved.status_code == 201, saved.text
    expense_id = saved.json()["id"]
    source_key = f"procurement:additional-expense:{expense_id}"
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(Entry).where(
            Entry.organization_id == org, Entry.source == source_key,
        )) == 0

    principal = _actor(api, world, "accounting")
    async with factory() as session:
        assert await session.scalar(select(AccessGrant.role).where(
            AccessGrant.organization_id == org,
            AccessGrant.subject == principal,
        )) == "accountant"

    command = PoolLateCostCommand(
        command_version=3,
        allocation={
            "expected_version": 1,
            "policy_id": policy_id,
            "posting_date": document["operation_date"],
            "capitalizable_amount_byn": amount,
            "excluded_amount_byn": "0.00",
            "classification_evidence": "Synthetic transport allocated to the received inventory lot",
        },
        accounts={"settlement_account": "60"},
        material_outputs=[],
    ).model_dump(mode="json")
    root = f"/accounting/organizations/{org}/additional-expenses/{expense_id}/pool"
    preview = await api.post(root + "/posting-preview", json=command, headers={"X-Expected-Principal": principal})
    assert preview.status_code == 200, preview.text
    assert preview.json()["principal"] == principal and preview.json()["confirmation_available"]
    confirmation = {
        **command,
        "request_key": str(uuid4()),
        "expected_basis_digest": preview.json()["basis_digest"],
        "expected_digest": preview.json()["digest"],
    }
    posted = await api.post(root + "/confirm", json=confirmation, headers={"X-Expected-Principal": principal})
    assert posted.status_code == 201 and posted.json()["posted"], posted.text
    replay = await api.post(root + "/confirm", json=confirmation, headers={"X-Expected-Principal": principal})
    assert replay.status_code == 201 and replay.json() == posted.json(), replay.text
    async with factory() as session:
        posted_entry = await session.get(Entry, posted.json()["entry_id"])
        assert posted_entry is not None and posted_entry.source == source_key
        assert await session.scalar(select(func.count()).select_from(Entry).where(
            Entry.organization_id == org, Entry.source == source_key,
        )) == 1
    return {"id": expense_id, "entry_id": posted.json()["entry_id"]}


async def test_partial_return_restores_original_lot_value_once(issuance_pg):  # noqa: F811
    from core.domain.models import Counterparty, Sku
    from modules.sales.accounting_ownership import DealOwnership
    from modules.sales.client_document_register import DealClientBinding, preview_snapshot
    from modules.sales.models import DealItem
    from modules.wms.invoice_shipments import PhysicalShipmentAct
    from modules.wms.models import WarehouseDirectory
    from tests.test_invoice_issuance import command as issue_invoice_command
    from tests.test_invoice_issuance import create as issue_invoice

    api, factory = issuance_pg
    today = datetime.now(ZoneInfo("Europe/Minsk")).date().isoformat()
    arrival = date(2026, 9, 2)
    world = await _world(api, factory, mode="wms", accountant=True, arrival_date=arrival.isoformat())
    org = world["ids"]["org"]
    async with factory() as session:
        other_origin = await _accepted_origin(
            api, session, world["ids"], "5.00", arrival_date=arrival.isoformat(), net_amount="50.00",
        )
    other_world = {**world, "origin": other_origin, "receipt_quantity": "5.00"}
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
    policy_id = await _q3_policy(
        api, factory, org, auto_shipments=True, late_transport=True, inventory_method="fifo",
    )
    await _post_receipt_lot_costs(api, factory, org, policy_id, [world, other_world], on=arrival)
    embedded_expenses = [
        await _post_embedded_inventory_expense(
            api, factory, world, policy_id, reference=f"RETURN-CARRIER-{index}",
            supplier=f"Synthetic carrier {index}", amount=amount,
        )
        for index, amount in ((1, "20.00"), (2, "30.00"))
    ]
    async with factory() as session:
        other_receipt_line = await session.get(ReceiptLine, other_origin["receipt_line_id"])
        assert other_receipt_line is not None
        other_stock_lines = (await session.scalars(select(Line).where(
            Line.account_code == "41.2",
            Line.dimensions["lot"].as_string() == other_receipt_line.batch_ref,
        ).order_by(Line.id))).all()
        other_movement = await session.scalar(select(StockMovement).where(
            StockMovement.receipt_line_id == other_origin["receipt_line_id"],
        ))
        assert other_stock_lines and other_movement is not None
        other_party_snapshot = (
            other_receipt_line.batch_ref,
            tuple((row.id, row.entry_id, row.amount, row.quantity, row.side) for row in other_stock_lines),
            other_movement.id,
            other_movement.qty,
            other_movement.kind,
        )

    _actor(api, world, "wms")
    endpoint, issue = await _one_native_partial(api, world)
    response = await api.post(endpoint, json=issue)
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
        assert Decimal(cost["issue_cost_byn"]) == Decimal("60.00")
        grant = (await session.scalars(select(AccessGrant).where(
            AccessGrant.organization_id == org,
            AccessGrant.subject == world["accountant_username"],
        ))).one()
        grant.role = "chief"
        stock_before = await session.scalar(select(func.count()).select_from(StockMovement))

    source_key = act["source_key"]
    accounting = f"/accounting/organizations/{org}/shipments/{source_key}"
    warehouse = f"/wms/organizations/{org}/shipments/{source_key}"
    _actor(api, world, "accounting")
    principal = world["accountant_username"]
    async with factory() as session:
        entries_before_reversal = await session.scalar(select(func.count()).select_from(Entry))
    reversal_path = f"/accounting/organizations/{org}/additional-expenses/{embedded_expenses[0]['id']}/reversal"
    reversal = {
        "posting_date": today,
        "policy_id": policy_id,
        "document_reference": "RETURN-CARRIER-1-STORNO",
        "reason": "Synthetic supplier correction after the original shipment",
    }
    reversal_preview = await api.post(
        reversal_path + "-preview", json=reversal, headers={"X-Expected-Principal": principal},
    )
    assert reversal_preview.status_code == 200, reversal_preview.text
    reversal_basis = reversal_preview.json()["basis"]
    sold_corrections = [row for row in reversal_basis["lines"] if row["kind"] == "sold"]
    remaining_corrections = [row for row in reversal_basis["lines"] if row["kind"] == "inventory"]

    def credit_amount(row):
        if "side" in row:
            return Decimal(row["amount_byn"]) * (1 if row["side"] == "credit" else -1)
        return Decimal(row["credit_byn"])

    assert reversal_basis["expense_id"] == embedded_expenses[0]["id"]
    assert sum((credit_amount(row) for row in sold_corrections), Decimal()) == Decimal("8.00")
    assert sum((credit_amount(row) for row in remaining_corrections), Decimal()) == Decimal("12.00")
    reversal_command = {
        **reversal,
        "request_key": str(uuid4()),
        "expected_basis_digest": reversal_preview.json()["basis_digest"],
    }
    reversed_expense = await api.post(
        reversal_path + "-confirm", json=reversal_command, headers={"X-Expected-Principal": principal},
    )
    assert reversed_expense.status_code == 201, reversed_expense.text
    reversal_replay = await api.post(
        reversal_path + "-confirm", json=reversal_command, headers={"X-Expected-Principal": principal},
    )
    assert reversal_replay.status_code == 201 and reversal_replay.json() == reversed_expense.json()
    reversal_status = await api.get(reversal_path, headers={"X-Expected-Principal": principal})
    assert reversal_status.status_code == 200 and reversal_status.json() == reversed_expense.json()
    untouched_expense = await api.get(
        f"/accounting/organizations/{org}/additional-expenses/{embedded_expenses[1]['id']}/reversal",
        headers={"X-Expected-Principal": principal},
    )
    assert untouched_expense.status_code == 404, untouched_expense.text
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(Entry)) == entries_before_reversal + 1
        entries_before = await session.scalar(select(func.count()).select_from(Entry))
        remaining_expense_entry = await session.get(Entry, embedded_expenses[1]["entry_id"])
        assert remaining_expense_entry is not None
        assert remaining_expense_entry.source == f"procurement:additional-expense:{embedded_expenses[1]['id']}"
        assert await session.scalar(select(func.count()).select_from(Entry).where(
            Entry.organization_id == org,
            Entry.source == f"procurement:additional-expense:{embedded_expenses[1]['id']}",
        )) == 1

    original = await api.get(accounting + "/return-basis", params={"cost_as_of": today})
    assert original.status_code == 200, original.text
    basis = original.json()
    assert basis["act_digest"] == act["digest"]
    assert basis["accounting_entry_id"] == shipment.anchor_entry_id
    line, = basis["lines"]
    lot, = line["lots"]
    assert Decimal(lot["booked_original_cogs_byn"]) == Decimal("60.00")
    assert Decimal(lot["original_cogs_byn"]) == Decimal("52.00")
    embedded_reversals = lot["embedded_expense_reversals"]
    assert len(embedded_reversals) == 1
    assert embedded_reversals[0]["expense_entry_id"] == embedded_expenses[0]["entry_id"]
    assert Decimal(embedded_reversals[0]["sold_byn"]) == Decimal("8.00")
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
    assert preview.json()["totals"]["restored_cost_byn"] == "26.00"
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
        assert (inventory.quantity, inventory.amount) == (Decimal(2), Decimal("26.00"))
        assert inventory.dimensions["lot"] == f"return:{restored['quality_line_id']}"
        restored_cost = inventory.amount
        assert await session.scalar(select(func.count()).select_from(Entry)) == entries_before + 1
        assert await session.scalar(select(func.count()).select_from(StockMovement)) == stock_before
        assert await session.scalar(select(func.count()).select_from(ShipmentReturnAccountingReceipt)) == 1
        other_receipt_line = await session.get(ReceiptLine, other_origin["receipt_line_id"])
        other_stock_lines = (await session.scalars(select(Line).where(
            Line.account_code == "41.2",
            Line.dimensions["lot"].as_string() == other_receipt_line.batch_ref,
        ).order_by(Line.id))).all()
        other_movement = await session.get(StockMovement, other_party_snapshot[2])
        assert (
            other_receipt_line.batch_ref,
            tuple((row.id, row.entry_id, row.amount, row.quantity, row.side) for row in other_stock_lines),
            other_movement.id,
            other_movement.qty,
            other_movement.kind,
        ) == other_party_snapshot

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
    restored_quantity = Decimal(origin["quantity"])
    assert restored_quantity == inventory.quantity == Decimal("2.00")
    assert restored_cost == inventory.amount == Decimal("26.00")
    restored_unit_cost = restored_cost / restored_quantity
    assert restored_unit_cost == Decimal("13.00")
    admitted_again = await api.post(admission_path, json=admission_command)
    assert admitted_again.status_code == 201 and admitted_again.json()["replayed"], admitted_again.text
    assert admitted_again.json()["admission"] == admitted.json()["admission"]
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(Entry)) == entries_before + 1
        assert await session.scalar(select(func.count()).select_from(StockMovement)) == stock_before + 1

    _actor(api, world, "wms")
    async with factory.begin() as session:
        warehouse = await session.get(WarehouseDirectory, lot["warehouse_id"])
        buyer = await session.get(Counterparty, world["ids"]["buyer"])
        sku = await session.get(Sku, world["ids"]["sku"])
        assert warehouse is not None and buyer is not None and sku is not None
        resale_deal = Deal(
            number=f"RETURN-RESALE-{uuid4().hex[:8]}", title="Synthetic resale from accepted return",
            counterparty=buyer.name, counterparty_id=buyer.id,
        )
        session.add(resale_deal)
        await session.flush()
        resale_item = DealItem(deal_id=resale_deal.id, sku_id=sku.id, qty=Decimal("2.00"))
        session.add(resale_item)
        session.add(DealOwnership(
            deal_id=resale_deal.id, organization_id=org, snapshot={},
            evidence="Synthetic ownership for returned-stock resale", actor="issuer",
        ))
        await session.flush()
        session.add(DealClientBinding(
            deal_id=resale_deal.id, organization_id=org, counterparty_id=buyer.id,
            snapshot=await preview_snapshot(session, org, resale_deal, buyer.id),
            evidence="Exact buyer binding for returned-stock resale", actor="issuer",
        ))
        resale_deal_id = resale_deal.id
        resale_item_id = resale_item.id
        warehouse_name = warehouse.name

    resale_ids = {**world["ids"], "deal": resale_deal_id, "item": resale_item_id}
    issue_day = date.fromisoformat(admitted.json()["admission"]["admitted_on"])
    resale_base = {
        "organization_id": org, "currency": "BYN", "document_date": issue_day.isoformat(),
        "valid_until": issue_day.isoformat(),
        "pricing": [{"item_id": resale_item_id, "unit_price_net": "75.00", "vat_rate": "20.00"}],
        "pricing_evidence": "Synthetic explicit price for resale from the verified return lot",
    }
    resale_command, _ = await issue_invoice_command(
        api, resale_ids, resale_base, key=f"return-resale-{uuid4().hex}",
    )
    resale_command["allocations"] = [{
        "line_no": 1,
        "warehouse": warehouse_name,
        "qty": "2.00",
        "origin_slices": [{
            "source_movement_id": origin["source_movement_id"],
            "receipt_line_id": origin["receipt_line_id"],
            "qty": "2.00",
        }],
    }]
    resale_issued = await issue_invoice(api, resale_ids, resale_command)
    assert resale_issued.status_code == 201, resale_issued.text
    resale_document = resale_issued.json()["document"]
    assert resale_document["id"] != world["document_id"]
    resale_world = {
        "ids": resale_ids,
        "document_id": resale_document["id"],
        "identity": {
            "expected_version": resale_document["version"],
            "expected_content_sha256": resale_issued.json()["content_sha256"],
        },
        "accountant_username": world["accountant_username"],
        "legacy_parent": False,
    }
    resale_deal_url = f"/sales/deals/{resale_deal_id}"
    resale_contract = await api.post(resale_deal_url + "/contract", json={
        "template_code": "return-source", "contract_date": issue_day.isoformat(),
    })
    assert resale_contract.status_code == 201, resale_contract.text
    resale_contract_id = resale_contract.json()["id"]
    approved = await api.post(f"/sales/documents/{resale_contract_id}/decide", json={"approved": True})
    assert approved.status_code == 200, approved.text
    packaged = await api.post(resale_deal_url + "/send-package", json={
        "invoice_id": resale_document["id"], "contract_id": resale_contract_id,
    })
    assert packaged.status_code == 200 and not packaged.json()["sent"], packaged.text

    async with factory.begin() as session:
        office = User(username=f"resale-office-{uuid4().hex[:8]}", full_name="Synthetic resale office",
                      role="assistant", status="active")
        session.add(office)
        await session.flush()
        office_id = office.id
        office_headers = {"X-User": office.username, "X-User-Roles": "assistant"}
    book = f"/accounting/organizations/{org}"
    appointment = await api.put(f"{book}/paper-waybill-operators/{office_id}", json={
        "expected_revision": 0, "appointed": True, "request_key": str(uuid4()),
    })
    assert appointment.status_code == 200 and appointment.json()["appointed"], appointment.text
    async with factory() as session:
        entries_before_resale = await session.scalar(select(func.count()).select_from(Entry))
        movements_before_resale = await session.scalar(select(func.count()).select_from(StockMovement))
        receipts_before_resale = await session.scalar(select(func.count()).select_from(ShipmentAccountingReceipt))
        acts_before_resale = await session.scalar(select(func.count()).select_from(PhysicalShipmentAct))

    issue_costs = []
    resale_acts = []
    for index in range(2):
        _actor(api, resale_world, "wms")
        endpoint, shipment = await _one_native_partial(api, resale_world, quantity="1.00")
        shipment["operation_date"] = issue_day.isoformat()
        (shipment_line,) = shipment["lines"]
        assert shipment_line["origin_slices"] == [{
            "source_movement_id": origin["source_movement_id"],
            "receipt_line_id": origin["receipt_line_id"],
            "qty": "1.00",
        }]
        if index == 0:
            backdated = await api.post(endpoint + "/cargo-preview", json={
                **shipment, "operation_date": (issue_day - timedelta(days=1)).isoformat(),
            })
            assert backdated.status_code == 409, backdated.text
            assert backdated.json()["detail"] == "physical_return_origin_before_admission"
            async with factory() as session:
                assert await session.scalar(select(func.count()).select_from(PhysicalShipmentAct)) == acts_before_resale
                assert await session.scalar(select(func.count()).select_from(StockMovement)) == movements_before_resale

        preview = await api.post(endpoint + "/cargo-preview", json=shipment)
        assert preview.status_code == 200, preview.text
        confirmation = await api.post(endpoint + "/cargo-confirm", json={
            "shipment": shipment, "request_key": str(uuid4()), "expected_revision": 0,
            "expected_cargo_digest": preview.json()["cargo_digest"], "gross_mass_kg": "1.000", "places": 1,
        })
        assert confirmation.status_code == 201, confirmation.text
        cargo = confirmation.json()
        blank = {"kind": "tn", "series": "AB", "number": f"{277 + index:06d}"}
        checked = await api.post(f"{book}/paper-waybill-blank-checks", json={
            **blank, "owner_unp": invoice["seller"]["unp"], "document_date": issue_day.isoformat(),
            "result": "confirmed", "source_reference": f"Synthetic resale TN {blank['number']}",
            "request_key": str(uuid4()),
        }, headers=office_headers)
        assert checked.status_code == 201, checked.text
        documents = endpoint.replace("/wms/", "/accounting/", 1).replace("/physical-shipments", "/document-shipments")
        registration = await api.post(documents + "/paper-waybill", json={
            **resale_world["identity"], **blank, "source_key": shipment["source_key"], "request_key": str(uuid4()),
            "cargo_confirmation_id": cargo["confirmation_id"], "expected_cargo_confirmation_digest": cargo["digest"],
            "registered_date": issue_day.isoformat(), "signed_original_reference": f"Synthetic resale TN {blank['number']}",
        }, headers=office_headers)
        assert registration.status_code == 201, registration.text
        cargo_url = f"{endpoint}/cargo/{shipment['source_key']}"
        ready = await api.get(cargo_url)
        assert ready.status_code == 200 and ready.json()["may_issue"], ready.text
        issue_payload = _cargo_issue_payload(ready.json())
        shipped = await api.post(cargo_url + "/issue", json=issue_payload)
        assert shipped.status_code == 201 and shipped.json()["state"] == "issued", shipped.text
        issue_result = shipped.json()
        resale_acts.append(issue_result)
        replayed = await api.post(cargo_url + "/issue", json=issue_payload)
        assert replayed.status_code == 200 and replayed.json()["act_id"] == issue_result["act_id"], replayed.text

        async with factory() as session:
            source = await core.services.wms_reservations.accounting_shipment_source(
                session, org, shipment["source_key"], core.services.sales_source,
            )
            facts = await core.services.wms_reservations.accounting_shipment_valuation_facts(
                session, org, source["receipt"],
            )
            assert facts["allocations"][0]["acquisition"]["accounting_line_id"] == origin["accounting_line_id"]
            if index == 1:
                predecessors = await core.services.wms_reservations.accounting_shipment_lot_predecessors(
                    session, org, source["receipt"], facts["allocations"],
                )
                assert [row["act_id"] for row in predecessors] == [resale_acts[0]["act_id"]]

        accounting_source = f"wms:physical-shipment:{org}:{shipment['source_key']}"
        async with factory() as session:
            posted = await session.scalar(select(ShipmentAccountingReceipt).where(
                ShipmentAccountingReceipt.organization_id == org,
                ShipmentAccountingReceipt.source == accounting_source,
            ))
            assert posted is not None and posted.actor == shipment_auto_post.ACTOR
            cost, = posted.snapshot["costs"]
            assert cost["dimensions"]["lot"] == origin["lot"]
            assert Decimal(cost["issue_quantity"]) == Decimal("1.000000")
            assert Decimal(cost["issue_cost_byn"]) == restored_unit_cost
            mapping, = posted.snapshot["mapping"]
            assert mapping["lot"] == origin["lot"]
            assert Decimal(mapping["quantity"]) == Decimal("1.00")
            assert Decimal(mapping["cost_byn"]) == restored_unit_cost
            entry = await session.get(Entry, posted.anchor_entry_id)
            assert entry is not None and entry.operation == "inventory_sale"
            journal = (await session.scalars(select(Line).where(
                Line.entry_id == posted.anchor_entry_id,
            ).order_by(Line.id))).all()
            inventory_credits = [line for line in journal if line.side == "credit" and line.category == "asset"
                                 and line.dimensions.get("lot") == origin["lot"]]
            assert len(inventory_credits) == 1
            assert inventory_credits[0].amount == restored_unit_cost
            assert inventory_credits[0].quantity == Decimal("1.00")
            assert inventory_credits[0].dimensions["warehouse"] == warehouse_name
            assert inventory_credits[0].dimensions["sku"] == world["ids"]["code"]
            cost_debits = [line for line in journal if line.side == "debit" and line.account_code.startswith("90.4")]
            assert len(cost_debits) == 1 and cost_debits[0].amount == restored_unit_cost
            movement, = (await session.scalars(select(StockMovement).where(
                StockMovement.organization_id == org,
                StockMovement.doc_ref == f"physical-act:{issue_result['act_id']}",
            ))).all()
            assert (movement.kind, movement.reason, movement.qty) == ("out", "shipment", Decimal("1.00"))
            assert (movement.warehouse, movement.sku_code) == (warehouse_name, world["ids"]["code"])
            issue_costs.append(cost["issue_cost_byn"])
            assert await session.scalar(select(func.count()).select_from(Entry)) == entries_before_resale + index + 1
            assert await session.scalar(select(func.count()).select_from(StockMovement)) == movements_before_resale + index + 1
            assert await session.scalar(select(func.count()).select_from(ShipmentAccountingReceipt)) == (
                receipts_before_resale + index + 1
            )

    assert len({act["act_id"] for act in resale_acts}) == 2
    assert sum((Decimal(cost) for cost in issue_costs), Decimal("0")) == restored_cost


async def _r998_prepare(api, factory, *, inventory_method="fifo", shipment_count=2,
                        additional_purchase=None, return_on=None):
    today = return_on or datetime.now(ZoneInfo("Europe/Minsk")).date()
    arrival = return_on or date(2026, 9, 2)
    source_dates = (arrival.isoformat(),) * 2 if return_on is not None else None
    world = await _world(api, factory, mode="wms", accountant=True, arrival_date=arrival.isoformat(),
                         purchase_source_dates=source_dates)
    org = world["ids"]["org"]
    _actor(api, world, "wms")
    invoice = await _issued_snapshot(factory, world)
    core = api._transport.app.state.core
    core.config = core.config.model_copy(update={
        "seller_name": invoice["seller"]["name"], "seller_unp": invoice["seller"]["unp"],
    })

    receipt_worlds = [world]
    if additional_purchase is not None:
        quantity, net_amount = additional_purchase
        async with factory() as session:
            origin = await _accepted_origin(
                api, session, world["ids"], quantity,
                arrival_date=arrival.isoformat(), net_amount=net_amount, source_dates=source_dates,
            )
        receipt_worlds.append({**world, "origin": origin, "receipt_quantity": quantity})

    seller_username = "r998-seller-" + uuid4().hex[:8]
    other_username = "r998-other-" + uuid4().hex[:8]
    contract_code = "r998-return-" + uuid4().hex[:8]
    async with factory.begin() as session:
        session.add(ContractTemplate(
            code=contract_code, name="Synthetic R998 return contract",
            body="<p>{{number}}</p><p>{{total}}</p>",
        ))
        deal = await session.get(Deal, world["ids"]["deal"])
        deal.counterparty_id = invoice["buyer"]["counterparty_id"]
        for username in (seller_username, other_username):
            employee = Employee(full_name=username, status="active")
            session.add(employee)
            await session.flush()
            session.add_all([
                User(
                    username=username, full_name=username, employee_id=employee.id, role="sales",
                    deal_visibility="own", status="active",
                ),
                AccessGrant(organization_id=org, subject=username, role="reader"),
            ])
            if username == seller_username:
                deal.owner_id = employee.id

    contract = await api.post(f"/sales/deals/{world['ids']['deal']}/contract", json={
        "template_code": contract_code,
    })
    assert contract.status_code == 201, contract.text
    decision = await api.post(f"/sales/documents/{contract.json()['id']}/decide", json={"approved": True})
    assert decision.status_code == 200, decision.text
    package = await api.post(f"/sales/deals/{world['ids']['deal']}/send-package", json={
        "invoice_id": world["document_id"], "contract_id": contract.json()["id"],
    })
    assert package.status_code == 200 and not package.json()["sent"], package.text

    await seed_shipment_accounts(factory, org)
    policy_id = await _q3_policy(
        api, factory, org, auto_shipments=True, inventory_method=inventory_method,
        return_credit_account="62.2",
    )
    await _post_receipt_lot_costs(api, factory, org, policy_id, receipt_worlds, on=arrival)
    acts = []
    for _ in range(shipment_count):
        endpoint, issue = await _one_native_partial(api, world)
        if return_on is not None:
            issue["operation_date"] = return_on.isoformat()
        issued = await api.post(endpoint, json=issue)
        assert issued.status_code == 201, issued.text
        acts.append(issued.json())
        await core.event_bus.relay_pending(factory, core.services, event_types=[shipment_auto_post.EVENT_TYPE])

    return_context = await _r998_return_baseline(api, factory, world, acts[0], today)
    return {
        "api": api, "factory": factory, "world": world, "org": org, "today": today,
        "policy_id": policy_id, "contract_code": contract_code, "acts": acts, **return_context,
        "seller_headers": {"X-User": seller_username, "X-User-Roles": "sales"},
        "other_seller_headers": {"X-User": other_username, "X-User-Roles": "sales"},
        "invoice_path": f"/sales/organizations/{org}/invoices/{world['document_id']}",
        "progress_path": (
            f"/sales/organizations/{org}/deals/{world['ids']['deal']}"
            f"/document-register/{world['document_id']}/shipment-progress"
        ),
    }


async def _r998_return_baseline(api, factory, world, act, today):
    org = world["ids"]["org"]
    _actor(api, world, "accounting")
    async with factory.begin() as session:
        grant = await session.scalar(select(AccessGrant).where(
            AccessGrant.organization_id == org, AccessGrant.subject == world["accountant_username"],
        ))
        grant.role = "chief"
    shipment_path = f"/accounting/organizations/{org}/shipments/{act['source_key']}"
    basis = await api.get(shipment_path + "/return-basis")
    assert basis.status_code == 200 and basis.json()["act_digest"] == act["digest"], basis.text
    coverage = [
        {
            "line_source": lot["line_source"], "lot": lot["lot"],
            "receipt_line_id": lot["receipt_line_id"], "confirmed_return_quantity": "0",
        }
        for line in basis.json()["lines"] for lot in line["lots"]
    ]
    history = await api.get(shipment_path + "/return-reconciliation")
    assert history.status_code == 200, history.text
    attestation = await api.post(shipment_path + "/return-reconciliation", json={
        "request_key": str(uuid4()),
        "expected_previous_record_id": history.json()["latest_recorded_record_id"],
        "act_digest": act["digest"], "cutoff_date": today.isoformat(),
        "attestation_reason": "Synthetic zero returns before R998 acceptance",
        "evidence_refs": ["test:r998-zero-return-baseline"], "lots": coverage,
    })
    assert attestation.status_code == 201, attestation.text
    baseline = attestation.json()["record"]
    assert all(row["confirmed_return_quantity"] == "0" for row in baseline["lots"])
    async with factory.begin() as session:
        grant = await session.scalar(select(AccessGrant).where(
            AccessGrant.organization_id == org, AccessGrant.subject == world["accountant_username"],
        ))
        grant.role = "accountant"

    _actor(api, world, "wms")
    intake_basis = await api.get(f"/wms/organizations/{org}/shipments/{act['source_key']}/return-intake-basis")
    assert intake_basis.status_code == 200 and intake_basis.json()["post_eligible"], intake_basis.text
    return {
        "baseline": baseline, "selected_lot": intake_basis.json()["lots"][0],
        "shipment_path": shipment_path, "latest_intake_id": None,
    }


async def _r998_receive_return(context, quantity):
    api, world = context["api"], context["world"]
    _actor(api, world, "wms")
    lot = context["selected_lot"]
    intake_path = f"/wms/organizations/{context['org']}/shipments/{context['acts'][0]['source_key']}/return-intakes"
    intake_key = str(uuid4())
    intake = await api.post(intake_path, json={
        "request_key": intake_key, "expected_previous_intake_id": context["latest_intake_id"],
        "warehouse_id": lot["warehouse_id"], "act_digest": context["acts"][0]["digest"],
        "custody_reference": f"Synthetic R998 return {intake_key}",
        "evidence_refs": [f"test:return-tag:{intake_key}"],
        "baseline_record_id": context["baseline"]["record_id"],
        "baseline_record_digest": context["baseline"]["record_digest"],
        "lots": [{key: lot[key] for key in ("line_source", "lot", "receipt_line_id")}
                  | {"accepted_quantity": quantity}],
    })
    assert intake.status_code == 201, intake.text
    context["latest_intake_id"] = intake.json()["receipt"]["receipt_id"]
    quality_path = f"{intake_path}/{intake_key}/quality"
    pending = await api.get(quality_path)
    assert pending.status_code == 200, pending.text
    line = pending.json()["lines"][0]
    quality = await api.post(quality_path, json={
        "request_key": str(uuid4()), "warehouse_id": lot["warehouse_id"],
        "expected_intake_digest": intake.json()["receipt"]["record_digest"],
        "expected_state": "pending", "decision_reason": "Synthetic R998 return quality check",
        "evidence_refs": [f"test:return-quality:{intake_key}"],
        "lines": [{
            "intake_line_id": line["intake_line_id"], "line_source": line["line_source"],
            "lot": line["lot"], "receipt_line_id": line["receipt_line_id"],
            "source_movement_id": line["source_movement_id"], "expected_quantity": line["expected_quantity"],
            "ready_for_available_stock_quantity": line["expected_quantity"],
            "rework_quantity": "0", "return_to_supplier_quantity": "0", "writeoff_quantity": "0",
        }],
    })
    assert quality.status_code == 201, quality.text
    assert quality.json()["stock_effect"] is False and quality.json()["accounting_effect"] is False
    _actor(api, world, "accounting")
    return {
        "path": context["shipment_path"] + f"/return-intakes/{intake_key}/accounting",
        "intake_key": intake_key,
        "quality_digest": quality.json()["quality_decision"]["decision_digest"],
        "body": {"request_key": str(uuid4()), "posting_date": context["today"].isoformat()},
    }


async def _r998_post_return(context, prepared):
    api = context["api"]
    preview = await api.post(prepared["path"] + "/preview", json=prepared["body"])
    assert preview.status_code == 200, preview.text
    plan = preview.json()
    command = {**prepared["body"], "expected_basis_digest": plan["basis_digest"]}
    posted = await api.post(prepared["path"] + "/confirm", json=command)
    assert posted.status_code == 201 and posted.json()["replayed"] is False, posted.text
    replay = await api.post(prepared["path"] + "/confirm", json=command)
    assert replay.status_code == 201 and replay.json()["replayed"] is True, replay.text
    assert replay.json()["receipt"] == {**posted.json()["receipt"], "replayed": True}
    return plan, posted.json()["receipt"]


async def _admit_verified_return(context, prepared, returned):
    api, world = context["api"], context["world"]
    _actor(api, world, "wms")
    admission_path = (
        f"/wms/organizations/{context['org']}/shipments/{context['acts'][0]['source_key']}"
        f"/return-intakes/{prepared['intake_key']}/admission"
    )
    available = await api.get(admission_path)
    assert available.status_code == 200 and available.json()["admission_eligible"], available.text
    command = {
        "request_key": str(uuid4()), "warehouse_id": context["selected_lot"]["warehouse_id"],
        "expected_state": "quality_final", "expected_quality_digest": prepared["quality_digest"],
        "expected_accounting_digest": returned["digest"],
    }
    admitted = await api.post(admission_path, json=command)
    assert admitted.status_code == 201, admitted.text
    replay = await api.post(admission_path, json=command)
    assert replay.status_code == 201 and replay.json()["replayed"], replay.text
    assert replay.json()["admission"] == admitted.json()["admission"]
    return admitted.json()["admission"]


@pytest.mark.asyncio
async def test_weighted_average_partial_return_reissues_admitted_lot_once(issuance_pg):  # noqa: F811
    from core.domain.models import Counterparty, Sku
    from modules.sales.accounting_ownership import DealOwnership
    from modules.sales.client_document_register import DealClientBinding, preview_snapshot
    from modules.sales.models import DealItem
    from modules.wms.models import WarehouseDirectory
    from tests.test_invoice_issuance import command as issue_invoice_command
    from tests.test_invoice_issuance import create as issue_invoice

    # Physical return and admission are dated by PostgreSQL's actual Minsk day.
    return_on = datetime.now(ZoneInfo("Europe/Minsk")).date()
    api, factory = issuance_pg
    context = await _r998_prepare(
        api, factory, inventory_method="weighted_average", shipment_count=1,
        additional_purchase=("10.00", "200.00"), return_on=return_on,
    )
    world, org = context["world"], context["org"]
    [act] = context["acts"]
    async with factory() as session:
        original_sale, = (await session.scalars(select(ShipmentAccountingReceipt).where(
            ShipmentAccountingReceipt.organization_id == org,
            ShipmentAccountingReceipt.act_digest == act["digest"],
        ))).all()
        [original_cost] = original_sale.snapshot["costs"]
        assert original_cost["issue_cost_byn"] == "60.00"

    prepared = await _r998_receive_return(context, "2.00")
    plan, returned = await _r998_post_return(context, prepared)
    assert plan["totals"]["restored_cost_byn"] == "30.00"
    assert returned["totals"]["gross_byn"] == "240.00"
    [returned_line] = returned["lines"]
    assert returned_line["restored_cost_byn"] == "30.00"

    admission = await _admit_verified_return(context, prepared, returned)
    [origin] = admission["lines"]
    assert (origin["accounting_line_id"], origin["quantity"], origin["lot"]) == (
        returned_line["accounting_line_id"], "2.00", f"return:{returned_line['quality_line_id']}",
    )
    async with factory() as session:
        return_inventory = await session.get(Line, returned_line["accounting_line_id"])
        assert return_inventory is not None
        assert (return_inventory.quantity, return_inventory.amount, return_inventory.dimensions["lot"]) == (
            Decimal("2.00"), Decimal("30.00"), origin["lot"],
        )
        assert await session.scalar(select(func.count()).select_from(ShipmentReturnAccountingReceipt).where(
            ShipmentReturnAccountingReceipt.organization_id == org,
            ShipmentReturnAccountingReceipt.source_key == act["source_key"],
        )) == 1

    _actor(api, world, "wms")
    async with factory.begin() as session:
        warehouse = await session.get(WarehouseDirectory, context["selected_lot"]["warehouse_id"])
        buyer = await session.get(Counterparty, world["ids"]["buyer"])
        sku = await session.get(Sku, world["ids"]["sku"])
        assert warehouse is not None and buyer is not None and sku is not None
        resale_deal = Deal(
            number=f"R998-WEIGHTED-RESALE-{uuid4().hex[:8]}", title="Synthetic weighted-average resale",
            counterparty=buyer.name, counterparty_id=buyer.id,
        )
        session.add(resale_deal)
        await session.flush()
        resale_item = DealItem(deal_id=resale_deal.id, sku_id=sku.id, qty=Decimal("2.00"))
        session.add(resale_item)
        session.add(DealOwnership(
            deal_id=resale_deal.id, organization_id=org, snapshot={},
            evidence="Synthetic ownership for returned-stock resale", actor="issuer",
        ))
        await session.flush()
        session.add(DealClientBinding(
            deal_id=resale_deal.id, organization_id=org, counterparty_id=buyer.id,
            snapshot=await preview_snapshot(session, org, resale_deal, buyer.id),
            evidence="Exact buyer binding for returned-stock resale", actor="issuer",
        ))
        resale_ids = {**world["ids"], "deal": resale_deal.id, "item": resale_item.id}
        warehouse_name = warehouse.name

    issue_day = date.fromisoformat(admission["admitted_on"])
    assert issue_day == return_on
    resale_base = {
        "organization_id": org, "currency": "BYN", "document_date": issue_day.isoformat(),
        "valid_until": issue_day.isoformat(),
        "pricing": [{"item_id": resale_ids["item"], "unit_price_net": "75.00", "vat_rate": "20.00"}],
        "pricing_evidence": "Synthetic price for exact admitted return lot",
    }
    resale_command, _ = await issue_invoice_command(
        api, resale_ids, resale_base, key=f"weighted-return-resale-{uuid4().hex}",
    )
    resale_command["allocations"] = [{
        "line_no": 1, "warehouse": warehouse_name, "qty": "2.00",
        "origin_slices": [{
            "source_movement_id": origin["source_movement_id"],
            "receipt_line_id": origin["receipt_line_id"], "qty": "2.00",
        }],
    }]
    resale_issued = await issue_invoice(api, resale_ids, resale_command)
    assert resale_issued.status_code == 201, resale_issued.text
    resale_document = resale_issued.json()["document"]
    resale_world = {
        "ids": resale_ids, "document_id": resale_document["id"],
        "identity": {
            "expected_version": resale_document["version"],
            "expected_content_sha256": resale_issued.json()["content_sha256"],
        }, "accountant_username": world["accountant_username"], "legacy_parent": False,
    }
    resale_deal_url = f"/sales/deals/{resale_ids['deal']}"
    contract = await api.post(resale_deal_url + "/contract", json={
        "template_code": context["contract_code"], "contract_date": issue_day.isoformat(),
    })
    assert contract.status_code == 201, contract.text
    decided = await api.post(f"/sales/documents/{contract.json()['id']}/decide", json={"approved": True})
    assert decided.status_code == 200, decided.text
    package = await api.post(resale_deal_url + "/send-package", json={
        "invoice_id": resale_document["id"], "contract_id": contract.json()["id"],
    })
    assert package.status_code == 200 and not package.json()["sent"], package.text

    core = api._transport.app.state.core
    resale_acts = []
    for index in range(2):
        if index:
            async with factory() as session:
                new_origin = await _accepted_origin(
                    api, session, resale_ids, "3.00", arrival_date=issue_day.isoformat(),
                    net_amount="105.00", source_dates=(issue_day.isoformat(), issue_day.isoformat()),
                )
            await _post_receipt_lot_costs(api, factory, org, context["policy_id"], [
                {**resale_world, "origin": new_origin, "receipt_quantity": "3.00"},
            ], on=issue_day)
        endpoint, shipment = await _one_native_partial(api, resale_world, quantity="1.00")
        shipment["operation_date"] = issue_day.isoformat()
        assert shipment["lines"][0]["origin_slices"] == [{
            "source_movement_id": origin["source_movement_id"],
            "receipt_line_id": origin["receipt_line_id"], "qty": "1.00",
        }]
        posted = await api.post(endpoint, json=shipment)
        assert posted.status_code == 201, posted.text
        replay = await api.post(endpoint, json=shipment)
        assert replay.status_code == 201 and replay.json() == posted.json(), replay.text
        assert await core.event_bus.relay_pending(
            factory, core.services, event_types=[shipment_auto_post.EVENT_TYPE],
        ) == 1
        resale_acts.append(posted.json())

    assert len({row["act_id"] for row in resale_acts}) == 2
    async with factory() as session:
        for resale_act, expected_pool, expected_cost in zip(
            resale_acts, ((18, 270), (20, 360)), ("15.00", "18.00"), strict=True,
        ):
            source = f"wms:physical-shipment:{org}:{resale_act['source_key']}"
            receipt, = (await session.scalars(select(ShipmentAccountingReceipt).where(
                ShipmentAccountingReceipt.organization_id == org,
                ShipmentAccountingReceipt.source == source,
            ))).all()
            [cost] = receipt.snapshot["costs"]
            [mapping] = receipt.snapshot["mapping"]
            assert (cost["issue_cost_byn"], cost["dimensions"]["lot"], mapping["lot"],
                    mapping["cost_byn"]) == (expected_cost, origin["lot"], origin["lot"], expected_cost)
            assert (Decimal(cost["book_quantity"]), Decimal(cost["book_value_byn"])) == expected_pool
            assert await session.scalar(select(func.count()).select_from(ShipmentAccountingReceipt).where(
                ShipmentAccountingReceipt.organization_id == org,
                ShipmentAccountingReceipt.source == source,
            )) == 1
            assert await session.scalar(select(func.count()).select_from(Entry).where(
                Entry.organization_id == org, Entry.source == source, Entry.operation == "inventory_sale",
            )) == 1

    second_act = resale_acts[-1]
    second_context = {**context, "world": resale_world, "acts": [second_act], **await _r998_return_baseline(
        api, factory, resale_world, second_act, context["today"],
    )}
    second_lot = second_context["selected_lot"]
    assert (second_lot["lot"], second_lot["receipt_line_id"]) == (origin["lot"], origin["receipt_line_id"])
    second_prepared = await _r998_receive_return(second_context, "1.00")
    second_plan, second_return = await _r998_post_return(second_context, second_prepared)
    assert second_plan["totals"]["restored_cost_byn"] == "18.00"
    assert second_return["totals"]["gross_byn"] == "90.00"
    [second_line] = second_return["lines"]
    assert second_line["original_cogs_byn"] == second_line["restored_cost_byn"] == "18.00"
    second_admission = await _admit_verified_return(second_context, second_prepared, second_return)
    [second_origin] = second_admission["lines"]
    assert (second_origin["accounting_line_id"], second_origin["quantity"], second_origin["lot"]) == (
        second_line["accounting_line_id"], "1.00", f"return:{second_line['quality_line_id']}",
    )
    async with factory() as session:
        sale = await session.scalar(select(ShipmentAccountingReceipt).where(
            ShipmentAccountingReceipt.organization_id == org,
            ShipmentAccountingReceipt.act_digest == second_act["digest"],
        ))
        receipt, = (await session.scalars(select(ShipmentReturnAccountingReceipt).where(
            ShipmentReturnAccountingReceipt.organization_id == org,
            ShipmentReturnAccountingReceipt.shipment_receipt_id == sale.id,
        ))).all()
        [resale_origin] = receipt.snapshot["monetary_resale_origins"]
        assert resale_origin["basis"]["sale_entry_id"] == sale.anchor_entry_id
        assert resale_origin["basis"]["origin"]["line_id"] == returned_line["accounting_line_id"]
        return_inventory = await session.get(Line, second_line["accounting_line_id"])
        assert (return_inventory.side, return_inventory.quantity, return_inventory.amount) == (
            "debit", Decimal("1.00"), Decimal("18.00"),
        )

    principal = _actor(api, world, "wms")
    accounting_url = f"/accounting/organizations/{org}"
    tax_period = return_on.strftime("%Y-%m")
    month_index, quarter_month = divmod(return_on.month - 1, 3)
    quarter_url = f"{accounting_url}/quarters/{return_on.year}-Q{month_index + 1}/financial-closing"
    readiness_query = {"automatic_evidence": True}
    readiness = await api.get(quarter_url + "-readiness", params=readiness_query)
    assert readiness.status_code == 200 and readiness.json()["status"] == "blocked", readiness.text
    month_readiness = readiness.json()["months"][quarter_month]
    assert [issue["code"] for issue in month_readiness.get("automatic_issues", [])] == [
        "output_vat_register",
    ], readiness.text

    worksheet = await api.get(accounting_url + "/output-vat-lines", params={
        "start": return_on.replace(day=1).isoformat(),
        "end": return_on.replace(day=monthrange(return_on.year, return_on.month)[1]).isoformat(),
        "review": "unregistered",
    })
    assert worksheet.status_code == 200, worksheet.text
    vat_rows = worksheet.json()["rows"]
    assert len(vat_rows) == 5
    assert {row["return_origin"]["return_receipt_id"] for row in vat_rows if row["side"] == "credit"} == {
        returned["receipt_id"], second_return["receipt_id"],
    }
    vat_url = accounting_url + "/output-vat-register"
    for row in vat_rows:
        assert row["review_issues"] == []
        evidence = {
            "request_key": str(uuid4()), "entry_id": row["entry_id"], "line_id": row["line_id"],
            "expected_entry_digest": row["entry_digest"], "tax_period": tax_period,
            "invoice_reference": f"Synthetic verified VAT source {row['entry_id']}", "tax_treatment": "standard",
            "eschf_status": "provided", "eschf_identifier": f"SYNTHETIC-Q3-{row['line_id']}",
            "treatment_basis": "Exact issued price and verified return lines in the rehearsal",
            "evidence": "Synthetic output VAT evidence for the quarter calculation",
        }
        preview = await api.post(vat_url + "/preview", json=evidence)
        assert preview.status_code == 200, preview.text
        registered = await api.post(vat_url + "/confirm", json={**evidence, "digest": preview.json()["digest"]},
                                    headers={"X-Expected-Principal": principal})
        assert registered.status_code == 201, registered.text

    readiness = await api.get(quarter_url + "-readiness", params=readiness_query)
    assert readiness.status_code == 200 and readiness.json()["status"] == "ready", readiness.text
    command = {"request_key": str(uuid4()), "expected_basis_digest": readiness.json()["basis_digest"],
               "automatic_evidence": True}
    closed = await api.post(quarter_url + "-confirm", json=command)
    assert closed.status_code == 201, closed.text
    quarter = closed.json()
    archive_path = f"{quarter_url}-history/{quarter['receipt_id']}/report"
    archive = await api.get(archive_path)
    assert archive.status_code == 200, archive.text
    report = archive.json()["report"]
    assert report["balance"]["difference"] == "0.00"
    assert (report["pnl"]["income"], report["pnl"]["expenses"], report["pnl"]["profit"]) == (
        "275.00", "45.00", "230.00",
    )
    assert archive.json()["output_vat"]["totals"] == {
        "debit": "110.00", "credit": "55.00", "opening_debit": "0.00", "opening_credit": "0.00",
    }
    async with factory() as session:
        entry_count = await session.scalar(select(func.count(Entry.id)).where(Entry.organization_id == org))
    replay = await api.post(quarter_url + "-confirm", json=command)
    assert replay.status_code == 201 and replay.json() == quarter, replay.text
    read_again = await api.get(archive_path)
    assert read_again.status_code == 200 and read_again.json() == archive.json(), read_again.text
    async with factory() as session:
        assert await session.scalar(select(func.count(Entry.id)).where(Entry.organization_id == org)) == entry_count


@pytest.mark.asyncio
async def test_return_intake_from_deal_handoff_task_is_bound_and_replayed_once(issuance_pg):  # noqa: F811
    from modules.wms.models import Task
    from modules.wms.return_intake import ShipmentReturnIntake

    context = await _r998_prepare(*issuance_pg)
    api, factory = context["api"], context["factory"]
    world, org = context["world"], context["org"]
    act = context["acts"][0]
    lot = context["selected_lot"]
    handoff_path = (
        f"/sales/organizations/{org}/deals/{world['ids']['deal']}/document-register/"
        f"{world['document_id']}/shipment-acts/{act['source_key']}/return-tasks"
    )
    seller_headers = context["seller_headers"]
    progress_path = context["progress_path"]
    fulfillment = await api.get(progress_path, headers=seller_headers)
    assert fulfillment.status_code == 200, fulfillment.text
    progress = fulfillment.json()
    assert (progress["document_id"], progress["status"]) == (world["document_id"], "confirmed")
    assert sorted(progress["act_ids"]) == sorted(act["act_id"] for act in context["acts"])
    line, = progress["lines"]
    assert (line["ordered"], line["issued"], line["remaining"]) == ("15.00", "8.00", "7.00")

    before = await api.get(handoff_path, headers=seller_headers)
    assert before.status_code == 200 and before.json() == {"tasks": []}, before.text

    handoff_command = {"request_key": str(uuid4())}
    handed = await api.post(handoff_path, json=handoff_command, headers=seller_headers)
    assert handed.status_code == 200, handed.text
    handoff_replay = await api.post(handoff_path, json=handoff_command, headers=seller_headers)
    assert handoff_replay.status_code == 200 and handoff_replay.json() == handed.json(), handoff_replay.text
    matching_tasks = [row for row in handed.json()["tasks"] if row["warehouse"] == lot["warehouse"]]
    assert len(matching_tasks) == 1, handed.text
    task = matching_tasks[0]
    assert task["status"] == "open"

    intake_key = str(uuid4())
    intake_path = (
        f"/wms/organizations/{org}/shipments/{act['source_key']}/return-intakes"
        f"?task_id={task['id']}"
    )
    intake_command = {
        "request_key": intake_key,
        "expected_previous_intake_id": None,
        "warehouse_id": lot["warehouse_id"],
        "act_digest": act["digest"],
        "custody_reference": f"Synthetic return task {intake_key}",
        "evidence_refs": [f"test:return-task:{intake_key}"],
        "baseline_record_id": context["baseline"]["record_id"],
        "baseline_record_digest": context["baseline"]["record_digest"],
        "lots": [{key: lot[key] for key in ("line_source", "lot", "receipt_line_id")}
                 | {"accepted_quantity": "2.00"}],
    }
    other_act_path = f"/wms/organizations/{org}/shipments/{context['acts'][1]['source_key']}/return-intakes"
    wrong_source = await api.post(
        f"{other_act_path}?task_id={task['id']}", json=intake_command,
    )
    assert wrong_source.status_code == 404, wrong_source.text

    intake = await api.post(intake_path, json=intake_command)
    assert intake.status_code == 201, intake.text
    assert intake.json()["status"] == "received" and intake.json()["replayed"] is False
    assert not intake.json()["stock_effect"] and not intake.json()["accounting_effect"]
    intake_replay = await api.post(intake_path, json=intake_command)
    assert intake_replay.status_code == 201 and intake_replay.json()["replayed"] is True, intake_replay.text
    assert intake_replay.json()["receipt"] == intake.json()["receipt"], intake_replay.text
    after = await api.get(handoff_path, headers=seller_headers)
    assert after.status_code == 200, after.text
    assert after.json()["tasks"] == [{"id": task["id"], "warehouse": lot["warehouse"], "status": "done"}]

    fulfillment_after = await api.get(progress_path, headers=seller_headers)
    assert fulfillment_after.status_code == 200, fulfillment_after.text
    progress_after = fulfillment_after.json()
    for field in ("document_id", "status", "lines", "act_ids"):
        assert progress_after[field] == progress[field]

    async with factory() as session:
        stored_task = await session.get(Task, task["id"])
        assert stored_task is not None and stored_task.status == "done" and stored_task.done_at is not None
        assert stored_task.note == f"{handoff_command['request_key']}/{intake_key}"
        assert await session.scalar(select(func.count()).select_from(ShipmentReturnIntake).where(
            ShipmentReturnIntake.organization_id == org,
            ShipmentReturnIntake.source_key == act["source_key"],
        )) == 1

    _actor(api, world, "wms")
    quality_path = (
        f"/wms/organizations/{org}/shipments/{act['source_key']}/return-intakes/{intake_key}/quality"
    )
    pending = await api.get(quality_path)
    assert pending.status_code == 200, pending.text
    pending_line, = pending.json()["lines"]
    quality = await api.post(quality_path, json={
        "request_key": str(uuid4()), "warehouse_id": lot["warehouse_id"],
        "expected_intake_digest": intake.json()["receipt"]["record_digest"], "expected_state": "pending",
        "decision_reason": "Synthetic quality control for the return-task receipt",
        "evidence_refs": [f"test:return-task-qc:{intake_key}"],
        "lines": [{
            "intake_line_id": pending_line["intake_line_id"],
            "line_source": pending_line["line_source"], "lot": pending_line["lot"],
            "receipt_line_id": pending_line["receipt_line_id"],
            "source_movement_id": pending_line["source_movement_id"],
            "expected_quantity": pending_line["expected_quantity"],
            "ready_for_available_stock_quantity": pending_line["expected_quantity"],
            "rework_quantity": "0", "return_to_supplier_quantity": "0", "writeoff_quantity": "0",
        }],
    })
    assert quality.status_code == 201, quality.text
    assert not quality.json()["stock_effect"] and not quality.json()["accounting_effect"]

    async with factory() as session:
        entries_before_return = await session.scalar(select(func.count()).select_from(Entry).where(
            Entry.organization_id == org,
        ))
        assert await session.scalar(select(func.count()).select_from(ShipmentReturnAccountingReceipt).where(
            ShipmentReturnAccountingReceipt.organization_id == org,
            ShipmentReturnAccountingReceipt.source_key == act["source_key"],
        )) == 0
    prepared = {
        "path": f"{context['shipment_path']}/return-intakes/{intake_key}/accounting",
        "intake_key": intake_key,
        "quality_digest": quality.json()["quality_decision"]["decision_digest"],
        "body": {"request_key": str(uuid4()), "posting_date": context["today"].isoformat()},
    }
    _actor(api, world, "accounting")
    plan, returned = await _r998_post_return(context, prepared)
    [returned_line] = returned["lines"]
    assert returned_line["restored_cost_byn"] == plan["totals"]["restored_cost_byn"]

    async with factory() as session:
        stock_before_admission = await session.scalar(select(func.count()).select_from(StockMovement))
    admission = await _admit_verified_return(context, prepared, returned)
    [admitted_line] = admission["lines"]
    assert (admitted_line["accounting_line_id"], admitted_line["quantity"], admitted_line["lot"]) == (
        returned_line["accounting_line_id"], "2.00", f"return:{returned_line['quality_line_id']}",
    )
    async with factory() as session:
        entry = await session.get(Entry, returned["posting_entry_id"])
        inventory = await session.get(Line, returned_line["accounting_line_id"])
        accounting_receipt = await session.scalar(select(ShipmentReturnAccountingReceipt).where(
            ShipmentReturnAccountingReceipt.organization_id == org,
            ShipmentReturnAccountingReceipt.source_key == act["source_key"],
        ))
        assert entry is not None and inventory is not None and accounting_receipt is not None
        assert (entry.operation, inventory.entry_id, inventory.side) == (
            "customer_return", entry.id, "debit",
        )
        assert (inventory.quantity, inventory.amount, inventory.dimensions["lot"]) == (
            Decimal("2.00"), Decimal(plan["totals"]["restored_cost_byn"]), admitted_line["lot"],
        )
        assert accounting_receipt.anchor_entry_id == entry.id
        assert await session.scalar(select(func.count()).select_from(Entry).where(
            Entry.organization_id == org,
        )) == entries_before_return + 1
        assert await session.scalar(select(func.count()).select_from(ShipmentReturnAccountingReceipt).where(
            ShipmentReturnAccountingReceipt.organization_id == org,
            ShipmentReturnAccountingReceipt.source_key == act["source_key"],
        )) == 1
        assert await session.scalar(select(func.count()).select_from(StockMovement)) == stock_before_admission + 1


async def _r998_pay_invoice(context, receivable):
    api, org = context["api"], context["org"]
    dimensions = {key: receivable[key] for key in ("counterparty", "contract", "settlement_document")}
    remaining = Decimal("60.00")
    received = Decimal(receivable["amount_byn"]) - remaining
    assert received == Decimal("900.00")
    payment_ids = []
    for amount in (Decimal("10.00"), received - Decimal("10.00")):
        entry_id = await bank(
            api, (org, context["policy_id"]), receivable["settlement_document"],
            source=f"synthetic-r998-invoice-receipt:{uuid4()}", day=context["today"].isoformat(),
            amount=f"{amount:.2f}", account=receivable["account"], dimensions=dimensions,
        )
        allocated = await api.post(context["invoice_path"] + "/settlements", json={
            "bank_entry_id": entry_id, "source_key": f"synthetic-r998-settlement:{entry_id}",
            "amount": f"{amount:.2f}", "evidence": "Synthetic exact invoice receipt allocation",
        }, headers={"X-User": "issuer", "X-User-Roles": "director"})
        assert allocated.status_code == 201, allocated.text
        payment_ids.append(entry_id)
    summary = await api.get(context["invoice_path"] + "/payment-summary", headers=context["seller_headers"])
    assert summary.status_code == 200 and summary.json()["status"] == "confirmed", summary.text
    assert Decimal(summary.json()["net_received"]) == received
    receivable_read = await api.get(context["invoice_path"] + "/posted-receivable", headers=context["seller_headers"])
    assert receivable_read.status_code == 200 and receivable_read.json()["amount"] == "60.00", receivable_read.text
    denied = await api.get(context["invoice_path"] + "/payment-summary", headers=context["other_seller_headers"])
    assert denied.status_code == 404, denied.text
    return payment_ids, summary.json()


async def _r998_payout_request(context, returned, amount):
    api, world = context["api"], context["world"]
    _actor(api, world, "accounting")
    path = (
        f"/accounting/organizations/{context['org']}/customer-return-accounting/"
        f"{returned['receipt_id']}/payout-requests"
    )
    request = await api.post(path, json={
        "request_key": str(uuid4()), "amount": f"{amount:.2f}",
        "reason": "Synthetic accepted return payout",
    })
    assert request.status_code == 201 and request.json()["state"] == "pending", request.text
    assert request.json()["amount_byn"] == f"{amount:.2f}"
    decision = {
        "decision": "approved", "reason": "Director reviewed the verified return",
        "expected_request_digest": request.json()["request_digest"],
    }
    self_approval = await api.post(f"{path}/{request.json()['id']}/decision", json=decision)
    assert self_approval.status_code == 403, self_approval.text
    return path, request.json(), decision


async def _r998_approve_payout(api, request):
    path, saved, decision = request
    headers = {"X-User": "issuer", "X-User-Roles": "director"}
    approved = await api.post(f"{path}/{saved['id']}/decision", json=decision, headers=headers)
    assert approved.status_code == 200 and approved.json()["state"] == "approved", approved.text
    replay = await api.post(f"{path}/{saved['id']}/decision", json=decision, headers=headers)
    assert replay.status_code == 200 and replay.json() == approved.json(), replay.text


async def _r998_bank_statement(context, returned, amount, *, map_account=False):
    api, org = context["api"], context["org"]
    credit = returned["return_credit"]
    dimensions = {key: credit["dimensions"][key] for key in ("counterparty", "contract", "settlement_document")}
    source = await api.post(f"/accounting/organizations/{org}/bank-statement/sources", json={
        "evidence": "Synthetic R998 bank statement line",
        "line": {
            "provider": "synthetic-r998-bank", "account_code": "synthetic-r998-current",
            "external_id": str(uuid4()), "direction": "payment",
            "operation_date": context["today"].isoformat(), "amount": f"{amount:.2f}",
            "currency": "BYN", "counterparty_name": dimensions["counterparty"],
            "purpose": "Payment for a verified customer return", "source_kind": "file",
            "source_reference": "synthetic-r998-statement.csv",
        },
    }, headers={"X-User": "issuer", "X-User-Roles": "director"})
    assert source.status_code == 201, source.text
    source = source.json()
    if map_account:
        async with context["factory"]() as session:
            transaction = await session.get(BankTransaction, source["source_transaction_id"])
            await map_source(session, org, transaction)
    command = bank_import_command(
        (org, context["policy_id"]), source["source_digest"],
        source_transaction_id=source["source_transaction_id"], bank_account="51",
        settlement_account=credit["account"], bank_dimensions={}, settlement_dimensions=dimensions,
        posting_date=context["today"].isoformat(),
    )
    return command


async def _r998_import_payout(context, command, returned, request_id, amount, expected_remaining):
    api, org = context["api"], context["org"]
    root = f"/accounting/organizations/{org}"
    headers = {"X-User": context["world"]["accountant_username"], "X-User-Roles": "accountant"}
    preview = await api.post(root + "/bank-import/preview", json=command, headers=headers)
    assert preview.status_code == 200, preview.text
    payout = preview.json()["return_payout"]
    assert payout["return_receipt_id"] == returned["receipt_id"]
    assert payout["approval"]["request_id"] == request_id
    assert payout["amount_byn"] == f"{amount:.2f}"
    assert payout["after_byn"] == f"{expected_remaining:.2f}"
    confirmation = {**command, "basis_digest": preview.json()["basis_digest"], "digest": preview.json()["digest"]}
    async with context["factory"]() as session:
        receipts_before = await session.scalar(select(func.count()).select_from(BankImportReceipt))
        entries_before = await session.scalar(select(func.count()).select_from(Entry))
    posted = await api.post(root + "/bank-import/confirm", json=confirmation, headers=headers)
    assert posted.status_code == 201, posted.text
    assert posted.json()["snapshot"]["return_payout"] == payout
    replay = await api.post(root + "/bank-import/confirm", json=confirmation, headers=headers)
    assert replay.status_code == 201 and replay.json() == posted.json(), replay.text
    async with context["factory"]() as session:
        assert await session.scalar(select(func.count()).select_from(BankImportReceipt)) == receipts_before + 1
        assert await session.scalar(select(func.count()).select_from(Entry)) == entries_before + 1
        receipt = await session.scalar(select(BankImportReceipt).where(BankImportReceipt.entry_id == posted.json()["entry_id"]))
        assert receipt is not None
    return posted.json()["entry_id"]


@pytest.mark.asyncio
async def test_return_credit_fully_offsets_debt_without_cash_payout(issuance_pg):  # noqa: F811
    api, factory = issuance_pg
    context = await _r998_prepare(api, factory)
    before_summary = await api.get(context["invoice_path"] + "/payment-summary", headers=context["seller_headers"])
    assert before_summary.status_code == 200, before_summary.text
    cash_lines = select(Line.id).join(Entry, Line.entry_id == Entry.id).where(
        Entry.organization_id == context["org"], Line.cash.is_(True),
    ).order_by(Line.id)
    async with factory() as session:
        before_cash = (await session.scalars(cash_lines)).all()

    prepared = await _r998_receive_return(context, "2.00")
    plan, saved = await _r998_post_return(context, prepared)
    assert Decimal(saved["totals"]["gross_byn"]) == Decimal("240.00")
    assert "return_credit" not in saved
    assert Decimal(saved["receivable"]["amount_byn"]) - Decimal(saved["receivable"]["after_posting_byn"]) == Decimal("240.00")
    assert plan["refund_created"] is False

    progress = await api.get(context["progress_path"], headers=context["seller_headers"])
    assert progress.status_code == 200, progress.text
    amounts = progress.json()["byn_amounts"]
    assert amounts["returns"] == {"status": "confirmed", "due": "0.00", "paid": "0.00", "sources": []}
    assert Decimal(saved["receivable"]["amount_byn"]) - Decimal(amounts["issued_debt"]) == Decimal("240.00")
    after_summary = await api.get(context["invoice_path"] + "/payment-summary", headers=context["seller_headers"])
    assert after_summary.status_code == 200 and after_summary.json() == before_summary.json(), after_summary.text
    async with factory() as session:
        assert (await session.scalars(cash_lines)).all() == before_cash
    denied = await api.get(context["progress_path"], headers=context["other_seller_headers"])
    assert denied.status_code == 404, denied.text


@pytest.mark.asyncio
async def test_two_return_credits_are_paid_from_three_imported_bank_lines(issuance_pg):  # noqa: F811
    import asyncio

    api, factory = issuance_pg
    return_on = datetime.now(ZoneInfo("Europe/Minsk")).date()
    context = await _r998_prepare(api, factory, return_on=return_on)
    first_intake = await _r998_receive_return(context, "2.00")
    before_payment = await api.post(first_intake["path"] + "/preview", json=first_intake["body"])
    assert before_payment.status_code == 200, before_payment.text
    assert before_payment.json()["receivable"]["amount_byn"] == "960.00"
    payment_ids, cash_before_returns = await _r998_pay_invoice(context, before_payment.json()["receivable"])
    assert len(set(payment_ids)) == 2

    commands = []
    plans = []
    for body in (first_intake["body"], {**first_intake["body"], "request_key": str(uuid4())}):
        preview = await api.post(first_intake["path"] + "/preview", json=body)
        assert preview.status_code == 200, preview.text
        plans.append(preview.json())
        commands.append({**body, "expected_basis_digest": plans[-1]["basis_digest"]})

    confirm_path = first_intake["path"] + "/confirm"
    confirmations = await asyncio.gather(*(api.post(confirm_path, json=command) for command in commands))
    assert sorted(response.status_code for response in confirmations) == [201, 409], [
        response.text for response in confirmations
    ]
    winner = next(index for index, response in enumerate(confirmations) if response.status_code == 201)
    first_plan = plans[winner]
    first_post = confirmations[winner].json()
    assert first_post["replayed"] is False
    first_return = first_post["receipt"]
    replay = await api.post(confirm_path, json=commands[winner])
    assert replay.status_code == 201 and replay.json()["replayed"] is True, replay.text
    assert replay.json()["receipt"] == {**first_return, "replayed": True}
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(ShipmentReturnAccountingReceipt).where(
            ShipmentReturnAccountingReceipt.organization_id == context["org"],
            ShipmentReturnAccountingReceipt.intake_request_key == first_intake["intake_key"],
        )) == 1
        return_entries = (await session.scalars(select(Entry.id).where(
            Entry.organization_id == context["org"], Entry.operation == "customer_return",
        ))).all()
        assert len(return_entries) == 1 and return_entries == first_return["posting_entry_ids"]

    assert first_plan["receivable"]["amount_byn"] == "60.00"
    assert first_return["return_credit"]["amount_byn"] == "180.00"
    assert first_return["return_credit"]["applied_to_debt_byn"] == "60.00"
    assert Decimal(first_plan["totals"]["gross_byn"]) == Decimal("240.00")

    first_request = await _r998_payout_request(context, first_return, Decimal("180.00"))
    first_statement = await _r998_bank_statement(context, first_return, Decimal("100.00"), map_account=True)
    accounting_headers = {
        "X-User": context["world"]["accountant_username"], "X-User-Roles": "accountant",
    }
    blocked = await api.post(
        f"/accounting/organizations/{context['org']}/bank-import/preview",
        json=first_statement, headers=accounting_headers,
    )
    assert blocked.status_code == 422 and "одобрение директора" in blocked.text, blocked.text
    await _r998_approve_payout(api, first_request)
    payout_entries = [await _r998_import_payout(
        context, first_statement, first_return, first_request[1]["id"], Decimal("100.00"), Decimal("80.00"),
    )]

    second_statement = await _r998_bank_statement(context, first_return, Decimal("80.00"))
    payout_entries.append(await _r998_import_payout(
        context, second_statement, first_return, first_request[1]["id"], Decimal("80.00"), Decimal("0.00"),
    ))

    second_intake = await _r998_receive_return(context, "1.00")
    second_plan, second_return = await _r998_post_return(context, second_intake)
    assert second_plan["return_credit"]["applied_to_debt_byn"] == "0.00"
    assert second_return["return_credit"]["amount_byn"] == "120.00"
    assert first_return["return_credit"]["dimensions"]["settlement_document"] != (
        second_return["return_credit"]["dimensions"]["settlement_document"]
    )
    second_request = await _r998_payout_request(context, second_return, Decimal("120.00"))
    third_statement = await _r998_bank_statement(context, second_return, Decimal("120.00"))
    blocked = await api.post(
        f"/accounting/organizations/{context['org']}/bank-import/preview",
        json=third_statement, headers=accounting_headers,
    )
    assert blocked.status_code == 422 and "одобрение директора" in blocked.text, blocked.text
    await _r998_approve_payout(api, second_request)
    payout_entries.append(await _r998_import_payout(
        context, third_statement, second_return, second_request[1]["id"], Decimal("120.00"), Decimal("0.00"),
    ))
    assert len(set(payout_entries)) == 3

    summary = await api.get(context["invoice_path"] + "/payment-summary", headers=context["seller_headers"])
    assert summary.status_code == 200 and summary.json() == cash_before_returns, summary.text
    receivable = await api.get(context["invoice_path"] + "/posted-receivable", headers=context["seller_headers"])
    assert receivable.status_code == 200 and receivable.json()["amount"] == "0.00", receivable.text
    progress = await api.get(context["progress_path"], headers=context["seller_headers"])
    assert progress.status_code == 200, progress.text
    returns = progress.json()["byn_amounts"]["returns"]
    assert (returns["status"], returns["paid"], returns["due"]) == ("confirmed", "300.00", "0.00")
    assert returns["sources"] == [
        {"entry_id": entry_id, "act_id": context["acts"][0]["act_id"]}
        for entry_id in sorted(payout_entries)
    ]
    denied = await api.get(context["invoice_path"] + "/payment-summary", headers=context["other_seller_headers"])
    assert denied.status_code == 404, denied.text
    denied = await api.get(context["progress_path"], headers=context["other_seller_headers"])
    assert denied.status_code == 404, denied.text

    principal = _actor(api, context["world"], "wms")
    org = context["org"]
    accounting_url = f"/accounting/organizations/{org}"
    period = return_on.strftime("%Y-%m")
    worksheet = await api.get(accounting_url + "/output-vat-lines", params={
        "start": return_on.replace(day=1).isoformat(),
        "end": return_on.replace(day=monthrange(return_on.year, return_on.month)[1]).isoformat(),
        "review": "unregistered",
    })
    assert worksheet.status_code == 200, worksheet.text
    rows = worksheet.json()["rows"]
    assert {row["return_origin"]["return_receipt_id"] for row in rows if row["side"] == "credit"} == {
        first_return["receipt_id"], second_return["receipt_id"],
    }
    vat_url = accounting_url + "/output-vat-register"
    for row in rows:
        evidence = {
            "request_key": str(uuid4()), "entry_id": row["entry_id"], "line_id": row["line_id"],
            "expected_entry_digest": row["entry_digest"], "tax_period": period,
            "invoice_reference": f"Synthetic return VAT source {row['entry_id']}", "tax_treatment": "standard",
            "eschf_status": "provided", "eschf_identifier": f"SYNTHETIC-PAID-RETURN-{row['line_id']}",
            "treatment_basis": "Posted sales and both accepted customer returns",
            "evidence": "Synthetic output VAT evidence for the quarter",
        }
        preview = await api.post(vat_url + "/preview", json=evidence)
        assert preview.status_code == 200, preview.text
        registered = await api.post(vat_url + "/confirm", json={**evidence, "digest": preview.json()["digest"]},
                                    headers={"X-Expected-Principal": principal})
        assert registered.status_code == 201, registered.text

    quarter = (return_on.month - 1) // 3 + 1
    closing = f"{accounting_url}/quarters/{return_on.year}-Q{quarter}/financial-closing"
    ready = await api.get(closing + "-readiness", params={"automatic_evidence": True})
    assert ready.status_code == 200 and ready.json()["status"] == "ready", ready.text
    closing_command = {
        "request_key": str(uuid4()), "expected_basis_digest": ready.json()["basis_digest"], "automatic_evidence": True,
    }
    closed = await api.post(closing + "-confirm", json=closing_command)
    assert closed.status_code == 201, closed.text
    archive_path = f"{closing}-history/{closed.json()['receipt_id']}/report"
    archive = await api.get(archive_path)
    assert archive.status_code == 200, archive.text
    report = archive.json()["report"]
    assert report["balance"]["difference"] == "0.00"
    payouts = [line for line in report["cash_movements"] if line["entry_id"] in payout_entries]
    assert {line["entry_id"] for line in payouts} == set(payout_entries)
    assert sorted((line["side"], line["amount"]) for line in payouts) == [
        ("credit", "100.00"), ("credit", "120.00"), ("credit", "80.00"),
    ]
    assert report["cashflow"]["closing"] == "600.00"
    replayed_close = await api.post(closing + "-confirm", json=closing_command)
    assert replayed_close.status_code == 201 and replayed_close.json() == closed.json(), replayed_close.text
    read_again = await api.get(archive_path)
    assert read_again.status_code == 200 and read_again.json() == archive.json(), read_again.text


@pytest.mark.parametrize("accounting_pg_revision", ["0386"], indirect=True)
async def test_nightly_cost_review_recovers_missed_shipment_after_serialization_abort(
    issuance_pg, monkeypatch,  # noqa: F811
):
    import asyncio
    from datetime import time

    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    from core.domain.models import OutboxEvent
    from core.services.eventbus import OutboxEventBus
    from modules.accounting import cost_review_schedule
    from modules.accounting.models import Audit

    api, factory = issuance_pg
    core = api._transport.app.state.core
    core.services.db.session_factory = factory
    scheduled = time(23, 59)
    due_at = datetime(2026, 9, 30, 23, 59, tzinfo=cost_review_schedule.MINSK)
    clock = due_at - timedelta(minutes=1)
    monkeypatch.setattr(cost_review_schedule, "_now", lambda: clock)

    arrival = date(2026, 9, 2)
    world = await _world(api, factory, mode="wms", accountant=True, arrival_date=arrival.isoformat())
    org = world["ids"]["org"]
    _actor(api, world, "wms")
    invoice = await _issued_snapshot(factory, world)
    core.config = core.config.model_copy(update={
        "seller_name": invoice["seller"]["name"], "seller_unp": invoice["seller"]["unp"],
    })
    contract_code = f"nightly-shipment-{uuid4().hex[:8]}"
    async with factory.begin() as session:
        session.add(ContractTemplate(
            code=contract_code, name="Synthetic nightly shipment contract",
            body="<p>{{number}}</p><p>{{total}}</p>",
        ))
        deal = await session.get(Deal, world["ids"]["deal"])
        deal.counterparty_id = invoice["buyer"]["counterparty_id"]

    contract = await api.post(f"/sales/deals/{world['ids']['deal']}/contract", json={
        "template_code": contract_code,
    })
    assert contract.status_code == 201, contract.text
    approved = await api.post(f"/sales/documents/{contract.json()['id']}/decide", json={"approved": True})
    assert approved.status_code == 200, approved.text
    package = await api.post(f"/sales/deals/{world['ids']['deal']}/send-package", json={
        "invoice_id": world["document_id"], "contract_id": contract.json()["id"],
    })
    assert package.status_code == 200 and not package.json()["sent"], package.text

    await seed_shipment_accounts(factory, org)
    policy_id = await _q3_policy(api, factory, org, auto_shipments=True, inventory_method="fifo")
    await _post_receipt_lot_costs(api, factory, org, policy_id, [world], on=arrival)
    endpoint, issue = await _one_native_partial(api, world)
    issued = await api.post(endpoint, json={**issue, "operation_date": "2026-09-30"})
    assert issued.status_code == 201, issued.text
    act = issued.json()
    source = f"wms:physical-shipment:{org}:{act['source_key']}"

    # A worker with no subscribers records delivery while the accounting handler is unavailable.
    assert await OutboxEventBus().relay_pending(
        factory, core.services, event_types=(shipment_auto_post.EVENT_TYPE,),
    ) == 1
    async with factory() as session:
        original_event, = (await session.execute(select(OutboxEvent.id, OutboxEvent.processed_at).where(
            OutboxEvent.event_type == shipment_auto_post.EVENT_TYPE,
            OutboxEvent.payload["source_key"].as_string() == act["source_key"],
        ))).all()
        assert original_event.processed_at is not None
        assert await session.scalar(select(func.count(ShipmentAccountingReceipt.id)).where(
            ShipmentAccountingReceipt.organization_id == org, ShipmentAccountingReceipt.source == source,
        )) == 0
        assert await session.scalar(select(func.count(Entry.id)).where(
            Entry.organization_id == org, Entry.source == source, Entry.operation == "inventory_sale",
        )) == 0

    async def tick():
        async with factory.begin() as session:
            await cost_review_schedule.tick(session, core.services, scheduled_time=scheduled)

    await tick()
    async with factory() as session:
        assert not (await session.scalars(select(Audit.id).where(
            Audit.organization_id == org, Audit.actor == cost_review_schedule.ACTOR,
            Audit.action.in_((cost_review_schedule.ACTION, cost_review_schedule.FAILED_ACTION)),
        ))).all()

    review = cost_review_schedule._review
    queued_before_abort = False

    async def abort_after_queuing_recovery(session, services, org_id, day):
        nonlocal queued_before_abort
        result = await review(session, services, org_id, day)
        [pending] = result["pending"]
        assert (pending["act_id"], pending["state"]) == (act["act_id"], "queued_missed_posting")
        await session.flush()
        assert await session.scalar(select(func.count(OutboxEvent.id)).where(
            OutboxEvent.event_type == shipment_auto_post.EVENT_TYPE,
            OutboxEvent.payload["source_key"].as_string() == act["source_key"],
        )) == 2
        queued_before_abort = True
        await session.execute(text(
            "DO $$ BEGIN RAISE EXCEPTION 'Synthetic serialization failure' USING ERRCODE = '40001'; END $$"
        ))

    clock = due_at + timedelta(seconds=20)
    with monkeypatch.context() as fault:
        fault.setattr(cost_review_schedule, "_review", abort_after_queuing_recovery)
        with pytest.raises(DBAPIError) as aborted:
            await tick()
        assert aborted.value.orig.sqlstate == "40001"
    assert queued_before_abort

    async with factory() as session:
        events = (await session.execute(select(OutboxEvent.id, OutboxEvent.processed_at).where(
            OutboxEvent.event_type == shipment_auto_post.EVENT_TYPE,
            OutboxEvent.payload["source_key"].as_string() == act["source_key"],
        ).order_by(OutboxEvent.id))).all()
        assert events == [original_event]
        assert not (await session.scalars(select(ShipmentAccountingReceipt.id).where(
            ShipmentAccountingReceipt.organization_id == org, ShipmentAccountingReceipt.source == source,
        ))).all()
        assert not (await session.scalars(select(Entry.id).where(
            Entry.organization_id == org, Entry.source == source, Entry.operation == "inventory_sale",
        ))).all()
        failure, = (await session.scalars(select(Audit.detail).where(
            Audit.organization_id == org, Audit.actor == cost_review_schedule.ACTOR,
            Audit.action == cost_review_schedule.FAILED_ACTION,
        ))).all()
        assert failure["scheduled_at"] == due_at.isoformat()
        assert failure["day"] == "2026-09-30" and failure["failed_at"] == clock.isoformat()
        assert failure["retry_after"] == cost_review_schedule._retry_clock(clock + timedelta(minutes=1))

    clock += timedelta(seconds=59)
    await tick()
    async with factory() as session:
        assert await session.scalar(select(func.count(Audit.id)).where(
            Audit.organization_id == org, Audit.actor == cost_review_schedule.ACTOR,
            Audit.action == cost_review_schedule.ACTION,
        )) == 0
        assert (await session.scalars(select(Audit.detail).where(
            Audit.organization_id == org, Audit.actor == cost_review_schedule.ACTOR,
            Audit.action == cost_review_schedule.FAILED_ACTION,
        ))).one() == failure

    clock += timedelta(seconds=1)
    await asyncio.gather(tick(), tick())
    async with factory() as session:
        complete, = (await session.scalars(select(Audit.detail).where(
            Audit.organization_id == org, Audit.actor == cost_review_schedule.ACTOR,
            Audit.action == cost_review_schedule.ACTION,
        ))).all()
        assert complete["day"] == "2026-09-30" and complete["scheduled_at"] == due_at.isoformat()
        assert complete["completed_at"] == clock.isoformat()
        pending, = complete["pending"]
        assert (pending["act_id"], pending["source_key"], pending["document_id"], pending["operation_date"],
                pending["state"]) == (
            act["act_id"], act["source_key"], world["document_id"], "2026-09-30", "queued_missed_posting",
        )
        assert await session.scalar(select(func.count(Audit.id)).where(
            Audit.organization_id == org, Audit.actor == cost_review_schedule.ACTOR,
            Audit.action == cost_review_schedule.ACTION,
        )) == 1
        assert await session.scalar(select(func.count(Audit.id)).where(
            Audit.organization_id == org, Audit.actor == cost_review_schedule.ACTOR,
            Audit.action == cost_review_schedule.FAILED_ACTION,
        )) == 1
        events = (await session.execute(select(OutboxEvent.id, OutboxEvent.processed_at, OutboxEvent.payload).where(
            OutboxEvent.event_type == shipment_auto_post.EVENT_TYPE,
            OutboxEvent.payload["source_key"].as_string() == act["source_key"],
        ).order_by(OutboxEvent.id))).all()
        assert len(events) == 2 and events[0][:2] == original_event
        assert events[1].processed_at is None
        assert events[1].payload == {
            "organization_id": org, "act_id": act["act_id"], "document_id": world["document_id"],
            "source_key": act["source_key"], "digest": act["digest"],
        }
        assert await session.scalar(select(func.count(ShipmentAccountingReceipt.id)).where(
            ShipmentAccountingReceipt.organization_id == org, ShipmentAccountingReceipt.source == source,
        )) == 0

    assert await core.event_bus.relay_pending(
        factory, core.services, event_types=(shipment_auto_post.EVENT_TYPE,),
    ) == 1
    assert await core.event_bus.relay_pending(
        factory, core.services, event_types=(shipment_auto_post.EVENT_TYPE,),
    ) == 0
    async with factory() as session:
        receipt, = (await session.scalars(select(ShipmentAccountingReceipt).where(
            ShipmentAccountingReceipt.organization_id == org, ShipmentAccountingReceipt.source == source,
        ))).all()
        assert receipt.actor == shipment_auto_post.ACTOR and receipt.act_digest == act["digest"]
        assert receipt.command["recognition_basis"] == f"sales:package:{package.json()['package_id']}"
        assert sum(Decimal(row["issue_cost_byn"]) for row in receipt.snapshot["costs"]) == Decimal("40.00")
        assert await session.scalar(select(func.count(Entry.id)).where(
            Entry.organization_id == org, Entry.source == receipt.source, Entry.operation == "inventory_sale",
        )) == 1
        assert await session.scalar(select(func.count(OutboxEvent.id)).where(
            OutboxEvent.event_type == shipment_auto_post.EVENT_TYPE,
            OutboxEvent.payload["source_key"].as_string() == act["source_key"],
        )) == 2


async def test_posted_receipt_wakes_only_its_held_shipment_and_replays_same_entry(issuance_pg):  # noqa: F811
    from core.domain.models import OutboxEvent
    from modules.accounting.models import Audit

    api, factory = issuance_pg
    core = api._transport.app.state.core
    core.services.db.session_factory = factory
    arrival = date(2026, 9, 2)
    world = await _world(api, factory, mode="wms", accountant=True, arrival_date=arrival.isoformat())
    org = world["ids"]["org"]
    _actor(api, world, "wms")
    invoice = await _issued_snapshot(factory, world)
    core.config = core.config.model_copy(update={
        "seller_name": invoice["seller"]["name"], "seller_unp": invoice["seller"]["unp"],
    })
    contract_code = f"receipt-recovery-{uuid4().hex[:8]}"
    async with factory.begin() as session:
        session.add(ContractTemplate(
            code=contract_code, name="Synthetic receipt recovery contract",
            body="<p>{{number}}</p><p>{{total}}</p>",
        ))
        deal = await session.get(Deal, world["ids"]["deal"])
        deal.counterparty_id = invoice["buyer"]["counterparty_id"]

    contract = await api.post(f"/sales/deals/{world['ids']['deal']}/contract", json={
        "template_code": contract_code,
    })
    assert contract.status_code == 201, contract.text
    approved = await api.post(f"/sales/documents/{contract.json()['id']}/decide", json={"approved": True})
    assert approved.status_code == 200, approved.text
    package = await api.post(f"/sales/deals/{world['ids']['deal']}/send-package", json={
        "invoice_id": world["document_id"], "contract_id": contract.json()["id"],
    })
    assert package.status_code == 200 and not package.json()["sent"], package.text

    await seed_shipment_accounts(factory, org)
    policy_id = await _q3_policy(api, factory, org, auto_shipments=True, inventory_method="specific")
    # Keep the received stock source unvalued until after the shipment event creates its hold.
    endpoint, issue = await _one_native_partial(api, world)
    issued = await api.post(endpoint, json={**issue, "operation_date": "2026-09-30"})
    assert issued.status_code == 201, issued.text
    act = issued.json()
    source = f"wms:physical-shipment:{org}:{act['source_key']}"

    assert await core.event_bus.relay_pending(
        factory, core.services, event_types=(shipment_auto_post.EVENT_TYPE,),
    ) == 1
    async with factory() as session:
        original_event, = (await session.execute(select(
            OutboxEvent.id, OutboxEvent.processed_at, OutboxEvent.payload,
        ).where(
            OutboxEvent.event_type == shipment_auto_post.EVENT_TYPE,
            OutboxEvent.payload["source_key"].as_string() == act["source_key"],
        ))).all()
        hold, = (await session.scalars(select(Audit).where(
            Audit.organization_id == org, Audit.actor == shipment_auto_post.ACTOR,
            Audit.action == "shipment_auto_held", Audit.detail["source"].as_string() == source,
        ).order_by(Audit.id.desc()))).all()
        assert original_event.processed_at is not None
        assert hold.detail["origin_event_id"] == original_event.id
        assert (hold.detail["code"], hold.detail["purchase_id"], hold.detail["purchase_version"]) == (
            "purchase_not_posted", world["origin"]["purchase_document_id"], 1,
        )
        assert await session.scalar(select(func.count(ShipmentAccountingReceipt.id)).where(
            ShipmentAccountingReceipt.organization_id == org, ShipmentAccountingReceipt.source == source,
        )) == 0
        assert await session.scalar(select(func.count(Entry.id)).where(
            Entry.organization_id == org, Entry.source == source, Entry.operation == "inventory_sale",
        )) == 0

    async with factory() as session:
        unrelated_origin = await _accepted_origin(
            api, session, world["ids"], "5.00", arrival_date=arrival.isoformat(), net_amount="50.00",
        )
    unrelated_world = {**world, "origin": unrelated_origin, "receipt_quantity": "5.00"}
    await _post_receipt_lot_costs(api, factory, org, policy_id, [unrelated_world], on=arrival)
    unrelated_source = f"procurement:receipt:{unrelated_origin['purchase_document_id']}"
    unrelated_relayed = await core.event_bus.relay_pending(
        factory, core.services, event_types=(shipment_auto_post.ENTRY_EVENT,),
    )
    assert unrelated_relayed >= 1
    async with factory() as session:
        unrelated_entry, = (await session.scalars(select(Entry).where(
            Entry.organization_id == org, Entry.source == unrelated_source,
            Entry.operation == "inventory_purchase",
        ))).all()
        unrelated_event, = (await session.scalars(select(OutboxEvent).where(
            OutboxEvent.event_type == shipment_auto_post.ENTRY_EVENT,
            OutboxEvent.payload["source"].as_string() == unrelated_source,
        ))).all()
        assert unrelated_event.processed_at is not None
        assert unrelated_event.payload == {
            "organization_id": org, "entry_id": unrelated_entry.id, "source": unrelated_source,
            "source_version": unrelated_entry.source_version, "digest": unrelated_entry.digest,
        }
        assert not (await session.scalars(select(OutboxEvent.id).where(
            OutboxEvent.event_type == shipment_auto_post.RETRY_EVENT,
            OutboxEvent.processed_at.is_(None), OutboxEvent.payload["hold_id"].as_integer() == hold.id,
        ))).all()
        assert await session.scalar(select(func.count(ShipmentAccountingReceipt.id)).where(
            ShipmentAccountingReceipt.organization_id == org, ShipmentAccountingReceipt.source == source,
        )) == 0
        assert await session.scalar(select(func.count(Entry.id)).where(
            Entry.organization_id == org, Entry.source == source, Entry.operation == "inventory_sale",
        )) == 0
        latest_hold, = (await session.scalars(select(Audit).where(
            Audit.organization_id == org, Audit.actor == shipment_auto_post.ACTOR,
            Audit.action == "shipment_auto_held", Audit.detail["source"].as_string() == source,
        ).order_by(Audit.id.desc()))).all()
        assert latest_hold.id == hold.id

    await _post_receipt_lot_costs(api, factory, org, policy_id, [world], on=arrival)
    target_receipt_source = f"procurement:receipt:{world['origin']['purchase_document_id']}"
    assert await core.event_bus.relay_pending(
        factory, core.services, event_types=(shipment_auto_post.ENTRY_EVENT,),
    ) >= 1
    async with factory() as session:
        target_receipt_entry, = (await session.scalars(select(Entry).where(
            Entry.organization_id == org, Entry.source == target_receipt_source,
            Entry.operation == "inventory_purchase",
        ))).all()
        target_receipt_event, = (await session.scalars(select(OutboxEvent).where(
            OutboxEvent.event_type == shipment_auto_post.ENTRY_EVENT,
            OutboxEvent.payload["source"].as_string() == target_receipt_source,
        ))).all()
        assert target_receipt_event.processed_at is not None
        assert target_receipt_event.payload == {
            "organization_id": org, "entry_id": target_receipt_entry.id, "source": target_receipt_source,
            "source_version": target_receipt_entry.source_version, "digest": target_receipt_entry.digest,
        }

    assert await core.event_bus.relay_pending(
        factory, core.services, event_types=(shipment_auto_post.RETRY_EVENT,),
    ) == 1
    async with factory() as session:
        receipt, = (await session.scalars(select(ShipmentAccountingReceipt).where(
            ShipmentAccountingReceipt.organization_id == org, ShipmentAccountingReceipt.source == source,
        ))).all()
        auto_post, = (await session.scalars(select(Audit).where(
            Audit.organization_id == org, Audit.actor == shipment_auto_post.ACTOR,
            Audit.action == "shipment_auto_posted", Audit.detail["source"].as_string() == source,
        ))).all()
        sale_entries = (await session.scalars(select(Entry).where(
            Entry.organization_id == org, Entry.source == source, Entry.operation == "inventory_sale",
        ).order_by(Entry.id))).all()
        retry_events = (await session.scalars(select(OutboxEvent).where(
            OutboxEvent.event_type == shipment_auto_post.RETRY_EVENT,
            OutboxEvent.payload["hold_id"].as_integer() == hold.id,
        ))).all()
        assert receipt.actor == shipment_auto_post.ACTOR and receipt.act_digest == act["digest"]
        assert auto_post.detail["entry_id"] == receipt.anchor_entry_id
        assert sum(Decimal(row["issue_cost_byn"]) for row in receipt.snapshot["costs"]) == Decimal("40.00")
        assert len(sale_entries) == 1 and sale_entries[0].id == receipt.anchor_entry_id
        assert len(retry_events) == 1 and retry_events[0].processed_at is not None
        assert retry_events[0].payload == {
            "hold_id": hold.id, "dependency_event_id": target_receipt_event.id,
        }
        entry_ids = [page["entry_id"] for page in receipt.snapshot["pages"]]
        anchor_entry_id = receipt.anchor_entry_id
        receipt_id = receipt.id

    async with factory() as session:
        duplicate_event = OutboxEvent(
            event_type=shipment_auto_post.EVENT_TYPE, version=1, payload=original_event.payload,
        )
        session.add(duplicate_event)
        await session.commit()
        duplicate_event_id = duplicate_event.id
    assert await core.event_bus.relay_pending(
        factory, core.services, event_types=(shipment_auto_post.EVENT_TYPE,),
    ) == 1
    async with factory() as session:
        original_replay, = (await session.scalars(select(OutboxEvent).where(
            OutboxEvent.id == duplicate_event_id,
        ))).all()
        stored_origin, = (await session.scalars(select(OutboxEvent).where(
            OutboxEvent.id == original_event.id,
        ))).all()
        replayed_receipt, = (await session.scalars(select(ShipmentAccountingReceipt).where(
            ShipmentAccountingReceipt.organization_id == org, ShipmentAccountingReceipt.source == source,
        ))).all()
        assert original_replay.processed_at is not None and original_replay.payload == original_event.payload
        assert stored_origin.processed_at == original_event.processed_at
        assert replayed_receipt.id == receipt_id and replayed_receipt.anchor_entry_id == anchor_entry_id
        assert await session.scalar(select(func.count(ShipmentAccountingReceipt.id)).where(
            ShipmentAccountingReceipt.organization_id == org, ShipmentAccountingReceipt.source == source,
        )) == 1
        replayed_entries = (await session.scalars(select(Entry.id).where(
            Entry.organization_id == org, Entry.source == source, Entry.operation == "inventory_sale",
        ).order_by(Entry.id))).all()
        assert replayed_entries == entry_ids
