"""Reconcile bank cash flow with the original 1C ledger and bank evidence."""

from collections import Counter, defaultdict
from decimal import Decimal

from modules.accounting.onec_ledger_source import EMPTY_REF, original_row

BANK_ACCOUNTS = ("51", "52")
TRANSIT = "57.02"
ACCOUNTS = (*BANK_ACCOUNTS, TRANSIT)
BANK_DIMENSION = "Catalog_БанковскиеСчетаОрганизаций"
ARTICLE_DIMENSION = "Catalog_СтатьиДвиженияДенежныхСредств"
ARTICLE_ACTIVITY = {
    "СредстваПолученныеОтПокупателейИЗаказчиков": "operating",
    "ОплатаОборотныхАктивов": "operating",
    "НалогНаПрибыль": "operating",
    "ПрочиеРасходыПоТекущейДеятельности": "operating",
    "ПрочиеРасходыПоФинансовойДеятельности": "financing",
}
PRIMARY_ACTIVITY = {
    "ВозвратДенежныхСредствОтПоставщика": ("operating", "Dr", {"76.03"}),
    "ВозвратОплатыКлиенту": ("operating", "Cr", {"62.01"}),
    "ВыплатаЗарплатыПоЗарплатномуПроекту": ("operating", "Cr", {"70"}),
    "ОплатаПоКредитам": ("financing", "Cr", {"66.03"}),
    "ОплатаПоставщику": ("operating", "Cr", {"76.09"}),
    "ПеречислениеВБюджет": ("operating", "Cr", {
        "68.01.4", "68.02.1", "68.03.1", "68.03.2", "68.04.1", "68.05.1", "68.42", "69.01", "76.02.2",
    }),
}
CONVERSION_SIDES = {
    "Document_ПоступлениеБезналичныхДенежныхСредств": ("52", "Dr"),
    "Document_СписаниеБезналичныхДенежныхСредств": ("51", "Cr"),
}


def _index(rows, key):
    indexed = {}
    for row in rows:
        identity = key(row)
        if identity in indexed:
            raise ValueError("Duplicate 1C cash source identity")
        indexed[identity] = row
    return indexed


def _line_key(row):
    return row["recorderType"], row["recorder"], row["line"]


def _dimension(dimensions, label):
    values = [value for _, name, value in dimensions if name == label]
    if len(values) != 1 or not values[0] or values[0] == EMPTY_REF:
        raise ValueError("Required cash dimension is missing from the 1C ledger")
    return values[0]


def _currency(value):
    return value or EMPTY_REF


def _nominal(value):
    return Decimal(str(value or 0))


def _bindable(row, direction, side):
    return {"date": row["period"][:10], "number": row["line"], "direction": direction,
            "account": side["account"], "account_ref": side["accountRef"], "cents": row["bynCents"]}


def _check_bank(account, subaccount, currency, banks):
    bank = banks[subaccount]
    allowed = {EMPTY_REF} if account == "51" else set(map(_currency, bank["ledgerCurrencyRefs"]))
    if (bank["cardLedgerCode"] != account or bank["sourceBookCode"] != account
            or bank["comparison"] != "exact_source_ledger_account"
            or currency not in allowed):
        raise ValueError("Bank account, currency or source chart code differs from 1C")
    return bank


def _opening(opening, control, banks):
    if set(control["cashScope"]) != set(BANK_ACCOUNTS):
        raise ValueError("Unexpected scope of the bank cash report")
    groups = defaultdict(lambda: [0, Decimal(0)])
    balances = Counter()
    for row in opening["positions"]:
        code = row["accountCode"].strip()
        if not _is_cash(code):
            continue
        if code not in ACCOUNTS or row["scope"] != "balance":
            raise ValueError("Opening includes a cash account outside the verified report")
        balances[code] += row["amountBynCents"]
        if code in BANK_ACCOUNTS:
            bank = _dimension(row["dimensions"], BANK_DIMENSION)
            currency = _currency(row["currencyRef"])
            _check_bank(code, bank, currency, banks)
            values = groups[code, bank, currency]
            values[0] += row["amountBynCents"]
            values[1] += Decimal(row["foreignAmountCents"]) / 100
    expected = _index(control["openingCashGroups"], lambda row: (
        row["account"], row["bankAccountRef"], _currency(row["currencyRef"]),
    ))
    if dict(groups) != {key: [row["bynCents"], _nominal(row["foreignAmount"])] for key, row in expected.items()}:
        raise ValueError("Bank balances at cutover do not match the opening ledger")
    return balances


def _is_cash(account):
    return account.split(".", 1)[0] in {"50", "51", "52", "55", "57"}


def _classify(row, account, other, nominal, article_kind, primary):
    kind = row["class"]
    if kind == "valuation":
        if (row["recorderType"] != "Document_РасчетКурсовыхРазниц" or account != "52"
                or other not in {"91.01", "91.04"} or nominal != 0):
            raise ValueError("FX valuation is not supported by the original 1C posting")
        return "exchange_rate_effect", "ledger_valuation"
    if kind == "conversion_cash":
        expected = CONVERSION_SIDES.get(row["recorderType"])
        if (account, row["side"]) != expected or other != TRANSIT:
            raise ValueError("Currency conversion does not match the 1C transit posting")
        return "conversion", "ledger_transit"
    if kind != "bank_external_candidate" or _is_cash(other):
        raise ValueError("Unverified bank activity in the 1C source")
    if article_kind:
        return ARTICLE_ACTIVITY[article_kind], "source_article_kind"
    expected = PRIMARY_ACTIVITY[primary["operation"]]
    if row["side"] != expected[1] or other not in expected[2]:
        raise ValueError("The primary bank operation and posting correspondence disagree")
    return expected[0], "source_bank_document"


def _primary_links(source, owner):
    documents = _index(source["documents"], lambda row: (row["type"], row["ref"]))
    links = {}
    for item in source["linkedLineKeys"]:
        key = tuple(item)
        doc = documents[key[:2]]
        if (key in links or doc["org"] != owner or doc["posted"] is not True or doc["bankPosted"] is not True):
            raise ValueError("Invalid source bank document link for an article without activity")
        links[key] = doc
    return links


def _bank_line(row, side, opposite, source, banks, articles, primary):
    direction = source["side"]
    bank = _dimension(side["dimensions"], BANK_DIMENSION)
    article = _dimension(side["dimensions"], ARTICLE_DIMENSION)
    currency = _currency(side["currencyRef"])
    nominal = _nominal(side["foreignAmount"])
    card = _check_bank(side["account"], bank, currency, banks)
    if (source["period"], source["account"], source["otherAccount"], source["bankAccountRef"],
        source["cashArticleRef"], _currency(source["currencyRef"]), _nominal(source["foreignAmount"]), source["bynCents"]) != (
            row["period"], side["account"], opposite, bank, article, currency, nominal, row["bynCents"],
    ):
        raise ValueError("A bank line differs from the original signed 1C ledger")
    category = articles[article]
    if category["deleted"] is not False or category["folder"] is not False:
        raise ValueError("A deleted or group article cannot certify cash flow")
    op = primary.pop((*_line_key(source), direction), None)
    activity, evidence = _classify(source, side["account"], opposite, nominal, category["movementKind"], op or {})
    if op is not None and (evidence != "source_bank_document" or op["bank"] != bank
                           or op["date"][:10] != row["period"][:10]):
        raise ValueError("Source bank document does not have the ledger bank and date")
    return {
        **_bindable(row, direction, side), "recorder_type": source["recorderType"], "recorder": source["recorder"],
        "bank_ref": bank, "source_article": article, "article_name": category["name"],
        "source_activity": category["movementKind"], "currency_ref": currency,
        "nominal": format(nominal, "f"), "bank_currency_ref": card["currency"], "other_account": opposite,
        "activity": activity, "evidence": evidence, **({"source_operation": op["operation"]} if op else {}),
    }


def _check_bridge(source, row):
    accounts = {side: value["account"] if value else None for side, value in row["sides"].items()}
    is_bank = bool(set(accounts.values()) & set(BANK_ACCOUNTS))
    if (row["bynCents"] != source["bynCents"] or row["period"] != source["period"]
            or accounts != source["accounts"] or is_bank != source["cash"]
            or (not is_bank and (accounts["Cr"], accounts["Dr"]) not in {
                (TRANSIT, "90.10"), ("90.07", TRANSIT),
            })):
        raise ValueError("Cash transit bridge does not match the original 1C posting")
    return [{**_bindable(row, side, details), "recorder_type": source["recorderType"],
             "recorder": source["recorder"], "counterpart": accounts["Cr" if side == "Dr" else "Dr"]}
            for side, details in row["sides"].items() if details["account"] == TRANSIT]


def _summary(months, control, opening, turnover, details):
    current = dict.fromkeys(ACCOUNTS, 0) | dict(opening)
    monthly = []
    for month in months:
        reference = control["monthly"][month]
        accounts = {account: {"debitCents": turnover[month, account, "Dr"],
                              "creditCents": turnover[month, account, "Cr"]} for account in ACCOUNTS}
        if current != reference["openingCents"] or accounts != reference["accounts"]:
            raise ValueError("Opening or turnover for money accounts differs from the 1C trial balance")
        closing = {account: current[account] + values["debitCents"] - values["creditCents"]
                   for account, values in accounts.items()}
        if closing != reference["closingCents"]:
            raise ValueError("Closing balance of money accounts differs from the 1C trial balance")
        movements = _activities(line for line in details if line["date"][:7] == month)
        if sum(closing[code] - current[code] for code in BANK_ACCOUNTS) != sum(
            item["net_cents"] for item in movements.values()
        ):
            raise ValueError("Bank cash movements do not explain the monthly balance")
        monthly.append({"month": month, "accounts": accounts, "opening_cents": current,
                        "closing_cents": closing, "activities": movements})
        current = closing
    return monthly


def _activities(lines):
    totals = defaultdict(Counter)
    for line in lines:
        activity = totals[line["activity"]]
        amount = line["cents"] if line["direction"] == "Dr" else -line["cents"]
        activity["lines"] += 1
        activity["net_cents"] += amount
        activity["inflow_cents" if amount >= 0 else "outflow_cents"] += abs(amount)
    return {key: {metric: values[metric] for metric in ("lines", "net_cents", "inflow_cents", "outflow_cents")}
            for key, values in sorted(totals.items())}


def reconcile(book, opening, package, months):
    control, directory, primary = (package[key] for key in ("control", "directory", "primary"))
    if (set(control["monthly"]) != set(months) or opening["cutover"] != months[0] + "-01"
            or {control["format"], directory["format"], primary["format"]} != {1}):
        raise ValueError("Cash source does not cover the same cutover and quarter")
    banks = _index(directory["bankCrosswalk"], lambda row: row["ref"])
    owner, = {row["owner"] for row in banks.values()}
    articles = _index(directory["articles"], lambda row: row["ref"])
    cash = _index(control["cashLegs"], lambda row: (*_line_key(row), row["side"]))
    bridge = _index(control["bridgeLines"], _line_key)
    operations = _primary_links(primary, owner)
    balances = _opening(opening, control, banks)
    turnover = Counter()
    details, transfers = [], []
    for original in book["ledger"]:
        month = original["period"][:7]
        if month not in months:
            continue
        row = original_row(original)
        key = _line_key(original)
        for side, fields in row["sides"].items():
            if fields is None or not _is_cash(fields["account"]):
                continue
            code = fields["account"]
            if code not in ACCOUNTS:
                raise ValueError("Ledger has a cash account outside the verified report")
            turnover[month, code, side] += row["bynCents"]
            if code == TRANSIT:
                transfers.extend(_check_bridge(bridge.pop(key), row))
            else:
                other = row["sides"]["Cr" if side == "Dr" else "Dr"]["account"]
                details.append(_bank_line(row, fields, other, cash.pop((*key, side)), banks, articles, operations))
    if cash or bridge or operations:
        raise ValueError("Unlinked cash, transit or bank documents remain in the 1C evidence")
    monthly = _summary(months, control, balances, turnover, details)
    return {"scope": "bank_51_52_and_transit_57_02", "months": monthly, "activities": _activities(details),
            "opening_cents": sum(balances[code] for code in BANK_ACCOUNTS),
            "closing_cents": sum(monthly[-1]["closing_cents"][code] for code in BANK_ACCOUNTS),
            "opening_lines": control["openingCashGroups"], "details": details, "transit_lines": transfers}
