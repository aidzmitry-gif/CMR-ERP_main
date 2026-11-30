"""Value a physical shipment from the amounts saved in the issued invoice."""

import re
from collections import defaultdict

_FIXED = re.compile(r"([0-9]{1,18})(?:\.([0-9]{1,2}))?", re.ASCII)


def _units(value):
    match = _FIXED.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError("Для расчёта нужны точные суммы и количества из сохранённых документов.")
    return int(match[1]) * 100 + int((match[2] or "").ljust(2, "0"))


def signed_cost_units(value):
    """Read a signed COGS adjustment without changing other money parsers."""
    if isinstance(value, str) and value.startswith("-"):
        return -_units(value[1:])
    return _units(value)


def _text(units):
    sign = "-" if units < 0 else ""
    whole, cents = divmod(abs(units), 100)
    return f"{sign}{whole}.{cents:02}"


def _proportion(amount, count, denominator):
    # All operands are nonnegative integers; ties round up exactly.
    return (2 * amount * count + denominator) // (2 * denominator)


def _totals(rows, lines):
    quantities = defaultdict(int)
    for row in rows:
        number = row.get("line_no")
        sku_code = row.get("sku_code")
        if (type(number) is not int or number not in lines or not isinstance(sku_code, str) or not sku_code
                or sku_code != lines[number]["sku_code"]):
            raise ValueError("Строка отгрузки не совпадает с выпущенным счётом.")
        qty = _units(row.get("qty"))
        if not qty:
            raise ValueError("Количество в акте отгрузки должно быть больше нуля.")
        quantities[number] += qty
    return quantities


def _cumulative(qty, invoice_qty, net, gross):
    gross_to_date = _proportion(gross, qty, invoice_qty)
    # Split the cumulative gross: within a partial shipment net and tax add
    # up to that gross, and across all shipments every saved component ties.
    net_to_date = _proportion(net, gross_to_date, gross) if gross else 0
    return net_to_date, gross_to_date - net_to_date, gross_to_date


def calculate(invoice, current_lines, previous_lines):
    lines = {}
    invoice_gross = 0
    for row in invoice["lines"]:
        number = row.get("line_no")
        if (type(number) is not int or number <= 0 or number in lines
                or row.get("currency") != invoice["currency"]):
            raise ValueError("Не удалось однозначно сопоставить строки выпущенного счёта.")
        qty, net, tax, gross = (_units(row.get(key)) for key in ("qty", "net", "tax", "total"))
        if not qty or net + tax != gross:
            raise ValueError("Количество или суммы в сохранённой строке счёта не сходятся.")
        invoice_gross += gross
        lines[number] = {**row, "quantity_units": qty, "net_units": net, "gross_units": gross}
    if not lines or invoice_gross != _units(invoice["amount"]):
        raise ValueError("Итог счёта не сходится с его сохранёнными строками.")

    before = _totals(previous_lines, lines)
    current = _totals(current_lines, lines)
    if not current or any(before[n] + current[n] > lines[n]["quantity_units"] for n in before.keys() | current.keys()):
        raise ValueError("Количество по актам превышает количество выпущенного счёта или акт пуст.")

    amounts = []
    sums = [0, 0, 0]
    for number in sorted(n for n in current if current[n]):
        row = lines[number]
        start = _cumulative(before[number], row["quantity_units"], row["net_units"], row["gross_units"])
        end = _cumulative(before[number] + current[number], row["quantity_units"], row["net_units"], row["gross_units"])
        deltas = [b - a for a, b in zip(start, end, strict=True)]
        sums = [a + b for a, b in zip(sums, deltas, strict=True)]
        amounts.append({"line_no": number, "sku_code": row["sku_code"], "quantity": _text(current[number]),
                        "previous_quantity": _text(before[number]), "invoice_quantity": row["qty"],
                        **_money(deltas)})
    return {"currency": invoice["currency"], "lines": amounts, "totals": _money(sums)}


def _money(amounts):
    return dict(zip(("net", "tax", "gross"), map(_text, amounts), strict=True))
