import pytest

from modules.accounting.shipment_source_valuation import calculate


def invoice(qty="10.00", net="833.33", tax="166.67", gross="1000.00"):
    return {"currency": "BYN", "amount": gross, "lines": [
        {"line_no": 1, "sku_code": "SKU", "qty": qty, "net": net, "tax": tax, "total": gross, "currency": "BYN"},
    ]}


def line(qty, sku="SKU"):
    return {"line_no": 1, "sku_code": sku, "qty": qty}


def test_price_with_vat_survives_partial_shipments_to_the_cent():
    amounts = []
    previous = []
    for current in ([line("2.00"), line("2.00")], [line("4.00")], [line("2.00")]):
        amounts.append(calculate(invoice(), current, previous)["totals"])
        previous.extend(current)
    assert amounts == [
        {"net": "333.33", "tax": "66.67", "gross": "400.00"},
        {"net": "333.33", "tax": "66.67", "gross": "400.00"},
        {"net": "166.67", "tax": "33.33", "gross": "200.00"},
    ]


def test_fractional_shipments_never_create_negative_pennies():
    source = invoice("0.03", "0.01", "0.01", "0.02")
    amounts = [calculate(source, [line("0.01")], [line("0.01")] * n)["totals"] for n in range(3)]
    assert amounts == [
        {"net": "0.01", "tax": "0.00", "gross": "0.01"},
        {"net": "0.00", "tax": "0.00", "gross": "0.00"},
        {"net": "0.00", "tax": "0.01", "gross": "0.01"},
    ]
    assert calculate(invoice("1.00", "0.00", "0.00", "0.00"), [line("1.00")], [])["totals"] == {
        "net": "0.00", "tax": "0.00", "gross": "0.00",
    }


@pytest.mark.parametrize("current,previous,message", [
    ([line("4.01")], [line("6.00")], "превышает"),
    ([line("1.00")], [line("1.00", "OTHER")], "не совпадает"),
    ([line("1.000")], [], "точные"),
    ([line("0.00")], [], "больше нуля"),
])
def test_bad_source_evidence_refuses_valuation(current, previous, message):
    with pytest.raises(ValueError, match=message):
        calculate(invoice(), current, previous)
