"""Trace signed shipment groups for a read-only FIFO expense reversal."""

from modules.accounting import service
from modules.accounting.shipment_preview import canonical
from modules.accounting.shipment_return_split import _at_boundary, group_key
from modules.accounting.shipment_source_valuation import _text, signed_cost_units


def _origin(sale):
    return sale["shipment_receipt_id"], sale["source_entry_id"], sale["source_line_id"]


def _returned_groups(costs, previous, quantity, full):
    start = _at_boundary(costs, previous, full)
    end = _at_boundary(costs, previous + quantity, full)
    return [after - before for before, after in zip(start, end, strict=True)]


class SplitReversalBasis:
    def __init__(self):
        self.issues = {}
        self.booked = {}

    def bind_shipments(self, pools):
        for pool in pools:
            for split in pool["shipment_splits"].values():
                identity = split["receipt_id"], split["inventory_account"], canonical(split["inventory_dimensions"])
                groups = split["destinations"]
                if self.booked.setdefault(identity, groups) != groups:
                    raise service.AccountingError("Одной партии выдачи соответствуют разные статьи.")

    def add_issue(self, sale, destinations, sign):
        identity = _origin(sale)
        known = self.booked.get((sale["shipment_receipt_id"], sale["account"], canonical(sale["dimensions"])), {})
        deltas = {}
        for row in destinations:
            key = group_key(row)
            booked = tuple(row["booked"]) if row["booked"] is not None else None
            if key in deltas or key not in known or known[key]["booked"] != booked:
                raise service.AccountingError("Статьи расхода не совпадают с проверенными страницами выдачи.")
            deltas[key] = sign * signed_cost_units(row["delta_byn"])
        groups = {key: {"account": key[0], "dimensions": row["dimensions"], "original_booked": row["booked"],
                        "cents": deltas.get(key, 0), "returns": []}
                  for key, row in known.items()}
        if identity in self.issues:
            raise service.AccountingError("Статьи одной выдачи повторены в расчёте сторно.")
        self.issues[identity] = groups

    def subtract_return(self, sale, record, returned, sources, selected_source, amount, *, previous, quantity, full):
        groups = [row["groups"] for row in record.get("split_cogs", ())
                  if row["quality_line_id"] == returned["quality_line_id"]]
        if len(groups) != 1:
            raise service.AccountingError("Не найдены проведённые статьи возвращённой партии.")
        posted, = groups
        parts = selected_source["split_cost_allocations"]
        keys = [group_key(row) for row in parts]
        original = [signed_cost_units(row["original_byn"]) for row in parts]
        adjusted = original.copy()
        for source in sources:
            allocations = source.get("split_cost_allocations", ())
            if ([group_key(row) for row in allocations] != keys
                    or [signed_cost_units(row["original_byn"]) for row in allocations] != original):
                raise service.AccountingError("Статьи расходов относятся к разным основаниям возврата.")
            for index, row in enumerate(allocations):
                adjusted[index] += signed_cost_units(row["delta_byn"])
        without_expense = [value - signed_cost_units(row["delta_byn"])
                           for value, row in zip(adjusted, parts, strict=True)]
        if not keys or min(*original, *adjusted, *without_expense) < 0:
            raise service.AccountingError("Стоимость одной из статей возврата не подтверждена.")
        original_return = _returned_groups(original, previous, quantity, full)
        adjusted_return = _returned_groups(adjusted, previous, quantity, full)
        alternative_return = _returned_groups(without_expense, previous, quantity, full)
        expected = list(zip(original_return, adjusted_return, strict=True))
        actual = [(signed_cost_units(row["original_byn"]), signed_cost_units(row["adjusted_byn"])) for row in posted]
        returned_cents = [updated - alternative for updated, alternative in
                          zip(adjusted_return, alternative_return, strict=True)]
        issue = self.issues[_origin(sale)]
        if (keys != [group_key(row) for row in posted] or set(keys) - issue.keys() or actual != expected
                or sum(returned_cents) != amount):
            raise service.AccountingError("Статьи возврата не сходятся с возвращённой долей расхода.")
        return_link = {"receipt_id": record["receipt_id"], "entry_id": returned["accounting_entry_id"],
                       "line_id": returned["accounting_line_id"], "quality_line_id": returned["quality_line_id"]}
        for key, cents in zip(keys, returned_cents, strict=True):
            if cents:
                group = issue[key]
                group["cents"] -= cents
                group["returns"].append({**return_link, "expense_byn": _text(cents)})

    def adjustments(self, sales):
        result = []
        for sale in sales:
            groups = self.issues.get(_origin(sale))
            if groups is None or sum(row["cents"] for row in groups.values()) != signed_cost_units(sale["amount_byn"]):
                raise service.AccountingError("Статьи сторно не сходятся с остатком расхода в продаже.")
            for group in groups.values():
                if (cents := group["cents"]) != 0:
                    result.append({
                        "kind": "sold",
                        "account": group["account"],
                        "dimensions": group["dimensions"],
                        "side": "credit" if cents > 0 else "debit",
                        "amount_byn": _text(abs(cents)),
                        "shipment_receipt_id": sale["shipment_receipt_id"],
                        "shipment_entry_id": sale["entry_id"],
                        "inventory_source_entry_id": sale["source_entry_id"],
                        "inventory_source_line_id": sale["source_line_id"],
                        "acquisition_entry_id": sale.get("acquisition_entry_id", sale["source_entry_id"]),
                        "acquisition_line_id": sale.get("acquisition_line_id", sale["source_line_id"]),
                        "original_booked": group["original_booked"],
                        "returns": group["returns"],
                    })
        return result
