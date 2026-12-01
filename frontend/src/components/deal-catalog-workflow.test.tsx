import { useLayoutEffect } from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DealCatalogWorkflow, useDealCatalogWorkflow } from "./deal-catalog-workflow";
import { AUTH_GENERATION_COOKIE_NAME } from "@/lib/auth-generation";
import { fetchDealCatalogPriceContextV2, type DealCatalogPriceContextV2 } from "@/lib/catalog-price-api";
import { fetchInstanceOrganization } from "@/lib/instance-organization";
import * as api from "@/lib/api";
import { openOwnedInvoiceIssuance } from "./invoice-issuance-dialog";
import { prepareOwnedInvoice, issueOwnedInvoice, loadInvoiceV2Journal, invalidateInvoiceOwnerLease, type InvoiceOwnerLease } from "@/lib/invoice-issuance-api";
import { input, preview } from "@/test/invoice-issuance-fixtures";

const navigation = vi.hoisted(() => ({ path: "/crm/deals/1" }));
vi.mock("next/navigation", () => ({ usePathname: () => navigation.path }));
vi.mock("@/lib/instance-organization", () => ({ fetchInstanceOrganization: vi.fn() }));
vi.mock("@/lib/catalog-price-api", async original => ({ ...await original<typeof import("@/lib/catalog-price-api")>(), fetchDealCatalogPriceContextV2: vi.fn() }));
vi.mock("@/lib/api", async original => ({ ...await original<typeof import("@/lib/api")>(), fetchSkus: vi.fn(), fetchStock: vi.fn(), addDealItem: vi.fn() }));

let workflow: NonNullable<ReturnType<typeof useDealCatalogWorkflow>>;
function Probe() { const value = useDealCatalogWorkflow()!; useLayoutEffect(() => { workflow = value; }); return <div>{value.picker.rows.map(row => <span key={row.rowKey}>{row.qtyText ?? row.qty}</span>)}</div>; }
const sku = { id: 3, code: "SYN-3", title: "Учебный товар", unit: "шт" };
const AUTH_A1 = "123e4567-e89b-42d3-a456-426614174000";
const AUTH_B = "223e4567-e89b-42d3-a456-426614174000";
const AUTH_A2 = "323e4567-e89b-42d3-a456-426614174000";
const realSetTimeout = globalThis.setTimeout.bind(globalThis);
const realClearTimeout = globalThis.clearTimeout.bind(globalThis);
function setAuthGeneration(value: string | null) {
  document.cookie = value
    ? `${AUTH_GENERATION_COOKIE_NAME}=${value}; Path=/`
    : `${AUTH_GENERATION_COOKIE_NAME}=; Max-Age=0; Path=/`;
}
async function bounded<T>(promise: Promise<T>, milliseconds = 1500): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([promise, new Promise<never>((_resolve, reject) => {
      timer = realSetTimeout(() => reject(new Error("Auth-generation test operation did not drain")), milliseconds);
    })]);
  } finally { if (timer) realClearTimeout(timer); }
}
let principal = "app_user:7";
function context(deal = 1): DealCatalogPriceContextV2 {
  return { version: 2, current_principal: principal, deal_identity: { id: deal, crm_client_id: null, crm_contact_id: null,
    counterparty_id: 9, owner_id: 8, branch_id: null }, deal_id: deal, organization_id: 1, installation_revision: 2,
    as_of: "2026-11-09", edit_token: "a".repeat(64), catalog_price_currency: null, organization_default_currency: "EUR",
    organization_default_revision: 1, currency: "EUR", currency_source: "organization", currency_active: true,
    available_currencies: [{ code: "EUR", title: "Евро" }] };
}
function mount() { return render(<DealCatalogWorkflow><Probe /></DealCatalogWorkflow>); }
beforeEach(() => {
  vi.clearAllMocks(); principal = "app_user:7"; navigation.path = "/crm/deals/1";
  setAuthGeneration(AUTH_A1);
  vi.mocked(fetchInstanceOrganization).mockResolvedValue({ id: 1, revision: 2, name: "Учебная", unp: "999000301" });
  vi.mocked(fetchDealCatalogPriceContextV2).mockImplementation(async value => context(value.dealId));
  vi.mocked(api.fetchSkus).mockResolvedValue({ items: [sku], unitlessCount: 0 }); vi.mocked(api.fetchStock).mockResolvedValue([]);
});
afterEach(() => setAuthGeneration(null));

describe("G03 full360 scoped workflow", () => {
  it("loads nothing while inactive and opens only after a verified v2 context without ADD", async () => {
    mount(); expect(api.fetchSkus).not.toHaveBeenCalled();
    await act(async () => workflow.open("1"));
    expect(workflow.opening?.context.current_principal).toBe("app_user:7");
    expect(workflow.picker.catalogV2?.scope).toEqual({ dealId: 1, organizationId: 1, installationRevision: 2, principal: "app_user:7" });
    expect(api.addDealItem).not.toHaveBeenCalled();
  });
  it("retains exact duplicate SKU raw and unchecked through close and route A-B-A", async () => {
    const view = mount(); await act(async () => workflow.open("1"));
    act(() => { workflow.picker.addCatalogSkuWithQty("1", sku, 2.25); workflow.picker.addCatalogSkuWithQty("1", sku, 0.5); });
    act(() => workflow.picker.setRowQtyText(workflow.picker.rows[0], "2,25"));
    act(() => workflow.picker.toggleRow(workflow.picker.rows[1]));
    const rows = workflow.picker.rows;
    act(() => workflow.close()); expect(workflow.picker.rows).toEqual([]);
    navigation.path = "/crm/deals/2"; view.rerender(<DealCatalogWorkflow><Probe /></DealCatalogWorkflow>);
    await act(async () => workflow.open("2")); expect(workflow.picker.rows).toEqual([]);
    navigation.path = "/crm/deals/1"; view.rerender(<DealCatalogWorkflow><Probe /></DealCatalogWorkflow>);
    await act(async () => workflow.open("1"));
    expect(workflow.picker.rows).toEqual(rows); expect(workflow.picker.rows[1].picked).toBe(false);
    expect(new Set(workflow.picker.rows.map(row => row.rowKey)).size).toBe(2);
  });
  it("hides prior principal on same deal and restores only the matching freshly verified owner", async () => {
    mount(); await act(async () => workflow.open("1"));
    act(() => workflow.picker.addCatalogSkuWithQty("1", sku, 2.25)); const key = workflow.picker.rows[0].rowKey;
    const oldGuard = workflow.picker.catalogOwnerIsCurrent;
    principal = "app_user:8"; await act(async () => workflow.open("1"));
    expect(workflow.picker.rows).toEqual([]); expect(oldGuard("1")).toBe(false);
    principal = "app_user:7"; await act(async () => workflow.open("1"));
    expect(workflow.picker.rows[0].rowKey).toBe(key); expect(oldGuard("1")).toBe(false);
  });
  it("invalidates an old operation synchronously on close even before rerender", async () => {
    mount(); await act(async () => workflow.open("1")); const current = workflow.picker.captureOwnerGuard();
    act(() => { workflow.close(); expect(current()).toBe(false); });
  });
  it("does not let late A context open over B", async () => {
    let finish!: (value: DealCatalogPriceContextV2) => void;
    vi.mocked(fetchDealCatalogPriceContextV2).mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    const view = mount(); let pending!: Promise<void>;
    act(() => { pending = workflow.open("1"); });
    await waitFor(() => expect(finish).toBeDefined());
    expect(workflow.loading).toBe(true);
    navigation.path = "/crm/deals/2"; view.rerender(<DealCatalogWorkflow><Probe /></DealCatalogWorkflow>);
    expect(workflow.loading).toBe(false);
    await act(async () => workflow.open("1"));
    expect(workflow.error).toBeNull();
    await act(async () => workflow.open("2"));
    await act(async () => { finish(context()); await pending; });
    expect(workflow.opening?.dealId).toBe("2");
  });
  it("leaves a failed catalog context in the deal that requested it and can retry that deal", async () => {
    vi.mocked(fetchDealCatalogPriceContextV2).mockRejectedValueOnce(new Error("Подбор временно недоступен"));
    const view = mount();
    await act(async () => workflow.open("1"));
    expect(workflow.error).toBe("Подбор временно недоступен");
    expect(workflow.opening).toBeNull();
    navigation.path = "/crm/deals/2"; view.rerender(<DealCatalogWorkflow><Probe /></DealCatalogWorkflow>);
    expect(workflow.error).toBeNull();
    navigation.path = "/crm/deals/1"; view.rerender(<DealCatalogWorkflow><Probe /></DealCatalogWorkflow>);
    await act(async () => workflow.open("1"));
    expect(workflow.error).toBeNull();
    expect(workflow.opening?.dealId).toBe("1");
  });
  it("keeps the newer loading state when a verified read has not yet applied its result", async () => {
    const replies: Array<() => void> = [];
    vi.mocked(fetchDealCatalogPriceContextV2).mockImplementation(() => new Promise(resolve => {
      replies.push(() => resolve(context()));
    }));
    mount();
    let first!: Promise<void>, second!: Promise<void>;
    act(() => { first = workflow.open("1"); });
    await waitFor(() => expect(replies).toHaveLength(1));
    await act(async () => {
      replies[0]();
      queueMicrotask(() => { second = workflow.open("1"); });
      await first;
    });
    expect(workflow.loading).toBe(true);
    expect(workflow.opening).toBeNull();
    await waitFor(() => expect(replies).toHaveLength(2));
    await act(async () => { replies[1](); await second; });
    expect(workflow.opening?.dealId).toBe("1");
  });
  it("blocks invoice for a retained inactive deal basket before permitting dialog open", async () => {
    const view = mount(); await act(async () => workflow.open("1"));
    act(() => workflow.picker.addCatalogSkuWithQty("1", sku, 2.25));
    navigation.path = "/crm/deals/2"; view.rerender(<DealCatalogWorkflow><Probe /></DealCatalogWorkflow>);
    await act(async () => workflow.open("2"));
    navigation.path = "/crm/deals/1"; view.rerender(<DealCatalogWorkflow><Probe /></DealCatalogWorkflow>);
    await act(async () => { await expect(workflow.admitInvoice("1")).rejects.toThrow("Цена и партии"); });
  });
  it("admits an empty current scope but revokes the pre-open lease on navigation", async () => {
    const view = mount(); let current!: () => boolean;
    await act(async () => { current = await workflow.admitInvoice("1"); }); expect(current()).toBe(true);
    navigation.path = "/crm/deals/2"; view.rerender(<DealCatalogWorkflow><Probe /></DealCatalogWorkflow>);
    expect(current()).toBe(false);
  });

  it.each([["missing", null], ["malformed", "not-a-canonical-generation"]] as const)(
    "fails closed before async admission when auth generation is %s", async (_label, generation) => {
      setAuthGeneration(generation);
      mount();
      await expect(workflow.admitOwnedInvoice("1")).rejects.toThrow("поколение сессии не подтверждено");
      expect(fetchInstanceOrganization).not.toHaveBeenCalled();
      expect(fetchDealCatalogPriceContextV2).not.toHaveBeenCalled();
      expect(sessionStorage.length).toBe(0);
    },
  );

  it("captures A1 before the first await and rejects an unobserved A1→B→A2 rotation", async () => {
    let releaseOrganization!: (value: { id: number; revision: number; name: string; unp: string }) => void;
    const organizationGate = new Promise<{ id: number; revision: number; name: string; unp: string }>(resolve => {
      releaseOrganization = resolve;
    });
    vi.mocked(fetchInstanceOrganization).mockImplementationOnce(() => organizationGate);
    let released = false;
    const finish = () => {
      if (!released) {
        released = true;
        releaseOrganization({ id: 1, revision: 2, name: "Учебная", unp: "999000301" });
      }
    };
    let observed: Promise<{ ok: true; value: InvoiceOwnerLease } | { ok: false; error: unknown }> | null = null;
    try {
      mount();
      let pending!: Promise<InvoiceOwnerLease>;
      act(() => { pending = workflow.admitOwnedInvoice("1"); });
      observed = pending.then(value => ({ ok: true as const, value }), error => ({ ok: false as const, error }));
      await bounded(waitFor(() => expect(fetchInstanceOrganization).toHaveBeenCalledTimes(1)));
      setAuthGeneration(AUTH_B);
      setAuthGeneration(AUTH_A2);
      finish();
      const settled = await bounded(observed);
      expect(settled.ok).toBe(false);
      expect(fetchDealCatalogPriceContextV2).not.toHaveBeenCalled();
      expect(sessionStorage.length).toBe(0);
    } finally {
      finish();
      if (observed) await bounded(observed);
    }
  });

  it("sticks an A1 lease invalid after observed A1→B→exact A1 without auth or storage events", async () => {
    mount();
    let lease!: InvoiceOwnerLease;
    await act(async () => { lease = await workflow.admitOwnedInvoice("1"); });
    let invalidations = 0;
    lease.subscribe(() => { invalidations += 1; });

    setAuthGeneration(AUTH_B);
    expect(lease.isCurrent()).toBe(false);
    await act(async () => { await Promise.resolve(); });
    expect(invalidations).toBe(1);

    setAuthGeneration(AUTH_A1);
    expect(lease.isCurrent()).toBe(false);
    expect(lease.canApplyResult()).toBe(false);
    expect(sessionStorage.length).toBe(0);
  });
});


function rootReply(value: unknown, status = 200) { return new Response(JSON.stringify(value), { status, headers: { "cache-control": "private, no-store", "content-type": "application/json" } }); }
function rootReads() {
  const fetcher = vi.fn(async (url: string, _init?: RequestInit) => { void _init;
    if (url.includes("document-register/organizations")) return rootReply([{ id: 1, name: "Synthetic org", unp: "123" }]);
    if (url.endsWith("/items")) return rootReply([{ id: 11, sku_id: 44, code: "SYN", title: "Only A draft", unit: "шт", qty: 2, unit_price: null, last_price: null, min_price: null }]);
    throw new Error(`Unexpected ${url}`);
  }); vi.stubGlobal("fetch", fetcher); return fetcher;
}
const liveRoots: Array<{ lease: InvoiceOwnerLease; promise: ReturnType<typeof openOwnedInvoiceIssuance> }> = [];
function trackedRoot(lease: InvoiceOwnerLease) { const promise = openOwnedInvoiceIssuance(lease); liveRoots.push({ lease, promise }); return promise; }
async function rootClose(promise: ReturnType<typeof openOwnedInvoiceIssuance>) {
  fireEvent.click(screen.getByRole("button", { name: "Закрыть" })); await act(async () => { await promise; });
}
describe("G03 real separate invoice root owner lifecycle", () => {
  beforeEach(() => sessionStorage.clear());
  afterEach(async () => {
    vi.stubGlobal("confirm", () => true);
    for (const handle of liveRoots.splice(0)) {
      await act(async () => { invalidateInvoiceOwnerLease(handle.lease); });
      const close = screen.queryByRole("button", { name: "Закрыть" });
      if (close) await act(async () => { fireEvent.click(close); await handle.promise; });
    }
    vi.unstubAllGlobals(); vi.restoreAllMocks();
  });
  it.each(["blur", "hidden", "pagehide"])("irreversibly hides the opened root on %s and sends no further request", async event => {
    const fetcher = rootReads(); mount(); let lease!: InvoiceOwnerLease, opened!: ReturnType<typeof openOwnedInvoiceIssuance>;
    await act(async () => { lease = await workflow.admitOwnedInvoice("1"); opened = trackedRoot(lease); });
    await screen.findByRole("cell", { name: "Only A draft · SYN · #11" }); const calls = fetcher.mock.calls.length;
    let visibility: ReturnType<typeof vi.spyOn> | undefined;
    try {
      if (event === "hidden") { visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden"); act(() => document.dispatchEvent(new Event("visibilitychange"))); }
      else act(() => window.dispatchEvent(new Event(event)));
      expect(await screen.findByRole("alert")).toHaveTextContent("Контекст счёта изменился"); expect(screen.queryByRole("cell", { name: "Only A draft · SYN · #11" })).toBeNull(); expect(lease.isCurrent()).toBe(false);
      act(() => window.dispatchEvent(new Event("focus"))); expect(lease.isCurrent()).toBe(false); expect(fetcher).toHaveBeenCalledTimes(calls);
      expect(fetcher.mock.calls.every(([, init]) => !(init as RequestInit | undefined)?.method || (init as RequestInit).method === "GET")).toBe(true);
    } finally { visibility?.mockRestore(); await rootClose(opened); }
  });
  it("does not revive the old root through actual provider route A-B-A", async () => {
    const fetcher = rootReads(), view = mount(); let lease!: InvoiceOwnerLease, opened!: ReturnType<typeof openOwnedInvoiceIssuance>;
    await act(async () => { lease = await workflow.admitOwnedInvoice("1"); opened = trackedRoot(lease); }); await screen.findByRole("cell", { name: "Only A draft · SYN · #11" });
    navigation.path = "/crm/deals/2"; view.rerender(<DealCatalogWorkflow><Probe /></DealCatalogWorkflow>);
    expect(await screen.findByRole("alert")).toHaveTextContent("Контекст счёта изменился");
    navigation.path = "/crm/deals/1"; view.rerender(<DealCatalogWorkflow><Probe /></DealCatalogWorkflow>);
    expect(lease.isCurrent()).toBe(false); expect(screen.queryByRole("cell", { name: "Only A draft · SYN · #11" })).toBeNull(); expect(fetcher).toHaveBeenCalledTimes(2); await rootClose(opened);
  });
  it("keeps provider witness across real root close, missing storage and route A-B-A", async () => {
    const uuid = vi.spyOn(crypto, "randomUUID"), fetcher = rootReads(), view = mount(); let lease!: InvoiceOwnerLease;
    await act(async () => { lease = await workflow.admitOwnedInvoice("1"); });
    const entry = await prepareOwnedInvoice(lease, undefined, { ...input, organization_id: 1 }, { ...preview(), organization_id: 1, availability: { ...preview().availability, organization_id: 1 } },
      [{ line_no: 1, warehouse: "W", qty: "2.00" }], "Проверен журнал", [{ id: 11, sku_id: 44, sku_code: "SKU", name: "Товар", qty: 2 }]);
    fetcher.mockRejectedValueOnce(new Error("lost response")); await expect(issueOwnedInvoice(lease, entry)).rejects.toThrow();
    let opened!: ReturnType<typeof openOwnedInvoiceIssuance>;
    await act(async () => { opened = trackedRoot(lease); }); await screen.findByRole("button", { name: "Сверить исходный запрос" }); await rootClose(opened);
    const key = Array.from({ length: sessionStorage.length }, (_, i) => sessionStorage.key(i)!).find(value => value.startsWith("erp-invoice-owned-v2:"))!;
    sessionStorage.removeItem(key); const calls = fetcher.mock.calls.length;
    navigation.path = "/crm/deals/2"; view.rerender(<DealCatalogWorkflow><Probe /></DealCatalogWorkflow>);
    navigation.path = "/crm/deals/1"; view.rerender(<DealCatalogWorkflow><Probe /></DealCatalogWorkflow>);
    let reopened!: InvoiceOwnerLease;
    await act(async () => { reopened = await workflow.admitOwnedInvoice("1"); opened = trackedRoot(reopened); });
    expect(await screen.findByRole("status")).toHaveTextContent("исходная запись требует отдельной сверки");
    expect(() => loadInvoiceV2Journal(reopened, "issuance")).toThrow();
    expect(screen.queryByRole("button", { name: "Получить предпросмотр" })).toBeNull(); expect(fetcher).toHaveBeenCalledTimes(calls); expect(uuid).toHaveBeenCalledTimes(1); await rootClose(opened);
  });

  it("saves late A receipt after root close while actual B root stays unchanged and A can reopen only its command", async () => {
    const aDeal = 31, bDeal = 32;
    navigation.path = `/crm/deals/${aDeal}`;
    const view = mount(); let a!: InvoiceOwnerLease, aRoot!: ReturnType<typeof openOwnedInvoiceIssuance>, bRoot!: ReturnType<typeof openOwnedInvoiceIssuance>;
    await act(async () => { a = await workflow.admitOwnedInvoice(String(aDeal)); });
    const entry = await prepareOwnedInvoice(a, undefined, { ...input, organization_id: 1 }, { ...preview(), deal_id: aDeal, organization_id: 1, availability: { ...preview().availability, organization_id: 1 } },
      [{ line_no: 1, warehouse: "W", qty: "2.00" }], "Проверен журнал", [{ id: 11, sku_id: 44, sku_code: "SKU", name: "Товар", qty: 2 }]);
    let receipt!: (value: Response) => void;
    const fetcher = vi.fn(async (url: string, _init?: RequestInit): Promise<Response> => {
      void _init;
      if (url.includes("document-register/organizations")) return rootReply([{ id: 1, name: "Synthetic org", unp: "123" }]);
      if (url.endsWith("invoice-issuance-v2")) throw new Error("lost original A reply");
      if (url.endsWith("/reconcile")) return new Promise(resolve => { receipt = resolve; });
      if (url.endsWith(`/${bDeal}/items`)) return rootReply([{ id: 12, sku_id: 44, code: "B", title: "Only B draft", unit: "шт", qty: 1, unit_price: null, last_price: null, min_price: null }]);
      throw new Error(`Unexpected ${url}`);
    }); vi.stubGlobal("fetch", fetcher); await expect(issueOwnedInvoice(a, entry)).rejects.toThrow();
    await act(async () => { aRoot = trackedRoot(a); }); fireEvent.click(await screen.findByRole("button", { name: "Сверить исходный запрос" }));
    await waitFor(() => expect(receipt).toBeDefined());
    navigation.path = `/crm/deals/${bDeal}`; view.rerender(<DealCatalogWorkflow><Probe /></DealCatalogWorkflow>);
    await screen.findByText(/Контекст счёта изменился/); await rootClose(aRoot);
    await act(async () => { bRoot = trackedRoot(await workflow.admitOwnedInvoice(String(bDeal))); }); await screen.findByRole("cell", { name: "Only B draft · B · #12" });
    const calls = fetcher.mock.calls.length, doc = { id: 22, kind: "invoice", number: "SYN-A", status: "issued", amount: 200,
      reserve_status: "reserved", reserve_mode: "stock", version: 1, original_state: "issued", content_sha256: "e".repeat(64), issued_at: "2026-09-10T10:00:00" };
    await act(async () => { receipt(rootReply({ version: 2, context: { current_principal: "app_user:7", organization_id: 1, installation_revision: 2,
      deal_identity: a.context.expected_deal_identity }, request_key: JSON.parse(entry.request.body).command.request_key, request_hash: entry.request.requestHash,
      state: "found", receipt: { status: "issued", organization_id: 1, document_version: 1, content_sha256: "e".repeat(64), reservation_digest: "f".repeat(64), replayed: false, document: doc }, current_document: doc })); });
    const aKey = Array.from({ length: sessionStorage.length }, (_, i) => sessionStorage.key(i)!).find(key => key.startsWith(`erp-invoice-owned-v2:${aDeal}:`))!;
    await waitFor(() => expect(JSON.parse(sessionStorage.getItem(aKey)!).phase).toBe("confirmed"));
    expect(screen.getByRole("cell", { name: "Only B draft · B · #12" })).toBeInTheDocument(); expect(screen.queryByRole("link", { name: "Открыть оригинал" })).toBeNull(); expect(fetcher).toHaveBeenCalledTimes(calls);
    await rootClose(bRoot); navigation.path = `/crm/deals/${aDeal}`; view.rerender(<DealCatalogWorkflow><Probe /></DealCatalogWorkflow>);
    await act(async () => { aRoot = trackedRoot(await workflow.admitOwnedInvoice(String(aDeal))); });
    await screen.findByRole("button", { name: "Сверить исходный запрос" }); expect(screen.getByText(`Ключ: ${JSON.parse(entry.request.body).command.request_key}`)).toBeInTheDocument();
    expect(fetcher.mock.calls.filter(([url]) => url.endsWith("invoice-issuance-v2"))).toHaveLength(1); await rootClose(aRoot);
  });

  it("keeps a late exact V2 ACK in its original journal after silent auth A1→B→A2 rotation", async () => {
    const deal = 41;
    navigation.path = `/crm/deals/${deal}`;
    const uuid = vi.spyOn(crypto, "randomUUID");
    let view: ReturnType<typeof mount> | null = null;
    let lease: InvoiceOwnerLease | null = null;
    let opened: ReturnType<typeof openOwnedInvoiceIssuance> | null = null;
    let observed: Promise<{ ok: true; value: Awaited<ReturnType<typeof issueOwnedInvoice>> }
      | { ok: false; error: unknown }> | null = null;
    let finish: () => void = () => {};
    try {
      view = mount();
      await act(async () => { lease = await workflow.admitOwnedInvoice(String(deal)); });
      const entry = await prepareOwnedInvoice(lease!, undefined, { ...input, organization_id: 1 },
        { ...preview(), deal_id: deal, organization_id: 1, availability: { ...preview().availability, organization_id: 1 } },
        [{ line_no: 1, warehouse: "W", qty: "2.00" }], "Проверен журнал",
        [{ id: 11, sku_id: 44, sku_code: "SKU", name: "Товар", qty: 2 }]);
      const readFetcher = rootReads();
      opened = trackedRoot(lease!);
      await bounded(screen.findByRole("button", { name: "Сверить исходный запрос" }));
      const randomUuidCount = uuid.mock.calls.length;
      const command = JSON.parse(entry.request.body).command;
      const documentId = entry.request.documentId ?? 71;
      const document = { id: documentId, kind: "invoice", number: `SYN-${documentId}`, status: "issued", amount: 200,
        reserve_status: "reserved", reserve_mode: "stock", version: command.expected_document_version,
        original_state: "issued", content_sha256: "e".repeat(64), issued_at: "2026-11-16T12:00:00" };
      const acknowledgement = { version: 2,
        context: { current_principal: lease!.context.expected_principal, organization_id: lease!.context.organization_id,
          installation_revision: lease!.context.installation_revision, deal_identity: lease!.context.expected_deal_identity },
        request_key: command.request_key, request_hash: entry.request.requestHash,
        result: { status: "issued", organization_id: lease!.context.organization_id,
          document_version: command.expected_document_version, content_sha256: document.content_sha256,
          reservation_digest: "f".repeat(64), replayed: false, document } };
      let release!: (response: Response) => void;
      let released = false;
      const responseGate = new Promise<Response>(resolve => { release = resolve; });
      finish = () => { if (!released) { released = true; release(rootReply(acknowledgement)); } };
      const fetcher = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>(() => responseGate);
      vi.stubGlobal("fetch", fetcher);
      observed = issueOwnedInvoice(lease!, entry).then(
        value => ({ ok: true as const, value }), error => ({ ok: false as const, error }));
      await bounded(waitFor(() => expect(fetcher).toHaveBeenCalledTimes(1)));
      expect(fetcher.mock.calls[0][0]).toBe(entry.request.endpoint);
      expect(fetcher.mock.calls[0][1]?.method).toBe("POST");
      expect(fetcher.mock.calls[0][1]?.body).toBe(entry.request.body);
      expect(entry.request.body).not.toContain(AUTH_A1);

      // Cookie writes do not dispatch Storage or application events.
      setAuthGeneration(AUTH_B);
      setAuthGeneration(AUTH_A2);
      expect(lease!.isCurrent()).toBe(false);
      finish();
      const settled = await bounded(observed);
      expect(settled.ok).toBe(false);
      expect(await bounded(screen.findByRole("alert"))).toHaveTextContent("Контекст счёта изменился");
      const key = Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index)!)
        .find(value => value.startsWith(`erp-invoice-owned-v2:${deal}:issuance:new:`))!;
      const raw = sessionStorage.getItem(key)!;
      expect(JSON.parse(raw)).toEqual({ version: 2, request: entry.request, phase: "confirmed", result: acknowledgement.result });
      expect(lease!.isCurrent()).toBe(false);
      expect(lease!.canApplyResult()).toBe(false);
      expect(uuid).toHaveBeenCalledTimes(randomUuidCount);
      expect(fetcher).toHaveBeenCalledTimes(1);
      expect(readFetcher.mock.calls.some(([url]) => String(url).endsWith("invoice-issuance-v2"))).toBe(false);
      expect(screen.queryByRole("link", { name: "Открыть оригинал" })).toBeNull();
      expect(sessionStorage.length).toBe(1);
    } finally {
      finish();
      try { if (observed) await bounded(observed); }
      finally {
        try { if (opened && screen.queryByRole("button", { name: "Закрыть" })) await bounded(rootClose(opened)); }
        finally { uuid.mockRestore(); view?.unmount(); }
      }
    }
  });

  it("invalidates actual separate root when the persistent provider unmounts", async () => {
    const deal = 51;
    navigation.path = `/crm/deals/${deal}`;
    rootReads(); const view = mount(); let lease!: InvoiceOwnerLease, opened!: ReturnType<typeof openOwnedInvoiceIssuance>;
    await act(async () => { lease = await workflow.admitOwnedInvoice(String(deal)); opened = trackedRoot(lease); }); await screen.findByRole("cell", { name: "Only A draft · SYN · #11" });
    view.unmount(); expect(await screen.findByRole("alert")).toHaveTextContent("Контекст счёта изменился"); expect(lease.isCurrent()).toBe(false); await rootClose(opened);
  });
});
