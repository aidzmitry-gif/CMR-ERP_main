"""Bind an imported BYN payment to a verified goods-return liability."""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal

from sqlalchemy import select, text

from modules.accounting import service
from modules.accounting.documents import BankDocument, bank_settlement_fact
from modules.accounting.models import BankImportReceipt, Entry, Line, ShipmentAccountingReceipt

SALE_DOCUMENT_PREFIX = "sales:document:"


def _invoice_id(reference: str) -> int | None:
    value = reference.removeprefix(SALE_DOCUMENT_PREFIX)
    if (value != reference and value.isascii() and value.isdecimal() and len(value) <= 10
            and 0 < int(value) <= 2_147_483_647):
        return int(value)
    return None


async def _allocated_invoice_refunds(session, org_id, invoice_id):
    from sqlalchemy.orm import aliased

    from modules.sales.invoice_settlements import InvoiceSettlement

    incoming = aliased(InvoiceSettlement)
    return (await session.execute(select(InvoiceSettlement.bank_entry_id, incoming.bank_entry_id,
                                        InvoiceSettlement.amount)
        .join(incoming, incoming.id == InvoiceSettlement.refund_of).where(
            InvoiceSettlement.organization_id == org_id, InvoiceSettlement.document_id == invoice_id,
            incoming.organization_id == org_id, incoming.document_id == invoice_id,
            InvoiceSettlement.direction == "refund", incoming.direction == "receipt",
        ))).all()


async def _bank_funding(session, org_id, amount, operation_date: date, posting_date: date, position, used):
    reference = Line.dimensions["settlement_document"].as_string()
    rows = (await session.execute(select(Entry, Line).join(Line, Line.entry_id == Entry.id).where(
        Entry.organization_id == org_id,
        Entry.id.in_(select(Line.entry_id).where(reference == position["settlement_document"])),
        Entry.operation == "bank_settlement",
    ).order_by(Entry.operation_date, Entry.id, Line.id))).all()
    grouped = {}
    for entry, line in rows:
        grouped.setdefault(entry.id, (entry, []))[1].append(line)
    corrected = set((await session.scalars(select(Entry.correction_of).where(
        Entry.organization_id == org_id, Entry.correction_of.in_(grouped),
    ))).all()) if grouped else set()
    receipts = []
    prior_refunds = {}
    for entry, lines in grouped.values():
        fact = bank_settlement_fact(entry, lines)
        if (fact is None or entry.id in corrected or fact["settlement_account"] != position["account"]
                or fact["settlement_category"] != "asset"
                or any(fact["settlement_dimensions"].get(key) != position[key]
                       for key in ("counterparty", "contract", "settlement_document"))):
            raise service.AccountingError("Проверьте банковские проводки по исходному счёту покупателя.")
        if fact["direction"] == "refund":
            prior_refunds[entry.id] = Decimal(fact["amount"])
        elif entry.operation_date <= operation_date and entry.posting_date <= posting_date:
            receipts.append(fact)
    invoice_id = _invoice_id(position["settlement_document"])
    for outgoing, incoming, allocated in await _allocated_invoice_refunds(session, org_id, invoice_id):
        if outgoing not in prior_refunds or prior_refunds[outgoing] < allocated:
            raise service.AccountingError("Распределённый возврат не совпадает с исходной выпиской.")
        prior_refunds[outgoing] -= allocated
        used[incoming] = used.get(incoming, Decimal("0")) + allocated
    if any(prior_refunds.values()):
        raise service.AccountingError("Распределите ранее проведённый возврат по исходным оплатам.")
    balances = []
    for fact in receipts:
        received = Decimal(fact["amount"])
        used_amount = used.pop(fact["entry_id"], Decimal("0"))
        if used_amount > received:
            raise service.AccountingError("Ранее возвращённая сумма превышает оплату исходного счёта.")
        balances.append((fact, received - used_amount))
    if used:
        raise service.AccountingError("Ранее связанные оплаты необходимо сверить с исходным счётом.")
    remaining = amount
    funding = []
    for fact, balance in balances:
        allocated = min(balance, remaining)
        if allocated > 0:
            funding.append({"entry_id": fact["entry_id"], "digest": fact["digest"],
                            "statement_reference": fact["statement_reference"], "amount_byn": format(allocated, ".2f")})
            remaining -= allocated
    if remaining:
        raise service.AccountingError("Подтверждённых оплат по исходному счёту недостаточно для выплаты.")
    return funding


async def _invoice_payouts(session, org_id, invoice_id):
    return (await session.execute(select(BankImportReceipt, Entry).join(Entry, Entry.id == BankImportReceipt.entry_id).where(
        BankImportReceipt.organization_id == org_id,
        BankImportReceipt.snapshot["return_payout"]["invoice_id"].as_integer() == invoice_id,
    ))).all()


async def _prior_payouts(session, org_id, invoice_id, *, credit_reference=None, document=None, currency="BYN"):
    rows = await _invoice_payouts(session, org_id, invoice_id)
    corrected = set((await session.scalars(select(Entry.correction_of).where(
        Entry.organization_id == org_id, Entry.correction_of.in_([entry.id for _, entry in rows]),
    ))).all()) if rows else set()
    used = defaultdict(Decimal)
    paid = Decimal("0")
    paid_entries = set()
    amount_key = "amount_byn" if currency == "BYN" else "amount_original"
    for receipt, entry in rows:
        payout = receipt.snapshot["return_payout"]
        funding = payout["funding"]
        if (entry.organization_id != org_id or entry.source != receipt.source or entry.digest != receipt.digest
                or entry.operation != "bank_settlement" or entry.id in corrected or entry.correction_of
                or payout.get("currency", "BYN") != currency
                or sum(Decimal(item[amount_key]) for item in funding) != receipt.amount):
            raise service.AccountingError("Проверьте ранее проведённые выплаты по исходному счёту.")
        for item in funding:
            used[item["entry_id"]] += Decimal(item[amount_key])
        if payout["settlement_document"] == credit_reference:
            if document and (entry.operation_date > document.operation_date or entry.posting_date > document.posting_date):
                raise service.AccountingError("По этому возврату уже проведена более поздняя выплата.")
            paid += receipt.amount
            paid_entries.add(entry.id)
    return paid, paid_entries, used


async def used_payment_amount(session, org_id, invoice_id, payment_entry_id) -> Decimal:
    _, _, used = await _prior_payouts(session, org_id, invoice_id)
    return used.get(payment_entry_id, Decimal("0"))


async def invoice_return_summary(session, org_id, invoice_id, version, acts, as_of):
    """Read only BYN goods-return obligations and their verified bank payouts."""
    from modules.accounting.fx_bank_posting import authenticated_receipt
    from modules.accounting.shipment_return_posting import (
        ShipmentReturnAccountingReceipt,
        _saved_record,
    )

    if not acts:
        return None
    if session.get_bind().dialect.name != "postgresql" or not await session.scalar(text(
        "SELECT to_regclass('accounting.shipment_return_accounting_receipt') IS NOT NULL"
    )):
        return None
    by_source = {act["source_key"]: act["act_id"] for act in acts}
    rows = (await session.execute(select(ShipmentReturnAccountingReceipt, ShipmentAccountingReceipt)
        .join(ShipmentAccountingReceipt, ShipmentAccountingReceipt.id == ShipmentReturnAccountingReceipt.shipment_receipt_id)
        .where(ShipmentReturnAccountingReceipt.organization_id == org_id,
               ShipmentReturnAccountingReceipt.source_key.in_(by_source),
               ShipmentReturnAccountingReceipt.posting_date <= as_of))).all()
    credits = {}
    known_entries = {}
    return_entries = set()
    sources = []
    try:
        for receipt, shipment in rows:
            act = shipment.snapshot["act"]["snapshot"]
            if (shipment.organization_id != org_id or shipment.act_digest != receipt.act_digest
                    or shipment.source != f"wms:physical-shipment:{org_id}:{receipt.source_key}"
                    or (act["organization_id"], act["document_id"], act["document_version"], act["source_key"])
                    != (org_id, invoice_id, version, receipt.source_key)):
                raise ValueError("Return linked to a different shipment")
            saved = await _saved_record(session, receipt)
            return_entries.update(saved["posting_entry_ids"])
            credit = saved.get("return_credit")
            if credit is None:
                receivable = saved["receivable"]
                if (receivable["settlement_document"] != f"{SALE_DOCUMENT_PREFIX}{invoice_id}"
                        or Decimal(receivable["amount_byn"]) - Decimal(receivable["after_posting_byn"])
                        != Decimal(saved["totals"]["gross_byn"])):
                    raise ValueError("Return offset does not match the posted invoice debt")
                continue
            reference = credit["dimensions"]["settlement_document"]
            if (credit["invoice_id"], credit["invoice_version"]) != (invoice_id, version) or reference in credits:
                raise ValueError("Return linked to a different invoice version")
            credits[reference] = (receipt, Decimal(credit["amount_byn"]))
            known_entries[reference] = set(saved["posting_entry_ids"])

        paid_by_credit = defaultdict(Decimal)
        for bank, entry in await _invoice_payouts(session, org_id, invoice_id):
            payout = bank.snapshot["return_payout"]
            if payout["invoice_version"] != version or entry.posting_date > as_of:
                continue
            reference = payout["settlement_document"]
            receipt, credit_amount = credits[reference]
            if (payout.get("currency", "BYN") != "BYN" or payout["return_receipt_id"] != receipt.id
                    or payout["return_digest"] != receipt.digest or bank.amount <= 0
                    or Decimal(payout["amount_byn"]) != bank.amount or entry.correction_of):
                raise ValueError("Payout linked to a different return")
            bank = await authenticated_receipt(session, entry, rule="bank-byn-v1")
            paid_by_credit[reference] += bank.amount
            if paid_by_credit[reference] > credit_amount:
                raise ValueError("Payout exceeds the return obligation")
            known_entries[reference].add(entry.id)
            sources.append({"entry_id": entry.id, "act_id": by_source[receipt.source_key]})

        if not return_entries:
            return None
        if credits:
            reference = Line.dimensions["settlement_document"].as_string()
            ledger = await session.execute(select(reference, Entry.id).join(Entry, Entry.id == Line.entry_id).where(
                Entry.organization_id == org_id, Entry.posting_date <= as_of, reference.in_(credits),
            ))
            if any(entry_id not in known_entries[key] for key, entry_id in ledger):
                raise ValueError("Unverified ledger movement on a return")
        entry_ids = return_entries.union(*known_entries.values())
        correction = await session.scalar(select(Entry.id).where(
            Entry.organization_id == org_id, Entry.correction_of.in_(entry_ids), Entry.posting_date <= as_of,
        ).limit(1))
        if correction is not None:
            raise ValueError("Corrected return or payout requires reconciliation")
        paid = sum(paid_by_credit.values(), Decimal("0"))
        total = sum((amount for _, amount in credits.values()), Decimal("0"))
        return {"status": "confirmed", "due": format(total - paid, ".2f"), "paid": format(paid, ".2f"),
                "sources": sorted(sources, key=lambda source: source["entry_id"])}
    except (service.AccountingError, ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
        return {"status": "reconciliation_required"}


async def check_original_invoice_refund(session, org_id, posting, accounts) -> None:
    if not any(line.side == "credit" and accounts[line.account].cash for line in posting.lines):
        return
    for line in posting.lines:
        reference = line.dimensions.get("settlement_document", "")
        invoice_id = _invoice_id(reference)
        if line.side != "debit" or invoice_id is None:
            continue
        _, _, used = await _prior_payouts(session, org_id, invoice_id)
        if not used:
            continue
        if (posting.operation != "bank_settlement" or posting.rule_version != "bank-byn-v1"
                or posting.opening or posting.correction_of or len(posting.lines) != 2
                or any(item.currency != "BYN" for item in posting.lines)
                or accounts[line.account].cash or accounts[line.account].category != "asset"):
            raise service.AccountingError("Денежный возврат по исходному счёту проведите через банковские расчёты.")
        position = {key: line.dimensions.get(key) for key in ("counterparty", "contract", "settlement_document")}
        position["account"] = line.account
        await _bank_funding(session, org_id, line.amount, posting.operation_date, posting.posting_date, position, used)


async def check_bank_correction(session, org_id, entry_id) -> None:
    direct = await session.scalar(select(BankImportReceipt.entry_id).where(
        BankImportReceipt.organization_id == org_id, BankImportReceipt.entry_id == entry_id,
        BankImportReceipt.snapshot["return_payout"]["invoice_id"].as_integer().is_not(None),
    ))
    if direct is not None:
        raise service.AccountingError("Исправление выплаты по возврату требует отдельной сверки и сторно.")
    references = (await session.scalars(select(Line.dimensions["settlement_document"].as_string()).where(
        Line.entry_id == entry_id, Line.side == "credit", Line.cash.is_(False),
    ))).all()
    for reference in references:
        invoice_id = _invoice_id(reference or "")
        if invoice_id is None:
            continue
        _, _, used = await _prior_payouts(session, org_id, invoice_id)
        if entry_id in used:
            raise service.AccountingError("На исходную оплату опирается подтверждённый возврат покупателю.")


def _verify_recipient(row, credit, source) -> None:
    buyer_unps = {line["dimensions"]["counterparty_unp"].strip()
                  for page in row.snapshot["pages"] for line in page["posting"]["lines"]
                  if line["account"] == credit["account"] and line["dimensions"].get("counterparty_unp", "").strip()}
    statement_unp = (source.get("payer_unp") or "").strip()
    if buyer_unps and statement_unp:
        matches = buyer_unps == {statement_unp}
    else:
        name = " ".join((source.get("payer_name") or "").casefold().split())
        matches = bool(name) and name == " ".join(credit["dimensions"]["counterparty"].casefold().split())
    if not matches:
        raise service.AccountingError("Получатель в банковской выписке не совпадает с покупателем по возврату.")


async def _return_receipt(session, org_id, reference, direction):
    from modules.accounting.shipment_return_posting import (
        ShipmentReturnAccountingReceipt,
        _saved_record,
    )

    invoice, separator, quality = reference.removeprefix(service.RETURN_CREDIT_PREFIX).partition(":")
    if (not separator or not (invoice.isascii() and invoice.isdecimal() and quality.isascii() and quality.isdecimal())
            or len(invoice) > 10 or len(quality) > 10 or not 0 < int(quality) <= 2_147_483_647
            or direction != "payment"):
        raise service.AccountingError("Укажите точное обязательство для расходной строки банковской выписки.")
    row = await session.scalar(select(ShipmentReturnAccountingReceipt).where(
        ShipmentReturnAccountingReceipt.organization_id == org_id,
        ShipmentReturnAccountingReceipt.quality_decision_id == int(quality),
    ).with_for_update())
    if row is None:
        raise service.AccountingError("Подтверждённый возврат покупателя не найден.")
    return row, await _saved_record(session, row)


async def prepare(session, org_id, document: BankDocument, source: dict) -> dict:
    """Called by bank import under the organization lock before ledger posting."""
    reference = document.settlement_dimensions["settlement_document"]
    row, saved = await _return_receipt(session, org_id, reference, document.direction)
    credit = saved.get("return_credit")
    if (not credit or credit["account"] != document.settlement_account
            or credit["dimensions"]["settlement_document"] != reference
            or any(document.settlement_dimensions.get(key) != credit["dimensions"][key]
                   for key in ("counterparty", "contract"))
            or any(key in document.settlement_dimensions and document.settlement_dimensions[key] != value
                   for key, value in credit["dimensions"].items())
            or row.operation_date > document.operation_date or row.posting_date > document.posting_date):
        raise service.AccountingError("Строка выписки не совпадает с покупателем, договором и датами возврата.")
    _verify_recipient(row, credit, source)
    paid, paid_entries, used = await _prior_payouts(session, org_id, credit["invoice_id"],
                                                   credit_reference=reference, document=document)
    known_entries = paid_entries | set(saved["posting_entry_ids"])
    extra = await session.scalar(select(Line.id).join(Entry, Line.entry_id == Entry.id).where(
        Entry.organization_id == org_id, Line.dimensions["settlement_document"].as_string() == reference,
        Entry.id.not_in(known_entries),
    ).limit(1))
    if extra is not None:
        raise service.AccountingError("Проверьте сторонние проводки по обязательству перед покупателем.")
    balance = Decimal(credit["amount_byn"]) - paid
    if document.amount > balance:
        raise service.AccountingError("Сумма выплаты превышает остаток к возврату покупателю.")
    funding = await _bank_funding(session, org_id, document.amount, document.operation_date,
                                  document.posting_date, saved["receivable"], used)
    return {
        "return_receipt_id": row.id, "return_digest": row.digest,
        "invoice_id": credit["invoice_id"], "invoice_version": credit["invoice_version"],
        "settlement_document": reference, "amount_byn": format(document.amount, ".2f"),
        "before_byn": format(balance, ".2f"), "after_byn": format(balance - document.amount, ".2f"),
        "funding": funding,
    }


async def _foreign_funding(session, org_id, row, saved, credit, on, amount, used):
    from modules.accounting import fx_bank_posting, fx_return_settlement, shipment_commands

    origin = await session.get(ShipmentAccountingReceipt, row.shipment_receipt_id)
    if origin is None or origin.organization_id != org_id or origin.command.get("format") != "fx-shipment-v1":
        raise service.AccountingError("Исходная валютная отгрузка отсутствует в журнале.")
    await shipment_commands.verify_saved(session, origin)
    valuation = origin.snapshot["fx_basis"]["valuation"]
    currency = credit["currency"]
    if (valuation["invoice_id"] != credit["invoice_id"] or valuation["invoice_version"] != credit["invoice_version"]
            or valuation["currency"] != currency):
        raise service.AccountingError("Счёт в квитанции отгрузки не совпадает с обязательством по возврату.")

    dimensions = {key: value for key, value in credit["dimensions"].items()
                  if key not in {"original_settlement_document", "original_invoice_version"}}
    dimensions["settlement_document"] = credit["dimensions"]["original_settlement_document"]
    invoice_entries = await fx_return_settlement._invoice_entries(
        session, org_id, saved["receivable"]["account"], dimensions, currency, on,
    )
    direct_ids = {entry.id for entry, _ in invoice_entries if entry.rule_version == service.FOREIGN_BANK_RULE}
    receipts = [await session.get(BankImportReceipt, entry_id) for entry_id in direct_ids]
    for advance in valuation["advance_sources"]:
        entry = await session.get(Entry, advance["entry_id"])
        if entry is None or entry.organization_id != org_id or entry.operation_date > on or entry.posting_date > on:
            raise service.AccountingError("Нет проверенного банковского аванса по исходному счёту.")
        bank = await fx_bank_posting.authenticated_receipt(session, entry)
        source = bank.snapshot["source_snapshot"]
        detailed = bank.snapshot["foreign_settlement"]
        split = detailed.get("excess_advance")
        proof = detailed["customer_advance"] if split is None else split
        nominal = bank.amount if split is None else Decimal(split["advance_original"])
        has_debt = split is not None and Decimal(split["debt_original"]) > 0
        if ((bank.entry_id in direct_ids) != has_debt or bank.digest != advance["digest"]
                or nominal != Decimal(advance["amount"])
                or source["direction"] != "receipt" or source["currency"] != currency
                or source["payer_unp"] != dimensions.get("counterparty_unp")
                or proof["invoice_id"] != credit["invoice_id"] or proof["invoice_version"] != credit["invoice_version"]
                or proof["invoice_sha256"] != valuation["invoice_sha256"]):
            raise service.AccountingError("Банковский аванс не совпадает с покупателем и выпущенной версией счёта.")
        if split is None:
            receipts.append(bank)

    funding = []
    remaining = amount
    for bank in sorted(receipts, key=lambda item: (item.posting_date, item.entry_id)):
        split = bank.snapshot["foreign_settlement"].get("excess_advance")
        funded = bank.amount if split is None else Decimal(split["debt_original"])
        available = funded - used.pop(bank.entry_id, Decimal("0"))
        if available < 0:
            raise service.AccountingError("Выплаты по возвратам превышают сумму исходной оплаты.")
        share = min(remaining, available)
        if share > 0:
            funding.append({"entry_id": bank.entry_id, "digest": bank.digest,
                            "source_transaction_id": bank.source_transaction_id, "source_digest": bank.source_digest,
                            "amount_original": format(share, ".2f")})
            remaining -= share
    if used or remaining:
        raise service.AccountingError("Подтверждённых оплат по исходному валютному счёту недостаточно для выплаты.")
    return funding


async def prepare_foreign(session, org_id, data, source):
    """Prove the approved credit and the exact receipts financing the statement row."""
    from modules.accounting.return_payout_approval import prepare_bank_payment

    reference = data.settlement_dimensions["settlement_document"]
    row, saved = await _return_receipt(session, org_id, reference, source["direction"])
    credit = saved.get("foreign_return_credit")
    currency = source["currency"]
    if (not credit or currency != credit["currency"] or data.rate.currency != currency
            or credit["dimensions"] != data.settlement_dimensions or credit["account"] != data.settlement_account
            or data.advance_invoice_id is not None or data.cash_activity != "operating"
            or row.operation_date > data.posting_date or row.posting_date > data.posting_date):
        raise service.AccountingError("Строка выписки не совпадает с валютой, счётом и аналитикой возврата.")
    if not source["payer_unp"] or source["payer_unp"] != credit["dimensions"].get("counterparty_unp"):
        raise service.AccountingError("Получатель в банковской выписке не совпадает с покупателем по возврату.")
    amount = Decimal(source["amount"])
    paid, _, used = await _prior_payouts(session, org_id, credit["invoice_id"], credit_reference=reference, currency=currency)
    balance = Decimal(credit["amount_original"]) - paid
    if amount > balance:
        raise service.AccountingError("Сумма выплаты превышает валютный остаток к возврату покупателю.")
    payout = {"return_receipt_id": row.id, "return_digest": row.digest, "invoice_id": credit["invoice_id"],
              "invoice_version": credit["invoice_version"], "settlement_document": reference, "currency": currency,
              "amount_original": format(amount, ".2f"), "before_original": format(balance, ".2f"),
              "after_original": format(balance - amount, ".2f")}
    payout["approval"] = await prepare_bank_payment(session, org_id, payout)
    payout["funding"] = await _foreign_funding(session, org_id, row, saved, credit, data.posting_date, amount, used)
    return payout
