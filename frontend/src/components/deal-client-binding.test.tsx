import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DealClientBinding } from "./deal-client-binding";
import { createInvoiceOwnerLease, createInvoiceOwnerWitnessStore, freezeInvoiceIssuanceV3Request, invalidateInvoiceOwnerLease,
  issueInvoiceIssuanceV3, loadInvoiceV2Journal, prepareInvoiceIssuanceV3 } from "@/lib/invoice-issuance-api";
import * as invoiceIssuanceApi from "@/lib/invoice-issuance-api";
import { prepareOwnedClientBinding, claimOwnedClientBinding } from "@/lib/client-document-register-api";
function owner(store = createInvoiceOwnerWitnessStore(), dealId = 1) {
  return createInvoiceOwnerLease({ version: 2, current_principal: "app_user:71", organization_id: 7, installation_revision: 3,
    deal_id: dealId, deal_identity: { id: dealId, crm_client_id: null, crm_contact_id: null, counterparty_id: 12, branch_id: null, owner_id: 8 },
    as_of: "2026-11-09", edit_token: "a".repeat(64), catalog_price_currency: null, organization_default_currency: "BYN",
    organization_default_revision: 2, currency: "BYN", currency_source: "organization", currency_active: true, available_currencies: [] }, () => true, store);
}
const client = { id: 12, name: "Synthetic exact buyer", unp: "123", revision: 1, is_active: true, merged_into_id: null };
const snapshot = { organization_id: 7, deal: { id: 1, number: "SYN-1", counterparty: "Display", owner_id: 8 }, client, documents: [] };
const bodyFor = (id: number) => ({ counterparty_id: 12, expected_snapshot: { ...snapshot, deal: { ...snapshot.deal, id } }, evidence: "Immutable buyer proof" });
const bindingFor = (id: number) => ({ organization_id: 7, deal_id: id, counterparty_id: 12, snapshot: bodyFor(id).expected_snapshot, evidence: bodyFor(id).evidence, actor: "chief", created_at: "2026-11-09T12:00:00" });
function response(value: unknown, status = 200) { return new Response(JSON.stringify(value), { status, headers: { "cache-control": "private, no-store", "content-type": "application/json" } }); }
function v3Request(lease: ReturnType<typeof owner>, key: string) {
  return { version: 3, context: structuredClone(lease.context), source: "create", document_id: null,
    command: { reserve_mode: "on_order", organization_id: lease.context.organization_id, currency: "BYN", document_date: "2026-11-15",
      valid_until: "2026-11-22", document_id: null, pricing: [{ item_id: 17, unit_price_net: "100.00", vat_rate: "20.00" }],
      pricing_evidence: "Synthetic saved price", request_key: key, expected_document_version: 1,
      expected_basis_digest: "b".repeat(64), allocations: [], evidence: null, journal_complete: null, unreserved_confirmed: true }, follow_up: null };
}
function v3Result(lease: ReturnType<typeof owner>) {
  const document = { id: 1_700_000 + lease.context.expected_deal_identity.id, kind: "invoice", number: "SYN-INV-1", status: "issued",
    onec_ref: null, amount: 120, payment_terms: null, delivery_terms: null, valid_until: "2026-11-22", reserve_status: "unreserved",
    reserve_mode: "on_order", version: 1, supersedes_id: null, superseded_by_id: null, replacement_reason: null,
    original_state: "issued", content_sha256: "c".repeat(64), issued_at: "2026-11-15T12:00:00", draft_edit_token: "d".repeat(64) };
  return { protocol_version: 3, document, status: "issued", organization_id: lease.context.organization_id, document_version: 1,
    content_sha256: document.content_sha256, reservation_digest: null, replayed: false,
    follow_up: { state: "not_requested", requested: null } };
}
async function seedUntrustedConfirmedV3(dealId: number) {
  const issuer = owner(createInvoiceOwnerWitnessStore(), dealId), wire = v3Request(issuer, `mounted-client-v3-${dealId}`);
  const request = await freezeInvoiceIssuanceV3Request(wire), result = v3Result(issuer);
  const issueFetcher = vi.fn().mockResolvedValue(response({ version: 3,
    context: { current_principal: issuer.context.expected_principal, organization_id: issuer.context.organization_id,
      installation_revision: issuer.context.installation_revision, deal_identity: issuer.context.expected_deal_identity },
    request_key: request.requestKey, request_hash: request.requestHash, result }));
  vi.stubGlobal("fetch", issueFetcher);
  const prepared = await prepareInvoiceIssuanceV3(issuer, wire);
  await expect(issueInvoiceIssuanceV3(issuer, prepared)).resolves.toEqual(result);
  const lease = owner(createInvoiceOwnerWitnessStore(), dealId), key = `erp-invoice-owned-v3:${dealId}:new`;
  const raw = sessionStorage.getItem(key);
  if (!raw) throw new Error("Synthetic confirmed V3 journal was not stored.");
  const reconcile = { version: 3,
    context: { current_principal: lease.context.expected_principal, organization_id: lease.context.organization_id,
      installation_revision: lease.context.installation_revision, deal_identity: lease.context.expected_deal_identity },
    request_key: request.requestKey, request_hash: request.requestHash, state: "found", receipt: result, current_document: result.document };
  return { lease, key, raw, reconcile };
}
beforeEach(() => sessionStorage.clear());
afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });
describe("G03 owned client confirmation control", () => {
  it("restores unknown exact facts without automatic POST and confirms only on explicit exact retry", async () => {
    const dealId = 910010;
    const lease = owner(createInvoiceOwnerWitnessStore(), dealId), body = bodyFor(dealId), entry = prepareOwnedClientBinding(lease, body), bound = vi.fn();
    const fetcher = vi.fn().mockRejectedValueOnce(new Error("lost")); vi.stubGlobal("fetch", fetcher);
    await expect(claimOwnedClientBinding(lease, entry)).rejects.toThrow();
    render(<DealClientBinding org="7" dealId={String(dealId)} ownerLease={lease} onBound={bound} />);
    const retry = await screen.findByRole("button", { name: "Повторить подтверждение с теми же фактами" });
    expect(screen.getByLabelText("Основание привязки клиента")).toHaveValue(body.evidence); expect(screen.getByLabelText("Основание привязки клиента")).toBeDisabled();
    expect(screen.getByLabelText("Поиск покупателя в справочнике")).toBeDisabled(); expect(fetcher).toHaveBeenCalledTimes(1); expect(bound).not.toHaveBeenCalled();
    fetcher.mockResolvedValueOnce(response({ version: 2, context: { current_principal: "app_user:71", organization_id: 7, installation_revision: 3, deal_identity: lease.context.expected_deal_identity }, result: bindingFor(dealId) }));
    fireEvent.click(retry); await waitFor(() => expect(bound).toHaveBeenCalledTimes(1));
    expect(fetcher.mock.calls[1][1].body).toBe(entry.request.body); expect(loadInvoiceV2Journal(lease, "client")).toMatchObject({ phase: "confirmed", request: entry.request });
    expect(await screen.findByText(`Клиент ID 12 подтверждён для сделки ID ${dealId}.`)).toBeInTheDocument();
  });
  it.each([403, 409])("retains prior unknown after %s instead of adopting assignment or editable new facts", async status => {
    const dealId = 910020 + status;
    const lease = owner(createInvoiceOwnerWitnessStore(), dealId), body = bodyFor(dealId), entry = prepareOwnedClientBinding(lease, body), bound = vi.fn();
    const fetcher = vi.fn().mockRejectedValueOnce(new Error("lost")); vi.stubGlobal("fetch", fetcher); await expect(claimOwnedClientBinding(lease, entry)).rejects.toThrow();
    fetcher.mockResolvedValueOnce(response({}, status)); render(<DealClientBinding org="7" dealId={String(dealId)} ownerLease={lease} onBound={bound} />);
    fireEvent.click(await screen.findByRole("button", { name: "Повторить подтверждение с теми же фактами" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(String(status)); expect(bound).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Основание привязки клиента")).toBeDisabled(); expect(screen.getByLabelText("Основание привязки клиента")).toHaveValue(body.evidence);
    expect(loadInvoiceV2Journal(lease, "client")).toMatchObject({ phase: "unknown", request: entry.request }); expect(fetcher.mock.calls[1][1].body).toBe(entry.request.body);
  });
  it("records late exact client ACK in A slot without applying onBound after expiry", async () => {
    const dealId = 910011;
    const lease = owner(createInvoiceOwnerWitnessStore(), dealId), body = bodyFor(dealId), entry = prepareOwnedClientBinding(lease, body), bound = vi.fn(); let finish!: (value: Response) => void;
    const fetcher = vi.fn(() => new Promise<Response>(resolve => { finish = resolve; })); vi.stubGlobal("fetch", fetcher);
    render(<DealClientBinding org="7" dealId={String(dealId)} ownerLease={lease} onBound={bound} />);
    fireEvent.click(await screen.findByRole("button", { name: "Повторить подтверждение с теми же фактами" })); await waitFor(() => expect(finish).toBeDefined());
    await act(async () => { invalidateInvoiceOwnerLease(lease); finish(response({ version: 2, context: { current_principal: "app_user:71", organization_id: 7, installation_revision: 3, deal_identity: lease.context.expected_deal_identity }, result: bindingFor(dealId) })); });
    expect(JSON.parse(sessionStorage.getItem(sessionStorage.key(0)!)!)).toMatchObject({ phase: "confirmed", request: entry.request });
    expect(bound).not.toHaveBeenCalled(); expect(screen.queryByText(`Клиент ID 12 подтверждён для сделки ID ${dealId}.`)).toBeNull(); expect(fetcher).toHaveBeenCalledTimes(1);
  });
  it("does not perform delayed client search after owner invalidation", async () => {
    const dealId = 910012, lease = owner(createInvoiceOwnerWitnessStore(), dealId), fetcher = vi.fn(); vi.stubGlobal("fetch", fetcher);
    render(<DealClientBinding org="7" dealId={String(dealId)} ownerLease={lease} />);
    await waitFor(() => expect(screen.getByLabelText("Поиск покупателя в справочнике")).toBeEnabled()); vi.useFakeTimers();
    fireEvent.change(screen.getByLabelText("Поиск покупателя в справочнике"), { target: { value: "Synthetic" } });
    invalidateInvoiceOwnerLease(lease); await act(async () => { await vi.advanceTimersByTimeAsync(251); }); expect(fetcher).not.toHaveBeenCalled();
  });
  it("keeps child actions unavailable when current V3 receipt reconciliation fails", async () => {
    const dealId = 910002, seeded = await seedUntrustedConfirmedV3(dealId);
    const fetcher = vi.fn(async (url: string) => {
      if (url.endsWith("/invoice-issuance-v3/reconcile")) return response({ detail: "synthetic unavailable" }, 503);
      throw new Error(`Unexpected ${url}`);
    });
    vi.stubGlobal("fetch", fetcher);
    render(<DealClientBinding org="7" dealId={String(dealId)} ownerLease={seeded.lease} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("503");
    expect(screen.getByLabelText("Поиск покупателя")).toBeDisabled();
    expect(screen.getByLabelText("Покупатель из справочника")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Просмотреть привязку клиента" })).toBeDisabled();
    expect(fetcher.mock.calls.map(([url]) => url)).toEqual([`/api/sales/deals/${dealId}/invoice-issuance-v3/reconcile`]);
    expect(sessionStorage.getItem(seeded.key)).toBe(seeded.raw);
  });
  it("ignores a late V3 preflight result after its owner lease expires", async () => {
    const dealId = 910004, seeded = await seedUntrustedConfirmedV3(dealId), bound = vi.fn();
    let release: ((value: Response) => void) | undefined, settlePending: ((value: Response) => void) | undefined;
    let observedPreflight: Promise<{ ok: true } | { ok: false; error: unknown }> | undefined;
    let markStarted!: () => void;
    const started = new Promise<void>(resolve => { markStarted = resolve; });
    const realPreflight = invoiceIssuanceApi.preflightInvoiceIssuanceV3;
    const preflightSpy = vi.spyOn(invoiceIssuanceApi, "preflightInvoiceIssuanceV3").mockImplementation(lease => {
      const pending = realPreflight(lease);
      observedPreflight = pending.then(() => ({ ok: true as const }), error => ({ ok: false as const, error }));
      return pending;
    });
    const fetcher = vi.fn((url: string) => {
      if (url.endsWith("/invoice-issuance-v3/reconcile")) return new Promise<Response>(resolve => {
        settlePending = resolve;
        release = value => { const settle = settlePending; settlePending = undefined; release = undefined; settle?.(value); };
        markStarted();
      });
      return Promise.reject(new Error(`Unexpected ${url}`));
    });
    vi.stubGlobal("fetch", fetcher);
    let rendered: ReturnType<typeof render> | undefined;
    const boundedPreflight = async <T,>(pending: Promise<T>): Promise<T> => {
      let watchdog: ReturnType<typeof setTimeout> | undefined;
      try {
        return await Promise.race([
          pending,
          new Promise<never>((_resolve, reject) => { watchdog = setTimeout(() => reject(new Error("Deferred preflight did not settle.")), 1000); }),
        ]);
      } finally { if (watchdog) clearTimeout(watchdog); }
    };
    try {
      rendered = render(<DealClientBinding org="7" dealId={String(dealId)} ownerLease={seeded.lease} onBound={bound} />);
      await waitFor(() => expect(release).toBeDefined()); await started;
      invalidateInvoiceOwnerLease(seeded.lease);
      await act(async () => {
        release?.(response(seeded.reconcile));
        expect(observedPreflight).toBeDefined();
        await boundedPreflight(observedPreflight!);
      });
      expect((await boundedPreflight(observedPreflight!)).ok).toBe(false);
      expect(screen.getByLabelText("Поиск покупателя")).toBeDisabled();
      expect(screen.queryByRole("alert")).toBeNull();
      expect(bound).not.toHaveBeenCalled();
      expect(fetcher).toHaveBeenCalledTimes(1);
      expect(sessionStorage.getItem(seeded.key)).toBe(seeded.raw);
    } finally {
      invalidateInvoiceOwnerLease(seeded.lease);
      rendered?.unmount();
      try {
        await act(async () => {
          release?.(response(seeded.reconcile));
          if (observedPreflight) await boundedPreflight(observedPreflight);
        });
      } finally { preflightSpy.mockRestore(); }
    }
    expect(bound).not.toHaveBeenCalled();
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(sessionStorage.getItem(seeded.key)).toBe(seeded.raw);
  });
});
