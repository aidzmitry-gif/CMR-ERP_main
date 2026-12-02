from decimal import Decimal

import pytest

from modules.accounting.quantity_expense_disposition import project_disposition


def _sale_snapshot(dimensions, quantities):
    total = sum(map(Decimal, quantities))
    rows = [{"line_source": f"row-{index}", "account": "41", "lot": dimensions["lot"], "quantity": quantity,
             "expense_account": "90.4", "expense_dimensions": {"department": str(index)}, "cost_byn": "0.00"}
            for index, quantity in enumerate(quantities, 1)]
    return {
        "costs": [{"account": "41", "inventory_dimensions": dimensions, "method": "fifo", "issue_cost_byn": "0.00",
                   "issue_quantity": str(total)}],
        "act": {"snapshot": {"lines": [{"source": row["line_source"], "warehouse": dimensions["warehouse"],
                                        "sku_code": dimensions["sku"]} for row in rows]}},
        "mapping": rows,
    }


@pytest.mark.parametrize(("quantities", "returned_source", "returned_qty", "cents", "expected"), [
    (("1", "1"), "row-1", "1", 1, {"row-2": 1, "stock": 0}),
    (("1", "1"), "row-2", "1", 1, {"row-1": 0, "stock": 1}),
    (("357931258973.12",), "row-1", "178965629486.56", 1000000000000001,
     {"row-1": 500000000000000, "stock": 500000000000001}),
])
def test_expense_uses_exact_issue_order_and_return_boundary(quantities, returned_source, returned_qty, cents, expected):
    dimensions = {"warehouse": "MAIN", "sku": "ITEM", "lot": "lot-1"}
    stock_dimensions = {**dimensions, "lot": "return:11"}
    total = sum(map(Decimal, quantities))
    kept = total - Decimal(returned_qty)
    sold = {"kind": "sale", "id": 1, "bucket": 0, "dimensions": dimensions, "quantity": str(total)}
    returned = {"kind": "return", "id": 11, "bucket": 0, "parent_kind": "sale", "parent_id": 1,
                "parent_bucket": 0, "dimensions": stock_dimensions, "quantity": returned_qty,
                "line_source": returned_source}
    stocked = {"kind": "stock", "id": 21, "bucket": 0, "parent_kind": "return", "parent_id": 11,
               "parent_bucket": 0, "dimensions": stock_dimensions, "quantity": returned_qty}
    graph = {"account": "41", "history": [sold, returned, stocked], "sold_quantity": str(kept),
             "stock_quantity": returned_qty, "pending_quantity": 0}
    result = project_disposition(graph, {1: _sale_snapshot(dimensions, quantities)}, cents)
    assert {row.get("line_source", row["kind"]): row["cents"] for row in result} == expected
    assert all(type(row["cents"]) is int for row in result)


def test_three_resales_use_the_remaining_lot_value_each_time():
    original = {"warehouse": "MAIN", "sku": "ITEM", "lot": "lot-1"}
    returned = {**original, "lot": "return:11"}
    history = [
        {"kind": "sale", "id": 1, "bucket": 0, "dimensions": original, "quantity": "3"},
        {"kind": "return", "id": 11, "bucket": 0, "parent_kind": "sale", "parent_id": 1,
         "parent_bucket": 0, "dimensions": returned, "quantity": "3", "line_source": "row-1"},
        {"kind": "stock", "id": 21, "bucket": 0, "parent_kind": "return", "parent_id": 11,
         "parent_bucket": 0, "dimensions": returned, "quantity": "3"},
        *[{"kind": "sale", "id": id_, "bucket": 21, "parent_kind": "stock", "parent_id": 21,
           "parent_bucket": 0, "dimensions": returned, "quantity": "1"} for id_ in (2, 3, 4)],
    ]
    graph = {"account": "41", "history": history, "sold_quantity": "3", "stock_quantity": 0, "pending_quantity": 0}
    snapshots = {1: _sale_snapshot(original, ("3",)),
                 **{id_: _sale_snapshot(returned, ("1",)) for id_ in (2, 3, 4)}}
    result = project_disposition(graph, snapshots, 2)
    assert [(row["id"], row["cents"]) for row in result] == [(2, 1), (3, 1), (4, 0)]


def test_priced_sale_reallocates_two_new_cents_against_its_booked_analytics():
    dimensions = {"warehouse": "MAIN", "sku": "ITEM", "lot": "return:11"}
    snapshot = _sale_snapshot(dimensions, ("1", "1", "1"))
    snapshot["costs"][0]["issue_cost_byn"] = "0.02"
    for row, booked in zip(snapshot["mapping"], ("0.00", "0.01", "0.01"), strict=True):
        row["cost_byn"] = booked
    sale = {"kind": "sale", "id": 1, "bucket": 0, "priced": True, "dimensions": dimensions, "quantity": "3"}
    graph = {"account": "41", "history": [sale], "sold_quantity": 3, "stock_quantity": 0, "pending_quantity": 0}
    distributed = project_disposition(graph, {1: snapshot}, 2)
    assert [(row["line_source"], row["cents"]) for row in distributed] == [
        ("row-1", 1), ("row-2", 0), ("row-3", 1),
    ]


def test_second_increment_moves_to_third_of_three_returned_lines():
    dimensions = {"warehouse": "MAIN", "sku": "ITEM", "lot": "return:11"}
    snapshot = _sale_snapshot(dimensions, ("1", "1", "1"))
    snapshot["costs"][0]["issue_cost_byn"] = "0.05"
    for row, amount in zip(snapshot["mapping"], ("0.01", "0.02", "0.02"), strict=True):
        row["cost_byn"] = amount
    sale = {"kind": "sale", "id": 1, "bucket": 0, "priced": True, "dimensions": dimensions, "quantity": "3"}
    history = [sale]
    for index in range(1, 4):
        stocked = {**dimensions, "lot": f"return:{20+index}"}
        history.extend([
            {"kind": "return", "id": 10+index, "bucket": 0, "parent_kind": "sale", "parent_id": 1,
             "parent_bucket": 0, "line_source": f"row-{index}", "dimensions": stocked, "quantity": "1"},
            {"kind": "stock", "id": 20+index, "bucket": 0, "parent_kind": "return", "parent_id": 10+index,
             "parent_bucket": 0, "dimensions": stocked, "quantity": "1"},
        ])
    graph = {"account": "41", "history": history, "sold_quantity": 0, "stock_quantity": 3, "pending_quantity": 0}
    assert [row["cents"] for row in project_disposition(graph, {1: snapshot}, 1)] == [1, 0, 0]
    sale["previous_freight"] = {"row-1": 1}
    assert [row["cents"] for row in project_disposition(graph, {1: snapshot}, 1)] == [0, 0, 1]
    sale["previous_freight"] = {"row-2": 1}
    with pytest.raises(ValueError, match="расходятся с накопленной стоимостью"):
        project_disposition(graph, {1: snapshot}, 1)
