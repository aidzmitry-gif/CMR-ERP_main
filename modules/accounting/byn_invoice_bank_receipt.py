"""Settle a verified BYN bank receipt against one posted shipment position."""

import re
from datetime import date
from decimal import Decimal
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from pydantic import Field, ValidationError
from sqlalchemy import or_, select

from core.services.logistics import ExactInvoiceIdentity
from modules.accounting import (
    bank_account_mapping,
    bank_import,
    fx_bank_posting,
    fx_customer_advance,
    fx_invoice_bank_receipt,
    service,
    shipment_commands,
    trade_settlement_report,
)
from modules.accounting.models import (
    BankImportReceipt,
    Entry,
    Line,
    Period,
    Policy,
    ShipmentAccountingReceipt,
)
from modules.accounting.schemas import DocumentPostingPolicyInput, Input
from modules.sales import invoice_settlements
from modules.sales.access import scope_deals

SYSTEM_ACTOR = "system:byn-invoice-bank-receipt"


class AllocationCommand(Input):
    source_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    invoice_id: int = Field(gt=0, strict=True)
    basis_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


def _money(value):
    return format(value, ".2f")


def _source_key(source_id):
    return f"bank-byn-source:{source_id}"


_NUMBERED_INVOICE_REFERENCE = re.compile(
    r"(?<![\w-])(?:invoice|сч[её]т(?:а|у|ом|е)?)(?![\w-])[^;]*(?:[0-9№#]|\b(?:номер|no)\b)",
    re.IGNORECASE,
)


def _check_invoice_reference(source, invoice, *, required):
    purpose = source.purpose or ""
    if not required and not _NUMBERED_INVOICE_REFERENCE.search(purpose):
        return
    document_date = date.fromisoformat(invoice["document_date"]).strftime("%d.%m.%Y")
    if (not invoice_settlements.single_invoice_reference(purpose)
            or not invoice_settlements._mentions_receipt_invoice(
                purpose, invoice["number"], re.escape(document_date),
            )):
        raise service.AccountingError("Дата или номер счёта не совпадают с назначением платежа.")


async def _source(session, org, source_id):
    await service.lock_organization(session, org)
    source, snapshot, digest = await bank_import._source(session, org, source_id)
    if source.direction != "receipt" or not source.source_provider or not source.account_code:
        raise service.AccountingError("Для распределения нужна входящая строка выписки BYN.")
    saved = await session.scalar(select(BankImportReceipt).where(
        BankImportReceipt.organization_id == org, BankImportReceipt.source_transaction_id == source_id,
    ))
    return source, snapshot, digest, saved


async def _policy(session, org, on):
    return await session.scalar(select(Policy).where(Policy.organization_id == org, Policy.effective_from <= on)
                                .order_by(Policy.effective_from.desc(), Policy.id.desc()).limit(1))


async def _require_open_period(session, org, on):
    closed = await session.scalar(select(Period.id).where(
        Period.organization_id == org, Period.closed.is_(True), Period.month >= on.strftime("%Y-%m"),
    ).limit(1))
    if closed is not None:
        raise service.AccountingError("Дата платежа затрагивает закрытый период. Сверьте период.")


async def _settings(session, org, source):
    await _require_open_period(session, org, source.occurred_on)
    policy = await _policy(session, org, source.occurred_on)
    if policy is None or not policy.normative_verified or not policy.document_posting:
        raise service.AccountingError("Для поступления нужна утверждённая учётная политика.")
    settings = DocumentPostingPolicyInput.model_validate(policy.document_posting)
    rule = settings.bank.rules.get("buyer_receipt") if settings.bank else None
    if (rule is None or rule.direction != "receipt" or rule.cash_activity != "operating"
            or rule.settlement_account.split(".", 1)[0] != "62"):
        raise service.AccountingError("Настройте банковское правило поступления от покупателя.")
    try:
        mapping = await bank_account_mapping.resolve_fingerprint(
            session, org, provider=source.source_provider, external_account=source.account_code,
            currency="BYN", on=source.occurred_on,
        )
    except HTTPException as exc:
        if exc.status_code not in {409, 422}:
            raise
        raise service.AccountingError("Проверьте привязку своего банковского счёта BYN.") from exc
    return policy, settings, mapping, rule


async def _shipment_debits(session, core, org, invoice, on, entries):
    prefix = f"wms:physical-shipment:{org}:"
    if any(entry.operation != "inventory_sale" or not entry.rule_version.startswith("shipment-sale-v1:")
           or not entry.source.startswith(prefix) or entry.correction_of for entry in entries):
        raise service.AccountingError("Долг содержит проводки без подтверждённой отгрузки по этому счёту.")
    sources = {entry.source.split(":part:", 1)[0] for entry in entries}
    receipts = (await session.scalars(select(ShipmentAccountingReceipt).where(
        ShipmentAccountingReceipt.organization_id == org, ShipmentAccountingReceipt.source.in_(sources),
    ).order_by(ShipmentAccountingReceipt.id))).all()
    read_acts = getattr(getattr(core.services, "wms_reservations", None), "delivery_issue_acts", None)
    if not entries or len(receipts) != len(sources) or not callable(read_acts):
        raise service.AccountingError("Сначала нужна проведённая отгрузка по этому счёту.")

    exact = ExactInvoiceIdentity(organization_id=org, document_id=invoice.id, expected_version=invoice.version,
                                 expected_content_sha256=invoice.content_sha256)
    try:
        by_act = {}
        page_ids = set()
        for receipt in receipts:
            proof = await shipment_commands.verify_saved(session, receipt)
            act = proof.snapshot["act"]
            snapshot = act["snapshot"]
            if (snapshot["source_key"] != proof.source.removeprefix(prefix)
                    or (snapshot["organization_id"], snapshot["document_id"], snapshot["document_version"],
                        snapshot["content_sha256"]) != (org, invoice.id, invoice.version, invoice.content_sha256)
                    or act["act_id"] in by_act):
                raise ValueError("Shipment invoice identity")
            by_act[act["act_id"]] = proof.act_digest
            page_ids.update(page["entry_id"] for page in proof.snapshot["pages"])
        verified = await read_acts(session, exact, list(by_act), issued_through=on)
        if (by_act != {act["act_id"]: act["digest"] for act in verified}
                or any(entry.id not in page_ids for entry in entries)):
            raise ValueError("Shipment evidence differs from journal")
    except (HTTPException, ValidationError, KeyError, ValueError, TypeError) as exc:
        raise service.AccountingError("Сверьте исходную отгрузку и её проводки.") from exc
    if await session.scalar(select(Entry.id).where(Entry.correction_of.in_(page_ids)).limit(1)) is not None:
        raise service.AccountingError("У проводки отгрузки есть исправление. Нужна сверка.")
    return sorted(by_act)


async def _saved_bank_fact(session, core, user, org, source, saved):
    entry = await session.get(Entry, saved.entry_id, populate_existing=True)
    if entry is None or entry.organization_id != org:
        raise service.AccountingError("Проводка выписки недоступна в этом юрлице.")
    await fx_bank_posting.authenticated_receipt(session, entry, rule="bank-byn-v1", ignore_queue_state=True)
    try:
        fact = await core.services.accounting.bank_settlement(session, org, user, entry.id)
    except HTTPException as exc:
        if exc.status_code not in {404, 409}:
            raise
        raise service.AccountingError("Нужна подтверждённая банковская проводка без исправлений.") from exc
    if (fact["direction"] != "receipt" or fact["settlement_category"] != "asset"
            or Decimal(fact["amount"]) != source.amount or fact["statement_reference"] != source.ext_id):
        raise service.AccountingError("Проводка не совпадает с исходным поступлением.")
    return entry, fact


async def _quote(session, core, user, org, source, digest, saved, invoice_id, settings, *,
                 access=None, exact_reference=False):
    doc = await invoice_settlements.invoice(session, org, invoice_id, access)
    invoice, contract = await fx_customer_advance.verified_invoice_basis(session, org, invoice_id)
    if (doc.status not in {"issued", "posted"} or doc.superseded_by_id is not None
            or invoice["currency"] != "BYN" or invoice["document_date"] > source.occurred_on.isoformat()
            or not source.payer_unp or contract["buyer_unp"] != source.payer_unp):
        raise service.AccountingError("Счёт, дата или УНП покупателя не совпадают с выпиской.")
    _check_invoice_reference(source, invoice, required=exact_reference)
    if source.payment_id is not None or source.allocation_id is not None:
        raise service.AccountingError("Строка уже связана с оплатой. Нужна сверка.")
    policy, _, mapping, rule = settings
    dimensions = fx_invoice_bank_receipt.receipt_dimensions(contract, invoice_id)
    posted_entry = None
    if saved is not None:
        posted_entry, fact = await _saved_bank_fact(session, core, user, org, source, saved)
        if (fact["settlement_dimensions"] != dimensions or fact["settlement_account"] != rule.settlement_account
                or posted_entry.posting_date != source.occurred_on or saved.bank_account != mapping["bank_account"]):
            raise service.AccountingError("Существующая проводка уже указывает другую позицию или дату.")
        if await session.scalar(select(invoice_settlements.InvoiceSettlement.id).where(
            invoice_settlements.InvoiceSettlement.organization_id == org,
            invoice_settlements.InvoiceSettlement.bank_entry_id == saved.entry_id,
        ).limit(1)) is not None:
            raise service.AccountingError("У проводки уже есть распределение. Сверьте его в счёте.")

    position = await trade_settlement_report.invoice_receivable(
        session, org, invoice_id, "BYN", source.occurred_on, include_evidence=True, expected_dimensions=dimensions,
    )
    if position["status"] not in {"open", "settled"}:
        raise service.AccountingError("По счёту нет подтверждённого долга за отгрузку.")
    scoped = (Entry.organization_id == org, Line.dimensions["settlement_document"].as_string() == dimensions["settlement_document"],
              or_(Line.account_code == "62", Line.account_code.startswith("62.")))
    rows = (await session.execute(select(Entry, Line).join(Line, Line.entry_id == Entry.id).where(*scoped)
                                 .order_by(Entry.id, Line.id))).all()
    dated_rows = [(entry, line) for entry, line in rows if entry.posting_date <= source.occurred_on]
    if posted_entry is None and len(dated_rows) != len(rows):
        raise service.AccountingError("По счёту есть более поздняя проводка. Сверьте остаток перед распределением.")
    rows = dated_rows
    if (set(position["open_accounts"]) - {rule.settlement_account}
            or any(line.account_code != rule.settlement_account for _, line in rows)):
        raise service.AccountingError("Долг относится к нескольким или другим счетам учёта. Нужна сверка.")
    acts = await _shipment_debits(session, core, org, doc, source.occurred_on,
                                 [entry for entry, line in rows if line.side == "debit"])
    before = Decimal(position["amount"])
    if posted_entry is not None:
        # The day-end debt may include other movements recorded after this receipt.
        later_net = sum((
            line.amount if line.side == "debit" else -line.amount
            for entry, line in rows
            if entry.posting_date == posted_entry.posting_date and entry.id > posted_entry.id
        ), Decimal(0))
        before += source.amount - later_net
    if before <= 0 or before < source.amount:
        raise service.AccountingError(f"Поступление {_money(source.amount)} BYN превышает долг {_money(before)} BYN.")
    quote = {
        "organization_id": org, "source_transaction_id": source.id,
        "invoice_id": invoice_id, "invoice_number": invoice["number"], "invoice_date": invoice["document_date"],
        "invoice_version": doc.version, "source_digest": digest, "entry_id": saved.entry_id if saved else None,
        "debt_before": _money(before), "amount": _money(source.amount), "debt_after": _money(before - source.amount),
        "bank_account": mapping["bank_account"], "settlement_account": rule.settlement_account, "shipment_ids": acts,
    }
    quote["basis_digest"] = bank_import._digest({
        **quote, "org": org, "invoice_hash": doc.content_sha256, "ledger": position["ledger_sha256"],
        "dimensions": dimensions, "mapping": mapping, "policy": policy.id,
    })
    return doc, dimensions, quote


async def _replay(session, core, user, org, source, saved, *, access=None, source_digest):
    row = await session.scalar(select(invoice_settlements.InvoiceSettlement).where(
        invoice_settlements.InvoiceSettlement.organization_id == org,
        invoice_settlements.InvoiceSettlement.source_key == _source_key(source.id),
    ))
    if row is None:
        if saved is None:
            return None
        return await _legacy_allocation(session, core, user, org, source, saved, access, source_digest)
    if access is not None:
        await invoice_settlements.invoice(session, org, row.document_id, access)
    quote = row.snapshot.get("statement_allocation")
    if (saved is None or row.bank_entry_id != saved.entry_id or not isinstance(quote, dict)
            or row.document_id != quote.get("invoice_id") or row.amount != source.amount
            or row.direction != "receipt" or quote.get("entry_id") != saved.entry_id
            or quote.get("source_digest") != source_digest):
        raise service.AccountingError("Сохранённое распределение расходится с выпиской.")
    await _saved_bank_fact(session, core, user, org, source, saved)
    return {**quote, "status": "allocated", "settlement_id": row.id, "automatic": row.actor == SYSTEM_ACTOR}


async def _legacy_allocation(session, core, user, org, source, saved, access, source_digest):
    rows = (await session.scalars(select(invoice_settlements.InvoiceSettlement).where(
        invoice_settlements.InvoiceSettlement.organization_id == org,
        invoice_settlements.InvoiceSettlement.bank_entry_id == saved.entry_id,
    ).limit(2))).all()
    if not rows:
        return None
    if len(rows) != 1 or rows[0].direction != "receipt" or rows[0].amount != source.amount:
        raise service.AccountingError("Проводка распределена частично или по нескольким записям. Нужна сверка.")
    row = rows[0]
    doc = await invoice_settlements.invoice(session, org, row.document_id, access)
    _, fact = await _saved_bank_fact(session, core, user, org, source, saved)
    original = row.snapshot.get("invoice", {})
    if (fact != row.snapshot.get("bank")
            or fact["settlement_dimensions"].get("settlement_document") != f"sales:document:{doc.id}"
            or original.get("content_sha256") != doc.content_sha256 or original.get("version") != doc.version):
        raise service.AccountingError("Сохранённое распределение расходится с выпиской или исходным счётом.")
    return {
        "status": "allocated", "organization_id": org, "source_transaction_id": source.id,
        "source_digest": source_digest, "basis_digest": None, "invoice_id": doc.id, "invoice_number": doc.number,
        "invoice_date": doc.snapshot_json.get("document_date"), "invoice_version": doc.version,
        "entry_id": saved.entry_id, "settlement_id": row.id, "automatic": False,
        "debt_before": None, "debt_after": None, "amount": _money(row.amount), "bank_account": saved.bank_account,
        "settlement_account": fact["settlement_account"],
    }


async def _write(session, core, user, org, actor, source, digest, saved, settings, doc, dimensions, quote):
    if saved is None:
        policy, _, mapping, rule = settings
        command = bank_import.BankImportInput(
            request_key=str(uuid5(NAMESPACE_URL, f"byn-invoice-bank:{org}:{source.ext_id}:{doc.id}:{doc.version}")),
            source_transaction_id=source.id, source_digest=digest, policy_id=policy.id,
            bank_account=mapping["bank_account"], bank_dimensions=mapping["dimensions"],
            settlement_account=rule.settlement_account, settlement_dimensions=dimensions,
            posting_date=source.occurred_on, cash_activity=rule.cash_activity,
            explanation=f"Оплата по выписке по счёту {doc.number}.",
        )
        preview = await bank_import.prepare(session, org, command)
        if not preview["confirmation_available"]:
            raise service.AccountingError("Проверьте учётную политику и данные выписки.")
        checked = bank_import.BankImportConfirmInput(**command.model_dump(), basis_digest=preview["basis_digest"],
                                                      digest=preview["digest"])
        saved = await bank_import.confirm(session, org, checked, actor, core.services.event_bus)
    quote = {**quote, "entry_id": saved.entry_id}
    result = await invoice_settlements.record_allocation(
        session, org, doc, invoice_settlements.AllocationInput(
            source_key=_source_key(source.id), bank_entry_id=saved.entry_id, amount=source.amount,
            evidence=f"Строка банковской выписки № {source.id}",
        ), actor, core.services.accounting, user, statement_allocation=quote,
    )
    return {**quote, "status": "allocated", "settlement_id": result["id"], "automatic": actor == SYSTEM_ACTOR}


async def options(session, core, user, org, source_id, *, access=None, after_id=0):
    source, snapshot, digest, saved = await _source(session, org, source_id)
    result = {"organization_id": org, "source": snapshot, "source_digest": digest, "options": [], "next_after_id": None}
    try:
        replay = await _replay(session, core, user, org, source, saved, access=access, source_digest=digest)
        if replay is not None:
            return {**result, "allocation": replay, "status": "allocated"}
        if not source.payer_unp:
            raise service.AccountingError("В выписке нет УНП плательщика. Сверьте первичный банковский документ.")
        settings = await _settings(session, org, source)
        query = invoice_settlements.receipt_invoice_query(org, source, after_id)
        if access is not None:
            query = scope_deals(query, access)
        if _NUMBERED_INVOICE_REFERENCE.search(source.purpose or ""):
            ids = await invoice_settlements.exact_receipt_invoice_ids(session, query, source.purpose)
            if not ids:
                raise service.AccountingError("Счёт из назначения платежа не найден. Нужна сверка выписки.")
            query = query.where(invoice_settlements.DealDocument.id.in_(ids))
        if saved is not None:
            _, fact = await _saved_bank_fact(session, core, user, org, source, saved)
            reference = fact["settlement_dimensions"].get("settlement_document", "")
            invoice_id = reference.removeprefix("sales:document:")
            if reference == invoice_id or not invoice_id.isascii() or not invoice_id.isdecimal() or len(invoice_id) > 10:
                raise service.AccountingError("К проводке не привязан один исходный счёт. Нужна сверка.")
            query = query.where(invoice_settlements.DealDocument.id == int(invoice_id))
        candidates = (await session.scalars(query.order_by(invoice_settlements.DealDocument.id).limit(31))).all()
        result["next_after_id"] = candidates[29] if len(candidates) == 31 else None
        reasons = []
        for invoice_id in candidates[:30]:
            try:
                _, _, quote = await _quote(
                    session, core, user, org, source, digest, saved, invoice_id, settings, access=access,
                )
                result["options"].append(quote)
            except service.AccountingError as exc:
                reasons.append(str(exc))
            except HTTPException as exc:
                if exc.status_code not in {404, 409}:
                    raise
        if not result["options"] and result["next_after_id"] is None:
            raise service.AccountingError(reasons[0] if reasons and len(set(reasons)) == 1 else
                                          "У плательщика нет подходящего открытого долга по отгрузке.")
    except service.AccountingError as exc:
        return {**result, "status": "review", "reason": str(exc)}
    return {**result, "status": "posted" if saved is not None else "choose_invoice"}


async def confirm(session, core, user, org, source_id, actor, data, *, access=None):
    source, _, digest, saved = await _source(session, org, source_id)
    replay = await _replay(session, core, user, org, source, saved, access=access, source_digest=digest)
    if replay is not None:
        if any(replay[key] != getattr(data, key) for key in ("invoice_id", "source_digest", "basis_digest")):
            raise service.AccountingError("Строка уже распределена по другой версии расчёта.")
        return replay
    if digest != data.source_digest:
        raise service.AccountingError("Исходная строка изменилась. Обновите расчёт.")
    settings = await _settings(session, org, source)
    doc, dimensions, quote = await _quote(
        session, core, user, org, source, digest, saved, data.invoice_id, settings, access=access,
    )
    if quote["basis_digest"] != data.basis_digest:
        raise service.AccountingError("Долг или реквизиты изменились. Обновите расчёт.")
    return await _write(session, core, user, org, actor, source, digest, saved, settings, doc, dimensions, quote)


async def at_attested_intake(session, core, user, org, source_id, actor):
    source, _, digest, saved = await _source(session, org, source_id)
    try:
        replay = await _replay(session, core, user, org, source, saved, source_digest=digest)
    except service.AccountingError:
        return {"status": "review"}
    if replay is not None or saved is not None:
        return _import_outcome(replay) if replay is not None else None
    policy = await _policy(session, org, source.occurred_on)
    if policy is None or not policy.normative_verified or not policy.document_posting:
        return None
    trusted = DocumentPostingPolicyInput.model_validate(policy.document_posting).trusted_byn_statement_mapping_ids
    if not trusted:
        return None
    try:
        settings = await _settings(session, org, source)
        if settings[2]["mapping_id"] not in trusted:
            return None
        if not source.payer_unp:
            raise service.AccountingError("В выписке нет УНП плательщика. Нужна сверка.")
        ids = await invoice_settlements.exact_receipt_invoice_ids(
            session, invoice_settlements.receipt_invoice_query(org, source), source.purpose or "",
        )
        if len(ids) != 1:
            raise service.AccountingError("Не удалось определить один счёт по назначению. Выберите счёт.")
        async with session.begin_nested():
            doc, dimensions, quote = await _quote(
                session, core, user, org, source, digest, None, ids[0], settings, exact_reference=True,
            )
            result = await _write(session, core, user, org, SYSTEM_ACTOR, source, digest, None, settings,
                                  doc, dimensions, quote)
    except (service.AccountingError, HTTPException) as exc:
        if isinstance(exc, HTTPException) and exc.status_code not in {404, 409, 422}:
            raise
        result = {"status": "review", "reason": str(exc.detail) if isinstance(exc, HTTPException) else str(exc)}
    service.audit(session, org, SYSTEM_ACTOR, "byn_invoice_bank_result",
                  {"source_transaction_id": source_id, "attested_by": actor, **result})
    return _import_outcome(result)


def _import_outcome(result):
    # The import response is book-scoped. Exact invoice details require the separate CRM-scoped read.
    return {key: result[key] for key in ("status", "entry_id", "automatic") if key in result}
