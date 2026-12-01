"""A single versioned purchase original from the ka_copy OData schema."""
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

ENTITY = "Document_ПриобретениеТоваровУслуг"
SERVICE_EXPENSE_ENTITY = "Document_ПриобретениеУслугПрочихАктивов"
FIELDS = ("Ref_Key", "DataVersion", "Posted", "DeletionMark", "Организация_Key", "Контрагент_Key",
          "Договор_Key", "Валюта_Key", "ХозяйственнаяОперация", "НомерВходящегоДокумента",
          "ДатаВходящегоДокумента", "Date", "СуммаДокумента", "Товары")
SERVICE_EXPENSE_FIELDS = (*FIELDS[:-1], "ЦенаВключаетНДС", "Расходы")
ExpenseSourceKind = Literal["purchase", "services-assets"]

LocalId = Annotated[int, Field(gt=0, le=2147483647, strict=True)]


class ServiceExpenseAlias(BaseModel):
    model_config = ConfigDict(extra="forbid")
    supplier_ref: UUID
    content: str = Field(min_length=1, max_length=300)
    department_ref: UUID | None
    article_ref: UUID
    article_type: str = Field(min_length=1, max_length=180)
    article_id: LocalId
    supplier_service_id: LocalId | None = None

    def key(self):
        department = str(self.department_ref) if self.department_ref is not None else None
        return str(self.supplier_ref), self.content, department, str(self.article_ref), self.article_type


class ServiceOrderBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    analytics_type: str = Field(min_length=1, max_length=180, pattern=r"\S")
    analytics_ref: UUID
    sales_document_id: LocalId

    def key(self):
        return self.analytics_type, str(self.analytics_ref)


class ExpenseBook(BaseModel):
    model_config = ConfigDict(extra="forbid")
    organization_id: LocalId
    organization_ref: UUID
    valid_from: date
    operations: set[str]
    suppliers: dict[UUID, LocalId]
    contracts: dict[UUID, LocalId]
    currencies: dict[UUID, Annotated[str, Field(pattern=r"^(BYN|USD|EUR)$")]]
    # Only enumerated item + article pairs are classified as period services.
    services: dict[UUID, dict[UUID, LocalId]]
    service_expense_aliases: list[ServiceExpenseAlias] = Field(default_factory=list)
    service_order_bindings: list[ServiceOrderBinding] = Field(default_factory=list)
    receipt_namespace: str | None = Field(default=None, min_length=1)
    receipt_costs: dict[UUID, dict[UUID, Literal["quantity", "received_value", "weight", "volume", "equal"]]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_cost_rules(self):
        if len({alias.key() for alias in self.service_expense_aliases}) != len(self.service_expense_aliases):
            raise ValueError("Неоднозначное сопоставление строки услуг поставщика.")
        bindings = {binding.key() for binding in self.service_order_bindings}
        if len(bindings) != len(self.service_order_bindings) or any(
            not binding.analytics_ref.int for binding in self.service_order_bindings
        ):
            raise ValueError("Требуется однозначная непустая ссылка аналитики на заказ клиента.")
        if self.receipt_costs and not self.receipt_namespace:
            raise ValueError("Для затрат на поступление укажите источник складских документов.")
        if any(articles.keys() & self.services.get(item, {}).keys() for item, articles in self.receipt_costs.items()):
            raise ValueError("Одна строка не может быть одновременно расходом периода и затратой на поступление.")
        return self


class ExchangeMap(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_url: str
    books: list[ExpenseBook]

    @model_validator(mode="after")
    def unique_books(self):
        for field in ("organization_id", "organization_ref"):
            if len({getattr(book, field) for book in self.books}) != len(self.books):
                raise ValueError("Неоднозначная привязка организации.")
        return self


def bound_book(path, base_url, org):
    if not path or not base_url:
        raise ValueError("Для этой базы 1С не настроен приём расходов.")
    try:
        mapping = ExchangeMap.model_validate_json(Path(path).read_bytes())
    except (OSError, ValueError) as exc:
        raise ValueError("Карта обмена 1С недоступна или некорректна.") from exc
    if mapping.base_url.rstrip("/") == base_url:
        for book in mapping.books:
            if book.organization_id == org:
                return book
    raise ValueError("Для юрлица отсутствует привязка к настроенной базе 1С.")


def map_period_source(original, book, base_digest):
    if (original["organization_ref"] != str(book.organization_ref) or original["operation"] not in book.operations
            or date.fromisoformat(original["operation_date"]) < book.valid_from):
        raise ValueError("Для вида операции, юрлица или даты нет правила обмена.")
    try:
        articles, bases = [], []
        aliases = {alias.key(): alias for alias in book.service_expense_aliases}
        order_bindings = {binding.key(): binding.sales_document_id for binding in book.service_order_bindings}
        currency = book.currencies[UUID(original["currency_ref"])]
        service_ids = {}
        order_ids = {}
        for line in original["lines"]:
            if original["entity"] == SERVICE_EXPENSE_ENTITY:
                if line["analytics_type"] or line["analytics"] not in ("", "00000000-0000-0000-0000-000000000000"):
                    error = f"Строка {line['number']}: для аналитики расходов 1С требуется привязка к заказу клиента."
                    try:
                        binding_key = (line["analytics_type"], reference(line["analytics"]))
                    except ValueError as exc:
                        raise ValueError(error) from exc
                    order_id = order_bindings.get(binding_key)
                    if order_id is None:
                        raise ValueError(error)
                    if currency != "BYN" or Decimal(line["net"]) <= 0:
                        raise ValueError(f"Строка {line['number']}: для привязки к заказу нужна положительная сумма без НДС в BYN.")
                    order_ids[line["number"]] = order_id
                key = (original["supplier_ref"], line["description"], line["department_ref"], line["article_ref"],
                       line["article_type"])
                alias = aliases.get(key)
                if alias is None:
                    raise ValueError(f"Строка {line['number']}: не сопоставлена услуга поставщика и статья расходов.")
                if alias.supplier_service_id is not None:
                    service_ids[line["number"]] = alias.supplier_service_id
                articles.append(alias.article_id)
                bases.append(None)
                continue
            item, article = UUID(line["item_ref"]), UUID(line["article_ref"])
            basis = book.receipt_costs.get(item, {}).get(article)
            if basis and not line.get("receipt_ref"):
                raise ValueError("В строке затрат отсутствует ссылка на документ поступления.")
            if basis and currency != "BYN":
                raise ValueError("Для затрат на поступление требуется первичка в BYN.")
            if not basis and line.get("receipt_ref"):
                raise ValueError("Для строки со ссылкой на поступление требуется правило распределения.")
            articles.append(None if basis else book.services[item][article])
            bases.append(basis)
        return {"original": original, "base_digest": base_digest,
                "supplier_id": book.suppliers[UUID(original["supplier_ref"])],
                "contract_id": book.contracts[UUID(original["contract_ref"])],
                "currency": currency, "articles": articles,
                "receipt_namespace": book.receipt_namespace, "allocation_bases": bases,
                "supplier_services": service_ids, "sales_document_ids": order_ids}
    except (KeyError, TypeError) as exc:
        raise ValueError("Не сопоставлены поставщик, договор, валюта или назначение строки 1С.") from exc


def reference(value, *, optional=False):
    if not isinstance(value, str):
        raise ValueError("Отсутствует ссылка справочника 1С.")
    identity = UUID(value)
    if identity.int:
        return str(identity)
    if not optional:
        raise ValueError("Пустая ссылка в первичке 1С.")
    return None


def money(value):
    if type(value) not in (Decimal, str, int):
        raise ValueError("Некорректная денежная сумма в первичке 1С.")
    try:
        amount = Decimal(value)
        if not amount.is_finite() or not 0 <= amount < 10**18 or amount.quantize(Decimal(".01")) != amount:
            raise ValueError("Требуется неотрицательная сумма в точности до копейки.")
    except InvalidOperation as exc:
        raise ValueError("Некорректная точность суммы в первичке 1С.") from exc
    return amount


def source_date(value):
    if not isinstance(value, str):
        raise ValueError("В документе 1С отсутствует дата.")
    day = datetime.fromisoformat(value).date()
    if day.year == 1:
        raise ValueError("В документе 1С отсутствует дата.")
    return day.isoformat()


def purchase_original(row, document_id, organization_ref, version, *, services_assets=False):
    fields = SERVICE_EXPENSE_FIELDS if services_assets else FIELDS
    if not isinstance(row, dict) or not all(field in row for field in fields):
        raise ValueError("Первичка 1С получена не полностью.")
    if row["Posted"] is not True or row["DeletionMark"] is not False:
        raise ValueError("Требуется проведённый действующий документ 1С.")
    if (reference(row["Ref_Key"]) != document_id or reference(row["Организация_Key"]) != organization_ref
            or row["DataVersion"] != version):
        raise ValueError("Изменились организация, ссылка или версия первички 1С.")
    original_number = row["НомерВходящегоДокумента"]
    operation = row["ХозяйственнаяОперация"]
    if not all(isinstance(value, str) and value.strip() for value in (original_number, operation)):
        raise ValueError("Не заполнен входящий номер или вид операции 1С.")
    goods = row["Расходы" if services_assets else "Товары"]
    if not isinstance(goods, list) or not goods:
        raise ValueError("Отсутствуют строки первичного документа.")
    price_includes_vat = False
    if services_assets:
        price_includes_vat = row["ЦенаВключаетНДС"]
        if not isinstance(price_includes_vat, bool):
            raise ValueError("В документе 1С не указан способ учёта НДС в цене.")
        by_number = {str(line.get("LineNumber")): line for line in goods if isinstance(line, dict)}
        goods = [by_number.get(str(index)) for index in range(1, len(goods) + 1)]
    lines = []
    for index, line in enumerate(goods, 1):
        if not isinstance(line, dict) or str(line.get("LineNumber")) != str(index):
            raise ValueError("Нарушена последовательность строк первички.")
        gross, vat = money(line.get("СуммаСНДС")), money(line.get("СуммаНДС"))
        if gross < vat:
            raise ValueError("НДС превышает сумму строки первички.")
        if services_assets:
            lines.append(service_expense_line(line, index, gross, vat, document_id, price_includes_vat))
            continue
        lines.append({"number": index, "item_ref": reference(line.get("Номенклатура_Key")),
                      "article_ref": reference(line.get("СтатьяРасходов_Key"), optional=True),
                      "net": format(gross - vat, ".2f"), "vat": format(vat, ".2f"), "gross": format(gross, ".2f")})
        if line.get("АналитикаРасходов_Type") in {ENTITY, "StandardODATA." + ENTITY}:
            lines[-1]["receipt_ref"] = reference(line.get("АналитикаРасходов"))
    total = money(row["СуммаДокумента"])
    if total <= 0 or sum(Decimal(line["gross"]) for line in lines) != total:
        raise ValueError("Строки первички не сходятся с суммой документа.")
    original = {"entity": SERVICE_EXPENSE_ENTITY if services_assets else ENTITY,
            "document_id": document_id, "version": version, "organization_ref": organization_ref,
            "supplier_ref": reference(row["Контрагент_Key"]), "contract_ref": reference(row["Договор_Key"]),
            "currency_ref": reference(row["Валюта_Key"]), "operation": operation, "number": original_number,
            "document_date": source_date(row["ДатаВходящегоДокумента"]), "operation_date": source_date(row["Date"]),
            "gross": format(total, ".2f"), "lines": lines}
    if services_assets:
        original["price_includes_vat"] = price_includes_vat
    return original


def service_expense_line(line, index, gross, vat, document_id, price_includes_vat):
    strings = (
        ("description", "Содержание", 300, False),
        ("source_line_id", "ИдентификаторСтроки", 128, True),
        ("article_type", "СтатьяРасходов_Type", 180, False),
        ("analytics", "АналитикаРасходов", 500, True),
        ("analytics_type", "АналитикаРасходов_Type", 180, True),
        ("vat_rate", "СтавкаНДС", 80, False),
    )
    details = {}
    for key, field, limit, allow_empty in strings:
        value = line.get(field)
        if not isinstance(value, str) or len(value) > limit or (not allow_empty and not value.strip()):
            raise ValueError(f"Строка {index}: некорректное поле «{field}».")
        details[key] = value
    # 1C may omit the parent key on rows embedded in the verified document.
    if "Ref_Key" in line and reference(line["Ref_Key"]) != document_id:
        raise ValueError(f"Строка {index} относится к другому документу 1С.")
    amount = money(line.get("Сумма"))
    net = gross - vat
    if amount != net and (not price_includes_vat or amount != gross):
        raise ValueError(f"Строка {index}: сумма без НДС и НДС не совпадают с итогом.")
    if vat and details["vat_rate"].strip() in {"БезНДС", "Без НДС", "НДС0", "0%"}:
        raise ValueError(f"Строка {index}: сумма НДС противоречит указанной ставке.")
    for target, field in (("quantity", "Количество"), ("unit_price", "Цена")):
        try:
            value = Decimal(str(line.get(field)))
            if not value.is_finite() or not 0 <= value < 10**18 or value.as_tuple().exponent < -10:
                raise ValueError(f"Строка {index}: некорректное поле «{field}».")
        except InvalidOperation as exc:
            raise ValueError(f"Строка {index}: некорректное поле «{field}».") from exc
        details[target] = format(value.normalize(), "f")
    return {**details, "number": index, "article_ref": reference(line.get("СтатьяРасходов")),
            "department_ref": reference(line.get("Подразделение_Key"), optional=True),
            "net": format(net, ".2f"), "vat": format(vat, ".2f"), "gross": format(gross, ".2f")}
