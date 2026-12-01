"""Recover and reprice the complete analytical split of a verified physical FIFO sale."""

import json
from collections import defaultdict
from decimal import Decimal, localcontext

from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from modules.accounting import sales, service
from modules.accounting.inventory_cost import project_source_allocation
from modules.accounting.models import ShipmentAccountingReceipt
from modules.accounting.shipment_commands import verify_saved
from modules.accounting.shipment_preview import (
    Allocation,
    canonical,
    shipment_cost_groups,
    shipment_cost_shares,
)
from modules.accounting.shipment_source_valuation import _text, _units, signed_cost_units
from modules.accounting.zero_value_disposals import InventoryDispositionAllocation


async def quantity_expense_replay_available(session):
    if session.get_bind().dialect.name != "postgresql":
        return False
    return bool(await session.scalar(text("""
        SELECT strpos(pg_get_functiondef(to_regprocedure(
            'accounting.itemized_pool_destinations(integer,date,integer,text,text,text,text,jsonb)'
        )), 'accounting.wms_shipment_quantity_history(') > 0
    """)))


async def verify_split_preview(session, calculated, cutoff, before_entry):
    """Compare server-calculated analytical cents with the independent ledger reader."""
    splits = [movement for pool in calculated["pools"] for movement in pool["movements"]
              if movement["kind"] == "shipment_split"]
    if not splits or session.get_bind().dialect.name != "postgresql":
        return
    if any(movement.get("quantity_only") for movement in splits) and not await quantity_expense_replay_available(session):
        splits = [movement for movement in splits if not movement.get("quantity_only")]
    if not splits:
        return
    if not await session.scalar(text("""
        SELECT to_regprocedure(
            'accounting.fifo_shipment_split_delta(integer,integer,text,jsonb,date,integer,numeric,numeric)'
        ) IS NOT NULL
    """)):
        return
    query = text("""
        SELECT accounting.fifo_shipment_split_delta(
            :org, :receipt, :account, CAST(:dimensions AS jsonb), :cutoff, :before_entry, :book, :new
        )
    """)
    try:
        async with session.begin_nested():
            for movement in splits:
                source, = movement["baseline"]["layers"]
                expected = await session.scalar(query, {
                    "org": calculated["organization_id"], "receipt": movement["receipt_id"],
                    "account": source["inventory_account"], "dimensions": json.dumps(source["inventory_dimensions"]),
                    "cutoff": cutoff, "before_entry": before_entry,
                    "book": Decimal(movement["baseline"]["amount_byn"]) * 100,
                    "new": Decimal(movement["prospective"]["amount_byn"]) * 100,
                })
                if sorted(map(canonical, expected)) != sorted(map(canonical, movement["destinations"])):
                    raise service.AccountingError("Поправки по статьям не совпадают с независимой сверкой базы.")
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) not in {"P0001", "P0002", "P0003"}:
            raise
        raise service.AccountingError("Для сверки поправок нужна полная подтверждённая выдача.") from exc


def project_shipment_split(split, origin, old, new, account):
    """Apply a valuation overlay to the whole lot issue and then split its cents."""
    allocations = split["allocations"]
    quantities = [row.quantity for row in allocations]
    quantity = sum(quantities, Decimal(0))
    original_cents = sum(group["cents"] for group in split["destinations"].values())
    original_cost = Decimal(original_cents).scaleb(-2)
    allocation = InventoryDispositionAllocation.model_validate({
        "allocation_version": 1,
        "valuation_method": "fifo",
        "quantity": quantity,
        "amount_byn": original_cost,
        "layers": [{
            "source_entry_id": origin[0],
            "source_line_id": origin[1],
            "inventory_account": account,
            "inventory_dimensions": old["dimensions"],
            "quantity": quantity,
            "amount_byn": original_cost,
        }],
    })
    projected = project_source_allocation([old], [new], allocation)
    prospective_cents = int(projected["allocation"].amount_byn * 100)
    groups = shipment_cost_groups(allocations, shipment_cost_shares(prospective_cents, quantities))
    destinations = []
    for key, saved in sorted(split["destinations"].items()):
        delta = groups[key]["cents"] - saved["cents"]
        if delta:
            destinations.append({
                "account": key[0], "dimensions": saved["dimensions"], "booked": saved["booked"],
                "delta_byn": format(Decimal(delta) / 100, ".2f"),
            })
    old.update(projected["baseline_layers"][0])
    new.update(projected["prospective_layers"][0])
    return {
        "kind": "shipment_split", "receipt_id": split["receipt_id"],
        "baseline": allocation.model_dump(mode="json"),
        "prospective": projected["allocation"].model_dump(mode="json"),
        "delta_byn": format(projected["delta_byn"], ".2f"), "destinations": destinations,
    }


def split_cost_basis(snapshot, account, dimensions, *, quantity_only=False):
    """Read the saved physical order and prove each booked amount in that order."""
    costs = [cost for cost in snapshot["costs"] if cost["account"] == account
             and cost["inventory_dimensions"] == dimensions and cost["method"] == "fifo"]
    if len(costs) != 1:
        raise service.AccountingError("Для распределения нужна исходная стоимость точной партии выдачи.")
    cost, = costs
    physical = {row["source"]: row for row in snapshot["act"]["snapshot"]["lines"]}
    matching_sources = {source for source, row in physical.items()
                        if row["warehouse"] == dimensions["warehouse"] and row["sku_code"] == dimensions["sku"]}
    mapping = [row for row in snapshot["mapping"] if row["account"] == account
               and row["lot"] == dimensions["lot"] and row["line_source"] in matching_sources]
    allocations = [Allocation.model_validate({key: value for key, value in row.items() if key != "cost_byn"})
                   for row in mapping]
    with localcontext() as context:
        context.prec = 64
        amounts = [Decimal(row["cost_byn"]) for row in mapping]
        quantities = [row.quantity for row in allocations]
        total_cents = int(Decimal(cost["issue_cost_byn"]) * 100)
        if (not quantities or sum(quantities) != Decimal(cost["issue_quantity"])
                or (total_cents != 0 if quantity_only else total_cents <= 0)
                or any(not sales.belongs(item.expense_account, "90.4") for item in allocations)):
            raise service.AccountingError("Доли партии не сходятся с количеством и стоимостью выдачи.")
        shares = shipment_cost_shares(total_cents, quantities)
        if [amount * 100 for amount in amounts] != shares:
            raise service.AccountingError("Суммы долей не совпадают с исходным распределением выдачи.")
        groups = shipment_cost_groups(allocations, shares)
    return allocations, groups, cost


def split_return_allocations(snapshot, movement):
    """Recover the signed cost of each physical line and analytical destination."""
    baseline = InventoryDispositionAllocation.model_validate(movement["baseline"])
    prospective = InventoryDispositionAllocation.model_validate(movement["prospective"])
    if len(baseline.layers) != 1 or len(prospective.layers) != 1:
        raise service.AccountingError("Не подтверждён источник партии распределённого расхода.")
    old, = baseline.layers
    new, = prospective.layers
    if (
        baseline.valuation_method != "fifo" or prospective.valuation_method != "fifo"
        or old.model_dump(exclude={"amount_byn"}) != new.model_dump(exclude={"amount_byn"})
    ):
        raise service.AccountingError("При перерасчёте изменилось физическое основание партии.")
    quantity_only = movement.get("quantity_only") is True
    allocations, booked, cost = split_cost_basis(
        snapshot, old.inventory_account, old.inventory_dimensions, quantity_only=quantity_only,
    )
    layers = cost.get("inventory_layers", [])
    if len(layers) != 1 or (layers[0].get("source_entry_id"), layers[0].get("source_line_id")) != (
        old.source_entry_id, old.source_line_id
    ):
        raise service.AccountingError("Строка поступления не совпадает с подтверждённой выдачей.")
    if quantity_only:
        proof = cost.get("quantity_origin")
        if (not isinstance(proof, dict)
                or (proof.get("entry_id"), proof.get("line_id")) != (old.source_entry_id, old.source_line_id)
                or proof.get("account") != old.inventory_account
                or proof.get("inventory_dimensions") != old.inventory_dimensions
                or proof.get("act_digest") != snapshot["act"]["digest"]
                or not isinstance(proof.get("quantity"), str)
                or Decimal(proof.get("quantity", "0")) != baseline.quantity):
            raise service.AccountingError("История количества расходится с подтверждённой выдачей партии.")
    quantities = [row.quantity for row in allocations]
    if sum(quantities, Decimal(0)) != baseline.quantity:
        raise service.AccountingError("Количество перерасчёта не совпадает с количеством партии.")
    original_cents = _units(movement["baseline"]["amount_byn"])
    updated_cents = _units(movement["prospective"]["amount_byn"])
    if (original_cents != sum(group["cents"] for group in booked.values())
            or updated_cents - original_cents != signed_cost_units(movement["delta_byn"])):
        raise service.AccountingError("Стоимость перерасчёта не совпадает с суммами исходной выдачи.")
    old_parts = shipment_cost_shares(original_cents, quantities)
    new_parts = shipment_cost_shares(updated_cents, quantities)
    grouped = shipment_cost_groups(allocations, [b - a for a, b in zip(old_parts, new_parts, strict=True)])
    observed = sorted((key[0], key[1], group["cents"]) for key, group in grouped.items() if group["cents"])
    sealed = sorted((row["account"], canonical(row["dimensions"]), signed_cost_units(row["delta_byn"]))
                    for row in movement["destinations"])
    if observed != sealed:
        raise service.AccountingError("Статьи возвращаемых строк не совпадают с проведённым распределением.")

    lines = defaultdict(dict)
    for item, original, updated in zip(allocations, old_parts, new_parts, strict=True):
        key = item.expense_account, canonical(item.expense_dimensions)
        part = lines[item.line_source].setdefault(key, {
            "account": item.expense_account, "dimensions": item.expense_dimensions,
            "quantity": Decimal(0), "original": 0, "updated": 0,
        })
        part["quantity"] += item.quantity
        part["original"] += original
        part["updated"] += updated
    return {line: [{
        "account": part["account"], "dimensions": part["dimensions"], "quantity": format(part["quantity"], "f"),
        "original_byn": _text(part["original"]), "adjusted_byn": _text(part["updated"]),
        "delta_byn": _text(part["updated"] - part["original"]),
    } for part in parts.values()] for line, parts in lines.items()}


async def load_split_shipments(session, org, rows, entry_lines, credits, *, quantity_credits=()):
    """Bind the split to all verified accounting pages, retaining zero-money groups."""
    buckets = defaultdict(list)
    for entry, line in rows:
        if (entry.id, line.id) in credits:
            source = entry.source.split(":part:", 1)[0]
            buckets[source, line.account_code, canonical(line.dimensions)].append((entry, line))
    if not buckets and not quantity_credits:
        return {}
    sources = {source for source, _, _ in buckets} | {credit.source for credit in quantity_credits}
    receipts = {saved.source: saved for saved in (await session.scalars(
        select(ShipmentAccountingReceipt).where(ShipmentAccountingReceipt.organization_id == org,
                                                ShipmentAccountingReceipt.source.in_(sources)))).all()}
    if receipts.keys() != sources:
        raise service.AccountingError("Не найдена подтверждённая выдача для распределения по статьям.")
    for saved in receipts.values():
        await verify_saved(session, saved)
    debits = {credit.id: debit for page in entry_lines.values() for debit, credit in zip(page, page[1:])}
    splits = {}
    for credit in quantity_credits:
        saved = receipts[credit.source]
        layer = credit.layer
        allocations, groups, cost = split_cost_basis(
            saved.snapshot, layer.inventory_account, layer.inventory_dimensions, quantity_only=True,
        )
        origin = cost.get("quantity_origin", {})
        if (saved.id != credit.receipt_id or saved.anchor_entry_id != credit.anchor_entry_id
                or saved.act_digest != credit.act_digest or Decimal(cost["issue_quantity"]) != layer.quantity
                or (origin.get("entry_id"), origin.get("line_id")) != (layer.source_entry_id, layer.source_line_id)):
            raise service.AccountingError("История количества расходится с подтверждённой выдачей партии.")
        splits[credit.anchor_entry_id, layer.source_line_id] = {
            "receipt_id": saved.id,
            "anchor_entry_id": saved.anchor_entry_id,
            "inventory_account": layer.inventory_account,
            "inventory_dimensions": layer.inventory_dimensions,
            "allocations": allocations,
            "destinations": {key: {**group, "booked": None} for key, group in groups.items()},
        }
    for (source, account, _), members in buckets.items():
        saved = receipts[source]
        allocations, groups, _ = split_cost_basis(saved.snapshot, account, members[0][1].dimensions)
        positive = {key for key, group in groups.items() if group["cents"]}
        if not positive or len(groups) < 2:
            raise service.AccountingError("В акте выдачи отсутствуют проводимые статьи распределения.")
        first = min(positive)
        zero_quantity = sum((group["quantity"] for group in groups.values() if not group["cents"]), Decimal(0))
        booked = {}
        for entry, credit in members:
            debit = debits.get(credit.id)
            key = (debit.account_code, canonical(debit.dimensions)) if debit is not None else None
            if (key not in positive or key in booked or debit.side != "debit" or debit.category != "expense"
                    or debit.quantity is not None or debit.currency != "BYN" or credit.amount != debit.amount
                    or credit.amount * 100 != groups[key]["cents"]
                    or credit.quantity != groups[key]["quantity"] + (zero_quantity if key == first else 0)):
                raise service.AccountingError("Строка проводки не совпадает с распределением исходной выдачи.")
            booked[key] = (entry.id, debit.id, credit.id)
        if booked.keys() != positive:
            raise service.AccountingError("Для расчёта нужны все страницы проводки по партии выдачи.")
        split = {
            "receipt_id": saved.id,
            "anchor_entry_id": saved.anchor_entry_id,
            "inventory_account": account,
            "inventory_dimensions": members[0][1].dimensions,
            "allocations": allocations,
            "destinations": {key: {**group, "booked": booked.get(key)} for key, group in groups.items()},
        }
        for entry, credit in members:
            splits[entry.id, credit.id] = split
    return splits
