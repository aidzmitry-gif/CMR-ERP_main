import type { DealTransitionSnapshot } from "./board";
import type { DealFunnelStepTarget } from "./deal-card-step";
import type { DealCardRules } from "./types";

export type TransferPreview = DealFunnelStepTarget & {
  deal_id: number;
  expected_transition: DealTransitionSnapshot;
  expected_edit_token: string;
  target_stage_title: string;
  target_card_rules: DealCardRules | null;
  renewable_task_id: number | null;
  renewal_principal: string | null;
};

export type TransferDealRead = DealTransitionSnapshot & {
  id: number;
  card_edit_token: string;
  card_rules: DealCardRules | null;
  next_step_task: { id: number; fingerprint?: string } | null;
} & Record<string, unknown>;

export class TransferRequestError extends Error {
  constructor(readonly status: number, message: string, readonly field?: string) { super(message); }
}

export async function transferRequest<T>(path: string, body?: Record<string, unknown>, signal?: AbortSignal): Promise<T> {
  const timeout = AbortSignal.timeout(10_000);
  const response = await fetch(path, {
    cache: "no-store", signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    ...(body === undefined ? {} : { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
  });
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) {
    const detail = data?.detail;
    throw new TransferRequestError(response.status,
      (typeof detail === "string" && detail) || (typeof detail?.message === "string" && detail.message)
      || "Не удалось подтвердить действие. Проверьте текущие данные сделки.", detail?.fieldId);
  }
  return data as T;
}

export function transferTarget(preview: TransferPreview): DealFunnelStepTarget {
  const { target_funnel, target_stage, target_stage_id, target_card_rule_version } = preview;
  return { target_funnel, target_stage, target_stage_id, target_card_rule_version };
}

export async function readTransferPreview(path: string, id: string, funnel: string, stage: string, signal?: AbortSignal) {
  const params = new URLSearchParams({ funnel, stage });
  const preview = await transferRequest<TransferPreview>(`${path}?${params}`, undefined, signal);
  if (preview.deal_id !== Number(id) || preview.target_funnel !== funnel || preview.target_stage !== stage
    || !Number.isSafeInteger(preview.target_stage_id) || preview.target_stage_id <= 0
    || !Number.isSafeInteger(preview.target_card_rule_version) || preview.target_card_rule_version < 0
    || !/^[0-9a-f]{64}$/.test(preview.expected_edit_token) || preview.expected_transition?.version !== 1) {
    throw new Error("Получены данные другой сделки или этапа. Обновите требования.");
  }
  return preview;
}

export async function readTransferBasis(dealPath: string, id: string, funnel: string, stage: string,
  source: Pick<DealTransitionSnapshot, "funnel" | "stage">, signal?: AbortSignal) {
  const [preview, deal] = await Promise.all([
    readTransferPreview(`${dealPath}/funnel-transition`, id, funnel, stage, signal),
    transferRequest<TransferDealRead>(dealPath, undefined, signal),
  ]);
  if (deal.id !== Number(id) || deal.card_edit_token !== preview.expected_edit_token
    || deal.funnel !== preview.expected_transition.funnel || deal.stage !== preview.expected_transition.stage) {
    throw new TransferRequestError(409, "Сделка изменилась. Обновите требования.");
  }
  if (deal.funnel !== source.funnel || deal.stage !== source.stage) {
    throw new TransferRequestError(409, "Сделка уже на другом этапе. Закройте окно и проверьте карточку.");
  }
  return { preview, deal };
}
