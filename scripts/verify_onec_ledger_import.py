"""Verify signed 1C turnover and identify certified prior closing operations."""

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from uuid import UUID

EMPTY_REF = str(UUID(int=0))
CLOSING_CLASSES = {"costing", "depreciation", "financial_result", "fx", "scheduled"}
ROW_FIELDS = ("bynCents", "line", "period", "sides")


def original_side(side):
    """Compare older certificate formatting without changing the imported row."""
    if side is None:
        return None
    dimensions = [
        [None if (kind, label, value) == (EMPTY_REF, "", None) else kind, label, value]
        for kind, label, value in side["dimensions"]
    ]
    return {**side, "account": side["account"].rstrip(" "), "dimensions": dimensions}


def original_row(row):
    sides = row["sides"]
    if not sides.keys() <= {"Dr", "Cr"}:
        raise ValueError("Unknown debit or credit field in a 1C closing entry")
    return {**{field: row[field] for field in ROW_FIELDS},
            "sides": {name: original_side(sides.get(name)) for name in ("Dr", "Cr")}}


def source_register(book):
    rows_by_document = defaultdict(dict)
    turnover = Counter()
    accounts = book["accountMetaByRef"]
    for row in book["ledger"]:
        month = datetime.fromisoformat(row["period"]).strftime("%Y-%m")
        key = row["recorderType"], UUID(row["recorder"])
        number, cents = row["line"], row["bynCents"]
        if not key[0] or not key[1].int or type(number) is not int or number <= 0 or type(cents) is not int:
            raise ValueError("Invalid 1C recorder, entry number or signed amount")
        if number in rows_by_document[key]:
            raise ValueError("Duplicate 1C recorder and entry number")
        rows_by_document[key][number] = row
        if row["sides"].keys() != {"Dr", "Cr"}:
            raise ValueError("Unknown debit or credit field in a 1C entry")
        present = []
        for direction, side in row["sides"].items():
            if side is None:
                continue
            account = accounts[side["accountRef"]]
            if account["Ref_Key"] != side["accountRef"] or account["Code"] != side["account"]:
                raise ValueError("1C account code and chart reference disagree")
            if type(account["OffBalance"]) is not bool:
                raise ValueError("1C account is missing its balance classification")
            present.append(account["OffBalance"])
            group = "offBalance" if account["OffBalance"] else "onBalance"
            turnover[month, direction, group] += cents
        if not present or (not all(present) and present != [False, False]):
            raise ValueError("Unbalanced or mixed 1C accounting entry")
    expected = {}
    for month, direction, group, cents in book["monthDrCr"]:
        key = month, direction, group
        if key in expected or type(cents) is not int:
            raise ValueError("Duplicate or invalid 1C monthly control total")
        expected[key] = cents
    if turnover != expected:
        raise ValueError("1C signed monthly turnover differs from the control totals")
    return rows_by_document, turnover


def certified_closing(rows_by_document, certificate):
    certified = {}
    observed = defaultdict(Counter)
    for operation in certificate["sourceOperations"]:
        key = operation["recorderType"], UUID(operation["recorder"])
        month, kind = operation["month"], operation["class"]
        if kind not in CLOSING_CLASSES or key in certified or key not in rows_by_document:
            raise ValueError("Unknown or repeated 1C closing operation")
        source = rows_by_document[key]
        numbers = {row["line"] for row in operation["lines"]}
        if not numbers or len(numbers) != len(operation["lines"]) or numbers != source.keys():
            raise ValueError(f"{month} {kind}: closing entry set changed")
        if any(source[row["line"]]["period"][:7] != month
               or original_row(source[row["line"]]) != original_row(row)
               for row in operation["lines"]):
            raise ValueError(f"{month} {kind}: closing account, amount, date or analytics changed")
        certified[key] = kind
        totals = observed[month, kind]
        totals["documents"] += 1
        totals["lines"] += len(source)
        amounts = [row["bynCents"] for row in source.values()]
        totals["negativeLines"] += sum(amount < 0 for amount in amounts)
        totals["signedPostingCents"] += sum(amounts)
    keys = ("documents", "lines", "negativeLines", "signedPostingCents")
    expected = {(month, kind): Counter({key: totals[key] for key in keys})
                for month, control in certificate["months"].items()
                for kind, totals in control["operations"].items()}
    if not expected or observed != expected:
        raise ValueError("1C closing certificate does not cover its declared operations")
    return certified


def verified_closing_balances(indexed, closing, opening, expected, months):
    if opening["cutover"] != min(months) + "-01":
        raise ValueError("1C opening balances use a different cutover date")
    balances = Counter()
    for row in opening["positions"]:
        if row["scope"] == "balance":
            balances[row["accountCode"]] += row["amountBynCents"]
    monthly, result_transfer = defaultdict(Counter), defaultdict(Counter)
    for key, rows in indexed.items():
        for row in rows.values():
            month = row["period"][:7]
            for direction, side in row["sides"].items():
                if side is None:
                    continue
                change = row["bynCents"] if direction == "Dr" else -row["bynCents"]
                monthly[month][side["account"]] += change
                if closing.get(key) == "financial_result":
                    result_transfer[month][side["account"]] += change
    verified = {}
    for month in sorted(months):
        balances.update(monthly[month])
        if month in expected:
            control = expected[month]
            with_result = control["closingWithAllSourceMovementsCents"]
            without_result = control["closingWithoutCurrentMonthResultTransferCents"]
            actual = {code: balances[code] for code in with_result}
            before_transfer = {code: balances[code] - result_transfer[month][code] for code in without_result}
            if not with_result or with_result.keys() != without_result.keys() or (
                actual != with_result or before_transfer != without_result
            ):
                raise ValueError(f"{month}: opening and ledger differ from the 1C closing balances")
            verified[month] = actual
    return verified


def review(book, certificate, replay=None, *, opening=None):
    indexed, turnover = source_register(book)
    closing = certified_closing(indexed, certificate)
    result = {"source_documents": len(indexed), "source_lines": len(book["ledger"]),
              "certified_closing_documents": len(closing), "months": {}}
    if replay is not None:
        replayed, _ = source_register(replay)
        if replayed.keys() != indexed.keys():
            raise ValueError("Replayed ERP documents differ from the 1C recorder set")
        if replayed != indexed:
            raise ValueError("Replayed ERP rows differ from 1C, including signs, accounts or analytics")
        result["replay_matches_source"] = True
    for (month, side, balance), value in sorted(turnover.items()):
        block = result["months"].setdefault(month, {"signed_turnover_cents": {}, "original_closing": {},
                                                    "negative_lines": 0, "source_lines": 0})
        block["signed_turnover_cents"][f"{side}.{balance}"] = value
    for key, rows in indexed.items():
        for row in rows.values():
            month = result["months"][row["period"][:7]]
            month["negative_lines"] += row["bynCents"] < 0
            month["source_lines"] += 1
            if key in closing:
                block = month["original_closing"].setdefault(closing[key], {"entries": 0, "signed_cents": 0})
                block["entries"] += 1
                block["signed_cents"] += row["bynCents"]
    if opening is not None:
        for month, balances in verified_closing_balances(
            indexed, closing, opening, certificate["months"], result["months"]
        ).items():
            result["months"][month]["verified_ending_balances_cents"] = balances
    return result


def load_verified(path, expected_digest):
    contents = path.read_bytes()
    if hashlib.sha256(contents).hexdigest() != expected_digest:
        raise ValueError(f"Incorrect SHA-256 for {path.name}")
    return json.loads(contents)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--book", type=Path, required=True)
    parser.add_argument("--book-sha256", required=True)
    parser.add_argument("--closing", type=Path, required=True)
    parser.add_argument("--closing-sha256", required=True)
    parser.add_argument("--replay", type=Path)
    parser.add_argument("--replay-sha256")
    parser.add_argument("--opening", type=Path)
    parser.add_argument("--opening-sha256")
    args = parser.parse_args()
    if bool(args.replay) != bool(args.replay_sha256):
        parser.error("--replay and --replay-sha256 are required together")
    if bool(args.opening) != bool(args.opening_sha256):
        parser.error("--opening and --opening-sha256 are required together")
    try:
        book = load_verified(args.book, args.book_sha256)
        certificate = load_verified(args.closing, args.closing_sha256)
        replay = load_verified(args.replay, args.replay_sha256)["source"] if args.replay else None
        opening = load_verified(args.opening, args.opening_sha256) if args.opening else None
        if opening and opening["organizationUNP"] != book["scope"]["authorizedUNP"]:
            raise ValueError("Opening balances and ledger represent different organizations")
        result = review(book["source"], certificate, replay, opening=opening)
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.exit(1, f"Ledger preflight rejected: {type(error).__name__}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
