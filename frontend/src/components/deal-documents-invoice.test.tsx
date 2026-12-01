import { completeInvoiceOwnerLease, createInvoiceOwnerLease, createInvoiceOwnerWitnessStore, invalidateInvoiceOwnerLease } from "@/lib/invoice-issuance-api";
import { AUTH_GENERATION_COOKIE_NAME } from "@/lib/auth-generation";
vi.mock("@/components/invoice-issuance-dialog", async original => ({
  ...await original<typeof import("@/components/invoice-issuance-dialog")>(),
  openInvoiceIssuance: vi.fn(), openOwnedInvoiceIssuance: vi.fn(),
}));
import { openInvoiceIssuance, openOwnedInvoiceIssuance } from "@/components/invoice-issuance-dialog";
vi.mock("next/navigation", () => ({ usePathname: () => "/crm/deals/1" }));
vi.mock("@/lib/instance-organization", () => ({ fetchInstanceOrganization: vi.fn() }));
vi.mock("@/lib/catalog-price-api", async original => ({
  ...await original<typeof import("@/lib/catalog-price-api")>(), fetchDealCatalogPriceContextV2: vi.fn(),
}));
import { fetchInstanceOrganization } from "@/lib/instance-organization";
import { fetchDealCatalogPriceContextV2, type DealCatalogPriceContextV2 } from "@/lib/catalog-price-api";
vi.mock("@/components/deal-catalog-workflow", async original => ({ ...await original<typeof import("./deal-catalog-workflow")>(), useDealCatalogWorkflow: vi.fn(() => null) }));
import { useDealCatalogWorkflow, InvoiceCatalogAdmissionError } from "@/components/deal-catalog-workflow";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
vi.mock("@/lib/api", () => ({ fetchDocuments: vi.fn(), createDocumentResult: vi.fn(), decideDocument: vi.fn() }));
vi.mock("@/components/document-versions", () => ({ DocumentVersions: () => null }));
import { createDocumentResult, fetchDocuments } from "@/lib/api";
import { DealDocuments } from "./deal-documents";
import { result } from "@/test/invoice-issuance-fixtures";
beforeEach(() => { vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("Unexpected raw HTTP"))); });
afterEach(() => { cleanup(); vi.clearAllMocks(); vi.unstubAllGlobals(); vi.mocked(useDealCatalogWorkflow).mockReturnValue(null); });
it("shows load failure without claiming there are no documents", async () => {
  vi.mocked(fetchDocuments).mockRejectedValue(new Error("Нет доступа"));
  render(<DealDocuments dealId="1" />);
  expect(await screen.findByRole("alert")).toHaveTextContent("Не удалось загрузить документы");
  expect(screen.queryByText("Документов пока нет")).toBeNull();
  expect(fetchDocuments).toHaveBeenCalledWith("1", { throwOnError: true });
});
it("labels local issued document correctly", async () => {
  vi.mocked(fetchDocuments).mockResolvedValue([result.document]);
  render(<DealDocuments dealId="1" />);
  expect(await screen.findByText("Выпущен")).toBeInTheDocument();
  expect(screen.queryByText("Записан в 1С")).toBeNull();
});
it("does not show another deal's late document list", async () => {
  let resolve!: (value: typeof result.document[]) => void;
  vi.mocked(fetchDocuments).mockImplementation(id => id === "1" ? new Promise(r => { resolve = r; }) : Promise.resolve([]));
  const view = render(<DealDocuments dealId="1" />);
  view.rerender(<DealDocuments dealId="2" />);
  await act(async () => resolve([result.document]));
  expect(screen.queryByText(/ERP-INV-22/)).toBeNull();
  expect(await screen.findByText("Документов пока нет")).toBeInTheDocument();
});

it.each([false, true])("restores enabled invoice opener without stealing a new focus (%s)", async movedFocus => {
  let finish!: (value: { doc: null }) => void;
  vi.mocked(fetchDocuments).mockResolvedValue([]);
  vi.mocked(createDocumentResult).mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  render(<><input aria-label="Другой элемент" /><DealDocuments dealId="1" /></>);
  await screen.findByText("Документов пока нет");
  const opener = screen.getByRole("button", { name: "Сформировать" });
  opener.focus();
  fireEvent.click(opener);
  expect(opener).toBeDisabled();
  opener.blur();
  const other = screen.getByLabelText("Другой элемент");
  if (movedFocus) other.focus();
  await act(async () => finish({ doc: null }));
  expect(opener).toBeEnabled();
  expect(movedFocus ? other : opener).toHaveFocus();
});

it("G03 blocks new invoice before request key and legacy API while opening the retained picker", async () => {
  vi.mocked(fetchDocuments).mockResolvedValue([]);
  const open = vi.fn(), admitOwnedInvoice = vi.fn().mockRejectedValue(new InvoiceCatalogAdmissionError("Незавершённый подбор", () => true));
  vi.mocked(useDealCatalogWorkflow).mockReturnValue({ open, admitOwnedInvoice } as never);
  const uuid = vi.spyOn(crypto, "randomUUID"); render(<DealDocuments dealId="1" />);
  await screen.findByText("Документов пока нет");
  fireEvent.click(screen.getByRole("button", { name: "Сформировать" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Незавершённый подбор");
  expect(createDocumentResult).not.toHaveBeenCalled(); expect(uuid).not.toHaveBeenCalled(); expect(open).toHaveBeenCalledWith("1"); uuid.mockRestore();
});

it("G03 real provider admits new on-order invoice only after fresh scope verification", async () => {
  const actual = await vi.importActual<typeof import("./deal-catalog-workflow")>("./deal-catalog-workflow");
  vi.mocked(useDealCatalogWorkflow).mockImplementation(actual.useDealCatalogWorkflow);
  const Provider = actual.DealCatalogWorkflow;
  vi.mocked(fetchInstanceOrganization).mockResolvedValue({ id: 7, revision: 3, name: "Учебная организация", unp: "999000301" });
  let verify!: (value: DealCatalogPriceContextV2) => void;
  vi.mocked(fetchDealCatalogPriceContextV2).mockImplementation(() => new Promise(resolve => { verify = resolve; }));
  const context: DealCatalogPriceContextV2 = { version: 2, current_principal: "app_user:7",
    deal_identity: { id: 1, crm_client_id: null, crm_contact_id: null, counterparty_id: 9, branch_id: null, owner_id: 8 },
    deal_id: 1, organization_id: 7, installation_revision: 3, as_of: "2026-11-09", edit_token: "a".repeat(64),
    catalog_price_currency: null, organization_default_currency: "BYN", organization_default_revision: 2,
    currency: "BYN", currency_source: "organization", currency_active: true, available_currencies: [{ code: "BYN", title: "Белорусский рубль" }] };
  const uuid = vi.spyOn(crypto, "randomUUID"), network = vi.spyOn(globalThis, "fetch").mockImplementation(async (url, options) => {
    if (url !== "/api/sales/documents/22/snapshot" || options?.method !== "GET") throw new Error("Unexpected raw HTTP");
    return new Response(JSON.stringify({ schema_version: 1, issuance_mode: "erp_issuance_v1", document_id: 22, deal_id: 1,
      version: 1, kind: "invoice", number: "ERP-INV-22", amount: "200.00", currency: "EUR",
      items: [{ line_no: 1, item_id: 11, currency: "EUR", total: "200.00" }] }), { headers: { "Cache-Control": "private, no-store" } });
  });
  try {
    document.cookie = `${AUTH_GENERATION_COOKIE_NAME}=123e4567-e89b-42d3-a456-426614174000; path=/`;
    const issued = { ...result, reservation_digest: null,
      document: { ...result.document, reserve_mode: "on_order" as const, reserve_status: "unreserved" } };
    vi.mocked(openOwnedInvoiceIssuance).mockImplementation(async lease => { completeInvoiceOwnerLease(lease); return issued; });
    vi.mocked(fetchDocuments).mockResolvedValueOnce([]).mockResolvedValue([issued.document]);
    render(<Provider><DealDocuments dealId="1" /></Provider>);
    await screen.findByText("Документов пока нет");
    fireEvent.click(screen.getByRole("checkbox", { name: /Под заказ/ }));
    fireEvent.click(screen.getByRole("button", { name: "Сформировать" }));
    await waitFor(() => expect(fetchDealCatalogPriceContextV2).toHaveBeenCalledTimes(1));
    expect(openOwnedInvoiceIssuance).not.toHaveBeenCalled(); expect(openInvoiceIssuance).not.toHaveBeenCalled(); expect(uuid).not.toHaveBeenCalled();
    await act(async () => { verify(context); });
    await waitFor(() => expect(openOwnedInvoiceIssuance).toHaveBeenCalledTimes(1));
    expect(openOwnedInvoiceIssuance).toHaveBeenCalledWith(expect.objectContaining({ context: expect.objectContaining({ expected_principal: "app_user:7", expected_deal_identity: context.deal_identity }) }), undefined, "on_order", undefined, undefined);
    await waitFor(() => expect(fetchDocuments).toHaveBeenCalledTimes(2));
    expect(await screen.findByText("Выпущен")).toBeInTheDocument();
    const money = within(screen.getByRole("region", { name: "Оплата и деньги" }));
    expect(await money.findByText("200 EUR")).toBeInTheDocument();
    expect(money.queryByText(/BYN/)).toBeNull();
    expect(money.getByText("Получено от клиента", { exact: true }).nextElementSibling).toHaveTextContent("Нет данных");
    expect(money.getByText("Долг за выданный товар", { exact: true }).nextElementSibling).toHaveTextContent("Нет данных");
    expect(createDocumentResult).not.toHaveBeenCalled();
    expect(fetchInstanceOrganization).toHaveBeenCalledTimes(1);
    expect(fetchDealCatalogPriceContextV2).toHaveBeenCalledTimes(1);
    expect(fetchDealCatalogPriceContextV2).toHaveBeenCalledWith({ dealId: 1, organizationId: 7, expectedInstallationRevision: 3 });
    expect(uuid).not.toHaveBeenCalled();
    expect(network).toHaveBeenCalledExactlyOnceWith("/api/sales/documents/22/snapshot", expect.objectContaining({
      method: "GET", cache: "no-store", credentials: "same-origin", mode: "same-origin", redirect: "error", signal: expect.any(AbortSignal),
    }));
  } finally {
    document.cookie = `${AUTH_GENERATION_COOKIE_NAME}=; Max-Age=0; path=/`;
    uuid.mockRestore();
    network.mockRestore();
  }
});


function entryLease() {
  return createInvoiceOwnerLease({ version: 2, current_principal: "app_user:71", organization_id: 7, installation_revision: 3,
    deal_id: 1, deal_identity: { id: 1, crm_client_id: null, crm_contact_id: null, counterparty_id: 9, branch_id: null, owner_id: 8 },
    as_of: "2026-11-09", edit_token: "a".repeat(64), catalog_price_currency: null, organization_default_currency: "BYN",
    organization_default_revision: 2, currency: "BYN", currency_source: "organization", currency_active: true, available_currencies: [] },
    () => true, createInvoiceOwnerWitnessStore());
}

it("G03 readiness denies lease and UUID while the current document read is pending or failed", async () => {
  let fail!: (error: Error) => void;
  vi.mocked(fetchDocuments).mockImplementation(() => new Promise((_resolve, reject) => { fail = reject; }));
  const admitOwnedInvoice = vi.fn(), open = vi.fn();
  vi.mocked(useDealCatalogWorkflow).mockReturnValue({ admitOwnedInvoice, open } as never);
  const uuid = vi.spyOn(crypto, "randomUUID");
  try {
    render(<DealDocuments dealId="1" />);
    expect(screen.getByRole("button", { name: "Сформировать" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Сформировать" }));
    await act(async () => { fail(new Error("unavailable")); });
    fireEvent.click(screen.getByRole("button", { name: "Сформировать" }));
    expect(admitOwnedInvoice).not.toHaveBeenCalled(); expect(open).not.toHaveBeenCalled();
    expect(uuid).not.toHaveBeenCalled(); expect(createDocumentResult).not.toHaveBeenCalled();
    expect(openOwnedInvoiceIssuance).not.toHaveBeenCalled(); expect(fetch).not.toHaveBeenCalled();
  } finally { uuid.mockRestore(); }
});

it("G03 readiness ignores a late pre-open lease from A while B is ready", async () => {
  vi.mocked(fetchDocuments).mockResolvedValue([]);
  const lease = entryLease(); let finish!: (value: typeof lease) => void;
  const admitOwnedInvoice = vi.fn(() => new Promise<typeof lease>(resolve => { finish = resolve; }));
  vi.mocked(useDealCatalogWorkflow).mockReturnValue({ admitOwnedInvoice, open: vi.fn() } as never);
  const view = render(<DealDocuments dealId="1" />); await screen.findByText("Документов пока нет");
  fireEvent.click(screen.getByRole("button", { name: "Сформировать" }));
  expect(admitOwnedInvoice).toHaveBeenCalledTimes(1);
  view.rerender(<DealDocuments dealId="2" />); await screen.findByText("Документов пока нет");
  await act(async () => { finish(lease); });
  expect(openOwnedInvoiceIssuance).not.toHaveBeenCalled(); expect(createDocumentResult).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "Сформировать" })).toBeEnabled();
  expect(fetchDocuments).toHaveBeenCalledTimes(2);
});

it("G03 readiness cancels pre-open creation after a real same-deal row refresh", async () => {
  const draft = { ...result.document, id: 7, kind: "contract", number: "C7", status: "draft", original_state: "draft",
    payment_terms: null, delivery_terms: null, draft_edit_token: "a".repeat(64) };
  const saved = { ...draft, payment_terms: "intent", draft_edit_token: "b".repeat(64) };
  vi.mocked(fetchDocuments).mockResolvedValueOnce([draft]).mockResolvedValue([saved]);
  vi.mocked(fetch).mockImplementation(async (url, options) => {
    if (url === "/api/sales/documents/7/field-history?limit=20") return Response.json({ document_id: 7, items: [], next_before_id: null });
    if (url === "/api/sales/documents/7/draft" && options?.method === "PATCH") return Response.json(saved);
    throw new Error(`Unexpected request: ${url}`);
  });
  const lease = entryLease(); let finish!: (value: typeof lease) => void;
  const admitOwnedInvoice = vi.fn(() => new Promise<typeof lease>(resolve => { finish = resolve; }));
  vi.mocked(useDealCatalogWorkflow).mockReturnValue({ open: vi.fn(), admitOwnedInvoice } as never);
  render(<DealDocuments dealId="1" />); await screen.findByText("Договор · C7");
  fireEvent.click(screen.getByText("Договор · C7"));
  await screen.findByText("Зафиксированных изменений нет; более ранние правки могут быть неизвестны.");
  fireEvent.change(screen.getByRole("textbox", { name: "Условия оплаты" }), { target: { value: "intent" } });
  fireEvent.click(screen.getByRole("button", { name: "Сформировать" })); expect(admitOwnedInvoice).toHaveBeenCalledOnce();
  fireEvent.click(screen.getByRole("button", { name: "Сохранить и закрыть" }));
  await waitFor(() => expect(fetchDocuments).toHaveBeenCalledTimes(2));
  await act(async () => { finish(lease); });
  expect(openOwnedInvoiceIssuance).not.toHaveBeenCalled(); expect(openInvoiceIssuance).not.toHaveBeenCalled();
  expect(createDocumentResult).not.toHaveBeenCalled(); expect(screen.getByRole("button", { name: "Сформировать" })).toBeEnabled();
  expect(vi.mocked(fetch).mock.calls.filter(([, options]) => options?.method === "PATCH")).toHaveLength(1);
  expect(screen.getByText("Изменения документа подтверждены.")).toBeInTheDocument();
});

it("G03 owned new invoice late rejection cannot reopen picker or refresh after lease invalidation", async () => {
  vi.mocked(fetchDocuments).mockResolvedValue([]); const lease = entryLease(), open = vi.fn(); let reject!: (error: Error) => void;
  vi.mocked(useDealCatalogWorkflow).mockReturnValue({ open, admitOwnedInvoice: vi.fn().mockResolvedValue(lease) } as never);
  vi.mocked(openOwnedInvoiceIssuance).mockImplementation(() => new Promise((_resolve, fail) => { reject = fail; }));
  render(<DealDocuments dealId="1" />); await screen.findByText("Документов пока нет"); fireEvent.click(screen.getByRole("button", { name: "Сформировать" }));
  await waitFor(() => expect(openOwnedInvoiceIssuance).toHaveBeenCalledTimes(1)); invalidateInvoiceOwnerLease(lease);
  await act(async () => { reject(new InvoiceCatalogAdmissionError("stale admission", () => true)); });
  expect(open).not.toHaveBeenCalled(); expect(fetchDocuments).toHaveBeenCalledTimes(1); expect(screen.queryByText("stale admission")).toBeNull();
  expect(createDocumentResult).not.toHaveBeenCalled();
});
it.each([null, { kind: "pending_issuance" } as const])("shows a recovery notice only for an exact saved issuance on close (%j)", async outcome => {
  const lease = entryLease();
  vi.mocked(fetchDocuments).mockResolvedValue([]);
  vi.mocked(useDealCatalogWorkflow).mockReturnValue({ admitOwnedInvoice: vi.fn().mockResolvedValue(lease) } as never);
  vi.mocked(openOwnedInvoiceIssuance).mockImplementation(async current => {
    completeInvoiceOwnerLease(current);
    return outcome;
  });
  render(<DealDocuments dealId="1" />);
  await screen.findByText("Документов пока нет");
  const opener = screen.getByRole("button", { name: "Сформировать" });
  fireEvent.click(opener);
  await waitFor(() => expect(openOwnedInvoiceIssuance).toHaveBeenCalledTimes(1));
  await waitFor(() => expect(opener).toBeEnabled());
  const notice = "Запрос на выпуск сохранён. Откройте «Сформировать» для сверки.";
  if (outcome) expect(await screen.findByText(notice)).toBeInTheDocument();
  else {
    expect(screen.queryByText(notice)).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(fetchDocuments).toHaveBeenCalledTimes(1);
  }
  expect(createDocumentResult).not.toHaveBeenCalled();
});

it("G03 owned new invoice late successful result cannot refresh another deal", async () => {
  vi.mocked(fetchDocuments).mockResolvedValue([]); const lease = entryLease(); let finish!: (value: typeof result) => void;
  vi.mocked(useDealCatalogWorkflow).mockReturnValue({ open: vi.fn(), admitOwnedInvoice: vi.fn().mockResolvedValue(lease) } as never);
  vi.mocked(openOwnedInvoiceIssuance).mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  const view = render(<DealDocuments dealId="1" />); await screen.findByText("Документов пока нет"); fireEvent.click(screen.getByRole("button", { name: "Сформировать" }));
  await waitFor(() => expect(openOwnedInvoiceIssuance).toHaveBeenCalledTimes(1)); invalidateInvoiceOwnerLease(lease); view.rerender(<DealDocuments dealId="2" />);
  await waitFor(() => expect(fetchDocuments).toHaveBeenCalledTimes(2));
  await act(async () => { completeInvoiceOwnerLease(lease); finish(result); });
  expect(fetchDocuments).toHaveBeenCalledTimes(2); expect(screen.queryByText("Выпущен")).toBeNull(); expect(createDocumentResult).not.toHaveBeenCalled();
});
