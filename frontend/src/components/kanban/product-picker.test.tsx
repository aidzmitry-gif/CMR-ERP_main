import { act, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/api", () => ({
  fetchSkuCatalog: vi.fn(),
  fetchStock: vi.fn(),
  addDealItem: vi.fn(),
  createPriceQuote: vi.fn(),
  fetchLastOrder: vi.fn(),
  issueDocument: vi.fn(),
  updateDeal: vi.fn(),
  saveInvoiceStepIfEmpty: vi.fn(),
}));

vi.mock("@/components/kanban/currency-context", () => ({
  useCurrency: () => ({ fmt: (v: number) => `${v.toFixed(2)} BYN` }),
}));

import {
  catalogEmptyMessage,
  parsePickerQuantity, pickerQuantity, pickerQuantityRaw, PICKER_QUANTITY_ERROR,
  prepareCatalogRepeatRows,
  ProductPicker,
  ProductPickerModal,
  ProductPickerTotals,
  useProductPicker,
  type ProductPickerState,
  type CallPickerBinding,
  type CallPickerScope,
  type CatalogPickerOriginDraft,
} from "@/components/kanban/product-picker";
import * as api from "@/lib/api";
import type { CallCreationContext, FrozenCallCreation } from "@/lib/call-deal-creation-api";
import * as callCreationApi from "@/lib/call-deal-creation-api";
import { fetchInstanceOrganization } from "@/lib/instance-organization";
import { useNativeCatalogAvailability } from "@/components/kanban/product-picker";
import { fetchDealCatalogPriceContext, type CatalogPriceAddCapture, type DealCatalogPriceContext } from "@/lib/catalog-price-api";
import type { CatalogOriginFacts } from "@/lib/catalog-origin-api";

import { fetchCatalogRepeatContext, freezeCatalogOriginAddCommand } from "@/lib/deal-item-catalog-api";
import { buildOriginSelectionInput } from "@/lib/catalog-origin-api";
vi.mock("@/lib/deal-item-catalog-api", async original => ({ ...(await original<typeof import("@/lib/deal-item-catalog-api")>()), fetchCatalogRepeatContext: vi.fn() }));
vi.mock("@/lib/catalog-price-api", async original => ({ ...(await original<typeof import("@/lib/catalog-price-api")>()), fetchDealCatalogPriceContext: vi.fn() }));
vi.mock("@/lib/instance-organization", () => ({ fetchInstanceOrganization: vi.fn() }));

const nativeOrg = { id: 1, name: "Учебная организация", unp: "999000301", revision: 1 };
const nativeWarehouse = { id: 1, name: "MAIN", title: "Основной", is_active: true };

it("batches 101 SKU IDs and merges basis only after all validated responses", async () => {
  vi.mocked(fetchInstanceOrganization).mockResolvedValue(nativeOrg);
  const hundredOne = Array.from({ length: 101 }, (_, index) => ({ id: index + 1, code: `SKU-${index + 1}`, title: `Товар ${index + 1}`, unit: "шт" }));
  const posted: Array<{ sku_ids: number[]; warehouse: typeof nativeWarehouse | null }> = [];
  global.fetch = vi.fn(async (_url: string, init?: RequestInit) => {
    const request = JSON.parse(String(init?.body));
    posted.push(request);
    const selected = request.warehouse;
    const last = request.sku_ids.includes(101);
    return { ok: true, status: 200, json: async () => ({ organization: nativeOrg,
      warehouses: { items: [nativeWarehouse], truncated: false }, selected_warehouse: selected,
      availability: selected ? { organization_id: 1, source: "wms_physical",
        rows: last ? [{ sku_id: 101, sku_code: "SKU-101", warehouse: "MAIN", physical: "10.00", reserved: "2.00", free: "8.00" }] : [],
        basis_by_warehouse: last ? { MAIN: { version: "v1", cutoff: 17 } } : {} } : null }) } as Response;
  }) as typeof fetch;
  const { result } = renderHook(() => useNativeCatalogAvailability(hundredOne, ""));
  await waitFor(() => expect(result.current.status).toBe("ready"));
  act(() => result.current.selectWarehouse(nativeWarehouse));
  await waitFor(() => expect(result.current.selectedWarehouse?.id).toBe(1));
  expect(posted.filter((request) => request.warehouse)).toHaveLength(2);
  expect(posted.every((request) => request.sku_ids.length <= 100)).toBe(true);
  expect(posted.filter((request) => request.warehouse).every((request) =>
    JSON.stringify(request.warehouse) === JSON.stringify({ id: 1, name: "MAIN", title: "Основной" }))).toBe(true);
  expect(result.current.availability?.rows).toHaveLength(1);
  expect(result.current.availability?.basis_by_warehouse.MAIN).toEqual({ version: "v1", cutoff: 17 });
});

it.each([
  ["unknown ID", { sku_id: 999, sku_code: "", warehouse: "MAIN", physical: "10.00", reserved: "2.00", free: "8.00" }, { version: "v1", cutoff: 17 }],
  ["missing code", { sku_id: 1, warehouse: "MAIN", physical: "10.00", reserved: "2.00", free: "8.00" }, { version: "v1", cutoff: 17 }],
  ["null basis", { sku_id: 1, sku_code: "SKU-1", warehouse: "MAIN", physical: "10.00", reserved: "2.00", free: "8.00" }, null],
  ["missing cutoff", { sku_id: 1, sku_code: "SKU-1", warehouse: "MAIN", physical: "10.00", reserved: "2.00", free: "8.00" }, { version: "v1" }],
  ["invalid cutoff", { sku_id: 1, sku_code: "SKU-1", warehouse: "MAIN", physical: "10.00", reserved: "2.00", free: "8.00" }, { version: "v1", cutoff: 1.5 }],
])("rejects native %s before exposing ready state", async (_name, row, basis) => {
  vi.mocked(fetchInstanceOrganization).mockResolvedValue(nativeOrg);
  const one = [{ id: 1, code: "SKU-1", title: "Товар", unit: "шт" }];
  global.fetch = vi.fn(async (_url: string, init?: RequestInit) => {
    const request = JSON.parse(String(init?.body));
    return { ok: true, status: 200, json: async () => ({ organization: nativeOrg,
      warehouses: { items: [nativeWarehouse], truncated: false }, selected_warehouse: request.warehouse,
      availability: request.warehouse ? { organization_id: 1, source: "wms_physical", rows: [row],
        basis_by_warehouse: { MAIN: basis } } : null }) } as Response;
  }) as typeof fetch;
  const { result } = renderHook(() => useNativeCatalogAvailability(one, ""));
  await waitFor(() => expect(result.current.status).toBe("ready"));
  act(() => result.current.selectWarehouse(nativeWarehouse));
  await waitFor(() => expect(result.current.status).toBe("error"));
  expect(result.current.selectedWarehouse).toBeNull();
});

it("rejects conflicting basis across 101-SKU batches", async () => {
  vi.mocked(fetchInstanceOrganization).mockResolvedValue(nativeOrg);
  const items = Array.from({ length: 101 }, (_, index) => ({ id: index + 1, code: `SKU-${index + 1}`, title: "Товар", unit: "шт" }));
  global.fetch = vi.fn(async (_url: string, init?: RequestInit) => {
    const request = JSON.parse(String(init?.body));
    const selected = request.warehouse;
    return { ok: true, status: 200, json: async () => ({ organization: nativeOrg,
      warehouses: { items: [nativeWarehouse], truncated: false }, selected_warehouse: selected,
      availability: selected ? { organization_id: 1, source: "wms_physical", rows: [],
        basis_by_warehouse: { MAIN: { version: request.sku_ids.includes(101) ? "v2" : "v1", cutoff: 17 } } } : null }) } as Response;
  }) as typeof fetch;
  const { result } = renderHook(() => useNativeCatalogAvailability(items, ""));
  await waitFor(() => expect(result.current.status).toBe("ready"));
  act(() => result.current.selectWarehouse(nativeWarehouse));
  await waitFor(() => expect(result.current.status).toBe("error"));
  expect(result.current.availability).toBeNull();
});

it("rejects malformed native rows instead of treating them as zero", async () => {
  vi.mocked(fetchInstanceOrganization).mockResolvedValue(nativeOrg);
  const one = [{ id: 1, code: "SKU-1", title: "Товар", unit: "шт" }];
  global.fetch = vi.fn(async (_url: string, init?: RequestInit) => {
    const request = JSON.parse(String(init?.body));
    return { ok: true, status: 200, json: async () => ({ organization: nativeOrg,
      warehouses: { items: [nativeWarehouse], truncated: false }, selected_warehouse: request.warehouse,
      availability: request.warehouse ? { organization_id: 1, source: "wms_physical",
        rows: [{ sku_id: 1, sku_code: "SKU-1", warehouse: "MAIN", physical: "NaN", reserved: "0.00", free: "NaN" }],
        basis_by_warehouse: { MAIN: { version: "v1", cutoff: null } } } : null }) } as Response;
  }) as typeof fetch;
  const { result } = renderHook(() => useNativeCatalogAvailability(one, ""));
  await waitFor(() => expect(result.current.status).toBe("ready"));
  act(() => result.current.selectWarehouse(nativeWarehouse));
  await waitFor(() => expect(result.current.status).toBe("error"));
  expect(result.current.selectedWarehouse).toBeNull();
  expect(result.current.availability).toBeNull();
});

it("keeps valid call-picker choices and reports unitless SKUs", async () => {
  const valid = { id: 1, code: "GOOD", title: "Товар с единицей", unit: "шт" };
  vi.mocked(api.fetchSkuCatalog).mockResolvedValue({ items: [valid], unitlessCount: 1 });
  mock(api.fetchStock).mockResolvedValue([]);
  const { result } = renderHook(() => useProductPicker(true, "d1"));
  await waitFor(() => expect(result.current.catalogStatus).toBe("ready"));
  render(<ProductPicker state={result.current} fmt={(value) => `${value.toFixed(2)} BYN`} />);
  expect(screen.getByText(/Не показано товаров без единицы измерения: 1/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: /Товар с единицей/ })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /Без единицы/ })).toBeNull();
});

const mock = (fn: unknown) => fn as ReturnType<typeof vi.fn>;

const fmt = (v: number) => `${v.toFixed(2)} BYN`;
function mockRepeatRows(items: { id: number; sku_id: number; code: string; unit: string; qty: number; [key: string]: unknown }[]) {
  vi.mocked(fetchCatalogRepeatContext).mockImplementation(async scope => {
    const target = { id: scope.dealId, crm_client_id: null, crm_contact_id: null, counterparty_id: 1, branch_id: null, owner_id: 1 };
    return { version: 1, catalog_context: { organization_id: scope.organizationId, installation_revision: scope.installationRevision },
      target, source: items.length ? { ...target, id: scope.dealId - 1 } : null, empty: !items.length,
      items: items.map(row => ({ id: row.id, deal_id: scope.dealId - 1, sku_id: row.sku_id, code: row.code, unit: row.unit,
        qty: String(row.qty).includes(".") ? String(row.qty).padEnd(String(row.qty).indexOf(".") + 3, "0") : `${row.qty}.00` })) };
  });
}


it("встроенный подбор меняет количество, выбор и удаление только одной повторённой строки", async () => {
  mockSkusFetch();
  mock(api.fetchStock).mockResolvedValue([]);
  mockRepeatRows([100, 200].map((unit_price, index) => ({
    id: index + 1, sku_id: 1, code: "AKB-60", title: "АКБ 60Ah 12V", unit: "шт",
    qty: index + 1, unit_price,
  })));
  function RepeatedPicker() {
    const picker = useProductPicker(true, "42");
    return <><button onClick={() => picker.repeatLastOrder("42")}>Повтор</button>
      <ProductPicker state={picker} fmt={fmt} /></>;
  }
  render(<RepeatedPicker />);
  await act(async () => { fireEvent.click(screen.getByText("Повтор")); });
  fireEvent.change(screen.getAllByLabelText("Количество АКБ 60Ah 12V")[0], { target: { value: "3" } });
  expect(screen.getAllByLabelText("Количество АКБ 60Ah 12V")[1]).toHaveValue("2");
  const checks = screen.getAllByLabelText("Включить АКБ 60Ah 12V");
  fireEvent.click(checks[1]);
  expect(checks[0]).toBeChecked();
  expect(checks[1]).not.toBeChecked();
  fireEvent.click(screen.getAllByRole("button", { name: "Убрать позицию" })[0]);
  expect(screen.getAllByLabelText("Количество АКБ 60Ah 12V")).toHaveLength(1);
  expect(screen.getByLabelText("Количество АКБ 60Ah 12V")).toHaveValue("2");
  expect(screen.getByLabelText("Включить АКБ 60Ah 12V")).not.toBeChecked();
  expect(screen.queryByText(/200.00 BYN/)).toBeNull();
});

const skus = [
  { id: 1, code: "AKB-60", title: "АКБ 60Ah 12V", unit: "шт" },
  { id: 2, code: "AKB-100", title: "АКБ 100Ah 12V", unit: "шт" },
  { id: 3, code: "LAMP-H4", title: "Лампа H4 24V", unit: "шт" },
];

const stockRows = [
  {
    sku_code: "AKB-60",
    warehouse: "Минск",
    qty_available: 10,
    qty_reserved: 2,
    qty_forecast: 0,
    price: 150,
    cost: 100,
  },
  {
    sku_code: "AKB-100",
    warehouse: "Минск",
    qty_available: 0,
    qty_reserved: 0,
    qty_forecast: 5,
    price: 220,
    cost: null,
  },
];

function mockSkusFetch(status = 200) {
  if (status === 200) {
    vi.mocked(api.fetchSkuCatalog).mockResolvedValue({ items: skus, unitlessCount: 0 });
    return;
  }
  const error = new Error(status === 401 ? "Сеанс завершён" : "Каталог недоступен");
  error.name = "SkuCatalogError";
  Object.assign(error, { code: status === 401 ? "auth" : status === 403 ? "forbidden" : "unavailable" });
  vi.mocked(api.fetchSkuCatalog).mockRejectedValue(error);
}

/** Тестовый хук-харнесс: реальный useProductPicker + презентационные ProductPicker/Totals. */
function Harness({ dealId = "d1" }: { dealId?: string }) {
  const picker = useProductPicker(true, dealId);
  return (
    <div>
      <ProductPicker state={picker} fmt={fmt} />
      <ProductPickerTotals state={picker} fmt={fmt} />
    </div>
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  sessionStorage.clear();
  vi.mocked(fetchInstanceOrganization).mockResolvedValue({ id: 7, name: "Synthetic", unp: "999000007", revision: 3 });
  vi.mocked(fetchDealCatalogPriceContext).mockImplementation(async input => ({ deal_id: input.dealId, organization_id: input.organizationId,
    installation_revision: input.expectedInstallationRevision, as_of: "2026-11-08", currency: "EUR", currency_active: true,
    currency_source: "organization", catalog_price_currency: null, organization_default_currency: "EUR", organization_default_revision: 1,
    available_currencies: [{ code: "EUR", title: "Евро" }], edit_token: "a".repeat(64) }));
  mockSkusFetch();
  mock(api.fetchStock).mockResolvedValue(stockRows);
  mock(api.addDealItem).mockReset().mockResolvedValue(true);
  mock(api.createPriceQuote).mockResolvedValue(true);
  mockRepeatRows([]);
  mock(api.issueDocument).mockResolvedValue({ ok: true, message: "Счёт создан", renderUrl: "/r" });
  mock(api.updateDeal).mockResolvedValue(true);
  mock(api.saveInvoiceStepIfEmpty).mockResolvedValue({ status: "saved" });
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("useProductPicker — mandatory repeat binding", () => {
  const sources = [2.25, 0.5].map((qty, index) => ({ ...skus[0], id: 301 + index, sku_id: skus[0].id, qty }));
  it("stages exact fractions and distinct source snapshots without any legacy request", async () => {
    mockRepeatRows(sources);
    const { result } = renderHook(() => useProductPicker(false, "42"));
    await act(async () => { expect(await result.current.repeatLastOrder("42")).toBe(2); });
    expect(result.current.rows.map(row => [row.qty, row.repeatContext?.source_item.id, row.repeatContext?.source_item.qty]))
      .toEqual([[2.25, 301, "2.25"], [0.5, 302, "0.50"]]);
    expect(result.current.rows.every(row => row.catalogManaged && row.unitPrice === undefined)).toBe(true);
    expect(api.fetchLastOrder).not.toHaveBeenCalled(); expect(api.addDealItem).not.toHaveBeenCalled();
    await act(async () => { expect(await result.current.repeatLastOrder("42")).toBe(0); });
    expect(result.current.rows).toHaveLength(2);
  });
  it("fails closed on a real storage read fault without replacing the basket", async () => {
    mockRepeatRows(sources);
    const { result } = renderHook(() => useProductPicker(false, "42"));
    act(() => result.current.addCatalogSkuWithQty("42", skus[1], 3));
    const before = result.current.rows;
    const get = vi.spyOn(Object.getPrototypeOf(sessionStorage), "getItem").mockImplementation(() => { throw new Error("denied"); });
    try {
      await act(async () => { await expect(result.current.repeatLastOrder("42")).rejects.toThrow(); });
      expect(get.mock.results.some(item => item.type === "throw")).toBe(true);
      expect(result.current.rows).toBe(before); expect(api.addDealItem).not.toHaveBeenCalled();
    } finally { get.mockRestore(); }
  });
  it("locks a double invocation synchronously and retains the original source until completion", async () => {
    mockRepeatRows(sources);
    const original = vi.mocked(fetchCatalogRepeatContext).getMockImplementation()!;
    let release!: () => void;
    vi.mocked(fetchCatalogRepeatContext).mockImplementationOnce(async scope => {
      await new Promise<void>(done => { release = done; }); return original(scope);
    });
    const { result } = renderHook(() => useProductPicker(false, "42"));
    let first!: Promise<number>;
    act(() => { first = result.current.repeatLastOrder("42"); });
    await waitFor(() => expect(fetchCatalogRepeatContext).toHaveBeenCalledTimes(1));
    await expect(result.current.repeatLastOrder("42")).rejects.toThrow("уже выполняется");
    await act(async () => { release(); expect(await first).toBe(2); });
    expect(result.current.rows).toHaveLength(2);
  });
  it("replaces an externally invalidated repeat flight without its late completion unlocking the valid flight", async () => {
    mockRepeatRows(sources);
    const original = vi.mocked(fetchCatalogRepeatContext).getMockImplementation()!;
    let releaseOld!: () => void, releaseNew!: () => void, generation = 0;
    vi.mocked(fetchCatalogRepeatContext)
      .mockImplementationOnce(async scope => { await new Promise<void>(done => { releaseOld = done; }); return original(scope); })
      .mockImplementationOnce(async scope => { await new Promise<void>(done => { releaseNew = done; }); return original(scope); });
    const { result } = renderHook(() => useProductPicker(false, "42"));
    let old!: Promise<number>, current!: Promise<number>;
    act(() => { old = result.current.repeatLastOrder("42", () => generation === 0); });
    const rejected = expect(old).rejects.toThrow("Контекст повтора заказа изменился");
    await waitFor(() => expect(fetchCatalogRepeatContext).toHaveBeenCalledTimes(1));
    expect(result.current.invoiceDraftBlockReason("42")).toContain("Повтор уже выполняется");
    generation = 1;
    expect(result.current.invoiceDraftBlockReason("42")).toBeNull();
    act(() => { current = result.current.repeatLastOrder("42", () => generation === 1); });
    await waitFor(() => expect(fetchCatalogRepeatContext).toHaveBeenCalledTimes(2));
    await act(async () => { releaseOld(); await rejected; });
    expect(result.current.rows).toEqual([]);
    expect(result.current.invoiceDraftBlockReason("42")).toContain("Повтор уже выполняется");
    await expect(result.current.repeatLastOrder("42", () => generation === 1)).rejects.toThrow("Повтор уже выполняется");
    expect(fetchCatalogRepeatContext).toHaveBeenCalledTimes(2);
    await act(async () => { releaseNew(); expect(await current).toBe(2); });
    expect(result.current.rows.map(row => row.qty)).toEqual([2.25, 0.5]);
    expect(api.addDealItem).not.toHaveBeenCalled(); expect(api.fetchLastOrder).not.toHaveBeenCalled();
  });
  it("rejects a changed server source snapshot on the final envelope read", async () => {
    mockRepeatRows(sources);
    const original = vi.mocked(fetchCatalogRepeatContext).getMockImplementation()!;
    vi.mocked(fetchCatalogRepeatContext).mockImplementationOnce(original).mockImplementationOnce(async scope => {
      const value = await original(scope); return { ...value, items: value.items.map((row, index) => index ? row : { ...row, qty: "9.00" }) };
    });
    const { result } = renderHook(() => useProductPicker(false, "42"));
    await act(async () => { await expect(result.current.repeatLastOrder("42")).rejects.toThrow("Состав прошлого заказа изменился"); });
    expect(result.current.rows).toEqual([]); expect(api.addDealItem).not.toHaveBeenCalled();
  });
});

describe("useProductPicker — invoice draft admission", () => {
  const scope = { dealId: 42, organizationId: 7, installationRevision: 3 };
  function pending() {
    const source: CatalogOriginFacts = { organizationId: 7, installationRevision: 3, skuId: 1, skuCode: skus[0].code,
      warehouse: { id: 11, name: "MAIN", title: "Main" }, policy: "receipt_bound_v1", certified: true, digest: "d".repeat(64),
      choices: [{ source_movement_id: 31, receipt_line_id: 41, free: "10.00", receipt_id: 51, receipt_number: "R", batch_ref: "B", qc_decided_at: null }] };
    const command = freezeCatalogOriginAddCommand(42, { sku_id: 1, qty: "2.00", request_key: "123e4567-e89b-42d3-a456-426614174000",
      catalog_context: { organization_id: 7, installation_revision: 3 },
      origin_selection: buildOriginSelectionInput(source, "2.00", { "31": "2.00" }) }, source);
    sessionStorage.setItem("crm.catalog-origin-add-v1:42:1", JSON.stringify(command));
    return JSON.stringify(command);
  }
  it.each(["managed", "mixed", "unpicked", "removed repeat"])("blocks %s draft before invoice regardless of picked totals", async kind => {
    const { result } = renderHook(() => useProductPicker(false, "42"));
    mockRepeatRows([{ ...skus[0], id: 301, sku_id: 1, qty: 2 }]);
    await act(async () => { await result.current.repeatLastOrder("42"); });
    if (kind === "mixed") act(() => result.current.addSkuWithQty(skus[1], 1));
    if (kind === "unpicked") act(() => result.current.toggleRow(result.current.rows[0]));
    if (kind === "removed repeat") act(() => result.current.removeRow(result.current.rows[0]));
    expect(result.current.invoiceDraftBlockReason("42")).toContain("Цена и партии требуют подтверждения");
    expect(api.issueDocument).not.toHaveBeenCalled(); expect(api.addDealItem).not.toHaveBeenCalled();
  });
  it.each(["pending", "corrupt", "storage fault"])("blocks %s with an empty basket and preserves stored evidence", kind => {
    const { result } = renderHook(() => useProductPicker(false, "42"));
    const raw = kind === "corrupt" ? "{" : pending();
    if (kind === "corrupt") sessionStorage.setItem("crm.catalog-origin-add-v1:42:1", raw);
    const get = kind === "storage fault" ? vi.spyOn(Object.getPrototypeOf(sessionStorage), "getItem")
      .mockImplementation(() => { throw new Error("read denied"); }) : null;
    try {
      expect(result.current.rows).toEqual([]); expect(result.current.invoiceDraftBlockReason("42")).not.toBeNull();
      if (get) expect(get.mock.results.some(value => value.type === "throw")).toBe(true);
    } finally { get?.mockRestore(); }
    expect(sessionStorage.getItem("crm.catalog-origin-add-v1:42:1")).toBe(raw);
  });
  it("blocks unknown currency CAS in memory and after restoring its durable witness", () => {
    const { result } = renderHook(() => useProductPicker(false, "42"));
    act(() => result.current.bindCatalogDraft(scope));
    expect(result.current.invoiceDraftBlockReason("42")).toBeNull();
    act(() => result.current.setCatalogCurrencySave(scope, { status: "unknown", currency: "EUR", expectedEditToken: "a".repeat(64) }));
    expect(result.current.invoiceDraftBlockReason("42")).not.toBeNull();
    const restored = renderHook(() => useProductPicker(false, "42"));
    const raw = JSON.stringify({ dealId: 42, scope, currency: "EUR", expectedEditToken: "a".repeat(64) });
    sessionStorage.setItem("crm.catalog-currency-cas-v1:42", raw);
    expect(restored.result.current.invoiceDraftBlockReason("42")).not.toBeNull();
    expect(sessionStorage.getItem("crm.catalog-currency-cas-v1:42")).toBe(raw);
  });
  it("allows a fully acknowledged repeat with no remaining draft or pending command", async () => {
    mockRepeatRows([{ ...skus[0], id: 301, sku_id: 1, qty: 2 }]);
    const { result } = renderHook(() => useProductPicker(false, "42"));
    await act(async () => { await result.current.repeatLastOrder("42"); });
    // The existing settlement entrypoint is invoked only after receipt + readback.
    act(() => expect(result.current.settleCatalogSnapshot("42", result.current.rows[0])).toBe(true));
    expect(result.current.rows).toEqual([]); expect(result.current.invoiceDraftBlockReason("42")).toBeNull();
  });
});

describe("useProductPicker — drawer catalog repeat", () => {
  const scope = { dealId: 42, organizationId: 7, installationRevision: 3 };
  const context: DealCatalogPriceContext = { deal_id: 42, organization_id: 7, installation_revision: 3,
    as_of: "2026-11-08", currency: "EUR", currency_active: true, currency_source: "organization",
    catalog_price_currency: null, organization_default_currency: "EUR", organization_default_revision: 2,
    available_currencies: [{ code: "EUR", title: "Евро" }], edit_token: "a".repeat(64) };
  const source = { id: 301, sku_id: skus[0].id, code: skus[0].code, title: "Старое имя", unit: skus[0].unit,
    qty: 2.25, unit_price: 80, last_price: 90, min_price: 70 };
  const items = [source, { ...source, id: 302, qty: 0.5 }];

  it("imports every source item separately with exact quantity and no historical price or lots", () => {
    const { result } = renderHook(() => useProductPicker(false, "42"));
    act(() => expect(result.current.importCatalogRepeat(scope, context, items, skus, [],
      result.current.captureCatalogRepeatGuard("42"))).toBe(2));
    expect(result.current.rows.map(row => [row.repeatSourceItemId, row.qty, row.catalogManaged])).toEqual([[301, 2.25, true], [302, 0.5, true]]);
    expect(new Set(result.current.rows.map(row => row.rowKey)).size).toBe(2);
    expect(result.current.rows.every(row => row.unitPrice === undefined && row.priceOverride === undefined)).toBe(true);
    expect(result.current.catalogDraft?.rows).toEqual({});
    expect(result.current.catalogDraft?.conditions).toEqual({ asOf: context.as_of, currency: "EUR" });
    expect(api.addDealItem).not.toHaveBeenCalled(); expect(api.createPriceQuote).not.toHaveBeenCalled();
  });

  it.each([
    ["duplicate source ID", { ...source }],
    ["fraction beyond two decimals", { ...source, id: 302, qty: 1.001 }],
    ["zero quantity", { ...source, id: 302, qty: 0 }],
    ["missing catalog SKU", { ...source, id: 302, sku_id: 999 }],
    ["changed SKU code", { ...source, id: 302, code: "OTHER" }],
    ["changed unit", { ...source, id: 302, unit: "кг" }],
  ])("rejects the entire repeat on %s without changing an existing basket", (_name, invalid) => {
    const { result } = renderHook(() => useProductPicker(false, "42"));
    act(() => result.current.addCatalogSkuWithQty("42", skus[0], 4));
    const before = result.current.rows;
    expect(() => result.current.importCatalogRepeat(scope, context, [source, invalid], skus, [],
      result.current.captureCatalogRepeatGuard("42"))).toThrow();
    expect(result.current.rows).toBe(before); expect(result.current.catalogDraft).toBeNull();
  });

  it("preserves the existing basket and does not reimport acknowledged or remaining source rows", () => {
    const { result } = renderHook(() => useProductPicker(false, "deal:42"));
    act(() => result.current.addCatalogSkuWithQty("42", skus[0], 4));
    const original = result.current.rows[0];
    const load = () => result.current.importCatalogRepeat(scope, context, items, skus, [], result.current.captureCatalogRepeatGuard("42"));
    act(() => expect(load()).toBe(2));
    const [first, sibling] = result.current.rows.slice(1);
    act(() => result.current.settleCatalogSnapshot("42", first));
    expect(() => load()).toThrow("Требуется серверная сверка");
    act(() => expect(result.current.importCatalogRepeat(scope, context, items, skus, [first.rowKey!],
      result.current.captureCatalogRepeatGuard("42"))).toBe(0));
    expect(result.current.rows).toEqual([original, sibling]);
  });

  it.each([
    ["SKU", { ...source, id: 302, code: "OTHER" }, "SKU отсутствует или не совпадает с каталогом."],
    ["unit", { ...source, id: 302, unit: "кг" }, "единица не подтверждена."],
    ["quantity", { ...source, id: 302, qty: 1.001 }, "количество не подтверждено."],
  ])("identifies the source row and %s validation error", (_kind, invalid, reason) => {
    expect(() => prepareCatalogRepeatRows(scope, [source, invalid], skus))
      .toThrow(`Не удалось проверить позиции прошлого заказа. Строка 2 (ID 302): ${reason}`);
  });

  it("reuses scoped source row identity after reload and skips the settled source only", () => {
    const prepared = prepareCatalogRepeatRows(scope, items, skus);
    const { result } = renderHook(() => useProductPicker(false, "42"));
    act(() => result.current.importCatalogRepeat(scope, context, items, skus, [prepared[0].rowKey!], result.current.captureCatalogRepeatGuard("42")));
    expect(result.current.rows.map(row => row.repeatSourceItemId)).toEqual([302]);
    expect(result.current.rows[0].rowKey).toBe(prepared[1].rowKey);
    expect(prepareCatalogRepeatRows({ ...scope, installationRevision: 4 }, items, skus)[0].rowKey).not.toBe(prepared[0].rowKey);
  });

  it.each(["date", "currency", "unknown CAS"])("preserves the draft when its %s conflicts with a fresh repeat", (kind) => {
    const { result } = renderHook(() => useProductPicker(false, "42"));
    act(() => result.current.importCatalogRepeat(scope, context, items, skus, [], result.current.captureCatalogRepeatGuard("42")));
    act(() => {
      if (kind === "unknown CAS") result.current.setCatalogCurrencySave(scope, { status: "unknown", currency: "USD", expectedEditToken: context.edit_token });
      else result.current.setCatalogConditions(scope, { asOf: kind === "date" ? "2026-11-07" : context.as_of, currency: kind === "currency" ? "USD" : "EUR" });
    });
    const rows = result.current.rows, draft = result.current.catalogDraft;
    expect(() => result.current.importCatalogRepeat(scope, context, items, skus, [], result.current.captureCatalogRepeatGuard("42"))).toThrow();
    expect(result.current.rows).toBe(rows); expect(result.current.catalogDraft).toBe(draft);
  });

  it("rejects a delayed import after a basket edit or A-to-B-to-A owner change", () => {
    const { result, rerender } = renderHook(({ owner }) => useProductPicker(false, owner), { initialProps: { owner: "42" } });
    const old = result.current, guard = old.captureCatalogRepeatGuard("42");
    act(() => result.current.addCatalogSkuWithQty("42", skus[0], 4));
    expect(() => old.importCatalogRepeat(scope, context, items, skus, [], guard)).toThrow();
    const beforeSwitch = result.current, beforeSwitchGuard = beforeSwitch.captureCatalogRepeatGuard("42");
    rerender({ owner: "43" }); rerender({ owner: "42" });
    expect(() => beforeSwitch.importCatalogRepeat(scope, context, items, skus, [], beforeSwitchGuard)).toThrow();
    expect(result.current.rows).toEqual([]);
  });

  it("allows unsent source rows to be restored after returning to their owner", () => {
    const { result, rerender } = renderHook(({ owner }) => useProductPicker(false, owner), { initialProps: { owner: "42" } });
    act(() => result.current.importCatalogRepeat(scope, context, items, skus, [], result.current.captureCatalogRepeatGuard("42")));
    const keys = result.current.rows.map(row => row.rowKey);
    rerender({ owner: "43" }); rerender({ owner: "42" });
    act(() => expect(result.current.importCatalogRepeat(scope, context, items, skus, [], result.current.captureCatalogRepeatGuard("42"))).toBe(2));
    expect(result.current.rows.map(row => row.rowKey)).toEqual(keys);
    expect(api.addDealItem).not.toHaveBeenCalled();
  });
});

describe("catalogEmptyMessage", () => {
  const status: ProductPickerState["catalogStatus"][] = ["loading", "auth", "forbidden", "error", "ready"];
  it("hasSkus=true — сообщение о пустом фильтре независимо от статуса", () => {
    for (const s of status) {
      expect(catalogEmptyMessage(s, true)).toBe(
        "Ничего не найдено — измените запрос или снимите фильтры",
      );
    }
  });
  it("loading — «Загрузка номенклатуры…»", () => {
    expect(catalogEmptyMessage("loading", false)).toBe("Загрузка номенклатуры…");
  });
  it("auth — просит перелогиниться через Keycloak", () => {
    expect(catalogEmptyMessage("auth", false)).toBe(
      "Нет доступа к номенклатуре — выйдите и войдите через Keycloak (нужен JWT).",
    );
  });
  it("forbidden — просит обратиться к администратору", () => {
    expect(catalogEmptyMessage("forbidden", false)).toBe("Нет доступа к каталогу. Обратитесь к администратору.");
  });
  it("error — просит обновить страницу", () => {
    expect(catalogEmptyMessage("error", false)).toBe(
      "Не удалось загрузить номенклатуру. Обновите страницу.",
    );
  });
  it("ready + пусто — «Номенклатура пуста»", () => {
    expect(catalogEmptyMessage("ready", false)).toBe("Номенклатура пуста.");
  });
  it("reports excluded unitless rows instead of claiming the catalog is empty", () => {
    expect(catalogEmptyMessage("ready", false, 2)).toMatch(/без единицы измерения: 2/);
  });
});

describe("ProductPicker — поиск/фильтр и подбор позиции", () => {
  it("после загрузки показывает до 6 кандидатов из справочника с ценой/сроком", async () => {
    render(<Harness />);
    await waitFor(() => expect(screen.getByText("АКБ 60Ah 12V")).toBeInTheDocument());
    expect(screen.getByText("АКБ 100Ah 12V")).toBeInTheDocument();
    expect(screen.getByText("Лампа H4 24V")).toBeInTheDocument();
    // AKB-60: своб = 10-2=8, в наличии, маржа (150-100)/150=33%
    expect(screen.getByText(/150\.00 BYN/)).toBeInTheDocument();
    expect(screen.getByText(/своб 8/)).toBeInTheDocument();
    expect(screen.getByText("в наличии")).toBeInTheDocument();
    expect(screen.getByText(/маржа 33%/)).toBeInTheDocument();
  });

  it("фильтр по подстроке названия/кода (ёмкость 100Ah) сужает список", async () => {
    render(<Harness />);
    await waitFor(() => expect(screen.getByText("АКБ 60Ah 12V")).toBeInTheDocument());
    fireEvent.change(screen.getByPlaceholderText("Подобрать товар по названию / коду…"), {
      target: { value: "100Ah" },
    });
    expect(screen.queryByText("АКБ 60Ah 12V")).not.toBeInTheDocument();
    expect(screen.getByText("АКБ 100Ah 12V")).toBeInTheDocument();
    expect(screen.queryByText("Лампа H4 24V")).not.toBeInTheDocument();
  });

  it("фильтр по параметру напряжения (24V) находит только лампу", async () => {
    render(<Harness />);
    await waitFor(() => expect(screen.getByText("АКБ 60Ah 12V")).toBeInTheDocument());
    fireEvent.change(screen.getByPlaceholderText("Подобрать товар по названию / коду…"), {
      target: { value: "24V" },
    });
    expect(screen.getByText("Лампа H4 24V")).toBeInTheDocument();
    expect(screen.queryByText("АКБ 60Ah 12V")).not.toBeInTheDocument();
    expect(screen.queryByText("АКБ 100Ah 12V")).not.toBeInTheDocument();
  });

  it("фильтр без совпадений показывает honest-empty сообщение", async () => {
    render(<Harness />);
    await waitFor(() => expect(screen.getByText("АКБ 60Ah 12V")).toBeInTheDocument());
    fireEvent.change(screen.getByPlaceholderText("Подобрать товар по названию / коду…"), {
      target: { value: "несуществующий-артикул" },
    });
    expect(screen.getByText("Ничего не найдено — измените запрос или снимите фильтры")).toBeInTheDocument();
  });

  it("клик по кандидату добавляет строку в корзину и очищает поиск", async () => {
    render(<Harness />);
    await waitFor(() => expect(screen.getByText("АКБ 60Ah 12V")).toBeInTheDocument());
    fireEvent.click(screen.getByText("АКБ 60Ah 12V"));
    expect(screen.getByLabelText("Включить АКБ 60Ah 12V")).toBeInTheDocument();
    expect(screen.getByLabelText("Количество АКБ 60Ah 12V")).toHaveValue("1");
    // добавленная позиция больше не в кандидатах
    expect(
      screen.queryByRole("button", { name: /АКБ 60Ah 12V/ }),
    ).not.toBeInTheDocument();
    // итог = 150 * 1 — в блоке «Итого»
    expect(screen.getByText("150.00 BYN")).toBeInTheDocument();
  });

  it("изменение количества пересчитывает итог и маржу", async () => {
    render(<Harness />);
    await waitFor(() => expect(screen.getByText("АКБ 60Ah 12V")).toBeInTheDocument());
    fireEvent.click(screen.getByText("АКБ 60Ah 12V"));
    fireEvent.change(screen.getByLabelText("Количество АКБ 60Ah 12V"), { target: { value: "3" } });
    // итог = 150*3 = 450, с НДС 540
    expect(screen.getByText("450.00 BYN")).toBeInTheDocument();
    expect(screen.getByText(/с НДС 540\.00 BYN/)).toBeInTheDocument();
    // маржа = (150-100)*3 = 150 (33%), себес = 100*3=300
    expect(screen.getByText(/150\.00 BYN \(33%\)/)).toBeInTheDocument();
    expect(screen.getByText(/себес 300\.00 BYN/)).toBeInTheDocument();
  });

  it("нечисловой ввод количества остаётся видимым и блокирует старый итог", async () => {
    render(<Harness />);
    await waitFor(() => expect(screen.getByText("АКБ 60Ah 12V")).toBeInTheDocument());
    fireEvent.click(screen.getByText("АКБ 60Ah 12V"));
    fireEvent.change(screen.getByLabelText("Количество АКБ 60Ah 12V"), { target: { value: "abc" } });
    expect(screen.getByLabelText("Количество АКБ 60Ah 12V")).toHaveValue("abc");
    expect(screen.getByLabelText("Количество АКБ 60Ah 12V")).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByRole("alert")).toHaveTextContent(PICKER_QUANTITY_ERROR);
    expect(screen.queryByText("150.00 BYN")).toBeNull();
  });

  it("снятие галочки исключает позицию из итога и маржи", async () => {
    render(<Harness />);
    await waitFor(() => expect(screen.getByText("АКБ 60Ah 12V")).toBeInTheDocument());
    fireEvent.click(screen.getByText("АКБ 60Ah 12V"));
    expect(screen.getByText("150.00 BYN")).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Включить АКБ 60Ah 12V"));
    // «Итого» блок пропадает — итог по отмеченным = 0
    expect(screen.queryByText("Итого")).not.toBeInTheDocument();
  });

  it("под-заказ позиция (нет себестоимости) помечает маржу как «в наличии» и добавляет предупреждение", async () => {
    render(<Harness />);
    await waitFor(() => expect(screen.getByText("АКБ 60Ah 12V")).toBeInTheDocument());
    fireEvent.click(screen.getByText("АКБ 60Ah 12V")); // в наличии, есть себес
    // после добавления первой позиции без активного запроса список кандидатов скрыт —
    // раскрываем его повторным поиском.
    fireEvent.change(screen.getByPlaceholderText("Подобрать товар по названию / коду…"), {
      target: { value: "100Ah" },
    });
    fireEvent.click(screen.getByText("АКБ 100Ah 12V")); // под заказ, нет себес (cost=null)
    expect(screen.getByText(/Маржа · в наличии/)).toBeInTheDocument();
    expect(
      screen.getByText(
        "Под-заказ позиции — себестоимость из предварительного расчёта (скоро); пока в марже не учтены.",
      ),
    ).toBeInTheDocument();
  });

  it("крестик убирает позицию из корзины", async () => {
    render(<Harness />);
    await waitFor(() => expect(screen.getByText("АКБ 60Ah 12V")).toBeInTheDocument());
    fireEvent.click(screen.getByText("АКБ 60Ah 12V"));
    expect(screen.getByLabelText("Включить АКБ 60Ah 12V")).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Убрать позицию"));
    expect(screen.queryByLabelText("Включить АКБ 60Ah 12V")).not.toBeInTheDocument();
  });
});

describe("ProductPickerModal — интеграция: повтор заказа / добавление в сделку / счёт", () => {
  it("дефицит не включает режим автоматически; явный выбор сохраняет ключ при повторе", async () => {
    vi.spyOn(window, "open").mockReturnValue(null);
    mock(api.issueDocument).mockResolvedValue({ ok: false, message: "Недостаточно товара" });
    const { rerender } = render(<ProductPickerModal dealId="42" counterparty="ООО Ромашка" onClose={vi.fn()} />);
    fireEvent.click(await screen.findByText("АКБ 100Ah 12V")); // свободный остаток 0
    const choice = screen.getByRole("checkbox", { name: "Под заказ — без резерва" });
    expect(choice).not.toBeChecked();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Выставить счёт" })); });
    expect(api.issueDocument).toHaveBeenCalledExactlyOnceWith("42", "invoice");
    expect(choice).not.toBeChecked();
    expect(api.updateDeal).not.toHaveBeenCalled();
    fireEvent.click(choice);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Выставить счёт" })); });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Выставить счёт" })); });
    const explicit = mock(api.issueDocument).mock.calls[1];
    expect(explicit).toEqual(["42", "invoice", { reserve_mode: "on_order", request_key: expect.any(String) }]);
    expect(mock(api.issueDocument).mock.calls[2]).toEqual(explicit);
    expect(api.addDealItem).toHaveBeenCalledTimes(1); // Retry issuance without adding the acknowledged line again.
    expect(screen.queryByText("Под заказ — товар не зарезервирован")).toBeNull();
    rerender(<ProductPickerModal dealId="43" counterparty="ООО Другая" onClose={vi.fn()} />);
    expect(screen.getByRole("checkbox", { name: "Под заказ — без резерва" })).not.toBeChecked();
  });

  function openModal(onClose = vi.fn(), onCommitted = vi.fn(), dealId = "d1") {
    render(
      <ProductPickerModal
        dealId={dealId}
        counterparty="ООО Ромашка"
        onClose={onClose}
        onCommitted={onCommitted}
      />,
    );
    return { onClose, onCommitted };
  }

  it("пустая корзина: CTA заблокированы", async () => {
    openModal();
    await waitFor(() => expect(screen.getByText("АКБ 60Ah 12V")).toBeInTheDocument());
    expect(screen.getByRole("button", { name: /Добавить в сделку/ })).toBeDisabled();
    expect(screen.getByRole("button", { name: /Выставить счёт/ })).toBeDisabled();
  });

  it("«Добавить в сделку» без позиций (защита от пустого клика) не трогает бэкенд", async () => {
    openModal();
    await waitFor(() => expect(screen.getByText("АКБ 60Ah 12V")).toBeInTheDocument());
    // Кнопка disabled — событие не долетает, но проверим что API не звался.
    expect(api.addDealItem).not.toHaveBeenCalled();
  });

  it("выбор позиции + «Добавить в сделку»: пишет позицию и котировку цены, показывает тост", async () => {
    const { onCommitted } = openModal();
    await waitFor(() => expect(screen.getByText("АКБ 60Ah 12V")).toBeInTheDocument());
    fireEvent.click(screen.getByText("АКБ 60Ah 12V"));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Добавить в сделку/ }));
    });
    expect(api.addDealItem).toHaveBeenCalledWith("d1", 1, 1, 150);
    expect(api.createPriceQuote).toHaveBeenCalledWith("AKB-60", "ООО Ромашка", 150);
    expect(screen.getByText("✅ Добавлено в сделку позиций: 1/1")).toBeInTheDocument();
    expect(onCommitted).toHaveBeenCalledTimes(1);
  });

  it("«Повторить прошлый заказ»: пусто → сообщение «не найдено», позиции не добавляются", async () => {
    mockRepeatRows([]);
    openModal(vi.fn(), vi.fn(), "42");
    await waitFor(() => expect(screen.getByText("АКБ 60Ah 12V")).toBeInTheDocument());
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Повторить прошлый заказ/ }));
    });
    expect(fetchCatalogRepeatContext).toHaveBeenCalledWith({ dealId: 42, organizationId: 7, installationRevision: 3 });
    expect(api.fetchLastOrder).not.toHaveBeenCalled();
    expect(screen.getByText("Прошлых заказов нет")).toBeInTheDocument();
  });

  it("«Повторить прошлый заказ»: подтягивает позиции прошлой сделки в корзину", async () => {
    mockRepeatRows([
      { id: 9, sku_id: 2, code: "AKB-100", title: "АКБ 100Ah 12V", unit: "шт", qty: 2.6, last_price: null, min_price: null },
    ]);
    openModal(vi.fn(), vi.fn(), "42");
    await waitFor(() => expect(screen.getByText("АКБ 60Ah 12V")).toBeInTheDocument());
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Повторить прошлый заказ/ }));
    });
    expect(screen.getByText("✅ Добавлено из прошлого заказа: 1")).toBeInTheDocument();
    // Server quantity is preserved exactly.
    expect(screen.getByLabelText("Количество АКБ 100Ah 12V")).toHaveValue("2.6");
  });

  it("«Выставить счёт»: пишет позиции, открывает печать, ставит следующий шаг", async () => {
    const winStub = { location: { href: "" }, close: vi.fn() };
    const openSpy = vi.spyOn(window, "open").mockReturnValue(winStub as unknown as Window);
    const { onCommitted } = openModal(vi.fn(), vi.fn(), "42");
    await waitFor(() => expect(screen.getByText("АКБ 60Ah 12V")).toBeInTheDocument());
    fireEvent.click(screen.getByText("АКБ 60Ah 12V"));
    vi.spyOn(Date, "now").mockReturnValue(Date.parse("2026-11-19T22:30:00Z")); // Минск: 20 ноября
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Выставить счёт/ }));
    });
    expect(api.addDealItem).toHaveBeenCalledWith("42", 1, 1, 150);
    expect(api.issueDocument).toHaveBeenCalledWith("42", "invoice");
    expect(winStub.location.href).toBe("/r");
    expect(screen.getByText("Счёт создан")).toBeInTheDocument();
    expect(api.saveInvoiceStepIfEmpty).toHaveBeenCalledWith(
      "42", "Проверить оплату счёта", "2026-11-23T06:00:00.000Z",
    );
    expect(api.updateDeal).not.toHaveBeenCalled();
    expect(onCommitted).toHaveBeenCalledTimes(1);
    openSpy.mockRestore();
  });

  it("late follow-up CAS after deal switch never closes the newer picker", async () => {
    let release!: (value: Awaited<ReturnType<typeof api.saveInvoiceStepIfEmpty>>) => void;
    mock(api.saveInvoiceStepIfEmpty).mockReturnValueOnce(new Promise(resolve => { release = resolve; }));
    const onCommitted = vi.fn();
    const view = render(<ProductPickerModal dealId="42" counterparty="ООО Ромашка"
      onClose={vi.fn()} onCommitted={onCommitted} />);
    await waitFor(() => expect(screen.getByText("АКБ 60Ah 12V")).toBeInTheDocument());
    fireEvent.click(screen.getByText("АКБ 60Ah 12V"));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: /Выставить счёт/ })));
    await waitFor(() => expect(api.saveInvoiceStepIfEmpty).toHaveBeenCalledTimes(1));
    view.rerender(<ProductPickerModal dealId="43" counterparty="ООО Другая"
      onClose={vi.fn()} onCommitted={onCommitted} />);
    await act(async () => release({ status: "saved", snapshot: {
      version: 1, funnel: "new_clients", stage: "new", next_step: "Проверить оплату счёта",
      next_step_at: "2026-11-23T06:00:00",
    } }));
    expect(onCommitted).not.toHaveBeenCalled();
  });

  it("blocks invoice for an untransferred catalog repeat before opening a window or writing", async () => {
    mockRepeatRows([{ ...skus[0], id: 301, sku_id: 1, qty: 2.25 }]);
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    const { onCommitted } = openModal(vi.fn(), vi.fn(), "42");
    await act(async () => fireEvent.click(screen.getByRole("button", { name: /Повторить прошлый заказ/ })));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Выставить счёт" })));
    expect(open).not.toHaveBeenCalled(); expect(api.addDealItem).not.toHaveBeenCalled();
    expect(api.issueDocument).not.toHaveBeenCalled(); expect(api.updateDeal).not.toHaveBeenCalled();
    expect(onCommitted).not.toHaveBeenCalled();
    expect(screen.getByText("Цена и партии требуют подтверждения. Откройте подбор товара со склада.")).toBeInTheDocument();
  });

  it("stops invoice after partial commit and retries only the unacknowledged line", async () => {
    const win = { location: { href: "" }, close: vi.fn() };
    vi.spyOn(window, "open").mockReturnValue(win as unknown as Window);
    mock(api.addDealItem).mockResolvedValueOnce(true).mockResolvedValueOnce(false);
    const { onCommitted } = openModal(vi.fn(), vi.fn(), "42");
    fireEvent.click(await screen.findByText(skus[0].title));
    fireEvent.change(screen.getByPlaceholderText("Подобрать товар по названию / коду…"), { target: { value: skus[1].code } });
    const candidate = await screen.findByRole("button", { name: new RegExp(skus[1].title) });
    expect(candidate).toHaveTextContent(skus[1].code);
    fireEvent.click(candidate);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Выставить счёт" })));
    expect(win.close).toHaveBeenCalled(); expect(api.issueDocument).not.toHaveBeenCalled();
    expect(api.updateDeal).not.toHaveBeenCalled(); expect(onCommitted).not.toHaveBeenCalled();
    expect(screen.queryByLabelText(`Количество ${skus[0].title}`)).toBeNull();
    expect(screen.getByLabelText(`Количество ${skus[1].title}`)).toHaveValue("1");
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Выставить счёт" })));
    expect(mock(api.addDealItem).mock.calls.map(args => args[1])).toEqual([1, 2, 2]);
    expect(api.issueDocument).toHaveBeenCalledExactlyOnceWith("42", "invoice");
    expect(onCommitted).toHaveBeenCalledTimes(1);
  });

  it.each(["rejected", "unknown"])("keeps the basket and stops invoice after a %s zero-success commit", async outcome => {
    const win = { location: { href: "" }, close: vi.fn() };
    vi.spyOn(window, "open").mockReturnValue(win as unknown as Window);
    if (outcome === "unknown") mock(api.addDealItem).mockRejectedValue(new Error("connection lost"));
    else mock(api.addDealItem).mockResolvedValue(false);
    const { onCommitted } = openModal(vi.fn(), vi.fn(), "42");
    fireEvent.click(await screen.findByText(skus[0].title));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Выставить счёт" })));
    expect(win.close).toHaveBeenCalled(); expect(api.issueDocument).not.toHaveBeenCalled();
    expect(api.updateDeal).not.toHaveBeenCalled(); expect(onCommitted).not.toHaveBeenCalled();
    expect(screen.getByLabelText(`Количество ${skus[0].title}`)).toHaveValue("1");
  });

  it.each(["owner", "quantity"])("does not issue when %s changes while the legacy commit is awaiting acknowledgement", async change => {
    let finish!: (ok: boolean) => void;
    mock(api.addDealItem).mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
    const win = { location: { href: "" }, close: vi.fn() };
    vi.spyOn(window, "open").mockReturnValue(win as unknown as Window);
    const view = render(<ProductPickerModal dealId="42" counterparty="Synthetic" onClose={vi.fn()} />);
    fireEvent.click(await screen.findByText(skus[0].title));
    fireEvent.click(screen.getByRole("button", { name: "Выставить счёт" }));
    await waitFor(() => expect(api.addDealItem).toHaveBeenCalledTimes(1));
    if (change === "owner") view.rerender(<ProductPickerModal dealId="43" counterparty="Other" onClose={vi.fn()} />);
    else fireEvent.change(screen.getByLabelText(`Количество ${skus[0].title}`), { target: { value: "3" } });
    await act(async () => finish(true));
    expect(win.close).toHaveBeenCalled(); expect(api.issueDocument).not.toHaveBeenCalled();
    expect(api.updateDeal).not.toHaveBeenCalled();
    if (change === "quantity") {
      expect(screen.getByLabelText(`Количество ${skus[0].title}`)).toHaveValue("3");
      await act(async () => fireEvent.click(screen.getByRole("button", { name: "Выставить счёт" })));
      expect(api.addDealItem).toHaveBeenCalledTimes(1); expect(api.issueDocument).not.toHaveBeenCalled();
      expect(screen.getByText("Подтверждённая позиция изменилась. Проверьте позиции сделки перед выпуском счёта.")).toBeInTheDocument();
    }
  });

  it.each(["changed quantity", "pending currency"])("blocks the second invoice click after refusal and %s without another ADD", async change => {
    mock(api.issueDocument).mockResolvedValue({ ok: false, message: "Проверьте документы", renderUrl: null });
    const win = { location: { href: "" }, close: vi.fn() };
    const open = vi.spyOn(window, "open").mockReturnValue(win as unknown as Window);
    openModal(vi.fn(), vi.fn(), "42");
    fireEvent.click(await screen.findByText(skus[0].title));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Выставить счёт" })));
    expect(api.addDealItem).toHaveBeenCalledTimes(1); expect(api.issueDocument).toHaveBeenCalledTimes(1);
    const key = "crm.catalog-currency-cas-v1:42";
    const raw = JSON.stringify({ dealId: 42, scope: { dealId: 42, organizationId: 7, installationRevision: 3 },
      currency: "EUR", expectedEditToken: "a".repeat(64) });
    if (change === "changed quantity") fireEvent.change(screen.getByLabelText(`Количество ${skus[0].title}`), { target: { value: "3" } });
    else sessionStorage.setItem(key, raw);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Выставить счёт" })));
    expect(api.addDealItem).toHaveBeenCalledTimes(1); expect(api.issueDocument).toHaveBeenCalledTimes(1);
    expect(open).toHaveBeenCalledTimes(1); expect(api.updateDeal).not.toHaveBeenCalled();
    if (change === "changed quantity") expect(screen.getByLabelText(`Количество ${skus[0].title}`)).toHaveValue("3");
    else expect(sessionStorage.getItem(key)).toBe(raw);
  });

  it.each(["owner", "A-to-B-to-A", "unmount"])("ignores late invoice success after %s before popup navigation or UI effects", async change => {
    let finish!: (value: { ok: boolean; message: string; renderUrl: string }) => void;
    mock(api.issueDocument).mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
    const win = { location: { href: "" }, close: vi.fn() }, committed = vi.fn();
    vi.spyOn(window, "open").mockReturnValue(win as unknown as Window);
    const props = { counterparty: "Synthetic", onClose: vi.fn(), onCommitted: committed };
    const view = render(<ProductPickerModal {...props} dealId="42" />);
    fireEvent.click(await screen.findByText(skus[0].title));
    fireEvent.click(screen.getByRole("button", { name: "Выставить счёт" }));
    await waitFor(() => expect(api.issueDocument).toHaveBeenCalledTimes(1));
    if (change === "unmount") view.unmount();
    else {
      view.rerender(<ProductPickerModal {...props} dealId="43" />);
      if (change === "A-to-B-to-A") view.rerender(<ProductPickerModal {...props} dealId="42" />);
    }
    await act(async () => finish({ ok: true, message: "Old invoice accepted", renderUrl: "/old-invoice" }));
    expect(win.location.href).toBe(""); expect(win.close).toHaveBeenCalled();
    expect(api.updateDeal).not.toHaveBeenCalled(); expect(committed).not.toHaveBeenCalled();
    expect(screen.queryByText("Old invoice accepted")).toBeNull();
  });

  it("does not clear the newer owner's pending invoice key when an older invoice completes", async () => {
    let finishOld!: (value: { ok: boolean; message: string; renderUrl: string }) => void;
    mock(api.issueDocument).mockReturnValueOnce(new Promise(resolve => { finishOld = resolve; }))
      .mockResolvedValue({ ok: false, message: "Current retry required", renderUrl: null });
    const oldWindow = { location: { href: "" }, close: vi.fn() };
    vi.spyOn(window, "open").mockReturnValueOnce(oldWindow as unknown as Window).mockReturnValue(null);
    const props = { counterparty: "Synthetic", onClose: vi.fn(), onCommitted: vi.fn() };
    const view = render(<ProductPickerModal {...props} dealId="42" />);
    fireEvent.click(await screen.findByText(skus[0].title));
    fireEvent.click(screen.getByRole("checkbox", { name: "Под заказ — без резерва" }));
    fireEvent.click(screen.getByRole("button", { name: "Выставить счёт" }));
    await waitFor(() => expect(api.issueDocument).toHaveBeenCalledTimes(1));
    view.rerender(<ProductPickerModal {...props} dealId="43" />);
    fireEvent.click(await screen.findByText(skus[0].title));
    fireEvent.click(screen.getByRole("checkbox", { name: "Под заказ — без резерва" }));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Выставить счёт" })));
    const second = mock(api.issueDocument).mock.calls[1];
    expect(second).toEqual(["43", "invoice", { reserve_mode: "on_order", request_key: expect.any(String) }]);
    await act(async () => finishOld({ ok: true, message: "Old accepted", renderUrl: "/old" }));
    expect(oldWindow.location.href).toBe(""); expect(api.updateDeal).not.toHaveBeenCalled();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Выставить счёт" })));
    expect(mock(api.issueDocument).mock.calls[2]).toEqual(second);
    expect(api.addDealItem).toHaveBeenCalledTimes(2); // One confirmed ADD per owner, none during retry.
  });

  it("«Выставить счёт»: неуспех закрывает окно-пустышку и не меняет следующий шаг", async () => {
    mock(api.issueDocument).mockResolvedValue({ ok: false, message: "Нет позиций", renderUrl: null });
    const winStub = { location: { href: "" }, close: vi.fn() };
    const openSpy = vi.spyOn(window, "open").mockReturnValue(winStub as unknown as Window);
    const { onCommitted } = openModal(vi.fn(), vi.fn(), "42");
    await waitFor(() => expect(screen.getByText("АКБ 60Ah 12V")).toBeInTheDocument());
    fireEvent.click(screen.getByText("АКБ 60Ah 12V"));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Выставить счёт/ }));
    });
    expect(winStub.close).toHaveBeenCalled();
    expect(api.updateDeal).not.toHaveBeenCalled();
    expect(screen.getByText("Нет позиций")).toBeInTheDocument();
    expect(onCommitted).not.toHaveBeenCalled();
    openSpy.mockRestore();
  });

  it("клик по подложке закрывает модалку, клик внутри — нет", async () => {
    const { onClose } = openModal();
    await waitFor(() => expect(screen.getByText("АКБ 60Ah 12V")).toBeInTheDocument());
    fireEvent.click(screen.getByRole("dialog"));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("заголовок показывает контрагента, кнопка закрытия зовёт onClose", async () => {
    const { onClose } = openModal();
    expect(screen.getByText("Подбор товара · ООО Ромашка")).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Закрыть"));
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});

describe("ProductPickerModal — статусы каталога (401/ошибка сети)", () => {
  it("401 от каталога — авторизационное сообщение вместо списка", async () => {
    mockSkusFetch(401);
    render(<Harness />);
    await waitFor(() =>
      expect(
        screen.getByText("Нет доступа к номенклатуре — выйдите и войдите через Keycloak (нужен JWT)."),
      ).toBeInTheDocument(),
    );
  });

  it("403 от каталога — сообщение администратору без совета перелогиниться", async () => {
    mockSkusFetch(403);
    render(<Harness />);
    await waitFor(() => expect(screen.getByText("Нет доступа к каталогу. Обратитесь к администратору.")).toBeInTheDocument());
    expect(screen.queryByText(/выйдите и войдите через Keycloak/)).not.toBeInTheDocument();
  });

  it("сетевая ошибка при загрузке каталога — сообщение об ошибке", async () => {
    vi.mocked(api.fetchSkuCatalog).mockRejectedValue(new Error("network down"));
    render(<Harness />);
    await waitFor(() =>
      expect(
        screen.getByText("Не удалось загрузить номенклатуру. Обновите страницу."),
      ).toBeInTheDocument(),
    );
  });
});

describe("useProductPicker — согласованная цена позиции", () => {
  it.each([0, 123.45])("ручная цена %s сохраняется в строку и историю", async (price) => {
    const { result } = renderHook(() => useProductPicker(true, "d1"));
    await waitFor(() => expect(result.current.skus).toHaveLength(skus.length));
    act(() => result.current.addSku(skus[0]));
    act(() => result.current.setRowPrice(skus[0].id, price));
    await act(async () => {
      expect(await result.current.commitToDeal("d1", "Клиент")).toEqual({ ok: 1, total: 1, successfulRows: [result.current.pickedRows[0]] });
    });
    expect(api.addDealItem).toHaveBeenCalledWith("d1", skus[0].id, 1, price);
    expect(api.createPriceQuote).toHaveBeenCalledWith(skus[0].code, "Клиент", price);
  });

  it.each([null, undefined, 0])("raw складская цена %s сохраняет различие unknown/0", async (price) => {
    mock(api.fetchStock).mockResolvedValue([{ ...stockRows[0], price }]);
    const { result } = renderHook(() => useProductPicker(true, "d1"));
    await waitFor(() => expect(result.current.skus).toHaveLength(skus.length));
    act(() => result.current.addSku(skus[0]));
    await act(async () => { await result.current.commitToDeal("d1", "Клиент"); });
    expect(api.addDealItem).toHaveBeenCalledWith("d1", skus[0].id, 1, price ?? null);
    if (price == null) expect(api.createPriceQuote).not.toHaveBeenCalled();
    else expect(api.createPriceQuote).toHaveBeenCalledWith(skus[0].code, "Клиент", 0);
  });

  it("без складских данных показывает неподтверждённую цену и отправляет null", async () => {
    mock(api.fetchStock).mockResolvedValue([]);
    render(<ProductPickerModal dealId="d1" counterparty="Клиент" onClose={vi.fn()} />);
    fireEvent.click(await screen.findByText(skus[0].title));
    expect(screen.getByText(/Цена не подтверждена/)).toBeInTheDocument();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /Добавить в сделку/ })); });
    expect(api.addDealItem).toHaveBeenCalledWith("d1", skus[0].id, 1, null);
    expect(api.createPriceQuote).not.toHaveBeenCalled();
  });

  it.each([null, 0, 99])("повтор заказа исключает historical unit_price=%s и блокирует legacy writer", async (unit_price) => {
    mockRepeatRows([{
      id: 9, sku_id: skus[0].id, code: skus[0].code, title: skus[0].title,
      unit: "шт", qty: 2, unit_price, last_price: 700, min_price: 500,
    }]);
    const { result } = renderHook(() => useProductPicker(true, "42"));
    await waitFor(() => expect(result.current.skus).toHaveLength(skus.length));
    await act(async () => { await result.current.repeatLastOrder("42"); });
    await act(async () => { await result.current.commitToDeal("42", "Клиент"); });
    expect(api.addDealItem).not.toHaveBeenCalled();
    expect(result.current.rows[0]).toMatchObject({ qty: 2, catalogManaged: true });
    expect(result.current.rows[0].unitPrice).toBeUndefined();
  });

  it("ошибка истории котировок не заменяет подтверждение сохранённой цены строки", async () => {
    mock(api.createPriceQuote).mockResolvedValue(false);
    const { result } = renderHook(() => useProductPicker(true, "d1"));
    await waitFor(() => expect(result.current.skus).toHaveLength(skus.length));
    act(() => result.current.addSku(skus[0]));
    await act(async () => {
      expect(await result.current.commitToDeal("d1", "Клиент")).toEqual({ ok: 1, total: 1, successfulRows: [result.current.pickedRows[0]] });
    });
    expect(api.addDealItem).toHaveBeenCalledWith("d1", skus[0].id, 1, 150);
  });

  it("при отказе строки не создаёт историю цены и сохраняет подбор", async () => {
    mock(api.addDealItem).mockResolvedValue(false);
    const { result } = renderHook(() => useProductPicker(true, "d1"));
    await waitFor(() => expect(result.current.skus).toHaveLength(skus.length));
    act(() => result.current.addSku(skus[0]));
    act(() => result.current.setRowPrice(skus[0].id, 95));
    await act(async () => {
      expect(await result.current.commitToDeal("d1", "Клиент")).toEqual({ ok: 0, total: 1, successfulRows: [] });
    });
    expect(api.createPriceQuote).not.toHaveBeenCalled();
    expect(result.current.rows[0].priceOverride).toBe(95);
  });

  it("возвращает только успешные строки при mixed false/rejection и не меняет корзину остальных callers", async () => {
    mock(api.addDealItem).mockResolvedValueOnce(true).mockResolvedValueOnce(false).mockRejectedValueOnce(new Error("network"));
    mock(api.createPriceQuote).mockRejectedValueOnce(new Error("history unavailable"));
    const { result } = renderHook(() => useProductPicker(true, "d1"));
    await waitFor(() => expect(result.current.skus).toHaveLength(skus.length));
    act(() => skus.forEach((sku) => result.current.addSku(sku)));
    await act(async () => {
      expect(await result.current.commitToDeal("d1", "Клиент")).toEqual({ ok: 1, total: 3, successfulRows: [result.current.pickedRows[0]] });
    });
    expect(api.createPriceQuote).toHaveBeenCalledTimes(1);
    expect(api.createPriceQuote).toHaveBeenCalledWith(skus[0].code, "Клиент", 150);
    expect(result.current.pickedRows.map((r) => r.skuId)).toEqual(skus.map((s) => s.id));
  });

  it("сохраняет две повторённые строки одного SKU при отказе legacy writer", async () => {
    mockRepeatRows([100, 200].map((unit_price, index) => ({
      id: index + 9, sku_id: skus[0].id, code: skus[0].code, title: skus[0].title,
      unit: "шт", qty: 1, unit_price, last_price: 700, min_price: 500,
    })));
    mock(api.addDealItem).mockResolvedValueOnce(true).mockResolvedValueOnce(false);
    const { result } = renderHook(() => useProductPicker(true, "42"));
    await waitFor(() => expect(result.current.skus).toHaveLength(skus.length));
    await act(async () => { await result.current.repeatLastOrder("42"); });
    const [first, second] = result.current.pickedRows;
    await act(async () => {
      const committed = await result.current.commitToDeal("42", "Клиент");
      expect(committed).toMatchObject({ ok: 0, total: 2, successfulRows: [], blockedReason: "catalog-managed" });
      expect(result.current.rows).toEqual([first, second]);
    });
    expect(first.repeatSourceItemId).not.toBe(second.repeatSourceItemId);
    expect(api.addDealItem).not.toHaveBeenCalled(); expect(api.createPriceQuote).not.toHaveBeenCalled();
  });
});


describe("useProductPicker — подтверждённые строки складской таблицы", () => {
  it("очищает складские строки сразу при смене контекста до нового ответа", async () => {
    const { result, rerender } = renderHook(({ id }) => useProductPicker(true, id), { initialProps: { id: "d1" } });
    await waitFor(() => expect(result.current.stockSnapshot).toEqual(stockRows));
    let finish!: (rows: api.StockRow[]) => void;
    mock(api.fetchStock).mockImplementationOnce(() => new Promise<api.StockRow[]>((resolve) => { finish = resolve; }));
    rerender({ id: "d2" });
    await waitFor(() => expect(api.fetchStock).toHaveBeenCalledTimes(2));
    expect(result.current.stockSnapshot).toEqual([]);
    await act(async () => { finish([]); });
    expect(result.current.stockSnapshot).toEqual([]);
  });

  it("поздний ответ прежнего контекста не заменяет новые остатки и цены", async () => {
    let finishOld!: (rows: api.StockRow[]) => void;
    const fresh = [{ ...stockRows[0], warehouse: "Synthetic fresh warehouse", price: 42 }];
    mock(api.fetchStock)
      .mockImplementationOnce(() => new Promise<api.StockRow[]>((resolve) => { finishOld = resolve; }))
      .mockResolvedValueOnce(fresh);
    const { result, rerender } = renderHook(({ id }) => useProductPicker(true, id), { initialProps: { id: "d1" } });
    rerender({ id: "d2" });
    await waitFor(() => expect(result.current.stockSnapshot).toEqual(fresh));
    await act(async () => { finishOld(stockRows); });
    expect(result.current.stockSnapshot).toEqual(fresh);
    expect(result.current.stock[fresh[0].sku_code].unitPrice).toBe(42);
  });

  it("неверный формат складского ответа оставляет данные неизвестными", async () => {
    mock(api.fetchStock).mockResolvedValue({ rows: stockRows });
    const { result } = renderHook(() => useProductPicker(true, "d1"));
    await waitFor(() => expect(result.current.catalogStatus).toBe("ready"));
    await act(async () => { await Promise.resolve(); });
    expect(result.current.stockSnapshot).toEqual([]);
    expect(result.current.stock).toEqual({});
    expect(result.current.warehouseStock).toEqual({});
  });
});

describe("useProductPicker — owned catalog draft", () => {
  const scope = { dealId: 42, organizationId: 7, installationRevision: 3 };
  const conditions = { asOf: "2026-11-07", currency: "USD" };
  const price: CatalogPriceAddCapture = {
    organization_id: 7, sku_id: 1, currency: "USD", as_of: "2026-11-07", expected_installation_revision: 3,
    selection: { version_id: 9, content_digest: "price-digest", selected_on: "2026-11-07", currency: "USD" },
    version: { id: 9, organization_id: 7, sku_id: 1, currency: "USD", revision: 2,
      effective_from: "2026-11-01", state: "active", gross_unit: "120.00", vat_rate: "20.00",
      vat_basis: "included", source_evidence: "test fixture", actor: "tester", content_digest: "price-digest" },
  };
  const origins: CatalogOriginFacts = {
    organizationId: 7, installationRevision: 3, skuId: 1, skuCode: "AKB-60",
    warehouse: { id: 8, name: "MAIN", title: "Основной" },
    policy: "manual", certified: true, digest: "origin-digest", choices: [],
  };
  const confirmed = { allocations: { "11:12": "2.00" }, priceSnapshot: price,
    originSnapshot: origins, priceConfirmed: true, originsConfirmed: true };
  const unknown = { status: "unknown" as const, currency: "EUR", expectedEditToken: "edit-1" };

  it("settlement excludes the acknowledged snapshot synchronously and preserves its same-SKU sibling", () => {
    const { result } = renderHook(() => useProductPicker(false, "deal:42"));
    act(() => { result.current.addCatalogSkuWithQty("42", skus[0], 2); result.current.addCatalogSkuWithQty("42", skus[0], 3); });
    const [first, sibling] = result.current.rows;
    const captured = result.current;
    act(() => {
      expect(captured.catalogRowIsCurrent("42", first)).toBe(true);
      expect(captured.settleCatalogSnapshot("42", first)).toBe(true);
      // React has not committed the row removal yet: the exclusion must already hold.
      expect(captured.catalogRowIsCurrent("42", first)).toBe(false);
      expect(captured.settleCatalogSnapshot("42", first)).toBe(false);
      expect(captured.catalogRowIsCurrent("42", sibling)).toBe(true);
    });
    expect(result.current.rows).toEqual([sibling]); expect(result.current.rows[0]).toBe(sibling);
    expect(api.addDealItem).not.toHaveBeenCalled();
  });

  it("settlement refuses an edited snapshot and a callback owned by the previous deal", () => {
    const { result, rerender } = renderHook(({ owner }) => useProductPicker(false, owner), { initialProps: { owner: "42" } });
    act(() => result.current.addCatalogSkuWithQty("42", skus[0], 2));
    const oldRow = result.current.rows[0];
    act(() => result.current.setRowQty(oldRow, 3));
    const edited = result.current.rows[0];
    expect(edited.rowKey).toBe(oldRow.rowKey);
    act(() => {
      expect(result.current.settleCatalogSnapshot("42", oldRow)).toBe(false);
      expect(result.current.settleCatalogSnapshot("43", edited)).toBe(false);
    });
    expect(result.current.rows).toEqual([edited]);
    const oldOwner = result.current;
    rerender({ owner: "43" });
    act(() => result.current.addCatalogSkuWithQty("43", skus[0], 4));
    const nextRow = result.current.rows[0];
    act(() => expect(oldOwner.settleCatalogSnapshot("42", edited)).toBe(false));
    expect(result.current.rows).toEqual([nextRow]); expect(result.current.rows[0].qty).toBe(4);
    expect(api.addDealItem).not.toHaveBeenCalled();
  });

  it("atomic catalog insertion blocks legacy writes even before context GET resolves", async () => {
    const { result } = renderHook(() => useProductPicker(false, "deal:42"));
    act(() => result.current.addCatalogSkuWithQty("43", skus[0], 2));
    expect(result.current.rows).toEqual([]);
    act(() => result.current.addCatalogSkuWithQty("42", skus[0], 2));
    expect(result.current.rows[0]).toMatchObject({ catalogManaged: true, qty: 2 });
    expect(result.current.catalogDraft).toBeNull();
    await expect(result.current.commitToDeal("42", "Клиент")).resolves.toMatchObject({ blockedReason: "catalog-managed", ok: 0 });
    expect(api.addDealItem).not.toHaveBeenCalled();
  });

  it("warehouse and origin draft survive rebinding but confirmation cannot survive it", () => {
    const { result } = renderHook(() => useProductPicker(false, "42"));
    act(() => { result.current.addCatalogSkuWithQty("42", skus[0], 2); result.current.bindCatalogDraft(scope); });
    const key = result.current.rows[0].rowKey!;
    act(() => result.current.setCatalogWarehouse(scope, { id: 8, name: "MAIN", title: "Основной" }));
    act(() => result.current.setCatalogOriginDrafts(scope, () => ({ [key]: { status: "ready", facts: origins,
      contextKey: "verified-context", allocations: { "11": "2.00" }, confirmed: { contextKey: "verified-context",
        qty: "2.00", input: { warehouses: [{ warehouse_id: 8, warehouse: "MAIN", warehouse_title: "Основной",
          qty: "2.00", origin_choices_digest: "d".repeat(64), origin_slices: [{ source_movement_id: 11, receipt_line_id: 12, qty: "2.00" }] }] },
        scopeGeneration: 0, qtyGeneration: 0 } } })));
    act(() => result.current.bindCatalogDraft(scope));
    expect(result.current.catalogDraft?.warehouse?.id).toBe(8);
    expect(result.current.rows[0].qty).toBe(2);
    expect(result.current.catalogDraft?.rows[key].originDraft?.allocations).toEqual({ "11": "2.00" });
    expect(result.current.catalogDraft?.rows[key].originDraft?.confirmed).toBeUndefined();
    expect(result.current.catalogDraft?.rows[key].originDraft?.contextKey).toBeUndefined();
  });

  it("old owner ticket and atomic catalog insertion cannot affect the next deal or lead", () => {
    const { result, rerender } = renderHook(({ owner }) => useProductPicker(false, owner), { initialProps: { owner: "42" } });
    const old = result.current;
    expect(old.catalogOwnerIsCurrent("42")).toBe(true);
    rerender({ owner: "43" });
    expect(old.catalogOwnerIsCurrent("42")).toBe(false);
    act(() => old.addCatalogSkuWithQty("42", skus[0], 2));
    expect(result.current.rows).toEqual([]);
    rerender({ owner: "lead:42" });
    act(() => result.current.addCatalogSkuWithQty("42", skus[0], 2));
    expect(result.current.rows).toEqual([]);
  });

  it("закрытие и повторное открытие сохраняют условия и ручные партии, но требуют нового подтверждения", async () => {
    const { result, rerender } = renderHook(({ active }) => useProductPicker(active, "42"), {
      initialProps: { active: true },
    });
    await waitFor(() => expect(result.current.catalogStatus).toBe("ready"));
    act(() => { result.current.addSkuWithQty(skus[0], 2); result.current.bindCatalogDraft(scope); });
    act(() => {
      result.current.setCatalogConditions(scope, conditions);
      result.current.setCatalogRowDraft(scope, result.current.rows[0], confirmed);
      result.current.setCatalogCurrencySave(scope, unknown);
    });
    const key = result.current.rows[0].rowKey!;
    rerender({ active: false });
    rerender({ active: true });
    act(() => result.current.bindCatalogDraft(scope));
    expect(result.current.rows[0].qty).toBe(2);
    expect(result.current.catalogDraft?.conditions).toEqual(conditions);
    expect(result.current.catalogDraft?.rows[key]).toMatchObject({ allocations: confirmed.allocations,
      priorPriceSnapshot: price, priorOriginSnapshot: origins, priceConfirmed: false, originsConfirmed: false });
    expect(result.current.catalogDraft?.rows[key].priceSnapshot).toBeUndefined();
    expect(result.current.catalogDraft?.rows[key].originSnapshot).toBeUndefined();
    expect(result.current.catalogDraft?.currencySave).toEqual({ ...unknown, scope });
    await waitFor(() => expect(result.current.catalogStatus).toBe("ready"));
    expect(api.updateDeal).not.toHaveBeenCalled();
  });

  it("ни один render B или lead не видит строки A; старые callbacks не меняют нового владельца", async () => {
    const renders: { id: string; rows: number; query: string; draftDeal?: number }[] = [];
    const { result, rerender } = renderHook(({ id }) => {
      const picker = useProductPicker(false, id);
      renders.push({ id, rows: picker.rows.length, query: picker.query, draftDeal: picker.catalogDraft?.scope.dealId });
      return picker;
    }, { initialProps: { id: "deal:42" } });
    act(() => { result.current.addSku(skus[0]); result.current.bindCatalogDraft(scope); result.current.setQuery("A only"); });
    act(() => result.current.setCatalogCurrencySave(scope, unknown));
    const stale = result.current;
    rerender({ id: "deal:43" });
    act(() => { stale.addSku(skus[1]); stale.setQuery("stale"); stale.reset(); });
    await act(async () => {
      expect(await stale.commitToDeal("42", "A")).toMatchObject({ ok: 0, blockedReason: "stale-owner" });
    });
    rerender({ id: "lead:42" });
    act(() => result.current.bindCatalogDraft(scope));
    expect(renders.filter(value => value.id !== "deal:42").every(value =>
      value.rows === 0 && value.query === "" && value.draftDeal === undefined)).toBe(true);
    rerender({ id: "deal:42" });
    expect(result.current.rows).toEqual([]);
    expect(result.current.catalogDraft?.currencySave).toEqual({ ...unknown, scope });
    expect(api.addDealItem).not.toHaveBeenCalled();
  });

  it("две строки одного SKU имеют разные партии; смена количества инвалидирует только выбранную строку", () => {
    const { result } = renderHook(() => useProductPicker(false, "42"));
    act(() => {
      result.current.addSkuWithQty(skus[0], 2);
      result.current.addSkuWithQty(skus[0], 3);
      result.current.bindCatalogDraft(scope);
    });
    const [first, second] = result.current.rows;
    act(() => {
      result.current.setCatalogRowDraft(scope, first, confirmed);
      result.current.setCatalogRowDraft(scope, second, { ...confirmed, allocations: { "21:22": "3.00" } });
    });
    act(() => result.current.setRowQty(result.current.rows[0], 4));
    expect(first.rowKey).not.toBe(second.rowKey);
    expect(result.current.rows.map(row => row.qty)).toEqual([4, 3]);
    expect(result.current.catalogDraft?.rows[first.rowKey!]).toMatchObject({
      allocations: { "11:12": "2.00" }, priorPriceSnapshot: price, priceConfirmed: false, originsConfirmed: false,
    });
    expect(result.current.catalogDraft?.rows[second.rowKey!]).toMatchObject({
      allocations: { "21:22": "3.00" }, priceSnapshot: price, priceConfirmed: true, originsConfirmed: true,
    });
  });

  it("новая организация или установка сохраняет qty/lots и исходный unknown CAS, отвергая старый scope", () => {
    const { result } = renderHook(() => useProductPicker(false, "42"));
    act(() => { result.current.addSkuWithQty(skus[0], 2); result.current.bindCatalogDraft(scope); });
    act(() => {
      result.current.setCatalogConditions(scope, conditions);
      result.current.setCatalogRowDraft(scope, result.current.rows[0], confirmed);
      result.current.setCatalogCurrencySave(scope, unknown);
    });
    const nextScope = { ...scope, organizationId: 8, installationRevision: 4 };
    act(() => result.current.bindCatalogDraft(nextScope));
    act(() => {
      result.current.setCatalogConditions(scope, { asOf: null, currency: "EUR" });
      result.current.setCatalogRowDraft(scope, result.current.rows[0], { allocations: {} });
      result.current.setCatalogCurrencySave(scope, { ...unknown, status: "saved" });
    });
    expect(result.current.rows[0].qty).toBe(2);
    expect(result.current.catalogDraft).toMatchObject({ scope: nextScope, conditions,
      currencySave: { ...unknown, scope }, rows: { [result.current.rows[0].rowKey!]: {
        allocations: confirmed.allocations, priorOriginSnapshot: origins, priceConfirmed: false, originsConfirmed: false,
      } } });
    expect(api.updateDeal).not.toHaveBeenCalled();
  });

  it("смена ценовых условий оставляет ручные партии и количество с отдельным prior snapshot", () => {
    const { result } = renderHook(() => useProductPicker(false, "42"));
    act(() => { result.current.addSkuWithQty(skus[0], 2); result.current.bindCatalogDraft(scope); });
    act(() => result.current.setCatalogRowDraft(scope, result.current.rows[0], confirmed));
    act(() => result.current.setCatalogConditions(scope, { asOf: "2026-11-08", currency: "EUR" }));
    const row = result.current.rows[0];
    expect(row.qty).toBe(2);
    expect(result.current.catalogDraft?.rows[row.rowKey!]).toMatchObject({ allocations: confirmed.allocations,
      priorPriceSnapshot: price, priorOriginSnapshot: origins, priceConfirmed: false, originsConfirmed: false });
    expect(result.current.catalogDraft?.rows[row.rowKey!].priceSnapshot).toBeUndefined();
  });

  it("reset не стирает неизвестный исход CAS и не запускает повтор; внешний patch скопирован", () => {
    const { result } = renderHook(() => useProductPicker(false, "42"));
    act(() => { result.current.addSku(skus[0]); result.current.bindCatalogDraft(scope); });
    const key = result.current.rows[0].rowKey!;
    const patch = { allocations: { "11:12": "1.00" } };
    act(() => {
      result.current.setCatalogRowDraft(scope, result.current.rows[0], patch);
      result.current.setCatalogCurrencySave(scope, unknown);
      patch.allocations["11:12"] = "999.00";
    });
    act(() => result.current.reset());
    act(() => result.current.bindCatalogDraft(scope));
    expect(result.current.rows).toEqual([]);
    expect(result.current.catalogDraft?.rows[key].allocations).toEqual({ "11:12": "1.00" });
    expect(result.current.catalogDraft?.currencySave).toEqual({ ...unknown, scope });
    expect(api.addDealItem).not.toHaveBeenCalled();
    expect(api.updateDeal).not.toHaveBeenCalled();
  });

  it("catalog-managed строка блокирует весь mixed legacy commit до сетевых записей и удаления", async () => {
    const { result } = renderHook(() => useProductPicker(false, "42"));
    act(() => { skus.slice(0, 2).forEach(sku => result.current.addSku(sku)); result.current.bindCatalogDraft(scope); });
    act(() => result.current.setCatalogRowDraft(scope, result.current.rows[0], confirmed));
    const before = result.current.rows;
    await act(async () => {
      expect(await result.current.commitToDeal("42", "Клиент")).toEqual({
        ok: 0, total: 2, successfulRows: [], blockedReason: "catalog-managed",
      });
    });
    expect(result.current.rows).toBe(before);
    expect(api.addDealItem).not.toHaveBeenCalled();
    expect(api.createPriceQuote).not.toHaveBeenCalled();
  });

  it("late legacy add не создаёт quote и не удаляет строки нового владельца", async () => {
    let finish!: (value: boolean) => void;
    mock(api.addDealItem).mockReturnValueOnce(new Promise<boolean>(resolve => { finish = resolve; }));
    const { result, rerender } = renderHook(({ id }) => useProductPicker(false, id), { initialProps: { id: "42" } });
    act(() => result.current.addSkuWithQty(skus[0], 2, 50));
    const pending = result.current.commitToDeal("42", "A");
    rerender({ id: "43" });
    act(() => result.current.addSku(skus[1]));
    await act(async () => {
      finish(true);
      const response = await pending;
      expect(response).toEqual({ ok: 0, total: 1, successfulRows: [], blockedReason: "stale-owner" });
      result.current.removeCommittedRows(response.successfulRows);
    });
    expect(result.current.rows.map(row => row.skuId)).toEqual([2]);
    expect(api.createPriceQuote).not.toHaveBeenCalled();
  });

  it("смена владельца во время quote также возвращает stale-owner", async () => {
    let finish!: (value: boolean) => void;
    mock(api.createPriceQuote).mockReturnValueOnce(new Promise<boolean>(resolve => { finish = resolve; }));
    const { result, rerender } = renderHook(({ id }) => useProductPicker(false, id), { initialProps: { id: "42" } });
    act(() => result.current.addSkuWithQty(skus[0], 2, 50));
    const pending = result.current.commitToDeal("42", "A");
    await waitFor(() => expect(api.createPriceQuote).toHaveBeenCalledTimes(1));
    rerender({ id: "lead:7" });
    await act(async () => {
      finish(true);
      expect(await pending).toMatchObject({ ok: 0, successfulRows: [], blockedReason: "stale-owner" });
    });
    expect(result.current.rows).toEqual([]);
  });

  it.each(["42", "deal:42"])("owner %s отвергает другой destination до записи и допускает свой", async owner => {
    const { result } = renderHook(() => useProductPicker(false, owner));
    act(() => result.current.addSkuWithQty(skus[0], 2, 50));
    const before = result.current.rows;
    await act(async () => {
      expect(await result.current.commitToDeal("43", "Другой клиент")).toEqual({
        ok: 0, total: 1, successfulRows: [], blockedReason: "destination-mismatch",
      });
    });
    expect(api.addDealItem).not.toHaveBeenCalled();
    expect(api.createPriceQuote).not.toHaveBeenCalled();
    expect(result.current.rows).toBe(before);
    await act(async () => {
      expect(await result.current.commitToDeal("42", "Свой клиент")).toMatchObject({ ok: 1, total: 1 });
    });
    expect(api.addDealItem).toHaveBeenCalledWith("42", 1, 2, 50);
  });

  it("два синхронных commit дают один пакет, lock освобождается после результата", async () => {
    let finish!: (value: boolean) => void;
    mock(api.addDealItem).mockReturnValueOnce(new Promise<boolean>(resolve => { finish = resolve; }));
    const { result } = renderHook(() => useProductPicker(false, "42"));
    act(() => result.current.addSkuWithQty(skus[0], 2, 50));
    const pending = result.current.commitToDeal("42", "Клиент");
    const duplicate = result.current.commitToDeal("42", "Клиент");
    await expect(duplicate).resolves.toEqual({ ok: 0, total: 1, successfulRows: [], blockedReason: "in-flight" });
    expect(api.addDealItem).toHaveBeenCalledTimes(1);
    await act(async () => { finish(false); await pending; });
    await act(async () => {
      expect(await result.current.commitToDeal("42", "Клиент")).toMatchObject({ ok: 1, total: 1 });
    });
    expect(api.addDealItem).toHaveBeenCalledTimes(2);
  });

  it.each(["owner", "generation"])("late A не снимает lock B при смене %s", async mode => {
    let finishA!: (value: boolean) => void;
    let finishB!: (value: boolean) => void;
    mock(api.addDealItem)
      .mockReturnValueOnce(new Promise<boolean>(resolve => { finishA = resolve; }))
      .mockReturnValueOnce(new Promise<boolean>(resolve => { finishB = resolve; }));
    const { result, rerender } = renderHook(({ id }) => useProductPicker(false, id), { initialProps: { id: "42" } });
    act(() => result.current.addSkuWithQty(skus[0], 2, 50));
    const pendingA = result.current.commitToDeal("42", "A");
    if (mode === "owner") rerender({ id: "43" });
    else act(() => result.current.reset());
    const destination = mode === "owner" ? "43" : "42";
    act(() => result.current.addSkuWithQty(skus[1], 3, 60));
    const pendingB = result.current.commitToDeal(destination, "B");
    await act(async () => {
      finishA(true);
      expect(await pendingA).toMatchObject({ ok: 0, blockedReason: "stale-owner" });
    });
    await expect(result.current.commitToDeal(destination, "B")).resolves.toMatchObject({
      ok: 0, blockedReason: "in-flight",
    });
    expect(api.addDealItem).toHaveBeenCalledTimes(2);
    expect(api.createPriceQuote).not.toHaveBeenCalled();
    await act(async () => { finishB(false); await pendingB; });
    await act(async () => {
      expect(await result.current.commitToDeal(destination, "B")).toMatchObject({ ok: 1 });
    });
    expect(api.addDealItem).toHaveBeenCalledTimes(3);
  });

  it("acknowledged snapshot не удаляет отредактированную строку или соседнюю строку того же SKU", async () => {
    let finish!: (value: boolean) => void;
    mock(api.addDealItem).mockReturnValueOnce(new Promise<boolean>(resolve => { finish = resolve; }));
    const { result } = renderHook(() => useProductPicker(false, "42"));
    act(() => { result.current.addSkuWithQty(skus[0], 2, 50); result.current.addSkuWithQty(skus[0], 3, 70); });
    const [original, sibling] = result.current.rows;
    const pending = result.current.commitToDeal("42", "Клиент", true, [original]);
    act(() => result.current.setRowQty(original, 4));
    const edited = result.current.rows[0];
    await act(async () => {
      finish(true);
      const committed = await pending;
      expect(committed.successfulRows[0]).toBe(original);
      result.current.removeCommittedRows(committed.successfulRows);
    });
    expect(result.current.rows[0]).toBe(edited);
    expect(result.current.rows[0].qty).toBe(4);
    expect(result.current.rows[1]).toBe(sibling);
  });

  it.each([
    ["override", false], ["unit", false], ["stock", false],
    ["override", true], ["unit", true], ["stock", true],
  ] as const)("managed %s, mixed=%s: цена, общий итог и маржа неизвестны без legacy fallback", async (source, mixed) => {
    const { result } = renderHook(() => useProductPicker(true, "42"));
    await waitFor(() => expect(result.current.stock[skus[0].code]?.unitPrice).toBe(150));
    if (source === "unit") {
      mockRepeatRows([{ id: 5, sku_id: 1, code: skus[0].code, title: skus[0].title,
        unit: "шт", qty: 2, unit_price: 80 }]);
      await act(async () => { await result.current.repeatLastOrder("42"); });
    } else act(() => result.current.addSkuWithQty(skus[0], 2, source === "override" ? 90 : undefined));
    act(() => {
      if (mixed) result.current.addSkuWithQty(skus[0], 3, 200);
      result.current.bindCatalogDraft(scope);
    });
    act(() => result.current.setCatalogRowDraft(scope, result.current.rows[0], { ...confirmed,
      priceConfirmed: false, originsConfirmed: false }));
    const managed = result.current.rows[0];
    expect(result.current.agreedPriceOf(managed)).toBeNull();
    expect(result.current.agreedPriceOf(managed, false)).toBeNull();
    expect(result.current.orderTotal).toBeNull();
    expect(result.current.costedRevenue).toBeNull();
    expect(result.current.orderCost).toBeNull();
    expect(result.current.orderMargin).toBeNull();
    if (source === "override") expect(managed.priceOverride).toBe(90);
    if (source === "unit") {
      expect(managed.unitPrice).toBeUndefined(); // The versioned repeat envelope has no historical price.
      expect(result.current.agreedPriceOf({ ...managed, unitPrice: 80 })).toBeNull();
      expect(result.current.agreedPriceOf({ ...managed, unitPrice: 80 }, false)).toBeNull();
    }
    const displayState = source === "unit" ? { ...result.current,
      rows: result.current.rows.map(row => row === managed ? { ...row, unitPrice: 80 } : row) } : result.current;
    render(<><ProductPicker state={displayState} fmt={fmt} /><ProductPickerTotals state={displayState} fmt={fmt} /></>);
    expect(screen.getByText(/Цена не подтверждена/)).toBeInTheDocument();
    expect(screen.getByText("Не подтверждено")).toBeInTheDocument();
    expect(screen.getByText("Не подтверждена")).toBeInTheDocument();
    expect(screen.queryByText(/с НДС/)).not.toBeInTheDocument();
    const oldPrice = source === "override" ? 90 : source === "unit" ? 80 : 150;
    expect(screen.queryByText(new RegExp(`${oldPrice}\\.00 BYN`))).not.toBeInTheDocument();
    expect(api.addDealItem).not.toHaveBeenCalled();
    expect(api.createPriceQuote).not.toHaveBeenCalled();
  });

  it.each(["lead:42", "lead-42", "new:+375291112233"])("%s не принимает catalog draft и переносит legacy строки в новую сделку", async owner => {
    const { result } = renderHook(() => useProductPicker(false, owner));
    act(() => { result.current.bindCatalogDraft(scope); result.current.addSkuWithQty(skus[0], 2, 50); });
    expect(result.current.catalogDraft).toBeNull();
    await act(async () => {
      expect(await result.current.commitToDeal("99", "Клиент")).toEqual({ ok: 1, total: 1,
        successfulRows: [result.current.rows[0]] });
    });
    expect(api.addDealItem).toHaveBeenCalledWith("99", 1, 2, 50);
  });
});


describe("owned exact raw quantity", () => {
  it.each(["", "0", "0.00", "-", ".", "1.", "1,", "1.234", "1e2", "abc"])(
    "retains invalid %j and blocks the whole legacy batch and invoice even when unchecked", async raw => {
      const { result } = renderHook(() => useProductPicker(false, "deal:42"));
      act(() => { result.current.addSkuWithQty(skus[0], 2.25); result.current.addSkuWithQty(skus[0], 0.5); });
      const first = result.current.rows[0];
      act(() => result.current.setRowQtyText(result.current.rows[1], raw));
      act(() => result.current.toggleRow(result.current.rows[1]));
      expect(pickerQuantityRaw(result.current.rows[1])).toBe(raw);
      expect(pickerQuantity(result.current.rows[1])).toBeNull();
      expect(result.current.rows[0]).toBe(first);
      expect(result.current.orderTotal).toBeNull(); expect(result.current.orderMargin).toBeNull();
      expect(result.current.invoiceDraftBlockReason("42")).toBe(PICKER_QUANTITY_ERROR);
      const response = await result.current.commitToDeal("42", "Клиент");
      expect(response).toMatchObject({ ok: 0, total: 1, blockedReason: "invalid-quantity" });
      expect(api.addDealItem).not.toHaveBeenCalled(); expect(api.createPriceQuote).not.toHaveBeenCalled();
      expect(api.issueDocument).not.toHaveBeenCalled();
    });

  it.each([["2.25", 2.25], ["2,25", 2.25], ["0,50", 0.5]] as const)(
    "sends exact decimal %s without stripping punctuation", async (raw, expected) => {
      const { result } = renderHook(() => useProductPicker(false, "42"));
      act(() => result.current.addSku(skus[0]));
      act(() => result.current.setRowQtyText(result.current.rows[0], raw));
      expect(pickerQuantityRaw(result.current.rows[0])).toBe(raw);
      expect(result.current.rows[0].qty).toBe(expected);
      await result.current.commitToDeal("42", "Клиент");
      expect(api.addDealItem).toHaveBeenCalledExactlyOnceWith("42", skus[0].id, expected, null);
    });

  it("treats 2.50 and 2,5 as one amount and invalidates only a real quantity edit", () => {
    const { result } = renderHook(() => useProductPicker(false, "42"));
    const scope = { dealId: 42, organizationId: 7, installationRevision: 3 };
    act(() => { result.current.addCatalogSkuWithQty("42", skus[0], 2.5); result.current.bindCatalogDraft(scope); });
    act(() => result.current.setCatalogRowDraft(scope, result.current.rows[0], {
      allocations: { "31": "2.50" }, priceConfirmed: true, originsConfirmed: true,
    }));
    const key = result.current.rows[0].rowKey!;
    act(() => result.current.setRowQtyText(result.current.rows[0], "2,5"));
    expect(parsePickerQuantity("2.50")).toBe(pickerQuantity(result.current.rows[0]));
    expect(result.current.catalogDraft!.rows[key]).toMatchObject({ priceConfirmed: true, originsConfirmed: true });
    const valid = result.current.captureQuantityGuard();
    act(() => result.current.setRowQtyText(result.current.rows[0], "2,"));
    expect(valid()).toBe(false);
    expect(result.current.catalogDraft!.rows[key]).toMatchObject({ allocations: { "31": "2.50" }, priceConfirmed: false, originsConfirmed: false });
    act(() => expect(result.current.settleCatalogSnapshot("42", result.current.rows[0])).toBe(false));
    expect(result.current.rows).toHaveLength(1);
  });

  it("keeps raw on same owner reopen and rejects old setters after A to B to A", () => {
    const { result, rerender } = renderHook(({ owner, active }) => useProductPicker(active, owner),
      { initialProps: { owner: "42", active: false } });
    act(() => result.current.addSkuWithQty(skus[0], 2.25));
    act(() => result.current.setRowQtyText(result.current.rows[0], "2,"));
    const old = result.current, row = old.rows[0];
    rerender({ owner: "42", active: true });
    expect(pickerQuantityRaw(result.current.rows[0])).toBe("2,");
    rerender({ owner: "43", active: false }); rerender({ owner: "42", active: false });
    act(() => result.current.addSkuWithQty(skus[0], 0.5));
    act(() => old.setRowQtyText(row, "225"));
    expect(result.current.rows).toHaveLength(1); expect(result.current.rows[0].qty).toBe(0.5);
    expect(result.current.rows[0].rowKey).not.toBe(row.rowKey);
  });
});


it("inline quantity 2.25 remains 2.25 and computes the fractional total instead of 225", async () => {
  render(<Harness />);
  fireEvent.click(await screen.findByText("АКБ 60Ah 12V"));
  const input = screen.getByLabelText("Количество АКБ 60Ah 12V");
  fireEvent.change(input, { target: { value: "2.25" } });
  expect(input).toHaveValue("2.25"); expect(input).toHaveAttribute("inputmode", "decimal");
  expect(screen.getByText("337.50 BYN")).toBeInTheDocument();
  fireEvent.change(input, { target: { value: "2,25" } });
  expect(input).toHaveValue("2,25"); expect(screen.getByText("337.50 BYN")).toBeInTheDocument();
});

it("retains acknowledged ADD evidence but starts no quote after raw becomes invalid during ADD", async () => {
  let resolve!: (value: boolean) => void;
  vi.mocked(api.addDealItem).mockImplementationOnce(() => new Promise(done => { resolve = done; }));
  const { result } = renderHook(() => useProductPicker(false, "42"));
  act(() => result.current.addSkuWithQty(skus[0], 2.25, 100));
  const submitted = result.current.rows[0], pending = result.current.commitToDeal("42", "Клиент");
  act(() => result.current.setRowQtyText(submitted, ""));
  resolve(true);
  const receipt = await pending;
  expect(receipt).toMatchObject({ ok: 1, total: 1, blockedReason: "invalid-quantity", successfulRows: [submitted] });
  act(() => result.current.removeCommittedRows(receipt.successfulRows));
  expect(result.current.rows).toHaveLength(1); expect(result.current.rows[0].qtyText).toBe("");
  expect(api.addDealItem).toHaveBeenCalledTimes(1); expect(api.createPriceQuote).not.toHaveBeenCalled();
});


describe("owned quantity audit admission", () => {
  it("rejects a same-event edit before legacy ADD or invoice admission and preserves the raw state", async () => {
    const { result } = renderHook(() => useProductPicker(false, "42"));
    act(() => result.current.addSkuWithQty(skus[0], 2.25, 100));
    const before = result.current, row = before.rows[0];
    let pending!: ReturnType<ProductPickerState["commitToDeal"]>;
    act(() => {
      before.setRowQtyText(row, "2,");
      expect(before.quantityWriteBlockReason()).toBe(PICKER_QUANTITY_ERROR);
      expect(before.invoiceDraftBlockReason("42")).toBe(PICKER_QUANTITY_ERROR);
      pending = before.commitToDeal("42", "Клиент");
    });
    expect((await pending).ok).toBe(0);
    expect(api.addDealItem).not.toHaveBeenCalled(); expect(api.createPriceQuote).not.toHaveBeenCalled();
    expect(result.current.rows[0].qtyText).toBe("2,");
  });

  it("rejects a stale valid quantity snapshot in the same event instead of using its previous amount", () => {
    const { result } = renderHook(() => useProductPicker(false, "42"));
    act(() => result.current.addSkuWithQty(skus[0], 2.25, 100));
    const before = result.current;
    act(() => {
      before.setRowQtyText(before.rows[0], "3.25");
      expect(before.quantityWriteBlockReason()).toContain("Подбор изменился");
    });
    expect(result.current.quantityWriteBlockReason()).toBeNull(); expect(result.current.orderTotal).toBe(325);
  });
});

it("preserves issued invoice evidence and edited raw after success without duplicate issuance or next-step", async () => {
  let finish!: (value: { ok: boolean; message: string; renderUrl: string }) => void;
  mock(api.issueDocument).mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
  const win = { location: { href: "" }, close: vi.fn() }, open = vi.spyOn(window, "open").mockReturnValue(win as unknown as Window);
  const committed = vi.fn(); render(<ProductPickerModal dealId="42" counterparty="Клиент" onClose={vi.fn()} onCommitted={committed} />);
  fireEvent.click(await screen.findByText(skus[0].title));
  fireEvent.click(screen.getByRole("button", { name: "Выставить счёт" }));
  await waitFor(() => expect(api.issueDocument).toHaveBeenCalledTimes(1));
  fireEvent.change(screen.getByLabelText(`Количество ${skus[0].title}`), { target: { value: "2," } });
  await act(async () => finish({ ok: true, message: "Счёт INV-81 выпущен", renderUrl: "/api/sales/documents/81/render" }));
  expect(win.location.href).toBe("/api/sales/documents/81/render");
  expect(screen.getByText(/Счёт INV-81 выпущен Подбор изменился/)).toBeInTheDocument();
  expect(screen.getByLabelText(`Количество ${skus[0].title}`)).toHaveValue("2,");
  expect(api.updateDeal).not.toHaveBeenCalled(); expect(committed).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Выставить счёт" }));
  expect(api.issueDocument).toHaveBeenCalledTimes(1); expect(api.addDealItem).toHaveBeenCalledTimes(1); expect(open).toHaveBeenCalledTimes(1);
});

describe("useProductPicker — saved call mounted retention", () => {
  const scope: CallPickerScope = { callId: 401, principal: "app_user:7", organizationId: 1, installationRevision: 1, callToken: "c".repeat(64) };
  const ready = (value = scope, verification = 1, isCurrent = () => true): CallPickerBinding => ({ status: "verified", scope: value, verification, isCurrent });
  type Props = { owner?: string; binding?: CallPickerBinding };
  function useRetained({ owner, binding }: Props) { return useProductPicker(false, owner, binding); }

  it("preserves exact same-SKU raw rows unchecked state and manual lots across close and A-B-A", () => {
    const { result, rerender } = renderHook(useRetained, { initialProps: { owner: "call:401", binding: ready() } as Props });
    expect(result.current.callRetentionStatus).toBe("uninitialized");
    act(() => { result.current.addSkuWithQty(skus[0], 2.25); result.current.addSkuWithQty(skus[0], .5); });
    act(() => {
      result.current.setRowQtyText(result.current.rows[0], "2,25");
      result.current.setRowQtyText(result.current.rows[1], "0.50");
    });
    act(() => result.current.toggleRow(result.current.rows[1]));
    expect(result.current.rows.map(row => row.picked)).toEqual([true, false]);
    const keys = result.current.rows.map(row => row.rowKey!);
    act(() => {
      result.current.setCallWarehouse(nativeWarehouse);
      result.current.setCallOriginDrafts((): Record<string, CatalogPickerOriginDraft> => ({ [keys[0]]: { allocations: { "31": "2.25" }, status: "ready", contextKey: "old", legacyConfirmed: true },
        [keys[1]]: { allocations: { "32": "0.50" }, status: "ready", contextKey: "other" } }));
    });
    rerender({ owner: undefined, binding: undefined });
    expect(result.current.rows).toEqual([]);
    rerender({ owner: "call:402", binding: ready({ ...scope, callId: 402 }, 2) });
    expect(result.current.callRetentionStatus).toBe("uninitialized");
    act(() => result.current.addSkuWithQty(skus[1], 3));
    rerender({ owner: "call:401", binding: ready(scope, 3) });
    expect(result.current.rows.map(row => [row.rowKey, row.qtyText, row.picked])).toEqual([[keys[0], "2,25", true], [keys[1], "0.50", false]]);
    expect(result.current.callDraft?.origins[keys[0]].allocations).toEqual({ "31": "2.25" });
    expect(result.current.callDraft?.origins[keys[1]].allocations).toEqual({ "32": "0.50" });
    expect(result.current.callDraft?.origins[keys[0]]).toMatchObject({ status: "idle", legacyConfirmed: false });
    expect(result.current.callDraft?.origins[keys[0]].contextKey).toBeUndefined();
    expect(result.current.callDraft?.warehouse).toEqual(nativeWarehouse);
    expect(result.current.callRetentionStatus).toBe("verified");
    expect(api.addDealItem).not.toHaveBeenCalled(); expect(api.issueDocument).not.toHaveBeenCalled();
  });

  it.each(["", "1,", "0", "abc"])("retains raw %s without replacing it with the numeric cache", raw => {
    const { result, rerender } = renderHook(useRetained, { initialProps: { owner: "call:401", binding: ready() } as Props });
    act(() => result.current.addSkuWithQty(skus[0], 2.25));
    const key = result.current.rows[0].rowKey;
    act(() => { result.current.setRowQtyText(result.current.rows[0], raw); rerender({}); });
    rerender({ owner: "call:401", binding: ready(scope, 2) });
    expect(result.current.rows[0]).toMatchObject({ rowKey: key, qty: 2.25, qtyText: raw });
    expect(result.current.quantityWriteBlockReason()).toContain("Введите положительное количество");
  });

  it.each([
    ["principal", { ...scope, principal: "app_user:8" }], ["organization", { ...scope, organizationId: 2 }],
    ["revision", { ...scope, installationRevision: 2 }], ["call-token", { ...scope, callToken: "d".repeat(64) }],
  ] as const)("hides and preserves the original slot on %s mismatch", (_name, changed) => {
    const { result, rerender } = renderHook(useRetained, { initialProps: { owner: "call:401", binding: ready() } as Props });
    act(() => result.current.addSkuWithQty(skus[0], 2.25));
    const row = result.current.rows[0], staleEdit = result.current.setRowQtyText;
    rerender({ owner: "call:401", binding: ready(changed, 2) });
    expect(result.current.callRetentionStatus).toBe("scope-conflict"); expect(result.current.rows).toEqual([]);
    act(() => { staleEdit(row, "99"); result.current.addSkuWithQty(skus[1], 4); });
    rerender({ owner: "call:401", binding: ready(scope, 3) });
    expect(result.current.rows).toEqual([row]);
  });

  it("blocks stale edits synchronously while scope verification is pending and does not downgrade unknown to empty", () => {
    let current = true;
    const { result, rerender } = renderHook(useRetained, { initialProps: { owner: "call:401", binding: ready(scope, 1, () => current) } as Props });
    act(() => result.current.addSkuWithQty(skus[0], 2.25));
    const row = result.current.rows[0];
    current = false;
    act(() => result.current.setRowQtyText(row, "99"));
    rerender({ owner: "call:401", binding: { status: "loading", callId: 401, verification: 2 } });
    expect(result.current.callRetentionStatus).toBe("loading"); expect(result.current.rows).toEqual([]);
    rerender({ owner: "call:401", binding: { status: "error", callId: 401, verification: 2 } });
    expect(result.current.callRetentionStatus).toBe("error");
    rerender({ owner: "call:401", binding: ready(scope, 3) });
    expect(result.current.rows).toEqual([row]);
  });

  it("keeps pending bytes unchanged and does not reuse callId as a dealId", async () => {
    const key = "crm.catalog-origin-add-v1:401:retention-sentinel", previous = sessionStorage.getItem(key), raw = "immutable-synthetic-pending";
    sessionStorage.setItem(key, raw);
    const { result, rerender, unmount } = renderHook(useRetained, { initialProps: { owner: "call:401", binding: ready() } as Props });
    try {
      act(() => result.current.addSkuWithQty(skus[0], 2.25));
      const row = result.current.rows[0];
      act(() => { result.current.reset(); result.current.bindCatalogDraft({ dealId: 401, organizationId: 1, installationRevision: 1 }); });
      expect(result.current.rows).toEqual([row]); expect(result.current.catalogDraft).toBeNull();
      expect((await result.current.commitToDeal("401", "Synthetic")).blockedReason).toBe("destination-mismatch");
      rerender({ owner: "lead:7" }); expect(result.current.rows).toEqual([]);
      rerender({ owner: "call:401", binding: ready(scope, 2) }); expect(result.current.rows).toEqual([row]);
      expect(sessionStorage.getItem(key)).toBe(raw); expect(api.addDealItem).not.toHaveBeenCalled();
    } finally { unmount(); if (previous === null) sessionStorage.removeItem(key); else sessionStorage.setItem(key, previous); }
  });

  it("does not claim remount recovery or change the ordinary deal lifecycle", () => {
    const first = renderHook(useRetained, { initialProps: { owner: "call:401", binding: ready() } as Props });
    act(() => first.result.current.addSkuWithQty(skus[0], 2)); first.unmount();
    const second = renderHook(useRetained, { initialProps: { owner: "call:401", binding: ready() } as Props });
    expect(second.result.current.callRetentionStatus).toBe("uninitialized"); expect(second.result.current.rows).toEqual([]);
    second.rerender({ owner: "deal:42" });
    act(() => second.result.current.addSkuWithQty(skus[0], 2));
    second.rerender({ owner: "lead:7" }); second.rerender({ owner: "deal:42" });
    expect(second.result.current.rows).toEqual([]); expect(second.result.current.callRetentionStatus).toBe("none");
  });

  it("hides retained rows immediately when the same verified binding becomes stale", () => {
    let current = true;
    const binding = ready(scope, 1, () => current);
    const { result, rerender } = renderHook(useRetained, { initialProps: { owner: "call:401", binding } as Props });
    act(() => result.current.addSkuWithQty(skus[0], 2.25, 100));
    const row = result.current.rows[0], stale = result.current;
    current = false; rerender({ owner: "call:401", binding });
    expect(result.current.rows).toEqual([]); expect(result.current.callDraft).toBeNull();
    expect(result.current.callRetentionStatus).toBe("loading");
    act(() => stale.setRowQtyText(row, "99"));
    rerender({ owner: "call:401", binding: ready(scope, 2) });
    expect(result.current.rows).toEqual([row]);
  });

  it("retains entered price intent but never presents saved-call prices totals or margin as confirmed", () => {
    const { result, rerender } = renderHook(useRetained, { initialProps: { owner: "call:401", binding: ready() } as Props });
    act(() => { result.current.addSkuWithQty(skus[0], 2.25, 100); result.current.addSkuWithQty(skus[0], .5, 70); });
    act(() => result.current.toggleRow(result.current.rows[1]));
    const rows = result.current.rows;
    rerender({}); rerender({ owner: "call:401", binding: ready(scope, 2) });
    expect(result.current.rows).toEqual(rows);
    expect(result.current.rows.map(row => row.priceOverride)).toEqual([100, 70]);
    expect(result.current.rows.map(row => result.current.agreedPriceOf(row))).toEqual([null, null]);
    expect(result.current.orderTotal).toBeNull(); expect(result.current.orderCost).toBeNull(); expect(result.current.orderMargin).toBeNull();
    act(() => result.current.toggleRow(result.current.rows[0]));
    expect(result.current.pickedRows).toEqual([]); expect(result.current.orderTotal).toBeNull();
  });
});

describe("useProductPicker — saved call creation handoff", () => {
  const scope: CallPickerScope = { callId: 42, principal: "app_user:99", organizationId: 3, installationRevision: 8,
    callToken: "58a457711f6e17e364bebe72a6a8ded843749af4e0d9c7c8d79cca0e65173f08" };
  const original = { id: 42, call_id: "учебный-📞-42", phone_e164: null, owner_id: 7, counterparty_id: 12, contact_id: null, deal_id: null };
  const key = "01234567-89ab-0000-0000-0123456789ab";
  const command: FrozenCallCreation = Object.freeze({ scope: { callId: 42, organizationId: 3, installationRevision: 8 },
    expectedPrincipal: scope.principal, requestKey: key, requestHash: "57f4e19ffd9d904608943b2f4a0d94fb4e2eb35c3c03de5db8bf43bef60de10a",
    bodyJson: JSON.stringify({ create: true, creation_command: { version: 2, request_key: key, organization_id: 3,
      installation_revision: 8, call_token: scope.callToken, expected_principal: scope.principal } }), originalCall: original });
  const created: CallCreationContext = { version: 2, current_principal: scope.principal, organization_id: 3, installation_revision: 8,
    call: { ...original, deal_id: 501 }, call_token: "5ff186bdc00648391d74380c90f157dfa7f7bdd29eb4161b25898f08e168d93c", state: "created",
    receipt: { version: 2, call_id: 42, organization_id: 3, installation_revision: 8, request_key: key,
      request_hash: command.requestHash, actor: scope.principal, created_at: "2026-11-08T09:10:11.123456+00:00", original_call: original,
      original_result: { id: 501, number: "CRM-CALL-42", title: "", counterparty: "Контрагент 📞", counterparty_id: 12,
        branch_id: null, crm_client_id: null, crm_contact_id: null, owner_id: 7, owner: "", amount: "0.00", stage: "new", funnel: "new_clients" } } };
  const price: DealCatalogPriceContext = { deal_id: 501, organization_id: 3, installation_revision: 8, as_of: "2026-11-08",
    currency: null, currency_active: null, currency_source: "none", catalog_price_currency: null, organization_default_currency: null,
    organization_default_revision: 0, available_currencies: [], edit_token: "a".repeat(64) };
  const binding = (value = scope, verification = 1): CallPickerBinding => ({ status: "verified", scope: value, verification, isCurrent: () => true });
  const savedTarget = { id: 501, crm_client_id: null, crm_contact_id: null, counterparty_id: 12, branch_id: null, owner_id: 7 };
  function setup() {
    const hook = renderHook(({ owner, verified }) => useProductPicker(false, owner, verified),
      { initialProps: { owner: "call:42", verified: binding() } });
    act(() => { hook.result.current.addSkuWithQty(skus[0], 2.25, 100); hook.result.current.addSkuWithQty(skus[0], .5, 80); });
    act(() => { hook.result.current.setRowQtyText(hook.result.current.rows[0], "2,25"); hook.result.current.setRowQtyText(hook.result.current.rows[1], "0.50"); });
    act(() => hook.result.current.toggleRow(hook.result.current.rows[1]));
    return hook;
  }
  function start(picker: ProductPickerState) {
    const { handle } = picker.beginSavedCallCreation(); picker.setSavedCallCreation(handle, { command, phase: "dispatched" }); return handle;
  }

  function handedOff() {
    const hook = setup();
    act(() => {
      const handle = start(hook.result.current);
      hook.result.current.observeSavedCallCreation(created);
      hook.result.current.handoffSavedCallCreation(handle, created, price, [], created.receipt!.original_result);
      hook.result.current.finishSavedCallCreation(handle);
    });
    return hook;
  }

  it("distinguishes blocked saved-call from ordinary and binds the fresh post-link token", async () => {
    const unbound = setup();
    expect(unbound.result.current.savedCallItemBinding("501").kind).toBe("blocked"); unbound.unmount();
    const { result } = handedOff(), rows = result.current.rows;
    vi.spyOn(callCreationApi, "fetchCallCreationContext").mockResolvedValue(created);
    vi.spyOn(callCreationApi, "fetchCallCreatedDealIdentity").mockResolvedValue(savedTarget);
    const binding = await result.current.readSavedCallItemBinding("501", () => true);
    expect(binding).toMatchObject({ call_id: 42, call_token: created.call_token,
      creation_request_key: command.requestKey, creation_request_hash: command.requestHash, expected_principal: scope.principal });
    expect(binding!.call_token).not.toBe(scope.callToken);
    expect(result.current.rows).toBe(rows); expect(api.addDealItem).not.toHaveBeenCalled();
  });

  it.each(["relink", "client", "principal"])("holds a saved-call %s change without adopting new binding or losing raw rows", async fault => {
    const { result } = handedOff(), rows = result.current.rows;
    vi.spyOn(callCreationApi, "fetchCallCreationContext").mockResolvedValue({ ...created,
      ...(fault === "relink" ? { state: "link_changed", call: { ...created.call, deal_id: 502 } }
        : fault === "principal" ? { current_principal: "app_user:100" } : {}) });
    vi.spyOn(callCreationApi, "fetchCallCreatedDealIdentity").mockResolvedValue({ ...savedTarget,
      ...(fault === "client" ? { crm_client_id: 99 } : {}) });
    await expect(result.current.readSavedCallItemBinding("501", () => true)).rejects.toThrow();
    expect(result.current.rows).toBe(rows); expect(result.current.callDraft?.creation?.command).toBe(command);
    expect(api.addDealItem).not.toHaveBeenCalled();
  });

  it("rejects late saved-call binding after A-B-A even with the same phone and call identity", async () => {
    const { result, rerender } = handedOff(), rows = result.current.rows;
    let finish!: (value: CallCreationContext) => void;
    vi.spyOn(callCreationApi, "fetchCallCreationContext").mockReturnValue(new Promise(resolve => { finish = resolve; }));
    const pending = result.current.readSavedCallItemBinding("501", () => true);
    const rejected = expect(pending).rejects.toThrow("Контекст звонка изменился");
    rerender({ owner: "call:43", verified: binding({ ...scope, callId: 43 }) });
    rerender({ owner: "call:42", verified: binding(scope, 2) });
    await act(async () => finish(created)); await rejected;
    expect(result.current.rows.map(row => [row.rowKey, row.qtyText, row.picked])).toEqual(rows.map(row => [row.rowKey, row.qtyText, row.picked]));
  });

  it("stores late invoice success in A before a current B check and prevents a second A issue", () => {
    const { result, rerender } = handedOff();
    let attempt!: ReturnType<ProductPickerState["beginSavedCallInvoice"]>;
    act(() => { attempt = result.current.beginSavedCallInvoice("501", "on_order"); });
    const handle = attempt.handle!;
    act(() => result.current.markSavedCallInvoiceOpened(handle));
    expect(() => result.current.beginSavedCallInvoice("501", "stock")).toThrow("Выпуск уже открыт");
    rerender({ owner: "call:43", verified: binding({ ...scope, callId: 43 }) });
    const bRows = result.current.rows;
    act(() => { result.current.recordSavedCallInvoiceResult(handle, { ok: true, message: "Счёт A выпущен", renderUrl: "/original-A" }); result.current.finishSavedCallInvoice(handle); });
    expect(result.current.rows).toBe(bRows); expect(result.current.callDraft?.invoice).toBeUndefined();
    rerender({ owner: "call:42", verified: binding(scope, 2) });
    expect(result.current.callDraft?.invoice).toMatchObject({ phase: "issued", flight: null, mode: "on_order" });
    expect(result.current.beginSavedCallInvoice("501", "stock")).toEqual({ result: { ok: true, message: "Счёт A выпущен", renderUrl: "/original-A" } });
    expect(api.issueDocument).not.toHaveBeenCalled();
  });

  it("allows explicit same-target reopening after unconfirmed close without losing its mode or newer flight", () => {
    const { result } = handedOff(); let first!: ReturnType<ProductPickerState["beginSavedCallInvoice"]>;
    act(() => { first = result.current.beginSavedCallInvoice("501", "on_order"); });
    act(() => { result.current.markSavedCallInvoiceOpened(first.handle!); result.current.recordSavedCallInvoiceResult(first.handle!, { ok: false, message: "Выпуск не подтверждён" }); result.current.finishSavedCallInvoice(first.handle!); });
    expect(result.current.callDraft?.invoice?.phase).toBe("unconfirmed");
    let second!: ReturnType<ProductPickerState["beginSavedCallInvoice"]>;
    act(() => { second = result.current.beginSavedCallInvoice("501", "stock"); });
    expect(second.handle?.mode).toBe("on_order");
    act(() => result.current.finishSavedCallInvoice(first.handle!));
    expect(result.current.savedCallInvoiceCurrent(second.handle!)).toBe(true);
    expect(api.issueDocument).not.toHaveBeenCalled();
  });

  it("does not freeze stock mode on preflight failure before the existing invoice dialog was opened", () => {
    const { result } = handedOff(); let first!: ReturnType<ProductPickerState["beginSavedCallInvoice"]>;
    act(() => { first = result.current.beginSavedCallInvoice("501", "stock"); });
    act(() => { result.current.recordSavedCallInvoiceResult(first.handle!, { ok: false, message: "Подбор не завершён" }); result.current.finishSavedCallInvoice(first.handle!); });
    expect(result.current.callDraft?.invoice).toMatchObject({ phase: "not-opened", opened: false, flight: null });
    let second!: ReturnType<ProductPickerState["beginSavedCallInvoice"]>;
    act(() => { second = result.current.beginSavedCallInvoice("501", "on_order"); });
    expect(second.handle?.mode).toBe("on_order");
    expect(api.issueDocument).not.toHaveBeenCalled();
  });

  it("reserves a flight synchronously and rejects same-event invalid raw before creating an intent", () => {
    const { result } = setup();
    act(() => { result.current.setRowQtyText(result.current.rows[0], "1,"); expect(() => result.current.beginSavedCallCreation()).toThrow("Введите положительное количество"); });
    expect(result.current.callDraft?.creation).toBeUndefined();
    act(() => result.current.setRowQtyText(result.current.rows[0], "2,25"));
    let handle!: ReturnType<ProductPickerState["beginSavedCallCreation"]>["handle"];
    act(() => { handle = start(result.current); expect(() => result.current.beginSavedCallCreation()).toThrow("Создание уже проверяется"); });
    act(() => result.current.finishSavedCallCreation(handle));
    expect(result.current.callDraft?.creation?.flight).toBeNull();
  });

  it("keeps late A receipt in A while B rows and B flight remain untouched", () => {
    const { result, rerender } = setup(); const rowsA = result.current.rows;
    let a!: ReturnType<typeof start>; act(() => { a = start(result.current); }); const oldA = result.current;
    rerender({ owner: "call:43", verified: binding({ ...scope, callId: 43, callToken: "d".repeat(64) }, 2) });
    act(() => result.current.addSkuWithQty(skus[1], 3));
    let b!: ReturnType<typeof start>; act(() => { b = result.current.beginSavedCallCreation().handle; });
    const rowsB = result.current.rows, flightB = result.current.callDraft?.creation?.flight;
    act(() => { expect(oldA.observeSavedCallCreation(created)).toEqual(scope); oldA.finishSavedCallCreation(a); });
    expect(result.current.rows).toBe(rowsB); expect(result.current.callDraft?.creation?.flight).toBe(flightB);
    expect(result.current.callDraft?.creation?.result).toBeUndefined();
    rerender({ owner: "call:42", verified: binding(scope, 3) });
    expect(result.current.rows).toEqual(rowsA); expect(result.current.callDraft?.creation?.result?.receipt).toEqual(created.receipt);
    expect(result.current.callDraft?.creation?.flight).toBeNull();
    act(() => oldA.finishSavedCallCreation(b));
    expect(result.current.callDraft?.creation?.result?.receipt?.original_result.id).toBe(501);
  });

  it("hands off exact duplicate-SKU rows and manual intentions with prices and lots unconfirmed", async () => {
    const { result } = setup(), keys = result.current.rows.map(row => row.rowKey!);
    act(() => result.current.setCallOriginDrafts((): Record<string, CatalogPickerOriginDraft> => ({
      [keys[0]]: { status: "ready", legacyConfirmed: true, contextKey: "old", allocations: { "31": "2.25" } },
      [keys[1]]: { status: "ready", legacyConfirmed: true, contextKey: "old", allocations: { "32": "0.50" } },
    })));
    let handle!: ReturnType<typeof start>; act(() => { handle = start(result.current); result.current.observeSavedCallCreation(created); });
    act(() => expect(result.current.handoffSavedCallCreation(handle, created, price, [], created.receipt!.original_result)).toBe(501));
    expect(result.current.rows.map(row => [row.rowKey, row.qtyText, row.picked, row.catalogManaged])).toEqual([
      [keys[0], "2,25", true, true], [keys[1], "0.50", false, true],
    ]);
    expect(result.current.catalogDraft?.rows[keys[0]]).toMatchObject({ allocations: { "31": "2.25" }, priceConfirmed: false, originsConfirmed: false,
      originDraft: { status: "idle", legacyConfirmed: false } });
    expect(result.current.catalogDraft?.rows[keys[1]].allocations).toEqual({ "32": "0.50" });
    expect(result.current.catalogOwnerIsCurrent("501")).toBe(true); expect(result.current.catalogOwnerIsCurrent("42")).toBe(false);
    expect(result.current.orderTotal).toBeNull(); expect((await result.current.commitToDeal("501", "Synthetic")).ok).toBe(0);
    expect(api.addDealItem).not.toHaveBeenCalled(); expect(api.issueDocument).not.toHaveBeenCalled();
  });

  it("preserves success after an in-flight raw edit and requires a new explicit handoff flight", () => {
    const { result } = setup(); let first!: ReturnType<typeof start>;
    act(() => { first = start(result.current); });
    act(() => result.current.setRowQtyText(result.current.rows[0], "5.25"));
    act(() => { result.current.observeSavedCallCreation(created); result.current.setSavedCallCreation(first, { phase: "unknown", error: "late" }); });
    expect(result.current.callDraft?.creation?.phase).toBe("created");
    expect(() => result.current.handoffSavedCallCreation(first, created, price, [], created.receipt!.original_result)).toThrow("Подбор или связь");
    act(() => result.current.finishSavedCallCreation(first));
    let next!: ReturnType<ProductPickerState["beginSavedCallCreation"]>;
    act(() => { next = result.current.beginSavedCallCreation(); });
    expect(next.command).toBe(command); expect(result.current.savedCallCreationCurrent(next.handle)).toBe(true);
    act(() => result.current.finishSavedCallCreation(first));
    expect(result.current.savedCallCreationCurrent(next.handle)).toBe(true);
    act(() => result.current.handoffSavedCallCreation(next.handle, created, price, [], created.receipt!.original_result));
    expect(result.current.rows[0].qtyText).toBe("5.25"); expect(result.current.rows).toHaveLength(2);
  });

  it.each(["foreign-receipt", "relink", "existing-items", "corrupt-pending"])("holds handoff for %s without changing the basket or evidence", fault => {
    const { result, unmount } = setup(); let handle!: ReturnType<typeof start>;
    act(() => { handle = start(result.current); result.current.observeSavedCallCreation(created); });
    const rows = result.current.rows, pendingKey = "crm.catalog-origin-add-v1:501:handoff-test", before = sessionStorage.getItem(pendingKey);
    const resultContext = fault === "foreign-receipt" ? { ...created, receipt: { ...created.receipt!, request_hash: "b".repeat(64) } }
      : fault === "relink" ? { ...created, state: "link_changed" as const, call: { ...created.call, deal_id: 502 } } : created;
    try {
      if (fault === "corrupt-pending") sessionStorage.setItem(pendingKey, "unparseable-pending-evidence");
      const items: api.DealItemFull[] = fault === "existing-items" ? [{ id: 601, sku_id: skus[0].id, code: skus[0].code,
        title: skus[0].title, unit: "шт", qty: 1, unit_price: null, last_price: null, min_price: null }] : [];
      expect(() => result.current.handoffSavedCallCreation(handle, resultContext, price, items, created.receipt!.original_result)).toThrow();
      expect(result.current.rows).toBe(rows); expect(result.current.catalogDraft).toBeNull(); expect(result.current.callDraft?.targetScope).toBeUndefined();
      if (fault === "corrupt-pending") expect(sessionStorage.getItem(pendingKey)).toBe("unparseable-pending-evidence");
    } finally { unmount(); if (before === null) sessionStorage.removeItem(pendingKey); else sessionStorage.setItem(pendingKey, before); }
  });

  it("does not adopt a receipt after remount without this instance's live command", () => {
    const first = setup(); let handle!: ReturnType<typeof start>;
    act(() => { handle = start(first.result.current); first.result.current.setSavedCallCreation(handle, { phase: "unknown" }); first.result.current.finishSavedCallCreation(handle); });
    first.unmount(); const second = setup();
    act(() => expect(second.result.current.observeSavedCallCreation(created)).toBeNull());
    expect(second.result.current.callDraft?.targetScope).toBeUndefined(); expect(second.result.current.rows).toHaveLength(2);
  });

  it.each(["counterparty_id", "branch_id", "crm_client_id", "crm_contact_id", "owner_id"] as const)("refuses changed current %s despite the same Deal and price token", field => {
    const { result } = setup(); let handle!: ReturnType<typeof start>;
    act(() => { handle = start(result.current); result.current.observeSavedCallCreation(created); });
    const rows = result.current.rows;
    expect(() => result.current.handoffSavedCallCreation(handle, created, price, [],
      { ...created.receipt!.original_result, [field]: 99 })).toThrow("Клиент или владелец");
    expect(result.current.rows).toBe(rows); expect(result.current.catalogDraft).toBeNull();
    expect(result.current.callDraft?.creation?.result?.receipt).toEqual(created.receipt);
  });

  it.each(["invalid-raw", "unchecked"])("allows receipt read admission for %s while keeping handoff and ADD blocked", fault => {
    const { result } = setup(); let initial!: ReturnType<typeof start>;
    act(() => { initial = start(result.current); result.current.setSavedCallCreation(initial, { phase: "unknown" }); result.current.finishSavedCallCreation(initial); });
    act(() => { if (fault === "invalid-raw") result.current.setRowQtyText(result.current.rows[0], "1,"); else result.current.toggleRow(result.current.rows[0]); });
    const rows = result.current.rows; let lookup!: ReturnType<ProductPickerState["beginSavedCallCreation"]>;
    act(() => { lookup = result.current.beginSavedCallCreation(); });
    expect(lookup.command).toBe(command); expect(result.current.savedCallCreationCurrent(lookup.handle, false)).toBe(true);
    expect(result.current.savedCallCreationCurrent(lookup.handle)).toBe(false);
    act(() => result.current.observeSavedCallCreation(created));
    expect(result.current.callDraft?.creation?.result?.receipt).toEqual(created.receipt);
    expect(() => result.current.handoffSavedCallCreation(lookup.handle, created, price, [], created.receipt!.original_result)).toThrow("Подбор или связь");
    expect(result.current.rows).toBe(rows); expect(result.current.catalogDraft).toBeNull(); expect(api.addDealItem).not.toHaveBeenCalled();
  });
});
