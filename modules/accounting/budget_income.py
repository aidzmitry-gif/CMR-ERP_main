"""Accrual income for the budget, reconciled with the posted profit and loss report."""

from collections import defaultdict
from decimal import Decimal
from itertools import batched

from sqlalchemy import select
from sqlalchemy.orm import load_only

from modules.accounting import expenses, reports, service
from modules.accounting.models import Entry, RepairAccountingReceipt, ShipmentAccountingReceipt
from modules.accounting.repair_accounting import receipt_matches_entry
from modules.sales.accounting_ownership import DealOwnership
from modules.sales.invoice_issuance import InvoiceIssuanceReceipt
from modules.sales.models import DealDocument
from modules.sales.reservation_source import SalesReservationSource
from modules.sales.service_performances import ServicePerformance, ServicePerformanceReversal

INCOME_GROUPS = {
    "inventory_sale": "goods_sales",
    "customer_return": "goods_sales",
    "customer_service_sale": "service_sales",
    "customer_service_reversal": "service_sales",
    "repair_service": "service_sales",
}


async def _service_acts(session, org_id, sales, reversals):
    async def read_entries(ids, *, reversal):
        found = []
        for batch in batched(ids, 500):
            link = ServicePerformanceReversal if reversal else ServicePerformance
            query = select(link.entry_id, ServicePerformance, DealDocument, InvoiceIssuanceReceipt).select_from(link)
            if reversal:
                query = query.join(ServicePerformance, ServicePerformance.id == link.performance_id)
            query = (query.join(DealDocument, DealDocument.id == ServicePerformance.document_id)
                     .join(DealOwnership, DealOwnership.deal_id == DealDocument.deal_id)
                     .join(InvoiceIssuanceReceipt, InvoiceIssuanceReceipt.document_id == DealDocument.id)
                     .where(link.entry_id.in_(batch), link.organization_id == org_id,
                            ServicePerformance.organization_id == org_id, DealOwnership.organization_id == org_id))
            found.extend((await session.execute(query)).all())
        return found

    rows = [*await read_entries(sales, reversal=False), *await read_entries(reversals, reversal=True)]
    sources = {}
    for entry_id, performed, document, issuance in rows:
        try:
            invoice = SalesReservationSource.financial_source_values(document, org_id, issuance)
        except (ValueError, KeyError, TypeError, ArithmeticError):
            continue
        if (invoice["version"], invoice["content_sha256"]) != (
            performed.document_version, performed.content_sha256,
        ):
            continue
        document_url = (
            f"/sales/organizations/{org_id}/deals/{invoice['deal_id']}/document-register/{invoice['document_id']}"
        )
        sources[entry_id] = {
            "document_id": invoice["document_id"], "document_version": invoice["version"],
            "document_number": invoice["number"], "deal_id": invoice["deal_id"],
            "document_url": document_url,
            "service_act_id": performed.id, "act_number": performed.act_number,
            "original_entry_id": performed.entry_id,
        }
    return sources


async def _paid_repair_keys(session, org_id, entries):
    ids = (entry.id for entry in entries.values() if entry.operation == "repair_service")
    keys = {}
    for batch in batched(ids, 500):
        query = select(RepairAccountingReceipt).options(load_only(
            RepairAccountingReceipt.entry_id, RepairAccountingReceipt.organization_id,
            RepairAccountingReceipt.service_request_id, RepairAccountingReceipt.request_key,
            RepairAccountingReceipt.source_version, RepairAccountingReceipt.digest,
        )).where(
            RepairAccountingReceipt.organization_id == org_id,
            RepairAccountingReceipt.entry_id.in_(batch), RepairAccountingReceipt.coverage == "paid",
        )
        for receipt in (await session.scalars(query)).all():
            if receipt_matches_entry(receipt, entries[receipt.entry_id]):
                keys[receipt.entry_id] = receipt.request_key
    return keys


async def _goods_return_sources(session, org_id, entries):
    candidates = defaultdict(set)
    for entry in entries.values():
        if entry.operation == "customer_return" and entry.source.startswith(f"accounting:shipment-return:{org_id}:"):
            candidates[entry.source.rsplit(":part:", 1)[0]].add(entry.id)
    if not candidates:
        return {}

    from modules.accounting.shipment_commands import verify_saved
    from modules.accounting.shipment_return_posting import (
        ShipmentReturnAccountingReceipt as ReturnReceipt,
    )
    from modules.accounting.shipment_return_posting import _saved_record

    sources = {}
    verified_shipments = set()
    for batch in batched(candidates, 500):
        rows = await session.execute(select(ReturnReceipt, ShipmentAccountingReceipt)
            .join(ShipmentAccountingReceipt, ShipmentAccountingReceipt.id == ReturnReceipt.shipment_receipt_id)
            .where(ReturnReceipt.organization_id == org_id, ShipmentAccountingReceipt.organization_id == org_id,
                   ReturnReceipt.source.in_(batch)))
        for receipt, shipment in rows:
            returned = await _saved_record(session, receipt)
            shipment_source = f"/shipments/{returned['source_key']}"
            if (shipment.source != f"wms:physical-shipment:{org_id}:{returned['source_key']}"
                    or shipment.act_digest != returned["act_digest"]
                    or receipt.snapshot.get("intake_id") != returned["intake_id"]
                    or not candidates[receipt.source] <= set(returned["posting_entry_ids"])):
                raise service.AccountingError("Источник возврата не совпадает с проведённой отгрузкой.")
            if shipment.id not in verified_shipments:
                await verify_saved(session, shipment)
                verified_shipments.add(shipment.id)
            act = shipment.snapshot["act"]["snapshot"]
            if (not isinstance(act, dict) or expenses.digest(act) != returned["act_digest"]
                    or act.get("organization_id") != org_id or act.get("source_key") != returned["source_key"]
                    or any(type(act.get(key)) is not int or act[key] <= 0 for key in ("document_id", "document_version"))):
                raise service.AccountingError("Счёт исходной отгрузки возврата не подтверждён.")
            source = {
                "receipt_id": returned["receipt_id"], "receipt_digest": returned["digest"],
                "intake_id": returned["intake_id"],
                "intake_url": (f"/wms/organizations/{org_id}{shipment_source}"
                               f"/return-intakes/{returned['intake_request_key']}"),
                "shipment_receipt_id": shipment.id,
                "shipment_document_url": f"/accounting/organizations/{org_id}{shipment_source}/document",
                "invoice_id": act["document_id"], "invoice_version": act["document_version"],
            }
            sources.update(dict.fromkeys(candidates[receipt.source], source))
    return sources


async def _journal_sources(session, org_id, movement_lines):
    entries = {}
    for ids in batched(movement_lines, 500):
        query = select(Entry).where(Entry.organization_id == org_id, Entry.id.in_(ids))
        entries.update({row.id: row for row in (await session.scalars(query)).all()})
    if entries.keys() != movement_lines.keys():
        raise service.AccountingError("Доходы бюджета не совпадают с движениями книги.")
    acts = await _service_acts(
        session, org_id,
        [key for key, entry in entries.items() if entry.operation == "customer_service_sale"],
        [key for key, entry in entries.items() if entry.operation == "customer_service_reversal"],
    )
    repair_keys = await _paid_repair_keys(session, org_id, entries)
    return_sources = await _goods_return_sources(session, org_id, entries)
    result = []
    accounting_root = f"/accounting/organizations/{org_id}"
    for key, lines in movement_lines.items():
        entry = entries[key]
        group = INCOME_GROUPS.get(entry.operation, "other_ledger_income")
        entry_url = f"{accounting_root}/entries/{key}"
        amount = sum((_income_amount(line) for line in lines), Decimal(0))
        source = {
            "entry_id": key, "entry_url": entry_url, "source": entry.source, "source_version": entry.source_version,
            "posting_date": entry.posting_date.isoformat(), "operation": entry.operation,
            "amount": reports.money(amount), "correction_of": entry.correction_of, "lines": lines,
        }
        if key in acts:
            source["service_source"] = acts[key]
        if key in repair_keys:
            source["repair_receipt_url"] = f"{accounting_root}/repairs/{repair_keys[key]}"
        if key in return_sources:
            source["return_source"] = return_sources[key]
        if entry.operation == "inventory_sale" and entry.source.startswith(f"wms:physical-shipment:{org_id}:"):
            source["shipment_package_url"] = entry_url + "/shipment-package"
        result.append((group, source, amount))
    return result


def _income_amount(movement):
    amount = Decimal(movement["amount"])
    return amount if movement["side"] == "credit" else -amount


async def snapshot(session, org_id, first, last, as_of, closed):
    ledger = await reports.report(session, org_id, first, last)
    movement_lines = defaultdict(list)
    actual_expenses = Decimal(0)
    future_expenses = []
    cutoff = as_of.isoformat() if as_of is not None else None
    for movement in ledger["pnl_movements"]:
        if movement["category"] == "income":
            movement_lines[movement["entry_id"]].append({
                key: movement[key] for key in ("line_id", "account", "title", "side", "amount", "currency")
            })
        elif cutoff is not None and movement["date"] <= cutoff:
            actual_expenses -= _income_amount(movement)
        else:
            future_expenses.append({
                **movement, "signed_expense": reports.money(-_income_amount(movement)),
                "entry_url": f"/accounting/organizations/{org_id}/entries/{movement['entry_id']}",
            })

    earned, posted_future = defaultdict(list), defaultdict(list)
    for group, source, amount in await _journal_sources(session, org_id, movement_lines):
        bucket = earned if cutoff is not None and source["posting_date"] <= cutoff else posted_future
        bucket[group].append((source, amount))
    rows = []
    actual_total = future_total = Decimal(0)
    for group in sorted(earned.keys() | posted_future.keys()):
        actual_sources = earned.get(group, ())
        future_sources = posted_future.get(group, ())
        actual = sum((amount for _, amount in actual_sources), Decimal(0))
        future = sum((amount for _, amount in future_sources), Decimal(0))
        actual_total += actual
        future_total += future
        rows.append({
            "kind": group, "actual": reports.money(actual) if cutoff is not None else None,
            "registered_future": reports.money(future),
            "actual_sources": [row for row, _ in actual_sources],
            "registered_future_sources": [row for row, _ in future_sources],
        })
    if actual_total + future_total != Decimal(ledger["pnl"]["income"]):
        raise service.AccountingError("Доходы бюджета не сверились с отчётом о прибылях и убытках.")
    future_expense_total = sum((Decimal(row["signed_expense"]) for row in future_expenses), Decimal(0))
    if actual_expenses + future_expense_total != Decimal(ledger["pnl"]["expenses"]):
        raise service.AccountingError("Расходы бюджета не сверились с отчётом о прибылях и убытках.")
    recognized = bool(posted_future or future_expenses)
    return {
        "basis": "posted_profit_and_loss", "currency": "BYN", "actual_as_of": cutoff,
        "accrual_digest": expenses.digest(ledger["pnl_movements"]),
        "actual": reports.money(actual_total) if cutoff is not None else None,
        "actual_profit": reports.money(actual_total - actual_expenses) if cutoff is not None else None,
        "registered_future": reports.money(future_total),
        "forecast": reports.money(actual_total + future_total) if closed or posted_future else None,
        "forecast_basis": "closed_month_fact" if closed else "registered_only" if posted_future else "unavailable",
        "expense_actual": reports.money(actual_expenses) if cutoff is not None else None,
        "expense_registered_future": reports.money(future_expense_total),
        "expense_registered_future_sources": future_expenses,
        "has_registered_future": recognized,
        "rows": rows,
    }
