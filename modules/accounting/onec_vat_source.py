"""Reconcile already registered 1C VAT with the original signed ledger."""

from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from modules.accounting.onec_ledger_source import original_row

REGISTERS = ("presented", "deductions", "purchases", "sales")
RETURN_TYPE = "Document_ВозвратТоваровОтКлиента"


def _reference(value):
    ref = UUID(value)
    if not ref.int:
        raise ValueError("Empty 1C reference in VAT source")
    return str(ref)


def _kind(value):
    kind = value.removeprefix("StandardODATA.")
    if not kind.startswith("Document_") or kind == "Document_":
        raise ValueError("Invalid 1C VAT recorder type")
    return kind


def _period(value, months):
    period = datetime.fromisoformat(value)
    if period.tzinfo is not None or period.strftime("%Y-%m") not in months:
        raise ValueError("VAT registry row lies outside the 1C quarter")
    return period.date().isoformat()


def _cents(value):
    cents = Decimal(str(value)) * 100
    if not cents.is_finite() or cents != cents.to_integral_value():
        raise ValueError("Invalid signed 1C VAT amount")
    return int(cents)


def _line_number(row):
    number = row["LineNumber"]
    if isinstance(number, str) and number.isascii() and number.isdecimal():
        number = int(number)
    if type(number) is not int or number < 1:
        raise ValueError("Invalid 1C VAT register line number")
    return number


def _read_registers(source, quarter, months, organization_ref):
    if (source["scope"] != quarter or source["registers"].keys() != set(REGISTERS)
            or source["format"] != 1):
        raise ValueError("Incomplete 1C VAT register scope")
    organization_ref = _reference(organization_ref)
    groups = defaultdict(list)
    for name in REGISTERS:
        register = source["registers"][name]
        if (register["complete"] is not True or register["http"] != 200 or register["duplicates"] != 0
                or register["readbackStable"] is not True or register["inactiveInScope"] != 0
                or register["rawCount"] < len(register["rows"])):
            raise ValueError("VAT register does not have a complete and stable source read")
        observed = set()
        for row in register["rows"]:
            recorder = _kind(row["Recorder_Type"]), _reference(row["Recorder"])
            number = _line_number(row)
            record_type = row["RecordType"] if name in {"presented", "deductions"} else None
            if (row["Active"] is not True or _reference(row["Организация_Key"]) != organization_ref
                    or (*recorder, number) in observed
                    or (name in {"presented", "deductions"} and record_type not in {"Receipt", "Expense"})):
                raise ValueError("Repeated, inactive or foreign 1C VAT register row")
            observed.add((*recorder, number))
            day = _period(row["Period"], months)
            groups[name, record_type, day[:7], *recorder].append(row)
    return groups


def _ledger_groups(book, months):
    groups = defaultdict(list)
    for original in book["ledger"]:
        if original["period"][:7] not in months:
            continue
        row = original_row(original)
        day = _period(row["period"], months)
        recorder = _kind(original["recorderType"]), _reference(original["recorder"])
        for direction, side in row["sides"].items():
            if side is None:
                continue
            account = side["account"]
            opposite = row["sides"]["Cr" if direction == "Dr" else "Dr"]
            if account == "18" or account.startswith("18."):
                kind = "input_accrual" if direction == "Dr" else "input_distribution"
            elif any(account == code or account.startswith(code + ".") for code in ("90.2", "90.02")):
                kind = "output_return" if row["bynCents"] < 0 else "output_accrual"
            else:
                continue
            if (kind != "input_accrual" and (opposite is None or opposite["account"] != "68.02.1")
                    or kind.startswith("output_") and direction != "Dr"
                    or kind == "output_return" and recorder[0] != RETURN_TYPE):
                raise ValueError("Unsupported 1C VAT account correspondence")
            groups[kind, day[:7], *recorder].append({
                "date": day, "number": row["line"], "direction": direction, "account": account,
                "account_ref": side["accountRef"], "cents": row["bynCents"],
            })
    return groups


def _purchase_match(rows):
    result = Counter()
    for row in rows:
        key = (_kind(row["СчетФактура_Type"]), _reference(row["СчетФактура"]),
               row["СтавкаНДС"], row["ВидЦенности"], row["ВидДеятельностиНДС"])
        result[key] += _cents(row["НДС"])
    return dict(result)


def _return_evidence(source, months):
    returns = {}
    for row in source["directOData"]["returns"]:
        ref = _reference(row["ref"])
        day = _period(row["date"], months)
        if ref in returns:
            raise ValueError("Repeated original return in the 1C VAT source")
        returns[ref] = {"date": day, "return": row}
    invoices, referenced = set(), set()
    for row in source["directOData"]["invoices"]:
        invoice = _reference(row["ref"])
        _period(row["date"], months)
        sources = [_reference(ref) for ref in row["sourceReturns"]]
        if (invoice in invoices or not sources or len(set(sources)) != len(sources)
                or row["posted"] is not True or row["electronic"] is not True
                or any(ref not in returns or ref in referenced for ref in sources)):
            raise ValueError("No unique posted 1C invoice for VAT return")
        invoices.add(invoice)
        referenced.update(sources)
        for ref in sources:
            returns[ref]["invoice"] = row
    if referenced != returns.keys():
        raise ValueError("Missing original 1C invoice for VAT return")
    return returns


def reconcile(book, source, return_source, *, organization_ref, quarter, months):
    """Keep distinct registry events and original ledger members linked by their source recorder."""
    registry = _read_registers(source, quarter, months, organization_ref)
    ledger = _ledger_groups(book, months)
    returns = _return_evidence(return_source, months)
    matches = {
        "input_accrual": ("presented", "Receipt"),
        "input_distribution": ("deductions", "Expense"),
        "output_accrual": ("sales", None),
    }
    groups = []
    for (kind, month, recorder_type, recorder), lines in sorted(ledger.items()):
        cents = sum(line["cents"] for line in lines)
        group = {"kind": kind, "month": month, "recorder_type": recorder_type, "recorder": recorder,
                 "ledger_lines": sorted(lines, key=lambda row: (row["date"], row["number"], row["direction"])),
                 "cents": cents}
        if kind == "output_return":
            evidence = returns.pop(recorder, None)
            if evidence is None or any(line["date"] != evidence["date"] for line in lines):
                raise ValueError("Return date or source invoice does not match the 1C ledger")
            group["evidence"] = evidence
        else:
            name, record_type = matches[kind]
            rows = registry.pop((name, record_type, month, recorder_type, recorder), [])
            if not rows or cents != sum(_cents(row["НДС"]) for row in rows):
                raise ValueError(f"{month}: {kind} differs from the original 1C VAT register")
            if kind == "input_distribution" and (
                Counter((line["account_ref"], line["cents"]) for line in lines)
                != Counter((_reference(row["СчетУчетаНДС_Key"]), _cents(row["НДС"])) for row in rows)
            ):
                raise ValueError("1C VAT distribution differs by account or original amounts")
            group["evidence"] = {name: sorted(rows, key=_line_number)}
        groups.append(group)
    purchase_events = []
    for key in sorted(k for k in registry if k[0] == "purchases"):
        _, _, month, recorder_type, recorder = key
        rows = registry.pop(key)
        admitted = {
            "purchases": rows,
            "deductions": registry.pop(("deductions", "Receipt", month, recorder_type, recorder), []),
            "presented": registry.pop(("presented", "Expense", month, recorder_type, recorder), []),
        }
        purchases, deductions, presented = (_purchase_match(admitted[name]) for name in admitted)
        if not deductions or not presented or purchases != deductions or purchases != presented:
            raise ValueError("1C purchase book disagrees with VAT presentation or deduction")
        purchase_events.append({"month": month, "recorder_type": recorder_type, "recorder": recorder,
                                "evidence": {k: sorted(v, key=_line_number) for k, v in admitted.items()}})
    if registry or returns:
        raise ValueError("Unlinked 1C VAT registry movements or returns remain")
    return {"quarter": quarter, "groups": groups, "purchase_events": purchase_events}
