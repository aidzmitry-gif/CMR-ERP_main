import { isoInstantMicros } from "./api";
import { captureAuthGeneration } from "./auth-generation";
import { canonicalUtc, sha256Hex } from "./deal-next-step-command-api";

import type { DealCustomUpdate } from "@/lib/types";

export type DealCardStepFields = {
  custom_update?: DealCustomUpdate;
  title?: string;
  amount?: number;
  deal_date?: string;
  expected_close_date?: string | null;
  probability?: number | null;
  priority?: string;
  ship_deadline?: string | null;
  penalty_rate_pct?: number | null;
  penalty_cap_pct?: number | null;
  penalty_terms?: string | null;
};

type StepSnapshot = {
  owner_id: number | null;
  funnel: string;
  stage: string;
  next_step: string | null;
  next_step_at: string | null;
  next_step_at_provenance: "unknown" | "not_applicable";
};

export type DealCardStepScope = {
  organization_id: number;
  installation_revision: number;
};

export type DealFunnelStepTarget = {
  target_funnel: string;
  target_stage: string;
  target_stage_id: number;
  target_card_rule_version: number;
};

export type DealCardStepAttempt = {
  path: string;
  key: string;
  commandHash: string;
  scope: DealCardStepScope;
  actor: string;
  nextStep: string;
  dueAt: string;
  ownerId: number | null;
  session: string | null;
  expectedStage: string;
};

export type DealCardStepReplay = DealCardStepAttempt & { bodyJson: string };

type StepReceipt = DealCardStepScope & {
  version: number;
  state: string;
  request_key: string;
  command_hash: string;
  deal_id: number;
  actor: string;
  after: { next_step: string; owner_id: number; next_step_at: string; stage: string };
  task: { id: number; deal_id: number; link_deal_id: number; title: string;
    assignee_id: number; due_at: string; status: string; kind: string };
};

type StepContext = DealCardStepScope & {
  version: number;
  state: string;
  request_key: string;
  deal_id: number;
  current_principal: string;
  current_task_id: number | null;
  current_task_fingerprint: string | null;
  snapshot: StepSnapshot;
  receipt?: StepReceipt | null;
};

export type DealCardStepSave<Attempt = DealCardStepAttempt> =
  | { state: "saved" }
  | { state: "rejected"; message: string; fieldId?: string; status?: number }
  | { state: "unconfirmed"; attempt: Attempt };

const REQUEST_TIMEOUT = 10_000;

async function loadContext(attempt: Pick<DealCardStepAttempt, "path" | "key" | "scope">): Promise<StepContext> {
  const { scope } = attempt;
  const params = new URLSearchParams({
    version: "5", organization_id: String(scope.organization_id), installation_revision: String(scope.installation_revision),
  });
  const response = await fetch(`${attempt.path}/${attempt.key}?${params}`, {
    cache: "no-store", signal: AbortSignal.timeout(REQUEST_TIMEOUT),
  });
  if (!response.ok) throw new Error("Не удалось сверить текущую задачу сделки.");
  const context = await response.json() as StepContext;
  if (context?.version !== 5 || context.request_key !== attempt.key
    || !attempt.path.endsWith(`/${context.deal_id}/next-step-task-commands`)
    || context.organization_id !== scope.organization_id || context.installation_revision !== scope.installation_revision
    || !/^app_user:[1-9]\d*$/.test(context.current_principal)) {
    throw new Error("Сервер вернул другой контекст сделки. Обновите карточку.");
  }
  return context;
}

function matchesReceipt(attempt: DealCardStepAttempt, receipt?: StepReceipt | null): boolean {
  const expected = isoInstantMicros(attempt.dueAt);
  return expected !== null && !!receipt && receipt.version === 5 && receipt.state === "committed" && receipt.request_key === attempt.key
    && attempt.path.endsWith(`/${receipt.deal_id}/next-step-task-commands`)
    && receipt.command_hash === attempt.commandHash
    && receipt.organization_id === attempt.scope.organization_id
    && receipt.installation_revision === attempt.scope.installation_revision && receipt.actor === attempt.actor
    && receipt.after?.next_step === attempt.nextStep && receipt.after.owner_id === attempt.ownerId
    && receipt.after.stage === attempt.expectedStage
    && typeof receipt.after.next_step_at === "string" && isoInstantMicros(receipt.after.next_step_at) === expected
    && Number.isSafeInteger(receipt.task?.id) && receipt.task.id > 0 && receipt.task.kind === "other"
    && receipt.task.status === "open" && receipt.task.deal_id === receipt.deal_id
    && receipt.task.link_deal_id === receipt.deal_id && receipt.task.title === `Следующий шаг: ${attempt.nextStep}`
    && receipt.task.assignee_id === attempt.ownerId && typeof receipt.task.due_at === "string"
    && isoInstantMicros(receipt.task.due_at) === expected;
}

export async function reconcileDealCardStep<T extends DealCardStepAttempt>(attempt: T): Promise<DealCardStepSave<T>> {
  try {
    if (captureAuthGeneration() === attempt.session) {
      const context = await loadContext(attempt);
      if (captureAuthGeneration() === attempt.session && context.current_principal === attempt.actor
        && context.state === "committed" && matchesReceipt(attempt, context.receipt)) {
        return { state: "saved" };
      }
    }
  } catch {
    // The stored request key remains the only basis for a further read.
  }
  return { state: "unconfirmed", attempt };
}

export async function saveDealCardStep(input: {
  dealId: string;
  scope: DealCardStepScope;
  editToken: string;
  ruleVersion: number;
  taskId: number | null;
  taskFingerprint: string | null;
  ownerId: number | null;
  counterpartyId: number | null;
  nextStep: string;
  dueAt: string;
  reason: string;
  fields?: DealCardStepFields;
  prepareTenderSubmission?: boolean;
  prepareFunnelTransition?: DealFunnelStepTarget;
  session: string | null;
}): Promise<DealCardStepSave<DealCardStepReplay>> {
  const { scope } = input;
  const key = crypto.randomUUID();
  const path = `/api/sales/deals/${input.dealId}/next-step-task-commands`;
  const context = await loadContext({ path, key, scope });
  if (captureAuthGeneration() !== input.session) throw new Error("Сеанс изменился. Откройте форму заново.");
  if (context.state !== "not_observed" || !context.snapshot || context.current_task_id !== input.taskId
    || context.current_task_fingerprint !== input.taskFingerprint) {
    throw new Error("Следующий шаг уже изменился. Проверьте карточку перед сохранением.");
  }
  const snapshot = context.snapshot;
  const fields = input.fields ? {
    ...input.fields,
    ...(input.fields.amount !== undefined ? { amount: String(input.fields.amount) } : {}),
    ...(input.fields.penalty_rate_pct != null ? { penalty_rate_pct: String(input.fields.penalty_rate_pct) } : {}),
    ...(input.fields.penalty_cap_pct != null ? { penalty_cap_pct: String(input.fields.penalty_cap_pct) } : {}),
  } : null;
  const body = {
    version: 5, kind: "other", request_key: key, ...scope, expected_principal: context.current_principal,
    expected_owner_id: snapshot.owner_id, expected_funnel: snapshot.funnel, expected_stage: snapshot.stage,
    expected_next_step: snapshot.next_step, expected_next_step_at: snapshot.next_step_at,
    expected_next_step_at_provenance: snapshot.next_step_at_provenance,
    expected_task_id: input.taskId, expected_task_fingerprint: input.taskFingerprint, expected_edit_token: input.editToken, expected_rule_version: input.ruleVersion,
    next_step: input.nextStep, next_step_at: canonicalUtc(input.dueAt), reason: input.reason || null,
    owner_id: input.ownerId, counterparty_id: input.counterpartyId, fields,
    ...(input.prepareTenderSubmission ? { prepare_tender_submission: true } : {}),
    ...(input.prepareFunnelTransition ? { prepare_funnel_transition: input.prepareFunnelTransition } : {}),
  };
  const commandHash = await sha256Hex({ deal_id: context.deal_id, ...body });
  if (captureAuthGeneration() !== input.session) throw new Error("Сеанс изменился. Откройте форму заново.");
  const bodyJson = JSON.stringify(body);
  const attempt: DealCardStepReplay = {
    path, key, commandHash, scope, actor: context.current_principal, nextStep: body.next_step, dueAt: body.next_step_at,
    ownerId: input.ownerId ?? snapshot.owner_id, session: input.session, expectedStage: snapshot.stage, bodyJson,
  };
  return postCardStep(attempt, bodyJson);
}

async function postCardStep<T extends DealCardStepAttempt>(attempt: T, bodyJson: string): Promise<DealCardStepSave<T>> {
  try {
    const response = await fetch(attempt.path, {
      method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
      body: bodyJson, signal: AbortSignal.timeout(REQUEST_TIMEOUT),
    });
    if (response.ok && matchesReceipt(attempt, await response.json() as StepReceipt)) return { state: "saved" };
    if ([400, 401, 403, 404, 409, 422].includes(response.status)) {
      const result = await response.json() as { detail?: string | { code?: string; message?: string; fieldId?: string } };
      if (typeof result.detail === "object" && result.detail?.code === "next_step_commit_unconfirmed") {
        return reconcileDealCardStep(attempt);
      }
      const detail = typeof result.detail === "string" ? result.detail : result.detail?.message;
      const fieldId = typeof result.detail === "object" ? result.detail?.fieldId : undefined;
      return { state: "rejected", message: detail || "Проверьте введённые данные и обязательные поля.", fieldId, status: response.status };
    }
  } catch {
    // A response may be lost after commit. Check the exact receipt.
  }
  return reconcileDealCardStep(attempt);
}

export async function retryDealCardStep(attempt: DealCardStepReplay): Promise<DealCardStepSave<DealCardStepReplay>> {
  const match = attempt.path.match(/^\/api\/sales\/deals\/([1-9]\d*)\/next-step-task-commands$/);
  if (!match || !/^[0-9a-f]{64}$/.test(attempt.commandHash)) {
    return { state: "rejected", message: "Черновик шага изменился. Откройте сделку заново." };
  }
  const dealId = Number(match[1]);
  if (!Number.isSafeInteger(dealId)) {
    return { state: "rejected", message: "Черновик шага изменился. Откройте сделку заново." };
  }

  let body: Record<string, unknown>;
  try {
    body = JSON.parse(attempt.bodyJson) as Record<string, unknown>;
  } catch {
    return { state: "rejected", message: "Черновик шага изменился. Откройте сделку заново." };
  }
  if (body.version !== 5 || body.kind !== "other" || body.request_key !== attempt.key
    || body.organization_id !== attempt.scope.organization_id
    || body.installation_revision !== attempt.scope.installation_revision
    || body.expected_principal !== attempt.actor || body.expected_stage !== attempt.expectedStage
    || body.next_step !== attempt.nextStep || body.next_step_at !== attempt.dueAt
    || (body.owner_id !== null && body.owner_id !== attempt.ownerId)
    || await sha256Hex({ deal_id: dealId, ...body }) !== attempt.commandHash) {
    return { state: "rejected", message: "Черновик шага изменился. Откройте сделку заново." };
  }
  if (captureAuthGeneration() !== attempt.session) return { state: "unconfirmed", attempt };

  const current = await reconcileDealCardStep(attempt);
  if (current.state === "saved" || captureAuthGeneration() !== attempt.session) return current;
  return postCardStep(attempt, attempt.bodyJson);
}
