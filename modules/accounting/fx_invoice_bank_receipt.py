"""Resolve a customer FX receipt from a statement row and a chosen invoice."""
from decimal import Decimal

from pydantic import Field, field_validator
from sqlalchemy import select

from modules.accounting import (
    bank_import,
    fx_bank_settlement_preview,
    fx_customer_advance,
    fx_shipment_posting,
    service,
    trade_settlement_report,
)
from modules.accounting.models import BankImportReceipt, Policy
from modules.accounting.schemas import CurrencyRevaluationPolicyInput, Input

EXPLANATION = "Оплата покупателя по выбранному валютному счёту"


class ForeignInvoiceReceiptInput(Input):
    source_transaction_id: int = Field(gt=0, le=2147483647, strict=True)
    source_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    request_key: str = Field(min_length=36, max_length=36)

    @field_validator("request_key")
    @classmethod
    def canonical_key(cls, value):
        return bank_import._uuid(value)


class ForeignInvoiceReceiptConfirmInput(ForeignInvoiceReceiptInput):
    basis_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


def receipt_dimensions(contract, document_id):
    return {
        **fx_shipment_posting.buyer_dimensions(contract), "settlement_document": f"sales:document:{document_id}",
    }


def supports_receipt_position(position, *, remaining_services=False):
    return position["status"] == "no_posted_receivable" or (
        position["status"] == "settled" and remaining_services
    ) or (
        position["status"] == "open" and len(position.get("open_accounts", ())) == 1
    )


async def resolve_command(session, org_id, document_id, data: ForeignInvoiceReceiptInput):
    source = await fx_bank_settlement_preview.statement_source(session, org_id, data.source_transaction_id)
    if bank_import._digest(bank_import.source_snapshot(source)) != data.source_digest:
        raise service.AccountingError("Строка выписки изменилась. Обновите список.")
    if source.direction != "receipt" or source.currency not in {"USD", "EUR"}:
        raise service.AccountingError("Выберите входящую строку USD или EUR.")

    invoice, contract = await fx_customer_advance.verified_invoice_basis(session, org_id, document_id)
    if (invoice["document_status"] == "paid" or not source.payer_unp or source.payer_unp != contract["buyer_unp"]
            or source.currency != invoice["currency"] or source.occurred_on.isoformat() < invoice["document_date"]):
        raise service.AccountingError("Плательщик, валюта или дата строки не соответствуют открытому счёту.")

    terms = await fx_bank_settlement_preview.receipt_terms(session, org_id, source)
    if not terms["rate"]:
        raise service.AccountingError("Нужен подтверждённый курс НБРБ на дату банковской операции.")
    mapping = terms["bank_mapping"]
    if mapping is None:
        raise service.AccountingError("Нет действующей привязки банковского счёта на дату операции.")
    policy = await session.scalar(select(Policy).where(
        Policy.organization_id == org_id, Policy.effective_from <= source.occurred_on,
    ).order_by(Policy.effective_from.desc(), Policy.id.desc()).limit(1))
    if policy is None or not policy.normative_verified or not policy.currency_revaluation:
        raise service.AccountingError("Нужна действующая утверждённая политика валютного учёта.")
    settings = CurrencyRevaluationPolicyInput.model_validate(policy.currency_revaluation)

    dimensions = receipt_dimensions(contract, document_id)
    position = (await trade_settlement_report.invoice_receivables(
        session, org_id, {document_id: source.currency}, source.occurred_on,
        exact_dimensions={document_id: dimensions},
    ))[document_id]
    remaining_services = False
    if position["status"] == "settled":
        state = await fx_customer_advance.service_advance_state(session, org_id, document_id, source.occurred_on)
        remaining_services = state is not None and Decimal(state["remaining"]) > 0
    if not supports_receipt_position(position, remaining_services=remaining_services):
        raise service.AccountingError("Сверьте задолженность по выбранному счёту перед автоматической оплатой.")
    if position["status"] in {"no_posted_receivable", "settled"}:
        account, dimensions, debt = settings.customer_advance_account, {}, Decimal("0.00")
        if not account:
            raise service.AccountingError("Укажите счёт аванса покупателя в валютной учётной политике.")
        allocation = {"advance_invoice_id": document_id}
    else:
        account, = position["open_accounts"]
        debt = Decimal(position["amount"])
        allocation = {"excess_advance_invoice_id": document_id} if source.amount > debt else {}

    toward_debt = min(source.amount, debt)
    split = {"invoice_id": document_id, "currency": source.currency,
             "debt": format(toward_debt, ".2f"), "advance": format(source.amount - toward_debt, ".2f"),
             "debt_after": format(debt - toward_debt, ".2f")}
    command = bank_import.BankImportInput(
        request_key=data.request_key, source_transaction_id=source.id, source_digest=data.source_digest,
        policy_id=policy.id, posting_date=source.occurred_on, rate=terms["rate"],
        bank_account=mapping["bank_account"], bank_dimensions=mapping["dimensions"],
        settlement_account=account, settlement_dimensions=dimensions,
        cash_activity="operating", explanation=EXPLANATION, **allocation,
    )
    return command, split


async def confirm(session, org_id, document_id, data: ForeignInvoiceReceiptConfirmInput, actor, event_bus):
    saved = await session.scalar(select(BankImportReceipt).where(
        BankImportReceipt.organization_id == org_id,
        BankImportReceipt.source_transaction_id == data.source_transaction_id,
    ).with_for_update())
    if saved is None:
        resolved, _ = await resolve_command(session, org_id, document_id, data)
        command = resolved.model_dump(mode="json")
    else:
        command = saved.command
        invoice_ref = command.get("settlement_dimensions", {}).get("settlement_document")
        advance_invoice = command.get("advance_invoice_id", command.get("excess_advance_invoice_id"))
        matches_invoice = (advance_invoice == document_id if advance_invoice is not None
                           else invoice_ref == f"sales:document:{document_id}")
        if (not matches_invoice or command.get("explanation") != EXPLANATION
                or saved.source_digest != data.source_digest or saved.request_key != data.request_key):
            raise service.AccountingError("Для этой строки уже сохранено другое подтверждение.")
    confirmed = bank_import.BankImportConfirmInput.model_validate({
        **command, "basis_digest": data.basis_digest, "digest": data.digest,
    })
    return await bank_import.confirm(session, org_id, confirmed, actor, event_bus)
