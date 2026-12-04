import { ProcurementAdditionalExpenses } from "./procurement-additional-expenses";
import { ProcurementAdditionalExpenseMixedEditor, type MixedDocument } from "./procurement-additional-expense-mixed-editor";
import { render, resetCompany } from "@/test/installation-company";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

vi.mock("@/lib/instance-organization", async () => {
  const fixture = await import("@/test/installation-company");
  return { fetchInstanceOrganization: fixture.fetchTestInstanceOrganization };
});

const base = "/organizations/1/additional-expenses";
const storageKey = 'additional-expense-command:["1","tester"]';
const documentKey = "00000000-0000-4000-8000-000000000545";
const document = {
  invoice_reference: "ТР-545", supplier: "Учебный перевозчик", contract: "Д-1",
  document_date: "2026-09-01", operation_date: "2026-09-01", currency: "BYN",
  amount: "00100.00", explanation: "Доставка",
  receipt_lines: [{ receipt_id: 8, version: 2, line_number: 1 }],
};

function api(confirmedAmount: string, firstRejection?: string, saveState?: (attempt: number) => object) {
  const saved = vi.fn();
  vi.stubGlobal("fetch", vi.fn(async (url: string, options?: RequestInit) => {
    if (url.endsWith("/additional-expense-context")) {
      return Response.json({ organization_id: 1, principal: "tester", can_write: true });
    }
    if (url.endsWith("/additional-expenses?limit=100")) return Response.json([]);
    if (url.endsWith("/receipt-documents")) {
      return Response.json([{ id: 8, posting: { version: 2 }, revisions: [{
        version: 2, document: { invoice_reference: "П-8", items: [{ sku: "A", lot: "B", quantity: "10" }] },
      }] }]);
    }
    if (url === `/api/procurement${base}` && options?.method === "POST") {
      saved(options.body);
      if (firstRejection && saved.mock.calls.length === 1) {
        return Response.json({ detail: firstRejection }, { status: 422 });
      }
      const body = JSON.parse(String(options.body));
      return Response.json({ id: 7, organization_id: 1, key: body.key, version: 1, posted: false,
        revisions: [{ version: 1, actor: "tester", created_at: "2026-09-01", document: { ...body.document, amount: confirmedAmount } }],
        ...saveState?.(saved.mock.calls.length),
      }, { status: 201 });
    }
    throw new Error(`Unexpected request ${url}`);
  }));
  return saved;
}

beforeEach(() => {
  resetCompany(1);
  sessionStorage.clear();
});
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

const mixedDraft: MixedDocument = {
  ...document,
  expense_scope: "itemized_inventory",
  receipt_lines: [],
  registration: { supplier_id: 3, supplier_unp: "190000019", contract_id: 5 },
};

function mockMixedServiceLookup(contracts?: (supplier: number, date: string) => Response | Promise<Response>) {
  const services = [
    { id: 41, code: "SRV-DELIVERY", title: "Доставка товара", version: 1, unit_code: "усл.", unit_title: "Услуга" },
    { id: 42, code: "SRV-STORAGE", title: "Хранение товара", version: 1, unit_code: "усл.", unit_title: "Услуга" },
  ];
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (contracts && url.includes("/supplier-contracts?")) {
      const params = new URL(url, "http://localhost").searchParams;
      return contracts(Number(params.get("supplier_id")), params.get("document_date") ?? "");
    }
    if (url.includes("/supplier-options?")) return Response.json({ items: [
      { id: 3, name: document.supplier, unp: "190000019" },
      { id: 4, name: "Другой перевозчик", unp: "190000020" },
    ] });
    if (url.includes("/supplier-services?")) {
      return Response.json({ items: url.includes("supplier_id=3&") ? services : [] });
    }
    return Response.json({ items: [] });
  }));
}

function contractCatalog(supplier: number, date: string, ids: number[], truncated = false, organization = 1) {
  return Response.json({
    organization_id: organization, supplier_id: supplier, document_date: date, status: "active",
    truncated, next_after_number: truncated ? "Продолжение" : null,
    items: ids.map(id => ({
      id, organization_id: organization, supplier_id: supplier, number: `Д-${id}`, title: `Договор ${id}`, is_active: true,
      signed_on: "2026-01-01", expires_on: null,
    })),
  });
}

it("подставляет единственный договор текущего поставщика и игнорирует запоздалый справочник", async () => {
  let releaseOld!: (value: Response) => void;
  let releaseNew!: (value: Response) => void;
  const oldLookup = new Promise<Response>(resolve => { releaseOld = resolve; });
  const newLookup = new Promise<Response>(resolve => { releaseNew = resolve; });
  const contracts = vi.fn((supplier: number) => supplier === 3 ? oldLookup : newLookup);
  mockMixedServiceLookup(contracts);
  const changed = vi.fn();
  render(<ProcurementAdditionalExpenseMixedEditor org="1" document={mixedDraft} disabled={false} onChange={changed} />);
  await waitFor(() => expect(contracts).toHaveBeenCalledWith(3, mixedDraft.document_date));
  await screen.findByRole("option", { name: /Другой перевозчик/ });
  fireEvent.change(screen.getByTestId("mixed-supplier-select"), { target: { value: "4" } });
  expect(changed.mock.lastCall?.[0]).toMatchObject({ contract: "", registration: { supplier_id: 4 } });
  expect(changed.mock.lastCall?.[0].registration).not.toHaveProperty("contract_id");
  fireEvent.change(screen.getByLabelText(/Наименование услуги или расхода/), { target: { value: "Текст из первичного акта" } });
  fireEvent.change(screen.getByTestId("mixed-line-1-net"), { target: { value: "94.01" } });
  await waitFor(() => expect(contracts).toHaveBeenCalledWith(4, mixedDraft.document_date));
  await act(async () => releaseNew(contractCatalog(4, mixedDraft.document_date, [7])));
  expect(screen.getByTestId("mixed-contract-select")).toHaveValue("7");
  expect(changed.mock.lastCall?.[0]).toMatchObject({
    contract: "Д-7", registration: { supplier_id: 4, contract_id: 7 },
    expense_lines: [{ description: "Текст из первичного акта", net_amount: "94.01" }],
  });
  const calls = changed.mock.calls.length;
  await act(async () => releaseOld(contractCatalog(3, mixedDraft.document_date, [5])));
  expect(screen.getByTestId("mixed-contract-select")).toHaveValue("7");
  expect(changed).toHaveBeenCalledTimes(calls);
});

it("оставляет ручной выбор договора при неоднозначном списке и сохраняет загруженный выбор", async () => {
  mockMixedServiceLookup((supplier, date) => {
    if (date === "2026-09-02") return contractCatalog(supplier, date, [7], true);
    if (date === "2026-09-03") return contractCatalog(supplier, date, []);
    if (date === "2026-09-05") return contractCatalog(supplier, date, [7], false, 2);
    if (date > "2026-09-03") return contractCatalog(supplier, date, [7]);
    return contractCatalog(supplier, date, [5, 7]);
  });
  const changed = vi.fn();
  const show = (date: string, saved = false, disabled = false) => <ProcurementAdditionalExpenseMixedEditor org="1"
    key={date} disabled={disabled} onChange={changed} document={{
      ...mixedDraft, document_date: date, contract: saved ? "Д-5" : "",
      registration: { supplier_id: 3, supplier_unp: "190000019", ...(saved ? { contract_id: 5 } : {}) },
    }} />;
  const view = render(show("2026-09-01"));
  await screen.findByRole("option", { name: "Д-7 · Договор 7" });
  const field = () => screen.getByTestId("mixed-contract-select");
  expect(field()).toHaveValue("");
  expect(changed).not.toHaveBeenCalled();
  fireEvent.change(field(), { target: { value: "7" } });
  expect(changed.mock.lastCall?.[0]).toMatchObject({ contract: "Д-7", registration: { contract_id: 7 } });

  changed.mockClear();
  view.rerender(show("2026-09-02"));
  await screen.findByRole("option", { name: "Д-7 · Договор 7" });
  expect(field()).toHaveValue("");
  view.rerender(show("2026-09-03"));
  await screen.findByRole("option", { name: "На эту дату нет действующих договоров" });
  expect(field()).toHaveValue("");
  view.rerender(show("2026-09-04", true));
  await screen.findByRole("option", { name: "Д-7 · Договор 7" });
  view.rerender(show("2026-09-05"));
  await screen.findByRole("option", { name: "Не удалось загрузить договоры" });
  expect(field()).toHaveValue("");
  view.rerender(show("2026-09-06", false, true));
  await screen.findByRole("option", { name: "Д-7 · Договор 7" });
  expect(field()).toBeDisabled();
  expect(field()).toHaveValue("");
  expect(changed).not.toHaveBeenCalled();
});

it("подставляет имя услуги в акт и сохраняет ручное описание после смены даты или поставщика", async () => {
  mockMixedServiceLookup();
  const changed = vi.fn();
  function DraftEditor() {
    const [draft, setDraft] = useState(mixedDraft);
    return <>
      <button onClick={() => setDraft(current => ({ ...current, operation_date: "2026-09-02" }))}>Сменить дату операции</button>
      <ProcurementAdditionalExpenseMixedEditor org="1" document={draft} disabled={false} onChange={next => {
        changed(next);
        setDraft(next);
      }} />
    </>;
  }
  render(<DraftEditor />);
  await screen.findByRole("option", { name: /SRV-DELIVERY/ });
  const service = () => screen.getByTestId("mixed-line-1-service");
  const description = () => screen.getByLabelText(/Наименование услуги или расхода/);
  fireEvent.change(service(), { target: { value: "41" } });
  expect(description()).toHaveValue("Доставка товара");
  expect(changed.mock.lastCall?.[0].expense_lines[0]).toMatchObject({ description: "Доставка товара", supplier_service_id: 41 });
  expect(changed.mock.lastCall?.[0].expense_lines[0]).not.toHaveProperty("descriptionFromService");
  fireEvent.click(screen.getByRole("button", { name: "Сменить дату операции" }));
  await screen.findByRole("option", { name: /SRV-STORAGE/ });
  fireEvent.change(service(), { target: { value: "42" } });
  expect(description()).toHaveValue("Хранение товара");
  fireEvent.change(service(), { target: { value: "" } });
  expect(description()).toHaveValue("");
  fireEvent.change(service(), { target: { value: "41" } });
  const supplier = () => screen.getByTestId("mixed-supplier-select");
  await screen.findByRole("option", { name: /Другой перевозчик/ });
  fireEvent.change(supplier(), { target: { value: "4" } });
  expect(description()).toHaveValue("");
  fireEvent.change(supplier(), { target: { value: "3" } });
  await screen.findByRole("option", { name: /SRV-DELIVERY/ });
  fireEvent.change(service(), { target: { value: "41" } });
  fireEvent.change(description(), { target: { value: "Доставка согласно заявке № 37" } });
  fireEvent.change(service(), { target: { value: "42" } });
  fireEvent.change(supplier(), { target: { value: "4" } });
  expect(description()).toHaveValue("Доставка согласно заявке № 37");
  expect(changed.mock.lastCall?.[0].expense_lines[0]).not.toHaveProperty("supplier_service_id");
});

it("сохраняет описание открытой редакции акта при смене услуги", async () => {
  mockMixedServiceLookup();
  const saved = {
    ...mixedDraft,
    expense_lines: [{
      description: "Доставка товара", supplier_service_id: 41, supplier_service: { title: "Доставка товара" },
      evidence: "Исходный акт", net_amount: "100.00", input_vat: "0.00",
    }],
  };
  const changed = vi.fn();
  render(<ProcurementAdditionalExpenseMixedEditor org="1" document={saved} disabled={false} onChange={changed} />);
  await screen.findByRole("option", { name: /SRV-STORAGE/ });
  fireEvent.change(screen.getByTestId("mixed-line-1-service"), { target: { value: "42" } });
  expect(screen.getByLabelText(/Наименование услуги или расхода/)).toHaveValue("Доставка товара");
  expect(changed.mock.lastCall?.[0].expense_lines[0]).toMatchObject({
    description: "Доставка товара", supplier_service_id: 42, evidence: "Исходный акт", net_amount: "100.00",
  });
});

async function fillExpense() {
  const fields = [
    ["Номер первичного документа", document.invoice_reference], ["Поставщик услуги", document.supplier],
    ["Договор", document.contract], ["Дата документа", document.document_date],
    ["Дата хозяйственной операции", document.operation_date], ["Валюта документа (код из 3 букв)", document.currency],
    ["Сумма по документу", document.amount], ["Содержание расхода", document.explanation],
  ];
  for (const [label, value] of fields) fireEvent.change(screen.getByLabelText(label), { target: { value } });
  fireEvent.click(await screen.findByRole("checkbox", { name: /Строка 1/ }));
}

it("открывает реестр и сохранённый акт при задержке или отказе загрузки поступлений", async () => {
  const periodAct = { ...document, receipt_lines: [], expense_scope: "period" };
  let failLookup!: (value: Response) => void;
  const firstLookup = new Promise<Response>(resolve => { failLookup = resolve; });
  const lookups = vi.fn().mockReturnValueOnce(firstLookup).mockResolvedValueOnce(Response.json([]));
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.endsWith("/additional-expense-context")) return Response.json({ organization_id: 1, principal: "tester", can_write: true });
    if (url.endsWith("/additional-expenses?limit=100")) return Response.json([{
      id: 71, organization_id: 1, key: documentKey, version: 1, posted: false,
      revisions: [{ version: 1, actor: "tester", document: periodAct }],
    }]);
    if (url.endsWith("/receipt-documents")) return lookups();
    throw new Error(`Unexpected request ${url}`);
  }));

  render(<ProcurementAdditionalExpenses />);
  const open = await screen.findByRole("button", { name: "Открыть № 71" });
  expect(await screen.findByText("Загружаем поступления…")).toBeVisible();
  expect(screen.queryByText(/Проведённых поступлений нет/)).not.toBeInTheDocument();
  await act(async () => failLookup(Response.json({ detail: "Складской реестр временно недоступен" }, { status: 503 })));
  expect(await screen.findByRole("alert")).toHaveTextContent("Складской реестр временно недоступен");

  fireEvent.click(open);
  expect(screen.getByRole("heading", { name: "Документ № 71 · версия 1" })).toBeVisible();
  expect(screen.getByLabelText("Номер первичного документа")).toHaveValue(periodAct.invoice_reference);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(lookups).toHaveBeenCalledTimes(1);

  fireEvent.click(screen.getByRole("button", { name: "Новый документ" }));
  expect(await screen.findByText(/Проведённых поступлений нет/)).toBeVisible();
  expect(lookups).toHaveBeenCalledTimes(2);
});

it("повторяет загрузку после повреждённого ответа и сохраняет введённые реквизиты", async () => {
  let sendMalformed!: (value: Response) => void;
  const firstLookup = new Promise<Response>(resolve => { sendMalformed = resolve; });
  const lookups = vi.fn().mockReturnValueOnce(firstLookup)
    .mockResolvedValueOnce(Response.json([{ id: 8, posting: { version: 2 }, revisions: [{
      version: 2, document: { invoice_reference: "П-8", items: [{ sku: "A", lot: "B", quantity: "10" }] },
    }] }]));
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.endsWith("/additional-expense-context")) return Response.json({ organization_id: 1, principal: "tester", can_write: true });
    if (url.endsWith("/additional-expenses?limit=100")) return Response.json([{
      id: 72, organization_id: 1, key: documentKey, version: 1, posted: false,
      revisions: [{ version: 1, actor: "tester", document }],
    }]);
    if (url.endsWith("/receipt-documents")) return lookups();
    if (url.endsWith("/policies")) return Response.json([]);
    throw new Error(`Unexpected request ${url}`);
  }));

  render(<ProcurementAdditionalExpenses />);
  fireEvent.click(await screen.findByRole("button", { name: "Открыть № 72" }));
  const note = screen.getByLabelText("Содержание расхода");
  fireEvent.change(note, { target: { value: "Уточнил содержание услуги" } });
  await act(async () => sendMalformed(Response.json([{ id: 8, posting: { version: 2 } }])));
  expect(await screen.findByRole("alert")).toHaveTextContent("Некорректный ответ склада");
  expect(lookups).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole("button", { name: "Повторить загрузку поступлений" }));
  expect(await screen.findByRole("checkbox", { name: /Строка 1/ })).toBeChecked();
  expect(note).toHaveValue("Уточнил содержание услуги");
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(lookups).toHaveBeenCalledTimes(2);
});

it("подтверждает первое сохранение по сумме, которую нормализовал сервер", async () => {
  const saved = api("100.00");
  render(<ProcurementAdditionalExpenses />);
  const save = await screen.findByRole("button", { name: "Сохранить черновик" });
  await fillExpense();
  fireEvent.click(save);
  expect(await screen.findByText(/Черновик № 7, версия 1 сохранён/)).toBeInTheDocument();
  expect(saved).toHaveBeenCalledTimes(1);
  expect(sessionStorage.getItem(storageKey)).toBeNull();
});

it("показывает точную строку отклонённого поступления и сохраняет форму для исправления", async () => {
  const detail = "Поступление №8, версия 2, строка 1. Укажите проведённую версию 3.";
  const saved = api("100.00", detail);
  render(<ProcurementAdditionalExpenses />);
  const save = await screen.findByRole("button", { name: "Сохранить черновик" });
  await fillExpense();
  fireEvent.click(save);

  expect(await screen.findByRole("alert")).toHaveTextContent(detail);
  expect(screen.getByLabelText("Сумма по документу")).toHaveValue(document.amount);
  expect(screen.getByRole("checkbox", { name: /Строка 1/ })).toBeChecked();
  expect(save).toBeEnabled();
  expect(saved).toHaveBeenCalledTimes(1);
  expect(sessionStorage.getItem(storageKey)).toBeNull();
});

it.each([
  ["100.0", true],
  ["100.01", false],
])("проверяет сохранённое тело при повторе, ответ %s", async (confirmedAmount, matches) => {
  const saved = api(confirmedAmount);
  const body = JSON.stringify({ key: documentKey, document });
  const journal = JSON.stringify({ path: base, method: "POST", body, principal: "tester" });
  sessionStorage.setItem(storageKey, journal);
  render(<ProcurementAdditionalExpenses />);
  fireEvent.click(await screen.findByRole("button", { name: "Повторить тот же запрос" }));
  if (matches) {
    expect(await screen.findByText(/Черновик № 7, версия 1 сохранён/)).toBeInTheDocument();
    expect(sessionStorage.getItem(storageKey)).toBeNull();
  } else {
    expect(await screen.findByRole("alert")).toHaveTextContent("Ответ сохранения не подтверждён.");
    expect(sessionStorage.getItem(storageKey)).toBe(journal);
  }
  expect(saved).toHaveBeenCalledExactlyOnceWith(body);
});

it.each([
  { state: "queued", reason: null, label: "в очереди на проведение", preview: false },
  { state: "waiting", reason: "Ожидается курс НБРБ на 10.09.2026.", label: "Ожидается курс НБРБ на 10.09.2026.", preview: false },
  { state: "waiting", reason: null, label: "ожидает данных", preview: false },
  { state: "held", reason: "Не задан счёт расчётов.", label: "К исправлению. Не задан счёт расчётов.", preview: true },
  { state: "held", reason: null, label: "проведение приостановлено", preview: true },
  { state: "posted", reason: null, label: "проведён", preview: false },
] as const)("показывает статус зарегистрированного документа $state", async ({ state, reason, label, preview }) => {
  const posted = state === "posted";
  const row = { id: 7, organization_id: 1, key: documentKey, version: 1, posted,
    posting: posted ? { entry_id: 33, version: 1, digest: "a".repeat(64) } : null,
    automation: { state, reason },
    revisions: [{ version: 1, actor: "tester", created_at: "2026-09-01T00:00:00Z", document }],
  };
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.endsWith("/additional-expense-context")) return Response.json({ organization_id: 1, principal: "tester", can_write: true });
    if (url.endsWith("/additional-expenses?limit=100")) return Response.json([row]);
    if (url.endsWith("/receipt-documents")) return Response.json([]);
    if (url.endsWith("/policies")) return Response.json([]);
    throw new Error(`Unexpected request ${url}`);
  }));
  render(<ProcurementAdditionalExpenses />);
  fireEvent.click(await screen.findByRole("button", { name: "Открыть № 7" }));
  expect(screen.getByText(`ТР-545 · Учебный перевозчик · 00100.00 BYN · версия 1 · ${label}`)).toBeInTheDocument();
  if (posted) {
    expect(screen.queryByText(`Статус: ${label}`)).not.toBeInTheDocument();
    expect(screen.getByText("Документ проведён · операция № 33. Исправления оформляются отдельной операцией.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Показать проводки" })).toBeInTheDocument();
  } else {
    expect(screen.getByText(`Статус: ${label}`)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Сохранить документ" })).toBeInTheDocument();
    expect(screen.queryByText(/Документ проведён/)).not.toBeInTheDocument();
  }
  expect(screen.queryByRole("heading", { name: "Распределение дополнительных расходов" }) !== null).toBe(preview);
});

it.each([
  { name: "импортированный расход периода", scope: "period", imported: true, receipts: true, readonly: true, period: true },
  { name: "расход периода без складского поступления", scope: "period", imported: false, receipts: false, readonly: true, period: true },
  { name: "импортированный складской расход", scope: "itemized_inventory", imported: true, receipts: true, readonly: true, period: false },
  { name: "складской расход без происхождения 1С", scope: "itemized_inventory", imported: false, receipts: true, readonly: false, period: false },
  { name: "старый складской черновик", scope: null, imported: false, receipts: true, readonly: false, period: false },
] as const)("показывает $name в существующей форме", async ({ scope, imported, receipts, readonly, period }) => {
  const row = { id: 7, organization_id: 1, key: documentKey, version: 1, posted: false, posting: null,
    ...(scope ? { automation: { state: "held", reason: "Нет счёта расчётов." } } : {}),
    revisions: [{ version: 1, actor: "tester", created_at: "2026-09-01T00:00:00Z", document: {
      ...document, receipt_lines: period ? [] : document.receipt_lines,
      ...(scope ? { expense_scope: scope } : {}), ...(imported ? { onec_origin: { document_id: "1C-7" } } : {}),
    } }],
  };
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.endsWith("/additional-expense-context")) return Response.json({ organization_id: 1, principal: "tester", can_write: true });
    if (url.endsWith("/additional-expenses?limit=100")) return Response.json([row]);
    if (url.endsWith("/receipt-documents")) return Response.json(receipts ? [{ id: 8, posting: { version: 2 }, revisions: [{
      version: 2, document: { invoice_reference: "П-8", items: [{ sku: "A", lot: "B", quantity: "10" }] },
    }] }] : []);
    if (url.endsWith("/policies")) return Response.json([]);
    throw new Error(`Unexpected request ${url}`);
  }));
  render(<ProcurementAdditionalExpenses />);
  fireEvent.click(await screen.findByRole("button", { name: "Открыть № 7" }));
  if (readonly) expect(screen.getByLabelText("Сумма по документу")).toBeDisabled();
  else expect(screen.getByLabelText("Сумма по документу")).not.toBeDisabled();
  if (imported) expect(screen.getByText("Документ из 1С доступен для просмотра. Исправления оформляются отдельным документом.")).toBeInTheDocument();
  else expect(screen.queryByText("Документ из 1С доступен для просмотра. Исправления оформляются отдельным документом.")).not.toBeInTheDocument();
  if (period) {
    expect(screen.getByText("Реквизиты документа")).toBeInTheDocument();
    expect(screen.getByText("Расход периода не связан со складским поступлением.")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "П-8 · версия 2" })).not.toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: /Строка 1/ })).not.toBeInTheDocument();
    expect(screen.queryByText("Проведённых поступлений нет. Сначала проведите исходную накладную.")).not.toBeInTheDocument();
  } else {
    expect(screen.getByText("Реквизиты и строки поступлений")).toBeInTheDocument();
    expect(await screen.findByRole("link", { name: "П-8 · версия 2" })).toBeInTheDocument();
    if (readonly) expect(screen.getByRole("checkbox", { name: /Строка 1/ })).toBeDisabled();
    else expect(screen.getByRole("checkbox", { name: /Строка 1/ })).not.toBeDisabled();
  }
  expect(screen.queryByRole("button", { name: /Сохранить (документ|черновик)/ }) !== null).toBe(!readonly);
  expect(screen.queryByRole("heading", { name: "Распределение дополнительных расходов" }) !== null)
    .toBe(!readonly && scope !== "itemized_inventory");
});

it.each([
  { recognizeOn: undefined, postingDate: "2026-09-12", policyId: 2 },
  { recognizeOn: "2026-10-03", postingDate: "2026-10-03", policyId: 3 },
])("рассчитывает сохранённый валютный акт на дату $postingDate по курсу на дату услуги", async ({
  recognizeOn, postingDate, policyId,
}) => {
  const stored = { ...document, currency: "USD", operation_date: "2026-09-10", document_date: "2026-09-12",
    ...(recognizeOn ? { late_recognition: { kind: "new_information", received_on: recognizeOn,
      recognize_on: recognizeOn, reason: "Акт получен после закрытия сентября" } } : {}) };
  const expense = { id: 7, organization_id: 1, key: documentKey, version: 1, posted: false, posting: null,
    revisions: [{ version: 1, actor: "tester", created_at: "2026-10-03", document: stored }] };
  const sendPreview = vi.fn();
  vi.stubGlobal("fetch", vi.fn(async (url: string, options?: RequestInit) => {
    if (url.endsWith("/additional-expense-context")) return Response.json({ organization_id: 1, principal: "tester", can_write: true });
    if (url.endsWith("/additional-expenses?limit=100")) return Response.json([expense]);
    if (url.endsWith("/receipt-documents")) return Response.json([]);
    if (url.endsWith("/policies")) return Response.json(["2026-09-01", "2026-09-12", "2026-10-01"].map((day, index) => ({
      id: index + 1, effective_from: day, reference: `Политика ${index + 1}`,
      late_cost_allocation: { basis: "quantity", rounding: "largest_remainder_cent" },
    })));
    if (url.endsWith("/additional-expenses/7/preview") && options?.method === "POST") {
      sendPreview(JSON.parse(String(options.body)));
      return Response.json({ organization_id: 1, expense_id: 7, source_version: 1, policy_id: policyId,
        basis_digest: "a".repeat(64), posted: false, confirmation_available: false, inventory_method: "specific",
        shares: [{ ...stored.receipt_lines[0], destination: "remaining", quantity: "10", amount_byn: "320.00" }],
      });
    }
    throw new Error(`Unexpected request ${url}`);
  }));

  render(<ProcurementAdditionalExpenses />);
  fireEvent.click(await screen.findByRole("button", { name: "Открыть № 7" }));
  await screen.findByText(/Политика: Политика/);
  expect(screen.getByLabelText("Дата отражения")).toHaveValue(postingDate);
  expect(screen.getByLabelText("Дата курса")).toHaveValue(stored.operation_date);
  for (const [label, value] of [
    ["Включить в стоимость, BYN", "320.00"], ["Исключено из стоимости, BYN", "0.00"], ["Курс USD", "3.2"],
    ["Источник курса", "Учебный курс на 10 сентября"], ["Основание включения и исключения", "По акту поставщика"],
  ]) fireEvent.change(screen.getByLabelText(label), { target: { value } });
  fireEvent.click(screen.getByRole("button", { name: "Рассчитать распределение" }));
  expect(await screen.findByText("320.00")).toBeInTheDocument();
  expect(sendPreview.mock.calls).toEqual([[expect.objectContaining({
    expected_version: 1, posting_date: postingDate, policy_id: policyId,
    conversion: expect.objectContaining({ currency: "USD", rate_date: stored.operation_date }),
  })]]);
});

it.each([false, true])("сохраняет построчный акт с карточкой услуги (изменение ответа: %s)", async (changedLine) => {
  const allocation = { basis: "manual", targets: [{ ...document.receipt_lines[0], amount: "100.00" }] };
  const line = { line_number: 1, description: "Доставка", evidence: "Строка акта", net_amount: "100.00", input_vat: "0.00",
    supplier_service_id: 11, inventory_allocation: allocation };
  const snapshot = { id: 11, code: "Д-11", title: "Доставка", version: 2, unit_id: 10, unit_code: "796", unit_title: "шт." };
  const stored = { ...document, amount: "100.00", expense_scope: "itemized_inventory",
    registration: { supplier_id: 5, supplier_unp: "190000001", contract_id: 6 }, expense_lines: [{ ...line, supplier_service: snapshot }] };
  const expense = { id: 7, organization_id: 1, key: documentKey, version: 1, posted: false, posting: null,
    automation: { state: "held", reason: "Не задан счёт расчётов." },
    revisions: [{ version: 1, actor: "tester", created_at: "2026-09-01", document: stored }] };
  const sent = vi.fn();
  vi.stubGlobal("fetch", vi.fn(async (url: string, options?: RequestInit) => {
    if (url.endsWith("/additional-expense-context")) return Response.json({ organization_id: 1, principal: "tester", can_write: true });
    if (url.endsWith("/additional-expenses?limit=100")) return Response.json([expense]);
    if (url.endsWith("/receipt-documents") || url.endsWith("/policies")) return Response.json([]);
    if (url.endsWith("/additional-expenses/7") && options?.method === "PUT") {
      const body = JSON.parse(String(options.body));
      sent(body);
      if (body.document.expense_lines[0].supplier_service) return Response.json({}, { status: 422 });
      return Response.json({ ...expense, version: 2, revisions: [...expense.revisions, {
        version: 2, actor: "tester", created_at: "2026-09-02",
        document: { ...stored, explanation: body.document.explanation, expense_lines: [{
          inventory_allocation: allocation, supplier_service: snapshot, ...line,
          supplier_service_id: changedLine && sent.mock.calls.length === 1 ? 12 : 11,
        }] },
      }] });
    }
    throw new Error(`Unexpected request ${url}`);
  }));
  const view = render(<ProcurementAdditionalExpenses />);
  fireEvent.click(await screen.findByRole("button", { name: "Открыть № 7" }));
  fireEvent.change(screen.getByLabelText("Содержание расхода"), { target: { value: "Доставка по акту" } });
  fireEvent.click(screen.getByRole("button", { name: "Сохранить документ" }));
  if (changedLine) {
    expect(await screen.findByRole("alert")).toHaveTextContent("Ответ сохранения не подтверждён.");
    expect(sessionStorage.getItem(storageKey)).not.toBeNull();
    view.unmount();
    render(<ProcurementAdditionalExpenses />);
    fireEvent.click(await screen.findByRole("button", { name: "Повторить тот же запрос" }));
  }
  expect(await screen.findByRole("heading", { name: "Документ № 7 · версия 2" })).toBeInTheDocument();
  expect(sessionStorage.getItem(storageKey)).toBeNull();
  const expectedBody = { expected_version: 1, document: { ...stored, explanation: "Доставка по акту", expense_lines: [line] } };
  expect(sent.mock.calls).toEqual(changedLine ? [[expectedBody], [expectedBody]] : [[expectedBody]]);
});

const queuedExpense = {
  id: 7, organization_id: 1, key: documentKey, version: 1, posted: false, posting: null,
  automation: { state: "queued", reason: null },
  revisions: [{ version: 1, actor: "tester", created_at: "2026-09-01", document: {
    ...document, expense_scope: "period", receipt_lines: [], onec_origin: { document_id: "1C-7" },
  } }],
};
const postedExpense = {
  ...queuedExpense, posted: true, posting: { entry_id: 33, version: 1, digest: "a".repeat(64) },
  automation: { state: "posted", reason: null },
};

it.each(["found", "available on second read", "other user"])(
  "после перезагрузки сверяет ожидающее создание с правом чтения (%s)", async scenario => {
    const journal = JSON.stringify({ path: base, method: "POST",
      body: JSON.stringify({ key: documentKey, document }), principal: "tester" });
    sessionStorage.setItem(storageKey, journal);
    const lookups = vi.fn();
    const writes = vi.fn();
    vi.stubGlobal("fetch", vi.fn(async (url: string, options?: RequestInit) => {
      if (options?.method && options.method !== "GET") { writes(url); throw new Error("Unexpected write"); }
      if (url.endsWith("/additional-expense-context")) {
        return Response.json({ organization_id: 1, principal: scenario === "other user" ? "other" : "tester", can_write: false });
      }
      if (url.endsWith("/additional-expenses?limit=100") || url.endsWith("/receipt-documents")) return Response.json([]);
      if (url === `/api/procurement${base}/by-key?key=${documentKey}`) {
        lookups(new Headers(options?.headers).get("X-Expected-Principal"));
        if (scenario === "available on second read" && lookups.mock.calls.length === 1) return Response.json({}, { status: 404 });
        return Response.json({ ...postedExpense, key: documentKey, revisions: [{
          ...postedExpense.revisions[0], document: { ...document, amount: "100.00" },
        }] });
      }
      throw new Error(`Unexpected request ${url}`);
    }));

    render(<ProcurementAdditionalExpenses />);
    if (scenario === "other user") {
      await screen.findByRole("heading", { name: "Новый расход" });
      expect(lookups).not.toHaveBeenCalled();
      expect(screen.getByLabelText("Номер первичного документа")).toHaveValue("");
      expect(sessionStorage.getItem(storageKey)).toBe(journal);
    } else {
      if (scenario === "available on second read") {
        const check = await screen.findByRole("button", { name: "Проверить сохранение" });
        expect(sessionStorage.getItem(storageKey)).toBe(journal);
        expect(screen.getByLabelText("Номер первичного документа")).toHaveValue(document.invoice_reference);
        fireEvent.click(check);
      }
      expect(await screen.findByText(/Документ проведён · операция № 33/)).toBeVisible();
      expect(screen.getByRole("heading", { name: "Документ № 7 · версия 1" })).toBeVisible();
      expect(screen.queryByRole("button", { name: /Повторить тот же запрос|Проверить сохранение/ })).not.toBeInTheDocument();
      expect(sessionStorage.getItem(storageKey)).toBeNull();
      expect(lookups.mock.calls).toEqual(scenario === "found" ? [["tester"]] : [["tester"], ["tester"]]);
    }
    expect(writes).not.toHaveBeenCalled();
  },
);

it.each(["current", "older", "different history"])(
  "после перезагрузки сверяет свою правку по актуальному документу (%s)", async scenario => {
    const savedInput = { ...document, explanation: "Моя сохранённая правка" };
    const journal = JSON.stringify({ path: `${base}/7`, method: "PUT",
      body: JSON.stringify({ expected_version: 1, document: savedInput }), principal: "tester" });
    sessionStorage.setItem(storageKey, journal);
    const revisions = [
      { version: 1, actor: "tester", created_at: "2026-09-01", document },
      { version: 2, actor: "tester", created_at: "2026-09-02", document: savedInput },
      { version: 3, actor: "colleague", created_at: "2026-09-03", document: { ...document, explanation: "Правка коллеги" } },
      { version: 4, actor: "colleague", created_at: "2026-09-04", document: { ...document, explanation: "Текущая редакция" } },
    ];
    const existing = { ...queuedExpense, version: 3, revisions: revisions.slice(0, 3) };
    const current = scenario === "older" ? { ...existing, version: 2, revisions: revisions.slice(0, 2) }
      : { ...existing, version: 4, revisions: scenario === "different history"
        ? revisions.map(row => row.version === 3 ? { ...row, actor: "other" } : row) : revisions };
    const read = vi.fn();
    const writes = vi.fn();
    vi.stubGlobal("fetch", vi.fn(async (url: string, options?: RequestInit) => {
      if (options?.method && options.method !== "GET") { writes(url); throw new Error("Unexpected write"); }
      if (url.endsWith("/additional-expense-context")) return Response.json({ organization_id: 1, principal: "tester", can_write: true });
      if (url.endsWith("/additional-expenses?limit=100")) return Response.json([existing]);
      if (url.endsWith("/receipt-documents") || url.endsWith("/policies") || url.includes("/statuses?")) return Response.json([]);
      if (url.endsWith(`${base}/7`)) {
        read(new Headers(options?.headers).get("X-Expected-Principal"));
        return Response.json(current);
      }
      throw new Error(`Unexpected request ${url}`);
    }));
    render(<ProcurementAdditionalExpenses />);
    if (scenario === "current") {
      expect(await screen.findByText(/Ваша правка сохранена в версии 2\. Открыта актуальная версия 4/)).toBeVisible();
      expect(screen.getByRole("heading", { name: "Документ № 7 · версия 4" })).toBeVisible();
      expect(screen.getByLabelText("Содержание расхода")).toHaveValue("Текущая редакция");
      expect(sessionStorage.getItem(storageKey)).toBeNull();
    } else {
      expect(await screen.findByRole("button", { name: "Повторить тот же запрос" })).toBeEnabled();
      expect(screen.getByRole("heading", { name: "Документ № 7 · версия 3" })).toBeVisible();
      expect(screen.getByLabelText("Содержание расхода")).toHaveValue("Моя сохранённая правка");
      expect(sessionStorage.getItem(storageKey)).toBe(journal);
    }
    expect(read).toHaveBeenCalledExactlyOnceWith("tester");
    expect(writes).not.toHaveBeenCalled();
  },
);

it.each(["old version", "other document", "missing posting", "other posting"] as const)(
  "повтор чтения после перезагрузки сохраняет уже известный результат (%s)", async scenario => {
    const journal = JSON.stringify({ path: base, method: "POST",
      body: JSON.stringify({ key: documentKey, document }), principal: "tester" });
    sessionStorage.setItem(storageKey, journal);
    const revisions = [1, 2, 3].map(version => ({ ...postedExpense.revisions[0], version, document }));
    const known = { ...postedExpense, key: documentKey, version: 3, revisions,
      posting: { ...postedExpense.posting, version: 3 } };
    const options = {
      "old version": { version: 2, revisions: revisions.slice(0, 2), posting: { ...known.posting, version: 2 } },
      "other document": { id: 77 },
      "missing posting": { posted: false, posting: null, automation: undefined },
      "other posting": { posting: { ...known.posting, entry_id: 77 } },
    };
    const lookup = vi.fn()
      .mockResolvedValueOnce(Response.json({}, { status: 503 }))
      .mockResolvedValueOnce(Response.json({ ...known, ...options[scenario] }));
    const writes = vi.fn();
    vi.stubGlobal("fetch", vi.fn(async (url: string, request?: RequestInit) => {
      if (request?.method && request.method !== "GET") { writes(url); throw new Error("Unexpected write"); }
      if (url.endsWith("/additional-expense-context")) return Response.json({ organization_id: 1, principal: "tester", can_write: false });
      if (url.endsWith("/additional-expenses?limit=100")) return Response.json([known]);
      if (url.endsWith("/receipt-documents")) return Response.json([]);
      if (url.includes("/by-key?")) return lookup();
      throw new Error(`Unexpected request ${url}`);
    }));

    render(<ProcurementAdditionalExpenses />);
    fireEvent.click(await screen.findByRole("button", { name: "Проверить сохранение" }));
    expect(await screen.findByRole("button", { name: "Проверить сохранение" })).toBeEnabled();
    expect(screen.getByText(/версия 3 · проведён/)).toBeVisible();
    expect(sessionStorage.getItem(storageKey)).toBe(journal);
    expect(lookup).toHaveBeenCalledTimes(2);
    expect(writes).not.toHaveBeenCalled();
  },
);

it("после ухода со страницы поздний ответ не очищает сохранённую команду", async () => {
  const journal = JSON.stringify({ path: base, method: "POST",
    body: JSON.stringify({ key: documentKey, document }), principal: "tester" });
  sessionStorage.setItem(storageKey, journal);
  let respond!: (response: Response) => void;
  const response = new Promise<Response>(resolve => { respond = resolve; });
  const lookup = vi.fn(() => response);
  vi.stubGlobal("fetch", vi.fn(async (url: string, options?: RequestInit) => {
    if (url.endsWith("/additional-expense-context")) return Response.json({ organization_id: 1, principal: "tester", can_write: true });
    if (url.endsWith("/additional-expenses?limit=100")) return Response.json([]);
    if (url.includes("/by-key?") && !options?.method) return lookup();
    throw new Error(`Unexpected request ${url}`);
  }));

  const view = render(<ProcurementAdditionalExpenses />);
  expect(await screen.findByText("Проверяем сохранение документа…")).toBeVisible();
  expect(lookup).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole("button", { name: "Повторить тот же запрос" })).not.toBeInTheDocument();
  view.unmount();
  await act(async () => respond(Response.json({ ...postedExpense, key: documentKey,
    revisions: [{ ...postedExpense.revisions[0], document }] })));
  expect(sessionStorage.getItem(storageKey)).toBe(journal);
});

it.each(["transport", "proxy", "truncated", "missing", "actor", "extra data"])(
  "проверяет потерянный POST одним чтением точного акта (%s)", async scenario => {
    const saved = api("100.00");
    const normalFetch = fetch;
    const reads: string[] = [];
    let committed: { key: string; revisions: { actor: string; document: typeof document }[] };
    vi.stubGlobal("fetch", vi.fn(async (url: string, options?: RequestInit) => {
      if (url.includes("/by-key?")) {
        const key = new URL(url, "https://fixture.test").searchParams.get("key");
        reads.push(String(key));
        if (scenario === "missing") return Response.json({ detail: "Not found" }, { status: 404 });
        const original = committed.revisions[0];
        return Response.json({ ...committed, revisions: [{
          ...original, actor: scenario === "actor" ? "other-user" : original.actor,
          document: scenario === "extra data" ? { ...original.document, registration: { supplier_id: 99 } } : original.document,
        }] });
      }
      const result = await normalFetch(url, options);
      if (options?.method !== "POST") return result;
      committed = await result.json();
      if (scenario === "proxy") return Response.json({}, { status: 502 });
      if (scenario === "truncated") return new Response("{", { status: 201 });
      throw new Error("Ответ соединения потерян");
    }));
    render(<ProcurementAdditionalExpenses />);
    await screen.findByRole("heading", { name: "Новый расход" });
    await fillExpense();
    fireEvent.click(screen.getByRole("button", { name: "Сохранить черновик" }));
    if (["missing", "actor", "extra data"].includes(scenario)) {
      expect(await screen.findByRole("alert")).toHaveTextContent("Ответ соединения потерян");
      expect(screen.getByRole("button", { name: "Повторить тот же запрос" })).toBeEnabled();
      expect(JSON.parse(sessionStorage.getItem(storageKey) ?? "null").body).toBe(saved.mock.calls[0][0]);
    } else {
      expect(await screen.findByRole("heading", { name: "Документ № 7 · версия 1" })).toBeVisible();
      expect(screen.queryByRole("button", { name: "Повторить тот же запрос" })).not.toBeInTheDocument();
      expect(sessionStorage.getItem(storageKey)).toBeNull();
    }
    expect(saved).toHaveBeenCalledTimes(1);
    expect(reads).toEqual([JSON.parse(String(saved.mock.calls[0][0])).key]);
  },
);

it.each([false, true])("после потерянного PUT сверяет редакцию (сессия сменилась: %s)", async sessionChanged => {
  const original = { ...queuedExpense, revisions: [{ ...queuedExpense.revisions[0], document }] };
  const requests: string[] = [];
  let current: unknown;
  vi.stubGlobal("fetch", vi.fn(async (url: string, options?: RequestInit) => {
    if (url.endsWith("/additional-expense-context")) return Response.json({ organization_id: 1, principal: "tester", can_write: true });
    if (url.endsWith("/additional-expenses?limit=100")) return Response.json([original]);
    if (url.endsWith("/receipt-documents")) return Response.json([]);
    if (url.endsWith(`${base}/7`) && options?.method === "PUT") {
      requests.push("PUT");
      const input = JSON.parse(String(options.body));
      current = { ...postedExpense, version: 2, posting: { ...postedExpense.posting, version: 2 },
        revisions: [...original.revisions, { ...original.revisions[0], version: 2, document: input.document }] };
      throw new Error("Ответ соединения потерян");
    }
    if (url.endsWith(`${base}/7`)) {
      requests.push("GET");
      expect(new Headers(options?.headers).get("X-Expected-Principal")).toBe("tester");
      return sessionChanged
        ? Response.json({ detail: "Current principal differs from the saved command" }, { status: 409 })
        : Response.json(current);
    }
    throw new Error(`Unexpected request ${url}`);
  }));
  render(<ProcurementAdditionalExpenses />);
  fireEvent.click(await screen.findByRole("button", { name: "Открыть № 7" }));
  fireEvent.change(screen.getByLabelText("Содержание расхода"), { target: { value: "Сохранено без ответа" } });
  fireEvent.click(screen.getByRole("button", { name: "Сохранить документ" }));
  if (sessionChanged) {
    expect(await screen.findByRole("alert")).toHaveTextContent("Ответ соединения потерян");
    expect(screen.getByRole("heading", { name: "Документ № 7 · версия 1" })).toBeVisible();
    expect(screen.queryByText(/Документ проведён · операция № 33/)).not.toBeInTheDocument();
    expect(JSON.parse(sessionStorage.getItem(storageKey) ?? "null")?.principal).toBe("tester");
  } else {
    expect(await screen.findByText(/Документ проведён · операция № 33/)).toBeVisible();
    expect(screen.getByRole("heading", { name: "Документ № 7 · версия 2" })).toBeVisible();
    expect(sessionStorage.getItem(storageKey)).toBeNull();
  }
  expect(screen.getByLabelText("Содержание расхода")).toHaveValue("Сохранено без ответа");
  expect(requests).toEqual(["PUT", "GET"]);
});

it.each([
  { posted: true, posting: null },
  { posted: true, posting: { ...postedExpense.posting, version: 2 } },
  { posted: false, posting: postedExpense.posting },
])("не принимает противоречивый ответ сохранения %# и сверяет точный повтор", async firstState => {
  const saved = api("100.00", undefined, attempt => attempt === 1 ? firstState : {
    posted: true, posting: postedExpense.posting,
  });
  render(<ProcurementAdditionalExpenses />);
  await screen.findByRole("heading", { name: "Новый расход" });
  await fillExpense();
  fireEvent.click(screen.getByRole("button", { name: "Сохранить черновик" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Ответ сохранения не подтверждён.");
  const journal = JSON.parse(sessionStorage.getItem(storageKey) ?? "null");
  expect(journal.body).toBe(saved.mock.calls[0][0]);
  expect(screen.queryByRole("button", { name: "Показать проводки" })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Повторить тот же запрос" }));
  expect(await screen.findByText(/Документ проведён · операция № 33/)).toBeVisible();
  expect(saved.mock.calls).toEqual([[journal.body], [journal.body]]);
  expect(sessionStorage.getItem(storageKey)).toBeNull();
});

it("после ручного проведения в той же форме заменяет уведомление о черновике подтверждённым статусом", async () => {
  const saved = api("100.00");
  const procurementFetch = fetch;
  const operations: string[] = [];
  const basisDigest = "b".repeat(64);
  const digest = postedExpense.posting.digest;
  vi.stubGlobal("fetch", vi.fn(async (url: string, options?: RequestInit) => {
    if (url.endsWith("/policies")) return Response.json([{
      id: 2, reference: "Учебная политика", effective_from: "2026-09-01", normative_verified: true,
      late_cost_allocation: { basis: "quantity", rounding: "largest_remainder_cent" },
    }]);
    if (url === "/api/accounting/organizations/1/accounts") return Response.json([{
      code: "60", title: "Поставщики", valid_from: "2026-01-01", category: "liability",
      cash: false, quantity_tracking: false, required_dimensions: [],
    }]);
    if (url.endsWith("/7/preview")) return Response.json({
      organization_id: 1, expense_id: 7, source_version: 1, policy_id: 2, basis_digest: basisDigest,
      posted: false, confirmation_available: false, inventory_method: "specific", normative_verified: true,
      shares: [{ receipt_id: 8, version: 2, line_number: 1, destination: "remaining", quantity: "10.000000", amount_byn: "100.00" }],
    });
    if (url.endsWith("/7/posting-preview")) return Response.json({
      organization_id: 1, expense_id: 7, posted: false, principal: "tester", digest, basis_digest: basisDigest,
      posting: { source: "procurement:additional-expense:7", source_version: 1, lines: [
        { account: "41", side: "debit", amount: "100.00", dimensions: {} },
        { account: "60", side: "credit", amount: "100.00", dimensions: {} },
      ] },
    });
    if (url.endsWith("/7/confirm")) {
      operations.push(options?.method ?? "GET");
      const command = JSON.parse(String(options?.body));
      return Response.json({ organization_id: 1, expense_id: 7, source_version: 1, entry_id: 33,
        request_key: command.request_key, digest, basis_digest: basisDigest, posted: true });
    }
    if (url.endsWith(`${base}/7`)) {
      operations.push(options?.method ?? "GET");
      const command = JSON.parse(String(saved.mock.calls[0][0]));
      return Response.json({ id: 7, organization_id: 1, key: command.key, version: 1, posted: true,
        posting: postedExpense.posting, revisions: [{ version: 1, actor: "tester", created_at: "2026-09-01",
          document: { ...command.document, amount: "100.00" } }] });
    }
    return procurementFetch(url, options);
  }));
  render(<ProcurementAdditionalExpenses />);
  await screen.findByRole("heading", { name: "Новый расход" });
  await fillExpense();
  fireEvent.click(screen.getByRole("button", { name: "Сохранить черновик" }));
  await screen.findByText(/Черновик № 7, версия 1 сохранён/);
  await screen.findByText(/Политика: Учебная политика/);
  fireEvent.change(screen.getByLabelText("Включить в стоимость, BYN"), { target: { value: "100.00" } });
  fireEvent.change(screen.getByLabelText("Исключено из стоимости, BYN"), { target: { value: "0.00" } });
  fireEvent.change(screen.getByLabelText("Основание включения и исключения"), { target: { value: "Учебное основание расчёта" } });
  fireEvent.click(screen.getByRole("button", { name: "Рассчитать распределение" }));
  await screen.findByRole("option", { name: "60 · Поставщики" });
  fireEvent.change(screen.getByLabelText("Счёт расчётов с поставщиком"), { target: { value: "60" } });
  fireEvent.click(screen.getByRole("button", { name: "Подготовить проводки" }));
  fireEvent.click(await screen.findByRole("button", { name: "Подтвердить проводки" }));
  expect(await screen.findByText(/Документ проведён · операция № 33/)).toBeVisible();
  expect(screen.queryByText(/Черновик № 7/)).not.toBeInTheDocument();
  expect(operations).toEqual(["POST", "GET"]);
});

it("не пропускает акт на следующей странице после восстановления запроса к старому акту", async () => {
  const revision = { ...queuedExpense.revisions[0], document };
  const register = Array.from({ length: 102 }, (_, index) => ({
    id: 108 - index, organization_id: 1, key: String(108 - index), version: 1, posted: false,
    revisions: [revision],
  }));
  const attempted = { ...document, explanation: "Правка старого акта" };
  const command = {
    path: `${base}/7`, method: "PUT", principal: "tester",
    body: JSON.stringify({ expected_version: 1, document: attempted }),
  };
  sessionStorage.setItem(storageKey, JSON.stringify(command));
  const saved = { ...register[101], version: 2, revisions: [revision, { ...revision, version: 2, document: attempted }] };
  vi.stubGlobal("fetch", vi.fn(async (url: string, options?: RequestInit) => {
    if (url.endsWith("/additional-expense-context")) return Response.json({ organization_id: 1, principal: "tester", can_write: true });
    if (url.endsWith("/receipt-documents") || url.endsWith("/policies")) return Response.json([]);
    if (url === `/api/procurement${command.path}` && options?.method === "PUT") return Response.json(saved);
    if (url.startsWith(`/api/procurement${base}?`)) {
      const offset = Number(new URLSearchParams(url.split("?")[1]).get("offset"));
      return Response.json(register.slice(offset, offset + 100));
    }
    throw new Error(`Unexpected request ${url}`);
  }));
  render(<ProcurementAdditionalExpenses />);
  fireEvent.click(await screen.findByRole("button", { name: "Повторить тот же запрос" }));
  expect(await screen.findByRole("heading", { name: "Документ № 7 · версия 2" })).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Показать ещё" }));

  expect(await screen.findByRole("button", { name: "Открыть № 8" })).toBeVisible();
  expect(screen.getAllByRole("button", { name: "Открыть № 7" })).toHaveLength(1);
  expect(screen.getByText(/версия 2 · черновик/)).toBeVisible();
  expect(screen.queryByRole("button", { name: "Показать ещё" })).not.toBeInTheDocument();
});

it.each([false, true])("при повторе отделяет подтверждённую версию от свежей редакции (проведён: %s)", async posted => {
  const revision = { ...queuedExpense.revisions[0], document };
  const original = { ...queuedExpense, revisions: [revision] };
  const attempted = { ...document, explanation: "Доставка по акту" };
  const later = { ...attempted, explanation: "Уточнение коллеги" };
  const current = {
    ...original, version: 3, posted,
    posting: posted ? { ...postedExpense.posting, version: 3 } : null,
    automation: posted ? postedExpense.automation : original.automation,
    revisions: [revision, { ...revision, version: 2, document: attempted },
      { ...revision, version: 3, actor: "colleague", document: later }],
  };
  const requests: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, options?: RequestInit) => {
    if (url.endsWith("/additional-expense-context")) return Response.json({ organization_id: 1, principal: "tester", can_write: true });
    if (url.endsWith("/additional-expenses?limit=100")) return Response.json([original]);
    if (url.endsWith("/receipt-documents") || url.endsWith("/policies")) return Response.json([]);
    if (url === `/api/procurement${base}/7` && options?.method === "PUT") {
      requests.push(String(options.body));
      if (requests.length === 1) throw new Error("Ответ потерян");
      return Response.json(current);
    }
    throw new Error(`Unexpected request ${url}`);
  }));

  const view = render(<ProcurementAdditionalExpenses />);
  fireEvent.click(await screen.findByRole("button", { name: "Открыть № 7" }));
  fireEvent.change(screen.getByLabelText("Содержание расхода"), { target: { value: attempted.explanation } });
  fireEvent.click(screen.getByRole("button", { name: "Сохранить документ" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Ответ потерян");
  view.unmount();
  render(<ProcurementAdditionalExpenses />);
  fireEvent.click(await screen.findByRole("button", { name: "Повторить тот же запрос" }));

  expect(await screen.findByRole("heading", { name: "Документ № 7 · версия 3" })).toBeVisible();
  expect(screen.getByLabelText("Содержание расхода")).toHaveValue(later.explanation);
  expect(screen.getByText(/Ваша правка сохранена в версии 2/)).toHaveTextContent(
    posted ? "Открыта актуальная версия 3. Текущая версия проведена." : /^Ваша правка сохранена в версии 2\. Открыта актуальная версия 3\.$/,
  );
  expect(sessionStorage.getItem(storageKey)).toBeNull();
  expect(requests).toEqual([requests[0], requests[0]]);
});

it.each(["exact", "manual", "first save", "other key", "other version", "unrelated conflict"])(
  "сверяет проведённый акт после потери ответа на правку (%s)", async proof => {
    const revision = { ...queuedExpense.revisions[0], document };
    const original = { ...queuedExpense, revisions: [revision],
      ...(proof === "manual" ? { automation: undefined } : {}) };
    const current = {
      ...postedExpense, revisions: original.revisions,
      ...(proof === "other key" ? { key: "different-source" } : {}),
      ...(proof === "other version" ? { version: 2 } : {}),
      ...(proof === "manual" ? { automation: undefined } : {}),
    };
    const sent = vi.fn();
    const readExact = vi.fn();
    const fetched = vi.fn(async (url: string, options?: RequestInit) => {
      if (url.endsWith("/additional-expense-context")) return Response.json({ organization_id: 1, principal: "tester", can_write: true });
      if (url.endsWith("/additional-expenses?limit=100")) return Response.json([original]);
      if (url.endsWith("/receipt-documents") || url.endsWith("/policies")) return Response.json([]);
      if (url === `/api/procurement${base}/7` && options?.method === "PUT") {
        sent(options.body);
        if (sent.mock.calls.length === 1 && proof !== "first save") throw new Error("Network disconnected");
        const detail = proof === "unrelated conflict" ? "Current principal differs from the saved command"
          : "Posted additional expense requires a separate correction workflow";
        return Response.json({ detail }, { status: 409 });
      }
      if (url === `/api/procurement${base}/7` && !options?.method) {
        readExact();
        return Response.json(current);
      }
      throw new Error(`Unexpected request ${url}`);
    });
    vi.stubGlobal("fetch", fetched);
    const view = render(<ProcurementAdditionalExpenses />);
    fireEvent.click(await screen.findByRole("button", { name: "Открыть № 7" }));
    fireEvent.change(screen.getByLabelText("Содержание расхода"), { target: { value: "Уточнённая доставка" } });
    fireEvent.click(screen.getByRole("button", { name: proof === "manual" ? "Сохранить черновик" : "Сохранить документ" }));
    let pending: string | null = null;
    if (proof !== "first save") {
      expect(await screen.findByRole("alert")).toHaveTextContent("Network disconnected");
      pending = sessionStorage.getItem(storageKey);
      expect(pending).not.toBeNull();
      view.unmount();
      render(<ProcurementAdditionalExpenses />);
      fireEvent.click(await screen.findByRole("button", { name: "Повторить тот же запрос" }));
    }
    if (proof === "exact" || proof === "manual" || proof === "first save") {
      expect(await screen.findByText(/ERP уже провела версию 1/)).toBeInTheDocument();
      expect(screen.getByText(/Содержание расхода — Уточнённая доставка/)).toBeInTheDocument();
      expect(screen.getByLabelText("Содержание расхода")).toHaveValue(document.explanation);
      expect(screen.getByRole("button", { name: "Новый документ" })).toBeEnabled();
      expect(screen.getByRole("button", { name: "Показать проводки" })).toBeEnabled();
      expect(sessionStorage.getItem(storageKey)).toBeNull();
    } else {
      expect(await screen.findByRole("alert")).toHaveTextContent(/Версия документа или пользователь изменились/);
      expect(screen.getByRole("button", { name: "Повторить тот же запрос" })).toBeEnabled();
      expect(sessionStorage.getItem(storageKey)).toBe(pending);
    }
    expect(readExact).toHaveBeenCalledTimes((proof === "first save" ? 0 : 2) + (proof === "unrelated conflict" ? 0 : 1));
    if (proof === "first save") {
      expect(sent).toHaveBeenCalledTimes(1);
      expect(screen.queryByRole("button", { name: "Повторить тот же запрос" })).not.toBeInTheDocument();
    } else {
      expect(sent.mock.calls).toEqual([[JSON.parse(pending!).body], [JSON.parse(pending!).body]]);
    }
  },
);

it.each(["different edit", "other author", "first conflict", "ours in history", "wrong source", "first wrong source",
  "duplicate revision", "changed original", "contradictory status", "unexpected field", "extra receipt metadata", "first changed principal"])(
  "восстанавливает реестр после конфликта редакций (%s)", async scenario => {
    const original = { ...queuedExpense, revisions: [{ ...queuedExpense.revisions[0], document }] };
    const attempted = { ...document, explanation: "Моя правка доставки" };
    const other = { ...document, explanation: "Правка из другой вкладки", contract: "Д-2" };
    const mayRecover = ["different edit", "other author", "first conflict"].includes(scenario);
    const revision2 = { ...original.revisions[0], version: 2, actor: scenario === "other author" ? "colleague" : "tester",
      document: scenario === "unexpected field" ? { ...attempted, external_display_stamp: true }
        : scenario === "extra receipt metadata" ? { ...attempted, receipt_lines: [{ ...attempted.receipt_lines[0], external_display_stamp: true }] }
        : ["other author", "ours in history"].includes(scenario) ? attempted : other };
    const firstConflict = scenario.startsWith("first ");
    const revision3 = { ...revision2, version: 3, document: other };
    const revision1 = scenario === "changed original" ? { ...original.revisions[0], document: attempted } : original.revisions[0];
    const current = { ...original, key: scenario.endsWith("wrong source") ? "wrong" : original.key, version: 3,
      ...(scenario === "contradictory status" ? { automation: { state: "posted", reason: null } } : {}),
      revisions: [revision1, revision2, revision3, ...(scenario === "duplicate revision" ? [revision3] : [])] };
    const edits = vi.fn(), exact = vi.fn();
    vi.stubGlobal("fetch", vi.fn(async (url: string, options?: RequestInit) => {
      if (url.endsWith("/additional-expense-context")) return Response.json({ organization_id: 1, principal: "tester", can_write: true });
      if (url.endsWith("/additional-expenses?limit=100")) return Response.json([original]);
      if (url.endsWith("/receipt-documents")) return Response.json([]);
      if (url === `/api/procurement${base}/7` && options?.method === "PUT") {
        edits(options.body);
        if (edits.mock.calls.length === 1 && !firstConflict) throw new Error("Network disconnected");
        const detail = scenario === "first changed principal" ? "Current principal differs from the saved command"
          : "Additional expense version changed; reload the document";
        return Response.json({ detail }, { status: 409 });
      }
      if (url === `/api/procurement${base}/7` && !options?.method) {
        exact();
        return Response.json(current);
      }
      throw new Error(`Unexpected request ${url}`);
    }));
    const view = render(<ProcurementAdditionalExpenses />);
    fireEvent.click(await screen.findByRole("button", { name: "Открыть № 7" }));
    fireEvent.change(screen.getByLabelText("Содержание расхода"), { target: { value: attempted.explanation } });
    fireEvent.click(screen.getByRole("button", { name: "Сохранить документ" }));
    if (scenario === "ours in history") {
      expect(await screen.findByText("Ваша правка сохранена в версии 2. Открыта актуальная версия 3.")).toBeVisible();
      expect(screen.getByLabelText("Содержание расхода")).toHaveValue(other.explanation);
      expect(sessionStorage.getItem(storageKey)).toBeNull();
      expect(edits).toHaveBeenCalledTimes(1);
      expect(exact).toHaveBeenCalledTimes(1);
      return;
    }
    if (!firstConflict) {
      expect(await screen.findByRole("alert")).toHaveTextContent("Network disconnected");
      expect(sessionStorage.getItem(storageKey)).not.toBeNull();
      view.unmount();
      render(<ProcurementAdditionalExpenses />);
      fireEvent.click(await screen.findByRole("button", { name: "Повторить тот же запрос" }));
    }
    if (mayRecover) {
      expect(await screen.findByRole("heading", { name: "Документ № 7 · версия 3" })).toBeVisible();
      expect(screen.getByText(/Ваш ввод для сверки/)).toHaveTextContent(attempted.explanation);
      expect(screen.getByText(/Ваш ввод для сверки/)).not.toHaveTextContent(/Сумма по документу/);
      expect(screen.getByLabelText("Договор")).toHaveValue(other.contract);
      expect(screen.getByLabelText("Содержание расхода")).toHaveValue(other.explanation);
      expect(screen.getByRole("button", { name: "Новый документ" })).toBeEnabled();
      expect(sessionStorage.getItem(storageKey)).toBeNull();
    } else {
      expect(await screen.findByRole("alert")).toHaveTextContent(/Версия документа или пользователь изменились/);
      expect(screen.getByRole("button", { name: "Повторить тот же запрос" })).toBeEnabled();
      expect(sessionStorage.getItem(storageKey)).not.toBeNull();
    }
    expect(exact).toHaveBeenCalledTimes((firstConflict ? 0 : 2) + (scenario === "first changed principal" ? 0 : 1));
    expect(edits).toHaveBeenCalledTimes(firstConflict ? 1 : 2);
    expect(edits.mock.calls.every(([body]) => body === edits.mock.calls[0][0])).toBe(true);
  },
);

function statusApi(exact: (options?: RequestInit) => Promise<Response>, initial: Record<string, unknown> = queuedExpense) {
  const other = { ...queuedExpense, id: 8, key: "second-act", automation: undefined, revisions: [{
    ...queuedExpense.revisions[0], document: { ...queuedExpense.revisions[0].document, invoice_reference: "ТР-546" },
  }] };
  vi.stubGlobal("fetch", vi.fn(async (url: string, options?: RequestInit) => {
    if (url.endsWith("/additional-expense-context")) return Response.json({ organization_id: 1, principal: "tester", can_write: true });
    if (url.endsWith("/additional-expenses?limit=100")) return Response.json([initial, other]);
    if (url.endsWith("/receipt-documents")) return Response.json([]);
    if (url.endsWith(`${base}/7`) && !options?.method) return exact(options);
    throw new Error(`Unexpected request ${url}`);
  }));
}

it("обновляет только точные ожидающие строки в реестре без открытия акта", async () => {
  const held = { ...queuedExpense, id: 9, key: "held-act", automation: { state: "held", reason: "Счёт 60" },
    revisions: [{ ...queuedExpense.revisions[0], document: { ...document, invoice_reference: "ТР-549" } }] };
  const draft = { ...held, id: 8, key: "draft-act", automation: undefined,
    revisions: [{ ...held.revisions[0], document: { ...document, invoice_reference: "ТР-548" } }] };
  const exactHeld = { ...held, posted: true, posting: postedExpense.posting, automation: postedExpense.automation };
  const statuses = vi.fn()
    .mockReturnValueOnce([{ ...postedExpense, organization_id: 2 }, { ...exactHeld, version: 2 }])
    .mockReturnValueOnce([postedExpense, { ...exactHeld, key: "another-receipt" }])
    .mockReturnValueOnce([exactHeld]);
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.endsWith("/additional-expense-context")) return Response.json({ organization_id: 1, principal: "tester", can_write: true });
    if (url.endsWith("/additional-expenses?limit=100")) return Response.json([queuedExpense, draft, held]);
    if (url.endsWith("/receipt-documents")) return Response.json([]);
    if (url.includes("/additional-expenses/statuses?")) return Response.json(statuses(url.split("?")[1]));
    throw new Error(`Unexpected request ${url}`);
  }));
  vi.useFakeTimers();
  render(<ProcurementAdditionalExpenses />);
  await act(() => vi.advanceTimersByTimeAsync(1));
  expect(screen.getByRole("heading", { name: "Новый расход", exact: true })).toBeVisible();
  await act(() => vi.advanceTimersByTimeAsync(15_000));
  expect(statuses).toHaveBeenNthCalledWith(1, "ids=7&ids=9");
  expect(screen.getByText(/ТР-545 .* в очереди на проведение/)).toBeVisible();
  expect(screen.getByText(/ТР-549 .* Счёт 60/)).toBeVisible();
  await act(() => vi.advanceTimersByTimeAsync(15_000));
  expect(statuses).toHaveBeenNthCalledWith(2, "ids=7&ids=9");
  expect(screen.getByText(/ТР-545 .* версия 1 · проведён/)).toBeVisible();
  expect(screen.getByText(/ТР-549 .* Счёт 60/)).toBeVisible();
  await act(() => vi.advanceTimersByTimeAsync(15_000));
  expect(statuses).toHaveBeenNthCalledWith(3, "ids=9");
  expect(screen.getByText(/ТР-549 .* версия 1 · проведён/)).toBeVisible();
  expect(screen.getByText(/ТР-548 .* версия 1 · черновик/)).toBeVisible();
  expect(screen.getByRole("heading", { name: "Новый расход", exact: true })).toBeVisible();
  await act(() => vi.advanceTimersByTimeAsync(30_000));
  expect(statuses).toHaveBeenCalledTimes(3);
});

it("обновляет проводку в открытом акте и прекращает опрос после результата", async () => {
  const exact = vi.fn()
    .mockResolvedValueOnce(Response.json({ ...postedExpense, organization_id: 2 }))
    .mockResolvedValueOnce(Response.json(postedExpense));
  statusApi(exact);
  render(<ProcurementAdditionalExpenses />);
  const open = await screen.findByRole("button", { name: "Открыть № 7" });
  vi.useFakeTimers();
  fireEvent.click(open);
  await act(() => vi.advanceTimersByTimeAsync(4_000));
  expect(exact).toHaveBeenCalledTimes(1);
  expect(screen.getByText("Статус: в очереди на проведение")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Показать проводки" })).not.toBeInTheDocument();
  await act(() => vi.advanceTimersByTimeAsync(4_000));
  expect(screen.getByText(/Документ проведён · операция № 33/)).toBeVisible();
  expect(screen.getByRole("button", { name: "Показать проводки" })).toBeEnabled();
  expect(screen.getByText(/ТР-545 .* версия 1 · проведён/)).toBeVisible();
  await act(() => vi.advanceTimersByTimeAsync(12_000));
  expect(exact).toHaveBeenCalledTimes(2);
});

it("ответ по предыдущему акту не меняет открытую карточку", async () => {
  let reply!: (response: Response) => void;
  const exact = vi.fn<(options?: RequestInit) => Promise<Response>>()
    .mockImplementation(() => new Promise<Response>(resolve => { reply = resolve; }));
  statusApi(exact);
  render(<ProcurementAdditionalExpenses />);
  const open = await screen.findByRole("button", { name: "Открыть № 7" });
  vi.useFakeTimers();
  fireEvent.click(open);
  await act(() => vi.advanceTimersByTimeAsync(4_000));
  expect(exact).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole("button", { name: "Открыть № 8" }));
  expect(exact.mock.calls[0][0]?.signal?.aborted).toBe(true);
  await act(async () => reply(Response.json(postedExpense)));
  expect(screen.getByLabelText("Номер первичного документа")).toHaveValue("ТР-546");
  expect(screen.queryByText(/Документ проведён · операция № 33/)).not.toBeInTheDocument();
});

const nextPostedExpense = {
  ...postedExpense, version: 2, posting: { ...postedExpense.posting, version: 2 },
  revisions: [queuedExpense.revisions[0], {
    ...queuedExpense.revisions[0], version: 2, actor: "another-user",
    document: { ...queuedExpense.revisions[0].document, explanation: "Уточнённая перевозка" },
  }],
};

it("сам открывает подтверждённую новую редакцию и обновляет строку реестра", async () => {
  const exact = vi.fn().mockResolvedValue(Response.json(nextPostedExpense));
  statusApi(exact);
  render(<ProcurementAdditionalExpenses />);
  const open = await screen.findByRole("button", { name: "Открыть № 7" });
  vi.useFakeTimers();
  fireEvent.click(open);
  await act(() => vi.advanceTimersByTimeAsync(4_000));
  expect(screen.getByRole("heading", { name: "Документ № 7 · версия 2" })).toBeVisible();
  expect(screen.getByLabelText("Содержание расхода")).toHaveValue("Уточнённая перевозка");
  expect(screen.getByText(/ТР-545 .* версия 2 · проведён/)).toBeVisible();
  expect(screen.getByRole("button", { name: "Показать проводки" })).toBeEnabled();
  expect(screen.queryByText(/Обновите страницу/)).not.toBeInTheDocument();
  expect(screen.queryByText(/Сначала проведите исходную накладную/)).not.toBeInTheDocument();
  await act(() => vi.advanceTimersByTimeAsync(12_000));
  expect(exact).toHaveBeenCalledTimes(1);
});

it("сохраняет введённый текст, если новая редакция пришла во время правки", async () => {
  let reply!: (response: Response) => void;
  const exact = vi.fn<(options?: RequestInit) => Promise<Response>>()
    .mockImplementation(() => new Promise<Response>(resolve => { reply = resolve; }));
  statusApi(exact);
  render(<ProcurementAdditionalExpenses />);
  const open = await screen.findByRole("button", { name: "Открыть № 7" });
  vi.useFakeTimers();
  fireEvent.click(open);
  await act(() => vi.advanceTimersByTimeAsync(4_000));
  const field = screen.getByLabelText("Содержание расхода");
  await act(async () => {
    fireEvent.change(field, { target: { value: "Мой несохранённый ввод" } });
    reply(Response.json(nextPostedExpense));
  });
  expect(field).toHaveValue("Мой несохранённый ввод");
  expect(screen.getByRole("heading", { name: "Документ № 7 · версия 1" })).toBeVisible();
  expect(screen.queryByRole("button", { name: "Показать проводки" })).not.toBeInTheDocument();
});

it.each([
  { revisions: [queuedExpense.revisions[0]] },
  { revisions: [{ ...queuedExpense.revisions[0], actor: "unknown" }, nextPostedExpense.revisions[1]] },
  { revisions: [queuedExpense.revisions[0], { ...nextPostedExpense.revisions[1], created_at: {} }] },
])("не подменяет открытую редакцию при недостоверной истории %#", async ({ revisions }) => {
  const exact = vi.fn().mockResolvedValue(Response.json({ ...nextPostedExpense, revisions }));
  statusApi(exact);
  render(<ProcurementAdditionalExpenses />);
  const open = await screen.findByRole("button", { name: "Открыть № 7" });
  vi.useFakeTimers();
  fireEvent.click(open);
  await act(() => vi.advanceTimersByTimeAsync(4_000));
  expect(screen.getByText(/Сервер сообщил о версии 2. Историю сверить не удалось. Открыта версия 1/)).toBeVisible();
  expect(screen.queryByRole("button", { name: "Показать проводки" })).not.toBeInTheDocument();
  await act(() => vi.advanceTimersByTimeAsync(12_000));
  expect(exact).toHaveBeenCalledTimes(1);
});

it("показывает автоматическое проведение акта из 1С после устранения причины", async () => {
  const exact = vi.fn().mockResolvedValue(Response.json(postedExpense));
  statusApi(exact, { ...queuedExpense, automation: { state: "held", reason: null } });
  render(<ProcurementAdditionalExpenses />);
  const open = await screen.findByRole("button", { name: "Открыть № 7" });
  vi.useFakeTimers();
  fireEvent.click(open);
  expect(screen.getByText("Статус: проведение приостановлено")).toBeVisible();
  await act(() => vi.advanceTimersByTimeAsync(4_000));
  expect(exact).not.toHaveBeenCalled();
  await act(() => vi.advanceTimersByTimeAsync(11_000));
  expect(screen.getByText(/Документ проведён · операция № 33/)).toBeVisible();
});

it.each([
  { name: "построчный акт", scope: "itemized_inventory" },
  { name: "обычный складской акт", scope: undefined },
])("обновляет $name после устранения причины и приостанавливает опрос при правке", async ({ scope }) => {
  const registered = { ...queuedExpense, revisions: [{ ...queuedExpense.revisions[0], document: {
    ...document, expense_scope: scope, registration: {
      supplier_id: 5, supplier_unp: "190000001", contract_id: 6, ...(scope ? {} : { input_vat: "0.00" }),
    },
  } }] };
  const reason = scope ? "Строка 1: статья расходов №99999 недоступна."
    : "Исправьте назначение счёта 60 в плане счетов. Акт проведётся автоматически.";
  const held = { ...registered, automation: { state: "held", reason } };
  const exact = vi.fn().mockResolvedValueOnce(Response.json(registered)).mockResolvedValueOnce(Response.json({
    ...registered, posted: true, posting: postedExpense.posting, automation: postedExpense.automation,
  }));
  statusApi(exact, held);
  render(<ProcurementAdditionalExpenses />);
  const open = await screen.findByRole("button", { name: "Открыть № 7" });
  vi.useFakeTimers();
  fireEvent.click(open);
  expect(screen.getByText(`Статус: К исправлению. ${reason}`)).toBeVisible();
  const explanation = screen.getByLabelText("Содержание расхода");
  fireEvent.change(explanation, { target: { value: "Моя несохранённая правка" } });
  await act(() => vi.advanceTimersByTimeAsync(15_000));
  expect(exact).not.toHaveBeenCalled();
  expect(explanation).toHaveValue("Моя несохранённая правка");
  fireEvent.change(explanation, { target: { value: document.explanation } });
  await act(() => vi.advanceTimersByTimeAsync(14_999));
  expect(exact).not.toHaveBeenCalled();
  await act(() => vi.advanceTimersByTimeAsync(1));
  expect(exact).toHaveBeenCalledTimes(1);
  expect(screen.getByText("Статус: в очереди на проведение")).toBeVisible();
  await act(() => vi.advanceTimersByTimeAsync(4_000));
  expect(screen.getByText(/Документ проведён · операция № 33/)).toBeVisible();
  expect(explanation).toBeDisabled();
  await act(() => vi.advanceTimersByTimeAsync(15_000));
  expect(exact).toHaveBeenCalledTimes(2);
});
