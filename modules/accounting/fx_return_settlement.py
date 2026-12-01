"""Estimate the trade debt reduction and refund liability of an FX return."""

from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import select, text

from core.services import nbrb
from modules.accounting import (
    automatic_shipments,
    fx_bank_posting,
    fx_revaluation,
    fx_settlement_preview,
    fx_shipment_posting,
    service,
    shipment_commands,
)
from modules.accounting.models import Entry, Line, ShipmentAccountingReceipt
from modules.accounting.schemas import CurrencyRevaluationPolicyInput
from modules.sales.models import DealDocument


async def adjustments(session, org_id, cutoff, balances, attribution, position_key, *, known_before=None):
    """Use only receipt-bound BYN legs for return carrying positions."""
    if session.bind.dialect.name != "postgresql":
        return
    # Before 0248 no protected FX return can exist. Existing reports also run
    # during an empty-schema downgrade, when the function has been removed.
    if not await session.scalar(text(
        "SELECT to_regprocedure('accounting.fx_return_carry_currency(accounting.entry,accounting.line)') IS NOT NULL"
    )):
        return
    rows = (await session.execute(text("""
        SELECT l.id,l.side,l.amount,l.account_code,l.dimensions,carry.currency
        FROM accounting.entry e JOIN accounting.line l ON l.entry_id=e.id
        CROSS JOIN LATERAL (SELECT accounting.fx_return_carry_currency(e,l) AS currency) carry
        WHERE e.organization_id=:org AND e.posting_date<=:cutoff
          AND (CAST(:known_before AS timestamptz) IS NULL OR e.created_at<:known_before)
          AND e.operation='customer_return' AND starts_with(e.rule_version,:rule)
          AND l.currency='BYN' AND carry.currency IS NOT NULL
        ORDER BY e.id,l.id
    """), {"org": org_id, "cutoff": cutoff, "known_before": known_before,
           "rule": service.FOREIGN_RETURN_RULE_PREFIX})).all()
    for line in rows:
        if attribution is not None:
            attribution[line.id] = line.currency
        key = position_key({"account": line.account_code, "dimensions": line.dimensions, "currency": line.currency})
        if key in balances:
            balances[key]["book"] += line.amount if line.side == "debit" else -line.amount
            balances[key]["line_ids"].append(line.id)


async def _invoice_entries(session, org, account, dimensions, currency, on, *, for_posting=False,
                           allow_second_account=False):
    reference = Line.dimensions["settlement_document"].as_string()
    query = select(Entry, Line).join(Line, Line.entry_id == Entry.id).where(
        Entry.organization_id == org, reference == dimensions["settlement_document"],
        (Line.account_code == "62") | Line.account_code.startswith("62."),
    )
    if not for_posting:
        query = query.where(Entry.posting_date <= on)
    rows = (await session.execute(query.order_by(Entry.id, Line.id))).all()
    if for_posting and any(entry.posting_date > on for entry, _ in rows):
        raise service.AccountingError("По точному счёту покупателя уже есть будущая проводка; финансовый возврат требует её сверки.")
    if any(
        line.dimensions != dimensions or line.category != "asset" or line.cash or line.currency not in {currency, "BYN"}
        for _, line in rows
    ):
        raise service.AccountingError("Счёт покупателя содержит расчёты с другой аналитикой, счётом или валютой.")
    if not allow_second_account and any(line.account_code != account for _, line in rows):
        raise service.AccountingError("Проверьте счета учёта долга по этому счёту покупателя.")
    verified_entries = set()
    for entry, _ in rows:
        if entry.id in verified_entries:
            continue
        if entry.rule_version == service.FOREIGN_BANK_RULE:
            bank = await fx_bank_posting.authenticated_receipt(session, entry)
            source = bank.snapshot["source_snapshot"]
            payer = dimensions.get("counterparty_unp")
            settlement = bank.posting["lines"][1]
            if (not payer or source["payer_unp"] != payer or source["direction"] != "receipt"
                    or source["currency"] != currency or settlement["side"] != "credit"
                    or settlement["currency"] != currency or settlement["dimensions"] != dimensions):
                raise service.AccountingError("Плательщик или назначение оплаты по счёту требует сверки.")
        elif entry.rule_version.startswith(service.FOREIGN_SHIPMENT_RULE_PREFIX):
            source = entry.source.split(":part:", 1)[0]
            saved = await session.scalar(select(ShipmentAccountingReceipt).where(
                ShipmentAccountingReceipt.organization_id == org, ShipmentAccountingReceipt.source == source,
            ))
            if saved is None or saved.command.get("format") != "fx-shipment-v1":
                raise service.AccountingError("Долг по счёту не подтверждён квитанцией проведения отгрузки.")
            await shipment_commands.verify_saved(session, saved)
            if entry.id not in {page["entry_id"] for page in saved.snapshot["pages"]}:
                raise service.AccountingError("Проводка не относится к проверенной отгрузке.")
        elif entry.rule_version.startswith(service.FOREIGN_RETURN_RULE_PREFIX):
            from modules.accounting.shipment_return_posting import (
                ShipmentReturnAccountingReceipt,
                _saved_record,
            )

            source = entry.source.split(":part:", 1)[0]
            saved = await session.scalar(select(ShipmentReturnAccountingReceipt).where(
                ShipmentReturnAccountingReceipt.organization_id == org, ShipmentReturnAccountingReceipt.source == source,
            ))
            if (saved is None or entry.rule_version != service.FOREIGN_RETURN_RULE_PREFIX + saved.basis_digest
                    or saved.snapshot.get("fx_return_basis", {}).get("settlement", {}).get("currency") != currency):
                raise service.AccountingError("Долг не подтверждён квитанцией предыдущего валютного возврата.")
            verified = await _saved_record(session, saved)
            if entry.id not in verified["posting_entry_ids"]:
                raise service.AccountingError("Проводка не относится к проверенному возврату.")
        elif entry.rule_version in {service.FOREIGN_SERVICE_SALE_RULE, service.FOREIGN_SERVICE_REVERSAL_RULE}:
            verified = session.bind.dialect.name == "postgresql" and await session.scalar(text("""
                SELECT accounting.fx_return_service_evidence(e,:invoice,:currency)
                FROM accounting.entry e WHERE e.id=:entry AND e.organization_id=:org
            """), {"entry": entry.id, "org": org, "invoice": dimensions["settlement_document"], "currency": currency})
            if not verified:
                raise service.AccountingError("Проводка услуги или сторно не подтверждена актом по этому счёту.")
        elif entry.operation != "fx_revaluation":
            raise service.AccountingError("По счёту есть движение, требующее сверки перед валютным возвратом.")
        verified_entries.add(entry.id)
    return rows


async def preview(session, org, basis, totals, on, *, for_posting=False):
    currency = basis["currency"]
    if currency not in {"USD", "EUR"}:
        raise service.AccountingError("Дата валютных расчётов используется для возвратов в USD и EUR.")
    await service.lock_organization(session, org)
    saved = await session.scalar(select(ShipmentAccountingReceipt).where(
        ShipmentAccountingReceipt.organization_id == org,
        ShipmentAccountingReceipt.anchor_entry_id == basis["accounting_entry_id"],
        ShipmentAccountingReceipt.act_digest == basis["act_digest"],
    ))
    if saved is None or saved.command.get("format") != "fx-shipment-v1":
        raise service.AccountingError("Исходное валютное проведение не подтверждено.")
    posted_on = date.fromisoformat(saved.command["posting_date"])
    if not posted_on <= on <= datetime.now(ZoneInfo("Europe/Minsk")).date():
        raise service.AccountingError("Дата валютных расчётов должна быть между проведением отгрузки и сегодняшним днём.")

    original_policy, original_settings = await automatic_shipments.effective_settings(session, org, posted_on)
    active_policy, active_sales = await automatic_shipments.effective_settings(session, org, on)
    account = original_settings.buyer_account
    settings = CurrencyRevaluationPolicyInput.model_validate(active_policy.currency_revaluation)
    if (original_policy.id != saved.command["policy_id"] or not active_policy.normative_verified
            or account not in settings.monetary_accounts or settings.settlement_allocation != "proportional_carrying"
            or settings.settlement_rate_date != "posting_date"):
        raise service.AccountingError("Нужна подтверждённая учётная политика валютных расчётов по исходному счёту.")
    fx_basis = saved.snapshot["fx_basis"]
    value = fx_basis["valuation"]
    commercial = value["totals"]
    document_ref = f"sales:document:{basis['invoice_id']}"
    dimensions = {**fx_shipment_posting.buyer_dimensions(value["transaction_basis"]),
                  "settlement_document": document_ref}
    for line in fx_basis["draft_lines"]:
        if line["role"] == "receivable" and (line["account"] != account or line["dimensions"] != dimensions):
            raise service.AccountingError("Счёт исходной дебиторской задолженности или его аналитика изменились.")

    rows = await _invoice_entries(session, org, account, dimensions, currency, on,
                                  for_posting=for_posting, allow_second_account=True)
    other_accounts = {line.account_code for _, line in rows} - {account}
    if (len(other_accounts) > 1 or not other_accounts.issubset(settings.monetary_accounts)
            or other_accounts.intersection({settings.customer_advance_account, active_sales.return_credit_account})):
        raise service.AccountingError("Проверьте счета учёта долга по этому счёту покупателя.")
    if not rows and commercial["gross"] != commercial["advance_applied"]:
        raise service.AccountingError("Номинал и балансовая стоимость долга по счёту требуют сверки.")
    gross = Decimal(totals["gross_original"])
    remaining = gross
    positions, proofs = [], []
    original = carrying = applied = applied_book = Decimal("0.00")
    for code in [account, *sorted(other_accounts)]:
        nominal, book, evidence, valuations, ids = await fx_settlement_preview.read_position(
            session, org, on, code, dimensions, currency,
        )
        if (set(ids) != {line.id for _, line in rows if line.account_code == code}
                or nominal < 0 or book < 0 or (not nominal and book)):
            raise service.AccountingError("Номинал и балансовая стоимость долга по счёту требуют сверки.")
        reduction = min(nominal, remaining)
        reduction_book = fx_settlement_preview.allocate_carrying(nominal, book, reduction)
        positions.append({
            "account": code, "before_original": format(nominal, ".2f"), "before_byn": format(book, ".2f"),
            "reduction_original": format(reduction, ".2f"), "reduction_byn": format(reduction_book, ".2f"),
        })
        proofs.append({"sources": evidence, "valuations": valuations, "line_ids": ids})
        remaining -= reduction
        original += nominal
        carrying += book
        applied += reduction
        applied_book += reduction_book

    invoice = await session.get(DealDocument, basis["invoice_id"], populate_existing=True)
    if invoice is None or invoice.version != basis["invoice_version"] or invoice.content_sha256 != value["invoice_sha256"]:
        raise service.AccountingError("Версия исходного счёта изменилась.")
    if original and invoice.status == "paid":
        raise service.AccountingError("Проведённый долг расходится со статусом «Оплачен». Сверьте оплату по счёту.")

    refund = remaining
    refund_book = Decimal("0.00")
    rate = None
    if refund:
        rate = await nbrb.cached_quote(session, currency, on)
        if rate is None:
            raise service.AccountingError("Нужен сохранённый курс НБРБ на дату валютного возврата.")
        refund_book = fx_revaluation._converted(refund, Decimal(rate["official_rate"]), rate["scale"])
    result = Decimal(totals["gross_byn"]) - applied_book - refund_book
    status = "open" if original else "settled" if rows else (
        "covered_by_advance" if Decimal(commercial["advance_applied"]) else "no_receivable"
    )
    proof = {"organization_id": org, "invoice_id": basis["invoice_id"], "act_digest": basis["act_digest"],
             "policy_id": active_policy.id, "on": on.isoformat(), "account": account, "dimensions": dimensions,
             "currency": currency,
             **(proofs[0] if not other_accounts else {"debt_positions": [
                 {**position, **source} for position, source in zip(positions, proofs, strict=True)
             ]}),
             "rate": rate, "return_totals": totals}
    return {
        "on": on.isoformat(), "currency": currency, "account": account, "invoice_ref": document_ref,
        "debt_status": status,
        **({"debt_positions": positions} if other_accounts else {}),
        "debt_before_original": format(original, ".2f"), "debt_before_byn": format(carrying, ".2f"),
        "debt_reduction_original": format(applied, ".2f"), "debt_reduction_byn": format(applied_book, ".2f"),
        "debt_after_original": format(original - applied, ".2f"), "debt_after_byn": format(carrying - applied_book, ".2f"),
        "refund_liability_original": format(refund, ".2f"), "refund_liability_byn": format(refund_book, ".2f"),
        "exchange_result_byn": format(result, ".2f"), "rate": rate, "basis_digest": fx_revaluation._digest(proof),
    }
