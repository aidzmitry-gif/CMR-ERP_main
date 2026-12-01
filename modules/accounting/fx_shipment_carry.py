"""Read BYN rounding from the immutable currency shipment journal."""

from sqlalchemy import select, text

from modules.accounting import service, shipment_commands
from modules.accounting.models import Entry, Line, ShipmentAccountingReceipt


async def adjustments(session, org_id, cutoff, balances, attribution, position_key, *, known_before=None):
    if session.bind.dialect.name != "postgresql":
        return
    query = select(ShipmentAccountingReceipt).join(
        Entry, Entry.id == ShipmentAccountingReceipt.anchor_entry_id,
    ).where(
        ShipmentAccountingReceipt.organization_id == org_id,
        Entry.organization_id == org_id, Entry.posting_date <= cutoff,
        ShipmentAccountingReceipt.command["format"].as_string() == "fx-shipment-v1",
        text("jsonb_path_exists(CAST(accounting.shipment_accounting_receipt.snapshot AS jsonb), "
             "'$.pages[*].foreign_line_basis[*].carry_kind')"),
    )
    if known_before is not None:
        query = query.where(Entry.created_at < known_before)
    receipts = (await session.scalars(query.order_by(ShipmentAccountingReceipt.id))).all()
    for receipt in receipts:
        currency = receipt.snapshot["fx_basis"]["valuation"]["currency"]
        pages = [(page, [fact for fact in page["foreign_line_basis"] if "carry_kind" in fact])
                 for page in receipt.snapshot["pages"]]
        await shipment_commands.verify_saved(session, receipt)
        for page, facts in pages:
            if not facts:
                continue
            lines = (await session.scalars(select(Line).where(
                Line.entry_id == page["entry_id"],
            ).order_by(Line.id))).all()
            for fact in facts:
                ordinal = fact["line_number"]
                if type(ordinal) is not int or not 1 <= ordinal <= len(lines):
                    raise service.AccountingError("Foreign shipment adjustment has no exact ledger line")
                line = lines[ordinal - 1]
                if line.currency != "BYN" or line.original_amount is not None or fact["carrying_currency"] != currency:
                    raise service.AccountingError("Foreign shipment adjustment has no verified currency")
                if attribution is not None:
                    attribution[line.id] = currency
                key = position_key({"account": line.account_code, "dimensions": line.dimensions,
                                    "currency": currency})
                if key in balances:
                    amount = line.amount if line.side == "debit" else -line.amount
                    balances[key]["book"] += amount
                    balances[key]["line_ids"].append(line.id)
