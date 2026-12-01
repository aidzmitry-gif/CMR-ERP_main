import type { DealNextStepSnapshotV3 } from "@/lib/deal-next-step-command-api";

export type WorkView = "todo" | "planned";
export type WorkScope = { organization_id: number; installation_revision: number };
export type WorkOrderKey = { priority: number; due: string | null };
export type WorkLocation = { view: WorkView; page: number };
export type WorkQuery = WorkLocation & { search: string; dealId?: number; mobile?: "list" | "action" };

export type WorkInvoiceRef = { document_id: number; document_version: number; currency: string };
export type WorkInvoice = WorkInvoiceRef & {
  number: string;
  amount: string;
  original_amount?: string;
  fixed_payment_term: { due_on: string; basis: string } | null;
  overdue_days: number | null;
  last_own_promise: { amount: string; promised_on: string } | null;
};

export type WorkDeal = {
  book_bound?: boolean;
  deal_id: number;
  deal_number: string;
  title: string;
  client: string;
  stage_title: string;
  new_deal: boolean;
  next_step: string | null;
  next_step_due: string | null;
  next_step_task: { id: number; assignee_name: string | null } | null;
  step_status: "missing" | "unverified" | "overdue" | "today" | "future";
  handled_today: boolean;
  draft_outcome?: WorkOutcome | null;
  open_invoices: WorkInvoice[];
};

export type WorkQueue = WorkScope & WorkLocation & {
  date: string;
  employee_id: number;
  page_size: number;
  total: number;
  todo: number;
  planned: number;
  planned_today: number;
  handled_today: number;
  located_deal_id: number | null;
  alternate_location: WorkLocation | null;
  successor: { deal_id: number; page: number; wrapped: boolean; order?: WorkOrderKey | null } | null;
  successor_order?: WorkOrderKey | null;
  invoice_balance_access: "available" | "unavailable";
  payment_due_status: "unverified" | "partial" | "confirmed";
  rows: WorkDeal[];
};

export type WorkOutcome = "no_answer" | "quote" | "agreed" | "promise" | "refusal";
export const contactLabels: Record<WorkOutcome, string> = {
  no_answer: "Не ответил", quote: "Ждёт предложение", agreed: "Согласовал",
  promise: "Обещал оплатить", refusal: "Отказ",
};
export type WorkContact =
  | { outcome: "no_answer" | "quote" | "agreed"; note: string | null }
  | (WorkInvoiceRef & { outcome: "promise"; note: string | null; amount: string; promised_on: string });

export type WorkDraft = {
  next_step: string;
  next_step_at: string;
  note: string;
  promise_invoice?: WorkInvoiceRef;
  promise_date: string;
  promise_amount: string;
  refusal_reason: string;
  refusal_confirmed: boolean;
  refusal_comment?: string;
};

export type WorkDraftVersion = { outcome: WorkOutcome; revision: number; content: WorkDraft | null };
export type WorkDraftContext = WorkScope & {
  deal_id: number; principal: string; work_day: string; drafts: WorkDraftVersion[];
  refusal_undo?: boolean;
};

type WorkIdentity = WorkScope & { deal_id: number; request_key: string; version: 4 };
export type WorkReceipt = WorkIdentity & {
  state: "committed"; actor: string; contact: WorkContact;
  task: { deal_id: number; title: string; due_at: string };
};
type WorkContext = WorkIdentity & {
  state: "not_observed" | "committed";
  current_principal: string;
  snapshot: DealNextStepSnapshotV3;
  receipt: WorkReceipt | null;
};

export type WorkCommand = WorkIdentity & {
  expected_principal: string;
  expected_owner_id: number | null;
  expected_funnel: string;
  expected_stage: string;
  expected_next_step: string | null;
  expected_next_step_at: string | null;
  expected_next_step_at_provenance: DealNextStepSnapshotV3["next_step_at_provenance"];
  next_step: string;
  next_step_at: string;
  contact: WorkContact;
  draft: { work_day: string; revision: number };
};

export type WorkHistory = WorkScope & {
  page: number;
  page_size: number;
  total: number;
  principal?: string;
  rows: {
    request_key: string;
    deal_id: number;
    deal_number: string;
    client: string;
    saved_by: string;
    saved_at: string;
    contact: WorkContact | { outcome: "refusal"; reason: string; note: string | null };
    next_step: string | null;
    next_step_due: string | null;
    can_undo?: boolean;
    undone_at?: string;
    work_day?: string;
  }[];
};

export type WorkUndoTarget = WorkScope & {
  deal_id: number;
  request_key: string;
  expected_principal: string;
  kind?: "refusals";
};

type WorkUndoResult = WorkScope & {
  deal_id: number;
  request_key: string;
  undone_at: string;
  draft_work_day: string;
  draft_revision: number;
  replayed: boolean;
};

export class SalesWorkError extends Error {
  constructor(message: string, readonly status?: number) { super(message); }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`/api/sales${path}`, { cache: "no-store", ...init });
  } catch {
    throw new SalesWorkError("Сервер недоступен. Повторите попытку.");
  }
  const body: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = (body as { detail?: unknown } | null)?.detail;
    const ruleMessage = detail && typeof detail === "object" && "message" in detail ? detail.message : null;
    const message = typeof detail === "string" ? detail : ruleMessage;
    throw new SalesWorkError(
      typeof message === "string" ? message : `Не удалось выполнить действие (${response.status}).`, response.status,
    );
  }
  if (!body || typeof body !== "object" || Array.isArray(body)) {
    throw new SalesWorkError("Сервер вернул неполный ответ. Проверьте результат перед повтором.");
  }
  return body as T;
}

function json(method: "POST" | "PUT", body: object): RequestInit {
  return { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
}

export function sameWorkScope(left: WorkScope, right: WorkScope): boolean {
  return left.organization_id === right.organization_id && left.installation_revision === right.installation_revision;
}

export function workQueue(query: WorkQuery) {
  const params = new URLSearchParams({ view: query.view, search: query.search, page: String(query.page) });
  if (query.dealId) params.set("locate_deal_id", String(query.dealId));
  return request<WorkQueue>(`/work/queue?${params}`);
}

export function workSuccessor(
  query: WorkQuery & { dealId: number }, visited: number[], replacement?: { order?: WorkOrderKey | null },
) {
  return request<WorkQueue>("/work/queue/continuation", json("POST", {
    current_deal_id: query.dealId, view: query.view, page: query.page, search: query.search, visited_deal_ids: visited,
    ...(replacement ? { replace_missing: true, successor_order: replacement.order } : {}),
  }));
}

export function workHistory(page: number) {
  return request<WorkHistory>(`/work/history?page=${page}`);
}

export async function undoWorkContact(target: WorkUndoTarget) {
  const { deal_id, request_key, kind = "contacts", ...scope } = target;
  const result = await request<WorkUndoResult>(`/work/deals/${deal_id}/${kind}/${request_key}/undo`, json("POST", scope));
  if (!sameWorkScope(result, scope) || result.deal_id !== deal_id || result.request_key !== request_key
      || !Number.isFinite(Date.parse(result.undone_at)) || !Number.isSafeInteger(result.draft_revision)) {
    throw new SalesWorkError("Сервер не подтвердил отмену этого контакта. Повторите проверку.");
  }
  return result;
}

export async function workDrafts(dealId: number, scope: WorkScope, date: string) {
  const result = await request<WorkDraftContext>(`/work/drafts/${dealId}?work_day=${date}`);
  if (!sameWorkScope(result, scope) || result.deal_id !== dealId || result.work_day !== date
      || !/^app_user:[1-9]\d*$/.test(result.principal) || !Array.isArray(result.drafts)) {
    throw new SalesWorkError("Сотрудник, сделка или юрлицо изменились. Откройте сделку заново.");
  }
  return result;
}

export async function saveWorkDraft(context: WorkDraftContext, outcome: WorkOutcome, revision: number, content: Partial<WorkDraft>) {
  const result = await request<WorkDraftVersion>(
    `/work/drafts/${context.deal_id}/${outcome}?work_day=${context.work_day}`,
    json("PUT", {
      organization_id: context.organization_id, installation_revision: context.installation_revision,
      expected_principal: context.principal, expected_revision: revision, content,
    }),
  );
  if (result.outcome !== outcome || !Number.isSafeInteger(result.revision) || result.revision <= 0 || !result.content) {
    throw new SalesWorkError("Сервер не подтвердил версию черновика.");
  }
  return result;
}

function commandPath(dealId: number) {
  return `/deals/${dealId}/next-step-task-commands`;
}

function matchesIdentity(result: WorkIdentity, dealId: number, scope: WorkScope, key: string) {
  return result.version === 4 && result.deal_id === dealId && result.request_key === key && sameWorkScope(result, scope);
}

export async function workContactContext(draft: WorkDraftContext, key: string): Promise<WorkContext> {
  const params = new URLSearchParams({
    version: "4", organization_id: String(draft.organization_id), installation_revision: String(draft.installation_revision),
  });
  const result = await request<WorkContext>(`${commandPath(draft.deal_id)}/${key}?${params}`);
  if (!matchesIdentity(result, draft.deal_id, draft, key) || result.current_principal !== draft.principal
      || !["committed", "not_observed"].includes(result.state) || !result.snapshot) {
    throw new SalesWorkError("Сервер не подтвердил доступ к текущей сделке.");
  }
  return result;
}

export function assertWorkReceipt(result: WorkReceipt | null, command: WorkCommand): WorkReceipt {
  if (!result || !matchesIdentity(result, command.deal_id, command, command.request_key)
      || result.state !== "committed" || result.actor !== command.expected_principal
      || result.task?.deal_id !== command.deal_id || result.task.title !== `Следующий шаг: ${command.next_step}`
      || Date.parse(result.task.due_at) !== Date.parse(command.next_step_at)
      || result.contact?.outcome !== command.contact.outcome || result.contact.note !== command.contact.note) {
    throw new SalesWorkError("Сервер не подтвердил сохранение результата.");
  }
  if (command.contact.outcome === "promise" && (result.contact.outcome !== "promise"
      || result.contact.document_id !== command.contact.document_id
      || result.contact.document_version !== command.contact.document_version
      || result.contact.currency !== command.contact.currency
      || result.contact.amount !== command.contact.amount
      || result.contact.promised_on !== command.contact.promised_on)) {
    throw new SalesWorkError("Сервер не подтвердил сохранение обещания по этому счёту.");
  }
  return result;
}

export async function saveWorkContact(command: WorkCommand) {
  const { deal_id, ...payload } = command;
  return assertWorkReceipt(await request<WorkReceipt>(commandPath(deal_id), json("POST", payload)), command);
}
