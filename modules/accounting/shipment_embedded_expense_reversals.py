"""Resolve reversal of costs that were already included in a physical sale."""

from collections import defaultdict
from datetime import date
from decimal import Decimal

from sqlalchemy import select, text

from modules.accounting import service
from modules.accounting.late_pool_reversal import schema_ready
from modules.accounting.models import Entry, Line
from modules.accounting.shipment_source_valuation import _text, _units, signed_cost_units


async def _adjustments(session, org, on, pages, shipment_ids, *, before_entry=None, include_split_sales=False):
    return (await session.execute(text("""
        SELECT r.entry_id,r.original_entry_id,original.posting_date,j.adjustment,r.basis->>'method' AS method,
               reversal.posting_date AS reversal_date,(r.basis->>'expense_id')::integer AS expense_id,
               credit.shipment_receipt_id AS returned_shipment_id,sale.entry_id AS sale_entry_id,
               rt.original_lot,rt.sku_code,rt.warehouse,rt.line_source,rt.receipt_line_id,rt.source_movement_id
        FROM accounting.pool_expense_reversal r
        JOIN accounting.entry reversal ON reversal.id=r.entry_id AND reversal.organization_id=r.organization_id
        JOIN accounting.entry original ON original.id=r.original_entry_id AND original.organization_id=r.organization_id
        CROSS JOIN LATERAL jsonb_array_elements(r.basis->'lines') j(adjustment)
        CROSS JOIN LATERAL (SELECT coalesce(
          (j.adjustment->>'source_entry_id')::integer,
          CASE WHEN :include_split THEN (j.adjustment->>'shipment_entry_id')::integer END
        ) AS entry_id) sale
        LEFT JOIN accounting.shipment_return_accounting_line rt
          ON j.adjustment->>'kind'='inventory'
          AND rt.accounting_line_id=(j.adjustment->>'source_line_id')::integer
          AND rt.accounting_entry_id=(j.adjustment->>'source_entry_id')::integer
        LEFT JOIN accounting.shipment_return_accounting_receipt credit
          ON credit.id=rt.receipt_id AND credit.organization_id=r.organization_id
        WHERE r.organization_id=:org AND reversal.posting_date<=:on
          AND (CAST(:before AS integer) IS NULL OR reversal.id<CAST(:before AS integer))
          AND ((j.adjustment->>'kind'='sold' AND sale.entry_id=ANY(CAST(:pages AS integer[])))
               OR credit.shipment_receipt_id=ANY(CAST(:shipments AS integer[])))
        ORDER BY reversal.posting_date,r.entry_id,(j.adjustment->>'source_line_id')::integer
    """), {"org": org, "on": on, "pages": pages, "shipments": shipment_ids,
           "before": before_entry, "include_split": include_split_sales})).mappings().all()


def _signed_amount(adjustment):
    if "side" in adjustment:
        return _units(adjustment["amount_byn"]) * (1 if adjustment["side"] == "credit" else -1)
    return _units(adjustment["credit_byn"])


async def for_shipment_profit(session, org, on, receipts):
    """Remove verified reversals of freight already included in booked shipment cost."""
    if not receipts or not await schema_ready(session):
        return {}
    by_receipt = {receipt.id: receipt for receipt in receipts}
    by_page = {}
    last_page = {}
    for receipt in receipts:
        pages = [page["entry_id"] for page in receipt.snapshot["pages"]]
        last_page[receipt.id] = max(pages)
        by_page.update(dict.fromkeys(pages, receipt))
    result = defaultdict(list)
    has_weighted_report = await session.scalar(text("""
        SELECT to_regprocedure('accounting.weighted_shipment_gross_reversal_sources(integer,date,integer[])') IS NOT NULL
    """))
    if has_weighted_report:
        weighted_sources = await session.scalar(text("""
            SELECT accounting.weighted_shipment_gross_reversal_sources(:org,:day,CAST(:ids AS integer[]))
        """), {"org": org, "day": on, "ids": list(by_receipt)})
        for source in weighted_sources:
            receipt_id = source["shipment_receipt_id"]
            if receipt_id not in by_receipt or by_page.get(source["shipment_entry_id"]) is not by_receipt[receipt_id]:
                raise service.AccountingError("Источник сторно не относится к выбранной отгрузке.")
            result[receipt_id].append(source)
    rows = await _adjustments(session, org, on, list(by_page), list(by_receipt), include_split_sales=True)
    amounts = defaultdict(int)
    sources = {}
    verified = set()
    for row in rows:
        if has_weighted_report and row["method"] == "weighted_average":
            continue
        adjustment = row["adjustment"]
        if adjustment["kind"] == "sold":
            sale_entry = row["sale_entry_id"]
            receipt = by_page[sale_entry]
            source_field, source_entry = "shipment_entry_id", sale_entry
        else:
            receipt = by_receipt[row["returned_shipment_id"]]
            sale_entry = last_page[receipt.id]
            source_field, source_entry = "return_entry_id", adjustment["source_entry_id"]
        sale_position = date.fromisoformat(receipt.command["posting_date"]), sale_entry
        if sale_position <= (row["posting_date"], row["original_entry_id"]):
            continue
        reversal = row["entry_id"]
        if reversal not in verified:
            await session.execute(text("SELECT accounting.verify_pool_expense_reversal(:entry)"), {"entry": reversal})
            verified.add(reversal)
        key = receipt.id, reversal, source_field, source_entry
        amounts[key] -= _signed_amount(adjustment)
        sources[key] = {
            "expense_id": row["expense_id"], "expense_entry_id": row["original_entry_id"],
            source_field: source_entry, "shipment_receipt_id": receipt.id,
            "posting_date": row["reversal_date"].isoformat(), "reversal_entry_id": reversal,
        }
    for key, amount in amounts.items():
        if amount:
            result[key[0]].append({**sources[key], "amount_byn": _text(amount)})
    return result


async def apply_to_return_basis(session, org, on, shipment, lines, *, before_entry=None):
    """Reconstruct cancelled cost per sealed sale credit, including old R453 receipts."""
    if not await schema_ready(session):
        return
    page_ids = [page["entry_id"] for page in shipment.snapshot["pages"]]
    shipment_end = date.fromisoformat(shipment.command["posting_date"]), max(page_ids)
    receipt_rows = await _adjustments(session, org, on, page_ids, [shipment.id], before_entry=before_entry)
    if any(row["method"] == "weighted_average" for row in receipt_rows):
        if not await session.scalar(text("""
            SELECT to_regprocedure(
                'accounting.weighted_reversal_return_sources(integer,integer,text,text,jsonb,date,integer,integer,integer)'
            ) IS NOT NULL
        """)):
            raise service.AccountingError("Для возврата после сторно нужно сверить среднюю стоимость по партиям.")
        receipt_rows = [row for row in receipt_rows if row["method"] != "weighted_average"]
    if not receipt_rows:
        return

    stock_credits = (await session.execute(select(Entry, Line).join(Line, Line.entry_id == Entry.id).where(
        Entry.id.in_(page_ids), Entry.organization_id == org,
        Line.side == "credit", Line.category == "asset", Line.quantity > 0,
    ))).all()
    credits_by_id = {line.id: (entry, line) for entry, line in stock_credits}
    mapped_accounts = defaultdict(set)
    for mapping in shipment.snapshot["mapping"]:
        mapped_accounts[mapping["line_source"], mapping["lot"]].add(mapping["account"])
    lots_by_dim = defaultdict(list)
    for row in lines:
        for lot in row["lots"]:
            for account in mapped_accounts[lot["line_source"], lot["lot"]]:
                lots_by_dim[account, lot["warehouse"], row["sku"], lot["lot"]].append(lot)

    corrections = {}
    verified = set()
    for row in receipt_rows:
        adjustment = row["adjustment"]
        expense_position = row["posting_date"], row["original_entry_id"]
        is_sale = adjustment["kind"] == "sold"
        if is_sale:
            match = credits_by_id.get(adjustment["shipment_credit_line_id"])
            if match is None:
                raise service.AccountingError("Сторно не связано с точной строкой списания исходной отгрузки.")
            sale, credit = match
            dim = (credit.account_code, credit.dimensions["warehouse"], credit.dimensions["sku"], credit.dimensions["lot"])
        else:
            if shipment_end <= expense_position:
                # A late cost was outside the issue's original ledger. Its return
                # adjustments are resolved by the separate late-cost basis.
                continue
            dim = adjustment["account"], row["warehouse"], row["sku_code"], row["original_lot"]
            if before_entry is not None and dim not in lots_by_dim:
                continue
            candidates = [(entry, line) for entry, line in stock_credits if
                          (line.account_code, line.dimensions["warehouse"], line.dimensions["sku"],
                           line.dimensions["lot"]) == dim]
            if len(candidates) != 1:
                raise service.AccountingError("Сторно возвратной партии требует однозначного исходного списания.")
            (sale, credit), = candidates
        if before_entry is not None and dim not in lots_by_dim:
            continue
        if (sale.posting_date, sale.id) <= expense_position:
            continue
        if row["entry_id"] not in verified:
            await session.execute(text("SELECT accounting.verify_pool_expense_reversal(:entry)"), {"entry": row["entry_id"]})
            verified.add(row["entry_id"])
        candidates = lots_by_dim[dim]
        if len(candidates) != 1 or Decimal(candidates[0]["shipped_quantity"]) != credit.quantity:
            raise service.AccountingError("Сумму сторно нельзя разделить между строками исходной отгрузки.")
        lot, = candidates
        if not is_sale and (row["line_source"] != lot["line_source"]
                            or row["receipt_line_id"] != lot["receipt_line_id"]
                            or row["source_movement_id"] != lot["source_movement_id"]):
            raise service.AccountingError("Сторно относится к возврату другой физической партии.")
        key = credit.id, row["entry_id"]
        _, fact = corrections.setdefault(key, (lot, {
            "expense_entry_id": row["original_entry_id"],
            "reversal_entry_id": row["entry_id"],
            "shipment_credit_line_id": credit.id,
            "sold_byn": "0.00",
            "previous_returns_byn": "0.00",
        }))
        side = "sold_byn" if is_sale else "previous_returns_byn"
        fact[side] = _text(signed_cost_units(fact[side]) + _signed_amount(adjustment))

    for lot, fact in corrections.values():
        booked = _units(lot["original_cogs_byn"])
        reduction = signed_cost_units(fact["sold_byn"]) + signed_cost_units(fact["previous_returns_byn"])
        if reduction > booked:
            raise service.AccountingError("Сторно превышает себестоимость исходной выдачи.")
        lot.setdefault("booked_original_cogs_byn", lot["original_cogs_byn"])
        lot["original_cogs_byn"] = _text(booked - reduction)
        lot.setdefault("embedded_expense_reversals", []).append(fact)
