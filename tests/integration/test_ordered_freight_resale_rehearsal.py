"""Exercise the accepted 0378 freight-after-resale-return path on current head."""

import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select, text

from core.domain.models import Counterparty, Sku
from core.services.auth import CurrentUser
from modules.accounting import inventory_cost, shipment_auto_post
from modules.accounting.models import AccessGrant, Entry, Line, ShipmentAccountingReceipt
from modules.accounting.schemas import InventoryLotQuery
from modules.accounting.shipment_return_posting import (
    ShipmentReturnAccountingLine,
    ShipmentReturnAccountingReceipt,
    returns_linked_to_expense,
)
from modules.procurement.models import Supplier
from modules.procurement.supplier_contracts import SupplierContract
from modules.sales.accounting_ownership import DealOwnership
from modules.sales.client_document_register import DealClientBinding, preview_snapshot
from modules.sales.models import ContractTemplate, Deal, DealItem
from modules.wms.models import ReceiptLine, StockMovement, WarehouseDirectory
from modules.wms.primary_receipts import PrimaryReceiptCommand, create_from_primary
from tests.accounting.test_postgres import pg_factory  # noqa: F401
from tests.integration._invoice_issue_quarter import (
    _accepted_origin,
    _actor,
    _issued_snapshot,
    _one_native_partial,
    _post_receipt_lot_costs,
    _preview,
    _q3_policy,
    _slice,
    _world,
    seed_shipment_accounts,
)
from tests.integration.test_invoice_issuance_postgres import issuance_pg  # noqa: F401
from tests.integration.test_invoice_return_postgres import (
    _admit_verified_return,
    _r998_post_return,
    _r998_receive_return,
    _r998_return_baseline,
)
from tests.test_invoice_issuance import command as issue_invoice_command
from tests.test_invoice_issuance import create as issue_invoice


async def _register_ordered_carrier_expenses(api, factory, world, posting_date, *, amounts=("0.03", "0.03")):
    from modules.accounting.additional_expense_auto_post import REGISTRATION_EVENT
    from tests.accounting.test_additional_expense_sources import expense

    org = world["ids"]["org"]
    carrier = f"Synthetic R711 carrier {uuid4().hex[:8]}"
    contract_number = f"R711-{uuid4().hex[:8]}"
    async with factory.begin() as session:
        party = Counterparty(name=carrier, unp=str(600_000_000 + int(uuid4().hex[:7], 16) % 300_000_000))
        session.add(party)
        await session.flush()
        supplier = Supplier(counterparty_id=party.id, name=carrier, unp=party.unp, status="active")
        session.add(supplier)
        await session.flush()
        contract = SupplierContract(
            organization_id=org,
            supplier_id=supplier.id,
            number=contract_number,
            title="Synthetic physical delivery",
            signed_on=posting_date,
            evidence="Synthetic R711 freight fixture",
            created_by="issuer",
        )
        session.add(contract)
        await session.flush()
        registration = {"supplier_id": supplier.id, "supplier_unp": supplier.unp, "contract_id": contract.id}

    target = {
        "receipt_id": world["origin"]["purchase_document_id"],
        "version": 1,
        "line_number": 1,
    }
    principal = _actor(api, world, "wms")
    root = f"/procurement/organizations/{org}/additional-expenses"
    core = api._transport.app.state.core
    posted = []
    for index, amount in enumerate(amounts):
        document = expense(
            invoice_reference=f"R711-DELIVERY-{index + 1}-{uuid4().hex[:6]}",
            document_date=posting_date.isoformat(),
            operation_date=posting_date.isoformat(),
            amount=amount,
            expense_scope="itemized_inventory",
            receipt_lines=[target],
            registration=registration,
            supplier=carrier,
            contract=contract_number,
            expense_lines=[{
                "line_number": 1,
                "description": "Доставка",
                "evidence": "Synthetic carrier document",
                "net_amount": amount,
                "input_vat": "0.00",
                "inventory_allocation": {"basis": "quantity", "targets": [target]},
            }],
        )
        command = {"key": f"r711-carrier-{uuid4()}", "document": document}
        saved = await api.post(root, headers={"X-Expected-Principal": principal}, json=command)
        assert saved.status_code == 201, saved.text
        assert await core.event_bus.relay_pending(
            factory, core.services, event_types=[REGISTRATION_EVENT],
        ) == 1
        status = await api.get(f"{root}/{saved.json()['id']}")
        assert status.status_code == 200 and status.json()["automation"]["state"] == "posted", status.text
        replay = await api.post(root, headers={"X-Expected-Principal": principal}, json=command)
        assert replay.status_code == 201 and replay.json()["id"] == saved.json()["id"], replay.text
        assert await core.event_bus.relay_pending(factory, core.services, event_types=[REGISTRATION_EVENT]) == 0
        posted.append(status.json())
    return posted


async def _position(api, org, entry_id, on):
    response = await api.get(
        f"/accounting/organizations/{org}/entries/{entry_id}/additional-expense-source",
        params={"position_on": on},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _admit_return(api, world, org, act, receipt):
    _actor(api, world, "wms")
    path = f"/wms/organizations/{org}/shipments/{act['source_key']}/return-intakes/{receipt['intake_request_key']}/admission"
    command = {
        "request_key": str(uuid4()),
        "warehouse_id": receipt["lines"][0]["warehouse_id"],
        "expected_state": "quality_final",
        "expected_quality_digest": receipt["quality_digest"],
        "expected_accounting_digest": receipt["digest"],
    }
    admitted = await api.post(path, json=command)
    assert admitted.status_code == 201, admitted.text
    replay = await api.post(path, json=command)
    assert replay.status_code == 201 and replay.json()["admission"] == admitted.json()["admission"], replay.text
    return admitted.json()["admission"]["lines"]


async def _resell_returned_unit(api, factory, world, admitted, on, contract_code):
    _actor(api, world, "wms")
    org = world["ids"]["org"]
    async with factory.begin() as session:
        warehouse = await session.get(WarehouseDirectory, admitted["warehouse_id"])
        sku = await session.get(Sku, world["ids"]["sku"])
        assert warehouse is not None and sku is not None
        suffix = uuid4().hex[:8]
        buyer = Counterparty(
            name=f"Synthetic R711 second buyer {suffix}",
            unp=str(600_000_000 + int(suffix, 16) % 300_000_000),
            requisites={"address": "Synthetic resale buyer"},
        )
        session.add(buyer)
        await session.flush()
        deal = Deal(
            number=f"R711-RESALE-{suffix}", title="Synthetic resale of returned stock",
            counterparty=buyer.name, counterparty_id=buyer.id,
        )
        session.add(deal)
        await session.flush()
        item = DealItem(deal_id=deal.id, sku_id=sku.id, qty=Decimal("1.00"))
        session.add(item)
        await session.flush()
        session.add(DealOwnership(
            deal_id=deal.id, organization_id=org, snapshot={},
            evidence="Exact ownership for the returned-stock resale", actor="issuer",
        ))
        await session.flush()
        session.add(DealClientBinding(
            deal_id=deal.id, organization_id=org, counterparty_id=buyer.id,
            snapshot=await preview_snapshot(session, org, deal, buyer.id),
            evidence="Exact buyer binding for the returned-stock resale", actor="issuer",
        ))
        resale_ids = {**world["ids"], "deal": deal.id, "item": item.id, "buyer": buyer.id}

    base = {
        "organization_id": org,
        "currency": "BYN",
        "document_date": on.isoformat(),
        "valid_until": on.isoformat(),
        "pricing": [{"item_id": resale_ids["item"], "unit_price_net": "0.02", "vat_rate": "0.00"}],
        "pricing_evidence": "Synthetic price for the exact returned unit",
    }
    body, _ = await issue_invoice_command(api, resale_ids, base, key=f"r711-resale-{uuid4()}")
    body["allocations"] = [{
        "line_no": 1,
        "warehouse": admitted["warehouse"],
        "qty": "1.00",
        "origin_slices": [{
            "source_movement_id": admitted["source_movement_id"],
            "receipt_line_id": admitted["receipt_line_id"],
            "qty": "1.00",
        }],
    }]
    issued = await issue_invoice(api, resale_ids, body)
    assert issued.status_code == 201, issued.text
    document = issued.json()["document"]
    contract = await api.post(f"/sales/deals/{resale_ids['deal']}/contract", json={
        "template_code": contract_code, "contract_date": on.isoformat(),
    })
    assert contract.status_code == 201, contract.text
    decided = await api.post(f"/sales/documents/{contract.json()['id']}/decide", json={"approved": True})
    assert decided.status_code == 200, decided.text
    packaged = await api.post(f"/sales/deals/{resale_ids['deal']}/send-package", json={
        "invoice_id": document["id"], "contract_id": contract.json()["id"],
    })
    assert packaged.status_code == 200 and not packaged.json()["sent"], packaged.text

    resale_world = {
        "ids": resale_ids,
        "document_id": document["id"],
        "identity": {
            "expected_version": document["version"],
            "expected_content_sha256": issued.json()["content_sha256"],
        },
        "accountant_username": world["accountant_username"],
        "legacy_parent": False,
    }
    endpoint, shipment = await _one_native_partial(api, resale_world, quantity="1.00")
    shipment["operation_date"] = on.isoformat()
    assert shipment["lines"][0]["origin_slices"] == [{
        "source_movement_id": admitted["source_movement_id"],
        "receipt_line_id": admitted["receipt_line_id"],
        "qty": "1.00",
    }]
    posted = await api.post(endpoint, json=shipment)
    assert posted.status_code == 201, posted.text
    replay = await api.post(endpoint, json=shipment)
    assert replay.status_code == 201 and replay.json() == posted.json(), replay.text
    core = api._transport.app.state.core
    assert await core.event_bus.relay_pending(factory, core.services, event_types=[shipment_auto_post.EVENT_TYPE]) == 1
    return resale_world, posted.json()


@pytest.mark.asyncio
async def test_freight_after_native_weighted_issue_posts_to_sold_and_remaining_inventory(issuance_pg):  # noqa: F811
    import runpy

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy.exc import DBAPIError

    api, factory = issuance_pg
    core = api._transport.app.state.core
    first_day, second_day = date(2026, 9, 1), date(2026, 9, 2)
    world = await _world(api, factory, mode="wms", accountant=True,
                         arrival_date=second_day.isoformat(), purchase_net_amount="200.00")
    org = world["ids"]["org"]
    _actor(api, world, "wms")
    invoice = await _issued_snapshot(factory, world)
    core.config = core.config.model_copy(update={
        "seller_name": invoice["seller"]["name"], "seller_unp": invoice["seller"]["unp"],
    })
    async with factory() as session:
        first_origin = await _accepted_origin(
            api, session, world["ids"], "10.00", arrival_date=first_day.isoformat(), net_amount="100.00",
            source_dates=(first_day.isoformat(), first_day.isoformat()),
        )
        session.add(ContractTemplate(
            code="weighted-freight", name="Weighted freight shipment contract", body="<p>{{number}}</p><p>{{total}}</p>",
        ))
        await session.commit()
    deal = f"/sales/deals/{world['ids']['deal']}"
    linked = await api.patch(deal, json={"counterparty_id": invoice["buyer"]["counterparty_id"]})
    assert linked.status_code == 200, linked.text
    contract = await api.post(deal + "/contract", json={"template_code": "weighted-freight"})
    assert contract.status_code == 201, contract.text
    contract_id = contract.json()["id"]
    approved = await api.post(f"/sales/documents/{contract_id}/decide", json={"approved": True})
    assert approved.status_code == 200, approved.text
    package = await api.post(deal + "/send-package", json={"invoice_id": world["document_id"], "contract_id": contract_id})
    assert package.status_code == 200 and not package.json()["sent"], package.text

    await seed_shipment_accounts(factory, org)
    policy_id = await _q3_policy(
        api, factory, org, auto_shipments=True, late_transport=True, auto_expenses=True,
        inventory_method="weighted_average",
    )
    await _post_receipt_lot_costs(api, factory, org, policy_id, [{**world, "origin": first_origin}], on=first_day)
    [later_lot] = (await _post_receipt_lot_costs(api, factory, org, policy_id, [world], on=second_day)).values()

    endpoint, issue = await _one_native_partial(api, world)
    issue["operation_date"] = "2026-09-03"
    issued = await api.post(endpoint, json=issue)
    assert issued.status_code == 201, issued.text
    assert await core.event_bus.relay_pending(factory, core.services, event_types=[shipment_auto_post.EVENT_TYPE]) == 1
    async with factory() as session:
        shipment, = (await session.scalars(select(ShipmentAccountingReceipt).where(
            ShipmentAccountingReceipt.organization_id == org, ShipmentAccountingReceipt.act_digest == issued.json()["digest"],
        ))).all()
        [cost] = shipment.snapshot["costs"]
        assert (cost["issue_cost_byn"], cost["inventory_dimensions"]["lot"]) == ("60.00", later_lot)

    [expense] = await _register_ordered_carrier_expenses(api, factory, world, date(2026, 9, 4), amounts=("100.00",))
    async with factory() as session:
        booked = (await session.scalars(select(Line).join(Entry, Entry.id == Line.entry_id).where(
            Entry.organization_id == org, Entry.source == f"procurement:additional-expense:{expense['id']}",
            Entry.operation == "inventory_late_cost",
        ))).all()
        sold = [line for line in booked if line.account_code.startswith("90.4")]
        stock = [line for line in booked if line.account_code.startswith("41")]
        payable = [line for line in booked if line.account_code.startswith("60")]
        assert len(sold) == len(payable) == 1 and len(stock) == 2
        assert (sold[0].side, sold[0].amount, payable[0].side, payable[0].amount) == (
            "debit", Decimal("20.00"), "credit", Decimal("100.00"),
        )
        assert {line.amount for line in stock} == {Decimal("50.00"), Decimal("30.00")}
        assert all(line.side == "debit" and line.quantity is None for line in sold + stock)
        assert len({line.entry_id for line in booked}) == 1
        freight_entry_id = sold[0].entry_id

    report = await api.get(f"/accounting/organizations/{org}/reports/shipment-profit", params={
        "start": "2026-09-03", "end": "2026-09-04", "deal_id": world["ids"]["deal"], "include_late_costs": True,
    })
    assert report.status_code == 200, report.text
    [original_sale] = report.json()["rows"]
    assert original_sale["with_late_costs"]["late_cost_byn"] == "20.00"
    assert original_sale["with_late_costs"]["cogs_byn"] == "80.00"
    return_date = datetime.now(ZoneInfo("Europe/Minsk")).date()
    accounting_root = f"/accounting/organizations/{org}/shipments/{issued.json()['source_key']}"
    return_basis = await api.get(accounting_root + "/return-basis", params={"cost_as_of": return_date.isoformat()})
    assert return_basis.status_code == 200, return_basis.text
    [basis_line] = return_basis.json()["lines"]
    assert sum(Decimal(row["shipped_quantity"]) for row in basis_line["lots"]) == Decimal("4.00")

    return_context = {
        "api": api,
        "factory": factory,
        "world": world,
        "org": org,
        "today": return_date,
        "policy_id": policy_id,
        "acts": [issued.json()],
        **await _r998_return_baseline(api, factory, world, issued.json(), return_date),
    }
    prepared_return = await _r998_receive_return(return_context, "1.00")
    return_plan, return_receipt = await _r998_post_return(return_context, prepared_return)
    [returned_line] = return_receipt["lines"]
    assert (
        returned_line["original_cogs_byn"],
        returned_line["late_cogs_byn"],
        returned_line["restored_cost_byn"],
    ) == ("15.00", "5.00", "20.00")
    assert return_plan["totals"]["restored_cost_byn"] == "20.00"

    admission = await _admit_verified_return(return_context, prepared_return, return_receipt)
    [admission_line] = admission["lines"]
    assert (admission_line["accounting_line_id"], admission_line["quantity"]) == (
        returned_line["accounting_line_id"], "1.00",
    )
    async with factory() as session:
        return_records = (await session.scalars(select(ShipmentReturnAccountingReceipt).where(
            ShipmentReturnAccountingReceipt.organization_id == org,
            ShipmentReturnAccountingReceipt.source_key == issued.json()["source_key"],
        ))).all()
        assert len(return_records) == 1
        [saved_return_line] = return_records[0].snapshot["return_lines"]
        assert (
            saved_return_line["original_cogs_byn"],
            saved_return_line["late_cogs_byn"],
            saved_return_line["restored_cost_byn"],
        ) == ("15.00", "5.00", "20.00")
        admission_count = await session.scalar(text("""
            SELECT count(*) FROM wms.shipment_return_stock_admission_line
            WHERE organization_id=:org AND receipt_line_id=:receipt_line_id AND source_movement_id=:movement_id
        """), {
            "org": org,
            "receipt_line_id": admission_line["receipt_line_id"],
            "movement_id": admission_line["source_movement_id"],
        })
        assert admission_count == 1
        links = await returns_linked_to_expense(session, org, freight_entry_id)
        assert {row["quality_line_id"]: row["expense_amount_byn"] for row in links} == {
            returned_line["quality_line_id"]: "5.00",
        }

    endpoint, next_issue = await _one_native_partial(api, world, "2.00")
    next_issue["operation_date"] = return_date.isoformat()
    next_act = await api.post(endpoint, json=next_issue)
    assert next_act.status_code == 201, next_act.text
    repeat_act = await api.post(endpoint, json=next_issue)
    assert repeat_act.status_code == 201 and repeat_act.json() == next_act.json(), repeat_act.text
    assert await core.event_bus.relay_pending(factory, core.services, event_types=[shipment_auto_post.EVENT_TYPE]) == 1
    async with factory() as session:
        after_freight, = (await session.scalars(select(ShipmentAccountingReceipt).where(
            ShipmentAccountingReceipt.organization_id == org,
            ShipmentAccountingReceipt.act_digest == next_act.json()["digest"],
        ))).all()
        [cost] = after_freight.snapshot["costs"]
        assert (Decimal(cost["book_quantity"]), Decimal(cost["book_value_byn"]), cost["issue_cost_byn"]) == (
            Decimal(17), Decimal(340), "40.00",
        )
        migration = runpy.run_path("migrations/versions/0390_weighted_freight_return.py")

        def downgrade(connection):
            with Operations.context(MigrationContext.configure(connection)):
                migration["downgrade"]()

        connection = await session.connection()
        with pytest.raises(DBAPIError, match="Cannot downgrade posted weighted freight return history"):
            async with connection.begin_nested():
                await connection.run_sync(downgrade)

    second_accounting_root = f"/accounting/organizations/{org}/shipments/{next_act.json()['source_key']}"
    second_return_context = {
        "api": api,
        "factory": factory,
        "world": world,
        "org": org,
        "today": return_date,
        "policy_id": policy_id,
        "acts": [next_act.json()],
        **await _r998_return_baseline(api, factory, world, next_act.json(), return_date),
    }
    _actor(api, world, "accounting")
    second_pre_return_basis = await api.get(second_accounting_root + "/return-basis")
    assert second_pre_return_basis.status_code == 200, second_pre_return_basis.text
    [second_pre_return_lot] = [lot for line in second_pre_return_basis.json()["lines"] for lot in line["lots"]]
    assert second_pre_return_lot["original_cogs_byn"] == "40.00"
    prepared_second_pre_return = await _r998_receive_return(second_return_context, "1.00")
    second_pre_return_plan, second_pre_return_receipt = await _r998_post_return(
        second_return_context, prepared_second_pre_return,
    )
    [second_pre_return_line] = second_pre_return_receipt["lines"]
    assert second_pre_return_line["receipt_line_id"] == second_pre_return_lot["receipt_line_id"]
    assert Decimal(second_pre_return_line["quantity"]) == Decimal("1.00")
    assert (second_pre_return_line["original_cogs_byn"], second_pre_return_line["late_cogs_byn"],
            second_pre_return_line["restored_cost_byn"]) == ("20.00", "0.00", "20.00")
    assert second_pre_return_plan["totals"]["restored_cost_byn"] == "20.00"
    second_pre_admission = await _admit_verified_return(
        second_return_context, prepared_second_pre_return, second_pre_return_receipt,
    )
    [second_pre_admission_line] = second_pre_admission["lines"]
    assert second_pre_admission_line["receipt_line_id"] != second_pre_return_line["receipt_line_id"]
    assert Decimal(second_pre_admission_line["quantity"]) == Decimal("1.00")
    assert second_pre_admission_line["accounting_line_id"] == second_pre_return_line["accounting_line_id"]

    principal = _actor(api, world, "accounting")
    async with factory.begin() as session:
        grant = await session.scalar(select(AccessGrant).where(
            AccessGrant.organization_id == org, AccessGrant.subject == principal,
        ))
        assert grant is not None
        grant.role = "chief"
        entries_before_reversal = await session.scalar(select(func.count()).select_from(Entry))

    reversal = {
        "posting_date": return_date.isoformat(),
        "policy_id": policy_id,
        "document_reference": "WEIGHTED-FREIGHT-UNPAID-REVERSAL",
        "reason": "Synthetic correction of unpaid freight after return and subsequent sale",
    }
    reversal_root = f"/accounting/organizations/{org}/additional-expenses/{expense['id']}"
    reversal_headers = {"X-Expected-Principal": principal}
    reversal_preview = await api.post(
        reversal_root + "/reversal-preview", json=reversal, headers=reversal_headers,
    )
    assert reversal_preview.status_code == 200, reversal_preview.text
    basis = reversal_preview.json()["basis"]

    def reversal_credit(row):
        if "side" in row:
            return Decimal(row["amount_byn"]) * (1 if row["side"] == "credit" else -1)
        return Decimal(row["credit_byn"])

    sold = [row for row in basis["lines"] if row["kind"] == "sold"]
    inventory = [row for row in basis["lines"] if row["kind"] == "inventory"]
    assert basis["original_supplier_byn"] == "100.00"
    assert sum((reversal_credit(row) for row in sold), Decimal()) == Decimal("20.00")
    assert sum((reversal_credit(row) for row in inventory), Decimal()) == Decimal("80.00")
    [revalued_return] = basis["repriced_returns"]
    assert revalued_return["source_line_id"] == second_pre_return_line["accounting_line_id"]
    assert Decimal(revalued_return["expense_cents"]) == Decimal(500)
    [second_shipment_reversal] = [row for row in sold if row["shipment_receipt_id"] == after_freight.id]
    assert reversal_credit(second_shipment_reversal) == Decimal("5.00")
    assert second_shipment_reversal["source_entry_id"] in {
        page["entry_id"] for page in after_freight.snapshot["pages"]
    }
    for returned_source_line in (returned_line["accounting_line_id"], second_pre_return_line["accounting_line_id"]):
        assert [reversal_credit(row) for row in inventory if row["source_line_id"] == returned_source_line] == [
            Decimal(5),
        ]
    assert all(row["account"].startswith("90.4") for row in sold)
    assert all(row["account"].startswith("41") for row in inventory)

    reversal_command = {
        **reversal,
        "request_key": str(uuid4()),
        "expected_basis_digest": reversal_preview.json()["basis_digest"],
    }
    reversal_confirm = await api.post(
        reversal_root + "/reversal-confirm", json=reversal_command, headers=reversal_headers,
    )
    assert reversal_confirm.status_code == 201, reversal_confirm.text
    reversal_replay = await api.post(
        reversal_root + "/reversal-confirm", json=reversal_command, headers=reversal_headers,
    )
    assert reversal_replay.status_code == 201 and reversal_replay.json() == reversal_confirm.json()
    reversal_status = await api.get(reversal_root + "/reversal", headers=reversal_headers)
    assert reversal_status.status_code == 200 and reversal_status.json() == reversal_confirm.json()
    changed_replay = await api.post(
        reversal_root + "/reversal-confirm",
        json={**reversal_command, "document_reference": "WEIGHTED-FREIGHT-UNPAID-OTHER"},
        headers=reversal_headers,
    )
    assert changed_replay.status_code == 409, changed_replay.text

    async with factory() as session:
        [reversal_entry] = (await session.scalars(select(Entry).where(
            Entry.organization_id == org,
            Entry.id == reversal_confirm.json()["entry_id"],
        ))).all()
        reversal_lines = (await session.scalars(select(Line).where(Line.entry_id == reversal_entry.id))).all()
        assert sum((line.amount for line in reversal_lines if line.side == "credit"
                    and line.account_code.startswith("90.4")), Decimal()) == Decimal("20.00")
        assert sum((line.amount for line in reversal_lines if line.side == "credit"
                    and line.account_code.startswith("41")), Decimal()) == Decimal("80.00")
        assert sum((line.amount for line in reversal_lines if line.side == "debit"
                    and line.account_code.startswith("60")), Decimal()) == Decimal("100.00")
        assert not any(line.account_code.startswith("76.3") for line in reversal_lines)
        assert await session.scalar(select(func.count()).select_from(Entry).where(
            Entry.organization_id == org, Entry.correction_of == freight_entry_id,
            Entry.operation == "pool_expense_reversal",
        )) == 1
        assert await session.scalar(select(func.count()).select_from(Entry)) == entries_before_reversal + 1
        await session.execute(text("SELECT accounting.verify_pool_expense_reversal(:entry)"),
                              {"entry": reversal_entry.id})

    _actor(api, world, "wms")
    endpoint, after_reversal_issue = await _one_native_partial(api, world, "1.00")
    after_reversal_issue["operation_date"] = return_date.isoformat()
    [next_slice] = after_reversal_issue["lines"][0]["origin_slices"]
    assert Decimal(next_slice["qty"]) == Decimal("1.00")
    posted_after_reversal = await api.post(endpoint, json=after_reversal_issue)
    assert posted_after_reversal.status_code == 201, posted_after_reversal.text
    issue_replay = await api.post(endpoint, json=after_reversal_issue)
    assert issue_replay.status_code == 201 and issue_replay.json() == posted_after_reversal.json()
    assert await core.event_bus.relay_pending(factory, core.services,
                                               event_types=[shipment_auto_post.EVENT_TYPE]) == 1

    _actor(api, world, "accounting")
    reversal_after_issue = await api.post(
        reversal_root + "/reversal-confirm", json=reversal_command, headers=reversal_headers,
    )
    assert reversal_after_issue.status_code == 201
    assert reversal_after_issue.json() == reversal_confirm.json()
    async with factory() as session:
        [after_reversal_shipment] = (await session.scalars(select(ShipmentAccountingReceipt).where(
            ShipmentAccountingReceipt.organization_id == org,
            ShipmentAccountingReceipt.act_digest == posted_after_reversal.json()["digest"],
        ))).all()
        costs = after_reversal_shipment.snapshot["costs"]
        assert {(Decimal(row["book_quantity"]), Decimal(row["book_value_byn"])) for row in costs} == {
            (Decimal("16.00"), Decimal("240.00")),
        }
        assert sum((Decimal(row["issue_cost_byn"]) for row in costs), Decimal()) == Decimal("15.00")
        assert await session.scalar(select(func.count()).select_from(Entry).where(
            Entry.organization_id == org, Entry.correction_of == freight_entry_id,
            Entry.operation == "pool_expense_reversal",
        )) == 1
        await session.execute(text("SELECT accounting.verify_pool_expense_reversal(:entry)"),
                              {"entry": reversal_confirm.json()["entry_id"]})
        reversal_migration = runpy.run_path("migrations/versions/0392_weighted_freight_reversal.py")
        connection = await session.connection()

        def downgrade_reversal(sync_connection):
            with Operations.context(MigrationContext.configure(sync_connection)):
                reversal_migration["downgrade"]()

        with pytest.raises(DBAPIError, match="Cannot downgrade posted weighted freight reversal history"):
            async with connection.begin_nested():
                await connection.run_sync(downgrade_reversal)

    second_accounting_root = f"/accounting/organizations/{org}/shipments/{next_act.json()['source_key']}"
    second_basis = await api.get(second_accounting_root + "/return-basis", params={
        "cost_as_of": return_date.isoformat(),
    })
    assert second_basis.status_code == 200, second_basis.text
    [second_basis_line] = second_basis.json()["lines"]
    [second_basis_lot] = second_basis_line["lots"]
    assert (second_basis_lot["original_cogs_byn"], second_basis_lot["posted_late_cost_byn"]) == (
        "40.00", "-10.00",
    )
    [weighted_reversal] = [source for source in second_basis_lot["late_cost_sources"]
                           if source.get("weighted_reversal_of") == freight_entry_id]
    assert weighted_reversal["expense_entry_id"] == reversal_confirm.json()["entry_id"]

    _actor(api, world, "wms")
    second_intake_basis = await api.get(
        f"/wms/organizations/{org}/shipments/{next_act.json()['source_key']}/return-intake-basis",
    )
    assert second_intake_basis.status_code == 200 and second_intake_basis.json()["post_eligible"], second_intake_basis.text
    [selected_lot] = [
        lot for lot in second_intake_basis.json()["lots"]
        if lot["receipt_line_id"] == second_pre_return_line["receipt_line_id"]
        and lot["source_movement_id"] == second_pre_return_line["source_movement_id"]
    ]
    second_return_context["selected_lot"] = selected_lot
    assert second_return_context["latest_intake_id"] is not None
    prepared_second_return = await _r998_receive_return(second_return_context, "1.00")
    second_return_plan, second_return_receipt = await _r998_post_return(
        second_return_context, prepared_second_return,
    )
    [second_return_line] = second_return_receipt["lines"]
    assert second_return_line["receipt_line_id"] == second_basis_lot["receipt_line_id"]
    assert Decimal(second_return_line["quantity"]) == Decimal("1.00")
    assert (second_return_line["original_cogs_byn"], second_return_line["late_cogs_byn"],
            second_return_line["restored_cost_byn"]) == ("20.00", "-5.00", "15.00")
    assert second_return_plan["totals"]["restored_cost_byn"] == "15.00"
    second_admission = await _admit_verified_return(
        second_return_context, prepared_second_return, second_return_receipt,
    )
    [second_admission_line] = second_admission["lines"]
    assert second_admission_line["receipt_line_id"] != second_return_line["receipt_line_id"]
    assert Decimal(second_admission_line["quantity"]) == Decimal("1.00")
    assert second_admission_line["accounting_line_id"] == second_return_line["accounting_line_id"]
    async with factory() as session:
        second_return_records = (await session.scalars(select(ShipmentReturnAccountingReceipt).where(
            ShipmentReturnAccountingReceipt.organization_id == org,
            ShipmentReturnAccountingReceipt.source_key == next_act.json()["source_key"],
        ).order_by(ShipmentReturnAccountingReceipt.id))).all()
        assert len(second_return_records) == 2
        saved_second_returns = {
            line["quality_line_id"]: (
                Decimal(line["quantity"]), line["original_cogs_byn"],
                line["late_cogs_byn"], line["restored_cost_byn"],
            )
            for receipt in second_return_records for line in receipt.snapshot["return_lines"]
        }
        assert saved_second_returns == {
            second_pre_return_line["quality_line_id"]: (Decimal("1.00"), "20.00", "0.00", "20.00"),
            second_return_line["quality_line_id"]: (Decimal("1.00"), "20.00", "-5.00", "15.00"),
        }
        admission_count = await session.scalar(text("""
            SELECT count(*) FROM wms.shipment_return_stock_admission_line
            WHERE organization_id=:org AND receipt_line_id=:receipt AND source_movement_id=:movement
        """), {"org": org, "receipt": second_admission_line["receipt_line_id"],
               "movement": second_admission_line["source_movement_id"]})
        assert admission_count == 1
        pre_admission_count = await session.scalar(text("""
            SELECT count(*) FROM wms.shipment_return_stock_admission_line
            WHERE organization_id=:org AND receipt_line_id=:receipt AND source_movement_id=:movement
        """), {"org": org, "receipt": second_pre_admission_line["receipt_line_id"],
               "movement": second_pre_admission_line["source_movement_id"]})
        assert pre_admission_count == 1

    _actor(api, world, "accounting")
    first_post_reversal_basis = await api.get(accounting_root + "/return-basis", params={
        "cost_as_of": return_date.isoformat(),
    })
    assert first_post_reversal_basis.status_code == 200, first_post_reversal_basis.text
    [first_post_reversal_lot] = [
        lot for line in first_post_reversal_basis.json()["lines"] for lot in line["lots"]
        if lot["receipt_line_id"] == returned_line["receipt_line_id"]
    ]
    _actor(api, world, "wms")
    first_intake_basis = await api.get(
        f"/wms/organizations/{org}/shipments/{issued.json()['source_key']}/return-intake-basis",
    )
    assert first_intake_basis.status_code == 200 and first_intake_basis.json()["post_eligible"], first_intake_basis.text
    [first_selected_lot] = [
        lot for lot in first_intake_basis.json()["lots"]
        if lot["receipt_line_id"] == first_post_reversal_lot["receipt_line_id"]
        and lot["source_movement_id"] == first_post_reversal_lot["source_movement_id"]
    ]
    assert return_context["latest_intake_id"] is not None
    first_post_reversal_context = {
        **return_context,
        "selected_lot": first_selected_lot,
        "latest_intake_id": return_context["latest_intake_id"],
    }
    prepared_first_post_reversal_return = await _r998_receive_return(first_post_reversal_context, "1.00")
    first_post_reversal_plan, first_post_reversal_receipt = await _r998_post_return(
        first_post_reversal_context, prepared_first_post_reversal_return,
    )
    [first_post_reversal_line] = first_post_reversal_receipt["lines"]
    assert first_post_reversal_line["receipt_line_id"] == first_selected_lot["receipt_line_id"]
    assert first_post_reversal_line["source_movement_id"] == first_selected_lot["source_movement_id"]
    assert Decimal(first_post_reversal_line["quantity"]) == Decimal("1.00")
    assert (first_post_reversal_line["original_cogs_byn"], first_post_reversal_line["late_cogs_byn"],
            first_post_reversal_line["restored_cost_byn"]) == ("15.00", "0.00", "15.00")
    assert first_post_reversal_plan["totals"]["restored_cost_byn"] == "15.00"
    first_post_reversal_admission = await _admit_verified_return(
        first_post_reversal_context, prepared_first_post_reversal_return, first_post_reversal_receipt,
    )
    [first_post_reversal_admission_line] = first_post_reversal_admission["lines"]
    assert first_post_reversal_admission_line["receipt_line_id"] != first_post_reversal_line["receipt_line_id"]
    assert first_post_reversal_admission_line["accounting_line_id"] == first_post_reversal_line["accounting_line_id"]
    assert Decimal(first_post_reversal_admission_line["quantity"]) == Decimal("1.00")

    _actor(api, world, "wms")
    after_reversal_report = await api.get(f"/accounting/organizations/{org}/reports/shipment-profit", params={
        "start": "2026-09-03", "end": return_date.isoformat(), "deal_id": world["ids"]["deal"],
        "include_late_costs": True,
    })
    assert after_reversal_report.status_code == 200, after_reversal_report.text
    report_rows = {row["source"]: row for row in after_reversal_report.json()["rows"]}
    original_source = f"wms:physical-shipment:{org}:{issued.json()['source_key']}"
    second_source = f"wms:physical-shipment:{org}:{next_act.json()['source_key']}"
    third_source = f"wms:physical-shipment:{org}:{posted_after_reversal.json()['source_key']}"
    assert set(report_rows) == {original_source, second_source, third_source}
    assert [report_rows[source]["with_late_costs"]["cogs_byn"]
            for source in (original_source, second_source, third_source)] == ["60.00", "30.00", "15.00"]
    [reported_reversal] = [source for source in report_rows[second_source]["with_late_costs"]["sources"]
                           if source.get("reversal_entry_id") == reversal_confirm.json()["entry_id"]]
    assert reported_reversal["amount_byn"] == "-10.00"
    september_report = await api.get(f"/accounting/organizations/{org}/reports/shipment-profit", params={
        "start": "2026-09-01", "end": "2026-09-30", "deal_id": world["ids"]["deal"],
        "include_late_costs": True,
    })
    assert september_report.status_code == 200, september_report.text
    [september_shipment] = september_report.json()["rows"]
    assert september_shipment["source"] == original_source
    assert september_shipment["with_late_costs"]["cogs_byn"] == "80.00"

    async with factory() as session:
        second_return_records = (await session.scalars(select(ShipmentReturnAccountingReceipt).where(
            ShipmentReturnAccountingReceipt.organization_id == org,
            ShipmentReturnAccountingReceipt.source_key == next_act.json()["source_key"],
        ).order_by(ShipmentReturnAccountingReceipt.id))).all()
        assert len(second_return_records) == 2
        second_return_ledger_lines = (await session.scalars(select(ShipmentReturnAccountingLine).where(
            ShipmentReturnAccountingLine.receipt_id.in_([record.id for record in second_return_records]),
        ))).all()
        second_issue_entries = {page["entry_id"] for page in after_freight.snapshot["pages"]}
        second_sale_cogs = (await session.scalars(select(Line).where(
            Line.entry_id.in_(second_issue_entries), Line.side == "debit", Line.account_code.like("90.4%"),
        ))).all()
        second_return_entries = {line.accounting_entry_id for line in second_return_ledger_lines}
        second_return_cogs = (await session.scalars(select(Line).where(
            Line.entry_id.in_(second_return_entries), Line.side == "credit", Line.account_code.like("90.4%"),
        ))).all()
        posted_reversal_lines = (await session.scalars(select(Line).where(
            Line.entry_id == reversal_confirm.json()["entry_id"],
        ).order_by(Line.id))).all()
        posted_second_reversal = posted_reversal_lines[basis["lines"].index(second_shipment_reversal)]
        assert (posted_second_reversal.side, posted_second_reversal.account_code, posted_second_reversal.dimensions) == (
            "credit", second_shipment_reversal["account"], second_shipment_reversal["dimensions"],
        )
        assert posted_second_reversal.amount == Decimal("5.00")
        assert sum((line.amount for line in second_sale_cogs), Decimal()) == Decimal("40.00")
        assert sum((line.amount for line in second_return_cogs), Decimal()) == Decimal("35.00")
        assert Decimal(second_shipment_reversal["amount_byn"]) == Decimal("5.00")
        assert sum((line.amount for line in second_sale_cogs), Decimal()) - Decimal("5.00") - sum(
            (line.amount for line in second_return_cogs), Decimal(),
        ) == Decimal("0.00")

        first_return_records = (await session.scalars(select(ShipmentReturnAccountingReceipt).where(
            ShipmentReturnAccountingReceipt.organization_id == org,
            ShipmentReturnAccountingReceipt.source_key == issued.json()["source_key"],
        ).order_by(ShipmentReturnAccountingReceipt.id))).all()
        assert len(first_return_records) == 2
        saved_first_returns = {
            line["quality_line_id"]: (
                Decimal(line["quantity"]), line["original_cogs_byn"],
                line["late_cogs_byn"], line["restored_cost_byn"],
            )
            for receipt in first_return_records for line in receipt.snapshot["return_lines"]
        }
        assert saved_first_returns == {
            returned_line["quality_line_id"]: (Decimal("1.00"), "15.00", "5.00", "20.00"),
            first_post_reversal_line["quality_line_id"]: (Decimal("1.00"), "15.00", "0.00", "15.00"),
        }
        first_admission_count = await session.scalar(text("""
            SELECT count(*) FROM wms.shipment_return_stock_admission_line
            WHERE organization_id=:org AND receipt_line_id=:receipt AND source_movement_id=:movement
        """), {"org": org, "receipt": first_post_reversal_admission_line["receipt_line_id"],
               "movement": first_post_reversal_admission_line["source_movement_id"]})
        assert first_admission_count == 1
        reversal_return_migration = runpy.run_path("migrations/versions/0393_weighted_reversal_return.py")
        connection = await session.connection()

        def downgrade_reversal_return(sync_connection):
            with Operations.context(MigrationContext.configure(sync_connection)):
                reversal_return_migration["downgrade"]()

        with pytest.raises(DBAPIError, match="Cannot downgrade posted returns after a weighted freight reversal"):
            async with connection.begin_nested():
                await connection.run_sync(downgrade_reversal_return)

        prior_return_migration = runpy.run_path("migrations/versions/0394_weighted_prior_return.py")

        def downgrade_prior_return(sync_connection):
            with Operations.context(MigrationContext.configure(sync_connection)):
                prior_return_migration["downgrade"]()

        with pytest.raises(DBAPIError, match="Cannot downgrade weighted freight reversals with earlier repriced returns"):
            async with connection.begin_nested():
                await connection.run_sync(downgrade_prior_return)


@pytest.mark.asyncio
@pytest.mark.parametrize("purchase_amount,expenses,sale_cost,slice_costs,return_costs,next_cost", [
    pytest.param("150.00", ("100.03", "0.03"), ("100.02", "40.02"),
                 (("30.00", "20.01"), ("30.00", "20.01")),
                 (("15.00", "10.01", "25.01"), ("15.00", "10.01", "25.01"), ("15.00", "10.00", "25.00")),
                 ("225.06", "50.01"), id="residual-cent"),
    pytest.param("0.03", ("0.06", "0.03"), ("0.05", "0.04"),
                 (("0.00", "0.02"), ("0.01", "0.02")),
                 (("0.00", "0.01", "0.01"), ("0.01", "0.01", "0.02"), ("0.00", "0.01", "0.01")),
                 ("0.11", "0.02"), id="original-zero-with-freight"),
])
async def test_weighted_freight_return_keeps_two_receipt_slices(
    issuance_pg, monkeypatch, purchase_amount, expenses, sale_cost, slice_costs, return_costs, next_cost,  # noqa: F811
):
    api, factory = issuance_pg
    core = api._transport.app.state.core
    first_day, second_day = date(2026, 9, 1), date(2026, 9, 2)
    today = datetime.now(ZoneInfo("Europe/Minsk")).date()
    origins = []

    async def receive_in_two_parts(http, session, ids, quantity, **options):
        assert quantity == "10.00"
        first = await _accepted_origin(http, session, ids, "2.00", purchase_quantity=quantity,
                                       source_dates=(first_day.isoformat(), first_day.isoformat()), **options)
        command = PrimaryReceiptCommand.model_validate({
            "request_key": str(uuid4()), "expected_version": 1,
            "warehouse_id": first["warehouse_id"], "warehouse": first["warehouse_name"],
            "arrival_date": second_day.isoformat(), "evidence": "Synthetic second delivery of the same acquisition",
            "lines": [{"position": 1, "sku_code": ids["code"], "quantity": "8.00"}],
        })
        second = await create_from_primary(
            session, core, CurrentUser("issuer", ["director"]), ids["org"], first["purchase_document_id"], command,
        )
        receipt_line_id = second.line_bindings[0]["receipt_line_id"]
        line = await session.get(ReceiptLine, receipt_line_id)
        assert line is not None
        line.accepted_qty, line.rejected_qty = Decimal("8.00"), Decimal("0.00")
        await session.commit()
        accepted = await http.post(f"/wms/receipts/{second.receipt_id}/accept")
        assert accepted.status_code == 200, accepted.text
        movement_id = await session.scalar(select(StockMovement.id).where(
            StockMovement.receipt_line_id == receipt_line_id, StockMovement.kind == "in",
        ))
        assert movement_id is not None
        origins.extend([first, {**first, "receipt_line_id": receipt_line_id, "source_movement_id": movement_id}])
        return first

    async def reserve_split_sale(ids, base):
        body, _ = await issue_invoice_command(api, ids, base, key=str(uuid4()))
        body["allocations"] = [
            {"line_no": 1, "warehouse": "NATIVE", "qty": "10.00",
             "origin_slices": [_slice(origins[0], "2.00"), _slice(origins[1], "8.00")]},
            {"line_no": 1, "warehouse": "SECOND", "qty": "5.00"},
        ]
        return await issue_invoice(api, ids, body)

    monkeypatch.setattr("tests.integration._invoice_issue_quarter._accepted_origin", receive_in_two_parts)
    world = await _world(api, factory, mode="wms", accountant=True, arrival_date=first_day.isoformat(),
                         purchase_net_amount=purchase_amount, issue_sale=reserve_split_sale)
    org = world["ids"]["org"]
    _actor(api, world, "wms")
    invoice = await _issued_snapshot(factory, world)
    core.config = core.config.model_copy(update={
        "seller_name": invoice["seller"]["name"], "seller_unp": invoice["seller"]["unp"],
    })
    async with factory.begin() as session:
        session.add(ContractTemplate(
            code="weighted-multi-receipt", name="Weighted shipment contract", body="<p>{{number}}</p>",
        ))
    deal = f"/sales/deals/{world['ids']['deal']}"
    linked = await api.patch(deal, json={"counterparty_id": invoice["buyer"]["counterparty_id"]})
    assert linked.status_code == 200, linked.text
    contract = await api.post(deal + "/contract", json={"template_code": "weighted-multi-receipt"})
    assert contract.status_code == 201, contract.text
    contract_id = contract.json()["id"]
    approved = await api.post(f"/sales/documents/{contract_id}/decide", json={"approved": True})
    assert approved.status_code == 200, approved.text
    packaged = await api.post(deal + "/send-package", json={"invoice_id": world["document_id"], "contract_id": contract_id})
    assert packaged.status_code == 200 and not packaged.json()["sent"], packaged.text

    await seed_shipment_accounts(factory, org)
    policy_id = await _q3_policy(
        api, factory, org, auto_shipments=True, late_transport=True, auto_expenses=True,
        inventory_method="weighted_average",
    )
    [lot] = (await _post_receipt_lot_costs(
        api, factory, org, policy_id, [{**world, "receipt_quantity": "2.00"}], on=second_day,
    )).values()
    async with factory() as session:
        receipt_lines = [await session.get(ReceiptLine, origin["receipt_line_id"]) for origin in origins]
        assert len({line.id for line in receipt_lines}) == 2
        assert {line.batch_ref for line in receipt_lines} == {lot}

    endpoint, issue = await _one_native_partial(api, world, "2.00")
    shipped_slices = [_slice(origin, "2.00") for origin in origins]
    issue["operation_date"] = "2026-09-03"
    issue["lines"][0]["qty"] = "4.00"
    issue["lines"][0]["origin_slices"] = shipped_slices
    response = await api.post(endpoint, json=issue)
    assert response.status_code == 201, response.text
    issued = response.json()
    [physical] = issued["snapshot"]["lines"]
    assert physical["origin_slices"] == shipped_slices
    assert await core.event_bus.relay_pending(factory, core.services, event_types=[shipment_auto_post.EVENT_TYPE]) == 1

    await _register_ordered_carrier_expenses(api, factory, world, date(2026, 9, 4), amounts=expenses)
    accounting_root = f"/accounting/organizations/{org}/shipments/{issued['source_key']}"
    report = await api.get(f"/accounting/organizations/{org}/reports/shipment-profit", params={
        "start": "2026-09-03", "end": "2026-09-04", "deal_id": world["ids"]["deal"], "include_late_costs": True,
    })
    assert report.status_code == 200, report.text
    [sale] = report.json()["rows"]
    assert (sale["with_late_costs"]["cogs_byn"], sale["with_late_costs"]["late_cost_byn"]) == sale_cost

    basis = await api.get(accounting_root + "/return-basis", params={"cost_as_of": today.isoformat()})
    assert basis.status_code == 200, basis.text
    [basis_line] = basis.json()["lines"]
    first_id, second_id = (origin["receipt_line_id"] for origin in origins)
    assert {row["receipt_line_id"]: (row["original_cogs_byn"], row["posted_late_cost_byn"])
            for row in basis_line["lots"]} == dict(zip((first_id, second_id), slice_costs, strict=True))
    assert len({row["primary_source_line"] for row in basis_line["lots"]}) == 1

    context = {"api": api, "factory": factory, "world": world, "org": org, "today": today,
               "policy_id": policy_id, "acts": [issued], **await _r998_return_baseline(api, factory, world, issued, today)}
    wms_root = f"/wms/organizations/{org}/shipments/{issued['source_key']}"
    for receipt_line_id, cost in zip((first_id, second_id, second_id), return_costs, strict=True):
        _actor(api, world, "wms")
        intake = await api.get(wms_root + "/return-intake-basis")
        assert intake.status_code == 200, intake.text
        [selected] = [row for row in intake.json()["lots"] if row["receipt_line_id"] == receipt_line_id]
        context["selected_lot"] = selected
        prepared = await _r998_receive_return(context, "1.00")
        _, returned = await _r998_post_return(context, prepared)
        [line] = returned["lines"]
        assert (line["receipt_line_id"], line["source_movement_id"]) == (receipt_line_id, selected["source_movement_id"])
        assert (line["original_cogs_byn"], line["late_cogs_byn"], line["restored_cost_byn"]) == cost
        await _admit_verified_return(context, prepared, returned)

    endpoint, issue = await _one_native_partial(api, world, "2.00")
    issue["operation_date"] = today.isoformat()
    next_sale = await api.post(endpoint, json=issue)
    assert next_sale.status_code == 201, next_sale.text
    assert await core.event_bus.relay_pending(factory, core.services, event_types=[shipment_auto_post.EVENT_TYPE]) == 1
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(ShipmentReturnAccountingReceipt).where(
            ShipmentReturnAccountingReceipt.organization_id == org,
            ShipmentReturnAccountingReceipt.source_key == issued["source_key"],
        )) == 3
        shipment = await session.scalar(select(ShipmentAccountingReceipt).where(
            ShipmentAccountingReceipt.organization_id == org, ShipmentAccountingReceipt.act_digest == next_sale.json()["digest"],
        ))
        assert shipment is not None
        [cost] = shipment.snapshot["costs"]
        assert Decimal(cost["book_quantity"]) == 9
        assert (cost["book_value_byn"], cost["issue_cost_byn"]) == next_cost


@pytest.mark.asyncio
async def test_ordered_freight_resale_return_before_reversal(issuance_pg, monkeypatch):  # noqa: F811
    api, factory = issuance_pg
    core = api._transport.app.state.core
    today = datetime.now(ZoneInfo("Europe/Minsk")).date()
    arrival = date(2026, 9, 2)
    unit_quantity, second_quantity, shipped_quantity = "2.00", "8.00", "4.00"
    origins = []

    async def receive_in_two_parts(http, session, ids, quantity, **options):
        assert quantity == "10.00"
        first = await _accepted_origin(http, session, ids, unit_quantity, purchase_quantity=quantity, **options)
        command = PrimaryReceiptCommand.model_validate({
            "request_key": str(uuid4()), "expected_version": 1, "warehouse_id": first["warehouse_id"],
            "warehouse": first["warehouse_name"], "arrival_date": "2026-09-03",
            "evidence": "Synthetic second delivery for the same purchase lot",
            "lines": [{"position": 1, "sku_code": ids["code"], "quantity": second_quantity}],
        })
        second = await create_from_primary(
            session, core, CurrentUser("issuer", ["director"]), ids["org"], first["purchase_document_id"], command,
        )
        receipt_line_id = second.line_bindings[0]["receipt_line_id"]
        line = await session.get(ReceiptLine, receipt_line_id)
        assert line is not None
        line.accepted_qty = Decimal(second_quantity)
        line.rejected_qty = Decimal("0.00")
        await session.commit()
        accepted = await http.post(f"/wms/receipts/{second.receipt_id}/accept")
        assert accepted.status_code == 200, accepted.text
        movement_id = await session.scalar(select(StockMovement.id).where(
            StockMovement.receipt_line_id == receipt_line_id, StockMovement.kind == "in",
        ))
        assert movement_id is not None
        origins.extend([first, {**first, "receipt_line_id": receipt_line_id, "source_movement_id": movement_id}])
        return first

    async def reserve_split_sale(ids, base):
        body, _ = await issue_invoice_command(api, ids, base, key=str(uuid4()))
        body["allocations"] = [
            {"line_no": 1, "warehouse": "NATIVE", "qty": "10.00", "origin_slices": [
                _slice(origins[0], unit_quantity), _slice(origins[1], second_quantity),
            ]},
            {"line_no": 1, "warehouse": "SECOND", "qty": "5.00"},
        ]
        return await issue_invoice(api, ids, body)

    monkeypatch.setattr("tests.integration._invoice_issue_quarter._accepted_origin", receive_in_two_parts)
    world = await _world(
        api, factory, mode="wms", accountant=True, arrival_date=arrival.isoformat(),
        purchase_net_amount="0.13", issue_sale=reserve_split_sale,
    )
    org = world["ids"]["org"]
    await seed_shipment_accounts(factory, org)
    policy_id = await _q3_policy(
        api, factory, org, auto_shipments=True, late_transport=True, auto_expenses=True, inventory_method="fifo",
    )
    await _post_receipt_lot_costs(
        api, factory, org, policy_id, [{**world, "receipt_quantity": unit_quantity}], on=arrival,
    )

    template_code = f"r711-return-{uuid4().hex[:8]}"
    async with factory.begin() as session:
        session.add(ContractTemplate(
            code=template_code, name="Synthetic R711 shipment contract", body="<p>{{number}}</p><p>{{total}}</p>",
        ))
    _actor(api, world, "wms")
    invoice = await _issued_snapshot(factory, world)
    core.config = core.config.model_copy(update={
        "seller_name": invoice["seller"]["name"], "seller_unp": invoice["seller"]["unp"],
    })
    linked = await api.patch(f"/sales/deals/{world['ids']['deal']}", json={
        "counterparty_id": invoice["buyer"]["counterparty_id"],
    })
    assert linked.status_code == 200, linked.text
    contract = await api.post(f"/sales/deals/{world['ids']['deal']}/contract", json={"template_code": template_code})
    assert contract.status_code == 201, contract.text
    decided = await api.post(f"/sales/documents/{contract.json()['id']}/decide", json={"approved": True})
    assert decided.status_code == 200, decided.text
    packaged = await api.post(f"/sales/deals/{world['ids']['deal']}/send-package", json={
        "invoice_id": world["document_id"], "contract_id": contract.json()["id"],
    })
    assert packaged.status_code == 200 and not packaged.json()["sent"], packaged.text

    _actor(api, world, "wms")
    endpoint, identity, reservation = await _preview(api, world, "wms")
    shipped_origins = origins
    shipped_slices = [_slice(origin, unit_quantity) for origin in shipped_origins]
    act_command = {
        **identity,
        "source_key": str(uuid4()),
        "expected_reservation_digest": reservation["reservation_digest"],
        "expected_remaining_digest": reservation["remaining_digest"],
        "expected_physical_digest": reservation["physical_digest"],
        "execution_context": reservation["execution_context"],
        "operation_date": "2026-09-04",
        "evidence": "Synthetic initial shipment across both purchase receipts",
        "lines": [{"line_no": 1, "warehouse": "NATIVE", "qty": shipped_quantity,
                   "origin_slices": shipped_slices}],
    }
    shipped = await api.post(endpoint, json=act_command)
    assert shipped.status_code == 201, shipped.text
    act = shipped.json()
    [physical] = act["snapshot"]["lines"]
    assert physical["origin_slices"] == shipped_slices
    assert await core.event_bus.relay_pending(factory, core.services, event_types=[shipment_auto_post.EVENT_TYPE]) == 1
    async with factory() as session:
        saved_shipment = await session.scalar(select(ShipmentAccountingReceipt).where(
            ShipmentAccountingReceipt.organization_id == org, ShipmentAccountingReceipt.act_digest == act["digest"],
        ))
        assert saved_shipment is not None and saved_shipment.actor == shipment_auto_post.ACTOR
        [shipment_cost] = saved_shipment.snapshot["costs"]
        assert shipment_cost["issue_cost_byn"] == "0.05"

    before_return = today - timedelta(days=1)
    carrier_documents = await _register_ordered_carrier_expenses(api, factory, world, before_return)
    assert len(carrier_documents) == 2
    async with factory() as session:
        expense_rows = (await session.execute(text("""
            SELECT p.late_entry_id, (move->>'delta_byn')::numeric AS delta
            FROM accounting.late_pool_package p
            CROSS JOIN LATERAL jsonb_array_elements(p.calculation::jsonb->'pools') pool
            CROSS JOIN LATERAL jsonb_array_elements(pool->'movements') move
            WHERE p.organization_id=:org AND move->>'kind'='entry'
            ORDER BY p.late_entry_id
        """), {"org": org})).all()
    assert [row.delta for row in expense_rows] == [Decimal("0.01"), Decimal("0.01")]
    freight_entries = [row.late_entry_id for row in expense_rows]

    accountant = _actor(api, world, "accounting")
    async with factory.begin() as session:
        grant = await session.scalar(select(AccessGrant).where(
            AccessGrant.organization_id == org, AccessGrant.subject == accountant,
        ))
        assert grant is not None
        grant.role = "chief"
    accounting_root = f"/accounting/organizations/{org}/shipments/{act['source_key']}"
    return_basis = await api.get(accounting_root + "/return-basis")
    assert return_basis.status_code == 200, return_basis.text
    [basis_line] = return_basis.json()["lines"]
    lots = basis_line["lots"]
    assert {(row["receipt_line_id"], Decimal(row["shipped_quantity"]), row["original_cogs_byn"]) for row in lots} == {
        (origins[0]["receipt_line_id"], Decimal("2"), "0.02"),
        (origins[1]["receipt_line_id"], Decimal("2"), "0.03"),
    }
    selections = [{"line_source": physical["source"], "lot": row["lot"],
                   "receipt_line_id": row["receipt_line_id"]} for row in lots]
    history = await api.get(accounting_root + "/return-reconciliation")
    assert history.status_code == 200, history.text
    attested = await api.post(accounting_root + "/return-reconciliation", json={
        "request_key": str(uuid4()),
        "expected_previous_record_id": history.json()["latest_recorded_record_id"],
        "act_digest": act["digest"], "cutoff_date": today.isoformat(),
        "attestation_reason": "Synthetic opening evidence before the first freight return",
        "evidence_refs": ["test:r711-opening"],
        "lots": [{**row, "confirmed_return_quantity": "0.00"} for row in selections],
    })
    assert attested.status_code == 201, attested.text
    baseline = attested.json()["record"]

    wms_root = f"/wms/organizations/{org}/shipments/{act['source_key']}"
    _actor(api, world, "wms")
    intake_basis = await api.get(wms_root + "/return-intake-basis")
    assert intake_basis.status_code == 200, intake_basis.text
    intake_lots = intake_basis.json()["lots"]
    selected_by_receipt = {row["receipt_line_id"]: row for row in intake_lots}
    original_return_context = {
        "api": api, "factory": factory, "world": world, "org": org, "today": today,
        "policy_id": policy_id, "acts": [act], "baseline": baseline,
        "selected_lot": None, "shipment_path": accounting_root, "latest_intake_id": None,
    }
    previous_intake = None
    returned_receipts = []
    admitted_lines = []
    expected_attribution = [{}, {}]
    for index, original, adjusted, shares in (
        (1, "0.02", "0.02", ("0.00", "0.00")),
        (0, "0.01", "0.02", ("0.01", "0.00")),
        (1, "0.01", "0.02", ("0.00", "0.01")),
        (0, "0.01", "0.01", ("0.00", "0.00")),
    ):
        origin = origins[index]
        selected = selected_by_receipt[origin["receipt_line_id"]]
        original_return_context["selected_lot"] = selected
        original_return_context["latest_intake_id"] = previous_intake
        prepared = await _r998_receive_return(original_return_context, "1.00")
        plan, receipt = await _r998_post_return(original_return_context, prepared)
        [line] = receipt["lines"]
        assert (line["receipt_line_id"], line["source_movement_id"]) == (
            origin["receipt_line_id"], origin["source_movement_id"],
        )
        assert (line["original_cogs_byn"], line["restored_cost_byn"]) == (original, adjusted)
        for attribution, share in zip(expected_attribution, shares, strict=True):
            attribution[line["quality_line_id"]] = share
        returned_receipts.append(receipt)
        admitted, = await _admit_return(api, world, org, act, receipt)
        admitted_lines.append(admitted)
        previous_intake = original_return_context["latest_intake_id"]
        assert previous_intake is not None

    assert sum(Decimal(row["lines"][0]["restored_cost_byn"]) for row in returned_receipts) == Decimal("0.07")
    _actor(api, world, "accounting")
    async with factory() as session:
        for entry_id, expected in zip(freight_entries, expected_attribution, strict=True):
            links = await returns_linked_to_expense(session, org, entry_id)
            assert {row["quality_line_id"]: row["expense_amount_byn"] for row in links} == expected

    historical_before = {}
    for entry_id in freight_entries:
        historical = await _position(api, org, entry_id, before_return.isoformat())
        assert not historical.get("recorded_returns")
        assert (historical["allocation"]["position"]["inventory_byn"],
                historical["allocation"]["position"]["sold_byn"]) == ("0.02", "0.01")
        historical_before[entry_id] = historical["allocation"]["position"]
        current = await _position(api, org, entry_id, today.isoformat())
        assert current["allocation"]["position"]["ordered_receipt_returns"] is True
        assert (current["allocation"]["position"]["inventory_byn"],
                current["allocation"]["position"]["sold_byn"]) == ("0.03", "0.00")

    resale_world, resale_act = await _resell_returned_unit(
        api, factory, world, admitted_lines[1], today, template_code,
    )
    _actor(api, resale_world, "accounting")
    resale_root = f"/accounting/organizations/{org}/shipments/{resale_act['source_key']}"
    resale_basis = await api.get(resale_root + "/return-basis", params={"cost_as_of": today.isoformat()})
    assert resale_basis.status_code == 200, resale_basis.text
    [resale_line] = resale_basis.json()["lines"]
    [resale_lot] = resale_line["lots"]
    assert resale_basis.json()["act_digest"] == resale_act["digest"]
    assert resale_lot["original_cogs_byn"] == "0.02"
    assert resale_lot["customer_return_origin"]["accounting_line_id"] == admitted_lines[1]["accounting_line_id"]
    resale_selection = {key: resale_lot[key] for key in ("line_source", "lot", "receipt_line_id")}
    resale_history = await api.get(resale_root + "/return-reconciliation")
    assert resale_history.status_code == 200, resale_history.text
    resale_attestation = await api.post(resale_root + "/return-reconciliation", json={
        "request_key": str(uuid4()),
        "expected_previous_record_id": resale_history.json()["latest_recorded_record_id"],
        "act_digest": resale_act["digest"], "cutoff_date": today.isoformat(),
        "attestation_reason": "Synthetic opening evidence before the second buyer return",
        "evidence_refs": ["test:r711-resale-opening"],
        "lots": [{**resale_selection, "confirmed_return_quantity": "0.00"}],
    })
    assert resale_attestation.status_code == 201, resale_attestation.text
    resale_wms = f"/wms/organizations/{org}/shipments/{resale_act['source_key']}"
    _actor(api, resale_world, "wms")
    resale_intake_basis = await api.get(resale_wms + "/return-intake-basis")
    assert resale_intake_basis.status_code == 200, resale_intake_basis.text
    [resale_selected] = [row for row in resale_intake_basis.json()["lots"]
                         if row["receipt_line_id"] == resale_selection["receipt_line_id"]]
    resale_return_context = {
        "api": api, "factory": factory, "world": resale_world, "org": org, "today": today,
        "policy_id": policy_id, "acts": [resale_act], "baseline": resale_attestation.json()["record"],
        "selected_lot": resale_selected, "shipment_path": resale_root, "latest_intake_id": None,
    }
    prepared = await _r998_receive_return(resale_return_context, "1.00")
    resale_return_plan, resale_receipt = await _r998_post_return(resale_return_context, prepared)
    [resale_return_line] = resale_receipt["lines"]
    assert (resale_return_line["original_cogs_byn"], resale_return_line["late_cogs_byn"],
            resale_return_line["restored_cost_byn"]) == ("0.02", "0.00", "0.02")
    assert resale_return_plan["totals"]["restored_cost_byn"] == "0.02"
    terminal, = await _admit_return(api, resale_world, org, resale_act, resale_receipt)
    _actor(api, resale_world, "accounting")

    async with factory() as session:
        resale_return_record, = (await session.scalars(select(ShipmentReturnAccountingReceipt).where(
            ShipmentReturnAccountingReceipt.organization_id == org,
            ShipmentReturnAccountingReceipt.source_key == resale_act["source_key"],
        ))).all()
        [monetary_origin] = resale_return_record.snapshot["monetary_resale_origins"]
        [saved_return_line] = resale_return_record.snapshot["return_lines"]
        assert monetary_origin["basis"]["act_digest"] == resale_act["digest"]
        assert monetary_origin["quality_line_id"] == saved_return_line["quality_line_id"]
        sale_receipt, = (await session.scalars(select(ShipmentAccountingReceipt).where(
            ShipmentAccountingReceipt.organization_id == org,
            ShipmentAccountingReceipt.source == f"wms:physical-shipment:{org}:{resale_act['source_key']}",
        ))).all()
        sale_credit, = (await session.scalars(select(Line).where(
            Line.entry_id == sale_receipt.anchor_entry_id,
            Line.side == "credit", Line.account_code == "41.2",
            Line.dimensions["lot"].as_string() == admitted_lines[1]["lot"],
        ))).all()
        assert monetary_origin["basis"]["sale_entry_id"] == sale_receipt.anchor_entry_id
        assert monetary_origin["basis"]["sale_credit_line_id"] == sale_credit.id
        assert saved_return_line["accounting_line_id"] == resale_receipt["lines"][0]["accounting_line_id"]
        assert Decimal(saved_return_line["late_cogs_byn"]) == Decimal("0.00")
        admission_line_id = await session.scalar(text("""
            SELECT id FROM wms.shipment_return_stock_admission_line
            WHERE organization_id=:org AND receipt_line_id=:receipt_line_id AND source_movement_id=:movement_id
        """), {"org": org, "receipt_line_id": terminal["receipt_line_id"],
               "movement_id": terminal["source_movement_id"]})
        assert admission_line_id is not None

    current_expense_positions = {}
    expense_ids = {}
    for entry_id in freight_entries:
        position = await _position(api, org, entry_id, today.isoformat())
        current_expense_positions[entry_id] = position["allocation"]["position"]
        expense_ids[entry_id] = position["expense_id"]
    [returned_share] = [row for row in current_expense_positions[freight_entries[0]]["remaining"]
                        if row["lot"] == terminal["lot"]]
    assert returned_share["amount_byn"] == "0.01"
    assert current_expense_positions[freight_entries[0]]["ordered_receipt_returns"] is True

    principal = _actor(api, resale_world, "accounting")
    reversal_command = {
        "posting_date": today.isoformat(), "policy_id": policy_id,
        "document_reference": "R711-ORDERED-REVERSAL",
        "reason": "Synthetic ordered-freight reversal after exact second resale return",
    }
    first_reversal_preview = await api.post(
        f"/accounting/organizations/{org}/additional-expenses/{expense_ids[freight_entries[0]]}/reversal-preview",
        json=reversal_command, headers={"X-Expected-Principal": principal},
    )
    assert first_reversal_preview.status_code == 422, first_reversal_preview.text
    confirmed_reversals = []
    for index in (1, 0):
        expense_id = expense_ids[freight_entries[index]]
        root = f"/accounting/organizations/{org}/additional-expenses/{expense_id}"
        preview = await api.post(root + "/reversal-preview", json=reversal_command,
                                 headers={"X-Expected-Principal": principal})
        assert preview.status_code == 200, preview.text
        basis = preview.json()["basis"]
        assert basis["return_allocation"] == "ordered_receipt_cost_v1"
        assert basis["original_supplier_byn"] == "0.03"
        assert basis["lines"] and all(row["kind"] == "inventory" and row["side"] == "credit"
                                       for row in basis["lines"])
        assert sum((Decimal(row["amount_byn"]) for row in basis["lines"]), Decimal("0")) == Decimal("0.03")
        if index == 0:
            [resale_reversal] = [row for row in basis["lines"] if "resale_return" in row]
            assert resale_reversal["source_line_id"] == terminal["accounting_line_id"]
            assert (resale_reversal["amount_byn"], resale_reversal["dimensions"]["lot"]) == ("0.01", terminal["lot"])
            assert resale_reversal["resale_return"] == {
                "admission_line_id": admission_line_id,
                "receipt_id": resale_return_record.id,
                "quality_line_id": saved_return_line["quality_line_id"],
                "shipment_credit_line_id": sale_credit.id,
            }
        else:
            second_freight_return = admitted_lines[2]
            assert any(row["source_line_id"] == second_freight_return["accounting_line_id"]
                       for row in basis["lines"])
        command = {
            **reversal_command, "request_key": str(uuid4()),
            "expected_basis_digest": preview.json()["basis_digest"],
        }
        first = await api.post(root + "/reversal-confirm", json=command,
                               headers={"X-Expected-Principal": principal})
        assert first.status_code == 201, first.text
        replay = await api.post(root + "/reversal-confirm", json=command,
                                headers={"X-Expected-Principal": principal})
        assert replay.status_code == 201 and replay.json() == first.json(), replay.text
        status = await api.get(root + "/reversal", headers={"X-Expected-Principal": principal})
        assert status.status_code == 200 and status.json() == first.json(), status.text
        confirmed_reversals.append((freight_entries[index], first.json()))

    for entry_id, reversal in confirmed_reversals:
        current = await _position(api, org, entry_id, today.isoformat())
        assert current["allocation"]["position"]["reversal_entry_id"] == reversal["entry_id"]
        assert current["allocation"]["position"]["inventory_byn"] == "0.00"
        assert current["allocation"]["position"]["sold_byn"] == "0.00"
        historical = await _position(api, org, entry_id, before_return.isoformat())
        assert historical["allocation"]["position"] == historical_before[entry_id]

    async with factory() as session:
        for entry_id, reversal in confirmed_reversals:
            assert await session.scalar(select(func.count()).select_from(Entry).where(
                Entry.organization_id == org,
                Entry.correction_of == entry_id,
                Entry.operation == "pool_expense_reversal",
            )) == 1
            await session.execute(text("SELECT accounting.verify_pool_expense_reversal(:id)"),
                                  {"id": reversal["entry_id"]})


@pytest.mark.asyncio
async def test_weighted_quantity_only_zero_cost_slice_returns_once(issuance_pg, monkeypatch):  # noqa: F811
    api, factory = issuance_pg
    core = api._transport.app.state.core
    first_day, second_day, issue_day = date(2026, 9, 1), date(2026, 9, 2), date(2026, 9, 3)
    origins = []

    async def receive_in_two_parts(http, session, ids, quantity, **options):
        assert quantity == "10.00"
        first = await _accepted_origin(
            http, session, ids, "2.00",
            **{**options, "purchase_quantity": quantity, "net_amount": "0.03",
               "arrival_date": first_day.isoformat(),
               "source_dates": (first_day.isoformat(), first_day.isoformat())},
        )
        command = PrimaryReceiptCommand.model_validate({
            "request_key": str(uuid4()), "expected_version": 1,
            "warehouse_id": first["warehouse_id"], "warehouse": first["warehouse_name"],
            "arrival_date": second_day.isoformat(),
            "evidence": "Synthetic second receipt line for the same purchase lot",
            "lines": [{"position": 1, "sku_code": ids["code"], "quantity": "8.00"}],
        })
        second = await create_from_primary(
            session, core, CurrentUser("issuer", ["director"]), ids["org"],
            first["purchase_document_id"], command,
        )
        receipt_line_id = second.line_bindings[0]["receipt_line_id"]
        line = await session.get(ReceiptLine, receipt_line_id)
        assert line is not None
        line.accepted_qty, line.rejected_qty = Decimal("8.00"), Decimal("0.00")
        await session.commit()
        accepted = await http.post(f"/wms/receipts/{second.receipt_id}/accept")
        assert accepted.status_code == 200, accepted.text
        movement_id = await session.scalar(select(StockMovement.id).where(
            StockMovement.receipt_line_id == receipt_line_id, StockMovement.kind == "in",
        ))
        assert movement_id is not None
        origins.extend([first, {**first, "receipt_line_id": receipt_line_id, "source_movement_id": movement_id}])
        return first

    async def reserve_split_sale(ids, base):
        body, _ = await issue_invoice_command(api, ids, base, key=str(uuid4()))
        body["allocations"] = [
            {"line_no": 1, "warehouse": "NATIVE", "qty": "10.00", "origin_slices": [
                _slice(origins[0], "2.00"), _slice(origins[1], "8.00"),
            ]},
            {"line_no": 1, "warehouse": "SECOND", "qty": "5.00"},
        ]
        return await issue_invoice(api, ids, body)

    monkeypatch.setattr("tests.integration._invoice_issue_quarter._accepted_origin", receive_in_two_parts)
    world = await _world(
        api, factory, mode="wms", accountant=True, arrival_date=first_day.isoformat(),
        purchase_net_amount="0.03", issue_sale=reserve_split_sale,
    )
    org = world["ids"]["org"]
    _actor(api, world, "wms")
    async with factory() as session:
        earlier_origin = await _accepted_origin(
            api, session, world["ids"], "1.00", wms_enabled=True,
            arrival_date=first_day.isoformat(), net_amount="0.01",
            source_dates=(first_day.isoformat(), first_day.isoformat()),
        )
    earlier_world = {**world, "origin": earlier_origin, "receipt_quantity": "1.00"}
    invoice = await _issued_snapshot(factory, world)
    core.config = core.config.model_copy(update={
        "seller_name": invoice["seller"]["name"], "seller_unp": invoice["seller"]["unp"],
    })
    template_code = f"weighted-zero-return-{uuid4().hex[:8]}"
    async with factory.begin() as session:
        session.add(ContractTemplate(
            code=template_code, name="Synthetic zero-cost return", body="<p>{{number}}</p>",
        ))
    deal = f"/sales/deals/{world['ids']['deal']}"
    linked = await api.patch(deal, json={"counterparty_id": invoice["buyer"]["counterparty_id"]})
    assert linked.status_code == 200, linked.text
    contract = await api.post(deal + "/contract", json={"template_code": template_code})
    assert contract.status_code == 201, contract.text
    approved = await api.post(f"/sales/documents/{contract.json()['id']}/decide", json={"approved": True})
    assert approved.status_code == 200, approved.text
    packaged = await api.post(deal + "/send-package", json={
        "invoice_id": world["document_id"], "contract_id": contract.json()["id"],
    })
    assert packaged.status_code == 200 and not packaged.json()["sent"], packaged.text

    await seed_shipment_accounts(factory, org)
    policy_id = await _q3_policy(
        api, factory, org, auto_shipments=True, return_credit_account="62.2", inventory_method="weighted_average",
    )
    [earlier_lot] = (await _post_receipt_lot_costs(
        api, factory, org, policy_id, [earlier_world], on=first_day,
    )).values()
    [purchase_lot] = (await _post_receipt_lot_costs(
        api, factory, org, policy_id, [{**world, "receipt_quantity": "2.00"}], on=second_day,
    )).values()
    async with factory() as session:
        lines = [await session.get(ReceiptLine, origin["receipt_line_id"]) for origin in origins]
        assert len({line.id for line in lines}) == 2
        assert {line.batch_ref for line in lines} == {purchase_lot}
        assert earlier_lot != purchase_lot

    async def inventory_expense_share(origin, amount):
        async with factory() as session:
            [entry] = (await session.scalars(select(Entry).where(
                Entry.organization_id == org,
                Entry.source == f"procurement:receipt:{origin['purchase_document_id']}",
                Entry.operation == "inventory_purchase",
            ))).all()
            lines = (await session.scalars(select(Line).where(Line.entry_id == entry.id))).all()
            [line] = [row for row in lines if row.account_code == "41.2" and row.side == "debit"
                      and row.dimensions.get("warehouse") == origin["warehouse_name"]
                      and row.dimensions.get("sku") == world["ids"]["code"]]
            assert line.amount == Decimal(amount)
            return {
                "receipt_id": origin["purchase_document_id"], "version": 1, "line_number": 1,
                "source_entry_id": entry.id, "source_line_id": line.id, "amount_byn": amount,
            }

    earlier_share = await inventory_expense_share(earlier_origin, "0.01")
    async with factory() as session:
        earlier_entry = await session.get(Entry, earlier_share["source_entry_id"])
        assert earlier_entry is not None and earlier_entry.posting_date < issue_day
        assert await session.scalar(text("""
            SELECT accounting.rounded_purchase_return_expense_conflict(
                :org,CAST(:before_entry AS integer),CAST(:shares AS jsonb))
        """), {"org": org, "before_entry": None, "shares": json.dumps([earlier_share])}) is False

    _actor(api, world, "wms")
    endpoint, issue = await _one_native_partial(api, world, "2.00")
    issue["operation_date"] = issue_day.isoformat()
    issue["lines"][0]["qty"] = "4.00"
    issue["lines"][0]["origin_slices"] = [_slice(origin, "2.00") for origin in origins]
    shipped = await api.post(endpoint, json=issue)
    assert shipped.status_code == 201, shipped.text
    act = shipped.json()
    [physical] = act["snapshot"]["lines"]
    assert physical["origin_slices"] == [_slice(origin, "2.00") for origin in origins]
    assert await core.event_bus.relay_pending(factory, core.services, event_types=[shipment_auto_post.EVENT_TYPE]) == 1

    today = datetime.now(ZoneInfo("Europe/Minsk")).date()
    accounting_path = f"/accounting/organizations/{org}/shipments/{act['source_key']}"
    basis = await api.get(accounting_path + "/return-basis", params={"cost_as_of": today.isoformat()})
    assert basis.status_code == 200, basis.text
    [basis_line] = basis.json()["lines"]
    lots = {row["receipt_line_id"]: row for row in basis_line["lots"]}
    zero_receipt_line = origins[0]["receipt_line_id"]
    assert lots[zero_receipt_line]["original_cogs_byn"] == "0.00"
    assert lots[origins[1]["receipt_line_id"]]["original_cogs_byn"] == "0.01"
    context = {
        "api": api, "factory": factory, "world": world, "org": org, "today": today,
        "policy_id": policy_id, "acts": [act],
        **await _r998_return_baseline(api, factory, world, act, today),
    }
    intake_basis = await api.get(f"/wms/organizations/{org}/shipments/{act['source_key']}/return-intake-basis")
    assert intake_basis.status_code == 200, intake_basis.text
    context["selected_lot"] = next(
        row for row in intake_basis.json()["lots"] if row["receipt_line_id"] == zero_receipt_line
    )
    prepared = await _r998_receive_return(context, "1.00")

    intake_key = prepared["intake_key"]
    intake_command = {
        "request_key": intake_key, "expected_previous_intake_id": None,
        "warehouse_id": context["selected_lot"]["warehouse_id"], "act_digest": act["digest"],
        "custody_reference": f"Synthetic R998 return {intake_key}",
        "evidence_refs": [f"test:return-tag:{intake_key}"],
        "baseline_record_id": context["baseline"]["record_id"],
        "baseline_record_digest": context["baseline"]["record_digest"],
        "lots": [{key: context["selected_lot"][key] for key in ("line_source", "lot", "receipt_line_id")}
                  | {"accepted_quantity": "1.00"}],
    }
    intake_path = f"/wms/organizations/{org}/shipments/{act['source_key']}/return-intakes"
    _actor(api, world, "wms")
    intake_replay = await api.post(intake_path, json=intake_command)
    assert intake_replay.status_code == 201 and intake_replay.json()["replayed"] is True, intake_replay.text
    assert intake_replay.json()["receipt"]["receipt_id"] == context["latest_intake_id"]

    _actor(api, world, "accounting")
    plan, returned = await _r998_post_return(context, prepared)
    assert plan["totals"]["restored_cost_byn"] == "0.00"
    [return_line] = returned["lines"]
    assert (return_line["receipt_line_id"], return_line["source_movement_id"],
            return_line["original_cogs_byn"], return_line["late_cogs_byn"],
            return_line["restored_cost_byn"]) == (
        zero_receipt_line, origins[0]["source_movement_id"], "0.00", "0.00", "0.00",
    )
    assert len(plan["return_lines"]) == 1 and "quantity_origin" in plan["return_lines"][0]
    assert all(
        line["account"] not in {"41.2", "90.4"}
        for page in plan["postings"] for line in page["posting"]["lines"]
    )
    async with factory() as session:
        [saved_return] = (await session.scalars(select(ShipmentReturnAccountingReceipt).where(
            ShipmentReturnAccountingReceipt.organization_id == org,
            ShipmentReturnAccountingReceipt.source_key == act["source_key"],
        ))).all()
        [saved_sale] = (await session.scalars(select(ShipmentAccountingReceipt).where(
            ShipmentAccountingReceipt.organization_id == org,
            ShipmentAccountingReceipt.source == f"wms:physical-shipment:{org}:{act['source_key']}",
        ))).all()
        assert await session.scalar(text("""
            SELECT count(*) FROM wms.shipment_return_stock_admission
            WHERE organization_id=:org AND intake_request_key=:intake
        """), {"org": org, "intake": intake_key}) == 0
        before_registration = await session.scalar(text("""
            SELECT accounting.weighted_zero_slice_return_origin(
                :org,:shipment,:line_source,:receipt_line,:movement,CAST(:qty AS numeric),:cutoff,:before_entry)
        """), {
            "org": org, "shipment": saved_sale.id, "line_source": physical["source"],
            "receipt_line": zero_receipt_line, "movement": origins[0]["source_movement_id"],
            "qty": "1.00", "cutoff": today, "before_entry": saved_return.anchor_entry_id,
        })
        assert before_registration is not None
        assert Decimal(before_registration["previous_quantity"]) == Decimal("0.00")
        assert await session.scalar(text("""
            SELECT accounting.rounded_purchase_return_expense_conflict(
                :org,:before_entry,CAST(:shares AS jsonb))
        """), {"org": org, "before_entry": saved_return.anchor_entry_id,
               "shares": json.dumps([earlier_share])}) is False
    admission = await _admit_verified_return(context, prepared, returned)
    [admitted_line] = admission["lines"]
    assert (admitted_line["accounting_line_id"], Decimal(admitted_line["quantity"])) == (None, Decimal("1.00"))

    async with factory() as session:
        [saved_return] = (await session.scalars(select(ShipmentReturnAccountingReceipt).where(
            ShipmentReturnAccountingReceipt.organization_id == org,
            ShipmentReturnAccountingReceipt.source_key == act["source_key"],
        ))).all()
        [saved_line] = (await session.scalars(select(ShipmentReturnAccountingLine).where(
            ShipmentReturnAccountingLine.receipt_id == saved_return.id,
        ))).all()
        assert saved_line.accounting_line_id is None and saved_line.restored_cost_byn == Decimal("0.00")
        page_entry_ids = [page["entry_id"] for page in saved_return.snapshot["pages"]]
        posted_lines = (await session.scalars(select(Line).where(Line.entry_id.in_(page_entry_ids)))).all()
        assert posted_lines and all(line.account_code not in {"41.2", "90.4"} for line in posted_lines)
        intake_count = await session.scalar(text("""
            SELECT count(*) FROM wms.shipment_return_intake
            WHERE organization_id=:org AND source_key=:source AND request_key=:request
        """), {"org": org, "source": act["source_key"], "request": intake_key})
        assert intake_count == 1
        admission_count = await session.scalar(text("""
            SELECT count(*) FROM wms.shipment_return_stock_admission a
            JOIN wms.shipment_return_stock_admission_line l ON l.admission_id=a.id
            WHERE a.organization_id=:org AND a.intake_request_key=:intake
              AND l.accounting_line_id IS NULL AND l.quantity=1.00
        """), {"org": org, "intake": intake_key})
        assert admission_count == 1
        stock_move = await session.get(StockMovement, admitted_line["source_movement_id"])
        assert stock_move is not None and stock_move.qty == Decimal("1.00")
        assert (stock_move.kind, stock_move.sku_code, stock_move.warehouse) == (
            "in", world["ids"]["code"], admitted_line["warehouse"],
        )

    _actor(api, world, "wms")
    async with factory() as session:
        later_origin = await _accepted_origin(
            api, session, world["ids"], "1.00", wms_enabled=True,
            arrival_date=date(2026, 9, 4).isoformat(), net_amount="0.07",
            source_dates=(date(2026, 9, 4).isoformat(), date(2026, 9, 4).isoformat()),
        )
    later_world = {**world, "origin": later_origin, "receipt_quantity": "1.00"}
    await _post_receipt_lot_costs(api, factory, org, policy_id, [later_world], on=date(2026, 9, 4))
    later_share = await inventory_expense_share(later_origin, "0.07")
    async with factory() as session:
        [saved_return] = (await session.scalars(select(ShipmentReturnAccountingReceipt).where(
            ShipmentReturnAccountingReceipt.organization_id == org,
            ShipmentReturnAccountingReceipt.source_key == act["source_key"],
        ))).all()
        [later_entry] = (await session.scalars(select(Entry).where(
            Entry.organization_id == org,
            Entry.id == later_share["source_entry_id"],
        ))).all()
        assert later_entry.id > saved_return.anchor_entry_id and later_entry.posting_date > issue_day
        after_return_earlier_purchase = await session.scalar(text("""
            SELECT accounting.rounded_purchase_return_expense_conflict(
                :org,:before_entry,CAST(:shares AS jsonb))
        """), {"org": org, "before_entry": later_entry.id,
               "shares": json.dumps([earlier_share])})
        after_return_later_purchase = await session.scalar(text("""
            SELECT accounting.rounded_purchase_return_expense_conflict(
                :org,:before_entry,CAST(:shares AS jsonb))
        """), {"org": org, "before_entry": later_entry.id,
               "shares": json.dumps([later_share])})
        assert after_return_earlier_purchase is True
        assert after_return_later_purchase is False

    _actor(api, world, "wms")
    endpoint, next_issue = await _one_native_partial(api, world, "2.00")
    assert next_issue["lines"][0]["origin_slices"][0]["receipt_line_id"] == origins[1]["receipt_line_id"]
    next_issue["operation_date"] = today.isoformat()
    next_issue["lines"][0]["qty"] = "2.00"
    next_issue["lines"][0]["origin_slices"] = [_slice(origins[1], "2.00")]
    next_shipment = await api.post(endpoint, json=next_issue)
    assert next_shipment.status_code == 201, next_shipment.text
    next_act = next_shipment.json()
    [next_physical] = next_act["snapshot"]["lines"]
    assert next_physical["origin_slices"] == [_slice(origins[1], "2.00")]
    assert next_act["snapshot"]["document_id"] == act["snapshot"]["document_id"] == world["document_id"]
    assert await core.event_bus.relay_pending(factory, core.services,
                                               event_types=[shipment_auto_post.EVENT_TYPE]) == 1
    retry = await api.post(endpoint, json=next_issue)
    assert retry.status_code == 201 and retry.json() == next_act, retry.text
    assert await core.event_bus.relay_pending(factory, core.services,
                                               event_types=[shipment_auto_post.EVENT_TYPE]) == 0

    next_source = f"wms:physical-shipment:{org}:{next_act['source_key']}"
    async with factory() as session:
        [next_receipt] = (await session.scalars(select(ShipmentAccountingReceipt).where(
            ShipmentAccountingReceipt.organization_id == org,
            ShipmentAccountingReceipt.source == next_source,
        ))).all()
        await session.execute(text("SELECT accounting.validate_weighted_shipment_costs(:receipt_id)"),
                              {"receipt_id": next_receipt.id})
        [next_cost] = next_receipt.snapshot["costs"]
        assert (Decimal(next_cost["book_quantity"]), next_cost["book_value_byn"],
                Decimal(next_cost["issue_quantity"]), next_cost["issue_cost_byn"]) == (
            Decimal("9.00"), "0.10", Decimal("2.00"), "0.02",
        ), ("weighted_pool_after_zero_return", next_cost)
        event_scope = {
            "org": org, "account": "41.2", "warehouse": origins[1]["warehouse_name"],
            "sku": world["ids"]["code"], "on": today,
        }
        pool_events = text("""
            SELECT side,quantity,registration_token,source_id
            FROM accounting.weighted_zero_return_events(:org,:account,:warehouse,:sku,:on,:before_entry)
        """)
        [included] = (await session.execute(
            pool_events, {**event_scope, "before_entry": next_receipt.anchor_entry_id},
        )).all()
        assert included[:2] == ("debit", Decimal("1.00"))
        assert saved_return.anchor_entry_id < included.registration_token < next_receipt.anchor_entry_id
        admission_line_id = await session.scalar(text("""
            SELECT l.id FROM wms.shipment_return_stock_admission a
            JOIN wms.shipment_return_stock_admission_line l ON l.admission_id=a.id
            WHERE a.organization_id=:org AND a.intake_request_key=:intake
                AND l.source_movement_id=:movement_id
        """), {"org": org, "intake": intake_key, "movement_id": admitted_line["source_movement_id"]})
        assert included.source_id == admission_line_id
        excluded = await session.execute(pool_events, {**event_scope, "before_entry": included.registration_token})
        assert excluded.first() is None
        posted_lines = (await session.scalars(select(Line).where(
            Line.entry_id == next_receipt.anchor_entry_id,
        ))).all()
        [inventory_credit] = [line for line in posted_lines if line.account_code == "41.2" and line.side == "credit"]
        [cost_debit] = [line for line in posted_lines if line.account_code == "90.4" and line.side == "debit"]
        assert (inventory_credit.amount, inventory_credit.quantity, inventory_credit.dimensions["lot"]) == (
            Decimal("0.02"), Decimal("2.00"), purchase_lot,
        )
        assert cost_debit.amount == Decimal("0.02")
        assert await session.scalar(select(func.count()).select_from(ShipmentAccountingReceipt).where(
            ShipmentAccountingReceipt.organization_id == org, ShipmentAccountingReceipt.source == next_source,
        )) == 1
        assert await session.scalar(select(func.count()).select_from(Entry).where(
            Entry.organization_id == org, Entry.source == next_source, Entry.operation == "inventory_sale",
        )) == 1
        lot_query = InventoryLotQuery(
            policy_id=policy_id, posting_date=today, account="41.2", warehouse=event_scope["warehouse"],
            sku=event_scope["sku"],
        )
        lots = (await inventory_cost.available_lots(session, org, lot_query))["lots"]
        [return_lot] = [lot for lot in lots if lot["lot"] == admitted_line["lot"]]
        assert (Decimal(return_lot["book_quantity"]), return_lot["book_value_byn"], return_lot["selectable"]) == (
            Decimal("1.00"), "0.01", False,
        )
        assert sum(Decimal(lot["book_quantity"]) for lot in lots) == Decimal("7.00")
        assert sum(Decimal(lot["book_value_byn"]) for lot in lots) == Decimal("0.08")

    _actor(api, world, "accounting")
    report_path = f"/accounting/organizations/{org}/reports"
    report = await api.get(report_path, params={"start": first_day.isoformat(), "end": today.isoformat()})
    assert report.status_code == 200, report.text
    sku_balances = [
        row for row in report.json()["trial_balance"] if row["account"] == "41.2"
        and row["dimensions"].get("warehouse") == event_scope["warehouse"]
        and row["dimensions"].get("sku") == event_scope["sku"]
    ]
    [returned_balance] = [row for row in sku_balances if row["dimensions"]["lot"] == admitted_line["lot"]]
    assert (returned_balance["debit"], returned_balance["credit"], returned_balance["closing"]) == (
        "0.00", "0.00", "0.00",
    )
    assert Decimal(returned_balance["quantity_debit"]) == Decimal("1.00")
    assert Decimal(returned_balance["quantity_closing"]) == Decimal("1.00")
    assert sum(Decimal(row["quantity_closing"]) for row in sku_balances) == Decimal("7.00")
    assert sum(Decimal(row["closing"]) for row in sku_balances) == Decimal("0.08")

    import runpy

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy.exc import DBAPIError

    from modules.accounting.models import Audit

    _, resale_act = await _resell_returned_unit(api, factory, world, admitted_line, today, template_code)
    resale_source = f"wms:physical-shipment:{org}:{resale_act['source_key']}"
    async with factory() as session:
        new_receipt = await session.scalar(select(ShipmentAccountingReceipt).where(
            ShipmentAccountingReceipt.organization_id == org, ShipmentAccountingReceipt.source == resale_source,
        ))
        reason = await session.scalar(select(Audit.detail["code"].as_string()).where(
            Audit.organization_id == org, Audit.action == "shipment_auto_held",
            Audit.detail["source"].as_string() == resale_source,
        ).order_by(Audit.id.desc()).limit(1))
        assert new_receipt is not None, ("weighted_returned_lot_resale_automatic", reason)
        await session.execute(text("SELECT accounting.validate_weighted_shipment_costs(:receipt_id)"),
                              {"receipt_id": new_receipt.id})
        [inventory_line] = (await session.scalars(select(Line).where(
            Line.entry_id == new_receipt.anchor_entry_id, Line.account_code == "41.2", Line.side == "credit",
        ))).all()
        assert (inventory_line.quantity, inventory_line.amount, inventory_line.dimensions["lot"]) == (
            Decimal("1.00"), Decimal("0.01"), admitted_line["lot"],
        )

        [resale_cost] = new_receipt.snapshot["costs"]
        [resale_layer] = resale_cost["inventory_layers"]
        assert (Decimal(resale_cost["book_quantity"]), resale_cost["book_value_byn"]) == (Decimal("7.00"), "0.08")
        assert resale_layer["origin_kind"] == "weighted_zero_return"
        assert resale_layer["return_admission_line_id"] == admission_line_id
        assert resale_layer["registration_token"] == included.registration_token
        assert resale_layer["source_entry_id"] is None and resale_layer["source_line_id"] is None
        availability = (await session.execute(text("""
            SELECT accounting.weighted_zero_return_shipment_source(:org,:admission,:on,:before_entry)
        """), {"org": org, "admission": admission_line_id, "on": today, "before_entry": None})).scalar_one()
        assert Decimal(availability["consumed_quantity"]) == Decimal("1.00")
        assert Decimal(availability["available_quantity"]) == 0
        events_after_sale = (await session.execute(pool_events, {**event_scope, "before_entry": None})).all()
        assert [event[:2] for event in events_after_sale] == [("debit", Decimal("1.00"))]
        after_resale = (await inventory_cost.available_lots(session, org, lot_query))["lots"]
        assert sum(Decimal(lot["book_quantity"]) for lot in after_resale) == Decimal("6.00")
        assert sum(Decimal(lot["book_value_byn"]) for lot in after_resale) == Decimal("0.07")
        assert await session.scalar(select(func.count()).select_from(ShipmentAccountingReceipt).where(
            ShipmentAccountingReceipt.organization_id == org, ShipmentAccountingReceipt.source == resale_source,
        )) == 1
        migration = runpy.run_path("migrations/versions/0397_weighted_zero_return_shipment.py")
        connection = await session.connection()

        def downgrade_weighted_resale(sync_connection):
            with Operations.context(MigrationContext.configure(sync_connection)):
                migration["downgrade"]()

        with pytest.raises(DBAPIError, match="Cannot downgrade posted weighted zero-return shipments"):
            async with connection.begin_nested():
                await connection.run_sync(downgrade_weighted_resale)

    _actor(api, world, "accounting")
    resale_report = await api.get(report_path, params={"start": first_day.isoformat(), "end": today.isoformat()})
    assert resale_report.status_code == 200, resale_report.text
    balances = [row for row in resale_report.json()["trial_balance"] if row["account"] == "41.2"
                and row["dimensions"].get("warehouse") == event_scope["warehouse"]
                and row["dimensions"].get("sku") == event_scope["sku"]]
    [sold_return] = [row for row in balances if row["dimensions"]["lot"] == admitted_line["lot"]]
    assert (Decimal(sold_return["quantity_debit"]), Decimal(sold_return["quantity_credit"]),
            Decimal(sold_return["quantity_closing"])) == (Decimal("1.00"), Decimal("1.00"), Decimal("0.00"))
    assert sum(Decimal(row["quantity_closing"]) for row in balances) == Decimal("6.00")
    assert sum(Decimal(row["closing"]) for row in balances) == Decimal("0.07")
