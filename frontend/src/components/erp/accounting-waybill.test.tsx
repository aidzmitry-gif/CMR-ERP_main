import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { AccountingWaybill } from "./accounting-waybill";

const scope = { organization_id: 1, deal_id: 2, document_id: 3 };
const identity = { ...scope, document_version: 1, content_sha256: "a".repeat(64) };
const source = "d269a495-b311-41dd-ba32-fc93c73c3f85";
const row = {
  confirmation_id: 10, revision: 1, digest: "b".repeat(64), state: "needs_document",
  cargo: { ...identity, source_key: source, operation_date: "2026-11-19",
    lines: [{ line_no: 1, sku_code: "УЧ-ТТН", warehouse: "Минск", qty: "1.00" }] },
  packaging: { places: 2, gross_mass_kg: "12.550" }, paper: null, electronic: null, act_id: null,
};
const reply = (payload: object) => ({ ok: true, json: async () => payload });
const page = (entry: object) => reply({ organization_id: 1, document_id: 3, items: [entry], next_before_id: null });
const attempt = { number: "Э-01", submission_id: 17, attempt_digest: "c".repeat(64) };

afterEach(() => vi.unstubAllGlobals());

it.each([
  ["registration completed", true, { ...row, state: "document_confirmed", paper: {
    registration_id: 31, digest: "c".repeat(64), state: "registered", kind: "tn", series: "AB", number: "000277",
  } }],
  ["registration did not complete", false, row],
  ["the cargo changed", true, { ...row, revision: 2, digest: "d".repeat(64) }],
] as const)("checks the cargo after a lost response when %s", async (_case, lostHeaders, recovered) => {
  const disconnected = new TypeError("Failed to fetch");
  const refreshFailure = async () => {
    if (lostHeaders) throw disconnected;
    return { ok: true, json: async () => { throw disconnected; } };
  };
  const fetcher = vi.fn()
    .mockResolvedValueOnce(reply(identity))
    .mockResolvedValueOnce(page(row))
    .mockRejectedValueOnce(disconnected)
    .mockImplementationOnce(refreshFailure)
    .mockResolvedValueOnce(reply(identity))
    .mockResolvedValueOnce(page(recovered));
  vi.stubGlobal("fetch", fetcher);
  render(<AccountingWaybill scope={scope} />);

  fireEvent.change(await screen.findByLabelText("Вид накладной"), { target: { value: "tn" } });
  fireEvent.change(screen.getByLabelText("Серия бланка"), { target: { value: "AB" } });
  fireEvent.change(screen.getByLabelText("Номер бланка"), { target: { value: "000277" } });
  fireEvent.change(screen.getByLabelText("Реквизиты подписанного оригинала"), { target: { value: "Учебный оригинал" } });
  fireEvent.click(screen.getByLabelText("Подпись ответственного проверена на бланке"));
  fireEvent.click(screen.getByRole("button", { name: "Зарегистрировать накладную" }));

  expect(await screen.findByText(/Введённые реквизиты сохранены/)).toBeVisible();
  expect(screen.getByLabelText("Серия бланка")).toHaveValue("AB");
  expect(screen.getByLabelText("Номер бланка")).toHaveValue("000277");
  expect(screen.getByLabelText("Реквизиты подписанного оригинала")).toHaveValue("Учебный оригинал");
  expect(screen.getByLabelText("Подпись ответственного проверена на бланке")).toBeChecked();
  expect(screen.getByRole("button", { name: "Зарегистрировать накладную" })).toBeDisabled();
  expect(screen.queryByRole("link", { name: "Печатный вид" })).not.toBeInTheDocument();

  fireEvent.click(screen.getByRole("button", { name: "Обновить грузы" }));
  expect(fetcher.mock.calls.filter(([, options]) => options.method === "POST")).toHaveLength(1);
  if (recovered.state === "document_confirmed") {
    expect(await screen.findByText("Накладная подтверждена")).toBeVisible();
    expect(screen.queryByLabelText("Номер бланка")).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Печатный вид" }).getAttribute("href")).toContain("registration_id=31");
  } else if (recovered.digest === row.digest) {
    await waitFor(() => expect(screen.getByRole("button", { name: "Зарегистрировать накладную" })).toBeEnabled());
    expect(screen.getByLabelText("Номер бланка")).toHaveValue("000277");
  } else {
    expect(await screen.findByText(/редакция груза 2/)).toBeVisible();
    expect(screen.getByLabelText("Вид накладной")).toHaveValue("");
    expect(screen.queryByLabelText("Подпись ответственного проверена на бланке")).not.toBeInTheDocument();
  }
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(fetcher).toHaveBeenCalledTimes(6);
});

it.each(["refresh", "registration"] as const)("clears the previous cargo and form if %s returns 403", async action => {
  const fetcher = vi.fn()
    .mockResolvedValueOnce(reply(identity))
    .mockResolvedValueOnce(page(row))
    .mockResolvedValueOnce({ ok: false, status: 403, json: async () => { throw new TypeError("Connection lost"); } });
  vi.stubGlobal("fetch", fetcher);
  render(<AccountingWaybill scope={scope} />);
  fireEvent.change(await screen.findByLabelText("Вид накладной"), { target: { value: "tn" } });
  fireEvent.change(screen.getByLabelText("Номер бланка"), { target: { value: "000277" } });
  if (action === "registration") {
    fireEvent.change(screen.getByLabelText("Серия бланка"), { target: { value: "AB" } });
    fireEvent.change(screen.getByLabelText("Реквизиты подписанного оригинала"), { target: { value: "Учебный оригинал" } });
    fireEvent.click(screen.getByLabelText("Подпись ответственного проверена на бланке"));
    fireEvent.click(screen.getByRole("button", { name: "Зарегистрировать накладную" }));
  } else {
    fireEvent.click(screen.getByRole("button", { name: "Обновить грузы" }));
  }

  expect(await screen.findByRole("alert")).toHaveTextContent(/Нет права оформлять накладные/);
  expect(screen.queryByLabelText("Номер бланка")).not.toBeInTheDocument();
  expect(screen.queryByText("Состав груза")).not.toBeInTheDocument();
  expect(fetcher).toHaveBeenCalledTimes(3);
});

it.each([
  ["tn", false], ["electronic", false], ["tn", true], ["electronic", true], ["ttn", false],
] as const)("reconciles a lost %s registration response before retry (edited: %s)", async (kind, edited) => {
  const paper = kind !== "electronic";
  const fetcher = vi.fn()
    .mockResolvedValueOnce(reply(identity))
    .mockResolvedValueOnce(page(row))
    .mockRejectedValueOnce(new TypeError("Failed to fetch"))
    .mockResolvedValueOnce(page(row))
    .mockResolvedValueOnce(reply({ accepted: true }))
    .mockResolvedValueOnce(page(row));
  vi.stubGlobal("fetch", fetcher);
  render(<AccountingWaybill scope={scope} />);
  fireEvent.change(await screen.findByLabelText("Вид накладной"), { target: { value: kind } });
  const numberLabel = paper ? "Номер бланка" : "Номер электронной накладной";
  const action = paper ? "Зарегистрировать накладную" : "Подготовить запрос квитанции";
  fireEvent.change(screen.getByLabelText(numberLabel), { target: { value: "000277" } });
  if (paper) {
    fireEvent.change(screen.getByLabelText("Серия бланка"), { target: { value: "AB" } });
    fireEvent.change(screen.getByLabelText("Реквизиты подписанного оригинала"), { target: { value: "Учебный оригинал" } });
    if (kind === "ttn") {
      for (const [label, value] of Object.entries({
        "Автомобиль и регистрационный знак": "Учебный фургон 0000 AA-7", "Водитель": "Учебный водитель",
        "Перевозчик": "Учебный перевозчик", "Путевой лист": "УЧ-1", "Пункт погрузки": "Минск", "Пункт разгрузки": "Гомель",
      })) fireEvent.change(screen.getByLabelText(label, { exact: true }), { target: { value } });
    }
    fireEvent.click(screen.getByLabelText("Подпись ответственного проверена на бланке"));
  }
  fireEvent.click(screen.getByRole("button", { name: action }));
  await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(4));
  await waitFor(() => expect(screen.getByRole("button", { name: action })).toBeEnabled());
  expect(fetcher.mock.calls[3][1].method).toBeUndefined();

  if (edited) {
    fireEvent.change(screen.getByLabelText(numberLabel), { target: { value: "000278" } });
    if (paper) fireEvent.click(screen.getByLabelText("Подпись ответственного проверена на бланке"));
  }
  if (kind === "ttn") {
    fireEvent.change(screen.getByLabelText("Пункт разгрузки", { exact: true }), { target: { value: " Гомель " } });
    expect(screen.getByLabelText("Подпись ответственного проверена на бланке")).toBeChecked();
  }
  fireEvent.click(screen.getByRole("button", { name: action }));
  await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(6));
  const [original, retried] = [fetcher.mock.calls[2], fetcher.mock.calls[4]]
    .map(([, options]) => JSON.parse(options.body));
  expect(original.request_key).toMatch(/^[0-9a-f-]{36}$/);
  if (edited) {
    expect(retried.request_key).not.toBe(original.request_key);
    expect(retried[paper ? "number" : "document_number"]).toBe("000278");
  } else {
    expect(retried).toEqual(original);
  }
});

it.each([
  ["tn", "Серия бланка", "AC"], ["tn", "Номер бланка", "000278"],
  ["ttn", "Серия бланка", "AC"], ["ttn", "Номер бланка", "000278"],
  ["tn", "Реквизиты подписанного оригинала", "Другой оригинал"],
  ["ttn", "Реквизиты подписанного оригинала", "Другой оригинал"],
  ["ttn", "Пункт разгрузки", "Брест"],
] as const)("requires a fresh signature check on %s when %s changes", async (kind, label, changed) => {
  const fetcher = vi.fn().mockResolvedValueOnce(reply(identity)).mockResolvedValueOnce(page(row));
  vi.stubGlobal("fetch", fetcher);
  render(<AccountingWaybill scope={scope} />);

  fireEvent.change(await screen.findByLabelText("Вид накладной"), { target: { value: kind } });
  const inputs = {
    "Серия бланка": "AB", "Номер бланка": "000277", "Реквизиты подписанного оригинала": "Учебный оригинал",
    ...(kind === "ttn" ? { "Автомобиль и регистрационный знак": "Учебный фургон 0000 AA-7", "Водитель": "Учебный водитель",
      "Перевозчик": "Учебный перевозчик", "Путевой лист": "УЧ-1", "Пункт погрузки": "Минск", "Пункт разгрузки": "Гомель" } : {}),
  };
  for (const [name, value] of Object.entries(inputs)) {
    fireEvent.change(screen.getByLabelText(name, { exact: true }), { target: { value } });
  }
  const signature = screen.getByRole("checkbox", { name: "Подпись ответственного проверена на бланке" });
  const register = screen.getByRole("button", { name: "Зарегистрировать накладную" });
  fireEvent.click(signature);
  expect(register).toBeEnabled();
  fireEvent.change(screen.getByLabelText("Серия бланка"), { target: { value: " ab " } });
  fireEvent.change(screen.getByLabelText("Реквизиты подписанного оригинала"), { target: { value: " Учебный оригинал " } });
  if (kind === "ttn") fireEvent.change(screen.getByLabelText("Пункт разгрузки"), { target: { value: " Гомель " } });
  expect(signature).toBeChecked();

  fireEvent.change(screen.getByLabelText(label), { target: { value: changed } });
  expect(signature).not.toBeChecked();
  expect(register).toBeDisabled();
  expect(screen.getByLabelText("Реквизиты подписанного оригинала")).toHaveValue(
    label === "Реквизиты подписанного оригинала" ? changed : " Учебный оригинал ",
  );
  fireEvent.click(register);
  expect(fetcher).toHaveBeenCalledTimes(2);
  fireEvent.click(signature);
  expect(register).toBeEnabled();
});

it("keeps the draft without starting another read when its scope values do not change", async () => {
  const fetcher = vi.fn().mockResolvedValueOnce(reply(identity)).mockResolvedValueOnce(page(row));
  vi.stubGlobal("fetch", fetcher);
  const { rerender } = render(<AccountingWaybill scope={scope} />);
  fireEvent.change(await screen.findByLabelText("Вид накладной"), { target: { value: "tn" } });
  fireEvent.change(screen.getByLabelText("Номер бланка"), { target: { value: "000277" } });

  rerender(<AccountingWaybill scope={{ ...scope }} />);

  expect(fetcher).toHaveBeenCalledTimes(2);
  expect(screen.getByLabelText("Номер бланка")).toHaveValue("000277");
});

it("keeps the exact print and cancellation of a stale registration available", async () => {
  const registered = { registration_id: 31, digest: "c".repeat(64), state: "registered", kind: "tn", series: "AB", number: "000264" };
  const stale = { ...row, state: "blocked", paper: registered, cargo_block_reason: "Остаток по счёту изменился. Отмените регистрацию в бухгалтерии и подготовьте груз заново." };
  const fetcher = vi.fn()
    .mockResolvedValueOnce(reply(identity))
    .mockResolvedValueOnce(page(stale))
    .mockResolvedValueOnce(reply({ registration_id: 31 }))
    .mockResolvedValueOnce(page({ ...stale, paper: { ...registered, state: "cancelled" } }));
  vi.stubGlobal("fetch", fetcher);
  render(<AccountingWaybill scope={scope} />);

  expect(await screen.findByText(stale.cargo_block_reason)).toBeVisible();
  const print = screen.getByRole("link", { name: "Печатный вид" });
  expect(new URL(print.getAttribute("href")!, "http://localhost").searchParams.get("registration_id")).toBe("31");
  fireEvent.click(screen.getByText("Отменить регистрацию"));
  fireEvent.change(screen.getByLabelText("Причина отмены"), { target: { value: "Изменился остаток" } });
  fireEvent.click(screen.getByRole("button", { name: "Подтвердить отмену регистрации" }));
  expect(await screen.findByText(/регистрация отменена/i)).toBeVisible();
  expect(fetcher.mock.calls[2][0]).toMatch(/paper-waybill\/31\/cancel$/);
  expect(JSON.parse(fetcher.mock.calls[2][1].body).expected_registration_digest).toBe(registered.digest);
  expect(screen.queryByRole("button", { name: "Зарегистрировать накладную" })).toBeNull();
});

it.each([false, true])("reconciles a lost paper cancellation response (edited reason: %s)", async edited => {
  const paper = { kind: "tn", state: "registered", series: "AB", number: "000277", registration_id: 31, digest: "c".repeat(64) };
  const registered = { ...row, state: "document_confirmed", paper };
  const fetcher = vi.fn()
    .mockResolvedValueOnce(reply(identity))
    .mockResolvedValueOnce(page(registered))
    .mockRejectedValueOnce(new TypeError("Failed to fetch"))
    .mockResolvedValueOnce(page(registered))
    .mockResolvedValueOnce(reply({ status: "cancelled" }))
    .mockResolvedValueOnce(page({ ...row, paper: { ...paper, state: "cancelled" } }));
  vi.stubGlobal("fetch", fetcher);
  render(<AccountingWaybill scope={scope} />);

  fireEvent.click(await screen.findByText("Отменить регистрацию"));
  const reason = screen.getByLabelText("Причина отмены");
  const cancel = screen.getByRole("button", { name: "Подтвердить отмену регистрации" });
  fireEvent.change(reason, { target: { value: " Ошибка в бланке " } });
  fireEvent.click(cancel);
  await screen.findByRole("alert");
  await waitFor(() => expect(cancel).toBeEnabled());
  expect(reason).toHaveValue(" Ошибка в бланке ");
  fireEvent.change(reason, { target: { value: edited ? "Другой бланк" : "Ошибка в бланке" } });
  fireEvent.click(cancel);
  expect(await screen.findByText(/регистрация отменена/i)).toBeVisible();

  const posts = fetcher.mock.calls.filter(([, options]) => options.method === "POST");
  expect(posts).toHaveLength(2);
  expect(posts.every(([url]) => String(url).endsWith("/paper-waybill/31/cancel"))).toBe(true);
  const [initial, retry] = posts.map(([, options]) => JSON.parse(options.body));
  expect(initial).toMatchObject({ reason: "Ошибка в бланке", expected_registration_digest: paper.digest });
  if (edited) {
    expect(retry.reason).toBe("Другой бланк");
    expect(retry.request_key).not.toBe(initial.request_key);
  } else {
    expect(retry).toEqual(initial);
  }
});

it("uses the stored attempt for receipt lookup, then preserves the rejected number for a new try", async () => {
  const fetcher = vi.fn()
    .mockResolvedValueOnce(reply(identity))
    .mockResolvedValueOnce(page(row))
    .mockResolvedValueOnce(reply({ submission_id: 17 }))
    .mockResolvedValueOnce(page({ ...row, state: "awaiting_operator", electronic: { ...attempt, state: "pending" } }))
    .mockResolvedValueOnce(reply({ decision: "rejected" }))
    .mockResolvedValueOnce(page({ ...row, electronic: { ...attempt, state: "rejected", reason: "Учебный отказ" } }))
    .mockResolvedValueOnce(reply({ submission_id: 18 }))
    .mockResolvedValueOnce(page({
      ...row, state: "awaiting_operator", electronic: { ...attempt, submission_id: 18, state: "pending" },
    }));
  vi.stubGlobal("fetch", fetcher);
  render(<AccountingWaybill scope={scope} />);
  fireEvent.change(await screen.findByRole("combobox", { name: "Вид накладной" }), { target: { value: "electronic" } });
  fireEvent.change(screen.getByLabelText("Номер электронной накладной"), { target: { value: "Э-01" } });
  fireEvent.click(screen.getByRole("button", { name: "Подготовить запрос квитанции" }));
  fireEvent.click(await screen.findByRole("button", { name: "Проверить квитанцию" }));
  expect(await screen.findByText(/Учебный отказ/)).toBeInTheDocument();
  expect(screen.getByLabelText("Номер электронной накладной")).toHaveValue("Э-01");
  const documentKind = screen.getByRole("combobox", { name: "Вид накладной" });
  fireEvent.change(documentKind, { target: { value: "tn" } });
  expect(screen.getByLabelText("Номер бланка")).toHaveValue("");
  fireEvent.change(screen.getByLabelText("Номер бланка"), { target: { value: "000666" } });
  fireEvent.change(documentKind, { target: { value: "electronic" } });
  expect(screen.getByLabelText("Номер электронной накладной")).toHaveValue("Э-01");
  fireEvent.change(screen.getByLabelText("Номер электронной накладной"), { target: { value: "Э-02" } });
  fireEvent.change(documentKind, { target: { value: "ttn" } });
  expect(screen.getByLabelText("Номер бланка")).toHaveValue("");
  fireEvent.change(documentKind, { target: { value: "electronic" } });
  expect(screen.getByLabelText("Номер электронной накладной")).toHaveValue("Э-02");
  fireEvent.click(screen.getByRole("button", { name: "Подготовить запрос квитанции" }));
  await screen.findByRole("button", { name: "Проверить квитанцию" });
  const commands = fetcher.mock.calls.filter(([, options]) => options.method === "POST");
  expect(commands).toHaveLength(3);
  expect(commands[1][0]).toMatch(/electronic-waybill\/17\/check$/);
  expect(JSON.parse(commands[1][1].body)).toEqual({
    expected_version: 1, expected_content_sha256: identity.content_sha256, expected_attempt_digest: attempt.attempt_digest,
  });
  const first = JSON.parse(commands[0][1].body), retried = JSON.parse(commands[2][1].body);
  expect(retried).toMatchObject({ document_number: "Э-02", source_key: source, cargo_confirmation_id: 10 });
  expect(retried.request_key).not.toBe(first.request_key);
});

it("leaves registration unavailable if the backend returns cargo for another deal", async () => {
  const fetcher = vi.fn()
    .mockResolvedValueOnce(reply(identity))
    .mockResolvedValueOnce(page({ ...row, cargo: { ...row.cargo, deal_id: 29 } }));
  vi.stubGlobal("fetch", fetcher);
  render(<AccountingWaybill scope={scope} />);
  expect(await screen.findByRole("alert")).toHaveTextContent(/не соответствует выбранному счёту/);
  expect(screen.queryByRole("combobox", { name: "Вид накладной" })).toBeNull();
  expect(fetcher).toHaveBeenCalledTimes(2);
});

it("explains a missing blank check without losing the paper form", async () => {
  vi.stubGlobal("fetch", vi.fn()
    .mockResolvedValueOnce(reply(identity)).mockResolvedValueOnce(page(row))
    .mockResolvedValueOnce({ ok: false, status: 409, json: async () => ({
      detail: "Бланк не подтверждён для этого юрлица и даты накладной. Сверьте его по реестру.",
    }) })
    .mockResolvedValueOnce(page(row)));
  render(<AccountingWaybill scope={scope} />);
  fireEvent.change(await screen.findByRole("combobox", { name: "Вид накладной" }), { target: { value: "tn" } });
  fireEvent.change(screen.getByLabelText("Серия бланка"), { target: { value: "AB" } });
  fireEvent.change(screen.getByLabelText("Номер бланка"), { target: { value: "000225" } });
  fireEvent.change(screen.getByLabelText("Реквизиты подписанного оригинала"), { target: { value: "Учебный оригинал" } });
  fireEvent.click(screen.getByRole("checkbox", { name: "Подпись ответственного проверена на бланке" }));
  fireEvent.click(screen.getByRole("button", { name: "Зарегистрировать накладную" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Сохраните сверку бланка по реестру");
  expect(screen.getByLabelText("Номер бланка")).toHaveValue("000225");
});

it("shows conflicting customs codes and the invoice lines that need review before exchange", async () => {
  vi.stubGlobal("fetch", vi.fn()
    .mockResolvedValueOnce(reply(identity)).mockResolvedValueOnce(page(row))
    .mockResolvedValueOnce({ ok: false, status: 409, json: async () => ({
      detail: {
        code: "electronic_waybill_product_fields_incomplete",
        message: "Сверьте коды ТН ВЭД отгружаемых партий. Партии с разными кодами оформите отдельно.",
        invoice_lines: [2, 5],
      },
    }) })
    .mockResolvedValueOnce(page(row)));
  render(<AccountingWaybill scope={scope} />);
  fireEvent.change(await screen.findByRole("combobox", { name: "Вид накладной" }), { target: { value: "electronic" } });
  fireEvent.change(screen.getByLabelText("Номер электронной накладной"), { target: { value: "Э-01" } });
  fireEvent.click(screen.getByRole("button", { name: "Подготовить запрос квитанции" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Сверьте коды ТН ВЭД отгружаемых партий. Партии с разными кодами оформите отдельно. Строки счёта 2, 5.",
  );
  expect(screen.getByLabelText("Номер электронной накладной")).toHaveValue("Э-01");
});

it("shows why an electronic number was not assigned and refreshes the blocked cargo", async () => {
  const failure = "Из-за изменения резерва номер электронной ТТН‑1 не присвоен.";
  const fetcher = vi.fn()
    .mockResolvedValueOnce(reply(identity))
    .mockResolvedValueOnce(page(row))
    .mockResolvedValueOnce({ ok: false, status: 409, json: async () => ({
      detail: { code: "electronic_waybill_stale_cargo", message: failure },
    }) })
    .mockResolvedValueOnce(page({
      ...row, state: "blocked", cargo_block_reason: "Остаток по счёту изменился.",
    }));
  vi.stubGlobal("fetch", fetcher);
  render(<AccountingWaybill scope={scope} />);
  fireEvent.change(await screen.findByRole("combobox", { name: "Вид накладной" }), { target: { value: "electronic" } });
  fireEvent.change(screen.getByLabelText("Номер электронной накладной"), { target: { value: "Э-01" } });
  fireEvent.click(screen.getByRole("button", { name: "Подготовить запрос квитанции" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(failure);
  expect(await screen.findByText("Груз нужно подготовить заново")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Подготовить запрос квитанции" })).not.toBeInTheDocument();
  expect(fetcher.mock.calls.filter(([, options]) => options.method === "POST")).toHaveLength(1);
});

it("shows what to fix in the electronic waybill header and preserves the draft", async () => {
  const original = "Э".repeat(44);
  const fetcher = vi.fn()
    .mockResolvedValueOnce(reply(identity)).mockResolvedValueOnce(page(row))
    .mockResolvedValueOnce({ ok: false, status: 409, json: async () => ({
      detail: {
        code: "electronic_waybill_header_fields_incomplete",
        message: "Проверьте номер накладной и основание отпуска.",
        fields: ["DeliveryNoteID", "ContractName", "ContractID"],
      },
    }) })
    .mockResolvedValueOnce(page(row))
    .mockResolvedValueOnce(reply({ submission_id: 17 }))
    .mockResolvedValueOnce(page({ ...row, state: "awaiting_operator", electronic: { ...attempt, state: "pending" } }));
  vi.stubGlobal("fetch", fetcher);
  render(<AccountingWaybill scope={scope} />);
  const kind = await screen.findByRole("combobox", { name: "Вид накладной" });
  fireEvent.change(kind, { target: { value: "electronic" } });
  const number = screen.getByLabelText("Номер электронной накладной");
  const submit = screen.getByRole("button", { name: "Подготовить запрос квитанции" });
  fireEvent.change(number, { target: { value: original } });
  fireEvent.click(submit);
  const error = await screen.findByRole("alert");
  expect(error).toHaveTextContent("до 43 символов");
  expect(error).toHaveTextContent("подтверждённый договор связан с этим счётом");
  expect(kind).toHaveValue("electronic");
  expect(number).toHaveValue(original);
  await waitFor(() => expect(submit).toBeEnabled());
  fireEvent.change(number, { target: { value: "Э-01" } });
  fireEvent.click(submit);
  await screen.findByRole("button", { name: "Проверить квитанцию" });
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  const submitted = fetcher.mock.calls.filter(([, options]) => options.method === "POST")
    .map(([, options]) => JSON.parse(options.body));
  expect(submitted.map(data => [data.document_number, data.source_key])).toEqual([
    [original, source], ["Э-01", source],
  ]);
});

it("opens only the cargo passed by the warehouse handoff", async () => {
  const another = "a0a479ab-2f56-47c7-9e08-bfeb853472fc";
  const fetcher = vi.fn().mockResolvedValueOnce(reply(identity)).mockResolvedValueOnce(page(row));
  vi.stubGlobal("fetch", fetcher);
  render(<AccountingWaybill scope={scope} sourceKey={another} />);
  expect(await screen.findByRole("alert")).toHaveTextContent(/не соответствует выбранному счёту/);
  const url = new URL(fetcher.mock.calls[1][0], "http://localhost");
  expect(url.searchParams.get("source_key")).toBe(another);
  expect(screen.queryByRole("combobox", { name: "Вид накладной" })).not.toBeInTheDocument();
});

it("requires a cargo choice when refreshing removes the cargo being edited", async () => {
  const another = "a0a479ab-2f56-47c7-9e08-bfeb853472fc";
  const replacement = { ...row, confirmation_id: 11, cargo: { ...row.cargo, source_key: another } };
  const fetcher = vi.fn().mockResolvedValueOnce(reply(identity))
    .mockResolvedValueOnce(page(row)).mockResolvedValueOnce(page(replacement));
  vi.stubGlobal("fetch", fetcher);
  render(<AccountingWaybill scope={scope} />);
  fireEvent.change(await screen.findByLabelText("Вид накладной"), { target: { value: "tn" } });
  fireEvent.change(screen.getByLabelText("Номер бланка"), { target: { value: "000277" } });

  fireEvent.click(screen.getByRole("button", { name: "Обновить грузы" }));
  const picker = await screen.findByLabelText("Подтверждённый груз");
  expect(picker).toHaveValue("");
  expect(screen.getByRole("alert")).toHaveTextContent("Выбранный груз больше не найден на этой странице");
  expect(screen.queryByLabelText("Вид накладной")).not.toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "Печатный вид" })).not.toBeInTheDocument();
  expect(fetcher.mock.calls.filter(([, options]) => options.method === "POST")).toHaveLength(0);

  fireEvent.change(picker, { target: { value: another } });
  expect(await screen.findByText(/Груз № 11/)).toBeVisible();
  expect(screen.getByLabelText("Вид накладной")).toHaveValue("");
  expect(screen.queryByLabelText("Номер бланка")).not.toBeInTheDocument();
});

it("returns to the latest cargo after visiting an earlier page", async () => {
  const other = { ...row, confirmation_id: 9, cargo: {
    ...row.cargo, source_key: "a0a479ab-2f56-47c7-9e08-bfeb853472fc",
  } };
  const newest = reply({ organization_id: 1, document_id: 3, items: [row], next_before_id: 10 });
  const fetcher = vi.fn().mockResolvedValueOnce(reply(identity))
    .mockResolvedValueOnce(newest).mockResolvedValueOnce(page(other)).mockResolvedValueOnce(newest);
  vi.stubGlobal("fetch", fetcher);
  render(<AccountingWaybill scope={scope} />);

  fireEvent.click(await screen.findByRole("button", { name: "Предыдущие грузы" }));
  expect(await screen.findByText(/Груз № 9/)).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "К последним грузам" }));
  expect(await screen.findByText(/Груз № 10/)).toBeVisible();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  const pageRequests = fetcher.mock.calls.slice(1).map(([url]) => new URL(url, "http://localhost").searchParams.get("before_id"));
  expect(pageRequests).toEqual([null, "10", null]);
});

const staleInvoice = { ok: false, status: 409, json: async () => ({ detail: "physical_act_original_changed" }) };
const updatedIdentity = { ...identity, document_version: 2, content_sha256: "d".repeat(64) };
const updatedCargo = { ...row, confirmation_id: 11, revision: 2, digest: "e".repeat(64),
  cargo: { ...row.cargo, ...updatedIdentity } };

it.each(["refresh", "lost registration response"] as const)("recovers the exact cargo after a changed invoice on %s", async trigger => {
  const fetcher = vi.fn().mockResolvedValueOnce(reply(identity)).mockResolvedValueOnce(page(row));
  if (trigger === "lost registration response") fetcher.mockRejectedValueOnce(new TypeError("Failed to fetch"));
  fetcher.mockResolvedValueOnce(staleInvoice).mockResolvedValueOnce(reply(updatedIdentity))
    .mockResolvedValueOnce(page(updatedCargo));
  vi.stubGlobal("fetch", fetcher);
  render(<AccountingWaybill scope={scope} sourceKey={source} />);
  fireEvent.change(await screen.findByLabelText("Вид накладной"), { target: { value: "tn" } });
  fireEvent.change(screen.getByLabelText("Номер бланка"), { target: { value: "000277" } });
  if (trigger === "lost registration response") {
    fireEvent.change(screen.getByLabelText("Серия бланка"), { target: { value: "AB" } });
    fireEvent.change(screen.getByLabelText("Реквизиты подписанного оригинала"), { target: { value: "Учебный оригинал" } });
    fireEvent.click(screen.getByLabelText("Подпись ответственного проверена на бланке"));
    fireEvent.click(screen.getByRole("button", { name: "Зарегистрировать накладную" }));
  } else {
    fireEvent.click(screen.getByRole("button", { name: "Обновить грузы" }));
  }

  expect(await screen.findByText(/Версия счёта 2 · редакция груза 2/)).toBeVisible();
  expect(screen.getByLabelText("Вид накладной")).toHaveValue("");
  expect(screen.queryByLabelText("Номер бланка")).not.toBeInTheDocument();
  const calls = fetcher.mock.calls;
  expect(calls.filter(([, options]) => options.method === "POST")).toHaveLength(trigger === "refresh" ? 0 : 1);
  for (const [url, version, sha] of [
    [calls.at(-3)?.[0], "1", identity.content_sha256],
    [calls.at(-1)?.[0], "2", updatedIdentity.content_sha256],
  ]) {
    const params = new URL(url, "http://localhost").searchParams;
    expect(params.get("source_key")).toBe(source);
    expect(params.get("expected_version")).toBe(version);
    expect(params.get("expected_content_sha256")).toBe(sha);
  }
});

it.each(["unchanged invoice", "other conflict", "stale cargo", "network error"] as const)(
  "stops recovery and hides the form on %s",
  async failure => {
    const conflict = (detail: string) => ({ ok: false, status: 409, json: async () => ({ detail }) });
    const fetcher = vi.fn().mockResolvedValueOnce(reply(identity)).mockResolvedValueOnce(page(row))
      .mockResolvedValueOnce(failure === "other conflict" ? conflict("another_conflict") : staleInvoice);
    if (failure === "unchanged invoice") fetcher.mockResolvedValueOnce(reply(identity));
    if (failure === "stale cargo") fetcher.mockResolvedValueOnce(reply(updatedIdentity))
      .mockResolvedValueOnce(conflict("cargo_confirmation_basis_changed"));
    if (failure === "network error") fetcher.mockRejectedValueOnce(new TypeError("Failed to fetch"));
    vi.stubGlobal("fetch", fetcher);
    render(<AccountingWaybill scope={scope} />);
    fireEvent.change(await screen.findByLabelText("Вид накладной"), { target: { value: "tn" } });
    fireEvent.click(screen.getByRole("button", { name: "Обновить грузы" }));

    const alert = await screen.findByRole("alert");
    if (failure === "stale cargo") expect(alert).toHaveTextContent("Заново подготовьте груз для текущей версии счёта");
    expect(screen.queryByLabelText("Вид накладной")).not.toBeInTheDocument();
    expect(fetcher).toHaveBeenCalledTimes(failure === "other conflict" ? 3 : failure === "stale cargo" ? 5 : 4);
  },
);

it("uses frozen invoice labels with the actual quantity of each cargo line", async () => {
  const current = {
    ...row, cargo: { ...row.cargo, lines: [
      { ...row.cargo.lines[0], qty: "1.25" },
      { line_no: 2, sku_code: "УЧ-БЕЗ-НАЗВАНИЯ", warehouse: "Брест", qty: "0.75" },
    ] },
  };
  const product_labels = [
    { line_no: 1, sku_code: "УЧ-ТТН", name: "Учебная позиция", unit: "компл." },
    { line_no: 2, sku_code: "ДРУГОЙ-КОД", name: "Чужая позиция", unit: "кг" },
  ];
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(reply({ ...identity, product_labels }))
    .mockResolvedValueOnce(page(current)));
  render(<AccountingWaybill scope={scope} />);
  fireEvent.click(await screen.findByText("Состав груза"));
  expect(screen.getByText(/Учебная позиция.*УЧ-ТТН.*Минск.*1,25 компл\./)).toBeVisible();
  expect(screen.getByText(/УЧ-БЕЗ-НАЗВАНИЯ.*Брест.*0,75/)).toBeVisible();
  expect(screen.queryByText(/Чужая позиция/)).not.toBeInTheDocument();
});

it("clears the previous cargo and its form while another warehouse link is loading", async () => {
  const another = "a0a479ab-2f56-47c7-9e08-bfeb853472fc";
  const nextCargo = {
    ...row, confirmation_id: 11,
    cargo: { ...row.cargo, source_key: another, lines: [{ ...row.cargo.lines[0], sku_code: "УЧ-ДРУГОЙ" }] },
  };
  let finish: (response: ReturnType<typeof page>) => void = () => {};
  const loading = new Promise<ReturnType<typeof page>>(resolve => { finish = resolve; });
  const fetcher = vi.fn()
    .mockResolvedValueOnce(reply(identity)).mockResolvedValueOnce(page(row))
    .mockResolvedValueOnce(reply(identity)).mockReturnValueOnce(loading);
  vi.stubGlobal("fetch", fetcher);
  const { rerender } = render(<AccountingWaybill scope={scope} sourceKey={source} />);
  fireEvent.change(await screen.findByRole("combobox", { name: "Вид накладной" }), { target: { value: "tn" } });
  fireEvent.change(screen.getByLabelText("Номер бланка"), { target: { value: "000277" } });

  rerender(<AccountingWaybill scope={scope} sourceKey={another} />);
  expect(screen.getByRole("status")).toHaveTextContent("Загрузка подтверждённых грузов");
  expect(screen.queryByText(/УЧ-ТТН/)).not.toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "Печатный вид" })).not.toBeInTheDocument();
  expect(screen.queryByLabelText("Номер бланка")).not.toBeInTheDocument();

  await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(4));
  await act(async () => finish(page(nextCargo)));
  fireEvent.click(await screen.findByText("Состав груза"));
  expect(screen.getByText(/УЧ-ДРУГОЙ/)).toBeVisible();
  expect(screen.getByRole("combobox", { name: "Вид накладной" })).toHaveValue("");
  expect(new URL(fetcher.mock.calls[3][0], "http://localhost").searchParams.get("source_key")).toBe(another);
});
