import { captureAuthGeneration, isCanonicalAuthGeneration } from "@/lib/auth-generation";

type OrderScope = { organization_id: number; installation_revision: number };
type RepeatCommand = OrderScope & { request_key: string };

function positiveInteger(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0 && value <= 2_147_483_647;
}

function readCommand(key: string): RepeatCommand | null {
  const saved = sessionStorage.getItem(key);
  if (saved === null) return null;
  const value = JSON.parse(saved) as Partial<RepeatCommand> | null;
  if (!value || !positiveInteger(value.organization_id) || !positiveInteger(value.installation_revision)
    || !isCanonicalAuthGeneration(value.request_key)) {
    throw new Error("Не удалось восстановить предыдущую попытку. Проверьте список повторных сделок.");
  }
  return {
    organization_id: value.organization_id, installation_revision: value.installation_revision,
    request_key: value.request_key,
  };
}

export async function createRepeatOrder(
  sourceDealId: string,
  stillOpen: () => boolean,
  currentScope?: OrderScope,
): Promise<string | null> {
  const generation = captureAuthGeneration();
  if (!generation || !/^[1-9]\d*$/.test(sourceDealId) || !positiveInteger(Number(sourceDealId)))
    throw new Error("Откройте исходную сделку заново.");
  const current = () => stillOpen() && captureAuthGeneration() === generation;
  const key = `crm-repeat-order-v1:${generation}:${sourceDealId}`;
  let command = readCommand(key);
  if (!command) {
    let scope = currentScope;
    if (!scope) {
      const context = await fetch(`/api/sales/deals/${sourceDealId}/repeat-order-context`, { cache: "no-store" });
      const data = await context.json().catch(() => null);
      if (!current()) return null;
      if (!context.ok || !positiveInteger(data?.organization_id) || !positiveInteger(data?.installation_revision)) {
        throw new Error(typeof data?.detail === "string" ? data.detail : "Текущее юрлицо не подтверждено.");
      }
      scope = { organization_id: data.organization_id, installation_revision: data.installation_revision };
    }
    if (!current()) return null;
    command = { organization_id: scope.organization_id, installation_revision: scope.installation_revision,
      request_key: crypto.randomUUID() };
    sessionStorage.setItem(key, JSON.stringify(command));
  }
  if (!current()) return null;
  let response: Response;
  try {
    response = await fetch(`/api/sales/deals/${sourceDealId}/repeat-order`, {
      method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(command),
    });
  } catch {
    throw new Error("Ответ не получен. Нажмите «Повторить заказ» для проверки той же попытки.");
  }
  const data = await response.json().catch(() => null);
  if (!current()) return null;
  if (!response.ok) {
    if (response.status === 409 && data?.detail?.code === "repeat_order_scope_changed") {
      if (readCommand(key)?.request_key === command.request_key) sessionStorage.removeItem(key);
      throw new Error(data.detail.message);
    }
    throw new Error(typeof data?.detail === "string" ? data.detail
      : "Не удалось подтвердить сделку. Нажмите «Повторить заказ» для повторной проверки.");
  }
  if (!positiveInteger(data?.id) || String(data.id) === sourceDealId)
    throw new Error("Сделка не подтверждена. Нажмите «Повторить заказ» для проверки той же попытки.");
  sessionStorage.setItem(key, JSON.stringify({ ...command, destinationDealId: data.id }));
  return String(data.id);
}

export function acknowledgeRepeatOrder(sourceDealId: string, destinationDealId: string): void {
  const generation = captureAuthGeneration();
  if (!generation) return;
  const key = `crm-repeat-order-v1:${generation}:${sourceDealId}`;
  try {
    const saved = JSON.parse(sessionStorage.getItem(key) ?? "null");
    if (saved?.destinationDealId === Number(destinationDealId)) sessionStorage.removeItem(key);
  } catch {
    // Leave the command available if the saved record cannot be read.
  }
}
