"""Supplier claims and collections backed by immutable accounting postings."""

from collections import Counter, defaultdict
from decimal import Decimal

from sqlalchemy import select, text

from modules.accounting import service
from modules.accounting.models import BankImportReceipt, Entry

_RECEIPTS = {
    service.PAID_PERIOD_EXPENSE_REVERSAL_RULE: ("period_expense_reversal", "verify_period_expense_reversal"),
    service.PAID_POOL_EXPENSE_REVERSAL_RULE: ("pool_expense_reversal", "verify_pool_expense_reversal"),
}


async def cash_sources(session, org_id, first, last, ordinary_payments, *, known_before=None, refund_entries=None):
    """Find original payments and bank receipts tied to verified paid reversals."""
    from modules.accounting import period_expense_reversal

    if not await period_expense_reversal.schema_ready(session):
        return {}
    table = "supplier_expense_reversals" if await session.scalar(text(
        "SELECT to_regclass('accounting.supplier_expense_reversals') IS NOT NULL"
    )) else "period_expense_reversal"
    refunds = (await session.execute(text(f"""
        SELECT b.entry_id, b.source_transaction_id, b.operation_date, b.amount, r.original_entry_id
        FROM accounting.bank_import_receipt b
        JOIN accounting.line l ON l.entry_id=b.entry_id AND l.side='credit' AND NOT l.cash
          AND l.currency='BYN' AND l.amount=b.amount AND l.account_code=b.settlement_account
        JOIN accounting.{table} r ON r.organization_id=b.organization_id
          AND l.dimensions::jsonb->>'supplier_claim_origin_id'=r.original_entry_id::text
          AND l.dimensions::jsonb->>'settlement_document'='supplier-claim:'||r.original_entry_id
        WHERE b.organization_id=:org AND b.posting_date BETWEEN :first AND :last
          AND (CAST(:known AS timestamptz) IS NULL OR b.created_at<:known)
          AND (CAST(:refunds AS integer[]) IS NULL OR b.entry_id=ANY(CAST(:refunds AS integer[])))
          AND b.settlement_account ~ '^76[.]3([.]|$)'
          AND accounting.period_expense_bank_ground(:org,b.entry_id,'receipt')
        ORDER BY b.entry_id
    """), {"org": org_id, "first": first, "last": last, "known": known_before,
          "refunds": list(refund_entries) if refund_entries is not None else None})).mappings().all()
    if not refunds and not ordinary_payments:
        return {}
    reversals = (await session.execute(text(f"""
        SELECT r.entry_id, r.original_entry_id, r.basis, e.rule_version
        FROM accounting.{table} r JOIN accounting.entry e ON e.id=r.entry_id
        WHERE r.organization_id=:org AND e.organization_id=:org AND e.posting_date<=:last
          AND (CAST(:known AS timestamptz) IS NULL OR e.created_at<:known)
          AND e.rule_version=ANY(CAST(:rules AS text[])) AND (
            r.original_entry_id=ANY(CAST(:origins AS integer[])) OR EXISTS (
              SELECT 1 FROM jsonb_array_elements(coalesce(r.basis::jsonb->'payments','[]'::jsonb)) AS payment
              WHERE payment->>'bank_entry_id'=ANY(CAST(:payments AS text[]))
            )
          )
    """), {
        "org": org_id, "last": last, "known": known_before, "rules": list(_RECEIPTS),
        "origins": sorted({row["original_entry_id"] for row in refunds}),
        "payments": [str(entry_id) for entry_id in ordinary_payments],
    })).mappings().all()
    links = {}
    verified = {}
    for reversal in reversals:
        _, verifier = _RECEIPTS[reversal["rule_version"]]
        await session.execute(text(f"SELECT accounting.{verifier}(:entry)"),
                              {"entry": reversal["entry_id"]})
        original = reversal["original_entry_id"]
        paid = reversal["basis"].get("payments", [])
        direct = [row for row in paid if row["bank_entry_id"] == row["entry_id"]]
        # A verified claim remains the source of a refund even when an
        # advance offset prevents matching the refund to a cash budget article.
        verified[original] = None if original in verified else (reversal["entry_id"], len(direct) == len(paid))
        for row in direct:
            entry_id = row["entry_id"]
            amount = ordinary_payments.get(entry_id)
            if amount is not None and amount == Decimal(row["amount_byn"]):
                links[entry_id] = {"expense_entry_id": None} if entry_id in links else {
                    "expense_entry_id": original,
                    "supplier_claim_reversal_entry_id": reversal["entry_id"],
                }
    for refund in refunds:
        original = refund["original_entry_id"]
        reversal = verified.get(original)
        row = {
            "expense_entry_id": None,
            "statement_id": refund["source_transaction_id"],
            "statement_date": refund["operation_date"].isoformat(),
            "amount": refund["amount"],
            "side": "debit",
        }
        if reversal is not None:
            reversal_id, paid_directly = reversal
            row["supplier_claim_reversal_entry_id"] = reversal_id
            if paid_directly:
                row["expense_entry_id"] = original
            else:
                row["supplier_claim_expense_entry_id"] = original
        links[refund["entry_id"]] = row
    return links


async def link_cash_movements(session, org_id, movements, *, first, last, known_before):
    """Attach verified supplier claim evidence to the existing cash lines."""
    from modules.accounting.supplier_expense_calendar import EXPENSE_SOURCE

    counts = Counter(row["entry_id"] for row in movements)
    candidates = {
        row["entry_id"]: row for row in movements
        if counts[row["entry_id"]] == 1 and row["operation"] == "bank_settlement"
        and row["currency"] == "BYN" and row["amount"] is not None and "supplier_plan_id" not in row
    }
    if not candidates:
        return
    payments = {key: Decimal(row["amount"]) for key, row in candidates.items() if row["direction"] == "credit"}
    refunds = candidates.keys() - payments.keys()
    proofs = await cash_sources(
        session, org_id, first, last, payments, known_before=known_before, refund_entries=refunds,
    )
    origins = {entry_id: proof["expense_entry_id"] or proof.get("supplier_claim_expense_entry_id")
               for entry_id, proof in proofs.items() if "supplier_claim_reversal_entry_id" in proof}
    if not origins:
        return

    source_query = select(Entry).where(
        Entry.organization_id == org_id, Entry.id.in_(origins.values()),
        Entry.operation == "inventory_late_cost", Entry.posting_date <= last,
    )
    receipt_query = select(BankImportReceipt).join(Entry, Entry.id == BankImportReceipt.entry_id).where(
        BankImportReceipt.organization_id == org_id, BankImportReceipt.entry_id.in_(origins),
        Entry.organization_id == org_id, Entry.digest == BankImportReceipt.digest,
    )
    if known_before is not None:
        source_query = source_query.where(Entry.created_at < known_before)
        receipt_query = receipt_query.where(BankImportReceipt.created_at < known_before)
    sources = {
        entry.id: {"entry_id": entry.id, "expense_id": int(identity[1]), "source_version": entry.source_version}
        for entry in await session.scalars(source_query) if (identity := EXPENSE_SOURCE.fullmatch(entry.source))
    }
    for receipt in await session.scalars(receipt_query):
        movement = candidates[receipt.entry_id]
        source = sources.get(origins[receipt.entry_id])
        if (source is None or movement["posting_date"] != receipt.posting_date.isoformat()
                or movement["account"] != receipt.bank_account or Decimal(movement["amount"]) != receipt.amount
                or movement.get("supplier_expense_source", source) != source):
            continue
        movement["supplier_expense_source"] = source
        movement.pop("supplier_reconciliation_required", None)
        movement["supplier_claim_reversal_entry_id"] = proofs[receipt.entry_id]["supplier_claim_reversal_entry_id"]
        movement["supplier_settlement"] = {
            "bank_source_id": receipt.source_transaction_id, "amount": f"{receipt.amount:.2f}", "currency": "BYN",
        }


async def report(session, org_id, rows, ledger):
    claims = defaultdict(list)
    for entry, line in rows:
        if not isinstance(line.dimensions, dict):
            continue
        reference = line.dimensions.get("settlement_document", "")
        if service.SUPPLIER_CLAIM_ORIGIN in line.dimensions:
            claims[reference].append((entry, line))
    if not claims:
        return None
    if session.get_bind().dialect.name != "postgresql":
        raise service.AccountingError("Supplier claim report requires its protected accounting register")
    trial = {(row["account"], row["dimensions"].get("settlement_document")): row for row in ledger["trial_balance"]
             if service.SUPPLIER_CLAIM_ORIGIN in row["dimensions"]}
    positions = []
    for reference, movements in sorted(claims.items()):
        origin, debit = movements[0]
        if origin.rule_version not in _RECEIPTS or debit.side != "debit":
            raise service.AccountingError("Supplier claim has no verified originating reversal")
        table, verifier = _RECEIPTS[origin.rule_version]
        receipt = (await session.execute(text(f"""
            SELECT accounting.{verifier}(r.entry_id),r.basis,r.command
            FROM accounting.{table} r WHERE r.organization_id=:org AND r.entry_id=:entry
        """), {"org": org_id, "entry": origin.id})).one_or_none()
        if receipt is None:
            raise service.AccountingError("Supplier claim has no verified receipt")
        bank_movements = [(entry, line) for entry, line in movements[1:]
                          if entry.operation != service.PERIOD_EXPENSE_ALLOCATION]
        allocations = [(entry, line) for entry, line in movements[1:]
                       if entry.operation == service.PERIOD_EXPENSE_ALLOCATION]
        received = sum((line.amount for _, line in bank_movements), Decimal(0))
        allocated = sum((line.amount for _, line in allocations), Decimal(0))
        outstanding = debit.amount - received - allocated
        osv = trial.get((debit.account_code, reference))
        if (outstanding < 0 or any(line.side != "credit" or line.dimensions != debit.dimensions
            or line.account_code != debit.account_code for _, line in movements[1:])
            or osv is None or Decimal(osv["closing"]) != outstanding):
            raise service.AccountingError("Supplier claim and trial balance disagree")
        positions.append({
            "reference": reference, "account": debit.account_code, "counterparty": debit.dimensions["counterparty"],
            "contract": debit.dimensions["contract"], "expense_id": receipt.basis["expense_id"],
            "settlement_dimensions": debit.dimensions,
            "original_entry_id": origin.correction_of, "reversal_entry_id": origin.id,
            "reversal_document": receipt.command["document_reference"], "date": str(origin.posting_date),
            "claimed_byn": f"{debit.amount:.2f}", "received_byn": f"{received:.2f}",
            "allocated_byn": f"{allocated:.2f}",
            "outstanding_byn": f"{outstanding:.2f}", "status": "open" if outstanding else "settled",
            "refunds": [{"entry_id": entry.id, "line_id": line.id, "source": entry.source,
                         "date": str(entry.posting_date), "amount_byn": f"{line.amount:.2f}"}
                        for entry, line in bank_movements],
            "allocated_to_replacement": [{"entry_id": entry.id, "line_id": line.id,
                                          "date": str(entry.posting_date), "amount_byn": f"{line.amount:.2f}"}
                                         for entry, line in allocations],
        })
    total = sum((Decimal(position["outstanding_byn"]) for position in positions), Decimal(0))
    return {"rows": positions, "outstanding_byn": f"{total:.2f}", "osv_reconciliation": "matched"}
