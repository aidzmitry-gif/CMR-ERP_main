"""Verify historical account balances and financial results against the 1C book."""

from collections import Counter, defaultdict
from decimal import Decimal

from modules.accounting import onec_balance_rehearsal, onec_ledger_replay, service
from modules.accounting.onec_ledger_source import original_row

PNL_ACCOUNTS = {
    "90.01.1": ("sales_with_vat", "Cr"),
    "90.02": ("sales_vat", "Dr"),
    "90.04.1": ("cost_of_sales", "Dr"),
    "90.05.1": ("administrative_expenses", "Dr"),
    "90.06.1": ("selling_expenses", "Dr"),
    "90.07": ("other_operating_income", "Cr"),
    "90.10": ("other_operating_expenses", "Dr"),
    "91.01": ("other_income_with_vat", "Cr"),
    "91.02": ("other_vat", "Dr"),
    "91.04": ("other_expenses", "Dr"),
}
TRANSFER_ACCOUNTS = {"90.11": "operating_transfer", "91.05": "other_transfer"}
RESULT_ACCOUNT = "99.01"
TAX_ACCOUNT = "68.03.1"


def _cents(amount):
    return int(Decimal(amount) * 100)


def account_reconciliation(report, control, months, organization_unp):
    """Compare the exact ERP signed turnover with the original 1C account controls."""
    if control["format"] != 1 or control["organizationUNP"] != organization_unp:
        raise ValueError("The trial-balance control belongs to another 1C company")
    balances = Counter()
    for row in report["opening_movements"]:
        balances[row["account"]] += _cents(row["amount"]) * (1 if row["side"] == "debit" else -1)
    monthly_turnover = defaultdict(Counter)
    for row in report["movements"]:
        evidence = row.get("storno", row)
        monthly_turnover[row["date"][:7]][row["account"], evidence["side"]] += _cents(evidence["amount"])
    result = []
    for month in months:
        expected = control["months"][month]["accounts"]
        turnover = monthly_turnover[month]
        accounts = []
        account_codes = expected.keys() | balances.keys() | {code for code, _ in turnover}
        for code in sorted(account_codes):
            opening, debit, credit = balances[code], turnover[code, "debit"], turnover[code, "credit"]
            closing = opening + debit - credit
            actual = (opening, debit, credit, closing)
            source = expected.get(code)
            if source is not None:
                # Account controls carry three measures. Compare the signed BYN amount here.
                reference = tuple(source[key][0] for key in ("openingNet", "turnoverDr", "turnoverCr", "closingNet"))
                if actual != reference:
                    raise ValueError(f"{month}: ERP account {code} differs from the 1C amount control")
                accounts.append({"account": code, "opening_cents": opening, "debit_cents": debit,
                                 "credit_cents": credit, "closing_cents": closing, "off_balance": source["offBalance"]})
            elif any(actual):
                raise ValueError(f"{month}: unverified ERP amount on account {code}")
            balances[code] = closing
        result.append({"month": month, "accounts": accounts})
    return result


def _pnl_lines(book, certificate, months):
    transfers = {(operation["recorderType"], operation["recorder"])
                 for operation in certificate["sourceOperations"] if operation["class"] == "financial_result"}
    lines = []
    for original in book["ledger"]:
        month = original["period"][:7]
        if month not in months:
            continue
        row = original_row(original)
        recorder = original["recorderType"], original["recorder"]
        sides = row["sides"]
        accounts = {direction: item["account"] if item else None for direction, item in sides.items()}
        technical = any(code in TRANSFER_ACCOUNTS for code in accounts.values())
        for direction, account in accounts.items():
            if account is None or not account.startswith(("90.", "91.", "99.")):
                continue
            other = accounts["Cr" if direction == "Dr" else "Dr"]
            if account in TRANSFER_ACCOUNTS and other == RESULT_ACCOUNT and recorder in transfers:
                continue
            if account == RESULT_ACCOUNT and other in TRANSFER_ACCOUNTS and recorder in transfers:
                measure, normal = TRANSFER_ACCOUNTS[other], "Cr"
            elif account == RESULT_ACCOUNT and other == TAX_ACCOUNT and not technical and recorder not in transfers:
                measure, normal = "income_tax", "Dr"
            elif account in PNL_ACCOUNTS and not technical and recorder not in transfers:
                measure, normal = PNL_ACCOUNTS[account]
            else:
                raise ValueError(f"{month}: unclassified financial-result posting on {account}")
            cents = row["bynCents"]
            lines.append({"recorder_type": recorder[0], "recorder": recorder[1], "date": row["period"][:10],
                          "number": row["line"], "direction": direction, "account": account,
                          "account_ref": sides[direction]["accountRef"], "cents": cents, "measure": measure,
                          "report_cents": cents if direction == normal else -cents})
    return lines


def _monthly_pnl(month, accounts, totals):
    net_sales = totals["sales_with_vat"] - totals["sales_vat"]
    gross_profit = net_sales - totals["cost_of_sales"]
    operating_profit = (gross_profit - totals["administrative_expenses"] - totals["selling_expenses"]
                        + totals["other_operating_income"] - totals["other_operating_expenses"])
    other_result = totals["other_income_with_vat"] - totals["other_vat"] - totals["other_expenses"]
    before_tax = operating_profit + other_result
    profit = before_tax - totals["income_tax"]
    result = next((row for row in accounts if row["account"] == RESULT_ACCOUNT), None)
    if (result is None or profit != result["opening_cents"] - result["closing_cents"]
            or operating_profit != totals["operating_transfer"] or other_result != totals["other_transfer"]
            or any(sum(row["closing_cents"] for row in accounts if row["account"].startswith(prefix)) != 0
                   for prefix in ("44.", "90.", "91."))):
        raise ValueError(f"{month}: P&L differs from 1C accounting transfers or closing balances")
    return {"month": month, **{measure: totals[measure] for measure, _ in PNL_ACCOUNTS.values()},
            "net_sales": net_sales, "gross_profit": gross_profit, "operating_profit": operating_profit,
            "other_result": other_result, "profit_before_tax": before_tax, "income_tax": totals["income_tax"],
            "net_profit": profit, "opening_99_01_credit_net": -result["opening_cents"],
            "closing_99_01_credit_net": -result["closing_cents"]}


def reconcile(payload, control, months, report):
    book = payload["book"]
    accounts = account_reconciliation(report, control, months, book["scope"]["authorizedUNP"])
    detail = _pnl_lines(book["source"], payload["closing"], months)
    totals_by_month = defaultdict(Counter)
    for row in detail:
        totals_by_month[row["date"][:7]][row["measure"]] += row["report_cents"]
    results = [_monthly_pnl(item["month"], item["accounts"], totals_by_month[item["month"]]) for item in accounts]
    totals = Counter()
    for result in results:
        totals.update({key: value for key, value in result.items()
                       if key not in {"month", "opening_99_01_credit_net", "closing_99_01_credit_net"}})
    totals.update(opening_99_01_credit_net=results[0]["opening_99_01_credit_net"],
                  closing_99_01_credit_net=results[-1]["closing_99_01_credit_net"])
    return {"amount_unit": "BYN cents", "monthly": results, "totals": dict(totals), "details": detail}, accounts


async def verified_reports(session, org_id, months, end, source_digest, payload, control, opening_receipt, report):
    postings = await onec_ledger_replay.verified_control_postings(session, org_id, end, source_digest)
    try:
        pnl, accounts = reconcile(payload, control, months, report)
        balances = await onec_balance_rehearsal.verified_balances(
            session, opening_receipt["entry_ids"], postings, payload, control, months,
        )
    except (KeyError, TypeError, ValueError) as error:
        detail = str(error) if type(error) is ValueError else "Ошибка структуры контрольного отчёта."
        raise service.AccountingError(f"Финансовый результат 1С не подтверждён. {detail}") from error
    claims = ((row["recorder_type"], row["recorder"], row) for row in pnl["details"])
    onec_ledger_replay.bind_control_references(postings, claims)
    return pnl, accounts, balances
