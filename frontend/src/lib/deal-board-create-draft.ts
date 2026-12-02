import type { DealBoardScope, DealInput } from "@/lib/api";
import { isCanonicalAuthGeneration } from "@/lib/auth-generation";

export type CreateDealDraft = {
  form: DealInput;
  directoryText: string;
  directoryQuery: string | null;
  selectedId: number | null;
  requestKey: string | null;
};

export type BoardCreateAttempt = { input: DealInput; requestKey: string };
export type BoardCreateRecord = { draft: CreateDealDraft; attempt?: BoardCreateAttempt };

export function boardCreateDraftKey(generation: string, funnel: string, stage: string, scope?: DealBoardScope): string {
  return "crm-board-create-v1:" + JSON.stringify([
    generation, funnel, stage, scope?.organization_id, scope?.installation_revision,
  ]);
}

function validForm(form: DealInput | undefined): boolean {
  return Boolean(form && Number.isFinite(form.amount)
    && [form.number, form.title, form.counterparty, form.priority, form.stage, form.owner]
      .every((value) => typeof value === "string"));
}

export function readBoardCreateDraft(key: string): BoardCreateRecord | undefined {
  const raw = sessionStorage.getItem(key);
  if (raw === null) return undefined;
  const record = JSON.parse(raw) as Partial<BoardCreateRecord> | null;
  const draft = record?.draft;
  if (!draft || !validForm(draft.form) || typeof draft.directoryText !== "string"
    || (draft.directoryQuery !== null && typeof draft.directoryQuery !== "string")
    || (draft.selectedId !== null && (!Number.isSafeInteger(draft.selectedId) || draft.selectedId <= 0))
    || (draft.requestKey !== null && !isCanonicalAuthGeneration(draft.requestKey))
    || (record?.attempt !== undefined && (!validForm(record.attempt?.input)
      || !isCanonicalAuthGeneration(record.attempt?.requestKey)))) {
    throw new Error("Не удалось восстановить сохранённую форму. Проверьте, появилась ли сделка в канбане.");
  }
  return { draft, attempt: record.attempt };
}

export function writeBoardCreateDraft(key: string, record: BoardCreateRecord): void {
  sessionStorage.setItem(key, JSON.stringify(record));
}
