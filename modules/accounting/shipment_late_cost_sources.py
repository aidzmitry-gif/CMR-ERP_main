"""Resolve authenticated posted late expenses to their exact shipment ledger entries."""
import json
from decimal import Decimal

from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from modules.accounting import service
from modules.accounting.models import Entry, Line, ShipmentAccountingReceipt


async def for_entries(session, org_id, end, core, targets, *, exact_fifo_lots=False, include_reversed=False,
                      weighted_return=None):
    from modules.accounting.late_cost_receipts import verify_receipt
    from modules.accounting.late_pool_cost import load_package
    from modules.accounting.models import LateCostReceipt

    adjustments = {entry_id: [] for entry_id in targets}
    if not adjustments:
        return adjustments
    reversals = {}
    if session.get_bind().dialect.name == "postgresql" and await session.scalar(text(
            "SELECT to_regclass('accounting.pool_expense_reversal') IS NOT NULL")):
        reversals = dict((await session.execute(text("""
            SELECT r.original_entry_id,r.entry_id FROM accounting.pool_expense_reversal r
            JOIN accounting.entry e ON e.id=r.entry_id
            WHERE r.organization_id=:org AND e.posting_date<=:day
        """), {"org": org_id, "day": end})).all())
    entries = (await session.scalars(select(Entry).where(
        Entry.organization_id == org_id, Entry.operation == "inventory_late_cost",
        Entry.posting_date <= end,
    ).order_by(Entry.posting_date, Entry.id))).all()
    for entry in entries:
        if entry.rule_version == "late-cost-pool-v3":
            package = await load_package(session, org_id, entry.id)
            expense_id = package["expense_id"]
            calc = package["preview"]["calculation"]
            destinations = [(d["identity"], d["delta_byn"], {}) for d in calc["destinations"]
                            if d["kind"] == "entry" and d["identity"] in adjustments]
            if exact_fifo_lots and calc["inventory_method"] == "fifo" and destinations:
                destinations = await _fifo_origins(session, org_id, calc, destinations)
            destinations.extend(await _split_destinations(session, org_id, calc, targets, exact_fifo_lots))
            if exact_fifo_lots and weighted_return is not None:
                destinations.extend(weighted_return.get(entry.id, ()))
            else:
                destinations.extend(await _weighted_destinations(session, org_id, calc, targets, exact_fifo_lots))
        else:
            procurement = getattr(core.services, "procurement_source", None)
            if procurement is None:
                raise service.AccountingError("Не удалось проверить основание позднего расхода.")
            await verify_receipt(session, org_id, entry.id, procurement)
            receipt = await session.get(LateCostReceipt, entry.id)
            expense_id = receipt.expense_id
            destinations = [(d["entry_id"], d["amount_byn"], {
                "receipt_id": share["receipt_id"], "receipt_version": share["version"],
                "receipt_line_number": share["line_number"], "shipment_inventory_line": d["inventory_line"],
            }) for share in receipt.calculation["shares"]
                            if share["destination"] == "disposed" for d in share["expense_destinations"]]
        reversal = reversals.get(entry.id)
        if reversal is not None and destinations:
            await session.execute(text("SELECT accounting.verify_pool_expense_reversal(:entry)"), {"entry": reversal})
            if not include_reversed:
                continue
        for shipment_entry, amount, origin in destinations:
            if shipment_entry in targets and (Decimal(amount) != 0 or "split_cost_allocations" in origin):
                adjustments[shipment_entry].append({
                    "expense_id": expense_id, "expense_entry_id": entry.id, "shipment_entry_id": shipment_entry,
                    "posting_date": entry.posting_date.isoformat(), "amount_byn": amount, **origin,
                    **({"reversed_by": reversal} if reversal is not None else {}),
                })
    if exact_fifo_lots and weighted_return:
        for rows in weighted_return.values():
            for shipment_entry, amount, origin in rows:
                if "weighted_reversal_of" in origin:
                    adjustments[shipment_entry].append({
                        "shipment_entry_id": shipment_entry, "amount_byn": amount, **origin,
                    })
    return adjustments


async def weighted_return_adjustments(session, org_id, cutoff, shipment, lines):
    from modules.accounting.shipment_source_valuation import _text, signed_cost_units

    costs = {(row["inventory_dimensions"]["warehouse"], row["inventory_dimensions"]["sku"],
              row["inventory_dimensions"]["lot"]): row for row in shipment.snapshot["costs"]
             if row.get("method") == "weighted_average"}
    if not costs or session.get_bind().dialect.name != "postgresql" or not await session.scalar(text("""
        SELECT to_regprocedure('accounting.weighted_freight_return_sources(integer,integer,text,text,jsonb,date,integer)')
               IS NOT NULL
    """)):
        return None
    sliced = await session.scalar(text("""
        SELECT to_regprocedure(
            'accounting.weighted_freight_return_sources(integer,integer,text,text,jsonb,date,integer,integer,integer)'
        ) IS NOT NULL
    """))
    locator_arguments = ",s.receipt_line_id,s.source_movement_id" if sliced else ""
    await service.lock_organization(session, org_id)
    scopes = []
    for line in lines:
        for lot in line["lots"]:
            cost = costs.get((lot["warehouse"], line["sku"], lot["lot"]))
            if cost is not None:
                scopes.append({"line_source": lot["line_source"], "account": cost["account"],
                               "dimensions": cost["inventory_dimensions"], "primary_source": lot["primary_source_line"],
                               "receipt_line_id": lot["receipt_line_id"], "source_movement_id": lot["source_movement_id"]})
    try:
        async with session.begin_nested():
            rows = (await session.execute(text(f"""
                SELECT s.line_source,s.dimensions,s.primary_source,s.receipt_line_id,s.source_movement_id,
                       part.value AS allocation
                FROM jsonb_to_recordset(CAST(:scopes AS jsonb))
                  s(line_source text,account text,dimensions jsonb,primary_source text,
                    receipt_line_id integer,source_movement_id integer)
                CROSS JOIN LATERAL jsonb_array_elements(accounting.weighted_freight_return_sources(
                  :org,:shipment,s.line_source,s.account,s.dimensions,:cutoff,NULL{locator_arguments}
                )) part(value)
                ORDER BY part.value->>'posting_date',(part.value->>'expense_entry_id')::integer,s.line_source
            """), {"org": org_id, "shipment": shipment.id, "cutoff": cutoff,
                     "scopes": json.dumps(scopes, ensure_ascii=False)})).all()
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) not in {"P0001", "P0002", "P0003"}:
            raise
        raise service.AccountingError("Не подтверждены доли поздних расходов по исходной партии.") from exc
    adjustments = {}
    for row in rows:
        primary = (row.primary_source or "").split(":")
        if len(primary) != 5 or primary[:2] != ["procurement", "receipt"] or any(
            not value.isascii() or not value.isdecimal() or len(value) > 10 or not 0 < int(value) <= 2147483647
            for value in primary[2:]
        ):
            raise service.AccountingError("Не подтверждена строка поступления для позднего расхода.")
        receipt_id, version, line_number = map(int, primary[2:])
        parts = row.allocation["parts"]
        amount = _text(sum(signed_cost_units(part["delta_byn"]) for part in parts))
        adjustments.setdefault(row.allocation["expense_entry_id"], []).append((shipment.anchor_entry_id, amount, {
            "shipment_receipt_id": shipment.id, "split_inventory_dimensions": row.dimensions,
            "split_line_source": row.line_source, "split_cost_allocations": parts,
            "receipt_id": receipt_id, "receipt_version": version, "receipt_line_number": line_number,
            **({"split_receipt_line_id": row.receipt_line_id,
                "split_source_movement_id": row.source_movement_id} if sliced else {}),
            **({key: row.allocation[key] for key in
                ("weighted_reversal_of", "expense_id", "expense_entry_id", "posting_date")}
               if "weighted_reversal_of" in row.allocation else {}),
        }))
    return adjustments


async def _weighted_destinations(session, org_id, calculation, targets, exact_lots):
    weighted = [row for row in calculation["destinations"]
                if row["kind"] == "weighted_shipment" and Decimal(row["delta_byn"]) != 0]
    if not weighted:
        return []
    receipt_ids = {row["identity"] for row in weighted}
    receipts = {receipt.id: receipt for receipt in (await session.scalars(select(ShipmentAccountingReceipt).where(
        ShipmentAccountingReceipt.organization_id == org_id, ShipmentAccountingReceipt.id.in_(receipt_ids),
    ))).all()}
    if receipts.keys() != receipt_ids:
        raise service.AccountingError("Не подтверждена отгрузка по позднему расходу.")
    destinations = []
    target_ids = set(targets)
    for row in weighted:
        receipt = receipts[row["identity"]]
        matched = target_ids & {page["entry_id"] for page in receipt.snapshot["pages"]}
        if not matched:
            continue
        if exact_lots:
            raise service.AccountingError("Для возврата нужно рассчитать долю позднего расхода по партии.")
        destinations.append((min(matched), row["delta_byn"], {
            "shipment_receipt_id": receipt.id, "account": row["account"], "dimensions": row["dimensions"],
        }))
    return destinations


async def _split_destinations(session, org_id, calculation, targets, exact_fifo_lots):
    from modules.accounting.shipment_commands import verify_saved

    splits = [row for row in calculation["destinations"] if row["kind"] == "shipment_split"]
    if not splits:
        return []
    receipts = {receipt.id: receipt for receipt in (await session.scalars(select(ShipmentAccountingReceipt).where(
        ShipmentAccountingReceipt.organization_id == org_id,
        ShipmentAccountingReceipt.id.in_({row["identity"] for row in splits}),
    ))).all()}
    if receipts.keys() != {row["identity"] for row in splits}:
        raise service.AccountingError("Не найден исходный акт выдачи по статьям позднего расхода.")
    matched = {}
    for identity, receipt in receipts.items():
        pages = {page["entry_id"] for page in receipt.snapshot["pages"]}
        if pages.intersection(targets):
            await verify_saved(session, receipt)
            matched[identity] = pages
    if exact_fifo_lots:
        return _split_return_sources(calculation, matched, receipts, targets)
    destinations = []
    for row in splits:
        pages = matched.get(row["identity"])
        if pages is None:
            continue
        receipt = receipts[row["identity"]]
        booked = row["booked"]
        entry_id = booked[0] if booked else receipt.anchor_entry_id
        if entry_id not in pages:
            raise service.AccountingError("Статья расхода не относится к подтверждённой выдаче.")
        destinations.append((entry_id, row["delta_byn"], {
            "shipment_receipt_id": receipt.id, "account": row["account"],
            "dimensions": row["dimensions"], "booked": booked,
        }))
    return destinations


def _split_return_sources(calculation, matched, receipts, targets):
    from modules.accounting.shipment_cost_split import split_return_allocations
    from modules.accounting.shipment_preview import canonical
    from modules.accounting.shipment_source_valuation import _text, signed_cost_units

    origins = {(row["source_entry_id"], row["source_line_id"]): row for row in calculation["source_apportionment"]}
    expected = [row for row in calculation["destinations"] if row["kind"] == "shipment_split"
                and row["identity"] in matched]
    covered = []
    result = []
    for pool in calculation["pools"]:
        for move in pool["movements"]:
            if move["kind"] != "shipment_split" or not move["destinations"] or move["receipt_id"] not in matched:
                continue
            layers = move["baseline"]["layers"]
            if len(layers) != 1:
                raise service.AccountingError("Не подтверждён источник партии распределённого расхода.")
            layer, = layers
            origin = origins.get((layer["source_entry_id"], layer["source_line_id"]))
            if origin is None:
                raise service.AccountingError("Не подтверждена строка поступления для распределённого расхода.")
            covered.extend({"kind": "shipment_split", "identity": move["receipt_id"], **row}
                           for row in move["destinations"])
            receipt_id = move["receipt_id"]
            entry_id = min(matched[receipt_id].intersection(targets))
            allocations = split_return_allocations(receipts[receipt_id].snapshot, move)
            for line_source, parts in allocations.items():
                deltas = [signed_cost_units(part["delta_byn"]) for part in parts]
                if any(deltas):
                    result.append((entry_id, _text(sum(deltas)), {
                        "shipment_receipt_id": receipt_id, "split_inventory_dimensions": layer["inventory_dimensions"],
                        "split_line_source": line_source, "split_cost_allocations": parts,
                        "receipt_id": origin["receipt_id"], "receipt_version": origin["version"],
                        "receipt_line_number": origin["line_number"],
                    }))
    if sorted(map(canonical, covered)) != sorted(map(canonical, expected)):
        raise service.AccountingError("Статьи позднего расхода не покрывают исходные партии выдачи.")
    return result


async def _fifo_origins(session, org_id, calculation, destinations):
    from modules.accounting.inventory_allocation_loader import _replaced_credit_line_ids
    from modules.accounting.late_pool_position import fifo_disposition_shares
    from modules.accounting.zero_value_disposals import InventoryDispositionAllocation

    origins = {(r["source_entry_id"], r["source_line_id"]): r for r in calculation["source_apportionment"]}
    wanted = {entry for entry, amount, _ in destinations if Decimal(amount)}
    if not wanted:
        return []
    rows = (await session.scalars(select(Line).join(Entry).where(
        Entry.organization_id == org_id, Entry.id.in_(wanted)).order_by(Line.entry_id, Line.id))).all()
    by_entry = {}
    for row in rows:
        by_entry.setdefault(row.entry_id, []).append(row)
    result = []
    for pool in calculation["pools"]:
        for move in pool["movements"]:
            if move["kind"] != "entry" or move["entry_id"] not in wanted:
                continue
            entry_id = move["entry_id"]
            lines = by_entry.get(entry_id, [])
            baseline = InventoryDispositionAllocation.model_validate(move["baseline"])
            credit_lines = lines
            if "shipment_credit_line_id" in move:
                credit_lines = [line for line in lines if line.id == move["shipment_credit_line_id"]]
            credit_ids = _replaced_credit_line_ids(credit_lines, pool["account"], baseline)
            ordinals = {line.id: i for i, line in enumerate(lines, 1)}
            positive_layers = (layer for layer in baseline.layers if layer.amount_byn > 0)
            positions = {(layer.source_entry_id, layer.source_line_id): ordinals[line_id]
                         for layer, line_id in zip(positive_layers, credit_ids, strict=True)}
            for share in fifo_disposition_shares([move], origins, 1):
                index = positions.get((share["source_entry_id"], share["source_line_id"]))
                if index is None:
                    raise service.AccountingError("Для доли расхода отсутствует денежная строка списания партии.")
                result.append((entry_id, share["amount_byn"], {
                    "receipt_id": share["receipt_id"], "receipt_version": share["receipt_version"],
                    "receipt_line_number": share["receipt_line_number"], "shipment_inventory_line": index}))
    for entry_id in wanted:
        if (sum(Decimal(amount) for target, amount, _ in destinations if target == entry_id)
                != sum(Decimal(amount) for target, amount, _ in result if target == entry_id)):
            raise service.AccountingError("Доли партий не покрывают расход по строкам отгрузки.")
    return result
