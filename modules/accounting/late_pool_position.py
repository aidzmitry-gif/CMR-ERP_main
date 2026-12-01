"""Read the FIFO carrying amount of one verified expense at a ledger date."""
from collections import defaultdict
from datetime import date
from decimal import Decimal

from sqlalchemy import or_, select, text, tuple_
from sqlalchemy.exc import DBAPIError

from modules.accounting import service
from modules.accounting.late_cost_pool import _compare_pool, load_expense_pools
from modules.accounting.models import Entry, InventorySaleReceipt, Line, ShipmentAccountingReceipt
from modules.accounting.shipment_commands import verify_saved
from modules.accounting.shipment_return_posting import (
    ShipmentReturnAccountingLine,
    ShipmentReturnAccountingReceipt,
    _cents,
    _proportion,
    _quantity_units,
    _saved_record,
)
from modules.accounting.shipment_return_split import PHYSICAL_FREIGHT_RULE
from modules.accounting.shipment_source_valuation import _text as signed_cost_text
from modules.accounting.shipment_source_valuation import signed_cost_units
from modules.accounting.supplier_expense_calendar import today


def fifo_disposition_shares(movements, origins, sign, *, split_anchors=None, include_split_zero=False,
                            returned_sources=None, split_basis=None):
    """Compare the same physical sale in the two verified valuation histories."""
    returned_sources = returned_sources or {}
    for move in movements:
        signed_split = include_split_zero and move["kind"] == "shipment_split" and move["destinations"]
        layers = list(zip(move["baseline"]["layers"], move["prospective"]["layers"], strict=True))
        signed_resale = any((old["source_entry_id"], old["source_line_id"]) in returned_sources
                            and Decimal(old["amount_byn"]) != Decimal(new["amount_byn"]) for old, new in layers)
        if Decimal(move["delta_byn"]) == 0 and not signed_split and not signed_resale:
            continue
        if move["kind"] == "shipment_split":
            receipt_id = move["receipt_id"]
            anchor = (split_anchors or {}).get(receipt_id)
            if anchor is None or len(move["baseline"]["layers"]) != 1 or len(move["prospective"]["layers"]) != 1:
                raise service.AccountingError("Не подтверждена исходная выдача для распределённого расхода.")
            shipment = {"entry_id": anchor, "shipment_receipt_id": receipt_id}
        elif move["kind"] == "entry":
            shipment = {"entry_id": move["entry_id"]}
        else:
            raise service.AccountingError("Есть списание без денежной проводки. Требуется сверка назначения.")
        total = Decimal(0)
        for old, new in layers:
            key = old["source_entry_id"], old["source_line_id"]
            share = sign * (Decimal(new["amount_byn"]) - Decimal(old["amount_byn"]))
            if not share and not signed_split:
                continue
            returned = returned_sources.get(key)
            if ((key not in origins and returned is None) or (share < 0 and returned is None)
                    or old["inventory_dimensions"] != new["inventory_dimensions"]
                    or old["quantity"] != new["quantity"] or key != (new["source_entry_id"], new["source_line_id"])):
                raise service.AccountingError("Доля расхода не подтверждена по строке партии.")
            total += share
            source = returned if returned is not None else origins[key]
            sale = {**shipment, "receipt_id": source["receipt_id"],
                   "receipt_version": source["version"], "receipt_line_number": source["line_number"],
                   "lot": old["inventory_dimensions"]["lot"], "quantity": old["quantity"],
                   "account": old["inventory_account"], "dimensions": old["inventory_dimensions"],
                   "source_entry_id": key[0], "source_line_id": key[1],
                   **({name: returned[name] for name in ("acquisition_entry_id", "acquisition_line_id")}
                      if returned is not None else {}),
                   **({"shipment_credit_line_id": move["shipment_credit_line_id"]}
                      if "shipment_credit_line_id" in move else {}),
                   "amount_byn": format(share, ".2f")}
            if split_basis is not None and move["kind"] == "shipment_split":
                split_basis.add_issue(sale, move["destinations"], sign)
            yield sale
        if total != sign * Decimal(move["delta_byn"]):
            raise service.AccountingError("Доли партий не сходятся с суммой расхода по продаже.")


async def position(session, org, entry, package, on, procurement, *, split_basis=None):
    from modules.accounting.late_pool_reversal import posted_as_of

    calc = package["preview"]["calculation"]
    if any("return_origin_shipment_id" in row for row in calc["destinations"]):
        raise service.AccountingError("Для расчёта на дату нужна проверка стоимости возвратной партии.")
    if on < entry.posting_date:
        raise service.AccountingError("Дата расчёта раньше проведения расхода.")
    if on > today():
        raise service.AccountingError("Для расчёта нужна дата не позднее сегодняшней.")
    if calc["inventory_method"] != "fifo" or calc["document"]["currency"] != "BYN":
        raise service.AccountingError("Для этого расчёта требуется расход FIFO в BYN.")
    if reversal := await posted_as_of(session, org, entry.id, on):
        return {"as_of": on.isoformat(), "inventory_byn": "0.00", "sold_byn": "0.00",
                "remaining": [], "sale_lots": [], "sales": [], "reversal_entry_id": reversal}
    loaded = await load_expense_pools(session, org, package["expense_id"], package["source_version"],
                                      on, entry.policy_id, procurement)
    if split_basis is not None:
        split_basis.bind_shipments(loaded["pools"])
    origins = {(row["source_entry_id"], row["source_line_id"]): row for row in calc["source_apportionment"]}
    split_anchors = {split["receipt_id"]: split["anchor_entry_id"] for pool in loaded["pools"]
                     for split in pool["shipment_splits"].values()}
    sale_lots = [lot for pool in calc["pools"]
                 for lot in fifo_disposition_shares(pool["movements"], origins, 1, split_anchors=split_anchors,
                                                  include_split_zero=True, split_basis=split_basis)]
    source_lots = {(source["item"]["sku"], source["item"]["lot"])
                   for source in loaded["source"]["receipt_sources"]}
    pool_returns = {line.id for pool in loaded["pools"] for e, line in pool["rows"]
                    if e.posting_date <= on and e.operation == "customer_return" and line.side == "debit"
                    and line.dimensions.get("warehouse") == pool["warehouse"]
                    and line.dimensions.get("sku") == pool["sku"]}
    recorded = await _return_records(session, org, on, source_lots, pool_returns)
    return_origins = {(line["accounting_entry_id"], line["accounting_line_id"]) for _, line in recorded}
    relevant_returns = [(record, line) for record, line in recorded
                        if (line["sku_code"], line["original_lot"]) in source_lots]
    split_lots = {(sale["shipment_receipt_id"], sale["dimensions"]["warehouse"], sale["dimensions"]["sku"], sale["lot"])
                  for sale in sale_lots if "shipment_receipt_id" in sale}
    routed_returns, other_returns = [], []
    ordered_receipts = False
    for record, line in relevant_returns:
        identity = record["shipment_receipt_id"], line["warehouse"], line["sku_code"], line["original_lot"]
        trace = _return_cost_trace(record, line)
        ordered = _is_ordered_freight(trace, entry.id)
        ordered_receipts |= ordered
        (routed_returns if ordered or identity in split_lots else other_returns).append((record, line))
    returned_layers = {}
    for stock, sale, signed in await _restored_shares(
        session, org, entry, on, routed_returns, sale_lots, {}, calculation=calc, expense_id=package["expense_id"],
        follow_split_movements=True, split_basis=split_basis,
    ):
        if not signed:
            raise service.AccountingError("Партия возврата не относится к позднему расходу исходной выдачи.")
        _move_returned_expense(stock, sale, signed=True)
        key = stock["source_entry_id"], stock["source_line_id"]
        if key in returned_layers:
            raise service.AccountingError("Бухгалтерская строка возврата повторена в расчёте расхода.")
        purchase = origins.get((stock["acquisition_entry_id"], stock["acquisition_line_id"]))
        if purchase is None:
            raise service.AccountingError("Для возвращённой доли не найдена точная строка исходного поступления.")
        returned_layers[key] = {**purchase, **stock}
    transferred_lots = {(stock["warehouse"], stock["sku"], stock["lot"]) for stock in returned_layers.values()}
    descendants = {(record["receipt_id"], line["quality_line_id"])
                   for record, line in recorded
                   if (line["warehouse"], line["sku_code"], line["original_lot"]) in transferred_lots}

    remaining = []
    physical_sales = set(split_anchors.values())
    return_adjustments = {}
    projected_returns = set()
    for pool in loaded["pools"]:
        rows = [(e, line) for e, line in pool["rows"] if e.posting_date <= on]
        physical_sales.update(e.id for e, line in rows if (e.id, line.id) in pool["verified_values"].shipment_origins)
        return_adjustments.update({(e.id, line.id): origin for e, line in rows
            if e.operation == service.POOL_EXPENSE_REVERSAL and line.side == "credit" and line.quantity is None
            and (origin := pool["verified_values"].pool_origins.get((e.id, line.id))) in return_origins})
        omitted = {(e.id, line.id): line.amount for e, line in rows if e.id == entry.id
                   and line.dimensions.get("warehouse") == pool["warehouse"]
                   and line.dimensions.get("sku") == pool["sku"]}
        scoped_returns = {key: stock for key, stock in returned_layers.items()
                          if (stock["account"], stock["warehouse"], stock["sku"])
                          == (pool["account"], pool["warehouse"], pool["sku"])}
        if not omitted and not scoped_returns:
            continue
        if projected_returns & scoped_returns.keys():
            raise service.AccountingError("Расход по возврату распределён на несколько складских групп.")
        projected_returns.update(scoped_returns)
        replay = _compare_pool(rows, organization_id=org, account=pool["account"], warehouse=pool["warehouse"],
            sku=pool["sku"], method="fifo", on=on, additions={}, omitted=omitted,
            dispositions=[event for event in pool["dispositions"] if event.posting_date <= on],
            zeros=[event for event in pool["zeros"] if event.posting_date <= on],
            verified_values=pool["verified_values"], before_token=None, return_origins=return_origins,
            shipment_splits=pool["shipment_splits"],
            shipment_quantity_credits=[event for event in pool.get("shipment_quantity_credits", ())
                                       if event.posting_date <= on],
            returned_expense={key: Decimal(stock["amount_byn"]) for key, stock in scoped_returns.items()})
        sale_lots.extend(fifo_disposition_shares(replay["movements"], origins, -1, split_anchors=split_anchors,
                                                returned_sources=scoped_returns,
                                                include_split_zero=True, split_basis=split_basis))
        for layer in replay["remaining"]:
            delta = -Decimal(layer["delta_byn"])
            if delta:
                returned = scoped_returns.get((layer["source_entry_id"], layer["source_line_id"]))
                remaining.append({"account": pool["account"], "warehouse": pool["warehouse"], "sku": pool["sku"],
                    "lot": layer["dimensions"]["lot"], "source_entry_id": layer["source_entry_id"],
                    "source_line_id": layer["source_line_id"], "amount_byn": format(delta, ".2f"),
                    **({key: returned[key] for key in ("acquisition_entry_id", "acquisition_line_id")}
                       if returned is not None else {})})
    if projected_returns != returned_layers.keys():
        raise service.AccountingError("Возвращённая доля расхода отсутствует в журнале складской группы.")

    if descendants:
        await _restore_resale_returns(session, org, on, ordered_receipts, returned_layers, descendants,
                                      sale_lots, remaining)
    restored = await _restored_shares(
        session, org, entry, on, other_returns, sale_lots, return_adjustments,
        calculation=calc, expense_id=package["expense_id"], split_basis=split_basis,
    )
    for stock, sale, signed in restored:
        remaining.append(stock)
        _move_returned_expense(stock, sale, signed=signed)
    by_sale = defaultdict(Decimal)
    for lot in sale_lots:
        by_sale[lot["entry_id"]] += Decimal(lot["amount_byn"])
    sales = set(await session.scalars(select(InventorySaleReceipt.entry_id).join(Entry)
        .where(Entry.organization_id == org, InventorySaleReceipt.entry_id.in_(by_sale))))
    if not by_sale.keys() <= sales | physical_sales:
        raise service.AccountingError("Расход связан с производством или другим списанием. Требуется сверка назначения.")
    stock = sum((Decimal(layer["amount_byn"]) for layer in remaining), Decimal(0))
    sold = sum(by_sale.values(), Decimal(0))
    if stock + sold != Decimal(calc["request"]["capitalizable_amount_byn"]):
        raise service.AccountingError("Распределение по запасам и продажам не сходится с суммой первичного документа.")
    return {"as_of": on.isoformat(), "inventory_byn": format(stock, ".2f"), "sold_byn": format(sold, ".2f"),
            **({"ordered_receipt_returns": True} if ordered_receipts else {}),
            "remaining": remaining, "sale_lots": sale_lots, "sales": [{"entry_id": key, "amount_byn": format(value, ".2f")}
                                              for key, value in sorted(by_sale.items())]}


def _move_returned_expense(stock, sale, *, signed):
    shift = Decimal(stock["amount_byn"])
    original = Decimal(sale["amount_byn"])
    if shift > original and not signed:
        raise service.AccountingError("Доля в возвратах превышает надбавку по исходной продаже.")
    sale["amount_byn"] = format(original - shift, ".2f")
    sale["returned_byn"] = format(Decimal(sale.get("returned_byn", 0)) + shift, ".2f")


async def _restore_resale_returns(session, org, on, ordered, sources, descendants, sale_lots, remaining):
    hold = "Требуется сверить новый возврат ранее возвращённой партии."
    if not ordered or not await session.scalar(text("""
        SELECT to_regprocedure(
            'accounting.ordered_freight_resale_return_line(integer,date,integer,integer,integer,integer,integer,numeric)'
        ) IS NOT NULL
    """)):
        raise service.AccountingError(hold)
    matched = set()
    for sale in sale_lots:
        old = sources.get((sale["source_entry_id"], sale["source_line_id"]))
        if old is None or "shipment_credit_line_id" not in sale or not Decimal(sale["amount_byn"]):
            continue
        try:
            async with session.begin_nested():
                stock = await session.scalar(text("""
                    SELECT accounting.ordered_freight_resale_return_line(:org,:on,
                        greatest((SELECT max(id) FROM accounting.entry WHERE organization_id=:org),
                                 (SELECT max(registration_token) FROM accounting.monetary_return_fifo_source))+1,
                        :sale,:credit,:entry,:line,:amount)
                """), {"org": org, "on": on, "sale": sale["entry_id"], "credit": sale["shipment_credit_line_id"],
                       "entry": old["source_entry_id"], "line": old["source_line_id"],
                       "amount": Decimal(sale["amount_byn"])})
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) not in {"P0001", "P0002", "P0003"}:
                raise
            raise service.AccountingError(hold) from exc
        if stock is None:
            continue
        marker = stock["resale_return"]
        identity = marker["receipt_id"], marker["quality_line_id"]
        if identity not in descendants or identity in matched:
            raise service.AccountingError(hold)
        matched.add(identity)
        remaining.append({
            **{key: stock[key] for key in ("account", "source_entry_id", "source_line_id")},
            **{key: stock["dimensions"][key] for key in ("warehouse", "sku", "lot")},
            **{key: old[key] for key in ("acquisition_entry_id", "acquisition_line_id")},
            "amount_byn": sale["amount_byn"],
        })
        _move_returned_expense(remaining[-1], sale, signed=True)
    if matched != descendants:
        raise service.AccountingError(hold)


async def _return_records(session, org, on, source_lots, pool_returns):
    line = ShipmentReturnAccountingLine
    receipts = (await session.scalars(select(ShipmentReturnAccountingReceipt)
        .join(line, line.receipt_id == ShipmentReturnAccountingReceipt.id)
        .where(ShipmentReturnAccountingReceipt.organization_id == org, ShipmentReturnAccountingReceipt.posting_date <= on,
               or_(tuple_(line.sku_code, line.original_lot).in_(source_lots), line.accounting_line_id.in_(pool_returns)))
        .order_by(ShipmentReturnAccountingReceipt.posting_date,
                  ShipmentReturnAccountingReceipt.anchor_entry_id))).unique().all()
    return [(record, line) for row in receipts for record in [await _saved_record(session, row)]
            for line in record["lines"] if line["accounting_line_id"] in pool_returns
            or (line["sku_code"], line["original_lot"]) in source_lots]


def _return_cost_trace(record, returned):
    return next((trace for trace in record.get("late_cost_attribution", ())
                 if trace["quality_line_id"] == returned["quality_line_id"]), None)


def _is_ordered_freight(trace, entry_id):
    return (trace is not None and trace.get("physical_freight_basis") == PHYSICAL_FREIGHT_RULE
            and any(source["expense_entry_id"] == entry_id for source in trace["sources"]))


async def _restored_shares(session, org, expense, on, recorded, sale_lots, return_adjustments, *, calculation, expense_id,
                          follow_split_movements=False, split_basis=None):
    from modules.accounting.shipment_return_posting import _returned_expense_amounts

    restored, shipments, split_sources = [], {}, {}
    prior = defaultdict(int)
    for record, returned in recorded:
        shipment_id = record["shipment_receipt_id"]
        if shipment_id not in shipments:
            shipment = await session.get(ShipmentAccountingReceipt, shipment_id)
            if shipment is None or shipment.organization_id != org or shipment.act_digest != record["act_digest"]:
                raise service.AccountingError("Квитанция возврата относится к другой отгрузке.")
            await verify_saved(session, shipment)
            shipments[shipment_id] = shipment
        shipment = shipments[shipment_id]
        pages = {page["entry_id"] for page in shipment.snapshot["pages"]}
        physical_rows = [line for line in shipment.snapshot["act"]["snapshot"]["lines"]
                         if line["source"] == returned["line_source"]]
        if len(physical_rows) != 1 or physical_rows[0]["sku_code"] != returned["sku_code"]:
            raise service.AccountingError("Строка возврата не совпадает с исходным актом выдачи.")
        physical = physical_rows[0]
        matches = [sale for sale in sale_lots if sale["entry_id"] in pages and sale["lot"] == returned["original_lot"]
                   and sale["dimensions"]["warehouse"] == physical["warehouse"]
                   and sale["dimensions"]["sku"] == returned["sku_code"]]
        trace = _return_cost_trace(record, returned)
        ordered = _is_ordered_freight(trace, expense.id)
        if ordered:
            sources = [source for source in trace["sources"] if source["expense_entry_id"] == expense.id]
            if len(sources) != 1:
                raise service.AccountingError("Для приёмки повторён источник доставки.")
            source, = sources
            matches = [sale for sale in matches if sale["entry_id"] == source["shipment_entry_id"]
                       and all(sale[key] == source[key] for key in ("receipt_id", "receipt_version", "receipt_line_number"))]
            if len(matches) != 1:
                raise service.AccountingError("Доля доставки в возврате не совпадает с исходной продажей.")
        if not matches:
            continue
        share, = matches if len(matches) == 1 else (None,)
        if share is None:
            raise service.AccountingError("Возврат требует расчёта по нескольким строкам исходной выдачи.")
        sale_entry = await session.get(Entry, share["entry_id"])
        embedded = (sale_entry.posting_date, sale_entry.id) > (expense.posting_date, expense.id)
        late_split = not embedded and "shipment_receipt_id" in share
        if ordered and (embedded or late_split or record["posting_entry_id"] <= expense.id):
            raise service.AccountingError("Возврат приёмки не связан с ранее проведённой доставкой.")
        if split_basis is not None and embedded and "shipment_receipt_id" in share:
            raise service.AccountingError("Для сторно нужно сверить статьи возврата выдачи, уже включавшей расход.")
        sources = [source for source in (trace or {}).get("sources", ()) if source["expense_entry_id"] == expense.id]
        if late_split:
            if shipment_id not in split_sources:
                split_sources[shipment_id] = _sealed_late_sources(calculation, shipment, pages, expense, expense_id)
            exact = [source for source in split_sources[shipment_id]
                     if source["split_line_source"] == returned["line_source"]
                     and source["split_inventory_dimensions"] == share["dimensions"]
                     and all(source[key] == share[key]
                             for key in ("receipt_id", "receipt_version", "receipt_line_number"))]
            if len(exact) > 1 or sources != exact:
                raise service.AccountingError("Источник распределённого расхода не совпадает с проведённым пакетом.")
            if not exact:
                continue
            if (date.fromisoformat(record["posting_date"]), record["posting_entry_id"]) <= (expense.posting_date, expense.id):
                raise service.AccountingError("Дата возврата предшествует проведению распределённого расхода.")
            source, = exact
            parts = source["split_cost_allocations"]
            quantity = sum(Decimal(group["quantity"]) for group in parts)
            book = sum(_cents(group["original_byn"]) for group in parts)
            if _cents(trace["split_original_byn"]) != book:
                raise service.AccountingError("Исходная стоимость расхода в квитанции не совпадает с выдачей.")
        elif ordered:
            quantity = Decimal(trace["shipped_quantity"])
        else:
            mapping = [item for item in shipment.snapshot["mapping"]
                       if item["lot"] == returned["original_lot"] and item["account"] == share["account"]]
            if (len(mapping) != 1 or mapping[0]["line_source"] != returned["line_source"]
                    or Decimal(mapping[0]["quantity"]) != Decimal(share["quantity"])):
                raise service.AccountingError("Возврат требует расчёта по нескольким строкам исходной выдачи.")
            quantity = Decimal(share["quantity"])
        slices = [part for part in physical["origin_slices"]
                  if part["receipt_line_id"] == returned["receipt_line_id"]
                  and part["source_movement_id"] == returned["source_movement_id"]]
        if len(slices) != 1 or Decimal(slices[0]["qty"]) != quantity:
            raise service.AccountingError("Возвращённая партия не подтверждена источником исходной выдачи.")
        identity = (shipment_id, returned["line_source"], returned["receipt_line_id"], returned["source_movement_id"])
        previous = prior[identity]
        qty = _quantity_units(returned["quantity"])
        full = _quantity_units(quantity)
        prior[identity] += qty
        if previous + qty > full:
            raise service.AccountingError("Количество возвратов превышает подтверждённую выдачу.")
        if embedded:
            saved_cost = _cents(mapping[0]["cost_byn"])
            charge = _cents(share["amount_byn"])
            await _verify_embedded_rounding(session, org, expense, sale_entry, share, charge, previous, qty, full)
            if return_adjustments or record.get("embedded_expense_reversals"):
                saved_cost = await _embedded_book_at_return(session, org, shipment, record, returned, share, mapping[0])
            book = _proportion(saved_cost, previous + qty, full) - _proportion(saved_cost, previous, full)
            if saved_cost < charge or book != _cents(returned["original_cogs_byn"]):
                raise service.AccountingError("Себестоимость возврата отличается от исходной выдачи.")
            base = _proportion(saved_cost - charge, previous + qty, full) - _proportion(saved_cost - charge, previous, full)
            amount = book - base
        else:
            if (not sources or (not (late_split or ordered) and
                    sum(_cents(source["amount_byn"]) for source in sources) != _cents(share["amount_byn"]))
                    or any(source["shipment_entry_id"] != share["entry_id"] or
                           (source["receipt_id"], source["receipt_version"], source["receipt_line_number"]) !=
                           (share["receipt_id"], share["receipt_version"], share["receipt_line_number"])
                           for source in sources)
                    or _quantity_units(trace["shipped_quantity"]) != full
                    or _quantity_units(trace["previous_return_quantity"], zero_ok=True) != previous
                    or signed_cost_units(trace["returned_late_cogs_byn"]) != signed_cost_units(returned["late_cogs_byn"])):
                raise service.AccountingError("Для этого возврата не подтверждена доля позднего расхода.")
            split = _returned_expense_amounts(trace, returned["quantity"])
            if expense.id not in split:
                raise service.AccountingError("Для возврата нескольких расходов требуется сверка округления.")
            amount = signed_cost_units(split[expense.id])
            if split_basis is not None and late_split:
                split_basis.subtract_return(share, record, returned, trace["sources"], source, amount,
                                            previous=previous, quantity=qty, full=full)
        signed = late_split or ordered
        if amount < 0 and not signed:
            raise service.AccountingError("Доля расхода в возврате не может быть отрицательной.")
        if amount == 0:
            continue
        line = await session.get(Line, returned["accounting_line_id"])
        if not (follow_split_movements and signed):
            changes = (await session.execute(select(Entry.id, Line.id).join(Entry).where(
                Entry.organization_id == org, Entry.posting_date <= on, Line.id != line.id,
                Line.account_code == line.account_code,
                Line.dimensions["warehouse"].as_string() == line.dimensions["warehouse"],
                Line.dimensions["sku"].as_string() == line.dimensions["sku"],
                Line.dimensions["lot"].as_string() == returned["internal_lot_id"]))).all()
            if any(return_adjustments.get((entry_id, line_id)) != (line.entry_id, line.id)
                   for entry_id, line_id in changes):
                raise service.AccountingError("По возвращённой партии есть последующее движение. Требуется сверка доли расхода.")
        restored.append(({"account": line.account_code, "warehouse": line.dimensions["warehouse"],
                          "sku": line.dimensions["sku"], "lot": returned["internal_lot_id"],
                          "source_entry_id": line.entry_id, "source_line_id": line.id,
                          "acquisition_entry_id": share["source_entry_id"],
                          "acquisition_line_id": share["source_line_id"],
                          "amount_byn": signed_cost_text(amount)}, share, signed))
    return restored


def _sealed_late_sources(calculation, shipment, pages, expense, expense_id):
    from modules.accounting.shipment_late_cost_sources import _split_return_sources

    return [{"expense_id": expense_id, "expense_entry_id": expense.id, "shipment_entry_id": entry_id,
             "posting_date": expense.posting_date.isoformat(), "amount_byn": amount, **origin}
            for entry_id, amount, origin in _split_return_sources(
                calculation, {shipment.id: pages}, {shipment.id: shipment}, pages,
            )]


async def _embedded_book_at_return(session, org, shipment, record, returned, share, mapping):
    from modules.accounting.shipment_embedded_expense_reversals import apply_to_return_basis

    lot = {
        "line_source": returned["line_source"], "lot": returned["original_lot"],
        "receipt_line_id": returned["receipt_line_id"], "source_movement_id": returned["source_movement_id"],
        "warehouse": share["dimensions"]["warehouse"], "shipped_quantity": mapping["quantity"],
        "original_cogs_byn": mapping["cost_byn"],
    }
    await apply_to_return_basis(session, org, date.fromisoformat(record["posting_date"]), shipment,
                                [{"sku": returned["sku_code"], "lots": [lot]}],
                                before_entry=record["posting_entry_id"])
    trace = next((item["sources"] for item in record.get("embedded_expense_reversals", ())
                  if item["quality_line_id"] == returned["quality_line_id"]), [])
    if trace != lot.get("embedded_expense_reversals", []):
        raise service.AccountingError("Сторно в основании возврата отличается от сохранённых проводок.")
    return _cents(lot["original_cogs_byn"])


async def _verify_embedded_rounding(session, org, expense, sale, share, charge, previous, qty, full):
    if all(charge * boundary % full == 0 for boundary in (previous, previous + qty)):
        return
    origin = await session.get(Entry, share["source_entry_id"])
    dims = share["dimensions"]
    other = await session.scalar(select(Line.id).join(Entry).where(
        Entry.organization_id == org, Entry.id != expense.id,
        tuple_(Entry.posting_date, Entry.id) > (origin.posting_date, origin.id),
        tuple_(Entry.posting_date, Entry.id) < (sale.posting_date, sale.id),
        Line.account_code == share["account"], Line.quantity.is_(None),
        Line.dimensions["warehouse"].as_string() == dims["warehouse"],
        Line.dimensions["sku"].as_string() == dims["sku"],
        Line.dimensions["lot"].as_string() == dims["lot"]).limit(1))
    if other is not None:
        raise service.AccountingError("Для возврата нескольких расходов требуется сверка округления.")
