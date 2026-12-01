// Слайс 7 (варианты договора с доски): хелперы шаблонов договора (SALES-53) вынесены
// из api.ts отдельным файлом — api.ts периодически держит параллельная полоса, и общий
// файл конфликтует. Ходят через тот же /api-прокси, что и остальные клиентские вызовы
// (см. api.ts) — прокси сам пробрасывает роль из cookie и статус/тело ответа как есть.
import type { DealDoc } from "./api";

/** Активный шаблон договора (SALES-53) — выбор в мини-секции «Договор» drawer'а сделки. */
export interface ContractTemplate {
  id: number;
  code: string;
  name: string;
}

export type ContractInvoiceOption = {
  document_id: number; version: number; number: string;
  currency: "BYN" | "USD" | "EUR"; invoice_amount: string; contract_amount: string;
  scope: "invoice" | "deal";
  amount_basis: "issued_invoice_total" | "agreed_unpriced_specification";
  review_token: string;
  lines: { name: string; unit: string; quantity: string }[];
};

export type ContractInvoiceOptions = {
  requires_selection: boolean;
  options: ContractInvoiceOption[];
  empty_review_token: string | null;
};

export async function fetchContractInvoiceOptions(dealId: string, signal: AbortSignal): Promise<ContractInvoiceOptions> {
  const response = await fetch(`/api/sales/deals/${encodeURIComponent(dealId)}/contract/invoice-options`,
    { cache: "no-store", redirect: "error", signal });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new Error(typeof body?.detail === "string" ? body.detail : "Не удалось загрузить счета для договора.");
  }
  return await response.json() as ContractInvoiceOptions;
}

/** Активные шаблоны договора (GET /contract-templates). Ошибка/недоступность бэка → []. */
export async function fetchContractTemplates(): Promise<ContractTemplate[]> {
  try {
    const res = await fetch("/api/sales/contract-templates", { cache: "no-store" });
    if (!res.ok) return [];
    return (await res.json()) as ContractTemplate[];
  } catch {
    return [];
  }
}

/** Итог подготовки договора по шаблону: сообщение для тоста (симметрично DocIssueResult
 *  из api.ts) + сам документ — сразу доступен без похода в fetchDocuments, если понадобится. */
export interface PrepareContractResult {
  ok: boolean;
  message: string;
  doc?: DealDoc;
}

/**
 * Подготовить договор по шаблону (SALES-53): POST /deals/{id}/contract.
 * 409 — по сделке уже есть активный (не отклонённый) договор; читаем `detail` с бэка
 * и показываем как есть (тот же паттерн чтения detail, что deleteStage в api.ts).
 */
export async function prepareContract(
  dealId: string,
  templateCode: string,
): Promise<PrepareContractResult> {
  try {
    const res = await fetch(`/api/sales/deals/${encodeURIComponent(dealId)}/contract`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ template_code: templateCode, requested_by: "Менеджер" }),
    });
    if (!res.ok) {
      const body = (await res.json().catch(() => ({}))) as { detail?: string };
      return { ok: false, message: body.detail ?? "⚠️ Не удалось подготовить договор" };
    }
    const doc = (await res.json()) as DealDoc;
    return { ok: true, message: `✅ Договор ${doc.number} отправлен на согласование`, doc };
  } catch {
    return { ok: false, message: "⚠️ Не удалось подготовить договор" };
  }
}

/** Итог подготовки сохранённого пакета документов. */
export interface SendPackageResult {
  renderUrl?: string;
  ok: boolean;
  message: string;
}

/** Сервер подбирает и сохраняет точную пару выпущенных документов. */
export async function sendPackage(dealId: string): Promise<SendPackageResult> {
  try {
    const res = await fetch(`/api/sales/deals/${encodeURIComponent(dealId)}/send-package`, {
      method: "POST",
    });
    if (!res.ok) {
      const body = (await res.json().catch(() => ({}))) as { detail?: string };
      return { ok: false, message: body.detail ?? "⚠️ Не удалось подготовить пакет" };
    }
    const body = (await res.json()) as {
      invoice_number?: string;
      contract_number?: string;
      render_url?: string;
    };
    const documents = body.invoice_number && body.contract_number
      ? `счёт ${body.invoice_number} и договор ${body.contract_number}`
      : "счёт и договор";
    return {
      ok: true,
      message: `✅ Пакет подготовлен: ${documents}. Клиенту не отправлено.`,
      ...(body.render_url ? { renderUrl: `/api${body.render_url}` } : {}),
    };
  } catch {
    return { ok: false, message: "⚠️ Не удалось подготовить пакет" };
  }
}
