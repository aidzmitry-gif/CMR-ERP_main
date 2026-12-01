import { configureCompany,render,resetCompany,waitForCompany } from "@/test/installation-company";
import { act,fireEvent,screen,waitFor,within } from "@testing-library/react";
import { afterEach,beforeEach as configureBeforeEach,expect,it,vi } from "vitest";
vi.mock("@/lib/instance-organization", async () => {
 const fixture = await import("@/test/installation-company");
 return { fetchInstanceOrganization: fixture.fetchTestInstanceOrganization };
});

import { DealDocumentRegister } from "./deal-document-register";
vi.mock("@/components/erp/invoice-cancellation",()=>({InvoiceCancellation:({scope,onCancelled}:{scope:{org:number;deal:number;document:number};onCancelled:()=>void})=><div data-testid="cancellation-scope">{`${scope.org}/${scope.deal}/${scope.document}`}<button onClick={onCancelled}>Тестовое подтверждение отмены</button></div>}));

afterEach(() => vi.unstubAllGlobals());
const row = { id: 100, deal_id: 501, organization_id: 7, kind: "invoice", number: "TEST-100", version: 1, status: "paid", amount: "1200.01", currency: "BYN", payment_terms: null, delivery_terms: null, draft_edit_token: null, created_at: null, issued_at: "2026-09-09", valid_until: null, reserve_status: "consumed", onec_ref: null, original_state: "issued", content_sha256: "sha", replacement_reason: null, supersedes_id: null, superseded_by_id: 101, original_available: true, preview_available: false };
const page = { organization_id: 7, deal_id: 501, client_identity: { status: "unresolved", counterparty_id: null }, coverage: { sales_documents: "available", settlements: "separate_chief_register", shipments: "unavailable", tn_ttn: "not_connected" }, shipment_documents: [], items: [row], next_after_id: null };
const ok = (data: unknown) => ({ ok: true, status: 200, json: async () => data });
it.each([
  { organization_id: 7, deal_id: 501, pending: true },
  { organization_id: 8, deal_id: 501, pending: false },
  { organization_id: 7, deal_id: 502, pending: false },
])("shows pending ownership only for the selected organization and deal", async ({ organization_id, deal_id, pending }) => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: false, status: 404, json: async () => ({
    detail: { code: "deal_organization_pending", organization_id, deal_id },
  }) }));
  render(<DealDocumentRegister dealId="501" org="7" />);

  if (pending) {
    expect(await screen.findByText(/Юрлицо сделки ещё не подтверждено/)).toHaveAttribute("role", "status");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  } else {
    expect(await screen.findByRole("alert")).toHaveTextContent("404: Документ или сделка недоступны");
    expect(screen.queryByText(/Юрлицо сделки ещё не подтверждено/)).not.toBeInTheDocument();
  }
  expect(screen.queryByText("В этом реестре документы по фильтру не найдены.")).not.toBeInTheDocument();
});

it("opens exact cancellation scope and refreshes selected invoice plus register after success",async()=>{let canceled=false;const fetchMock=vi.fn().mockImplementation((url:string)=>{const current={...row,status:canceled?"cancelled":"posted",reserve_status:canceled?"released":"reserved"};return Promise.resolve(ok(url.includes("document-register?")?{...page,items:[current]}:current));});vi.stubGlobal("fetch",fetchMock);render(<DealDocumentRegister dealId="501" org="7"/>);
  await waitForCompany();fireEvent.click(await screen.findByRole("button",{name:"Открыть версию ID 100"}));fireEvent.click(await screen.findByRole("button",{name:"Аннулирование счёта"}));expect(screen.getByTestId("cancellation-scope")).toHaveTextContent("7/501/100");canceled=true;fireEvent.click(screen.getByRole("button",{name:"Тестовое подтверждение отмены"}));await screen.findAllByText(/Аннулирован · Резерв снят/);expect(fetchMock.mock.calls.filter(([url])=>url.includes("document-register?")).length).toBe(2);expect(fetchMock.mock.calls.filter(([url])=>url.endsWith("document-register/100")).length).toBe(2);});
it("opens the invoice notice after confirmed cancellation but never sends automatically", async () => {
  let canceled = false;
  const notification = { id: 4, organization_id: 7, deal_id: 501, document_id: 100, document_version: 1,
    event_id: 9, event_type: "sales.invoice.cancelled", business_key: "cancelled:4", channel: "email",
    recipient: "buyer@example.com", state: "pending", reason: null, payload: {}, created_at: "2026-09-10T10:00:00Z" };
  const fetchMock = vi.fn().mockImplementation((url: string) => {
    if (url.endsWith("invoice-notifications")) return Promise.resolve(ok([notification]));
    const current = { ...row, status: canceled ? "cancelled" : "posted", reserve_status: canceled ? "released" : "reserved" };
    return Promise.resolve(ok(url.includes("document-register?") ? { ...page, items: [current] } : current));
  });
  vi.stubGlobal("fetch", fetchMock);
  render(<DealDocumentRegister dealId="501" org="7" />);
  await waitForCompany();
  fireEvent.click(await screen.findByRole("button", { name: "Открыть версию ID 100" }));
  fireEvent.click(await screen.findByRole("button", { name: "Аннулирование счёта" }));
  expect(screen.queryByLabelText("Уведомления клиенту по счёту")).not.toBeInTheDocument();
  canceled = true;
  fireEvent.click(screen.getByRole("button", { name: "Тестовое подтверждение отмены" }));
  await screen.findAllByText(/Аннулирован · Резерв снят/);
  expect(await screen.findByLabelText("Уведомления клиенту по счёту")).toBeInTheDocument();
  expect(await screen.findByRole("button", { name: "Подготовить письмо" })).toBeInTheDocument();
  expect(fetchMock.mock.calls.some(([url, options]) => url.includes("/emails/") && options?.method === "POST")).toBe(false);
});
function deferred() { let resolve!: (v: unknown) => void; const promise = new Promise((r) => { resolve = r; }); return { promise, resolve: (v: unknown) => resolve(v) }; }
async function selectBook() { await waitForCompany(); await configureCompany("7"); }

it("uses the installation company and shows honest coverage and reserve semantics", async () => {
  const fetchMock = vi.fn().mockResolvedValue(ok(page)); vi.stubGlobal("fetch", fetchMock);
  render(<DealDocumentRegister dealId="501" />);
  await waitForCompany(); await waitForCompany();
  expect(screen.queryByRole("combobox", { name: /Юрлицо|Организация|Компания ячеек|Юридическое лицо/ })).not.toBeInTheDocument(); expect(fetchMock).toHaveBeenCalledOnce();
  await selectBook(); await screen.findByText("1200.01 BYN");
  expect(screen.getByText(/Исторический статус резерва: требуется сверка/)).toBeInTheDocument(); expect(screen.queryByText(/исполнен отгрузкой|Резерв → оплачен/)).not.toBeInTheDocument();
  expect(screen.getByText(/Клиент сделки ещё не подтверждён/)).toBeInTheDocument(); expect(screen.getByText(/не означает отсутствия отгрузок/)).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /отмен|подтвердить|выпустить/i })).not.toBeInTheDocument();
});

it("shows ERP issuance without inventing an external 1C requirement", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(ok({ ...page, items: [{ ...row, status: "posted", onec_ref: null }] })));
  render(<DealDocumentRegister dealId="501" org="7" />);
  await waitForCompany();
  expect(await screen.findByText(/Выпущен в ERP/)).toBeInTheDocument();
  expect(screen.queryByText(/1С/)).toBeNull();
});

it("uses scoped lookup for linked versions outside the current filter/page and opens saved HTML in a sandbox", async () => {
  const next = { ...row, id: 101, number: "TEST-101", supersedes_id: 100, superseded_by_id: null };
  const fetchMock = vi.fn().mockResolvedValueOnce(ok(page)).mockResolvedValueOnce(ok(next)).mockResolvedValueOnce({ ok: true, status: 200, headers: new Headers({ "Content-Type": "text/html" }), text: async () => "<p>Saved original 101</p>" }); vi.stubGlobal("fetch", fetchMock);
  render(<DealDocumentRegister dealId="501" org="7" />);
  await waitForCompany(); fireEvent.click(await screen.findByRole("button", { name: "Заменён ID 101" }));
  fireEvent.click(await screen.findByRole("button", { name: "Открыть оригинал ID 101" }));
  const frame = await screen.findByTitle("Сохранённый оригинал ID 101"); expect(frame).toHaveAttribute("sandbox", ""); expect(frame).toHaveAttribute("srcdoc", "<p>Saved original 101</p>");
  expect(fetchMock.mock.calls[1][0]).toBe("/api/sales/organizations/7/deals/501/document-register/101");
  expect(fetchMock.mock.calls[2][0]).toBe("/api/sales/organizations/7/deals/501/documents/101/original");
  fireEvent.click(screen.getByRole("button", { name: "Закрыть версию" })); expect(screen.queryByLabelText("Выбранная версия")).not.toBeInTheDocument();
});

it("paginates once per click burst without dropping earlier versions", async () => {
  const pending = deferred(); const fetchMock = vi.fn().mockResolvedValueOnce(ok({ ...page, next_after_id: 100 })).mockReturnValueOnce(pending.promise); vi.stubGlobal("fetch", fetchMock);
  render(<DealDocumentRegister dealId="501" org="7" />);
  await waitForCompany(); const button = await screen.findByRole("button", { name: "Ещё документы" });
  act(() => { fireEvent.click(button); fireEvent.click(button); }); expect(fetchMock).toHaveBeenCalledTimes(2);
  await act(async () => pending.resolve(ok({ ...page, items: [{ ...row, id: 101 }] })));
  expect(screen.getByLabelText("Версия документа 100")).toBeInTheDocument(); expect(screen.getByLabelText("Версия документа 101")).toBeInTheDocument(); expect(fetchMock.mock.calls[1][0]).toContain("after_id=100");
});

it.each(["organization", "deal", "filter"])("ignores late old register response after %s change", async (kind) => {
  const pending = deferred(); const fetchMock = vi.fn().mockReturnValueOnce(pending.promise).mockResolvedValueOnce(ok({ ...page, organization_id: kind === "organization" ? 8 : 7, deal_id: kind === "deal" ? 502 : 501, items: [] })); vi.stubGlobal("fetch", fetchMock);
  const view = render(<DealDocumentRegister dealId="501" org="7" />);
  await waitForCompany();
  if (kind === "filter") fireEvent.change(screen.getByLabelText("Вид документа реестра"), { target: { value: "contract" } });
  else {
    if (kind === "organization") await configureCompany(8);
    view.rerender(<DealDocumentRegister dealId={kind === "deal" ? "502" : "501"} org={kind === "organization" ? "8" : "7"} />);
  }
  await screen.findByText("В этом реестре документы по фильтру не найдены.");
  await act(async () => pending.resolve(ok(page))); expect(screen.queryByText("1200.01 BYN")).not.toBeInTheDocument();
});

it("ignores a late lookup failure after selecting another version and a late original after closing", async () => {
  const lookup = deferred(), original = deferred();
  const fetchMock = vi.fn().mockResolvedValueOnce(ok(page)).mockReturnValueOnce(lookup.promise).mockResolvedValueOnce(ok(row)).mockReturnValueOnce(original.promise); vi.stubGlobal("fetch", fetchMock);
  render(<DealDocumentRegister dealId="501" org="7" />);
  await waitForCompany(); fireEvent.click(await screen.findByRole("button", { name: "Заменён ID 101" }));
  fireEvent.click(screen.getByRole("button", { name: "Открыть версию ID 100" })); await screen.findByRole("button", { name: "Открыть оригинал ID 100" });
  await act(async () => lookup.resolve({ ok: false, status: 403 })); expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Открыть оригинал ID 100" })); fireEvent.click(screen.getByRole("button", { name: "Закрыть оригинал" }));
  await act(async () => original.resolve({ ok: true, headers: new Headers({ "Content-Type": "text/html" }), text: async () => "stale" }));
  expect(screen.queryByTitle("Сохранённый оригинал ID 100")).not.toBeInTheDocument();
});

it.each([403, 404, 409, 503])("shows GET %s without claiming the deal has no documents", async (status) => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: false, status })); render(<DealDocumentRegister dealId="501" org="7" />);
  await waitForCompany();
  expect(await screen.findByRole("alert")).toHaveTextContent(`${status}:`); expect(screen.queryByText("В этом реестре документы по фильтру не найдены.")).not.toBeInTheDocument();
});

it("does not offer an original for drafts or legacy, and never substitutes preview after 409", async () => {
  const draft = { ...row, id: 102, original_state: "draft", status: "draft", original_available: false };
  const legacy = { ...row, id: 103, original_state: "legacy_unavailable", currency: null, original_available: false };
  const fetchMock = vi.fn().mockResolvedValueOnce(ok({ ...page, items: [row, draft, legacy] })).mockResolvedValueOnce(ok(legacy)).mockResolvedValueOnce(ok(row)).mockResolvedValueOnce({ ok: false, status: 409 }); vi.stubGlobal("fetch", fetchMock);
  render(<DealDocumentRegister dealId="501" org="7" />);
  await waitForCompany(); fireEvent.click(await screen.findByRole("button", { name: "Открыть версию ID 103" }));
  await screen.findByLabelText("Выбранная версия"); expect(within(screen.getByLabelText("Выбранная версия")).queryByRole("button", { name: /Открыть оригинал/ })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Открыть версию ID 100" })); fireEvent.click(await screen.findByRole("button", { name: "Открыть оригинал ID 100" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("409:"); expect(fetchMock.mock.calls.some(([url]) => url.includes("preview"))).toBe(false);
});

it("does not call an API for invalid deal identity and separates book errors from no available books", async () => {
  const fetchMock = vi.fn().mockResolvedValue({ ok: false, status: 403 }); vi.stubGlobal("fetch", fetchMock);
  const view = render(<DealDocumentRegister dealId="" />);
  await waitForCompany(); expect(fetchMock).not.toHaveBeenCalled();
  view.rerender(<DealDocumentRegister dealId="501" />); expect(await screen.findByRole("alert")).toHaveTextContent("403:"); expect(screen.queryByText("Доступных книг нет.")).not.toBeInTheDocument();
});

it.each(["issued", "paid", "cancelled"])("expiry reminder is visible only for an active reserved invoice: %s", async status => {
  const warned = {...row, status, reserve_status: "reserved", superseded_by_id: null, expiry_reminder_at: "2026-09-10T12:00:00Z"};
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(ok({...page, items: [warned]})));
  render(<DealDocumentRegister dealId="501" org="7" />);
  await waitForCompany();
  await screen.findByLabelText("Версия документа 100");
  const warning = screen.queryByText(/Требуется проверка срока действия счёта/);
  if (status === "issued") {
    expect(warning).toBeInTheDocument();
    expect(warning).toHaveTextContent("Резерв сохранён");
  } else expect(warning).not.toBeInTheDocument();
});

it("deep-links directly to an exact invoice without cancelling it automatically", async () => {
  const fetcher = vi.fn(async (url: string) => ok(url.endsWith("document-register/100") ? row : page));
  vi.stubGlobal("fetch", fetcher);
  render(<DealDocumentRegister dealId="501" org="7" initialDocumentId={100} />);
  await waitForCompany();
  await screen.findByRole("button", { name: "Аннулирование счёта" });
  expect(fetcher.mock.calls.some(([url]) => url === "/api/sales/organizations/7/deals/501/document-register/100")).toBe(true);
  expect(screen.queryByTestId("cancellation-scope")).not.toBeInTheDocument();
});
it("opens by document number and reuses draft save, history and refresh in the register", async () => {
  const draft = { ...row, status: "draft", original_state: "draft", original_available: false,
    number: "TEST-100", payment_terms: null, delivery_terms: null, draft_edit_token: "a".repeat(64) };
  let updated = false;
  const fetcher = vi.fn(async (url: string, options?: RequestInit) => {
    if (url.endsWith("/field-history" ) || url.includes("/field-history?"))
      return ok({ document_id: 100, items: [], next_before_id: null });
    if (url.endsWith("/documents/100/draft") && options?.method === "PATCH") {
      expect(JSON.parse(String(options.body))).toEqual({ payment_terms: "30 дней", delivery_terms: null, expected_edit_token: "a".repeat(64) });
      updated = true;
      return ok({ id: 100, status: "draft", payment_terms: "30 дней", delivery_terms: null, draft_edit_token: "b".repeat(64) });
    }
    const current = updated ? { ...draft, payment_terms: "30 дней", draft_edit_token: "b".repeat(64) } : draft;
    return ok(url.includes("document-register?") ? { ...page, items: [current] } : current);
  });
  vi.stubGlobal("fetch", fetcher);
  render(<DealDocumentRegister dealId="501" org="7" />);
  await waitForCompany();
  fireEvent.click(await screen.findByRole("button", { name: "Открыть документ № TEST-100" }));
  await waitFor(() => expect(screen.getByLabelText("Выбранная версия")).not.toHaveTextContent("Загрузка версии"));
  fireEvent.click(await screen.findByRole("button", { name: "Условия и история документа № TEST-100" }));
  fireEvent.change(screen.getByRole("textbox", { name: "Условия оплаты" }), { target: { value: "30 дней" } });
  fireEvent.click(screen.getByRole("button", { name: "Сохранить и закрыть" }));
  await waitFor(() => expect(fetcher.mock.calls.filter(([url]) => url.endsWith("document-register/100")).length).toBe(2));
  await waitFor(() => expect(screen.queryByRole("region", { name: "Карточка документа TEST-100" })).toBeNull());
  fireEvent.click(await screen.findByRole("button", { name: "Условия и история документа № TEST-100" }));
  expect(await screen.findByRole("textbox", { name: "Условия оплаты" })).toHaveValue("30 дней");
  expect(fetcher.mock.calls.some(([url]) => url === "/api/sales/documents/100/draft")).toBe(true);
});
it("does not open cancellation for a forged invoice deep-link response", async () => {
  vi.stubGlobal("fetch", vi.fn(async (url: string) => ok(url.endsWith("document-register/100") ? { ...row, deal_id: 999 } : page)));
  render(<DealDocumentRegister dealId="501" org="7" initialDocumentId={100} />);
  await waitForCompany();
  await screen.findByRole("alert");
  expect(screen.queryByRole("button", { name: "Аннулирование счёта" })).not.toBeInTheDocument();
});

configureBeforeEach(() => resetCompany(7));
