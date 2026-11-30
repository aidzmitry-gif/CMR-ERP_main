"""Read-only bridge from an explicit foreign bank source to FX settlement quotes."""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal, InvalidOperation

from fastapi import HTTPException
from pydantic import Field, ValidationError
from sqlalchemy import select, text

from core.services import nbrb
from modules.accounting import (
    bank_account_mapping,
    bank_import,
    fx_cash_position,
    fx_revaluation,
    fx_settlement_preview,
    service,
)
from modules.accounting.models import BankImportReceipt, SourceBinding
from modules.accounting.schemas import Code, FxRateInput, Input
from modules.finance.models import BankTransaction


class FxBankSettlementPreviewInput(Input):
    source_transaction_id: int = Field(gt=0, strict=True)
    source_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    policy_id: int = Field(gt=0, strict=True)
    posting_date: date
    bank_account: Code
    bank_dimensions: dict[str, str] = Field(default_factory=dict)
    settlement_account: Code
    settlement_dimensions: dict[str, str] = Field(default_factory=dict)
    rate: FxRateInput
    excess_advance_invoice_id: int | None = Field(default=None, gt=0, strict=True, exclude_if=lambda value: value is None)


async def statement_source(session, org_id: int, transaction_id: int) -> BankTransaction:
    """Resolve an unused foreign statement source in the locked organization's books."""
    binding = await session.scalar(select(SourceBinding).where(
        SourceBinding.organization_id == org_id,
        SourceBinding.source_type == "finance_bank_transaction",
        SourceBinding.source_id == transaction_id,
    ).with_for_update())
    if binding is None or binding.ownership != "own":
        raise service.AccountingError("Foreign bank source has no explicit own-organization binding")
    source = await session.scalar(select(BankTransaction).where(
        BankTransaction.id == transaction_id,
    ).with_for_update().execution_options(populate_existing=True))
    if source is None:
        raise service.AccountingError("Foreign bank source was not found")
    if any(not isinstance(value, str) or not value.strip() for value in (
        source.source_provider, source.source_external_id, source.source_kind, source.source_reference,
        source.account_code,
    )):
        raise service.AccountingError("Foreign bank source lacks immutable statement provenance")
    if source.direction not in {"receipt", "payment"}:
        raise service.AccountingError("Foreign bank source has an unsupported direction")
    if source.match_status != "unmatched" or source.payment_id is not None or source.allocation_id is not None:
        raise service.AccountingError("Foreign bank source has already been consumed by finance matching")
    if await session.scalar(select(BankImportReceipt.entry_id).where(
        BankImportReceipt.organization_id == org_id,
        BankImportReceipt.source_transaction_id == source.id,
    ).limit(1)) is not None:
        raise service.AccountingError("Foreign bank source already has an accounting receipt")
    try:
        amount = Decimal(source.amount)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise service.AccountingError("Foreign bank source has an invalid amount") from exc
    if source.occurred_on is None or not amount.is_finite() or amount <= 0:
        raise service.AccountingError("Foreign bank source requires a positive amount and operation date")
    if source.currency == "BYN":
        raise service.AccountingError("Foreign bank settlement preview requires a non-BYN bank source")
    return source


async def receipt_terms(session, org_id: int, source: BankTransaction) -> dict:
    """Read rate evidence and the bank mapping after validating the statement source."""
    rate = None
    mapping = None
    blockers = []
    try:
        quote = await nbrb.cached_quote(session, source.currency, source.occurred_on)
        if quote is None:
            blockers.append("rate_missing")
        else:
            rate = FxRateInput(
                currency=quote["currency"], rate=quote["official_rate"], rate_scale=quote["scale"],
                rate_date=quote["date"], rate_source=f"НБРБ (запись №{quote['audit_id']})",
            ).model_dump(mode="json")
    except (nbrb.RateUnavailable, ValidationError):
        blockers.append("rate_unverified")
    try:
        mapping = await bank_account_mapping.resolve_fingerprint(
            session, org_id, provider=source.source_provider, external_account=source.account_code,
            currency=source.currency, on=source.occurred_on,
        )
    except HTTPException as exc:
        if exc.status_code not in {409, 422}:
            raise
        blockers.append("bank_mapping_unavailable")
    return {"posting_date": source.occurred_on.isoformat(), "rate": rate,
            "bank_mapping": mapping, "blocking_reasons": blockers}


async def _source(session, org_id: int, data: FxBankSettlementPreviewInput) -> tuple[BankTransaction, dict, str]:
    source = await statement_source(session, org_id, data.source_transaction_id)
    if source.occurred_on != data.posting_date or data.rate.rate_date != data.posting_date:
        raise service.AccountingError("Foreign bank source date and documented rate date must equal posting date")
    if source.currency != data.rate.currency:
        raise service.AccountingError("Documented rate currency does not match foreign bank source")
    snapshot = bank_import.source_snapshot(source)
    digest = bank_import._digest(snapshot)
    if digest != data.source_digest:
        raise service.AccountingError("Foreign bank source changed; refresh its immutable snapshot")
    return source, snapshot, digest


async def require_supplier_payee(session, org_id, data, source):
    if source.get("direction") != "payment" or not await session.scalar(text("""
            SELECT accounting.foreign_period_expense_payee_matches(
                :org,:account,CAST(:dimensions AS jsonb),:payee,:taxid)
        """), {"org": org_id, "account": data.settlement_account,
               "dimensions": json.dumps(data.settlement_dimensions), "payee": source["payer_name"],
               "taxid": source["payer_unp"]}):
        raise service.AccountingError("Bank counterparty differs from the supplier on the expense")


async def _overpayment_basis(session, org_id, data, source):
    from modules.accounting import fx_customer_advance, fx_shipment_posting

    document_id = data.excess_advance_invoice_id
    if source.direction != "receipt":
        raise service.AccountingError("An excess advance requires an incoming bank transaction")
    if data.settlement_account.split(".")[0] != "62":
        raise service.AccountingError("Select the customer receivable account for the original invoice")
    invoice, package = await fx_customer_advance.verified_invoice_basis(session, org_id, document_id)
    if not package["buyer_unp"] or source.payer_unp != package["buyer_unp"]:
        raise service.AccountingError("Bank payer does not match the original invoice buyer")
    if source.currency != invoice["currency"] or data.posting_date.isoformat() < invoice["document_date"]:
        raise service.AccountingError("Bank currency and date must match the issued invoice")
    debt_dimensions = {**fx_shipment_posting.buyer_dimensions(package), "settlement_document": f"sales:document:{document_id}"}
    if data.settlement_dimensions != debt_dimensions:
        raise service.AccountingError("Select the exact receivable for the original invoice and contract")
    debt, _, _, _, _ = await fx_settlement_preview.read_position(
        session, org_id, data.posting_date, data.settlement_account, debt_dimensions, source.currency,
    )
    if not 0 < debt < source.amount:
        raise service.AccountingError("An excess advance requires a receipt greater than the open receivable")
    state = await fx_customer_advance.service_advance_state(session, org_id, document_id, data.posting_date)
    if state is not None:
        if Decimal(state["debt"]) != debt:
            raise service.AccountingError("Сверьте задолженность по счёту перед зачислением аванса.")
        if source.amount - debt > Decimal(state["remaining"]):
            raise service.AccountingError("Аванс превышает оставшуюся стоимость товаров и услуг по счёту.")
    return debt, invoice, package, state


def _excess_advance(data, source, settlement, overpayment, accounts):
    from modules.accounting import fx_customer_advance

    debt, invoice, package, state = overpayment
    account = accounts.get(settlement["basis"]["policy"].get("customer_advance_account"))
    if account is None:
        raise service.AccountingError("Configure the customer advance liability account in the approved policy")
    dimensions = fx_customer_advance.advance_dimensions(package, invoice["document_id"])
    if not set(account.required_dimensions).issubset(dimensions):
        raise service.AccountingError("Customer advance analytics must come from the original invoice and contract")
    advance = source.amount - debt
    total_byn = fx_revaluation._converted(source.amount, data.rate.rate, data.rate.rate_scale)
    debt_byn = Decimal(settlement["documentary_amount"])
    # Preserve the settlement valuation and reconcile the rounded split to the statement total.
    advance_byn = total_byn - debt_byn
    if debt_byn <= 0 or advance_byn <= 0:
        raise service.AccountingError("Both overpayment allocations require at least one BYN cent")
    independently_rounded = fx_revaluation._converted(advance, data.rate.rate, data.rate.rate_scale)
    return {
        "currency": source.currency, "source_original": format(source.amount, ".2f"),
        "source_byn": format(total_byn, ".2f"), "debt_original": format(debt, ".2f"),
        "debt_byn": format(debt_byn, ".2f"), "advance_original": format(advance, ".2f"),
        "advance_byn": format(advance_byn, ".2f"),
        "advance_rounding_adjustment_byn": format(advance_byn - independently_rounded, ".2f"),
        "advance_account": account.code, "advance_account_version_id": account.id, "advance_dimensions": dimensions,
        "invoice_id": invoice["document_id"], "invoice_version": invoice["version"],
        "invoice_date": invoice["document_date"], "invoice_amount": invoice["amount"],
        "invoice_sha256": invoice["content_sha256"], "issuance_receipt": invoice["issuance_receipt"],
        "contract": package,
        **({"service_advance_state": state} if state is not None else {}),
    }


async def preview(session, org_id: int, data: FxBankSettlementPreviewInput, *, advance_payout_request_id=None) -> dict:
    """Quote the source-driven FX settlement without creating cash valuation or a posting."""
    await service.lock_organization(session, org_id)
    source, source_snapshot, source_digest = await _source(session, org_id, data)
    if service.is_foreign_supplier_expense_position(data.settlement_dimensions):
        await require_supplier_payee(session, org_id, data, source_snapshot)
    mapping = await bank_account_mapping.resolve_fingerprint(
        session, org_id, provider=source.source_provider, external_account=source.account_code,
        currency=source.currency, on=source.occurred_on,
    )
    if mapping["bank_account"] != data.bank_account or mapping["dimensions"] != data.bank_dimensions:
        raise service.AccountingError("Select the cash account and analytics from the effective bank mapping")
    overpayment = None
    amount = source.amount
    if data.excess_advance_invoice_id is not None:
        overpayment = await _overpayment_basis(session, org_id, data, source)
        amount = overpayment[0]
    elif source.direction == "receipt":
        reference = data.settlement_dimensions.get("settlement_document", "")
        invoice_key = reference.removeprefix("sales:document:")
        if (invoice_key != reference and invoice_key.isascii() and invoice_key.isdecimal()
                and len(invoice_key) <= 10 and invoice_key[0] != "0" and int(invoice_key) <= 2147483647):
            from modules.accounting.fx_customer_advance import service_advance_state

            await service_advance_state(session, org_id, int(invoice_key), data.posting_date)
    advance_payout = None
    if advance_payout_request_id is not None:
        from modules.accounting.return_payout_approval import prepare_advance_payment

        advance_payout = await prepare_advance_payment(session, org_id, advance_payout_request_id, data, source_snapshot)
    settlement = await fx_settlement_preview.preview(session, org_id, fx_settlement_preview.SettlementPreviewInput(
        policy_id=data.policy_id, posting_date=data.posting_date, account=data.settlement_account,
        dimensions=data.settlement_dimensions, amount=amount, rate=data.rate,
    ), advance_payout=advance_payout)
    balance = Decimal(settlement["original_balance"])
    accounts = await service.accounts_on(session, org_id, data.posting_date)
    settlement_account = accounts.get(data.settlement_account)
    if settlement_account is None:
        raise service.AccountingError("Settlement account is not effective for this organization")
    if source.direction == "receipt":
        if settlement_account.category != "asset" or balance <= 0:
            raise service.AccountingError("Receipt source can settle only a positive foreign receivable; advances are not supported")
    elif settlement_account.category != "liability" or balance >= 0:
        raise service.AccountingError("Payment source can settle only a negative foreign payable; advances are not supported")
    excess_advance = {} if overpayment is None else {
        "excess_advance": _excess_advance(data, source, settlement, overpayment, accounts),
    }

    cash = await fx_cash_position.position(
        session, org_id, as_of=data.posting_date, account_code=data.bank_account,
        dimensions=data.bank_dimensions, currency=source.currency,
    )
    cash_before = Decimal(cash["original_balance"])
    cash_book_before = Decimal(cash["book_balance"])
    if source.direction == "payment" and (
        cash_before < 0 or cash_book_before < 0 or cash_before * cash_book_before < 0
        or (cash_before == 0 and cash_book_before != 0) or cash_before < source.amount
    ):
        raise service.AccountingError("Payment source exceeds the available positive foreign cash position")
    cash_after = cash_before + source.amount if source.direction == "receipt" else cash_before - source.amount
    bank_identity = {
        "transaction_id": source.id, "ext_id": source.ext_id, "direction": source.direction,
        "provider": source.source_provider, "external_id": source.source_external_id,
        "kind": source.source_kind, "reference": source.source_reference,
        "statement_account_code": source.account_code,
    }
    basis = {
        "organization_id": org_id, "source": source_snapshot, "source_digest": source_digest,
        "bank_identity": bank_identity, "bank_mapping": mapping, "input": data.model_dump(mode="json"),
        "settlement_basis_digest": settlement["basis_digest"], "settlement_basis": settlement["basis"],
        "cash_basis_digest": cash["basis_digest"], "cash_basis": cash["basis"],
        "cash_original_before": str(cash_before), "cash_original_after": str(cash_after),
        **({"advance_payout": advance_payout} if advance_payout is not None else {}),
        **excess_advance,
    }
    return {
        "status": "preview_only", "posting_available": False, "cash_valuation_available": False,
        "basis_digest": bank_import._digest(basis), "basis": basis,
        "source": source_snapshot, "source_digest": source_digest,
        "settlement": settlement,
        "cash": {"currency": source.currency, "original_before": str(cash_before),
                 "original_after": str(cash_after), "book_before": cash["book_balance"],
                 "book_after": None},
        "unavailable": ["cash_valuation", "bank_posting"],
        **excess_advance,
    }
