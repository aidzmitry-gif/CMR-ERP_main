"""Read-only document balances from posted trade settlement lines.

Only the journal is an amount source. A mutable sales invoice, its current
status, and legacy finance payments cannot change a historical balance here.
"""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import and_, not_, select

from modules.accounting.models import BankImportReceipt, Entry, Line
from modules.accounting.service import (
    FOREIGN_BANK_RULE,
    FOREIGN_CUSTOMER_ADVANCE_PREFIX,
    FOREIGN_RETURN_RULE_PREFIX,
    FOREIGN_SERVICE_REVERSAL_RULE,
    FOREIGN_SERVICE_RULES,
    FOREIGN_SHIPMENT_RULE_PREFIX,
    AccountingError,
    is_foreign_supplier_expense_position,
    lock_organization,
)


def _money(value: Decimal) -> str:
    return format(value, ".2f")


def _dimension(dimensions: dict, name: str) -> str | None:
    value = dimensions.get(name)
    return value.strip() if isinstance(value, str) and value.strip() else None


def _classification(code: str, category: str, document: str | None, complete: bool, *, return_credit: bool) -> str:
    if not complete:
        return "unassigned"
    if document.startswith("customer-advance:"):
        return "customer_advance"
    if document.startswith("supplier-advance:"):
        return "supplier_advance"
    root = code.split(".", 1)[0]
    if return_credit:
        return "customer_return_credit"
    if root == "62" and category == "asset":
        return "receivable"
    if root == "60" and category == "liability":
        return "payable"
    return "unclassified"


def _reconcile_with_trial_balance(output: list[dict], osv: dict) -> dict:
    fields = ("opening", "debit", "credit", "closing")
    accounts = defaultdict(lambda: {field: Decimal("0") for field in fields})
    documents = defaultdict(lambda: {field: Decimal("0") for field in fields})
    osv_movements = {}
    document_ids = []
    for row in osv["trial_balance"]:
        if row["account"].split(".", 1)[0] in {"60", "62"}:
            for field in fields:
                accounts[row["account"]][field] += Decimal(row[field])
    for row in output:
        for field in fields:
            documents[row["account"]][field] += Decimal(row[field + "_byn"])
        document_ids.extend(movement["line_id"] for movement in row["movements"])
    for movement in (*osv["opening_movements"], *osv["movements"]):
        if movement["account"].split(".", 1)[0] in {"60", "62"}:
            osv_movements[movement["line_id"]] = movement
    missing_ids = set(osv_movements) - set(document_ids)
    extra_ids = set(document_ids) - set(osv_movements)
    comparisons = [{
        "account": code,
        "osv_byn": {field: _money(accounts[code][field]) for field in fields},
        "documents_byn": {field: _money(documents[code][field]) for field in fields},
        "matched": accounts[code] == documents[code],
    } for code in sorted(set(accounts) | set(documents))]
    line_counts_match = len(document_ids) == len(osv_movements)
    matched = (all(row["matched"] for row in comparisons)
               and line_counts_match and not missing_ids and not extra_ids)
    return {
        "status": "matched" if matched else "mismatch",
        "basis": "same_posted_journal",
        "osv_line_count": len(osv_movements),
        "document_line_count": len(document_ids),
        "missing_osv_lines": len(missing_ids),
        "extra_document_lines": len(extra_ids),
        "missing_postings": [{"entry_id": osv_movements[line_id]["entry_id"], "line_id": line_id}
                             for line_id in sorted(missing_ids)[:20]],
        "accounts": comparisons,
    }


async def document_groups(session, org_id, start, end, *, known_before=None):
    from modules.accounting.closing_commands import authenticated_entries
    from modules.accounting.fx_revaluation import valuation_currencies
    from modules.accounting.onec_sale_cost import verified_storno

    if end < start:
        raise AccountingError("End precedes start")
    # Writers take this organization lock as well. Avoid a mixed-period view.
    await lock_organization(session, org_id)
    technical = await authenticated_entries(session, org_id)
    valuation = await valuation_currencies(session, org_id, end, known_before=known_before)
    query = select(Entry, Line).join(Line, Line.entry_id == Entry.id).where(
        Entry.organization_id == org_id, Entry.posting_date <= end,
    )
    if known_before is not None:
        query = query.where(Entry.created_at < known_before)
    rows = (await session.execute(query.order_by(Entry.posting_date, Entry.id, Line.id))).all()
    storno_by_line = await verified_storno(session, org_id, rows)
    advance_adjustments = {entry.id for entry, line in rows
                           if entry.rule_version == FOREIGN_BANK_RULE and line.id in valuation
                           and line.dimensions.get("settlement_document", "").startswith(FOREIGN_CUSTOMER_ADVANCE_PREFIX)}
    advance_payments = set(await session.scalars(select(BankImportReceipt.entry_id).where(
        BankImportReceipt.organization_id == org_id, BankImportReceipt.entry_id.in_(advance_adjustments),
        BankImportReceipt.command["advance_payout_request_id"].as_integer().is_not(None),
    ))) if advance_adjustments else set()
    return_credits = await _return_credit_origins(session, org_id, rows)
    grouped = {}
    for entry, line in rows:
        if entry.operation in {"period_close", "period_reopen"} and entry.id not in technical:
            raise AccountingError("Technical financial entry has no verified receipt")
        if (line.account_code.split(".", 1)[0] not in {"60", "62"}
                or line.category not in {"asset", "liability"} or line.cash):
            continue
        dimensions = line.dimensions if isinstance(line.dimensions, dict) else {}
        party = _dimension(dimensions, "counterparty")
        contract = _dimension(dimensions, "contract")
        document = _dimension(dimensions, "settlement_document")
        complete = bool(party and contract and document)
        foreign_supplier_expense = is_foreign_supplier_expense_position(dimensions)
        # Never combine anonymous lines into an apparently known document.
        position_currency = valuation.get(line.id, line.currency)
        # Ledger amounts are BYN. A BYN bank settlement can discharge a
        # foreign-currency position of the same document; keep attribution as
        # review evidence, but do not split the document's BYN balance.
        identity = [line.account_code, line.category, party, contract, document]
        if not complete:
            identity.append(line.id)
        return_origin = return_credits.get(tuple(identity))
        if foreign_supplier_expense:
            identity.append("foreign_supplier_expense")
        key = json.dumps(identity, ensure_ascii=False, separators=(",", ":"))
        item = grouped.setdefault(key, {
            "key": hashlib.sha256(key.encode("utf-8")).hexdigest(),
            "account": line.account_code, "account_title": line.account_title,
            "category": line.category, "currencies": set(),
            "counterparty": party, "contract": contract, "document": document,
            "analytics_complete": complete,
            "classification": _classification(line.account_code, line.category, document, complete,
                                              return_credit=return_origin is not None),
            **({"return_origin": return_origin} if return_origin is not None else {}),
            "opening": Decimal("0"), "debit": Decimal("0"), "credit": Decimal("0"),
            "bank_receipts": Decimal("0"), "bank_payments": Decimal("0"),
            "offset_debit": Decimal("0"), "offset_credit": Decimal("0"),
            "movements": [],
        })
        item["currencies"].add(position_currency)
        foreign_advance = document is not None and document.startswith(FOREIGN_CUSTOMER_ADVANCE_PREFIX)
        foreign_credit = return_origin is not None and "currency" in return_origin
        advance_adjustment = entry.id in advance_adjustments and line.id in valuation and foreign_advance
        advance_rounding = advance_adjustment and entry.id not in advance_payments
        if foreign_advance:
            carrying_line = advance_adjustment or (
                (entry.rule_version.startswith(FOREIGN_SHIPMENT_RULE_PREFIX)
                 or entry.rule_version in FOREIGN_SERVICE_RULES) and line.id in valuation
            )
            if position_currency == "BYN" or (line.original_amount is None and not carrying_line):
                raise AccountingError("Foreign customer advance is missing its original currency and amount")
            if line.original_amount is not None:
                original = item.setdefault("foreign_advance_balances", defaultdict(lambda: Decimal("0")))
                original[position_currency] += line.original_amount if line.side == "debit" else -line.original_amount
        if foreign_credit:
            if position_currency != return_origin["currency"]:
                raise AccountingError("Сверьте валюту движения по обязательству возврата.")
            if line.original_amount is not None:
                original = item.setdefault("foreign_return_credit_balances", defaultdict(Decimal))
                original[position_currency] += line.original_amount if line.side == "credit" else -line.original_amount
        if foreign_supplier_expense:
            item["document_number"] = _dimension(dimensions, "settlement_document_number")
            balances = item.setdefault("foreign_supplier_expense_balances", defaultdict(Decimal))
            if line.original_amount is not None:
                balances[position_currency] += line.original_amount if line.side == "credit" else -line.original_amount
        before = entry.posting_date < start or (entry.opening and entry.posting_date <= start)
        signed = line.amount if line.side == "debit" else -line.amount
        storno = storno_by_line.get(line.id)
        side, amount = storno[:2] if storno else (line.side, line.amount)
        if before:
            item["opening"] += signed
        else:
            item[side] += amount
        kind = "posting"
        carrying_only = entry.rule_version == FOREIGN_BANK_RULE and line.id in valuation
        if advance_rounding:
            kind = "bank_receipt_rounding"
            if not before:
                item["bank_receipts"] -= signed
        elif entry.operation == "bank_settlement" and not carrying_only:
            kind = "bank_receipt" if line.side == "credit" else "bank_payment"
            if not before:
                item["bank_receipts" if line.side == "credit" else "bank_payments"] += line.amount
        elif entry.operation == "settlement_offset":
            kind = "advance_offset"
            if not before:
                item["offset_debit" if line.side == "debit" else "offset_credit"] += line.amount
        item["movements"].append({
            "entry_id": entry.id, "line_id": line.id, "date": str(entry.posting_date),
            "source": entry.source, "source_version": entry.source_version,
            "operation": entry.operation, "correction_of": entry.correction_of,
            "side": side, "amount_byn": _money(amount),
            "period_bucket": "opening" if before else "movement", "kind": kind,
            "account_title": line.account_title, "dimensions": dimensions,
            **({"currency": position_currency} if foreign_advance or foreign_credit or foreign_supplier_expense else {}),
            **({"original_amount": _money(line.original_amount)}
               if (foreign_advance or foreign_credit or foreign_supplier_expense) and line.original_amount is not None else {}),
        })

    totals = defaultdict(lambda: Decimal("0"))
    output = []
    for item in grouped.values():
        item["currencies"] = sorted(item["currencies"])
        if "foreign_advance_balances" in item:
            item["foreign_advance_balances"] = {
                currency: _money(amount) for currency, amount in sorted(item["foreign_advance_balances"].items())
            }
        closing = item["opening"] + item["debit"] - item["credit"]
        classification = item["classification"]
        foreign_credit = item.get("foreign_return_credit_balances", {})
        foreign_due = item.get("foreign_supplier_expense_balances", {})
        if (classification in {"receivable", "supplier_advance"} and closing > 0
                or classification in {"payable", "customer_advance", "customer_return_credit"} and closing < 0
                or classification == "payable" and closing == 0 and any(value > 0 for value in foreign_due.values())
                or classification == "customer_return_credit" and closing == 0 and any(v > 0 for v in foreign_credit.values())):
            totals[classification] += abs(closing)
            balance_kind = classification
        elif closing:
            totals["unclassified"] += abs(closing)
            balance_kind = "unclassified"
        else:
            balance_kind = "settled"
        if foreign_credit:
            item["foreign_return_credit_balances"] = {code: _money(value) for code, value in sorted(foreign_credit.items())}
        if "foreign_supplier_expense_balances" in item:
            item["foreign_supplier_expense_balances"] = {
                code: _money(value) for code, value in sorted(item["foreign_supplier_expense_balances"].items())
            }
        item["balance_kind"] = balance_kind
        item["closing"] = closing
        for field in ("opening", "debit", "credit", "closing", "bank_receipts",
                      "bank_payments", "offset_debit", "offset_credit"):
            item[field + "_byn"] = _money(item.pop(field))
        output.append(item)
    output.sort(key=lambda item: (item["counterparty"] or "", item["contract"] or "",
                                  item["document"] or "", item["account"], item["key"]))
    return output, rows, totals


async def report(session, org_id, start, end, *, ledger_report=None):
    from modules.accounting import reports as ledger_reports
    from modules.accounting import supplier_expense_claims

    output, rows, totals = await document_groups(session, org_id, start, end)
    osv = ledger_report if ledger_report is not None else await ledger_reports.report(session, org_id, start, end)
    reconciliation = _reconcile_with_trial_balance(output, osv)
    claims = await supplier_expense_claims.report(session, org_id, rows, osv)
    return {
        "organization_id": org_id, "from": str(start), "to": str(end),
        "status": "preliminary", "scope": "posted_accounts_60_62",
        "statutory_certified": False, "due_dates_verified": False,
        "osv_reconciliation": reconciliation,
        **({"supplier_claims": claims} if claims is not None else {}),
        "review_items": [
            {"code": "incomplete_analytics", "count": sum(not item["analytics_complete"] for item in output)},
            {"code": "unclassified_balance", "count": sum(item["balance_kind"] == "unclassified" for item in output)},
            {"code": "mixed_currency_document", "count": sum(len(item["currencies"]) > 1 for item in output)},
            {"code": "osv_document_mismatch", "count": int(reconciliation["status"] == "mismatch")},
        ],
        "totals_byn": {name: _money(totals[name]) for name in
                       ("receivable", "payable", "customer_advance", "supplier_advance", "customer_return_credit",
                        "unclassified")},
        "rows": output,
    }


async def _return_credit_origins(session, org_id, rows) -> dict[tuple, dict]:
    candidates = defaultdict(list)
    for entry, line in rows:
        if (entry.operation != "customer_return" or not (entry.rule_version or "").startswith(
                ("shipment-return-v2:", FOREIGN_RETURN_RULE_PREFIX))
                or line.category != "liability" or line.cash
                or line.account_code.split(".", 1)[0] != "62"):
            continue
        candidates[entry.source.rsplit(":part:", 1)[0]].append((entry, line))
    if not candidates:
        return {}

    from modules.accounting.shipment_return_posting import (
        ShipmentReturnAccountingReceipt,
        _saved_record,
    )

    receipts = (await session.scalars(select(ShipmentReturnAccountingReceipt).where(
        ShipmentReturnAccountingReceipt.organization_id == org_id,
        ShipmentReturnAccountingReceipt.source.in_(candidates),
    ))).all()
    origins = {}
    for receipt in receipts:
        if receipt.snapshot.get("fx_return_basis") is not None:
            verified = await _saved_record(session, receipt)
            foreign = verified.get("foreign_return_credit")
            if foreign is None:
                raise AccountingError("Сверьте валютное обязательство по квитанции возврата.")
            dimensions = foreign["dimensions"]
            identity = (foreign["account"], "liability", dimensions["counterparty"], dimensions["contract"],
                        dimensions["settlement_document"])
            if identity in origins:
                raise AccountingError("Несколько квитанций по одной аналитике возврата.")
            origins[identity] = {"receipt_id": receipt.id, "invoice_id": foreign["invoice_id"],
                                 "invoice_version": foreign["invoice_version"], "entry_id": receipt.anchor_entry_id,
                                 "currency": foreign["currency"]}
            continue
        credit = receipt.snapshot.get("return_credit")
        if not credit:
            continue
        pages = {page["entry_id"]: page["digest"] for page in receipt.snapshot["pages"]}
        dimensions = credit["dimensions"]
        confirmed = [line for entry, line in candidates[receipt.source]
                     if pages.get(entry.id) == entry.digest and line.account_code == credit["account"]
                     and line.currency == "BYN" and line.quantity is None and line.side == "credit"
                     and all(line.dimensions.get(key) == value for key, value in dimensions.items())]
        if sum((line.amount for line in confirmed), Decimal("0")) == Decimal(credit["amount_byn"]):
            identity = (credit["account"], "liability", dimensions["counterparty"], dimensions["contract"],
                        dimensions["settlement_document"])
            if identity in origins:
                raise AccountingError("Несколько квитанций по одной аналитике возврата.")
            origins[identity] = {"receipt_id": receipt.id, "invoice_id": credit["invoice_id"],
                                 "invoice_version": credit["invoice_version"], "entry_id": receipt.anchor_entry_id}
    return origins


async def invoice_receivable(session, org_id: int, document_id: int, currency: str, as_of, *,
                             include_evidence=False, expected_dimensions=None) -> dict:
    """Read the posted receivable in the frozen invoice currency under the caller's org lock."""
    positions = await invoice_receivables(
        session, org_id, {document_id: currency}, as_of, include_evidence=include_evidence,
        exact_dimensions={document_id: expected_dimensions} if expected_dimensions is not None else None,
    )
    return positions[document_id]


async def invoice_receivables(session, org_id, invoices, as_of, *, include_evidence=False, exact_dimensions=None,
                              known_before=None, reductions_since=None):
    """Evaluate scoped invoice IDs in one journal read for each batch."""
    from modules.accounting.fx_revaluation import valuation_currencies

    targets = {f"sales:document:{key}": key for key in invoices}
    account_62 = (Line.account_code == "62") | Line.account_code.startswith("62.")
    reference = Line.dimensions["settlement_document"].as_string()
    visible = (Entry.created_at < known_before,) if known_before is not None else ()
    rows = (await session.execute(
        select(Entry, Line).join(Line, Line.entry_id == Entry.id).where(
            Entry.organization_id == org_id, Entry.posting_date <= as_of,
            account_62, reference.in_(list(targets)), *visible,
        ).order_by(Entry.id, Line.id)
    )).all()
    grouped = defaultdict(list)
    for entry, line in rows:
        grouped[targets[line.dimensions["settlement_document"]]].append((entry, line))
    valuations = {}
    if any(entry.operation == "fx_revaluation" or entry.rule_version == FOREIGN_BANK_RULE
           or (line.currency == "BYN" and (entry.rule_version in FOREIGN_SERVICE_RULES
               or entry.rule_version.startswith((FOREIGN_SHIPMENT_RULE_PREFIX, FOREIGN_RETURN_RULE_PREFIX))))
           for entry, line in rows):
        try:
            valuations = await valuation_currencies(session, org_id, as_of, known_before=known_before)
        except AccountingError:
            valuations = {}  # Each affected valuation then fails attribution.
    # The common case has no corrections. Only traverse chains for affected invoices.
    corrected = set((await session.scalars(
        select(Entry.correction_of).where(Entry.organization_id == org_id, Entry.posting_date <= as_of, *visible,
                                           Entry.correction_of.in_(select(Line.entry_id).where(
                                               account_62, reference.in_(list(targets))))).distinct()
    )).all()) if rows else set()
    positions = {}
    for target, key in targets.items():
        document_rows = grouped[key]
        position = await _invoice_position(session, org_id, document_rows, invoices[key], as_of,
                                           account_62, reference == target, valuations, corrected,
                                           document_id=key, expected_dimensions=(exact_dimensions or {}).get(key),
                                           known_before=known_before)
        since = (reductions_since or {}).get(key)
        if since is not None and invoices[key] == "BYN" and position["status"] in {"open", "settled"}:
            # A later sale may add to the balance but cannot renew an older promise.
            # Future-effective credits were outside the observed balance even if registered
            # earlier. Refunds and corrections offset reductions within the same window.
            recorded_since, posting_cutoff = since
            reduction = sum((
                line.amount if line.side == "credit" else -line.amount
                for entry, line in document_rows
                if (entry.created_at >= recorded_since or entry.posting_date > posting_cutoff) and (
                    line.side == "credit" or entry.correction_of is not None
                    or entry.operation in {"bank_settlement", "settlement_offset"}
                )
            ), Decimal(0))
            position["net_reductions_since"] = _money(max(Decimal(0), reduction))
        if include_evidence:
            journal_refs = [(entry.id, entry.digest, line.id, entry.id in corrected)
                            for entry, line in document_rows]
            position["ledger_sha256"] = hashlib.sha256(json.dumps(journal_refs).encode("utf-8")).hexdigest()
        positions[key] = position
    return positions


async def _invoice_position(session, org_id, rows, currency, as_of, account_62, exact_document, valuations, corrected,
                            *, document_id, expected_dimensions=None, known_before=None):
    from modules.accounting.fx_service_valuation import reversal_scopes
    from modules.accounting.invoice_fulfillment import correction_chain

    review = {"status": "reconciliation_required", "amount": None}
    if any(entry.correction_of is not None or entry.id in corrected for entry, _ in rows):
        entries, missing = await correction_chain(session, org_id, [entry for entry, _ in rows], as_of=as_of,
                                                  known_before=known_before)
        if missing:
            return review
        correction_ids = {entry.id for entry in entries.values() if entry.correction_of is not None}
        correction_ids.update(entry.correction_of for entry in entries.values() if entry.correction_of is not None)
        reversals = await reversal_scopes(session, org_id, [
            entry.id for entry in entries.values() if entry.rule_version == FOREIGN_SERVICE_REVERSAL_RULE
        ])
        verified = {entry_id for reversal, (original, invoice_id) in reversals.items()
                    if invoice_id == document_id for entry_id in (reversal, original)}
        ambiguous_scope = exact_document.is_not(True)
        if verified:
            advance = Line.dimensions["settlement_document"].as_string() == f"{FOREIGN_CUSTOMER_ADVANCE_PREFIX}{document_id}"
            ambiguous_scope = and_(ambiguous_scope, not_(and_(Line.entry_id.in_(verified), advance.is_(True))))
        revaluations = {
            entry.id for entry in entries.values()
            if entry.operation == "fx_revaluation" and entry.rule_version == "fx-revaluation-v4"
        }
        if revaluations and valuations:
            attributed = and_(Line.entry_id.in_(revaluations), Line.currency == "BYN", Line.id.in_(valuations))
            ambiguous_scope = and_(ambiguous_scope, not_(attributed))
        ambiguous = await session.scalar(select(Line.id).where(
            Line.entry_id.in_(correction_ids), account_62, ambiguous_scope,
        ).limit(1)) if correction_ids else None
        if ambiguous is not None:
            return review
    if any(entry.operation in {"period_close", "period_reopen"} for entry, _ in rows):
        return review
    analytics = {(_dimension(line.dimensions, "counterparty"), _dimension(line.dimensions, "contract"))
                 for _, line in rows}
    missing_analytics = any(not all(key) for key in analytics)
    # A matched bank receipt and refund alone do not originate a trade receivable.
    # Legacy bank lines may carry only the exact invoice reference. Accept this
    # case only with unchanged entries and zero net in every account below.
    bank_only = all(entry.operation == "bank_settlement" and entry.correction_of is None
                    and entry.id not in corrected for entry, _ in rows)
    if len(analytics) > 1 or (missing_analytics and not bank_only):
        return review
    if any(line.category != "asset" or line.cash for _, line in rows):
        return review
    if expected_dimensions is not None and any(line.dimensions != expected_dimensions for _, line in rows):
        return review
    for dimension in ("counterparty_id", "contract_id"):
        identities = {value for _, line in rows if (value := _dimension(line.dimensions, dimension))}
        if len(identities) > 1:
            return review

    positions = defaultdict(Decimal)
    recorded_receivable = False
    for entry, line in rows:
        if entry.operation == "fx_revaluation" or (line.currency == "BYN" and (
            entry.rule_version == FOREIGN_BANK_RULE or entry.rule_version in FOREIGN_SERVICE_RULES
            or entry.rule_version.startswith(
                (FOREIGN_SHIPMENT_RULE_PREFIX, FOREIGN_RETURN_RULE_PREFIX))
        )):
            # Verified valuation changes carrying BYN, never the invoice currency amount.
            if currency == "BYN" or valuations.get(line.id) != currency:
                return review
            continue
        if line.currency != currency:
            return review
        amount = line.amount if currency == "BYN" else line.original_amount
        if amount is None:
            return review
        positions[line.account_code] += amount if line.side == "debit" else -amount
        if line.side == "debit" and amount > 0 and entry.operation not in {"bank_settlement", "settlement_offset"}:
            recorded_receivable = True

    if missing_analytics and any(positions.values()):
        return review
    if not recorded_receivable:
        return {"status": "no_posted_receivable", "amount": None}
    if any(position < 0 for position in positions.values()):
        return review
    balance = sum(positions.values(), Decimal("0"))
    result = {"status": "open" if balance else "settled", "amount": _money(balance)}
    if expected_dimensions is not None:
        result["open_accounts"] = sorted(account for account, amount in positions.items() if amount > 0)
    return result
