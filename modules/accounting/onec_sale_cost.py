"""Reconcile a trusted 1C export with the ledger before releasing period close."""
from calendar import monthrange
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BeforeValidator,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_serializer,
)
from sqlalchemy import func, select
from sqlalchemy.exc import MultipleResultsFound

from core.domain.models import SyncLink
from modules.accounting import service
from modules.accounting.models import Audit, Entry, Line, Policy, SourceControl
from modules.accounting.onec_item_cost import GoodsLine, ItemBasis
from modules.accounting.schemas import Input, Money, PostingInput, Quantity, exact

PREFIX = "1c:sale-cost:"
LEGACY_PREFIX = "1c:sale:"
SALE_ENTITY = "Document_РеализацияТоваровУслуг"
OPERATION = "onec_sale_import"
REVERSAL = "onec_sale_reversal"
REVERSAL_RULE = "onec-sale-reversal-v1:"
SALE_RULE = "onec-sale-v1:"
BUYER, REVENUE, COST, STOCK = "62.01", "90.01.1", "90.04.1", "41.01"
ADVANCE = "62.02"
OUTPUT_VAT, VAT_PAYABLE = "90.02", "68.02.1"
SignedMoney = Annotated[Decimal, BeforeValidator(exact), Field(max_digits=20, decimal_places=2)]


class Sale(Input):
    document: UUID
    organization: UUID
    number: str = Field(min_length=1, max_length=80)
    day: date
    revenue: Money
    currency: Literal["BYN"]
    posted: Literal[True]
    goods: list[GoodsLine] | None = Field(default=None, min_length=1, max_length=1000)

    @model_serializer(mode="wrap")
    def preserve_original_payload(self, serialize):
        row = serialize(self)
        if self.goods is None:
            row.pop("goods", None)
        return row

    @field_validator("goods")
    @classmethod
    def unique_goods(cls, rows):
        if rows is None:
            return None
        if (len({row.line for row in rows}) != len(rows)
                or len({row.item_id for row in rows}) != len(rows)
                or any(not row.item_id.int for row in rows)):
            raise ValueError("Товарные строки 1С должны иметь разные номера и идентификаторы.")
        return sorted(rows, key=lambda row: row.line)


class CostMovement(Input):
    document: UUID
    organization: UUID
    day: date
    line: int = Field(gt=0)
    amount: Money
    completed: Literal[True]


class Posting(Input):
    document: UUID
    organization: UUID
    day: date
    line: int = Field(gt=0)
    debit: str
    credit: str
    amount: Money


def _posting_totals(postings):
    totals = {}
    for line in postings:
        key = line.debit, line.credit
        totals[key] = totals.get(key, Decimal(0)) + line.amount
    return totals


def _cost_posting_numbers(postings):
    return ", ".join(str(row.line) for row in postings if (row.debit, row.credit) == (COST, STOCK))


class Correction(Sale):
    original: UUID
    revenue: SignedMoney = Field(lt=0)
    goods: None = Field(default=None, exclude=True)


class CorrectionMovement(CostMovement):
    amount: SignedMoney = Field(lt=0)


class CorrectionPosting(Posting):
    amount: SignedMoney


class InventoryIssue(Input):
    document: UUID
    organization: UUID
    day: date
    line: int = Field(gt=0)
    direction: Literal["issue"]
    quantity: Quantity
    amount: Money
    incomplete: Literal[False]


class FinalSale(Input):
    sale: Sale
    calculation: UUID
    calculation_organization: UUID
    calculation_day: date
    calculation_confirmed: Literal[True]
    reflected: Literal[True]
    movements: list[CostMovement] = Field(max_length=1000)
    postings: list[Posting] = Field(max_length=1000)
    zero_inventory_issue: InventoryIssue | None = None
    item_basis: ItemBasis | None = None

    @model_serializer(mode="wrap")
    def preserve_original_payload(self, serialize):
        row = serialize(self)
        if self.item_basis is None:
            row.pop("item_basis", None)
        return row

    @field_validator("movements", "postings")
    @classmethod
    def by_native_line(cls, rows):
        return sorted(rows, key=lambda row: row.line)

    def confirmed_cost(self) -> Decimal:
        sale = self.sale
        rows = [*self.postings, *self.movements]
        if self.zero_inventory_issue is not None:
            rows.append(self.zero_inventory_issue)
        _verify_calculation(self, rows)
        postings = _posting_totals(self.postings)
        if (set(postings) != {(BUYER, REVENUE), (COST, STOCK)}
                or len({row.line for row in self.postings}) != len(self.postings)
                or postings[BUYER, REVENUE] != sale.revenue or sale.revenue <= 0):
            raise service.AccountingError("Проводки 1С не подтверждают выручку и себестоимость реализации.")
        cost = postings[COST, STOCK]
        if len({row.line for row in self.movements}) != len(self.movements):
            raise service.AccountingError("Повторяется строка расчёта 1С.")
        if cost:
            if sum((row.amount for row in self.movements), Decimal(0)) != cost:
                raise service.AccountingError("Себестоимость в расчёте и в проводке 1С расходится.")
        elif (self.zero_inventory_issue is None or self.zero_inventory_issue.amount
              or any(row.amount for row in self.movements)):
            raise service.AccountingError("Для нулевой себестоимости нужна сверенная выдача товара с нулевой стоимостью.")
        return cost

    def item_details(self):
        goods, basis = self.sale.goods, self.item_basis
        if goods is None and basis is None:
            return None
        if (goods is None or basis is None or (basis.document, basis.organization, basis.day) != (
            self.sale.document, self.sale.organization, self.sale.day,
        )):
            raise service.AccountingError("Основание по товарам относится к другой реализации 1С.")
        zero_postings = sum((row.debit, row.credit, row.amount) == (COST, STOCK, 0) for row in self.postings)
        return basis.project(goods, self.movements, zero_postings)


class NativeSide(Input):
    dimensions: dict[str, str] = Field(default_factory=dict, max_length=50)
    quantity: Quantity | None = None

    @field_validator("dimensions")
    @classmethod
    def require_source_dimensions(cls, dimensions):
        if any(not key or key.startswith("onec_") or not value.strip() for key, value in dimensions.items()):
            raise ValueError("Нужны исходные значения аналитики 1С.")
        return dimensions


class NativePosting(Posting):
    debit_basis: NativeSide
    credit_basis: NativeSide
    goods_line: int | None = Field(default=None, gt=0)


class NativeItemCost(Input):
    line: int = Field(gt=0)
    vat: Money
    base_cost: Money
    extra_cost: Money
    movement_lines: list[Annotated[int, Field(gt=0)]] = Field(min_length=1, max_length=1000)


class NativeSale(FinalSale):
    """Original shipment revenue, VAT, advance application and detailed inventory issue."""
    postings: list[NativePosting] = Field(min_length=1, max_length=1000)
    vat: Money
    advance: Money
    source_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    items: list[NativeItemCost] = Field(min_length=1, max_length=1000)
    item_basis: None = Field(default=None, exclude=True)
    zero_inventory_issue: None = Field(default=None, exclude=True)

    @field_validator("items")
    @classmethod
    def by_goods_line(cls, items):
        return sorted(items, key=lambda row: row.line)

    def confirmed_cost(self) -> Decimal:
        _verify_calculation(self, [*self.postings, *self.movements])
        gross = self.sale.revenue
        expected = {(BUYER, REVENUE): gross}
        if self.vat:
            expected[OUTPUT_VAT, VAT_PAYABLE] = self.vat
        if self.advance:
            expected[ADVANCE, BUYER] = self.advance
        totals = _posting_totals(self.postings)
        cost = totals.get((COST, STOCK), Decimal(0))
        expected[COST, STOCK] = cost
        if (totals != expected or gross <= self.vat or self.advance > gross or cost <= 0
                or len({row.line for row in self.postings}) != len(self.postings)
                or any(not row.amount for row in self.postings)):
            raise service.AccountingError("Не совпадают проводки реализации, НДС, зачёта аванса или себестоимости 1С.")
        goods = {row.line: row for row in self.sale.goods or []}
        movements = {row.line: row.amount for row in self.movements}
        references = [line for item in self.items for line in item.movement_lines]
        if (not goods or {item.line for item in self.items} != goods.keys() or len(self.items) != len(goods)
                or len(movements) != len(self.movements) or set(references) != movements.keys()
                or len(references) != len(movements) or sum(item.vat for item in self.items) != self.vat):
            raise service.AccountingError("Не совпадает состав товарных строк и движений себестоимости 1С.")
        goods_values = defaultdict(Decimal)
        goods_quantities = defaultdict(Decimal)
        settlement = set()
        for row in self.postings:
            key = row.debit, row.credit
            if key in {(BUYER, REVENUE), (COST, STOCK)}:
                item = goods.get(row.goods_line)
                if (item is None or row.debit_basis.quantity is not None
                        or row.credit_basis.quantity is None
                        or row.credit_basis.dimensions.get("sku") != item.sku
                        or (row.credit == STOCK and not row.credit_basis.dimensions.get("warehouse"))):
                    raise service.AccountingError("Товарная проводка 1С не связана с исходной строкой и количеством.")
                bucket = row.goods_line, row.credit
                goods_values[bucket] += row.amount
                goods_quantities[bucket] += row.credit_basis.quantity
            elif any(value is not None for value in (row.goods_line, row.debit_basis.quantity, row.credit_basis.quantity)):
                raise service.AccountingError("Проводка НДС или аванса не должна содержать товарное количество.")
            for account, basis in ((row.debit, row.debit_basis), (row.credit, row.credit_basis)):
                if account in {BUYER, ADVANCE}:
                    settlement.add((basis.dimensions.get("counterparty"), basis.dimensions.get("contract")))
        if len(settlement) != 1 or not all(next(iter(settlement))):
            raise service.AccountingError("Выручка и зачёт аванса 1С должны относиться к одному покупателю и договору.")
        for item in self.items:
            row = goods[item.line]
            row_cost = item.base_cost + item.extra_cost
            if (item.vat > row.revenue or goods_values[item.line, REVENUE] != row.revenue
                    or goods_values[item.line, STOCK] != row_cost
                    or sum(movements[line] for line in item.movement_lines) != row_cost
                    or any(goods_quantities[item.line, account] != row.quantity for account in (REVENUE, STOCK))):
                raise service.AccountingError("Стоимость, выручка или количество не совпали по товарным строкам 1С.")
        return cost

    def item_details(self):
        goods = {row.line: row for row in self.sale.goods}
        return [{
            **goods[item.line].summary(), "state": "confirmed", "cost": f"{item.base_cost + item.extra_cost:.2f}",
            "base_cost": f"{item.base_cost:.2f}", "extra_cost": f"{item.extra_cost:.2f}",
            "movement_lines": item.movement_lines, "zero_issue_lines": [],
        } for item in self.items]


class FinalCorrection(FinalSale):
    sale: Correction
    movements: list[CorrectionMovement] = Field(min_length=1, max_length=1000)
    postings: list[CorrectionPosting] = Field(min_length=3, max_length=3)
    zero_inventory_issue: None = None
    item_basis: None = Field(default=None, exclude=True)

    def confirmed_cost(self) -> Decimal:
        _verify_calculation(self, [*self.postings, *self.movements])
        postings = {(row.debit, row.credit): row.amount for row in self.postings}
        if (set(postings) != {(BUYER, REVENUE), (COST, STOCK), (BUYER, ADVANCE)}
                or len({row.line for row in self.postings}) != 3
                or postings[BUYER, REVENUE] != self.sale.revenue
                or postings[BUYER, ADVANCE] != -self.sale.revenue):
            raise service.AccountingError("Проводки 1С не подтверждают полное исправление реализации.")
        cost = postings[COST, STOCK]
        if (len({row.line for row in self.movements}) != len(self.movements)
                or cost >= 0 or sum((row.amount for row in self.movements), Decimal(0)) != cost):
            raise service.AccountingError("Исправление себестоимости 1С расходится с расчётом.")
        return cost


SaleResult = NativeSale | FinalSale
CONFIRMED_SALE = TypeAdapter(SaleResult)


class Export(Input):
    observations: list[Sale] = Field(default_factory=list, max_length=1000)
    results: list[SaleResult] = Field(default_factory=list, max_length=1000)
    correction_observations: list[Correction] = Field(default_factory=list, max_length=1000)
    corrections: list[FinalCorrection] = Field(default_factory=list, max_length=1000)


async def apply_export(session, org_id, package, actor="onec-local-export", event_bus=None):
    for sale in package.observations:
        await observe(session, org_id, sale, actor)
    entries = [(await reconcile(session, org_id, result, actor, event_bus)).id for result in package.results]
    for document in package.correction_observations:
        await observe(session, org_id, document, actor)
    for result in package.corrections:
        entries.append((await reconcile(session, org_id, result, actor, event_bus)).id)
    return entries


def _verify_calculation(packet, rows):
    sale = packet.sale
    if (not packet.calculation.int or packet.calculation == sale.document
            or (isinstance(sale, Correction) and packet.calculation == sale.original)):
        raise service.AccountingError("Не идентифицирован отдельный документ расчёта 1С.")
    last_day = sale.day.replace(day=monthrange(sale.day.year, sale.day.month)[1])
    if packet.calculation_organization != sale.organization or packet.calculation_day != last_day:
        raise service.AccountingError("Расчёт 1С относится к другому юрлицу или периоду.")
    if any((row.document, row.organization, row.day) != (sale.document, sale.organization, sale.day)
           for row in rows):
        raise service.AccountingError("Строки 1С относятся к другой реализации, юрлицу или дате.")


async def _control(session, org_id, sale):
    return await session.scalar(select(SourceControl).where(
        SourceControl.organization_id == org_id, SourceControl.source == PREFIX + str(sale.document),
    ))


async def _reject_existing_legacy_entry(session, org_id, sale):
    existing = await session.scalar(select(Entry.id).where(
        Entry.organization_id == org_id, func.lower(Entry.source) == LEGACY_PREFIX + str(sale.document),
    ).limit(1))
    if existing is not None:
        raise service.AccountingError("Реализация 1С уже отражена по первоначальному ключу. Требуется сверка.")


async def _reject_historical_sale(session, org_id, document):
    from modules.accounting.onec_ledger_replay import historical_recorder_entry

    if await historical_recorder_entry(session, org_id, SALE_ENTITY, document) is not None:
        raise service.AccountingError(
            "Реализация уже отражена в исторической книге 1С. Повторное проведение заблокировано."
        )


async def reject_legacy_post(session, org_id, source):
    """Prevent re-posting a realization through the original 1C sale alias."""
    ref = source.casefold().removeprefix(LEGACY_PREFIX)
    canonical = PREFIX + ref
    control = await session.scalar(select(SourceControl.id).where(
        SourceControl.organization_id == org_id, SourceControl.source == canonical,
    ))
    if control is not None:
        raise service.AccountingError("Реализация 1С уже зарегистрирована для сверки себестоимости.")
    try:
        document = UUID(ref)
    except ValueError:
        return
    await _reject_historical_sale(session, org_id, document)


async def _verify_owner(session, org_id, sale):
    if not sale.document.int or not sale.organization.int:
        raise service.AccountingError("Реализация или организация 1С не идентифицирована.")
    bindings = (await session.scalars(select(SyncLink.external_ref).where(
        SyncLink.entity_type == "organization", SyncLink.entity_id == org_id,
        SyncLink.system == "1c", SyncLink.origin == "1c", SyncLink.direction == "in",
        SyncLink.state == "synced",
    ))).all()
    if bindings != [str(sale.organization)]:
        raise service.AccountingError("Юрлицо реализации 1С не совпадает с привязкой бухгалтерской книги.")


async def observed_sale(session, org_id, source):
    row = (await session.scalars(select(Audit).where(
        Audit.organization_id == org_id, Audit.action == "onec_sale_observed",
        Audit.detail["source"].as_string() == source,
    ))).one_or_none()
    if row is None:
        return None
    payload = row.detail["sale"]
    return (Correction if "original" in payload else Sale).model_validate(payload)


def _confirmed_amounts(packet, cost):
    gross = packet.sale.revenue
    revenue = gross - packet.vat if isinstance(packet, NativeSale) else gross
    amounts = {"revenue": f"{revenue:.2f}", "cost": f"{cost:.2f}", "gross_profit": f"{revenue - cost:.2f}"}
    if isinstance(packet, NativeSale):
        amounts.update(amount_with_vat=f"{gross:.2f}", vat=f"{packet.vat:.2f}", advance=f"{packet.advance:.2f}")
    return amounts


async def source_evidence(session, org_id, document: UUID, *, month=None, version=None, archived=None):
    """Read the registered source or the exact evidence used by an archived report row."""
    source = PREFIX + str(document)
    error = "Основание себестоимости 1С расходится с сохранёнными данными."
    try:
        sale = await observed_sale(session, org_id, source)
    except (MultipleResultsFound, ValidationError, KeyError, TypeError) as exc:
        raise service.AccountingError(error) from exc
    if sale is None:
        return None
    if sale.document != document:
        raise service.AccountingError(error)
    correction = isinstance(sale, Correction)
    result = {
        "organization_id": org_id, "source": source, "number": sale.number, "day": str(sale.day),
        "document_kind": "Исправление реализации" if correction else "Реализация",
        "revenue": f"{sale.revenue:.2f}",
    }
    if archived is None:
        control = await _control(session, org_id, sale)
        if control is None or (control.month, control.version) != (month, version) or str(sale.day)[:7] != month:
            return None
        result.update(month=month, version=version)
        if control.entry_id is None:
            if sale.goods:
                result["items"] = [{**row.summary(), "state": "pending", "cost": None} for row in sale.goods]
            return {**result, "cost": None, "state": "pending"}
        entry_id = control.entry_id
    else:
        entry_id = archived["entry_id"]

    entry = await session.get(Entry, entry_id)
    operation, rule = (REVERSAL, REVERSAL_RULE) if correction else (OPERATION, SALE_RULE)
    if entry is None or (entry.organization_id, entry.source, entry.operation, entry.posting_date) != (
        org_id, source, operation, sale.day,
    ) or (archived is None and entry.source_version != version):
        raise service.AccountingError(error)
    try:
        audit = (await session.scalars(select(Audit).where(
            Audit.organization_id == org_id, Audit.action == "onec_sale_reconciled",
            Audit.detail["source"].as_string() == source,
        ))).one_or_none()
        if audit is None or audit.detail.get("entry_id") != entry_id:
            raise service.AccountingError(error)
        raw = audit.detail.get("evidence")
        packet = FinalCorrection.model_validate(raw) if correction else CONFIRMED_SALE.validate_python(raw)
    except (MultipleResultsFound, ValidationError) as exc:
        raise service.AccountingError(error) from exc
    packet_digest = service.digest(packet)
    if packet.sale != sale or entry.rule_version != rule + packet_digest:
        raise service.AccountingError(error)
    cost = packet.confirmed_cost()
    result.update(
        state="confirmed", entry_id=entry.id, calculation=str(packet.calculation),
        calculation_day=str(packet.calculation_day), ledger_line=_cost_posting_numbers(packet.postings),
        movement_lines=[row.line for row in packet.movements],
        zero_issue_line=packet.zero_inventory_issue.line if cost == 0 and packet.zero_inventory_issue else None,
        **_confirmed_amounts(packet, cost),
    )
    items = packet.item_details()
    if items is not None:
        result.update(items=items, item_basis_digest=packet_digest)
    if archived is not None:
        if correction:
            original = await session.get(Entry, entry.correction_of) if entry.correction_of else None
            if original is None or (original.organization_id, original.source, original.operation) != (
                org_id, PREFIX + str(sale.original), OPERATION,
            ):
                raise service.AccountingError(error)
            try:
                original_sale = await _correction_origin(session, org_id, sale)
            except (MultipleResultsFound, ValidationError, KeyError, TypeError) as exc:
                raise service.AccountingError(error) from exc
            result.update(original=str(sale.original), original_number=original_sale.number,
                          original_entry_id=str(original.id))
        fields = ("state", "source", "number", "revenue", "cost", "gross_profit", "calculation", "calculation_day",
                  "ledger_line", "original", "original_number", "original_entry_id", "item_basis_digest",
                  "amount_with_vat", "vat", "advance")
        if any(archived.get(key) != result.get(key) for key in fields):
            raise service.AccountingError(error)
    return result


async def _correction_origin(session, org_id, correction):
    source = PREFIX + str(correction.original)
    sale = await observed_sale(session, org_id, source)
    if (sale is None or isinstance(sale, Correction) or sale.organization != correction.organization
            or sale.day > correction.day or sale.revenue != -correction.revenue):
        raise service.AccountingError("Исправление 1С не совпадает с исходной реализацией.")
    return sale


async def _original_sale(session, org_id, correction):
    sale = await _correction_origin(session, org_id, correction)
    source = PREFIX + str(sale.document)
    control = await _control(session, org_id, sale)
    if control is None or control.entry_id is None:
        raise service.AccountingError("Исходная реализация 1С ещё не проведена в ERP.")
    entry = await session.get(Entry, control.entry_id)
    if entry is None or (entry.organization_id, entry.source, entry.operation) != (org_id, source, OPERATION):
        raise service.AccountingError("Проводка исходной реализации 1С не подтверждена.")
    line = await session.scalar(select(Line).where(
        Line.entry_id == entry.id, Line.account_code == REVENUE, Line.side == "credit",
        Line.dimensions["onec_number"].as_string().is_not(None),
    ))
    if line is not None and "onec_amount_with_vat" in line.dimensions:
        raise service.AccountingError("Для исправления полной реализации нужен сверенный комплект исходных проводок.")
    if line is None or line.amount != sale.revenue or "onec_cost" not in line.dimensions:
        raise service.AccountingError("Не подтверждены суммы исходной реализации 1С.")
    return sale, entry, Decimal(line.dimensions["onec_cost"])


async def observe(session, org_id, sale: Sale, actor):
    """Register a conducted export as awaiting final costing, idempotently."""
    from modules.accounting.gateway import AccountingService

    await service.lock_organization(session, org_id)
    await _verify_owner(session, org_id, sale)
    current = await _control(session, org_id, sale)
    if current is None or current.entry_id is None:
        await _reject_historical_sale(session, org_id, sale.document)
    if isinstance(sale, Correction):
        await _correction_origin(session, org_id, sale)
    elif sale.revenue <= 0:
        raise service.AccountingError("Для этого импорта нужна проведённая реализация с положительной выручкой.")
    if sale.goods is not None and sum(row.revenue for row in sale.goods) != sale.revenue:
        raise service.AccountingError("Выручка товарных строк 1С расходится с реализацией.")
    source = PREFIX + str(sale.document)
    if current is not None:
        if await observed_sale(session, org_id, source) != sale:
            raise service.AccountingError("Изменилась исходная реализация 1С. Требуется сверка.")
        return current

    if isinstance(sale, Correction):
        other = await session.scalar(select(Audit.id).where(
            Audit.organization_id == org_id, Audit.action == "onec_sale_observed",
            Audit.detail["sale"]["original"].as_string() == str(sale.original),
        ).limit(1))
        if other is not None:
            raise service.AccountingError("Для исходной реализации 1С уже загружено исправление.")
    await _reject_existing_legacy_entry(session, org_id, sale)
    await AccountingService().record_source_change(session, org_id, actor, source, 1, str(sale.day))
    service.audit(session, org_id, actor, "onec_sale_observed", {
        "source": source, "sale": sale.model_dump(mode="json"),
    })
    await session.flush()
    return await _control(session, org_id, sale)


def _posting_lines(packet, proof):
    dimensions = {f"onec_{key}": value for key, value in proof.items()}
    if isinstance(packet, NativeSale):
        lines = []
        marked_revenue = False
        for row in packet.postings:
            debit_dimensions = row.debit_basis.dimensions
            credit_dimensions = row.credit_basis.dimensions
            if row.credit == REVENUE and not marked_revenue:
                credit_dimensions = {**credit_dimensions, **dimensions}
                marked_revenue = True
            lines.extend([
                {"account": row.debit, "side": "debit", "amount": row.amount, "dimensions": debit_dimensions},
                {"account": row.credit, "side": "credit", "amount": row.amount, "dimensions": credit_dimensions,
                 # Other native quantities are retained verbatim in the import evidence.
                 "quantity": row.credit_basis.quantity if row.credit == STOCK else None},
            ])
        return lines
    lines = []
    for (native_debit, native_credit), amount in _posting_totals(packet.postings).items():
        # A verified zero stays in the source evidence, without a zero-value ledger entry.
        if amount:
            debit, credit = (native_debit, native_credit) if amount > 0 else (native_credit, native_debit)
            for side, account in (("debit", debit), ("credit", credit)):
                lines.append({"account": account, "side": side, "amount": abs(amount),
                              "dimensions": dimensions if account == REVENUE else {}})
    return lines


async def reconcile(session, org_id, packet: FinalSale, actor, event_bus=None):
    """Import the final source exactly once under the same lock as quarter close."""
    sale = packet.sale
    await service.lock_organization(session, org_id)
    await _verify_owner(session, org_id, sale)
    control = await _control(session, org_id, sale)
    if control is None or control.entry_id is None:
        await _reject_historical_sale(session, org_id, sale.document)
    cost = packet.confirmed_cost()
    items = packet.item_details()
    source = PREFIX + str(sale.document)
    if control is None or await observed_sale(session, org_id, source) != sale:
        raise service.AccountingError("Окончательный расчёт не совпадает с ранее загруженной реализацией 1С.")
    await _reject_existing_legacy_entry(session, org_id, sale)
    correction = isinstance(packet, FinalCorrection)
    operation = REVERSAL if correction else OPERATION
    packet_digest = service.digest(packet)
    rule = (REVERSAL_RULE if correction else SALE_RULE) + packet_digest
    if control.entry_id is not None:
        entry = await session.get(Entry, control.entry_id)
        if entry.rule_version != rule:
            raise service.AccountingError("Себестоимость 1С уже отражена. Изменение требует отдельной корректировки.")
        return entry

    original_details = {}
    original_entry = None
    if correction:
        original_sale, original, original_cost = await _original_sale(session, org_id, sale)
        previous = await session.scalar(select(Entry.id).where(
            Entry.organization_id == org_id, Entry.operation == REVERSAL, Entry.correction_of == original.id,
        ).limit(1))
        if previous is not None or cost != -original_cost:
            raise service.AccountingError("Реализация 1С уже исправлена или отличается сумма себестоимости.")
        original_entry = original.id
        original_details = {"original": str(sale.original), "original_number": original_sale.number,
                            "original_entry_id": str(original.id)}

    policy = await session.scalar(select(Policy).where(
        Policy.organization_id == org_id, Policy.effective_from <= sale.day,
    ).order_by(Policy.effective_from.desc()).limit(1))
    if policy is None or not policy.normative_verified:
        raise service.AccountingError("Требуется применимая подтверждённая учётная политика.")
    accounts = await service.accounts_on(session, org_id, sale.day)
    native = isinstance(packet, NativeSale)
    permitted_roles = {BUYER: "asset", REVENUE: "income", COST: "expense", STOCK: "asset"}
    if correction or native and packet.advance:
        permitted_roles[ADVANCE] = "liability"
    if native and packet.vat:
        permitted_roles.update({OUTPUT_VAT: "income", VAT_PAYABLE: "liability"})
    for code, role in permitted_roles.items():
        account = accounts.get(code)
        tracks_quantity = native and code == STOCK
        if account is None or account.category != role or account.cash or account.quantity_tracking != tracks_quantity:
            raise service.AccountingError(f"Счёт {code} не подходит для импорта стоимости из 1С.")
    proof = {
        "number": sale.number, "calculation": str(packet.calculation), **_confirmed_amounts(packet, cost),
        "calculation_day": str(packet.calculation_day), "ledger_line": _cost_posting_numbers(packet.postings),
        **original_details,
    }
    if items is not None:
        proof["item_basis_digest"] = packet_digest
    document_kind = "Исправление реализации" if correction else "Реализация"
    entry = await service.post(session, org_id, PostingInput(
        source=source, source_version=control.version, operation=operation, policy_id=policy.id, correction_of=original_entry,
        document_date=sale.day, operation_date=sale.day, posting_date=sale.day, rule_version=rule,
        explanation=f"{document_kind} 1С № {sale.number}. Себестоимость подтверждена расчётом и проводкой 1С.",
        lines=_posting_lines(packet, proof),
    ), actor, event_bus, onec_sale_import=True)
    control.entry_id = entry.id
    service.audit(session, org_id, actor, "onec_sale_reconciled", {
        "source": source, "entry_id": entry.id, "evidence": packet.model_dump(mode="json"),
    })
    await session.flush()
    return entry


async def verified_storno(session, org_id, rows):
    """Project original signed 1C sides only after matching the full posted correction."""
    reversals = {}
    for entry, line in rows:
        if entry.operation == REVERSAL:
            reversals.setdefault(entry.source, (entry, []))[1].append(line)
    if not reversals:
        return {}

    evidence = {}
    error = "Красное сторно 1С не совпадает с источником и проводкой ERP."
    records = (await session.scalars(select(Audit).where(
        Audit.organization_id == org_id, Audit.action == "onec_sale_reconciled",
        Audit.detail["source"].as_string().in_(reversals),
    ))).all()
    for record in records:
        source = record.detail["source"]
        if source in evidence or record.detail.get("entry_id") != reversals[source][0].id:
            raise service.AccountingError(error)
        try:
            packet = FinalCorrection.model_validate(record.detail.get("evidence"))
        except ValidationError as exc:
            raise service.AccountingError(error) from exc
        evidence[source] = packet

    result = {}
    sales = {}
    for entry, line in rows:
        if entry.operation == OPERATION and line.account_code == REVENUE and line.side == "credit":
            sales.setdefault(entry.id, []).append((entry, line))
    for source, (entry, lines) in reversals.items():
        packet = evidence.get(source)
        original_lines = sales.get(entry.correction_of, [])
        if (packet is None or source != PREFIX + str(packet.sale.document)
                or entry.posting_date != packet.sale.day
                or entry.rule_version != REVERSAL_RULE + service.digest(packet)
                or len(original_lines) != 1):
            raise service.AccountingError(error)
        [(original, revenue)] = original_lines
        cost = packet.confirmed_cost()
        if (original.source != PREFIX + str(packet.sale.original) or original.posting_date > entry.posting_date
                or revenue.amount != -packet.sale.revenue or revenue.dimensions.get("onec_cost") != f"{-cost:.2f}"):
            raise service.AccountingError(error)
        original_sides = {}
        for row in packet.postings:
            for side, account in (("debit", row.debit), ("credit", row.credit)):
                opposite = "credit" if side == "debit" else "debit"
                posted_side = opposite if row.amount < 0 else side
                original_sides[account, posted_side, abs(row.amount)] = (side, row.amount, row.line)
        if len(lines) != len(original_sides):
            raise service.AccountingError(error)
        for line in lines:
            movement = original_sides.pop((line.account_code, line.side, line.amount), None)
            if (movement is None or line.currency != "BYN" or line.cash
                    or line.original_amount is not None or line.quantity is not None):
                raise service.AccountingError(error)
            if movement[1] < 0:
                result[line.id] = movement
    return result

