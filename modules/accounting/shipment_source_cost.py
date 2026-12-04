"""Source-bound cost for a confirmed shipment, before a ledger write."""

from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Literal

from sqlalchemy import or_, select, text, tuple_

from modules.accounting import inventory_cost, service, shipment_commands
from modules.accounting.closing_commands import actual_posting
from modules.accounting.models import Entry, Line, Policy, ShipmentAccountingReceipt
from modules.accounting.purchases import purchase_from_receipt_basis
from modules.accounting.schemas import InventoryIssuePreviewInput


class CostBasisBlocked(ValueError):
    def __init__(self, code, *, receipt_id=None, version=None, zero_cost_lot=None):
        super().__init__(code)
        self.receipt_id = receipt_id
        self.version = version
        self.zero_cost_lot = zero_cost_lot


async def quantity_return_fifo_source(session, org_id, admission_line_id, on, *, before_token=None):
    if session.get_bind().dialect.name != "postgresql" or not await session.scalar(text("""
        SELECT to_regprocedure('accounting.read_quantity_return_fifo_source(integer,integer,date,integer)')
               IS NOT NULL
    """)):
        return None
    return await session.scalar(text("""
        SELECT accounting.read_quantity_return_fifo_source(:org,:admission_line,:on,:before_token)
    """), {"org": org_id, "admission_line": admission_line_id, "on": on, "before_token": before_token})


async def quantity_return_shipment_cost(session, org_id, act_id, admission_line_id, quantity):
    if session.get_bind().dialect.name != "postgresql" or not await session.scalar(text("""
        SELECT to_regprocedure('accounting.quantity_return_shipment_cost(integer,integer,integer,numeric,integer)')
               IS NOT NULL
    """)):
        return None
    return await session.scalar(text("""
        SELECT accounting.quantity_return_shipment_cost(:org,:act,:admission_line,:quantity,NULL)
    """), {"org": org_id, "act": act_id, "admission_line": admission_line_id, "quantity": quantity})


async def _valued_return_source(session, org_id, admission_line_id, on):
    if session.get_bind().dialect.name != "postgresql" or not await session.scalar(text("""
        SELECT to_regprocedure('accounting.read_valued_return_source(integer,integer,date,integer)') IS NOT NULL
    """)):
        return None
    return await session.scalar(text("""
        SELECT accounting.read_valued_return_source(:org,:admission,:on,NULL)
    """), {"org": org_id, "admission": admission_line_id, "on": on})


def _same_quantity(value, expected: Decimal) -> bool:
    try:
        actual = Decimal(str(value))
    except (TypeError, ValueError, ArithmeticError):
        return False
    return actual.is_finite() and actual == expected


async def _acquisition(session, org_id, receipt_id, version, procurement):
    source = await procurement.receipt_source(session, org_id, receipt_id)
    if source is None or source["version"] != version or source.get("correction_of") is not None:
        raise CostBasisBlocked("purchase_source_changed")
    if source["status"] != "posted":
        raise CostBasisBlocked("purchase_not_posted", receipt_id=receipt_id, version=version)
    basis = await procurement.posted_receipt_basis(session, org_id, receipt_id, version)
    document, expected = purchase_from_receipt_basis(basis)
    entry = await session.get(Entry, basis["entry_id"])
    if (entry is None or entry.organization_id != org_id or entry.actor != basis["actor"]
            or entry.digest != basis["digest"] or entry.digest != service.digest(expected)
            or (await actual_posting(session, entry)).model_dump() != expected.model_dump()):
        raise CostBasisBlocked("purchase_posting_unverified")
    ids = (await session.scalars(select(Line.id).where(Line.entry_id == entry.id).order_by(Line.id))).all()
    return entry, document, expected, ids


async def physical_lot_cost(session, org_id, request, procurement, *, allow_fifo):
    cost = await inventory_cost.preview_issue(session, org_id, request, procurement=procurement,
                                             source_allocations=allow_fifo)
    if cost["method"] == "weighted_average":
        raise service.AccountingError("Среднюю стоимость отгрузки нужно рассчитывать по фактическим партиям акта.")
    if cost["method"] != "fifo" or not allow_fifo:
        return cost
    from modules.accounting.late_cost_receipts import physical_fifo_available

    if not await physical_fifo_available(session):
        raise CostBasisBlocked("physical_fifo_schema_required")
    layers = cost["inventory_layers"]
    if len(layers) != 1 or layers[0]["lot"] != request.lot or request.account.split(".")[0] != "41":
        raise CostBasisBlocked("ambiguous_lot_acquisitions")
    layer = layers[0]
    rows = (await session.execute(select(Line.id, Line.entry_id, Line.side, Line.quantity)
        .join(Entry, Entry.id == Line.entry_id).where(Entry.organization_id == org_id,
            Line.account_code == request.account, Line.dimensions["warehouse"].as_string() == request.warehouse,
            Line.dimensions["sku"].as_string() == request.sku, Line.dimensions["lot"].as_string() == request.lot)
        .order_by(Entry.posting_date, Entry.id, Line.id))).all()
    origins = [(row.entry_id, row.id) for row in rows if row.side == "debit" and row.quantity is not None]
    if origins != [(layer["source_entry_id"], layer["source_line_id"])]:
        raise CostBasisBlocked("ambiguous_lot_acquisitions")
    return {**cost, "dimensions": dict(layer["dimensions"]), "inventory_dimensions": dict(layer["dimensions"]),
            "physical_fifo_history": [row.id for row in rows]}


async def weighted_posting_available(session):
    return session.get_bind().dialect.name == "postgresql" and bool(await session.scalar(text(
        "SELECT to_regprocedure('accounting.validate_weighted_shipment_costs(integer)') IS NOT NULL"
    )))


async def _weighted_zero_return_posting_available(session):
    return session.get_bind().dialect.name == "postgresql" and bool(await session.scalar(text(
        "SELECT to_regprocedure('accounting.weighted_zero_return_shipment_source(integer,integer,date,integer)') "
        "IS NOT NULL"
    )))


async def _weighted_zero_return_shipment_source(session, org_id, admission_line_id, on, *, before_entry=None):
    return await session.scalar(text("""
        SELECT accounting.weighted_zero_return_shipment_source(
            :org,:admission_line,:on,:before_entry
        )
    """), {"org": org_id, "admission_line": admission_line_id,
          "on": on, "before_entry": before_entry})


async def _weighted_pool_costs(session, org_id, policy, on, buckets, procurement, *, preview):
    pools = defaultdict(list)
    for (account, warehouse, sku, lot), bucket in sorted(buckets.items()):
        pools[(account, warehouse, sku)].append((lot, bucket))
    pool_previews, lot_previews = [], []
    for (account, warehouse, sku), lots in pools.items():
        origins = {inventory_cost._weighted_source_key(bucket): bucket["quantity"] for _, bucket in lots}
        if len(origins) != len(lots):
            raise CostBasisBlocked("ambiguous_lot_acquisitions")
        settings = InventoryIssuePreviewInput(
            policy_id=policy.id, posting_date=on, account=account, warehouse=warehouse, sku=sku,
            lot="", quantity=sum(origins.values(), Decimal(0)),
        )
        cost = await inventory_cost.preview_issue(session, org_id, settings, procurement=procurement,
                                                  physical_origins=origins)
        pool_previews.append({"account": account, "warehouse": warehouse, "sku_code": sku,
                              "pool_quantity": cost["book_quantity"], "pool_value_byn": cost["book_value_byn"],
                              "quantity": cost["issue_quantity"], "cost_byn": cost["issue_cost_byn"],
                              "basis_digest": cost["basis_digest"], "lots": cost["inventory_layers"]})
        by_origin = {inventory_cost._weighted_source_key(layer): layer for layer in cost["inventory_layers"]}
        for lot, bucket in lots:
            layer = by_origin[inventory_cost._weighted_source_key(bucket)]
            if bucket.get("origin_kind") == "weighted_zero_return":
                if (layer.get("origin_kind") != "weighted_zero_return"
                        or layer.get("return_admission_line_id") != bucket.get("return_admission_line_id")
                        or layer.get("registration_token") != bucket.get("registration_token")
                        or layer.get("posting_date") != bucket.get("posting_date")
                        or layer.get("source_entry_id") is not None or layer.get("source_line_id") is not None
                        or Decimal(str(layer["quantity"])) != bucket["quantity"]
                        or layer["dimensions"] != {"warehouse": warehouse, "sku": sku, "lot": lot}):
                    raise CostBasisBlocked("weighted_zero_return_layer_changed")
                if Decimal(layer["amount_byn"]) <= 0:
                    raise CostBasisBlocked("weighted_zero_return_positive_cost_required")
            lot_previews.append({
                "account": account, "warehouse": warehouse, "sku_code": sku, "lot": lot,
                "quantity": layer["quantity"], "cost_byn": layer["amount_byn"], "allocations": bucket["allocations"],
                "basis_digest": cost["basis_digest"],
                "valuation": {"account": account, "policy_id": policy.id, "method": "weighted_average",
                              "issue_cost_byn": layer["amount_byn"], "issue_quantity": layer["quantity"],
                              "dimensions": layer["dimensions"], "inventory_dimensions": layer["dimensions"],
                              "basis_digest": cost["basis_digest"], "inventory_layers": [layer],
                              "warehouse_sources": bucket["allocations"], "acquisition": bucket["acquisition"],
                              "book_quantity": cost["book_quantity"], "book_value_byn": cost["book_value_byn"]},
            })
    return {"status": "preview" if preview else "verified", "policy_id": policy.id,
            **({"code": "weighted_average_preview"} if preview else {}),
            "method": "weighted_average", "pools": pool_previews, "lots": lot_previews,
            "total_byn": format(sum((Decimal(item["cost_byn"]) for item in pool_previews), Decimal(0)), ".2f")}


async def _require_weighted_pool_predecessors(session, org_id, act, on, buckets):
    from modules.accounting.shipment_auto_post import ShipmentHeld, require_predecessors_posted
    from modules.wms.invoice_shipments import PhysicalShipmentAct, PhysicalShipmentLine

    scopes = {(warehouse, sku) for _, warehouse, sku, _ in buckets}
    earlier = (await session.execute(
        select(PhysicalShipmentAct.id, PhysicalShipmentAct.source_key, PhysicalShipmentAct.digest)
        .join(PhysicalShipmentLine, PhysicalShipmentLine.act_id == PhysicalShipmentAct.id)
        .where(
            PhysicalShipmentAct.organization_id == org_id,
            or_(PhysicalShipmentAct.operation_date < on,
                (PhysicalShipmentAct.operation_date == on) & (PhysicalShipmentAct.id < act["act_id"])),
            tuple_(PhysicalShipmentLine.warehouse, PhysicalShipmentLine.sku_code).in_(sorted(scopes)),
        ).distinct()
    )).all()
    try:
        await require_predecessors_posted(session, org_id, [
            {"act_id": act_id, "source_key": source_key, "digest": digest} for act_id, source_key, digest in earlier
        ])
    except ShipmentHeld as exc:
        raise CostBasisBlocked(str(exc)) from exc


async def calculate(session, org_id, act, allocations, procurement, *, include_valuation=False, allow_fifo=False,
                    allow_quantity_credits=False, allow_quantity_return_credits=False,
                    weighted_average: Literal["preview", "post"] | None = None):
    # The same lock is taken by receipt posting, shipment posting and period close.
    await service.lock_organization(session, org_id)
    source = f"wms:physical-shipment:{org_id}:{act['source_key']}"
    saved = await session.scalar(select(ShipmentAccountingReceipt).where(
        ShipmentAccountingReceipt.organization_id == org_id, ShipmentAccountingReceipt.source == source,
    ))
    if saved is not None:
        if saved.act_digest != act["digest"]:
            raise CostBasisBlocked("shipment_receipt_unverified")
        await shipment_commands.verify_saved(session, saved)
        return {"status": "posted", "entry_id": saved.anchor_entry_id}
    if procurement is None:
        raise CostBasisBlocked("procurement_unavailable")
    on = date.fromisoformat(act["snapshot"]["operation_date"])
    policy = await session.scalar(select(Policy).where(
        Policy.organization_id == org_id, Policy.effective_from <= on,
    ).order_by(Policy.effective_from.desc()).limit(1))
    allowed_methods = {"specific"}
    if allow_fifo:
        allowed_methods.add("fifo")
    if weighted_average is not None:
        allowed_methods.add("weighted_average")
    if policy is None or policy.inventory_method not in allowed_methods:
        raise CostBasisBlocked("specific_policy_required")
    if (policy.inventory_method == "weighted_average" and weighted_average == "post"
            and not await weighted_posting_available(session)):
        raise CostBasisBlocked("weighted_average_shipment_schema_required")

    purchases, buckets, return_receipts, quantity_returns = {}, {}, {}, {}
    weighted_return_events_by_scope = {}
    weighted_return_admissions = {}
    weighted_return_proofs = {}
    weighted_return_schema_available = None
    for row in allocations:
        acq = row["acquisition"]
        target = (row["warehouse"], row["sku_code"], row["lot"])
        if acq.get("kind") == "customer_return":
            from modules.accounting.shipment_return_posting import (
                ShipmentReturnAccountingLine,
                ShipmentReturnAccountingReceipt,
            )
            from modules.accounting.shipment_return_posting import (
                _saved_record as _return_record,
            )
            from modules.wms.return_admission import (
                ShipmentReturnStockAdmission,
                ShipmentReturnStockAdmissionLine,
            )

            admission_line = await session.get(
                ShipmentReturnStockAdmissionLine, acq.get("admission_line_id"),
            )
            admission = await session.get(ShipmentReturnStockAdmission, acq.get("admission_id"))
            if (admission_line is None or admission is None
                    or admission.organization_id != org_id or admission.status != "admitted"
                    or admission_line.admission_id != admission.id
                    or admission_line.organization_id != org_id
                    or admission_line.quality_line_id != acq.get("quality_line_id")
                    or admission_line.accounting_line_id != acq.get("accounting_line_id")
                    or admission_line.receipt_line_id != row["receipt_line_id"]
                    or admission_line.source_movement_id != row["source_movement_id"]
                    or admission_line.warehouse != row["warehouse"]
                    or admission_line.warehouse_id != row.get("warehouse_id")
                    or admission_line.sku_code != row["sku_code"]
                    or admission_line.internal_lot_id != row["lot"]
                    or admission.admitted_on > on):
                raise CostBasisBlocked("return_admission_source_changed")
            accounting_id = admission.accounting_receipt_id
            if accounting_id not in return_receipts:
                accounting_receipt = await session.get(ShipmentReturnAccountingReceipt, accounting_id)
                if (accounting_receipt is None or accounting_receipt.organization_id != org_id
                        or accounting_receipt.quality_decision_id != admission.quality_decision_id
                        or accounting_receipt.digest != admission.accounting_digest):
                    raise CostBasisBlocked("return_accounting_receipt_unverified")
                verified = await _return_record(session, accounting_receipt)
                if (verified.get("source_key") != admission.source_key
                        or verified.get("intake_id") != admission.intake_id
                        or verified.get("quality_decision_id") != admission.quality_decision_id
                        or verified.get("quality_digest") != admission.quality_digest):
                    raise CostBasisBlocked("return_accounting_receipt_unverified")
                return_receipts[accounting_id] = {
                    "receipt": accounting_receipt,
                    "record": verified,
                    "lines": {line["quality_line_id"]: line for line in verified["lines"]},
                }
            verified_line = return_receipts[accounting_id]["lines"].get(admission_line.quality_line_id)
            if admission_line.accounting_line_id is None:
                if policy.inventory_method == "weighted_average":
                    if weighted_return_schema_available is None:
                        weighted_return_schema_available = await _weighted_zero_return_posting_available(session)
                    if not weighted_return_schema_available:
                        raise CostBasisBlocked("return_accounting_line_unverified")
                    if (accounting_id != acq.get("accounting_receipt_id")
                            or verified_line is None or verified_line.get("accounting_line_id") is not None
                            or verified_line.get("internal_lot_id") != admission_line.internal_lot_id
                            or not _same_quantity(verified_line.get("quantity"), Decimal(admission_line.quantity))
                            or any(not _same_quantity(verified_line.get(field), Decimal(0)) for field in (
                                "original_cogs_byn", "late_cogs_byn", "restored_cost_byn",
                            ))):
                        raise CostBasisBlocked("weighted_zero_return_source_unverified")
                    origin_rows = [item for item in return_receipts[accounting_id]["record"].get("quantity_origins", [])
                                   if item.get("quality_line_id") == admission_line.quality_line_id]
                    if len(origin_rows) != 1:
                        raise CostBasisBlocked("weighted_zero_return_source_unverified")
                    origin = origin_rows[0].get("origin")
                    dimensions = origin.get("inventory_dimensions") if isinstance(origin, dict) else None
                    expected_dimensions = {"warehouse": row["warehouse"], "sku": row["sku_code"], "lot": row["lot"]}
                    original_lot = verified_line.get("original_lot")
                    original_dimensions = {**expected_dimensions, "lot": original_lot}
                    account = origin.get("account") if isinstance(origin, dict) else None
                    if (not isinstance(origin, dict)
                            or origin.get("kind") != "rounded_purchase_return"
                            or origin.get("weighted_receipt_slice") is not True
                            or not _same_quantity(origin.get("source_cost_byn"), Decimal(0))
                            or not isinstance(account, str) or account.split(".")[0] != "41"
                            or not original_lot or not isinstance(dimensions, dict)
                            or any(dimensions.get(key) != value for key, value in original_dimensions.items())):
                        raise CostBasisBlocked("weighted_zero_return_source_unverified")
                    source_event = weighted_return_admissions.get(admission_line.id)
                    if source_event is None:
                        scoped_key = (account, row["warehouse"], row["sku_code"])
                        events = weighted_return_events_by_scope.get(scoped_key)
                        if events is None:
                            events = await inventory_cost.load_weighted_zero_return_events(
                                session, org_id, account, row["warehouse"], row["sku_code"], on,
                            )
                            weighted_return_events_by_scope[scoped_key] = events
                        matching = [event for event in events
                                    if event.source_id == admission_line.id and event.side == "debit"]
                        if (len(matching) != 1 or matching[0].account != account
                                or matching[0].registration_token <= return_receipts[accounting_id]["receipt"].anchor_entry_id
                                or matching[0].posting_date != admission.admitted_on
                                or matching[0].quantity != Decimal(admission_line.quantity)
                                or matching[0].dimensions != expected_dimensions):
                            raise CostBasisBlocked("weighted_zero_return_source_unverified")
                        source_event = matching[0]
                        weighted_return_admissions[admission_line.id] = source_event
                    if (source_event is None or source_event.account != account
                            or source_event.dimensions != expected_dimensions
                            or source_event.quantity != Decimal(admission_line.quantity)):
                        raise CostBasisBlocked("weighted_zero_return_source_unverified")
                    source_proof = weighted_return_proofs.get(admission_line.id)
                    if source_proof is None:
                        source_proof = await _weighted_zero_return_shipment_source(
                            session, org_id, admission_line.id, on,
                        )
                        if not isinstance(source_proof, dict):
                            raise CostBasisBlocked("weighted_zero_return_source_unverified")
                        try:
                            proof_quantity = Decimal(str(source_proof["quantity"]))
                            consumed_quantity = Decimal(str(source_proof["consumed_quantity"]))
                            available_quantity = Decimal(str(source_proof["available_quantity"]))
                            proof_token = int(source_proof["registration_token"])
                        except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
                            raise CostBasisBlocked("weighted_zero_return_source_unverified") from exc
                        if (not all(value.is_finite() for value in (proof_quantity, consumed_quantity, available_quantity))
                                or source_proof.get("kind") != "weighted_zero_return"
                                or source_proof.get("admission_line_id") != admission_line.id
                                or source_proof.get("admission_id") != admission.id
                                or source_proof.get("accounting_receipt_id") != accounting_id
                                or source_proof.get("return_anchor_entry_id")
                                != return_receipts[accounting_id]["receipt"].anchor_entry_id
                                or source_proof.get("quality_line_id") != admission_line.quality_line_id
                                or proof_token != source_event.registration_token
                                or source_proof.get("posting_date") != source_event.posting_date.isoformat()
                                or source_event.posting_date > on
                                or source_proof.get("receipt_line_id") != admission_line.receipt_line_id
                                or source_proof.get("source_movement_id") != admission_line.source_movement_id
                                or source_proof.get("receipt_line_id") != row["receipt_line_id"]
                                or source_proof.get("source_movement_id") != row["source_movement_id"]
                                or source_proof.get("origin_receipt_line_id") != verified_line.get("receipt_line_id")
                                or source_proof.get("origin_source_movement_id") != verified_line.get("source_movement_id")
                                or source_proof.get("origin_inventory_dimensions") != dimensions
                                or source_proof.get("account") != account
                                or source_proof.get("inventory_dimensions") != expected_dimensions
                                or proof_quantity != Decimal(admission_line.quantity)
                                or consumed_quantity < 0 or available_quantity < 0
                                or consumed_quantity + available_quantity != proof_quantity
                                or Decimal(row["qty"]) > available_quantity
                                or source_proof.get("source_entry_id") is not None
                                or source_proof.get("source_line_id") is not None):
                            raise CostBasisBlocked("weighted_zero_return_source_unverified")
                        weighted_return_proofs[admission_line.id] = source_proof
                    elif (source_proof.get("account") != account
                          or source_proof.get("inventory_dimensions") != expected_dimensions
                          or source_proof.get("registration_token") != source_event.registration_token
                          or source_proof.get("posting_date") != source_event.posting_date.isoformat()
                          or source_proof.get("receipt_line_id") != row["receipt_line_id"]
                          or source_proof.get("source_movement_id") != row["source_movement_id"]
                          or Decimal(row["qty"]) > Decimal(str(source_proof["available_quantity"]))):
                        raise CostBasisBlocked("weighted_zero_return_source_unverified")
                    bucket = buckets.setdefault((account, *target), {
                        "quantity": Decimal(0), "acquisition": acq, "entry_id": None, "line_id": None,
                        "origin_kind": "weighted_zero_return", "return_admission_line_id": admission_line.id,
                        "registration_token": source_event.registration_token,
                        "posting_date": source_proof["posting_date"], "allocations": [],
                    })
                    if (inventory_cost._weighted_source_key(bucket)
                            != ("weighted_zero_return", admission_line.id)
                            or bucket["acquisition"] != acq):
                        raise CostBasisBlocked("ambiguous_lot_acquisitions")
                    bucket["quantity"] += Decimal(row["qty"])
                    if bucket["quantity"] > Decimal(str(source_proof["available_quantity"])):
                        raise CostBasisBlocked("weighted_zero_return_quantity_unavailable")
                    bucket["allocations"].append({"line_source": row["line_source"], "qty": row["qty"],
                                                  "receipt_line_id": row["receipt_line_id"],
                                                  "source_movement_id": row["source_movement_id"]})
                    continue
                if policy.inventory_method != "fifo" or accounting_id != acq.get("accounting_receipt_id"):
                    raise CostBasisBlocked("return_accounting_line_unverified")
                if admission_line.id not in quantity_returns:
                    origin = await quantity_return_fifo_source(session, org_id, admission_line.id, on)
                    if origin is None:
                        origin = await _valued_return_source(session, org_id, admission_line.id, on)
                    if origin is None:
                        raise CostBasisBlocked("return_accounting_line_unverified")
                    quantity_returns[admission_line.id] = (origin, Decimal(0), [])
                origin, previous_quantity, slices = quantity_returns[admission_line.id]
                quantity = previous_quantity + Decimal(row["qty"])
                if (verified_line is None or verified_line.get("accounting_line_id") is not None
                        or not _same_quantity(verified_line.get("quantity"), Decimal(origin["quantity"]))
                        or not previous_quantity < quantity <= Decimal(origin["quantity"])):
                    raise CostBasisBlocked("return_accounting_line_unverified")
                slices.append({"line_source": row["line_source"], "qty": row["qty"],
                               "receipt_line_id": row["receipt_line_id"],
                               "source_movement_id": row["source_movement_id"]})
                quantity_returns[admission_line.id] = (origin, quantity, slices)
                continue
            return_line = await session.scalar(select(ShipmentReturnAccountingLine).where(
                ShipmentReturnAccountingLine.receipt_id == accounting_id,
                ShipmentReturnAccountingLine.quality_line_id == admission_line.quality_line_id,
                ShipmentReturnAccountingLine.accounting_line_id == admission_line.accounting_line_id,
            ))
            entry_line = await session.get(Line, admission_line.accounting_line_id)
            entry = await session.get(Entry, entry_line.entry_id) if entry_line is not None else None
            dimensions = dict(entry_line.dimensions or {}) if entry_line is not None else {}
            if (verified_line is None or return_line is None or entry_line is None or entry is None
                    or verified_line.get("accounting_line_id") != admission_line.accounting_line_id
                    or verified_line.get("internal_lot_id") != admission_line.internal_lot_id
                    or not _same_quantity(verified_line.get("quantity"), Decimal(admission_line.quantity))
                    or return_line.accounting_entry_id != entry.id
                    or return_line.quantity != admission_line.quantity
                    or return_line.internal_lot_id != admission_line.internal_lot_id
                    or entry.organization_id != org_id or entry.operation != "customer_return"
                    or entry.posting_date > on or entry_line.side != "debit"
                    or entry_line.category != "asset" or entry_line.cash or entry_line.currency != "BYN"
                    or entry_line.quantity != admission_line.quantity
                    or entry_line.amount != return_line.restored_cost_byn
                    or entry_line.account_code.split(".")[0] != "41"
                    or dimensions.get("warehouse") != row["warehouse"]
                    or dimensions.get("sku") != row["sku_code"]
                    or dimensions.get("lot") != row["lot"]
                    or dimensions.get("return_quality_line_id") != str(admission_line.quality_line_id)):
                raise CostBasisBlocked("return_accounting_line_unverified")
            account = entry_line.account_code
            bucket = buckets.setdefault((account, *target), {"quantity": Decimal(0), "acquisition": acq,
                "entry_id": entry.id, "line_id": entry_line.id, "entry_digest": entry.digest, "allocations": []})
            if (bucket["entry_id"], bucket["line_id"]) != (entry.id, entry_line.id):
                raise CostBasisBlocked("ambiguous_lot_acquisitions")
            bucket["quantity"] += Decimal(row["qty"])
            bucket["allocations"].append({"line_source": row["line_source"], "qty": row["qty"],
                                          "receipt_line_id": row["receipt_line_id"],
                                          "source_movement_id": row["source_movement_id"]})
            continue

        key = (acq["receipt_id"], acq["version"])
        if key not in purchases:
            purchases[key] = await _acquisition(session, org_id, *key, procurement)
        entry, document, expected, ids = purchases[key]
        index = acq["line_number"] - 1
        if not 0 <= index < len(document.items) or entry.posting_date > on:
            raise CostBasisBlocked("purchase_line_not_available")
        ordinal = sum(1 + int(item.vat_amount > 0) for item in document.items[:index])
        line = expected.lines[ordinal]
        if (line.account.split(".")[0] != "41" or line.side != "debit" or line.quantity is None
                or line.currency != "BYN" or target != tuple(line.dimensions[k] for k in ("warehouse", "sku", "lot"))):
            raise CostBasisBlocked("purchase_line_lot_mismatch")
        purchase_line_id = ids[ordinal]
        bucket = buckets.setdefault((line.account, *target), {"quantity": Decimal(0), "acquisition": acq,
            "entry_id": entry.id, "line_id": purchase_line_id, "entry_digest": entry.digest, "allocations": []})
        if (bucket["entry_id"], bucket["line_id"]) != (entry.id, purchase_line_id):
            raise CostBasisBlocked("ambiguous_lot_acquisitions")
        bucket["quantity"] += Decimal(row["qty"])
        bucket["allocations"].append({"line_source": row["line_source"], "qty": row["qty"],
                                      "receipt_line_id": row["receipt_line_id"],
                                      "source_movement_id": row["source_movement_id"]})

    if policy.inventory_method == "weighted_average":
        if not buckets or quantity_returns:
            raise CostBasisBlocked("weighted_average_origin_unverified")
        await _require_weighted_pool_predecessors(session, org_id, act, on, buckets)
        return await _weighted_pool_costs(session, org_id, policy, on, buckets, procurement,
                                          preview=weighted_average == "preview")

    if quantity_returns and not allow_quantity_return_credits:
        origin, quantity, _ = next(iter(quantity_returns.values()))
        raise CostBasisBlocked("positive_cost_required", zero_cost_lot={
            **origin, "book_quantity": origin["quantity"], "quantity": format(quantity, ".2f"),
            "cost_byn": "0.00",
        })
    cost_lines = []
    for admission_line_id, (origin, quantity, slices) in sorted(quantity_returns.items()):
        valuation = await quantity_return_shipment_cost(session, org_id, act["act_id"], admission_line_id, quantity)
        if valuation is None or valuation["return_quantity_origin"] != origin:
            raise CostBasisBlocked("return_accounting_line_unverified")
        dimensions = origin["inventory_dimensions"]
        cost_line = {
            "account": origin["account"], "warehouse": dimensions["warehouse"],
            "sku_code": dimensions["sku"], "lot": dimensions["lot"], "quantity": format(quantity, ".2f"),
            "cost_byn": valuation["issue_cost_byn"], "basis_digest": valuation["basis_digest"],
            "inventory_dimensions": dimensions, "return_quantity_origin": origin, "allocations": slices,
        }
        if include_valuation:
            cost_line["valuation"] = valuation
        cost_lines.append(cost_line)
    for (account, warehouse, sku, lot), bucket in sorted(buckets.items()):
        settings = InventoryIssuePreviewInput(policy_id=policy.id, posting_date=on, account=account,
            warehouse=warehouse, sku=sku, lot=lot, quantity=bucket["quantity"])
        # Check the complete book bucket before valuing; even an identical
        # unit price does not allow one receipt to stand in for another.
        other_lines = await session.scalar(select(Line.id).join(Entry, Line.entry_id == Entry.id).where(
            Entry.organization_id == org_id, Line.account_code == account, Line.side == "debit",
            Line.quantity > 0, Line.id != bucket["line_id"],
            Line.dimensions["warehouse"].as_string() == warehouse,
            Line.dimensions["sku"].as_string() == sku, Line.dimensions["lot"].as_string() == lot,
        ).limit(1))
        if other_lines is not None:
            raise CostBasisBlocked("ambiguous_lot_acquisitions")
        valuation = await physical_lot_cost(session, org_id, settings, procurement, allow_fifo=allow_fifo)
        if valuation["method"] == "fifo":
            layer = valuation["inventory_layers"][0]
            if (layer["source_entry_id"], layer["source_line_id"]) != (bucket["entry_id"], bucket["line_id"]):
                raise CostBasisBlocked("purchase_line_lot_mismatch")
        cost_line = {**bucket, "quantity": format(bucket["quantity"], ".2f"),
            "account": account, "warehouse": warehouse, "sku_code": sku, "lot": lot,
            "cost_byn": valuation["issue_cost_byn"], "basis_digest": valuation["basis_digest"],
            "inventory_dimensions": valuation["inventory_dimensions"]}
        issue_cost = Decimal(valuation["issue_cost_byn"])
        if issue_cost == 0:
            zero_cost_lot = {
                **cost_line,
                "book_quantity": valuation["book_quantity"],
                "book_value_byn": valuation["book_value_byn"],
                "remaining_quantity": valuation["remaining_quantity"],
                "remaining_value_byn": valuation["remaining_value_byn"],
            }
            if (bucket["acquisition"].get("kind") != "customer_return"
                    and session.get_bind().dialect.name == "postgresql"
                    and await session.scalar(text("""
                        SELECT to_regprocedure(
                            'accounting.wms_shipment_quantity_origin(integer,integer,integer,integer,numeric)'
                        ) IS NOT NULL
                    """))):
                proof = await session.scalar(text("""
                    SELECT accounting.wms_shipment_quantity_origin(:organization_id, :act_id, :entry_id, :line_id, :quantity)
                """), {
                    "organization_id": org_id, "act_id": act["act_id"], "entry_id": bucket["entry_id"],
                    "line_id": bucket["line_id"], "quantity": bucket["quantity"],
                })
                if (proof is None or proof["act_digest"] != act["digest"]
                        or proof["entry_digest"] != bucket["entry_digest"]):
                    raise CostBasisBlocked("zero_cost_origin_unverified")
                zero_cost_lot["quantity_origin"] = proof
            allow_verified_quantity = allow_quantity_credits
            if allow_verified_quantity is None:
                # Automatic FIFO posting requires the downstream return and freight reversal schema.
                distinct_lines = {part["line_source"] for part in bucket["allocations"]}
                allow_verified_quantity = (
                    policy.inventory_method == "fifo"
                    and "quantity_origin" in zero_cost_lot
                    and await session.scalar(text("""
                        SELECT to_regprocedure(
                            'accounting.active_quantity_return_freight(integer,integer,date,integer)'
                        ) IS NOT NULL
                        AND (:single_origin OR to_regprocedure(
                            'accounting.quantity_shipment_lot_line_quantity(jsonb,text)'
                        ) IS NOT NULL)
                    """), {"single_origin": len(distinct_lines) == len(bucket["allocations"])})
                )
            if not (allow_verified_quantity and "quantity_origin" in zero_cost_lot
                    and await session.scalar(text("""
                      SELECT to_regprocedure('accounting.wms_shipment_quantity_history(integer,text)') IS NOT NULL
                    """))):
                raise CostBasisBlocked("positive_cost_required", zero_cost_lot=zero_cost_lot)
            cost_line["quantity_origin"] = zero_cost_lot["quantity_origin"]
        if issue_cost < 0:
            raise CostBasisBlocked("positive_cost_required")
        if include_valuation:
            cost_line["valuation"] = {**valuation, "posting_date": on.isoformat()}
        cost_lines.append(cost_line)
    return {"status": "verified", "policy_id": policy.id, "lots": cost_lines,
            "total_byn": format(sum((Decimal(row["cost_byn"]) for row in cost_lines), Decimal(0)), ".2f")}
