import { randomUUID } from "node:crypto";
import { serverStepInstant } from "../src/lib/board";
import { configureInstallationCompany } from "./installation-company";
import { expect, test } from "@playwright/test";

const targetFunnel = "repeat_clients";
const targetStage = "rp_request";

function cardTemplate(stage: number) {
  return {
    blocks: [
      { id: "header", label: "Основное" },
      { id: "next", label: "Следующий шаг" },
    ],
    fields: [
      { id: "title", label: "Название", block: "header", type: "text", rule: { mode: "required" } },
      {
        id: "nextStep", label: "Следующий шаг", block: "next", type: "text",
        rule: { mode: "required", stages: [stage], require_task: true },
      },
      ...[
        ["nextTask", "Задача", "list"],
        ["nextStatus", "Статус задачи", "choice"],
        ["nextDue", "Срок задачи", "datetime-local"],
        ["nextAssignee", "Исполнитель", "list"],
        ["dealOutcome", "Итог сделки", "choice"],
        ["nextOperation", "Операция", "choice"],
        ["nextReason", "Причина результата", "text"],
      ].map(([id, label, type]) => ({ id, label, block: "next", type })),
    ],
  };
}

function minskMinuteAt(epochMs: number) {
  return new Intl.DateTimeFormat("sv-SE", {
    timeZone: "Europe/Minsk",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).format(new Date(epochMs)).replace(" ", "T");
}

test("перевод сделки: просроченную связанную задачу обновляем на телефоне без дубля", {
  tag: "@postgres-invoice",
}, async ({ page, context, browser, baseURL }) => {
  test.setTimeout(180_000);

  const suffix = randomUUID();
  let boardScope: { organization_id: number; installation_revision: number } | null = null;
  const director = await browser.newContext({ baseURL, storageState: "e2e/.auth/state.json" });
  try {
    const setup = await director.newPage();
    const organizationReply = await setup.request.post("/api/accounting/organizations", {
      data: {
        name: `Transfer E2E ${suffix}`,
        unp: String(100_000_000 + Math.floor(Math.random() * 900_000_000)),
      },
    });
    expect(organizationReply.status(), await organizationReply.text()).toBe(201);
    const organization = await organizationReply.json();
    await configureInstallationCompany(setup, organization.id);

    const installationReply = await setup.request.get("/api/system/installation-organization");
    expect(installationReply.ok(), await installationReply.text()).toBeTruthy();
    const installation = await installationReply.json();
    boardScope = { organization_id: organization.id, installation_revision: installation.revision };

    const columnsReply = await setup.request.get(
      `/api/sales/organizations/${organization.id}/crm-config/board-columns/${targetFunnel}?installation_revision=${installation.revision}`,
    );
    expect(columnsReply.ok(), await columnsReply.text()).toBeTruthy();
    const columns = await columnsReply.json();
    const stage = columns.columns.find((row: { code: string }) => row.code === targetStage);
    expect(Number.isSafeInteger(stage?.stage_id) && stage.stage_id > 0).toBeTruthy();

    const templateReply = await setup.request.put(
      `/api/sales/organizations/${organization.id}/crm-config/templates/deal?installation_revision=${installation.revision}&funnel=${targetFunnel}`,
      { data: { expected_version: 0, reason: "Synthetic transfer expiry E2E", template: cardTemplate(stage.stage_id) } },
    );
    expect(templateReply.status(), await templateReply.text()).toBe(200);
  } finally {
    await director.close();
  }

  await context.clearCookies();
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/login");
  await page.getByLabel("Сотрудник").selectOption("e2e_owner");
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(page).not.toHaveURL(/\/login/);

  const clientReply = await page.request.post("/api/sales/clients", {
    data: { name: `Transfer client ${suffix}`, request_key: randomUUID() },
  });
  expect(clientReply.status(), await clientReply.text()).toBe(201);
  const client = await clientReply.json();

  expect(boardScope).not.toBeNull();
  const dealReply = await page.request.post("/api/sales/deals", {
    data: {
      number: `TRANSFER-${suffix}`,
      title: "Synthetic repeat order",
      counterparty: client.name,
      crm_client_id: client.id,
      owner_id: 2901,
      amount: 1200,
      probability: 37,
      funnel: "new_clients",
      stage: "new",
      board_scope: {
        organization_id: boardScope!.organization_id,
        installation_revision: boardScope!.installation_revision,
        request_key: randomUUID(),
      },
    },
  });
  expect(dealReply.status(), await dealReply.text()).toBe(201);
  const deal = await dealReply.json();
  const dealPath = `/api/sales/deals/${deal.id}`;
  const writes: string[] = [];
  page.on("request", request => {
    const pathname = new URL(request.url()).pathname;
    const method = request.method();
    if (pathname.startsWith(`${dealPath}/`) && ["POST", "PATCH"].includes(method)) {
      writes.push(`${method} ${pathname.slice(dealPath.length)}`);
    } else if (pathname === dealPath && method === "PATCH") {
      writes.push(`${method} /deal`);
    }
  });

  await page.goto(`/crm/deals/${deal.id}`);
  await page.getByTitle("Редактировать сделку").click();
  await page.getByRole("button", { name: "Перевести в другую воронку" }).click();
  const dialog = page.getByRole("dialog", { name: "Перевести сделку" });
  await expect(dialog).toBeVisible();
  await expect(dialog.getByText(`Сделка № ${deal.number}`, { exact: true })).toBeVisible();
  await dialog.getByLabel("Целевая воронка").selectOption(targetFunnel);
  await dialog.getByLabel("Целевой этап").selectOption(targetStage);
  await expect(dialog.getByRole("button", { name: "Создать связанную задачу" })).toBeVisible();
  await expect(dialog.getByText("Количество образцов", { exact: true })).toHaveCount(0);

  const dueEpoch = Math.ceil((Date.now() + 30_000) / 60_000) * 60_000;
  await dialog.getByLabel("Следующий шаг", { exact: true }).fill("Позвонить по повторному заказу");
  await dialog.getByLabel("Срок по Минску").fill(minskMinuteAt(dueEpoch));
  const createdTask = page.waitForResponse(response =>
    response.request().method() === "POST" && response.url().endsWith(`${dealPath}/next-step-task-commands`));
  await dialog.getByRole("button", { name: "Создать связанную задачу" }).click();
  expect((await createdTask).status()).toBe(201);

  const tasksReply = await page.request.get(`${dealPath}/tasks`);
  expect(tasksReply.ok(), await tasksReply.text()).toBeTruthy();
  const createdTasks = await tasksReply.json();
  expect(createdTasks).toHaveLength(1);
  const linkedTask = createdTasks[0];
  expect(linkedTask.assignee_id).toBe(2901);
  expect(linkedTask.deal_id).toBe(deal.id);
  expect(linkedTask.crm_links).toContainEqual(expect.objectContaining({ deal_id: deal.id }));
  const storedDueEpoch = serverStepInstant(linkedTask.due_at);
  expect(storedDueEpoch).not.toBeNull();
  expect(storedDueEpoch).toBe(dueEpoch);
  expect(storedDueEpoch).toBeGreaterThan(Date.now());

  const viewport = page.viewportSize();
  expect(viewport).not.toBeNull();
  const dialogBox = await dialog.boundingBox();
  expect(dialogBox).not.toBeNull();
  expect(dialogBox!.x).toBeGreaterThanOrEqual(0);
  expect(dialogBox!.x + dialogBox!.width).toBeLessThanOrEqual(viewport!.width);
  expect(dialogBox!.y + dialogBox!.height).toBeLessThanOrEqual(viewport!.height);
  for (const name of ["Отмена", "Перевести сделку"]) {
    const button = dialog.getByRole("button", { name, exact: true });
    await expect(button).toBeVisible();
    const box = await button.boundingBox();
    expect(box).not.toBeNull();
    expect(box!.y).toBeGreaterThanOrEqual(0);
    expect(box!.y + box!.height).toBeLessThanOrEqual(viewport!.height);
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBeTruthy();

  await page.waitForTimeout(Math.max(0, storedDueEpoch - Date.now() + 1500));
  const beforeRetryWrites = writes.length;
  await dialog.getByRole("button", { name: "Перевести сделку", exact: true }).click();
  await expect(dialog.getByText("Срок задачи прошёл. Укажите новый срок по Минску.", { exact: true })).toBeVisible();
  expect(writes).toHaveLength(beforeRetryWrites);

  const expiredPreviewReply = await page.request.get(
    `${dealPath}/funnel-transition?funnel=${targetFunnel}&stage=${targetStage}`,
  );
  expect(expiredPreviewReply.ok(), await expiredPreviewReply.text()).toBeTruthy();
  const expiredPreview = await expiredPreviewReply.json();
  expect(expiredPreview.renewable_task_id).toBe(linkedTask.id);

  const renewedEpoch = Math.ceil((Date.now() + 60_000) / 60_000) * 60_000;
  await dialog.getByLabel("Срок по Минску").fill(minskMinuteAt(renewedEpoch));
  const renewed = page.waitForResponse(response =>
    response.request().method() === "PATCH" && response.url().endsWith(`${dealPath}/funnel-transition/task-deadline`));
  await dialog.getByRole("button", { name: "Обновить срок задачи", exact: true }).click();
  expect((await renewed).status()).toBe(200);
  expect(writes.slice(beforeRetryWrites)).toEqual(["PATCH /funnel-transition/task-deadline"]);

  const afterRenewalTasks = await (await page.request.get(`${dealPath}/tasks`)).json();
  expect(afterRenewalTasks).toHaveLength(1);
  expect(afterRenewalTasks[0].id).toBe(linkedTask.id);
  expect(serverStepInstant(afterRenewalTasks[0].due_at)).toBe(renewedEpoch);
  const renewedDeal = await (await page.request.get(dealPath)).json();
  expect(renewedDeal.funnel).toBe("new_clients");
  expect(renewedDeal.stage).toBe("new");

  const transferred = page.waitForResponse(response =>
    response.request().method() === "PATCH" && new URL(response.url()).pathname === dealPath);
  await dialog.getByRole("button", { name: "Перевести сделку", exact: true }).click();
  expect((await transferred).status()).toBe(200);
  await expect(dialog).toHaveCount(0);

  const finalDealReply = await page.request.get(dealPath);
  expect(finalDealReply.ok(), await finalDealReply.text()).toBeTruthy();
  const finalDeal = await finalDealReply.json();
  expect(finalDeal.funnel).toBe(targetFunnel);
  expect(finalDeal.stage).toBe(targetStage);
  expect(finalDeal.probability).toBe(37);
  expect(finalDeal.next_step_task.id).toBe(linkedTask.id);
  const finalTasksReply = await page.request.get(`${dealPath}/tasks`);
  expect(finalTasksReply.ok(), await finalTasksReply.text()).toBeTruthy();
  const finalTasks = await finalTasksReply.json();
  expect(finalTasks).toHaveLength(1);
  expect(finalTasks[0].id).toBe(linkedTask.id);
  expect(finalTasks[0].assignee_id).toBe(2901);
  expect(finalTasks[0].crm_links).toContainEqual(expect.objectContaining({ deal_id: deal.id }));
  expect(serverStepInstant(finalTasks[0].due_at)).toBe(renewedEpoch);
  expect(writes).toEqual([
    "POST /next-step-task-commands",
    "PATCH /funnel-transition/task-deadline",
    "PATCH /deal",
  ]);
});
