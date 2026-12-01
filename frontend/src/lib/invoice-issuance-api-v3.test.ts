import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  decodeInvoiceIssuanceV3Issue, decodeInvoiceIssuanceV3Reconcile, freezeInvoiceIssuanceV3Request,
  type Allocation, type FrozenInvoiceIssuanceV3, type InvoiceInput, type InvoiceItem, type InvoiceOwnerLease, type InvoicePreview,
} from "./invoice-issuance-api";
import type { DealCatalogPriceContextV2 } from "./catalog-price-api";
import { input, preview, result as legacyIssuedResult, response as legacyHttp } from "@/test/invoice-issuance-fixtures";

const realSetTimeout = globalThis.setTimeout.bind(globalThis);
const realClearTimeout = globalThis.clearTimeout.bind(globalThis);

const context = {
  version: 2, expected_principal: "app_user:7", organization_id: 101, installation_revision: 1,
  expected_deal_identity: { id: 42, crm_client_id: null, crm_contact_id: null, counterparty_id: 11, branch_id: null, owner_id: 9 },
};
type TestOriginSlice = { source_movement_id: number; receipt_line_id: number; qty: string };
type TestAllocation = { line_no: number; warehouse: string; qty: string; origin_slices?: TestOriginSlice[] | null };
type TestCommand = {
  reserve_mode?: string; organization_id: number; currency: string; document_date: string; valid_until: string;
  document_id: null; pricing: Array<Record<string, unknown>>; pricing_evidence: string; request_key: string;
  expected_document_version: number; expected_basis_digest: string; allocations: TestAllocation[];
  evidence: string | null; journal_complete: boolean | null; unreserved_confirmed: boolean;
};
type TestWire = { version: number; context: typeof context; source: string; document_id: number | null; command: TestCommand;
  follow_up?: { text: string; at: string } | null };
const baseCommand = (): TestCommand => ({
  reserve_mode: "on_order", organization_id: 101, currency: "BYN", document_date: "2026-09-01", valid_until: "2026-09-06",
  document_id: null, pricing: [{ item_id: 17, unit_price_net: "100.00", vat_rate: "20.00" }],
  pricing_evidence: "Legacy negotiated net price", request_key: "legacy-net-key-1", expected_document_version: 2,
  expected_basis_digest: "a".repeat(64), allocations: [], evidence: null, journal_complete: null, unreserved_confirmed: true,
});

describe("invoice issuance V3 journal admission", () => {
  it("binds the full-payment date and agreement reference to the frozen request", async () => {
    const original = wire(null);
    const term = { due_on: "2026-09-30", basis: "Договор 12" };
    const withTerm = (value: typeof term) => ({
      ...original, command: { ...original.command, fixed_payment_term: value },
    });
    const dated = await freezeInvoiceIssuanceV3Request(withTerm(term));
    expect(JSON.parse(dated.body).command.fixed_payment_term).toEqual(term);
    expect(dated.requestHash).not.toBe((await freezeInvoiceIssuanceV3Request(original)).requestHash);
    expect(dated.requestHash).not.toBe((await freezeInvoiceIssuanceV3Request(withTerm({ ...term, basis: "Договор 13" }))).requestHash);
    await expect(freezeInvoiceIssuanceV3Request(withTerm({ ...term, basis: " " }))).rejects.toThrow();
  });
  it("classifies a truly empty deal snapshot as fresh", async () => {
    const { api, lease } = await journalRealm();
    expect(sessionStorage.length).toBe(0);
    assertReadOnlyRoute(api, lease, null, { kind: "fresh" });
  });

  it("returns only an opaque V1 conflict for a legacy pending request", async () => {
    const { api, lease } = await journalRealm();
    const pending = legacyPending(api);
    api.savePending(pending);
    const key = `erp-invoice-pending-v1:${context.expected_deal_identity.id}`;
    const raw = sessionStorage.getItem(key)!;
    expect(raw).toBe(JSON.stringify(pending));
    assertReadOnlyRoute(api, lease, null, { kind: "v1_opaque_conflict" });
    expect(sessionStorage.getItem(key)).toBe(raw);
  });

  it("classifies a corrupt same-deal journal as conflict without changing its bytes", async () => {
    const { api, lease } = await journalRealm();
    const prepared = await preparedV2Issuance(api, lease, 22);
    sessionStorage.setItem(prepared.key, "{corrupt synthetic journal");
    assertReadOnlyRoute(api, lease, 22, { kind: "foreign_or_corrupt_conflict" });
    expect(sessionStorage.getItem(prepared.key)).toBe("{corrupt synthetic journal");
  });

  it.each(["prepared", "unknown", "confirmed"] as const)(
    "routes exact V2 replacement target in phase %s beside its confirmed original", async phase => {
      const first = await journalRealm();
      const original = await preparedV2Issuance(first.api, first.lease, 17);
      const originalSaved = await confirmV2Issuance(first.api, first.lease, original.journal);

      const second = await journalRealm();
      const replacement = await preparedV2Issuance(second.api, second.lease, 22);
      let replacementRaw = replacement.raw;
      if (phase === "unknown") replacementRaw = (await makeUnknownV2Issuance(second.api, second.lease, replacement.journal)).raw;
      if (phase === "confirmed") replacementRaw = (await confirmV2Issuance(second.api, second.lease, replacement.journal)).raw;
      const expectedJournal = JSON.parse(replacementRaw);

      const reader = await journalRealm();
      assertReadOnlyRoute(reader.api, reader.lease, 22, {
        kind: "exact_v2_issuance", journal: expectedJournal,
      });
      expect(sessionStorage.getItem(originalSaved.key)).toBe(originalSaved.raw);
      expect(sessionStorage.getItem(replacement.key)).toBe(replacementRaw);
    },
  );

  it("routes a missing draft beside a confirmed V2 original only to V2 replacement preparation", async () => {
    const first = await journalRealm();
    const original = await preparedV2Issuance(first.api, first.lease, 17);
    const originalSaved = await confirmV2Issuance(first.api, first.lease, original.journal);
    const reader = await journalRealm();
    assertReadOnlyRoute(reader.api, reader.lease, 22, { kind: "v2_replacement_preparation" });
    expect(sessionStorage.getItem(originalSaved.key)).toBe(originalSaved.raw);
  });

  it("does not treat a create target as a V2 replacement beside confirmed draft history", async () => {
    const first = await journalRealm();
    const history = await preparedV2Issuance(first.api, first.lease, 17);
    const historySaved = await confirmV2Issuance(first.api, first.lease, history.journal);
    const reader = await journalRealm();
    assertReadOnlyRoute(reader.api, reader.lease, null, { kind: "admission_conflict" });
    expect(sessionStorage.getItem(historySaved.key)).toBe(historySaved.raw);
  });

  it("classifies a foreign-principal unresolved target without exposing or changing it", async () => {
    const first = await journalRealm();
    const foreignLease = first.api.createInvoiceOwnerLease(
      { ...journalOwnerContext(), current_principal: "app_user:8" }, () => true,
      first.api.createInvoiceOwnerWitnessStore());
    const foreign = await preparedV2Issuance(first.api, foreignLease, 22);
    const reader = await journalRealm();
    assertReadOnlyRoute(reader.api, reader.lease, 22, { kind: "foreign_or_corrupt_conflict" });
    expect(sessionStorage.getItem(foreign.key)).toBe(foreign.raw);
  });

  it("does not hide foreign confirmed history when classifying a create target", async () => {
    const first = await journalRealm();
    const foreignLease = first.api.createInvoiceOwnerLease(
      { ...journalOwnerContext(), current_principal: "app_user:8" }, () => true,
      first.api.createInvoiceOwnerWitnessStore());
    const foreign = await preparedV2Issuance(first.api, foreignLease, 17);
    const foreignSaved = await confirmV2Issuance(first.api, foreignLease, foreign.journal);
    const reader = await journalRealm();
    assertReadOnlyRoute(reader.api, reader.lease, null, { kind: "foreign_or_corrupt_conflict" });
    expect(sessionStorage.getItem(foreignSaved.key)).toBe(foreignSaved.raw);
  });

  it("keeps an unresolved same-deal V2 and V3 mixture in admission conflict", async () => {
    const v2Realm = await journalRealm();
    const v2 = await preparedV2Issuance(v2Realm.api, v2Realm.lease, 22);
    sessionStorage.removeItem(v2.key);

    const v3Realm = await journalRealm();
    const v3 = await preparedV3(v3Realm.api, v3Realm.lease, "v3-router-mixed-protocol");
    const v3Key = v3JournalKey();
    const v3Raw = sessionStorage.getItem(v3Key)!;
    sessionStorage.removeItem(v3Key);
    sessionStorage.setItem(v2.key, v2.raw);
    sessionStorage.setItem(v3Key, v3Raw);

    const reader = await journalRealm();
    assertReadOnlyRoute(reader.api, reader.lease, 22, { kind: "admission_conflict" });
    expect(sessionStorage.getItem(v2.key)).toBe(v2.raw);
    expect(sessionStorage.getItem(v3Key)).toBe(v3Raw);
    expect(v3.phase).toBe("prepared");
  });

  it("routes an exact prepared V3 slot as untrusted after opening a fresh realm", async () => {
    const first = await journalRealm();
    const prepared = await preparedV3(first.api, first.lease, "v3-router-fresh-realm");
    const key = v3JournalKey(), raw = sessionStorage.getItem(key)!;
    const reader = await journalRealm();
    assertReadOnlyRoute(reader.api, reader.lease, null, {
      kind: "exact_v3_issuance", journal: JSON.parse(raw), trusted: false,
    });
    expect(prepared.phase).toBe("prepared");
  });

  it("routes an exact rejected V3 slot instead of treating it as fresh", async () => {
    const first = await journalRealm();
    const prepared = await preparedV3(first.api, first.lease, "v3-router-rejected-slot");
    const key = v3JournalKey(), raw = JSON.stringify({ ...prepared, phase: "rejected", result: null });
    sessionStorage.setItem(key, raw);
    const reader = await journalRealm();
    assertReadOnlyRoute(reader.api, reader.lease, null, {
      kind: "exact_v3_issuance", journal: JSON.parse(raw), trusted: false,
    });
    expect(sessionStorage.getItem(key)).toBe(raw);
  });

  it("blocks an exact V2 issuance route when an unresolved V2 ownership sibling exists", async () => {
    const ownershipRealm = await journalRealm();
    const ownershipApi = await import("./deal-ownership-api");
    const expectedSnapshot = { deal_id: context.expected_deal_identity.id, number: "SYN-42",
      counterparty: "Synthetic buyer", owner_id: context.expected_deal_identity.owner_id, documents: [] };
    const ownership = ownershipApi.prepareOwnedOwnership(ownershipRealm.lease, expectedSnapshot,
      "Synthetic unresolved ownership");
    const ownershipKey = Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index)!)
      .find(key => key.startsWith(`erp-invoice-owned-v2:${context.expected_deal_identity.id}:ownership:`))!;
    const ownershipRaw = sessionStorage.getItem(ownershipKey)!;
    sessionStorage.removeItem(ownershipKey);

    const issuanceRealm = await journalRealm();
    const issuance = await preparedV2Issuance(issuanceRealm.api, issuanceRealm.lease, 22);
    sessionStorage.removeItem(issuance.key);
    sessionStorage.setItem(ownershipKey, ownershipRaw);
    sessionStorage.setItem(issuance.key, issuance.raw);

    const reader = await journalRealm();
    assertReadOnlyRoute(reader.api, reader.lease, 22, { kind: "admission_conflict" });
    expect(sessionStorage.getItem(ownershipKey)).toBe(ownershipRaw);
    expect(sessionStorage.getItem(issuance.key)).toBe(issuance.raw);
    expect(ownership.phase).toBe("prepared");
  });

  it("allows the existing confirmed ownership/client combination for fresh invoice routing", async () => {
    const { api, lease } = await journalRealm();
    await seedConfirmedV2(lease, "ownership");
    await seedConfirmedV2(lease, "client");
    expect(allJournalRaw()).toHaveLength(2);
    assertReadOnlyRoute(api, lease, null, { kind: "fresh" });
    expect(allJournalRaw()).toHaveLength(2);
  });

  it("blocks V3 preparation while an exact V1 pending request exists", async () => {
    const { api, lease } = await journalRealm(), first = legacyPending(api);
    const v1Key = `erp-invoice-pending-v1:${context.expected_deal_identity.id}`;
    const issued = { ...legacyIssuedResult, organization_id: context.organization_id };
    const fetcher = vi.fn((url: string, init?: RequestInit) => {
      if (url === first.endpoint && init?.method === "POST") {
        expect(sessionStorage.getItem(v1Key)).toBe(JSON.stringify(first));
        expect(init?.body).toBe(first.body);
        return Promise.resolve(legacyHttp(issued));
      }
      expect(url).toBe(first.endpoint);
      expect(init?.method).toBe("GET");
      expect(init?.body).toBeUndefined();
      return Promise.resolve(legacyHttp([issued.document]));
    });
    vi.stubGlobal("fetch", fetcher);
    api.savePending(first);
    expect(sessionStorage.getItem(v1Key)).toBe(JSON.stringify(first));
    await expect(api.issueInvoice(first)).resolves.toEqual(issued);
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(fetcher.mock.calls[0][0]).toBe(first.endpoint);
    expect(fetcher.mock.calls[0][1]?.method).toBe("POST");
    expect(fetcher.mock.calls[0][1]?.body).toBe(first.body);
    expect(fetcher.mock.calls[1][0]).toBe(first.endpoint);
    expect(fetcher.mock.calls[1][1]?.method).toBe("GET");
    expect(fetcher.mock.calls[1][1]?.body).toBeUndefined();
    expect(api.clearPendingIfMatches(first)).toBe(true);
    const pending = legacyPending(api);
    api.savePending(pending);
    const key = v1Key, raw = sessionStorage.getItem(key);
    await expect(preparedV3(api, lease, "v3-after-v1")).rejects.toThrow();
    expect(sessionStorage.getItem(key)).toBe(raw);
    expect(Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index))).toEqual([key]);
  });

  it("blocks V3 preparation while an unresolved V2 operation exists", async () => {
    const { api, lease } = await journalRealm();
    const request = api.frozenInvoiceV2Request(lease, "ownership", { evidence: "Synthetic V2 ownership" });
    const entry = api.saveInvoiceV2Journal(lease, request);
    const v2Key = Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index)!)
      .find(key => key.startsWith(`erp-invoice-owned-v2:${context.expected_deal_identity.id}:`))!;
    const raw = sessionStorage.getItem(v2Key);
    await expect(preparedV3(api, lease, "v3-after-v2")).rejects.toThrow();
    expect(sessionStorage.getItem(v2Key)).toBe(raw);
    expect(entry.phase).toBe("prepared");
  });

  it("blocks V1 and V2 entrypoints while a same-deal V3 request is prepared", async () => {
    const { api, lease } = await journalRealm(), entry = await preparedV3(api, lease, "v3-before-v1-v2");
    const deal = context.expected_deal_identity.id, v3Key = v3JournalKey(), originalV3Raw = sessionStorage.getItem(v3Key)!;
    const pending = legacyPending(api), v1Key = `erp-invoice-pending-v1:${deal}`, fetcher = vi.fn().mockResolvedValue(v3Http({ detail: "denied" }, 403));
    vi.stubGlobal("fetch", fetcher);
    let saveError: unknown, issueError: unknown, v2Error: unknown;
    try {
      try { api.savePending(pending); } catch (error) { saveError = error; }
      try { await api.issueInvoice(pending); } catch (error) { issueError = error; }
      sessionStorage.removeItem(v1Key);
      const request = api.frozenInvoiceV2Request(lease, "ownership", { evidence: "Synthetic V2 ownership" });
      try { api.saveInvoiceV2Journal(lease, request); } catch (error) { v2Error = error; }

      expect(saveError).toBeInstanceOf(Error);
      expect(issueError).toBeInstanceOf(Error);
      expect(v2Error).toBeInstanceOf(Error);
      expect(fetcher).not.toHaveBeenCalled();
      expect(sessionStorage.getItem(v1Key)).toBeNull();
      expect(sessionStorage.getItem(v3Key)).toBe(originalV3Raw);
      expect(JSON.parse(originalV3Raw)).toMatchObject({ request: entry.request, phase: "prepared" });
      expect(Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index))).toEqual([v3Key]);
    } finally {
      sessionStorage.removeItem(v1Key);
      for (const key of Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index)!)) {
        if (key.startsWith(`erp-invoice-owned-v2:${deal}:`)) sessionStorage.removeItem(key);
      }
    }
  });

  it.each([400, 403, 409, 422, 429])("keeps V3 %s outcome unresolved and blocks a new key", async status => {
    const { api, lease } = await journalRealm(), entry = await preparedV3(api, lease, `v3-http-${status}-request`);
    const key = v3JournalKey(), fetcher = vi.fn().mockResolvedValue(v3Http({ detail: `synthetic ${status}` }, status));
    vi.stubGlobal("fetch", fetcher);
    await expect(api.issueInvoiceIssuanceV3(lease, entry)).rejects.toMatchObject({ status, uncertain: true });
    const raw = sessionStorage.getItem(key)!;
    expect(JSON.parse(raw)).toMatchObject({ phase: "unknown", request: entry.request });
    const next = wireForLease(lease, `v3-http-${status}-new-key`);
    await expect(api.prepareInvoiceIssuanceV3(lease, next)).rejects.toThrow();
    expect(sessionStorage.getItem(key)).toBe(raw);
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it("returns an uncertain error when a successful V3 response fails receipt validation", async () => {
    const { api, lease } = await journalRealm(), entry = await preparedV3(api, lease, "v3-malformed-ack-is-unknown");
    const malformed = issueEnvelope(entry.request);
    malformed.request_hash = "f".repeat(64);
    const fetcher = vi.fn().mockResolvedValueOnce(v3Http(malformed));
    vi.stubGlobal("fetch", fetcher);
    const error = await api.issueInvoiceIssuanceV3(lease, entry).catch(value => value);
    expect(error).toMatchObject({ uncertain: true });
    const key = v3JournalKey(), saved = sessionStorage.getItem(key)!;
    expect(JSON.parse(saved)).toMatchObject({ phase: "unknown", request: entry.request, result: null });
    await expect(preparedV3(api, lease, "v3-after-malformed-ack")).rejects.toThrow();
    expect(sessionStorage.getItem(key)).toBe(saved);
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it("blocks a fresh V3 key when a persisted rejected request hash is tampered", async () => {
    const first = await journalRealm(), entry = await preparedV3(first.api, first.lease, "v3-rejected-hash-tamper");
    const key = v3JournalKey(), prepared = JSON.parse(sessionStorage.getItem(key)!);
    expect(prepared.phase).toBe("prepared");
    const rejectedRaw = JSON.stringify({ ...prepared, phase: "rejected", result: null });
    sessionStorage.setItem(key, rejectedRaw);
    const rejected = JSON.parse(rejectedRaw), originalHash = rejected.request.requestHash;
    rejected.request.requestHash = "f".repeat(64);
    expect(rejected.request.requestHash).not.toBe(originalHash);
    const tamperedRaw = JSON.stringify(rejected);
    sessionStorage.setItem(key, tamperedRaw);

    vi.resetModules();
    const api = await import("./invoice-issuance-api");
    const lease = api.createInvoiceOwnerLease(journalOwnerContext(), () => true, api.createInvoiceOwnerWitnessStore());
    const fetcher = vi.fn();
    vi.stubGlobal("fetch", fetcher);
    await expect(api.prepareInvoiceIssuanceV3(lease, wireForLease(lease, "v3-after-rejected-hash-tamper"))).rejects.toThrow();
    expect(fetcher).not.toHaveBeenCalled();
    expect(sessionStorage.getItem(key)).toBe(tamperedRaw);
    expect(Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index))).toEqual([key]);
    expect(entry.phase).toBe("prepared");
  });

  it("allows exact read and reconcile of a rejected slot but never reissues it", async () => {
    const first = await journalRealm(), prepared = await preparedV3(first.api, first.lease, "v3-exact-rejected-slot");
    const key = v3JournalKey(), rejectedRaw = JSON.stringify({ ...prepared, phase: "rejected", result: null });
    sessionStorage.setItem(key, rejectedRaw);

    vi.resetModules();
    const api = await import("./invoice-issuance-api");
    const lease = api.createInvoiceOwnerLease(journalOwnerContext(), () => true, api.createInvoiceOwnerWitnessStore());
    const fetcher = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>(() => Promise.resolve(v3Http({
      version: 3, context: responseContext(), request_key: prepared.request.requestKey,
      request_hash: prepared.request.requestHash, state: "not_observed", receipt: null, current_document: null,
    })));
    vi.stubGlobal("fetch", fetcher);
    const rejected = api.loadInvoiceIssuanceV3Journal(lease);
    expect(rejected).toMatchObject({ phase: "rejected", request: prepared.request, result: null });
    await expect(api.issueInvoiceIssuanceV3(lease, rejected!)).rejects.toThrow();
    expect(fetcher).not.toHaveBeenCalled();
    await expect(api.reconcileInvoiceIssuanceV3(lease, rejected!)).resolves.toEqual({
      state: "not_observed", receipt: null, current_document: null,
    });
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][0]).toBe(`/api/sales/deals/${context.expected_deal_identity.id}/invoice-issuance-v3/reconcile`);
    expect(fetcher.mock.calls[0][1]?.body).toBe(prepared.request.body);
    expect(sessionStorage.getItem(key)).toBe(rejectedRaw);
    expect(Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index))).toEqual([key]);
  });

  it("reconciles a found receipt for the exact rejected slot into that same slot", async () => {
    const first = await journalRealm(), prepared = await preparedV3(first.api, first.lease, "v3-rejected-found-reconcile");
    const key = v3JournalKey(), rejectedRaw = JSON.stringify({ ...prepared, phase: "rejected", result: null });
    sessionStorage.setItem(key, rejectedRaw);

    vi.resetModules();
    const api = await import("./invoice-issuance-api");
    const lease = api.createInvoiceOwnerLease(journalOwnerContext(), () => true, api.createInvoiceOwnerWitnessStore());
    const found = { version: 3, context: responseContext(), request_key: prepared.request.requestKey,
      request_hash: prepared.request.requestHash, state: "found", receipt: result(), current_document: resultDocument() };
    const fetcher = vi.fn((url: string, init?: RequestInit) => {
      expect(url).toBe(`/api/sales/deals/${context.expected_deal_identity.id}/invoice-issuance-v3/reconcile`);
      expect(init?.body).toBe(prepared.request.body);
      return Promise.resolve(v3Http(found));
    });
    vi.stubGlobal("fetch", fetcher);
    const rejected = api.loadInvoiceIssuanceV3Journal(lease);
    expect(rejected).toMatchObject({ phase: "rejected", request: prepared.request });
    await expect(api.reconcileInvoiceIssuanceV3(lease, rejected!)).resolves.toMatchObject({ state: "found", receipt: result() });
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(JSON.parse(sessionStorage.getItem(key)!)).toMatchObject({ phase: "confirmed", request: prepared.request, result: result() });
    expect(Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index))).toEqual([key]);
  });

  it("holds a rejected V3 witness if its exact slot disappears after observation", async () => {
    const first = await journalRealm(), prepared = await preparedV3(first.api, first.lease, "v3-rejected-slot-disappears");
    const key = v3JournalKey(), rejectedRaw = JSON.stringify({ ...prepared, phase: "rejected", result: null });
    sessionStorage.setItem(key, rejectedRaw);

    vi.resetModules();
    const api = await import("./invoice-issuance-api");
    const lease = api.createInvoiceOwnerLease(journalOwnerContext(), () => true, api.createInvoiceOwnerWitnessStore());
    expect(api.loadInvoiceIssuanceV3Journal(lease)).toMatchObject({ phase: "rejected", request: prepared.request });
    sessionStorage.removeItem(key);
    const fetcher = vi.fn();
    vi.stubGlobal("fetch", fetcher);
    await expect(api.prepareInvoiceIssuanceV3(lease, wireForLease(lease, "v3-after-rejected-slot-disappears"))).rejects.toThrow();
    expect(fetcher).not.toHaveBeenCalled();
    expect(sessionStorage.length).toBe(0);
  });

  it("prepares a V3 request when the journal is empty", async () => {
    const { api, lease } = await journalRealm();
    expect(sessionStorage.length).toBe(0);
    const fetcher = vi.fn();
    vi.stubGlobal("fetch", fetcher);
    const entry = await preparedV3(api, lease, "v3-empty-journal-positive-control");
    expect(entry.phase).toBe("prepared");
    expect(fetcher).not.toHaveBeenCalled();
    expect(Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index))).toEqual([v3JournalKey()]);
  });

  it("admits same-context ownership after a live verified V3 terminal receipt", async () => {
    const { api, lease } = await journalRealm(), entry = await preparedV3(api, lease, "v3-confirmed-allows-ownership");
    const fetcher = vi.fn().mockResolvedValueOnce(v3Http(issueEnvelope(entry.request)));
    vi.stubGlobal("fetch", fetcher);
    await api.issueInvoiceIssuanceV3(lease, entry);
    const key = v3JournalKey(), originalRaw = sessionStorage.getItem(key)!;
    expect(JSON.parse(originalRaw)).toMatchObject({ phase: "confirmed", request: entry.request, result: result() });

    const ownershipApi = await import("./deal-ownership-api");
    const snapshot = ownershipSnapshotForV3(lease);
    const ownership = ownershipApi.prepareOwnedOwnership(lease, snapshot, "Synthetic confirmed V3 follow-up");
    expect(ownership).toMatchObject({ phase: "prepared", request: { operation: "ownership", documentId: null } });
    expect(sessionStorage.getItem(key)).toBe(originalRaw);
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index))).toHaveLength(2);
  });

  it("requires an explicit actor-bound preflight before a reloaded confirmed receipt unlocks ownership", async () => {
    const first = await journalRealm(), entry = await preparedV3(first.api, first.lease, "v3-preflight-confirmed-reload");
    const issueFetcher = vi.fn().mockResolvedValueOnce(v3Http(issueEnvelope(entry.request, { result: result(true) })));
    vi.stubGlobal("fetch", issueFetcher);
    await first.api.issueInvoiceIssuanceV3(first.lease, entry);
    const key = v3JournalKey(), confirmedRaw = sessionStorage.getItem(key)!;
    expect(JSON.parse(confirmedRaw)).toMatchObject({ phase: "confirmed", request: entry.request, result: result(true) });

    vi.resetModules();
    const api: InvoiceApiModule = await import("./invoice-issuance-api");
    const ownershipApi = await import("./deal-ownership-api");
    const lease = api.createInvoiceOwnerLease(journalOwnerContext(), () => true, api.createInvoiceOwnerWitnessStore());
    const fetcher = vi.fn((url: string, init?: RequestInit) => {
      expect(url).toBe(`/api/sales/deals/${context.expected_deal_identity.id}/invoice-issuance-v3/reconcile`);
      expect(init?.method).toBe("POST");
      expect(init?.body).toBe(entry.request.body);
      expect(init?.cache).toBe("no-store");
      return Promise.resolve(v3Http({ version: 3, context: responseContext(), request_key: entry.request.requestKey,
        request_hash: entry.request.requestHash, state: "found", receipt: result(false), current_document: resultDocument() }));
    });
    vi.stubGlobal("fetch", fetcher);
    expect(() => api.loadInvoiceIssuanceV3Journal(lease)).toThrow();
    expect(() => ownershipApi.prepareOwnedOwnership(lease, ownershipSnapshotForV3(lease), "Synthetic before preflight")).toThrow();
    expect(sessionStorage.getItem(key)).toBe(confirmedRaw);

    await api.preflightInvoiceIssuanceV3(lease);
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(sessionStorage.getItem(key)).toBe(confirmedRaw);
    expect(api.loadInvoiceIssuanceV3Journal(lease)).toMatchObject({ phase: "confirmed", result: result(true) });
    expect(ownershipApi.prepareOwnedOwnership(lease, ownershipSnapshotForV3(lease), "Synthetic after preflight"))
      .toMatchObject({ phase: "prepared", request: { operation: "ownership" } });
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index))).toHaveLength(2);
    expect(sessionStorage.getItem(key)).toBe(confirmedRaw);
  });

  it.each(["not_observed", "receipt_mismatch"] as const)(
    "revokes confirmed receipt trust after authoritative reconcile %s until a later exact preflight",
    async contradiction => {
      const { api, lease } = await journalRealm();
      const entry = await preparedV3(api, lease, `v3-confirmed-reconcile-${contradiction}`);
      const issueFetcher = vi.fn().mockResolvedValueOnce(v3Http(issueEnvelope(entry.request)));
      vi.stubGlobal("fetch", issueFetcher);
      await api.issueInvoiceIssuanceV3(lease, entry);
      const confirmed = api.loadInvoiceIssuanceV3Journal(lease)!;
      const key = v3JournalKey(), originalRaw = sessionStorage.getItem(key)!;
      const keysBefore = Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index)).sort();
      const found = { version: 3, context: responseContext(), request_key: entry.request.requestKey,
        request_hash: entry.request.requestHash, state: "found", receipt: result(false), current_document: resultDocument() };
      const contradictionResponse = contradiction === "not_observed"
        ? { ...found, state: "not_observed", receipt: null, current_document: null }
        : { ...found, receipt: result(false, resultDocument({ number: "OTHER-SYNTHETIC" })),
          current_document: resultDocument({ number: "OTHER-SYNTHETIC" }) };
      const reconcileFetcher = vi.fn()
        .mockResolvedValueOnce(v3Http(contradictionResponse))
        .mockResolvedValueOnce(v3Http(found));
      vi.stubGlobal("fetch", reconcileFetcher);
      const ownershipApi = await import("./deal-ownership-api");

      await expect(api.reconcileInvoiceIssuanceV3(lease, confirmed)).rejects.toThrow();
      expect(sessionStorage.getItem(key)).toBe(originalRaw);
      expect(Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index)).sort()).toEqual(keysBefore);
      expect(() => api.loadInvoiceIssuanceV3Journal(lease)).toThrow();
      expect(() => ownershipApi.prepareOwnedOwnership(lease, ownershipSnapshotForV3(lease), "Synthetic before recheck")).toThrow();
      expect(reconcileFetcher).toHaveBeenCalledTimes(1);
      expect(issueFetcher).toHaveBeenCalledTimes(1);

      await api.preflightInvoiceIssuanceV3(lease);
      expect(reconcileFetcher).toHaveBeenCalledTimes(2);
      expect(sessionStorage.getItem(key)).toBe(originalRaw);
      expect(api.loadInvoiceIssuanceV3Journal(lease)).toMatchObject({ phase: "confirmed", request: entry.request });
      expect(ownershipApi.prepareOwnedOwnership(lease, ownershipSnapshotForV3(lease), "Synthetic after recheck"))
        .toMatchObject({ phase: "prepared", request: { operation: "ownership" } });
      expect(sessionStorage.getItem(key)).toBe(originalRaw);
    },
  );

  it("does not trust a confirmed V3 journal whose stored request hash changed after reload", async () => {
    const first = await journalRealm(), entry = await preparedV3(first.api, first.lease, "v3-preflight-tampered-hash");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(v3Http(issueEnvelope(entry.request))));
    await first.api.issueInvoiceIssuanceV3(first.lease, entry);
    const key = v3JournalKey(), confirmed = JSON.parse(sessionStorage.getItem(key)!);
    confirmed.request.requestHash = "f".repeat(64);
    const tamperedRaw = JSON.stringify(confirmed);
    sessionStorage.setItem(key, tamperedRaw);
    const keysBefore = Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index)).sort();

    vi.resetModules();
    const api: InvoiceApiModule = await import("./invoice-issuance-api");
    const lease = api.createInvoiceOwnerLease(journalOwnerContext(), () => true, api.createInvoiceOwnerWitnessStore());
    const fetcher = vi.fn();
    vi.stubGlobal("fetch", fetcher);
    await expect(api.preflightInvoiceIssuanceV3(lease)).rejects.toThrow();
    expect(() => api.loadInvoiceIssuanceV3Journal(lease)).toThrow();
    expect(sessionStorage.getItem(key)).toBe(tamperedRaw);
    expect(Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index)).sort()).toEqual(keysBefore);
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("does not trust a late found preflight receipt after its lease expires", async () => {
    const first = await journalRealm(), entry = await preparedV3(first.api, first.lease, "v3-preflight-late-response");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(v3Http(issueEnvelope(entry.request))));
    await first.api.issueInvoiceIssuanceV3(first.lease, entry);
    const key = v3JournalKey(), confirmedRaw = sessionStorage.getItem(key)!;

    vi.resetModules();
    const api: InvoiceApiModule = await import("./invoice-issuance-api");
    const current = { value: true };
    const lease = api.createInvoiceOwnerLease(journalOwnerContext(), () => current.value, api.createInvoiceOwnerWitnessStore());
    let enter!: () => void, release!: () => void, released = false;
    const entered = new Promise<void>(resolve => { enter = resolve; });
    const responseGate = new Promise<void>(resolve => { release = resolve; });
    const finish = () => { if (!released) { released = true; release(); } };
    const fetcher = vi.fn(async () => {
      enter(); await responseGate;
      return v3Http({ version: 3, context: responseContext(), request_key: entry.request.requestKey,
        request_hash: entry.request.requestHash, state: "found", receipt: result(false), current_document: resultDocument() });
    });
    vi.stubGlobal("fetch", fetcher);
    const pending = observe(api.preflightInvoiceIssuanceV3(lease));
    try {
      await bounded(entered);
      current.value = false;
      api.invalidateInvoiceOwnerLease(lease);
      finish();
      const settled = await bounded(pending);
      expect(settled.ok).toBe(false);
      expect(sessionStorage.getItem(key)).toBe(confirmedRaw);
      expect(fetcher).toHaveBeenCalledTimes(1);
      expect(() => api.loadInvoiceIssuanceV3Journal(lease)).toThrow();
    } finally { finish(); await bounded(pending); }
  });

  it("requires a new preflight after same-deal A-to-B-to-A storage mutation across leases", async () => {
    const { api, lease } = await journalRealm(), entry = await preparedV3(api, lease, "v3-trust-cross-lease-aba");
    const issueFetcher = vi.fn().mockResolvedValueOnce(v3Http(issueEnvelope(entry.request)));
    vi.stubGlobal("fetch", issueFetcher);
    await api.issueInvoiceIssuanceV3(lease, entry);
    const key = v3JournalKey(), originalRaw = sessionStorage.getItem(key)!;
    expect(api.loadInvoiceIssuanceV3Journal(lease)).toMatchObject({ phase: "confirmed" });

    const changed = JSON.parse(originalRaw);
    changed.request.requestHash = "f".repeat(64);
    const changedRaw = JSON.stringify(changed);
    sessionStorage.setItem(key, changedRaw);
    const otherLease = api.createInvoiceOwnerLease(journalOwnerContext(), () => true, api.createInvoiceOwnerWitnessStore());
    expect(() => api.loadInvoiceIssuanceV3Journal(otherLease)).toThrow();
    expect(sessionStorage.getItem(key)).toBe(changedRaw);

    sessionStorage.setItem(key, originalRaw);
    expect(() => api.loadInvoiceIssuanceV3Journal(lease)).toThrow();
    expect(() => api.loadInvoiceIssuanceV3Journal(otherLease)).toThrow();
    expect(sessionStorage.getItem(key)).toBe(originalRaw);
    expect(issueFetcher).toHaveBeenCalledTimes(1);
  });

  it("preflights every confirmed same-deal slot, including a draft invoice", async () => {
    const first = await journalRealm();
    const createRequest = await first.api.freezeInvoiceIssuanceV3Request(wireForLease(first.lease, "v3-preflight-create-slot"));
    const draftWire = wireForLease(first.lease, "v3-preflight-draft-slot");
    draftWire.source = "draft";
    draftWire.document_id = 77;
    const draftRequest = await first.api.freezeInvoiceIssuanceV3Request(draftWire);
    const createResult = first.api.decodeInvoiceIssuanceV3Issue(issueEnvelope(createRequest), createRequest);
    const draftResult = first.api.decodeInvoiceIssuanceV3Issue(issueEnvelope(draftRequest, {
      result: result(false, resultDocument({ id: 77 })),
    }), draftRequest);
    const createKey = `erp-invoice-owned-v3:${context.expected_deal_identity.id}:new`;
    const draftKey = `erp-invoice-owned-v3:${context.expected_deal_identity.id}:77`;
    const createRaw = JSON.stringify({ version: 3, request: createRequest, phase: "confirmed", result: createResult });
    const draftRaw = JSON.stringify({ version: 3, request: draftRequest, phase: "confirmed", result: draftResult });
    sessionStorage.setItem(createKey, createRaw);
    sessionStorage.setItem(draftKey, draftRaw);

    vi.resetModules();
    const api: InvoiceApiModule = await import("./invoice-issuance-api");
    const lease = api.createInvoiceOwnerLease(journalOwnerContext(), () => true, api.createInvoiceOwnerWitnessStore());
    const requests = new Map([[createRequest.requestKey, createRequest], [draftRequest.requestKey, draftRequest]]);
    const fetcher = vi.fn((url: string, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body)) as { command: { request_key: string } };
      const request = requests.get(body.command.request_key);
      expect(request).toBeDefined();
      expect(url).toBe(`/api/sales/deals/${context.expected_deal_identity.id}/invoice-issuance-v3/reconcile`);
      expect(init?.body).toBe(request?.body);
      const id = request?.wire.document_id ?? 17;
      return Promise.resolve(v3Http({ version: 3, context: responseContext(), request_key: request?.requestKey,
        request_hash: request?.requestHash, state: "found", receipt: result(false, resultDocument({ id })),
        current_document: resultDocument({ id }) }));
    });
    vi.stubGlobal("fetch", fetcher);
    await api.preflightInvoiceIssuanceV3(lease);
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(sessionStorage.getItem(createKey)).toBe(createRaw);
    expect(sessionStorage.getItem(draftKey)).toBe(draftRaw);
    const ownershipApi = await import("./deal-ownership-api");
    expect(ownershipApi.prepareOwnedOwnership(lease, ownershipSnapshotForV3(lease), "Synthetic multi-slot proof"))
      .toMatchObject({ phase: "prepared", request: { operation: "ownership" } });
    expect(sessionStorage.getItem(createKey)).toBe(createRaw);
    expect(sessionStorage.getItem(draftKey)).toBe(draftRaw);
    expect(Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index)!)
      .filter(key => key.startsWith(`erp-invoice-owned-v3:${context.expected_deal_identity.id}:`)).sort())
      .toEqual([createKey, draftKey].sort());
    expect(sessionStorage.length).toBe(3);
  });

  it("publishes no partial V3 trust when a later slot is not_observed and retries both slots", async () => {
    const first = await journalRealm();
    const createRequest = await first.api.freezeInvoiceIssuanceV3Request(wireForLease(first.lease, "v3-preflight-no-partial-create"));
    const draftWire = wireForLease(first.lease, "v3-preflight-no-partial-draft");
    draftWire.source = "draft"; draftWire.document_id = 77;
    const draftRequest = await first.api.freezeInvoiceIssuanceV3Request(draftWire);
    const createResult = first.api.decodeInvoiceIssuanceV3Issue(issueEnvelope(createRequest), createRequest);
    const draftResult = first.api.decodeInvoiceIssuanceV3Issue(issueEnvelope(draftRequest, {
      result: result(false, resultDocument({ id: 77 })),
    }), draftRequest);
    const createKey = `erp-invoice-owned-v3:${context.expected_deal_identity.id}:new`;
    const draftKey = `erp-invoice-owned-v3:${context.expected_deal_identity.id}:77`;
    const createRaw = JSON.stringify({ version: 3, request: createRequest, phase: "confirmed", result: createResult });
    const draftRaw = JSON.stringify({ version: 3, request: draftRequest, phase: "confirmed", result: draftResult });
    sessionStorage.setItem(createKey, createRaw);
    sessionStorage.setItem(draftKey, draftRaw);

    vi.resetModules();
    const api: InvoiceApiModule = await import("./invoice-issuance-api");
    const lease = api.createInvoiceOwnerLease(journalOwnerContext(), () => true, api.createInvoiceOwnerWitnessStore());
    const requests = new Map([[createRequest.requestKey, createRequest], [draftRequest.requestKey, draftRequest]]);
    const reconcileBody = (request: FrozenInvoiceIssuanceV3, state: "found" | "not_observed") => state === "not_observed"
      ? { version: 3, context: responseContext(), request_key: request.requestKey, request_hash: request.requestHash,
        state, receipt: null, current_document: null }
      : { version: 3, context: responseContext(), request_key: request.requestKey, request_hash: request.requestHash,
        state, receipt: result(false, resultDocument({ id: request.wire.document_id ?? 17 })),
        current_document: resultDocument({ id: request.wire.document_id ?? 17 }) };
    let firstAttempt = 0;
    const initialFetcher = vi.fn((_url: string, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body)) as { command: { request_key: string } };
      const request = requests.get(body.command.request_key)!;
      firstAttempt++;
      return Promise.resolve(v3Http(reconcileBody(request, firstAttempt === 2 ? "not_observed" : "found")));
    });
    vi.stubGlobal("fetch", initialFetcher);
    await expect(api.preflightInvoiceIssuanceV3(lease)).rejects.toThrow();
    expect(initialFetcher).toHaveBeenCalledTimes(2);
    expect(sessionStorage.getItem(createKey)).toBe(createRaw);
    expect(sessionStorage.getItem(draftKey)).toBe(draftRaw);

    const recoveryFetcher = vi.fn((_url: string, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body)) as { command: { request_key: string } };
      const request = requests.get(body.command.request_key)!;
      return Promise.resolve(v3Http(reconcileBody(request, "found")));
    });
    vi.stubGlobal("fetch", recoveryFetcher);
    await api.preflightInvoiceIssuanceV3(lease);
    expect(recoveryFetcher).toHaveBeenCalledTimes(2);
    expect(recoveryFetcher.mock.calls.map(([, init]) => init?.body).sort())
      .toEqual([createRequest.body, draftRequest.body].sort());
    expect(sessionStorage.getItem(createKey)).toBe(createRaw);
    expect(sessionStorage.getItem(draftKey)).toBe(draftRaw);
    const ownershipApi = await import("./deal-ownership-api");
    expect(ownershipApi.prepareOwnedOwnership(lease, ownershipSnapshotForV3(lease), "Synthetic recovered multi-slot"))
      .toMatchObject({ phase: "prepared", request: { operation: "ownership" } });
    expect(sessionStorage.getItem(createKey)).toBe(createRaw);
    expect(sessionStorage.getItem(draftKey)).toBe(draftRaw);
  });

  it("preflights a confirmed V3 receipt read-only while a same-context V2 command is pending", async () => {
    const first = await journalRealm(), entry = await preparedV3(first.api, first.lease, "v3-preflight-v2-pending-cycle");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(v3Http(issueEnvelope(entry.request))));
    await first.api.issueInvoiceIssuanceV3(first.lease, entry);
    const clientApi = await import("./client-document-register-api");
    const v2Entry = clientApi.prepareOwnedClientBinding(first.lease, {
      counterparty_id: first.lease.context.expected_deal_identity.counterparty_id!,
      expected_snapshot: clientBindingSnapshotForV3(first.lease), evidence: "Synthetic pending V2 client binding",
    });
    const v2Key = Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index)!)
      .find(key => key.startsWith(`erp-invoice-owned-v2:${context.expected_deal_identity.id}:`))!;
    const v2Raw = sessionStorage.getItem(v2Key)!;
    expect(v2Entry.phase).toBe("prepared");

    vi.resetModules();
    const api: InvoiceApiModule = await import("./invoice-issuance-api");
    const lease = api.createInvoiceOwnerLease(journalOwnerContext(), () => true, api.createInvoiceOwnerWitnessStore());
    const fetcher = vi.fn().mockResolvedValueOnce(v3Http({ version: 3, context: responseContext(),
      request_key: entry.request.requestKey, request_hash: entry.request.requestHash,
      state: "found", receipt: result(false), current_document: resultDocument() }));
    vi.stubGlobal("fetch", fetcher);
    const reloadedClientApi = await import("./client-document-register-api");
    expect(() => reloadedClientApi.loadOwnedClientBinding(lease)).toThrow();

    await api.preflightInvoiceIssuanceV3(lease);
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(sessionStorage.getItem(v2Key)).toBe(v2Raw);
    expect(reloadedClientApi.loadOwnedClientBinding(lease)).toMatchObject({ phase: "prepared", request: v2Entry.request });
    expect(sessionStorage.getItem(v2Key)).toBe(v2Raw);
    expect(sessionStorage.getItem(v3JournalKey())).toMatch(/"phase":"confirmed"/);
  });

  it("does not partially trust an earlier slot when a later sibling changes during multi-slot preflight", async () => {
    const first = await journalRealm();
    const createRequest = await first.api.freezeInvoiceIssuanceV3Request(wireForLease(first.lease, "v3-preflight-sibling-create"));
    const draftWire = wireForLease(first.lease, "v3-preflight-sibling-draft");
    draftWire.source = "draft"; draftWire.document_id = 77;
    const draftRequest = await first.api.freezeInvoiceIssuanceV3Request(draftWire);
    const createResult = first.api.decodeInvoiceIssuanceV3Issue(issueEnvelope(createRequest), createRequest);
    const draftResult = first.api.decodeInvoiceIssuanceV3Issue(issueEnvelope(draftRequest, {
      result: result(false, resultDocument({ id: 77 })),
    }), draftRequest);
    const createKey = `erp-invoice-owned-v3:${context.expected_deal_identity.id}:new`;
    const draftKey = `erp-invoice-owned-v3:${context.expected_deal_identity.id}:77`;
    const createRaw = JSON.stringify({ version: 3, request: createRequest, phase: "confirmed", result: createResult });
    const draftRaw = JSON.stringify({ version: 3, request: draftRequest, phase: "confirmed", result: draftResult });
    sessionStorage.setItem(createKey, createRaw);
    sessionStorage.setItem(draftKey, draftRaw);

    vi.resetModules();
    const api: InvoiceApiModule = await import("./invoice-issuance-api");
    const lease = api.createInvoiceOwnerLease(journalOwnerContext(), () => true, api.createInvoiceOwnerWitnessStore());
    const requests = new Map([[createRequest.requestKey, createRequest], [draftRequest.requestKey, draftRequest]]);
    let requestCount = 0, firstRequestKey = "", changedKey = "", changedOriginal = "", changedRaw = "";
    const fetcher = vi.fn((_url: string, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body)) as { command: { request_key: string } };
      const request = requests.get(body.command.request_key)!;
      requestCount++;
      if (requestCount === 1) firstRequestKey = request.requestKey;
      if (requestCount === 2) {
        changedKey = firstRequestKey === createRequest.requestKey ? createKey : draftKey;
        changedOriginal = sessionStorage.getItem(changedKey)!;
        const changed = JSON.parse(changedOriginal);
        changed.request.requestHash = "f".repeat(64);
        changedRaw = JSON.stringify(changed);
        sessionStorage.setItem(changedKey, changedRaw);
      }
      const id = request.wire.document_id ?? 17;
      return Promise.resolve(v3Http({ version: 3, context: responseContext(), request_key: request.requestKey,
        request_hash: request.requestHash, state: "found", receipt: result(false, resultDocument({ id })),
        current_document: resultDocument({ id }) }));
    });
    vi.stubGlobal("fetch", fetcher);
    await expect(api.preflightInvoiceIssuanceV3(lease)).rejects.toThrow();
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(firstRequestKey).not.toBe("");
    expect(changedKey).toBe(firstRequestKey === createRequest.requestKey ? createKey : draftKey);
    expect(sessionStorage.getItem(changedKey)).toBe(changedRaw);

    sessionStorage.setItem(changedKey, changedOriginal);
    const ownershipApi = await import("./deal-ownership-api");
    expect(() => ownershipApi.prepareOwnedOwnership(lease, ownershipSnapshotForV3(lease), "Synthetic after sibling race")).toThrow();
    expect(sessionStorage.getItem(createKey)).toBe(createRaw);
    expect(sessionStorage.getItem(draftKey)).toBe(draftRaw);
  });

  it("does not start hash work if the shared preflight deadline expires before its await", async () => {
    const first = await journalRealm(), entry = await preparedV3(first.api, first.lease, "v3-preflight-expired-before-start");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(v3Http(issueEnvelope(entry.request))));
    await first.api.issueInvoiceIssuanceV3(first.lease, entry);
    const key = v3JournalKey(), confirmedRaw = sessionStorage.getItem(key)!;

    vi.resetModules();
    const api: InvoiceApiModule = await import("./invoice-issuance-api");
    const lease = api.createInvoiceOwnerLease(journalOwnerContext(), () => true, api.createInvoiceOwnerWitnessStore());
    const prototype = Object.getPrototypeOf(sessionStorage) as Storage;
    const originalGetItem = prototype.getItem;
    let advanced = false;
    vi.useFakeTimers();
    vi.spyOn(prototype, "getItem").mockImplementation(function (this: Storage, name: string) {
      const value = originalGetItem.call(this, name);
      if (!advanced && name === key) { advanced = true; vi.advanceTimersByTime(15_000); }
      return value;
    });
    const digest = vi.spyOn(crypto.subtle, "digest");
    const fetcher = vi.fn();
    vi.stubGlobal("fetch", fetcher);
    try {
      const settled = await observe(api.preflightInvoiceIssuanceV3(lease));
      expect(advanced).toBe(true);
      expect(settled.ok).toBe(false);
      if (!settled.ok) expect(settled.error).toMatchObject({ status: 408, uncertain: true });
      expect(digest).not.toHaveBeenCalled();
      expect(fetcher).not.toHaveBeenCalled();
      expect(sessionStorage.getItem(key)).toBe(confirmedRaw);
    } finally { vi.useRealTimers(); }
  });

  it("bounds hash preflight and ignores a digest that finishes after timeout", async () => {
    const first = await journalRealm(), entry = await preparedV3(first.api, first.lease, "v3-preflight-digest-timeout");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(v3Http(issueEnvelope(entry.request))));
    await first.api.issueInvoiceIssuanceV3(first.lease, entry);
    const key = v3JournalKey(), confirmedRaw = sessionStorage.getItem(key)!;

    vi.resetModules();
    const api: InvoiceApiModule = await import("./invoice-issuance-api");
    const lease = api.createInvoiceOwnerLease(journalOwnerContext(), () => true, api.createInvoiceOwnerWitnessStore());
    const originalDigest = crypto.subtle.digest.bind(crypto.subtle);
    let enter!: () => void, release!: () => void;
    const entered = new Promise<void>(resolve => { enter = resolve; });
    const digestGate = new Promise<void>(resolve => { release = resolve; });
    let lateDigestDone!: () => void;
    const lateDigest = new Promise<void>(resolve => { lateDigestDone = resolve; });
    vi.useFakeTimers();
    let digestStarted = false, fakeClock = true, pendingSettled = false;
    const digestSpy = vi.spyOn(crypto.subtle, "digest").mockImplementation(async (algorithm, data) => {
      digestStarted = true;
      enter(); await digestGate;
      const value = await originalDigest(algorithm, data);
      lateDigestDone();
      return value;
    });
    const fetcher = vi.fn();
    vi.stubGlobal("fetch", fetcher);
    const pending = observe(api.preflightInvoiceIssuanceV3(lease));
    try {
      await boundedReal(entered);
      await boundedReal(vi.advanceTimersByTimeAsync(15_000));
      const settled = await boundedReal(pending);
      pendingSettled = true;
      expect(settled.ok).toBe(false);
      if (!settled.ok) expect(settled.error).toMatchObject({ status: 408, uncertain: true });
      expect(fetcher).not.toHaveBeenCalled();
      expect(sessionStorage.getItem(key)).toBe(confirmedRaw);
      release();
      vi.useRealTimers();
      fakeClock = false;
      if (digestStarted) await boundedReal(lateDigest);
      await drainEventLoop();
      expect(fetcher).not.toHaveBeenCalled();
      expect(sessionStorage.getItem(key)).toBe(confirmedRaw);
      expect(() => api.loadInvoiceIssuanceV3Journal(lease)).toThrow();
      expect(digestSpy).toHaveBeenCalledTimes(1);
    } finally {
      release();
      if (fakeClock) {
        try { await boundedReal(vi.advanceTimersByTimeAsync(15_000)); }
        finally { vi.useRealTimers(); fakeClock = false; }
      }
      try {
        if (!pendingSettled) await boundedReal(pending);
        if (digestStarted) await boundedReal(lateDigest);
        await drainEventLoop();
      } finally { digestSpy.mockRestore(); }
    }
  });

  it("holds ownership preparation when only a confirmed V3 request hash is tampered", async () => {
    const first = await journalRealm(), entry = await preparedV3(first.api, first.lease, "v3-confirmed-hash-tamper-ownership");
    const issueFetcher = vi.fn().mockResolvedValueOnce(v3Http(issueEnvelope(entry.request)));
    vi.stubGlobal("fetch", issueFetcher);
    await first.api.issueInvoiceIssuanceV3(first.lease, entry);
    const key = v3JournalKey(), confirmedRaw = sessionStorage.getItem(key)!;
    const confirmed = JSON.parse(confirmedRaw);
    expect(confirmed).toMatchObject({ phase: "confirmed", request: entry.request, result: result() });

    const tampered = structuredClone(confirmed);
    tampered.request.requestHash = "f".repeat(64);
    expect(tampered.request.requestHash).not.toBe(confirmed.request.requestHash);
    expect({ ...tampered.request, requestHash: confirmed.request.requestHash }).toEqual(confirmed.request);
    const tamperedRaw = JSON.stringify(tampered);
    sessionStorage.setItem(key, tamperedRaw);
    expect(sessionStorage.getItem(key)).toBe(tamperedRaw);
    const keysBefore = Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index)).sort();

    vi.resetModules();
    const api: InvoiceApiModule = await import("./invoice-issuance-api");
    const ownershipApi = await import("./deal-ownership-api");
    const lease = api.createInvoiceOwnerLease(journalOwnerContext(), () => true, api.createInvoiceOwnerWitnessStore());
    const snapshot = ownershipSnapshotForV3(lease);
    const fetcher = vi.fn();
    vi.stubGlobal("fetch", fetcher);
    expect(() => ownershipApi.prepareOwnedOwnership(lease, snapshot, "Synthetic tampered V3 follow-up")).toThrow();
    expect(sessionStorage.getItem(key)).toBe(tamperedRaw);
    expect(Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index)).sort()).toEqual(keysBefore);
    expect(fetcher).not.toHaveBeenCalled();
    expect(issueFetcher).toHaveBeenCalledTimes(1);
  });

  it("does not turn a confirmed V3 ACK into rejected when terminal storage fails", async () => {
    const { api, lease } = await journalRealm(), entry = await preparedV3(api, lease, "v3-ack-storage-failure"), key = v3JournalKey();
    const fetcher = vi.fn((url: string, init?: RequestInit) => {
      expect(url).toBe(`/api/sales/deals/${context.expected_deal_identity.id}/invoice-issuance-v3`);
      expect(init?.body).toBe(entry.request.body);
      return Promise.resolve(v3Http(issueEnvelope(entry.request)));
    });
    vi.stubGlobal("fetch", fetcher);
    const prototype = Object.getPrototypeOf(sessionStorage) as Storage;
    const originalSetItem = prototype.setItem;
    const setItem = vi.spyOn(prototype, "setItem").mockImplementation(function (this: Storage, name: string, value: string) {
      if (name === key && JSON.parse(value).phase === "confirmed") throw new Error("synthetic terminal write failure");
      return originalSetItem.call(this, name, value);
    });
    try {
      const error = await api.issueInvoiceIssuanceV3(lease, entry).catch(value => value);
      expect(error).toBeInstanceOf(api.InvoiceIssuanceV3AckStorageError);
      expect(error).toMatchObject({ knownResult: result(), uncertain: true });
      const saved = JSON.parse(sessionStorage.getItem(key)!);
      expect(saved.phase).toMatch(/^(?:dispatched|unknown)$/);
      expect(saved.request).toEqual(entry.request);
      expect(fetcher).toHaveBeenCalledTimes(1);
      await expect(preparedV3(api, lease, "v3-after-ack-storage-failure")).rejects.toThrow();
      expect(sessionStorage.getItem(key)).toBe(JSON.stringify(saved));
      expect(fetcher).toHaveBeenCalledTimes(1);
    } finally { setItem.mockRestore(); }
  });

  it("writes the exact original issue ACK after lease expiry without retargeting", async () => {
    const current = { value: true }, { api, lease } = await journalRealm(current);
    const entry = await preparedV3(api, lease, "v3-late-issue-ack");
    let enter!: () => void, release!: () => void, released = false;
    const entered = new Promise<void>(resolve => { enter = resolve; });
    const responseGate = new Promise<void>(resolve => { release = resolve; });
    const finish = () => { if (!released && release) { released = true; current.value = false; release(); } };
    const fetcher = vi.fn(async () => { enter(); await responseGate; return v3Http(issueEnvelope(entry.request)); });
    vi.stubGlobal("fetch", fetcher);
    const outcome = observe(api.issueInvoiceIssuanceV3(lease, entry));
    try {
      await bounded(entered);
      finish();
      const settled = await bounded(outcome);
      expect(settled.ok).toBe(false);
      if (!settled.ok) expect(settled.error).not.toBeInstanceOf(api.InvoiceIssuanceV3AckStorageError);
      const saved = JSON.parse(sessionStorage.getItem(v3JournalKey())!);
      expect(saved).toMatchObject({ phase: "confirmed", request: entry.request, result: result() });
      expect(fetcher).toHaveBeenCalledTimes(1);
    } finally { finish(); await bounded(outcome); }
  });

  it("stores a late found receipt in the original slot but rejects the expired caller", async () => {
    const current = { value: true }, { api, lease } = await journalRealm(current);
    const entry = await preparedV3(api, lease, "v3-late-reconcile-ack");
    const issueFetcher = vi.fn().mockResolvedValueOnce(v3Http({ detail: "unknown" }, 503));
    vi.stubGlobal("fetch", issueFetcher);
    await expect(api.issueInvoiceIssuanceV3(lease, entry)).rejects.toMatchObject({ status: 503 });
    const key = v3JournalKey(), dispatched = JSON.parse(sessionStorage.getItem(key)!);
    const notObserved = { version: 3, context: responseContext(), request_key: entry.request.requestKey,
      request_hash: entry.request.requestHash, state: "found", receipt: result(), current_document: resultDocument() };
    let enter!: () => void, release!: () => void, released = false;
    const entered = new Promise<void>(resolve => { enter = resolve; });
    const responseGate = new Promise<void>(resolve => { release = resolve; });
    const finish = () => { if (!released && release) { released = true; current.value = false; api.invalidateInvoiceOwnerLease(lease); release(); } };
    const fetcher = vi.fn(async () => { enter(); await responseGate; return v3Http(notObserved); });
    vi.stubGlobal("fetch", fetcher);
    const outcome = observe(api.reconcileInvoiceIssuanceV3(lease, dispatched));
    try {
      await bounded(entered);
      finish();
      const settled = await bounded(outcome);
      expect(settled.ok).toBe(false);
      if (!settled.ok) expect(settled.error).toBeInstanceOf(Error);
      expect(JSON.parse(sessionStorage.getItem(key)!)).toMatchObject({ phase: "confirmed", request: entry.request, result: result() });
      expect(fetcher).toHaveBeenCalledTimes(1);
      expect(issueFetcher).toHaveBeenCalledTimes(1);
      expect(Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index))).toEqual([key]);
    } finally { finish(); await bounded(outcome); }
  });

  it("does not overwrite concurrent journal storage during reconcile", async () => {
    const { api, lease } = await journalRealm(), entry = await preparedV3(api, lease, "v3-reconcile-storage-cas");
    const issueFetcher = vi.fn().mockResolvedValueOnce(v3Http({ detail: "unknown" }, 503));
    vi.stubGlobal("fetch", issueFetcher);
    await expect(api.issueInvoiceIssuanceV3(lease, entry)).rejects.toMatchObject({ status: 503 });
    const key = v3JournalKey(), prior = JSON.parse(sessionStorage.getItem(key)!);
    const changed = JSON.stringify({ ...prior, phase: "dispatched" });
    const savedEntry = JSON.parse(sessionStorage.getItem(key)!);
    const reconcileResponse = { version: 3, context: responseContext(), request_key: entry.request.requestKey,
      request_hash: entry.request.requestHash, state: "found", receipt: result(), current_document: resultDocument() };
    const fetcher = vi.fn(() => { sessionStorage.setItem(key, changed); return Promise.resolve(v3Http(reconcileResponse)); });
    vi.stubGlobal("fetch", fetcher);
    const error = await api.reconcileInvoiceIssuanceV3(lease, savedEntry).catch(value => value);
    expect(error).toBeInstanceOf(api.InvoiceIssuanceV3AckStorageError);
    expect(error).toMatchObject({ knownResult: result(), uncertain: true });
    expect(sessionStorage.getItem(key)).toBe(changed);
    await expect(preparedV3(api, lease, "v3-after-reconcile-ack-storage-cas")).rejects.toThrow();
    expect(sessionStorage.getItem(key)).toBe(changed);
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(issueFetcher).toHaveBeenCalledTimes(1);
    expect(Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index))).toEqual([key]);
  });

  it("keeps not_observed unresolved and never automatically issues again", async () => {
    const { api, lease } = await journalRealm(), entry = await preparedV3(api, lease, "v3-not-observed-is-not-retry");
    const notObserved = { version: 3, context: responseContext(), request_key: entry.request.requestKey,
      request_hash: entry.request.requestHash, state: "not_observed", receipt: null, current_document: null };
    const fetcher = vi.fn().mockResolvedValueOnce(v3Http({ detail: "unknown" }, 503)).mockResolvedValueOnce(v3Http(notObserved));
    vi.stubGlobal("fetch", fetcher);
    await expect(api.issueInvoiceIssuanceV3(lease, entry)).rejects.toMatchObject({ status: 503 });
    const unknown = JSON.parse(sessionStorage.getItem(v3JournalKey())!);
    await expect(api.reconcileInvoiceIssuanceV3(lease, unknown)).resolves.toEqual({ state: "not_observed", receipt: null, current_document: null });
    expect(JSON.parse(sessionStorage.getItem(v3JournalKey())!).phase).toBe("unknown");
    expect(fetcher.mock.calls.map(([url]) => url)).toEqual([
      `/api/sales/deals/${context.expected_deal_identity.id}/invoice-issuance-v3`,
      `/api/sales/deals/${context.expected_deal_identity.id}/invoice-issuance-v3/reconcile`,
    ]);
  });

  it("returns a typed known receipt when reconcile cannot persist the exact found ACK", async () => {
    const { api, lease } = await journalRealm(), entry = await preparedV3(api, lease, "v3-reconcile-ack-storage-failure"), key = v3JournalKey();
    const issueFetcher = vi.fn().mockResolvedValueOnce(v3Http({ detail: "unknown" }, 503));
    vi.stubGlobal("fetch", issueFetcher);
    await expect(api.issueInvoiceIssuanceV3(lease, entry)).rejects.toMatchObject({ status: 503, uncertain: true });
    const before = sessionStorage.getItem(key)!;
    const found = { version: 3, context: responseContext(), request_key: entry.request.requestKey,
      request_hash: entry.request.requestHash, state: "found", receipt: result(), current_document: resultDocument() };
    const reconcileFetcher = vi.fn().mockResolvedValueOnce(v3Http(found));
    vi.stubGlobal("fetch", reconcileFetcher);
    const prototype = Object.getPrototypeOf(sessionStorage) as Storage;
    const originalSetItem = prototype.setItem;
    const setItem = vi.spyOn(prototype, "setItem").mockImplementation(function (this: Storage, name: string, value: string) {
      if (name === key && JSON.parse(value).phase === "confirmed") throw new Error("synthetic reconcile terminal write failure");
      return originalSetItem.call(this, name, value);
    });
    try {
      const error = await api.reconcileInvoiceIssuanceV3(lease, JSON.parse(before)).catch(value => value);
      expect(error).toBeInstanceOf(api.InvoiceIssuanceV3AckStorageError);
      expect(error).toMatchObject({ knownResult: result(), uncertain: true });
      expect(sessionStorage.getItem(key)).toBe(before);
      await expect(preparedV3(api, lease, "v3-after-reconcile-ack-write-failure")).rejects.toThrow();
      expect(sessionStorage.getItem(key)).toBe(before);
      expect(reconcileFetcher).toHaveBeenCalledTimes(1);
      expect(issueFetcher).toHaveBeenCalledTimes(1);
    } finally { setItem.mockRestore(); }
  });

  it("does not let not_observed change the journal after its owner lease expires", async () => {
    const current = { value: true }, { api, lease } = await journalRealm(current);
    const entry = await preparedV3(api, lease, "v3-not-observed-expired-lease"), key = v3JournalKey();
    const issueFetcher = vi.fn().mockResolvedValueOnce(v3Http({ detail: "unknown" }, 503));
    vi.stubGlobal("fetch", issueFetcher);
    await expect(api.issueInvoiceIssuanceV3(lease, entry)).rejects.toMatchObject({ status: 503 });
    const unknownRaw = sessionStorage.getItem(key)!;
    const notObserved = { version: 3, context: responseContext(), request_key: entry.request.requestKey,
      request_hash: entry.request.requestHash, state: "not_observed", receipt: null, current_document: null };
    let enter!: () => void, release!: () => void, released = false;
    const entered = new Promise<void>(resolve => { enter = resolve; });
    const responseGate = new Promise<void>(resolve => { release = resolve; });
    const finish = () => { if (!released) { released = true; release(); } };
    const fetcher = vi.fn(async () => { enter(); await responseGate; return v3Http(notObserved); });
    vi.stubGlobal("fetch", fetcher);
    const outcome = observe(api.reconcileInvoiceIssuanceV3(lease, JSON.parse(unknownRaw)));
    try {
      await bounded(entered);
      current.value = false;
      api.invalidateInvoiceOwnerLease(lease);
      finish();
      const settled = await bounded(outcome);
      expect(settled.ok).toBe(false);
      if (!settled.ok) expect(settled.error).toBeInstanceOf(Error);
      expect(sessionStorage.getItem(key)).toBe(unknownRaw);
      expect(fetcher).toHaveBeenCalledTimes(1);
      expect(issueFetcher).toHaveBeenCalledTimes(1);
      expect(Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index))).toEqual([key]);
    } finally { finish(); await bounded(outcome); }
  });

  it("preserves a concurrent storage change when not_observed arrives", async () => {
    const { api, lease } = await journalRealm(), entry = await preparedV3(api, lease, "v3-not-observed-storage-change");
    const key = v3JournalKey();
    const issueFetcher = vi.fn().mockResolvedValueOnce(v3Http({ detail: "unknown" }, 503));
    vi.stubGlobal("fetch", issueFetcher);
    await expect(api.issueInvoiceIssuanceV3(lease, entry)).rejects.toMatchObject({ status: 503 });
    const unknown = JSON.parse(sessionStorage.getItem(key)!);
    const changed = JSON.stringify({ ...unknown, phase: "dispatched" });
    const notObserved = { version: 3, context: responseContext(), request_key: entry.request.requestKey,
      request_hash: entry.request.requestHash, state: "not_observed", receipt: null, current_document: null };
    let enter!: () => void, release!: () => void, released = false;
    const entered = new Promise<void>(resolve => { enter = resolve; });
    const responseGate = new Promise<void>(resolve => { release = resolve; });
    const finish = () => { if (!released) { released = true; release(); } };
    const fetcher = vi.fn(async () => { enter(); await responseGate; return v3Http(notObserved); });
    vi.stubGlobal("fetch", fetcher);
    const outcome = observe(api.reconcileInvoiceIssuanceV3(lease, unknown));
    try {
      await bounded(entered);
      sessionStorage.setItem(key, changed);
      finish();
      const settled = await bounded(outcome);
      expect(settled.ok).toBe(false);
      if (!settled.ok) expect(settled.error).toBeInstanceOf(Error);
      expect(sessionStorage.getItem(key)).toBe(changed);
      await expect(preparedV3(api, lease, "v3-after-not-observed-storage-change")).rejects.toThrow();
      expect(sessionStorage.getItem(key)).toBe(changed);
      expect(fetcher).toHaveBeenCalledTimes(1);
      expect(issueFetcher).toHaveBeenCalledTimes(1);
      expect(Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index))).toEqual([key]);
    } finally { finish(); await bounded(outcome); }
  });
});
const wire = (follow?: { text: string; at: string } | null): TestWire => ({
  version: 3, context: structuredClone(context), source: "create", document_id: null, command: baseCommand(),
  ...(follow === undefined ? {} : { follow_up: follow }),
});
type InvoiceApiModule = typeof import("./invoice-issuance-api");
function journalOwnerContext(): DealCatalogPriceContextV2 {
  return { version: 2, current_principal: "app_user:7", organization_id: 101, installation_revision: 1,
    deal_id: context.expected_deal_identity.id, deal_identity: structuredClone(context.expected_deal_identity),
    as_of: "2026-11-15", edit_token: "a".repeat(64), catalog_price_currency: null,
    organization_default_currency: "BYN", organization_default_revision: 1, currency: "BYN",
    currency_source: "organization", currency_active: true, available_currencies: [{ code: "BYN", title: "Рубль" }] };
}
async function journalRealm(current: { value: boolean } = { value: true }) {
  vi.resetModules();
  const api: InvoiceApiModule = await import("./invoice-issuance-api");
  const lease = api.createInvoiceOwnerLease(journalOwnerContext(), () => current.value, api.createInvoiceOwnerWitnessStore());
  return { api, lease, current };
}
function v3PreviewBundle(lease: InvoiceOwnerLease, documentId?: number, reserveMode: "stock" | "on_order" = "stock") {
  const values: InvoiceInput = { ...input, organization_id: lease.context.organization_id, reserve_mode: reserveMode,
    pricing_evidence: "Synthetic approved invoice price", pricing: [{ item_id: 11, unit_price_net: "100.00", vat_rate: "0.00" }] };
  const slices = [
    { source_movement_id: 51, receipt_line_id: 81, qty: "1.00" },
    { source_movement_id: 52, receipt_line_id: 82, qty: "1.00" },
  ];
  const expectedItem: InvoiceItem = { id: 11, sku_id: 44, sku_code: "SKU", name: "Synthetic item", qty: 2,
    ...(reserveMode === "stock" ? { origin_selection: { state: "selected" as const, selection_digest: "f".repeat(64), snapshot: {
      schema_version: 1 as const, organization_id: lease.context.organization_id, installation_revision: lease.context.installation_revision,
      sku_id: 44, sku_code: "SKU", qty: "2.00", warehouses: [{ warehouse_id: 10, warehouse: "W", warehouse_title: "Warehouse W",
        qty: "2.00", origin_choices_digest: "a".repeat(64), origin_slices: slices,
        metadata_rows: slices.map((slice, index) => ({ source_movement_id: slice.source_movement_id,
          receipt_line_id: slice.receipt_line_id, receipt_id: 301 + index, receipt_number: `RC-${301 + index}`,
          batch_ref: `B-${index + 1}`, qc_decided_at: null })) }],
    } } } : {}) };
  const source = preview();
  const preparedPreview = { ...source, organization_id: lease.context.organization_id,
    reserve_mode: reserveMode, deal_id: lease.context.expected_deal_identity.id, document_id: documentId ?? null,
    document_date: values.document_date, valid_until: values.valid_until, currency: values.currency,
    pricing_evidence: values.pricing_evidence,
    buyer: { ...source.buyer, counterparty_id: lease.context.expected_deal_identity.counterparty_id! },
    availability: reserveMode === "stock" ? { ...source.availability!, organization_id: lease.context.organization_id } : null,
  } as InvoicePreview;
  if (reserveMode === "stock") preparedPreview.lines[0] = { ...preparedPreview.lines[0],
    origin_selection_version: 1, origin_selection_digest: expectedItem.origin_selection!.selection_digest };
  const items: readonly InvoiceItem[] = [expectedItem];
  const allocations: Allocation[] = reserveMode === "stock"
    ? [{ line_no: 1, warehouse: "W", qty: "2.00", origin_slices: slices.map(slice => ({ ...slice })) }]
    : [];
  return { values, preview: preparedPreview, items, allocations, evidence: reserveMode === "stock" ? "Synthetic source journal" : "" };
}
async function seedConfirmedV2(lease: InvoiceOwnerLease, operation: "ownership" | "client") {
  const dealId = lease.context.expected_deal_identity.id;
  const context = { current_principal: lease.context.expected_principal, organization_id: lease.context.organization_id,
    installation_revision: lease.context.installation_revision, deal_identity: lease.context.expected_deal_identity };
  let saved: unknown;
  if (operation === "ownership") {
    const ownership = await import("./deal-ownership-api");
    const expected = { deal_id: dealId, number: `SYN-${dealId}`, counterparty: "Synthetic buyer",
      owner_id: lease.context.expected_deal_identity.owner_id, documents: [] };
    const evidence = "Synthetic V2 ownership source";
    saved = { organization_id: lease.context.organization_id, deal_id: dealId, snapshot: expected, evidence, actor: "Synthetic chief" };
    const fetcher = vi.fn().mockResolvedValue(v3Http({ version: 2, context, result: saved })); vi.stubGlobal("fetch", fetcher);
    const entry = ownership.prepareOwnedOwnership(lease, expected, evidence);
    await ownership.claimOwnedOwnership(lease, entry);
    const key = Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index))
      .find(key => key?.startsWith(`erp-invoice-owned-v2:${dealId}:ownership:new:`));
    if (!key) throw new Error("Confirmed synthetic ownership journal was not stored.");
    return { key, raw: sessionStorage.getItem(key)!, fetcher };
  }
  const clientApi = await import("./client-document-register-api");
  const client = { id: lease.context.expected_deal_identity.counterparty_id!, name: "Synthetic buyer", unp: "123",
    revision: 1, is_active: true, merged_into_id: null };
  const expected = { organization_id: lease.context.organization_id,
    deal: { id: dealId, number: `SYN-${dealId}`, counterparty: "Synthetic buyer", owner_id: lease.context.expected_deal_identity.owner_id },
    client, documents: [] };
  const evidence = "Synthetic V2 client source";
  saved = { organization_id: lease.context.organization_id, deal_id: dealId, counterparty_id: client.id,
    snapshot: expected, evidence, actor: "Synthetic chief", created_at: "2026-11-15T12:00:00" };
  const fetcher = vi.fn().mockResolvedValue(v3Http({ version: 2, context, result: saved })); vi.stubGlobal("fetch", fetcher);
  const entry = clientApi.prepareOwnedClientBinding(lease, { counterparty_id: client.id, expected_snapshot: expected, evidence });
  await clientApi.claimOwnedClientBinding(lease, entry);
  const key = Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index))
    .find(key => key?.startsWith(`erp-invoice-owned-v2:${dealId}:client:new:`));
  if (!key) throw new Error("Confirmed synthetic client journal was not stored.");
  return { key, raw: sessionStorage.getItem(key)!, fetcher };
}
function wireForLease(lease: InvoiceOwnerLease, requestKey: string) {
  const value = wire(null);
  value.context = structuredClone(lease.context) as typeof context;
  value.command.request_key = requestKey;
  return value;
}
async function preparedV3(api: InvoiceApiModule, lease: InvoiceOwnerLease, requestKey: string) {
  return api.prepareInvoiceIssuanceV3(lease, wireForLease(lease, requestKey));
}
async function preparedV2Issuance(api: InvoiceApiModule, lease: InvoiceOwnerLease, documentId?: number) {
  const bundle = v3PreviewBundle(lease, documentId);
  const journal = await api.prepareOwnedInvoice(lease, documentId, bundle.values, bundle.preview,
    bundle.allocations, bundle.evidence, bundle.items);
  const key = Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index)!)
    .find(value => value.startsWith(`erp-invoice-owned-v2:${lease.context.expected_deal_identity.id}:issuance:${documentId ?? "new"}:`));
  if (!key) throw new Error("Expected a real prepared V2 issuance journal.");
  return { journal, key, raw: sessionStorage.getItem(key)! };
}
function v2ResponseContext(lease: InvoiceOwnerLease) {
  return { current_principal: lease.context.expected_principal, organization_id: lease.context.organization_id,
    installation_revision: lease.context.installation_revision,
    deal_identity: structuredClone(lease.context.expected_deal_identity) };
}
function v2IssueReceipt(lease: InvoiceOwnerLease, entry: Awaited<ReturnType<InvoiceApiModule["prepareOwnedInvoice"]>>) {
  const command = JSON.parse(entry.request.body).command;
  const reserveMode = command.reserve_mode ?? "stock";
  const document = { id: entry.request.documentId ?? 71, kind: "invoice", number: `SYN-${entry.request.documentId ?? 71}`,
    status: "issued", amount: 200, reserve_status: reserveMode === "on_order" ? "unreserved" : "reserved",
    reserve_mode: reserveMode, version: command.expected_document_version, original_state: "issued",
    content_sha256: "e".repeat(64), issued_at: "2026-11-15T12:00:00" };
  return { document, status: "issued", organization_id: lease.context.organization_id,
    document_version: command.expected_document_version, content_sha256: document.content_sha256,
    reservation_digest: reserveMode === "on_order" ? null : "f".repeat(64), replayed: false };
}
async function confirmV2Issuance(api: InvoiceApiModule, lease: InvoiceOwnerLease,
  entry: Awaited<ReturnType<InvoiceApiModule["prepareOwnedInvoice"]>>) {
  const receipt = v2IssueReceipt(lease, entry);
  const fetcher = vi.fn((url: string, init?: RequestInit) => {
    if (url.endsWith("/invoice-issuance-v2")) {
      expect(init?.method).toBe("POST");
      expect(init?.body).toBe(entry.request.body);
      return Promise.resolve(v3Http({ version: 2, context: v2ResponseContext(lease),
        request_key: JSON.parse(entry.request.body).command.request_key,
        request_hash: entry.request.requestHash, result: receipt }));
    }
    expect(url).toBe(`/api/sales/deals/${lease.context.expected_deal_identity.id}/documents`);
    expect(init?.method).toBe("GET");
    expect(init?.body).toBeUndefined();
    return Promise.resolve(v3Http([receipt.document]));
  });
  vi.stubGlobal("fetch", fetcher);
  await api.issueOwnedInvoice(lease, entry);
  const key = Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index)!)
    .find(value => value.startsWith(`erp-invoice-owned-v2:${lease.context.expected_deal_identity.id}:issuance:${entry.request.documentId ?? "new"}:`));
  if (!key) throw new Error("Expected the confirmed V2 issuance journal to remain present.");
  return { key, raw: sessionStorage.getItem(key)!, fetcher };
}
async function makeUnknownV2Issuance(api: InvoiceApiModule, lease: InvoiceOwnerLease,
  entry: Awaited<ReturnType<InvoiceApiModule["prepareOwnedInvoice"]>>) {
  const fetcher = vi.fn().mockResolvedValue(v3Http({ detail: "synthetic lost V2 response" }, 503));
  vi.stubGlobal("fetch", fetcher);
  await expect(api.issueOwnedInvoice(lease, entry)).rejects.toMatchObject({ status: 503 });
  expect(fetcher).toHaveBeenCalledTimes(1);
  expect(fetcher.mock.calls[0][0]).toBe(entry.request.endpoint);
  expect(fetcher.mock.calls[0][1]?.method).toBe("POST");
  expect(fetcher.mock.calls[0][1]?.body).toBe(entry.request.body);
  const key = Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index)!)
    .find(value => value.startsWith(`erp-invoice-owned-v2:${lease.context.expected_deal_identity.id}:issuance:${entry.request.documentId ?? "new"}:`));
  if (!key) throw new Error("Expected the unresolved V2 issuance journal to remain present.");
  expect(JSON.parse(sessionStorage.getItem(key)!)).toMatchObject({ phase: "unknown", request: entry.request, result: null });
  return { key, raw: sessionStorage.getItem(key)!, fetcher };
}
function allJournalRaw(): Array<[string, string]> {
  return Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index)!)
    .sort().map(key => [key, sessionStorage.getItem(key)!]);
}
function assertReadOnlyRoute(api: InvoiceApiModule, lease: InvoiceOwnerLease, documentId: number | null,
  expected: Record<string, unknown>) {
  const before = allJournalRaw();
  const fetcher = vi.fn(); vi.stubGlobal("fetch", fetcher);
  const randomUUID = vi.spyOn(globalThis.crypto, "randomUUID");
  const storage = Object.getPrototypeOf(sessionStorage) as Storage;
  const setItem = vi.spyOn(storage, "setItem");
  const removeItem = vi.spyOn(storage, "removeItem");
  expect(api.readInvoiceIssuanceRoute(lease, documentId)).toEqual(expected);
  expect(allJournalRaw()).toEqual(before);
  expect(fetcher).not.toHaveBeenCalled();
  expect(randomUUID).not.toHaveBeenCalled();
  expect(setItem).not.toHaveBeenCalled();
  expect(removeItem).not.toHaveBeenCalled();
}
function v3Http(value: unknown, status = 200) {
  return new Response(JSON.stringify(value), { status, headers: { "content-type": "application/json", "cache-control": "private, no-store" } });
}
function v3JournalKey(dealId = context.expected_deal_identity.id) {
  return Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index)!)
    .find(key => key.startsWith(`erp-invoice-owned-v3:${dealId}:`))!;
}
function legacyPending(api: InvoiceApiModule) {
  const dealId = String(context.expected_deal_identity.id);
  const legacyInput = { ...input, organization_id: context.organization_id };
  const previewInput = preview();
  const expectedPreview = { ...previewInput, ...legacyInput, deal_id: Number(dealId), document_id: null,
    availability: { ...previewInput.availability, organization_id: context.organization_id } };
  return api.prepareCommand(dealId, undefined, legacyInput, expectedPreview,
    [{ line_no: 1, warehouse: "W", qty: "2.00" }], "Synthetic source");
}
const basePreimage = (follow: { text: string; at: string } | null) => ({
  operation: "erp_invoice_issue_v3", version: 3,
  context: {
    version: 2, expected_principal: "app_user:7", organization_id: 101, installation_revision: 1,
    expected_deal_identity: { id: 42, crm_client_id: null, crm_contact_id: null, counterparty_id: 11, branch_id: null, owner_id: 9 },
  },
  source: "create", document_id: null,
  command: {
    operation: "erp_invoice_issue", deal_id: 42, document_id: null, reserve_mode: "on_order", organization_id: 101,
    currency: "BYN", document_date: "2026-09-01", valid_until: "2026-09-06",
    pricing: [{ item_id: 17, unit_price_net: "100.00", vat_rate: "20.00" }],
    pricing_evidence: "Legacy negotiated net price", request_key: "legacy-net-key-1", expected_document_version: 2,
    expected_basis_digest: "a".repeat(64), allocations: [], evidence: null, journal_complete: null, unreserved_confirmed: true,
  },
  follow_up: follow,
});
const GOLDEN_ABSENT = "be4b782ba90caaa42cce323015d8fa9c7491b6d8f7fb8ea4d1073b5741f69a8a";
const GOLDEN_WHOLE = "4d2037967d13634a3294f6674ba1ecb6c95a94320b03f260a0500b56cedc6ed9";
const GOLDEN_MICRO = "f10e1e678c784a22bfa12f2cf019ce3aca94f672c1dd1c619fce35b1b34f5e8a";

function resultDocument(overrides: Record<string, unknown> = {}) {
  return {
    id: 17, kind: "invoice", number: "ERP-INV-17", status: "issued", onec_ref: null, amount: 12.0,
    payment_terms: null, delivery_terms: null, valid_until: "2026-09-06", reserve_status: "unreserved",
    reserve_mode: "on_order", version: 2, supersedes_id: null, superseded_by_id: null, replacement_reason: null,
    original_state: "issued", content_sha256: "b".repeat(64), issued_at: "2026-11-15T12:00:00",
    draft_edit_token: "d".repeat(64), ...overrides,
  };
}
function result(replayed = false, document = resultDocument()) {
  return {
    protocol_version: 3, document, status: "issued", organization_id: 101, document_version: 2,
    content_sha256: "b".repeat(64), reservation_digest: null, replayed,
    follow_up: { state: "not_requested", requested: null },
  };
}
function responseContext() {
  return { current_principal: "app_user:7", organization_id: 101, installation_revision: 1,
    deal_identity: structuredClone(context.expected_deal_identity) };
}
function issueEnvelope(request: FrozenInvoiceIssuanceV3, overrides: Record<string, unknown> = {}) {
  return { version: 3, context: responseContext(), request_key: request.requestKey,
    request_hash: request.requestHash, result: result(), ...overrides };
}
function ownershipSnapshotForV3(lease: InvoiceOwnerLease) {
  const document = result().document;
  return { deal_id: lease.context.expected_deal_identity.id, number: "D-42", counterparty: "Synthetic buyer",
    owner_id: lease.context.expected_deal_identity.owner_id, documents: [{ id: document.id, version: document.version,
      number: document.number, kind: document.kind, amount: "12.00", content_sha256: document.content_sha256,
      superseded_by_id: null }] };
}
function clientBindingSnapshotForV3(lease: InvoiceOwnerLease) {
  const document = result().document;
  return { organization_id: lease.context.organization_id,
    deal: { id: lease.context.expected_deal_identity.id, number: "D-42", counterparty: "Synthetic buyer",
      owner_id: lease.context.expected_deal_identity.owner_id },
    client: { id: lease.context.expected_deal_identity.counterparty_id!, name: "Synthetic buyer", unp: null,
      revision: 1, is_active: true, merged_into_id: null },
    documents: [{ id: document.id, version: document.version, number: document.number, kind: document.kind,
      amount: "12.00", status: document.status, content_sha256: document.content_sha256,
      supersedes_id: null, superseded_by_id: null }] };
}
function stockWire() {
  const value = wire(null);
  value.command = {
    ...baseCommand(), reserve_mode: "stock", allocations: [{
      line_no: 1, warehouse: "🚚-склад", qty: "2", origin_slices: [
        { source_movement_id: 51, receipt_line_id: 81, qty: "1.00" },
        { source_movement_id: 52, receipt_line_id: 82, qty: "1.00" },
      ],
    }], evidence: "Проверен журнал", journal_complete: true, unreserved_confirmed: false,
  };
  return value;
}
async function bounded<T>(promise: Promise<T>, milliseconds = 1000): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([promise, new Promise<never>((_resolve, reject) => {
      timer = setTimeout(() => reject(new Error("test gate did not drain")), milliseconds);
    })]);
  } finally { if (timer) clearTimeout(timer); }
}
async function boundedReal<T>(promise: Promise<T>, milliseconds = 1000): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([promise, new Promise<never>((_resolve, reject) => {
      timer = realSetTimeout(() => reject(new Error("real-time gate did not drain")), milliseconds);
    })]);
  } finally { if (timer) realClearTimeout(timer); }
}
async function drainEventLoop(): Promise<void> {
  await new Promise<void>(resolve => realSetTimeout(resolve, 0));
}
function observe<T>(promise: Promise<T>): Promise<{ ok: true; value: T } | { ok: false; error: unknown }> {
  return promise.then(value => ({ ok: true as const, value }), error => ({ ok: false as const, error }));
}
beforeEach(() => sessionStorage.clear());
afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals(); sessionStorage.clear(); });

describe("invoice issuance V3 pure wire", () => {
  it.each([
    ["omitted", undefined, GOLDEN_ABSENT, null],
    ["explicit-null", null, GOLDEN_ABSENT, null],
    ["whole-offset", { text: "Проверить оплату", at: "2026-11-20T09:15:00+03:00" }, GOLDEN_WHOLE,
      { text: "Проверить оплату", at: "2026-11-20T06:15:00Z" }],
    ["whole-utc", { text: "Проверить оплату", at: "2026-11-20T06:15:00Z" }, GOLDEN_WHOLE,
      { text: "Проверить оплату", at: "2026-11-20T06:15:00Z" }],
    ["zero-microseconds", { text: "Проверить оплату", at: "2026-11-20T06:15:00.000000Z" }, GOLDEN_WHOLE,
      { text: "Проверить оплату", at: "2026-11-20T06:15:00Z" }],
    ["six-microseconds-offset", { text: "Проверить оплату", at: "2026-11-20T09:15:00.123456+03:00" }, GOLDEN_MICRO,
      { text: "Проверить оплату", at: "2026-11-20T06:15:00.123456Z" }],
  ] as const)("matches literal Python preimage/hash for %s", async (_id, follow, expectedHash, canonicalFollow) => {
    const entry = await freezeInvoiceIssuanceV3Request(wire(follow));
    expect(JSON.parse(entry.canonicalJson)).toEqual(basePreimage(canonicalFollow));
    expect(entry.requestHash).toBe(expectedHash);
  });

  it("normalizes a year-crossing offset without losing microseconds", async () => {
    const entry = await freezeInvoiceIssuanceV3Request(wire({ text: "Проверить оплату", at: "2027-01-01T00:15:00.000007+01:00" }));
    expect(entry.wire.follow_up).toEqual({ text: "Проверить оплату", at: "2026-12-31T23:15:00.000007Z" });
  });

  it.each([
    "0001-01-01T00:00:00+23:59", "9999-12-31T23:59:59-23:59", "2026-02-30T09:15:00Z",
    "2026-11-20T09:15:00", "2026-11-20T09:15:00.1234567Z", "2026-11-20T09:15:00Z\n", 1794642600,
  ])("rejects invalid or unrepresentable timestamp %s", async at => {
    const malformed = { ...wire(null), follow_up: { text: "Проверить оплату", at } };
    await expect(freezeInvoiceIssuanceV3Request(malformed)).rejects.toThrow();
  });

  it("deep-copies and freezes all request facts before awaiting SHA-256", async () => {
    const input = wire({ text: "Проверить оплату", at: "2026-11-20T09:15:00+03:00" });
    const originalDigest = crypto.subtle.digest.bind(crypto.subtle);
    let entered!: () => void, release!: () => void;
    const started = new Promise<void>(resolve => { entered = resolve; });
    const gate = new Promise<void>(resolve => { release = resolve; });
    vi.spyOn(crypto.subtle, "digest").mockImplementation(async (algorithm, data) => {
      entered(); await gate; return originalDigest(algorithm, data);
    });
    const pending = freezeInvoiceIssuanceV3Request(input);
    const observed = pending.then(value => ({ value }), error => ({ error }));
    try {
      await bounded(started);
      input.command.request_key = "mutated-key-after-await";
      input.follow_up!.at = "2027-01-01T00:00:00Z";
      release();
      const settled = await bounded(observed);
      if ("error" in settled) throw settled.error;
      const output = settled.value;
      expect(output.requestKey).toBe("legacy-net-key-1");
      expect(output.requestHash).toBe(GOLDEN_WHOLE);
      expect(Object.isFrozen(output.wire)).toBe(true);
      expect(Object.isFrozen(output.wire.command.allocations)).toBe(true);
    } finally {
      release();
      await bounded(observed).catch(() => undefined);
    }
  });

  it("prepares stock origins and a draft as distinct explicit wire scopes", async () => {
    const stock = await freezeInvoiceIssuanceV3Request(stockWire());
    const stockCanonical = JSON.parse(stock.canonicalJson);
    expect(stockCanonical.command).not.toHaveProperty("reserve_mode");
    expect(stockCanonical.command).not.toHaveProperty("unreserved_confirmed");
    expect(stock.wire.command.reserve_mode).toBe("stock");
    expect(stock.wire.command.unreserved_confirmed).toBe(false);
    expect(stockCanonical.command.allocations[0].origin_slices).toEqual([
      { source_movement_id: 51, receipt_line_id: 81, qty: "1.00" },
      { source_movement_id: 52, receipt_line_id: 82, qty: "1.00" },
    ]);
    expect(stock.requestHash).not.toBe(GOLDEN_ABSENT);

    const draft = wire(null); draft.source = "draft"; draft.document_id = 77;
    const draftEntry = await freezeInvoiceIssuanceV3Request(draft);
    const draftCanonical = JSON.parse(draftEntry.canonicalJson);
    expect(draftCanonical.source).toBe("draft");
    expect(draftCanonical.document_id).toBe(77);
    expect(draftCanonical.command.document_id).toBe(77);
  });

  it("sorts only canonical pricing/allocations by Python order and preserves origin-slice order", async () => {
    const input = stockWire();
    input.command.pricing = [
      { item_id: 19, unit_price_net: "2", vat_rate: "20" },
      { item_id: 17, unit_price_net: "1", vat_rate: "20" },
    ];
    input.command.allocations = [
      { line_no: 1, warehouse: "🚚-склад", qty: "1", origin_slices: [{ source_movement_id: 9, receipt_line_id: 9, qty: "1.00" }] },
      { line_no: 1, warehouse: "Ａ-склад", qty: "1", origin_slices: [{ source_movement_id: 8, receipt_line_id: 8, qty: "1.00" }] },
    ];
    const entry = await freezeInvoiceIssuanceV3Request(input);
    const canonical = JSON.parse(entry.canonicalJson).command;
    expect(canonical.pricing.map((row: { item_id: number }) => row.item_id)).toEqual([17, 19]);
    expect(canonical.allocations.map((row: { warehouse: string }) => row.warehouse)).toEqual(["Ａ-склад", "🚚-склад"]);
    expect(canonical.allocations.map((row: { origin_slices: { source_movement_id: number }[] }) => row.origin_slices[0].source_movement_id)).toEqual([8, 9]);
    const permuted = structuredClone(input);
    permuted.command.pricing.reverse(); permuted.command.allocations.reverse();
    const reordered = await freezeInvoiceIssuanceV3Request(permuted);
    expect(reordered.canonicalJson).toBe(entry.canonicalJson);

    const origins = stockWire();
    const original = await freezeInvoiceIssuanceV3Request(origins);
    origins.command.allocations[0].origin_slices!.reverse();
    const reversedOrigins = await freezeInvoiceIssuanceV3Request(origins);
    expect(JSON.parse(reversedOrigins.canonicalJson).command.allocations[0].origin_slices.map(
      (row: { source_movement_id: number }) => row.source_movement_id,
    )).toEqual([52, 51]);
    expect(reversedOrigins.requestHash).not.toBe(original.requestHash);
  });

  it("omits absent origin_slices but rejects explicit null", async () => {
    const input = stockWire(); input.command.allocations[0] = { line_no: 1, warehouse: "A", qty: "2" };
    const entry = await freezeInvoiceIssuanceV3Request(input);
    expect(JSON.parse(entry.canonicalJson).command.allocations[0]).not.toHaveProperty("origin_slices");
    input.command.allocations[0].origin_slices = null;
    await expect(freezeInvoiceIssuanceV3Request(input)).rejects.toThrow();
    input.command.allocations[0].origin_slices = [{ source_movement_id: 51, receipt_line_id: 81, qty: "1.00\n" }];
    await expect(freezeInvoiceIssuanceV3Request(input)).rejects.toThrow();
    delete input.command.allocations[0].origin_slices;
    input.command.allocations[0].qty = "0";
    await expect(freezeInvoiceIssuanceV3Request(input)).rejects.toThrow();
  });

  it.each(["\uD800", "\uDC00"]) ("rejects lone surrogate in text %s", async text => {
    await expect(freezeInvoiceIssuanceV3Request(wire({ text, at: "2026-11-20T06:15:00Z" }))).rejects.toThrow();
  });

  it("decodes an issued response and an exact replay without reinterpreting issued_at", async () => {
    const request = await freezeInvoiceIssuanceV3Request(wire(null));
    expect(decodeInvoiceIssuanceV3Issue(issueEnvelope(request), request).replayed).toBe(false);
    expect(decodeInvoiceIssuanceV3Issue(issueEnvelope(request, { result: result(true) }), request).replayed).toBe(true);
    const offsetIssuedAt = "2026-11-15T12:00:00.123456+03:00";
    const decoded = decodeInvoiceIssuanceV3Issue(issueEnvelope(request, {
      result: result(false, resultDocument({ issued_at: offsetIssuedAt })),
    }), request);
    expect(decoded.document.issued_at).toBe(offsetIssuedAt);
  });

  it("validates the invoice currency against the issued command and reads legacy receipts", async () => {
    const request = await freezeInvoiceIssuanceV3Request(wire(null));
    const legacy = result();
    const withCurrency = result(false, resultDocument({ currency: "BYN" }));
    expect(decodeInvoiceIssuanceV3Issue(issueEnvelope(request, { result: withCurrency }), request).document.currency)
      .toBe("BYN");

    const found = {
      version: 3, context: responseContext(), request_key: request.requestKey, request_hash: request.requestHash,
      state: "found", receipt: legacy, current_document: withCurrency.document,
    };
    expect(decodeInvoiceIssuanceV3Reconcile(found, request)).toMatchObject({
      receipt: legacy, current_document: { currency: "BYN" },
    });
    for (const currency of ["EUR", null, "byn"]) {
      const badDocument = resultDocument({ currency });
      expect(() => decodeInvoiceIssuanceV3Issue(issueEnvelope(request, { result: result(false, badDocument) }), request))
        .toThrow();
      expect(() => decodeInvoiceIssuanceV3Reconcile({ ...found, current_document: badDocument }, request)).toThrow();
    }
  });

  it.each(["applied", "preserved"] as const)("decodes immutable %s follow_up at six-digit UTC precision", async state => {
    const request = await freezeInvoiceIssuanceV3Request(wire({
      text: "Проверить оплату", at: "2026-11-20T09:15:00.123456+03:00",
    }));
    const requested = { text: "Проверить оплату", at: "2026-11-20T06:15:00.123456Z" };
    expect(request.requestHash).toBe(GOLDEN_MICRO);
    const value = issueEnvelope(request, { result: {
      ...result(), follow_up: { state, requested },
    } });
    expect(decodeInvoiceIssuanceV3Issue(value, request).follow_up).toEqual({ state, requested });
  });

  it.each(["version", "context", "request_key", "request_hash", "extra-envelope", "protocol", "document", "follow-up",
    "issued-at-null", "issued-at-calendar", "issued-at-format", "issued-at-trailing-newline"])(
    "rejects malformed issue response: %s", async field => {
      const request = await freezeInvoiceIssuanceV3Request(wire(null));
      const response = structuredClone(issueEnvelope(request)) as Record<string, unknown>;
      if (field === "version") response.version = 2;
      else if (field === "context") (response.context as Record<string, unknown>).current_principal = "app_user:8";
      else if (field === "request_key") response.request_key = "another-key";
      else if (field === "request_hash") response.request_hash = "0".repeat(64);
      else if (field === "extra-envelope") response.unexpected = true;
      else if (field === "protocol") (response.result as Record<string, unknown>).protocol_version = 2;
      else if (field === "document") ((response.result as Record<string, unknown>).document as Record<string, unknown>).content_sha256 = "0".repeat(64);
      else if (field === "follow-up") ((response.result as Record<string, unknown>).follow_up as Record<string, unknown>).state = "applied";
      else {
        const document = (response.result as Record<string, unknown>).document as Record<string, unknown>;
        document.issued_at = field === "issued-at-null" ? null
          : field === "issued-at-calendar" ? "2026-02-30T12:00:00"
            : field === "issued-at-format" ? "not-a-timestamp" : "2026-11-15T12:00:00\n";
      }
      expect(() => decodeInvoiceIssuanceV3Issue(response, request)).toThrow();
    },
  );

  it("decodes not_observed separately from historical receipt and current document", async () => {
    const request = await freezeInvoiceIssuanceV3Request(wire(null));
    const notObserved = { version: 3, context: responseContext(), request_key: request.requestKey,
      request_hash: request.requestHash, state: "not_observed", receipt: null, current_document: null };
    expect(decodeInvoiceIssuanceV3Reconcile(notObserved, request)).toEqual({
      state: "not_observed", receipt: null, current_document: null,
    });
    const found = { ...notObserved, state: "found", receipt: result(),
      current_document: resultDocument({ reserve_status: "consumed" }) };
    const decoded = decodeInvoiceIssuanceV3Reconcile(found, request);
    expect(decoded.state).toBe("found");
    if (decoded.state === "found") {
      expect(decoded.receipt.document.reserve_status).toBe("unreserved");
      expect(decoded.current_document.reserve_status).toBe("consumed");
      expect(decoded.receipt).not.toBe(decoded.current_document);
    }
  });

  it.each(["not-observed-evidence", "missing-current", "replayed-history", "different-current"])(
    "rejects malformed reconcile response: %s", async corruption => {
      const request = await freezeInvoiceIssuanceV3Request(wire(null));
      const response: Record<string, unknown> = {
        version: 3, context: responseContext(), request_key: request.requestKey, request_hash: request.requestHash,
        state: "found", receipt: result(), current_document: resultDocument(),
      };
      if (corruption === "not-observed-evidence") { response.state = "not_observed"; response.receipt = result(); }
      else if (corruption === "missing-current") response.current_document = null;
      else if (corruption === "replayed-history") response.receipt = result(true);
      else response.current_document = resultDocument({ id: 18 });
      expect(() => decodeInvoiceIssuanceV3Reconcile(response, request)).toThrow();
    },
  );
});

describe("invoice issuance V3 preparation from exact preview", () => {
  beforeEach(() => sessionStorage.clear());
  afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals(); sessionStorage.clear(); });

  it.each(["ownership", "client"] as const)("creates a V3 stock journal with saved prices and lots beside confirmed V2 %s", async operation => {
    const { api, lease } = await journalRealm();
    const prior = await seedConfirmedV2(lease, operation), beforeV2 = prior.raw;
    prior.fetcher.mockClear();
    const bundle = v3PreviewBundle(lease);
    vi.spyOn(crypto, "randomUUID").mockReturnValue("01234567-89ab-4cde-8f01-23456789abcd");
    const entry = await api.prepareInvoiceIssuanceV3FromPreview(lease, undefined, bundle.values, bundle.preview,
      bundle.allocations, bundle.evidence, bundle.items);
    const request = entry.request;
    expect(entry.phase).toBe("prepared");
    expect(request.wire).toMatchObject({ version: 3, source: "create", document_id: null, follow_up: null,
      command: { document_id: null, reserve_mode: "stock", organization_id: lease.context.organization_id,
        currency: "BYN", pricing: [{ item_id: 11, unit_price_net: "100.00", vat_rate: "0.00" }],
        allocations: [{ line_no: 1, warehouse: "W", qty: "2.00", origin_slices: [
          { source_movement_id: 51, receipt_line_id: 81, qty: "1.00" },
          { source_movement_id: 52, receipt_line_id: 82, qty: "1.00" },
        ] }], evidence: "Synthetic source journal", journal_complete: true, unreserved_confirmed: false,
        request_key: "01234567-89ab-4cde-8f01-23456789abcd" } });
    expect(request.body).toBe(JSON.stringify(request.wire));
    const v3Key = `erp-invoice-owned-v3:${lease.context.expected_deal_identity.id}:new`;
    expect(sessionStorage.getItem(v3Key)).toBe(JSON.stringify(entry));
    expect(sessionStorage.getItem(prior.key)).toBe(beforeV2);
    expect(Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index)).sort()).toEqual([prior.key, v3Key].sort());
    expect(prior.fetcher).not.toHaveBeenCalled();
  });

  it("freezes a catalog gross price reference with the exact selected lot origins", async () => {
    const { api, lease } = await journalRealm(), bundle = v3PreviewBundle(lease);
    const selector = { item_id: 11, catalog_price_version_id: 31, catalog_price_digest: "d".repeat(64) };
    const values: InvoiceInput = { ...bundle.values, pricing: [selector], pricing_evidence: "Synthetic approved gross price" };
    const oldLine = bundle.preview.lines[0] as unknown as Record<string, unknown>;
    const { price: _netPrice, ...line } = oldLine;
    void _netPrice;
    const catalogPreview = { ...bundle.preview, ...values, price_mode: "catalog_gross_v1", amount: "200.00",
      lines: [{ ...line, sku_id: 44, qty: "2.00", gross_unit: "100.00", vat_rate: "20.00", vat_basis: "VAT included",
        catalog_price_version: { id: 31, content_digest: selector.catalog_price_digest, revision: 3,
          organization_id: lease.context.organization_id, sku_id: 44, currency: "BYN", effective_from: "2026-08-01",
          source_evidence: "Synthetic approved catalog price" }, algorithm: "gross_net_first_half_up_v1",
        net: "166.67", tax: "33.33", total: "200.00" }] } as unknown as InvoicePreview;
    vi.spyOn(crypto, "randomUUID").mockReturnValue("01234567-89ab-4cde-8f01-23456789abcd");
    const entry = await api.prepareInvoiceIssuanceV3FromPreview(lease, undefined, values, catalogPreview,
      bundle.allocations, bundle.evidence, bundle.items);
    expect(entry.request.wire.source).toBe("create");
    expect(entry.request.wire.command.pricing).toEqual([selector]);
    expect(Object.keys(entry.request.wire.command.pricing[0])).toEqual(["item_id", "catalog_price_version_id", "catalog_price_digest"]);
    expect(entry.request.wire.command.pricing).not.toContainEqual(expect.objectContaining({ unit_price_net: expect.anything() }));
    expect(entry.request.wire.command.allocations).toEqual([{ line_no: 1, warehouse: "W", qty: "2.00", origin_slices: [
      { source_movement_id: 51, receipt_line_id: 81, qty: "1.00" },
      { source_movement_id: 52, receipt_line_id: 82, qty: "1.00" },
    ] }]);
    expect(entry.request.body).toBe(JSON.stringify(entry.request.wire));
    expect(Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index))).toEqual([
      `erp-invoice-owned-v3:${lease.context.expected_deal_identity.id}:new`,
    ]);
  });

  it("prepares an on-order draft with its document id only at the outer V3 scope", async () => {
    const { api, lease } = await journalRealm(), bundle = v3PreviewBundle(lease, 22, "on_order");
    const followUp = { text: "Проверить оплату", at: "2026-11-20T09:15:00.123456+03:00" };
    const entry = await api.prepareInvoiceIssuanceV3FromPreview(lease, 22, bundle.values, bundle.preview,
      bundle.allocations, bundle.evidence, bundle.items, followUp);
    expect(entry.request.wire).toMatchObject({ version: 3, source: "draft", document_id: 22,
      command: { document_id: null, reserve_mode: "on_order", allocations: [], evidence: null, journal_complete: null,
        unreserved_confirmed: true, pricing: [{ item_id: 11, unit_price_net: "100.00", vat_rate: "0.00" }] },
      follow_up: { text: followUp.text, at: "2026-11-20T06:15:00.123456Z" } });
    expect(entry.request.body).toBe(JSON.stringify(entry.request.wire));
    expect(Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index))).toEqual([
      `erp-invoice-owned-v3:${lease.context.expected_deal_identity.id}:22`,
    ]);
  });

  it("rejects a missing expected-items array before UUID allocation or journal writes", async () => {
    const { api, lease } = await journalRealm(), bundle = v3PreviewBundle(lease, 77, "on_order");
    const uuid = vi.spyOn(crypto, "randomUUID");
    await expect(api.prepareInvoiceIssuanceV3FromPreview(lease, 77, bundle.values, bundle.preview,
      bundle.allocations, bundle.evidence, undefined as unknown as readonly InvoiceItem[])).rejects.toThrow();
    expect(uuid).not.toHaveBeenCalled();
    expect(sessionStorage.length).toBe(0);
  });

  it("rejects an allowed V2 ownership journal added while the V3 digest is pending", async () => {
    const { api, lease } = await journalRealm(), bundle = v3PreviewBundle(lease);
    const nativeDigest = crypto.subtle.digest.bind(crypto.subtle);
    let releaseDigest!: () => void, markStarted!: () => void, markSettled!: () => void;
    let digestWasStarted = false;
    const digestGate = new Promise<void>(resolve => { releaseDigest = resolve; });
    const digestStarted = new Promise<void>(resolve => { markStarted = resolve; });
    const digestSettled = new Promise<void>(resolve => { markSettled = resolve; });
    const digestSpy = vi.spyOn(crypto.subtle, "digest").mockImplementation(async (algorithm, data) => {
      digestWasStarted = true;
      markStarted();
      try { await digestGate; return await nativeDigest(algorithm, data); }
      finally { markSettled(); }
    });
    const observed = observe(api.prepareInvoiceIssuanceV3FromPreview(lease, undefined, bundle.values, bundle.preview,
      bundle.allocations, bundle.evidence, bundle.items));
    try {
      await boundedReal(digestStarted);
      vi.resetModules();
      const otherApi: InvoiceApiModule = await import("./invoice-issuance-api");
      const otherLease = otherApi.createInvoiceOwnerLease(journalOwnerContext(), () => true, otherApi.createInvoiceOwnerWitnessStore());
      const prior = await seedConfirmedV2(otherLease, "ownership");
      prior.fetcher.mockClear();
      expect(sessionStorage.getItem(prior.key)).toBe(prior.raw);
      expect(Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index))).toEqual([prior.key]);
      releaseDigest();
      const settled = await boundedReal(observed);
      expect(settled.ok).toBe(false);
      if (settled.ok) throw new Error("Expected the snapshot change to block V3 storage.");
      expect(settled.error).toBeInstanceOf(Error);
      expect(sessionStorage.getItem(prior.key)).toBe(prior.raw);
      expect(sessionStorage.getItem(`erp-invoice-owned-v3:${lease.context.expected_deal_identity.id}:new`)).toBeNull();
      expect(Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index))).toEqual([prior.key]);
      expect(prior.fetcher).not.toHaveBeenCalled();
    } finally {
      releaseDigest();
      if (digestWasStarted) await boundedReal(digestSettled);
      await boundedReal(observed);
      digestSpy.mockRestore();
    }
  });
});
