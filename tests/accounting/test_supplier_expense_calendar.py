from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from modules.accounting.supplier_expense_calendar import _payable


def expense_group(movements, **changes):
    expense = {"entry_id": 1, "source": "procurement:additional-expense:7", "source_version": 1,
               "operation": "inventory_late_cost", "side": "credit", "kind": "posting", "amount_byn": "100.00",
               "date": "2026-09-10"}
    return {"key": "synthetic-key", "counterparty": "Synthetic supplier", "contract": "Contract 01",
            "account": "60", "document": "Inv-01", "currencies": ["BYN"], "balance_kind": "payable",
            "closing_byn": "-30.00", "movements": [expense, *movements], **changes}


@pytest.mark.parametrize(("additional", "reversed_entries"), [
    ({"entry_id": 3, "source": "procurement:additional-expense:8", "source_version": 1,
      "operation": "inventory_late_cost", "side": "credit", "kind": "posting", "date": "2026-09-21"}, {1}),
    ({"entry_id": 3, "operation": "manual", "side": "debit", "kind": "posting"}, set()),
])
def test_unreconciled_history_does_not_assign_payment_to_a_specific_expense(additional, reversed_entries):
    payment = {"entry_id": 2, "operation": "bank_settlement", "side": "debit", "kind": "bank_payment",
               "date": "2026-09-20", "amount_byn": "70.00"}
    row = _payable(expense_group([payment, additional]), date(2026, 9, 30), reversed_entries, {}, {}, {}, {},
                   {1: date(2026, 9, 10), 3: date(2026, 9, 21)}, returns={})
    assert row["status"] == "requires_reconciliation"
    assert row["source"] is None and row["outstanding"] is None
    assert row["book_amount_byn"] == "30.00"
    assert row["payments"][0]["settled_original"] is None


def test_foreign_bank_carrying_adjustment_is_not_another_expense_or_cash_movement():
    payment = {"entry_id": 2, "operation": "bank_settlement", "side": "debit", "kind": "bank_payment",
               "date": "2026-09-20", "amount_byn": "60.00", "original_amount": "20.00"}
    adjustment = {**payment, "side": "credit", "kind": "posting", "amount_byn": "5.00"}
    row = _payable(expense_group([payment, adjustment], currencies=["USD"], foreign_supplier_expense_balances={
        "USD": "10.00"}), date(2026, 9, 30), set(), {}, payment_evidence("Synthetic supplier", "USD"), {}, {},
        {1: date(2026, 9, 10)}, returns={})
    assert (row["status"], row["currency"], row["outstanding"]) == ("undated", "USD", "10.00")
    assert [payment["settled_original"] for payment in row["payments"]] == ["20.00"]


def payment_evidence(payer_name, currency):
    on = date(2026, 9, 20)
    actual = SimpleNamespace(direction="payment", payer_name=payer_name, payer_unp="100100100", currency=currency,
                             amount=Decimal("60.00"), ext_id="statement-1", occurred_on=on)
    receipt = SimpleNamespace(source_transaction_id=4, amount=actual.amount, source_ext_id=actual.ext_id,
                              operation_date=on, posting_date=on, settlement_account="60")
    return {2: (receipt, actual)}


@pytest.mark.parametrize(("name", "expense_on", "expense_posted_on", "alias"), [
    ("Another supplier", date(2026, 9, 10), "2026-09-10", "Inv-01"),
    ("Synthetic supplier", date(2026, 9, 21), "2026-09-21", "Inv-01"),
    ("Synthetic supplier", date(2026, 9, 10), "2026-09-21", "Inv-01"),
    ("Synthetic supplier", date(2026, 9, 10), "2026-09-10", "Other invoice"),
])
def test_conflicting_payment_keeps_zero_balance_in_the_reconciliation_queue(name, expense_on, expense_posted_on, alias):
    payment = {"entry_id": 2, "operation": "bank_settlement", "side": "debit", "kind": "bank_payment",
               "date": "2026-09-20", "amount_byn": "60.00",
               "dimensions": {"settlement_document_number": alias}}
    group = expense_group([payment], closing_byn="0.00", balance_kind="settled")
    group["movements"][0]["date"] = expense_posted_on
    row = _payable(group, date(2026, 9, 30), set(), {}, payment_evidence(name, "BYN"), {}, {}, {1: expense_on}, returns={})
    assert row["status"] == "requires_reconciliation"
    assert row["payments"][0]["evidence_status"] == "statement_conflict"
    assert row["payments"][0]["settled_original"] is None
    assert row["reconciliation_bank_payments"] == [{"entry_id": 2, "bank_source_id": 4, "posting_date": "2026-09-20"}]


def test_advance_offset_without_its_bank_receipt_does_not_hide_the_closed_balance():
    offset = {"entry_id": 2, "operation": "settlement_offset", "side": "debit", "kind": "advance_offset",
              "date": "2026-09-20", "amount_byn": "100.00"}
    group = expense_group([offset], closing_byn="0.00", balance_kind="settled")
    row = _payable(group, date(2026, 9, 30), set(), {}, {}, {}, {}, {1: date(2026, 9, 10)}, returns={})
    assert row["status"] == "requires_reconciliation"
    assert row["payments"][0]["settlement_kind"] == "supplier_advance"
    assert row["payments"][0]["evidence_status"] == "journal_only"
