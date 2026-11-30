"""Source-bound USD/EUR shipment valuation and historical advance allocation."""

import json
from collections import defaultdict
from datetime import date
from decimal import Decimal
from fractions import Fraction

from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import aliased

from core.services import nbrb
from modules.accounting import fx_bank_posting, fx_revaluation, service, shipment_auto_post
from modules.accounting import shipment_source_valuation as frozen
from modules.accounting.models import (
    BankImportReceipt,
    Entry,
    Line,
    Policy,
    ShipmentAccountingReceipt,
)
from modules.accounting.schemas import CurrencyRevaluationPolicyInput


class ShipmentRatePending(service.AccountingError):
    def __init__(self, currency: str, rate_date: date):
        super().__init__(f"Для неоплаченной части нужен сохранённый курс НБРБ на {rate_date}")
        self.currency = currency
        self.rate_date = rate_date


def _consume(gross, original, book):
    applied = min(gross, original)
    carrying = frozen._proportion(book, applied, original) if original else 0
    return applied, carrying


def _split(total, weights):
    """Allocate exact cents in invoice line order, including the last cent."""
    weight_total = sum(weights)
    if not weight_total:
        if total:
            raise ValueError("A nonzero amount requires a shipment allocation base")
        return [0] * len(weights)
    cumulative = assigned = 0
    result = []
    for weight in weights:
        cumulative += weight
        target = frozen._proportion(total, cumulative, weight_total)
        result.append(target - assigned)
        assigned = target
    return result


def allocation(invoice, current, earlier, advances, prior_services=(), *, anchors=None):
    """Replay issuance-ordered claims with the receipts available at each act."""
    book = sum(frozen._units(row["book_byn"]) for row in advances)
    original = sum(frozen._units(row["amount"]) for row in advances)
    if original > frozen._units(invoice["amount"]):
        raise service.AccountingError("Подтверждённые авансы превышают сумму выпущенного счёта")
    previous_lines, consumed = [], []
    service_by_shipment = defaultdict(list)
    for performed in prior_services:
        service_by_shipment[performed["before_shipment_id"]].append(performed)
    used_original = used_book = 0
    for prior in [*earlier, current]:
        for performed in service_by_shipment[prior["act_id"]]:
            direction = -1 if performed.get("kind") == "service_reversal" else 1
            used_original += direction * frozen._units(performed["advance_applied"])
            used_book += direction * frozen._units(performed["advance_applied_byn"])
        available_original, available_book = original, book
        if anchors is not None and prior is not current:
            cutoff = anchors[prior["act_id"]]
            known = [source for source in advances if source["entry_id"] < cutoff
                     and source["date"] <= prior["snapshot"]["operation_date"]]
            available_original = sum(frozen._units(row["amount"]) for row in known)
            available_book = sum(frozen._units(row["book_byn"]) for row in known)
        available_original -= used_original
        available_book -= used_book
        if available_original < 0 or available_book < 0:
            raise service.AccountingError("Зачёт по акту услуг превышает остаток аванса по счёту")
        current_lines = prior["snapshot"]["lines"]
        historic = frozen.calculate(invoice, current_lines, previous_lines)
        applied, carrying = _consume(frozen._units(historic["totals"]["gross"]), available_original, available_book)
        if prior is current:
            return historic, consumed, available_original, available_book, applied, carrying
        used_original += applied
        used_book += carrying
        previous_lines.extend(current_lines)
        consumed.append({"act_id": prior["act_id"], "digest": prior["digest"],
                         "date": prior["snapshot"]["operation_date"],
                         "advance_applied": frozen._text(applied),
                         "advance_applied_byn": frozen._text(carrying), "amounts": historic})
        if anchors is not None:
            consumed[-1]["entry_id"] = anchors[prior["act_id"]]


async def _shipment_anchors(session, org_id, earlier):
    anchors = {}
    for act in earlier:
        source = f"wms:physical-shipment:{org_id}:{act['source_key']}"
        saved = await session.scalar(select(ShipmentAccountingReceipt).where(
            ShipmentAccountingReceipt.organization_id == org_id, ShipmentAccountingReceipt.source == source,
            ShipmentAccountingReceipt.act_digest == act["digest"],
        ))
        if saved is None:
            raise service.AccountingError("Сначала проведите предыдущую отгрузку смешанного счёта")
        anchors[act["act_id"]] = saved.anchor_entry_id
    return anchors


async def _prior_service_claims(session, org_id, invoice, earlier, receipt, advances, anchors):
    from modules.sales.service_performances import ServicePerformance, ServicePerformanceReversal

    result = []
    inverse = aliased(Entry)
    rows = (await session.execute(select(ServicePerformance, Entry, inverse)
        .join(Entry, Entry.id == ServicePerformance.entry_id)
        .outerjoin(ServicePerformanceReversal, ServicePerformanceReversal.performance_id == ServicePerformance.id)
        .outerjoin(inverse, inverse.id == ServicePerformanceReversal.entry_id)
        .where(ServicePerformance.organization_id == org_id, ServicePerformance.document_id == invoice["document_id"])
        .order_by(Entry.id))).all()
    def next_shipment(operation):
        return next((act for act in earlier if anchors[act["act_id"]] > operation.id), receipt)

    for performed, entry, reversal in rows:
        value = performed.snapshot.get("foreign_valuation", {})
        expected = [row for row in advances if row["entry_id"] < entry.id and row["date"] <= str(entry.posting_date)]
        following = next_shipment(entry)
        if (entry.rule_version != service.FOREIGN_SERVICE_SALE_RULE
                or performed.content_sha256 != invoice["content_sha256"] or performed.document_version != invoice["version"]
                or value.get("transaction_basis") != invoice["transaction_basis"]
                or value.get("advance_sources") != expected
                or str(entry.posting_date) > following["snapshot"]["operation_date"]):
            raise service.AccountingError("Сверьте дату, версию счёта и авансы предыдущего акта услуг")
        totals = value["totals"]
        fact = {"act_id": performed.id, "entry_id": entry.id, "digest": entry.digest,
                "date": str(entry.posting_date), "before_shipment_id": following["act_id"],
                "advance_applied": totals["advance_applied"], "advance_applied_byn": totals["advance_applied_byn"]}
        result.append(fact)
        if reversal is None:
            continue
        after_reversal = next_shipment(reversal)
        if (reversal.organization_id != org_id or reversal.correction_of != entry.id or reversal.id <= entry.id
                or reversal.rule_version != service.FOREIGN_SERVICE_REVERSAL_RULE
                or not str(entry.posting_date) <= str(reversal.posting_date) <= after_reversal["snapshot"]["operation_date"]):
            raise service.AccountingError("Сверьте дату и проводку сторно услуги перед отгрузкой")
        result.append({**fact, "kind": "service_reversal", "entry_id": reversal.id, "digest": reversal.digest,
                       "date": str(reversal.posting_date), "before_shipment_id": after_reversal["act_id"]})
    return sorted(result, key=lambda row: row["entry_id"])


def _commercial(invoice, amounts, applied, carrying, rate, earlier_gross, earlier_debt=None):
    earlier_debt = earlier_debt or {}
    gross = [frozen._units(row["gross"]) for row in amounts["lines"]]
    advances = _split(applied, gross)
    debt = [total - covered for total, covered in zip(gross, advances, strict=True)]
    debt_total = sum(debt)
    if debt_total and rate is None:
        raise ValueError("A saved FX rate is required for the unpaid portion")
    advance_values = _split(carrying, advances)
    by_number = {row["line_no"]: row for row in invoice["lines"]}
    lines = []
    for row, advance, unpaid, historical in zip(
        amounts["lines"], advances, debt, advance_values, strict=True
    ):
        current = 0
        if unpaid:
            # Carry the remainder only within the same invoice line and rate
            # date. Another line's VAT must not absorb this cent.
            earlier_unpaid = earlier_debt.get(row["line_no"], 0)
            official = Decimal(rate["official_rate"])
            scale = rate["scale"]
            before = fx_revaluation._converted(Decimal(earlier_unpaid) / 100, official, scale)
            after = fx_revaluation._converted(Decimal(earlier_unpaid + unpaid) / 100, official, scale)
            current = frozen._units(format(after - before, ".2f"))
        gross_byn = historical + current
        vat_rate = Fraction(Decimal(by_number[row["line_no"]]["vat_rate"]))
        if not 0 <= vat_rate <= 100:
            raise ValueError("Invalid VAT rate from the issued invoice")
        net_share = Fraction(100, 1) / (100 + vat_rate)
        before = earlier_gross.get(row["line_no"], 0)
        net_byn = (
            frozen._proportion(before + gross_byn, net_share.numerator, net_share.denominator)
            - frozen._proportion(before, net_share.numerator, net_share.denominator)
        )
        lines.append({**row, "advance_applied": frozen._text(advance), "debt": frozen._text(unpaid),
                      "advance_applied_byn": frozen._text(historical), "debt_byn": frozen._text(current),
                      "vat_rate": by_number[row["line_no"]]["vat_rate"],
                      "gross_byn": frozen._text(gross_byn), "net_byn": frozen._text(net_byn),
                      "vat_byn": frozen._text(gross_byn - net_byn)})
    totals = dict(amounts["totals"])
    for field in ("advance_applied", "debt", "advance_applied_byn", "debt_byn", "gross_byn", "net_byn", "vat_byn"):
        totals[field] = frozen._text(sum(frozen._units(row[field]) for row in lines))
    debt_before = sum(earlier_debt.values())
    return {"lines": lines, "totals": totals, "daily_debt_before": frozen._text(debt_before),
            "daily_debt_after": frozen._text(debt_before + debt_total)}


async def _advances(session, org_id, invoice, before, account, *, include_excess=False):
    target = invoice["transaction_basis"]
    direct = BankImportReceipt.command["advance_invoice_id"].as_integer() == invoice["document_id"]
    receipt_filter = direct
    if include_excess:
        receipt_filter = direct | (BankImportReceipt.command["excess_advance_invoice_id"].as_integer() == invoice["document_id"])
    rows = (await session.scalars(select(BankImportReceipt).where(
        BankImportReceipt.organization_id == org_id, receipt_filter,
    ).order_by(BankImportReceipt.posting_date, BankImportReceipt.entry_id))).all()
    result = []
    for row in rows:
        entry = await session.get(Entry, row.entry_id)
        if entry is None or row.posting_date > before:
            raise service.AccountingError("Сверьте дату и счёт учёта аванса до расчёта отгрузки")
        saved = await fx_bank_posting.authenticated_receipt(session, entry)
        proof = saved.snapshot["foreign_settlement"]
        if saved.command.get("advance_invoice_id") is not None:
            facts = proof["customer_advance"]
            nominal, carrying, position = saved.amount, proof["allocated_book_amount"], saved.settlement_account
        else:
            excess = proof["excess_advance"]
            facts = {**excess["contract"], **excess}
            nominal, carrying, position = Decimal(excess["advance_original"]), excess["advance_byn"], excess["advance_account"]
        if (position != account or proof["source"]["currency"] != invoice["currency"]
                or facts["invoice_id"] != invoice["document_id"] or facts["invoice_version"] != invoice["version"]
                or facts["invoice_sha256"] != invoice["content_sha256"]
                or facts["issuance_receipt"] != invoice["issuance_receipt"]
                or any(facts[key] != target[key] for key in (
                    "package_id", "package_sha256", "contract_id", "contract_version", "buyer_id", "buyer_unp"
                ))):
            raise service.AccountingError("Аванс относится к другому оригиналу счёта, договора или покупателя")
        result.append({"entry_id": entry.id, "digest": saved.digest, "date": str(saved.posting_date),
                       "amount": format(nominal, ".2f"), "rate": saved.command["rate"],
                       "book_byn": format(Decimal(carrying), ".2f")})
    return result


async def _rate_for(session, rates, currency, on, amounts, applied):
    if frozen._units(amounts["totals"]["gross"]) == applied:
        return None
    if on not in rates:
        try:
            rates[on] = await nbrb.cached_quote(session, currency, date.fromisoformat(on))
        except nbrb.RateUnavailable as exc:
            raise service.AccountingError(str(exc)) from exc
    if rates[on] is None:
        raise ShipmentRatePending(currency, date.fromisoformat(on))
    return rates[on]


async def prepare(session, org_id, receipt, services, *, require_posted=False):
    await service.lock_organization(session, org_id)
    snap = receipt["snapshot"]
    invoice_id = snap["document_id"]
    invoice = await services.sales_source.invoice_shipment_valuation_source(
        session, invoice_id, organization_id=org_id, expected_version=snap["document_version"],
        expected_content_sha256=snap["content_sha256"], read_only=True,
    )
    if (snap["organization_id"] != org_id or not invoice["collectible"]
            or invoice["currency"] not in {"USD", "EUR"} or invoice["transaction_basis"]["status"] != "verified"):
        raise service.AccountingError("Для расчёта нужен действующий счёт USD/EUR и его проверенный договор")
    if invoice["document_status"] == "paid":
        raise service.AccountingError("Сверьте ранее установленный статус оплаты по этому счёту")
    earlier = await services.wms_reservations.accounting_shipment_prior_acts(session, org_id, receipt)
    if require_posted:
        await shipment_auto_post.require_predecessors_posted(session, org_id, earlier)
    acts = [*earlier, receipt]
    dates = [date.fromisoformat(act["snapshot"]["operation_date"]) for act in acts]
    if dates != sorted(dates) or dates[0].isoformat() < invoice["document_date"]:
        raise service.AccountingError("Сверьте дату счёта и последовательность актов отгрузки")
    on = dates[-1]
    if session.bind.dialect.name != "postgresql":
        linked = await session.scalar(select(ShipmentAccountingReceipt.id).where(
            ShipmentAccountingReceipt.organization_id == org_id,
            ShipmentAccountingReceipt.source.in_([f"wms:physical-shipment:{org_id}:{act['source_key']}" for act in acts]),
        ).limit(1))
        if linked is not None or await session.scalar(select(Line.id).join(Entry, Entry.id == Line.entry_id).where(
            Entry.organization_id == org_id,
            Line.dimensions["settlement_document"].as_string().in_(
                [f"sales:document:{invoice_id}", f"customer-advance:{invoice_id}"]
            ),
        ).limit(1)) is not None:
            raise service.AccountingError("По счёту уже есть отражённые операции. Сверьте историю расчётов")
    policy = await session.scalar(select(Policy).where(
        Policy.organization_id == org_id, Policy.effective_from <= on,
    ).order_by(Policy.effective_from.desc(), Policy.id.desc()).limit(1))
    if policy is None or not policy.normative_verified or not policy.currency_revaluation:
        raise service.AccountingError("На дату отгрузки нужна утверждённая валютная учётная политика")
    settings = CurrencyRevaluationPolicyInput.model_validate(policy.currency_revaluation)
    await fx_revaluation.validate_policy_accounts(session, org_id, on, settings)
    shared = any(row.get("line_kind") == "service" for row in invoice["lines"])
    advances = await _advances(session, org_id, invoice, on if shared else dates[0],
                               settings.customer_advance_account, include_excess=shared)
    anchors = await _shipment_anchors(session, org_id, earlier) if shared else {}
    prior_services = await _prior_service_claims(session, org_id, invoice, earlier, receipt, advances, anchors) if shared else []
    amounts, consumed, original, book, applied, carrying = allocation(
        invoice, receipt, earlier, advances, prior_services, anchors=anchors if shared else None,
    )
    earlier_gross = defaultdict(int)
    daily_debt = defaultdict(lambda: defaultdict(int))
    rates = {}
    for row in consumed:
        prior_amounts = row.pop("amounts")
        prior_applied = frozen._units(row["advance_applied"])
        date_key = row["date"]
        prior_rate = await _rate_for(session, rates, invoice["currency"], date_key, prior_amounts, prior_applied)
        row["shipment_rate"] = prior_rate
        prior = _commercial(invoice, prior_amounts, prior_applied, frozen._units(row["advance_applied_byn"]),
                            prior_rate, earlier_gross, daily_debt[date_key])
        for line in prior["lines"]:
            earlier_gross[line["line_no"]] += frozen._units(line["gross_byn"])
            daily_debt[date_key][line["line_no"]] += frozen._units(line["debt"])
    rate = await _rate_for(session, rates, invoice["currency"], str(on), amounts, applied)
    current = _commercial(invoice, amounts, applied, carrying, rate, earlier_gross, daily_debt[str(on)])
    basis = {
        "organization_id": org_id, "act_id": receipt["act_id"], "act_digest": receipt["digest"],
        "operation_date": str(on), "policy_id": policy.id, "currency": invoice["currency"],
        "invoice_id": invoice_id, "invoice_version": invoice["version"], "invoice_sha256": invoice["content_sha256"],
        "issuance_receipt": invoice["issuance_receipt"], "transaction_basis": invoice["transaction_basis"],
        "advance_sources": advances, "earlier_acts": consumed, "shipment_rate": rate,
        "advance_before": frozen._text(original), "advance_before_byn": frozen._text(book),
        "advance_remaining": frozen._text(original - applied), "advance_remaining_byn": frozen._text(book - carrying),
        **current,
    }
    if prior_services:
        basis["earlier_services"] = prior_services
    if shared:
        basis["shared_advance_pool"] = True
    if session.bind.dialect.name == "postgresql":
        await verify_books(session, org_id, receipt["act_id"], basis, collect_payments=True)
    return {**basis, "basis_digest": fx_revaluation._digest(basis), "posted": False, "confirmation_available": False}


async def verify_books(session, org_id, act_id, basis, *, collect_payments=False):
    try:
        if collect_payments and (basis["earlier_acts"] or basis.get("shared_advance_pool")) and await session.scalar(text("""
            SELECT to_regprocedure('accounting.fx_shipment_interim_payments(integer,integer,jsonb)') IS NOT NULL
        """)):
            payments = await session.scalar(text("""
                SELECT accounting.fx_shipment_interim_payments(:org, :act, CAST(:review AS jsonb))
            """), {"org": org_id, "act": act_id, "review": json.dumps(basis, ensure_ascii=False)})
            if payments:
                basis["interim_payments"] = payments
        await session.execute(
            text("SELECT accounting.verify_fx_shipment_value(:org, :act, CAST(:review AS jsonb))"),
            {"org": org_id, "act": act_id, "review": json.dumps(basis, ensure_ascii=False)},
        )
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) not in {"P0001", "P0002", "P0003"}:
            raise
        message = "Расчёт валютной отгрузки расходится с оригиналами в учёте"
        detail = str(getattr(getattr(exc.orig, "diag", None), "message_primary", ""))
        if detail.startswith(("Foreign shipment needs reconciliation of interim customer payment",
                              "Foreign shipment payment exceeds verified debt")):
            message = "Сверьте оплату с покупателем, договором и долгом по предыдущим отгрузкам"
        raise service.AccountingError(message) from exc
