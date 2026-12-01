"""Compile the journal effect of exact commercial and settlement return evidence."""

from collections import deque
from decimal import Decimal

from modules.accounting import fx_revaluation, service
from modules.accounting.schemas import LineInput
from modules.accounting.shipment_source_valuation import _proportion, _text, _units

RULE = service.FOREIGN_RETURN_RULE


def _conversion(amount, quote):
    converted = fx_revaluation._converted(Decimal(_text(amount)), Decimal(quote["official_rate"]), quote["scale"])
    return _units(format(converted, ".2f"))


def _credit(account, dimensions, amount, book, quote):
    if not amount:
        return [LineInput(account=account, dimensions=dimensions, amount=_text(book), side="credit")]
    official = _conversion(amount, quote)
    lines = [LineInput(
        account=account, dimensions=dimensions, side="credit", amount=_text(official),
        currency=quote["currency"], original_amount=_text(amount), rate=quote["official_rate"],
        rate_scale=quote["scale"], rate_date=quote["date"], rate_source=f"NBRB:{quote['audit_id']}",
    )]
    difference = book - official
    if difference:
        lines.append(LineInput(
            account=account, dimensions=dimensions, amount=_text(abs(difference)),
            side="credit" if difference > 0 else "debit",
        ))
    return lines


def _frozen_reversal(templates, row):
    result = []
    for role, field, side in (
        ("sales_revenue", "gross_byn", "debit"), ("vat_on_revenue", "vat_byn", "credit"),
        ("vat_payable", "vat_byn", "debit"),
    ):
        amount = _units(row[field])
        if not amount:
            continue
        source = templates.get((row["line_no"], role))
        if source is None or source["side"] == side or source["currency"] != "BYN":
            raise service.AccountingError("По строке возврата не подтверждена исходная проводка реализации или НДС.")
        result.append(LineInput(account=source["account"], side=side, amount=_text(amount),
                                dimensions=source["dimensions"]))
    return result


def _monetary_components(positions, dimensions, credit_account, credit_dimensions, refund, refund_book, quote):
    """Separate zero-book positions while retaining their positive nominal."""
    segments, zero_book = deque(), []
    components = [(code, dimensions, nominal, book) for code, nominal, book in positions]
    components.append((credit_account, credit_dimensions, refund, refund_book))
    for code, analytics, nominal, book in components:
        if book:
            segments.append((code, analytics, nominal, book, 0))
        elif nominal:
            zero_book.append(_credit(code, analytics, nominal, 0, quote))
    return segments, zero_book


def _fund(lines, segments, quote):
    remaining = _units(format(sum(line.amount if line.side == "debit" else -line.amount
                                  for line in lines), ".2f"))
    block = list(lines)
    while remaining:
        if not segments:
            raise service.AccountingError("Проводки валютного возврата превышают сумму закрываемых позиций.")
        code, dimensions, nominal, book, assigned = segments.popleft()
        selected = min(remaining, book - assigned)
        remaining -= selected
        if nominal:
            before = _proportion(nominal, assigned, book)
            after = _proportion(nominal, assigned + selected, book)
            block.extend(_credit(code, dimensions, after - before, selected, quote))
        else:
            block.append(LineInput(account=code, dimensions=dimensions, amount=_text(selected), side="credit"))
        if assigned + selected < book:
            segments.appendleft((code, dimensions, nominal, book, assigned + selected))
    return block


def commercial_blocks(rows, frozen_draft, settlement, account, dimensions, credit_account,
                      credit_dimensions, quote, settings, *, max_lines_per_page=1000):
    """Balance each block while recognizing the net FX effect once per return."""
    debt = _units(settlement["debt_reduction_original"])
    carrying = _units(settlement["debt_reduction_byn"])
    refund = _units(settlement["refund_liability_original"])
    refund_book = _units(settlement["refund_liability_byn"])
    historical = sum(_units(row["gross_byn"]) for row in rows)
    exchange = historical - carrying - refund_book
    if (debt + refund != sum(_units(row["gross_original"]) for row in rows)
            or any(_units(row["net_byn"]) + _units(row["vat_byn"]) != _units(row["gross_byn"]) for row in rows)
            or (not debt and carrying) or (not refund and refund_book)
            or ((debt or refund) and (
                not quote or quote["currency"] != settlement["currency"] or quote["date"] != settlement["on"]
            ))
            or (refund and (not credit_account or credit_account == account))):
        raise service.AccountingError("Номинал, дата курса или назначение валютного возврата требуют сверки.")
    if ((refund and refund_book != _conversion(refund, quote))
            or Decimal(_text(exchange)) != Decimal(settlement["exchange_result_byn"])):
        raise service.AccountingError("Балансовая стоимость или курсовая разница валютного возврата не сошлась.")
    roles = {"sales_revenue", "vat_on_revenue", "vat_payable"}
    source_rows = [line for line in frozen_draft if line["role"] in roles]
    templates = {(line["line_no"], line["role"]): line for line in source_rows}
    if len(templates) != len(source_rows) or len({row["line_no"] for row in rows}) != len(rows):
        raise service.AccountingError("Неоднозначные строки реализации или НДС в исходном акте.")

    positions = [(account, debt, carrying)]
    if "debt_positions" in settlement:
        positions = [(row["account"], _units(row["reduction_original"]), _units(row["reduction_byn"]))
                     for row in settlement["debt_positions"]]
        if (sum(item[1] for item in positions), sum(item[2] for item in positions)) != (debt, carrying):
            raise service.AccountingError("Распределение возврата по счетам учёта не совпадает с итогом.")
    segments, blocks = _monetary_components(
        positions, dimensions, credit_account, credit_dimensions, refund, refund_book, quote,
    )
    if exchange > 0:
        segments.append((settings.gain_account, settings.gain_dimensions, 0, exchange, 0))
    debits = [result for row in sorted(rows, key=lambda item: item["line_no"])
              if (result := _frozen_reversal(templates, row))]
    if exchange < 0:
        debits.append([LineInput(account=settings.loss_account, dimensions=settings.loss_dimensions,
                                 side="debit", amount=_text(-exchange))])
    if debits:
        combined = [line for batch in debits for line in batch]
        trial = segments.copy()
        whole = _fund(combined, trial, quote)
        if len(whole) <= max_lines_per_page:
            blocks.append(whole)
            segments = trial
        else:
            blocks.extend(_fund(batch, segments, quote) for batch in debits)
    if segments or any(sum(line.amount if line.side == "debit" else -line.amount for line in block)
                       for block in blocks):
        raise service.AccountingError("Проводки валютного возврата не сбалансированы.")
    return blocks
