import userEvent from "@testing-library/user-event";
type OwnershipAPI = typeof import("@/lib/deal-ownership-api");
let ownershipCommand: OwnershipAPI["ownershipCommand"], saveOwnership: OwnershipAPI["saveOwnership"];
import type { FrozenInvoiceIssuanceV3, InvoiceOwnerLease, InvoiceV2Journal } from "@/lib/invoice-issuance-api";
type InvoiceAPI = typeof import("@/lib/invoice-issuance-api");
let loadPending: InvoiceAPI["loadPending"];
let savePending: InvoiceAPI["savePending"];
let createInvoiceOwnerLease: InvoiceAPI["createInvoiceOwnerLease"];
let createInvoiceOwnerWitnessStore: InvoiceAPI["createInvoiceOwnerWitnessStore"];
let invalidateInvoiceOwnerLease: InvoiceAPI["invalidateInvoiceOwnerLease"];
let prepareOwnedInvoice: InvoiceAPI["prepareOwnedInvoice"];
let issueOwnedInvoice: InvoiceAPI["issueOwnedInvoice"];
let loadInvoiceV2Journal: InvoiceAPI["loadInvoiceV2Journal"];
let prepareInvoiceIssuanceV3FromPreview: InvoiceAPI["prepareInvoiceIssuanceV3FromPreview"];
import { configureCompany,fetchTestInstanceOrganization,render,resetCompany,waitForCompany } from "@/test/installation-company";
import { command,input,preview,response,result } from "@/test/invoice-issuance-fixtures";
import { act,cleanup,fireEvent,screen,waitFor,within } from "@testing-library/react";
import { afterEach,beforeEach,beforeEach as configureBeforeEach,describe,expect,it,vi } from "vitest";
type DialogModule = typeof import("./invoice-issuance-dialog");
let InvoiceIssuanceDialog: DialogModule["InvoiceIssuanceDialog"], openOwnedInvoiceIssuance: DialogModule["openOwnedInvoiceIssuance"];
vi.mock("@/lib/instance-organization", () => ({ fetchInstanceOrganization: () => fetchTestInstanceOrganization() }));

const items = [{ id: 11, sku_id: 44, code: "SKU", title: "Товар", unit: "шт", qty: 2, unit_price: null, last_price: null, min_price: null }];
function canonicalJson(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(",")}]`;
  if (value && typeof value === "object") {
    const row = value as Record<string, unknown>;
    return `{${Object.keys(row).sort().map(key => `${JSON.stringify(key)}:${canonicalJson(row[key])}`).join(",")}}`;
  }
  return JSON.stringify(value) ?? "null";
}
function foundReconciliation(id = 22) {
  const document = { ...result.document, id, amount: 660, reserve_mode: "stock", reserve_status: "reserved", original_state: "issued", version: 1 };
  const receipt = { status: "issued", organization_id: 7, document_version: 1, content_sha256: "e".repeat(64),
    reservation_digest: "f".repeat(64), replayed: false,
    document: { id, kind: "invoice", number: "ERP-INV-22", status: "issued", amount: 660,
      reserve_status: "reserved", reserve_mode: "stock", version: 1, original_state: "issued",
      content_sha256: "e".repeat(64), issued_at: "2026-09-10T10:00:00" } };
  return { state: "found", receipt, current_document: document };
}
async function originBoundInvoiceItem() {
  const snapshot = {
    schema_version: 1,
    organization_id: 7,
    installation_revision: 3,
    sku_id: 44,
    sku_code: "SKU",
    qty: "2.00",
    warehouses: [{
      warehouse_id: 10,
      warehouse: "W",
      warehouse_title: "Учебный склад W",
      qty: "2.00",
      origin_choices_digest: "d".repeat(64),
      origin_slices: [{ source_movement_id: 101, receipt_line_id: 201, qty: "2.00" }],
      metadata_rows: [{ source_movement_id: 101, receipt_line_id: 201, receipt_id: 301,
        receipt_number: "Учебное поступление 301", batch_ref: "Учебная партия A", qc_decided_at: null }],
    }],
  };
  const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(canonicalJson(snapshot)));
  const digest = [...new Uint8Array(bytes)].map(value => value.toString(16).padStart(2, "0")).join("");
  return {
    ...items[0],
    edit_token: "a".repeat(64),
    origin_selection: { state: "selected", selection_digest: digest, snapshot },
  };
}
function mockApi({ failIssue = false, fullStockResult = false, failLoad = false, free = "2.00" as string | null, empty = false, onOrder = false } = {}) {
  let lost = failIssue;
  const issued = onOrder ? { ...result, reservation_digest: null, document: { ...result.document, reserve_mode: "on_order", reserve_status: "unreserved" } }
    : failIssue || fullStockResult ? { ...result, document: { ...result.document, reserve_mode: "stock", reserve_status: "reserved" } } : result;
  const fetch = vi.fn(async (url: string, init?: RequestInit) => {
    if (failLoad) return response({}, 403);
    if (url.includes("/invoice-issuance/reconcile")) return response({ state: "not_observed", receipt: null, current_document: null });
    if (url.includes("document-register/organizations")) return response([{ id: 7, name: "Юрлицо", unp: "123" }]);
    if (url.endsWith("/items")) return response(empty ? [] : items);
    if (url.endsWith("/ownership-preview")) return response({ assigned: true, snapshot: { deal_id: Number(url.split("/")[6]), number: "D", counterparty: "Buyer", owner_id: null, documents: [] } });
    if (url.includes("/document-register?")) return response({ organization_id: 7, deal_id: Number(url.split("/")[6]), items: [], next_after_id: null,
      client_identity: { status: "confirmed", counterparty_id: 12, snapshot: { id: 12, name: "Buyer", unp: "123", revision: 1, is_active: true, merged_into_id: null } },
      coverage: { sales_documents: "available", settlements: "separate_chief_register", shipments: "unavailable", tn_ttn: "not_connected" }, shipment_documents: [] });
    if (url.endsWith("/invoice-preview")) {
      const body = JSON.parse(init!.body as string); const p = preview();
      if (body.fixed_payment_term) {
        p.fixed_payment_term = body.fixed_payment_term;
        p.payment_terms = `Полная оплата не позднее ${body.fixed_payment_term.due_on.split("-").reverse().join(".")}. Основание — ${body.fixed_payment_term.basis}.`;
      }
      p.document_id = body.document_id ?? null; p.deal_id = Number(url.split("/")[4]);
      p.availability.rows[0].free = free; if (free === null) { p.availability.rows[0].physical = null; p.availability.basis_by_warehouse.W = { version: null, cutoff: null }; }
      return response(body.reserve_mode === "on_order" ? { ...p, reserve_mode: "on_order", availability: null } : p);
    }
    if (init?.method === "POST") {
      if (lost) { lost = false; throw new TypeError("response lost"); }
      return response({ ...issued, replayed: failIssue });
    }
    return response([issued.document]);
  });
  vi.stubGlobal("fetch", fetch); return fetch;
}
async function fill(mode = "stock") {
  await waitForCompany();
  await screen.findByLabelText("Валюта");
  for (const [label, value] of [["Валюта", "BYN"], ["Дата счёта", "2026-09-10"], ["Действителен до", "2026-09-15"], ["Цена строки 11", "100.00"], ["Ставка строки 11", "0.00"], ["Основание цен и ставок", "Согласовано явно"]]) fireEvent.change(screen.getByLabelText(label), { target: { value } });
  await prepare();
  fireEvent.change(screen.getByLabelText("Режим выпуска"), { target: { value: mode } });
  fireEvent.click(screen.getByText("Получить предпросмотр"));
  await screen.findByText("Проверьте реквизиты и суммы");
}
async function prepare() {
  fireEvent.click(await screen.findByText("Проверить принадлежность"));
  fireEvent.click(await screen.findByText("Продолжить к счёту"));
}
function allocate() {
  fireEvent.change(screen.getByLabelText("Склад распределения 1"), { target: { value: "W" } });
  fireEvent.change(screen.getByLabelText("Основание полноты физического журнала"), { target: { value: "Проверен журнал" } });
  fireEvent.click(screen.getByRole("checkbox", { name: /^Подтверждаю / }));
}
// Each case starts a fresh browser tab. The production admission registry detects a missing
// previously observed journal, so resetting storage alone would simulate tampering across cases.
beforeEach(async () => {
  sessionStorage.clear(); vi.resetModules();
  ({ loadPending, savePending, createInvoiceOwnerLease, createInvoiceOwnerWitnessStore, invalidateInvoiceOwnerLease, prepareOwnedInvoice, issueOwnedInvoice, loadInvoiceV2Journal, prepareInvoiceIssuanceV3FromPreview } = await import("@/lib/invoice-issuance-api"));
  ({ ownershipCommand, saveOwnership } = await import("@/lib/deal-ownership-api"));
  ({ InvoiceIssuanceDialog, openOwnedInvoiceIssuance } = await import("./invoice-issuance-dialog"));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

describe("invoice dialog", () => {
  it("revalidates the optional payment deadline and keeps the issued term through lost-response recovery", async () => {
    const fetcher = mockApi({ onOrder: true, failIssue: true });
    render(<InvoiceIssuanceDialog dealId="1" initialMode="on_order" onClose={vi.fn()} />);
    await fill("on_order");
    const toggle = screen.getByLabelText("Указать дату полной оплаты");
    fireEvent.click(toggle);
    expect(screen.queryByText("Проверьте реквизиты и суммы")).toBeNull();
    const review = screen.getByText("Получить предпросмотр");
    fireEvent.click(review); expect(screen.getByLabelText("Оплатить до включительно")).toHaveFocus();
    fireEvent.change(screen.getByLabelText("Оплатить до включительно"), { target: { value: "2026-09-30" } });
    fireEvent.click(review); expect(screen.getByLabelText("Основание срока")).toHaveFocus();
    fireEvent.change(screen.getByLabelText("Основание срока"), { target: { value: " Договор № 12 " } });
    fireEvent.click(toggle); fireEvent.click(review);
    await screen.findByText("Проверьте реквизиты и суммы");
    fireEvent.click(toggle);
    expect(screen.getByLabelText("Основание срока")).toHaveValue(" Договор № 12 ");
    fireEvent.click(review);
    const text = "Полная оплата не позднее 30.09.2026. Основание — Договор № 12.";
    await screen.findByText(text); expect(screen.getByText("Счёт действителен до 15.09.2026 включительно.")).toBeVisible();
    fireEvent.click(screen.getByLabelText("Подтверждаю выпуск без резерва и проверенные данные счёта"));
    fireEvent.click(screen.getByText("Выпустить счёт под заказ"));
    await screen.findByText("Сохранён исходный запрос; результат требует подтверждения");
    expect(screen.getByText(text)).toBeVisible();
    const posted = fetcher.mock.calls.find(([url, init]) => url.endsWith("/documents") && init?.method === "POST");
    expect(JSON.parse(String(posted?.[1]?.body))).toMatchObject({ valid_until: "2026-09-15",
      fixed_payment_term: { due_on: "2026-09-30", basis: "Договор № 12" } });
    fireEvent.click(await screen.findByRole("button", { name: "Повторить исходный запрос" }));
    await screen.findByRole("link", { name: "Открыть оригинал" });
    const writes = fetcher.mock.calls.filter(([url, init]) => url.endsWith("/documents") && init?.method === "POST");
    expect(writes).toHaveLength(2);
    expect(writes[1][1]?.body).toBe(posted?.[1]?.body);
  });
  it("G03 mobile preview provides a named keyboard region without intercepting horizontal keys or breaking the focus trap", async () => {
    const fetcher = mockApi({ onOrder: true });
    render(<InvoiceIssuanceDialog dealId="1" initialMode="on_order" onClose={vi.fn()} />);
    await fill("on_order");
    const region = screen.getByRole("region", { name: "Строки и суммы счёта" });
    expect(region).toHaveAttribute("tabindex", "0");
    expect(region).toHaveAccessibleDescription("Если нужно, прокрутите таблицу по горизонтали.");
    expect(region).toContainElement(within(region).getByRole("table"));
    const before = fetcher.mock.calls.length;
    region.focus(); expect(region).toHaveFocus();
    expect(fireEvent.keyDown(region, { key: "ArrowRight" })).toBe(true); expect(region).toHaveFocus();
    const close = screen.getByRole("button", { name: "Закрыть" });
    const last = screen.getByRole("checkbox", { name: "Подтверждаю выпуск без резерва и проверенные данные счёта" });
    const issue = screen.getByRole("button", { name: "Выпустить счёт под заказ" });
    expect(close).toBeEnabled(); expect(last).toBeEnabled(); expect(last).not.toBeChecked(); expect(issue).toBeDisabled();
    expect(region.compareDocumentPosition(last) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(last.compareDocumentPosition(issue) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    last.focus(); fireEvent.keyDown(last, { key: "Tab" }); expect(close).toHaveFocus();
    fireEvent.keyDown(close, { key: "Tab", shiftKey: true }); expect(last).toHaveFocus();
    expect(fetcher.mock.calls).toHaveLength(before);
    expect(fetcher.mock.calls.some(([url]) => url.endsWith("/invoice-issuance"))).toBe(false);
  });

  it("warns before closing unsaved invoice input by button or Escape", async () => {
    const fetch = mockApi(), close = vi.fn(), confirm = vi.fn().mockReturnValue(false);
    vi.stubGlobal("confirm", confirm);
    render(<InvoiceIssuanceDialog dealId="1" onClose={close} />);
  await waitForCompany();
    fireEvent.change(await screen.findByLabelText("Валюта"), { target: { value: "BYN" } });
    fireEvent.click(screen.getByRole("button", { name: "Закрыть" }));
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    expect(confirm).toHaveBeenCalledTimes(2);
    expect(close).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Валюта")).toHaveValue("BYN");
    confirm.mockReturnValue(true);
    fireEvent.click(screen.getByRole("button", { name: "Закрыть" }));
    expect(close).toHaveBeenCalledWith(null);
    expect(fetch.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
  });
  it("uses the installation company and requires dates, price and VAT with no 20% default", async () => {
    mockApi(); render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
  await waitForCompany();
    expect(screen.queryByRole("combobox", { name: /Юрлицо|Организация|Компания ячеек|Юридическое лицо/ })).not.toBeInTheDocument();
    expect(await screen.findByLabelText("Ставка строки 11")).toHaveValue("");
    expect(screen.getByLabelText("Дата счёта")).toHaveValue("");
    expect(screen.getByText("Получить предпросмотр")).toBeDisabled();
  });
  it("shows 403 and does not report an empty deal", async () => {
    mockApi({ failLoad: true }); render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
  await waitForCompany();
    expect(await screen.findByRole("alert")).toHaveTextContent("403");
    expect(screen.queryByText(/В сделке нет товарных/)).toBeNull();
  });
  it("allows deal preparation before items while blocking preview and issue", async () => {
    const fetch = mockApi({ empty: true }); render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
  await waitForCompany();
    expect(await screen.findByText(/В сделке нет товарных/)).toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "Проверить принадлежность" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Получить предпросмотр" })).toBeNull();
    expect(fetch.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
  });
  it("renders exact parties and explicit known allocation then opens a saved original link", async () => {
    const fetch = mockApi(), close = vi.fn();
    const implementation = fetch.getMockImplementation()!;
    let releaseItems!: (value: ReturnType<typeof response>) => void;
    const heldItems = new Promise<ReturnType<typeof response>>((resolve) => { releaseItems = resolve; });
    fetch.mockImplementation((url, init) => url.endsWith("/items") ? heldItems : implementation(url, init));
    render(<InvoiceIssuanceDialog dealId="1" onClose={close} />);
    await waitForCompany();
    let fillingState = "pending";
    const filling = fill().then(() => { fillingState = "filled"; return null; }, (error: unknown) => { fillingState = "failed"; return error; });
    // The installation context is ready while the invoice item request is still held.
    await act(async () => {});
    try { expect(fillingState).toBe("pending"); }
    finally { await act(async () => { releaseItems(response(items)); }); }
    expect(await filling).toBeNull();
    expect(screen.getByText(/Продавец: Точный продавец/)).toBeInTheDocument();
    expect(screen.getByText(/Покупатель: Связанный покупатель/)).toBeInTheDocument();
    expect(screen.getByText("Выпустить счёт и зарезервировать")).toBeDisabled();
    allocate(); fireEvent.click(screen.getByText("Выпустить счёт и зарезервировать"));
    const link = await screen.findByRole("link", { name: "Открыть оригинал" });
    expect(link).toHaveAttribute("href", "/api/sales/documents/22/render");
    const body = JSON.parse(fetch.mock.calls.find(([url, init]) => url.endsWith("/documents") && init?.method === "POST")![1]!.body as string);
    expect(body.allocations).toEqual([{ line_no: 1, warehouse: "W", qty: "2.00" }]);
    expect(body.pricing[0].vat_rate).toBe("0.00");
    fireEvent.click(screen.getByText("Готово")); expect(close).toHaveBeenCalledWith(result);
  });
  it("prepared non-chief deal reaches invoice preview without chief-only GET or POST", async () => {
    const fetch = mockApi(), implementation = fetch.getMockImplementation()!;
    fetch.mockImplementation((url, init) => url.includes("ownership") || url.includes("client-binding") ? Promise.resolve(response({}, 403)) : implementation(url, init));
    render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
  await waitForCompany(); await fill();
    expect(screen.getByText("Проверьте реквизиты и суммы")).toBeInTheDocument();
    expect(fetch.mock.calls.some(([url]) => url.includes("ownership") || url.includes("client-binding"))).toBe(false);
  });
  it.each([null, "-1.00", "0.00"])("blocks unavailable observed stock %s", async free => {
    mockApi({ free }); render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
  await waitForCompany(); await fill();
    if (free === null) expect(screen.getByRole("option", { name: /свободно неизвестно/ })).toBeDisabled();
    else allocate();
    expect(screen.getByText("Выпустить счёт и зарезервировать")).toBeDisabled();
  });
  it("invalidates preview and confirmation when prices change", async () => {
    mockApi(); render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
  await waitForCompany(); await fill(); allocate();
    fireEvent.change(screen.getByLabelText("Цена строки 11"), { target: { value: "101.00" } });
    expect(screen.queryByText("Проверьте реквизиты и суммы")).toBeNull();
    expect(screen.queryByText("Выпустить счёт и зарезервировать")).toBeNull();
  });
  it("lost response freezes full command and retry does not preview again", async () => {
    const fetch = mockApi({ failIssue: true }); render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
  await waitForCompany(); await fill(); allocate();
    fireEvent.click(screen.getByText("Выпустить счёт и зарезервировать"));
    expect(await screen.findByRole("alert")).toHaveTextContent("Результат неизвестен");
    const pending = loadPending("1")!; expect(pending).not.toBeNull();
    expect(screen.queryByLabelText("Цена строки 11")).toBeNull();
    fireEvent.click(screen.getByText("Повторить исходный запрос"));
    await screen.findByText("Подтверждён результат исходного запроса.");
    const sends = fetch.mock.calls.filter(([url, init]) => url.endsWith("/documents") && init?.method === "POST");
    expect(sends).toHaveLength(2); expect(sends[0]).toEqual(sends[1]);
    expect(fetch.mock.calls.filter(([url]) => url.endsWith("/invoice-preview"))).toHaveLength(1);
    expect(loadPending("1")).toBeNull();
  });
  it("keeps an uncertain issued command when the dialog closes", async () => {
    mockApi({ failIssue: true });
    const close = vi.fn(), confirm = vi.fn().mockReturnValue(false);
    vi.stubGlobal("confirm", confirm);
    render(<InvoiceIssuanceDialog dealId="1" onClose={close} />);
  await waitForCompany();
    await fill(); allocate();
    fireEvent.click(screen.getByText("Выпустить счёт и зарезервировать"));
    await screen.findByText(/Результат неизвестен/);
    fireEvent.click(screen.getByRole("button", { name: "Закрыть" }));
    expect(close).toHaveBeenCalledWith(null);
    expect(confirm).not.toHaveBeenCalled();
    expect(loadPending("1")).not.toBeNull();
  });
  it("reopens saved command despite a different requested draft, preserving original endpoint", async () => {
    const pending = command(); savePending(pending);
    expect(() => saveOwnership(ownershipCommand("8", "1", { deal_id: 1, number: "D", counterparty: "Buyer", owner_id: null, documents: [] }, "Earlier ownership"))).toThrow();
    const fetch = mockApi({ fullStockResult: true }); render(<InvoiceIssuanceDialog dealId="1" documentId={99} onClose={vi.fn()} />);
  await waitForCompany();
    fireEvent.click(await screen.findByText("Повторить исходный запрос"));
    await screen.findByRole("link", { name: "Открыть оригинал" });
    expect(fetch.mock.calls.some(([url, init]) => url === pending.endpoint && init?.body === pending.body)).toBe(true);
    expect(fetch.mock.calls.some(([url]) => url.includes("/99/issue"))).toBe(false);
    expect(fetch.mock.calls.some(([url]) => url.includes("ownership") || url.includes("client-binding") || url.includes("/document-register?"))).toBe(false);
  });
  it("shows a catalog version reference in pending state without inventing a net price", async () => {
    const original = command();
    const selector = { item_id: 11, catalog_price_version_id: 31, catalog_price_digest: "d".repeat(64) };
    const saved = { ...original, command: { ...original.command, pricing: [selector] } };
    saved.body = JSON.stringify({ kind: "invoice", ...saved.command });
    savePending(saved);
    mockApi(); render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
    await waitForCompany();
    expect(await screen.findByText(/Позиция #11: сохранена ссылка на цену каталога, версия #31/)).toBeInTheDocument();
    expect(screen.queryByText(/Позиция #11: нетто/)).toBeNull();
    expect(screen.getByText(/Повтор использует тот же endpoint и полный состав запроса/)).toBeInTheDocument();
  });
  it("loads a saved catalog-bound item into invoice preview using only its version reference", async () => {
    const fetch = mockApi(), implementation = fetch.getMockImplementation()!;
    const digest = "d".repeat(64);
    const savedItem = {
      ...items[0],
      edit_token: "a".repeat(64),
      catalog_price: {
        version_id: 31, content_digest: digest, revision: 3, organization_id: 7, sku_id: 44,
        currency: "BYN", effective_from: "2026-08-01", selected_on: "2026-09-10", state: "active",
        gross_unit: "100.00", vat_rate: "20.00", vat_basis: "Включая НДС", source_evidence: "Учебная цена",
        algorithm: "gross_net_first_half_up_v1", net: "166.67", tax: "33.33", total: "200.00",
      },
    };
    const rawPreview = preview() as unknown as Record<string, unknown>;
    const { pricing: _fixturePricing, lines: rawLines, ...previewBase } = rawPreview;
    void _fixturePricing;
    const { price: _netUnitPrice, ...lineWithoutNet } = (rawLines as Record<string, unknown>[])[0];
    void _netUnitPrice;
    const catalogPreview = {
      ...previewBase,
      pricing_evidence: "Выбранная учебная версия каталога",
      price_mode: "catalog_gross_v1",
      amount: "200.00",
      lines: [{
        ...lineWithoutNet,
        sku_id: 44,
        gross_unit: "100.00",
        vat_rate: "20.00",
        vat_basis: "Включая НДС",
        catalog_price_version: {
          id: 31, content_digest: digest, revision: 3, organization_id: 7, sku_id: 44,
          currency: "BYN", effective_from: "2026-08-01", source_evidence: "Учебная цена",
        },
        algorithm: "gross_net_first_half_up_v1",
        net: "166.67",
        tax: "33.33",
        total: "200.00",
      }],
    };
    fetch.mockImplementation((url, init) => {
      if (url.endsWith("/items")) return Promise.resolve(response([savedItem]));
      if (url.endsWith("/invoice-preview")) return Promise.resolve(response(catalogPreview));
      return implementation(url, init);
    });
    render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
    await waitForCompany();
    expect(await screen.findByLabelText("Валюта")).toHaveValue("BYN");
    for (const [label, value] of [["Дата счёта", "2026-09-10"], ["Действителен до", "2026-09-15"], ["Основание цен и ставок", "Выбранная учебная версия каталога"]]) {
      fireEvent.change(screen.getByLabelText(label), { target: { value } });
    }
    await prepare();
    fireEvent.click(screen.getByText("Получить предпросмотр"));
    await screen.findByText("Проверьте реквизиты и суммы");

    const request = fetch.mock.calls.find(([url]) => url.endsWith("/invoice-preview"));
    expect(request).toBeDefined();
    const body = JSON.parse(request![1]!.body as string);
    expect(body.currency).toBe("BYN");
    expect(body.pricing).toEqual([{ item_id: 11, catalog_price_version_id: 31, catalog_price_digest: digest }]);
    expect(body.pricing[0]).not.toHaveProperty("unit_price_net");
    expect(screen.getByText("Всего: 200.00 BYN")).toBeInTheDocument();
    expect(fetch.mock.calls.some(([url, init]) => url.endsWith("/documents") && init?.method === "POST")).toBe(false);
  });
  it("carries saved lot sources from DealItem through stock preview into the frozen issue request", async () => {
    const saved = await originBoundInvoiceItem();
    const fetch = mockApi(), implementation = fetch.getMockImplementation()!;
    let issuedBody: Record<string, unknown> | null = null;
    fetch.mockImplementation((url, init) => {
      if (url.endsWith("/items")) return Promise.resolve(response([saved]));
      if (url.endsWith("/invoice-preview")) {
        const p = preview();
        p.lines = [{ ...p.lines[0], origin_selection_version: 1,
          origin_selection_digest: saved.origin_selection.selection_digest }];
        return Promise.resolve(response(p));
      }
      if (url.endsWith("/documents") && init?.method === "POST") {
        issuedBody = JSON.parse(init.body as string) as Record<string, unknown>;
      }
      return implementation(url, init);
    });
    render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
    await fill();
    expect(screen.getByText("Строка 1 · SKU · сохранённый склад W · 2.00")).toBeInTheDocument();
    expect(screen.getByText(/Поступление Учебное поступление 301 · партия Учебная партия A · количество 2.00/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Основание полноты физического журнала"), { target: { value: "Учебная сверка журнала" } });
    fireEvent.click(screen.getByRole("checkbox", { name: /^Подтверждаю / }));
    expect(screen.getByRole("button", { name: "Выпустить счёт и зарезервировать" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Выпустить счёт и зарезервировать" }));
    await screen.findByRole("link", { name: "Открыть оригинал" });
    expect(issuedBody?.allocations).toEqual([{
      line_no: 1,
      warehouse: "W",
      qty: "2.00",
      origin_slices: [{ source_movement_id: 101, receipt_line_id: 201, qty: "2.00" }],
    }]);
    expect(JSON.stringify(issuedBody)).not.toContain("receipt_id");
    expect(JSON.stringify(issuedBody)).not.toContain("receipt_number");
  });
  it("blocks preview for an unbound converted deal without hidden ownership or invoice writes", async () => {
    const fetch = mockApi(), implementation = fetch.getMockImplementation()!;
    fetch.mockImplementation((url, init) => url.includes("/document-register?") ? Promise.resolve(response({
      detail: { code: "deal_organization_pending", organization_id: 7, deal_id: 1 },
    }, 404)) : url.endsWith("/ownership-preview")
      ? Promise.resolve(response({ assigned: false, snapshot: { deal_id: 1, number: "CRM-LEAD-1", counterparty: "Buyer", owner_id: null, documents: [] } })) : implementation(url, init));
    render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
    await waitForCompany();
    await configureCompany("7");
    expect(await screen.findByText("Получить предпросмотр")).toBeDisabled();
    fireEvent.click(await screen.findByText("Проверить принадлежность"));
    await screen.findByRole("alert");
    fireEvent.click(screen.getByText("Подтвердить новую принадлежность"));
    await screen.findByLabelText("Основание принадлежности организации");
    expect(screen.getByText("Получить предпросмотр")).toBeDisabled();
    expect(fetch.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
    expect(screen.queryByText("Продолжить к счёту")).toBeNull();
  });
  it("discards late preview on context change", async () => {
    const fetch = mockApi(); let resolve!: (v: unknown) => void;
    const implementation = fetch.getMockImplementation()!;
    fetch.mockImplementation((url, init) => url.endsWith("/invoice-preview") ? new Promise(r => { resolve = r; }) as ReturnType<typeof implementation> : implementation(url, init));
    const view = render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
    await waitForCompany();
    await screen.findByLabelText("Валюта");
    for (const [label, value] of [["Валюта", "BYN"], ["Дата счёта", "2026-09-10"], ["Действителен до", "2026-09-15"], ["Цена строки 11", "100"], ["Ставка строки 11", "0"], ["Основание цен и ставок", "Согласовано явно"]]) fireEvent.change(screen.getByLabelText(label), { target: { value } });
    await prepare();
    fireEvent.click(screen.getByText("Получить предпросмотр"));
    await waitFor(() => expect(resolve).toBeDefined());
    view.rerender(<InvoiceIssuanceDialog dealId="2" onClose={vi.fn()} />);
    await act(async () => resolve(response(preview())));
    expect(screen.queryByText("Проверьте реквизиты и суммы")).toBeNull();
    expect(screen.queryByRole("combobox", { name: /Юрлицо|Организация|Компания ячеек|Юридическое лицо/ })).not.toBeInTheDocument();
  });
});


it("on-order reload retry preserves mode and sends no stock claim", async () => {
  const fetch = mockApi({ onOrder: true, failIssue: true, free: "0.00" });
  const first = render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
  await waitForCompany();
  await fill("on_order");
  expect(screen.queryByLabelText("Склад распределения 1")).toBeNull();
  expect(screen.queryByLabelText("Основание полноты физического журнала")).toBeNull();
  fireEvent.click(screen.getByRole("checkbox", { name: /^Подтверждаю / }));
  fireEvent.click(screen.getByText("Выпустить счёт под заказ"));
  await screen.findByText(/Результат неизвестен/);
  const original = loadPending("1")!;
  expect(original.command.reserve_mode).toBe("on_order");
  expect(original.command.allocations).toEqual([]);
  expect(original.command.journal_complete).toBeUndefined();
  expect(original.command.evidence).toBeUndefined();
  first.unmount();
  render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
  await waitForCompany();
  await screen.findByText("Под заказ — без резерва");
  fireEvent.click(screen.getByText(/Повторить исходный запрос/));
  await screen.findByRole("link", { name: "Открыть оригинал" });
  expect(screen.getByText(/выпущен; под заказ — товар не зарезервирован/)).toBeInTheDocument();
  const writes = fetch.mock.calls.filter(([url, init]) => url.endsWith("/documents") && init?.method === "POST");
  expect(writes).toHaveLength(2);
  expect(writes[0][1]!.body).toBe(writes[1][1]!.body);
});

configureBeforeEach(() => resetCompany(7));


function mixedRows(catalogFirst = false) {
  const catalogId = catalogFirst ? 11 : 12, netId = catalogFirst ? 12 : 11;
  const catalog_price = { version_id: 31, content_digest: "d".repeat(64), revision: 3,
    organization_id: 7, sku_id: 44, currency: "BYN", effective_from: "2026-08-01", selected_on: "2026-08-15",
    state: "active", gross_unit: "100.00", vat_rate: "20.00", vat_basis: "Согласовано", source_evidence: "Каталог",
    algorithm: "gross_net_first_half_up_v1", net: "250.00", tax: "50.00", total: "300.00" };
  const net = { ...items[0], id: netId, sku_id: 45, code: "NET", qty: 3 };
  const catalog = { ...items[0], id: catalogId, code: "CAT", qty: 3, edit_token: "a".repeat(64), catalog_price };
  return { netId, catalogId, rows: catalogFirst ? [catalog, net] : [net, catalog] };
}

it.each(["mismatched currencies", "another organization", "existing draft"])("leaves currency open with %s", async (caseName) => {
  const [catalog] = mixedRows(true).rows;
  const rows = caseName === "mismatched currencies"
    ? [catalog, { ...catalog, id: 12, catalog_price: { ...catalog.catalog_price!, currency: "USD" } }]
    : caseName === "another organization"
      ? [{ ...catalog, catalog_price: { ...catalog.catalog_price!, organization_id: 8 } }]
      : [catalog];
  const fetch = mockApi(), original = fetch.getMockImplementation()!;
  fetch.mockImplementation((url, init) => url.endsWith("/items") ? Promise.resolve(response(rows)) : original(url, init));
  render(<InvoiceIssuanceDialog dealId="1" documentId={caseName === "existing draft" ? 22 : undefined} onClose={vi.fn()} />);
  await waitForCompany();
  expect(await screen.findByLabelText("Валюта")).toHaveValue("");
});

function mockMixedApi(catalogFirst = false, loseFirst = false) {
  const fixture = mixedRows(catalogFirst), fetch = mockApi(), original = fetch.getMockImplementation()!;
  let lost = loseFirst;
  let issued = { ...result, document: { ...result.document, amount: 660 } };
  fetch.mockImplementation(async (url, init) => {
    if (url.includes("/invoice-issuance/reconcile")) return response({ state: "not_observed", receipt: null, current_document: null });
    if (url.endsWith("/items")) return response(fixture.rows);
    if (url.endsWith("/invoice-preview")) {
      const body = JSON.parse(init!.body as string), p = preview();
      const net = { ...p.lines[0], item_id: fixture.netId, sku_code: "NET", qty: "3.00",
        price: "100.00", vat_rate: "20.00", net: "300.00", tax: "60.00", total: "360.00" };
      const catalog = { line_no: 1, item_id: fixture.catalogId, sku_id: 44, sku_code: "CAT", name: "Каталог", unit: "шт",
        qty: "3.00", gross_unit: "100.00", vat_rate: "20.00", vat_basis: "Согласовано",
        algorithm: "gross_net_first_half_up_v1", catalog_price_selected_on: "2026-08-15",
        catalog_price_version: { id: 31, content_digest: "d".repeat(64), revision: 3, organization_id: 7,
          sku_id: 44, currency: "BYN", effective_from: "2026-08-01", source_evidence: "Каталог" },
        net: "250.00", tax: "50.00", total: "300.00", currency: "BYN" };
      return response({ ...p, ...body, price_mode: "mixed_v1", amount: "660.00",
        lines: (catalogFirst ? [catalog, net] : [net, catalog]).map((line, index) => ({ ...line, line_no: index + 1 })),
        availability: body.reserve_mode === "on_order" ? null : { ...p.availability,
          rows: ["NET", "CAT"].map(sku_code => ({ sku_code, warehouse: "W", physical: "10.00", reserved: "0.00", free: "10.00" })) },
      });
    }
    if ((url.endsWith("/documents") || url.endsWith("/issue")) && init?.method === "POST") {
      const body = JSON.parse(init.body as string);
      issued = { ...result, document: { ...result.document, amount: 660,
        reserve_mode: body.reserve_mode ?? "stock", reserve_status: body.reserve_mode === "on_order" ? "unreserved" : "reserved" },
        ...(body.reserve_mode === "on_order" ? { reservation_digest: null } : {}) };
      if (lost) { lost = false; throw new TypeError("response lost"); }
      return response({ ...issued, replayed: loseFirst });
    }
    if (url.endsWith("/documents")) return response([issued.document]);
    return original(url, init);
  });
  return { ...fixture, fetch };
}
async function fillMixed(netId: number, mode: string) {
  await waitForCompany();
  await screen.findByLabelText("Валюта");
  expect(screen.getByLabelText("Валюта")).toHaveValue("");
  expect(screen.getByLabelText("Дата счёта")).toHaveValue("");
  for (const [label, value] of [["Валюта", "BYN"], ["Дата счёта", "2026-09-10"], ["Действителен до", "2026-09-15"],
    [`Цена строки ${netId}`, "100.00"], [`Ставка строки ${netId}`, "20.00"], ["Основание цен и ставок", "Согласовано явно"]]) {
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  }
  await prepare();
  fireEvent.change(screen.getByLabelText("Режим выпуска"), { target: { value: mode } });
  fireEvent.click(screen.getByText("Получить предпросмотр"));
  await screen.findByText("Всего: 660.00 BYN");
  if (mode === "stock") {
    for (const line of [1, 2]) fireEvent.change(screen.getByLabelText(`Склад распределения ${line}`), { target: { value: "W" } });
    fireEvent.change(screen.getByLabelText("Основание полноты физического журнала"), { target: { value: "Проверен журнал" } });
  }
  fireEvent.click(screen.getByRole("checkbox", { name: /^Подтверждаю / }));
}

describe("mixed invoice dialog", () => {
  it.each([[false, "stock"], [true, "stock"], [false, "on_order"], [true, "on_order"]] as const)(
    "keeps saved rows and readonly catalog fields, catalog first=%s mode=%s", async (catalogFirst, mode) => {
      const { netId, catalogId, fetch } = mockMixedApi(catalogFirst);
      render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
      await screen.findByLabelText(`Цена строки ${catalogId}`);
      expect(screen.getByLabelText(`Цена строки ${catalogId}`)).toHaveAttribute("readonly");
      expect(screen.getByLabelText(`Цена строки ${catalogId}`)).toHaveValue("100.00");
      expect(screen.getByLabelText(`Ставка строки ${catalogId}`)).toHaveAttribute("readonly");
      expect(screen.getByLabelText(`Цена строки ${netId}`)).not.toHaveAttribute("readonly");
      await fillMixed(netId, mode);
      fireEvent.click(screen.getByText(mode === "stock" ? "Выпустить счёт и зарезервировать" : "Выпустить счёт под заказ"));
      await screen.findByRole("link", { name: "Открыть оригинал" });
      const write = fetch.mock.calls.find(([url, init]) => url.endsWith("/documents") && init?.method === "POST")!;
      const body = JSON.parse(write[1]!.body as string);
      expect(body.pricing).toHaveLength(2);
      expect(body.pricing.find((row: { item_id: number }) => row.item_id === catalogId)).toEqual(
        { item_id: catalogId, catalog_price_version_id: 31, catalog_price_digest: "d".repeat(64) });
      expect(body.pricing.find((row: { item_id: number }) => row.item_id === netId)).toEqual(
        { item_id: netId, unit_price_net: "100.00", vat_rate: "20.00" });
      expect(body.document_date).toBe("2026-09-10");
    });
  it("prioritizes the unknown mixed command over failed item GET and changed bindings", async () => {
    const { netId, fetch } = mockMixedApi(false, true);
    const first = render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
    await fillMixed(netId, "stock");
    fireEvent.click(screen.getByText("Выпустить счёт и зарезервировать"));
    await screen.findByText(/Результат неизвестен/);
    const pending = loadPending("1")!;
    first.unmount();
    const original = fetch.getMockImplementation()!;
    fetch.mockImplementation((url, init) => url.endsWith("/items") ? Promise.resolve(response({}, 403)) : original(url, init));
    fetch.mockClear();
    render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
    await screen.findByText("Сохранён исходный запрос; результат требует подтверждения");
    expect(fetch.mock.calls.some(([url]) => url.endsWith("/items"))).toBe(false);
    fireEvent.click(screen.getByText("Повторить исходный запрос"));
    await screen.findByRole("link", { name: "Открыть оригинал" });
    const write = fetch.mock.calls.find(([url, init]) => url === pending.endpoint && init?.method === "POST")!;
    expect(write[1]!.body).toBe(pending.body);
    expect(fetch.mock.calls.some(([url]) => url.endsWith("/invoice-preview"))).toBe(false);
  });
  it("retains the exact pending command after HTTP 408 until explicitly retried", async () => {
    const { netId, fetch } = mockMixedApi();
    const original = fetch.getMockImplementation()!;
    let timedOut = false;
    fetch.mockImplementation((url, init) => {
      if (!timedOut && url.endsWith("/documents") && init?.method === "POST") {
        timedOut = true;
        return Promise.resolve(response({ detail: "Request Timeout" }, 408));
      }
      return original(url, init);
    });
    render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
    await fillMixed(netId, "stock");
    fireEvent.click(screen.getByText("Выпустить счёт и зарезервировать"));
    await screen.findByText(/408: Время ожидания истекло/);
    const pending = loadPending("1")!;
    expect(pending).not.toBeNull();
    expect(screen.getByText("Повторить исходный запрос")).toBeInTheDocument();
    fireEvent.click(screen.getByText("Повторить исходный запрос"));
    await screen.findByRole("link", { name: "Открыть оригинал" });
    const writes = fetch.mock.calls.filter(([url, init]) => url === pending.endpoint && init?.method === "POST");
    expect(writes).toHaveLength(2);
    expect(writes[0][1]?.body).toBe(pending.body);
    expect(writes[1][1]?.body).toBe(pending.body);
    expect(JSON.parse(writes[1][1]!.body as string).request_key).toBe(pending.command.request_key);
  });
  it("ignores a late catalog item response from the prior deal", async () => {
    const fetch = mockApi(), original = fetch.getMockImplementation()!;
    let resolve!: (value: ReturnType<typeof response>) => void;
    fetch.mockImplementation((url, init) => {
      if (url === "/api/sales/deals/1/items") return new Promise(done => { resolve = done; });
      if (url === "/api/sales/deals/2/items") return Promise.resolve(response([{ ...items[0], id: 21 }]));
      return original(url, init);
    });
    const view = render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
    await waitFor(() => expect(resolve).toBeDefined());
    view.rerender(<InvoiceIssuanceDialog dealId="2" onClose={vi.fn()} />);
    await screen.findByLabelText("Цена строки 21");
    await act(async () => resolve(response(mixedRows().rows)));
    expect(screen.queryByLabelText("Цена строки 12")).toBeNull();
    expect(screen.getByLabelText("Цена строки 21")).toBeInTheDocument();
  });
  it("reports malformed saved catalog data rather than an empty deal", async () => {
    const fetch = mockApi(), original = fetch.getMockImplementation()!;
    fetch.mockImplementation((url, init) => url.endsWith("/items")
      ? Promise.resolve(response([{ ...items[0], catalog_price: null }])) : original(url, init));
    render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
    await screen.findByRole("alert");
    expect(screen.queryByText(/В сделке нет товарных строк/)).toBeNull();
    expect(screen.queryByText("Получить предпросмотр")).toBeNull();
  });
});


it("retains an unknown mixed command across installation-context changes", async () => {
  const { netId, fetch } = mockMixedApi(false, true);
  render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
  await fillMixed(netId, "stock");
  fireEvent.click(screen.getByText("Выпустить счёт и зарезервировать"));
  await screen.findByText(/Результат неизвестен/);
  const pending = loadPending("1")!;
  await configureCompany("8");
  expect(await screen.findByRole("alert")).toHaveTextContent("Нет доступа к юрлицу сохранённого запроса");
  expect(screen.queryByText("Повторить исходный запрос")).toBeNull();
  expect(loadPending("1")).toEqual(pending);
  expect(fetch.mock.calls.filter(([url, init]) => url === pending.endpoint && init?.method === "POST")).toHaveLength(1);
  await configureCompany("7");
  await screen.findByText("Сохранён исходный запрос; результат требует подтверждения");
  fireEvent.click(screen.getByText("Повторить исходный запрос"));
  await screen.findByRole("link", { name: "Открыть оригинал" });
  const writes = fetch.mock.calls.filter(([url, init]) => url === pending.endpoint && init?.method === "POST");
  expect(writes).toHaveLength(2);
  expect(writes[0][1]?.body).toBe(writes[1][1]?.body);
});

it.each([["create", undefined], ["draft", 22]] as const)("uses the existing pending card to confirm a found %s invoice", async (_source, documentId) => {
  const { netId, fetch } = mockMixedApi(false, true);
  render(<InvoiceIssuanceDialog dealId="1" {...(documentId ? { documentId } : {})} onClose={vi.fn()} />);
  await fillMixed(netId, "stock");
  fireEvent.click(screen.getByText("Выпустить счёт и зарезервировать"));
  await screen.findByText(/Результат неизвестен/);
  const pending = loadPending("1")!;
  const original = fetch.getMockImplementation()!;
  fetch.mockImplementation(async (url, init) => {
    if (url.includes("/invoice-issuance/reconcile")) return response(foundReconciliation(22));
    if (url === "/api/sales/deals/1/documents" && (init?.method ?? "GET") === "GET") return response([foundReconciliation(22).current_document]);
    return original(url, init);
  });
  fireEvent.click(screen.getByText("Повторить исходный запрос"));
  await screen.findByRole("link", { name: "Открыть оригинал" });
  expect(screen.getByText("Подтверждён результат исходного запроса.")).toBeInTheDocument();
  expect(fetch.mock.calls.filter(([url, init]) => url === pending.endpoint && init?.method === "POST")).toHaveLength(1);
  expect(loadPending("1")).toBeNull();
});

it("replays the same draft command after not_observed", async () => {
  const fetch = mockApi({ failIssue: true });
  render(<InvoiceIssuanceDialog dealId="1" documentId={22} onClose={vi.fn()} />);
  await fill("stock"); allocate();
  fireEvent.click(screen.getByText("Выпустить счёт и зарезервировать"));
  await screen.findByText(/Результат неизвестен/);
  const pending = loadPending("1")!;
  expect(pending.documentId).toBe(22);
  fireEvent.click(screen.getByText("Повторить исходный запрос"));
  await screen.findByRole("link", { name: "Открыть оригинал" });
  const writes = fetch.mock.calls.filter(([url, init]) => url === pending.endpoint && init?.method === "POST");
  expect(writes).toHaveLength(2);
  expect(writes[0][1]?.body).toBe(pending.body);
  expect(writes[1][1]?.body).toBe(pending.body);
  expect(fetch.mock.calls.filter(([url]) => String(url).includes("/invoice-issuance/reconcile"))).toHaveLength(1);
});

it("does not replay after reconciliation is denied", async () => {
  const { netId, fetch } = mockMixedApi(false, true);
  render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
  await fillMixed(netId, "stock");
  fireEvent.click(screen.getByText("Выпустить счёт и зарезервировать"));
  await screen.findByText(/Результат неизвестен/);
  const pending = loadPending("1")!;
  const original = fetch.getMockImplementation()!;
  fetch.mockImplementation((url, init) => url.includes("/invoice-issuance/reconcile")
    ? Promise.resolve(response({ detail: "Нет доступа" }, 403)) : original(url, init));
  fireEvent.click(screen.getByText("Повторить исходный запрос"));
  await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("403"));
  expect(fetch.mock.calls.filter(([url, init]) => url === pending.endpoint && init?.method === "POST")).toHaveLength(1);
  expect(loadPending("1")).toEqual(pending);
});

it("does not replay if pending storage changes while reconciliation is waiting", async () => {
  const { netId, fetch } = mockMixedApi(false, true);
  render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
  await fillMixed(netId, "stock");
  fireEvent.click(screen.getByText("Выпустить счёт и зарезервировать"));
  await screen.findByText(/Результат неизвестен/);
  const pending = loadPending("1")!;
  const original = fetch.getMockImplementation()!;
  let finish!: (value: ReturnType<typeof response>) => void;
  fetch.mockImplementation((url, init) => url.includes("/invoice-issuance/reconcile")
    ? new Promise(resolve => { finish = resolve; }) : original(url, init));
  fireEvent.click(screen.getByText("Повторить исходный запрос"));
  await waitFor(() => expect(finish).toBeDefined());
  const changed = JSON.stringify({ ...pending, body: "changed" });
  sessionStorage.setItem("erp-invoice-pending-v1:1", changed);
  await act(async () => finish(response({ state: "not_observed", receipt: null, current_document: null })));
  await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("изменился во время сверки"));
  expect(fetch.mock.calls.filter(([url, init]) => url === pending.endpoint && init?.method === "POST")).toHaveLength(1);
  expect(sessionStorage.getItem("erp-invoice-pending-v1:1")).toBe(changed);
});

it("cancels a delayed not_observed replay when the dialog scope unmounts", async () => {
  const { netId, fetch } = mockMixedApi(false, true);
  const view = render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
  await fillMixed(netId, "stock");
  fireEvent.click(screen.getByText("Выпустить счёт и зарезервировать"));
  await screen.findByText(/Результат неизвестен/);
  const pending = loadPending("1")!;
  const original = fetch.getMockImplementation()!;
  let finish!: (value: ReturnType<typeof response>) => void;
  fetch.mockImplementation((url, init) => url.includes("/invoice-issuance/reconcile")
    ? new Promise(resolve => { finish = resolve; }) : original(url, init));
  fireEvent.click(screen.getByText("Повторить исходный запрос"));
  await waitFor(() => expect(finish).toBeDefined());
  view.unmount();
  await act(async () => finish(response({ state: "not_observed", receipt: null, current_document: null })));
  expect(fetch.mock.calls.filter(([url, init]) => url === pending.endpoint && init?.method === "POST")).toHaveLength(1);
  expect(loadPending("1")).toEqual(pending);
});

it("does not replay a delayed not_observed result after the selected company changes", async () => {
  const { netId, fetch } = mockMixedApi(false, true);
  render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
  await fillMixed(netId, "stock");
  fireEvent.click(screen.getByText("Выпустить счёт и зарезервировать"));
  await screen.findByText(/Результат неизвестен/);
  const pending = loadPending("1")!;
  const original = fetch.getMockImplementation()!;
  let finish!: (value: ReturnType<typeof response>) => void;
  fetch.mockImplementation((url, init) => url.includes("/invoice-issuance/reconcile")
    ? new Promise(resolve => { finish = resolve; }) : original(url, init));
  fireEvent.click(screen.getByText("Повторить исходный запрос"));
  await waitFor(() => expect(finish).toBeDefined());
  await configureCompany("8");
  await screen.findByRole("alert");
  await act(async () => finish(response({ state: "not_observed", receipt: null, current_document: null })));
  expect(fetch.mock.calls.filter(([url, init]) => url === pending.endpoint && init?.method === "POST")).toHaveLength(1);
  expect(loadPending("1")).toEqual(pending);
});

it("guards a double click with one reconciliation and one exact replay", async () => {
  const { netId, fetch } = mockMixedApi(false, true);
  render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
  await fillMixed(netId, "stock");
  fireEvent.click(screen.getByText("Выпустить счёт и зарезервировать"));
  await screen.findByText(/Результат неизвестен/);
  const pending = loadPending("1")!;
  const original = fetch.getMockImplementation()!;
  let finish!: (value: ReturnType<typeof response>) => void;
  fetch.mockImplementation((url, init) => url.includes("/invoice-issuance/reconcile")
    ? new Promise(resolve => { finish = resolve; }) : original(url, init));
  const retryButton = screen.getByText("Повторить исходный запрос");
  act(() => { fireEvent.click(retryButton); fireEvent.click(retryButton); });
  await waitFor(() => expect(finish).toBeDefined());
  expect(fetch.mock.calls.filter(([url]) => String(url).includes("/invoice-issuance/reconcile"))).toHaveLength(1);
  await act(async () => finish(response({ state: "not_observed", receipt: null, current_document: null })));
  await screen.findByRole("link", { name: "Открыть оригинал" });
  expect(fetch.mock.calls.filter(([url, init]) => url === pending.endpoint && init?.method === "POST")).toHaveLength(2);
});

it("shows confirmed result and blocks release when exact pending cleanup fails", async () => {
  const { netId, fetch } = mockMixedApi(false, true);
  render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
  await fillMixed(netId, "stock");
  fireEvent.click(screen.getByText("Выпустить счёт и зарезервировать"));
  await screen.findByText(/Результат неизвестен/);
  const pending = loadPending("1")!;
  const original = fetch.getMockImplementation()!;
  fetch.mockImplementation(async (url, init) => {
    if (url.includes("/invoice-issuance/reconcile")) return response(foundReconciliation(22));
    if (url === "/api/sales/deals/1/documents" && (init?.method ?? "GET") === "GET") return response([foundReconciliation(22).current_document]);
    return original(url, init);
  });
  const storageKey = "erp-invoice-pending-v1:1";
  const storagePrototype = Object.getPrototypeOf(sessionStorage) as Storage;
  const originalRemove = storagePrototype.removeItem;
  const removeSpy = vi.spyOn(storagePrototype, "removeItem").mockImplementation(function (key: string) {
    if (key === storageKey) throw new Error("storage unavailable");
    return originalRemove.call(sessionStorage, key);
  });
  fireEvent.click(screen.getByText("Повторить исходный запрос"));
  await screen.findByRole("link", { name: "Открыть оригинал" });
  expect(screen.getByRole("alert")).toHaveTextContent("подтверждён");
  expect(screen.queryByText("Повторить исходный запрос")).toBeNull();
  expect(removeSpy).toHaveBeenCalledWith(storageKey);
  expect(sessionStorage.getItem(storageKey)).toBe(JSON.stringify(pending));
  expect(loadPending("1")).toEqual(pending);
  expect(fetch.mock.calls.filter(([url, init]) => url === pending.endpoint && init?.method === "POST")).toHaveLength(1);
});

it("ignores late mixed issuance success after switching deals and keeps its saved command", async () => {
  const { netId, fetch } = mockMixedApi();
  const original = fetch.getMockImplementation()!;
  let resolve!: (value: ReturnType<typeof response>) => void;
  let finish!: () => ReturnType<typeof original>;
  fetch.mockImplementation((url, init) => {
    if (url === "/api/sales/deals/1/documents" && init?.method === "POST") {
      finish = () => original(url, init);
      return new Promise(done => { resolve = done; });
    }
    return original(url, init);
  });
  const view = render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />);
  await fillMixed(netId, "stock");
  fireEvent.click(screen.getByText("Выпустить счёт и зарезервировать"));
  await waitFor(() => expect(resolve).toBeDefined());
  const saved = sessionStorage.getItem("erp-invoice-pending-v1:1");
  expect(saved).not.toBeNull();
  const pending = JSON.parse(saved!);
  expect(() => loadPending("1")).toThrow(/уже выполняется/);
  view.rerender(<InvoiceIssuanceDialog dealId="2" onClose={vi.fn()} />);
  await screen.findByText("Выпуск счёта · сделка #2");
  await act(async () => resolve(await finish()));
  expect(screen.queryByRole("link", { name: "Открыть оригинал" })).toBeNull();
  expect(loadPending("1")).toEqual(pending);
  expect(loadPending("2")).toBeNull();
});


function dialogOwner(store = createInvoiceOwnerWitnessStore(), dealId = 1) {
  return createInvoiceOwnerLease({ version: 2, current_principal: "app_user:71", organization_id: 7, installation_revision: 3,
    deal_id: dealId, deal_identity: { id: dealId, crm_client_id: null, crm_contact_id: null, counterparty_id: 9, branch_id: null, owner_id: 8 },
    as_of: "2026-11-09", edit_token: "a".repeat(64), catalog_price_currency: null, organization_default_currency: "BYN",
    organization_default_revision: 2, currency: "BYN", currency_source: "organization", currency_active: true, available_currencies: [] }, () => true, store);
}
function dialogV2Response(value: unknown, status = 200) { return new Response(JSON.stringify(value), { status, headers: { "cache-control": "private, no-store", "content-type": "application/json" } }); }
function dialogEnvelope(lease: InvoiceOwnerLease, entry: InvoiceV2Journal) {
  return { version: 2, context: { current_principal: lease.context.expected_principal, organization_id: 7, installation_revision: 3, deal_identity: lease.context.expected_deal_identity },
    request_key: JSON.parse(entry.request.body).command.request_key, request_hash: entry.request.requestHash };
}
function dialogReceipt() {
  const found = foundReconciliation();
  found.receipt.document.amount = 200; found.current_document.amount = 200; return found;
}
const v2Roots: Array<{ owner: InvoiceOwnerLease; promise: ReturnType<typeof openOwnedInvoiceIssuance> }> = [];
function openV2Root(owner: InvoiceOwnerLease) { const promise = openOwnedInvoiceIssuance(owner); v2Roots.push({ owner, promise }); return promise; }
async function preparedV2(owner: InvoiceOwnerLease) {
  return prepareOwnedInvoice(owner, undefined, input, preview(), [{ line_no: 1, warehouse: "W", qty: "2.00" }], "Проверен журнал", [{ id: 11, sku_id: 44, sku_code: "SKU", name: "Товар", qty: 2 }]);
}
async function preparedV3Dialog(owner: InvoiceOwnerLease, documentId = 22) {
  return prepareInvoiceIssuanceV3FromPreview(owner, documentId, { ...input, reserve_mode: "stock" },
    { ...preview(), deal_id: owner.context.expected_deal_identity.id, document_id: documentId },
    [{ line_no: 1, warehouse: "W", qty: "2.00" }], "Проверен журнал",
    [{ id: 11, sku_id: 44, sku_code: "SKU", name: "Товар", qty: 2 }], null);
}
describe("G03 actual owned invoice root recovery", () => {
  afterEach(async () => {
    vi.stubGlobal("confirm", () => true);
    for (const handle of v2Roots.splice(0)) {
      await act(async () => { invalidateInvoiceOwnerLease(handle.owner); });
      const close = screen.queryByRole("button", { name: "Закрыть" });
      if (close) await act(async () => { fireEvent.click(close); await handle.promise; });
    }
  });
  it("returns an actionable result for a saved V3 request without reissuing on close", async () => {
    const owner = dialogOwner();
    const entry = await preparedV3Dialog(owner);
    const key = "erp-invoice-owned-v3:1:22";
    const before = sessionStorage.getItem(key);
    expect(before).not.toBeNull();

    let opened!: ReturnType<typeof openOwnedInvoiceIssuance>;
    await act(async () => { opened = openOwnedInvoiceIssuance(owner, 22); v2Roots.push({ owner, promise: opened }); });
    await screen.findByRole("button", { name: "Выпустить подготовленный счёт" });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Закрыть" }));
      expect(await opened).toEqual({ kind: "pending_issuance" });
    });
    expect(entry.phase).toBe("prepared");
    expect(sessionStorage.getItem(key)).toBe(before);
  });
  it("G04 owned fresh stock UI issues the exact saved GROSS price and origin slices through V3 only", async () => {
    const owner = dialogOwner(), uuid = vi.spyOn(crypto, "randomUUID");
    const savedOrigin = await originBoundInvoiceItem(), catalogDigest = "c".repeat(64);
    const savedItem = { ...savedOrigin, catalog_price: {
      version_id: 31, content_digest: catalogDigest, revision: 3, organization_id: 7, sku_id: 44,
      currency: "BYN", effective_from: "2026-08-01", selected_on: "2026-09-10", state: "active",
      gross_unit: "100.00", vat_rate: "20.00", vat_basis: "Включая НДС", source_evidence: "Подтверждённая учебная цена",
      algorithm: "gross_net_first_half_up_v1", net: "166.67", tax: "33.33", total: "200.00",
    } };
    const evidence = "Сохранённая цена каталога и происхождение товара проверены";
    const ownershipSnapshot = { deal_id: 1, number: "D-SYN-1", counterparty: "Buyer", owner_id: 8, documents: [] };
    const responseContext = { current_principal: owner.context.expected_principal, organization_id: owner.context.organization_id,
      installation_revision: owner.context.installation_revision, deal_identity: owner.context.expected_deal_identity };
    const clientSnapshot = { id: 9, name: "Связанный покупатель", unp: "456", revision: 1, is_active: true, merged_into_id: null };
    const registerPage = { organization_id: 7, deal_id: 1,
      client_identity: { status: "confirmed", counterparty_id: 9, snapshot: clientSnapshot },
      coverage: { sales_documents: "available", settlements: "separate_chief_register", shipments: "unavailable", tn_ttn: "not_connected" },
      shipment_documents: [], items: [], next_after_id: null };
    let issuedRequest: Record<string, unknown> | null = null;
    let issuedDocument: Record<string, unknown> | null = null;
    let finalPreview: Record<string, unknown> | null = null;
    const createResponse = (value: unknown) => dialogV2Response(value);
    const fetcher = vi.fn(async (url: string, init?: RequestInit): Promise<Response> => {
      if (url === "/api/sales/document-register/organizations") return createResponse([{ id: 7, name: "Synthetic org", unp: "123" }]);
      if (url === "/api/sales/deals/1/items") return createResponse([savedItem]);
      if (url === "/api/sales/organizations/7/deals/1/ownership-preview-v2")
        return createResponse({ version: 2, context: responseContext, result: { assigned: true, snapshot: ownershipSnapshot } });
      if (url.startsWith("/api/sales/organizations/7/deals/1/document-register?")) return createResponse(registerPage);
      if (url === "/api/sales/deals/1/invoice-preview-v2") {
        const previewRequest = JSON.parse(init?.body as string);
        expect(previewRequest.command.pricing).toEqual([{ item_id: 11, catalog_price_version_id: 31, catalog_price_digest: catalogDigest }]);
        expect(previewRequest.command.pricing[0]).not.toHaveProperty("unit_price_net");
        const raw = preview() as unknown as Record<string, unknown>;
        const { pricing: _fixturePricing, lines: rawLines, ...base } = raw;
        void _fixturePricing;
        const { price: _netUnitPrice, ...lineBase } = (rawLines as Record<string, unknown>[])[0];
        void _netUnitPrice;
        const line = { ...lineBase, sku_id: 44, gross_unit: "100.00", vat_rate: "20.00", vat_basis: "Включая НДС",
          catalog_price_version: { id: 31, content_digest: catalogDigest, revision: 3, organization_id: 7, sku_id: 44,
            currency: "BYN", effective_from: "2026-08-01", source_evidence: "Подтверждённая учебная цена" },
          algorithm: "gross_net_first_half_up_v1", net: "166.67", tax: "33.33", total: "200.00",
          origin_selection_version: 1, origin_selection_digest: savedOrigin.origin_selection.selection_digest };
        finalPreview = { ...base, pricing_evidence: evidence, price_mode: "catalog_gross_v1", amount: "200.00", lines: [line] };
        return createResponse({ version: 2, context: responseContext, preview: finalPreview });
      }
      if (url === "/api/sales/deals/1/invoice-issuance-v3") {
        const key = "erp-invoice-owned-v3:1:new", saved = JSON.parse(sessionStorage.getItem(key)!);
        expect(saved.phase).toBe("dispatched");
        expect(init?.method).toBe("POST"); expect(init?.body).toBe(saved.request.body);
        issuedRequest = saved.request;
        const command = saved.request.wire.command as Record<string, unknown>;
        issuedDocument = { id: 22, kind: "invoice", number: "V3-GROSS-22", status: "issued", onec_ref: null, amount: 200,
          payment_terms: null, delivery_terms: null, valid_until: command.valid_until, reserve_status: "reserved", reserve_mode: "stock",
          version: command.expected_document_version, supersedes_id: null, superseded_by_id: null, replacement_reason: null,
          original_state: "issued", content_sha256: "e".repeat(64), issued_at: "2026-09-10T12:00:00Z", draft_edit_token: "d".repeat(64) };
        const receipt = { protocol_version: 3, document: issuedDocument, status: "issued", organization_id: 7,
          document_version: command.expected_document_version, content_sha256: issuedDocument.content_sha256,
          reservation_digest: "f".repeat(64), replayed: false, follow_up: { state: "not_requested", requested: null } };
        return createResponse({ version: 3, context: responseContext, request_key: saved.request.requestKey,
          request_hash: saved.request.requestHash, result: receipt });
      }
      if (url === "/api/sales/deals/1/invoice-issuance-v3/reconcile") {
        expect(issuedRequest).not.toBeNull(); expect(init?.method).toBe("POST"); expect(init?.body).toBe(issuedRequest!.body);
        const receipt = { protocol_version: 3, document: issuedDocument, status: "issued", organization_id: 7,
          document_version: issuedRequest!.wire.command.expected_document_version, content_sha256: issuedDocument!.content_sha256,
          reservation_digest: "f".repeat(64), replayed: false, follow_up: { state: "not_requested", requested: null } };
        return createResponse({ version: 3, context: responseContext, request_key: issuedRequest!.requestKey,
          request_hash: issuedRequest!.requestHash, state: "found", receipt, current_document: issuedDocument });
      }
      throw new Error(`Unexpected ${url}`);
    });
    vi.stubGlobal("fetch", fetcher);
    let opened: ReturnType<typeof openOwnedInvoiceIssuance> | undefined;
    let settled = false;
    const bounded = async <T,>(promise: Promise<T>, label: string): Promise<T> => {
      let timer: ReturnType<typeof setTimeout> | undefined;
      try {
        return await Promise.race([promise, new Promise<never>((_resolve, reject) => {
          timer = setTimeout(() => reject(new Error(`Timed out draining ${label}`)), 3000);
        })]);
      } finally { if (timer) clearTimeout(timer); }
    };
    try {
      await act(async () => {
        opened = openOwnedInvoiceIssuance(owner);
        void opened.then(() => { settled = true; }, () => { settled = true; });
        v2Roots.push({ owner, promise: opened });
      });
      await screen.findByLabelText("Цена строки 11");
      for (const [label, value] of [["Валюта", "BYN"], ["Дата счёта", "2026-09-10"], ["Действителен до", "2026-09-15"], ["Основание цен и ставок", evidence]]) {
        fireEvent.change(screen.getByLabelText(label), { target: { value } });
      }
      fireEvent.click(await screen.findByText("Проверить принадлежность"));
      await screen.findByText(/Покупатель: Связанный покупатель/);
      const continueButton = await screen.findByText("Продолжить к счёту");
      await waitFor(() => expect(continueButton).toBeEnabled());
      fireEvent.click(continueButton);
      const previewButton = await screen.findByText("Получить предпросмотр");
      await waitFor(() => expect(previewButton).toBeEnabled());
      fireEvent.click(previewButton);
      await screen.findByText("Проверьте реквизиты и суммы");
      expect(screen.getByText("Всего: 200.00 BYN")).toBeInTheDocument();
      expect(screen.getByText(/Поступление Учебное поступление 301 · партия Учебная партия A · количество 2.00/)).toBeInTheDocument();
      expect(finalPreview?.price_mode).toBe("catalog_gross_v1");
      expect(finalPreview?.lines).toMatchObject([{ gross_unit: "100.00", vat_rate: "20.00", net: "166.67", tax: "33.33", total: "200.00" }]);
      fireEvent.change(screen.getByLabelText("Основание полноты физического журнала"), { target: { value: "Учебная сверка журнала" } });
      fireEvent.click(screen.getByRole("checkbox", { name: /^Подтверждаю / }));
      const issueButton = screen.getByRole("button", { name: "Выпустить счёт и зарезервировать" });
      expect(issueButton).toBeEnabled(); fireEvent.click(issueButton);
      const originalLink = await screen.findByRole("link", { name: "Открыть оригинал" });
      expect(originalLink).toHaveAttribute("href", "/api/sales/documents/22/render");
      expect(fetcher.mock.calls.filter(([url]) => url === "/api/sales/deals/1/invoice-issuance-v3")).toHaveLength(1);
      expect(fetcher.mock.calls.filter(([url]) => url === "/api/sales/deals/1/invoice-issuance-v3/reconcile")).toHaveLength(1);
      expect(fetcher.mock.calls.some(([url]) => url === "/api/sales/deals/1/invoice-issuance-v2")).toBe(false);
      expect(fetcher.mock.calls.filter(([url]) => url === "/api/sales/deals/1/invoice-preview-v2")).toHaveLength(1);
      expect(uuid).toHaveBeenCalledOnce();
      const saved = JSON.parse(sessionStorage.getItem("erp-invoice-owned-v3:1:new")!);
      expect(saved.phase).toBe("confirmed"); expect(saved.request).toEqual(issuedRequest);
      expect(saved.request.wire.command.pricing).toEqual([{ item_id: 11, catalog_price_version_id: 31, catalog_price_digest: catalogDigest }]);
      expect(saved.request.wire.command.allocations).toEqual([{ line_no: 1, warehouse: "W", qty: "2.00",
        origin_slices: [{ source_movement_id: 101, receipt_line_id: 201, qty: "2.00" }] }]);
      expect(JSON.stringify(saved.request.wire)).not.toContain("receipt_number");
      expect(fetcher.mock.calls.filter(([url]) => String(url).includes("invoice-issuance-v2") && !String(url).endsWith("invoice-preview-v2"))).toHaveLength(0);
      fireEvent.click(screen.getByRole("button", { name: "Готово" }));
      const outcome = await bounded(opened, "owned fresh V3 root");
      expect(outcome).toMatchObject({ status: "issued", document: { id: 22, number: "V3-GROSS-22", reserve_status: "reserved" } });
    } finally {
      try {
        vi.stubGlobal("confirm", () => true);
        if (opened && !settled) {
          await act(async () => { invalidateInvoiceOwnerLease(owner); });
          const closeDialog = await screen.findByRole("button", { name: "Закрыть" });
          await waitFor(() => expect(closeDialog).toBeEnabled());
          await act(async () => { fireEvent.click(closeDialog); });
          await bounded(opened, "owned fresh V3 cleanup");
        }
      } finally {
        invalidateInvoiceOwnerLease(owner); uuid.mockRestore();
      }
    }
  });
  it("G06 owned stock invoice draft issues through V3 into the same document with one reservation", async () => {
    const owner = dialogOwner(), uuid = vi.spyOn(crypto, "randomUUID"), documentId = 22;
    const savedOrigin = await originBoundInvoiceItem(), catalogDigest = "c".repeat(64);
    const savedItem = { ...savedOrigin, catalog_price: {
      version_id: 31, content_digest: catalogDigest, revision: 3, organization_id: 7, sku_id: 44,
      currency: "BYN", effective_from: "2026-08-01", selected_on: "2026-09-10", state: "active",
      gross_unit: "100.00", vat_rate: "20.00", vat_basis: "Включая НДС", source_evidence: "Подтверждённая учебная цена",
      algorithm: "gross_net_first_half_up_v1", net: "166.67", tax: "33.33", total: "200.00",
    } };
    const evidence = "Сохранённая цена каталога и происхождение товара проверены";
    const ownershipSnapshot = { deal_id: 1, number: "D-SYN-1", counterparty: "Buyer", owner_id: 8, documents: [] };
    const responseContext = { current_principal: owner.context.expected_principal, organization_id: 7,
      installation_revision: 3, deal_identity: owner.context.expected_deal_identity };
    const clientSnapshot = { id: 9, name: "Связанный покупатель", unp: "456", revision: 1, is_active: true, merged_into_id: null };
    const registerPage = { organization_id: 7, deal_id: 1,
      client_identity: { status: "confirmed", counterparty_id: 9, snapshot: clientSnapshot },
      coverage: { sales_documents: "available", settlements: "separate_chief_register", shipments: "unavailable", tn_ttn: "not_connected" },
      shipment_documents: [], items: [], next_after_id: null };
    let finalPreview: Record<string, unknown> | null = null;
    let issuedRequest: FrozenInvoiceIssuanceV3 | null = null;
    let draftDocument: Record<string, unknown> = { id: documentId, kind: "invoice", number: "DRAFT-22", status: "draft", onec_ref: null,
      amount: 200, payment_terms: null, delivery_terms: null, valid_until: "2026-09-15", version: 1,
      reserve_mode: "stock", reserve_status: "unreserved", supersedes_id: null, superseded_by_id: null,
      replacement_reason: null, original_state: "draft", content_sha256: null, issued_at: null, draft_edit_token: "d".repeat(64) };
    let reservationCreates = 0;
    const createResponse = (value: unknown) => dialogV2Response(value);
    const fetcher = vi.fn(async (url: string, init?: RequestInit): Promise<Response> => {
      if (url === "/api/sales/document-register/organizations") return createResponse([{ id: 7, name: "Synthetic org", unp: "123" }]);
      if (url === "/api/sales/deals/1/items") return createResponse([savedItem]);
      if (url === "/api/sales/organizations/7/deals/1/ownership-preview-v2")
        return createResponse({ version: 2, context: responseContext, result: { assigned: true, snapshot: ownershipSnapshot } });
      if (url.startsWith("/api/sales/organizations/7/deals/1/document-register?")) return createResponse(registerPage);
      if (url === "/api/sales/deals/1/invoice-preview-v2") {
        const previewRequest = JSON.parse(init?.body as string);
        expect(previewRequest.command.document_id).toBe(documentId);
        expect(previewRequest.command.pricing).toEqual([{ item_id: 11, catalog_price_version_id: 31, catalog_price_digest: catalogDigest }]);
        expect(previewRequest.command.pricing[0]).not.toHaveProperty("unit_price_net");
        const raw = preview() as unknown as Record<string, unknown>;
        const { pricing: _fixturePricing, lines: rawLines, ...base } = raw;
        void _fixturePricing;
        const { price: _netUnitPrice, ...lineBase } = (rawLines as Record<string, unknown>[])[0];
        void _netUnitPrice;
        const line = { ...lineBase, sku_id: 44, gross_unit: "100.00", vat_rate: "20.00", vat_basis: "Включая НДС",
          catalog_price_version: { id: 31, content_digest: catalogDigest, revision: 3, organization_id: 7, sku_id: 44,
            currency: "BYN", effective_from: "2026-08-01", source_evidence: "Подтверждённая учебная цена" },
          algorithm: "gross_net_first_half_up_v1", net: "166.67", tax: "33.33", total: "200.00",
          origin_selection_version: 1, origin_selection_digest: savedOrigin.origin_selection.selection_digest };
        finalPreview = { ...base, document_id: documentId, pricing_evidence: evidence, price_mode: "catalog_gross_v1", amount: "200.00", lines: [line] };
        return createResponse({ version: 2, context: responseContext, preview: finalPreview });
      }
      if (url === "/api/sales/deals/1/invoice-issuance-v3") {
        const key = `erp-invoice-owned-v3:1:${documentId}`, saved = JSON.parse(sessionStorage.getItem(key)!);
        expect(saved.phase).toBe("dispatched");
        expect(init?.method).toBe("POST"); expect(init?.body).toBe(saved.request.body);
        issuedRequest = saved.request;
        expect(issuedRequest!.wire).toMatchObject({ version: 3, source: "draft", document_id: documentId,
          command: { reserve_mode: "stock", organization_id: 7, currency: "BYN", pricing: [
            { item_id: 11, catalog_price_version_id: 31, catalog_price_digest: catalogDigest }],
            allocations: [{ line_no: 1, warehouse: "W", qty: "2.00",
              origin_slices: [{ source_movement_id: 101, receipt_line_id: 201, qty: "2.00" }] }] } });
        expect(reservationCreates).toBe(0);
        const command = issuedRequest!.wire.command;
        draftDocument = { ...draftDocument, number: "V3-DRAFT-22", status: "issued", version: command.expected_document_version,
          reserve_status: "reserved", amount: 200, original_state: "issued", content_sha256: "e".repeat(64),
          issued_at: "2026-09-10T12:00:00Z", draft_edit_token: "f".repeat(64) };
        reservationCreates += 1;
        const receipt = { protocol_version: 3, document: draftDocument, status: "issued", organization_id: 7,
          document_version: command.expected_document_version, content_sha256: draftDocument.content_sha256,
          reservation_digest: "f".repeat(64), replayed: false, follow_up: { state: "not_requested", requested: null } };
        return createResponse({ version: 3, context: responseContext, request_key: saved.request.requestKey,
          request_hash: saved.request.requestHash, result: receipt });
      }
      if (url === "/api/sales/deals/1/invoice-issuance-v3/reconcile") {
        expect(issuedRequest).not.toBeNull(); expect(init?.method).toBe("POST"); expect(init?.body).toBe(issuedRequest!.body);
        const receipt = { protocol_version: 3, document: draftDocument, status: "issued", organization_id: 7,
          document_version: issuedRequest!.wire.command.expected_document_version, content_sha256: draftDocument.content_sha256,
          reservation_digest: "f".repeat(64), replayed: false, follow_up: { state: "not_requested", requested: null } };
        return createResponse({ version: 3, context: responseContext, request_key: issuedRequest!.requestKey,
          request_hash: issuedRequest!.requestHash, state: "found", receipt, current_document: draftDocument });
      }
      throw new Error(`Unexpected ${url}`);
    });
    vi.stubGlobal("fetch", fetcher);
    let opened: ReturnType<typeof openOwnedInvoiceIssuance> | undefined;
    let settled = false;
    const bounded = async <T,>(promise: Promise<T>, label: string): Promise<T> => {
      let timer: ReturnType<typeof setTimeout> | undefined;
      try { return await Promise.race([promise, new Promise<never>((_resolve, reject) => {
        timer = setTimeout(() => reject(new Error(`Timed out draining ${label}`)), 3000);
      })]); } finally { if (timer) clearTimeout(timer); }
    };
    try {
      await act(async () => {
        opened = openOwnedInvoiceIssuance(owner, documentId, "stock");
        void opened.then(() => { settled = true; }, () => { settled = true; });
        v2Roots.push({ owner, promise: opened });
      });
      const initialTitle = `Выпуск счёта · сделка #1 · черновик #${documentId}`;
      await screen.findByRole("dialog", { name: initialTitle });
      await screen.findByLabelText("Цена строки 11");
      for (const [label, value] of [["Валюта", "BYN"], ["Дата счёта", "2026-09-10"], ["Действителен до", "2026-09-15"], ["Основание цен и ставок", evidence]])
        fireEvent.change(screen.getByLabelText(label), { target: { value } });
      fireEvent.click(await screen.findByText("Проверить принадлежность"));
      await screen.findByText(/Покупатель: Связанный покупатель/);
      fireEvent.click(await screen.findByText("Продолжить к счёту"));
      fireEvent.click(await screen.findByText("Получить предпросмотр"));
      await screen.findByText("Проверьте реквизиты и суммы");
      expect(screen.getByText("Всего: 200.00 BYN")).toBeInTheDocument();
      expect(screen.getByText(/Поступление Учебное поступление 301 · партия Учебная партия A · количество 2.00/)).toBeInTheDocument();
      expect(finalPreview).toMatchObject({ document_id: documentId, price_mode: "catalog_gross_v1", amount: "200.00",
        lines: [{ gross_unit: "100.00", vat_rate: "20.00", net: "166.67", tax: "33.33", total: "200.00" }] });
      expect(reservationCreates).toBe(0);
      fireEvent.change(screen.getByLabelText("Основание полноты физического журнала"), { target: { value: "Учебная сверка журнала" } });
      fireEvent.click(screen.getByRole("checkbox", { name: /^Подтверждаю / }));
      fireEvent.click(screen.getByRole("button", { name: "Выпустить счёт и зарезервировать" }));
      const originalLink = await screen.findByRole("link", { name: "Открыть оригинал" });
      expect(originalLink).toHaveAttribute("href", `/api/sales/documents/${documentId}/render`);
      const issueCalls = fetcher.mock.calls.filter(([url]) => url === "/api/sales/deals/1/invoice-issuance-v3");
      expect(issueCalls).toHaveLength(1);
      expect(fetcher.mock.calls.filter(([url]) => url === "/api/sales/deals/1/invoice-issuance-v3/reconcile")).toHaveLength(1);
      expect(fetcher.mock.calls.filter(([url]) => url === "/api/sales/deals/1/invoice-preview-v2")).toHaveLength(1);
      expect(fetcher.mock.calls.some(([url]) => url === "/api/sales/deals/1/invoice-issuance-v2")).toBe(false);
      expect(reservationCreates).toBe(1);
      expect(draftDocument).toMatchObject({ id: documentId, status: "issued", reserve_mode: "stock", reserve_status: "reserved" });
      const saved = JSON.parse(sessionStorage.getItem(`erp-invoice-owned-v3:1:${documentId}`)!);
      expect(saved.phase).toBe("confirmed");
      expect(saved.request.wire).toMatchObject({ source: "draft", document_id: documentId });
      expect(saved.request.wire.command.pricing).toEqual([{ item_id: 11, catalog_price_version_id: 31, catalog_price_digest: catalogDigest }]);
      expect(saved.request.wire.command.allocations).toEqual([{ line_no: 1, warehouse: "W", qty: "2.00",
        origin_slices: [{ source_movement_id: 101, receipt_line_id: 201, qty: "2.00" }] }]);
      expect(JSON.stringify(saved.request.wire)).not.toContain("receipt_number");
      expect(screen.queryByRole("button", { name: "Выпустить счёт и зарезервировать" })).toBeNull();
      expect(fetcher.mock.calls.filter(([url]) => url === "/api/sales/deals/1/invoice-issuance-v3")).toHaveLength(1);
      fireEvent.click(screen.getByRole("button", { name: "Готово" }));
      const outcome = await bounded(opened, "owned draft V3 root");
      expect(outcome).toMatchObject({ status: "issued", document: { id: documentId, reserve_status: "reserved" } });
    } finally {
      try {
        vi.stubGlobal("confirm", () => true);
        if (opened && !settled) {
          await act(async () => { invalidateInvoiceOwnerLease(owner); });
          const closeDialog = await screen.findByRole("button", { name: "Закрыть" });
          await waitFor(() => expect(closeDialog).toBeEnabled());
          await act(async () => { fireEvent.click(closeDialog); });
          await bounded(opened, "owned draft V3 cleanup");
        }
      } finally { invalidateInvoiceOwnerLease(owner); uuid.mockRestore(); }
    }
  });
  it.each([{ source: "create", documentId: undefined }, { source: "draft", documentId: 22 }])(
    "G03 mobile confirmed $source title uses the exact receipt document and keeps the original command", async ({ documentId }) => {
      const owner = dialogOwner(), uuid = vi.spyOn(crypto, "randomUUID");
      const entry = await prepareOwnedInvoice(owner, documentId, input, { ...preview(), document_id: documentId ?? null },
        [{ line_no: 1, warehouse: "W", qty: "2.00" }], "Проверен журнал", [{ id: 11, sku_id: 44, sku_code: "SKU", name: "Товар", qty: 2 }]);
      const envelope = dialogEnvelope(owner, entry), found = dialogReceipt();
      const number = `G03-SYN-DRAFT-${"8".repeat(48)}`;
      found.receipt.document.number = number; found.current_document.number = number;
      const fetcher = vi.fn(async (url: string, _init?: RequestInit): Promise<Response> => { void _init;
        if (url.includes("document-register/organizations")) return dialogV2Response([{ id: 7, name: "Synthetic org", unp: "123" }]);
        if (url.endsWith("invoice-issuance-v2")) throw new Error("lost response");
        if (url.endsWith("/reconcile")) return dialogV2Response({ ...envelope, ...found });
        if (url.endsWith("/documents")) return dialogV2Response([found.current_document]);
        throw new Error(`Unexpected ${url}`);
      }); vi.stubGlobal("fetch", fetcher);
      await expect(issueOwnedInvoice(owner, entry)).rejects.toThrow();
      await act(async () => { const promise = openOwnedInvoiceIssuance(owner, documentId); v2Roots.push({ owner, promise }); });
      const initialTitle = `Выпуск счёта · сделка #1${documentId ? ` · черновик #${documentId}` : ""}`;
      await screen.findByRole("dialog", { name: initialTitle });
      fireEvent.click(await screen.findByRole("button", { name: "Сверить исходный запрос" }));
      const confirmed = await screen.findByRole("dialog", { name: "Счёт выпущен · сделка #1 · документ #22" });
      expect(confirmed).toHaveTextContent(`Счёт ${number} выпущен`);
      expect(screen.queryByRole("heading", { name: /черновик #/ })).toBeNull();
      expect(screen.getByRole("link", { name: "Открыть оригинал" })).toHaveAttribute("href", "/api/sales/documents/22/render");
      expect(fetcher.mock.calls.filter(([url]) => url.endsWith("invoice-issuance-v2"))).toHaveLength(1);
      expect(fetcher.mock.calls.find(([url]) => url.endsWith("/reconcile"))![1]?.body).toBe(entry.request.body);
      expect(uuid).toHaveBeenCalledTimes(1);
      expect(loadInvoiceV2Journal(owner, "issuance", documentId ?? null)).toMatchObject({ phase: "confirmed", request: entry.request, result: found.receipt });
    });

  it("G03 mobile unconfirmed draft reconciliation preserves its draft title and exact pending evidence", async () => {
    const owner = dialogOwner(), uuid = vi.spyOn(crypto, "randomUUID");
    const entry = await prepareOwnedInvoice(owner, 22, input, { ...preview(), document_id: 22 },
      [{ line_no: 1, warehouse: "W", qty: "2.00" }], "Проверен журнал", [{ id: 11, sku_id: 44, sku_code: "SKU", name: "Товар", qty: 2 }]);
    const envelope = dialogEnvelope(owner, entry);
    const fetcher = vi.fn(async (url: string, _init?: RequestInit): Promise<Response> => { void _init;
      if (url.includes("document-register/organizations")) return dialogV2Response([{ id: 7, name: "Synthetic org", unp: "123" }]);
      if (url.endsWith("invoice-issuance-v2")) throw new Error("lost response");
      if (url.endsWith("/reconcile")) return dialogV2Response({ ...envelope, state: "not_observed", receipt: null, current_document: null });
      throw new Error(`Unexpected ${url}`);
    }); vi.stubGlobal("fetch", fetcher); await expect(issueOwnedInvoice(owner, entry)).rejects.toThrow();
    await act(async () => { const promise = openOwnedInvoiceIssuance(owner, 22); v2Roots.push({ owner, promise }); });
    fireEvent.click(await screen.findByRole("button", { name: "Сверить исходный запрос" }));
    await screen.findByRole("button", { name: "Повторить исходный запрос" });
    expect(screen.getByRole("dialog", { name: "Выпуск счёта · сделка #1 · черновик #22" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: /Счёт выпущен/ })).toBeNull();
    expect(screen.queryByRole("link", { name: "Открыть оригинал" })).toBeNull();
    expect(fetcher.mock.calls.filter(([url]) => url.endsWith("invoice-issuance-v2"))).toHaveLength(1);
    expect(fetcher.mock.calls.find(([url]) => url.endsWith("/reconcile"))![1]?.body).toBe(entry.request.body);
    expect(loadInvoiceV2Journal(owner, "issuance", 22)?.request).toEqual(entry.request); expect(uuid).toHaveBeenCalledTimes(1);
  });

  it("does not auto issue after not_observed and uses the exact original command only on the next click", async () => {
    const uuid = vi.spyOn(crypto, "randomUUID"), owner = dialogOwner(), entry = await preparedV2(owner), envelope = dialogEnvelope(owner, entry);
    const fetcher = vi.fn(async (url: string, _init?: RequestInit): Promise<Response> => { void _init;
      if (url.includes("document-register/organizations")) return dialogV2Response([{ id: 7, name: "Synthetic org", unp: "123" }]);
      if (url.endsWith("/reconcile")) return dialogV2Response({ ...envelope, state: "not_observed", receipt: null, current_document: null });
      if (url.endsWith("invoice-issuance-v2")) throw new Error("lost first response");
      if (url.endsWith("/documents")) return dialogV2Response([dialogReceipt().current_document]);
      throw new Error(`Unexpected ${url}`);
    }); vi.stubGlobal("fetch", fetcher); await expect(issueOwnedInvoice(owner, entry)).rejects.toThrow();
    await act(async () => { openV2Root(owner); }); await screen.findByRole("button", { name: "Сверить исходный запрос" });
    const issueCalls = () => fetcher.mock.calls.filter(([url]) => url.endsWith("invoice-issuance-v2"));
    expect(issueCalls()).toHaveLength(1); fireEvent.click(screen.getByRole("button", { name: "Сверить исходный запрос" }));
    await screen.findByRole("button", { name: "Повторить исходный запрос" }); expect(issueCalls()).toHaveLength(1); expect(uuid).toHaveBeenCalledTimes(1);
    const original = fetcher.getMockImplementation()!;
    fetcher.mockImplementation((url, init) => url.endsWith("invoice-issuance-v2") ? Promise.resolve(dialogV2Response({ ...envelope, result: dialogReceipt().receipt })) : original(url, init));
    fireEvent.click(screen.getByRole("button", { name: "Повторить исходный запрос" }));
    expect(await screen.findByRole("link", { name: "Открыть оригинал" })).toHaveAttribute("href", "/api/sales/documents/22/render");
    expect(issueCalls()).toHaveLength(2); expect(issueCalls().map(([, init]) => init?.body)).toEqual([entry.request.body, entry.request.body]);
    expect(uuid).toHaveBeenCalledTimes(1); expect(loadInvoiceV2Journal(owner, "issuance")).toMatchObject({ phase: "confirmed", request: entry.request });
  });
  it("reconciles a found receipt after real root close and reopen without any new issuance", async () => {
    const store = createInvoiceOwnerWitnessStore(), owner = dialogOwner(store), entry = await preparedV2(owner), envelope = dialogEnvelope(owner, entry);
    const fetcher = vi.fn(async (url: string, _init?: RequestInit): Promise<Response> => { void _init;
      if (url.includes("document-register/organizations")) return dialogV2Response([{ id: 7, name: "Synthetic org", unp: "123" }]);
      if (url.endsWith("invoice-issuance-v2")) throw new Error("lost");
      if (url.endsWith("/reconcile")) return dialogV2Response({ ...envelope, ...dialogReceipt() });
      if (url.endsWith("/documents")) return dialogV2Response([dialogReceipt().current_document]);
      throw new Error(`Unexpected ${url}`);
    }); vi.stubGlobal("fetch", fetcher); await expect(issueOwnedInvoice(owner, entry)).rejects.toThrow();
    let opened!: ReturnType<typeof openOwnedInvoiceIssuance>; await act(async () => { opened = openV2Root(owner); });
    await screen.findByRole("button", { name: "Сверить исходный запрос" }); fireEvent.click(screen.getByRole("button", { name: "Закрыть" })); await act(async () => {
      expect(await opened).toEqual({ kind: "pending_issuance" });
    });
    const reopened = dialogOwner(store); await act(async () => { openV2Root(reopened); }); fireEvent.click(await screen.findByRole("button", { name: "Сверить исходный запрос" }));
    await screen.findByRole("link", { name: "Открыть оригинал" });
    expect(fetcher.mock.calls.filter(([url]) => url.endsWith("invoice-issuance-v2"))).toHaveLength(1);
    expect(fetcher.mock.calls.find(([url]) => url.endsWith("/reconcile"))![1]?.body).toBe(entry.request.body);
    expect(loadInvoiceV2Journal(reopened, "issuance")).toMatchObject({ phase: "confirmed", request: entry.request });
  });
  it("stores a late reconciliation ACK but suppresses old root facts and nested GET after invalidation", async () => {
    const owner = dialogOwner(), entry = await preparedV2(owner), envelope = dialogEnvelope(owner, entry); let finish!: (value: Response) => void;
    const fetcher = vi.fn(async (url: string): Promise<Response> => {
      if (url.includes("document-register/organizations")) return dialogV2Response([{ id: 7, name: "Synthetic org", unp: "123" }]);
      if (url.endsWith("/reconcile")) return new Promise(resolve => { finish = resolve; });
      throw new Error(`Unexpected ${url}`);
    }); vi.stubGlobal("fetch", fetcher); await act(async () => { openV2Root(owner); });
    fireEvent.click(await screen.findByRole("button", { name: "Сверить исходный запрос" })); await waitFor(() => expect(finish).toBeDefined());
    await act(async () => { invalidateInvoiceOwnerLease(owner); finish(dialogV2Response({ ...envelope, ...dialogReceipt() })); });
    expect(await screen.findByRole("alert")).toHaveTextContent("Контекст счёта изменился"); expect(screen.queryByRole("link", { name: "Открыть оригинал" })).toBeNull();
    await waitFor(() => expect(JSON.parse(sessionStorage.getItem(sessionStorage.key(0)!)!).phase).toBe("confirmed"));
    expect(fetcher.mock.calls.some(([url]) => url.endsWith("/documents"))).toBe(false);
  });

  it("keeps a known V3 ACK when terminal storage and reconcile fail, and closes without a current document", async () => {
    const dealId = 7331, documentId = 22, store = createInvoiceOwnerWitnessStore();
    const owner = dialogOwner(store, dealId), uuid = vi.spyOn(crypto, "randomUUID");
    const entry = await preparedV3Dialog(owner, documentId), command = entry.request.wire.command;
    const journalKey = `erp-invoice-owned-v3:${dealId}:${documentId}`;
    const draftDialogName = `Выпуск счёта · сделка #${dealId} · черновик #${documentId}`;
    const acknowledgedDialogName = `Счёт подтверждён · сделка #${dealId} · документ #${documentId}`;
    const requestKey = entry.request.requestKey, requestHash = entry.request.requestHash;
    const documentVersion = Number(command.expected_document_version);
    const document = {
      id: documentId, kind: "invoice", number: "ACK-ONLY-22", status: "issued", onec_ref: null, amount: 200,
      payment_terms: null, delivery_terms: null, valid_until: command.valid_until, reserve_status: "reserved",
      reserve_mode: "stock", version: documentVersion, supersedes_id: null, superseded_by_id: null,
      replacement_reason: null, original_state: "issued", content_sha256: "e".repeat(64),
      issued_at: "2026-11-15T12:00:00Z", draft_edit_token: "d".repeat(64),
    };
    const receipt = { protocol_version: 3, document, status: "issued", organization_id: owner.context.organization_id,
      document_version: document.version, content_sha256: document.content_sha256, reservation_digest: "f".repeat(64),
      replayed: false, follow_up: { state: "not_requested", requested: null } };
    const context = { current_principal: owner.context.expected_principal, organization_id: owner.context.organization_id,
      installation_revision: owner.context.installation_revision, deal_identity: owner.context.expected_deal_identity };
    const issueEnvelope = { version: 3, context, request_key: requestKey, request_hash: requestHash, result: receipt };
    let terminalWriteFailed = false;
    const storage = Object.getPrototypeOf(sessionStorage) as Storage, originalSetItem = storage.setItem;
    const setItem = vi.spyOn(storage, "setItem").mockImplementation(function (this: Storage, key: string, raw: string) {
      if (key === journalKey && !terminalWriteFailed && JSON.parse(raw).phase === "confirmed") {
        terminalWriteFailed = true;
        throw new Error("synthetic terminal ACK write failure");
      }
      return originalSetItem.call(this, key, raw);
    });
    const fetcher = vi.fn(async (url: string, init?: RequestInit): Promise<Response> => {
      if (url === `/api/sales/deals/${dealId}/invoice-issuance-v3`) {
        expect(init?.method).toBe("POST"); expect(init?.body).toBe(entry.request.body);
        return dialogV2Response(issueEnvelope);
      }
      if (url === `/api/sales/deals/${dealId}/invoice-issuance-v3/reconcile`) {
        expect(init?.method).toBe("POST"); expect(init?.body).toBe(entry.request.body);
        return dialogV2Response({ detail: "synthetic reconcile unavailable" }, 503);
      }
      throw new Error(`Unexpected ${url}`);
    });
    vi.stubGlobal("fetch", fetcher);
    let opened: ReturnType<typeof openOwnedInvoiceIssuance> | undefined;
    let openedSettled = false;
    const drainOpened = async (promise: ReturnType<typeof openOwnedInvoiceIssuance>) => {
      let timer: ReturnType<typeof setTimeout> | undefined;
      try {
        return await Promise.race([
          promise,
          new Promise<never>((_resolve, reject) => {
            timer = setTimeout(() => reject(new Error("Timed out draining the owned invoice root")), 3000);
          }),
        ]);
      } finally {
        if (timer !== undefined) clearTimeout(timer);
      }
    };
    try {
      await act(async () => {
        opened = openOwnedInvoiceIssuance(owner, documentId);
        void opened.then(() => { openedSettled = true; }, () => { openedSettled = true; });
        v2Roots.push({ owner, promise: opened });
      });
      const draftDialog = await screen.findByRole("dialog", { name: draftDialogName });
      fireEvent.click(within(draftDialog).getByRole("button", { name: "Выпустить подготовленный счёт" }));
      const acknowledgedDialog = await screen.findByRole("dialog", { name: acknowledgedDialogName });
      const issueAckAlert = await within(acknowledgedDialog).findByRole("alert");
      expect(issueAckAlert).toHaveTextContent("Сервер подтвердил выпуск счёта ACK-ONLY-22");
      expect(terminalWriteFailed).toBe(true);
      const dispatchedRaw = sessionStorage.getItem(journalKey)!;
      expect(JSON.parse(dispatchedRaw)).toMatchObject({ phase: "dispatched", request: entry.request, result: null });
      fireEvent.click(within(acknowledgedDialog).getByRole("button", { name: "Сверить исходный запрос" }));
      await waitFor(() => expect(fetcher.mock.calls.filter(([url]) => url === `/api/sales/deals/${dealId}/invoice-issuance-v3/reconcile`)).toHaveLength(1));
      await waitFor(() => expect(within(acknowledgedDialog).getByRole("button", { name: "Закрыть" })).toBeEnabled());
      const reconcileAlert = await within(acknowledgedDialog).findByRole("alert");
      expect(reconcileAlert).toHaveTextContent("Сервер подтвердил выпуск счёта ACK-ONLY-22, но текущее состояние не удалось сверить. Повторная отправка заблокирована.");
      expect(within(acknowledgedDialog).queryByText(/резерв подтверждён/i)).toBeNull();
      expect(within(acknowledgedDialog).queryByRole("link", { name: "Открыть оригинал" })).toBeNull();
      fireEvent.click(within(acknowledgedDialog).getByRole("button", { name: "Закрыть" }));
      const outcome = await drainOpened(opened);
      expect(outcome).toEqual({ kind: "acknowledged_only", requestKey, receipt, currentDocument: null });
      expect(outcome && "document" in outcome).toBe(false);
      expect(sessionStorage.getItem(journalKey)).toBe(dispatchedRaw);
      expect(JSON.parse(sessionStorage.getItem(journalKey)!)).toMatchObject({ request: entry.request, phase: "dispatched" });
      expect(fetcher.mock.calls.filter(([url]) => url.endsWith("/invoice-issuance-v3"))).toHaveLength(1);
      expect(fetcher.mock.calls.filter(([url]) => url.endsWith("/invoice-issuance-v3/reconcile"))).toHaveLength(1);
      expect(uuid).toHaveBeenCalledTimes(1);
      expect(Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index))).toEqual([journalKey]);
    } finally {
      try {
        if (opened && !openedSettled) {
          let dialog = screen.queryByRole("dialog", { name: acknowledgedDialogName })
            ?? screen.queryByRole("dialog", { name: draftDialogName })
            ?? screen.queryByRole("dialog", { name: "Выпуск счёта" });
          let close = dialog && within(dialog).queryByRole("button", { name: "Закрыть" });
          if (close?.hasAttribute("disabled")) {
            try { await waitFor(() => expect(close).toBeEnabled(), { timeout: 3000 }); }
            catch {
              invalidateInvoiceOwnerLease(owner);
              await act(async () => {});
              dialog = screen.queryByRole("dialog", { name: "Выпуск счёта" });
              close = dialog && within(dialog).queryByRole("button", { name: "Закрыть" });
            }
          }
          if (close && !close.hasAttribute("disabled")) await act(async () => { fireEvent.click(close!); });
          await drainOpened(opened);
        }
      } finally {
        setItem.mockRestore(); uuid.mockRestore();
      }
    }
  });
});


describe("G03 invoice focus lifecycle", () => {
  beforeEach(() => { vi.spyOn(document, "hasFocus").mockReturnValue(true); vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible"); });
  afterEach(async () => {
    vi.stubGlobal("confirm", () => true);
    for (const handle of v2Roots.splice(0)) {
      await act(async () => { invalidateInvoiceOwnerLease(handle.owner); });
      const close = screen.queryByRole("button", { name: "Закрыть" });
      if (close) await act(async () => { fireEvent.click(close); await handle.promise; });
    }
  });

  it("G03 focus keeps pending and confirmed transitions inside the dialog and Tab reaches its controls", async () => {
    const user = userEvent.setup(), fetcher = mockApi({ onOrder: true });
    const original = fetcher.getMockImplementation()!;
    let finish!: (value: ReturnType<typeof response>) => void;
    fetcher.mockImplementation((url, init) => url.endsWith("/documents") && init?.method === "POST"
      ? new Promise(resolve => { finish = resolve; }) : original(url, init));
    const uuid = vi.spyOn(crypto, "randomUUID");
    const issued = { ...result, reservation_digest: null, document: { ...result.document, reserve_mode: "on_order", reserve_status: "unreserved" } };
    render(<InvoiceIssuanceDialog dealId="1" onClose={vi.fn()} />); await fill("on_order");
    await user.click(screen.getByRole("checkbox", { name: /^Подтверждаю / }));
    try {
      await user.click(screen.getByRole("button", { name: "Выпустить счёт под заказ" }));
      await waitFor(() => expect(finish).toBeDefined());
      const raw = sessionStorage.getItem("erp-invoice-pending-v1:1"); expect(raw).not.toBeNull(); const pending = JSON.parse(raw!);
      expect(screen.getByRole("dialog")).toHaveFocus();
      await user.tab(); expect(screen.getByRole("dialog")).toHaveFocus();
      await act(async () => { finish(response(issued)); });
      const completed = await screen.findByRole("dialog", { name: "Счёт выпущен · сделка #1 · документ #22" });
      expect(completed).toHaveFocus();
      await user.tab(); expect(within(completed).getByRole("button", { name: "Закрыть" })).toHaveFocus();
      await user.tab({ shift: true }); expect(within(completed).getByRole("button", { name: "Готово" })).toHaveFocus();
      const writes = fetcher.mock.calls.filter(([url, init]) => url === pending.endpoint && init?.method === "POST");
      expect(writes).toHaveLength(1); expect(writes[0][1]?.body).toBe(pending.body); expect(uuid).toHaveBeenCalledOnce();
      expect(loadPending("1")).toBeNull();
    } finally { if (finish) await act(async () => { finish(response(issued)); }); }
  });

  async function waitingOwnedFocus() {
    const owner = dialogOwner(), entry = await preparedV2(owner), envelope = dialogEnvelope(owner, entry);
    let finish!: (value: Response) => void;
    const fetcher = vi.fn(async (url: string, _init?: RequestInit): Promise<Response> => { void _init;
      if (url.includes("document-register/organizations")) return dialogV2Response([{ id: 7, name: "Synthetic org", unp: "123" }]);
      if (url.endsWith("invoice-issuance-v2")) throw new Error("lost original response");
      if (url.endsWith("/reconcile")) return new Promise(resolve => { finish = resolve; });
      if (url.endsWith("/documents")) return dialogV2Response([dialogReceipt().current_document]);
      throw new Error(`Unexpected ${url}`);
    });
    vi.stubGlobal("fetch", fetcher); await expect(issueOwnedInvoice(owner, entry)).rejects.toThrow();
    const storageKey = Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index)!)
      .find(key => key.startsWith("erp-invoice-owned-v2:"))!;
    await act(async () => { openV2Root(owner); });
    await userEvent.setup().click(await screen.findByRole("button", { name: "Сверить исходный запрос" }));
    await waitFor(() => expect(finish).toBeDefined());
    return { owner, entry, envelope, fetcher, storageKey, finish: () => finish(dialogV2Response({ ...envelope, ...dialogReceipt() })) };
  }

  it("G03 focus restores an owned reconciliation result without changing its exact command", async () => {
    const uuid = vi.spyOn(crypto, "randomUUID"), held = await waitingOwnedFocus();
    expect(screen.getByRole("dialog")).toHaveFocus();
    await act(async () => { held.finish(); });
    const completed = await screen.findByRole("dialog", { name: "Счёт выпущен · сделка #1 · документ #22" });
    expect(completed).toHaveFocus(); await userEvent.setup().tab();
    expect(within(completed).getByRole("button", { name: "Закрыть" })).toHaveFocus();
    expect(JSON.parse(sessionStorage.getItem(held.storageKey)!)).toMatchObject({ phase: "confirmed", request: held.entry.request });
    expect(held.fetcher.mock.calls.filter(([url]) => url.endsWith("invoice-issuance-v2"))).toHaveLength(1);
    expect(held.fetcher.mock.calls.find(([url]) => url.endsWith("/reconcile"))![1]?.body).toBe(held.entry.request.body);
    expect(uuid).toHaveBeenCalledOnce();
  });

  it.each(["elsewhere", "blur", "hidden", "revoked"] as const)("G03 focus does not steal a late owned result after %s", async reason => {
    render(<button>Другой элемент</button>);
    const held = await waitingOwnedFocus();
    const outside = screen.getByRole("button", { name: "Другой элемент" });
    if (reason === "elsewhere") await userEvent.setup().click(outside);
    if (reason === "blur") { fireEvent(window, new Event("blur")); vi.mocked(document.hasFocus).mockReturnValue(false); }
    if (reason === "hidden") { vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden"); fireEvent(document, new Event("visibilitychange")); }
    if (reason === "revoked") await act(async () => { invalidateInvoiceOwnerLease(held.owner); });
    const focus = vi.spyOn(HTMLElement.prototype, "focus");
    await act(async () => { held.finish(); });
    await waitFor(() => expect(JSON.parse(sessionStorage.getItem(held.storageKey)!).phase).toBe("confirmed"));
    if (reason === "revoked") {
      expect(screen.getByRole("alert")).toHaveTextContent("Контекст счёта изменился");
      expect(held.fetcher.mock.calls.some(([url]) => url.endsWith("/documents"))).toBe(false);
    } else await screen.findByRole("dialog", { name: "Счёт выпущен · сделка #1 · документ #22" });
    expect(focus).not.toHaveBeenCalled();
    if (reason === "elsewhere") expect(outside).toHaveFocus();
    expect(held.fetcher.mock.calls.filter(([url]) => url.endsWith("invoice-issuance-v2"))).toHaveLength(1);
    expect(JSON.parse(sessionStorage.getItem(held.storageKey)!).request).toEqual(held.entry.request);
  });

  it.each(["disabled", "elsewhere"] as const)("G03 focus does not restore an invalid or displaced prior trigger after %s", async reason => {
    render(<><button>Исходная кнопка</button><button>Другой элемент</button></>);
    const origin = screen.getByRole("button", { name: "Исходная кнопка" }), outside = screen.getByRole("button", { name: "Другой элемент" });
    origin.focus(); const owner = dialogOwner(), entry = await preparedV2(owner);
    const fetcher = vi.fn(async (url: string) => {
      if (url.includes("document-register/organizations")) return dialogV2Response([{ id: 7, name: "Synthetic org", unp: "123" }]);
      throw new Error(`Unexpected ${url}`);
    }); vi.stubGlobal("fetch", fetcher);
    let opened!: ReturnType<typeof openOwnedInvoiceIssuance>;
    await act(async () => { opened = openV2Root(owner); });
    await screen.findByRole("button", { name: "Сверить исходный запрос" });
    const refocus = vi.spyOn(origin, "focus");
    if (reason === "disabled") (origin as HTMLButtonElement).disabled = true;
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Закрыть" }));
      if (reason === "elsewhere") outside.focus();
      await opened;
    });
    expect(refocus).not.toHaveBeenCalled(); expect(screen.queryByRole("dialog")).toBeNull();
    if (reason === "elsewhere") expect(outside).toHaveFocus();
    expect(fetcher.mock.calls.filter(([url]) => url.endsWith("invoice-issuance-v2"))).toHaveLength(0);
    const saved = JSON.parse(sessionStorage.getItem(sessionStorage.key(0)!)!); expect(saved.request).toEqual(entry.request);
  });
});
