"""Posting and authentication for an expressly reviewed foreign bank settlement."""
from decimal import Decimal

from sqlalchemy import and_, or_, select, text

from modules.accounting import (
    bank_import,
    fx_bank_settlement_preview,
    fx_revaluation,
    fx_settlement_preview,
    service,
)
from modules.accounting.models import (
    BankAccountMapping,
    BankImportReceipt,
    Entry,
    FxRevaluationReceipt,
    Line,
    SourceBinding,
)
from modules.accounting.schemas import LineInput, PostingInput
from modules.finance.models import BankTransaction

RULE = service.FOREIGN_BANK_RULE


async def _reject_later_history(session, org_id, data, settlement_dimensions, excess=None):
    """An ordinary settlement cannot change reviewed balances later in the book."""
    positions = {data.settlement_account: settlement_dimensions}
    if data.settlement_amount is None:
        positions[data.bank_account] = data.bank_dimensions
    if excess is not None:
        positions[excess["advance_account"]] = excess["advance_dimensions"]
    lines = (await session.scalars(select(Line).join(Entry, Entry.id == Line.entry_id).where(
        Entry.organization_id == org_id, Entry.posting_date > data.posting_date,
        Line.account_code.in_(positions), Line.currency.in_([data.rate.currency, "BYN"]),
    ))).all()
    receipts = (await session.scalars(select(FxRevaluationReceipt).where(
        FxRevaluationReceipt.organization_id == org_id,
        FxRevaluationReceipt.month >= data.posting_date.strftime("%Y-%m"),
    ))).all()
    later_receipt = any(
        row.command.get("posting_date", "") > data.posting_date.isoformat()
        and any(position["account"] in positions and position["currency"] == data.rate.currency
                and position["dimensions"] == positions[position["account"]]
                for position in row.snapshot["basis"]["source_lines"])
        for row in receipts
    )
    if later_receipt or any(line.dimensions == positions[line.account_code] for line in lines):
        raise service.AccountingError("Foreign bank settlement has later reviewed history; reconcile chronology first")


async def _byn_cash_settlement(session, org_id, data, source, mapping):
    await fx_bank_settlement_preview.require_supplier_payee(session, org_id, data, source)
    if source["occurred_on"] != data.posting_date.isoformat() or source["match_status"] != "unmatched":
        raise service.AccountingError("BYN supplier payment requires the unallocated statement date")
    settled = await fx_settlement_preview.preview(session, org_id, fx_settlement_preview.SettlementPreviewInput(
        policy_id=data.policy_id, posting_date=data.posting_date, account=data.settlement_account,
        dimensions=data.settlement_dimensions, amount=data.settlement_amount, rate=data.rate,
    ))
    if Decimal(settled["original_balance"]) >= 0 or data.settlement_account.split(".")[0] != "60":
        raise service.AccountingError("BYN supplier payment requires an open foreign payable")
    if Decimal(settled["documentary_amount"]) != Decimal(source["amount"]):
        raise service.AccountingError("BYN statement amount must match the explicit foreign amount at the documented rate")
    settlement_basis = {key: settled["basis"][key] for key in (
        "organization_id", "policy_id", "input", "source_lines", "prior_valuations")}
    basis = {"source": source, "source_digest": data.source_digest, "bank_mapping": mapping,
             "settlement_basis": settlement_basis, "settlement_basis_digest": bank_import._digest(settlement_basis)}
    return {"source": source, "settlement": settled, "basis": basis, "basis_digest": bank_import._digest(basis)}


async def excess_advance_schema_ready(session):
    return session.get_bind().dialect.name == "postgresql" and await session.scalar(text("""
        SELECT to_regprocedure('accounting.verify_fx_bank_excess(accounting.bank_import_receipt,accounting.entry,
            finance.bank_transaction,accounting.line[],integer,jsonb,jsonb)') IS NOT NULL
            AND (SELECT count(*) FROM pg_trigger WHERE tgenabled IN ('O','A') AND (
                (tgrelid='accounting.bank_import_receipt'::regclass AND tgname='guard_bank_import_receipt')
                OR (tgrelid='accounting.entry'::regclass AND tgname='require_foreign_bank_posting_receipt')
                OR (tgrelid='accounting.line'::regclass AND tgname='require_foreign_customer_advance_receipt')
            )) = 3
    """))


async def build(session, org_id, data, *, return_credit_payout=False, byn_source=None, byn_mapping=None):
    dimensions = data.settlement_dimensions
    if byn_source is not None:
        detailed = await _byn_cash_settlement(session, org_id, data, byn_source, byn_mapping)
    elif data.advance_invoice_id is None:
        detailed = await fx_bank_settlement_preview.preview(
            session, org_id, fx_bank_settlement_preview.FxBankSettlementPreviewInput(
                source_transaction_id=data.source_transaction_id, source_digest=data.source_digest,
                posting_date=data.posting_date, policy_id=data.policy_id, rate=data.rate,
                bank_account=data.bank_account, bank_dimensions=data.bank_dimensions,
                settlement_account=data.settlement_account, settlement_dimensions=data.settlement_dimensions,
                excess_advance_invoice_id=data.excess_advance_invoice_id,
            ),
            advance_payout_request_id=data.advance_payout_request_id,
        )
    else:
        from modules.accounting import fx_customer_advance

        detailed = await fx_customer_advance.preview(session, org_id, data)
        dimensions = detailed["basis"]["customer_advance"]["dimensions"]
    excess = detailed.get("excess_advance")
    await _reject_later_history(session, org_id, data, dimensions, excess)
    source, settled = detailed["source"], detailed["settlement"]
    receipt = source["direction"] == "receipt"
    document_value = Decimal(settled["documentary_amount"])
    cash_amount = document_value if excess is None else Decimal(excess["source_byn"])
    if document_value <= 0:
        raise service.AccountingError("Documented FX conversion must be at least one BYN cent")
    cash_after = None
    if byn_source is None:
        cash = detailed["cash"]
        cash_after = Decimal(cash["book_before"]) + (cash_amount if receipt else -cash_amount)
        original_after = Decimal(cash["original_after"])
        if (Decimal(cash["original_before"]) < 0 or Decimal(cash["book_before"]) < 0
                or cash_after < 0 or (original_after == 0 and cash_after != 0)):
            raise service.AccountingError("Review the bank position revaluation on the statement date before posting")

    cash_side, settlement_side = ("debit", "credit") if receipt else ("credit", "debit")
    foreign = {**data.rate.model_dump(), "original_amount": data.settlement_amount or source["amount"],
               "amount": document_value}
    cash_value = foreign if byn_source is None else {"amount": document_value}
    if excess is not None:
        cash_value = {**foreign, "amount": cash_amount}
        foreign = {**foreign, "original_amount": excess["debt_original"]}
    lines = [
        LineInput(account=data.bank_account, side=cash_side, dimensions=data.bank_dimensions,
                  cash_activity=data.cash_activity, **cash_value),
        LineInput(account=data.settlement_account, side=settlement_side,
                  dimensions=dimensions, **foreign),
    ]
    difference = Decimal(settled["exchange_difference"])
    if difference:
        difference_side = settled["difference_side"]
        policy = settled["basis"]["policy"]
        gain = settled["difference_account"] == policy["gain_account"]
        lines.extend([
            LineInput(account=data.settlement_account, side="debit" if difference_side == "credit" else "credit",
                      amount=abs(difference), dimensions=dimensions),
            LineInput(account=settled["difference_account"], side=difference_side,
                      amount=abs(difference), dimensions=policy["gain_dimensions" if gain else "loss_dimensions"]),
        ])
    if excess is not None:
        nominal = Decimal(excess["advance_original"])
        converted = fx_revaluation._converted(nominal, data.rate.rate, data.rate.rate_scale)
        advance_position = {"account": excess["advance_account"], "dimensions": excess["advance_dimensions"]}
        lines.append(LineInput(side="credit", amount=converted, original_amount=nominal,
                               **advance_position, **data.rate.model_dump()))
        carry = Decimal(excess["advance_rounding_adjustment_byn"])
        if carry:
            lines.append(LineInput(side="credit" if carry > 0 else "debit", amount=abs(carry), **advance_position))
    posting = PostingInput(
        source=f"finance:bank-transaction:{data.source_transaction_id}", source_version=1,
        operation="bank_settlement", rule_version=RULE, policy_id=data.policy_id,
        document_date=data.posting_date, operation_date=data.posting_date, posting_date=data.posting_date,
        explanation=data.explanation, lines=lines,
    )
    accounts, policy = await service.validate_posting(session, org_id, posting, fx_bank_settlement=True,
                                                      return_credit_payout=return_credit_payout)
    proof = {**detailed["basis"], "quote_digest": detailed["basis_digest"],
             "allocated_book_amount": settled["allocated_book_amount"],
             "cash_book_after": format(cash_after, ".2f") if cash_after is not None else None}
    return posting, accounts, policy, proof


async def authenticated_receipt(session, entry, *, rule=RULE, ignore_queue_state=False):
    from modules.accounting.closing_commands import actual_posting

    saved = await session.get(BankImportReceipt, entry.id)
    if saved is None or saved.organization_id != entry.organization_id or saved.digest != entry.digest:
        raise service.AccountingError("Foreign bank entry is missing its owned statement receipt")
    try:
        source = await session.get(BankTransaction, saved.source_transaction_id)
        binding = await session.scalar(select(SourceBinding.id).where(
            SourceBinding.organization_id == saved.organization_id,
            SourceBinding.source_type == "finance_bank_transaction",
            SourceBinding.source_id == saved.source_transaction_id, SourceBinding.ownership == "own",
        ))
        reviewed = PostingInput.model_validate(saved.posting)
        if source is None or binding is None or source.direction not in {"receipt", "payment"}:
            raise ValueError
        source_snapshot = bank_import.source_snapshot(source)
        if ignore_queue_state:
            source_snapshot["match_status"] = saved.snapshot["source_snapshot"]["match_status"]
        if (bank_import._digest(source_snapshot) != saved.source_digest
                or saved.snapshot["source_digest"] != saved.source_digest
                or saved.snapshot["source_snapshot"] != source_snapshot
                or bank_import._digest(saved.command) != saved.command_digest
                or bank_import._basis_digest(saved.snapshot, saved.command) != saved.basis_digest
                or service.digest(reviewed) != entry.digest or await actual_posting(session, entry) != reviewed
                or reviewed.rule_version != rule or reviewed.source != f"finance:bank-transaction:{source.id}"):
            raise ValueError
        if rule == RULE:
            quote = saved.snapshot["foreign_settlement"]
            if (source_snapshot != quote["source"]
                    or bank_import._digest({key: value for key, value in quote.items()
                                           if key not in {"quote_digest", "allocated_book_amount", "cash_book_after"}})
                    != quote["quote_digest"]):
                raise ValueError
    except (KeyError, ValueError, TypeError, ArithmeticError) as exc:
        raise service.AccountingError("Foreign bank receipt does not match its statement and journal") from exc
    return saved


async def is_statement_byn_cash(session, entry, line):
    """Identify real BYN cash, even when the ledger code also carries foreign cash."""
    if (line.currency != "BYN" or not line.cash or line.entry_id != entry.id or line.original_amount is not None
            or entry.operation != "bank_settlement" or entry.rule_version not in {RULE, "bank-byn-v1"}
            or entry.opening or entry.correction_of is not None):
        return False
    try:
        receipt = await authenticated_receipt(session, entry, rule=entry.rule_version)
        source = receipt.snapshot["source_snapshot"]
        mapping = receipt.snapshot["mapping"]
        registered = await session.get(BankAccountMapping, mapping["mapping_id"])
        if (source["currency"] != "BYN" or source["amount"] is None or source["occurred_on"] != entry.operation_date.isoformat()
                or source.get("source_kind") not in {"api", "file"}
                or not (source.get("source_external_id") or "").strip()
                or not (source.get("source_reference") or "").strip()
                or registered is None or registered.organization_id != entry.organization_id
                or registered.currency != "BYN" or registered.provider != source["source_provider"]
                or registered.external_account != source["account_code"]
                or registered.version != mapping["version"] or registered.ledger_account_id != line.account_id
                or registered.dimensions != mapping["dimensions"] or registered.valid_from > entry.operation_date
                or (registered.valid_to is not None and registered.valid_to <= entry.operation_date)
                or mapping["ledger_account_id"] != line.account_id
                or Decimal(source["amount"]) != line.amount
                or line.side != ("debit" if source["direction"] == "receipt" else "credit")
                or receipt.bank_account != line.account_code):
            return False
        dimensions = mapping["dimensions"]
        if entry.rule_version == RULE:
            return receipt.command.get("settlement_amount") is not None and line.dimensions == dimensions
        return line.dimensions == {**dimensions, "bank_transaction_id": str(receipt.source_transaction_id),
                                   "bank_statement": source["ext_id"]}
    except (KeyError, ValueError, TypeError, ArithmeticError, service.AccountingError):
        return False


async def require_automatic_cash_movement(session, saved, cash_line, advance_account):
    """Keep the approved receipt, payout and settlement allocation intact."""
    command = saved.command
    quote = saved.snapshot["foreign_settlement"]
    failure = f"Сверьте позднюю банковскую операцию № {saved.entry_id}."
    if command.get("settlement_amount") is not None:
        raise service.AccountingError(failure)
    advance_payout = quote.get("advance_payout")
    return_payout = saved.snapshot.get("return_payout")
    if advance_payout is not None or return_payout is not None or command.get("advance_payout_request_id") is not None:
        if (cash_line.side != "credit" or cash_line.cash_activity != "operating"
                or quote["source"]["direction"] != "payment"):
            raise service.AccountingError(failure)
        await _verify_recorded_payout(session, saved, cash_line, advance_account)
        return
    pure_advance = command.get("advance_invoice_id")
    excess = command.get("excess_advance_invoice_id")
    if pure_advance is None and excess is None:
        return
    if (not advance_account or cash_line.side != "debit" or cash_line.cash_activity != "operating"
            or quote["source"]["direction"] != "receipt"):
        raise service.AccountingError(failure)
    if pure_advance is not None:
        basis = quote.get("customer_advance") or {}
        if command["settlement_account"] != advance_account or basis.get("invoice_id") != pure_advance:
            raise service.AccountingError(failure)
    else:
        basis = quote.get("excess_advance") or {}
        if basis.get("advance_account") != advance_account or basis.get("invoice_id") != excess:
            raise service.AccountingError(failure)


async def _verify_recorded_payout(session, saved, cash_line, advance_account):
    from modules.accounting.return_payout_approval import (
        ReturnPayoutRequest,
        _approval_digest,
        _request_digest,
    )
    from modules.accounting.shipment_return_posting import (
        ShipmentReturnAccountingReceipt,
        _saved_record,
    )

    command, quote = saved.command, saved.snapshot["foreign_settlement"]
    advance = quote.get("advance_payout")
    returned = saved.snapshot.get("return_payout")
    failure = f"Сверьте основание выплаты по банковской проводке № {saved.entry_id}."
    try:
        if (advance is None) == (returned is None):
            raise ValueError
        payout = advance if advance is not None else returned
        approval = payout["approval"]
        request = await session.get(ReturnPayoutRequest, approval["request_id"])
        if (request is None or request.organization_id != saved.organization_id
                or request.state not in {"approved", "fulfilled"}
                or request.request_digest != _request_digest(request, cash_line.currency)
                or _approval_digest(request) != approval["digest"]
                or payout["currency"] != cash_line.currency
                or Decimal(payout["amount_original"]) != cash_line.original_amount):
            raise ValueError
        if advance is not None:
            entry = await session.get(Entry, payout["advance_entry_id"])
            if (entry is None or entry.organization_id != saved.organization_id
                    or entry.rule_version != RULE or entry.digest != payout["advance_digest"]
                    or request.advance_entry_id != entry.id or request.receipt_digest != entry.digest
                    or command.get("advance_payout_request_id") != request.id):
                raise ValueError
            receipt = await authenticated_receipt(session, entry)
            basis = receipt.snapshot["foreign_settlement"]["excess_advance"]
            if (basis["advance_account"] != advance_account or advance_account != command["settlement_account"]
                    or basis["advance_dimensions"] != command["settlement_dimensions"]
                    or basis["currency"] != cash_line.currency):
                raise ValueError
        else:
            receipt = await session.get(ShipmentReturnAccountingReceipt, payout["return_receipt_id"])
            if (receipt is None or receipt.organization_id != saved.organization_id
                    or receipt.digest != payout["return_digest"]
                    or request.receipt_id != receipt.id or request.receipt_digest != receipt.digest
                    or command.get("advance_payout_request_id") is not None):
                raise ValueError
            credit = (await _saved_record(session, receipt))["foreign_return_credit"]
            if (credit["account"] != command["settlement_account"]
                    or credit["dimensions"] != command["settlement_dimensions"]
                    or credit["currency"] != cash_line.currency):
                raise ValueError
    except (KeyError, ValueError, TypeError, ArithmeticError, service.AccountingError) as exc:
        raise service.AccountingError(failure) from exc


def _settlement_or_return_debt():
    return or_(Entry.rule_version == RULE, and_(
        Entry.operation == "customer_return", Entry.rule_version.startswith(service.FOREIGN_RETURN_RULE_PREFIX),
        Line.category == "asset", Line.side == "credit",
    ))


async def require_unaffected_later_settlements(session, org_id, cutoff, adjustments, *, recorded=None,
                                              settlement_window=None):
    """A planned noncash valuation must preserve the basis of posted settlements."""
    affected = {fx_revaluation._position_key(row) for row in adjustments}
    if not affected:
        return
    query = select(Entry, Line).join(Line, Line.entry_id == Entry.id).where(
        Entry.organization_id == org_id, _settlement_or_return_debt(),
        Entry.posting_date > cutoff,
        Line.cash.is_(False), Line.currency != "BYN", Line.account_code.in_({key[0] for key in affected}),
    )
    if settlement_window is not None:
        query = query.where(Entry.posting_date.between(*settlement_window))
    rows = (await session.execute(query.order_by(Entry.posting_date, Entry.id, Line.id))).all()
    for entry, line in rows:
        position = (line.account_code, fx_revaluation._canonical(line.dimensions), line.currency)
        if position in affected:
            if entry.operation == "customer_return":
                if recorded is not None and recorded["entry_id"] < entry.id:
                    # Return confirmation and valuation take the same organization lock before posting.
                    continue
                raise service.AccountingError(
                    f"Переоценка меняет сумму погашения долга по проводке возврата № {entry.id} за {entry.posting_date:%d.%m.%Y}."
                )
            if recorded is not None:
                saved = await authenticated_receipt(session, entry)
                basis = saved.snapshot["foreign_settlement"].get("settlement_basis", {})
                if recorded in basis.get("prior_valuations", ()):
                    continue
            raise service.AccountingError(
                f"Переоценка меняет сумму расчётов по банковской проводке № {entry.id} за {entry.posting_date:%d.%m.%Y}."
            )


async def require_consistent_recorded_valuations(session, org_id, first, last):
    reviewed_accounts = select(Line.account_code).join(Entry, Entry.id == Line.entry_id).where(
        Entry.organization_id == org_id, _settlement_or_return_debt(),
        Entry.posting_date.between(first, last),
        Line.cash.is_(False), Line.currency != "BYN",
    ).distinct().subquery()
    affects_current_settlement = select(Line.id).where(
        Line.entry_id == Entry.id, Line.cash.is_(False),
        Line.account_code.in_(select(reviewed_accounts.c.account_code)),
    ).exists()
    entries = (await session.scalars(select(Entry).where(
        Entry.organization_id == org_id, Entry.operation == "fx_revaluation",
        or_(Entry.posting_date.between(first, last), and_(Entry.posting_date < first, affects_current_settlement)),
    ).order_by(Entry.id))).all()
    for entry in entries:
        receipt, _ = await fx_revaluation.authenticated_receipt(session, entry)
        if receipt.command.get("scope", "noncash") == "noncash":
            await require_unaffected_later_settlements(
                session, org_id, entry.posting_date, receipt.snapshot["adjustments"],
                recorded={"entry_id": entry.id, "entry_digest": entry.digest,
                          "receipt_id": receipt.id, "receipt_digest": receipt.digest},
                settlement_window=(first, last) if entry.posting_date < first else None,
            )


async def settlement_adjustments(session, org_id, cutoff, balances, attribution, position_key, *, known_before=None):
    """Attribute the BYN carrying-value line to its foreign settlement position."""
    query = select(Entry).where(
        Entry.organization_id == org_id, Entry.rule_version == RULE, Entry.posting_date <= cutoff,
    )
    if known_before is not None:
        query = query.where(Entry.created_at < known_before)
    entries = (await session.scalars(query.order_by(Entry.id))).all()
    for entry in entries:
        saved = await authenticated_receipt(session, entry)
        lines = (await session.scalars(select(Line).where(Line.entry_id == entry.id).order_by(Line.id))).all()
        excess = saved.snapshot["foreign_settlement"].get("excess_advance")
        if excess is not None:
            carry = Decimal(excess["advance_rounding_adjustment_byn"])
            if carry:
                adjustment = lines.pop()
                if attribution is not None:
                    attribution[adjustment.id] = excess["currency"]
                key = position_key({"account": adjustment.account_code, "dimensions": adjustment.dimensions,
                                    "currency": excess["currency"]})
                if key in balances:
                    balances[key]["book"] -= carry
                    balances[key]["line_ids"].append(adjustment.id)
            lines.pop()  # The foreign advance already carries its nominal amount.
        if len(lines) == 2:
            continue
        cash, settlement, adjustment, result = lines
        expected_cash_currency = "BYN" if saved.command.get("settlement_amount") is not None else settlement.currency
        if (not cash.cash or settlement.cash or adjustment.cash or result.cash
                or cash.currency != expected_cash_currency or adjustment.currency != "BYN"
                or adjustment.account_code != settlement.account_code or adjustment.dimensions != settlement.dimensions
                or adjustment.amount != result.amount or adjustment.side == result.side):
            raise service.AccountingError("Foreign bank settlement adjustment does not match its carrying position")
        key = position_key({"account": settlement.account_code, "dimensions": settlement.dimensions,
                            "currency": settlement.currency})
        if attribution is not None:
            attribution[adjustment.id] = settlement.currency
        if key in balances:
            balances[key]["book"] += adjustment.amount if adjustment.side == "debit" else -adjustment.amount
            balances[key]["line_ids"].append(adjustment.id)
