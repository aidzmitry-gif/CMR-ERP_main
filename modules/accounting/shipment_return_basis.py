"""Read-only first-return illustration based on the exact original posted shipment.

No return registry, credit note, warehouse operation, posting or bank refund.
"""
from collections import defaultdict
from datetime import date, datetime
from fractions import Fraction
from zoneinfo import ZoneInfo

from pydantic import Field, model_validator
from sqlalchemy import select, text

from modules.accounting import service, shipment_commands, shipment_preview
from modules.accounting import shipment_source_valuation as valuation
from modules.accounting.models import ShipmentAccountingReceipt
from modules.accounting.schemas import Input, Quantity


class Pick(Input):
    line_source: str = Field(min_length=1, max_length=200)
    lot: str = Field(min_length=1, max_length=200)
    receipt_line_id: int = Field(gt=0, strict=True)
    quantity: Quantity


class Selection(Input):
    cost_as_of: date | None = None
    settlement_on: date | None = None
    act_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    lines: list[Pick] = Field(min_length=1, max_length=300)

    @model_validator(mode="after")
    def unique_lots(self):
        if len({(r.line_source, r.lot, r.receipt_line_id) for r in self.lines}) != len(self.lines):
            raise ValueError("Поступление партии в строке акта выбрано дважды.")
        return self


def _qty(value):
    scaled = Fraction(value) * 1_000_000
    if scaled.denominator != 1 or scaled <= 0:
        raise service.AccountingError("Не подтверждена точность количества партии.")
    return int(scaled)


def _quantity(units):
    return (f"{units // 1_000_000}.{units % 1_000_000:06d}").rstrip("0").rstrip(".")


_BOOK_FIELDS = ("net_byn", "vat_byn", "gross_byn")
_SOURCE_FIELDS = ("net", "tax", "gross")
_ORIGINAL_FIELDS = ("net_original", "vat_original", "gross_original")


def _verified_foreign_amounts(saved, receipt, terms):
    from modules.accounting.fx_shipment_commands import _cost_mapping

    error = "Валютные суммы и партии нужно сверить с проведённой отгрузкой."
    if saved.command.get("format") != "fx-shipment-v1":
        raise service.AccountingError(error)
    basis = saved.snapshot["fx_basis"]
    value = basis["valuation"]
    act = receipt["snapshot"]
    identity = {
        "organization_id": act["organization_id"], "act_id": receipt["act_id"],
        "act_digest": receipt["digest"], "invoice_id": act["document_id"],
        "invoice_version": act["document_version"], "invoice_sha256": act["content_sha256"],
        "currency": terms["currency"], "operation_date": act["operation_date"],
    }
    if any(value[key] != expected for key, expected in identity.items()):
        raise service.AccountingError(error)
    book = value["lines"]
    by_number = {row["line_no"]: row for row in book}
    source = {row["line_no"]: row for row in terms["lines"]}
    if (len(by_number) != len(book) or len(source) != len(terms["lines"]) or by_number.keys() != source.keys()
            or any(value["totals"][field] != terms["totals"][field] for field in _SOURCE_FIELDS)):
        raise service.AccountingError(error)
    for number, row in source.items():
        posted = by_number[number]
        if any(row[key] != posted[key] for key in ("sku_code", "quantity", *_SOURCE_FIELDS)):
            raise service.AccountingError(error)
        net, vat, gross = (valuation._units(posted[field]) for field in _BOOK_FIELDS)
        if net + vat != gross:
            raise service.AccountingError(error)

    # These outer FX receipt fields are not covered by the reviewed basis digest.
    # Compare them to the verified commercial valuation and inventory-cost calculation.
    expense = next((row["account"] for row in basis["draft_lines"] if row["role"] == "cost_of_sales"), None)
    if expense is None:
        raise service.AccountingError(error)
    signed_mapping = _cost_mapping(basis["inventory_cost"], expense)
    if (sorted(map(shipment_preview.canonical, saved.snapshot["mapping"])) !=
            sorted(map(shipment_preview.canonical, signed_mapping))
            or saved.snapshot["commercial"] != [
                {field: row[field] for field in ("line_no", *_BOOK_FIELDS)} for row in book
            ]):
        raise service.AccountingError(error)
    origins = {}
    for lot in basis["inventory_cost"]["lots"]:
        for allocation in lot["allocations"]:
            key = (allocation["line_source"], lot["lot"])
            if key in origins:
                raise service.AccountingError(error)
            origins[key] = (lot["acquisition"], allocation)
    return by_number, origins


def _verified_foreign_origin(origins, part, batch):
    error = "Поступление партии не совпадает с проведённой отгрузкой."
    origin = origins.get((part["source"], batch["lot"]))
    if origin is None:
        raise service.AccountingError(error)
    acquisition, allocation = origin
    if (allocation["receipt_line_id"] != batch["receipt_line_id"]
            or allocation["source_movement_id"] != batch["source_movement_id"]
            or _qty(allocation["qty"]) != _qty(batch["qty"])):
        raise service.AccountingError(error)
    if acquisition.get("kind") == "customer_return":
        returned = batch.get("customer_return_origin")
        if not returned or any(returned[key] != acquisition[key] for key in (
            "admission_id", "quality_line_id", "accounting_receipt_id", "accounting_line_id",
        )):
            raise service.AccountingError(error)
        return {"customer_return_origin": returned}
    if not batch.get("primary_source_line") or batch["primary_source_line"] != acquisition["source_line"]:
        raise service.AccountingError(error)
    return {}


async def _verified_byn_resale_origin(session, org, saved, part, batch, allocation):
    returned = batch.get("customer_return_origin")
    error = "Не удалось подтвердить возвратную партию по исходной отгрузке."
    if not returned or session.get_bind().dialect.name != "postgresql":
        raise service.AccountingError(error)
    monetary = returned["accounting_line_id"] is not None
    has_cost = valuation._units(allocation["original_cogs_byn"]) > 0
    if monetary:
        function = "monetary_resale_return_basis"
    else:
        function = "valued_customer_return_basis" if has_cost else "quantity_customer_return_origin"
    signature = f"accounting.{function}(integer,integer,text,integer,integer)"
    if not await session.scalar(text("SELECT to_regprocedure(:signature) IS NOT NULL"), {"signature": signature}):
        raise service.AccountingError(error)
    sealed = await session.scalar(
        text(f"SELECT accounting.{function}(:org,:shipment,:source,:line,:movement)"),
        {"org": org, "shipment": saved.id, "source": part["source"], "line": batch["receipt_line_id"],
         "movement": batch["source_movement_id"]},
    )
    if monetary:
        origin = sealed["origin"] if sealed else {}
        if (origin.get("kind") != "monetary_customer_return" or sealed["act_digest"] != saved.act_digest
                or origin.get("line_id") != returned["accounting_line_id"]
                or any(origin.get(key) != returned[key] for key in (
                    "admission_id", "accounting_receipt_id", "quality_line_id",
                ))
                or _qty(sealed["full_quantity"]) != _qty(batch["qty"])
                or sealed["original_cogs_byn"] != allocation["original_cogs_byn"]):
            raise service.AccountingError(error)
        return {"customer_return_origin": returned, "monetary_resale_basis": sealed}
    proof = sealed["origin"] if sealed and has_cost else sealed
    if (not proof or proof.get("kind") != "quantity_customer_return" or sealed.get("act_digest") != saved.act_digest
            or any(proof.get(key) != returned[key] for key in ("admission_id", "accounting_receipt_id", "quality_line_id"))):
        raise service.AccountingError(error)
    quantity = sealed["full_quantity"] if has_cost else proof["shipped_quantity"]
    if (_qty(quantity) != _qty(batch["qty"])
            or has_cost and sealed["original_cogs_byn"] != allocation["original_cogs_byn"]):
        raise service.AccountingError(error)
    return {"customer_return_origin": returned, **({"booked_return_groups": sealed["groups"]} if has_cost else {})}


async def _split_purchase_return_costs(session, org, saved, allocation, sources, *, foreign, weighted):
    error = "Нет однозначной связи партии отгрузки со строкой поступления."
    locators = {(batch["receipt_line_id"], batch["source_movement_id"]) for batch in sources}
    primary = {batch.get("primary_source_line") for batch in sources}
    if (foreign or len(locators) != len(sources) or len(primary) != 1 or None in primary
            or session.get_bind().dialect.name != "postgresql"):
        raise service.AccountingError(error)
    locator_quantities = {(batch["receipt_line_id"], batch["source_movement_id"]): _qty(batch["qty"])
                          for batch in sources}
    expected_cost = valuation._units(allocation["original_cogs_byn"])
    if expected_cost or weighted:
        function = "weighted_purchase_return_slices" if weighted else "monetary_purchase_return_slices"
        if not await session.scalar(text("SELECT to_regprocedure(:signature) IS NOT NULL"), {
            "signature": f"accounting.{function}(integer,integer,text,text)",
        }):
            raise service.AccountingError(error)
        shares = (await session.execute(text(f"""
            SELECT * FROM accounting.{function}(:org,:shipment,:source,:lot)
        """), {"org": org, "shipment": saved.id, "source": allocation["line_source"], "lot": allocation["lot"]})).all()
        amounts = {(row.receipt_line_id, row.source_movement_id): format(row.original_byn, ".2f") for row in shares}
        if (len(shares) != len(sources) or
                {(row.receipt_line_id, row.source_movement_id): _qty(row.shipped_quantity) for row in shares}
                != locator_quantities or sum(valuation._units(amount) for amount in amounts.values()) != expected_cost):
            raise service.AccountingError(error)
        return amounts
    if not await session.scalar(text("""
                SELECT to_regprocedure('accounting.quantity_shipment_lot_line_quantity(jsonb,text)') IS NOT NULL
    """)):
        raise service.AccountingError(error)
    for batch in sources:
        proof = await session.scalar(text("""
            SELECT accounting.quantity_customer_return_origin(:org,:shipment,:source,:line,:movement)
        """), {"org": org, "shipment": saved.id, "source": allocation["line_source"],
               "line": batch["receipt_line_id"], "movement": batch["source_movement_id"]})
        if not proof or _qty(proof["shipped_quantity"]) != _qty(batch["qty"]):
            raise service.AccountingError(error)
    return dict.fromkeys(locators, "0.00")


async def original_basis(session, org, receipt, *, cost_as_of=None, core=None):
    source = f"wms:physical-shipment:{org}:{receipt['source_key']}"
    saved = await session.scalar(select(ShipmentAccountingReceipt).where(
        ShipmentAccountingReceipt.organization_id == org, ShipmentAccountingReceipt.source == source))
    if saved is None:
        raise service.AccountingError("Сначала подтвердите бухгалтерское проведение исходной отгрузки.")
    await shipment_commands.verify_saved(session, saved)
    act = receipt["snapshot"]
    if saved.act_digest != receipt["digest"] or saved.snapshot["act"]["snapshot"] != act:
        raise service.AccountingError("Бухгалтерское основание относится к другой версии акта.")
    terms = receipt.get("source_commercial")
    currency = terms["currency"] if terms else None
    foreign = currency in {"USD", "EUR"}
    if currency != "BYN" and not foreign:
        raise service.AccountingError("Для возврата нужны подтверждённые суммы отгрузки в BYN, USD или EUR.")
    origins = {}
    if foreign:
        posted, origins = _verified_foreign_amounts(saved, receipt, terms)
    else:
        posted = {r["line_no"]: r for r in saved.snapshot["commercial"]}
    weighted_lots = {(cost["inventory_dimensions"]["warehouse"], cost["inventory_dimensions"]["sku"],
                      cost["inventory_dimensions"]["lot"]) for cost in saved.snapshot["costs"]
                     if cost.get("method") == "weighted_average"}
    physical = {r["source"]: r for r in act["lines"]}
    costs = defaultdict(lambda: [0, 0])
    for r in saved.snapshot["mapping"]:
        key = (r["line_source"], r["lot"])
        if key[0] not in physical:
            raise service.AccountingError("Партия не относится к исходному акту.")
        costs[key][0] += _qty(r["quantity"])
        costs[key][1] += valuation._units(r["cost_byn"])
    groups = defaultdict(list)
    for source_key, physical_row in physical.items():
        groups[physical_row["line_no"]].append(physical_row)
    lines = []
    by_source = defaultdict(list)
    for (line_source, lot), (cnt, cost) in sorted(costs.items()):
        by_source[line_source].append({"line_source": line_source, "lot": lot, "shipped_quantity": _quantity(cnt),
                                      "original_cogs_byn": valuation._text(cost)})
    for row in terms["lines"]:
        number = row["line_no"]
        accounting = posted.get(number)
        if not accounting or (not foreign and any(
            row[k] != accounting[v] for k, v in zip(_SOURCE_FIELDS, _BOOK_FIELDS, strict=True)
        )):
            raise service.AccountingError("Суммы акта, счёта и проводки нужно сверить.")
        lots = []
        for part in groups[number]:
            allocated = by_source[part["source"]]
            if sum(_qty(lot["shipped_quantity"]) for lot in allocated) != _qty(part["qty"]):
                raise service.AccountingError("Партии не покрывают количество исходной отгрузки.")
            # A typed accounting allocation alone cannot identify a physical batch;
            # reconcile it against the actual WMS source and the posted primary receipt.
            batches = receipt["source_batches"].get(part["source"], [])
            by_lot = defaultdict(list)
            for batch in batches:
                by_lot[batch["lot"]].append(batch)
            if set(by_lot) != {lot["lot"] for lot in allocated}:
                raise service.AccountingError("Нет однозначной связи партии отгрузки со строкой поступления.")
            for allocation in allocated:
                sources = by_lot[allocation["lot"]]
                if (any(batch["unit"] != receipt["source_invoice_lines"][number]["unit"] for batch in sources)
                        or sum(_qty(batch["qty"]) for batch in sources) != _qty(allocation["shipped_quantity"])):
                    raise service.AccountingError("Количество, единица или основание партии не подтверждены.")
                shares = None
                if len(sources) > 1:
                    weighted = (part["warehouse"], row["sku_code"], allocation["lot"]) in weighted_lots
                    shares = await _split_purchase_return_costs(
                        session, org, saved, allocation, sources, foreign=foreign, weighted=weighted,
                    )
                for batch in sources:
                    origin = _verified_foreign_origin(origins, part, batch) if foreign else {}
                    if not foreign and not batch.get("primary_source_line"):
                        origin = await _verified_byn_resale_origin(session, org, saved, part, batch, allocation)
                    if shares is not None:
                        origin["original_cogs_byn"] = shares[batch["receipt_line_id"], batch["source_movement_id"]]
                    lots.append({**allocation, **origin, "warehouse": part["warehouse"], "warehouse_id": part["warehouse_id"],
                                 "shipped_quantity": _quantity(_qty(batch["qty"])),
                                 "receipt_line_id": batch["receipt_line_id"], "source_movement_id": batch["source_movement_id"],
                                 "primary_source_line": batch["primary_source_line"]})
        if sum(_qty(lot["shipped_quantity"]) for lot in lots) != _qty(row["quantity"]):
            raise service.AccountingError("Количество строки не совпадает с фактической отгрузкой.")
        invoice = receipt["source_invoice_lines"][number]
        original = dict(zip(_ORIGINAL_FIELDS, (row[k] for k in _SOURCE_FIELDS), strict=True)) if foreign else {}
        lines.append({**original, "line_no": number, "sku": row["sku_code"], "name": invoice["name"],
                      "unit": invoice["unit"], "shipped_quantity": row["quantity"], "lots": lots,
                      **{field: accounting[field] for field in _BOOK_FIELDS}})
    dated = {}
    if cost_as_of is not None:
        if (cost_as_of < max(date.fromisoformat(act["operation_date"]), date.fromisoformat(saved.command["posting_date"]))
                or cost_as_of > datetime.now(ZoneInfo("Europe/Minsk")).date()):
            raise service.AccountingError("Дата расчёта должна быть не раньше проведённой отгрузки и не позже сегодняшнего дня.")
        from modules.accounting.shipment_late_cost_sources import (
            for_entries,
            weighted_return_adjustments,
        )

        entries = [page["entry_id"] for page in saved.snapshot["pages"]]
        weighted = await weighted_return_adjustments(session, org, cost_as_of, saved, lines) if not foreign else None
        costs = await for_entries(session, org, cost_as_of, core, entries, exact_fifo_lots=not foreign,
                                  include_reversed=not foreign, weighted_return=weighted)
        reversed_splits = any("split_cost_allocations" in source and source.get("reversed_by") is not None
                              for rows in costs.values() for source in rows)
        supports_reversed_splits = reversed_splits and await session.scalar(text("""
            SELECT to_regprocedure(
              'accounting.split_return_groups_after_reversal(integer,integer,text,text,jsonb,date,integer)'
            ) IS NOT NULL
        """))
        direct_freight = (
            await _direct_freight_bases(session, org, saved.id, cost_as_of, lines, costs) if not foreign else {}
        )
        attach_late_costs(lines, costs, saved.snapshot["pages"], supports_reversed_splits=supports_reversed_splits,
                          direct_freight=direct_freight)
        if not foreign:
            from modules.accounting.shipment_embedded_expense_reversals import apply_to_return_basis

            await apply_to_return_basis(session, org, cost_as_of, saved, lines)
        dated["cost_as_of"] = cost_as_of.isoformat()
    return {**dated, "act_id": receipt["act_id"], "act_digest": receipt["digest"], "source_key": receipt["source_key"],
            "invoice_id": act["document_id"], "invoice_version": act["document_version"],
            "accounting_entry_id": saved.anchor_entry_id, "shipped_on": act["operation_date"], "currency": currency,
            "lines": lines, "return_history": "unverified", "available_return_quantity": None, "can_post": False}


def _physical_identity(lot):
    return lot["line_source"], lot["lot"], lot["receipt_line_id"], lot["source_movement_id"]


async def _direct_freight_bases(session, org, shipment_id, cutoff, lines, costs):
    if session.get_bind().dialect.name != "postgresql":
        return {}
    supports_history = any("reversed_by" in source for sources in costs.values() for source in sources)
    if supports_history:
        supports_history = await session.scalar(text("""
            SELECT to_regprocedure('accounting.direct_freight_history_groups(integer,integer,jsonb,jsonb)')
                   IS NOT NULL
        """))
    primaries = {
        "procurement:receipt:{receipt_id}:{receipt_version}:{receipt_line_number}".format(**source)
        for sources in costs.values() for source in sources
        if all(key in source for key in ("shipment_inventory_line", "receipt_id", "receipt_version", "receipt_line_number"))
        and (supports_history or "reversed_by" not in source)
    }
    groups = defaultdict(list)
    for line in lines:
        for lot in line["lots"]:
            if lot["primary_source_line"] in primaries:
                groups[_physical_identity(lot)[:2]].append(lot)
    slices = [_physical_identity(lot) for lots in groups.values() if len(lots) > 1 for lot in lots]
    if not slices or not await session.scalar(text("""
        SELECT to_regprocedure('accounting.direct_freight_return_basis(integer,integer,text,text,integer,integer,date,integer)')
               IS NOT NULL
    """)):
        return {}
    physical, lots, receipts, movements = map(list, zip(*slices, strict=True))
    results = (await session.execute(text("""
        SELECT slices.*, accounting.direct_freight_return_basis(
            :org,:shipment,physical,lot,receipt,movement,:cutoff,NULL
        ) AS basis
        FROM unnest(CAST(:physical AS text[]),CAST(:lots AS text[]),
                    CAST(:receipts AS integer[]),CAST(:movements AS integer[])) slices(physical,lot,receipt,movement)
    """), {"org": org, "shipment": shipment_id, "cutoff": cutoff, "physical": physical,
           "lots": lots, "receipts": receipts, "movements": movements})).all()
    return {tuple(row[:4]): row.basis for row in results if row.basis is not None}


def attach_late_costs(lines, costs, pages, *, supports_reversed_splits=False, direct_freight=None):
    direct_freight = direct_freight or {}
    postings = {p["entry_id"]: p["posting"]["lines"] for p in pages}
    by_origin = defaultdict(list)
    for row in lines:
        for lot in row["lots"]:
            by_origin[(lot["primary_source_line"], row["sku"], lot["warehouse"], lot["lot"])].append(lot)
            lot["late_cost_sources"] = []
            lot["posted_late_cost_byn"] = "0.00"
            lot.pop("late_cost_status", None)
    for entry_id, sources in costs.items():
        for source in sources:
            if not all(type(source.get(key)) is int and source[key] > 0
                       for key in ("receipt_id", "receipt_version", "receipt_line_number")):
                raise service.AccountingError("Поздний расход не подтверждён до конкретной строки поступления.")
            primary = "procurement:receipt:{receipt_id}:{receipt_version}:{receipt_line_number}".format(**source)
            if "split_inventory_dimensions" in source:
                dims = source["split_inventory_dimensions"]
                if not isinstance(dims, dict) or any(not isinstance(dims.get(key), str) or not dims[key]
                                                     for key in ("sku", "warehouse", "lot")):
                    raise service.AccountingError("Не подтверждены товар, склад и лот позднего расхода.")
                matches = [lot for lot in by_origin.get((primary, dims["sku"], dims["warehouse"], dims["lot"]), [])
                           if lot["line_source"] == source.get("split_line_source")]
                if "split_receipt_line_id" in source:
                    matches = [lot for lot in matches if lot["receipt_line_id"] == source["split_receipt_line_id"]
                               and lot["source_movement_id"] == source["split_source_movement_id"]]
                if len(matches) != 1 or entry_id not in postings or source["shipment_entry_id"] != entry_id:
                    raise service.AccountingError("Партия распределённого расхода отсутствует в исходной выдаче.")
                lot, = matches
                parts = source["split_cost_allocations"]
                if (sum(_qty(part["quantity"]) for part in parts) != _qty(lot["shipped_quantity"])
                        or sum(valuation._units(part["original_byn"]) for part in parts)
                        != valuation._units(lot["original_cogs_byn"])
                        or sum(valuation.signed_cost_units(part["delta_byn"]) for part in parts)
                        != valuation.signed_cost_units(source["amount_byn"])):
                    raise service.AccountingError("Распределение затрат не совпадает со стоимостью и количеством строки.")
                if source.get("reversed_by") is not None:
                    lot.setdefault("reversed_late_cost_sources", []).append(source)
                    if supports_reversed_splits:
                        lot["late_cost_status"] = "requires_split_posting"
                    continue
                lot["late_cost_status"] = "requires_split_posting"
                lot["late_cost_sources"].append(source)
                continue
            if type(source.get("shipment_inventory_line")) is not int or source["shipment_inventory_line"] <= 0:
                raise service.AccountingError("Поздний расход не подтверждён до конкретной строки поступления.")
            index = source["shipment_inventory_line"] - 1
            posted = postings.get(entry_id, [])
            if source["shipment_entry_id"] != entry_id or index >= len(posted):
                raise service.AccountingError("Строка списания не найдена в проводках выбранного акта.")
            line = posted[index]
            if line["side"] != "credit" or not line.get("quantity"):
                raise service.AccountingError("Строка проводки не подтверждает списание товара.")
            dims = line["dimensions"]
            matches = by_origin.get((primary, dims.get("sku"), dims.get("warehouse"), dims.get("lot")), [])
            if len(matches) > 1 and "reversed_by" in source and direct_freight:
                reversal = {key: source[key] for key in ("expense_entry_id", "reversed_by")}
                if all(reversal in direct_freight.get(_physical_identity(lot), {}).get("reversals", ())
                       for lot in matches):
                    for lot in matches:
                        basis = direct_freight[_physical_identity(lot)]
                        lot["physical_freight_group"] = basis["groups"][0]
                        lot["late_cost_status"] = "requires_split_posting"
                        lot.setdefault("reversed_late_cost_sources", []).append(reversal)
                    continue
            if len(matches) > 1 and "reversed_by" not in source and direct_freight:
                portions = []
                for lot in matches:
                    basis = direct_freight.get(_physical_identity(lot))
                    expected = [part for part in basis["sources"]
                                if all(part[key] == source[key] for key in (
                                    "expense_id", "expense_entry_id", "shipment_entry_id", "posting_date",
                                    "receipt_id", "receipt_version", "receipt_line_number", "shipment_inventory_line",
                                ))] if basis else []
                    if len(expected) != 1 or _qty(basis["full_quantity"]) != _qty(lot["shipped_quantity"]):
                        raise service.AccountingError("Расход нельзя однозначно отнести к поступлениям выбранной партии.")
                    portions.append((lot, basis["groups"][0], expected[0]))
                if sum(valuation.signed_cost_units(part["amount_byn"]) for _, _, part in portions) != (
                    valuation.signed_cost_units(source["amount_byn"])
                ):
                    raise service.AccountingError("Доли поступлений не покрывают проведённый расход.")
                for lot, group, part in portions:
                    lot["physical_freight_group"] = group
                    lot["late_cost_status"] = "requires_split_posting"
                    lot["late_cost_sources"].append(part)
                continue
            if len(matches) != 1:
                raise service.AccountingError("Расход нельзя однозначно отнести к партии в выбранном акте.")
            lot = matches[0]
            if source.get("reversed_by") is not None:
                lot.setdefault("reversed_late_cost_sources", []).append(source)
                continue
            lot["late_cost_sources"].append(source)
    for lots in by_origin.values():
        for lot in lots:
            if "physical_freight_group" in lot:
                basis = direct_freight[_physical_identity(lot)]
                if (lot["late_cost_sources"] != basis["sources"]
                        or lot.get("reversed_late_cost_sources", []) != basis.get("reversals", [])):
                    raise service.AccountingError("Для партии требуется сверить разные основания поправок себестоимости.")
            amount = sum(
                (valuation.signed_cost_units if "split_cost_allocations" in source or "before_cogs_byn" in source
                 else valuation._units)(source["amount_byn"]) for source in lot["late_cost_sources"]
            )
            if amount < 0 and valuation._units(lot["original_cogs_byn"]) + amount < 0:
                raise service.AccountingError("Поправки превышают стоимость исходной строки выдачи.")
            lot["posted_late_cost_byn"] = valuation._text(amount)


def split_return_delta(lot, previous, quantity, full):
    """Apply rounding to both carrying values at the same physical boundaries."""
    original = valuation._units(lot["original_cogs_byn"])
    adjusted = original + valuation.signed_cost_units(lot["posted_late_cost_byn"])
    if adjusted < 0 or not 0 <= previous < previous + quantity <= full:
        raise service.AccountingError("Границы расчёта стоимости возвращаемой партии не подтверждены.")
    end = previous + quantity
    return (valuation._proportion(adjusted, end, full) - valuation._proportion(adjusted, previous, full)
            - valuation._proportion(original, end, full) + valuation._proportion(original, previous, full))


def preview(basis, selection):
    if selection.act_digest != basis["act_digest"]:
        raise service.AccountingError("Версия исходного акта не совпадает.")
    requested = {(row.line_source, row.lot, row.receipt_line_id): _qty(row.quantity) for row in selection.lines}
    amounts = [0, 0, 0, 0]
    foreign = basis.get("currency") in {"USD", "EUR"}
    original_totals = [0, 0, 0]
    dated = "cost_as_of" in basis
    total_late = 0
    chosen = []
    for row in basis["lines"]:
        cnt = cogs = late = 0
        parts = []
        for lot in row["lots"]:
            qty = requested.pop((lot["line_source"], lot["lot"], lot["receipt_line_id"]), 0)
            if not qty:
                continue
            full = _qty(lot["shipped_quantity"])
            if qty > full or (str(row["unit"]).strip().lower().rstrip(".") in {"шт", "штука"} and qty % 1_000_000):
                raise service.AccountingError("Количество не соответствует отгруженной партии или единице товара.")
            cnt += qty
            share = valuation._proportion(valuation._units(lot["original_cogs_byn"]), qty, full)
            cogs += share
            portion = {}
            if dated:
                if lot.get("late_cost_status") == "requires_split_posting":
                    increment = split_return_delta(lot, 0, qty, full)
                else:
                    increment = valuation._proportion(valuation._units(lot["posted_late_cost_byn"]), qty, full)
                late += increment
                portion["selected_late_cost_byn"] = valuation._text(increment)
            parts.append({**lot, **portion, "selected_quantity": _quantity(qty), "selected_original_cogs_byn": valuation._text(share)})
        if not cnt:
            continue
        shipped = _qty(row["shipped_quantity"])
        net, vat, gross = valuation._cumulative(cnt, shipped, valuation._units(row["net_byn"]),
                                               valuation._units(row["gross_byn"]))
        original = {}
        if foreign:
            parts_original = valuation._cumulative(cnt, shipped, valuation._units(row["net_original"]),
                                                   valuation._units(row["gross_original"]))
            original_totals = [a + b for a, b in zip(original_totals, parts_original, strict=True)]
            original = dict(zip(_ORIGINAL_FIELDS, map(valuation._text, parts_original), strict=True))
        total_late += late
        portion = {"late_cost_byn": valuation._text(late), "cogs_with_late_cost_byn": valuation._text(cogs + late)} if dated else {}
        chosen.append({**portion, **original, "line_no": row["line_no"], "quantity": _quantity(cnt), "lots": parts,
                       "net_byn": valuation._text(net), "vat_byn": valuation._text(vat),
                       "gross_byn": valuation._text(gross), "original_cogs_byn": valuation._text(cogs)})
        amounts = [a+b for a,b in zip(amounts, (net, vat, gross, cogs), strict=True)]
    if requested:
        raise service.AccountingError("Выбранная строка или партия не найдена в исходном акте.")
    cost_fields = {"late_cost_byn": valuation._text(total_late),
                   "cogs_with_late_cost_byn": valuation._text(amounts[3] + total_late)} if dated else {}
    currency = {"currency": basis["currency"]} if foreign else {}
    original = dict(zip(_ORIGINAL_FIELDS, map(valuation._text, original_totals), strict=True)) if foreign else {}
    return {**currency, **({"cost_as_of": basis["cost_as_of"]} if dated else {}), "act_id": basis["act_id"], "act_digest": basis["act_digest"], "invoice_id": basis["invoice_id"],
            "calculation": "illustration_first_return_with_posted_costs" if dated else "illustration_first_return_original_cost", "return_history": "unverified",
            "available_return_quantity": None, "can_post": False, "selected_lines": chosen,
            "totals": {**cost_fields, **original, **dict(zip(("net_byn", "vat_byn", "gross_byn", "original_cogs_byn"),
                               map(valuation._text, amounts), strict=True))}}
