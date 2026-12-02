import { expect, test as setup } from "@playwright/test";
import { writeFile } from "node:fs/promises";

// Единый dev-логин для всех e2e. AppShell гейтит /crm/* и /erp/*: без cookie сессии
// (aios_user) уводит на /login. Проходим экран входа как Директор (первый в списке —
// полный доступ ко всем модулям) и сохраняем httpOnly-cookie сессии в storageState,
// который переиспользуют остальные проекты — так тесты стартуют уже «вошедшими».
const authFile = "e2e/.auth/state.json";

setup("dev-логин (Директор)", async ({ page }) => {
  const backendCoverage = process.env.E2E_BACKEND_COVERAGE;
  if (backendCoverage) await writeFile(backendCoverage + ".ready", "");
  await page.goto("/login");
  await page.getByLabel("Сотрудник").selectOption("kharkovich_d");
  // Список сотрудников грузится с backend (/system/users); кнопка активна, когда
  // выбран сотрудник. По умолчанию выбран первый — Директор (полный доступ).
  const responsePromise = page.waitForResponse((response) =>
    new URL(response.url()).pathname === "/api/auth/login" && response.request().method() === "POST",
  );
  await page.getByRole("button", { name: "Войти" }).click();
  const response = await responsePromise;
  expect(response.ok(), `Dev login HTTP ${response.status()}`).toBeTruthy();
  expect((await response.json()).user?.role).toBe("director");
  // Успешный вход уводит на доску сделок — дожидаемся, чтобы cookie точно проставился
  // и гейт AppShell пропустил.
  await page.waitForURL("**/crm/deals");
  await expect(page.getByRole("button", { name: /Создать сделку/ })).toBeVisible();
  await page.context().storageState({ path: authFile });
});
