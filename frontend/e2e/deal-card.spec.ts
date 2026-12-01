import { expect,test } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { resolve } from "node:path";
import { configureInstallationCompany } from "./installation-company";

// Критический путь карточки: создать сделку → проверить реквизиты → выпустить счёт ERP с резервом.
// Самодостаточно (на пустой доске CI карточек нет — создаём свою).
test("карточка сделки: выпуск счёта ERP с резервом", { tag: "@postgres-invoice" }, async ({ page }, testInfo) => {
  const clientName = `ООО E2E-Документ ${Date.now()}`;
  const syntheticUnp = String(100_000_000 + (Date.now() % 8_000_000) * 100 + (test.info().workerIndex % 100));
  const counterparty = await page.request.post("/api/system/mdm/counterparty", { data: {
    manual: { name: clientName, unp: syntheticUnp, legal_address: "Synthetic E2E buyer address" },
  } });
  expect(counterparty.status(), await counterparty.text()).toBe(201);
  await page.goto("/crm/deals");
  // Кнопка SSR-видима до подключения React onClick; ждём завершения гидрации.
  await expect(page.getByTestId("deals-client-ready")).toBeVisible();

  await page.getByRole("button", { name: /Создать сделку/ }).click();
  const form = page.locator("form.shadow-pop");
  await expect(form).toBeVisible();
  await form.getByPlaceholder("CRM-2024-0200").fill(`E2E-DOC-${Date.now()}`);
  await form.getByPlaceholder("Название или УНП").fill(clientName);
  await form.getByRole("button", { name: "Найти", exact: true }).click();
  await form.getByRole("list", { name: "Доступные контрагенты" }).getByRole("button", { name: new RegExp(clientName) }).click();
  await expect(form.getByLabel("Компания", { exact: true })).toHaveValue(clientName);
  const owner = form.getByLabel("Ответственный", { exact: true });
  await expect(owner.getByRole("option", { name: "Контрольный менеджер E2E", exact: true })).toHaveAttribute("value", "2901");
  await owner.selectOption("2901");
  await expect(owner).toHaveValue("2901");
  await form.getByPlaceholder("Поставка ...").fill("Поставка для E2E");
  await form.getByRole("button", { name: "Создать" }).click();

  // открыть карточку созданной сделки (double-click: single-click открывает drawer-preview,
  // double-click — router.push на полную карточку /crm/deals/[id] с вкладкой Документы)
  await page.getByText(clientName).first().dblclick();
  await expect(page.getByText("Документы")).toBeVisible();

  const dealId = Number(new URL(page.url()).pathname.split("/").pop());
  const actor = (await page.context().cookies()).find(cookie => cookie.name === "aios_actor")?.value;
  expect(actor).toBeTruthy();
  const fixture = JSON.parse(execFileSync(process.env.E2E_PYTHON ?? "python", ["-m", "scripts.seed_invoice_e2e"], {
    cwd: resolve(process.cwd(), ".."),
    input: JSON.stringify({ deal_id: dealId, actor, wms_enabled: true }),
    env: { ...process.env, AIOS_E2E_SEED: "1" }, encoding: "utf8",
  })) as { organization: number; item: number; sku: string; buyer: number; loss_reason: string };
  const profile = await page.request.post(`/api/accounting/organizations/${fixture.organization}/seller-profiles`, { data: {
    source_key: `e2e-seller-${dealId}`, expected_revision: 0, effective_from: "2026-01-01",
    currency: "BYN", address: "Synthetic seller address", account: "TEST ACCOUNT", bank: "TEST BANK",
    bik: "TEST BIK", director: "Synthetic director", evidence: "Synthetic E2E approved seller profile", confirmed: true,
  } });
  expect(profile.status(), await profile.text()).toBe(201);
  await configureInstallationCompany(page, fixture.organization);
  await page.getByRole("button", { name: /Сформировать/ }).click();
  await expect(page.getByLabel("Юрлицо", { exact: true })).toHaveCount(0);
  await page.getByText("Проверить принадлежность", { exact: true }).click();
  await page.getByText("Продолжить к счёту", { exact: true }).click();
  for (const [label, value] of [["Валюта", "BYN"], ["Дата счёта", "2026-09-10"], ["Действителен до", "2026-09-15"],
    [`Цена строки ${fixture.item}`, "100.00"], [`Ставка строки ${fixture.item}`, "20.00"], ["Основание цен и ставок", "Synthetic negotiated price and VAT for E2E"]]) {
    await page.getByLabel(label, { exact: true }).fill(value);
  }
  await page.getByText("Получить предпросмотр", { exact: true }).click();
  await expect(page.getByText("Всего: 240.00 BYN", { exact: true })).toBeVisible();
  await page.getByLabel("Склад распределения 1", { exact: true }).selectOption("E2E-W");
  await page.getByLabel("Количество распределения 1", { exact: true }).fill("2.00");
  await page.getByLabel("Основание полноты физического журнала", { exact: true }).fill("Synthetic opening physical stock: 10 units, no earlier reservations");
  await page.getByRole("checkbox", { name: /Подтверждаю полноту физического журнала/ }).check();
  await page.getByRole("button", { name: "Выпустить счёт и зарезервировать", exact: true }).click();
  await expect(page.getByRole("link", { name: "Открыть оригинал", exact: true })).toBeVisible();
  const documents = await page.request.get(`/api/sales/deals/${dealId}/documents`);
  expect(documents.ok()).toBeTruthy();
  const invoices = (await documents.json()).filter((doc: { kind: string }) => doc.kind === "invoice");
  expect(invoices).toHaveLength(1);
  expect(invoices[0]).toMatchObject({ status: "issued", reserve_status: "reserved", onec_ref: null, amount: 240 });
  const original = await page.request.get(`/api/sales/documents/${invoices[0].id}/render`);
  expect(original.ok()).toBeTruthy();
  expect(await original.text()).toContain(clientName);
  await page.goto(`/crm/deals/${dealId}?org=${fixture.organization}&invoice=${invoices[0].id}#document-register`);
  const dealRegister = page.getByRole("region", { name: "Реестр документов сделки", exact: true });
  await expect(dealRegister.getByRole("button", { name: "Аннулирование счёта", exact: true })).toBeVisible();
  await expect(dealRegister.getByRole("button", { name: "Фактическая отгрузка и акты", exact: true })).toBeVisible();
  await expect(dealRegister.getByText(/Зарезервирован/).first()).toBeVisible();
  await dealRegister.screenshot({ path: testInfo.outputPath("deal-document-register.png") });
  await page.goto(`/erp/spravochniki/counterparty/${fixture.buyer}`);
  const clientRegister = page.getByRole("region", { name: "Документы клиента по юрлицу", exact: true });
  await expect(clientRegister.getByLabel("Юрлицо документов клиента", { exact: true })).toHaveCount(0);
  await expect(clientRegister.getByRole("article", { name: `Документ клиента ${invoices[0].id}`, exact: true })).toBeVisible();
  await clientRegister.screenshot({ path: testInfo.outputPath("client-document-register.png") });
  // Partial shipment and release use the same invoice; released stock is not a full shipment.
  await page.goto(`/crm/deals/${dealId}?org=${fixture.organization}&invoice=${invoices[0].id}#document-register`);
  await page.getByRole("button", { name: "Фактическая отгрузка и акты", exact: true }).click();
  const shipmentPanel = page.getByRole("region", { name: "Фактическая отгрузка счёта", exact: true });
  await shipmentPanel.getByLabel("Отгрузить строку 1, склад E2E-W", { exact: true }).fill("1");
  await shipmentPanel.getByLabel("Основание отгрузки", { exact: true }).fill("Synthetic partial shipment");
  await shipmentPanel.getByRole("button", { name: "Проверить выбранную отгрузку", exact: true }).click();
  const shipmentResponse = page.waitForResponse(response => response.url().endsWith("/physical-shipments")
    && response.request().method() === "POST");
  await shipmentPanel.getByRole("button", { name: "Подтвердить фактическую отгрузку", exact: true }).click();
  const shipped = await shipmentResponse;
  expect(shipped.status(), await shipped.text()).toBe(201);
  await expect(shipmentPanel.getByText("Складское движение подтверждено внутренним актом; бухгалтерские проводки требуют отдельной сверки.")).toBeVisible();
  await shipmentPanel.getByLabel("Причина снятия остатка", { exact: true }).fill("Synthetic customer declined unshipped remainder");
  await shipmentPanel.getByRole("button", { name: "Рассчитать снятие остатка", exact: true }).click();
  await expect(shipmentPanel.getByText(/снять 1.00/)).toBeVisible();
  await shipmentPanel.getByRole("region", { name: "Снятие неотгруженного остатка", exact: true }).screenshot({ path: testInfo.outputPath("remainder-confirmation.png") });
  await shipmentPanel.getByRole("button", { name: "Подтвердить снятие остатка", exact: true }).click();
  await expect(shipmentPanel.getByText(/Остаток резерва снят. Квитанция №/)).toBeVisible();
  await expect(shipmentPanel.getByText("Неотгруженный остаток резерва снят", { exact: true })).toBeVisible();
  await expect(shipmentPanel.getByRole("button", { name: "Проверить выбранную отгрузку", exact: true })).toBeDisabled();
  await shipmentPanel.screenshot({ path: testInfo.outputPath("released-remainder.png") });
  await page.goto(`/crm/deals/${dealId}?org=${fixture.organization}`);
  const beforeLoss = await page.request.get(`/api/sales/deals/${dealId}/loss-context`);
  expect(beforeLoss.ok()).toBeTruthy();
  const originalStage = (await beforeLoss.json()).stage;
  await page.getByRole("button", { name: "Отказ / состояние запроса", exact: true }).click();
  const loss = page.getByRole("dialog");
  await loss.getByLabel("Причина отказа", { exact: true }).selectOption(fixture.loss_reason);
  await loss.getByRole("button", { name: "Запросить отказ", exact: true }).click();
  await expect(loss.getByText(/ожидает завершения/)).toBeVisible();
  await loss.getByLabel("Основание завершения или отзыва", { exact: true }).fill("Synthetic review; invoice has not been cancelled");
  await expect(loss.getByRole("button", { name: "Завершить отказ", exact: true })).toBeDisabled();
  const afterLoss = await page.request.get(`/api/sales/deals/${dealId}/loss-context`);
  expect((await afterLoss.json()).stage).toBe(originalStage);
  const retained = await page.request.get(`/api/sales/deals/${dealId}/documents`);
  expect((await retained.json()).find((doc: { id: number }) => doc.id === invoices[0].id)).toMatchObject({ status: "issued", reserve_status: "reserved" });
  await loss.screenshot({ path: testInfo.outputPath("pending-deal-loss.png") });
});

test("документы: ошибка загрузки отличается от пустого списка и допускает повтор", async ({ page, context }) => {
  await context.clearCookies();
  await page.goto('/login');
  await page.getByLabel('Сотрудник').selectOption('e2e_owner');
  await page.getByRole('button', { name: 'Войти', exact: true }).click();
  await expect(page).not.toHaveURL(/\/login/);
  const nonce = Date.now();
  const clientReply = await page.request.post("/api/sales/clients", { data: {
    name: `Synthetic document load ${nonce}`, request_key: `doc-load-${nonce}`,
  } });
  expect(clientReply.status(), await clientReply.text()).toBe(201);
  const client = await clientReply.json();
  const created = await page.request.post("/api/sales/deals", { data: {
    number: `E2E-DOC-LOAD-${nonce}`, title: "Синтетическая проверка загрузки",
    counterparty: client.name, crm_client_id: client.id,
  } });
  expect(created.status()).toBe(201);
  const deal = await created.json();
  let fail = true;
  await page.route(`**/api/sales/deals/${deal.id}/documents`, (route) => fail && route.request().method() === "GET"
    ? route.fulfill({ status: 500, contentType: "application/json", body: '{"detail":"synthetic failure"}' })
    : route.continue());
  await page.goto(`/crm/deals/${deal.id}`);
  await expect(page.getByText("Не удалось загрузить документы.", { exact: true })).toBeVisible();
  await expect(page.getByText("Документов пока нет", { exact: true })).toHaveCount(0);
  fail = false;
  await page.getByRole("button", { name: "Повторить загрузку документов", exact: true }).click();
  await expect(page.getByText("Документов пока нет", { exact: true })).toBeVisible();
});

test("счёт под заказ: потерянный ответ, повтор и неизменяемый оригинал", { tag: "@postgres-invoice" }, async ({ page }) => {
  test.setTimeout(120_000);
  const clientName = `ООО E2E-Документ ${Date.now()}`;
  const syntheticUnp = String(100_000_000 + (Date.now() % 8_000_000) * 100 + (test.info().workerIndex % 100));
  const counterparty = await page.request.post("/api/system/mdm/counterparty", { data: {
    manual: { name: clientName, unp: syntheticUnp, legal_address: "Synthetic E2E buyer address" },
  } });
  expect(counterparty.status(), await counterparty.text()).toBe(201);
  await page.goto("/crm/deals");
  // Кнопка SSR-видима до подключения React onClick; ждём завершения гидрации.
  await expect(page.getByTestId("deals-client-ready")).toBeVisible();

  await page.getByRole("button", { name: /Создать сделку/ }).click();
  const form = page.locator("form.shadow-pop");
  await expect(form).toBeVisible();
  await form.getByPlaceholder("CRM-2024-0200").fill(`E2E-DOC-${Date.now()}`);
  await form.getByPlaceholder("Название или УНП").fill(clientName);
  await form.getByRole("button", { name: "Найти", exact: true }).click();
  await form.getByRole("list", { name: "Доступные контрагенты" }).getByRole("button", { name: new RegExp(clientName) }).click();
  await expect(form.getByLabel("Компания", { exact: true })).toHaveValue(clientName);
  const owner = form.getByLabel("Ответственный", { exact: true });
  await expect(owner.getByRole("option", { name: "Контрольный менеджер E2E", exact: true })).toHaveAttribute("value", "2901");
  await owner.selectOption("2901");
  await expect(owner).toHaveValue("2901");
  await form.getByPlaceholder("Поставка ...").fill("Поставка для E2E");
  await form.getByRole("button", { name: "Создать" }).click();

  // открыть карточку созданной сделки (double-click: single-click открывает drawer-preview,
  // double-click — router.push на полную карточку /crm/deals/[id] с вкладкой Документы)
  await page.getByText(clientName).first().dblclick();
  await expect(page.getByText("Документы")).toBeVisible();

  const dealId = Number(new URL(page.url()).pathname.split("/").pop());
  const actor = (await page.context().cookies()).find(cookie => cookie.name === "aios_actor")?.value;
  expect(actor).toBeTruthy();
  const fixture = JSON.parse(execFileSync(process.env.E2E_PYTHON ?? "python", ["-m", "scripts.seed_invoice_e2e"], {
    cwd: resolve(process.cwd(), ".."),
    input: JSON.stringify({ deal_id: dealId, actor }),
    env: { ...process.env, AIOS_E2E_SEED: "1" }, encoding: "utf8",
  })) as { organization: number; item: number; sku: string; buyer: number; loss_reason: string };
  const profile = await page.request.post(`/api/accounting/organizations/${fixture.organization}/seller-profiles`, { data: {
    source_key: `e2e-seller-${dealId}`, expected_revision: 0, effective_from: "2026-01-01",
    currency: "BYN", address: "Synthetic seller address", account: "TEST ACCOUNT", bank: "TEST BANK",
    bik: "TEST BIK", director: "Synthetic director", evidence: "Synthetic E2E approved seller profile", confirmed: true,
  } });
  expect(profile.status(), await profile.text()).toBe(201);
  await page.getByRole("checkbox", { name: "Под заказ — без резерва", exact: true }).check();
  await configureInstallationCompany(page, fixture.organization);
  await page.getByRole("button", { name: /Сформировать/ }).click();
  await expect(page.getByLabel("Юрлицо", { exact: true })).toHaveCount(0);
  await page.getByText("Проверить принадлежность", { exact: true }).click();
  await page.getByText("Продолжить к счёту", { exact: true }).click();
  for (const [label, value] of [["Валюта", "BYN"], ["Дата счёта", "2026-09-10"], ["Действителен до", "2026-09-15"],
    [`Цена строки ${fixture.item}`, "100.00"], [`Ставка строки ${fixture.item}`, "20.00"], ["Основание цен и ставок", "Synthetic negotiated price and VAT for E2E"]]) {
    await page.getByLabel(label, { exact: true }).fill(value);
  }
  await page.getByText("Получить предпросмотр", { exact: true }).click();
  await expect(page.getByText("Всего: 240.00 BYN", { exact: true })).toBeVisible();
  const endpoint = `/api/sales/deals/${dealId}/documents`;
  const issueEndpoint = `/api/sales/deals/${dealId}/invoice-issuance-v3`;
  let originalCommand: string | null = null;
  let originalHtml = "";
  let originalId = 0;
  let issueAttempts = 0;
  let reconciliationAttempts = 0;
  await page.route(`**${issueEndpoint}`, async route => {
    if (route.request().method() !== "POST") return route.continue();
    issueAttempts += 1;
    expect(issueAttempts).toBe(1);
    originalCommand = route.request().postData();
    const response = await route.fetch();
    expect(response.status()).toBe(201);
    const issued = await response.json();
    expect(issued.version).toBe(3);
    originalId = issued.result.document.id;
    const original = await page.request.get(`/api/sales/documents/${originalId}/render`);
    expect(original.ok()).toBeTruthy();
    originalHtml = await original.text();
    await route.abort("failed");
  });
  await page.route(`**${issueEndpoint}/reconcile`, async route => {
    reconciliationAttempts += 1;
    expect(originalCommand).toBeTruthy();
    expect(route.request().postData()).toBe(originalCommand);
    await route.continue();
  });
  await page.getByRole("checkbox", { name: "Подтверждаю выпуск без резерва и проверенные данные счёта" }).check();
  await page.getByRole("button", { name: "Выпустить счёт под заказ", exact: true }).click();
  await page.getByRole("button", { name: "Сверить исходный запрос", exact: true }).click();
  await expect(page.getByRole("heading", { name: /Историческая квитанция: счёт .* выпущен/ })).toBeVisible();
  expect(issueAttempts).toBe(1);
  expect(reconciliationAttempts).toBe(1);
  const response = await page.request.get(endpoint);
  expect(response.ok()).toBeTruthy();
  const invoices = (await response.json()).filter((doc: { kind: string }) => doc.kind === "invoice");
  expect(invoices).toHaveLength(1);
  expect(invoices[0]).toMatchObject({ id: originalId, status: "issued", reserve_mode: "on_order", reserve_status: "unreserved", amount: 240 });
  expect(await (await page.request.get(`/api/sales/documents/${originalId}/render`)).text()).toBe(originalHtml);
  await page.reload();
  expect(await (await page.request.get(`/api/sales/documents/${originalId}/render`)).text()).toBe(originalHtml);
});
