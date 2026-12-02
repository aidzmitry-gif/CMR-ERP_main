"""Return amounts and analytics retain the exact original commercial basis."""
from decimal import Decimal
from types import SimpleNamespace

import pytest

from modules.accounting.fx_return_journal import commercial_blocks
from modules.accounting.late_pool_split_basis import SplitReversalBasis
from modules.accounting.service import AccountingError
from modules.accounting.shipment_preview import FrozenCommercialLine
from modules.accounting.shipment_return_basis import Selection, _verified_foreign_origin, preview
from modules.accounting.shipment_return_posting import _build_blocks, _cumulative_return_amounts
from modules.accounting.shipment_return_split import group_key, split_cost_groups


def test_split_reversal_keeps_opposing_articles_when_original_sale_net_is_zero():
    groups = [
        {"account": "90.4", "dimensions": {"department": dept}, "original_byn": original, "delta_byn": delta}
        for dept, original, delta in (("A", "0.02", "0.00"), ("B", "0.01", "0.00"), ("C", "0.01", "0.01"))
    ]
    dimensions = {"warehouse": "A", "sku": "B", "lot": "C"}
    sale = {"shipment_receipt_id": 1, "source_entry_id": 2, "source_line_id": 3, "amount_byn": "0.00",
            "entry_id": 4, "account": "41.2", "dimensions": dimensions}
    basis = SplitReversalBasis()
    basis.bind_shipments([{"shipment_splits": {1: {
        "receipt_id": 1, "inventory_account": "41.2", "inventory_dimensions": dimensions,
        "destinations": {group_key(row): {"dimensions": row["dimensions"], "booked": (4, debit, debit + 1)}
                         for row, debit in zip(groups, (5, 7, 9), strict=True)},
    }}}])
    basis.add_issue(sale, [{**groups[2], "booked": [4, 9, 10]}], 1)
    returned = {"quality_line_id": 10, "accounting_entry_id": 11, "accounting_line_id": 12}
    posted_groups = [
        {"account": row["account"], "dimensions": row["dimensions"], "original_byn": original, "adjusted_byn": adjusted}
        for row, original, adjusted in zip(groups, ["0.00", "0.00", "0.01"], ["0.00", "0.01", "0.01"], strict=True)
    ]
    record = {"receipt_id": 13, "split_cogs": [{"quality_line_id": 10, "groups": posted_groups}]}
    source = {"split_cost_allocations": groups}
    posted_groups[0]["adjusted_byn"], posted_groups[1]["adjusted_byn"] = "0.01", "0.00"
    with pytest.raises(AccountingError, match="Статьи возврата не сходятся"):
        basis.subtract_return(sale, record, returned, [source], source, 1, previous=0, quantity=1, full=3)
    posted_groups[0]["adjusted_byn"], posted_groups[1]["adjusted_byn"] = "0.00", "0.01"
    basis.subtract_return(sale, record, returned, [source], source, 1, previous=0, quantity=1, full=3)
    by_department = {row["dimensions"]["department"]: row for row in basis.adjustments([sale])}
    assert {dept: (row["side"], row["amount_byn"]) for dept, row in by_department.items()} == {
        "B": ("debit", "0.01"), "C": ("credit", "0.01"),
    }
    assert by_department["B"]["returns"] == [
        {"receipt_id": 13, "entry_id": 11, "line_id": 12, "quality_line_id": 10, "expense_byn": "0.01"},
    ]
    assert by_department["B"]["original_booked"] == (4, 7, 8)
    assert by_department["C"]["original_booked"] == (4, 9, 10)


def test_split_return_reconciles_previous_analytics_and_preserves_negative_increment():
    groups = [
        {"account": "90.4", "dimensions": {"department": department}, "original_byn": original, "delta_byn": delta}
        for department, original, delta in (("A", "0.02", "0.00"), ("B", "0.01", "0.00"), ("C", "0.01", "0.01"))
    ]
    lot = {"original_cogs_byn": "0.04", "posted_late_cost_byn": "0.01",
           "late_cost_sources": [{"split_cost_allocations": groups}]}
    historical = {group_key(groups[1]): [0, 1], group_key(groups[2]): [1, 1]}
    actual = split_cost_groups(lot, 1, 1, 3, historical)
    assert [(row["original_byn"], row["adjusted_byn"]) for row in actual] == [
        ("0.01", "0.01"), ("0.01", "-0.01"), ("0.00", "0.01"),
    ]
    identity = ("line-1", "lot-1", 1)
    row = {
        "line_source": "line-1", "lot": "lot-1", "receipt_line_id": 1, "source_movement_id": 2,
        "quality_line_id": 3, "restored_cost_byn": "0.01", "quantity": "1.00", "split_cogs_groups": actual,
    }
    block, = _build_blocks(
        [], {}, [row], {identity: {"account": "41.2", "dimensions": {"warehouse": "NATIVE"}}},
        {identity: {"account": "41.2"}}, debt_units=0, return_credit=None,
    )[0]
    stock, *cost_rows = block
    assert (stock.side, stock.quantity, stock.amount) == ("debit", Decimal(1), Decimal("0.01"))
    assert [(line.side, line.quantity, line.amount, line.dimensions) for line in cost_rows] == [
        ("credit", None, Decimal("0.01"), {"department": "A"}),
        ("debit", None, Decimal("0.01"), {"department": "B"}),
        ("credit", None, Decimal("0.01"), {"department": "C"}),
    ]
    with pytest.raises(AccountingError, match="ранее проведённых возвратов"):
        split_cost_groups(lot, 1, 1, 3, {group_key(groups[2]): [1, 2]})


def test_valued_lot_return_reuses_booked_analytics_at_each_quantity_boundary():
    groups = [{"account": "90.4", "dimensions": {"department": department}, "original_cents": cents}
              for department, cents in (("A", "2"), ("B", "3"))]
    lot = {"booked_return_groups": groups, "original_cogs_byn": "0.05",
           "posted_late_cost_byn": "0.00", "late_cost_sources": []}
    previous = {}
    for returned, expected in enumerate((("0.00", "0.02"), ("0.01", "0.00"), ("0.01", "0.01"))):
        actual = split_cost_groups(lot, returned, 1, 3, previous)
        assert [(row["original_byn"], row["adjusted_byn"]) for row in actual] == [(amount, amount) for amount in expected]
        for row in actual:
            key = group_key(row)
            cents = int(Decimal(row["original_byn"]) * 100)
            earlier, _ = previous.get(key, (0, 0))
            previous[key] = (earlier + cents, earlier + cents)
    assert previous == {group_key(groups[0]): (2, 2), group_key(groups[1]): (3, 3)}
    with pytest.raises(AccountingError, match="ранее проведённых возвратов"):
        split_cost_groups(lot, 1, 1, 3, {group_key(groups[0]): (1, 1), group_key(groups[1]): (1, 1)})


def test_return_credit_preserves_line_dimensions_and_ignores_legacy_blank_unp():
    original_document = "sales:document:6"
    commercial = [{"line_no": idx, "net_byn": "100.00", "vat_byn": "20.00", "gross_byn": "120.00"}
                  for idx in (1, 2)]
    terms = {idx: FrozenCommercialLine(
        line_no=idx, net_amount="100.00", vat_amount="20.00", vat_rate="20", vat_basis="test",
        buyer_account="62", revenue_account="90.1", vat_revenue_account="90.2", vat_payable_account="68",
        buyer_dimensions={"counterparty": "Buyer", "contract": "Contract-1", "counterparty_unp": " ",
                          "settlement_document": original_document, "department": department},
    ) for idx, department in enumerate(("A", "B"), start=1)}
    identity = {"counterparty": "Buyer", "contract": "Contract-1", "original_invoice_version": "2",
                "original_settlement_document": original_document, "settlement_document": "customer-return-credit:6:8"}
    blocks, costs = _build_blocks(commercial, terms, [], {}, {}, debt_units=6000,
                                  return_credit={"account": "62.2", "dimensions": identity})
    assert costs == []
    lines = [line for block in blocks for line in block]
    debt = [line for line in lines if line.account == "62"]
    credits = [line for line in lines if line.account == "62.2"]
    assert [(line.side, line.amount, line.dimensions["settlement_document"]) for line in debt] == [
        ("credit", Decimal("60.00"), original_document),
    ]
    assert [(line.side, line.amount, line.dimensions) for line in credits] == [
        ("credit", Decimal("60.00"), {**identity, "department": "A"}),
        ("credit", Decimal("120.00"), {**identity, "department": "B"}),
    ]


def test_fractional_weight_across_two_lots_rounds_commercial_amount_once():
    digest = "a" * 64
    lots = [{"line_source": f"source-{idx}", "receipt_line_id": idx, "lot": f"lot-{idx}",
             "shipped_quantity": "0.5", "original_cogs_byn": "0.01"} for idx in (1, 2)]
    basis = {"act_id": 4, "act_digest": digest, "invoice_id": 6, "lines": [{
        "line_no": 1, "unit": "кг", "shipped_quantity": "1.00", "net_byn": "0.04",
        "vat_byn": "0.01", "gross_byn": "0.05", "lots": lots,
    }]}
    def pick(qty):
        command = Selection.model_validate({"act_digest": digest, "lines": [
            {"line_source": lot["line_source"], "receipt_line_id": lot["receipt_line_id"],
             "lot": lot["lot"], "quantity": qty} for lot in lots]})
        return preview(basis, command)
    selected = pick("0.25")
    assert selected["totals"] == {"net_byn": "0.02", "vat_byn": "0.01", "gross_byn": "0.03",
                                  "original_cogs_byn": "0.02"}
    assert selected["selected_lines"][0]["quantity"] == "0.5"
    assert selected["return_history"] == "unverified" and not selected["can_post"]
    assert pick("0.5")["totals"] == {"net_byn": "0.04", "vat_byn": "0.01", "gross_byn": "0.05",
                                      "original_cogs_byn": "0.02"}

def test_late_expense_requires_exact_origin_in_the_selected_act():
    from modules.accounting.shipment_return_basis import attach_late_costs

    origin = "procurement:receipt:12:2:3"
    def lines(identities):
        return [{"sku": "A", "lots": [{"primary_source_line": i, "warehouse": "Минск", "lot": name}
                                      for i, name in identities]}]
    def posting(name):
        return {"side": "credit", "quantity": "1", "dimensions": {"sku": "A", "warehouse": "Минск", "lot": name}}
    pages = [{"entry_id": 81, "posting": {"lines": [posting("A1"), posting("A2")]}}]
    source = {"receipt_id": 12, "receipt_version": 2, "receipt_line_number": 3,
              "shipment_entry_id": 81, "shipment_inventory_line": 1, "amount_byn": "5.32"}
    distinct = lines([(origin, "A1"), (origin, "A2")])
    attach_late_costs(distinct, {81: [source, {**source, "amount_byn": "1.01"}]}, pages)
    a, b = distinct[0]["lots"]
    assert a["posted_late_cost_byn"] == "6.33" and len(a["late_cost_sources"]) == 2
    assert b["posted_late_cost_byn"] == "0.00" and b["late_cost_sources"] == []
    for ambiguous in ([(origin, "A1"), (origin, "A1")], [("procurement:receipt:12:1:3", "A1")], [(origin, "A2")]):
        with pytest.raises(AccountingError, match="однозначно"):
            attach_late_costs(lines(ambiguous), {81: [source]}, pages)
    for invalid in ({"shipment_inventory_line": 3}, {"shipment_entry_id": 83}):
        with pytest.raises(AccountingError, match="не найдена"):
            attach_late_costs(distinct, {81: [{**source, **invalid}]}, pages)
    with pytest.raises(AccountingError, match="не подтверждён"):
        attach_late_costs(distinct, {81: [{"amount_byn":"5.32"}]}, pages)


def test_split_expense_marks_only_the_exact_purchase_and_warehouse_lot():
    from modules.accounting.shipment_return_basis import attach_late_costs

    dims = {"sku": "A", "warehouse": "Минск", "lot": "A1"}
    same_lot_elsewhere = {"sku": "A", "warehouse": "Гомель", "lot": "A1"}
    lots = [{**item, "primary_source_line": "procurement:receipt:12:2:3",
             "line_source": f"physical-{i}", "shipped_quantity": "1", "original_cogs_byn": "0.02"}
            for i, item in enumerate((dims, same_lot_elsewhere))]
    lines = [{"sku": "A", "lots": lots}]
    pages = [{"entry_id": 81, "posting": {"lines": [
        {"side": "credit", "quantity": "1", "dimensions": item} for item in (dims, same_lot_elsewhere)
    ]}}]
    proof = {"receipt_id": 12, "receipt_version": 2, "receipt_line_number": 3, "shipment_entry_id": 81}
    marker = {**proof, "split_inventory_dimensions": dims, "split_line_source": "physical-0", "amount_byn": "-0.01",
              "split_cost_allocations": [{"quantity": "1", "original_byn": "0.02", "delta_byn": "-0.01"}]}
    charge = {**proof, "shipment_inventory_line": 2, "amount_byn": "0.03"}
    attach_late_costs(lines, {81: [marker, charge]}, pages)
    assert lots[0]["posted_late_cost_byn"] == "-0.01" and lots[0]["late_cost_status"] == "requires_split_posting"
    assert lots[1]["posted_late_cost_byn"] == "0.03" and lots[1]["late_cost_sources"] == [charge]
    with pytest.raises(AccountingError, match="отсутствует в исходной выдаче"):
        attach_late_costs(lines, {81: [{**marker, "receipt_version": 1}]}, pages)
    with pytest.raises(AccountingError, match="товар, склад и лот"):
        attach_late_costs(lines, {81: [{**marker, "split_inventory_dimensions": None}]}, pages)


def test_split_expense_requires_matching_movements_for_return():
    from modules.accounting.shipment_late_cost_sources import _split_return_sources

    calculated = {"source_apportionment": [], "pools": [],
                  "destinations": [{"kind": "shipment_split", "identity": 33, "delta_byn": "0.01"}]}
    with pytest.raises(AccountingError, match="не покрывают исходные партии"):
        _split_return_sources(calculated, {33: {81, 82}}, {}, {81, 82})


def test_split_return_uses_signed_physical_amount_and_two_rounded_costs():
    from modules.accounting.shipment_cost_split import split_return_allocations
    from modules.accounting.shipment_return_basis import split_return_delta

    dims = {"sku": "A", "warehouse": "Минск", "lot": "A1"}
    lines = [{"source": f"physical-{i}", "warehouse": "Минск", "sku_code": "A"} for i in range(3)]
    parts = [{"line_source": row["source"], "account": "41.2", "lot": "A1", "expense_account": "90.4",
              "expense_dimensions": {"department": "A" if i < 2 else "B"}, "quantity": quantity, "cost_byn": cost}
             for i, (row, quantity, cost) in enumerate(zip(lines, ("2", "3", "2"), ("0.02", "0.05", "0.03")))]
    snapshot = {"act": {"snapshot": {"lines": lines}}, "mapping": parts,
                "costs": [{"inventory_dimensions": dims, "account": "41.2", "method": "fifo",
                           "issue_quantity": "7", "issue_cost_byn": "0.10",
                           "inventory_layers": [{"source_entry_id": 10, "source_line_id": 11}]}]}

    def basis(cost, origin=10):
        return {"allocation_version": 1, "valuation_method": "fifo", "quantity": "7", "amount_byn": cost,
                "layers": [{"source_entry_id": origin, "source_line_id": 11, "inventory_account": "41.2",
                            "inventory_dimensions": dims, "quantity": "7", "amount_byn": cost}]}
    destinations = [{"account": "90.4", "dimensions": {"department": "B"}, "delta_byn": "0.01"}]
    movement = {"baseline": basis("0.10"), "prospective": basis("0.11"),
                "delta_byn": "0.01", "destinations": destinations}
    allocation = split_return_allocations(snapshot, movement)
    assert [allocation[row["source"]][0]["delta_byn"] for row in lines] == ["0.01", "-0.01", "0.01"]
    middle, = allocation["physical-1"]
    lot = {"original_cogs_byn": middle["original_byn"], "posted_late_cost_byn": middle["delta_byn"],
           "late_cost_status": "requires_split_posting", "line_source": "physical-1", "lot": "A1",
           "receipt_line_id": 11, "shipped_quantity": "3"}
    assert [split_return_delta(lot, previous, 1, 3) for previous in range(3)] == [-1, 1, -1]
    assert split_return_delta(lot, 0, 3, 3) == -1
    command = Selection.model_validate({"act_digest": "a" * 64, "lines": [{
        "line_source": "physical-1", "lot": "A1", "receipt_line_id": 11, "quantity": "1",
    }]})
    result = preview({"act_id": 4, "act_digest": command.act_digest, "invoice_id": 6, "cost_as_of": "2026-09-04",
                      "lines": [{"line_no": 1, "unit": "шт.", "shipped_quantity": "3", "net_byn": "3.00",
                                 "gross_byn": "3.60", "lots": [lot]}]}, command)
    assert (result["totals"]["late_cost_byn"], result["totals"]["cogs_with_late_cost_byn"]) == ("-0.01", "0.01")
    assert result["can_post"] is False
    bad = [{**destinations[0], "dimensions": {"department": "A"}}]
    with pytest.raises(AccountingError, match="не совпадают с проведённым распределением"):
        split_return_allocations(snapshot, {**movement, "destinations": bad})
    with pytest.raises(AccountingError, match="Строка поступления не совпадает"):
        split_return_allocations(snapshot, {**movement, "baseline": basis("0.10", 99), "prospective": basis("0.11", 99)})


def test_quantity_only_return_uses_verified_purchase_for_late_cost():
    from modules.accounting.shipment_cost_split import split_return_allocations

    dimensions = {"warehouse": "Минск", "sku": "A", "lot": "A1"}
    acquisition = {"source_entry_id": 10, "source_line_id": 11}
    act_digest = "a" * 64
    proof = {"entry_id": 10, "line_id": 11, "account": "41.2", "act_digest": act_digest,
             "inventory_dimensions": dimensions, "quantity": "1.00"}
    cost = {"inventory_dimensions": dimensions, "account": "41.2", "method": "fifo",
            "issue_quantity": "1", "issue_cost_byn": "0.00", "inventory_layers": [acquisition],
            "quantity_origin": proof}
    snapshot = {
        "act": {"digest": act_digest, "snapshot": {"lines": [
            {"source": "physical", "warehouse": "Минск", "sku_code": "A"},
        ]}},
        "mapping": [{"line_source": "physical", "account": "41.2", "lot": "A1", "expense_account": "90.4",
                     "expense_dimensions": {"department": "A"}, "quantity": "1.00", "cost_byn": "0.00"}],
        "costs": [cost],
    }

    def basis(amount):
        return {"allocation_version": 1, "valuation_method": "fifo", "quantity": "1", "amount_byn": amount,
                "layers": [{**acquisition, "inventory_account": "41.2", "inventory_dimensions": dimensions,
                            "quantity": "1", "amount_byn": amount}]}

    movement = {"quantity_only": True, "baseline": basis("0.00"), "prospective": basis("10.00"), "delta_byn": "10.00",
                "destinations": [{"account": "90.4", "dimensions": {"department": "A"}, "delta_byn": "10.00"}]}
    [allocation] = split_return_allocations(snapshot, movement)["physical"]
    assert (allocation["original_byn"], allocation["adjusted_byn"], allocation["delta_byn"]) == ("0.00", "10.00", "10.00")

    for changed in ({"line_id": 12}, {"quantity": "2.00"}, {"act_digest": "b" * 64}):
        bad_cost = {**cost, "quantity_origin": {**proof, **changed}}
        with pytest.raises(AccountingError, match="История количества расходится"):
            split_return_allocations({**snapshot, "costs": [bad_cost]}, movement)


def test_foreign_return_from_readmitted_batch_requires_its_exact_admission_and_wms_movement():
    identity = {"admission_id": 8, "quality_line_id": 24, "accounting_receipt_id": 16, "accounting_line_id": 80}
    returned = {**identity, "unit": "шт.", "original_lot": "A", "restored_cost_byn": "12.50"}
    allocation = {"receipt_line_id": 10, "source_movement_id": 20, "qty": "1.00"}
    origins = {("act-line", "B"): ({"kind": "customer_return", "admission_line_id": 9, **identity}, allocation)}
    document_batch = {**allocation, "lot": "B", "primary_source_line": None, "customer_return_origin": returned}
    part = {"source": "act-line"}
    assert _verified_foreign_origin(origins, part, document_batch) == {"customer_return_origin": returned}
    for changed in (
        {"source_movement_id": 21},
        {"customer_return_origin": {**returned, "accounting_line_id": 81}},
        {"qty": "0.5"},
    ):
        with pytest.raises(AccountingError):
            _verified_foreign_origin(origins, part, {**document_batch, **changed})


def test_foreign_return_keeps_currency_amount_even_with_zero_historic_byn_value():
    digest = "c" * 64
    lot = {"line_source": "act-line", "lot": "part", "receipt_line_id": 13}
    basis = {"act_id": 4, "act_digest": digest, "invoice_id": 6, "currency": "USD", "lines": [{
        "line_no": 1, "unit": "шт.", "shipped_quantity": "2",
        "net_byn": "0.00", "vat_byn": "0.00", "gross_byn": "0.00",
        "net_original": "0.01", "vat_original": "0.00", "gross_original": "0.01",
        "lots": [{**lot, "shipped_quantity": "2", "original_cogs_byn": "12.00"}],
    }]}
    selected = preview(basis, Selection(act_digest=digest, lines=[{**lot, "quantity": "1"}]))
    assert selected["currency"] == "USD"
    assert selected["totals"] == {
        "net_byn": "0.00", "vat_byn": "0.00", "gross_byn": "0.00", "original_cogs_byn": "6.00",
        "net_original": "0.01", "vat_original": "0.00", "gross_original": "0.01",
    }


def test_cumulative_fx_return_compensates_rounding_in_both_currencies():
    identity = ("source-A", "lot-A", 13)
    lot = dict(zip(("line_source", "lot", "receipt_line_id"), identity, strict=True))
    basis = {"currency": "EUR", "lines": [{
        "line_no": 1, "shipped_quantity": "3",
        "net_byn": "0.04", "vat_byn": "0.01", "gross_byn": "0.05",
        "net_original": "0.07", "vat_original": "0.02", "gross_original": "0.09",
        "lots": [{**lot, "shipped_quantity": "3", "original_cogs_byn": "0.90", "posted_late_cost_byn": "0.03"}],
    }]}
    quality = [{**lot, "intake_line_id": 6, "expected_quantity": "1"}]
    prior = {
        "prior_quantity": {identity: 1_000_000},
        "prior_commercial": {1: [2, 0, 2]},
        "prior_original": {1: [2, 1, 3]},
        "prior_original_cost": {identity: 30},
        "prior_late_cost": {identity: 1},
    }
    lines, costs = _cumulative_return_amounts(basis, quality, prior)
    assert lines == [{
        "line_no": 1, "previous_quantity": "1", "quantity": "1",
        "net_byn": "0.00", "vat_byn": "0.01", "gross_byn": "0.01",
        "net_original": "0.03", "vat_original": "0.00", "gross_original": "0.03",
    }]
    assert costs[0]["restored_cost_byn"] == "0.31"
    with pytest.raises(AccountingError, match="Кумулятивная сумма"):
        _cumulative_return_amounts(basis, quality, {**prior, "prior_original": {1: [3, 0, 3]}})


def test_fx_journal_reverses_historical_vat_and_splits_debt_from_refund_at_official_rate():
    row = {"line_no": 1, "net_byn": "325.00", "vat_byn": "65.00", "gross_byn": "390.00",
           "gross_original": "120.00"}
    dims = {"vat_rate": "20.00", "vat_basis": "Выпущенный счёт"}
    draft = [
        {"line_no": 1, "role": role, "account": account, "side": side, "currency": "BYN", "dimensions": dims}
        for role, account, side in (
            ("sales_revenue", "90.1", "credit"), ("vat_on_revenue", "90.2", "debit"),
            ("vat_payable", "68.2", "credit"),
        )
    ]
    on = "2026-10-05"
    quote = {"currency": "USD", "date": on, "official_rate": "3.40", "scale": 1, "audit_id": 7}
    settings = SimpleNamespace(gain_account="91.1", gain_dimensions={}, loss_account="91.2", loss_dimensions={})
    settlement = {"currency": "USD", "on": on, "debt_reduction_original": "30.00", "debt_reduction_byn": "102.00",
                  "refund_liability_original": "90.00", "refund_liability_byn": "306.00", "exchange_result_byn": "-18.00"}
    debt = {"settlement_document": "sales:document:1"}
    credit = {"settlement_document": "customer-return-credit:1:2"}
    block, = commercial_blocks([row], draft, settlement, "62", debt, "62.03", credit, quote, settings)
    assert [(line.account, line.side, line.amount, line.original_amount) for line in block] == [
        ("90.1", "debit", Decimal("390.00"), None),
        ("90.2", "credit", Decimal("65.00"), None),
        ("68.2", "debit", Decimal("65.00"), None),
        ("91.2", "debit", Decimal("18.00"), None),
        ("62", "credit", Decimal("102.00"), Decimal("30.00")),
        ("62.03", "credit", Decimal("306.00"), Decimal("90.00")),
    ]
    assert [line.dimensions for line in block[-2:]] == [debt, credit]
    with pytest.raises(AccountingError, match="курсовая разница"):
        commercial_blocks([row], draft, {**settlement, "exchange_result_byn": "18.00"},
                          "62", debt, "62.03", credit, quote, settings)


def test_fx_journal_preserves_positive_nominal_with_zero_or_one_byn_cent():
    rows = [
        {"line_no": number, "net_byn": "0.00", "vat_byn": "0.00", "gross_byn": "0.00", "gross_original": "0.01"}
        for number in (1, 2)
    ]
    on = "2026-10-05"
    quote = {"currency": "EUR", "date": on, "official_rate": "0.40", "scale": 1, "audit_id": 8}
    settings = SimpleNamespace(gain_account="91.1", gain_dimensions={}, loss_account="91.2", loss_dimensions={})
    settlement = {"currency": "EUR", "on": on, "debt_reduction_original": "0.00", "debt_reduction_byn": "0.00",
                  "refund_liability_original": "0.02", "refund_liability_byn": "0.01", "exchange_result_byn": "-0.01"}
    block, = commercial_blocks(rows, [], settlement, "62", {}, "62.03", {}, quote, settings)
    assert [(line.account, line.side, line.amount, line.original_amount) for line in block] == [
        ("91.2", "debit", Decimal("0.01"), None),
        ("62.03", "credit", Decimal("0.01"), Decimal("0.02")),
    ]
    zero = {**settlement, "refund_liability_original": "0.01", "refund_liability_byn": "0.00",
            "exchange_result_byn": "0.00"}
    block, = commercial_blocks(rows[:1], [], zero, "62", {}, "62.03", {}, quote, settings)
    line, = block
    assert (line.account, line.currency, line.amount, line.original_amount) == (
        "62.03", "EUR", Decimal("0.00"), Decimal("0.01"),
    )


@pytest.mark.parametrize(("page_limit", "block_count"), [(1000, 1), (3, 2)])
def test_fx_journal_balances_pages_without_opposite_exchange_entries(page_limit, block_count):
    rows = [
        {"line_no": number, "net_byn": amount, "vat_byn": "0.00", "gross_byn": amount, "gross_original": "0.01"}
        for number, amount in enumerate(("0.03", "0.04"), start=1)
    ]
    draft = [
        {"line_no": row["line_no"], "role": "sales_revenue", "account": "90.1", "side": "credit",
         "currency": "BYN", "dimensions": {}}
        for row in rows
    ]
    on = "2026-10-05"
    quote = {"currency": "EUR", "date": on, "official_rate": "3.20", "scale": 1, "audit_id": 8}
    settings = SimpleNamespace(gain_account="91.1", gain_dimensions={}, loss_account="91.2", loss_dimensions={})
    settlement = {"currency": "EUR", "on": on, "debt_reduction_original": "0.02", "debt_reduction_byn": "0.07",
                  "refund_liability_original": "0.00", "refund_liability_byn": "0.00", "exchange_result_byn": "0.00"}
    blocks = commercial_blocks(rows, draft, settlement, "62", {}, None, {}, quote, settings,
                               max_lines_per_page=page_limit)
    assert len(blocks) == block_count
    assert all(len(block) <= page_limit for block in blocks)
    lines = [line for block in blocks for line in block]
    assert {line.account for line in lines} == {"90.1", "62"}
    assert sum(line.original_amount for line in lines if line.currency == "EUR") == Decimal("0.02")
    assert sum(line.amount for line in lines if line.account == "62" and line.side == "credit") == Decimal("0.07")
    for block in blocks:
        assert sum(line.amount if line.side == "debit" else -line.amount for line in block) == 0
def test_returned_expense_sources_only_attribute_verified_cents():
    from modules.accounting.shipment_return_posting import _returned_expense_amounts

    trace = {"sources": [{"expense_entry_id": 2, "amount_byn": "10.00"}, {"expense_entry_id": 3, "amount_byn": "2.00"}],
             "shipped_quantity": "4", "previous_return_quantity": "1",
             "whole_lot_late_cogs_byn": "12.00", "returned_late_cogs_byn": "6.00"}
    assert _returned_expense_amounts(trace, "2") == {2: "5.00", 3: "1.00"}
    trace.update(sources=[{"expense_entry_id": 2, "amount_byn": "0.01"}, {"expense_entry_id": 3, "amount_byn": "0.01"}],
                 shipped_quantity="2", previous_return_quantity="0", whole_lot_late_cogs_byn="0.02",
                 returned_late_cogs_byn="0.01")
    assert _returned_expense_amounts(trace, "1") == {}
    trace["sources"][1]["expense_entry_id"] = 2
    assert _returned_expense_amounts(trace, "1") == {2: "0.01"}
    trace["sources"][1]["expense_entry_id"] = 3
    trace["split_original_byn"] = "0.04"
    assert _returned_expense_amounts(trace, "1") == {}
    trace["returned_late_cogs_byn"] = "0.02"
    assert _returned_expense_amounts(trace, "2") == {2: "0.01", 3: "0.01"}
