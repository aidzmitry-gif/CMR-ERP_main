
import type { InvoiceOwnerLease } from "./invoice-issuance-api";
import type { DealCatalogPriceContextV2 } from "./catalog-price-api";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
const realSetTimeout = globalThis.setTimeout.bind(globalThis);
const realClearTimeout = globalThis.clearTimeout.bind(globalThis);
async function bounded<T>(promise: Promise<T>, milliseconds = 1500): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([promise, new Promise<never>((_resolve, reject) => {
      timer = realSetTimeout(() => reject(new Error("late ownership ACK test did not drain")), milliseconds);
    })]);
  } finally { if (timer) realClearTimeout(timer); }
}
const context: DealCatalogPriceContextV2 = { version: 2, current_principal: "app_user:71", organization_id: 7, installation_revision: 3,
  deal_id: 1, deal_identity: { id: 1, crm_client_id: null, crm_contact_id: null, counterparty_id: 9, branch_id: null, owner_id: 8 },
  as_of: "2026-11-09", edit_token: "a".repeat(64), catalog_price_currency: null, organization_default_currency: "BYN",
  organization_default_revision: 2, currency: "BYN", currency_source: "organization", currency_active: true, available_currencies: [] };
type InvoiceApi = typeof import("./invoice-issuance-api");
let invoiceApi!: InvoiceApi;
let ownershipApi!: typeof import("./deal-ownership-api");
function owner() { return invoiceApi.createInvoiceOwnerLease(context, () => true, invoiceApi.createInvoiceOwnerWitnessStore()); }
function journalRaw(lease: InvoiceOwnerLease, operation: "ownership"): { key: string; raw: string; row: Record<string, unknown> } {
  const key = `erp-invoice-owned-v2:${lease.context.expected_deal_identity.id}:${operation}:new:${encodeURIComponent(lease.key)}`;
  const raw = sessionStorage.getItem(key);
  if (raw === null) throw new Error("dispatched ownership journal missing in fetch mock");
  return { key, raw, row: JSON.parse(raw) as Record<string, unknown> };
}
const envelope = { version: 2, context: { current_principal: "app_user:71", organization_id: 7, installation_revision: 3, deal_identity: context.deal_identity } };
function response(value: unknown, status = 200) { return new Response(JSON.stringify(value), { status, headers: { "cache-control": "private, no-store", "content-type": "application/json" } }); }
beforeEach(async () => {
  sessionStorage.clear();
  vi.resetModules();
  invoiceApi = await import("./invoice-issuance-api");
  ownershipApi = await import("./deal-ownership-api");
});
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });
const snapshot = { deal_id: 1, number: "SYN-1", counterparty: "Synthetic buyer", owner_id: 8, documents: [] };
const confirmed = { organization_id: 7, deal_id: 1, snapshot, evidence: "Synthetic source", actor: "historical-chief" };
describe("G03 owned organization binding", () => {
  it("uses exact v2 preview and records immutable claim before the single POST", async () => {
    const lease = owner();
    const fetcher = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("ownership-preview-v2")) return response({ ...envelope, result: { assigned: false, snapshot } });
      const saved = journalRaw(lease, "ownership");
      expect(saved.row).toMatchObject({ phase: "dispatched" });
      expect((saved.row.request as Record<string, unknown>).body).toBe(init!.body);
      expect(JSON.parse(init!.body as string)).toEqual({ context: lease.context, expected_snapshot: snapshot, evidence: "Synthetic source" });
      return response({ ...envelope, result: confirmed });
    }); vi.stubGlobal("fetch", fetcher);
    expect(await ownershipApi.previewOwnedOwnership(lease)).toEqual({ assigned: false, snapshot });
    const entry = ownershipApi.prepareOwnedOwnership(lease, snapshot, "Synthetic source"); await ownershipApi.claimOwnedOwnership(lease, entry);
    expect(ownershipApi.loadOwnedOwnership(lease)).toMatchObject({ phase: "confirmed", request: entry.request, result: confirmed });
    expect(fetcher.mock.calls.map(([url]) => url)).toEqual(["/api/sales/organizations/7/deals/1/ownership-preview-v2", "/api/sales/organizations/7/deals/1/ownership-v2"]);
  });
  it.each([403, 409])("does not convert initial %s into readiness or a legacy fallback", async status => {
    const lease = owner(), entry = ownershipApi.prepareOwnedOwnership(lease, snapshot, "Synthetic source");
    const fetcher = vi.fn().mockResolvedValue(response({}, status)); vi.stubGlobal("fetch", fetcher);
    await expect(ownershipApi.claimOwnedOwnership(lease, entry)).rejects.toMatchObject({ status });
    expect(invoiceApi.matchingInvoiceV2Journal(lease, entry.request)).toMatchObject({ phase: "rejected", request: entry.request }); expect(fetcher).toHaveBeenCalledTimes(1);
  });
  it("does not accept assigned true as evidence for an unknown original claim", async () => {
    const lease = owner(), entry = ownershipApi.prepareOwnedOwnership(lease, snapshot, "Synthetic source");
    const fetcher = vi.fn().mockRejectedValueOnce(new Error("lost")).mockResolvedValueOnce(response({ ...envelope, result: { assigned: true, snapshot } })); vi.stubGlobal("fetch", fetcher);
    await expect(ownershipApi.claimOwnedOwnership(lease, entry)).rejects.toThrow();
    expect(await ownershipApi.previewOwnedOwnership(lease)).toEqual({ assigned: true, snapshot });
    expect(ownershipApi.loadOwnedOwnership(lease)).toMatchObject({ phase: "unknown", request: entry.request });
    fetcher.mockResolvedValueOnce(response({}, 409)); await expect(ownershipApi.claimOwnedOwnership(lease, entry)).rejects.toMatchObject({ status: 409 });
    expect(ownershipApi.loadOwnedOwnership(lease)?.phase).toBe("unknown");
    expect(fetcher.mock.calls[2][1].body).toBe(entry.request.body);
  });
  it.each(["evidence", "snapshot", "principal"])("rejects an ACK with different %s and retains unknown evidence", async field => {
    const lease = owner(), entry = ownershipApi.prepareOwnedOwnership(lease, snapshot, "Synthetic source");
    const result = { ...confirmed, ...(field === "evidence" ? { evidence: "Changed" } : {}), ...(field === "snapshot" ? { snapshot: { ...snapshot, owner_id: 99 } } : {}) };
    const value = { ...envelope, context: { ...envelope.context, ...(field === "principal" ? { current_principal: "app_user:72" } : {}) }, result };
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(value)));
    await expect(ownershipApi.claimOwnedOwnership(lease, entry)).rejects.toThrow(); expect(ownershipApi.loadOwnedOwnership(lease)).toMatchObject({ phase: "unknown", request: entry.request });
  });
  it("keeps a late exact ACK only in the original journal after lease invalidation", async () => {
    const lease = owner(), entry = ownershipApi.prepareOwnedOwnership(lease, snapshot, "Synthetic source");
    let resolveFetch: ((value: Response) => void) | undefined, released = false;
    const ack = response({ ...envelope, result: confirmed });
    const release = () => { if (released) return; released = true; resolveFetch?.(ack); };
    const fetcher = vi.fn(() => new Promise<Response>(resolve => {
      resolveFetch = resolve;
      if (released) resolve(ack);
    })); vi.stubGlobal("fetch", fetcher);
    const sent = ownershipApi.claimOwnedOwnership(lease, entry);
    const observed = sent.then(value => ({ state: "fulfilled" as const, value }), error => ({ state: "rejected" as const, error }));
    try {
      expect(fetcher).toHaveBeenCalledTimes(1);
      invoiceApi.invalidateInvoiceOwnerLease(lease);
      release();
      const outcome = await bounded(observed);
      expect(outcome.state).toBe("fulfilled");
      expect(JSON.parse(sessionStorage.getItem(sessionStorage.key(0)!)!)).toMatchObject({ phase: "confirmed", request: entry.request, result: confirmed });
      expect(() => invoiceApi.loadInvoiceV2Journal(lease, "ownership")).toThrow(); expect(fetcher).toHaveBeenCalledTimes(1);
    } finally {
      release();
      await bounded(observed);
    }
  });
});
