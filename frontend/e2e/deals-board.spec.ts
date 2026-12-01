import { expect, test } from "@playwright/test";

// E2E: доска сделок /crm/deals — drag-and-drop, фильтры, переключение воронки.
// Все три теста самодостаточны на пустой CI-базе (создают своё состояние или проверяют UI-состояние).
// Важно: НЕ используем waitForLoadState("networkidle") — /crm/* держит постоянный SSE.

test.describe("deals board", () => {
  test("drag-and-drop: смена стадии перетаскиванием", async ({ page }) => {
    await page.goto("/crm/deals");
    // Ждём отрисовки канбана (SSR — колонки приходят сразу, SSE не блокирует)
    const newDropzone = page.locator('[data-testid="stage-column-new"]');
    await expect(newDropzone).toBeVisible();
    // Колонка SSR-видима раньше, чем React подключит onClick; ждём границу гидрации.
    await expect(page.getByTestId("deals-client-ready")).toBeVisible();

    // Own test record only: filtering keeps it at the top without touching other deals.
    await page.getByRole("button", { name: /Создать сделку/ }).click();
    const form = page.locator("form.shadow-pop");
    await expect(form).toBeVisible();
    const number = `DND-${Date.now()}`;
    const syntheticUnp = String(100_000_000 + (Date.now() % 8_000_000) * 100 + (test.info().workerIndex % 100));
    const counterparty = await page.request.post("/api/system/mdm/counterparty", { data: {
      manual: { name: number, unp: syntheticUnp, legal_address: "Synthetic E2E buyer address" },
    } });
    expect(counterparty.status(), await counterparty.text()).toBe(201);
    await form.getByPlaceholder("CRM-2024-0200").fill(number);
    await form.getByPlaceholder("Название или УНП").fill(number);
    await form.getByRole("button", { name: "Найти", exact: true }).click();
    await form.getByRole("list", { name: "Доступные контрагенты" }).getByRole("button", { name: new RegExp(number) }).click();
    await expect(form.getByLabel("Компания", { exact: true })).toHaveValue(number);
    const owner = form.getByLabel("Ответственный", { exact: true });
    await expect(owner.getByRole("option", { name: "Контрольный менеджер E2E", exact: true })).toHaveAttribute("value", "2901");
    await owner.selectOption("2901");
    await expect(owner).toHaveValue("2901");
    await form.getByPlaceholder("Поставка ...").fill("DnD тест");
    const created = page.waitForResponse((r) => r.url().endsWith("/api/sales/deals") && r.request().method() === "POST");
    await form.getByRole("button", { name: "Создать" }).click();
    const response = await created;
    expect(response.status()).toBe(201);
    const deal = await response.json();
    expect(deal.owner_id).toBe(2901);
    expect(deal.counterparty_id).toBe((await counterparty.json()).id);
    await expect(form).not.toBeVisible();

    // The qualification stage requires a CRM contact and a dated next step.
    expect(deal.crm_client_id).toBeGreaterThan(0);
    const contact = await page.request.post(`/api/sales/clients/${deal.crm_client_id}/contacts`, { data: {
      full_name: "Контрольный контакт E2E", request_key: `contact-${number}`,
    } });
    expect(contact.status(), await contact.text()).toBe(201);
    const nextStep = await page.request.patch(`/api/sales/deals/${deal.id}`, { data: {
      next_step: "Уточнить потребность", next_step_at: new Date(Date.now() + 86_400_000).toISOString(),
    } });
    expect(nextStep.ok(), await nextStep.text()).toBeTruthy();
    await page.reload();
    await expect(page.getByTestId("deals-client-ready")).toBeVisible();
    await page.getByPlaceholder("Поиск сделок...").fill(number);

    // ПЕРВАЯ карточка в new — у верха колонки; qual-дропзона тоже видна в этом viewport.
    const firstCard = newDropzone.getByTestId(`deal-card-${deal.id}`);
    await expect(firstCard).toBeVisible();
    // Запоминаем testid чтобы найти карточку в qual после drop
    const cardTestId = await firstCard.getAttribute("data-testid");
    if (!cardTestId) throw new Error("card data-testid not found");

    // Прокрутка к первой карточке минимальна (она у верха board),
    // поэтому qual-дропзона остаётся в viewport — оба элемента видны одновременно.
    await firstCard.scrollIntoViewIfNeeded();
    const cardBox = await firstCard.boundingBox();
    if (!cardBox) throw new Error("card bounding box not found");

    const qualDropzone = page.locator('[data-testid="stage-column-qual"]');
    await expect(qualDropzone).toBeVisible();
    const qualBox = await qualDropzone.boundingBox();
    if (!qualBox) throw new Error("qual column bounding box not found");

    // Захват за заголовок, вне кнопок быстрых действий внутри карточки.
    const startX = cardBox.x + 35;
    const startY = cardBox.y + 18;
    const targetX = qualBox.x + qualBox.width / 2;
    const targetY = Math.max(qualBox.y + 50, Math.min(startY, qualBox.y + qualBox.height - 20));

    // PointerSensor: activationConstraint { distance: 8 } — двигаемся >8px вправо
    // (qual правее new), активируем drag, затем перемещаем к цели.
    await page.mouse.move(startX, startY);
    await page.mouse.down();
    await page.mouse.move(startX + 15, startY, { steps: 3 }); // >8px → активирует drag
    await page.mouse.move(targetX, targetY, { steps: 20 });
    const saved = page.waitForResponse(response => response.request().method() === "PATCH" && response.url().endsWith(`/api/sales/deals/${cardTestId.replace("deal-card-", "")}`));
    await page.mouse.up();
    const savedResponse = await saved;
    expect(savedResponse.ok(), await savedResponse.text()).toBeTruthy();

    // Проверяем собственную сделку: соседняя может иметь активный запрос отказа.
    await expect(qualDropzone.locator(`[data-testid="${cardTestId}"]`)).toBeVisible();
    await expect.poll(async () => {
      const response = await page.request.get(`/api/sales/deals/${deal.id}`);
      expect(response.ok()).toBe(true);
      return (await response.json()).stage;
    }).toBe("qual");
    await page.reload();
    await page.getByPlaceholder("Поиск сделок...").fill(number);
    await expect(page.getByTestId("stage-column-qual").getByTestId(`deal-card-${deal.id}`)).toBeVisible();
  });

  test("фильтры: приоритет и «Только висяки»", async ({ page }) => {
    await page.goto("/crm/deals");
    await expect(page.locator('[data-testid="stage-column-new"]')).toBeVisible();

    // Открываем панель фильтров. Якорь ^: у пустой отфильтрованной доски есть кнопка
    // «Сбросить фильтры» — substring-матч по имени дал бы strict mode violation.
    await page.getByRole("button", { name: /^Фильтры/ }).click();

    // Кнопки приоритета появляются — ждём «Высокий»
    const highBtn = page.getByRole("button", { name: "Высокий", exact: true });
    await expect(highBtn).toBeVisible();

    // Выбираем «Высокий» → кнопка получает bg-accent-soft
    await highBtn.click();
    await expect(page).toHaveURL(/priority=/);
    expect(new URL(page.url()).searchParams.get("priority")).toBe("Высокий");

    // Мульти-выбор (b7878fe): меню НЕ закрылось — сбрасываем в «Все» без переоткрытия.
    // «Все» есть в каждой секции (Приоритет/Ответственный/Внимание) — первый и есть приоритет.
    await page.getByRole("button", { name: "Все", exact: true }).first().click();
    await expect(page).not.toHaveURL(/priority=/);

    // Закрываем меню «Готово» — иначе фикс-бэкдроп меню перехватит клик по «Висяки».
    await page.getByRole("button", { name: "Готово" }).click();

    // Тогл «Только висяки»: неактивен (border-line) → активен (border-amber-400) → неактивен
    const stuckBtn = page.getByRole("button", { name: "Висяки" });
    await expect(stuckBtn).not.toHaveClass(/border-amber-400/);
    await stuckBtn.click();
    await expect(stuckBtn).toHaveClass(/border-amber-400/);
    await stuckBtn.click();
    await expect(stuckBtn).not.toHaveClass(/border-amber-400/);
  });

  test("переключение воронки", async ({ page }) => {
    await page.goto("/crm/deals");
    await expect(page.locator('[data-testid="stage-column-new"]')).toBeVisible();

    // Проверяем сколько воронок возвращает бэк (через Next.js proxy, с куками сессии страницы).
    // FunnelTabs рендерит null при ≤1 воронке (funnel-tabs.tsx:51) — в этом случае скипаем.
    const resp = await page.request.get("/api/sales/funnels");
    expect(resp.ok()).toBe(true);
    const funnels: Array<{ code: string; title: string; active_deals: number }> = await resp.json();
    expect(funnels.length).toBeGreaterThanOrEqual(2);

    // Находим кнопку второй воронки (FunnelTabs рендерит их как <button> с title)
    const second = funnels[1];
    const funnelSelect = page.getByRole("combobox", { name: "Воронка" });
    await expect(funnelSelect).toBeVisible();
    await funnelSelect.selectOption(second.code);

    // URL обновляется с параметром funnel= (router.replace в FunnelTabs)
    await expect(page).toHaveURL(/funnel=/);
    expect(new URL(page.url()).searchParams.get("funnel")).toBe(second.code);
    // SSR-страница перезагружает доску (key={activeFunnel} в page.tsx меняет стейт)
    await expect(page.locator('[data-testid^="stage-column-"]').first()).toBeVisible();
  });
});
