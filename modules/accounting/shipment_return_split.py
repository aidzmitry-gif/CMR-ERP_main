"""Determine exact expense groups for one partial return from an analytical FIFO issue."""
from modules.accounting import service
from modules.accounting.shipment_preview import canonical
from modules.accounting.shipment_source_valuation import (
    _proportion,
    _text,
    _units,
    signed_cost_units,
)

RULE = "shipment-return-split-v1"
PHYSICAL_FREIGHT_RULE = "ordered_receipt_cost_v1"


def group_key(row):
    return row["account"], canonical(row["dimensions"])


def _at_boundary(amounts, quantity, full):
    total = sum(amounts)
    if not total:
        return [0] * len(amounts)
    target = _proportion(total, quantity, full)
    prefix = recorded = 0
    result = []
    for amount in amounts:
        prefix += amount
        rounded = target * prefix // total
        result.append(rounded - recorded)
        recorded = rounded
    return result


def split_cost_groups(lot, previous, quantity, full, historical, *, compensated_history=False):
    if group := lot.get("physical_freight_group"):
        original = int(group["original_cents"])
        adjusted = int(group["adjusted_cents"])
        if (lot.get("booked_return_groups") or lot.get("embedded_expense_reversals") or min(original, adjusted) < 0
                or original != _units(lot["original_cogs_byn"])
                or adjusted-original != signed_cost_units(lot["posted_late_cost_byn"])
                or not 0 <= previous < previous + quantity <= full):
            raise service.AccountingError("Стоимость приёмки и проведённая доля доставки не сходятся.")
        return _group_deltas([group], [original], [adjusted], previous, quantity, full, historical)
    if groups := lot.get("booked_return_groups"):
        if (lot["late_cost_sources"] or lot.get("reversed_late_cost_sources")
                or lot.get("embedded_expense_reversals") or signed_cost_units(lot["posted_late_cost_byn"])):
            raise service.AccountingError("По партии с восстановленной оценкой требуется сверить последующий расход.")
        cents = [int(group["original_cents"]) for group in groups]
        keys = [group_key(group) for group in groups]
        if (len(set(keys)) != len(keys) or min(cents) < 0 or sum(cents) != _units(lot["original_cogs_byn"])
                or not 0 <= previous < previous + quantity <= full):
            raise service.AccountingError("Проведённые статьи себестоимости партии не сходятся.")
        return _group_deltas(groups, cents, cents, previous, quantity, full, historical)
    sources = lot["late_cost_sources"]
    reversed_sources = lot.get("reversed_late_cost_sources", ())
    compensated = len(reversed_sources) == 1 and not sources and "split_cost_allocations" in reversed_sources[0]
    if compensated:
        # The previously authenticated historical receipts retain both group vectors.
        # With the only expense reversed, their carrying costs are back at the original vector.
        sources = reversed_sources
        historical = {key: (amounts[0], amounts[0]) for key, amounts in historical.items()}
    if (not sources or any("split_cost_allocations" not in source for source in sources)
            or lot.get("embedded_expense_reversals")
            or (reversed_sources and not (compensated or compensated_history))):
        raise service.AccountingError("Для партии требуется сверить разные основания поправок себестоимости.")
    first = sources[0]["split_cost_allocations"]
    keys = [group_key(row) for row in first]
    originals = [_units(row["original_byn"]) for row in first]
    adjusted = originals.copy()
    if not keys or len(set(keys)) != len(keys) or not 0 <= previous < previous + quantity <= full:
        raise service.AccountingError("Расходы возврата не имеют точной аналитики или количества.")
    for source in sources:
        parts = source["split_cost_allocations"]
        if [group_key(row) for row in parts] != keys or [_units(row["original_byn"]) for row in parts] != originals:
            raise service.AccountingError("Поправки относятся к разным основаниям себестоимости выдачи.")
        if not compensated:
            adjusted = [amount + signed_cost_units(row["delta_byn"]) for amount, row in zip(adjusted, parts, strict=True)]
    if (min(adjusted) < 0 or sum(originals) != _units(lot["original_cogs_byn"])
            or sum(adjusted) - sum(originals) != signed_cost_units(lot["posted_late_cost_byn"])):
        raise service.AccountingError("Статьи возврата не сходятся с полной скорректированной стоимостью.")

    return _group_deltas(first, originals, adjusted, previous, quantity, full, historical)


def _group_deltas(groups, originals, adjusted, previous, quantity, full, historical):
    keys = [group_key(row) for row in groups]
    before_original = _at_boundary(originals, previous, full)
    before_adjusted = _at_boundary(adjusted, previous, full)
    expected = {key: (original, updated) for key, original, updated in
                zip(keys, before_original, before_adjusted, strict=True) if original or updated}
    if {key: tuple(amounts) for key, amounts in historical.items() if any(amounts)} != expected:
        raise service.AccountingError("Статьи ранее проведённых возвратов не совпадают с расчётной границей.")
    end_original = _at_boundary(originals, previous + quantity, full)
    end_adjusted = _at_boundary(adjusted, previous + quantity, full)
    return [{
        "account": row["account"], "dimensions": row["dimensions"],
        "original_byn": _text(end_a - start_a), "adjusted_byn": _text(end_b - start_b),
    } for row, start_a, end_a, start_b, end_b in
        zip(groups, before_original, end_original, before_adjusted, end_adjusted, strict=True)]
