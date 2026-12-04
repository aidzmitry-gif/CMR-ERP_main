import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { AccountingQuarterClosing } from "./accounting-quarter-closing";

const digest = "a".repeat(64);
const reportPeriod = { from: "2026-07-01", to: "2026-09-30" };
const ready = {
  organization_id: 9, quarter: "2026-Q3", status: "ready", principal: "chief", basis_digest: digest,
  months: ["2026-07", "2026-08", "2026-09"].map(month => ({ month, status: "ready" })),
};
const closed = { ...ready, status: "closed", quarter_receipt_id: 5, months: ready.months.map(row => ({ ...row, status: "closed" })) };
const response = (body: unknown, status = 200) => ({ ok: status < 400, status, json: async () => body });
const show = () => render(<AccountingQuarterClosing org="9" initialQuarter="2026-Q3" onMonth={vi.fn()} onBusyChange={vi.fn()} />);

afterEach(() => { cleanup(); sessionStorage.clear(); vi.unstubAllGlobals(); vi.useRealTimers(); });

it("queues the first missing month-end rate and waits for it without asking to close", async () => {
  vi.useFakeTimers();
  const missing = { status: "blocked", blocker: "В журнале нет курса НБРБ USD на 31.07.2026." };
  let queued = 0;
  let delivered = false;
  let reads = 0;
  let delayPolling = false;
  let releaseRead!: () => void;
  const holdRead = new Promise<void>(resolve => { releaseRead = resolve; });
  const fetcher = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith("-history")) return response({ ...ready, receipts: [] });
    if (url.endsWith("-fx-requests")) {
      expect(init?.method).toBe("POST");
      expect(init?.body).toBeUndefined();
      queued++;
      return response({ organization_id: 9, quarter: "2026-Q3" });
    }
    expect(url).toContain("-readiness?");
    reads++;
    if (delayPolling) await holdRead;
    if (delivered) return response(ready);
    return response({
      ...ready, ...missing,
      months: ready.months.map((row, index) => index === 0 ? {
        ...row, ...missing, ...(queued ? { automation_pending: true }
          : { fx_quote_request: { date: "2026-07-31", currencies: ["USD"] } }),
      } : row),
    });
  });
  vi.stubGlobal("fetch", fetcher);
  await act(async () => { show(); });
  expect(queued).toBe(1);
  expect(screen.getAllByText(missing.blocker).length).toBeGreaterThan(0);
  expect(screen.queryByRole("button", { name: "Закрыть квартал" })).not.toBeInTheDocument();
  const beforePolling = reads;
  delayPolling = true;
  await act(async () => { await vi.advanceTimersByTimeAsync(20_000); });
  expect(reads).toBe(beforePolling + 1);
  expect(queued).toBe(1);
  delivered = true;
  await act(async () => { releaseRead(); });
  expect(screen.getByRole("button", { name: "Закрыть квартал" })).toBeEnabled();
  expect(fetcher.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
});

it("keeps an earlier non-currency blocker first even if a later month needs a quote", async () => {
  const first = { status: "blocked", blocker: "Не завершён регистр входного НДС." };
  const fetcher = vi.fn(async (url: string) => {
    if (url.endsWith("-history")) return response({ ...ready, receipts: [] });
    expect(url).toContain("-readiness?");
    return response({
      ...ready, ...first,
      months: [
        { ...ready.months[0], ...first },
        { ...ready.months[1], status: "blocked", fx_quote_request: { date: "2026-08-31", currencies: ["USD"] } },
        ready.months[2],
      ],
    });
  });
  vi.stubGlobal("fetch", fetcher);
  show();
  expect(await screen.findByRole("heading", { name: "Есть препятствие для закрытия" })).toBeVisible();
  expect(fetcher.mock.calls.some(([url]) => url.endsWith("-fx-requests"))).toBe(false);
});

it("cancels a delayed readiness refresh before it can request a rate for the previous quarter", async () => {
  const missing = { status: "blocked", blocker: "В журнале нет курса НБРБ USD на 31.07.2026." };
  const next = { ...ready, quarter: "2026-Q4", months: ["10", "11", "12"].map(month => ({
    month: `2026-${month}`, status: "ready",
  })) };
  let reads = 0;
  let staleSignal: AbortSignal | undefined;
  let releaseRead!: () => void;
  const pending = new Promise<void>(resolve => { releaseRead = resolve; });
  const fetcher = vi.fn(async (url: string, init?: RequestInit) => {
    const isNext = url.includes("/2026-Q4/");
    if (url.endsWith("-history")) return response({ ...(isNext ? next : ready), receipts: [] });
    expect(url).toContain("-readiness?");
    if (isNext) return response(next);
    reads++;
    if (reads === 1) return response({
      ...ready, status: "blocked", blocker: "Требуется сверка.", months: [{ ...ready.months[0], status: "blocked" }],
    });
    staleSignal = init?.signal ?? undefined;
    await pending;
    return response({
      ...ready, ...missing,
      months: [{ ...ready.months[0], ...missing, fx_quote_request: { date: "2026-07-31", currencies: ["USD"] } }],
    });
  });
  vi.stubGlobal("fetch", fetcher);
  show();
  fireEvent.click(await screen.findByRole("button", { name: "Обновить готовность" }));
  expect(staleSignal?.aborted).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: "Следующий квартал" }));
  expect(await screen.findByRole("button", { name: "Закрыть квартал" })).toBeEnabled();
  expect(staleSignal?.aborted).toBe(true);
  await act(async () => { releaseRead(); });
  expect(fetcher.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
});

it("shows the selected archive's debts and movements, keeping valuation apart from cash payments", async () => {
  const newReceipt = { ...ready, receipt_id: 5, digest, active: true };
  const oldReceipt = { ...ready, receipt_id: 4, digest: "b".repeat(64), active: false };
  const payment = {
    entry_id: 16, line_id: 23, source: "bank:payment:1", date: "2026-09-03", account: "51",
    side: "debit", amount: "240.00", currency: "BYN", dimensions: { bank_statement: "TEST-1" },
  };
  const second = { ...payment, entry_id: 18, line_id: 27, date: "2026-09-04", dimensions: { bank_statement: "TEST-2" } };
  const valuation = { ...payment, entry_id: 20, line_id: 33, source: "fx:valuation", account: "52",
    side: "credit", amount: "2.00", dimensions: {} };
  const fetcher = vi.fn(async (url: string) => {
    if (url.includes("-readiness?")) return response(closed);
    if (url.endsWith("-history")) return response({ ...ready, receipts: [newReceipt, oldReceipt] });
    const isOld = url.endsWith("-history/4/report");
    expect(isOld || url.endsWith("-history/5/report")).toBe(true);
    return response({
      ...(isOld ? oldReceipt : newReceipt),
      trade_settlements: {
        totals_byn: { receivable: isOld ? "240.00" : "0.00", payable: isOld ? "0.00" : "100.00", unclassified: isOld ? "12.00" : "0.00" },
        rows: isOld
          ? [{ key: "buyer", document: "СЧ-1", counterparty: "Покупатель А", closing_byn: "240.00", balance_kind: "receivable" }]
          : [{ key: "carrier", document: "ПЕР-148", counterparty: "Перевозчик Б", closing_byn: "-100.00", balance_kind: "payable" }],
      },
      report: { ...reportPeriod, pnl: { profit: "0.00" }, balance: { equity: "0.00", difference: "0.00" },
        cashflow: { opening: "0.00", closing: isOld ? "240.00" : "478.00" },
        cash_movements: isOld ? [payment] : [payment, second],
        cash_valuation_movements: isOld ? [] : [valuation],
      },
    });
  });
  vi.stubGlobal("fetch", fetcher);
  show();
  const cashflow = async () => {
    // This test environment does not implement the browser's dialog.showModal().
    const heading = await screen.findByText("Сохранённые отчёты", { exact: true });
    const dialog = heading.closest("dialog")!;
    dialog.open = true;
    const report = within(dialog);
    fireEvent.click(report.getByRole("button", { name: "ДДС" }));
    return report;
  };
  fireEvent.click(await screen.findByRole("button", { name: "Открыть сохранённые отчёты" }));
  let report = await cashflow();
  expect(report.getByText("Деньги на конец 478,00 BYN")).toBeInTheDocument();
  expect(report.getAllByText("+240,00 BYN")).toHaveLength(2);
  expect(report.getByText("−2,00 BYN")).toBeInTheDocument();
  expect(report.getByText("03.09.2026 · Переоценка валюты")).toBeVisible();
  fireEvent.click(report.getByText("Документы и проводки"));
  expect(report.getByText("Проводка № 18 · строка № 27")).toBeVisible();
  expect(report.getByText("Банковская выписка · TEST-2")).toBeVisible();
  fireEvent.click(report.getByRole("button", { name: "Баланс" }));
  expect(report.getByText("Долг покупателей").parentElement).toHaveTextContent("0,00 BYN");
  expect(report.getByText("Долг поставщикам").parentElement).toHaveTextContent("100,00 BYN");
  expect(report.queryByText(/требует сверки/)).not.toBeInTheDocument();
  fireEvent.click(report.getByText("Документы расчётов"));
  expect(report.getByText("ПЕР-148")).toBeVisible();
  expect(report.queryByText("СЧ-1")).not.toBeInTheDocument();
  fireEvent.click(report.getByRole("button", { name: "Вернуться к кварталу" }));

  fireEvent.click(await screen.findByRole("button", { name: "Открыть протокол № 4" }));
  report = await cashflow();
  expect(report.getByText("Протокол № 4 · Исторический")).toBeInTheDocument();
  expect(report.getByText("Деньги на конец 240,00 BYN")).toBeInTheDocument();
  expect(report.getAllByText("+240,00 BYN")).toHaveLength(1);
  expect(report.queryByText(/Переоценка валюты/)).not.toBeInTheDocument();
  fireEvent.click(report.getByText("Документы и проводки"));
  expect(report.getByText("Проводка № 16 · строка № 23")).toBeVisible();
  expect(report.queryByText("Банковская выписка · TEST-2")).not.toBeInTheDocument();
  fireEvent.click(report.getByRole("button", { name: "Баланс" }));
  expect(report.getByText("Долг покупателей").parentElement).toHaveTextContent("240,00 BYN");
  expect(report.getByText("Долг поставщикам").parentElement).toHaveTextContent("0,00 BYN");
  expect(report.getByText(/требует сверки/)).toHaveTextContent("Без классификации 12,00 BYN.");
  fireEvent.click(report.getByText("Документы расчётов"));
  expect(report.getByText("СЧ-1")).toBeVisible();
  expect(report.queryByText("ПЕР-148")).not.toBeInTheDocument();
});

it("recovers the same accepted command after a lost response and opens its archive", async () => {
  let key = "";
  const fetcher = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.includes("-readiness?")) return response(key ? closed : ready);
    if (url.endsWith("-confirm")) {
      expect(init?.headers).toMatchObject({ "X-Expected-Principal": "chief" });
      const command = JSON.parse(String(init?.body));
      expect(command).toMatchObject({ expected_basis_digest: digest, automatic_evidence: true });
      key = command.request_key;
      throw new Error("Connection reset after commit");
    }
    if (key && url.endsWith(`-status/${key}`)) return response({
      ...ready, actor: "chief", active: true, receipt_id: 5, request_key: key, digest,
    });
    if (url.endsWith("-history/5/report")) return response({
      ...ready, receipt_id: 5, digest,
      report: { ...reportPeriod, pnl: { profit: "167.99" }, balance: { equity: "220.00", difference: "0.00" }, cashflow: { closing: "0.00" } },
    });
    return response({ ...ready, receipts: [] });
  });
  vi.stubGlobal("fetch", fetcher);
  show();
  fireEvent.click(await screen.findByRole("button", { name: "Закрыть квартал" }));
  fireEvent.click(await screen.findByRole("button", { name: "Открыть сохранённые отчёты" }));
  expect(await screen.findByText("167,99 BYN")).toBeInTheDocument();
  const archive = screen.getByText("Сохранённые отчёты").closest("dialog")!;
  archive.open = true;
  fireEvent.click(within(archive).getByRole("button", { name: "Баланс" }));
  expect(within(archive).getByText("Капитал 220,00 BYN")).toBeVisible();
  expect(within(archive).queryByText("Долг покупателей")).not.toBeInTheDocument();
  expect(fetcher.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
  expect(fetcher.mock.calls.filter(([url]) => url.endsWith(`-status/${key}`))).toHaveLength(1);
});

it("shows a quantity-only lot in the saved quarter trial balance", async () => {
  const receipt = { ...closed, receipt_id: 5, digest, request_key: "request", actor: "chief", active: true,
    created_at: "2026-10-01T10:00:00Z" };
  const row = {
    account: "41.2", title: "Товары", currency: "BYN",
    dimensions: { warehouse: "Минск", sku: "АКБ-12", lot: "return:77" }, off_balance: false,
    opening: "0.00", debit: "0.00", credit: "0.00", closing: "0.00",
    quantity_opening: "0.000000", quantity_debit: "1.000000",
    quantity_credit: "0.000000", quantity_closing: "1.000000",
  };
  const legacyRow = {
    account: row.account, title: row.title, currency: "USD", dimensions: row.dimensions, off_balance: false,
    opening: "0.00", debit: "0.00", credit: "0.00", closing: "0.00",
  };
  const fetcher = vi.fn(async (url: string) => {
    if (url.includes("-readiness?")) return response(closed);
    if (url.endsWith("-history")) return response({ ...ready, receipts: [receipt] });
    expect(url).toBe("/api/accounting/organizations/9/quarters/2026-Q3/financial-closing-history/5/report");
    return response({ ...receipt, report: {
      ...reportPeriod, status: "closed_periods", pending_documents: 0,
      pnl: { profit: "0.00" }, balance: { equity: "0.00", difference: "0.00" },
      cashflow: { closing: "0.00" }, trial_balance: [row, legacyRow],
    } });
  });
  vi.stubGlobal("fetch", fetcher);
  show();
  fireEvent.click(await screen.findByRole("button", { name: "Открыть сохранённые отчёты" }));
  const dialog = (await screen.findByText("Сохранённые отчёты")).closest("dialog")!;
  dialog.open = true;
  const view = within(dialog);
  fireEvent.click(view.getByRole("button", { name: "ОСВ" }));
  expect(view.getByRole("columnheader", { name: "Кол-во дебет" })).toBeVisible();
  const balance = view.getByRole("row", { name: /BYN.*Склад Минск.*Номенклатура АКБ-12.*Партия return:77/ });
  const cells = within(balance).getAllByRole("cell");
  expect(cells.slice(0, 4).map(cell => cell.textContent)).toEqual(["0,00", "0,00", "0,00", "0,00"]);
  expect(cells.slice(4).map(cell => cell.textContent)).toEqual(["0", "1", "0", "1"]);
  const legacy = view.getByRole("row", { name: /USD.*Склад Минск.*Номенклатура АКБ-12.*Партия return:77/ });
  expect(within(legacy).getAllByRole("cell").slice(4).map(cell => cell.textContent)).toEqual(["—", "—", "—", "—"]);
  expect(view.getByRole("button", { name: "Скачать ОСВ с аналитикой" })).toBeVisible();
  expect(fetcher.mock.calls.filter(([url]) => url.endsWith("financial-closing-history/5/report"))).toHaveLength(1);
  expect(fetcher.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
});

it("keeps the saved trial balance readable when the archive omits export metadata", async () => {
  const receipt = { ...closed, receipt_id: 5, digest, request_key: "request", actor: "chief", active: true,
    created_at: "2026-10-01T10:00:00Z" };
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.includes("-readiness?")) return response(closed);
    if (url.endsWith("-history")) return response({ ...ready, receipts: [receipt] });
    return response({ ...receipt, report: {
      ...reportPeriod, pnl: { profit: "0.00" }, balance: { equity: "0.00", difference: "0.00" },
      cashflow: { closing: "0.00" }, trial_balance: [],
    } });
  }));
  show();
  fireEvent.click(await screen.findByRole("button", { name: "Открыть сохранённые отчёты" }));
  const dialog = (await screen.findByText("Сохранённые отчёты")).closest("dialog")!;
  dialog.open = true;
  const view = within(dialog);
  fireEvent.click(view.getByRole("button", { name: "ОСВ" }));
  expect(view.getByText("В сохранённом отчёте нет строк ОСВ.")).toBeVisible();
  expect(view.queryByRole("button", { name: "Скачать ОСВ с аналитикой" })).not.toBeInTheDocument();
});

it("shows every native cost posting in a saved 1C sale's basis", async () => {
  const document = "52894c0f-ebe2-11f1-bfcd-010101010000";
  const row = { state: "confirmed", source: `1c:sale-cost:${document}`, number: "0000-000003",
    entry_id: 7, revenue: "1200.00", cost: "80.00", gross_profit: "1120.00" };
  const receipt = { ...closed, receipt_id: 5, digest };
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.includes("-readiness?")) return response(closed);
    if (url.endsWith(`-history/5/report/onec-sale-cost/${document}/7?digest=${digest}`)) return response({
      ...receipt, ...row, day: "2026-09-15", document_kind: "Реализация", ledger_line: "3, 4",
    });
    if (url.endsWith("-history/5/report")) return response({ ...receipt, report: {
      ...reportPeriod,
      pnl: { profit: "1120.00" }, balance: { equity: "0.00", difference: "0.00" }, cashflow: { closing: "0.00" },
      onec_sales: [row],
    } });
    return response({ ...closed, receipts: [] });
  }));
  show();
  fireEvent.click(await screen.findByRole("button", { name: "Открыть сохранённые отчёты" }));
  const dialog = (await screen.findByText("Сохранённые отчёты")).closest("dialog")!;
  dialog.open = true;
  fireEvent.click(within(dialog).getByText("Как рассчитаны суммы"));
  fireEvent.click(within(dialog).getByRole("button", { name: /Открыть основание/ }));
  const source = await within(dialog).findByText(/строки проводок 1С/);
  expect(source).toHaveTextContent("строки проводок 1С № 3, 4");
});

it("opens all five reports from the verified cutover without sending a close command", async () => {
  const { quarter_receipt_id: receipt_id, ...basis } = closed;
  const cutover = { receipt_id, digest };
  const archive = {
    ...cutover, organization_id: ready.organization_id, quarter: ready.quarter,
    report: {
      ...reportPeriod, status: "closed_periods", pending_documents: 0, trial_balance: [],
      balance: { equity: "120.00", difference: "0.00" },
      historical_pnl: { totals: { net_profit: 12055, net_sales: 35010, gross_profit: 25011, operating_profit: 14020 } },
      historical_cashflow: { opening_cents: 500, closing_cents: 9000,
        activities: { operating: { lines: 1, inflow_cents: 8500, outflow_cents: 0 } } },
      historical_vat: { signed_cents: { output_accrual: 9806, output_return: -37 }, purchase_events: 2 },
      historical_account_reconciliation: [{
        month: "2026-07", accounts: [{ account: "41", opening_cents: 900, debit_cents: 1200, credit_cents: 800, closing_cents: 1300 }],
      }],
    },
  };
  let report = { ...archive, digest: "b".repeat(64) };
  const reportPath = "/api/accounting/organizations/9/quarters/2026-Q3/historical-onec-report/5";
  const postingSource = "1c:ledger:fixture:source:2026-07-14";
  let voucherMatches = true;
  const fetcher = vi.fn(async (url: string, init?: RequestInit) => {
    expect(init?.method).toBeUndefined();
    if (url.endsWith("-history")) return response({ ...basis, receipts: [] });
    if (url.includes("-readiness?")) return response({ ...basis, historical_cutover: cutover });
    if (url.startsWith(reportPath + "/sources?")) {
      const params = new URLSearchParams(url.split("?")[1]);
      expect(params.get("digest")).toBe(digest);
      expect(params.get("page")).toBe("1");
      expect(params.get("limit")).toBe("25");
      const cash = params.get("kind") === "cashflow";
      expect(params.get("group")).toBe(cash ? "operating" : "output_return");
      return response({ total: 1, rows: [{ entry_id: 35, line_id: cash ? 45 : 46,
        date: "2026-07-14", direction: cash ? "Dr" : "Cr", cents: cash ? 8500 : -37, posting_source: postingSource,
        has_archived_document: !cash }] });
    }
    if (url === `${reportPath}/sources/vat/46/document?digest=${digest}`) {
      return response({ ...cutover, organization_id: 9, line_id: 46, report_digest: digest, revision: 1,
        kind: "Document_РеализацияТоваровУслуг", source_sha256: "c".repeat(64), number: "УЧ-28",
        date: "2026-07-14T00:00:00", amount: "85.00", currency: "BYN" });
    }
    if (url === "/api/accounting/organizations/9/entries/35") {
      return response({ id: 35, source: voucherMatches ? postingSource : "other", lines: [
        { id: 45, account_code: "51", account_title: "Расчётный счёт", side: "debit", amount: "85.00" },
        { id: 46, account_code: "68", account_title: "НДС", side: "credit", amount: "0.37" },
      ] });
    }
    expect(url).toBe(reportPath + "?view=summary");
    return response(report);
  });
  vi.stubGlobal("fetch", fetcher);
  show();
  const open = await screen.findByRole("button", { name: "Открыть сохранённые отчёты" });
  expect(screen.getByText("Квартал закрыт")).toBeVisible();
  expect(screen.getByText("3 из 3")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Закрыть квартал" })).toBeNull();
  fireEvent.click(open);
  expect(await screen.findByRole("alert")).toHaveTextContent("другой сохранённый отчёт");
  report = archive;
  fireEvent.click(open);
  const dialog = (await screen.findByText("Сохранённые отчёты")).closest("dialog")!;
  dialog.open = true;
  const view = within(dialog);
  expect(view.getByText("120,55 BYN")).toBeVisible();
  fireEvent.click(view.getByRole("button", { name: "Баланс" }));
  expect(view.getByText("Капитал 120,00 BYN")).toBeVisible();
  fireEvent.click(view.getByRole("button", { name: "ДДС" }));
  expect(view.getByText(/90,00 BYN/)).toBeVisible();
  function showPostings(title: string) {
    const details = view.getByLabelText(`Проводки. ${title}`).closest("details")!;
    details.open = true;
    fireEvent(details, new Event("toggle"));
  }
  expect(fetcher.mock.calls.some(([url]) => url.includes("/sources?"))).toBe(false);
  showPostings("Текущая деятельность");
  fireEvent.click(await view.findByRole("button", { name: "Проводка № 35, строка № 45" }));
  expect(await view.findByText(/Строка № 45/)).toHaveTextContent("Дт 51 · Расчётный счёт · 85,00 BYN");
  expect(view.queryByText("Документ 1С")).not.toBeInTheDocument();
  fireEvent.click(view.getByRole("button", { name: "ОСВ" }));
  expect(view.getByRole("button", { name: "Скачать ОСВ с аналитикой" })).toBeVisible();
  fireEvent.click(view.getByRole("button", { name: "НДС" }));
  expect(view.getByText("-0,37 BYN")).toBeVisible();
  showPostings("НДС по возвратам");
  const vatPosting = await view.findByRole("button", { name: "Проводка № 35, строка № 46" });
  voucherMatches = false;
  fireEvent.click(vatPosting);
  expect(await view.findByRole("alert")).toHaveTextContent("Проводка не совпадает со строкой");
  voucherMatches = true;
  fireEvent.click(vatPosting);
  fireEvent.click(vatPosting);
  expect(await view.findByText(/Строка № 46/)).toHaveTextContent("Кт 68 · НДС · 0,37 BYN");
  expect(fetcher.mock.calls.some(([url]) => url.includes("/document?"))).toBe(false);
  fireEvent.click(view.getByRole("button", { name: "Документ 1С по строке № 46" }));
  expect(await view.findByText("Реализация товаров и услуг № УЧ-28")).toBeVisible();
  expect(view.getByText(/Редакция 1/)).toHaveTextContent("14.07.2026 · Редакция 1 · 85,00 BYN");
});

it("opens the verified 1C archive after an earlier close attempt lost its response", async () => {
  const { quarter_receipt_id: receipt_id, ...basis } = closed;
  const historical_cutover = { receipt_id, digest };
  let imported = false;
  const fetcher = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith("-history")) return response({ ...ready, receipts: [] });
    if (url.includes("-readiness?")) return response(imported ? { ...basis, historical_cutover } : ready);
    if (url.endsWith("-confirm") && !imported) {
      expect(init?.method).toBe("POST");
      throw new Error("Connection failed");
    }
    if (url.includes("-status/") && !imported) return response(null, 404);
    expect(url).toBe("/api/accounting/organizations/9/quarters/2026-Q3/historical-onec-report/5?view=summary");
    expect(init?.method).toBeUndefined();
    return response({
      ...historical_cutover, organization_id: ready.organization_id, quarter: ready.quarter,
      report: {
        ...reportPeriod, status: "closed_periods", pending_documents: 0, trial_balance: [],
        balance: { equity: "120.00", difference: "0.00" },
        historical_pnl: { totals: { net_profit: 0, net_sales: 0, gross_profit: 0, operating_profit: 0 } },
        historical_cashflow: { opening_cents: 0, closing_cents: 0, activities: {} },
        historical_vat: { signed_cents: {}, purchase_events: 0 },
        historical_account_reconciliation: [],
      },
    });
  });
  vi.stubGlobal("fetch", fetcher);
  const firstView = show();
  fireEvent.click(await screen.findByRole("button", { name: "Закрыть квартал" }));
  expect(await screen.findByRole("button", { name: "Проверить результат закрытия" })).toBeVisible();
  firstView.unmount();

  imported = true;
  fetcher.mockClear();
  show();
  expect(await screen.findByRole("heading", { name: "Квартал закрыт" })).toBeVisible();
  expect(screen.queryByRole("button", { name: "Проверить результат закрытия" })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Открыть сохранённые отчёты" }));
  expect(await screen.findByText("Сохранённые отчёты")).toBeInTheDocument();
  expect(fetcher.mock.calls.every(([, init]) => init?.method === undefined)).toBe(true);
});

it("refreshes readiness after a conflict without retrying the write", async () => {
  let attempted = false;
  const fetcher = vi.fn(async (url: string) => {
    if (url.endsWith("-confirm")) {
      attempted = true;
      return response({ detail: "Данные изменились." }, 409);
    }
    if (url.includes("-readiness?")) return response(attempted
      ? { ...ready, status: "blocked", blocker: "Не завершён регистр входного НДС." } : ready);
    return response({ ...ready, receipts: [] });
  });
  vi.stubGlobal("fetch", fetcher);
  show();
  fireEvent.click(await screen.findByRole("button", { name: "Закрыть квартал" }));
  expect(await screen.findByText("Не завершён регистр входного НДС.")).toBeInTheDocument();
  expect(screen.getByRole("alert")).toHaveTextContent("Данные изменились.");
  await waitFor(() => expect(screen.queryByRole("button", { name: "Закрыть квартал" })).not.toBeInTheDocument());
  expect(fetcher.mock.calls.filter(([url]) => url.endsWith("-confirm"))).toHaveLength(1);
});

it("keeps the original key through missing readback and clears it after exact replay rejects stale data", async () => {
  const attempts: string[] = [];
  const fetcher = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.includes("-readiness?")) return response(attempts.length === 2 ? { ...ready, basis_digest: "b".repeat(64) } : ready);
    if (url.endsWith("-confirm")) {
      attempts.push(String(init?.body));
      if (attempts.length === 1) throw new Error("Connection failed");
      return response({ detail: "Основание изменилось. Повторите проверку квартала." }, 409);
    }
    if (url.includes("-status/")) return response(null, 404);
    return response({ ...ready, receipts: [] });
  });
  vi.stubGlobal("fetch", fetcher);
  show();
  fireEvent.click(await screen.findByRole("button", { name: "Закрыть квартал" }));
  fireEvent.click(await screen.findByRole("button", { name: "Проверить результат закрытия" }));
  expect(await screen.findByRole("button", { name: "Закрыть квартал" })).toBeEnabled();
  expect(attempts).toHaveLength(2);
  expect(attempts[0]).toBe(attempts[1]);
  expect(screen.getByRole("alert")).toHaveTextContent("Основание изменилось.");
});
