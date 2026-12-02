from uuid import UUID

import httpx
import pytest

from modules.integrations.client import OneCClient
from modules.integrations.purchase_source import ENTITY, SERVICE_EXPENSE_ENTITY

ORDER_ANALYTICS_TYPE = "StandardODATA.Document_УчебныйЗаказКлиента"


def ref(number):
    return str(UUID(int=number))


@pytest.fixture
def source():
    return {"Ref_Key": ref(1), "Организация_Key": ref(2), "DataVersion": "v7",
            "Контрагент_Key": ref(3), "Договор_Key": ref(4), "Валюта_Key": ref(5),
            "Posted": True, "DeletionMark": False, "ХозяйственнаяОперация": "Учебная операция",
            "НомерВходящегоДокумента": "001", "ДатаВходящегоДокумента": "2026-09-05T00:00:00",
            "Date": "2026-09-09T10:00:00", "СуммаДокумента": "1234567890123456.79",
            "Товары": [{"LineNumber": "1", "Номенклатура_Key": ref(6), "СтатьяРасходов_Key": ref(7),
                        "СуммаСНДС": "1234567890123456.79", "СуммаНДС": "0.09"}]}


def connector(monkeypatch, source, entity=ENTITY, table="Товары", mapping=""):
    import json

    def respond(request):
        assert request.method == "GET" and request.url.path == f"/{entity}(guid'{ref(1)}')"
        assert table in request.url.params["$select"].split(",")
        raw = json.dumps(source).replace('"1234567890123456.79"', '1234567890123456.79')
        return httpx.Response(200, content=raw.encode())

    gateway = OneCClient(base_url="https://test.invalid", expense_mapping_file=str(mapping))
    monkeypatch.setattr(gateway, "_client", lambda: httpx.Client(transport=httpx.MockTransport(respond)))
    return gateway


async def test_reads_exact_single_version_including_rows(monkeypatch, source):
    gateway = connector(monkeypatch, source)
    original = await gateway.fetch_purchase_original(ref(1), ref(2), "v7")
    assert original["number"] == "001" and original["document_date"] == "2026-09-05"
    assert original["operation_date"] == "2026-09-09" and original["gross"] == "1234567890123456.79"
    assert original["lines"] == [{"number": 1, "item_ref": ref(6), "article_ref": ref(7),
                                 "net": "1234567890123456.70", "vat": "0.09", "gross": "1234567890123456.79"}]
    assert await gateway.fetch_purchase_original(ref(1), ref(2), "v7") == original


@pytest.mark.parametrize("change", [
    {"Posted": False}, {"DeletionMark": True}, {"DataVersion": "v8"}, {"Организация_Key": str(UUID(int=99))},
    {"СуммаДокумента": "1.00"}, {"Товары": []},
])
async def test_inapplicable_original_is_rejected(monkeypatch, source, change):
    with pytest.raises(ValueError):
        await connector(monkeypatch, {**source, **change}).fetch_purchase_original(ref(1), ref(2), "v7")


def service_expense_rows():
    data = [
        ("Техническое обслуживание", "128.33", "25.67", "154.00"),
        ("Управление общим имуществом", "194.70", "38.94", "233.64"),
        ("Техническое обслуживание по тарифу Б", "7.39", "1.48", "8.87"),
        ("Управление общим имуществом", "162.58", "32.52", "195.10"),
        ("Возмещение расходов за месяц", "32.64", "0.00", "32.64"),
    ]
    return [
        {"Ref_Key": ref(1), "LineNumber": i, "ИдентификаторСтроки": f"row-{i}", "Содержание": name,
         "Количество": 1, "Цена": net, "Сумма": net, "СуммаНДС": vat, "СуммаСНДС": gross,
         "СтавкаНДС": "БезНДС" if vat == "0.00" else "НДС20", "СтатьяРасходов": ref(7),
         "СтатьяРасходов_Type": "StandardODATA.Catalog_Расходы", "АналитикаРасходов": "",
         "АналитикаРасходов_Type": "", "Подразделение_Key": ref(8)}
        for i, (name, net, vat, gross) in enumerate(data, 1)
    ]


def service_aliases(article_id):
    return [
        {"supplier_ref": ref(3), "content": name, "department_ref": ref(8), "article_ref": ref(7),
         "article_type": "StandardODATA.Catalog_Расходы", "article_id": article_id}
        for name in dict.fromkeys(row["Содержание"] for row in service_expense_rows())
    ]


async def test_reads_services_assets_as_exact_period_expense(monkeypatch, tmp_path, source):
    import json

    book = {"organization_id": 1, "organization_ref": ref(2), "valid_from": "2026-07-01",
            "operations": ["Учебная операция"], "suppliers": {ref(3): 1}, "contracts": {ref(4): 2},
            "currencies": {ref(5): "BYN"}, "services": {}, "service_expense_aliases": service_aliases(21)}
    mapping = tmp_path / "books.json"
    mapping.write_text(json.dumps({"base_url": "https://test.invalid", "books": [book]}), encoding="utf-8")
    source.pop("Товары")
    source.update({"СуммаДокумента": "624.25", "ЦенаВключаетНДС": False, "Расходы": service_expense_rows()})
    gateway = connector(monkeypatch, source, SERVICE_EXPENSE_ENTITY, "Расходы", mapping)
    result = await gateway.fetch_period_expense(1, ref(1), "v7", services_assets=True)
    assert result["articles"] == [21] * 5 and result["allocation_bases"] == [None] * 5
    original = result["original"]
    assert original["entity"] == SERVICE_EXPENSE_ENTITY and original["gross"] == "624.25"
    second, fourth = original["lines"][1], original["lines"][3]
    assert second["description"] == fourth["description"]
    assert (second["source_line_id"], fourth["source_line_id"], second["gross"], fourth["gross"]) == (
        "row-2", "row-4", "233.64", "195.10")
    for field, value, error in [
        ("Содержание", "Неизвестная услуга", "Строка 2: не сопоставлена"),
        ("Подразделение_Key", ref(99), "Строка 2: не сопоставлена"),
        ("АналитикаРасходов", ref(99), "Строка 2: для аналитики"),
        ("АналитикаРасходов_Type", "Edm.String", "Строка 2: для аналитики"),
        ("СтавкаНДС", "БезНДС", "Строка 2: сумма НДС противоречит"),
        ("Ref_Key", ref(99), "Строка 2 относится к другому документу"),
        ("Сумма", "194.71", "Строка 2: сумма без НДС"),
    ]:
        first_value = source["Расходы"][1][field]
        source["Расходы"][1][field] = value
        with pytest.raises(ValueError, match=error):
            await gateway.fetch_period_expense(1, ref(1), "v7", services_assets=True)
        source["Расходы"][1][field] = first_value

    line = source["Расходы"][1]
    line.update({"АналитикаРасходов": ref(10), "АналитикаРасходов_Type": ORDER_ANALYTICS_TYPE})
    binding = {"analytics_type": ORDER_ANALYTICS_TYPE, "analytics_ref": ref(10), "sales_document_id": 22}
    book["service_order_bindings"] = [binding]
    mapping.write_text(json.dumps({"base_url": "https://test.invalid", "books": [book]}), encoding="utf-8")
    result = await gateway.fetch_period_expense(1, ref(1), "v7", services_assets=True)
    assert result["sales_document_ids"] == {2: 22}
    assert result["original"]["lines"][1]["analytics"] == ref(10)
    line["АналитикаРасходов_Type"] = "Edm.String"
    with pytest.raises(ValueError, match="Строка 2: для аналитики"):
        await gateway.fetch_period_expense(1, ref(1), "v7", services_assets=True)

    book["service_order_bindings"].append({**binding, "analytics_ref": UUID(ref(10)).hex, "sales_document_id": 23})
    mapping.write_text(json.dumps({"base_url": "https://test.invalid", "books": [book]}), encoding="utf-8")
    with pytest.raises(ValueError, match="Карта обмена 1С недоступна или некорректна"):
        await gateway.fetch_period_expense(1, ref(1), "v7", services_assets=True)
