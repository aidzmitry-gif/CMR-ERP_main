"""Review worksheet for posted input-VAT lines, not a deduction/tax register."""
from decimal import Decimal, InvalidOperation
from itertools import batched

from sqlalchemy import and_, or_, select, text

from modules.accounting.input_vat_register import (
    PENDING,
    PENDING_ESCHF,
    current_evidence,
    needs_evidence,
)
from modules.accounting.models import Entry, InputVatRegisterEntry, LateCostReceipt, Line
from modules.accounting.service import AccountingError, lock_organization


async def _pool_invoice_references(session, org_id, records):
    entries = {entry.id for entry, line in records if entry.rule_version == "late-cost-pool-v3" and line.side == "debit"}
    if not entries or session.get_bind().dialect.name != "postgresql":
        return {}
    if not await session.scalar(text("SELECT to_regclass('accounting.late_pool_package') IS NOT NULL")):
        return {}
    pairs = await session.execute(text("""
        SELECT p.late_entry_id, nullif(btrim(p.calculation #>> '{document,invoice_reference}'), '')
        FROM accounting.late_pool_package p
        JOIN accounting.entry e ON e.id=p.late_entry_id AND e.organization_id=p.organization_id
          AND e.source='procurement:additional-expense:' || (p.calculation->>'expense_id')
          AND e.source_version::text=p.calculation->>'source_version'
        WHERE p.organization_id=:org AND p.late_entry_id=ANY(CAST(:entries AS integer[]))
    """), {"org": org_id, "entries": sorted(entries)})
    return dict(pairs.tuples().all())


async def _period_invoice_references(session, org_id, records):
    entries = {entry.id: entry for entry, line in records
               if entry.operation == "inventory_late_cost" and line.side == "debit"}
    document = LateCostReceipt.calculation["history"]["document"]
    references = {}
    for batch in batched(entries, 400):
        rows = await session.execute(select(
            LateCostReceipt.entry_id, LateCostReceipt.expense_id, LateCostReceipt.source_version,
            document["invoice_reference"].as_string(),
        ).where(
            LateCostReceipt.organization_id == org_id,
            LateCostReceipt.entry_id.in_(batch),
            document["expense_scope"].as_string() == "period",
        ))
        for entry_id, expense_id, version, reference in rows:
            entry = entries[entry_id]
            if (reference and reference.strip() and entry.source_version == version
                    and entry.source == f"procurement:additional-expense:{expense_id}"):
                references[entry_id] = reference.strip()
    return references


async def worksheet(session, org_id, start, end, procurement=None, *, review=None):
    if end < start:
        raise AccountingError("End precedes start")
    await lock_organization(session, org_id)
    query = select(Entry, Line, InputVatRegisterEntry).join(Line, Line.entry_id == Entry.id).outerjoin(
        InputVatRegisterEntry, and_(
            InputVatRegisterEntry.organization_id == org_id,
            InputVatRegisterEntry.line_id == Line.id,
            current_evidence(),
        ),
    ).where(
        Entry.organization_id == org_id, Entry.posting_date >= start, Entry.posting_date <= end,
        or_(Line.account_code == "18", Line.account_code.like("18.%")),
    )
    if review is not None:
        query = query.where(Entry.operation.not_in(("period_close", "period_reopen")))
    if review == "unregistered":
        query = query.where(InputVatRegisterEntry.id.is_(None))
    elif review == "incomplete":
        query = query.where(or_(
            InputVatRegisterEntry.deduction_status.in_(PENDING),
            InputVatRegisterEntry.eschf_status.in_(PENDING_ESCHF),
        ))
    records = (await session.execute(query.order_by(Entry.posting_date, Entry.id, Line.id))).all()
    tax_lines = [(entry, line) for entry, line, _ in records]
    source_invoices = await _pool_invoice_references(session, org_id, tax_lines)
    source_invoices.update(await _period_invoice_references(session, org_id, tax_lines))
    posted_receipt_references = getattr(procurement, "posted_receipt_references", None)
    if posted_receipt_references is not None:
        purchases = {entry.id: (entry.source, entry.source_version) for entry, line in tax_lines
                     if entry.operation == "inventory_purchase" and line.side == "debit"}
        for batch in batched(purchases, 400):
            references = await posted_receipt_references(session, org_id, {entry_id: purchases[entry_id] for entry_id in batch})
            source_invoices.update(references)
    rows = []
    totals = {"debit": Decimal(0), "credit": Decimal(0), "opening_debit": Decimal(0), "opening_credit": Decimal(0)}
    for entry, line, register in records:
        dimensions = line.dimensions or {}
        issues = []
        raw_rate = dimensions.get("vat_rate")
        try:
            rate = Decimal(str(raw_rate))
            if not rate.is_finite() or rate < 0 or rate > 100:
                raise ValueError()
        except (InvalidOperation, ValueError):
            issues.append("missing_or_invalid_vat_rate")
        basis = dimensions.get("vat_basis")
        if not isinstance(basis, str) or not basis.strip():
            issues.append("missing_vat_basis")
        totals[("opening_" if entry.opening else "") + line.side] += line.amount
        rows.append({"entry_id": entry.id, "line_id": line.id, "source": entry.source,
                     "source_version": entry.source_version, "operation": entry.operation,
                     "posting_date": entry.posting_date,
                     "document_date": entry.document_date, "operation_date": entry.operation_date,
                     "opening": entry.opening, "correction_of": entry.correction_of,
                     "account_code": line.account_code, "account_title": line.account_title,
                     "side": line.side, "amount": format(line.amount, ".2f"), "currency": line.currency,
                     "source_invoice_reference": source_invoices.get(entry.id) if line.side == "debit" else None,
                     "dimensions": dimensions, "review_issues": issues,
                     "deduction_status": register.deduction_status if register else "not_assessed",
                     "register_id": register.id if register else None,
                     "register_tax_period": register.tax_period if register else None,
                     "register_invoice_reference": register.invoice_reference if register else None,
                     "register_right_basis": register.right_basis if register else None,
                     "register_eschf_status": register.eschf_status if register else None,
                     "register_eschf_identifier": register.eschf_identifier if register else None,
                     "register_digest": register.digest if register else None,
                     "register_needs_evidence": register is not None
                     and needs_evidence(register.deduction_status, register.eschf_status),
                     "entry_digest": entry.digest,
                     "registered": register is not None})
    return {"organization_id": org_id, "start": start, "end": end, "status": "review_worksheet",
            "statutory_certified": False, "deduction_assessed": False, "rows": rows,
            "totals": {key: format(value, ".2f") for key, value in totals.items()},
            "rows_needing_metadata_review": sum(bool(row["review_issues"]) for row in rows),
            "rows_needing_register_review": sum(not row["registered"] for row in rows),
            "register_statutory_certified": False}
