"""Shared accepted synthetic fixtures for native invoice shipment scenarios."""

from copy import deepcopy
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from uuid import uuid4

from sqlalchemy import func, select

from core.domain.models import Counterparty, Sku, User
from core.services.auth import CurrentUser
from modules.accounting import automatic_shipments, models, service
from modules.accounting.models import AccessGrant, Account, Entry, ShipmentAccountingReceipt
from modules.accounting.schemas import PostingInput
from modules.accounting.shipment_preview import ShipmentPlanInput
from modules.hr.models import Employee
from modules.procurement.models import PurchaseOrder, PurchaseOrderLine, Supplier
from modules.procurement.ownership import PurchaseOwnership
from modules.sales.invoice_issuance import verified_receipt
from modules.sales.models import DealDocument
from modules.wms.models import (
    ReceiptLine,
    StockMovement,
    WarehouseDirectory,
    WarehouseEmployeeAccess,
)
from modules.wms.primary_receipts import PrimaryReceiptCommand, create_from_primary
from tests.accounting.test_automatic_shipments import ACCOUNTS
from tests.accounting.test_closing_policy import policy_body
from tests.accounting.test_closing_policy import seed_accounts as seed_closing_accounts
from tests.accounting.test_procurement_receipt_drafts import document as procurement_document
from tests.test_invoice_issuance import command as issue_command
from tests.test_invoice_issuance import create as issue_invoice
from tests.test_invoice_issuance import seed as seed_invoice


async def _world(api, factory, *, mode, accountant=False, legacy_parent=False, arrival_date="2026-11-10",
                 unit_price_net=None, purchase_net_amount="100.00", seed_sale=None, lot_metadata=None, issue_sale=None,
                 purchase_source_dates=None):
    """Build the accepted native-origin invoice world for PostgreSQL acceptance tests."""
    if legacy_parent:
        raise ValueError("This helper deliberately covers receipt-bound native invoices only")
    if mode != "wms":
        raise ValueError("This helper is scoped to the warehouse-issued invoice path")

    async with factory() as session:
        world = await _native_invoice(
            api,
            session,
            invoice_qty="15.00",
            origin_qty="10.00",
            legacy_qty="5.00",
            wms_enabled=True,
            arrival_date=arrival_date,
            unit_price_net=unit_price_net,
            purchase_net_amount=purchase_net_amount,
            seed_sale=seed_sale or seed_invoice,
            lot_metadata=lot_metadata,
            issue_sale=issue_sale,
            purchase_source_dates=purchase_source_dates,
        )
    world["identity"] = {
        "expected_version": world["response"].json()["document"]["version"],
        "expected_content_sha256": world["response"].json()["content_sha256"],
    }
    world["legacy_parent"] = False

    if accountant:
        async with factory() as session:
            username = "g15-accountant-" + uuid4().hex[:10]
            employee = Employee(full_name="Synthetic G15 accountant", status="active")
            session.add(employee)
            await session.flush()
            account_user = User(
                username=username,
                full_name="Synthetic G15 accountant",
                email=None,
                employee_id=employee.id,
                role="accountant",
                status="active",
            )
            session.add_all([
                account_user,
                AccessGrant(organization_id=world["ids"]["org"], subject=username, role="accountant"),
            ])
            warehouses = (await session.scalars(select(WarehouseDirectory).where(
                WarehouseDirectory.organization_id == world["ids"]["org"],
            ))).all()
            assert {row.name for row in warehouses} >= {"NATIVE", "SECOND"}
            session.add_all([
                WarehouseEmployeeAccess(
                    warehouse_id=row.id,
                    employee_id=employee.id,
                    can_read=True,
                    can_reserve=False,
                    can_ship=True,
                    can_receive=False,
                )
                for row in warehouses
            ])
            world["accountant_username"] = username
            world["accountant_id"] = account_user.id
            await session.commit()
    return world

def _actor(api, world, mode, username=None):
    if mode == "wms":
        username, roles = username or "issuer", "director"
    else:
        username, roles = username or world["accountant_username"], "accountant"
    api.headers["X-User"] = username
    api.headers["X-User-Roles"] = roles
    return username

def _prefix(world, mode):
    namespace, route = (
        ("wms", "physical-shipments") if mode == "wms"
        else ("accounting", "document-shipments")
    )
    return f"/{namespace}/organizations/{world['ids']['org']}/invoices/{world['document_id']}/{route}"

async def _preview(api, world, mode):
    prefix = _prefix(world, mode)
    identity = world["identity"]
    response = await api.post(prefix + "/preview", json=identity)
    assert response.status_code == 200, response.text
    basis = response.json()
    expected_mode = "wms" if mode == "wms" else "document"
    assert basis["lines"]
    assert all(row["execution_mode"] == expected_mode for row in basis["lines"])
    return prefix, identity, basis

def _slice(row, qty):
    return {
        "source_movement_id": row["source_movement_id"],
        "receipt_line_id": row["receipt_line_id"],
        "qty": qty,
    }

async def _accepted_origin(api, session, ids, quantity, *, wms_enabled=False, arrival_date="2026-11-10",
                           net_amount="100.00", lot_metadata=None, source_dates=None, with_order=False,
                           purchase_quantity=None, warehouse_code="NATIVE"):
    legacy_warehouse_rows = await session.scalar(select(func.count()).select_from(StockMovement).where(
        StockMovement.organization_id == ids["org"], StockMovement.warehouse == "W",
    ))
    assert legacy_warehouse_rows > 0
    warehouse = await session.scalar(select(WarehouseDirectory).where(
        WarehouseDirectory.organization_id == ids["org"], WarehouseDirectory.name == warehouse_code,
    ).execution_options(populate_existing=True))
    if warehouse is None:
        warehouse = WarehouseDirectory(
            organization_id=ids["org"], name=warehouse_code,
            title="Synthetic receipt-bound warehouse" if warehouse_code == "NATIVE" else f"Учебный склад {warehouse_code}",
            created_by="issuer", wms_enabled=wms_enabled, prohibit_negative_stock=True,
            origin_tracking_required=True,
        )
        session.add(warehouse)
        await session.flush()
    else:
        assert warehouse.origin_tracking_required is True
    warehouse_id, warehouse_name, warehouse_title = warehouse.id, warehouse.name, warehouse.title
    await session.commit()

    suffix = uuid4().hex[:8]
    supplier_name = f"Origin supplier {suffix}"
    supplier_unp = str(600000000 + int(suffix[:7], 16) % 300000000)
    supplier_party = Counterparty(name=supplier_name, unp=supplier_unp, requisites={"address": "Synthetic"})
    session.add(supplier_party)
    await session.flush()
    supplier = Supplier(counterparty_id=supplier_party.id, name=supplier_name, unp=supplier_unp, status="active")
    session.add(supplier)
    await session.flush()
    supplier_id = supplier.id
    sku = await session.get(Sku, ids["sku"])
    sku_title = sku.title
    # HTTP authentication owns another session on the SQLite test connection.
    # Commit the reference rows before that session can close/roll back.
    await session.commit()

    source_data = procurement_document()
    if source_dates is not None:
        source_data["document_date"], source_data["operation_date"] = source_dates
    source_data.update(
        supplier=supplier_name,
        supplier_id=supplier_id,
        supplier_unp=supplier_unp,
        warehouse=warehouse_name,
        warehouse_id=warehouse_id,
        warehouse_title=warehouse_title,
    )
    source_data["items"][0].update(
        sku_id=ids["sku"], sku_title=sku_title, sku=ids["code"], unit=sku.unit,
        quantity=purchase_quantity or quantity, lot=f"ORIGIN-{suffix}",
        net_amount=net_amount, vat_rate="0", vat_amount="0.00",
    )
    order_ref = {}
    if with_order:
        order = PurchaseOrder(number=f"PO-ORIGIN-{suffix}", supplier=supplier_name, status="shipped")
        session.add(order)
        await session.flush()
        order_line = PurchaseOrderLine(order_id=order.id, sku_code=ids["code"], qty=Decimal(quantity) + 5)
        session.add_all([order_line, PurchaseOwnership(
            organization_id=ids["org"], kind="order", source_id=order.id,
            snapshot={}, evidence="Synthetic purchase order ownership", actor="issuer",
        )])
        await session.flush()
        order_ref = {"order_id": order.id, "order_line_id": order_line.id}
        source_data["items"][0].update(order_ref)
        await session.commit()
    if lot_metadata is not None:
        source_data["items"][0]["lot_metadata"] = lot_metadata
    response = await api.post(
        f"/procurement/organizations/{ids['org']}/receipt-documents",
        json={"key": f"origin-source-{suffix}", "document": source_data},
    )
    assert response.status_code == 201, response.text
    purchase_document_id = response.json()["id"]
    core = api._transport.app.state.core
    user = CurrentUser("issuer", ["director"])
    await grant_receiving_access(session, ids["org"], warehouse_name, username="issuer")
    selected = PrimaryReceiptCommand.model_validate({
        "request_key": str(uuid4()),
        "expected_version": 1,
        "warehouse_id": warehouse_id,
        "warehouse": warehouse_name,
        "arrival_date": arrival_date,
        "evidence": "Synthetic primary purchase receipt bound to warehouse QC",
        "lines": [{"position": 1, "sku_code": ids["code"], "quantity": quantity}],
    })
    binding = await create_from_primary(session, core, user, ids["org"], purchase_document_id, selected)
    receipt_id = binding.receipt_id
    receipt_line_id = binding.line_bindings[0]["receipt_line_id"]
    await session.commit()
    line = await session.get(ReceiptLine, receipt_line_id)
    line.accepted_qty = Decimal(quantity)
    line.rejected_qty = Decimal("0.00")
    await session.commit()
    accepted = await api.post(f"/wms/receipts/{receipt_id}/accept")
    assert accepted.status_code == 200, accepted.text
    session.expire_all()
    movement = await session.scalar(select(StockMovement).where(
        StockMovement.receipt_line_id == receipt_line_id,
    ).execution_options(populate_existing=True))
    assert movement is not None and movement.qty == Decimal(quantity)
    movement_id = movement.id
    return {
        **order_ref,
        "purchase_document_id": purchase_document_id,
        "warehouse_id": warehouse_id,
        "warehouse_name": warehouse_name,
        "receipt_id": receipt_id,
        "receipt_line_id": receipt_line_id,
        "source_movement_id": movement_id,
        "qty": quantity,
    }

async def _native_invoice(api, session, *, invoice_qty="10.00", origin_qty="10.00",
                          legacy_qty="0.00", wms_enabled=False, suffix=None, arrival_date="2026-11-10",
                          unit_price_net=None, purchase_net_amount="100.00", seed_sale=seed_invoice,
                          lot_metadata=None, issue_sale=None, purchase_source_dates=None):
    suffix = suffix or uuid4().hex[:8]
    ids, base = await seed_sale(
        api, session, qty=invoice_qty, physical=invoice_qty, suffix=suffix, wms_enabled=wms_enabled,
    )
    origin = await _accepted_origin(
        api, session, ids, origin_qty, wms_enabled=wms_enabled, arrival_date=arrival_date,
        net_amount=purchase_net_amount, lot_metadata=lot_metadata,
        **({"source_dates": purchase_source_dates} if purchase_source_dates is not None else {}),
    )
    allocations = [{
        "line_no": 1,
        "warehouse": origin["warehouse_name"],
        "qty": origin_qty,
        "origin_slices": [{
            "source_movement_id": origin["source_movement_id"],
            "receipt_line_id": origin["receipt_line_id"],
            "qty": origin_qty,
        }],
    }]
    if Decimal(legacy_qty) > 0:
        second = WarehouseDirectory(
            organization_id=ids["org"], name="SECOND", title="Synthetic legacy warehouse",
            created_by="issuer", wms_enabled=wms_enabled, prohibit_negative_stock=True,
        )
        session.add(second)
        session.add(StockMovement(
            organization_id=ids["org"], sku_code=ids["code"], warehouse="SECOND",
            kind="in", qty=Decimal(legacy_qty), reason="receipt",
        ))
        await session.commit()
        allocations.append({"line_no": 1, "warehouse": "SECOND", "qty": legacy_qty})
    from tests.test_invoice_physical_shipments import ensure_installation

    await ensure_installation(session, ids["org"])
    await session.commit()
    shipment_warehouses = tuple(sorted({row["warehouse"] for row in allocations}))
    issuer = await session.scalar(select(User).where(User.username == "issuer"))
    assert issuer is not None and issuer.employee_id is not None
    prior_access = (await session.scalars(select(WarehouseEmployeeAccess).where(
        WarehouseEmployeeAccess.employee_id == issuer.employee_id,
    ))).all()
    prior_receive = {row.warehouse_id: row.can_receive for row in prior_access}
    await grant_shipment_access(
        session, ids["org"], shipment_warehouses, username="issuer",
    )
    warehouse_rows = (await session.scalars(select(WarehouseDirectory).where(
        WarehouseDirectory.organization_id == ids["org"],
        WarehouseDirectory.name.in_(shipment_warehouses),
    ))).all()
    assert {row.name for row in warehouse_rows} == set(shipment_warehouses)
    accesses = (await session.scalars(select(WarehouseEmployeeAccess).where(
        WarehouseEmployeeAccess.employee_id == issuer.employee_id,
        WarehouseEmployeeAccess.warehouse_id.in_([row.id for row in warehouse_rows]),
    ))).all()
    assert {row.warehouse_id for row in accesses} == {row.id for row in warehouse_rows}
    for access in accesses:
        assert access.can_read is True and access.can_ship is True
        access.can_reserve = True
        if access.warehouse_id in prior_receive:
            assert access.can_receive is prior_receive[access.warehouse_id]
    await session.commit()
    if unit_price_net is not None:
        base["pricing"][0]["unit_price_net"] = unit_price_net
    seller = ids.get("seller")
    if seller is not None:
        session.add_all([WarehouseEmployeeAccess(
            warehouse_id=row.id, employee_id=ids["seller_employee_id"],
            can_read=True, can_select=True, can_reserve=True,
        ) for row in warehouse_rows])
        await session.commit()
        api.headers.update({"X-User": seller, "X-User-Roles": "sales"})
    try:
        if issue_sale is None:
            body, preview = await issue_command(api, ids, base, key=f"native-issue-{suffix}")
            body["allocations"] = allocations
            response = await issue_invoice(api, ids, body)
        else:
            response = await issue_sale(ids, base)
            body, preview = None, None
    finally:
        if seller is not None:
            api.headers.update({"X-User": "issuer", "X-User-Roles": "director"})
    assert response.status_code == 201, response.text
    return {
        "ids": ids,
        "base": base,
        "origin": origin,
        "body": body,
        "preview": preview,
        "response": response,
        "document_id": response.json()["document"]["id"],
        "warehouse_id": origin["warehouse_id"],
        "warehouse_name": origin["warehouse_name"],
    }

async def seed_shipment_accounts(factory, org, *, stock_cost=None, normative_verified=False, buyer_dimensions=()):
    async with factory() as session:
        policy = models.Policy(
            organization_id=org,
            effective_from=date(2026, 1, 1),
            reference="Synthetic",
            inventory_method="specific",
            allocation_basis="direct_cost",
            depreciation_method="straight_line",
            normative_reference="Synthetic",
            normative_verified=normative_verified,
            approved_by="allocator",
        )
        session.add(policy)
        for code, category in [
            ("41.2", "asset"),
            ("60", "liability"),
            ("62", "asset"),
            ("90.1", "income"),
            ("90.2", "income"),
            ("68.2", "liability"),
            ("90.4", "expense"),
        ]:
            session.add(
                models.Account(
                    organization_id=org,
                    code=code,
                    title=code,
                    category=category,
                    valid_from=date(2026, 1, 1),
                    required_dimensions=list(buyer_dimensions) if code == "62" else [],
                    currency_tracking=False,
                    quantity_tracking=code == "41.2",
                    cash=False,
                    normative_ref="Synthetic",
                )
            )
        await session.flush()
        policy_id = policy.id
        if stock_cost is not None:
            await service.post(
                session,
                org,
                PostingInput(
                    source="synthetic-stock",
                    source_version=1,
                    operation="manual",
                    document_date=date.today(),
                    operation_date=date.today(),
                    posting_date=date.today(),
                    policy_id=policy_id,
                    rule_version="synthetic",
                    explanation="Synthetic stock",
                    lines=[
                        {
                            "account": "41.2",
                            "side": "debit",
                            "amount": stock_cost,
                            "quantity": "3",
                            "dimensions": {"warehouse": "W", "sku": "A", "lot": "L"},
                        },
                        {"account": "60", "side": "credit", "amount": stock_cost},
                    ],
                ),
                "allocator",
            )
        await session.commit()
    return policy_id

async def _one_native_partial(api, world, quantity="4.00"):
    """Build an exact native-origin act for the single-line pagination invoice."""
    prefix, identity, basis = await _preview(api, world, "wms")
    strict = next(row for row in basis["lines"] if row["origin_mode"] == "receipt_bound_v1")
    source = strict["reserved_origin_slices"][0]
    assert Decimal(source["qty"]) >= Decimal(quantity)
    return prefix, {
        **identity,
        "source_key": str(uuid4()),
        "expected_reservation_digest": basis["reservation_digest"],
        "expected_remaining_digest": basis["remaining_digest"],
        "expected_physical_digest": basis["physical_digest"],
        "execution_context": basis["execution_context"],
        "operation_date": date.today().isoformat(),
        "evidence": "Synthetic exact receipt-bound pagination shipment",
        "lines": [{
            "line_no": strict["line_no"],
            "warehouse": strict["warehouse"],
            "qty": quantity,
            "origin_slices": [_slice(source, quantity)],
        }],
    }

async def _issued_snapshot(factory, world):
    async with factory() as session:
        document = await session.get(DealDocument, world["document_id"])
        issuance = await verified_receipt(session, document, world["ids"]["org"])
        assert document is not None and document.status == "issued" and issuance is not None
        assert document.deal_id == world["ids"]["deal"]
        snapshot = deepcopy(document.snapshot_json)
    assert snapshot["organization_id"] == world["ids"]["org"]
    assert snapshot["deal_id"] == world["ids"]["deal"]
    assert snapshot["currency"] == "BYN"
    assert snapshot["lines"]
    return snapshot

async def _post_receipt_lot_costs(api, factory, org_id, policy_id, worlds, *, on):
    """Post the exact primary receipts used by the physical acts."""
    lots = {}
    options = {"expected_version": 1, "posting_date": on.isoformat(), "policy_id": policy_id,
               "settlement_account": "60", "vat_account": None, "inventory_accounts": ["41.2"]}
    for world in worlds:
        origin = world["origin"]
        async with factory() as session:
            line = await session.get(ReceiptLine, origin["receipt_line_id"])
            assert line is not None and line.accepted_qty == Decimal(world.get("receipt_quantity", "10.00"))
            assert line.sku_code == world["ids"]["code"] and line.batch_ref
            lots[line.id] = line.batch_ref

        prefix = f"/procurement/organizations/{org_id}/receipt-documents/{origin['purchase_document_id']}"
        preview = await api.post(prefix + "/preview", json=options)
        assert preview.status_code == 200, preview.text
        rows = preview.json()["lines"]
        assert any(row["account"] == "41.2" and row["dimensions"]["lot"] == lots[origin["receipt_line_id"]]
                   for row in rows)
        posted = await api.post(prefix + "/confirm", json={**options, "digest": preview.json()["digest"]})
        assert posted.status_code == 201, posted.text
    return lots

def _accounting_input(base, act, invoice_snapshot, lots):
    """Use the exact frozen invoice unit price and VAT for the actually shipped qty."""
    payload = base.model_dump()
    payload["expected_act_digest"] = act["digest"]
    payload["document_date"] = payload["posting_date"] = act["snapshot"]["operation_date"]
    act_lines = act["snapshot"]["lines"]
    issued_lines = {row["line_no"]: row for row in invoice_snapshot["lines"]}
    allocations = []
    shipped_by_line = {}
    for line in act_lines:
        source_slices = line.get("origin_slices") or []
        assert len(source_slices) == 1
        receipt_line_id = source_slices[0]["receipt_line_id"]
        allocations.append({
            "line_source": line["source"],
            "account": "41.2",
            "lot": lots[receipt_line_id],
            "quantity": line["qty"],
            "expense_account": "90.4",
        })
        shipped_by_line[line["line_no"]] = shipped_by_line.get(line["line_no"], Decimal(0)) + Decimal(line["qty"])
    payload["allocations"] = allocations

    commercial_lines = []
    for line_no, quantity in sorted(shipped_by_line.items()):
        issued = issued_lines[line_no]
        unit_net = Decimal(issued["price"])
        invoice_qty = Decimal(issued["qty"])
        expected_net = Decimal(issued["net"])
        net_amount = (unit_net * quantity).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
        assert (expected_net * quantity / invoice_qty).quantize(
            Decimal(".01"), rounding=ROUND_HALF_UP,
        ) == net_amount
        commercial_lines.append({
            "line_no": line_no,
            "net_amount": format(net_amount, ".2f"),
            "vat_rate": issued["vat_rate"],
            "vat_basis": "Frozen issued invoice line price and VAT rate",
            "buyer_account": "62",
            "revenue_account": "90.1",
            "vat_revenue_account": "90.2",
            "vat_payable_account": "68.2",
            "buyer_dimensions": {
                "counterparty": "Exact buyer",
                "contract": "Synthetic contract",
                "settlement_document": f"sales:document:{act['snapshot']['document_id']}",
            },
        })
    payload["commercial_lines"] = commercial_lines
    return ShipmentPlanInput.model_validate(payload)

async def _post_accounting(api, factory, org_id, act, data):
    root = f"/accounting/organizations/{org_id}/shipments/{act['source_key']}"
    automatic = automatic_shipments.automatic_input(data).model_dump(mode="json", exclude_none=True)
    preview = await api.post(root + "/auto-preview", json=automatic)
    assert preview.status_code == 200, preview.text
    plan = preview.json()
    assert plan["confirmation_available"] and plan["posted"] is False
    assert plan["resolved_command"] == data.model_dump(mode="json")
    assert {row["account"] for row in plan["mapping"]} == {"41.2"}
    body = {**plan["resolved_command"], "expected_basis_digest": plan["basis_digest"]}
    confirmed = await api.post(root + "/auto-confirm", json=body)
    assert confirmed.status_code == 201, confirmed.text
    assert confirmed.json()["posted"] is True
    replay = await api.post(root + "/auto-confirm", json=body)
    assert replay.status_code == 201 and replay.json() == confirmed.json(), replay.text
    source = f"wms:physical-shipment:{org_id}:{act['source_key']}"
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(ShipmentAccountingReceipt).where(
            ShipmentAccountingReceipt.organization_id == org_id,
            ShipmentAccountingReceipt.source == source,
        )) == 1
        assert await session.scalar(select(func.count()).select_from(Entry).where(
            Entry.organization_id == org_id,
            Entry.source == source,
        )) == 1
    return confirmed.json()

async def _q3_policy(api, factory, org_id, *, auto_shipments=False, late_transport=False, return_credit_account=None,
                     buyer_receipts=False, inventory_method="specific", auto_expenses=False, expense_article_id=None):
    async with factory() as session:
        session.add(Account(
            organization_id=org_id, code="51", title="Synthetic current account",
            category="asset", valid_from=date(2026, 1, 1), required_dimensions=[],
            currency_tracking=False, quantity_tracking=False, cash=True, normative_ref="Synthetic",
        ))
        if return_credit_account:
            session.add(Account(
                organization_id=org_id, code=return_credit_account, title="Synthetic return obligation",
                category="liability", valid_from=date(2026, 1, 1),
                required_dimensions=["counterparty", "contract", "settlement_document"],
                currency_tracking=False, quantity_tracking=False, cash=False, normative_ref="Synthetic",
            ))
        await seed_closing_accounts(session, org_id)

    policy = policy_body()
    policy["inventory_method"] = inventory_method
    policy["effective_from"] = "2026-07-01"
    policy["normative_verified"] = True  # Isolated synthetic book only.
    policy["financial_closing"]["monthly_accounts"].insert(1, "90.2")
    policy["document_posting"] = {"purchase": {}, "sales": dict(ACCOUNTS)}
    if return_credit_account:
        policy["document_posting"]["sales"]["return_credit_account"] = return_credit_account
    if late_transport:
        policy["late_cost_allocation"] = {"basis": "quantity", "rounding": "largest_remainder_cent"}
    if auto_shipments:
        policy["document_posting"]["auto_post_shipments"] = True
    if auto_expenses:
        policy["document_posting"]["auto_post_additional_expenses"] = True
        policy["document_posting"]["purchase"]["default_settlement_account"] = "60"
    if expense_article_id is not None:
        policy["document_posting"]["purchase"]["vat_account"] = "18"
        policy["document_posting"]["additional_expense_accounts"] = {str(expense_article_id): "44"}
    if buyer_receipts:
        policy["document_posting"]["bank"] = {"rules": {"buyer_receipt": {
            "title": "Synthetic buyer receipt", "direction": "receipt",
            "settlement_account": "62", "cash_activity": "operating",
        }}}
    saved = await api.post(f"/accounting/organizations/{org_id}/policies", json=policy)
    assert saved.status_code == 201, saved.text
    return saved.json()["id"]

def _cargo_issue_payload(recovered):
    return {
        "confirmation_id": recovered["confirmation_id"], "confirmation_digest": recovered["digest"],
        "waybill_digest": recovered["waybill_digest"], "execution_context": recovered["execution_context"],
    }

async def grant_shipment_access(session, org, warehouse_names, *, username="wms-owner-test"):
    if isinstance(warehouse_names, str):
        warehouse_names = (warehouse_names,)
    warehouses = (await session.scalars(select(WarehouseDirectory).where(
        WarehouseDirectory.organization_id == org,
        WarehouseDirectory.name.in_(warehouse_names),
        WarehouseDirectory.is_active.is_(True),
    ))).all()
    assert {warehouse.name for warehouse in warehouses} == set(warehouse_names)
    user = await session.scalar(select(User).where(User.username == username))
    if user is None:
        employee = Employee(full_name=f"Synthetic {username}", status="active")
        session.add(employee)
        await session.flush()
        user = User(username=username, full_name=f"Synthetic {username}", email=None,
                    employee_id=employee.id, role="director", status="active")
        session.add(user)
        await session.flush()
    assert user.employee_id is not None
    for warehouse in warehouses:
        access = await session.scalar(select(WarehouseEmployeeAccess).where(
            WarehouseEmployeeAccess.warehouse_id == warehouse.id,
            WarehouseEmployeeAccess.employee_id == user.employee_id,
        ))
        if access is None:
            session.add(WarehouseEmployeeAccess(
                warehouse_id=warehouse.id, employee_id=user.employee_id,
                can_read=True, can_ship=True,
            ))
        else:
            access.can_read = True
            access.can_ship = True
    await session.commit()

async def grant_receiving_access(session, org, warehouse_names, *, username="wms-owner-test"):
    """Explicit synthetic grant; tests must never infer receipt permission from shipment."""
    if isinstance(warehouse_names, str):
        warehouse_names = (warehouse_names,)
    warehouses = (await session.scalars(select(WarehouseDirectory).where(
        WarehouseDirectory.organization_id == org, WarehouseDirectory.name.in_(warehouse_names),
        WarehouseDirectory.is_active.is_(True),
    ))).all()
    assert {row.name for row in warehouses} == set(warehouse_names)
    user = await session.scalar(select(User).where(User.username == username))
    if user is None:
        employee = Employee(full_name=f"Synthetic {username}", status="active")
        session.add(employee)
        await session.flush()
        user = User(username=username, full_name=f"Synthetic {username}", employee_id=employee.id,
                    role="director", status="active")
        session.add(user)
        await session.flush()
    assert user.employee_id is not None
    for warehouse in warehouses:
        grant = await session.scalar(select(WarehouseEmployeeAccess).where(
            WarehouseEmployeeAccess.warehouse_id == warehouse.id,
            WarehouseEmployeeAccess.employee_id == user.employee_id,
        ))
        if grant is None:
            session.add(WarehouseEmployeeAccess(warehouse_id=warehouse.id, employee_id=user.employee_id,
                                                can_read=True, can_receive=True))
        else:
            grant.can_read = True
            grant.can_receive = True
    await session.commit()
