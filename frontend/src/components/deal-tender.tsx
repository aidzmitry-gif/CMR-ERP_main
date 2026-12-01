"use client";

import { useRouter } from "next/navigation";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Card, CardBody, CardHeader } from "@/components/ui/card";
import { captureAuthGeneration } from "@/lib/auth-generation";
import { minskManualAt, minskWallFromInstant } from "@/lib/board";
import { DEAL_RULE_EDIT_REQUEST, dealRuleEditTarget, type DealRuleEditRequest, type TenderTaskPlan } from "@/lib/sales-stages";
import type { DealCardRules } from "@/lib/types";

type Action = "deadline" | "submit" | "correct";
type Entry = {
  version: number;
  action: Action;
  deadline_at: string;
  deadline_version: number;
  submitted_at: string | null;
  late: boolean;
  late_reason: string | null;
  correction_reason: string | null;
  recorded_at: string;
  actor: string;
};
type Context = {
  stage: string;
  now: string;
  deadline: Entry | null;
  submission: Entry | null;
  history: Entry[];
  next_before: number | null;
};
type Command = { action: Action; request_key: string } & (
  { action: "deadline"; expected_deadline_version: number | null; deadline_at: string }
  | { action: "submit"; expected_deadline_version: number; submitted_at?: string; late_reason?: string }
  | { action: "correct"; expected_submission_version: number; submitted_at: string; late_reason?: string; correction_reason: string }
);
type Draft = {
  deadline: string | null; deadlineBase: number | null; actual: string | null;
  lateReason: string; correctionReason: string; correction: boolean; correctionBase: number | null;
};
const inputClass = "min-w-0 w-full rounded-lg border border-line bg-surface px-2.5 py-2 text-[13px] text-ink";
const emptyDraft: Draft = {
  deadline: null, deadlineBase: null, actual: "", lateReason: "", correctionReason: "", correction: false, correctionBase: null,
};
const drafts = new Map<string, Draft>();
let draftGeneration: string | null = null;

function dealDraft(dealId: string): Draft {
  const auth = captureAuthGeneration();
  if (auth !== draftGeneration) {
    drafts.clear();
    draftGeneration = auth;
  }
  return drafts.get(dealId) ?? emptyDraft;
}

function formatTime(value: string) {
  const wall = minskWallFromInstant(value);
  if (!wall) return "—";
  const [date, time] = wall.split("T");
  return `${date.split("-").reverse().join(".")}, ${time.endsWith(":00") ? time.slice(0, 5) : time}`;
}

function isInstant(value: unknown): value is string {
  return typeof value === "string" && Number.isFinite(Date.parse(value));
}

function isEntry(value: unknown): value is Entry {
  if (!value || typeof value !== "object") return false;
  const row = value as Entry;
  return Number.isSafeInteger(row.version) && row.version > 0
    && Number.isSafeInteger(row.deadline_version) && row.deadline_version > 0
    && isInstant(row.deadline_at) && isInstant(row.recorded_at) && typeof row.actor === "string"
    && typeof row.late === "boolean" && (row.late_reason === null || typeof row.late_reason === "string")
    && (row.correction_reason === null || typeof row.correction_reason === "string")
    && (row.action === "deadline" ? row.submitted_at === null
      : (row.action === "submit" || row.action === "correct") && isInstant(row.submitted_at));
}

function isContext(value: unknown): value is Context {
  if (!value || typeof value !== "object") return false;
  const row = value as Context;
  return typeof row.stage === "string" && isInstant(row.now)
    && (row.deadline === null || isEntry(row.deadline) && row.deadline.action === "deadline")
    && (row.submission === null || isEntry(row.submission) && row.submission.action !== "deadline")
    && Array.isArray(row.history) && row.history.every(isEntry)
    && (row.next_before === null || Number.isSafeInteger(row.next_before) && row.next_before > 0);
}

export function DealTender({ dealId, canEdit = true, rules, canOpenEditor }: {
  dealId: string;
  canEdit?: boolean;
  rules?: DealCardRules | null;
  canOpenEditor?: boolean;
}) {
  const router = useRouter();
  const [context, setContext] = useState<Context | null>(null);
  const [draft, setDraft] = useState<Draft>(emptyDraft);
  const [status, setStatus] = useState<{
    text: string;
    error?: boolean;
    requiredField?: string;
    requiredFieldIds?: string[];
    tenderTask?: TenderTaskPlan;
    hasEditableCustomFields?: boolean;
  }>();
  const [reading, setReading] = useState(true);
  const [sending, setSending] = useState(false);
  const [retry, setRetry] = useState<Command | null>(null);
  const [requireLateReason, setRequireLateReason] = useState(false);
  const [clock, setClock] = useState(Date.now);
  const [clockOffset, setClockOffset] = useState(0);
  const scope = useRef<{ generation: string | null } | null>(null);
  const pending = useRef(false);
  const submitButton = useRef<HTMLButtonElement>(null);
  const fieldsetId = `tender-${dealId}`;
  const path = `/api/sales/deals/${dealId}/tender`;

  function active(owner: typeof scope.current) {
    return owner !== null && scope.current === owner && captureAuthGeneration() === owner.generation;
  }

  function updateDraft(changes: Partial<Draft>) {
    if (!active(scope.current)) return;
    const next = { ...draft, ...changes };
    if (scope.current?.generation) {
      drafts.set(dealId, next);
      const oldest = drafts.keys().next().value;
      if (drafts.size > 24 && oldest !== undefined) drafts.delete(oldest);
    }
    setDraft(next);
  }

  async function load(owner: typeof scope.current, before?: number) {
    if (!active(owner)) return;
    try {
      const response = await fetch(before ? `${path}?before=${before}` : path, { cache: "no-store" });
      if (!response.ok) throw new Error("Tender read failed");
      const data: unknown = await response.json();
      if (!active(owner)) return;
      if (!isContext(data)) throw new Error("Invalid tender context");
      setClockOffset(Date.parse(data.now) - Date.now());
      setClock(Date.now());
      setContext(previous => before && previous
        ? { ...data, history: [...previous.history, ...data.history] } : data);
    } catch {
      if (active(owner)) setStatus({ text: "Не удалось загрузить данные тендера. Повторите проверку.", error: true });
    } finally {
      if (active(owner)) setReading(false);
    }
  }

  function reload(before?: number) {
    setReading(true);
    void load(scope.current, before);
  }

  useEffect(() => {
    const owner = { generation: captureAuthGeneration() };
    scope.current = owner;
    void Promise.resolve().then(() => load(owner)).then(() => {
      if (active(owner)) setDraft(dealDraft(dealId));
    });
    const timer = window.setInterval(() => setClock(Date.now()), 1000);
    return () => { scope.current = null; window.clearInterval(timer); };
    // The 360 keys this component by deal. Authentication changes replace its scope.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [dealId]);

  const savedDeadlineWall = context?.deadline ? minskWallFromInstant(context.deadline.deadline_at) ?? "" : "";
  const deadlineWall = draft.deadline ?? savedDeadlineWall;
  const submission = context?.submission;
  const submittedAt = submission?.submitted_at;
  // The displayed input has second precision. Until edited, use the recorded fact verbatim.
  const recordedTime = draft.correction && draft.actual === null ? submittedAt : null;
  const actual = recordedTime ?? minskManualAt(draft.actual ?? "");
  const deadlineDirty = minskManualAt(deadlineWall) !== minskManualAt(savedDeadlineWall)
    || (!savedDeadlineWall && Boolean(deadlineWall));
  const deadlineConflict = draft.deadline !== null && draft.deadlineBase !== (context?.deadline?.version ?? null);
  const correctionConflict = draft.correction && draft.correctionBase !== context?.submission?.version;
  const limit = draft.correction ? context?.submission?.deadline_at : context?.deadline?.deadline_at;
  const actualEstimate = actual ? Date.parse(actual) : clock + clockOffset;
  const needsReason = requireLateReason || (recordedTime ? Boolean(submission?.late)
    : Boolean(limit && actualEstimate > Date.parse(limit)));
  const disabled = !canEdit || reading || sending || Boolean(retry);
  const pendingSubmission = canEdit && context?.stage === "tn_announced" && !context.submission;
  const submissionHint = needsReason && !draft.lateReason.trim() ? "Укажите причину опоздания, чтобы сохранить подачу."
    : pendingSubmission && !context?.deadline ? "Сначала сохраните срок подачи." : undefined;

  async function send(command: Command) {
    const owner = scope.current;
    if (!active(owner) || pending.current) return;
    pending.current = true;
    setSending(true);
    setStatus(undefined);
    try {
      const response = await fetch(`${path}-commands`, {
        method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" }, body: JSON.stringify(command),
      });
      const value = await response.json().catch(() => null);
      if (!active(owner)) return;
      if (response.ok && isEntry(value) && value.action === command.action) {
        updateDraft(command.action === "deadline" ? { deadline: null, deadlineBase: null } : {
          actual: "", lateReason: "", correctionReason: "", correction: false, correctionBase: null,
        });
        setContext(view => view && {
          ...view, stage: command.action === "submit" ? "tn_submitted" : view.stage,
          deadline: command.action === "deadline" ? value : view.deadline,
          submission: command.action === "deadline" ? view.submission : value,
          history: [value, ...view.history.filter(entry => entry.version !== value.version)],
        });
        setRequireLateReason(false);
        setRetry(null);
        setStatus({ text: command.action === "deadline" ? "Срок сохранён."
          : command.action === "submit" ? "Подача отмечена." : "Исправление сохранено в истории." });
        await load(owner);
        if (active(owner) && command.action === "submit") router.refresh();
      } else if ([400, 401, 403, 404, 409, 422].includes(response.status)) {
        setRetry(null);
        const detail = value?.detail;
        if (detail?.code === "tender_late_reason_required") setRequireLateReason(true);
        const taskScope = detail?.tenderTaskScope;
        const tenderTask = detail?.taskRequired === true &&
          Number.isSafeInteger(taskScope?.organization_id) && taskScope.organization_id > 0 &&
          Number.isSafeInteger(taskScope?.installation_revision) && taskScope.installation_revision > 0 &&
          Number.isSafeInteger(detail.ruleVersion) && detail.ruleVersion > 0
          ? { scope: taskScope, ruleVersion: detail.ruleVersion } : undefined;
        const requiredField = response.status === 422 && detail?.code === "crm_deal_rule_fields_required"
          && typeof detail.fieldId === "string" && (detail.taskRequired !== true || tenderTask || rules?.requires_task === true)
          ? detail.fieldId : undefined;
        const requiredFieldIds: string[] = requiredField ? [requiredField] : [];
        if (requiredField && Array.isArray(detail.fields)) {
          for (const problem of detail.fields.slice(0, 512)) {
            if (typeof problem?.fieldId === "string" && problem.fieldId !== requiredField) {
              requiredFieldIds.push(problem.fieldId);
            }
          }
        }
        const editableCustomFields = rules?.custom_fields;
        const hasEditableCustomFields = tenderTask !== undefined
          && editableCustomFields?.some(field => requiredFieldIds.includes(field.id));
        setStatus({ text: typeof detail === "string" ? detail
          : typeof detail?.message === "string" ? detail.message : "Проверьте данные и права на изменение сделки.",
          error: true, requiredField, requiredFieldIds, tenderTask, hasEditableCustomFields });
        if (response.status === 409) await load(owner);
      } else {
        throw new Error("Tender write not observed");
      }
    } catch {
      if (active(owner)) {
        setRetry(command);
        setStatus({ text: "Ответ не получен. Повтор отправит ту же команду.", error: true });
      }
    } finally {
      pending.current = false;
      if (active(owner)) setSending(false);
    }
  }

  function saveDeadline(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!context || disabled || deadlineConflict) return;
    const deadline = minskManualAt(deadlineWall);
    if (!deadline) {
      setStatus({ text: "Укажите срок подачи по Минску.", error: true });
      return;
    }
    void send({ action: "deadline", request_key: crypto.randomUUID(),
      expected_deadline_version: context.deadline?.version ?? null, deadline_at: deadline });
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!context || disabled || correctionConflict || !draft.correction && deadlineConflict) return;
    if (draft.actual && !actual) {
      setStatus({ text: "Укажите допустимое фактическое время подачи.", error: true });
      return;
    }
    const base = { request_key: crypto.randomUUID(), late_reason: draft.lateReason.trim() || undefined };
    if (draft.correction && context.submission && actual) {
      void send({ ...base, action: "correct", expected_submission_version: context.submission.version,
        submitted_at: actual, correction_reason: draft.correctionReason.trim() });
    } else if (pendingSubmission && context.deadline && !deadlineDirty) {
      void send({ ...base, action: "submit", expected_deadline_version: context.deadline.version,
        submitted_at: actual ?? undefined });
    }
  }

  return (
    <Card id="deal-tender" className="mb-3.5 scroll-mt-3" role="region" aria-labelledby={`${fieldsetId}-title`} tabIndex={-1}>
      <CardHeader><h2 id={`${fieldsetId}-title`}>Подача на тендер</h2></CardHeader>
      <CardBody className="space-y-3">
        {!context && (reading ? <p role="status" className="text-sm text-muted">Загружаем данные тендера…</p>
          : <Button variant="secondary" size="sm" onClick={() => reload()}>Повторить загрузку</Button>)}
        {context && <>
          {canEdit && <form onSubmit={saveDeadline} className="grid items-end gap-2 sm:grid-cols-[minmax(0,250px)_auto] sm:justify-start">
            <label className="min-w-0 space-y-1 text-sm" htmlFor={`${fieldsetId}-deadline`}>
              <span>Срок подачи по Минску</span>
              <input id={`${fieldsetId}-deadline`} className={inputClass} type="datetime-local" step="1"
                disabled={disabled} value={deadlineWall} onChange={event => updateDraft({
                  deadline: event.target.value,
                  deadlineBase: draft.deadline !== null ? draft.deadlineBase : context.deadline?.version ?? null,
                })} />
            </label>
            <Button variant="secondary" type="submit" disabled={disabled || !deadlineDirty || deadlineConflict}>Сохранить срок</Button>
          </form>}
          <p className="text-sm text-muted">
            {context.deadline ? `Сохранённый срок · ${formatTime(context.deadline.deadline_at)}`
              : canEdit ? "Укажите срок из условий тендера." : "Срок подачи не указан."}
          </p>
          {deadlineConflict ? <div className="flex flex-wrap items-center gap-2 text-sm">
            <p>Сохранённый срок изменился.</p>
            <Button variant="secondary" size="sm" disabled={disabled}
              onClick={() => updateDraft({ deadline: null, deadlineBase: null })}>Взять сохранённый срок</Button>
          </div> : deadlineDirty && <p className="text-sm text-muted">Сохраните изменённый срок подачи.</p>}
          {submission && submittedAt && <div className="rounded-lg border border-line bg-sunken p-3 text-sm">
            <p className="font-semibold">{submission.late ? "Подана с опозданием" : "Подана в срок"} · {formatTime(submittedAt)}</p>
            <p className="mt-1 text-muted">Срок при подаче · {formatTime(submission.deadline_at)}</p>
            {submission.late_reason && <p className="mt-1 break-words">{submission.late_reason}</p>}
            {canEdit && !draft.correction && <Button variant="secondary" className="mt-2" size="sm" disabled={disabled}
              onClick={() => updateDraft({ correction: true, correctionBase: submission.version,
                actual: null, lateReason: submission.late_reason ?? "" })}>
              Исправить время подачи
            </Button>}
          </div>}
          {(pendingSubmission || canEdit && draft.correction && submission) && <form onSubmit={submit} className="space-y-2 border-t border-line pt-3">
            <details open={draft.correction || undefined}>
              <summary className="w-fit max-w-full cursor-pointer rounded-md px-1 py-2 text-sm font-semibold leading-snug text-accent-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent">
                Указать другое время подачи
              </summary>
              <label className="mt-2 grid max-w-sm gap-1 text-sm">
                <span>Фактическое время подачи по Минску</span>
                <input className={inputClass} type="datetime-local" step="1" disabled={disabled}
                  value={draft.actual ?? (submittedAt ? minskWallFromInstant(submittedAt) ?? "" : "")}
                  onChange={event => { setRequireLateReason(false); updateDraft({ actual: event.target.value }); }} />
              </label>
            </details>
            {!draft.correction && <p className="text-sm text-muted">По умолчанию записывается текущее время.</p>}
            {needsReason && <label className="grid max-w-sm gap-1 text-sm">
              <span>Причина опоздания</span>
              <input className={inputClass} maxLength={240} required disabled={disabled} value={draft.lateReason}
                onChange={event => updateDraft({ lateReason: event.target.value })} />
            </label>}
            {draft.correction && <label className="grid max-w-sm gap-1 text-sm">
              <span>Причина исправления</span>
              <input className={inputClass} maxLength={240} required disabled={disabled} value={draft.correctionReason}
                onChange={event => updateDraft({ correctionReason: event.target.value })} />
            </label>}
            {correctionConflict && <p className="text-sm text-muted">Запись подачи изменилась. Откройте исправление заново.</p>}
            {submissionHint && <p id={`${fieldsetId}-submission-hint`} className="text-sm text-muted">{submissionHint}</p>}
            <div className="flex flex-wrap gap-2">
              <Button ref={submitButton} type="submit" aria-describedby={submissionHint ? `${fieldsetId}-submission-hint` : undefined}
                disabled={disabled || (needsReason && !draft.lateReason.trim())
                || (draft.correction ? !actual || !draft.correctionReason.trim() || correctionConflict
                  : !context.deadline || deadlineDirty || deadlineConflict)}>
                {draft.correction ? "Сохранить исправление" : "Отметить подачу"}
              </Button>
              {draft.correction && <Button variant="secondary" disabled={disabled} onClick={() => {
                setRequireLateReason(false);
                updateDraft({ correction: false, correctionBase: null, actual: "", lateReason: "", correctionReason: "" });
              }}>Отмена</Button>}
            </div>
          </form>}
          {context.history.length > 0 && <details>
            <summary className="cursor-pointer text-sm font-semibold text-accent-ink">История подачи и срока</summary>
            <ol className="mt-2 grid gap-1 text-sm">
              {context.history.map(entry => <li key={entry.version} className="break-words border-b border-line pb-1">
                {entry.action === "deadline" ? "Сохранён срок" : entry.action === "submit" ? "Отмечена подача" : "Исправлена подача"}
                {" · "}{formatTime(entry.submitted_at ?? entry.deadline_at)}
                <span className="block text-muted">{formatTime(entry.recorded_at)} · {entry.actor}</span>
                {entry.late_reason && <span className="block">{entry.late_reason}</span>}
                {entry.correction_reason && <span className="block">{entry.correction_reason}</span>}
              </li>)}
            </ol>
            {context.next_before && <Button className="mt-2" variant="ghost" size="sm" disabled={reading || sending || Boolean(retry)}
              onClick={() => reload(context.next_before ?? undefined)}>Показать предыдущие записи</Button>}
          </details>}
        </>}
        {status && <div>
          <p role={status.error ? "alert" : "status"} className={status.error ? "text-sm text-red-700 dark:text-red-200" : "text-sm"}>
            {status.text}
          </p>
          {canOpenEditor && status.requiredField && dealRuleEditTarget(rules, status.requiredField, status.tenderTask) &&
            <button type="button" className="text-sm text-accent-ink underline" onClick={event => {
              const owner = scope.current;
              if (!owner || !active(owner) || !status.requiredField) return;
              window.dispatchEvent(new CustomEvent<DealRuleEditRequest>(DEAL_RULE_EDIT_REQUEST, {
                detail: {
                  dealId, fieldId: status.requiredField, generation: owner.generation, trigger: event.currentTarget,
                  tenderTask: status.tenderTask,
                  requiredFieldIds: status.requiredFieldIds,
                  onSaved: () => {
                    if (!active(owner)) return;
                    setStatus({ text: status.tenderTask ? "Задача запланирована." : "Поля сохранены." });
                    submitButton.current?.focus();
                  },
                },
              }));
            }}>{status.hasEditableCustomFields ? "Запланировать шаг и заполнить поля"
              : status.tenderTask ? "Запланировать шаг" : "Заполнить поля"}</button>}
        </div>}
        {retry && <Button variant="secondary" disabled={sending} onClick={() => void send(retry)}>Повторить подтверждение</Button>}
      </CardBody>
    </Card>
  );
}
