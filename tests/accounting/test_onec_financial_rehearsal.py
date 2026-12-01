import json
from copy import deepcopy
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from modules.accounting import onec_balance_rehearsal
from modules.accounting.onec_financial_rehearsal import account_reconciliation, reconcile
from modules.accounting.onec_ledger_source import EMPTY_REF

MONTH = "2026-07"
UNP = "123456789"


@pytest.fixture
def history():
    book = {"scope": {"authorizedUNP": UNP}, "source": {"ledger": []}}
    closing = {"sourceOperations": []}
    report = {"opening_movements": [{"account": "99.01", "side": "credit", "amount": "10.00"}], "movements": []}
    for debit, credit, cents, transfer in (
        ("62.01", "90.01.1", 1500, False),
        ("62.01", "90.01.1", -300, False),
        ("90.02", "68.02.1", 250, False),
        ("90.02", "68.02.1", -50, False),
        ("90.04.1", "41.01", 600, False),
        ("90.04.1", "41.01", -100, False),
        ("90.05.1", "44.01", 100, False),
        ("90.06.1", "44.01", 50, False),
        ("44.01", "60.01", 150, False),
        ("52", "91.01", 75, False),
        ("91.04", "52", 25, False),
        ("90.11", "99.01", 350, True),
        ("91.05", "99.01", 50, True),
        ("99.01", "68.03.1", 80, False),
    ):
        base = {"recorderType": "Document_fixture", "recorder": str(uuid4())}
        sides = {side: {"account": acct, "accountRef": acct, "dimensions": []}
                 for side, acct in (("Dr", debit), ("Cr", credit))}
        book["source"]["ledger"].append({**base, "line": 1, "period": MONTH + "-25T00:00:00",
                                         "bynCents": cents, "sides": sides})
        if transfer:
            closing["sourceOperations"].append({**base, "class": "financial_result"})
        for side, opposite, acct in (("debit", "credit", debit), ("credit", "debit", credit)):
            row = {"date": MONTH + "-25", "account": acct, "side": side if cents >= 0 else opposite,
                   "amount": str(Decimal(abs(cents)) / 100)}
            if cents < 0:
                row["storno"] = {"side": side, "amount": str(Decimal(cents) / 100)}
            report["movements"].append(row)
    account_control = {
        "41.01": (0, 0, 500, -500), "44.01": (0, 150, 150, 0), "52": (0, 75, 25, 50),
        "60.01": (0, 0, 150, -150), "62.01": (0, 1200, 0, 1200), "68.02.1": (0, 0, 200, -200),
        "68.03.1": (0, 0, 80, -80), "90.01.1": (0, 0, 1200, -1200), "90.02": (0, 200, 0, 200),
        "90.04.1": (0, 500, 0, 500), "90.05.1": (0, 100, 0, 100), "90.06.1": (0, 50, 0, 50),
        "90.11": (0, 350, 0, 350), "91.01": (0, 0, 75, -75), "91.04": (0, 25, 0, 25),
        "91.05": (0, 50, 0, 50), "99.01": (-1000, 80, 400, -1320),
    }
    accounts = {code: {**{key: [value, 0, 0]
                         for key, value in zip(("openingNet", "turnoverDr", "turnoverCr", "closingNet"), values,
                                               strict=True)}, "offBalance": False}
                for code, values in account_control.items()}
    control = {"format": 1, "organizationUNP": UNP, "months": {MONTH: {"accounts": accounts}}}
    return {"book": book, "closing": closing}, control, report


def test_result_excludes_opening_and_uses_native_storno_once(history):
    payload, control, report = history
    result, account_rows = reconcile(payload, control, (MONTH,), report)
    totals = result["totals"]
    assert totals["net_sales"] == 1000 and totals["gross_profit"] == 500
    assert totals["profit_before_tax"] == 400 and totals["net_profit"] == 320
    assert totals["opening_99_01_credit_net"] == 1000 and totals["closing_99_01_credit_net"] == 1320
    assert len(account_rows[0]["accounts"]) == 17
    assert [row["report_cents"] for row in result["details"] if row["report_cents"] < 0] == [-300, -50, -100]


def test_missing_transfer_receipt_and_mismatched_opening_hold_close(history):
    payload, control, report = history
    changed = deepcopy(report)
    changed["opening_movements"][0]["amount"] = "0.00"
    with pytest.raises(ValueError, match=r"99\.01 differs"):
        account_reconciliation(changed, control, (MONTH,), UNP)
    payload["closing"]["sourceOperations"].pop()
    with pytest.raises(ValueError, match=r"unclassified financial-result posting on 91\.05"):
        reconcile(payload, control, (MONTH,), report)


def test_balance_uses_configured_analytics_and_checks_all_source_resources():
    chart = {
        "account-ref": {"Code": "52", "OffBalance": False, "ExtDimensionTypes": [
            {"ExtDimensionType_Key": "bank", "TurnoversOnly": False},
            {"ExtDimensionType_Key": "article", "TurnoversOnly": True},
            {"ExtDimensionType_Key": "contract", "TurnoversOnly": False},
        ]},
    }
    bank = ["bank", "Catalog_Bank", "bank-ref"]
    opening = SimpleNamespace(
        side="debit", amount=Decimal("10.00"), original_amount=Decimal("2.00"), quantity=Decimal("3.000"),
        dimensions={"onec_account": "account-ref", "onec_currency": "currency-ref",
                    "onec_analytic_1": json.dumps(bank), "onec_analytic_3": json.dumps(["contract", "", None])},
    )
    posting = SimpleNamespace(dimensions={
        **opening.dimensions, "onec_analytic_2": json.dumps(["article", "Catalog_CashArticle", "operating"]),
        "onec_analytic_3": json.dumps(["contract", "Undefined", ""]),
    })
    entry = SimpleNamespace(posting_date=date(2026, 7, 3))
    movements = [(entry, posting, ("debit", Decimal("5.00"), 1, Decimal("1.00"), Decimal("1.000")))]
    source = {"accountCode": "52", "offBalance": False,
              "key": ["account-ref", "currency-ref", EMPTY_REF, EMPTY_REF, [bank, ["contract", "", None]]],
              "openingNet": [1000, 200, 3000], "turnoverDr": [500, 100, 1000], "turnoverCr": [0, 0, 0],
              "closingNet": [1500, 300, 4000]}
    control = {"months": {MONTH: {"analyticalRows": [source]}}}
    result = onec_balance_rehearsal.reconcile([opening], movements, chart, control, (MONTH,))
    assert result == [{"month": MONTH, "analytical_rows": 1, "opening": {"debit_cents": 1000, "credit_cents": 0},
                       "closing": {"debit_cents": 1500, "credit_cents": 0}}]
    source["closingNet"][1] = 299
    with pytest.raises(ValueError, match="balance analytics differ"):
        onec_balance_rehearsal.reconcile([opening], movements, chart, control, (MONTH,))
