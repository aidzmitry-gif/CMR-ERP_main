"""Post one verified incoming statement line under the book's transaction."""

from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from sqlalchemy import select

from modules.accounting import (
    bank_account_mapping,
    bank_import,
    fx_bank_settlement_preview,
    fx_invoice_bank_receipt,
    service,
)
from modules.accounting.models import BankAccountMapping, BankImportReceipt, Entry, Policy
from modules.accounting.schemas import DocumentPostingPolicyInput

ACTOR = "system:fx-receipt-auto"


async def validate_setting(session, org_id, on, mapping_ids, *, currencies=("USD", "EUR")):
    if len(set(mapping_ids)) != len(mapping_ids):
        raise service.AccountingError("Банковская привязка указана повторно.")
    for mapping_id in mapping_ids:
        row = await bank_account_mapping.get_one(session, org_id, mapping_id)
        if row.currency not in currencies:
            raise service.AccountingError(f"Укажите действующие привязки банковских счетов {' или '.join(currencies)}.")
        resolved = await bank_account_mapping.resolve_fingerprint(
            session, org_id, provider=row.provider, external_account=row.external_account,
            currency=row.currency, on=on,
        )
        if resolved["mapping_id"] != mapping_id:
            raise service.AccountingError("Выберите действующую версию банковской привязки.")


async def at_attested_intake(session, org_id, row, source_digest, actor, event_bus):
    """The caller is the chief's statement intake, with binding and book already locked."""
    if row.direction != "receipt" or row.currency not in {"USD", "EUR"}:
        return None
    saved = await session.scalar(select(BankImportReceipt).where(
        BankImportReceipt.organization_id == org_id, BankImportReceipt.source_transaction_id == row.id,
    ).with_for_update())
    if saved is not None:
        entry = await session.get(Entry, saved.entry_id)
        if entry is None or entry.organization_id != org_id or entry.digest != saved.digest:
            raise service.AccountingError("Сохранённая банковская квитанция не совпадает с проводкой.")
        result = {"status": "posted", "entry_id": saved.entry_id, "automatic": saved.actor == ACTOR}
        if saved.actor == ACTOR:
            invoice = saved.command.get("advance_invoice_id") or saved.command.get("excess_advance_invoice_id")
            if invoice is None:
                reference = saved.command["settlement_dimensions"]["settlement_document"]
                invoice = int(reference.removeprefix("sales:document:"))
            result["invoice_id"] = invoice
        return result

    policy = await session.scalar(select(Policy).where(
        Policy.organization_id == org_id, Policy.effective_from <= row.occurred_on,
    ).order_by(Policy.effective_from.desc(), Policy.id.desc()).limit(1))
    if policy is None or not policy.normative_verified or not policy.document_posting:
        return None
    trusted = DocumentPostingPolicyInput.model_validate(policy.document_posting).trusted_fx_statement_mapping_ids
    if not trusted:
        return None
    mapped = await session.scalar(select(BankAccountMapping.id).where(
        BankAccountMapping.organization_id == org_id, BankAccountMapping.id.in_(trusted),
        BankAccountMapping.provider == row.source_provider, BankAccountMapping.external_account == row.account_code,
        BankAccountMapping.currency == row.currency, BankAccountMapping.valid_from <= row.occurred_on,
        (BankAccountMapping.valid_to.is_(None) | (BankAccountMapping.valid_to > row.occurred_on)),
    ).limit(1))
    if mapped is None:
        return None

    source_id = row.id
    try:
        async with session.begin_nested():
            receipt, invoice_id = await _post(session, org_id, row, source_digest, trusted, event_bus)
    except service.AccountingError as exc:
        details = {"status": "review", "reason": str(exc)}
    else:
        details = {"status": "posted", "entry_id": receipt.entry_id, "invoice_id": invoice_id, "automatic": True}
    service.audit(session, org_id, ACTOR, "fx_receipt_auto_result",
                  {"source_transaction_id": source_id, "source_digest": source_digest, "attested_by": actor, **details})
    return details


async def _post(session, org_id, row, source_digest, trusted, event_bus):
    from modules.sales.invoice_settlements import _scoped_invoice, foreign_receipt_matches

    source = await fx_bank_settlement_preview.statement_source(session, org_id, row.id)
    if bank_import._digest(bank_import.source_snapshot(source)) != source_digest:
        raise service.AccountingError("Строка выписки изменилась. Проверьте её перед проведением.")
    if not source.payer_unp:
        raise service.AccountingError("В выписке нет УНП плательщика.")
    matches = await foreign_receipt_matches(session, org_id, source, source_digest, exact_reference_only=True)
    mapping = matches["bank_terms"]["bank_mapping"]
    if mapping is None or mapping["mapping_id"] not in trusted:
        raise service.AccountingError("Банковская привязка изменилась. Проверьте строку выписки.")
    if matches["bank_terms"]["rate"] is None:
        raise service.AccountingError("Нет подтверждённого курса НБРБ на дату поступления.")
    invoice_id = matches["suggested_invoice_id"]
    if invoice_id is None:
        raise service.AccountingError("Выберите счёт вручную и проверьте остаток долга.")
    try:
        await _scoped_invoice(session, org_id, invoice_id, None)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        raise service.AccountingError("Исходный счёт изменился. Выберите его вручную.") from exc
    request = fx_invoice_bank_receipt.ForeignInvoiceReceiptInput(
        source_transaction_id=source.id, source_digest=source_digest,
        request_key=str(uuid5(NAMESPACE_URL, f"accounting:fx-statement:{org_id}:{source.ext_id}")),
    )
    command, _ = await fx_invoice_bank_receipt.resolve_command(session, org_id, invoice_id, request)
    plan = await bank_import.prepare(session, org_id, command)
    if not plan["confirmation_available"]:
        raise service.AccountingError("Проверьте учётную политику и основание для проводки.")
    confirmation = bank_import.BankImportConfirmInput.model_validate({
        **command.model_dump(mode="json"), "basis_digest": plan["basis_digest"], "digest": plan["digest"],
    })
    return await bank_import.confirm(session, org_id, confirmation, ACTOR, event_bus), invoice_id
