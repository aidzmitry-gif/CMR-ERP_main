import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/api", () => ({
  fetchDocuments: vi.fn(),
  createDocumentResult: vi.fn(),
  decideDocument: vi.fn(),
}));
vi.mock("@/lib/contracts-api", () => ({
  fetchContractInvoiceOptions: vi.fn(),
  fetchContractTemplates: vi.fn(),
}));

import { DealDocuments } from "@/components/deal-documents";
import * as api from "@/lib/api";
import { fetchContractInvoiceOptions, fetchContractTemplates } from "@/lib/contracts-api";

const mock = (fn: unknown) => fn as ReturnType<typeof vi.fn>;
const emptyReview = "a".repeat(64);
beforeEach(() => {
  vi.clearAllMocks();
  mock(fetchContractInvoiceOptions).mockResolvedValue({
    requires_selection: false, options: [], empty_review_token: emptyReview,
  });
  mock(fetchContractTemplates).mockResolvedValue([]);
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url === "/api/sales/documents/50/snapshot") return snapshotResponse(snapshot());
    if (url === "/api/sales/documents/70/snapshot") return snapshotResponse(snapshot({ document_id: 70, deal_id: 2, amount: "720.00" }));
    throw new Error(`Unexpected HTTP: ${url}`);
  }));
});
afterEach(() => {
  document.cookie = "aios_auth_generation=; Max-Age=0; Path=/";
  vi.unstubAllGlobals();
});

function enableContractDialog() {
  Object.assign(HTMLDialogElement.prototype, {
    showModal(this: HTMLDialogElement) { this.setAttribute("open", ""); },
    close(this: HTMLDialogElement) { this.removeAttribute("open"); },
  });
}

const issuedInvoice: api.DealDoc = {
  id: 50, kind: "invoice", number: "СЧ-50", status: "posted", amount: 360,
  onec_ref: null, valid_until: null, reserve_status: "unreserved", reserve_mode: "on_order",
  original_state: "issued", version: 1,
};

function snapshot(changes: Record<string, unknown> = {}) {
  return { schema_version: 1, document_id: 50, deal_id: 1, version: 1, kind: "invoice", number: "СЧ-50",
    amount: "360.00", currency: "BYN", items: [{ currency: "BYN" }], ...changes };
}
function snapshotResponse(value: unknown, status = 200, cache = "private, no-store") {
  return new Response(JSON.stringify(value), { status, headers: { "Content-Type": "application/json", "Cache-Control": cache } });
}

function moneySummary() {
  return within(screen.getByRole("region", { name: "Оплата и деньги" }));
}

describe("DealDocuments — загрузка", () => {
  it("показывает ошибку вместо пустоты и восстанавливается после повтора", async () => {
    mock(api.fetchDocuments).mockRejectedValueOnce(new Error("500")).mockResolvedValue([]);
    render(<DealDocuments dealId="1" />);
    expect(screen.queryByText("Документов пока нет")).not.toBeInTheDocument();
    expect(await screen.findByText("Не удалось загрузить документы.")).toBeInTheDocument();
    expect(screen.queryByText("Документов пока нет")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Повторить загрузку документов" }));
    expect(await screen.findByText("Документов пока нет")).toBeInTheDocument();
    expect(screen.queryByText("Не удалось загрузить документы.")).not.toBeInTheDocument();
    expect(api.fetchDocuments).toHaveBeenLastCalledWith("1", { throwOnError: true });
  });
});

describe("DealDocuments — открытый черновик", () => {
  const draft = { ...issuedInvoice, status: "draft", original_state: "draft", draft_edit_token: "a".repeat(64) };
  const historyUrl = "/api/sales/documents/50/field-history?limit=20";

  it("открывает документы нового сотрудника без ввода предыдущего и блокирует его сохранение", async () => {
    const signIn = (generation: string) => { document.cookie = `aios_auth_generation=${generation}; Path=/`; };
    signIn("12345678-1234-4234-a234-123456789aaa");
    mock(api.fetchDocuments).mockResolvedValue([draft]);
    const reads = vi.mocked(fetch).mockResolvedValue(snapshotResponse({ document_id: 50, items: [] }));
    render(<DealDocuments dealId="1" />);
    fireEvent.click(await screen.findByRole("button", { name: "Счёт · СЧ-50" }));
    fireEvent.change(screen.getByLabelText("Условия оплаты"), { target: { value: "Ввод первого сотрудника" } });

    signIn("12345678-1234-4234-a234-123456789bbb");
    fireEvent.click(screen.getByRole("button", { name: "Сохранить и закрыть" }));
    fireEvent(window, new Event("blur"));
    fireEvent(window, new Event("focus"));
    await waitFor(() => expect(screen.getByRole("button", { name: "Счёт · СЧ-50" })).toBeEnabled());
    expect(screen.queryByDisplayValue("Ввод первого сотрудника")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Счёт · СЧ-50" }));
    expect(screen.getByLabelText("Условия оплаты")).toHaveValue("");
    expect(reads.mock.calls.map(([url, options]) => [url, options?.method ?? "GET"]))
      .toEqual([[historyUrl, "GET"], [historyUrl, "GET"]]);
  });

  it("завершает чтение истории при обновлении неизменённого реестра и скрывает документ при отказе в доступе", async () => {
    let completeHistory!: (response: Response) => void;
    const history = new Promise<Response>(resolve => { completeHistory = resolve; });
    const reads = vi.mocked(fetch).mockImplementation(async url => {
      if (url === historyUrl) return history;
      throw new Error(`Unexpected HTTP: ${url}`);
    });
    mock(api.fetchDocuments).mockResolvedValueOnce([draft]).mockResolvedValueOnce([{ ...draft }])
      .mockRejectedValueOnce(new Error("403"));
    render(<DealDocuments dealId="1" />);
    fireEvent.click(await screen.findByRole("button", { name: "Счёт · СЧ-50" }));
    fireEvent.change(screen.getByLabelText("Условия оплаты"), { target: { value: "Свой черновик" } });
    expect(screen.getByText("Загрузка истории…")).toBeVisible();

    fireEvent(window, new Event("blur"));
    fireEvent(window, new Event("focus"));
    await waitFor(() => expect(screen.getByRole("button", { name: "Сохранить и закрыть" })).toBeEnabled());
    await act(async () => { completeHistory(snapshotResponse({ document_id: 50, items: [{
      id: 1, actor: "Проверка истории", changed_at: "2026-09-01", changes: {},
    }] })); });
    expect(screen.getByText(/Проверка истории/)).toBeVisible();
    expect(screen.queryByText("Загрузка истории…")).toBeNull();
    expect(screen.getByLabelText("Условия оплаты")).toHaveValue("Свой черновик");
    expect(reads).toHaveBeenCalledTimes(1);

    fireEvent(window, new Event("blur"));
    fireEvent(window, new Event("focus"));
    expect(await screen.findByText("Не удалось загрузить документы.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Счёт · СЧ-50" })).toBeNull();
    expect(screen.queryByDisplayValue("Свой черновик")).toBeNull();
  });
});

describe("DealDocuments — сумма выпущенного счёта", () => {
  it.each(["issued", "posted", "paid"])("сумма с НДС 360 берётся из оригинала %s, оплата и остаток неизвестны", async (status) => {
    mock(api.fetchDocuments).mockResolvedValue([{ ...issuedInvoice, status }]);
    render(<DealDocuments dealId="1" />);
    await waitFor(() => expect(moneySummary().getByText("360 BYN")).toBeInTheDocument());
    expect(moneySummary().getByText("Сумма счёта (с НДС)")).toBeInTheDocument();
    expect(moneySummary().getByRole("link")).toHaveAttribute("href", "/api/sales/documents/50/render");
    expect(moneySummary().getAllByText("Нет данных")).toHaveLength(2);
    expect(moneySummary().queryByText("0 BYN")).toBeNull();
    expect(screen.getAllByText(/(?:Под заказ|Выпущен под заказ) — товар не зарезервирован/)).toHaveLength(2);
    expect(fetch).toHaveBeenCalledTimes(status === "posted" ? 1 : 2);
    expect(fetch).toHaveBeenCalledWith("/api/sales/documents/50/snapshot", expect.objectContaining({
      method: "GET", cache: "no-store", credentials: "same-origin", mode: "same-origin", redirect: "error", signal: expect.any(AbortSignal),
    }));
    if (status !== "posted") expect(fetch).toHaveBeenCalledWith("/api/system/instance-organization", { cache: "no-store" });
    expect(vi.mocked(fetch).mock.calls.filter(([, options]) => options?.method && !["GET", "HEAD"].includes(options.method))).toEqual([]);
    expect(api.createDocumentResult).not.toHaveBeenCalled(); expect(api.decideDocument).not.toHaveBeenCalled();
  });

  it("сохраняет копейки и исходную валюту счёта", async () => {
    mock(api.fetchDocuments).mockResolvedValue([{ ...issuedInvoice, amount: 360.12 }]);
    vi.mocked(fetch).mockResolvedValue(snapshotResponse(snapshot({ amount: "360.12" })));
    render(<DealDocuments dealId="1" />);
    await waitFor(() => expect(moneySummary().getByText("360,12 BYN")).toBeInTheDocument());
  });

  it.each([
    ["confirmed", 1, "Частичная оплата", "150,1 BYN", "209,9 BYN"],
    ["reconciliation_required", 1, "Платёж на сверке", "Сверяет бухгалтерия", "Нет данных"],
    ["no_confirmed_payments", 1, "Оплаты не подтверждены", "Оплаты не подтверждены", "Нет данных"],
    ["confirmed", 2, "Чужая версия счёта", "Нет данных", "Нет данных"],
  ])("%s, версия %i — %s", async (status, version, _case, paid, remaining) => {
    mock(api.fetchDocuments).mockResolvedValue([issuedInvoice]);
    const path = "/api/sales/organizations/7/invoices/50/payment-summary";
    vi.mocked(fetch).mockImplementation(async (url) => {
      if (url === "/api/sales/documents/50/snapshot") return snapshotResponse(snapshot({ organization_id: 7 }));
      if (url === path) return snapshotResponse({ organization_id: 7, document_id: 50, document_version: version,
        currency: "BYN", status, received: "160.10", refunded: "10.00", net_received: "150.10" });
      throw new Error(`Unexpected HTTP: ${url}`);
    });
    render(<DealDocuments dealId="1" />);
    await waitFor(() => expect(fetch).toHaveBeenCalledWith(path, expect.objectContaining({ method: "GET" })));
    await waitFor(() => {
      const card = moneySummary();
      expect(card.getByText("Оплачено").nextElementSibling).toHaveTextContent(paid);
      expect(card.getByText("Остаток по счёту").nextElementSibling).toHaveTextContent(remaining);
    });
  });

  it("при возврате в 360 перечитывает подтверждённую оплату и скрывает суммы при потере доступа", async () => {
    mock(api.fetchDocuments).mockResolvedValue([issuedInvoice]);
    const path = "/api/sales/organizations/7/invoices/50/payment-summary";
    const context = { organization_id: 7, document_id: 50, document_version: 1, currency: "BYN" };
    let payment: Record<string, unknown> = { ...context, status: "reconciliation_required" };
    let allowed = true;
    const reads = vi.mocked(fetch).mockImplementation(async (url) => {
      if (url === "/api/sales/documents/50/snapshot") return allowed
        ? snapshotResponse(snapshot({ organization_id: 7 })) : snapshotResponse({}, 404);
      if (url === path) return snapshotResponse(payment);
      throw new Error(`Unexpected HTTP: ${url}`);
    });
    render(<DealDocuments dealId="1" />);
    await waitFor(() => expect(moneySummary().getByText("Сверяет бухгалтерия")).toBeVisible());
    const money = moneySummary();
    payment = { ...context, status: "confirmed", received: "150.00", refunded: "0.00", net_received: "150.00" };

    fireEvent(window, new Event("focus"));
    fireEvent(document, new Event("visibilitychange"));
    expect(await money.findByText("150 BYN")).toBeVisible();
    expect(money.getByText("210 BYN")).toBeVisible();
    expect(reads.mock.calls.filter(([url]) => url === path)).toHaveLength(2);

    allowed = false;
    fireEvent(window, new Event("blur"));
    fireEvent(window, new Event("focus"));
    await waitFor(() => expect(money.getAllByText("Нет данных")).toHaveLength(3));
    expect(money.queryByRole("link")).toBeNull();
  });

  it("сверяет документы при возврате во время запроса и показывает точную версию замены", async () => {
    const path = "/api/sales/organizations/7/invoices/50/payment-summary";
    const payment = (amount: string) => snapshotResponse({ organization_id: 7, document_id: 50,
      document_version: 1, currency: "BYN", status: "confirmed", received: amount, refunded: "0.00", net_received: amount });
    let completeFirst!: (response: Response) => void;
    const first = new Promise<Response>(resolve => { completeFirst = resolve; });
    let documents = [issuedInvoice];
    mock(api.fetchDocuments).mockImplementation(async () => documents);
    const reads = vi.mocked(fetch).mockImplementation(async (url) => {
      if (url === "/api/sales/documents/50/snapshot") return snapshotResponse(snapshot({ organization_id: 7 }));
      if (url === path) return reads.mock.calls.filter(([called]) => called === path).length === 1
        ? first : payment("150.00");
      throw new Error(`Unexpected HTTP: ${url}`);
    });
    render(<DealDocuments dealId="1" />);
    await waitFor(() => expect(reads).toHaveBeenCalledWith(path, expect.anything()));
    fireEvent(window, new Event("blur"));
    fireEvent(window, new Event("focus"));
    await act(async () => { completeFirst(payment("80.00")); });
    expect(await moneySummary().findByText("150 BYN")).toBeVisible();
    expect(moneySummary().queryByText("80 BYN")).toBeNull();

    documents = [
      { ...issuedInvoice, status: "cancelled", superseded_by_id: 51 },
      { ...issuedInvoice, id: 51, number: "СЧ-51", version: 2, amount: 480, supersedes_id: 50 },
    ];
    const replacementPath = "/api/sales/organizations/7/invoices/51/payment-summary";
    const priorRead = reads.getMockImplementation()!;
    reads.mockImplementation(async (url, options) => {
      if (url === "/api/sales/documents/51/snapshot") {
        return snapshotResponse(snapshot({ document_id: 51, number: "СЧ-51", version: 2, amount: "480.00", organization_id: 7 }));
      }
      if (url === replacementPath) return snapshotResponse({ organization_id: 7, document_id: 51,
        document_version: 2, currency: "BYN", status: "no_confirmed_payments" });
      return priorRead(url, options);
    });
    fireEvent(window, new Event("blur"));
    fireEvent(window, new Event("focus"));
    expect(await moneySummary().findByText("480 BYN")).toBeVisible();
    expect(moneySummary().getByRole("link", { name: "Счёт СЧ-51 · версия 2" }))
      .toHaveAttribute("href", "/api/sales/documents/51/render");
    expect(await moneySummary().findByText("Оплаты не подтверждены")).toBeVisible();
    expect(moneySummary().queryByText("150 BYN")).toBeNull();
    expect(screen.getByRole("button", { name: "Счёт · СЧ-51" })).toBeEnabled();
    expect(screen.getByText("Аннулирован")).toBeVisible();
    expect(reads.mock.calls.filter(([url]) => url === path)).toHaveLength(2);
    expect(reads.mock.calls.filter(([url]) => url === replacementPath)).toHaveLength(1);
    expect(api.createDocumentResult).not.toHaveBeenCalled();
  });

  it("видит первый счёт без перезагрузки и при двух актуальных счетах показывает список", async () => {
    mock(api.fetchDocuments).mockResolvedValueOnce([]).mockResolvedValueOnce([issuedInvoice])
      .mockResolvedValueOnce([issuedInvoice, { ...issuedInvoice, id: 51, number: "СЧ-51" }]);
    render(<DealDocuments dealId="1" />);
    expect(await screen.findByText("Документов пока нет")).toBeVisible();

    fireEvent(window, new Event("focus"));
    fireEvent(document, new Event("visibilitychange"));
    expect(await moneySummary().findByText("360 BYN")).toBeVisible();
    expect(api.fetchDocuments).toHaveBeenCalledTimes(2);

    fireEvent(window, new Event("blur"));
    fireEvent(window, new Event("focus"));
    expect(await moneySummary().findByRole("combobox", { name: "Счёт" })).toHaveValue("");
    expect(moneySummary().queryByRole("link")).toBeNull();
    expect(screen.getByRole("button", { name: "Счёт · СЧ-51" })).toBeEnabled();
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it.each([
    [],
    [{ ...issuedInvoice, status: "draft", original_state: "draft" }],
    [{ ...issuedInvoice, status: "cancelled" }],
    [{ ...issuedInvoice, superseded_by_id: 51 }],
    [{ ...issuedInvoice, original_state: "legacy_unavailable" }],
    [{ ...issuedInvoice, original_state: undefined }],
    [{ ...issuedInvoice, amount: NaN }],
    [{ ...issuedInvoice, amount: -10 }],
    [issuedInvoice, { ...issuedInvoice, id: 51 }],
    [issuedInvoice, { ...issuedInvoice, id: 51, original_state: "legacy_unavailable" }],
  ].map((docs, index) => ({ docs, index })))("нет единственного подтверждённого актуального оригинала: $index", async ({ docs }) => {
    mock(api.fetchDocuments).mockResolvedValue(docs);
    await act(async () => { render(<DealDocuments dealId="1" />); });
    expect(moneySummary().getAllByText("Нет данных")).toHaveLength(3);
    expect(moneySummary().queryByRole("link")).toBeNull();
    expect(moneySummary().queryByText(/BYN/)).toBeNull();
    expect(fetch).not.toHaveBeenCalled();
  });

  it("черновик замены сохраняет старый итог и не допускает неподдержанный выпуск", async () => {
    const old = { ...issuedInvoice, status: "paid" };
    const next = { ...issuedInvoice, id: 51, number: "СЧ-51", version: 2, amount: 480, supersedes_id: 50, status: "draft", original_state: "draft" };
    mock(api.fetchDocuments).mockResolvedValue([old, next]);
    const fetchMock = vi.mocked(fetch);
    render(<DealDocuments dealId="1" />);
    await waitFor(() => expect(moneySummary().getByText("360 BYN")).toBeInTheDocument());
    expect(screen.queryByRole("button", { name: "Выпустить версию" })).toBeNull();
    expect(screen.getByText(/Выпуск замены доступен после подтверждённого аннулирования/)).toBeInTheDocument();
    expect(moneySummary().getByRole("link")).toHaveAttribute("href", "/api/sales/documents/50/render");
    expect(moneySummary().getAllByText("Нет данных")).toHaveLength(2);
    expect(fetchMock.mock.calls.filter(([, options]) => options?.method === "POST")).toHaveLength(0);
  });

  it("под заказ после резервирования не отображается как незарезервированный", async () => {
    mock(api.fetchDocuments).mockResolvedValue([{ ...issuedInvoice, reserve_status: "reserved", valid_until: "2099-12-31" }]);
    render(<DealDocuments dealId="1" />);
    await screen.findByText(/В резерве · до/);
    expect(screen.queryByText(/товар не зарезервирован/)).toBeNull();
  });

  it("смена сделки скрывает прежнюю сумму и игнорирует запоздавший ответ", async () => {
    let finishOld!: (docs: api.DealDoc[]) => void;
    mock(api.fetchDocuments).mockReturnValueOnce(new Promise<api.DealDoc[]>((resolve) => { finishOld = resolve; }))
      .mockResolvedValueOnce([{ ...issuedInvoice, id: 70, amount: 720 }]);
    const { rerender } = render(<DealDocuments dealId="1" />);
    rerender(<DealDocuments dealId="2" />);
    await waitFor(() => expect(moneySummary().getByText("720 BYN")).toBeInTheDocument());
    await act(async () => { finishOld([issuedInvoice]); });
    expect(moneySummary().getByText("720 BYN")).toBeInTheDocument();
    expect(moneySummary().queryByText("360 BYN")).toBeNull();
    mock(api.fetchDocuments).mockReturnValueOnce(new Promise(() => {}));
    rerender(<DealDocuments dealId="3" />);
    expect(moneySummary().queryByText("720 BYN")).toBeNull();
    expect(moneySummary().getAllByText("Нет данных")).toHaveLength(3);
  });
});

describe("DealDocuments — валюта сохранённого оригинала", () => {
  it.each(["EUR", "USD"])("issued показывает %s из snapshot, не неподтверждённый BYN из списка", async currency => {
    mock(api.fetchDocuments).mockResolvedValue([{ ...issuedInvoice, status: "issued", currency: "BYN" }]);
    vi.mocked(fetch).mockResolvedValue(snapshotResponse(snapshot({ currency, items: [{ currency }] })));
    render(<DealDocuments dealId="1" />);
    await waitFor(() => expect(moneySummary().getByText(`360 ${currency}`)).toBeInTheDocument());
    expect(moneySummary().queryByText(/BYN/)).toBeNull();
    expect(moneySummary().getByText("Получено от клиента").nextElementSibling).toHaveTextContent("Нет данных");
    expect(moneySummary().getByText("Долг за выданный товар").nextElementSibling).toHaveTextContent("Нет данных");
    expect(api.createDocumentResult).not.toHaveBeenCalled();
  });

  it.each([
    { id: "document", value: { document_id: 51 } },
    { id: "deal", value: { deal_id: 2 } },
    { id: "version", value: { version: 2 } },
    { id: "number", value: { number: "Другой счёт" } },
    { id: "amount", value: { amount: "360.01" } },
    { id: "currency-missing", value: { currency: undefined } },
    { id: "currency-newline", value: { currency: "BYN\n" } },
    { id: "empty-lines", value: { items: [] } },
    { id: "mixed-lines", value: { items: [{ currency: "BYN" }, { currency: "EUR" }] } },
    { id: "schema", value: { schema_version: 2 } },
  ])("несогласованный snapshot $id не подменяется валютой из списка", async ({ value }) => {
    mock(api.fetchDocuments).mockResolvedValue([{ ...issuedInvoice, currency: "BYN" }]);
    const body = vi.fn().mockResolvedValue(snapshot(value));
    vi.mocked(fetch).mockResolvedValue({ ok: true, redirected: false, headers: new Headers({ "cache-control": "private, no-store" }), json: body } as unknown as Response);
    await act(async () => { render(<DealDocuments dealId="1" />); });
    expect(body).toHaveBeenCalledTimes(1);
    expect(moneySummary().getAllByText("Нет данных")).toHaveLength(3);
    expect(moneySummary().queryByRole("link")).toBeNull();
    expect(moneySummary().queryByText(/BYN|EUR/)).toBeNull();
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it.each([
    { id: "forbidden", status: 403, cache: "private, no-store" },
    { id: "server-error", status: 500, cache: "private, no-store" },
    { id: "nonprivate", status: 200, cache: "no-cache" },
  ])("ошибка чтения $id не показывает предполагаемую сумму и не делает fallback", async ({ status, cache }) => {
    mock(api.fetchDocuments).mockResolvedValue([issuedInvoice]);
    const response = snapshotResponse(snapshot(), status, cache), body = vi.spyOn(response, "json");
    vi.mocked(fetch).mockResolvedValue(response);
    await act(async () => { render(<DealDocuments dealId="1" />); });
    expect(fetch).toHaveBeenCalledTimes(1); expect(body).not.toHaveBeenCalled();
    expect(moneySummary().getAllByText("Нет данных")).toHaveLength(3);
    expect(moneySummary().queryByRole("link")).toBeNull();
  });

  it("несколько актуальных счетов разных валют не суммируются", async () => {
    mock(api.fetchDocuments).mockResolvedValue([{ ...issuedInvoice, status: "issued", currency: "EUR" }, { ...issuedInvoice, id: 51, currency: "BYN" }]);
    await act(async () => { render(<DealDocuments dealId="1" />); });
    expect(moneySummary().getByRole("combobox", { name: "Счёт" })).toHaveValue("");
    expect(moneySummary().getAllByText("Нет данных")).toHaveLength(3);
    expect(fetch).toHaveBeenCalledExactlyOnceWith("/api/system/instance-organization", { cache: "no-store" });
    expect(vi.mocked(fetch).mock.calls.filter(([url]) => String(url).includes("/snapshot"))).toEqual([]);
    expect(vi.mocked(fetch).mock.calls.filter(([, options]) => options?.method && !["GET", "HEAD"].includes(options.method))).toEqual([]);
    expect(api.createDocumentResult).not.toHaveBeenCalled(); expect(api.decideDocument).not.toHaveBeenCalled();
  });

  it("A→B→A не принимает snapshot прежнего открытия A", async () => {
    mock(api.fetchDocuments).mockImplementation(id => Promise.resolve(id === "1" ? [issuedInvoice] : [{ ...issuedInvoice, id: 70, amount: 720 }]));
    let firstA!: (response: Response) => void, secondA!: (response: Response) => void;
    vi.mocked(fetch).mockImplementationOnce(() => new Promise(resolve => { firstA = resolve; }))
      .mockResolvedValueOnce(snapshotResponse(snapshot({ document_id: 70, deal_id: 2, amount: "720.00", currency: "EUR", items: [{ currency: "EUR" }] })))
      .mockImplementationOnce(() => new Promise(resolve => { secondA = resolve; }));
    const view = render(<DealDocuments dealId="1" />);
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
    const firstSignal = vi.mocked(fetch).mock.calls[0][1]?.signal;
    view.rerender(<DealDocuments dealId="2" />);
    expect(firstSignal?.aborted).toBe(true);
    await waitFor(() => expect(moneySummary().getByText("720 EUR")).toBeInTheDocument());
    view.rerender(<DealDocuments dealId="1" />);
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(3));
    await act(async () => { firstA(snapshotResponse(snapshot())); });
    expect(moneySummary().getAllByText("Нет данных")).toHaveLength(3);
    expect(moneySummary().queryByText(/720 EUR|360 BYN/)).toBeNull();
    await act(async () => { secondA(snapshotResponse(snapshot({ currency: "USD", items: [{ currency: "USD" }] }))); });
    expect(moneySummary().getByText("360 USD")).toBeInTheDocument();
  });

  it.each(["cancelled", "superseded"])("поздний snapshot после %s не возвращает прежний итог", async state => {
    const pending = { id: 3, kind: "contract", number: "ДГ-1", status: "pending_approval", can_decide: true, amount: 1 };
    mock(api.fetchDocuments).mockResolvedValueOnce([issuedInvoice, pending]).mockResolvedValueOnce([
      { ...issuedInvoice, ...(state === "cancelled" ? { status: "cancelled" } : { superseded_by_id: 51 }) },
    ]);
    mock(api.decideDocument).mockResolvedValue(true);
    let finish!: (response: Response) => void;
    vi.mocked(fetch).mockImplementation(() => new Promise(resolve => { finish = resolve; }));
    render(<DealDocuments dealId="1" />);
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByTitle("Согласовать и выпустить в ERP"));
    await waitFor(() => expect(api.fetchDocuments).toHaveBeenCalledTimes(2));
    await act(async () => { finish(snapshotResponse(snapshot())); });
    expect(moneySummary().getAllByText("Нет данных")).toHaveLength(3);
    expect(moneySummary().queryByRole("link")).toBeNull();
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it("обновление того же объекта требует нового подтверждения оригинала", async () => {
    mock(api.fetchDocuments).mockResolvedValue([issuedInvoice, { id: 3, kind: "contract", number: "ДГ-1", status: "pending_approval", can_decide: true, amount: 1 }]);
    mock(api.decideDocument).mockResolvedValue(true);
    let finish!: (response: Response) => void;
    vi.mocked(fetch).mockResolvedValueOnce(snapshotResponse(snapshot())).mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    render(<DealDocuments dealId="1" />); await waitFor(() => expect(moneySummary().getByText("360 BYN")).toBeInTheDocument());
    fireEvent.click(screen.getByTitle("Согласовать и выпустить в ERP"));
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
    expect(moneySummary().getAllByText("Нет данных")).toHaveLength(3);
    await act(async () => { finish(snapshotResponse(snapshot())); });
    expect(moneySummary().getByText("360 BYN")).toBeInTheDocument();
  });

  it("unmount останавливает чтение тела позднего snapshot", async () => {
    mock(api.fetchDocuments).mockResolvedValue([issuedInvoice]);
    let finish!: (response: Response) => void;
    vi.mocked(fetch).mockImplementation(() => new Promise(resolve => { finish = resolve; }));
    const view = render(<DealDocuments dealId="1" />);
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
    const signal = vi.mocked(fetch).mock.calls[0][1]?.signal;
    view.unmount(); expect(signal?.aborted).toBe(true);
    const response = snapshotResponse(snapshot()), body = vi.spyOn(response, "json");
    await act(async () => { finish(response); });
    expect(body).not.toHaveBeenCalled(); expect(fetch).toHaveBeenCalledTimes(1);
  });

  it("deadline включает тело ответа и не принимает позднюю валюту", async () => {
    vi.useFakeTimers();
    try {
      mock(api.fetchDocuments).mockResolvedValue([issuedInvoice]);
      let finish!: (value: unknown) => void;
      const body = vi.fn(() => new Promise(resolve => { finish = resolve; }));
      vi.mocked(fetch).mockResolvedValue({ ok: true, redirected: false, headers: new Headers({ "cache-control": "private, no-store" }), json: body } as unknown as Response);
      await act(async () => { render(<DealDocuments dealId="1" />); });
      expect(body).toHaveBeenCalledTimes(1);
      await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
      expect(vi.mocked(fetch).mock.calls[0][1]?.signal?.aborted).toBe(true);
      await act(async () => { finish(snapshot()); });
      expect(moneySummary().getAllByText("Нет данных")).toHaveLength(3);
      expect(fetch).toHaveBeenCalledTimes(1);
    } finally { vi.useRealTimers(); }
  });
});

describe("DealDocuments — валютные оплаты и возвраты", () => {
  it.each([
    {
      currency: "USD", invoiceAmount: "600.00", invoiceAmountLabel: "600 USD", received: "90.00", refunded: "50.00", netReceived: "40.00",
      issued: "120.00", advance: "0.00", returnDue: "50.00", returnPaid: "40.00", debt: "0.00",
      expected: ["90 USD", "0 USD", "120 USD", "0 USD", "50 USD", "40 USD"],
    },
    {
      currency: "EUR", invoiceAmount: "480.00", invoiceAmountLabel: "480 EUR", received: "150.00", refunded: "0.00", netReceived: "150.00",
      issued: "120.00", advance: "30.00", returnDue: null, returnPaid: null, debt: "0.00",
      expected: ["150 EUR", "0 EUR", "120 EUR", "30 EUR", "Нет данных", "Нет данных"],
    },
  ])("$currency показывает суммы только по подтверждённому оригиналу и его валюте", async sample => {
    mock(api.fetchDocuments).mockResolvedValue([{ ...issuedInvoice, status: "issued", amount: Number(sample.invoiceAmount) }]);
    const snapshotPath = "/api/sales/documents/50/snapshot";
    const summaryPath = "/api/sales/organizations/7/invoices/50/payment-summary";
    const debtPath = "/api/sales/organizations/7/invoices/50/posted-receivable";
    vi.mocked(fetch).mockImplementation(async url => {
      if (url === snapshotPath) return snapshotResponse(snapshot({
        amount: sample.invoiceAmount, organization_id: 7, currency: sample.currency, items: [{ currency: sample.currency }],
      }));
      if (url === summaryPath) return snapshotResponse({
        organization_id: 7, document_id: 50, document_version: 1, currency: sample.currency,
        status: "confirmed", received: sample.received, refunded: sample.refunded,
        net_received: sample.netReceived, issued_gross: sample.issued, advance_balance: sample.advance,
        return_due: sample.returnDue, return_paid: sample.returnPaid,
      });
      if (url === debtPath) return snapshotResponse({
        organization_id: 7, document_id: 50, document_version: 1, currency: sample.currency,
        status: "settled", amount: sample.debt,
      });
      throw new Error(`Unexpected HTTP: ${url}`);
    });
    render(<DealDocuments dealId="1" />);
    const labels = ["Получено от клиента", "Долг за выданный товар", "Выдано по счёту до возвратов", "Аванс по счёту", "К возврату клиенту", "Выплачено клиенту"];
    const card = moneySummary();
    for (let index = 0; index < labels.length; index++) {
      await waitFor(() => expect(card.getByText(labels[index]).nextElementSibling).toHaveTextContent(sample.expected[index]));
    }
    expect(card.getByText("Сумма счёта (с НДС)").nextElementSibling).toHaveTextContent(sample.invoiceAmountLabel);
    expect(fetch).toHaveBeenCalledWith(summaryPath, expect.objectContaining({ method: "GET", cache: "no-store" }));
    expect(fetch).toHaveBeenCalledWith(debtPath, expect.objectContaining({ method: "GET", cache: "no-store" }));
    expect(vi.mocked(fetch).mock.calls.filter(([, options]) => options?.method && !["GET", "HEAD"].includes(options.method))).toEqual([]);
  });

  it("несколько валютных счетов требуют выбора и поздний ответ прежнего счёта игнорируется", async () => {
    const invoiceUsd = { ...issuedInvoice, status: "issued" as const, currency: "USD" };
    const invoiceEur = { ...issuedInvoice, id: 51, number: "СЧ-51", version: 2, status: "issued" as const, currency: "EUR" };
    mock(api.fetchDocuments).mockResolvedValue([invoiceUsd, invoiceEur]);
    const delayedUsd = "/api/sales/organizations/7/invoices/50/payment-summary";
    const eurSummary = "/api/sales/organizations/7/invoices/51/payment-summary";
    const calls: { url: string; signal?: AbortSignal }[] = [];
    let finishUsd!: (response: Response) => void;
    const usdResponse = new Promise<Response>(resolve => { finishUsd = resolve; });
    vi.mocked(fetch).mockImplementation(async (url, options) => {
      calls.push({ url: String(url), signal: options?.signal ?? undefined });
      if (url === "/api/sales/documents/50/snapshot") return snapshotResponse(snapshot({ organization_id: 7, currency: "USD", items: [{ currency: "USD" }] }));
      if (url === "/api/sales/documents/51/snapshot") return snapshotResponse(snapshot({
        document_id: 51, number: "СЧ-51", version: 2, amount: "360.00", organization_id: 7, currency: "EUR", items: [{ currency: "EUR" }],
      }));
      if (url === delayedUsd) return usdResponse;
      if (url === eurSummary) return snapshotResponse({
        organization_id: 7, document_id: 51, document_version: 2, currency: "EUR", status: "no_confirmed_payments",
        received: null, refunded: null, net_received: null, issued_gross: null, advance_balance: null, return_due: null,
      });
      if (url === "/api/sales/organizations/7/invoices/51/posted-receivable") return snapshotResponse({
        organization_id: 7, document_id: 51, document_version: 2, currency: "EUR", status: "no_posted_receivable", amount: null,
      });
      if (url === "/api/sales/organizations/7/invoices/50/posted-receivable") return snapshotResponse({
        organization_id: 7, document_id: 50, document_version: 1, currency: "USD", status: "settled", amount: "0.00",
      });
      throw new Error(`Unexpected HTTP: ${url}`);
    });
    render(<DealDocuments dealId="1" />);
    const selector = await screen.findByRole("combobox", { name: "Счёт" });
    expect(selector).toHaveValue("");
    expect(selector.querySelector("option[value='50']")).toHaveTextContent("СЧ-50 · версия 1");
    expect(selector.querySelector("option[value='50']")).not.toHaveTextContent("600");
    expect(calls.some(call => call.url.endsWith("/snapshot"))).toBe(false);

    fireEvent.change(selector, { target: { value: "50" } });
    await waitFor(() => expect(calls.some(call => call.url === delayedUsd)).toBe(true));
    const usdCall = calls.find(call => call.url === delayedUsd)!;
    fireEvent.change(selector, { target: { value: "51" } });
    await waitFor(() => expect(moneySummary().getByText("360 EUR")).toBeVisible());
    expect(usdCall.signal?.aborted).toBe(true);
    await act(async () => { finishUsd(snapshotResponse({
      organization_id: 7, document_id: 50, document_version: 1, currency: "USD", status: "confirmed",
      received: "600.00", refunded: "0.00", net_received: "600.00", issued_gross: "0.00", advance_balance: "0.00", return_due: "0.00",
    })); });
    expect(moneySummary().queryByText("600 USD")).toBeNull();
    expect(moneySummary().getByText("Получено от клиента").nextElementSibling).toHaveTextContent("Оплаты не подтверждены");
    expect(moneySummary().getByText("Долг за выданный товар").nextElementSibling).toHaveTextContent("Нет проведённого долга");
    expect(moneySummary().queryByText("Остаток по счёту")).toBeNull();
  });

  it("сохраняет подтверждённую оплату, если чтение проведённого долга превысило срок", async () => {
    vi.useFakeTimers();
    try {
      mock(api.fetchDocuments).mockResolvedValue([issuedInvoice]);
      let finishDebt!: (response: Response) => void;
      const debtResponse = new Promise<Response>(resolve => { finishDebt = resolve; });
      const debtPath = "/api/sales/organizations/7/invoices/50/posted-receivable";
      vi.mocked(fetch).mockImplementation(async url => {
        if (url === "/api/sales/documents/50/snapshot") return snapshotResponse(
          snapshot({ organization_id: 7, currency: "USD", items: [{ currency: "USD" }] }),
        );
        if (url === "/api/sales/organizations/7/invoices/50/payment-summary") return snapshotResponse({
          organization_id: 7, document_id: 50, document_version: 1, currency: "USD", status: "confirmed",
          received: "90.00", refunded: "0.00", net_received: "90.00",
        });
        if (url === debtPath) return debtResponse;
        throw new Error(`Unexpected HTTP: ${url}`);
      });
      await act(async () => { render(<DealDocuments dealId="1" />); });
      const card = moneySummary();
      const debtCall = vi.mocked(fetch).mock.calls.find(([url]) => url === debtPath);
      expect(debtCall?.[1]?.signal?.aborted).toBe(false);
      expect(card.getByText("Получено от клиента").nextElementSibling).toHaveTextContent("90 USD");
      await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
      expect(debtCall?.[1]?.signal?.aborted).toBe(true);
      await act(async () => { finishDebt(snapshotResponse({
        organization_id: 7, document_id: 50, document_version: 1, currency: "USD", status: "settled", amount: "0.00",
      })); });
      expect(card.getByText("360 USD")).toBeVisible();
      expect(card.getByText("Получено от клиента").nextElementSibling).toHaveTextContent("90 USD");
      expect(card.getByText("Долг за выданный товар").nextElementSibling).toHaveTextContent("Нет данных");
    } finally { vi.useRealTimers(); }
  });
});

describe("G03 document readiness", () => {
  it("blocks initial and failed loading before UUID or mutation, then retries current data", async () => {
    let reject!: (error: Error) => void;
    mock(api.fetchDocuments).mockReturnValueOnce(new Promise((_resolve, fail) => { reject = fail; })).mockResolvedValue([]);
    const uuid = vi.spyOn(crypto, "randomUUID");
    try {
      render(<DealDocuments dealId="1" />);
      expect(screen.getByRole("combobox")).toBeDisabled(); expect(screen.getByRole("checkbox")).toBeDisabled();
      expect(screen.getByText("Сформировать")).toBeDisabled();
      fireEvent.click(screen.getByRole("checkbox")); fireEvent.click(screen.getByText("Сформировать"));
      await act(async () => { reject(new Error("read failed")); });
      expect(screen.getByText("Не удалось загрузить документы.")).toBeInTheDocument();
      expect(screen.getByText("Сформировать")).toBeDisabled();
      expect(api.createDocumentResult).not.toHaveBeenCalled(); expect(api.decideDocument).not.toHaveBeenCalled(); expect(uuid).not.toHaveBeenCalled();
      fireEvent.click(screen.getByText("Повторить загрузку документов"));
      await waitFor(() => expect(screen.getByText("Сформировать")).toBeEnabled());
      expect(screen.getByRole("checkbox")).not.toBeChecked(); expect(api.fetchDocuments).toHaveBeenCalledTimes(2);
    } finally { uuid.mockRestore(); }
  });
  it("freezes the current on-order choice on same-event create and suppresses a second click", async () => {
    mock(api.fetchDocuments).mockResolvedValue([]); mock(api.createDocumentResult).mockReturnValue(new Promise(() => {}));
    render(<DealDocuments dealId="1" />); await screen.findByText("Документов пока нет");
    act(() => { fireEvent.click(screen.getByRole("checkbox")); fireEvent.click(screen.getByText("Сформировать")); fireEvent.click(screen.getByText("Сформировать")); });
    expect(api.createDocumentResult).toHaveBeenCalledExactlyOnceWith("1", "invoice", { reserve_mode: "on_order", request_key: expect.any(String) });
    expect(screen.getByRole("checkbox")).toBeChecked();
  });
  it("retains a dirty editor through refresh failure and row disappearance without a PATCH", async () => {
    const draft = { ...issuedInvoice, id: 7, kind: "contract", number: "Draft7", status: "draft", original_state: "draft", draft_edit_token: "a".repeat(64) };
    const approval = { ...draft, id: 8, number: "Approval8", status: "pending_approval", can_decide: true };
    let fail!: (error: Error) => void;
    let finishRetry!: () => void;
    mock(api.fetchDocuments).mockResolvedValueOnce([draft, approval])
      .mockImplementationOnce(() => new Promise((_resolve, reject) => { fail = reject; }))
      .mockImplementationOnce(() => new Promise(resolve => { finishRetry = () => resolve([]); }))
      .mockResolvedValue([]);
    mock(api.decideDocument).mockResolvedValue(true);
    vi.mocked(fetch).mockResolvedValue(Response.json({ document_id: 7, items: [], next_before_id: null }));
    render(<DealDocuments dealId="1" />); await screen.findByText("Договор · Draft7");
    fireEvent.click(screen.getByText("Договор · Draft7"));
    fireEvent.change(screen.getByRole("textbox", { name: "Условия оплаты" }), { target: { value: "  Мой черновик  " } });
    fireEvent.click(screen.getByTitle("Согласовать и выпустить в ERP"));
    await waitFor(() => expect(api.fetchDocuments).toHaveBeenCalledTimes(2));
    expect(screen.getByRole("textbox", { name: "Условия оплаты" })).toHaveValue("  Мой черновик  ");
    expect(screen.getByRole("button", { name: "Сверить документ" })).toBeDisabled();
    await act(async () => { fail(new Error("readback failed")); });
    fireEvent.click(screen.getByText("Повторить загрузку документов"));
    await waitFor(() => expect(api.fetchDocuments).toHaveBeenCalledTimes(3));
    expect(screen.getByRole("textbox", { name: "Условия оплаты" })).toHaveValue("  Мой черновик  ");
    expect(screen.getByRole("button", { name: "Сверить документ" })).toBeDisabled();
    await act(async () => { finishRetry(); });
    expect(screen.getByRole("textbox", { name: "Условия оплаты" })).toHaveValue("  Мой черновик  ");
    const reconcile = screen.getByRole("button", { name: "Сверить документ" });
    expect(reconcile).toBeEnabled();
    fireEvent.click(reconcile);
    await waitFor(() => expect(api.fetchDocuments).toHaveBeenCalledTimes(4));
    expect(vi.mocked(fetch).mock.calls.filter(([, options]) => options?.method === "PATCH")).toEqual([]);
    expect(api.decideDocument).toHaveBeenCalledTimes(1);
  });
  it.each([false, true])("blocks a repeated decision after a stale list read, acknowledged=%s", async confirmed => {
    mock(api.fetchDocuments).mockResolvedValue([{ ...issuedInvoice, kind: "contract", status: "pending_approval", can_decide: true }]);
    mock(api.decideDocument).mockResolvedValue(confirmed);
    render(<DealDocuments dealId="1" />); await screen.findByTitle("Согласовать и выпустить в ERP");
    fireEvent.click(screen.getByTitle("Согласовать и выпустить в ERP"));
    await waitFor(() => expect(api.fetchDocuments).toHaveBeenCalledTimes(2));
    expect(screen.getByTitle("Согласовать и выпустить в ERP")).toBeDisabled();
    fireEvent.click(screen.getByTitle("Согласовать и выпустить в ERP"));
    expect(api.decideDocument).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(/Результат согласования не подтверждён/) !== null).toBe(!confirmed);
  });
  it.each([["posted", "Выпущен в ERP"], ["rejected", "Отклонён"]])(
    "shows the actual %s status after losing the approval response",
    async (status, label) => {
      const pending = { ...issuedInvoice, kind: "contract", status: "pending_approval", can_decide: true };
      mock(api.fetchDocuments).mockResolvedValueOnce([pending]).mockResolvedValue([{ ...pending, status }]);
      mock(api.decideDocument).mockResolvedValue(false);
      render(<DealDocuments dealId="1" />);
      fireEvent.click(await screen.findByTitle(status === "posted" ? "Согласовать и выпустить в ERP" : "Отклонить"));
      await screen.findByText(label);
      expect(screen.queryByText(/Результат согласования не подтверждён/)).toBeNull();
      expect(screen.queryByText(/результат операции не подтверждён/)).toBeNull();
      expect(api.decideDocument).toHaveBeenCalledTimes(1);
    },
  );
  it("keeps the acknowledged edit outcome when the refreshed row disappears", async () => {
    const draft = { ...issuedInvoice, id: 7, kind: "contract", number: "Draft7", status: "draft", original_state: "draft",
      payment_terms: null, delivery_terms: null, draft_edit_token: "a".repeat(64) };
    mock(api.fetchDocuments).mockResolvedValueOnce([draft]).mockResolvedValue([]);
    vi.mocked(fetch).mockResolvedValueOnce(Response.json({ document_id: 7, items: [], next_before_id: null }))
      .mockResolvedValueOnce(Response.json({ id: 7, status: "draft", payment_terms: "intent", delivery_terms: null, draft_edit_token: "b".repeat(64) }));
    render(<DealDocuments dealId="1" />); await screen.findByText("Договор · Draft7");
    fireEvent.click(screen.getByText("Договор · Draft7"));
    await screen.findByText("Зафиксированных изменений нет; более ранние правки могут быть неизвестны.");
    fireEvent.change(screen.getByRole("textbox", { name: "Условия оплаты" }), { target: { value: "intent" } });
    fireEvent.click(screen.getByText("Сохранить и закрыть"));
    await screen.findByText("Изменение документа #7 подтверждено.");
    await waitFor(() => expect(screen.queryByText("Договор · Draft7")).toBeNull());
    expect(screen.getByText("Изменение документа #7 подтверждено.")).toBeInTheDocument();
    expect(vi.mocked(fetch).mock.calls.filter(([, options]) => options?.method === "PATCH")).toHaveLength(1);
    expect(api.createDocumentResult).not.toHaveBeenCalled(); expect(api.decideDocument).not.toHaveBeenCalled();
  });
});

describe("DealDocuments", () => {
  it("явный выбор сохраняет ключ после ошибки и сбрасывается при смене сделки/типа", async () => {
    mock(api.fetchDocuments).mockResolvedValue([]);
    mock(api.createDocumentResult).mockResolvedValue({ doc: null, error: "Подтвердите цену каждой позиции" });
    const { rerender } = render(<DealDocuments dealId="1" />);
    const checkbox = screen.getByRole("checkbox", { name: "Под заказ — без резерва" });
    await waitFor(() => expect(checkbox).toBeEnabled());
    expect(checkbox).not.toBeChecked();
    fireEvent.click(checkbox);
    fireEvent.click(screen.getByText("Сформировать"));
    expect(await screen.findByRole("alert")).toHaveTextContent("Подтвердите цену каждой позиции");
    await waitFor(() => expect(screen.getByText("Сформировать")).not.toBeDisabled());
    fireEvent.click(screen.getByText("Сформировать"));
    await waitFor(() => expect(api.createDocumentResult).toHaveBeenCalledTimes(2));
    const first = mock(api.createDocumentResult).mock.calls[0];
    expect(first).toEqual(["1", "invoice", { reserve_mode: "on_order", request_key: expect.any(String) }]);
    expect(mock(api.createDocumentResult).mock.calls[1]).toEqual(first);
    await waitFor(() => expect(screen.getByRole("combobox")).not.toBeDisabled());
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "contract" } });
    expect(screen.queryByRole("checkbox")).toBeNull();
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "invoice" } });
    expect(screen.getByRole("checkbox")).not.toBeChecked();
    fireEvent.click(screen.getByRole("checkbox"));
    rerender(<DealDocuments dealId="2" />);
    expect(screen.getByRole("checkbox")).not.toBeChecked();
  });

  it("ожидание запроса не показывает созданный резерв", async () => {
    mock(api.fetchDocuments).mockResolvedValue([]);
    mock(api.createDocumentResult).mockReturnValue(new Promise(() => {}));
    render(<DealDocuments dealId="1" />);
    await waitFor(() => expect(screen.getByText("Сформировать")).toBeEnabled());
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getByText("Сформировать"));
    expect(screen.getByRole("checkbox")).toBeDisabled();
    expect(screen.queryByText(/В резерве/)).toBeNull();
    expect(screen.queryByText("Под заказ — товар не зарезервирован")).toBeNull();
  });

  it("успешный счёт отображает сохранённый режим после обновления списка", async () => {
    const doc = { id: 8, kind: "invoice", number: "СЧ-8", status: "posted", amount: 100, reserve_status: "unreserved", reserve_mode: "on_order" };
    mock(api.fetchDocuments).mockResolvedValueOnce([]).mockResolvedValue([doc]);
    mock(api.createDocumentResult).mockResolvedValue({ doc });
    render(<DealDocuments dealId="1" />);
    await waitFor(() => expect(screen.getByText("Сформировать")).toBeEnabled());
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getByText("Сформировать"));
    await screen.findByText("Счёт · СЧ-8");
    expect(screen.getAllByText(/(?:Под заказ|Выпущен под заказ) — товар не зарезервирован/)).toHaveLength(2);
    expect(screen.queryByText(/В резерве/)).toBeNull();
    expect(api.createDocumentResult).toHaveBeenCalledWith("1", "invoice", { reserve_mode: "on_order", request_key: expect.any(String) });
  });

  it.each([undefined, "stock", "on_order"])("показывает сохранённый режим %s", async (reserve_mode) => {
    mock(api.fetchDocuments).mockResolvedValue([{ id: 8, kind: "invoice", number: "СЧ-8", status: "draft", amount: 100, reserve_status: "unreserved", reserve_mode }]);
    render(<DealDocuments dealId="1" />);
    const invoice = (await screen.findByText("Счёт · СЧ-8")).closest("li")!;
    expect(within(invoice).queryAllByText("Под заказ — товар не зарезервирован", { exact: true })).toHaveLength(reserve_mode === "on_order" ? 1 : 0);
    expect(screen.queryByText(/В резерве/)).toBeNull();
  });

  it("пустой список → формирование документа (счёт по умолчанию)", async () => {
    mock(api.fetchDocuments).mockResolvedValue([]);
    mock(api.createDocumentResult).mockResolvedValue({ doc: issuedInvoice });
    render(<DealDocuments dealId="1" />);
    expect(await screen.findByText("Документов пока нет")).toBeInTheDocument();
    fireEvent.click(screen.getByText("Сформировать"));
    await waitFor(() => expect(api.createDocumentResult).toHaveBeenCalledWith("1", "invoice"));
  });

  it.each([undefined, false])("показывает статус без действий при can_decide=%s", async can_decide => {
    mock(api.fetchDocuments).mockResolvedValue([{ ...issuedInvoice, kind: "contract", status: "pending_approval", can_decide }]);
    render(<DealDocuments dealId="1" />);
    expect(await screen.findByText("На согласовании")).toBeVisible();
    expect(screen.queryByTitle("Согласовать и выпустить в ERP")).not.toBeInTheDocument();
    expect(screen.queryByTitle("Отклонить")).not.toBeInTheDocument();
    expect(api.decideDocument).not.toHaveBeenCalled();
  });

  it("договор на согласовании → выпуск в ERP", async () => {
    mock(api.fetchDocuments).mockResolvedValue([
      { id: 3, kind: "contract", number: "ДГ-1", status: "pending_approval", can_decide: true, onec_ref: null, amount: 1000, reserve_status: "none", valid_until: null },
    ]);
    mock(api.decideDocument).mockResolvedValue(true);
    render(<DealDocuments dealId="1" />);
    expect(await screen.findByText(/ДГ-1/)).toBeInTheDocument();
    fireEvent.click(screen.getByTitle("Согласовать и выпустить в ERP"));
    await waitFor(() => expect(api.decideDocument).toHaveBeenCalledWith(3, true, "Юрист"));
  });

  it("повторяет создание договора с тем же ключом после потери ответа", async () => {
    enableContractDialog();
    const contract = { ...issuedInvoice, id: 3, kind: "contract", number: "ДГ-1", status: "pending_approval", can_decide: false };
    mock(api.fetchDocuments).mockResolvedValueOnce([]).mockResolvedValueOnce([]).mockResolvedValue([contract]);
    mock(api.createDocumentResult).mockResolvedValueOnce({ doc: null, outcomeUnknown: true })
      .mockResolvedValueOnce({ doc: contract });
    render(<DealDocuments dealId="1" />);
    await screen.findByText("Документов пока нет");
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "contract" } });
    const create = screen.getByRole("button", { name: "Сформировать" });
    fireEvent.click(create);
    const dialog = within(screen.getByRole("dialog"));
    const submit = dialog.getByRole("button", { name: "По форме клиента" });
    await waitFor(() => expect(submit).toBeEnabled());
    fireEvent.click(submit);
    expect(await dialog.findByRole("alert")).toHaveTextContent("Создание договора не подтверждено");
    fireEvent.click(dialog.getByRole("button", { name: "Закрыть" }));
    await waitFor(() => expect(create).toBeEnabled());
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "order" } });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "contract" } });
    expect(screen.getByRole("alert")).toHaveTextContent("Создание договора не подтверждено");
    fireEvent.click(create);
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Проверить результат" }));
    expect(await screen.findByRole("button", { name: "Договор · ДГ-1" })).toBeInTheDocument();
    const calls = mock(api.createDocumentResult).mock.calls;
    expect(calls).toHaveLength(2);
    expect(calls[0]).toEqual(["1", "contract", {
      expected_invoice_review: emptyReview, request_key: expect.stringMatching(/^[0-9a-f-]{36}$/),
    }]);
    expect(calls[1]).toEqual(calls[0]);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("сначала предлагает загрузить список документов, если после создания он недоступен", async () => {
    enableContractDialog();
    mock(api.fetchDocuments).mockResolvedValueOnce([]).mockRejectedValueOnce(new Error("500")).mockResolvedValue([]);
    mock(api.createDocumentResult).mockResolvedValue({ doc: null, outcomeUnknown: true });
    render(<DealDocuments dealId="1" />);
    await screen.findByText("Документов пока нет");
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "contract" } });
    fireEvent.click(screen.getByRole("button", { name: "Сформировать" }));
    const dialog = within(screen.getByRole("dialog"));
    const submit = dialog.getByRole("button", { name: "По форме клиента" });
    await waitFor(() => expect(submit).toBeEnabled());
    fireEvent.click(submit);
    const reload = await screen.findByRole("button", { name: "Повторить загрузку документов" });
    fireEvent.click(dialog.getByRole("button", { name: "Закрыть" }));
    expect(screen.queryByText(/Создание договора не подтверждено/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Сформировать" })).toBeDisabled();
    fireEvent.click(reload);
    expect(await screen.findByText(/Создание договора не подтверждено/)).toBeVisible();
    expect(api.createDocumentResult).toHaveBeenCalledTimes(1);
  });

  it("после изменения списка требует повторно выбрать счёт и сохраняет дату", async () => {
    enableContractDialog();
    const first = { document_id: 50, version: 1, number: "СЧ-50", invoice_amount: "360.00",
      contract_amount: "360.00", currency: "BYN", scope: "invoice", review_token: "b".repeat(64), lines: [] };
    const second = { ...first, document_id: 51, number: "СЧ-51", review_token: "c".repeat(64) };
    const updated = { ...first, review_token: "d".repeat(64) };
    mock(fetchContractInvoiceOptions)
      .mockResolvedValueOnce({ requires_selection: true, options: [first, second] })
      .mockResolvedValue({ requires_selection: true, options: [updated] });
    mock(api.fetchDocuments).mockResolvedValue([]);
    mock(api.createDocumentResult).mockResolvedValueOnce({ doc: null, conflict: true, error: "Счёт изменился" })
      .mockResolvedValueOnce({ doc: null, error: "Учебная остановка" });
    render(<DealDocuments dealId="1" />);
    await screen.findByText("Документов пока нет");
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "contract" } });
    fireEvent.click(screen.getByRole("button", { name: "Сформировать" }));
    const dialog = within(screen.getByRole("dialog"));
    const invoice = dialog.getByLabelText("Счёт для договора");
    const date = dialog.getByLabelText("Дата договора");
    const submit = dialog.getByRole("button", { name: "По форме клиента" });
    await dialog.findByRole("option", { name: /СЧ-51/ });
    expect(submit).toBeDisabled();
    fireEvent.change(date, { target: { value: "2026-09-04" } });
    fireEvent.change(invoice, { target: { value: "51:1" } });
    fireEvent.click(submit);
    await dialog.findByText("Проверьте обновлённый список и выберите счёт явно.");
    expect(invoice).toHaveValue("");
    expect(date).toHaveValue("2026-09-04");
    expect(submit).toBeDisabled();
    fireEvent.change(invoice, { target: { value: "50:1" } });
    fireEvent.click(submit);
    await waitFor(() => expect(mock(api.createDocumentResult)).toHaveBeenCalledTimes(2));
    const [original, repeated] = mock(api.createDocumentResult).mock.calls.map(call => call[2]);
    expect(repeated).toMatchObject({
      contract_invoice: { document_id: 50, version: 1 }, expected_invoice_review: updated.review_token,
      contract_date: original.contract_date,
    });
    expect(repeated.request_key).not.toBe(original.request_key);
  });

  it("не называет локально выпущенный документ записью в 1С", async () => {
    mock(api.fetchDocuments).mockResolvedValue([issuedInvoice]);
    render(<DealDocuments dealId="1" />);
    expect(await screen.findByText("Выпущен в ERP")).toBeInTheDocument();
    expect(screen.queryByText(/1С/)).toBeNull();
  });

  it("смена типа документа и отклонение", async () => {
    mock(api.fetchDocuments).mockResolvedValue([
      { id: 4, kind: "contract", number: "ДГ-2", status: "pending_approval", can_decide: true, onec_ref: null, amount: 1, reserve_status: "none", valid_until: null },
    ]);
    mock(api.createDocumentResult).mockResolvedValue({ doc: issuedInvoice });
    mock(api.decideDocument).mockResolvedValue(true);
    render(<DealDocuments dealId="1" />);
    await screen.findByText(/ДГ-2/);
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "order" } });
    fireEvent.click(screen.getByText("Сформировать"));
    await waitFor(() => expect(api.createDocumentResult).toHaveBeenCalledWith("1", "order"));
    await waitFor(() => expect(screen.getByTitle("Отклонить")).toBeEnabled());
    fireEvent.click(screen.getByTitle("Отклонить"));
    await waitFor(() => expect(api.decideDocument).toHaveBeenCalledWith(4, false, "Юрист"));
  });

  it("счёт в резерве → бейдж срока действия", async () => {
    mock(api.fetchDocuments).mockResolvedValue([
      {
        id: 7,
        kind: "invoice",
        number: "СЧ-1",
        status: "posted",
        onec_ref: "1С-СЧ-1",
        amount: 5000,
        reserve_status: "reserved",
        valid_until: "2099-01-05",
      },
    ]);
    render(<DealDocuments dealId="1" />);
    expect(await screen.findByText(/В резерве/)).toBeInTheDocument();
    expect(screen.getByText(/05\.01\.2099/)).toBeInTheDocument();
  });
});
