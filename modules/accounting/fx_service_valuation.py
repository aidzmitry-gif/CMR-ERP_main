"""Prepare the commercial ledger from an invoice's confirmed service acts."""
import json
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import String, or_, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import aliased

from modules.accounting import (
    automatic_shipments,
    fx_bank_posting,
    fx_customer_advance,
    fx_revaluation,
    fx_shipment_journal,
    fx_shipment_posting,
    fx_shipment_valuation,
    service,
    shipment_commands,
)
from modules.accounting.models import Entry, Line, ShipmentAccountingReceipt
from modules.accounting.schemas import CurrencyRevaluationPolicyInput
from modules.accounting.shipment_source_valuation import _text, _units
from modules.sales.documents import digest, require_exact_service_package
from modules.sales.models import DealDocument
from modules.wms.invoice_shipments import PhysicalShipmentAct
from modules.wms.return_intake import ShipmentReturnIntake


async def verify_books(session, organization_id, invoice_id, operation_date, requested, valuation):
    if session.get_bind().dialect.name != "postgresql":
        return
    try:
        await session.execute(
            text("""SELECT accounting.verify_first_foreign_service_value_for_post(
                :org, :invoice, :performed, CAST(:requested AS jsonb), CAST(:review AS jsonb), NULL)"""),
            {"org": organization_id, "invoice": invoice_id, "performed": operation_date,
             "requested": json.dumps(requested, ensure_ascii=False),
             "review": json.dumps(valuation, ensure_ascii=False)},
        )
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != "23514":
            raise
        raise service.AccountingError("Расчёт валютного акта расходится с оригиналами в учёте") from exc


async def _posted_returns(session, org_id, invoice, on, shipments):
    from modules.accounting.shipment_return_posting import (
        ShipmentReturnAccountingReceipt,
        _saved_record,
    )

    rows = (await session.execute(select(ShipmentReturnIntake, ShipmentReturnAccountingReceipt)
        .outerjoin(ShipmentReturnAccountingReceipt, ShipmentReturnAccountingReceipt.intake_id == ShipmentReturnIntake.id)
        .where(ShipmentReturnIntake.organization_id == org_id, ShipmentReturnIntake.act_id.in_(list(shipments)))
        .order_by(ShipmentReturnIntake.id))).all()
    facts = []
    seen = set()
    for intake, receipt in rows:
        step, shipment, last_page = shipments[intake.act_id]
        if receipt is None:
            raise service.AccountingError("Сначала проведите принятый товарный возврат по этому счёту")
        basis = receipt.snapshot.get("fx_return_basis", {})
        settlement = basis.get("settlement", {})
        if (intake.id in seen or receipt.organization_id != org_id or receipt.shipment_receipt_id != shipment.id
                or receipt.act_digest != step.digest or receipt.intake_digest != intake.record_digest
                or receipt.source_key != step.source_key or receipt.intake_request_key != intake.request_key
                or not intake.accepted_on <= receipt.posting_date <= on or receipt.anchor_entry_id <= last_page
                or basis.get("shipment_receipt_basis_digest") != shipment.basis_digest
                or settlement.get("currency") != invoice["currency"]
                or settlement.get("invoice_ref") != f"sales:document:{invoice['document_id']}"):
            raise service.AccountingError("Сверьте основание, дату и проводку товарного возврата по этому счёту")
        seen.add(intake.id)
        saved = await _saved_record(session, receipt)
        facts.append({"receipt_id": receipt.id, "intake_id": intake.id, "entry_id": receipt.anchor_entry_id,
                      "entry_ids": saved["posting_entry_ids"], "digest": receipt.digest,
                      "date": str(receipt.posting_date)})
    return facts


async def shipment_history(session, org_id, invoice, on, advances):
    """Verify warehouse postings against the same invoice and bank receipts."""
    document_id = invoice["document_id"]
    steps = (await session.scalars(select(PhysicalShipmentAct).where(
        PhysicalShipmentAct.organization_id == org_id, PhysicalShipmentAct.document_id == document_id,
    ).order_by(PhysicalShipmentAct.id))).all()
    facts, pages, shipments = [], set(), {}
    previous_anchor = 0
    for step in steps:
        if (step.operation_date > on or step.document_version != invoice["version"]
                or step.content_sha256 != invoice["content_sha256"]):
            raise service.AccountingError("Сверьте дату отгрузки и версию смешанного счёта")
        source = f"wms:physical-shipment:{org_id}:{step.source_key}"
        saved = await session.scalar(select(ShipmentAccountingReceipt).where(
            ShipmentAccountingReceipt.organization_id == org_id, ShipmentAccountingReceipt.source == source,
        ))
        if saved is None or saved.command.get("format") != "fx-shipment-v1" or saved.act_digest != step.digest:
            raise service.AccountingError("Сначала проведите складскую отгрузку по этому счёту")
        await shipment_commands.verify_saved(session, saved)
        value = saved.snapshot["fx_basis"]["valuation"]
        known = [row for row in advances
                 if row["entry_id"] < saved.anchor_entry_id and row["date"] <= str(step.operation_date)]
        if (saved.anchor_entry_id <= previous_anchor or value["advance_sources"] != known
                or value["transaction_basis"] != invoice["transaction_basis"]
                or value["issuance_receipt"] != invoice["issuance_receipt"]):
            raise service.AccountingError("Сверьте складские проводки и источники аванса по счёту")
        previous_anchor = saved.anchor_entry_id
        totals = value["totals"]
        facts.append({"kind": "shipment", "act_id": step.id, "entry_id": saved.anchor_entry_id,
                      "digest": step.digest, "date": str(step.operation_date),
                      "advance_applied": totals["advance_applied"], "advance_applied_byn": totals["advance_applied_byn"]})
        shipment_pages = [page["entry_id"] for page in saved.snapshot["pages"]]
        pages.update(shipment_pages)
        shipments[step.id] = (step, saved, max(shipment_pages))
    returns = await _posted_returns(session, org_id, invoice, on, shipments) if shipments else []
    pages.update(entry for record in returns for entry in record["entry_ids"])
    if pages and await session.scalar(select(Entry.id).where(
        Entry.organization_id == org_id, Entry.correction_of.in_(pages),
    ).limit(1)) is not None:
        raise service.AccountingError("Сверьте корректировки складских проводок по смешанному счёту")
    return facts, pages, sorted(returns, key=lambda row: row["entry_id"])


async def history(session, org_id, invoice, on, advances, positions, sales):
    from modules.sales.service_performances import ServicePerformance, ServicePerformanceReversal

    currency = invoice["currency"]
    document_id = invoice["document_id"]
    reverse_entry = aliased(Entry)
    prior = (await session.execute(select(ServicePerformance, Entry, reverse_entry)
        .join(Entry, Entry.id == ServicePerformance.entry_id)
        .outerjoin(ServicePerformanceReversal, ServicePerformanceReversal.performance_id == ServicePerformance.id)
        .outerjoin(reverse_entry, reverse_entry.id == ServicePerformanceReversal.entry_id)
        .where(ServicePerformance.organization_id == org_id, ServicePerformance.document_id == document_id)
        .order_by(Entry.id))).all()
    outstanding = sum(_units(row["amount"]) for row in advances)
    carrying = sum(_units(row["book_byn"]) for row in advances)
    earlier, allowed, returns = await shipment_history(session, org_id, invoice, on, advances)
    outstanding -= sum(_units(row["advance_applied"]) for row in earlier)
    carrying -= sum(_units(row["advance_applied_byn"]) for row in earlier)
    bank_payments, reversals, valuations = [], [], []
    allowed.update(row["entry_id"] for row in advances)
    gross, daily_debt = defaultdict(int), defaultdict(int)
    for act, entry, reversal in prior:
        if entry.posting_date > on:
            raise service.AccountingError("Дата акта предшествует ранее проведённому акту по счёту")
        value = act.snapshot.get("foreign_valuation", {})
        historical_sources = [row for row in advances
                              if row["entry_id"] < entry.id and row["date"] <= str(entry.posting_date)]
        if (entry.rule_version != service.FOREIGN_SERVICE_SALE_RULE
                or value.get("transaction_basis") != invoice["transaction_basis"]
                or value.get("advance_sources") != historical_sources):
            raise service.AccountingError("Сверьте историю валютных актов и остаток аванса по счёту")
        allowed.add(entry.id)
        if reversal is not None:
            if (reversal.posting_date > on or reversal.rule_version != service.FOREIGN_SERVICE_REVERSAL_RULE
                    or reversal.correction_of != entry.id):
                raise service.AccountingError("Сверьте дату и проводку сторно по счёту")
            allowed.add(reversal.id)
            reversals.append({"act_id": act.id, "entry_id": reversal.id, "digest": reversal.digest,
                              "date": str(reversal.posting_date)})
            continue
        totals = value["totals"]
        earlier.append({"act_id": act.id, "entry_id": entry.id, "digest": entry.digest, "date": str(entry.posting_date),
                        "advance_applied": totals["advance_applied"], "advance_applied_byn": totals["advance_applied_byn"]})
        outstanding -= _units(totals["advance_applied"])
        carrying -= _units(totals["advance_applied_byn"])
        for line in value["lines"]:
            gross[line["line_no"]] += _units(line["gross_byn"])
            if entry.posting_date == on:
                daily_debt[line["line_no"]] += _units(line["debt"])
    if outstanding < 0 or carrying < 0:
        raise service.AccountingError("По счёту уже зачтено больше подтверждённого аванса")

    dimensions = {
        **fx_shipment_posting.buyer_dimensions(invoice["transaction_basis"]),
        "settlement_document": f"sales:document:{document_id}",
    }
    for entry in positions:
        if entry.id in allowed:
            continue
        if entry.operation == "fx_revaluation":
            valuations.append(await debt_revaluation(session, entry, document_id, currency, sales.buyer_account, dimensions))
            continue
        if not earlier or entry.rule_version != service.FOREIGN_BANK_RULE or entry.correction_of:
            raise service.AccountingError("По счёту есть другие расчётные операции. Сверьте остаток валютного аванса")
        saved = await fx_bank_posting.authenticated_receipt(session, entry)
        source = saved.snapshot["foreign_settlement"]["source"]
        payer = source.get("payer_unp")
        if (saved.settlement_account != sales.buyer_account or saved.command.get("settlement_dimensions") != dimensions
                or source["currency"] != currency or source["direction"] != "receipt"
                or not payer or payer != invoice["transaction_basis"]["buyer_unp"]
                or saved.command.get("cash_activity") != "operating"
                or any(saved.command.get(key) is not None for key in ("advance_invoice_id", "excess_advance_invoice_id"))):
            raise service.AccountingError("Сверьте валюту, договор и вид банковской оплаты по счёту")
        bank_payments.append({"entry_id": entry.id, "digest": saved.digest, "date": str(entry.posting_date)})
    earlier.sort(key=lambda row: row["entry_id"])
    return outstanding, carrying, earlier, bank_payments, gross, daily_debt, reversals, valuations, returns


async def debt_revaluation(session, entry, document_id, currency, account, dimensions):
    receipt, adjustments = await fx_revaluation.authenticated_receipt(session, entry)
    scopes = {f"sales:document:{document_id}", f"{service.FOREIGN_CUSTOMER_ADVANCE_PREFIX}{document_id}"}
    related = [(line, quote) for line, quote in adjustments if line.dimensions.get("settlement_document") in scopes]
    if len(related) != 1 or entry.rule_version != "fx-revaluation-v4" or receipt.command.get("scope", "noncash") != "noncash":
        raise service.AccountingError("Сверьте проводку переоценки долга по счёту")
    line, quote = related[0]
    if (line.account_code != account or line.dimensions != dimensions or line.category != "asset" or line.cash
            or quote["currency"] != currency
            or (line.amount if line.side == "debit" else -line.amount) != Decimal(quote["delta"])):
        raise service.AccountingError("Переоценка относится к другому долгу, договору или валюте")
    return {"entry_id": entry.id, "entry_digest": entry.digest, "date": str(entry.posting_date),
            "receipt_id": receipt.id, "receipt_digest": receipt.digest}


async def verify_reversal_history(session, org_id, performance, on):
    try:
        async with session.begin_nested():
            await session.execute(text("""
                SELECT accounting.verify_foreign_service_reversal_history(:org,:invoice,:original,:on,NULL)
            """), {"org": org_id, "invoice": performance.document_id, "original": performance.entry_id, "on": on})
    except DBAPIError as exc:
        raise service.AccountingError(
            "Сначала отмените более поздние акты и сверьте последующие оплаты и переоценку по счёту"
        ) from exc


async def reversal_scopes(session, organization_id, reversal_ids):
    """Resolve only immutable reversal receipts and their original invoice scopes."""
    if not reversal_ids or session.get_bind().dialect.name != "postgresql":
        return {}
    from modules.sales.service_performances import ServicePerformance, ServicePerformanceReversal

    rows = (await session.execute(select(
        ServicePerformanceReversal.entry_id, ServicePerformance.entry_id, ServicePerformance.document_id,
    ).join(ServicePerformance, ServicePerformance.id == ServicePerformanceReversal.performance_id).join(
        Entry, Entry.id == ServicePerformanceReversal.entry_id,
    ).where(ServicePerformance.organization_id == organization_id, Entry.organization_id == organization_id,
            Entry.rule_version == service.FOREIGN_SERVICE_REVERSAL_RULE, Entry.correction_of == ServicePerformance.entry_id,
            ServicePerformanceReversal.entry_id.in_(reversal_ids)))).all()
    return {entry_id: (original, invoice_id) for entry_id, original, invoice_id in rows}


async def prepare_act(session, organization_id, document, operation_date, amounts):
    """Build a read-only plan from verified originals, bank receipts and prior acts."""
    invoice, package = await fx_customer_advance.verified_invoice_basis(session, organization_id, document.id)
    if invoice["currency"] not in {"USD", "EUR"} or invoice["document_status"] == "paid":
        raise service.AccountingError("Для расчёта нужен открытый счёт на услуги в USD или EUR")
    agreement = await session.get(DealDocument, package["contract_id"])
    try:
        require_exact_service_package(document, agreement)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise service.AccountingError("Для валютного акта нужен договор по этому счёту на ту же сумму и в той же валюте") from exc
    invoice = {**invoice, "transaction_basis": package, "lines": document.snapshot_json["lines"]}
    await service.require_open_posting_period(session, organization_id, operation_date)
    policy, sales = await automatic_shipments.effective_settings(
        session, organization_id, operation_date, inventory=False,
    )
    if not policy.normative_verified or not policy.currency_revaluation:
        raise service.AccountingError("Для даты оказания нужна утверждённая валютная политика")
    fx = CurrencyRevaluationPolicyInput.model_validate(policy.currency_revaluation)
    if sales.buyer_account not in fx.monetary_accounts:
        raise service.AccountingError("Счёт задолженности покупателя должен входить в валютную политику")
    accounts, _, _, _ = await fx_revaluation.validate_policy_accounts(session, organization_id, operation_date, fx)
    positions = (await session.scalars(select(Entry).join(Line, Line.entry_id == Entry.id).where(
        Entry.organization_id == organization_id,
        Line.dimensions["settlement_document"].as_string().in_(
            (f"sales:document:{document.id}", f"{service.FOREIGN_CUSTOMER_ADVANCE_PREFIX}{document.id}"),
        ),
    ).distinct().order_by(Entry.id))).all()
    if any(entry.posting_date > operation_date for entry in positions):
        raise service.AccountingError("Дата акта предшествует учтённой банковской операции по счёту")
    advances = await fx_shipment_valuation._advances(
        session, organization_id, invoice, operation_date, fx.customer_advance_account, include_excess=True,
    )
    if sum(_units(row["amount"]) for row in advances) > _units(invoice["amount"]):
        raise service.AccountingError("Подтверждённые авансы превышают сумму выпущенного счёта")
    advance_amount, advance_book, earlier, payments, earlier_gross, daily_debt, reversals, valuations, returns = await history(
        session, organization_id, invoice, operation_date, advances, positions, sales,
    )
    gross = _units(amounts["totals"]["gross"])
    applied, carrying = fx_shipment_valuation._consume(gross, advance_amount, advance_book)
    rate = await fx_shipment_valuation._rate_for(
        session, {}, invoice["currency"], str(operation_date), amounts, applied,
    )
    calculated = fx_shipment_valuation._commercial(invoice, amounts, applied, carrying, rate, earlier_gross, daily_debt)
    basis = {
        "organization_id": organization_id, "invoice_id": document.id,
        "invoice_version": invoice["version"], "invoice_sha256": invoice["content_sha256"],
        "issuance_receipt": invoice["issuance_receipt"], "transaction_basis": package,
        "operation_date": str(operation_date), "policy_id": policy.id, "currency": invoice["currency"],
        "advance_sources": advances, "earlier_acts": earlier, "shipment_rate": rate,
        "advance_before": _text(advance_amount), "advance_before_byn": _text(advance_book),
        "advance_remaining": _text(advance_amount - applied), "advance_remaining_byn": _text(advance_book - carrying),
        **calculated,
    }
    if payments:
        basis["interim_payments"] = payments
    if reversals:
        basis["prior_reversals"] = reversals
    if valuations:
        basis["interim_revaluations"] = valuations
    if returns:
        basis["interim_returns"] = returns
    await verify_books(session, organization_id, document.id, operation_date,
        [{key: row[key] for key in ("line_no", "quantity")} for row in amounts["lines"]], basis)
    draft = fx_shipment_posting._draft_lines(basis, {"lots": []}, sales, fx.customer_advance_account)
    by_number = {row["line_no"]: row for row in amounts["lines"]}
    for line in draft:
        if line["role"] in {"sales_revenue", "vat_on_revenue", "vat_payable"}:
            row = by_number[line["line_no"]]
            line["dimensions"] = {key: str(row[key]) for key in (
                "line_no", "service_id", "service_code", "vat_rate", "vat_basis",
            )}
    rows = [row for batch in fx_shipment_journal._blocks(basis, draft) for row in batch]
    fx_shipment_journal._require_same_positions(draft, [rows])
    for line, _ in rows:
        if set(accounts[line.account].required_dimensions) - line.dimensions.keys():
            raise service.AccountingError(f"Для счёта {line.account} заполните обязательную аналитику")
    if sum(line.amount if line.side == "debit" else -line.amount for line, _ in rows) != Decimal("0.00"):
        raise service.AccountingError("Проект проводки валютного акта не сбалансирован")
    journal = [
        {"line": line.model_dump(mode="json"), "basis": proof}
        for line, proof in rows
    ]
    preview = {"valuation": basis, "journal": journal}
    return {**preview, "digest": digest(preview)}


async def attribute_carrying_lines(session, org_id, cutoff, balances, attribution, position_key, *, known_before=None):
    """Read the BYN parts of a previously verified, immutable foreign act."""
    if session.get_bind().dialect.name != "postgresql":
        return
    from modules.sales.service_performances import ServicePerformance, ServicePerformanceReversal

    reference = Line.dimensions["settlement_document"].as_string()
    invoice = ServicePerformance.document_id.cast(String)
    query = select(Line, ServicePerformance.snapshot["result"]["currency"].as_string()).join(
        Entry, Entry.id == Line.entry_id,
    ).join(ServicePerformance, or_(ServicePerformance.entry_id == Entry.id,
                                  ServicePerformance.entry_id == Entry.correction_of)).outerjoin(
        ServicePerformanceReversal, ServicePerformanceReversal.performance_id == ServicePerformance.id,
    ).where(
        Entry.organization_id == org_id, ServicePerformance.organization_id == org_id,
        or_(
            (Entry.rule_version == service.FOREIGN_SERVICE_SALE_RULE) & (Entry.id == ServicePerformance.entry_id),
            (Entry.rule_version == service.FOREIGN_SERVICE_REVERSAL_RULE) & (Entry.id == ServicePerformanceReversal.entry_id),
        ),
        Entry.posting_date <= cutoff,
        Line.currency == "BYN", Line.original_amount.is_(None),
        reference.in_((service.FOREIGN_CUSTOMER_ADVANCE_PREFIX + invoice, "sales:document:" + invoice)),
    )
    if known_before is not None:
        query = query.where(Entry.created_at < known_before)
    for line, currency in (await session.execute(query.order_by(Line.id))).all():
        if currency not in {"USD", "EUR"}:
            raise service.AccountingError("Foreign service adjustment has no verified currency")
        if attribution is not None:
            attribution[line.id] = currency
        key = position_key({"account": line.account_code, "dimensions": line.dimensions, "currency": currency})
        if key in balances:
            balances[key]["book"] += line.amount if line.side == "debit" else -line.amount
            balances[key]["line_ids"].append(line.id)
