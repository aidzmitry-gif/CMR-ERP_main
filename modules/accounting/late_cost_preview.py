"""Read-only allocation using effective explicit policy and verified book history."""
from decimal import Decimal
from fractions import Fraction

from sqlalchemy import select

from core.domain.reference import Currency
from modules.accounting import service
from modules.accounting.closing_commands import checksum
from modules.accounting.late_cost_allocation import (
    AllocationInput,
    AllocationLot,
    preview_allocation,
)
from modules.accounting.late_cost_disposals import disposal_shares
from modules.accounting.late_cost_sources import expense_history
from modules.accounting.models import Policy
from modules.accounting.schemas import LateCostPolicyInput, LateCostPreviewInput


def _converted(original: Decimal, rate: Decimal, rate_scale: int) -> Decimal:
    """Convert an exact source amount to BYN and round half-up to kopecks."""
    value = Fraction(original) * Fraction(rate) * 100 / rate_scale
    whole, remainder = divmod(value.numerator, value.denominator)
    cents = whole + int(2 * remainder >= value.denominator)
    return Decimal(cents) / Decimal("100")


def _byn_amount(value: Decimal) -> str:
    """Stable two-decimal representation for persisted accounting evidence."""
    return format(value, ".2f")


async def validate_currency(session, source_currency: str, data: LateCostPreviewInput) -> None:
    """Reject an unknown or inactive foreign currency before costing."""
    if source_currency == "BYN":
        return
    conversion = data.conversion
    if conversion is None:
        return  # calculate() emits the stable missing-evidence error.
    active = await session.scalar(select(Currency.code).where(
        Currency.code == source_currency, Currency.is_active.is_(True)))
    if active is None:
        raise service.AccountingError(f"Unknown or inactive FX currency: {source_currency}")


async def preview(session, organization_id, expense_id, data: LateCostPreviewInput, procurement):
    await service.lock_organization(session, organization_id)
    policy = await session.scalar(select(Policy).where(Policy.organization_id == organization_id,
        Policy.effective_from <= data.posting_date).order_by(Policy.effective_from.desc()).limit(1))
    if (policy is None or policy.id != data.policy_id
        or policy.inventory_method not in {"specific", "fifo", "weighted_average"}):
        raise service.AccountingError("Select an applicable supported inventory valuation policy")
    history = await expense_history(session, organization_id, expense_id, data.expected_version, data.posting_date, procurement)
    await validate_currency(session, history["document"]["currency"], data)
    return calculate(organization_id, expense_id, data, policy, history)


def source_conversion(document, data):
    """Validate complete document coverage and its explicit accounting FX evidence."""
    recognition = document.get("late_recognition")
    if recognition is not None and data.posting_date.isoformat() != recognition["recognize_on"]:
        raise service.AccountingError("Posting date must match the saved date of late expense recognition")
    source_currency = document["currency"]
    if source_currency == "BYN":
        if data.conversion is not None:
            raise service.AccountingError("BYN expense must not contain an FX conversion")
        source_amount_byn = Decimal(document["amount"])
        conversion = None
    else:
        conversion = data.conversion
        if conversion is None:
            raise service.AccountingError("Foreign expense requires a documented accounting conversion rule")
        if conversion.currency != source_currency:
            raise service.AccountingError("FX conversion currency must match the source document")
        if conversion.rate_date > data.posting_date:
            raise service.AccountingError("FX rate date cannot be after the late-cost posting date")
        source_amount_byn = _converted(Decimal(document["amount"]), conversion.rate, conversion.rate_scale)
    if Fraction(data.capitalizable_amount_byn) + Fraction(data.excluded_amount_byn) != Fraction(source_amount_byn):
        raise service.AccountingError("Capitalizable and excluded amounts must cover the source amount exactly")
    return source_amount_byn, conversion


def period_expense_rows_byn(rows, conversion, total_byn):
    """Value all components together so rounded BYN rows cover the payable."""
    multiplier = Fraction(conversion.rate) * 100 / conversion.rate_scale
    components = [(number, field, Fraction(row[field]) * multiplier)
                  for number, row in enumerate(rows) for field in ("net_amount", "input_vat")]
    cents = [int(raw) for _, _, raw in components]
    residual = int(Fraction(total_byn) * 100) - sum(cents)
    by_remainder = sorted(range(len(components)), key=lambda index: (cents[index] - components[index][2], index))
    for index in by_remainder[:residual]:
        cents[index] += 1
    valued = [row.copy() for row in rows]
    for (number, field, _), value in zip(components, cents, strict=True):
        valued[number][field] = _byn_amount(Decimal(value).scaleb(-2))
    return valued


def calculate(organization_id, expense_id, data, policy, history):
    """Reused by live preview and receipt verification after source authentication."""
    inventory_method = getattr(policy, "inventory_method", "specific")
    if inventory_method not in {"specific", "fifo", "weighted_average"}:
        raise service.AccountingError("The selected inventory valuation method is not supported")
    document = history["document"]
    if document.get("expense_scope") == "itemized_inventory":
        raise service.AccountingError("Itemized inventory expenses require their reviewed pool posting")
    source_currency = document["currency"]
    source_amount_byn, conversion = source_conversion(document, data)
    foreign_period = document.get("expense_scope") == "period" and source_currency != "BYN"
    if document.get("expense_scope") == "period":
        if data.capitalizable_amount_byn or history["receipt_sources"] or history["lots"]:
            raise service.AccountingError("Period expense requires a source without inventory allocation")
        if foreign_period and (not document.get("expense_lines") or conversion.rate_date.isoformat() != document["operation_date"]):
            raise service.AccountingError("Foreign period expenses require primary rows and the documented operation-date rate")
        if foreign_period and (conversion.rate != conversion.rate.quantize(Decimal("0.000001"))
                               or len(conversion.rate_source.strip()) < 10):
            raise service.AccountingError("Foreign period expenses require a documented rate with at most six decimal places")
        rule = None
        calculated = {
            "amount_byn": "0.00", "basis": None, "rounding": None, "shares": [],
            "totals_byn": {"remaining": "0.00", "disposed": "0.00", "production": "0.00"},
            "posted": False, "final_cost_certified": False,
        }
    else:
        if policy.late_cost_allocation is None:
            raise service.AccountingError("Late-cost allocation method is not configured in this policy")
        if not data.capitalizable_amount_byn:
            raise service.AccountingError("Inventory expense requires a positive capitalizable amount")
        rule = LateCostPolicyInput.model_validate(policy.late_cost_allocation).model_dump()
        lots = [{key: lot[key] for key in AllocationLot.model_fields} for lot in history["lots"]]
        calculated = preview_allocation(AllocationInput(**rule, amount_byn=data.capitalizable_amount_byn, lots=lots))
    traces = {(lot["receipt_id"], lot["version"], lot["line_number"]): lot for lot in history["lots"]}
    for share in calculated["shares"]:
        if share["destination"] == "disposed":
            trace = traces[(share["receipt_id"], share["version"], share["line_number"])]
            share["expense_destinations"] = disposal_shares(share["amount_byn"], share["quantity"], trace["disposals"])
        elif share["destination"] == "production" and Fraction(share["quantity"]) > 0:
            trace = traces[(share["receipt_id"], share["version"], share["line_number"])]
            # These are the original reviewed material issues, not the final
            # destination of value after output or sale. Posting must resolve
            # that downstream history before treating any share as WIP.
            origins = trace.get("production_disposals")
            if origins is None:
                raise service.AccountingError("Production allocation requires authenticated material origins")
            share["production_origins"] = disposal_shares(share["amount_byn"], share["quantity"], origins)
    basis = {"organization_id": organization_id, "expense_id": expense_id, "history": history["basis_digest"],
             "request": data.model_dump(mode="json"), "policy_id": policy.id, "rule": rule,
             "inventory_method": inventory_method,
             "source_amount_byn": _byn_amount(source_amount_byn),
             "conversion": conversion.model_dump(mode="json") if conversion is not None else None}
    if foreign_period:
        basis["expense_lines_byn"] = period_expense_rows_byn(document["expense_lines"], conversion, source_amount_byn)
    return {**calculated, "organization_id": organization_id, "expense_id": expense_id,
            "source_version": data.expected_version, "posting_date": data.posting_date.isoformat(),
            "policy_id": policy.id, "inventory_method": inventory_method,
            "normative_verified": policy.normative_verified,
            "source_amount": document["amount"], "excluded_amount_byn": str(data.excluded_amount_byn),
            "source_amount_byn": _byn_amount(source_amount_byn),
            "conversion": conversion.model_dump(mode="json") if conversion is not None else None,
            **({"expense_lines_byn": basis["expense_lines_byn"]} if foreign_period else {}),
            "classification_evidence": data.classification_evidence, "history": history,
            "basis_digest": checksum(basis), "status": "preview", "source_movements_verified": True,
            "conversion_verified": source_currency == "BYN" or conversion is not None,
            "confirmation_available": False}
