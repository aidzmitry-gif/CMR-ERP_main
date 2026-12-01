"""Gross profit at shipment posting, from verified immutable whole-act receipts.

No latest stock price, invoice total or estimate can replace the recorded COGS.
The base figures preserve initial recognition. The optional deal view separately
reconciles posted late inventory costs; it is not a final margin after returns.
"""
import hashlib
import json
from datetime import date
from decimal import Decimal, localcontext

from sqlalchemy import func, literal, or_, select

from modules.accounting import service, shipment_commands
from modules.accounting.assembly_estimate import money
from modules.accounting.models import Entry, ShipmentAccountingReceipt, SourceControl


def summarize(saved):
    snapshot = saved.snapshot
    act = snapshot["act"]["snapshot"]
    act_digest = hashlib.sha256(json.dumps(act, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    if act["organization_id"] != saved.organization_id or act_digest != saved.act_digest:
        raise service.AccountingError("Shipment profit organization mismatch")
    with localcontext() as context:
        context.prec = 80
        net = sum((Decimal(row["net_byn"]) for row in snapshot["commercial"]), Decimal(0))
        vat = sum((Decimal(row["vat_byn"]) for row in snapshot["commercial"]), Decimal(0))
        cost = sum((Decimal(row["cost_byn"]) for row in snapshot["mapping"]), Decimal(0))
        bucket_cost = sum((Decimal(row["issue_cost_byn"]) for row in snapshot["costs"]), Decimal(0))
        monetary_zero = net == 0 and saved.command.get("format") == "fx-shipment-v1"
        if (not all(value.is_finite() for value in (net, vat, cost, bucket_cost))
                or (net <= 0 and not monetary_zero) or cost < 0 or cost != bucket_cost):
            raise service.AccountingError("Shipment profit cost evidence is inconsistent")
        return {
            "receipt_id": saved.id, "entry_id": saved.anchor_entry_id, "source": saved.source,
            "document_id": act["document_id"], "operation_date": act["operation_date"],
            "posting_date": saved.command["posting_date"], "status": "at_posting",
            "revenue_net_byn": money(net), "vat_byn": money(vat), "cogs_byn": money(cost),
            "gross_profit_byn": money(net - cost), "margin_percent": money((net - cost) / net * 100) if net else None,
            "basis_digest": saved.basis_digest,
            "items": [{"sku": row["sku_code"], "quantity": row["qty"]} for row in act["lines"]],
        }


async def _invoice_numbers(session, org_id, document_ids):
    from modules.sales.accounting_ownership import DealOwnership
    from modules.sales.invoice_issuance import InvoiceIssuanceReceipt, verified_receipt_values
    from modules.sales.models import DealDocument

    candidates = await session.execute(select(DealDocument, InvoiceIssuanceReceipt).join(
        DealOwnership, DealOwnership.deal_id == DealDocument.deal_id,
    ).join(
        InvoiceIssuanceReceipt, InvoiceIssuanceReceipt.document_id == DealDocument.id,
    ).where(
        DealOwnership.organization_id == org_id, InvoiceIssuanceReceipt.organization_id == org_id,
        DealDocument.id.in_(document_ids), DealDocument.kind == "invoice",
    ).execution_options(populate_existing=True))
    numbers = {}
    for doc, issuance in candidates:
        try:
            verified_receipt_values(doc, org_id, issuance)
        except (ValueError, KeyError, TypeError, ArithmeticError):
            # An unverifiable invoice label cannot invalidate verified posting totals.
            continue
        number = doc.snapshot_json.get("number")
        if isinstance(number, str) and number.strip() and number == doc.number:
            numbers[(doc.id, doc.version, doc.content_sha256)] = number
    return numbers


async def report(session, org_id: int, start: date, end: date, *, offset: int = 0, limit: int = 100,
                 deal_id: int | None = None, core=None, include_late_costs: bool = False, include_coverage: bool = False):
    if start > end or (end - start).days > 366:
        raise service.AccountingError("Выберите период от 1 до 367 дней")
    if deal_id is not None:
        if type(deal_id) is not int or deal_id <= 0 or core is None:
            raise service.AccountingError("Deal shipment report requires an authorized exact deal")
        result = await _report_for_deal(session, org_id, deal_id, start, end, offset=offset, limit=limit, core=core)
        if include_late_costs:
            await _add_posted_late_costs(session, org_id, end, core, result)
        return result
    if include_late_costs:
        raise service.AccountingError("Выберите сделку для сверки поздних расходов.")
    # Recognition date is the date of the immutable physical act, not the invoice.
    receipts = (await session.scalars(select(ShipmentAccountingReceipt).join(
        Entry, Entry.id == ShipmentAccountingReceipt.anchor_entry_id,
    ).where(
        ShipmentAccountingReceipt.organization_id == org_id, Entry.organization_id == org_id,
        Entry.operation_date >= start, Entry.operation_date <= end,
    ).order_by(Entry.operation_date.desc(), ShipmentAccountingReceipt.id.desc())
        .offset(offset).limit(limit + 1))).all()
    page = receipts[:limit]
    rows = []
    for saved in page:
        try:
            await shipment_commands.verify_saved(session, saved)
            row = summarize(saved)
            if not start <= date.fromisoformat(row["operation_date"]) <= end:
                raise service.AccountingError("Shipment profit operation date mismatch")
            rows.append(row)
        except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
            raise service.AccountingError("Не удалось проверить сохранённые данные отгрузки") from exc
    if rows:
        numbers = await _invoice_numbers(session, org_id, {row["document_id"] for row in rows})
        for row, saved in zip(rows, page, strict=True):
            snapshot = saved.snapshot["act"]["snapshot"]
            version, digest = snapshot.get("document_version"), snapshot.get("content_sha256")
            if type(version) is int and isinstance(digest, str):
                number = numbers.get((row["document_id"], version, digest))
                if number is not None:
                    row["document_number"] = number
    # A page subtotal is explicitly NOT a period total. Margin is weighted by revenue.
    with localcontext() as context:
        context.prec = 80
        net = sum((Decimal(row["revenue_net_byn"]) for row in rows), Decimal(0))
        cost = sum((Decimal(row["cogs_byn"]) for row in rows), Decimal(0))
        subtotal = {"revenue_net_byn": money(net), "cogs_byn": money(cost),
                    "gross_profit_byn": money(net - cost),
                    "margin_percent": money((net - cost) / net * 100) if net else None}
    result = {"organization_id": org_id, "start": start.isoformat(), "end": end.isoformat(),
            "currency": "BYN", "basis": "at_posting", "rows": rows, "page_subtotal": subtotal,
            "offset": offset, "has_more": len(receipts) > limit,
            "includes_unposted_shipments": False, "includes_later_adjustments": False,
            "includes_returns": False}
    if include_coverage:
        result["physical_coverage"] = await physical_coverage(session, org_id, start, end)
    return result


async def physical_coverage(session, org_id, start, end):
    from modules.wms.invoice_shipments import PhysicalShipmentAct

    act_source = literal(f"wms:physical-shipment:{org_id}:") + PhysicalShipmentAct.source_key
    receipt = ShipmentAccountingReceipt
    total, matched = (await session.execute(select(
        func.count(PhysicalShipmentAct.id), func.count(Entry.id).filter(SourceControl.id.is_not(None)),
    ).select_from(PhysicalShipmentAct).outerjoin(
        receipt, (receipt.organization_id == org_id) & (receipt.source == act_source)
        & (receipt.act_digest == PhysicalShipmentAct.digest),
    ).outerjoin(
        Entry, (Entry.id == receipt.anchor_entry_id) & (Entry.organization_id == org_id)
        & (Entry.source == act_source) & (Entry.operation_date == PhysicalShipmentAct.operation_date),
    ).outerjoin(
        SourceControl, (SourceControl.organization_id == org_id) & (SourceControl.source == act_source)
        & (SourceControl.version == 1) & (SourceControl.entry_id == Entry.id),
    ).where(
        PhysicalShipmentAct.organization_id == org_id, PhysicalShipmentAct.operation_date.between(start, end),
    ))).one()
    return {"registered_acts": total, "matched_postings": matched}


async def _report_for_deal(session, org_id, deal_id, start, end, *, offset, limit, core):
    """Exact invoice -> physical act -> posted receipt drilldown; never infer by amount/name/SKU."""
    from modules.sales.accounting_ownership import DealOwnership
    from modules.sales.invoice_issuance import InvoiceIssuanceReceipt, verified_receipt_values
    from modules.sales.models import DealDocument
    from modules.wms.invoice_shipments import PhysicalShipmentAct

    ownership = await session.get(DealOwnership, deal_id, populate_existing=True)
    if ownership is None or type(ownership.deal_id) is not int or ownership.deal_id != deal_id \
            or type(ownership.organization_id) is not int or ownership.organization_id != org_id:
        raise service.AccountingError("Deal is not available in this accounting organization")

    docs = (await session.scalars(select(DealDocument).where(
        DealDocument.deal_id == deal_id,
    ).order_by(DealDocument.id).execution_options(populate_existing=True))).all()
    document_ids: list[int] = []
    invoice_ids = set()
    for doc in docs:
        if type(doc.id) is not int or doc.id <= 0 or type(doc.deal_id) is not int or doc.deal_id != deal_id:
            raise service.AccountingError("Deal invoice identity is inconsistent")
        document_ids.append(doc.id)
        if doc.kind != "invoice":
            continue
        issuance = await session.get(InvoiceIssuanceReceipt, doc.id, populate_existing=True)
        invoice_snapshot = doc.snapshot_json if isinstance(doc.snapshot_json, dict) else None
        if issuance is not None:
            if (invoice_snapshot is None
                    or type(invoice_snapshot.get("document_id")) is not int
                    or invoice_snapshot["document_id"] != doc.id
                    or type(invoice_snapshot.get("organization_id")) is not int
                    or invoice_snapshot["organization_id"] != org_id
                    or type(invoice_snapshot.get("version")) is not int
                    or invoice_snapshot["version"] != doc.version):
                raise service.AccountingError("Deal invoice issuance identity is inconsistent")
            try:
                verified_receipt_values(doc, org_id, issuance)
            except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
                raise service.AccountingError("Deal invoice issuance identity is inconsistent") from exc
            if (type(issuance.document_id) is not int or issuance.document_id != doc.id
                    or type(issuance.deal_id) is not int or issuance.deal_id != deal_id
                    or type(issuance.organization_id) is not int or issuance.organization_id != org_id):
                raise service.AccountingError("Deal invoice issuance identity is inconsistent")
        elif doc.status == "issued" or (invoice_snapshot is not None
                                         and invoice_snapshot.get("issuance_mode")):
            # An issued ERP invoice without its immutable issuance receipt is corrupted,
            # not a legacy row to silently exclude from financial facts.
            raise service.AccountingError("Issued deal invoice has no verified issuance receipt")
        invoice_ids.add(doc.id)

    if not document_ids:
        return _deal_result(org_id, deal_id, start, end, [], offset, limit,
                            physical_acts=0, unposted_acts=0)

    # Read all acts linked to these exact invoice IDs, then verify their stored
    # identity/date before period filtering. Filtering the database date first
    # could silently hide an act whose mutable row date no longer matches its
    # immutable WMS snapshot.
    acts = (await session.scalars(select(PhysicalShipmentAct).where(
        PhysicalShipmentAct.document_id.in_(document_ids),
    ).order_by(PhysicalShipmentAct.id.desc())
        .execution_options(populate_existing=True))).all()
    wms = getattr(core.services, "wms_reservations", None)
    sales_source = getattr(core.services, "sales_source", None)
    resolve_source = getattr(wms, "accounting_shipment_source", None)
    if acts and (not callable(resolve_source) or sales_source is None):
        raise service.AccountingError("Verified WMS and Sales source services are unavailable")

    act_by_source = {}
    seen_sources = set()
    for act in acts:
        if (type(act.id) is not int or type(act.organization_id) is not int or act.organization_id != org_id
                or type(act.document_id) is not int or act.document_id not in document_ids):
            raise service.AccountingError("Physical shipment source identity is inconsistent")
        if act.document_id not in invoice_ids:
            raise service.AccountingError("Physical shipment references a non-invoice deal document")
        if (type(act.document_version) is not int or type(act.content_sha256) is not str
                or not act.content_sha256 or type(act.source_key) is not str or not act.source_key
                or type(act.request_hash) is not str or not act.request_hash
                or type(act.digest) is not str or not act.digest):
            raise service.AccountingError("Physical shipment source identity is inconsistent")
        source = f"wms:physical-shipment:{org_id}:{act.source_key}"
        if source in seen_sources:
            raise service.AccountingError("Duplicate physical shipment source")
        seen_sources.add(source)
        verified = await resolve_source(session, org_id, act.source_key, sales_source)
        if not isinstance(verified, dict):
            raise service.AccountingError("Physical shipment source could not be verified")
        receipt = verified.get("receipt") if isinstance(verified, dict) else None
        snap = receipt.get("snapshot") if isinstance(receipt, dict) else None
        if (not isinstance(receipt, dict) or type(receipt.get("act_id")) is not int
                or receipt["act_id"] != act.id or type(receipt.get("source_key")) is not str
                or receipt["source_key"] != act.source_key or receipt.get("request_hash") != act.request_hash
                or type(receipt.get("digest")) is not str or receipt["digest"] != act.digest
                or not isinstance(snap, dict) or type(snap.get("document_id")) is not int
                or snap["document_id"] != act.document_id or type(snap.get("organization_id")) is not int
                or snap["organization_id"] != org_id
                or type(snap.get("document_version")) is not int
                or snap["document_version"] != act.document_version
                or snap.get("content_sha256") != act.content_sha256 or snap.get("source_key") != act.source_key
                or snap.get("request_hash") != act.request_hash
                or snap.get("operation_date") != act.operation_date.isoformat()):
            raise service.AccountingError("Physical act does not match its issued deal invoice")
        # Exact modern issuance receipt is checked above. The existing WMS verifier
        # separately preserves supported historical posted/paid/cancelled invoice originals.
        if start <= act.operation_date <= end:
            act_by_source[source] = (act, receipt)

    if not act_by_source:
        return _deal_result(org_id, deal_id, start, end, [], offset, limit,
                            physical_acts=0, unposted_acts=0)

    # Restrict receipts by the exact WMS source keys before pagination. This works
    # with SQLite and PostgreSQL JSON implementations alike and does not scan/match
    # by descriptions, amounts, counterparty names or current SKU costs.
    candidates = (await session.scalars(select(ShipmentAccountingReceipt).where(
        ShipmentAccountingReceipt.organization_id == org_id,
        ShipmentAccountingReceipt.source.in_(tuple(act_by_source)),
    ).execution_options(populate_existing=True))).all()
    by_source = {row.source: row for row in candidates}
    if len(by_source) != len(candidates):
        raise service.AccountingError("Duplicate shipment accounting sources")
    # An unposted physical act is a valid explicit coverage gap. An orphaned
    # entry or a source-control link without its whole-act receipt is corruption,
    # and must not be summarized as though it had simply not been posted.
    missing_sources = sorted(set(act_by_source) - set(by_source))
    for start_at in range(0, len(missing_sources), 400):
        source_batch = missing_sources[start_at:start_at + 400]
        orphan_entries = (await session.scalars(select(Entry.id).where(
            Entry.organization_id == org_id,
            or_(*[
                (Entry.source == source)
                | (func.substr(Entry.source, 1, len(source + ":part:")) == source + ":part:")
                for source in source_batch
            ]),
        ).limit(1))).first()
        controls = (await session.scalars(select(SourceControl.id).where(
            SourceControl.organization_id == org_id,
            SourceControl.source.in_(source_batch),
            SourceControl.entry_id.is_not(None),
        ).limit(1))).first()
        if orphan_entries is not None or controls is not None:
            raise service.AccountingError("Shipment has accounting entries without a complete receipt")

    verified_rows = []
    for source, saved in by_source.items():
        act, wms_receipt = act_by_source[source]
        saved_act = saved.snapshot.get("act") if isinstance(saved.snapshot, dict) else None
        saved_snapshot = saved_act.get("snapshot") if isinstance(saved_act, dict) else None
        if (type(saved.organization_id) is not int or saved.organization_id != org_id
                or saved.source != source or not isinstance(saved_act, dict)
                or type(saved_act.get("digest")) is not str or saved_act["digest"] != act.digest
                or not isinstance(saved_snapshot, dict)
                or type(saved_snapshot.get("organization_id")) is not int
                or saved_snapshot["organization_id"] != org_id
                or type(saved_snapshot.get("document_id")) is not int
                or saved_snapshot["document_id"] != act.document_id
                or type(saved_snapshot.get("document_version")) is not int
                or saved_snapshot["document_version"] != act.document_version
                or saved_snapshot.get("content_sha256") != act.content_sha256
                or saved_snapshot != wms_receipt.get("snapshot")
                or saved_act.get("source_key") != act.source_key
                or saved_act.get("request_hash") != act.request_hash):
            raise service.AccountingError("Accounting receipt does not match the verified physical act")
        entry = await session.get(Entry, saved.anchor_entry_id, populate_existing=True)
        if (entry is None or type(entry.organization_id) is not int or entry.organization_id != org_id
                or entry.operation_date != act.operation_date):
            raise service.AccountingError("Shipment accounting entry does not match its physical act date")
        try:
            await shipment_commands.verify_saved(session, saved)
            row = summarize(saved)
            if (row["document_id"] != act.document_id or row["operation_date"] != act.operation_date.isoformat()
                    or not start <= date.fromisoformat(row["operation_date"]) <= end):
                raise service.AccountingError("Shipment profit identity/date mismatch")
        except service.AccountingError:
            raise
        except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
            raise service.AccountingError("Не удалось проверить сохранённую отгрузку сделки") from exc
        row["deal_id"] = deal_id
        row["physical_act_id"] = act.id
        row["attribution_status"] = "verified"
        verified_rows.append((act.operation_date, saved.id, row))

    verified_rows.sort(key=lambda item: (item[0], item[1]), reverse=True)
    page = verified_rows[offset:offset + limit]
    return _deal_result(org_id, deal_id, start, end, [row for _, _, row in page], offset, limit,
                        physical_acts=len(act_by_source), unposted_acts=len(act_by_source) - len(by_source),
                        total_rows=len(verified_rows))


def _deal_result(org_id, deal_id, start, end, rows, offset, limit, *,
                 physical_acts, unposted_acts, total_rows=None):
    total_rows = len(rows) if total_rows is None else total_rows
    with localcontext() as context:
        context.prec = 80
        net = sum((Decimal(row["revenue_net_byn"]) for row in rows), Decimal(0))
        cost = sum((Decimal(row["cogs_byn"]) for row in rows), Decimal(0))
        subtotal = {"revenue_net_byn": money(net), "cogs_byn": money(cost),
                    "gross_profit_byn": money(net - cost),
                    "margin_percent": money((net - cost) / net * 100) if net else None}
    return {"organization_id": org_id, "deal_id": deal_id,
            "start": start.isoformat(), "end": end.isoformat(), "currency": "BYN",
            "basis": "at_posting", "attribution_status": "verified",
            "coverage_scope": "exact_invoice_document_ids",
            "unlinked_source_coverage": "unknown_not_scanned",
            "rows": rows, "page_subtotal": subtotal, "offset": offset,
            "has_more": offset + limit < total_rows,
            "physical_acts_in_period": physical_acts,
            "unposted_physical_acts": unposted_acts,
            "includes_unposted_shipments": False, "includes_later_adjustments": False,
            "includes_returns": False}

async def _add_posted_late_costs(session, org_id, end, core, result):
    """Keep the original report and reconcile posted expense destinations to its verified shipment pages."""
    rows = result["rows"]
    targets = {}
    adjustments = {row["receipt_id"]: [] for row in rows}
    if rows:
        receipts = (await session.scalars(select(ShipmentAccountingReceipt).where(
            ShipmentAccountingReceipt.organization_id == org_id,
            ShipmentAccountingReceipt.id.in_(adjustments),
        ))).all()
        for receipt in receipts:
            # _report_for_deal already authenticated all pages, not just the anchor entry.
            for page in receipt.snapshot["pages"]:
                if page["entry_id"] in targets:
                    raise service.AccountingError("Одна проводка отнесена к двум отгрузкам.")
                targets[page["entry_id"]] = receipt.id
        from modules.accounting.shipment_embedded_expense_reversals import for_shipment_profit
        from modules.accounting.shipment_late_cost_sources import for_entries
        by_entry = await for_entries(session, org_id, end, core, targets)
        for key, sources in by_entry.items():
            adjustments[targets[key]].extend(sources)
        for receipt_id, sources in (await for_shipment_profit(session, org_id, end, receipts)).items():
            adjustments[receipt_id].extend(sources)
    with localcontext() as context:
        context.prec = 80
        def values(net, base, extra):
            profit = net - base - extra
            return {"late_cost_byn": money(extra), "cogs_byn": money(base + extra),
                    "gross_profit_byn": money(profit), "margin_percent": money(profit / net * 100) if net else None}
        total = Decimal(0)
        for row in rows:
            sources = adjustments[row["receipt_id"]]
            extra = sum((Decimal(source["amount_byn"]) for source in sources), Decimal(0))
            row["with_late_costs"] = {**values(Decimal(row["revenue_net_byn"]), Decimal(row["cogs_byn"]), extra),
                                      "sources": sources}
            total += extra
        subtotal = result["page_subtotal"]
        result["page_subtotal_with_late_costs"] = values(Decimal(subtotal["revenue_net_byn"]),
                                                        Decimal(subtotal["cogs_byn"]), total)
        result["late_cost_posting_cutoff"] = end.isoformat()
