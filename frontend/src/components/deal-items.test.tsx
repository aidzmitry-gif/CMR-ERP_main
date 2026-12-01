import { resetCompany } from "@/test/installation-company";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/instance-organization", async () => {
  const fixture = await import("@/test/installation-company");
  return { fetchInstanceOrganization: fixture.fetchTestInstanceOrganization };
});

vi.mock("@/lib/api", () => ({
  updateDealItemIfCurrent: vi.fn(),
  deleteDealItemIfCurrent: vi.fn(),
}));

vi.mock("@/lib/deal-item-catalog-api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/deal-item-catalog-api")>()),
  fetchDealItemsStrict: vi.fn(),
}));

const catalog = vi.hoisted(() => ({ open: vi.fn(), available: true }));
vi.mock("@/components/deal-catalog-workflow", () => ({
  useDealCatalogWorkflow: () => catalog.available ? {
    open: catalog.open,
    picker: { catalogRetainedRows: () => [] },
  } : null,
}));

// Себес/маржа позиций берутся из фасада маржи (тот же источник, что карточка метрик).
// Мокаем только фетч; чистые marginBySku/COST_SRC_LABEL оставляем настоящими.
vi.mock("@/lib/margin", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/margin")>()),
  fetchDealMargin: vi.fn(() => Promise.resolve(null)),
}));

vi.mock("@/lib/procurement-machine", () => ({ organizations: vi.fn(() => Promise.resolve([])) }));
vi.mock("@/lib/procurement-deal-demand", () => ({
  fetchDealDemands: vi.fn(() => Promise.resolve([])),
  createDealDemand: vi.fn(),
}));

import { DealItems } from "@/components/deal-items";
import * as api from "@/lib/api";
import { fetchDealItemsStrict } from "@/lib/deal-item-catalog-api";
import * as margin from "@/lib/margin";

const mock = (fn: unknown) => fn as ReturnType<typeof vi.fn>;
beforeEach(() => {
  resetCompany(1);
  vi.clearAllMocks();
  catalog.available = true;
  vi.mocked(margin.fetchDealMargin).mockResolvedValue(null);
});

const item = { id: 5, sku_id: 1, code: "AKB-60", title: "Аккумулятор 60", unit: "шт", qty: 2, unit_price: 1200, last_price: 1500, min_price: 1450, edit_token: "a".repeat(64) };

function marginWith(cost_source: "demo" | "onec" | "landed") {
  return {
    deal_id: 1, revenue: 3000, cogs_landed: 2000, gross_profit: 1000, margin_pct: 33,
    priced_count: 1, total_count: 1, reason: null,
    lines: [{
      sku_code: "AKB-60", title: "Аккумулятор 60", qty: 2,
      unit_price: 1500, revenue: 3000, unit_landed_cost: 1000, cogs: 2000, margin_pct: 33,
      status: "priced" as const, cost_shipment_id: null, cost_fixed_at: null, cost_fx_rate: null,
      cost_source, price_source: "quote" as const,
    }],
  };
}

describe("DealItems", () => {
  it("открывает каталог для текущей сделки", async () => {
    vi.mocked(fetchDealItemsStrict).mockResolvedValue([]);
    render(<DealItems dealId="1" />);
    expect(await screen.findByText("Позиций пока нет")).toBeInTheDocument();
    expect(fetchDealItemsStrict).toHaveBeenCalledExactlyOnceWith(1);
    fireEvent.click(screen.getByRole("button", { name: "Добавить товар" }));
    expect(catalog.open).toHaveBeenCalledExactlyOnceWith("1");
  });

  it("объясняет, что для открытия каталога нужно обновить карточку", async () => {
    catalog.available = false;
    vi.mocked(fetchDealItemsStrict).mockResolvedValue([]);
    render(<DealItems dealId="1" />);
    await screen.findByText("Позиций пока нет");
    fireEvent.click(screen.getByRole("button", { name: "Добавить товар" }));
    expect(screen.getByRole("alert")).toHaveTextContent("Контекст подбора не подтверждён. Обновите карточку сделки.");
    expect(catalog.open).not.toHaveBeenCalled();
  });

  it("изменение количества и удаление позиции", async () => {
    vi.mocked(fetchDealItemsStrict).mockResolvedValue([item]);
    mock(api.updateDealItemIfCurrent).mockResolvedValue("saved");
    mock(api.deleteDealItemIfCurrent).mockResolvedValue("saved");
    render(<DealItems dealId="1" />);
    expect(await screen.findByText("Аккумулятор 60")).toBeInTheDocument();

    fireEvent.change(screen.getByRole("spinbutton", { name: "Количество Аккумулятор 60", exact: true }), { target: { value: "7" } });
    fireEvent.click(screen.getByRole("button", { name: "Сохранить позицию Аккумулятор 60" }));
    await waitFor(() => expect(api.updateDealItemIfCurrent).toHaveBeenCalledWith(5, 7, 1200, item.edit_token));

    const remove = screen.getByTitle("Удалить позицию");
    await waitFor(() => expect(remove).toBeEnabled());
    fireEvent.click(remove);
    await waitFor(() => expect(api.deleteDealItemIfCurrent).toHaveBeenCalledWith(5, item.edit_token));
  });

  it("показывает себес/маржу и метку источника из фасада (демо)", async () => {
    vi.mocked(fetchDealItemsStrict).mockResolvedValue([item]);
    mock(margin.fetchDealMargin).mockResolvedValue(marginWith("demo"));
    render(<DealItems dealId="1" />);
    expect(await screen.findByText(/маржа 17%/)).toBeInTheDocument();
    expect(screen.getByText(/демо \(не 1С\)/)).toBeInTheDocument();
  });

  it("считает маржу по подтверждённой цене каждой строки одного SKU", async () => {
    const lines = [100, 200, null, 0].map((unit_price, index) => ({
      ...item, id: index + 1, title: `Строка ${index + 1}`, unit_price,
    }));
    vi.mocked(fetchDealItemsStrict).mockResolvedValue(lines);
    const facade = marginWith("onec");
    facade.lines = [100, 200].map((unit_price) => ({
      ...facade.lines[0], unit_price, unit_landed_cost: 80, margin_pct: (unit_price - 80) / unit_price * 100,
    }));
    vi.mocked(margin.fetchDealMargin).mockResolvedValue(facade);
    render(<DealItems dealId="1" />);
    await screen.findByText(/маржа 20%/);
    expect(within(screen.getByText("Строка 1").closest("li")!).getByText(/маржа 20%/)).toBeInTheDocument();
    expect(within(screen.getByText("Строка 2").closest("li")!).getByText(/маржа 60%/)).toBeInTheDocument();
    for (const title of ["Строка 3", "Строка 4"]) {
      const row = within(screen.getByText(title).closest("li")!);
      expect(row.getByText(/себес/)).toBeInTheDocument();
      expect(row.queryByText(/маржа/)).toBeNull();
    }
  });

  it.each([null, 0, 1200])("показывает согласованную цену %s отдельно от истории", async (unit_price) => {
    vi.mocked(fetchDealItemsStrict).mockResolvedValue([{ ...item, unit_price }]);
    render(<DealItems dealId="1" />);
    await screen.findByText(item.title);
    expect(screen.getByText(/История: последняя/)).toBeInTheDocument();
    expect(screen.getByLabelText(`Цена за единицу ${item.title}`)).toHaveValue(unit_price);
    expect(screen.getByText(unit_price === null ? "Цена не подтверждена" : /Согласованная цена:/)).toBeInTheDocument();
  });

  it.each([0, null, 999.25])("сохраняет явную новую цену %s в строке", async (price) => {
    vi.mocked(fetchDealItemsStrict).mockResolvedValue([item]);
    vi.mocked(api.updateDealItemIfCurrent).mockResolvedValue("saved");
    render(<DealItems dealId="1" />);
    await screen.findByText(item.title);
    fireEvent.change(screen.getByLabelText(`Цена за единицу ${item.title}`), { target: { value: price == null ? "" : String(price) } });
    vi.mocked(fetchDealItemsStrict).mockResolvedValueOnce([{ ...item, unit_price: price }]);
    fireEvent.click(screen.getByRole("button", { name: `Сохранить позицию ${item.title}` }));
    await waitFor(() => expect(api.updateDealItemIfCurrent).toHaveBeenCalledWith(item.id, item.qty, price, item.edit_token));
    await waitFor(() => expect(screen.getByRole("button", { name: `Сохранить позицию ${item.title}` })).toBeDisabled());
    expect(screen.getByLabelText(`Цена за единицу ${item.title}`)).toHaveValue(price);
  });

  it.each(["false", "rejection"])("редактирование при %s сохраняет черновик и подтверждённую цену", async (failure) => {
    vi.mocked(fetchDealItemsStrict).mockResolvedValue([item]);
    const update = vi.mocked(api.updateDealItemIfCurrent);
    if (failure === "false") update.mockResolvedValueOnce("unconfirmed");
    else update.mockRejectedValueOnce(new Error("network"));
    update.mockResolvedValueOnce("saved");
    render(<DealItems dealId="1" />);
    await screen.findByText(item.title);
    const agreed = screen.getByText(/Согласованная цена:/).textContent;
    fireEvent.change(screen.getByLabelText(`Цена за единицу ${item.title}`), { target: { value: "0" } });
    fireEvent.change(screen.getByLabelText(`Количество ${item.title}`), { target: { value: "3" } });
    const save = screen.getByRole("button", { name: `Сохранить позицию ${item.title}` });
    fireEvent.click(save);
    expect(await screen.findByRole("alert")).toHaveTextContent("Сохранение не подтверждено");
    expect(screen.getByLabelText(`Цена за единицу ${item.title}`)).toHaveValue(0);
    expect(screen.getByLabelText(`Количество ${item.title}`)).toHaveValue(3);
    expect(screen.getByText(/Согласованная цена:/).textContent).toBe(agreed);
    expect(save).toBeEnabled();
    expect(fetchDealItemsStrict).toHaveBeenCalledTimes(1);
    vi.mocked(fetchDealItemsStrict).mockResolvedValueOnce([{ ...item, qty: 3, unit_price: 0 }]);
    fireEvent.click(save);
    await waitFor(() => expect(save).toBeDisabled());
    expect(update).toHaveBeenNthCalledWith(2, item.id, 3, 0, item.edit_token);
    expect(screen.queryByRole("alert")).toBeNull();
    await waitFor(() => expect(screen.getByText(/Согласованная цена:/).textContent).not.toBe(agreed));
  });

  it("при конфликте сохраняет введённое и не удаляет изменённую строку", async () => {
    vi.mocked(fetchDealItemsStrict).mockResolvedValue([item]);
    vi.mocked(api.updateDealItemIfCurrent).mockResolvedValue("conflict");
    vi.mocked(api.deleteDealItemIfCurrent).mockResolvedValue("conflict");
    render(<DealItems dealId="1" />);
    await screen.findByText(item.title);
    fireEvent.change(screen.getByLabelText(`Количество ${item.title}`), { target: { value: "9" } });
    fireEvent.click(screen.getByRole("button", { name: `Сохранить позицию ${item.title}` }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Позицию изменил другой сотрудник");
    expect(screen.getByLabelText(`Количество ${item.title}`)).toHaveValue(9);
    fireEvent.click(screen.getByTitle("Удалить позицию"));
    await waitFor(() => expect(api.deleteDealItemIfCurrent).toHaveBeenCalledWith(item.id, item.edit_token));
    expect(screen.getByRole("alert")).toHaveTextContent("Позиция изменилась");
    expect(screen.getByLabelText(`Количество ${item.title}`)).toHaveValue(9);
  });

  it("без серверной редакции не отправляет изменение", async () => {
    vi.mocked(fetchDealItemsStrict).mockResolvedValue([{ ...item, edit_token: undefined }]);
    render(<DealItems dealId="1" />);
    await screen.findByText(item.title);
    fireEvent.change(screen.getByLabelText(`Количество ${item.title}`), { target: { value: "9" } });
    fireEvent.click(screen.getByRole("button", { name: `Сохранить позицию ${item.title}` }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Редакция позиции неизвестна");
    expect(api.updateDealItemIfCurrent).not.toHaveBeenCalled();
  });
});
