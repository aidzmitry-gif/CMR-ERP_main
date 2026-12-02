import { configureCompany,render,resetCompany,waitForCompany } from "@/test/installation-company";
import { act,fireEvent,screen,waitFor,within } from "@testing-library/react";
import { afterEach,beforeEach as configureBeforeEach,expect,it,vi } from "vitest";
vi.mock("@/lib/instance-organization", async () => {
 const fixture = await import("@/test/installation-company");
 return { fetchInstanceOrganization: fixture.fetchTestInstanceOrganization };
});

import { DealDocumentRegister, DealShipmentRegisterLink } from "./deal-document-register";
vi.mock("@/components/erp/invoice-cancellation",()=>({InvoiceCancellation:({scope,onCancelled}:{scope:{org:number;deal:number;document:number};onCancelled:()=>void})=><div data-testid="cancellation-scope">{`${scope.org}/${scope.deal}/${scope.document}`}<button onClick={onCancelled}>Тестовое подтверждение отмены</button></div>}));
vi.mock("@/components/erp/invoice-physical-shipment", () => ({
  InvoicePhysicalShipment: ({ onShipmentConfirmed }: { onShipmentConfirmed: () => void }) => (
    <button onClick={onShipmentConfirmed}>Тестовое подтверждение отгрузки</button>
  ),
}));

afterEach(() => { vi.unstubAllGlobals(); sessionStorage.clear(); });
const row = { id: 100, deal_id: 501, organization_id: 7, kind: "invoice", number: "TEST-100", version: 1, status: "paid", amount: "1200.01", currency: "BYN", payment_terms: null, delivery_terms: null, draft_edit_token: null, created_at: null, issued_at: "2026-09-09", valid_until: null, reserve_status: "consumed", onec_ref: null, original_state: "issued", content_sha256: "sha", replacement_reason: null, supersedes_id: null, superseded_by_id: 101, original_available: true, preview_available: false, cancellation_allowed: true };
const page = { organization_id: 7, deal_id: 501, client_identity: { status: "unresolved", counterparty_id: null }, coverage: { sales_documents: "available", settlements: "separate_chief_register", shipments: "unavailable", tn_ttn: "not_connected" }, shipment_documents: [], items: [row], next_after_id: null };

it.each([false, undefined])("keeps the original accessible without cancellation authority (%s)", async cancellationAllowed => {
  const detail = { ...row, superseded_by_id: null, cancellation_allowed: cancellationAllowed };
  vi.stubGlobal("fetch", vi.fn(async (url: string) => ok(url.endsWith("document-register/100") ? detail : page)));
  render(<DealDocumentRegister dealId="501" org="7" initialDocumentId={100} />);
  expect(await screen.findByText("Аннулирование счёта подтверждает главный бухгалтер.")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Аннулирование счёта" })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Открыть оригинал ID 100" })).toBeVisible();
});
const ok = (data: unknown) => ({ ok: true, status: 200, json: async () => data });
const unavailableProgress = (documentId: number) => ok({
  organization_id: 7, deal_id: 501, document_id: documentId, document_version: 1,
  status: "unavailable", lines: [],
});
it.each([false, true])("reopens the exact waybill from the address (later invoice page: %s)", async laterPage => {
  const paper = {
    id: 19, document_id: 100, number: "000666", series: "AB", kind: "tn",
    date: "2026-09-10", status: "issued", cargo_revision: 1, act_id: 12,
  };
  const electronic = {
    id: 19, document_id: laterPage ? 101 : 100, number: "987-1234567890128-41",
    date: "2026-09-10", status: "issued", cargo_revision: 1, act_id: 13,
  };
  const url = `/api/sales/organizations/7/deals/501/document-register/${electronic.document_id}/electronic-waybills/19`;
  const fetcher = vi.fn(async (path: string) => {
    if (path === url) return ok({
      ...electronic, organization_id: 7, deal_id: 501, document_version: 1,
      packaging: { places: 1, gross_mass_kg: "2.800" },
      lines: [{ line_no: 1, sku_code: "УЧ-АКБ-Б", qty: "2.00" }],
      document_transport: { destination: "Учебный пункт разгрузки" },
    });
    if (laterPage && path.includes("after_id=0")) {
      return ok({ ...page, paper_waybills: [paper], next_after_id: 100 });
    }
    const items = laterPage ? [{ ...row, id: 101, number: "TEST-101" }] : page.items;
    return ok({ ...page, items, paper_waybills: laterPage ? [] : [paper], electronic_waybills: [electronic],
      next_after_id: electronic.document_id });
  });
  const originalUrl = window.location.href;
  window.history.replaceState(null, "", "#waybill-7-501-electronic-19");
  vi.stubGlobal("fetch", fetcher);
  try {
    render(<DealDocumentRegister dealId="501" org="7" />);
    const exact = await screen.findByText(/Строка 1 · УЧ-АКБ-Б · 2\.00/);
    expect(screen.getByText(/счёт ID (100|101), версия 1/)).toBeVisible();
    const summary = exact.closest("details")?.querySelector("summary");
    expect(summary).toHaveFocus();
    expect(exact.closest("details")).toHaveAttribute("open");
    const transport = screen.getByLabelText("Перевозка по оформленной ТТН‑1");
    expect(within(transport).getByText("Учебный пункт разгрузки")).toBeVisible();
    expect(within(transport).queryByText("Водитель")).not.toBeInTheDocument();
    expect(screen.getByText("ТН‑2 № AB 000666").closest("details")).not.toHaveAttribute("open");
    expect(fetcher.mock.calls.map(([path]) => path).filter((path) => path.includes("-waybills/"))).toEqual([url]);
    const cursors = fetcher.mock.calls.filter(([path]) => path.includes("document-register?"))
      .map(([path]) => new URL(path, window.location.origin).searchParams.get("after_id"));
    expect(cursors).toEqual(laterPage ? ["0", "100"] : ["0"]);
    expect(screen.getByLabelText("Версия документа 100")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Ещё документы" })).toBeInTheDocument();
    expect(screen.getByLabelText("Вид документа реестра")).toHaveValue("invoice");
  } finally {
    window.history.replaceState(null, "", originalUrl);
  }
});

it.each(["contract", "invoice"])("opens a waybill on a later page when the address changes from the %s filter", async filterKind => {
  const linked = {
    id: 21, document_id: 101, number: "000667", series: "AB", kind: "ttn",
    date: "2026-09-10", status: "issued", cargo_revision: 1, act_id: 13,
  };
  const other = { ...linked, id: 20, document_id: 100, number: "000666", kind: "tn", act_id: 12 };
  const detailPath = "/api/sales/organizations/7/deals/501/document-register/101/paper-waybills/21";
  const fetcher = vi.fn(async (path: string) => {
    if (path === detailPath) return ok({
      ...linked, organization_id: 7, deal_id: 501, document_version: 1, invoice_number: "TEST-101",
      packaging: { places: 1, gross_mass_kg: "2.800" },
      lines: [{ line_no: 1, sku_code: "ТОЧНАЯ-НАКЛАДНАЯ", product_name: "Аккумулятор из счёта", qty: "2.00" }],
      document_transport: { vehicle: "Фургон АА 1234-7", driver: "Учебный водитель", destination: "Первый адрес" },
      transport_update: { destination: "Новая рампа" },
    });
    if (path.includes("kind=invoice")) {
      if (path.includes("after_id=100")) return ok({
        ...page, items: [{ ...row, id: 101, number: "TEST-101" }], paper_waybills: [linked],
      });
      return ok({ ...page, paper_waybills: [other], next_after_id: 100 });
    }
    if (path.includes("kind=contract")) {
      return ok({ ...page, items: [{ ...row, id: 110, kind: "contract", number: "TEST-110" }] });
    }
    return ok(page);
  });
  const originalUrl = window.location.href;
  window.history.replaceState(null, "", window.location.pathname);
  vi.stubGlobal("fetch", fetcher);
  try {
    render(<DealDocumentRegister dealId="501" org="7" />);
    const filter = await screen.findByLabelText("Вид документа реестра");
    fireEvent.change(filter, { target: { value: filterKind } });
    await screen.findByLabelText(`Версия документа ${filterKind === "contract" ? 110 : 100}`);
    if (filterKind === "invoice") await screen.findByText("ТН‑2 № AB 000666");

    window.history.replaceState(null, "", "#waybill-7-501-paper-21");
    fireEvent(window, new Event("hashchange"));

    const exact = await screen.findByText("Строка 1 · Аккумулятор из счёта · 2.00");
    expect(screen.getByText(/счёт № TEST-101, версия 1/)).toBeVisible();
    expect(filter).toHaveValue("invoice");
    expect(exact.closest("details")).toHaveAttribute("open");
    expect(exact.closest("details")?.querySelector("summary")).toHaveFocus();
    const update = screen.getByLabelText("Уточнённые реквизиты перевозки");
    expect(within(update).getByText("Новая рампа")).toBeVisible();
    expect(within(update).getByText("Учебный водитель")).toBeVisible();
    expect(within(screen.getByLabelText("Перевозка по оформленной ТТН‑1")).getByText("Первый адрес")).toBeVisible();
    expect(screen.getByText("ТН‑2 № AB 000666").closest("details")).not.toHaveAttribute("open");
    expect(fetcher.mock.calls.map(([path]) => path).filter(path => path.includes("/paper-waybills/"))).toEqual([detailPath]);
    expect(fetcher.mock.calls.filter(([path]) => path.includes("after_id=100"))).toHaveLength(1);
  } finally {
    window.history.replaceState(null, "", originalUrl);
  }
});

it("explains an unavailable exact waybill after checking all pages without opening a neighbouring document", async () => {
  const neighbour = {
    id: 21, document_id: 101, number: "000667", series: "AB", kind: "tn",
    date: "2026-09-10", status: "issued", cargo_revision: 1, act_id: 13,
  };
  const fetcher = vi.fn(async (path: string) => {
    if (path.includes("after_id=100")) return ok({
      ...page, items: [{ ...row, id: 101, number: "TEST-101" }], paper_waybills: [neighbour],
    });
    return ok({ ...page, next_after_id: 100 });
  });
  const originalUrl = window.location.href;
  window.history.replaceState(null, "", "#waybill-7-501-paper-22");
  vi.stubGlobal("fetch", fetcher);
  try {
    render(<DealDocumentRegister dealId="501" org="7" />);
    const notice = await screen.findByText("Накладная по ссылке недоступна в этой сделке.");
    await waitFor(() => expect(notice).toHaveFocus());
    expect(screen.getByText("ТН‑2 № AB 000667").closest("details")).not.toHaveAttribute("open");
    const cursors = fetcher.mock.calls.filter(([url]) => url.includes("document-register?"))
      .map(([url]) => new URL(url, window.location.origin).searchParams.get("after_id"));
    expect(cursors).toEqual(["0", "100"]);
    window.history.replaceState(null, "", window.location.pathname);
    fireEvent(window, new Event("hashchange"));
    expect(notice).not.toBeInTheDocument();
  } finally {
    window.history.replaceState(null, "", originalUrl);
  }
});

it.each([503, 403])("handles a late %s from a waybill search after leaving its link", async status => {
  const second = deferred();
  const fetcher = vi.fn().mockResolvedValueOnce(ok({ ...page, next_after_id: 100 })).mockReturnValueOnce(second.promise);
  const originalUrl = window.location.href;
  window.history.replaceState(null, "", "#waybill-7-501-paper-22");
  vi.stubGlobal("fetch", fetcher);
  try {
    render(<DealDocumentRegister dealId="501" org="7" />);
    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(2));
    window.history.replaceState(null, "", "#notes");
    fireEvent(window, new Event("hashchange"));
    await act(async () => second.resolve({ ok: false, status }));
    expect(screen.queryByText("Накладная по ссылке недоступна в этой сделке.")).not.toBeInTheDocument();
    if (status === 503) {
      expect(screen.getByLabelText("Версия документа 100")).toBeVisible();
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    } else {
      expect(screen.queryByLabelText("Версия документа 100")).not.toBeInTheDocument();
      expect(screen.getByRole("alert")).toHaveTextContent("Недостаточно прав");
    }
  } finally {
    window.history.replaceState(null, "", originalUrl);
  }
});

it("opens a linked version once and dismisses it on document or shipment navigation", async () => {
  const contract = { ...row, id: 110, kind: "contract", number: "TEST-110", superseded_by_id: null };
  const fetcher = vi.fn(async (url: string) => {
    if (url.endsWith("document-register/100")) return ok(row);
    if (url.endsWith("document-register/110")) return ok(contract);
    return ok({ ...page, items: url.includes("kind=contract") ? [contract] : [row] });
  });
  const originalUrl = window.location.href;
  vi.stubGlobal("fetch", fetcher);
  try {
    render(<DealDocumentRegister dealId="501" org="7" initialDocumentId={100} />);
    await screen.findByRole("button", { name: "Открыть оригинал ID 100" });
    fireEvent.click(screen.getByRole("button", { name: "Закрыть версию" }));

    const filter = screen.getByLabelText("Вид документа реестра");
    fireEvent.change(filter, { target: { value: "contract" } });
    expect(screen.queryByLabelText("Выбранная версия")).not.toBeInTheDocument();

    fireEvent.click(await screen.findByRole("button", { name: "Открыть версию ID 110" }));
    await screen.findByRole("button", { name: "Открыть оригинал ID 110" });
    window.history.replaceState(null, "", "#shipment-acts");
    fireEvent(window, new Event("hashchange"));
    expect(filter).toHaveValue("invoice");
    expect(screen.queryByLabelText("Выбранная версия")).not.toBeInTheDocument();
    await screen.findByRole("button", { name: "Открыть версию ID 100" });
    expect(fetcher.mock.calls.filter(([url]) => url.endsWith("document-register/100"))).toHaveLength(1);
  } finally {
    window.history.replaceState(null, "", originalUrl);
  }
});
it("rechecks the exact shipment register when reopened and hides old data after access is denied", async () => {
  const registered = {
    id: 19, document_id: 100, number: "000666", series: "AB", kind: "ttn",
    date: "2026-09-10", status: "registered", cargo_revision: 1, act_id: null,
  };
  const denial = deferred();
  const fetcher = vi.fn()
    .mockResolvedValueOnce(ok(page))
    .mockResolvedValueOnce(ok({ ...page, paper_waybills: [registered] }))
    .mockReturnValueOnce(denial.promise);
  const originalUrl = window.location.href;
  window.history.replaceState(null, "", "#shipment-acts");
  vi.stubGlobal("fetch", fetcher);
  try {
    render(<><DealShipmentRegisterLink /><DealDocumentRegister dealId="501" org="7" /></>);
    await screen.findByLabelText("Версия документа 100");
    expect(screen.queryByRole("region", { name: "Бумажные накладные" })).not.toBeInTheDocument();

    const link = screen.getByRole("link", { name: "Посмотреть акты отгрузки" });
    fireEvent.click(link);
    const paper = await screen.findByRole("region", { name: "Бумажные накладные" });
    expect(within(paper).getByText("ТТН‑1 № AB 000666").closest("summary")).toHaveTextContent("Зарегистрирована");
    expect(paper.parentElement).toHaveFocus();

    fireEvent.click(link);
    expect(screen.queryByText("ТТН‑1 № AB 000666")).not.toBeInTheDocument();
    await act(async () => denial.resolve({ ok: false, status: 403 }));
    expect(await screen.findByRole("alert")).toHaveTextContent("403:");
    expect(screen.queryByLabelText("Версия документа 100")).not.toBeInTheDocument();
    expect(fetcher.mock.calls.map(([url]) => url)).toEqual(Array(3)
      .fill("/api/sales/organizations/7/deals/501/document-register?after_id=0&limit=50&kind=invoice"));
  } finally {
    window.history.replaceState(null, "", originalUrl);
  }
});
it("offers recovery for an exact saved cancellation but does not offer a new cancellation after reload", async () => {
  const detail = { ...row, status: "cancelled", superseded_by_id: null, content_sha256: "a".repeat(64) };
  vi.stubGlobal("fetch", vi.fn(async (url: string) => ok(url.endsWith("document-register/100") ? detail : page)));
  const { unmount } = render(<DealDocumentRegister dealId="501" org="7" initialDocumentId={100} />);
  await screen.findByRole("button", { name: "Открыть оригинал ID 100" });
  expect(screen.queryByRole("button", { name: /аннулирование/i })).not.toBeInTheDocument();
  unmount();

  const scope = { org: 7, deal: 501, document: 100 };
  sessionStorage.setItem("invoice-cancellation:v1:7:501:100", JSON.stringify({
    schema: 1, scope, history: [], pending: { schema: 1, scope, phase: "cancel", body: {
      request_key: "4e406b53-0ce8-4f1a-9a18-87bad9ceefd2", expected_version: 1, expected_content_sha256: detail.content_sha256,
    } },
  }));
  render(<DealDocumentRegister dealId="501" org="7" initialDocumentId={100} />);
  fireEvent.click(await screen.findByRole("button", { name: "Проверить сохранённое аннулирование" }));
  expect(screen.getByTestId("cancellation-scope")).toHaveTextContent("7/501/100");
  expect(screen.queryByRole("button", { name: "Аннулирование счёта" })).not.toBeInTheDocument();
});
it("refreshes the selected invoice and its deal's acts after shipment confirmation", async () => {
  const result = deferred();
  const key = "4e406b53-0ce8-4f1a-9a18-87bad9ceefd2";
  const actRow = {
    act_id: 12, document_id: 100, document_version: 1, content_sha256: "a".repeat(64),
    source_key: key, operation_date: "2026-09-10", actor: "warehouse", evidence: "Выдача",
    line_count: 1, status: "verified_internal_act", tn_ttn_status: "not_certified",
    document_url: `/api/wms/organizations/7/physical-shipments/by-key/${key}/document`,
  };
  const initialPage = { ...page, coverage: { ...page.coverage, shipments: "internal_acts_only", tn_ttn: "not_certified" } };
  const list = vi.fn().mockResolvedValueOnce(ok(initialPage)).mockReturnValueOnce(result.promise);
  const fetcher = vi.fn((url: string) => {
    if (url.includes("document-register?")) return list();
    return Promise.resolve(ok(row));
  });
  vi.stubGlobal("fetch", fetcher);
  render(<DealDocumentRegister dealId="501" org="7" />);
  await waitForCompany();
  await screen.findByText(/Подтверждённых внутренних актов.*нет/);
  fireEvent.click(screen.getByRole("button", { name: "Открыть версию ID 100" }));
  fireEvent.click(await screen.findByRole("button", { name: "Фактическая отгрузка и акты" }));
  expect(list).toHaveBeenCalledOnce();

  fireEvent.click(screen.getByRole("button", { name: "Тестовое подтверждение отгрузки" }));
  expect(await screen.findByText("Загрузка реестра…")).toBeInTheDocument();
  expect(screen.queryByText(/Подтверждённых внутренних актов.*нет/)).not.toBeInTheDocument();
  await act(async () => result.resolve(ok({ ...initialPage, shipment_documents: [actRow] })));

  expect(await screen.findByRole("link", { name: "Акт WMS № 12" })).toHaveAttribute("href", actRow.document_url);
  expect(list).toHaveBeenCalledTimes(2);
  expect(fetcher.mock.calls.filter(([url]) => url.endsWith("document-register/100"))).toHaveLength(2);
  expect(screen.getByRole("button", { name: "Тестовое подтверждение отгрузки" })).toBeInTheDocument();
});
it("opens exact cancellation scope and refreshes selected invoice plus register after success",async()=>{let canceled=false;const fetchMock=vi.fn().mockImplementation((url:string)=>{const current={...row,status:canceled?"cancelled":"posted",reserve_status:canceled?"released":"reserved",superseded_by_id:null};return Promise.resolve(ok(url.includes("document-register?")?{...page,items:[current]}:current));});vi.stubGlobal("fetch",fetchMock);render(<DealDocumentRegister dealId="501" org="7"/>);
  await waitForCompany();fireEvent.click(await screen.findByRole("button",{name:"Открыть версию ID 100"}));fireEvent.click(await screen.findByRole("button",{name:"Аннулирование счёта"}));expect(screen.getByTestId("cancellation-scope")).toHaveTextContent("7/501/100");canceled=true;fireEvent.click(screen.getByRole("button",{name:"Тестовое подтверждение отмены"}));await screen.findAllByText(/Аннулирован · Резерв снят/);expect(fetchMock.mock.calls.filter(([url])=>url.includes("document-register?")).length).toBe(2);expect(fetchMock.mock.calls.filter(([url])=>url.endsWith("document-register/100")).length).toBe(2);});
it("opens the invoice notice after confirmed cancellation but never sends automatically", async () => {
  let canceled = false;
  const notification = { id: 4, organization_id: 7, deal_id: 501, document_id: 100, document_version: 1,
    event_id: 9, event_type: "sales.invoice.cancelled", business_key: "cancelled:4", channel: "email",
    recipient: "buyer@example.com", state: "pending", reason: null, payload: {}, created_at: "2026-09-10T10:00:00Z" };
  const fetchMock = vi.fn().mockImplementation((url: string) => {
    if (url.endsWith("invoice-notifications")) return Promise.resolve(ok([notification]));
    const current = { ...row, status: canceled ? "cancelled" : "posted", reserve_status: canceled ? "released" : "reserved", superseded_by_id: null };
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

it("rereads a confirmed change without closing the selected document", async () => {
  const contract = { ...row, kind: "contract", status: "pending_approval",
    original_state: "approval_copy", superseded_by_id: null };
  const draft = { ...contract, id: 101, number: "TEST-101", status: "draft",
    version: 2, original_state: "draft", original_available: false };
  let revised = false;
  vi.stubGlobal("fetch", vi.fn(async (url: string) => ok(
    url.endsWith("document-register/100") ? contract : { ...page, items: revised ? [contract, draft] : [contract] },
  )));
  const view = render(<DealDocumentRegister dealId="501" org="7" contractRevision={0} />);
  fireEvent.click(await screen.findByRole("button", { name: "Открыть версию ID 100" }));
  const selected = screen.getByRole("region", { name: "Выбранная версия" });
  await within(selected).findByRole("button", { name: "Открыть сохранённую копию ID 100" });

  revised = true;
  view.rerender(<DealDocumentRegister dealId="501" org="7" contractRevision={1} />);
  expect(await screen.findByRole("button", { name: "Открыть версию ID 101" })).toBeVisible();
  const draftCard = screen.getByRole("article", { name: "Версия документа 101" });
  expect(draftCard).toHaveTextContent("Сумма и валюта — в предпросмотре черновика");
  expect(draftCard).not.toHaveTextContent("1200.01 BYN");
  expect(screen.getByRole("region", { name: "Выбранная версия" })).toBe(selected);
  expect(within(selected).getByRole("button", { name: "Открыть сохранённую копию ID 100" })).toBeVisible();
});

it("identifies an approval copy as a copy, including inside the saved frame title", async () => {
  const contract = { ...row, kind: "contract", status: "pending_approval", original_state: "approval_copy" };
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.endsWith("/original")) return new Response("<p>Копия договора</p>", { headers: { "Content-Type": "text/html" } });
    return ok(url.endsWith("document-register/100") ? contract : { ...page, items: [contract] });
  }));
  render(<DealDocumentRegister dealId="501" org="7" initialDocumentId={100} />);
  fireEvent.click(await screen.findByRole("button", { name: "Открыть сохранённую копию ID 100" }));
  expect(await screen.findByTitle("Копия на согласовании ID 100")).toHaveAttribute("sandbox", "");
  expect(screen.queryByTitle("Сохранённый оригинал ID 100")).toBeNull();
});

it("uses scoped lookup for linked versions outside the current filter/page and opens saved HTML in a sandbox", async () => {
  const next = { ...row, id: 101, number: "TEST-101", supersedes_id: 100, superseded_by_id: null };
  const fetchMock = vi.fn(async (url: string) => {
    if (url.endsWith("document-register/101")) return ok(next);
    if (url.endsWith("document-register/101/shipment-progress")) return unavailableProgress(101);
    if (url.endsWith("documents/101/original")) return {
      ok: true, status: 200, headers: new Headers({ "Content-Type": "text/html" }), text: async () => "<p>Saved original 101</p>",
    };
    return ok(page);
  });
  vi.stubGlobal("fetch", fetchMock);
  render(<DealDocumentRegister dealId="501" org="7" />);
  await waitForCompany(); fireEvent.click(await screen.findByRole("button", { name: "Заменён ID 101" }));
  fireEvent.click(await screen.findByRole("button", { name: "Открыть оригинал ID 101" }));
  const frame = await screen.findByTitle("Сохранённый оригинал ID 101"); expect(frame).toHaveAttribute("sandbox", ""); expect(frame).toHaveAttribute("srcdoc", "<p>Saved original 101</p>");
  expect(fetchMock.mock.calls[1][0]).toBe("/api/sales/organizations/7/deals/501/document-register/101");
  expect(fetchMock.mock.calls.some(([url]) => url === "/api/sales/organizations/7/deals/501/documents/101/original")).toBe(true);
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

it.each([403, 503])("handles a %s while loading more and retries the correct page", async status => {
  const next = { ...row, id: 101, number: "TEST-101" };
  const fetcher = vi.fn()
    .mockResolvedValueOnce(ok({ ...page, next_after_id: 100 }))
    .mockResolvedValueOnce({ ok: false, status })
    .mockResolvedValueOnce(ok({ ...page, items: status === 403 ? [row, next] : [next] }));
  vi.stubGlobal("fetch", fetcher);
  render(<DealDocumentRegister dealId="501" org="7" />);
  fireEvent.click(await screen.findByRole("button", { name: "Ещё документы" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(status + ":");
  if (status === 403) expect(screen.queryByLabelText("Версия документа 100")).not.toBeInTheDocument();
  else expect(screen.getByLabelText("Версия документа 100")).toBeInTheDocument();

  fireEvent.click(screen.getByRole("button", { name: "Повторить загрузку реестра" }));
  expect(await screen.findByLabelText("Версия документа 101")).toBeInTheDocument();
  expect(screen.getByLabelText("Версия документа 100")).toBeInTheDocument();
  expect(new URL(fetcher.mock.calls[2][0], window.location.origin).searchParams.get("after_id"))
    .toBe(status === 403 ? "0" : "100");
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
  const fetchMock = vi.fn((url: string) => {
    if (url.endsWith("document-register/101")) return lookup.promise;
    if (url.endsWith("document-register/100")) return Promise.resolve(ok(row));
    if (url.endsWith("document-register/100/shipment-progress")) return Promise.resolve(unavailableProgress(100));
    if (url.endsWith("documents/100/original")) return original.promise;
    return Promise.resolve(ok(page));
  });
  vi.stubGlobal("fetch", fetchMock);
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

it.each([501, 502])("uses the neutral pending state only for the exact deal (%s)", async detailDeal => {
  const fetchMock = vi.fn().mockResolvedValueOnce(new Response(JSON.stringify({ detail: {
    code: "deal_organization_pending", organization_id: 7, deal_id: detailDeal,
  } }), { status: 404 })).mockResolvedValueOnce(ok({ ...page, items: [] }));
  vi.stubGlobal("fetch", fetchMock);
  const view = render(<DealDocumentRegister dealId="501" org="7" />);
  const pendingText = "Юрлицо сделки ещё не подтверждено. Реестр откроется после подтверждения.";
  if (detailDeal !== 501) {
    expect(await screen.findByRole("alert")).toHaveTextContent("404:");
    expect(screen.queryByText(pendingText)).not.toBeInTheDocument();
    return;
  }
  expect(await screen.findByText(pendingText)).toBeVisible();
  expect(screen.queryByText("В этом реестре документы по фильтру не найдены.")).not.toBeInTheDocument();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  view.rerender(<DealDocumentRegister dealId="501" org="7" preparationRevision={1} />);
  expect(await screen.findByText(/Клиент сделки ещё не подтверждён/)).toBeVisible();
  expect(screen.queryByText(pendingText)).not.toBeInTheDocument();
});

it("does not offer an original for drafts or legacy, and never substitutes preview after 409", async () => {
  const draft = { ...row, id: 102, original_state: "draft", status: "draft", original_available: false };
  const legacy = { ...row, id: 103, original_state: "legacy_unavailable", currency: null, original_available: false };
  const fetchMock = vi.fn(async (url: string) => {
    if (url.endsWith("document-register/103")) return ok(legacy);
    if (url.endsWith("document-register/100")) return ok(row);
    if (url.endsWith("/shipment-progress")) return unavailableProgress(url.includes("/103/") ? 103 : 100);
    if (url.endsWith("documents/100/original")) return { ok: false, status: 409 };
    return ok({ ...page, items: [row, draft, legacy] });
  });
  vi.stubGlobal("fetch", fetchMock);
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
  const detail = { ...row, superseded_by_id: null };
  const fetcher = vi.fn(async (url: string) => ok(url.endsWith("document-register/100") ? detail : page));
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
  const refreshed = deferred();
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
    if (updated && url.endsWith("document-register/100")) return refreshed.promise;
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
  const open = await screen.findByRole("button", { name: "Условия и история документа № TEST-100" });
  expect(open).toBeDisabled();
  await act(async () => refreshed.resolve(ok({ ...draft, payment_terms: "30 дней", draft_edit_token: "b".repeat(64) })));
  expect(open).toBeEnabled();
  fireEvent.click(open);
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
