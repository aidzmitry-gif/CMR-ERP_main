"""Confirmed cash and outstanding positions for one issued foreign invoice."""
from decimal import Decimal

from sqlalchemy import or_, select

from modules.accounting import fx_bank_posting, service, shipment_commands, shipment_return_posting
from modules.accounting.invoice_fulfillment import correction_chain
from modules.accounting.models import Entry, Line, ShipmentAccountingReceipt

_UNKNOWN_BALANCES = {"advance_balance": None, "return_due": None, "return_paid": None}
_INVALID_EVIDENCE = (service.AccountingError, ArithmeticError, AttributeError, KeyError, TypeError, ValueError)


def _invoice_anchor(proof, invoice):
    return (
        proof["invoice_id"], proof["invoice_version"], proof["invoice_sha256"], proof["issuance_receipt"],
    ) == (
        invoice["document_id"], invoice["version"], invoice["content_sha256"], invoice["issuance_receipt"],
    )


async def _service_advance_movements(session, invoice, buyer_unp, as_of, scope):
    if session.get_bind().dialect.name != "postgresql":
        return {}, set()
    from modules.sales.service_performances import ServicePerformance, ServicePerformanceReversal

    rows = (await session.execute(select(ServicePerformance, ServicePerformanceReversal)
        .join(Entry, Entry.id == ServicePerformance.entry_id)
        .outerjoin(ServicePerformanceReversal, ServicePerformanceReversal.performance_id == ServicePerformance.id)
        .where(ServicePerformance.organization_id == invoice["organization_id"],
               ServicePerformance.document_id == invoice["document_id"],
               Entry.organization_id == invoice["organization_id"], Entry.posting_date <= as_of,
               Entry.rule_version == service.FOREIGN_SERVICE_SALE_RULE))).all()
    movements, reversals = {}, set()
    for act, reversal in rows:
        proof = act.snapshot["foreign_valuation"]
        if (not _invoice_anchor(proof, invoice) or proof["currency"] != invoice["currency"]
                or not buyer_unp or proof["transaction_basis"]["buyer_unp"] != buyer_unp):
            raise ValueError("Advance service act belongs to a different original invoice")
        applied = Decimal(proof["totals"]["advance_applied"])
        if not applied:
            continue
        movements[(act.entry_id, scope)] = -applied
        if reversal is not None and reversal.reversed_on <= as_of:
            movements[(reversal.entry_id, scope)] = applied
            reversals.add(reversal.entry_id)
    return movements, reversals


async def _balances(session, invoice, buyer_unp, as_of, advance, returns, bank_advance, bank_returns):
    """Reconcile each position to its own posting pages in the invoice currency."""
    org_id = invoice["organization_id"]
    currency = invoice["currency"]
    shipment = ShipmentAccountingReceipt
    valuation = shipment.snapshot["fx_basis"]["valuation"]
    shipments = select(shipment).join(Entry, Entry.id == shipment.anchor_entry_id).where(
        shipment.organization_id == org_id, Entry.posting_date <= as_of,
        valuation["invoice_id"].as_integer() == invoice["document_id"],
    )
    return_receipt = shipment_return_posting.ShipmentReturnAccountingReceipt
    reference = Line.dimensions["settlement_document"].as_string()
    result = dict(_UNKNOWN_BALANCES)
    for field, is_advance, expected in (
        ("advance_balance", True, bank_advance), ("return_due", False, bank_returns),
    ):
        match = reference == advance if is_advance else reference.startswith(returns, autoescape=True)
        rows = (await session.execute(select(Entry, Line).join(Line, Line.entry_id == Entry.id).where(
            Entry.organization_id == org_id, Entry.posting_date <= as_of, match, Line.currency != "BYN",
        ))).all()
        try:
            service_reversals = set()
            if is_advance:
                movements, service_reversals = await _service_advance_movements(session, invoice, buyer_unp, as_of, advance)
                expected.update(movements)
                shipment_rows = (await session.scalars(shipments.where(
                    valuation["totals"]["advance_applied"].as_string() != "0.00",
                ))).all()
                for receipt in shipment_rows:
                    await shipment_commands.verify_saved(session, receipt)
                    basis = receipt.snapshot["fx_basis"]["valuation"]
                    if (not _invoice_anchor(basis, invoice) or basis["currency"] != currency
                            or not buyer_unp or basis["transaction_basis"]["buyer_unp"] != buyer_unp):
                        raise ValueError("Advance shipment belongs to a different original invoice")
                    for page in receipt.snapshot["pages"]:
                        for line in page["posting"]["lines"]:
                            if line["currency"] == currency and line["dimensions"].get("settlement_document") == advance:
                                key = (page["entry_id"], advance)
                                expected[key] = expected.get(key, Decimal(0)) - Decimal(line["original_amount"])
            else:
                receipts = (await session.scalars(select(return_receipt).where(
                    return_receipt.organization_id == org_id, return_receipt.posting_date <= as_of,
                    return_receipt.shipment_receipt_id.in_(shipments.with_only_columns(shipment.id)),
                ))).all()
                for receipt in receipts:
                    saved = await shipment_return_posting._saved_record(session, receipt)
                    credit = saved.get("foreign_return_credit")
                    if credit is None:
                        continue
                    origin = await session.get(shipment, receipt.shipment_receipt_id)
                    returned_from = origin.snapshot["fx_basis"]["valuation"]
                    if (not _invoice_anchor(returned_from, invoice) or credit["currency"] != currency
                            or credit["invoice_id"] != invoice["document_id"]
                            or credit["invoice_version"] != invoice["version"]
                            or not buyer_unp or credit["dimensions"].get("counterparty_unp") != buyer_unp):
                        raise ValueError("Return credit belongs to a different original invoice")
                    credit_ref = credit["dimensions"]["settlement_document"]
                    for page in receipt.snapshot["pages"]:
                        for line in page["posting"]["lines"]:
                            if line["currency"] == currency and line["dimensions"].get("settlement_document") == credit_ref:
                                key = (page["entry_id"], credit_ref)
                                expected[key] = expected.get(key, Decimal(0)) + Decimal(line["original_amount"])

            if not expected:
                continue
            entries = {entry.id: entry for entry, _ in rows}
            chain, missing = await correction_chain(session, org_id, list(entries.values()), as_of=as_of)
            if missing or any(entry.correction_of is not None and entry.id not in service_reversals
                              for entry in chain.values()):
                continue
            actual = {}
            balances = {}
            for entry, line in rows:
                if (line.currency != currency or line.original_amount is None or not buyer_unp
                        or line.dimensions.get("counterparty_unp") != buyer_unp):
                    raise ValueError("Unverified currency or buyer in the position")
                ref = line.dimensions["settlement_document"]
                key = (entry.id, ref)
                amount = line.original_amount if line.side == "credit" else -line.original_amount
                actual[key] = actual.get(key, Decimal(0)) + amount
                balances[ref] = balances.get(ref, Decimal(0)) + amount
            if actual == expected and all(amount >= 0 for amount in balances.values()):
                result[field] = format(sum(balances.values()), ".2f")
        except _INVALID_EVIDENCE:
            continue
    return result


async def summarize(session, invoice, buyer_unp, as_of):
    organization_id = invoice["organization_id"]
    document_id = invoice["document_id"]
    currency = invoice["currency"]
    receivable = f"sales:document:{document_id}"
    advance = f"{service.FOREIGN_CUSTOMER_ADVANCE_PREFIX}{document_id}"
    returns = f"{service.RETURN_CREDIT_PREFIX}{document_id}:"
    reference = Line.dimensions["settlement_document"].as_string()
    related = select(Line.entry_id).where(or_(
        reference.in_((receivable, advance)),
        reference.startswith(returns, autoescape=True),
        Line.dimensions["original_settlement_document"].as_string() == receivable,
    ))
    entries = (await session.scalars(select(Entry).where(
        Entry.organization_id == organization_id,
        Entry.posting_date <= as_of,
        Entry.id.in_(related),
        or_(Entry.operation == "bank_settlement", Entry.rule_version == service.FOREIGN_BANK_RULE,
            Entry.id.in_(select(Line.entry_id).where(Line.cash.is_(True)))),
    ).order_by(Entry.posting_date, Entry.id))).all()
    unknown = {"received": None, "refunded": None, "net_received": None}
    if entries:
        chain, missing = await correction_chain(session, organization_id, entries, as_of=as_of)
        if missing or any(entry.correction_of is not None for entry in chain.values()):
            return {"status": "reconciliation_required", **unknown, **_UNKNOWN_BALANCES}

    received = refunded = Decimal("0.00")
    advance_receipts = {}
    bank_advance, bank_returns = {}, {}
    try:
        for entry in entries:
            saved = await fx_bank_posting.authenticated_receipt(session, entry)
            source = saved.snapshot["source_snapshot"]
            proof = saved.snapshot["foreign_settlement"]
            amount = saved.amount
            direction = source["direction"]
            effective_ref = proof.get("input", {}).get("settlement_dimensions", {}).get("settlement_document")
            cash, = (await session.scalars(select(Line).where(Line.entry_id == entry.id, Line.cash.is_(True)))).all()
            if (not buyer_unp or source["payer_unp"] != buyer_unp or source["currency"] != currency
                    or source["occurred_on"] < invoice["document_date"]
                    or Decimal(source["amount"]) != amount or cash.currency != currency
                    or cash.original_amount != amount or cash.side != ("debit" if direction == "receipt" else "credit")):
                raise ValueError("Bank row does not match the exact invoice currency, buyer and cash movement")
            if direction == "receipt":
                initial = proof.get("customer_advance")
                excess = proof.get("excess_advance")
                if initial is not None:
                    if (excess is not None or not _invoice_anchor(initial, invoice)
                            or initial["dimensions"]["settlement_document"] != advance):
                        raise ValueError("Customer advance does not match the issued original")
                    bank_advance[(entry.id, advance)] = amount
                elif effective_ref != receivable:
                    raise ValueError("Incoming bank row does not match the exact receivable")
                if excess is not None:
                    if (not _invoice_anchor(excess, invoice) or excess["currency"] != currency
                            or excess["advance_dimensions"]["settlement_document"] != advance
                            or Decimal(excess["source_original"]) != amount
                            or Decimal(excess["debt_original"]) + Decimal(excess["advance_original"]) != amount):
                        raise ValueError("Split bank row does not match the issued original")
                    advance_receipts[entry.id] = entry.digest
                    bank_advance[(entry.id, advance)] = Decimal(excess["advance_original"])
                received += amount
            else:
                credit_payout = saved.snapshot.get("return_payout")
                advance_payout = proof.get("advance_payout")
                if credit_payout is not None:
                    if (advance_payout is not None or credit_payout["invoice_id"] != document_id
                            or credit_payout["invoice_version"] != invoice["version"]
                            or credit_payout["settlement_document"] != effective_ref
                            or not effective_ref.startswith(returns)
                            or credit_payout["currency"] != currency or Decimal(credit_payout["amount_original"]) != amount):
                        raise ValueError("Return payout does not match the issued original")
                    bank_returns[(entry.id, effective_ref)] = -amount
                elif (advance_payout is None or effective_ref != advance
                      or advance_receipts.get(advance_payout["advance_entry_id"]) != advance_payout["advance_digest"]
                      or advance_payout["currency"] != currency or Decimal(advance_payout["amount_original"]) != amount):
                    raise ValueError("Advance payout does not match the original overpayment")
                else:
                    bank_advance[(entry.id, advance)] = -amount
                refunded += amount
        if refunded > received:
            raise ValueError("Refunds exceed the verified incoming bank amounts")
    except _INVALID_EVIDENCE:
        return {"status": "reconciliation_required", **unknown, **_UNKNOWN_BALANCES}
    return_paid = Decimal("0.00") - sum(bank_returns.values(), Decimal("0.00"))
    balances = await _balances(session, invoice, buyer_unp, as_of, advance, returns, bank_advance, bank_returns)
    if balances["return_due"] is not None:
        balances["return_paid"] = format(return_paid, ".2f")
    if not entries:
        return {"status": "no_confirmed_payments", **unknown, **balances}
    return {"status": "confirmed", "received": format(received, ".2f"), "refunded": format(refunded, ".2f"),
            "net_received": format(received - refunded, ".2f"), **balances}
