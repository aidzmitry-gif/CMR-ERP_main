"""Statement-backed foreign customer prepayments before fulfillment."""
from decimal import Decimal

from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from modules.accounting import (
    bank_import,
    fx_bank_settlement_preview,
    fx_cash_position,
    fx_revaluation,
    fx_shipment_posting,
    service,
)
from modules.accounting.models import BankImportReceipt, Entry, Line, Policy
from modules.accounting.schemas import CurrencyRevaluationPolicyInput
from modules.sales.models import DealDocument
from modules.sales.reservation_source import SalesReservationSource
from modules.wms.invoice_shipments import PhysicalShipmentAct


async def verified_invoice_basis(session, org_id, document_id):
    document = await session.get(DealDocument, document_id, populate_existing=True)
    if document is None:
        raise service.AccountingError("Select an issued invoice of this organization")
    try:
        invoice = await SalesReservationSource().invoice_financial_source(
            session, document_id, organization_id=org_id,
            expected_version=document.version, expected_content_sha256=document.content_sha256,
        )
        package = await SalesReservationSource.shipment_transaction_basis(session, document)
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        raise service.AccountingError("Select a verified issued invoice of this organization") from exc
    if not invoice["collectible"] or package["status"] != "verified":
        raise service.AccountingError("Customer advance requires an active issued invoice and its verified contract")
    return invoice, package


async def service_advance_state(session, org_id, document_id, on):
    if session.get_bind().dialect.name != "postgresql":
        return None
    try:
        async with session.begin_nested():
            return await session.scalar(text("""
                SELECT accounting.foreign_service_advance_state(:org,:invoice,:on,NULL)
            """), {"org": org_id, "invoice": document_id, "on": on})
    except DBAPIError as exc:
        raise service.AccountingError("Сверьте дату, авансы и проведённые операции по счёту") from exc


async def _invoice_basis(session, org_id, document_id, on):
    from modules.sales.service_performances import ServicePerformance

    invoice, package = await verified_invoice_basis(session, org_id, document_id)
    if invoice["document_status"] == "paid":
        raise service.AccountingError("Reconcile the existing payment status before accepting a customer advance")
    state = await service_advance_state(session, org_id, document_id, on)
    if state is not None:
        if Decimal(state["debt"]) != 0:
            raise service.AccountingError("Сначала погасите задолженность. Остаток платежа можно зачислить в аванс.")
        return invoice, package, state

    shipped = await session.scalar(select(PhysicalShipmentAct.id).where(
        PhysicalShipmentAct.organization_id == org_id, PhysicalShipmentAct.document_id == document_id,
    ).limit(1))
    realization = await session.scalar(select(Line.id).join(Entry, Line.entry_id == Entry.id).where(
        Entry.organization_id == org_id,
        Line.dimensions["settlement_document"].as_string() == f"sales:document:{document_id}",
    ).limit(1))
    performed = None
    if session.get_bind().dialect.name == "postgresql":
        performed = await session.scalar(select(ServicePerformance.id).where(
            ServicePerformance.organization_id == org_id, ServicePerformance.document_id == document_id,
            ServicePerformance.snapshot["result"]["currency"].as_string() == invoice["currency"],
        ).limit(1))
    if shipped is not None or realization is not None or performed is not None:
        raise service.AccountingError("This invoice has fulfillment or settlement history; use the settlement workflow")
    return invoice, package, None


def advance_dimensions(package, document_id):
    return {
        **fx_shipment_posting.buyer_dimensions(package),
        "settlement_document": f"{service.FOREIGN_CUSTOMER_ADVANCE_PREFIX}{document_id}",
    }


async def preview(session, org_id, data):
    source, snapshot, digest = await fx_bank_settlement_preview._source(session, org_id, data)
    if source.direction != "receipt" or data.cash_activity != "operating":
        raise service.AccountingError("Customer advance requires an incoming operating bank transaction")
    mapping = await bank_import._mapping(session, org_id, source, data)
    policy = await session.get(Policy, data.policy_id)
    if (policy is None or policy.organization_id != org_id or policy.effective_from > data.posting_date
            or not policy.normative_verified or not policy.currency_revaluation):
        raise service.AccountingError("An effective approved currency policy is required")
    settings = CurrencyRevaluationPolicyInput.model_validate(policy.currency_revaluation)
    if settings.customer_advance_account != data.settlement_account:
        raise service.AccountingError("Select the customer advance liability account from the approved policy")
    accounts, _, _, _ = await fx_revaluation.validate_policy_accounts(session, org_id, data.posting_date, settings)

    document_id = data.advance_invoice_id
    invoice, package, state = await _invoice_basis(session, org_id, document_id, data.posting_date)
    buyer_unp = package["buyer_unp"]
    if not buyer_unp or source.payer_unp != buyer_unp:
        raise service.AccountingError("Bank payer does not match the original invoice buyer")
    if source.currency != invoice["currency"] or data.posting_date.isoformat() < invoice["document_date"]:
        raise service.AccountingError("Advance currency and date must match the issued invoice")
    dimensions = advance_dimensions(package, document_id)
    if (data.settlement_dimensions not in ({}, dimensions)
            or not set(accounts[data.settlement_account].required_dimensions).issubset(dimensions)):
        raise service.AccountingError("Customer advance analytics must come from the original invoice and contract")
    if state is None:
        prior = await session.scalar(select(func.sum(BankImportReceipt.amount)).where(
            BankImportReceipt.organization_id == org_id,
            BankImportReceipt.command["advance_invoice_id"].as_integer() == document_id,
        )) or Decimal("0.00")
        remaining = Decimal(invoice["amount"]) - prior - source.amount
    else:
        prior = Decimal(state["unapplied_advance"])
        remaining = Decimal(state["remaining"]) - source.amount
    if remaining < 0:
        raise service.AccountingError("Customer advance exceeds the remaining issued invoice amount")

    cash = await fx_cash_position.position(
        session, org_id, as_of=data.posting_date, account_code=data.bank_account,
        dimensions=data.bank_dimensions, currency=source.currency,
    )
    original_before = Decimal(cash["original_balance"])
    original_after = original_before + source.amount
    advance = {
        **package, "invoice_id": document_id, "invoice_version": invoice["version"],
        "invoice_sha256": invoice["content_sha256"], "invoice_amount": invoice["amount"],
        "invoice_date": invoice["document_date"], "issuance_receipt": invoice["issuance_receipt"],
        "prior_original": format(prior, ".2f"), "remaining_original": format(remaining, ".2f"),
        "dimensions": dimensions,
    }
    if state is not None:
        advance["service_advance_state"] = state
    basis = {
        "organization_id": org_id, "source": snapshot, "source_digest": digest,
        "bank_mapping": mapping, "customer_advance": advance,
        "cash_basis": cash["basis"], "cash_basis_digest": cash["basis_digest"],
        "cash_original_before": str(original_before), "cash_original_after": str(original_after),
    }
    amount = fx_revaluation._converted(source.amount, data.rate.rate, data.rate.rate_scale)
    return {
        "source": snapshot, "basis": basis, "basis_digest": bank_import._digest(basis),
        "settlement": {
            "documentary_amount": str(amount), "allocated_book_amount": str(amount), "exchange_difference": "0.00",
        },
        "cash": {"book_before": cash["book_balance"], "original_before": str(original_before),
                 "original_after": str(original_after)},
    }
