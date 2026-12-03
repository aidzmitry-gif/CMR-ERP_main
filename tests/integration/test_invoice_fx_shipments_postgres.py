"""Read and post partial foreign shipments from their issued invoice and lots."""

from datetime import date
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import select

from core.domain.models import Sku
from core.domain.reference import Currency
from modules.accounting.models import Account, Line, Policy, ShipmentAccountingReceipt
from modules.sales.models import ContractTemplate, DealDocument, DealItem
from modules.wms.models import StockMovement
from tests.accounting.test_fx_bank_quarter_boundaries_postgres import save_synthetic_rate
from tests.accounting.test_fx_revaluation import _policy
from tests.accounting.test_postgres import pg_factory  # noqa: F401
from tests.integration._invoice_issue_quarter import (
    ACCOUNTS,
    _accepted_origin,
    _native_invoice,
    _post_receipt_lot_costs,
    _preview,
    _slice,
    seed_shipment_accounts,
)
from tests.integration.test_invoice_issuance_postgres import issuance_pg  # noqa: F401
from tests.test_invoice_issuance import command, create, seed


async def test_partial_fx_shipments_keep_one_invoice_amount_and_tax_to_the_cent(issuance_pg):  # noqa: F811
    api, factory = issuance_pg
    arrival = date(2026, 9, 2)
    shipment_day = date(2026, 9, 10)
    second_world = {}

    async def seed_fx(client, session, **kwargs):
        ids, base = await seed(client, session, **kwargs)
        second = Sku(code=ids["code"] + "B", title="Synthetic zero-VAT item", unit="шт")
        session.add_all((second, Currency(code="USD", title="Synthetic USD")))
        await session.flush()
        second_item = DealItem(deal_id=ids["deal"], sku_id=second.id, qty=Decimal("3"))
        session.add(second_item)
        await session.flush()
        base.update(currency="USD", pricing=[
            {"item_id": ids["item"], "unit_price_net": "0.03", "vat_rate": "20.00"},
            {"item_id": second_item.id, "unit_price_net": "0.03", "vat_rate": "0.00"},
        ])
        second_ids = {**ids, "sku": second.id, "code": second.code}
        await session.commit()
        second_origin = await _accepted_origin(
            client, session, second_ids, "3.00", arrival_date=arrival.isoformat(), wms_enabled=True,
        )
        second_world.update(ids=second_ids, origin=second_origin, receipt_quantity="3.00")
        return ids, base

    async def issue_fx(ids, base):
        profile = await api.post(f"/accounting/organizations/{ids['org']}/seller-profiles", json={
            "source_key": "synthetic-usd-seller", "expected_revision": 1, "effective_from": "2026-02-01",
            "currency": "USD", "address": "Bound address", "account": "USD TEST", "bank": "TEST BANK",
            "bik": "TEST BIK", "director": "Synthetic director", "evidence": "Synthetic USD seller",
            "confirmed": True,
        })
        assert profile.status_code == 201, profile.text
        body, preview = await command(api, ids, base, key=str(uuid4()))
        async with factory() as units:
            origins = {row.sku_code: row for row in await units.scalars(select(StockMovement).where(
                StockMovement.organization_id == ids["org"], StockMovement.warehouse == "NATIVE",
                StockMovement.receipt_line_id.is_not(None),
            ))}
            body["allocations"] = [
                {"line_no": line["line_no"], "warehouse": "NATIVE", "qty": line["qty"],
                 "origin_slices": [{"source_movement_id": origins[line["sku_code"]].id,
                                    "receipt_line_id": origins[line["sku_code"]].receipt_line_id, "qty": line["qty"]}]}
                for line in preview["lines"]
            ]
        return await create(api, ids, body)

    async with factory() as session:
        world = await _native_invoice(
            api, session, invoice_qty="3.00", origin_qty="3.00", wms_enabled=True,
            arrival_date=arrival.isoformat(), seed_sale=seed_fx, issue_sale=issue_fx,
        )
    world["receipt_quantity"] = "3.00"
    world["identity"] = {"expected_version": world["response"].json()["document"]["version"],
                         "expected_content_sha256": world["response"].json()["content_sha256"]}
    org = world["ids"]["org"]
    async with factory.begin() as session:
        session.add(ContractTemplate(code="fx-partial-test", name="Synthetic foreign contract",
                                     body="<p>{{number}}</p><p>{{total}}</p>"))
        invoice = await session.get(DealDocument, world["document_id"])
        assert invoice.snapshot_json["currency"] == "USD" and Decimal(str(invoice.amount)) == Decimal("0.20")
        snapshot = invoice.snapshot_json
    core = api._transport.app.state.core
    core.config = core.config.model_copy(update={
        "seller_name": snapshot["seller"]["name"], "seller_unp": snapshot["seller"]["unp"],
    })
    deal = f"/sales/deals/{world['ids']['deal']}"
    response = await api.patch(deal, json={"counterparty_id": snapshot["buyer"]["counterparty_id"]})
    assert response.status_code == 200, response.text
    contract = await api.post(deal + "/contract", json={"template_code": "fx-partial-test"})
    assert contract.status_code == 201, contract.text
    contract_id = contract.json()["id"]
    approved = await api.post(f"/sales/documents/{contract_id}/decide", json={"approved": True})
    assert approved.status_code == 200, approved.text
    package = await api.post(deal + "/send-package", json={"invoice_id": world["document_id"], "contract_id": contract_id})
    assert package.status_code == 200 and not package.json()["sent"], package.text

    await seed_shipment_accounts(factory, org)
    async with factory() as session:
        base_policy_id = await _policy(session, org, monetary_accounts=("62",))
        base_policy = await session.get(Policy, base_policy_id)
        old_buyer = await session.scalar(select(Account).where(Account.organization_id == org, Account.code == "62"))
        session.add(Account(
            organization_id=org, code="62", title=old_buyer.title, valid_from=date(2026, 7, 1),
            category="asset", required_dimensions=[], currency_tracking=True, quantity_tracking=False,
            cash=False, normative_ref="Synthetic buyer account",
        ))
        policy = Policy(
            organization_id=org, effective_from=date(2026, 7, 1), reference="Synthetic currency shipment policy",
            inventory_method="specific", allocation_basis="direct_cost", depreciation_method="straight_line",
            normative_reference="Synthetic only", normative_verified=True, approved_by="issuer",
            currency_revaluation=base_policy.currency_revaluation,
            document_posting={"purchase": {}, "sales": dict(ACCOUNTS)},
        )
        session.add(policy)
        await save_synthetic_rate(session, shipment_day, "312.50")
        await session.commit()
        policy_id = policy.id
    await _post_receipt_lot_costs(api, factory, org, policy_id, [world, second_world], on=arrival)

    confirmations = []
    for gross_byn, net_byn, tax_byn in [("0.22", "0.20", "0.02"), ("0.19", "0.17", "0.02"), ("0.21", "0.19", "0.02")]:
        prefix, identity, basis = await _preview(api, world, "wms")
        shipment = await api.post(prefix, json={
            **identity, "source_key": str(uuid4()), "operation_date": shipment_day.isoformat(),
            "expected_reservation_digest": basis["reservation_digest"],
            "expected_remaining_digest": basis["remaining_digest"], "expected_physical_digest": basis["physical_digest"],
            "execution_context": basis["execution_context"], "evidence": "Synthetic partial foreign shipment",
            "lines": [{"line_no": row["line_no"], "warehouse": row["warehouse"], "qty": "1.00",
                       "origin_slices": [_slice(row["reserved_origin_slices"][0], "1.00")]}
                      for row in basis["lines"]],
        })
        assert shipment.status_code == 201, shipment.text
        path = f"/accounting/organizations/{org}/shipments/{shipment.json()['source_key']}"
        review = await api.get(path + "/fx-posting-preview")
        assert review.status_code == 200, review.text
        preview = review.json()
        value = preview["valuation"]
        assert tuple(value["totals"][key] for key in ("gross_byn", "net_byn", "vat_byn")) == (gross_byn, net_byn, tax_byn)
        assert [Decimal(row["vat_byn"]) for row in value["lines"] if Decimal(row["vat_rate"]) == 0] == [Decimal(0)]
        request = {"expected_basis_digest": preview["basis_digest"]}
        posted = await api.post(path + "/fx-confirm", json=request)
        assert posted.status_code == 201, posted.text
        confirmations.append((path, request, posted.json()))

    path, request, original = confirmations[1]
    replay = await api.post(path + "/fx-confirm", json=request)
    assert replay.status_code == 201 and replay.json() == original, replay.text
    entry_ids = {entry_id for _, _, confirmation in confirmations for entry_id in confirmation["entry_ids"]}
    async with factory() as session:
        receipts = (await session.scalars(select(ShipmentAccountingReceipt).where(
            ShipmentAccountingReceipt.organization_id == org,
        ))).all()
        assert len(receipts) == 3
        lines = (await session.scalars(select(Line).where(Line.entry_id.in_(entry_ids)))).all()
        receivables = [row for row in lines if row.account_code == "62"]
        principal = [row for row in receivables if row.currency == "USD"]
        carries = [row for row in receivables if row.currency == "BYN"]
        assert len(principal) == 6 and all(row.side == "debit" for row in principal)
        assert sum(row.original_amount for row in principal) == Decimal("0.20")
        assert sorted((row.side, row.amount) for row in carries) == [
            ("credit", Decimal("0.01")), ("debit", Decimal("0.01")),
        ]
        assert sum(row.amount for row in lines if row.account_code == "90.1") == Decimal("0.62")
        assert sum(row.amount for row in lines if row.account_code == "68.2") == Decimal("0.06")
