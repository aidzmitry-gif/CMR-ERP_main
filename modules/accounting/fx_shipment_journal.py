"""Compile reviewed foreign shipment amounts into balanced journal pages."""

from collections import Counter
from datetime import date
from decimal import Decimal

from modules.accounting import fx_revaluation, service
from modules.accounting.fx_shipment_valuation import _consume, _split
from modules.accounting.schemas import LineInput, PostingInput
from modules.accounting.shipment_source_valuation import _text, _units


def _advance_claims(value):
    """Allocate both original amount and historical book value by receipt."""
    sources = value["advance_sources"]
    original = [_units(row["amount"]) for row in sources]
    carrying = [_units(row["book_byn"]) for row in sources]
    earlier = value["earlier_acts"]
    if services := value.get("earlier_services"):
        earlier = sorted([*earlier, *services], key=lambda act: (
            act.get("before_shipment_id", act["act_id"]), "before_shipment_id" not in act, act.get("entry_id", 0),
        ))
    service_claims = {}
    for act in [*earlier, value["totals"]]:
        if act.get("kind") == "service_reversal":
            restored = service_claims.pop(act["act_id"], None)
            if restored is None:
                raise service.AccountingError("Сторно услуги требует исходного зачёта по банковским квитанциям")
            claims, books = restored
            original = [before + restored for before, restored in zip(original, claims, strict=True)]
            carrying = [before + restored for before, restored in zip(carrying, books, strict=True)]
            continue
        amount = _units(act["advance_applied"])
        available = original
        if (cutoff := act.get("entry_id")) is not None:
            available = [
                balance if row["entry_id"] < cutoff and row["date"] <= act["date"] else 0
                for row, balance in zip(sources, original, strict=True)
            ]
        if amount > sum(available):
            raise service.AccountingError("Зачёт аванса превышает подтверждённые поступления")
        claims = _split(amount, available)
        books = [_consume(used, before, book)[1]
                 for used, before, book in zip(claims, original, carrying, strict=True)]
        if "before_shipment_id" in act:
            service_claims[act["act_id"]] = (claims, books)
        original = [before - used for before, used in zip(original, claims, strict=True)]
        carrying = [before - book for before, book in zip(carrying, books, strict=True)]
    return [(source, amount, book)
            for source, amount, book in zip(sources, claims, books, strict=True) if amount]


def _by_line(value, draft):
    """Split issued invoice rows over the claimed portions in receipt order."""
    claims = iter(_advance_claims(value))
    source, available, book = next(claims, (None, 0, 0))
    for row in draft:
        if row["role"] != "customer_advance":
            continue
        remaining = _units(row["original_amount"])
        legs = []
        while remaining:
            if source is None:
                raise service.AccountingError("Зачёт аванса превышает подтверждённые поступления")
            used, applied = _consume(remaining, available, book)
            legs.append((source, used, applied))
            available -= used
            book -= applied
            remaining -= used
            if not available:
                source, available, book = next(claims, (None, 0, 0))
        yield row["line_no"], legs
    if source is not None:
        raise service.AccountingError("Распределение аванса по строкам счёта не сошлось")


def _byn(row, amount=None):
    return LineInput(
        account=row["account"], side=row["side"], dimensions=row["dimensions"],
        amount=row["amount_byn"] if amount is None else amount,
        quantity=row.get("quantity"),
    )


def _foreign_block(row, original, book, rate, evidence, revenue):
    official = fx_revaluation._converted(Decimal(_text(original)), Decimal(rate["rate"]), rate["rate_scale"])
    foreign = LineInput(
        account=row["account"], side="debit", amount=official, dimensions=row["dimensions"],
        original_amount=_text(original), **rate,
    )
    proof = {"role": row["role"], "invoice_line": row["line_no"], **evidence}
    block = [(foreign, proof)]
    carry = book - _units(format(official, ".2f"))
    if carry:
        adjustment = LineInput(
            account=row["account"], side="debit" if carry > 0 else "credit",
            amount=_text(abs(carry)), dimensions=row["dimensions"],
        )
        kind = "receipt_conversion" if "bank_entry_id" in evidence else "shipment_conversion"
        block.append((adjustment, {**proof, "carrying_currency": row["currency"],
                                   "carry_byn": _text(carry), "carry_kind": kind}))
    if book:
        block.append((_byn(revenue, _text(book)), None))
    return block


def _pool_block(row, difference, revenue):
    """Retain the approved pooled estimate independently of individual receipts."""
    advance_side, revenue_side = ("debit", "credit") if difference > 0 else ("credit", "debit")
    amount = _text(abs(difference))
    adjustment = LineInput(account=row["account"], side=advance_side, amount=amount, dimensions=row["dimensions"])
    offset = LineInput(account=revenue["account"], side=revenue_side, amount=amount, dimensions=revenue["dimensions"])
    evidence = {
        "role": "customer_advance", "invoice_line": row["line_no"], "carrying_currency": row["currency"],
        "carry_byn": _text(difference), "carry_kind": "advance_pool_allocation",
    }
    return [(adjustment, evidence), (offset, None)]


def _blocks(value, draft):
    advances = dict(_by_line(value, draft))
    revenues = {row["line_no"]: row for row in draft if row["role"] == "sales_revenue"}
    vat_credit = {row["line_no"]: row for row in draft if row["role"] == "vat_payable"}
    stock = iter(row for row in draft if row["role"] == "inventory_issue")
    for row in draft:
        role = row["role"]
        if role == "receivable":
            quote = value["shipment_rate"]
            rate = {"currency": quote["currency"], "rate": quote["official_rate"], "rate_scale": quote["scale"],
                    "rate_date": quote["date"], "rate_source": f"NBRB:{quote['audit_id']}"}
            yield _foreign_block(
                row, _units(row["original_amount"]), _units(row["amount_byn"]), rate,
                {"rate_audit_id": quote["audit_id"]}, revenues.get(row["line_no"]),
            )
        elif role == "customer_advance":
            positions = advances[row["line_no"]]
            revenue = revenues[row["line_no"]]
            for receipt, original, book in positions:
                yield _foreign_block(
                    row, original, book, receipt["rate"],
                    {"bank_entry_id": receipt["entry_id"], "bank_receipt_digest": receipt["digest"]},
                    revenue,
                )
            difference = _units(row["amount_byn"]) - sum(book for _, _, book in positions)
            if difference:
                yield _pool_block(row, difference, revenue)
        elif role == "vat_on_revenue":
            yield [(_byn(row), None), (_byn(vat_credit[row["line_no"]]), None)]
        elif role == "cost_of_sales":
            inventory = next(stock)
            yield [(_byn(row), None), (_byn(inventory), None)]


def _accumulate(positions, *, account, dimensions, side, amount, currency, original=None, quantity=None):
    key = (account, tuple(sorted(dimensions.items())))
    sign = 1 if side == "debit" else -1
    positions[key, "book_byn"] += amount * sign
    if original is not None:
        positions[key, currency] += original * sign
    if quantity is not None:
        positions[key, "quantity"] += quantity * sign


def _require_same_positions(draft, pages):
    expected, actual = Counter(), Counter()
    for row in draft:
        _accumulate(
            expected, account=row["account"], dimensions=row["dimensions"], side=row["side"],
            amount=Decimal(row["amount_byn"]), currency=row.get("currency", "BYN"),
            original=Decimal(row["original_amount"]) if "original_amount" in row else None,
            quantity=Decimal(row["quantity"]) if "quantity" in row else None,
        )
    for page in pages:
        for line, _ in page:
            _accumulate(
                actual, account=line.account, dimensions=line.dimensions, side=line.side,
                amount=line.amount, currency=line.currency, original=line.original_amount, quantity=line.quantity,
            )
    if expected != actual:
        raise service.AccountingError("Строки журнала расходятся с рассчитанными суммами и количеством")


def compile_pages(reviewed, source, review_digest):
    """Store enough evidence to attribute every foreign line and BYN carrying adjustment."""
    value = reviewed["valuation"]
    on = date.fromisoformat(value["operation_date"])
    pages, page = [], []
    for block in _blocks(value, reviewed["draft_lines"]):
        if len(page) + len(block) > 1000:
            pages.append(page)
            page = []
        page.extend(block)
    if page:
        pages.append(page)

    _require_same_positions(reviewed["draft_lines"], pages)
    result = []
    for index, rows in enumerate(pages, start=1):
        if sum(line.amount if line.side == "debit" else -line.amount for line, _ in rows) != 0:
            raise service.AccountingError("Страница валютной отгрузки не сбалансирована")
        posting = PostingInput(
            source=source if index == 1 else f"{source}:part:{index}",
            source_version=1, operation="inventory_sale", policy_id=value["policy_id"],
            document_date=on, operation_date=on, posting_date=on,
            rule_version=f"fx-shipment-v1:{review_digest}",
            explanation=f"Признание реализации по складскому акту № {value['act_id']}",
            lines=[line for line, _ in rows],
        )
        result.append({
            "posting": posting.model_dump(mode="json"),
            "digest": service.digest(posting),
            "foreign_line_basis": [
                {"line_number": number, **proof}
                for number, (_, proof) in enumerate(rows, start=1) if proof is not None
            ],
        })
    return result
