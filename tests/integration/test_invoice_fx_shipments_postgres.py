"""Read and post partial foreign shipments from their issued invoice and lots."""

from datetime import date, datetime
from decimal import Decimal
from uuid import uuid4
from zoneinfo import ZoneInfo

from httpx import AsyncClient, MockTransport, Response
from sqlalchemy import func, select

from core.domain.models import Sku
from core.domain.reference import Currency
from core.services import nbrb
from modules.accounting import bank_import, shipment_auto_post
from modules.accounting.models import (
    Account,
    BankImportReceipt,
    Entry,
    Line,
    Policy,
    ShipmentAccountingReceipt,
)
from modules.sales.models import ContractTemplate, DealDocument, DealItem
from modules.wms.models import StockMovement
from tests.accounting.test_bank_import import map_source as map_bank_source
from tests.accounting.test_fx_bank_quarter_boundaries_postgres import save_synthetic_rate
from tests.accounting.test_fx_bank_quarter_boundaries_postgres import source as fx_bank_source
from tests.accounting.test_fx_bank_settlement_preview import command as fx_bank_command
from tests.accounting.test_fx_revaluation import _policy
from tests.accounting.test_postgres import pg_factory  # noqa: F401
from tests.integration._invoice_issue_quarter import (
    ACCOUNTS,
    _accepted_origin,
    _actor,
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


async def test_partial_fx_customer_return_preview_keeps_fx_liability_without_refund(issuance_pg):  # noqa: F811
    api, factory = issuance_pg
    arrival = date(2026, 9, 2)
    shipment_day = date(2026, 9, 10)
    payment_day = date(2026, 9, 12)
    return_day = datetime.now(ZoneInfo("Europe/Minsk")).date()

    async def seed_fx(client, session, **kwargs):
        ids, base = await seed(client, session, **kwargs)
        session.add(Currency(code="USD", title="Synthetic USD"))
        await session.flush()
        base.update(currency="USD", pricing=[
            {"item_id": ids["item"], "unit_price_net": "10.00", "vat_rate": "0.00"},
        ])
        await session.commit()
        return ids, base

    async def issue_fx(ids, base):
        profile = await api.post(f"/accounting/organizations/{ids['org']}/seller-profiles", json={
            "source_key": f"synthetic-fx-return-seller:{uuid4()}", "expected_revision": 1,
            "effective_from": "2026-02-01", "currency": "USD", "address": "Bound address",
            "account": "USD TEST", "bank": "TEST BANK", "bik": "TEST BIK",
            "director": "Synthetic director", "evidence": "Synthetic USD return seller", "confirmed": True,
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
                                    "receipt_line_id": origins[line["sku_code"]].receipt_line_id,
                                    "qty": line["qty"]}]}
                for line in preview["lines"]
            ]
        return await create(api, ids, body)

    async with factory() as session:
        world = await _native_invoice(
            api, session, invoice_qty="10.00", origin_qty="10.00", wms_enabled=True,
            arrival_date=arrival.isoformat(), seed_sale=seed_fx, issue_sale=issue_fx,
        )
    world["receipt_quantity"] = "10.00"
    world["identity"] = {
        "expected_version": world["response"].json()["document"]["version"],
        "expected_content_sha256": world["response"].json()["content_sha256"],
    }
    org = world["ids"]["org"]
    async with factory.begin() as session:
        invoice = await session.get(DealDocument, world["document_id"])
        assert invoice.snapshot_json["currency"] == "USD" and Decimal(str(invoice.amount)) == Decimal("100.00")
        snapshot = invoice.snapshot_json
        template_code = f"fx-return-{uuid4().hex[:8]}"
        session.add(ContractTemplate(
            code=template_code, name="Synthetic foreign return contract",
            body="<p>{{number}}</p><p>{{total}}</p>",
        ))
    core = api._transport.app.state.core
    core.config = core.config.model_copy(update={
        "seller_name": snapshot["seller"]["name"], "seller_unp": snapshot["seller"]["unp"],
    })
    deal = f"/sales/deals/{world['ids']['deal']}"
    linked = await api.patch(deal, json={"counterparty_id": snapshot["buyer"]["counterparty_id"]})
    assert linked.status_code == 200, linked.text
    contract = await api.post(deal + "/contract", json={"template_code": template_code})
    assert contract.status_code == 201, contract.text
    approved = await api.post(f"/sales/documents/{contract.json()['id']}/decide", json={"approved": True})
    assert approved.status_code == 200, approved.text
    package = await api.post(deal + "/send-package", json={
        "invoice_id": world["document_id"], "contract_id": contract.json()["id"],
    })
    assert package.status_code == 200 and not package.json()["sent"], package.text

    await seed_shipment_accounts(factory, org)
    async with factory() as session:
        session.add(Account(
            organization_id=org, code="51", title="Synthetic USD cash", valid_from=date(2026, 7, 1),
            category="asset", required_dimensions=[], currency_tracking=True, quantity_tracking=False,
            cash=True, normative_ref="Synthetic foreign bank account",
        ))
        await session.flush()
        base_policy_id = await _policy(session, org, monetary_accounts=("51", "62"))
        base_policy = await session.get(Policy, base_policy_id)
        old_buyer = await session.scalar(select(Account).where(
            Account.organization_id == org, Account.code == "62",
        ))
        session.add(Account(
            organization_id=org, code="62", title=old_buyer.title, valid_from=date(2026, 7, 1),
            category="asset", required_dimensions=[], currency_tracking=True, quantity_tracking=False,
            cash=False, normative_ref="Synthetic buyer account",
        ))
        policy = Policy(
            organization_id=org, effective_from=date(2026, 7, 1), reference="Synthetic FX return policy",
            inventory_method="specific", allocation_basis="direct_cost", depreciation_method="straight_line",
            normative_reference="Synthetic only", normative_verified=True, approved_by="issuer",
            currency_revaluation={
                **base_policy.currency_revaluation,
                "settlement_allocation": "proportional_carrying",
                "settlement_rate_date": "posting_date",
            },
            document_posting={"purchase": {}, "sales": dict(ACCOUNTS), "auto_post_shipments": True},
        )
        session.add(policy)
        await session.commit()
        policy_id = policy.id
    await _post_receipt_lot_costs(api, factory, org, policy_id, [world], on=arrival)

    prefix, identity, basis = await _preview(api, world, "wms")
    shipment_line, = basis["lines"]
    shipment = await api.post(prefix, json={
        **identity, "source_key": str(uuid4()), "operation_date": shipment_day.isoformat(),
        "expected_reservation_digest": basis["reservation_digest"],
        "expected_remaining_digest": basis["remaining_digest"],
        "expected_physical_digest": basis["physical_digest"],
        "execution_context": basis["execution_context"], "evidence": "Synthetic full USD shipment",
        "lines": [{
            "line_no": shipment_line["line_no"], "warehouse": shipment_line["warehouse"], "qty": "10.00",
            "origin_slices": [_slice(shipment_line["reserved_origin_slices"][0], "10.00")],
        }],
    })
    assert shipment.status_code == 201, shipment.text
    act = shipment.json()
    shipment_path = f"/accounting/organizations/{org}/shipments/{act['source_key']}"
    source = f"wms:physical-shipment:{org}:{act['source_key']}"
    shipment_accounting = select(ShipmentAccountingReceipt).where(
        ShipmentAccountingReceipt.organization_id == org, ShipmentAccountingReceipt.source == source,
    )
    shipment_entries = select(Entry.id).where(
        Entry.organization_id == org,
        (Entry.source == source) | Entry.source.startswith(f"{source}:part:"),
    )
    bus = core.event_bus
    assert await bus.relay_pending(factory, core.services, event_types={shipment_auto_post.EVENT_TYPE}) == 1
    async with factory() as session:
        assert await shipment_auto_post.automation_for_closing(session, org, act["source_key"]) == {
            "state": "awaiting_quote", "currency": "USD", "rate_date": shipment_day,
        }
        assert await nbrb.quotes_requested(session, ["USD"], shipment_day)
        assert await session.scalar(shipment_accounting) is None
        assert (await session.scalars(shipment_entries)).all() == []

    def fake_nbrb(request):
        assert request.url.params["ondate"] == shipment_day.isoformat()
        assert request.url.path.endswith("/USD")
        return Response(200, json={
            "Cur_Abbreviation": "USD", "Date": shipment_day.isoformat(),
            "Cur_OfficialRate": "300.00", "Cur_Scale": 100,
        })

    async with AsyncClient(transport=MockTransport(fake_nbrb)) as provider, factory.begin() as session:
        await nbrb.quote(session, "USD", shipment_day, client=provider)
        quote = await nbrb.cached_quote(session, "USD", shipment_day)
        assert quote is not None
        bus.emit(session, nbrb.QUOTE_AVAILABLE, {
            "currency": "USD", "rate_date": shipment_day.isoformat(), "audit_id": quote["audit_id"],
        })
    assert await bus.relay_pending(factory, core.services, event_types={nbrb.QUOTE_AVAILABLE}) == 2
    async with factory() as session:
        assert await shipment_auto_post.automation_for_closing(session, org, act["source_key"]) == {"state": "queued"}
    posting_preview = await api.get(shipment_path + "/fx-posting-preview")
    assert posting_preview.status_code == 200, posting_preview.text
    assert posting_preview.json()["valuation"]["totals"]["gross_byn"] == "300.00"
    assert await bus.relay_pending(factory, core.services, event_types={shipment_auto_post.RETRY_EVENT}) == 1
    assert await bus.relay_pending(factory, core.services, event_types={shipment_auto_post.RETRY_EVENT}) == 0

    document_ref = f"sales:document:{world['document_id']}"
    async with factory() as session:
        posted = (await session.scalars(shipment_accounting)).one()
        assert (posted.act_digest, posted.actor) == (act["digest"], shipment_auto_post.ACTOR)
        entry_ids = {row["entry_id"] for row in posted.snapshot["pages"]}
        assert posted.anchor_entry_id in entry_ids
        assert set((await session.scalars(shipment_entries)).all()) == entry_ids
        receivable = await session.scalar(select(Line).join(Entry, Line.entry_id == Entry.id).where(
            Entry.organization_id == org, Line.account_code == "62", Line.currency == "USD",
            Line.dimensions["settlement_document"].as_string() == document_ref,
        ))
        assert receivable is not None
        settlement_dimensions = receivable.dimensions
        invoice = await session.get(DealDocument, world["document_id"])
        payer_unp = invoice.snapshot_json["buyer"]["unp"]

    async with factory() as session:
        source = await fx_bank_source(
            session, org, amount="60.00", on=payment_day, payer_unp=payer_unp, commit=False,
        )
        await map_bank_source(session, org, source)
        payment = fx_bank_command(
            policy_id, source, settlement_account="62", posting_date=payment_day.isoformat(),
            rate_date=payment_day.isoformat(),
        )
        payment.update(
            request_key=str(uuid4()), cash_activity="operating",
            explanation="Synthetic USD payment allocated to the issued invoice",
            settlement_dimensions=settlement_dimensions,
            rate={**payment["rate"], "rate": "3.00"},
        )
        draft = await bank_import.prepare(session, org, bank_import.BankImportInput.model_validate(payment))
        payment_receipt = await bank_import.confirm(
            session, org,
            bank_import.BankImportConfirmInput(
                **payment, basis_digest=draft["basis_digest"], digest=draft["digest"],
            ),
            "issuer",
        )
        await session.commit()
    async with factory() as session:
        payment_lines = (await session.scalars(select(Line).where(
            Line.entry_id == payment_receipt.entry_id, Line.account_code == "62",
        ))).all()
        payment_line, = payment_lines
        assert (payment_line.side, payment_line.currency, payment_line.original_amount, payment_line.amount) == (
            "credit", "USD", Decimal("60.00"), Decimal("180.00"),
        )

    return_basis_response = await api.get(shipment_path + "/return-basis")
    assert return_basis_response.status_code == 200, return_basis_response.text
    return_basis = return_basis_response.json()
    return_line, = return_basis["lines"]
    lot, = return_line["lots"]
    history = await api.get(shipment_path + "/return-reconciliation")
    assert history.status_code == 200, history.text
    attestation = await api.post(shipment_path + "/return-reconciliation", json={
        "request_key": str(uuid4()),
        "expected_previous_record_id": history.json()["latest_recorded_record_id"],
        "act_digest": act["digest"], "cutoff_date": return_day.isoformat(),
        "attestation_reason": "Synthetic zero returns before partial USD return admission",
        "evidence_refs": ["test:fx-return-zero-baseline"],
        "lots": [{key: lot[key] for key in ("line_source", "lot", "receipt_line_id")}
                 | {"confirmed_return_quantity": "0"}],
    })
    assert attestation.status_code == 201, attestation.text
    baseline = attestation.json()["record"]
    _actor(api, world, "wms")
    intake_basis = await api.get(
        f"/wms/organizations/{org}/shipments/{act['source_key']}/return-intake-basis",
    )
    assert intake_basis.status_code == 200 and intake_basis.json()["post_eligible"], intake_basis.text
    intake_lot = intake_basis.json()["lots"][0]
    intake_key = str(uuid4())
    intake_path = f"/wms/organizations/{org}/shipments/{act['source_key']}/return-intakes"
    intake = await api.post(intake_path, json={
        "request_key": intake_key, "expected_previous_intake_id": None,
        "warehouse_id": intake_lot["warehouse_id"], "act_digest": act["digest"],
        "custody_reference": "Synthetic admitted partial FX return",
        "evidence_refs": ["test:fx-return-intake"],
        "baseline_record_id": baseline["record_id"], "baseline_record_digest": baseline["record_digest"],
        "lots": [{key: intake_lot[key] for key in ("line_source", "lot", "receipt_line_id")}
                 | {"accepted_quantity": "8.00"}],
    })
    assert intake.status_code == 201, intake.text
    quality_path = f"{intake_path}/{intake_key}/quality"
    pending = await api.get(quality_path)
    assert pending.status_code == 200, pending.text
    intake_line, = pending.json()["lines"]
    quality = await api.post(quality_path, json={
        "request_key": str(uuid4()), "warehouse_id": intake_lot["warehouse_id"],
        "expected_intake_digest": intake.json()["receipt"]["record_digest"],
        "expected_state": "pending", "decision_reason": "Synthetic FX return quality check",
        "evidence_refs": ["test:fx-return-quality"],
        "lines": [{
            "intake_line_id": intake_line["intake_line_id"], "line_source": intake_line["line_source"],
            "lot": intake_line["lot"], "receipt_line_id": intake_line["receipt_line_id"],
            "source_movement_id": intake_line["source_movement_id"],
            "expected_quantity": intake_line["expected_quantity"],
            "ready_for_available_stock_quantity": intake_line["expected_quantity"],
            "rework_quantity": "0", "return_to_supplier_quantity": "0", "writeoff_quantity": "0",
        }],
    })
    assert quality.status_code == 201, quality.text
    assert quality.json()["stock_effect"] is False and quality.json()["accounting_effect"] is False

    selection = {
        "act_digest": act["digest"], "settlement_on": return_day.isoformat(),
        "lines": [{"line_source": lot["line_source"], "lot": lot["lot"],
                   "receipt_line_id": lot["receipt_line_id"], "quantity": "8.00"}],
    }

    async def ledger_snapshot():
        async with factory() as session:
            entries = (await session.execute(select(
                Entry.id, Entry.source, Entry.operation, Entry.rule_version, Entry.digest, Entry.posting_date,
            ).where(Entry.organization_id == org).order_by(Entry.id))).all()
            lines = (await session.execute(select(
                Line.id, Line.entry_id, Line.account_code, Line.side, Line.amount, Line.original_amount,
                Line.currency, Line.dimensions,
            ).join(Entry, Line.entry_id == Entry.id).where(Entry.organization_id == org).order_by(Line.id))).all()
            bank_receipts = await session.scalar(select(func.count()).select_from(BankImportReceipt).where(
                BankImportReceipt.organization_id == org,
            ))
            return entries, lines, bank_receipts

    before_preview = await ledger_snapshot()
    missing_rate = await api.post(shipment_path + "/return-preview", json=selection)
    assert missing_rate.status_code == 409 and "сохранённый курс НБРБ" in missing_rate.text, missing_rate.text
    assert await ledger_snapshot() == before_preview
    async with factory() as session:
        await save_synthetic_rate(session, return_day, "310.00")
        await session.commit()

    first = await api.post(shipment_path + "/return-preview", json=selection)
    assert first.status_code == 200, first.text
    result = first.json()
    settlement = result["settlement"]
    assert (result["totals"]["gross_original"], result["totals"]["gross_byn"]) == ("80.00", "240.00")
    assert (settlement["debt_before_original"], settlement["debt_before_byn"]) == ("40.00", "120.00")
    assert (settlement["debt_reduction_original"], settlement["debt_reduction_byn"]) == ("40.00", "120.00")
    assert (settlement["refund_liability_original"], settlement["refund_liability_byn"]) == ("40.00", "124.00")
    assert settlement["exchange_result_byn"] == "-4.00"
    assert await ledger_snapshot() == before_preview

    repeated = await api.post(shipment_path + "/return-preview", json=selection)
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["settlement"]["basis_digest"] == settlement["basis_digest"]
    assert repeated.json() == result
    assert await ledger_snapshot() == before_preview
