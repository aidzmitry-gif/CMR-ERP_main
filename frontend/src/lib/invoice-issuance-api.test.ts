import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { allocationError, clearPendingIfMatches, exact, invoiceItems, issueInvoice, loadPending, pendingMatchesStorage, prepareCommand, previewInvoice, reconcileInvoice, savePending, validatePreview } from "./invoice-issuance-api";
import type { Allocation, InvoiceInput, InvoiceItem, InvoicePreview, NetInvoiceLine } from "./invoice-issuance-api";
import type { StockIssue } from "./invoice-physical-shipment-api";
import type { InvoiceOwnerLease, InvoiceV2Journal } from "./invoice-issuance-api";
import type { DealCatalogPriceContextV2 } from "./catalog-price-api";

import { input, preview, result, response, command } from "@/test/invoice-issuance-fixtures";

const realSetTimeout = globalThis.setTimeout.bind(globalThis);
const realClearTimeout = globalThis.clearTimeout.bind(globalThis);

it("checks the full-payment deadline and its basis against the printable invoice", () => {
  const term = { due_on: "2026-09-30", basis: "Договор 12, пункт 3" };
  const datedInput = { ...input, fixed_payment_term: term };
  const datedPreview = { ...preview(), fixed_payment_term: term,
    payment_terms: "Полная оплата не позднее 30.09.2026. Основание — Договор 12, пункт 3." };
  expect(validatePreview(datedPreview, "1", datedInput).fixed_payment_term).toEqual(term);
  expect(validatePreview({ ...datedPreview, document_id: 22 }, "1", input, 22).fixed_payment_term).toEqual(term);
  expect(() => validatePreview(datedPreview, "1", input)).toThrow();
  expect(() => validatePreview(preview(), "1", datedInput)).toThrow();
  expect(() => validatePreview({ ...datedPreview, payment_terms: "При получении" }, "1", datedInput)).toThrow();
  expect(() => validatePreview(datedPreview, "1", { ...datedInput,
    fixed_payment_term: { ...term, due_on: "2026-09-31" } })).toThrow();
});

async function boundedTest<T>(promise: Promise<T>, milliseconds = 1000): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([promise, new Promise<never>((_resolve, reject) => {
      timer = realSetTimeout(() => reject(new Error("deferred API test did not drain")), milliseconds);
    })]);
  } finally { if (timer) realClearTimeout(timer); }
}

type InvoiceApiModule = typeof import("./invoice-issuance-api");
let activeInvoiceApi!: InvoiceApiModule;
let activeOwnershipApi!: typeof import("./deal-ownership-api");
let activeClientApi!: typeof import("./client-document-register-api");
async function isolateInvoiceTestRealm(): Promise<void> {
  vi.resetModules();
  activeInvoiceApi = await import("./invoice-issuance-api");
  activeOwnershipApi = await import("./deal-ownership-api");
  activeClientApi = await import("./client-document-register-api");
}
function createInvoiceOwnerLease(...args: Parameters<InvoiceApiModule["createInvoiceOwnerLease"]>) {
  return activeInvoiceApi.createInvoiceOwnerLease(...args);
}
function createInvoiceOwnerWitnessStore(...args: Parameters<InvoiceApiModule["createInvoiceOwnerWitnessStore"]>) {
  return activeInvoiceApi.createInvoiceOwnerWitnessStore(...args);
}
function invalidateInvoiceOwnerLease(...args: Parameters<InvoiceApiModule["invalidateInvoiceOwnerLease"]>) {
  return activeInvoiceApi.invalidateInvoiceOwnerLease(...args);
}
function previewOwnedInvoice(...args: Parameters<InvoiceApiModule["previewOwnedInvoice"]>) {
  return activeInvoiceApi.previewOwnedInvoice(...args);
}
function prepareOwnedInvoice(...args: Parameters<InvoiceApiModule["prepareOwnedInvoice"]>) {
  return activeInvoiceApi.prepareOwnedInvoice(...args);
}
function issueOwnedInvoice(...args: Parameters<InvoiceApiModule["issueOwnedInvoice"]>) {
  return activeInvoiceApi.issueOwnedInvoice(...args);
}
function reconcileOwnedInvoice(...args: Parameters<InvoiceApiModule["reconcileOwnedInvoice"]>) {
  return activeInvoiceApi.reconcileOwnedInvoice(...args);
}
function loadInvoiceV2Journal(...args: Parameters<InvoiceApiModule["loadInvoiceV2Journal"]>) {
  return activeInvoiceApi.loadInvoiceV2Journal(...args);
}
function matchingInvoiceV2Journal(...args: Parameters<InvoiceApiModule["matchingInvoiceV2Journal"]>) {
  return activeInvoiceApi.matchingInvoiceV2Journal(...args);
}
function invoiceV2Request(...args: Parameters<InvoiceApiModule["invoiceV2Request"]>) {
  return activeInvoiceApi.invoiceV2Request(...args);
}
function prepareInvoiceIssuanceV3(...args: Parameters<InvoiceApiModule["prepareInvoiceIssuanceV3"]>) {
  return activeInvoiceApi.prepareInvoiceIssuanceV3(...args);
}
function issueInvoiceIssuanceV3(...args: Parameters<InvoiceApiModule["issueInvoiceIssuanceV3"]>) {
  return activeInvoiceApi.issueInvoiceIssuanceV3(...args);
}
function loadInvoiceIssuanceV3Journal(...args: Parameters<InvoiceApiModule["loadInvoiceIssuanceV3Journal"]>) {
  return activeInvoiceApi.loadInvoiceIssuanceV3Journal(...args);
}

function reconcileCurrentDocument(id = 22, reserveMode: "stock" | "on_order" = "stock") {
  return { id, kind: "invoice", number: "ERP-INV-22", status: "issued", onec_ref: null, amount: 200,
    payment_terms: null, delivery_terms: null, valid_until: "2026-09-15",
    reserve_status: reserveMode === "on_order" ? "unreserved" : "reserved", reserve_mode: reserveMode,
    version: 1, supersedes_id: null, superseded_by_id: null, replacement_reason: null,
    original_state: "issued", content_sha256: "e".repeat(64), issued_at: "2026-09-10T10:00:00" };
}
function reconcileReceipt(id = 22, reserveMode: "stock" | "on_order" = "stock") {
  const document = reconcileCurrentDocument(id, reserveMode);
  return { status: "issued", organization_id: 7, document_version: 1, content_sha256: "e".repeat(64),
    reservation_digest: reserveMode === "on_order" ? null : "f".repeat(64), replayed: false,
    document: { id: document.id, kind: document.kind, number: document.number, status: document.status,
      amount: document.amount, reserve_status: document.reserve_status, reserve_mode: document.reserve_mode,
      version: document.version, original_state: document.original_state,
      content_sha256: document.content_sha256, issued_at: document.issued_at } };
}
function draftCommand() {
  const p = preview(); p.document_id = 22;
  return prepareCommand("1", 22, input, p, [{ line_no: 1, warehouse: "W", qty: "2.00" }], "Журнал");
}

const catalogSelector = { item_id: 11, catalog_price_version_id: 31, catalog_price_digest: "d".repeat(64) };
function catalogInput(): InvoiceInput { return { ...input, pricing: [{ ...catalogSelector }] }; }
function savedOriginItem(state: "selected" | "stale_quantity" = "selected", qty = 2): InvoiceItem {
  return {
    id: 11,
    sku_id: 44,
    sku_code: "SKU",
    name: "Товар",
    qty,
    origin_selection: {
      state,
      selection_digest: "f".repeat(64),
      snapshot: {
        schema_version: 1,
        organization_id: 7,
        installation_revision: 3,
        sku_id: 44,
        sku_code: "SKU",
        qty: "2.00",
        warehouses: [{
          warehouse_id: 10,
          warehouse: "W",
          warehouse_title: "Склад W",
          qty: "2.00",
          origin_choices_digest: "a".repeat(64),
          origin_slices: [{ source_movement_id: 101, receipt_line_id: 201, qty: "2.00" }],
          metadata_rows: [{ source_movement_id: 101, receipt_line_id: 201, receipt_id: 301,
            receipt_number: "RC-301", batch_ref: "B-1", qc_decided_at: null }],
        }],
      },
    },
  };
}
function catalogPreview(values = catalogInput(), facts = { qty: "10.00", gross_unit: "100.00", vat_rate: "20.00", net: "833.33", tax: "166.67", total: "1000.00" }): InvoicePreview {
  const rawBase = preview() as InvoicePreview & { pricing?: unknown };
  const { pricing: _fixturePricing, ...base } = rawBase;
  void _fixturePricing;
  const { pricing: _requestPricing, ...responseInput } = values;
  void _requestPricing;
  const { price: _oldNetPrice, ...line } = base.lines[0] as NetInvoiceLine;
  void _oldNetPrice;
  return { ...base, ...responseInput, price_mode: "catalog_gross_v1", amount: facts.total, lines: [{ ...line, sku_id: 44,
    qty: facts.qty, gross_unit: facts.gross_unit, vat_rate: facts.vat_rate, vat_basis: "Включая НДС",
    catalog_price_version: { id: catalogSelector.catalog_price_version_id, content_digest: catalogSelector.catalog_price_digest,
      revision: 3, organization_id: 7, sku_id: 44, currency: "BYN", effective_from: "2026-08-01", source_evidence: "Утверждённая цена каталога" },
    algorithm: "gross_net_first_half_up_v1", net: facts.net, tax: facts.tax, total: facts.total }],
  } as InvoicePreview;
}

beforeEach(() => sessionStorage.clear());
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });
describe("ERP invoice exact contract", () => {
  it.each(["", "-1", "1e3", "NaN", "1.234"])("rejects invalid decimal %s", value => expect(() => exact(value)).toThrow());
  it("normalizes strings without float arithmetic", () => expect(exact("000123,4")).toBe("123.40"));
  it("accepts known zero and nullable unknown warehouse basis", () => {
    const p = preview(); p.availability.rows.push({ sku_code: "SKU", warehouse: "UNKNOWN", physical: null, reserved: "1.00", free: null }); p.availability.basis_by_warehouse.UNKNOWN = { version: null, cutoff: null };
    expect(validatePreview(p, "1", input)).toBe(p);
    expect(allocationError(p, [{ line_no: 1, warehouse: "UNKNOWN", qty: "2" }])).toMatch(/известной/);
    p.availability.rows[0].free = "0.00";
    expect(allocationError(p, [{ line_no: 1, warehouse: "W", qty: "2" }])).toMatch(/превышает/);
  });
  it.each(["-1.00", "0.00", "1.99"])("does not overallocate free=%s", free => {
    const p = preview(); p.availability.rows[0].free = free;
    expect(allocationError(p, [{ line_no: 1, warehouse: "W", qty: "2" }])).not.toBeNull();
  });
  it("aggregates the same SKU across distinct invoice lines", () => {
    const p = preview(); p.lines.push({ ...p.lines[0], line_no: 2, item_id: 12 });
    expect(allocationError(p, [{ line_no: 1, warehouse: "W", qty: "2" }, { line_no: 2, warehouse: "W", qty: "2" }])).toMatch(/превышает/);
  });
  it("rejects duplicate line/warehouse and incomplete allocations", () => {
    expect(allocationError(preview(), [{ line_no: 1, warehouse: "W", qty: "1" }, { line_no: 1, warehouse: "W", qty: "1" }])).toMatch(/Объедините/);
    expect(allocationError(preview(), [{ line_no: 1, warehouse: "W", qty: "1" }])).toMatch(/полностью/);
  });
  it.each(["organization", "deal", "price", "currency", "availability"])("rejects mismatched %s", field => {
    const p = preview();
    if (field === "organization") p.organization_id = 8;
    if (field === "deal") p.deal_id = 2;
    if (field === "price") p.lines[0].price = "101.00";
    if (field === "currency") p.currency = "USD";
    if (field === "availability") p.availability.organization_id = 8;
    expect(() => validatePreview(p, "1", input)).toThrow();
  });
  it("allows explicit negative-stock policy only without reserves and shows structured issuance shortages", async () => {
    const p = preview();
    p.availability.rows[0] = { ...p.availability.rows[0], physical: "1.00", reserved: "0.00", free: "-1.00", prohibit_negative_stock: false };
    expect(validatePreview(p, "1", input).availability?.rows[0].prohibit_negative_stock).toBe(false);
    expect(allocationError(p, [{ line_no: 1, warehouse: "W", qty: "2" }])).toBeNull();

    const withOtherReserve = preview();
    withOtherReserve.availability.rows[0] = { ...withOtherReserve.availability.rows[0], physical: "1.00", reserved: "0.01", free: "-1.01", prohibit_negative_stock: false };
    expect(allocationError(withOtherReserve, [{ line_no: 1, warehouse: "W", qty: "2" }])).toMatch(/зарезервирован/);
    const legacy = preview();
    legacy.availability.rows[0].free = "-1.00";
    expect(allocationError(legacy, [{ line_no: 1, warehouse: "W", qty: "2" }])).not.toBeNull();

    const issue: StockIssue = { code: "stock_shortage", reason: "insufficient_stock", message: "Остатка недостаточно",
      sku_code: "SKU", warehouse: "W", requested: "2.00", physical: "1.00", reserved: "0.00", reserved_other: "0.00",
      available: "1.00", shortage: "1.00" };
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({ detail: issue }, 409)));
    const pending = command();
    savePending(pending);
    await expect(issueInvoice(pending)).rejects.toMatchObject({ status: 409, uncertain: false,
      message: expect.stringContaining("Товар SKU, склад W; запрошено 2.00; доступно 1.00; дефицит 1.00; причина: недостаточно физического остатка.") });
  });
  it("keeps HTTP 403 visible instead of empty goods", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({}, 403)));
    await expect(invoiceItems("1")).rejects.toMatchObject({ status: 403 });
  });
  it("keeps HTTP 408 uncertain and retains the exact pending command", async () => {
    const pending = command(); savePending(pending);
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({ detail: "Request Timeout" }, 408)));
    await expect(issueInvoice(pending)).rejects.toMatchObject({ status: 408, uncertain: true });
    expect(loadPending("1")).toEqual(pending);
  });
  it("adapts real DealItemOut names", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response([{ id: 11, sku_id: 44, code: "SKU", title: "Товар", unit: "шт", qty: 2, unit_price: null, last_price: null, min_price: null }])));
    expect(await invoiceItems("1")).toEqual([{ id: 11, sku_id: 44, sku_code: "SKU", name: "Товар", qty: 2 }]);
  });
  it("replays the identical endpoint and full body after a lost response", async () => {
    const pending = command(); savePending(pending);
    const fetch = vi.fn().mockRejectedValueOnce(new TypeError("network")); vi.stubGlobal("fetch", fetch);
    await expect(issueInvoice(pending)).rejects.toMatchObject({ uncertain: true });
    const restored = loadPending("1")!;
    fetch.mockResolvedValueOnce(response({ ...result, replayed: true })).mockResolvedValueOnce(response([result.document]));
    expect((await issueInvoice(restored)).replayed).toBe(true);
    expect(fetch.mock.calls[0]).toEqual(fetch.mock.calls[1]);
    expect(loadPending("2")).toBeNull();
  });
  it("keeps an unverified success uncertain if scoped document list disagrees", async () => {
    const pending = command(); savePending(pending);
    const fetch = vi.fn().mockResolvedValueOnce(response(result)).mockResolvedValueOnce(response([]));
    vi.stubGlobal("fetch", fetch);
    await expect(issueInvoice(pending)).rejects.toMatchObject({ uncertain: true });
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(fetch.mock.calls[0][0]).toBe(pending.endpoint);
    expect(fetch.mock.calls[0][1]?.body).toBe(pending.body);
    expect(fetch.mock.calls[1][0]).toBe("/api/sales/deals/1/documents");
    expect(loadPending("1")).toEqual(pending);
  });
  it.each(["consumed", "released"] as const)("holds an exact recovery replay if the current reserve is %s", async reserve_status => {
    const pending = command(); savePending(pending);
    const historical = { ...result, replayed: true, document: { ...result.document, reserve_mode: "stock", reserve_status: "reserved", original_state: "issued" } };
    const current = { ...result.document, reserve_mode: "stock", reserve_status, original_state: "issued" };
    vi.stubGlobal("fetch", vi.fn()
      .mockResolvedValueOnce(response(historical))
      .mockResolvedValueOnce(response([current])));
    await expect(issueInvoice(pending, { requireCurrentState: true })).rejects.toMatchObject({ uncertain: true,
      message: expect.stringContaining("текущее состояние счёта или резерва изменилось") });
    expect(loadPending("1")).toEqual(pending);
  });
  it.each([["create", command], ["draft", draftCommand]] as const)("reconciles an exact found %s receipt and binds current document readback", async (source, makePending) => {
    const pending = makePending();
    const documentId = pending.documentId ?? 22;
    const current = reconcileCurrentDocument(documentId);
    const fetch = vi.fn()
      .mockResolvedValueOnce(response({ state: "found", receipt: reconcileReceipt(documentId), current_document: current }))
      .mockResolvedValueOnce(response([current]));
    vi.stubGlobal("fetch", fetch); savePending(pending);
    const found = await reconcileInvoice(pending);
    expect(found).toMatchObject({ state: "found", result: { document: { id: documentId }, reconciled: true } });
    expect(JSON.parse(fetch.mock.calls[0][1]!.body as string)).toEqual({
      source, document_id: source === "create" ? null : documentId, command: pending.command,
    });
    expect(fetch.mock.calls[1][0]).toBe("/api/sales/deals/1/documents");
    expect(fetch.mock.calls.map(([url, init]) => `${init?.method}:${url}`)).toEqual([
      "POST:/api/sales/deals/1/invoice-issuance/reconcile", "GET:/api/sales/deals/1/documents",
    ]);
    expect(loadPending("1")).toEqual(pending);
  });
  it.each([["create", command], ["draft", draftCommand]] as const)("treats %s not_observed as an observation only", async (source, makePending) => {
    const pending = makePending();
    const fetch = vi.fn().mockResolvedValue(response({ state: "not_observed", receipt: null, current_document: null }));
    vi.stubGlobal("fetch", fetch); savePending(pending);
    await expect(reconcileInvoice(pending)).resolves.toEqual({ state: "not_observed" });
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(fetch.mock.calls[0][0]).toBe(`/api/sales/deals/1/invoice-issuance/reconcile`);
    expect(fetch.mock.calls[0][1]?.method).toBe("POST");
    expect(loadPending("1")).toEqual(pending);
  });
  it.each([
    ["wrong source result", (document: ReturnType<typeof reconcileCurrentDocument>) => ({ state: "found", receipt: reconcileReceipt(document.id), current_document: { ...document, reserve_status: "consumed" } })],
    ["stale scoped readback", (document: ReturnType<typeof reconcileCurrentDocument>) => ({ state: "found", receipt: reconcileReceipt(document.id), current_document: document })],
  ])("holds %s without issuing or clearing the saved request", async (scenario, build) => {
    const pending = command(), current = reconcileCurrentDocument();
    const found = build(current);
    const fetch = vi.fn()
      .mockResolvedValueOnce(response(found))
      .mockResolvedValueOnce(response([{ ...current, content_sha256: "a".repeat(64) }]));
    vi.stubGlobal("fetch", fetch); savePending(pending);
    await expect(reconcileInvoice(pending)).rejects.toMatchObject({ uncertain: true });
    expect(fetch).toHaveBeenCalledTimes(scenario === "stale scoped readback" ? 2 : 1);
    expect(loadPending("1")).toEqual(pending);
  });
  it("holds reconciliation authorization and readback failures without replacing the request", async () => {
    const pending = command(); savePending(pending);
    const denied = vi.fn().mockResolvedValueOnce(response({ detail: "forbidden" }, 403)); vi.stubGlobal("fetch", denied);
    await expect(reconcileInvoice(pending)).rejects.toMatchObject({ status: 403 });
    expect(loadPending("1")).toEqual(pending);
    const current = reconcileCurrentDocument();
    const readback = vi.fn().mockResolvedValueOnce(response({ state: "found", receipt: reconcileReceipt(), current_document: current }))
      .mockResolvedValueOnce(response({ detail: "forbidden" }, 403)); vi.stubGlobal("fetch", readback);
    await expect(reconcileInvoice(pending)).rejects.toMatchObject({ status: 403, uncertain: true });
    expect(loadPending("1")).toEqual(pending);
  });
  it("detects changed pending storage and clears only its own exact record", () => {
    const pending = command(); savePending(pending);
    expect(pendingMatchesStorage(pending)).toBe(true);
    sessionStorage.setItem("erp-invoice-pending-v1:1", JSON.stringify({ ...pending, body: "changed" }));
    const changed = sessionStorage.getItem("erp-invoice-pending-v1:1");
    expect(pendingMatchesStorage(pending)).toBe(false);
    expect(clearPendingIfMatches(pending)).toBe(false);
    expect(sessionStorage.getItem("erp-invoice-pending-v1:1")).toBe(changed);
  });
  it("retains the first-draft endpoint on reload", () => {
    const p = preview(); p.document_id = 22;
    const pending = prepareCommand("1", 22, input, p, [{ line_no: 1, warehouse: "W", qty: "2" }], "Журнал");
    savePending(pending);
    expect(loadPending("1")?.endpoint).toBe("/api/sales/documents/22/issue");
    expect(JSON.parse(pending.body)).not.toHaveProperty("kind");
  });
});

describe("catalog gross invoice transport", () => {
  it("sends only the exact catalog reference; price_mode remains response-only", async () => {
    const values = catalogInput(), p = catalogPreview(values);
    p.availability!.rows[0].physical = "21.00"; p.availability!.rows[0].free = "20.00";
    expect(p).not.toHaveProperty("pricing");
    const fetch = vi.fn().mockResolvedValue(response(p)); vi.stubGlobal("fetch", fetch);
    expect(await previewInvoice("1", values)).toBe(p);
    const body = JSON.parse(fetch.mock.calls[0][1].body as string);
    expect(body.pricing).toEqual([catalogSelector]);
    expect(body).not.toHaveProperty("price_mode");
    const pending = prepareCommand("1", undefined, values, p, [{ line_no: 1, warehouse: "W", qty: "10.00" }], "Проверен журнал");
    expect(JSON.parse(pending.body).pricing).toEqual([catalogSelector]);
  });

  it.each([
    ["10.00", "100.00", "20.00", "833.33", "166.67", "1000.00"],
    ["3.00", "125.00", "20.00", "312.50", "62.50", "375.00"],
    ["3.00", "100.01", "20.00", "250.03", "50.00", "300.03"],
    ["1.01", "0.50", "20.00", "0.43", "0.08", "0.51"],
    ["0.01", "0.01", "20.00", "0.00", "0.00", "0.00"],
    ["2.50", "125.00", "0.00", "312.50", "0.00", "312.50"],
    ["1.01", "0.50", "100.00", "0.26", "0.25", "0.51"],
  ])("validates catalog gross arithmetic %s × %s at VAT %s", (qty, gross, rate, net, tax, total) => {
    const values = catalogInput();
    const p = catalogPreview(values, { qty, gross_unit: gross, vat_rate: rate, net, tax, total });
    expect(validatePreview(p, "1", values)).toBe(p);
  });

  it.each(["selector ID", "version id", "revision", "digest", "organization", "currency", "future date", "algorithm", "sums", "SKU binding", "legacy price", "source evidence", "VAT limit", "overflow"])("rejects tampered catalog facts: %s", field => {
    const values = catalogInput();
    const p = catalogPreview(values);
    const line = p.lines[0] as Record<string, unknown>;
    const version = line.catalog_price_version as Record<string, unknown>;
    if (field === "selector ID") Object.assign(values.pricing[0], { catalog_price_version_id: 0 });
    if (field === "version id") version.id = 32;
    if (field === "revision") version.revision = 0;
    if (field === "digest") version.content_digest = "e".repeat(64);
    if (field === "organization") version.organization_id = 8;
    if (field === "currency") version.currency = "USD";
    if (field === "future date") version.effective_from = "2026-09-11";
    if (field === "algorithm") line.algorithm = "other";
    if (field === "sums") line.tax = "166.66";
    if (field === "SKU binding") version.sku_id = 45;
    if (field === "legacy price") line.price = "100.00";
    if (field === "source evidence") version.source_evidence = "  ";
    if (field === "overflow") line.gross_unit = "999999999999.99";
    if (field === "VAT limit") line.vat_rate = "100.01";
    expect(() => validatePreview(p, "1", values)).toThrow();
  });

  it("rejects catalog line aggregates at the backend amount limit", () => {
    const values = catalogInput();
    const secondSelector = { item_id: 12, catalog_price_version_id: 32, catalog_price_digest: "e".repeat(64) };
    values.pricing.push(secondSelector);
    const p = catalogPreview(catalogInput(), { qty: "1.00", gross_unit: "600000000000.00", vat_rate: "0.00", net: "600000000000.00", tax: "0.00", total: "600000000000.00" });
    const first = p.lines[0] as Record<string, unknown>;
    const firstVersion = first.catalog_price_version as Record<string, unknown>;
    const secondVersion = { ...firstVersion, id: 32, content_digest: secondSelector.catalog_price_digest, sku_id: 45 };
    p.lines.push({ ...first, line_no: 2, item_id: 12, sku_id: 45, catalog_price_version: secondVersion } as unknown as InvoicePreview["lines"][number]);
    p.amount = "0.00";
    expect(() => validatePreview(p, "1", values)).toThrow();
  });

  it("rejects incomplete mixed previews and hybrid commands without sending", async () => {
    const mixed = { ...catalogInput(), pricing: [...catalogInput().pricing, { item_id: 12, unit_price_net: "1.00", vat_rate: "0.00" }] };
    const hybrid = { ...catalogInput(), pricing: [{ ...catalogSelector, unit_price_net: "1.00", vat_rate: "0.00" }] };
    const requestMode = { ...catalogInput(), price_mode: "catalog_gross_v1" } as InvoiceInput;
    expect(() => validatePreview(catalogPreview(), "1", mixed)).toThrow();
    expect(() => prepareCommand("1", undefined, mixed, catalogPreview(), [], "")).toThrow();
    expect(() => validatePreview(catalogPreview(), "1", hybrid)).toThrow();
    expect(() => prepareCommand("1", undefined, requestMode, catalogPreview(), [], "")).toThrow();
    const fetch = vi.fn(); vi.stubGlobal("fetch", fetch);
    await expect(previewInvoice("1", hybrid)).rejects.toThrow();
    await expect(previewInvoice("1", requestMode)).rejects.toThrow();
    expect(fetch).not.toHaveBeenCalled();

    const malformed = command();
    malformed.command.pricing = hybrid.pricing;
    malformed.body = JSON.stringify({ kind: "invoice", ...malformed.command });
    expect(() => savePending(malformed)).toThrow();
    sessionStorage.setItem("erp-invoice-pending-v1:1", JSON.stringify(malformed));
    expect(() => loadPending("1")).toThrow(/повреждён/);
    await expect(issueInvoice(malformed)).rejects.toThrow();
    expect(fetch).not.toHaveBeenCalled();
  });

  it("freezes catalog selector and body through reload and a lost reply", async () => {
    const values = catalogInput();
    const p = catalogPreview(values);
    p.availability!.rows[0].physical = "21.00"; p.availability!.rows[0].free = "20.00";
    const pending = prepareCommand("1", undefined, values, p, [{ line_no: 1, warehouse: "W", qty: "10.00" }], "Проверен журнал");
    expect(JSON.parse(pending.body)).not.toHaveProperty("price_mode");
    expect(JSON.parse(pending.body).pricing).toEqual([catalogSelector]);
    savePending(pending);
    const fetch = vi.fn().mockRejectedValueOnce(new TypeError("network")); vi.stubGlobal("fetch", fetch);
    await expect(issueInvoice(pending)).rejects.toMatchObject({ uncertain: true });
    const restored = loadPending("1")!;
    fetch.mockResolvedValueOnce(response({ ...result, document: { ...result.document, amount: 1000 } }))
      .mockResolvedValueOnce(response([{ ...result.document, amount: 1000 }]));
    expect((await issueInvoice(restored)).document.amount).toBe(1000);
    expect(fetch.mock.calls[0]).toEqual(fetch.mock.calls[1]);
    expect(restored.body).toBe(pending.body);
    expect(loadPending("1")?.body).toBe(pending.body);
  });
});


it.each(["reserved", "fake_digest", "wrong_mode"])("rejects contradictory on-order response: %s", async variant => {
  const values = { ...input, reserve_mode: "on_order" as const };
  const p = { ...preview(), reserve_mode: "on_order" as const, availability: null };
  expect(validatePreview(p, "1", values)).toBe(p);
  const pending = prepareCommand("1", undefined, values, p, [], "");
  const issued = { ...result, reservation_digest: null as string | null, document: { ...result.document, reserve_mode: "on_order", reserve_status: "unreserved" } };
  if (variant === "reserved") issued.document.reserve_status = "reserved";
  if (variant === "fake_digest") issued.reservation_digest = "f".repeat(64);
  if (variant === "wrong_mode") issued.document.reserve_mode = "stock";
  savePending(pending);
  const fetch = vi.fn().mockResolvedValue(response(issued));
  vi.stubGlobal("fetch", fetch);
  await expect(issueInvoice(pending)).rejects.toMatchObject({ uncertain: true });
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch.mock.calls[0][0]).toBe(pending.endpoint);
  expect(fetch.mock.calls[0][1]?.body).toBe(pending.body);
  expect(loadPending("1")).toEqual(pending);
});


function mixedFacts(catalogFirst = false) {
  const netId = catalogFirst ? 12 : 11, catalogId = catalogFirst ? 11 : 12;
  const selector = { ...catalogSelector, item_id: catalogId };
  const values: InvoiceInput = { ...input, pricing: [
    { item_id: netId, unit_price_net: "100.00", vat_rate: "20.00" }, selector,
  ] };
  const gross = catalogPreview({ ...input, pricing: [selector] },
    { qty: "3.00", gross_unit: "100.00", vat_rate: "20.00", net: "250.00", tax: "50.00", total: "300.00" });
  const catalogLine = { ...gross.lines[0], item_id: catalogId, sku_code: "CAT", catalog_price_selected_on: "2026-08-15" };
  const netLine = { ...preview().lines[0], item_id: netId, sku_code: "NET", qty: "3.00", price: "100.00",
    vat_rate: "20.00", net: "300.00", tax: "60.00", total: "360.00" };
  const p: InvoicePreview = { ...gross, price_mode: "mixed_v1", amount: "660.00",
    lines: (catalogFirst ? [catalogLine, netLine] : [netLine, catalogLine]).map((line, index) => ({ ...line, line_no: index + 1 })),
    availability: { ...preview().availability, rows: ["NET", "CAT"].map(sku_code =>
      ({ sku_code, warehouse: "W", physical: "10.00", reserved: "0.00", free: "10.00" })) },
  };
  return { values, p };
}

describe("invoice source selection binding", () => {
  it("requires the preview to name the exact saved selection for item, organization and quantity", () => {
    const item = savedOriginItem();
    const p = preview();
    p.lines[0] = { ...p.lines[0], origin_selection_version: 1, origin_selection_digest: item.origin_selection!.selection_digest };
    expect(validatePreview(p, "1", input, undefined, [item])).toBe(p);

    const wrongDigest = { ...p, lines: [{ ...p.lines[0], origin_selection_digest: "e".repeat(64) }] };
    expect(() => validatePreview(wrongDigest, "1", input, undefined, [item])).toThrow();
    const noMarker = { ...p, lines: [{ ...p.lines[0] }] };
    delete (noMarker.lines[0] as unknown as Record<string, unknown>).origin_selection_version;
    delete (noMarker.lines[0] as unknown as Record<string, unknown>).origin_selection_digest;
    expect(() => validatePreview(noMarker, "1", input, undefined, [item])).toThrow();
    const wrongQty = { ...p, lines: [{ ...p.lines[0], qty: "3.00" }] };
    expect(() => validatePreview(wrongQty, "1", input, undefined, [item])).toThrow();
    expect(() => validatePreview(p, "1", input, undefined, [savedOriginItem("selected", 3)])).toThrow();
  });

  it("freezes only the saved warehouse and exact source slices into the stock issue", () => {
    const item = savedOriginItem();
    const p = preview();
    p.lines[0] = { ...p.lines[0], origin_selection_version: 1, origin_selection_digest: item.origin_selection!.selection_digest };
    const slices = [{ source_movement_id: 101, receipt_line_id: 201, qty: "2.00" }];
    const allocations: Allocation[] = [{ line_no: 1, warehouse: "W", qty: "2.00", origin_slices: slices }];
    expect(allocationError(p, allocations, [item])).toBeNull();
    const pending = prepareCommand("1", undefined, input, p, allocations, "Проверен журнал", [item]);
    expect(JSON.parse(pending.body).allocations).toEqual(allocations);

    for (const changed of [
      [{ ...allocations[0], warehouse: "OTHER" }],
      [{ ...allocations[0], qty: "1.99" }],
      [{ ...allocations[0], origin_slices: [{ ...slices[0], source_movement_id: 102 }] }],
      [{ line_no: 1, warehouse: "W", qty: "2.00" }],
    ]) {
      expect(allocationError(p, changed, [item])).not.toBeNull();
      expect(() => prepareCommand("1", undefined, input, p, changed, "Проверен журнал", [item])).toThrow();
    }

    const mutableSlices = [{ source_movement_id: 101, receipt_line_id: 201, qty: "2.00" }];
    const frozen = prepareCommand("1", undefined, input, p,
      [{ line_no: 1, warehouse: "W", qty: "2.00", origin_slices: mutableSlices }], "Проверен журнал", [item]);
    mutableSlices[0].qty = "1.00";
    mutableSlices[0].source_movement_id = 999;
    const expectedSlices = [{ source_movement_id: 101, receipt_line_id: 201, qty: "2.00" }];
    expect(frozen.command.allocations[0].origin_slices).toEqual(expectedSlices);
    expect(JSON.parse(frozen.body).allocations[0].origin_slices).toEqual(expectedSlices);
  });

  it("keeps unselected legacy lines separate and allows on-order without origin markers", () => {
    const legacy = preview();
    legacy.lines[0] = { ...legacy.lines[0], origin_selection_version: 1, origin_selection_digest: "f".repeat(64) };
    expect(() => validatePreview(legacy, "1", input)).toThrow();
    expect(() => validatePreview(legacy, "1", input, undefined, [{ id: 11, sku_id: 44,
      sku_code: "SKU", name: "Товар", qty: 2 }])).toThrow();

    const values = { ...input, reserve_mode: "on_order" as const };
    const onOrder = { ...preview(), ...values, reserve_mode: "on_order" as const, availability: null,
      amount: "300.00", lines: [{ ...preview().lines[0], qty: "3.00", net: "300.00", total: "300.00" }] };
    const staleItem = savedOriginItem("stale_quantity", 3);
    expect(validatePreview(onOrder, "1", values)).toBe(onOrder);
    expect(validatePreview(onOrder, "1", values, undefined, [staleItem])).toBe(onOrder);
    const markedOnOrder = { ...onOrder, lines: [{ ...onOrder.lines[0],
      origin_selection_version: 1, origin_selection_digest: staleItem.origin_selection!.selection_digest }] };
    expect(() => validatePreview(markedOnOrder, "1", values)).toThrow();
    expect(() => validatePreview(markedOnOrder, "1", values, undefined, [staleItem])).toThrow();
    const pending = prepareCommand("1", undefined, values, onOrder, [], "", [staleItem]);
    expect(pending.command.allocations).toEqual([]);
    expect(JSON.parse(pending.body).allocations).toEqual([]);
    expect(JSON.stringify(pending.body)).not.toContain("origin_slices");
  });
});

describe("mixed invoice exact contract", () => {
  it.each([false, true])("decodes 660 with corresponding item modes, catalog first=%s", catalogFirst => {
    const { values, p } = mixedFacts(catalogFirst);
    expect(validatePreview(p, "1", values)).toBe(p);
    values.pricing.reverse();
    expect(validatePreview(p, "1", values)).toBe(p);
    const prepared = prepareCommand("1", undefined, values, p,
      p.lines.map(row => ({ line_no: row.line_no, warehouse: "W", qty: "3.00" })), "Проверен журнал");
    expect(prepared.command.pricing).toEqual(values.pricing);
    expect(JSON.parse(prepared.body)).not.toHaveProperty("price_mode");
    expect(prepared.command.pricing).toHaveLength(2);
  });
  it.each(["marker", "net", "tax", "total", "gross", "mode_swap", "missing", "duplicate", "sum", "selected_on"])("rejects mixed tampering: %s", field => {
    const { values, p } = mixedFacts();
    const net = p.lines[0] as unknown as Record<string, unknown>;
    const gross = p.lines[1] as unknown as Record<string, unknown>;
    if (field === "marker") p.price_mode = "catalog_gross_v1";
    if (field === "net") net.net = "299.99";
    if (field === "tax") net.tax = "59.99";
    if (field === "total") net.total = "359.99";
    if (field === "gross") gross.total = "300.01";
    if (field === "mode_swap") Object.assign(net, { gross_unit: "100.00", catalog_price_version: gross.catalog_price_version });
    if (field === "missing") p.lines.pop();
    if (field === "duplicate") values.pricing[1] = { ...values.pricing[0] };
    if (field === "sum") p.amount = "659.99";
    if (field === "selected_on") gross.catalog_price_selected_on = "not-a-date";
    expect(() => validatePreview(p, "1", values)).toThrow();
  });
  it("keeps a mixed command exact across loss, reload and retry", async () => {
    const { values, p } = mixedFacts();
    const pending = prepareCommand("1", undefined, values, p,
      p.lines.map(row => ({ line_no: row.line_no, warehouse: "W", qty: "3.00" })), "Проверен журнал");
    savePending(pending);
    const fetch = vi.fn().mockRejectedValueOnce(new TypeError("response lost")); vi.stubGlobal("fetch", fetch);
    await expect(issueInvoice(pending)).rejects.toMatchObject({ uncertain: true });
    const restored = loadPending("1")!;
    expect(restored).toEqual(pending);
    fetch.mockResolvedValueOnce(response({ ...result, document: { ...result.document, amount: 660 }, replayed: true }))
      .mockResolvedValueOnce(response([{ ...result.document, amount: 660 }]));
    expect((await issueInvoice(restored)).replayed).toBe(true);
    expect(fetch.mock.calls[0]).toEqual(fetch.mock.calls[1]);
  });
  it("keeps mixed on-order mode without stock claims", () => {
    const { values, p } = mixedFacts();
    values.reserve_mode = "on_order"; p.reserve_mode = "on_order"; p.availability = null;
    const pending = prepareCommand("1", undefined, values, p, [], "");
    expect(pending.command.allocations).toEqual([]);
    expect(pending.command.unreserved_confirmed).toBe(true);
    expect(pending.command).not.toHaveProperty("journal_complete");
    savePending(pending); expect(loadPending("1")).toEqual(pending);
  });
});


// Python json.dumps(sort_keys=True, ensure_ascii=False), with server defaults.
const ownedContext: DealCatalogPriceContextV2 = {
  version: 2, current_principal: "app_user:71", organization_id: 7, installation_revision: 3,
  deal_id: 1, deal_identity: { id: 1, crm_client_id: null, crm_contact_id: null, counterparty_id: 9, branch_id: null, owner_id: 8 },
  as_of: "2026-11-09", edit_token: "a".repeat(64), catalog_price_currency: null,
  organization_default_currency: "BYN", organization_default_revision: 2, currency: "BYN",
  currency_source: "organization", currency_active: true, available_currencies: [{ code: "BYN", title: "Рубль" }],
};
beforeEach(async () => { await isolateInvoiceTestRealm(); });
const ownedItems: readonly InvoiceItem[] = [{ id: 11, sku_id: 44, sku_code: "SKU", name: "Товар", qty: 2 }];
function ownedLease(store = createInvoiceOwnerWitnessStore(), context = ownedContext) {
  return createInvoiceOwnerLease(context, () => true, store);
}
function ownedResponse(value: unknown, status = 200) {
  return new Response(JSON.stringify(value), { status, headers: { "content-type": "application/json", "cache-control": "private, no-store" } });
}
function ownedEnvelope(lease: InvoiceOwnerLease) {
  return { version: 2, context: { current_principal: lease.context.expected_principal,
    organization_id: lease.context.organization_id, installation_revision: lease.context.installation_revision,
    deal_identity: lease.context.expected_deal_identity } };
}
async function ownedCommand(lease: InvoiceOwnerLease, mode: "stock" | "on_order" = "stock", documentId?: number) {
  const p: InvoicePreview = { ...preview(), document_id: documentId ?? null,
    ...(mode === "on_order" ? { reserve_mode: mode, availability: null } : {}) };
  return prepareOwnedInvoice(lease, documentId, { ...input, ...(mode === "on_order" ? { reserve_mode: mode } : {}) }, p,
    mode === "stock" ? [{ line_no: 1, warehouse: "W", qty: "2.00" }] : [], mode === "stock" ? "Проверен журнал" : "", ownedItems);
}
function ownedIssued(lease: InvoiceOwnerLease, entry: InvoiceV2Journal) {
  return { ...ownedEnvelope(lease), request_key: JSON.parse(entry.request.body).command.request_key,
    request_hash: entry.request.requestHash, result: reconcileReceipt(entry.request.documentId ?? 22) };
}
function ownedStorageKey() { return Array.from({ length: sessionStorage.length }, (_, i) => sessionStorage.key(i)!).find(key => key.startsWith("erp-invoice-owned-v2:"))!; }
function ownedV3Wire(lease: InvoiceOwnerLease, requestKey = "test-v3-request-key") {
  return { version: 3, context: lease.context, source: "create", document_id: null,
    command: { document_id: null, reserve_mode: "on_order",
      organization_id: lease.context.organization_id, currency: "BYN", document_date: "2026-11-09", valid_until: "2026-11-15",
      pricing: [{ item_id: 11, unit_price_net: "100.00", vat_rate: "20.00" }], pricing_evidence: "Synthetic source",
      request_key: requestKey, expected_document_version: 1, expected_basis_digest: "a".repeat(64), allocations: [],
      evidence: null, journal_complete: null, unreserved_confirmed: true }, follow_up: null };
}
async function prepareOwnedV3(lease: InvoiceOwnerLease, requestKey = "test-v3-request-key") {
  return prepareInvoiceIssuanceV3(lease, ownedV3Wire(lease, requestKey));
}
function ownedOrganizationSnapshot(lease: InvoiceOwnerLease) {
  return { deal_id: lease.context.expected_deal_identity.id, number: "SYN-1", counterparty: "Synthetic buyer", owner_id: 8, documents: [] };
}
function ownedClientClaim(lease: InvoiceOwnerLease) {
  const client = { id: 12, name: "Exact synthetic buyer", unp: "123", revision: 1, is_active: true, merged_into_id: null };
  return { counterparty_id: client.id,
    expected_snapshot: { organization_id: lease.context.organization_id,
      deal: { id: lease.context.expected_deal_identity.id, number: "SYN-1", counterparty: "Display", owner_id: 8 },
      client, documents: [] },
    evidence: "Synthetic client source" };
}

describe("G03 invoice v2 owned transport", () => {
  beforeEach(() => vi.spyOn(crypto, "randomUUID").mockReturnValue("01234567-89ab-4cde-8f01-23456789abcd"));
  afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); });

  it("accepts a valid bound preview envelope for the exact synthetic item without a journal or UUID", async () => {
    const lease = ownedLease(), expected = preview();
    const fetcher = vi.fn().mockResolvedValue(ownedResponse({ ...ownedEnvelope(lease), preview: expected })); vi.stubGlobal("fetch", fetcher);
    expect(await previewOwnedInvoice(lease, input, undefined, ownedItems)).toEqual(expected);
    expect(fetcher).toHaveBeenCalledTimes(1); expect(fetcher.mock.calls[0][0]).toBe(`/api/sales/deals/${lease.context.expected_deal_identity.id}/invoice-preview-v2`);
    expect(JSON.parse(fetcher.mock.calls[0][1].body)).toEqual({ context: lease.context, command: { ...input, document_id: null } });
    expect(crypto.randomUUID).not.toHaveBeenCalled(); expect(sessionStorage.length).toBe(0);
  });

  it.each([
    ["stock", undefined, "7e35d8504ba15463b7d5f080713437590d43ee70b57c07518c071784526d9aab"],
    ["stock", 22, "432d004213c3da1c8d1d5bae0372c3fc6d1bc36e486a1fff82f8df196b1d7bce"],
    ["on_order", undefined, "6a4b251bde63acade9c4e484f62d7447932a3ff6aa9739fc8f50f473b6f12c2e"],
  ] as const)("freezes Python hash and exact envelope for %s document %s", async (mode, doc, hash) => {
    const lease = ownedLease(), fetcher = vi.fn(); vi.stubGlobal("fetch", fetcher);
    const entry = await ownedCommand(lease, mode, doc), body = JSON.parse(entry.request.body);
    expect(entry.request.requestHash).toBe(hash); expect(entry.phase).toBe("prepared");
    expect(body.context).toEqual({ version: 2, expected_principal: "app_user:71", organization_id: 7, installation_revision: 3, expected_deal_identity: ownedContext.deal_identity });
    expect(body.source).toBe(doc === undefined ? "create" : "draft"); expect(body.document_id).toBe(doc ?? null);
    expect(entry.request.endpoint).toBe(`/api/sales/deals/${lease.context.expected_deal_identity.id}/invoice-issuance-v2`);
    expect(loadInvoiceV2Journal(lease, "issuance", doc ?? null)).toEqual(entry); expect(fetcher).not.toHaveBeenCalled();
    expect(sessionStorage.getItem(`erp-invoice-pending-v1:${lease.context.expected_deal_identity.id}`)).toBeNull();
  });

  it.each(["current_principal", "organization_id", "installation_revision", "owner_id", "crm_client_id", "crm_contact_id", "counterparty_id", "branch_id", "id"])("rejects a preview with mismatched %s", async field => {
    const lease = ownedLease(), envelope = ownedEnvelope(lease);
    const context = { ...envelope.context, deal_identity: { ...envelope.context.deal_identity } };
    if (field in context.deal_identity) Object.assign(context.deal_identity, { [field]: 99 });
    else Object.assign(context, { [field]: field === "current_principal" ? "app_user:72" : 99 });
    const fetcher = vi.fn().mockResolvedValue(ownedResponse({ ...envelope, context, preview: preview() })); vi.stubGlobal("fetch", fetcher);
    await expect(previewOwnedInvoice(lease, input, undefined, ownedItems)).rejects.toThrow();
    expect(fetcher).toHaveBeenCalledTimes(1); expect(fetcher.mock.calls[0][0]).toBe(`/api/sales/deals/${lease.context.expected_deal_identity.id}/invoice-preview-v2`);
  });

  it.each([403, 409])("records definite initial %s without changing the original facts", async status => {
    const lease = ownedLease(), entry = await ownedCommand(lease);
    const fetcher = vi.fn().mockResolvedValue(ownedResponse({ detail: "denied" }, status)); vi.stubGlobal("fetch", fetcher);
    await expect(issueOwnedInvoice(lease, entry)).rejects.toMatchObject({ status });
    expect(matchingInvoiceV2Journal(lease, entry.request)).toMatchObject({ phase: "rejected", request: entry.request });
    expect(fetcher).toHaveBeenCalledTimes(1); expect(fetcher.mock.calls[0][1]).toMatchObject({ body: entry.request.body, credentials: "same-origin", redirect: "error", cache: "no-store" });
  });

  it("holds unknown through denied reconciliation and not_observed without issuing again", async () => {
    const lease = ownedLease(), entry = await ownedCommand(lease), request = JSON.parse(entry.request.body);
    const fetcher = vi.fn().mockRejectedValueOnce(new TypeError("lost")); vi.stubGlobal("fetch", fetcher);
    await expect(issueOwnedInvoice(lease, entry)).rejects.toThrow();
    const unknown = loadInvoiceV2Journal(lease, "issuance")!; expect(unknown.phase).toBe("unknown");
    fetcher.mockResolvedValueOnce(ownedResponse({}, 403)); await expect(reconcileOwnedInvoice(lease, unknown)).rejects.toMatchObject({ status: 403 });
    fetcher.mockResolvedValueOnce(ownedResponse({ ...ownedEnvelope(lease), request_key: request.command.request_key, request_hash: entry.request.requestHash,
      state: "not_observed", receipt: null, current_document: null }));
    expect(await reconcileOwnedInvoice(lease, unknown)).toEqual({ state: "not_observed" });
    expect(loadInvoiceV2Journal(lease, "issuance")).toEqual(unknown);
    expect(fetcher.mock.calls.filter(([url]) => url.endsWith("invoice-issuance-v2"))).toHaveLength(1);
    expect(fetcher.mock.calls.every(([, init]) => init.body === entry.request.body)).toBe(true);
    expect(crypto.randomUUID).toHaveBeenCalledTimes(1);
  });

  it("reconciles a dated invoice using the normalized Python request hash after a lost response", async () => {
    const lease = ownedLease();
    const term = { due_on: "2026-09-30", basis: "Договор 12" };
    const documentPreview = { ...preview(), fixed_payment_term: term,
      payment_terms: "Полная оплата не позднее 30.09.2026. Основание — Договор 12." };
    const entry = await prepareOwnedInvoice(lease, undefined, { ...input, fixed_payment_term: { ...term, basis: "  Договор 12  " } },
      documentPreview, [{ line_no: 1, warehouse: "W", qty: "2.00" }], "Проверен журнал", ownedItems);
    const hash = "b21581a45c89e176cbed1e974957269f6516dfab65db2ab70b92eb916c475eb0";
    expect(entry.request.requestHash).toBe(hash);
    const command = JSON.parse(entry.request.body).command;
    expect(command.fixed_payment_term).toEqual(term);
    const current = reconcileCurrentDocument();
    const fetcher = vi.fn().mockRejectedValueOnce(new TypeError("lost response"))
      .mockResolvedValueOnce(ownedResponse({ ...ownedEnvelope(lease), request_key: command.request_key,
        request_hash: hash, state: "found", receipt: reconcileReceipt(), current_document: current }))
      .mockResolvedValueOnce(ownedResponse([current]));
    vi.stubGlobal("fetch", fetcher);
    await expect(issueOwnedInvoice(lease, entry)).rejects.toThrow();
    const saved = loadInvoiceV2Journal(lease, "issuance")!;
    expect(saved.phase).toBe("unknown");
    await expect(reconcileOwnedInvoice(lease, saved)).resolves.toMatchObject({ state: "found" });
    expect(fetcher.mock.calls.filter(([url]) => url.endsWith("invoice-issuance-v2"))).toHaveLength(1);
  });

  it("records late ACK in original slot without nested GET and rejects a concurrent second send", async () => {
    const lease = ownedLease(), entry = await ownedCommand(lease); let release!: (value: Response) => void, entered!: () => void, didRelease = false;
    const called = new Promise<void>(resolve => { entered = resolve; });
    const fetcher = vi.fn(() => { entered(); return new Promise<Response>(resolve => { release = resolve; }); }); vi.stubGlobal("fetch", fetcher);
    const first = issueOwnedInvoice(lease, entry).catch(error => error);
    const finish = () => { if (!didRelease && release) { didRelease = true; release(ownedResponse(ownedIssued(lease, entry))); } };
    try {
      await boundedTest(called);
      expect(JSON.parse(sessionStorage.getItem(ownedStorageKey())!).phase).toBe("dispatched");
      await expect(issueOwnedInvoice(lease, entry)).rejects.toThrow("выполняется");
      invalidateInvoiceOwnerLease(lease); finish();
      expect(await boundedTest(first)).toBeInstanceOf(Error); expect(fetcher).toHaveBeenCalledTimes(1);
      expect(JSON.parse(sessionStorage.getItem(ownedStorageKey())!)).toMatchObject({ phase: "confirmed", request: entry.request, result: reconcileReceipt() });
    } finally {
      finish();
      await boundedTest(first).catch(() => undefined);
    }
  });

  it.each(["missing", "changed"])("retains provider witness after %s slot and late ACK without overwrite", async fault => {
    const store = createInvoiceOwnerWitnessStore(), lease = ownedLease(store), entry = await ownedCommand(lease);
    let release!: (value: Response) => void, entered!: () => void, didRelease = false;
    const called = new Promise<void>(resolve => { entered = resolve; });
    const fetcher = vi.fn(() => { entered(); return new Promise<Response>(resolve => { release = resolve; }); }); vi.stubGlobal("fetch", fetcher);
    const outcome = issueOwnedInvoice(lease, entry).catch(error => error);
    const key = ownedStorageKey(), newer = JSON.stringify({ opaque: "another-writer" });
    const finish = () => { if (!didRelease && release) { didRelease = true; release(ownedResponse(ownedIssued(lease, entry))); } };
    try {
      await boundedTest(called);
      if (fault === "missing") sessionStorage.removeItem(key); else sessionStorage.setItem(key, newer);
      invalidateInvoiceOwnerLease(lease); finish();
      expect(await boundedTest(outcome)).toBeInstanceOf(Error); expect(sessionStorage.getItem(key)).toBe(fault === "missing" ? null : newer);
      const reopened = ownedLease(store); expect(() => loadInvoiceV2Journal(reopened, "issuance")).toThrow();
      await expect(ownedCommand(reopened)).rejects.toThrow(); expect(crypto.randomUUID).toHaveBeenCalledTimes(1); expect(fetcher).toHaveBeenCalledTimes(1);
    } finally {
      finish();
      await boundedTest(outcome).catch(() => undefined);
    }
  });

  it("fails before fetch when actual sessionStorage setItem cannot record dispatch", async () => {
    const lease = ownedLease(), entry = await ownedCommand(lease), key = ownedStorageKey(), raw = sessionStorage.getItem(key);
    const spy = vi.spyOn(Object.getPrototypeOf(sessionStorage), "setItem").mockImplementation(() => { throw new Error("storage unavailable"); });
    const fetcher = vi.fn(); vi.stubGlobal("fetch", fetcher);
    try { await expect(issueOwnedInvoice(lease, entry)).rejects.toThrow(); expect(fetcher).not.toHaveBeenCalled(); expect(sessionStorage.getItem(key)).toBe(raw); }
    finally { spy.mockRestore(); }
  });

  it("bounds a stalled response body and retains the dispatched request as unknown", async () => {
    const lease = ownedLease(), entry = await ownedCommand(lease); let entered!: () => void, bodyReadStarted!: () => void,
      releaseText!: (value: string) => void, markBodyDrained!: () => void;
    let bodyStarted = false;
    const called = new Promise<void>(resolve => { entered = resolve; });
    const bodyRead = new Promise<void>(resolve => { bodyReadStarted = resolve; });
    const bodyDrained = new Promise<void>(resolve => { markBodyDrained = resolve; });
    const fetcher = vi.fn(async () => { entered(); return { ok: true, status: 201, headers: new Headers({ "cache-control": "private, no-store" }),
      text: () => { bodyStarted = true; return new Promise<string>(resolve => {
        releaseText = value => { resolve(value); markBodyDrained(); };
        bodyReadStarted();
      }); } } as Response; }); vi.stubGlobal("fetch", fetcher); vi.useFakeTimers();
    const outcome = issueOwnedInvoice(lease, entry).catch(error => error);
    try {
      await boundedTest(called);
      await boundedTest(bodyRead);
      await vi.advanceTimersByTimeAsync(15001);
      expect(await outcome).toMatchObject({ status: 408, uncertain: true });
      expect(loadInvoiceV2Journal(lease, "issuance")).toMatchObject({ phase: "unknown", request: entry.request }); expect(fetcher).toHaveBeenCalledTimes(1);
    } finally {
      try {
        if (bodyStarted) {
          releaseText?.("");
          await boundedTest(bodyDrained);
        }
        await boundedTest(outcome);
      } finally { vi.useRealTimers(); }
    }
  });

  it.each(["request_key", "request_hash", "content_sha256"])("rejects mismatched receipt %s without a follow-up GET", async field => {
    const lease = ownedLease(), entry = await ownedCommand(lease), issued = ownedIssued(lease, entry);
    if (field === "content_sha256") issued.result.document.content_sha256 = "0".repeat(64);
    else Object.assign(issued, { [field]: field === "request_key" ? "different-key" : "0".repeat(64) });
    const fetcher = vi.fn().mockResolvedValue(ownedResponse(issued)); vi.stubGlobal("fetch", fetcher);
    await expect(issueOwnedInvoice(lease, entry)).rejects.toThrow(); expect(fetcher).toHaveBeenCalledTimes(1);
    expect(loadInvoiceV2Journal(lease, "issuance")).toMatchObject({ phase: "unknown", request: entry.request });
  });

  it.each(["invoice", "ownership"])("keeps opaque legacy %s key untouched and never creates a v2 UUID", async kind => {
    const key = `${kind === "invoice" ? "erp-invoice-pending-v1" : "erp-deal-ownership-pending-v1"}:${ownedContext.deal_id}`;
    sessionStorage.setItem(key, "opaque old command"); const lease = ownedLease();
    await expect(ownedCommand(lease)).rejects.toThrow(); expect(sessionStorage.getItem(key)).toBe("opaque old command"); expect(crypto.randomUUID).not.toHaveBeenCalled();
  });

  it("does not adopt a foreign principal journal or revive an expired lease", async () => {
    const store = createInvoiceOwnerWitnessStore(), a = ownedLease(store), entry = await ownedCommand(a);
    invalidateInvoiceOwnerLease(a); const b = ownedLease(store, { ...ownedContext, current_principal: "app_user:72" });
    expect(() => loadInvoiceV2Journal(b, "issuance")).toThrow(); await expect(ownedCommand(b)).rejects.toThrow();
    const fetcher = vi.fn(); vi.stubGlobal("fetch", fetcher);
    await expect(invoiceV2Request(a, entry.request.endpoint, entry.request.body, true)).rejects.toThrow(); expect(fetcher).not.toHaveBeenCalled();
    expect(loadInvoiceV2Journal(ownedLease(store), "issuance")!.request).toEqual(entry.request); expect(crypto.randomUUID).toHaveBeenCalledTimes(1);
  });
});


describe("G03 invoice v2 independent source regression oracles", () => {
  afterEach(() => vi.restoreAllMocks());
  it("matches Python code-point sorting for a single line allocated to BMP and astral warehouses", async () => {
    vi.spyOn(crypto, "randomUUID").mockReturnValue("01234567-89ab-4cde-8f01-23456789abcd");
    const p = preview();
    p.availability.rows = ["🚚-склад", "Ａ-склад"].map(warehouse => ({ sku_code: "SKU", warehouse, physical: "1.00", reserved: "0.00", free: "1.00" }));
    p.availability.basis_by_warehouse = Object.fromEntries(["🚚-склад", "Ａ-склад"].map(warehouse => [warehouse, { version: "d".repeat(64), cutoff: 12 }]));
    const entry = await prepareOwnedInvoice(ownedLease(), undefined, input, p,
      [{ line_no: 1, warehouse: "🚚-склад", qty: "1.00" }, { line_no: 1, warehouse: "Ａ-склад", qty: "1.00" }], "Проверен журнал", ownedItems);
    // Independently generated Python vectors: correct code-point order vs UTF-16 order.
    expect(entry.request.requestHash).toBe("69f54c8fe4f3c7e01390bfcc8c8a00bd1f3e1739a52a4821d432fc0ac9a04e00");
    expect(entry.request.requestHash).not.toBe("32d2712b2ba39e8f160d5294d4db27fdb699e7c333ce26cf9731e6e8ab3646fe");
  });
  it("retains a terminal witness if confirmed storage disappears during current-document readback", async () => {
    const uuid = vi.spyOn(crypto, "randomUUID"), store = createInvoiceOwnerWitnessStore(), lease = ownedLease(store), entry = await ownedCommand(lease);
    let entered!: () => void, failRead!: (error: Error) => void, didFail = false;
    const reading = new Promise<void>(resolve => { entered = resolve; });
    const fetcher = vi.fn((url: string) => {
      if (url.endsWith("invoice-issuance-v2")) return Promise.resolve(ownedResponse(ownedIssued(lease, entry)));
      entered(); return new Promise<Response>((_resolve, reject) => { failRead = reject; });
    }); vi.stubGlobal("fetch", fetcher);
    const outcome = issueOwnedInvoice(lease, entry).catch(error => error);
    const failReadOnce = () => { if (!didFail && failRead) { didFail = true; failRead(new Error("readback unavailable")); } };
    try {
      await boundedTest(reading);
      const key = ownedStorageKey(); expect(JSON.parse(sessionStorage.getItem(key)!).phase).toBe("confirmed");
      sessionStorage.removeItem(key); failReadOnce(); expect(await boundedTest(outcome)).toBeInstanceOf(Error);
      invalidateInvoiceOwnerLease(lease);
      const b = ownedLease(store, { ...ownedContext, deal_id: 2, deal_identity: { ...ownedContext.deal_identity, id: 2 } });
      expect(loadInvoiceV2Journal(b, "issuance")).toBeNull(); invalidateInvoiceOwnerLease(b);
      const reopenedA = ownedLease(store); expect(() => loadInvoiceV2Journal(reopenedA, "issuance")).toThrow();
      await expect(ownedCommand(reopenedA)).rejects.toThrow(); expect(uuid).toHaveBeenCalledTimes(1); expect(fetcher).toHaveBeenCalledTimes(2);
    } finally {
      failReadOnce();
      await boundedTest(outcome).catch(() => undefined);
    }
  });
});


it("G03 confirmed original permits a distinct replacement draft without adopting its prior command", async () => {
  const uuid = vi.spyOn(crypto, "randomUUID").mockReturnValueOnce("01234567-89ab-4cde-8f01-23456789abcd").mockReturnValueOnce("11234567-89ab-4cde-8f01-23456789abcd");
  try {
    const lease = ownedLease(), original = await ownedCommand(lease);
    const fetcher = vi.fn().mockResolvedValueOnce(ownedResponse(ownedIssued(lease, original))).mockResolvedValueOnce(ownedResponse([reconcileCurrentDocument()])); vi.stubGlobal("fetch", fetcher);
    await issueOwnedInvoice(lease, original); const saved = loadInvoiceV2Journal(lease, "issuance")!, originalKey = ownedStorageKey(), originalRaw = sessionStorage.getItem(originalKey);
    const replacement = await ownedCommand(lease, "stock", 23);
    expect(saved.phase).toBe("confirmed"); expect(replacement.phase).toBe("prepared"); expect(replacement.request.documentId).toBe(23);
    expect(JSON.parse(replacement.request.body).command.request_key).not.toBe(JSON.parse(original.request.body).command.request_key);
    expect(sessionStorage.getItem(originalKey)).toBe(originalRaw); expect(loadInvoiceV2Journal(lease, "issuance", 23)).toEqual(replacement); expect(fetcher).toHaveBeenCalledTimes(2); expect(uuid).toHaveBeenCalledTimes(2);
  } finally { uuid.mockRestore(); }
});

it("keeps confirmed original bytes through replacement issue and reconcile", async () => {
  const lease = ownedLease(), original = await ownedCommand(lease), fetcher = vi.fn();
  const replacementId = 23;
  const originalKey = Array.from({ length: sessionStorage.length }, (_, i) => sessionStorage.key(i)!)
    .find(key => key.startsWith(`erp-invoice-owned-v2:${lease.context.expected_deal_identity.id}:issuance:new:`))!;
  const replacementDocument = reconcileCurrentDocument(replacementId);
  fetcher.mockResolvedValueOnce(ownedResponse(ownedIssued(lease, original)))
    .mockResolvedValueOnce(ownedResponse([reconcileCurrentDocument()]));
  vi.stubGlobal("fetch", fetcher);

  await issueOwnedInvoice(lease, original);
  const originalRaw = sessionStorage.getItem(originalKey);
  const replacementPrepared = await ownedCommand(lease, "stock", replacementId);
  fetcher.mockResolvedValueOnce(ownedResponse(ownedIssued(lease, replacementPrepared)))
    .mockResolvedValueOnce(ownedResponse([replacementDocument]))
    .mockResolvedValueOnce(ownedResponse({ ...ownedEnvelope(lease), request_key: JSON.parse(replacementPrepared.request.body).command.request_key,
      request_hash: replacementPrepared.request.requestHash, state: "found", receipt: reconcileReceipt(replacementId), current_document: replacementDocument }))
    .mockResolvedValueOnce(ownedResponse([replacementDocument]));
  await issueOwnedInvoice(lease, replacementPrepared);
  await expect(reconcileOwnedInvoice(lease, replacementPrepared)).resolves.toMatchObject({ state: "found" });

  expect(sessionStorage.getItem(originalKey)).toBe(originalRaw);
  const loadedOriginal = loadInvoiceV2Journal(lease, "issuance");
  expect(loadedOriginal).toMatchObject({ phase: "confirmed", request: original.request });
  expect(loadedOriginal?.request.documentId).toBeNull();
  expect(loadInvoiceV2Journal(lease, "issuance", replacementId)?.phase).toBe("confirmed");
  expect(fetcher).toHaveBeenCalledTimes(6);
});

it("admits a client binding after a confirmed ownership command", async () => {
  const lease = ownedLease();
  const snapshot = ownedOrganizationSnapshot(lease), ownership = activeOwnershipApi.prepareOwnedOwnership(lease, snapshot, "Synthetic source");
  const result = { organization_id: lease.context.organization_id, deal_id: lease.context.expected_deal_identity.id,
    snapshot, evidence: "Synthetic source", actor: "app_user:71" };
  const fetcher = vi.fn().mockResolvedValue(ownedResponse({ ...ownedEnvelope(lease), result }));
  vi.stubGlobal("fetch", fetcher);
  await activeOwnershipApi.claimOwnedOwnership(lease, ownership);
  expect(activeOwnershipApi.loadOwnedOwnership(lease)).toMatchObject({ phase: "confirmed", request: ownership.request });
  const ownershipKey = Array.from({ length: sessionStorage.length }, (_, i) => sessionStorage.key(i)!)
    .find(key => key.includes(":ownership:"))!;
  const ownershipRaw = sessionStorage.getItem(ownershipKey);
  const client = activeClientApi.prepareOwnedClientBinding(lease, ownedClientClaim(lease));
  expect(client.phase).toBe("prepared");
  expect(activeClientApi.loadOwnedClientBinding(lease)).toEqual(client);
  expect(sessionStorage.getItem(ownershipKey)).toBe(ownershipRaw);
});

it("allows reading same-context ownership after a confirmed client binding only", async () => {
  const store = createInvoiceOwnerWitnessStore(), lease = ownedLease(store), claim = ownedClientClaim(lease);
  const entry = activeClientApi.prepareOwnedClientBinding(lease, claim);
  const result = { deal_id: lease.context.expected_deal_identity.id, organization_id: lease.context.organization_id,
    counterparty_id: claim.counterparty_id, snapshot: claim.expected_snapshot, evidence: claim.evidence,
    actor: "app_user:71", created_at: "2026-11-15T10:00:00Z" };
  const fetcher = vi.fn().mockResolvedValue(ownedResponse({ ...ownedEnvelope(lease), result }));
  vi.stubGlobal("fetch", fetcher);
  await activeClientApi.claimOwnedClientBinding(lease, entry);
  expect(activeClientApi.loadOwnedClientBinding(lease)).toMatchObject({ phase: "confirmed", request: entry.request });
  expect(activeOwnershipApi.loadOwnedOwnership(lease)).toBeNull();
  expect(fetcher).toHaveBeenCalledTimes(1);
  const raw = sessionStorage.getItem(ownedStorageKey());
  const foreign = ownedLease(store, { ...ownedContext, current_principal: "app_user:72" });
  expect(() => activeOwnershipApi.loadOwnedOwnership(foreign)).toThrow();
  expect(sessionStorage.getItem(ownedStorageKey())).toBe(raw);
});

it.each(["ownership", "client"] as const)("admits confirmed issuance before a %s command", async operation => {
  const lease = ownedLease(), issuance = await ownedCommand(lease), fetcher = vi.fn()
    .mockResolvedValueOnce(ownedResponse(ownedIssued(lease, issuance)))
    .mockResolvedValueOnce(ownedResponse([reconcileCurrentDocument()]));
  vi.stubGlobal("fetch", fetcher);
  await issueOwnedInvoice(lease, issuance);
  const originalKey = ownedStorageKey(), originalRaw = sessionStorage.getItem(originalKey);
  const next = operation === "ownership"
    ? activeOwnershipApi.prepareOwnedOwnership(lease, ownedOrganizationSnapshot(lease), "Synthetic ownership")
    : activeClientApi.prepareOwnedClientBinding(lease, ownedClientClaim(lease));
  expect(next.phase).toBe("prepared");
  if (operation === "ownership") expect(activeOwnershipApi.loadOwnedOwnership(lease)).toEqual(next);
  else expect(activeClientApi.loadOwnedClientBinding(lease)).toEqual(next);
  expect(sessionStorage.getItem(originalKey)).toBe(originalRaw);
});

it("blocks legacy ownership saving while V3 has a prepared same-deal command", async () => {
  const lease = ownedLease();
  await prepareOwnedV3(lease, "v3-ownership-save-test");
  const snapshot = { deal_id: lease.context.expected_deal_identity.id, number: "D-1", counterparty: "Synthetic", owner_id: null, documents: [] };
  const command = activeOwnershipApi.ownershipCommand(String(lease.context.organization_id), String(lease.context.expected_deal_identity.id), snapshot, "Synthetic source");
  expect(() => activeOwnershipApi.saveOwnership(command)).toThrow();
  expect(sessionStorage.getItem(`erp-deal-ownership-pending-v1:${lease.context.expected_deal_identity.id}`)).toBeNull();
});

it("blocks legacy ownership POST while V3 has a prepared same-deal command", async () => {
  const lease = ownedLease();
  await prepareOwnedV3(lease, "v3-ownership-claim-test");
  const snapshot = { deal_id: lease.context.expected_deal_identity.id, number: "D-1", counterparty: "Synthetic", owner_id: null, documents: [] };
  const command = activeOwnershipApi.ownershipCommand(String(lease.context.organization_id), String(lease.context.expected_deal_identity.id), snapshot, "Synthetic source");
  const legacyKey = `erp-deal-ownership-pending-v1:${lease.context.expected_deal_identity.id}`;
  const legacyRaw = JSON.stringify(command);
  const v3Key = Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index)!)
    .find(key => key.startsWith(`erp-invoice-owned-v3:${lease.context.expected_deal_identity.id}:`))!;
  const v3Raw = sessionStorage.getItem(v3Key)!;
  // Current writers reject this mixed-protocol state. Seed it deliberately to
  // prove an exact pre-existing V1 command still cannot bypass V3 admission.
  sessionStorage.setItem(legacyKey, legacyRaw);
  expect(sessionStorage.getItem(legacyKey)).toBe(legacyRaw);
  const fetcher = vi.fn().mockResolvedValue(ownedResponse({ organization_id: lease.context.organization_id,
    deal_id: lease.context.expected_deal_identity.id, snapshot, evidence: "Synthetic source", actor: "app_user:71" }));
  vi.stubGlobal("fetch", fetcher);
  await expect(activeOwnershipApi.claimOwnership(command)).rejects.toThrow();
  expect(fetcher).not.toHaveBeenCalled();
  expect(sessionStorage.getItem(legacyKey)).toBe(legacyRaw);
  expect(sessionStorage.getItem(v3Key)).toBe(v3Raw);
});

it("sends legacy ownership only from its exact saved command and preserves its bytes", async () => {
  const lease = ownedLease(), snapshot = ownedOrganizationSnapshot(lease);
  const command = activeOwnershipApi.ownershipCommand(String(lease.context.organization_id),
    String(lease.context.expected_deal_identity.id), snapshot, "Synthetic legacy ownership proof");
  activeOwnershipApi.saveOwnership(command);
  const key = `erp-deal-ownership-pending-v1:${lease.context.expected_deal_identity.id}`;
  const raw = sessionStorage.getItem(key);
  expect(raw).toBe(JSON.stringify(command));
  expect(activeOwnershipApi.loadOwnership(command.dealId)).toEqual(command);
  const fetcher = vi.fn().mockResolvedValue(ownedResponse({ organization_id: Number(command.org),
    deal_id: Number(command.dealId), snapshot, evidence: "Synthetic legacy ownership proof", actor: "app_user:71" }));
  vi.stubGlobal("fetch", fetcher);
  await activeOwnershipApi.claimOwnership(command);
  expect(fetcher).toHaveBeenCalledTimes(1);
  expect(fetcher.mock.calls[0][0]).toBe(command.endpoint);
  expect(fetcher.mock.calls[0][1]?.body).toBe(command.body);
  expect(sessionStorage.getItem(key)).toBe(raw);
});

it("does not allow the exported raw V3 transport to bypass a prepared journal", async () => {
  const lease = ownedLease(), entry = await prepareOwnedV3(lease, "v3-raw-bypass-test"), fetcher = vi.fn();
  vi.stubGlobal("fetch", fetcher);
  await expect(invoiceV2Request(lease, `/api/sales/deals/${lease.context.expected_deal_identity.id}/invoice-issuance-v3`,
    entry.request.body, true)).rejects.toThrow();
  expect(fetcher).not.toHaveBeenCalled();
  expect(loadInvoiceIssuanceV3Journal(lease)?.request).toEqual(entry.request);
});

it("retains a dispatch marker and skips fetch when sessionStorage writes then throws", async () => {
  const lease = ownedLease(), entry = await prepareOwnedV3(lease, "v3-write-then-throw"), key = Array.from({ length: sessionStorage.length }, (_, i) => sessionStorage.key(i)!)
    .find(value => value.startsWith(`erp-invoice-owned-v3:${lease.context.expected_deal_identity.id}:`))!;
  const originalRaw = sessionStorage.getItem(key), prototype = Object.getPrototypeOf(sessionStorage) as Storage;
  const originalSetItem = prototype.setItem;
  let faultFired = false;
  const setItem = vi.spyOn(prototype, "setItem").mockImplementation(function (this: Storage, name: string, value: string) {
    originalSetItem.call(this, name, value);
    if (name === key && JSON.parse(value).phase === "dispatched") {
      faultFired = true;
      throw new Error("write then throw");
    }
  });
  const fetcher = vi.fn(); vi.stubGlobal("fetch", fetcher);
  try {
    await expect(issueInvoiceIssuanceV3(lease, entry)).rejects.toThrow();
    expect(faultFired).toBe(true);
    expect(fetcher).not.toHaveBeenCalled();
    const savedRaw = sessionStorage.getItem(key)!;
    const saved = JSON.parse(savedRaw);
    expect(saved.phase).toMatch(/^(?:dispatched|unknown)$/);
    expect(saved.request).toEqual(entry.request);
    expect(saved.request.body).toBe(entry.request.body);
    expect(saved.request.requestHash).toBe(entry.request.requestHash);
    expect(saved.result).toBeNull();
    expect(savedRaw).not.toBe(originalRaw);
    expect(Array.from({ length: sessionStorage.length }, (_, i) => sessionStorage.key(i))).toEqual([key]);
    await expect(prepareOwnedV3(lease, "v3-write-then-throw-new-key")).rejects.toThrow();
    expect(sessionStorage.getItem(key)).toBe(savedRaw);
    expect(Array.from({ length: sessionStorage.length }, (_, i) => sessionStorage.key(i))).toEqual([key]);
    expect(fetcher).not.toHaveBeenCalled();
  } finally { setItem.mockRestore(); }
});
