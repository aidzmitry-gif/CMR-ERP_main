"use client";

import { useCallback, useEffect, useId, useImperativeHandle, useLayoutEffect, useRef, useState, type FormEvent, type Ref } from "react";
import { captureAuthGeneration } from "@/lib/auth-generation";
import { minskPresetAt, minskWallFromInstant } from "@/lib/board";
import { resolveDealNextStepWallTime } from "@/lib/deal-next-step-command-api";
import {
  assertWorkReceipt, contactLabels, saveWorkContact, saveWorkDraft, SalesWorkError, workContactContext, workDrafts,
  type WorkCommand, type WorkContact, type WorkDeal, type WorkDraft, type WorkDraftContext, type WorkOutcome, type WorkQueue,
} from "@/lib/sales-work-api";

export type WorkContactEditorHandle = {
  flushDraft: () => Promise<boolean>;
  hasUnconfirmedResult: () => boolean;
};
type Successor = WorkQueue["successor"];
type Pending = { command: WorkCommand; successor: Successor; draftContent?: WorkDraft };
type LocalDraft = { revision: number; content: WorkDraft };
type DraftCache = LocalDraft & { attempt?: LocalDraft; conflict?: boolean };
type ServerDraft = { revision: number; content: WorkDraft | null };

const input = "w-full rounded-lg border border-line bg-canvas px-3 py-2 text-sm";
const labels = Object.keys(contactLabels) as WorkOutcome[];

function preset(outcome: WorkOutcome): WorkDraft {
  const step = {
    no_answer: "Повторить контакт", quote: "Подготовить предложение",
    agreed: "Подтвердить условия и подготовить следующий этап", promise: "Проверить оплату", refusal: "",
  }[outcome];
  const now = Date.now();
  const tomorrow = outcome === "no_answer" || outcome === "promise";
  const instant = minskPresetAt(tomorrow ? 1 : 0, now);
  return {
    next_step: step, next_step_at: minskWallFromInstant(Date.parse(instant) < now
      ? new Date(now + 30 * 60_000).toISOString() : instant)?.slice(0, 16) ?? "",
    note: "", promise_amount: "", promise_date: "", refusal_reason: "", refusal_confirmed: false,
  };
}

function storageKey(context: WorkDraftContext, auth: string, suffix: string) {
  return `crm.work.v1:${auth}:${context.principal}:${context.organization_id}:${context.installation_revision}:${context.deal_id}:${context.work_day}:${suffix}`;
}

function recoveryDraft({ command, draftContent }: Pending): WorkDraft {
  if (draftContent) return draftContent;
  const { contact } = command;
  return {
    ...preset(contact.outcome),
    next_step: command.next_step,
    next_step_at: minskWallFromInstant(command.next_step_at)?.slice(0, 16) ?? "",
    note: contact.note ?? "",
    ...(contact.outcome === "promise" && {
      promise_invoice: {
        document_id: contact.document_id, document_version: contact.document_version, currency: contact.currency,
      },
      promise_amount: contact.amount,
      promise_date: contact.promised_on,
    }),
  };
}

function takeValue<T>(key: string): T | null {
  try { return JSON.parse(sessionStorage.getItem(key) ?? "null") as T | null; }
  catch { return null; }
}

export function hasPendingWorkContact(context: WorkDraftContext, auth: string): boolean {
  const saved = takeValue<Pending>(storageKey(context, auth, "confirmation"));
  const command = saved?.command;
  return !!command?.request_key && command.deal_id === context.deal_id
    && command.organization_id === context.organization_id
    && command.installation_revision === context.installation_revision
    && command.expected_principal === context.principal && command.draft?.work_day === context.work_day;
}

function remember(key: string, value: object | null): boolean {
  try {
    if (value === null) sessionStorage.removeItem(key);
    else sessionStorage.setItem(key, JSON.stringify(value));
    return true;
  } catch { return false; }
}

function sameDraft(left: WorkDraft | null | undefined, right: WorkDraft): boolean {
  if (!left) return false;
  const a = left.promise_invoice;
  const b = right.promise_invoice;
  return left.next_step === right.next_step && left.next_step_at === right.next_step_at && left.note === right.note
    && left.promise_date === right.promise_date && left.promise_amount === right.promise_amount
    && left.refusal_reason === right.refusal_reason && left.refusal_confirmed === right.refusal_confirmed
    && a?.document_id === b?.document_id && a?.document_version === b?.document_version && a?.currency === b?.currency;
}

function majorAmount(value: string): string | null {
  const match = /^(0|[1-9]\d{0,17})(?:[.,](\d{1,2}))?$/.exec(value.trim());
  if (!match) return null;
  const amount = `${match[1]}.${(match[2] ?? "").padEnd(2, "0")}`;
  return amount === "0.00" ? null : amount;
}

function minorAmount(value: string) {
  const [major, minor] = value.split(".");
  return BigInt(major) * 100n + BigInt((minor ?? "").padEnd(2, "0"));
}

function paymentFollowUpDate(promisedOn: string) {
  const day = new Date(`${promisedOn}T00:00:00Z`);
  day.setUTCDate(day.getUTCDate() + 1);
  return `${day.toISOString().slice(0, 10)}T09:00`;
}

function referenceContact(outcome: Exclude<WorkOutcome, "refusal">, form: WorkDraft, deal: WorkDeal): WorkContact {
  const note = form.note.trim() || null;
  if (outcome !== "promise") return { outcome, note };
  const invoice = deal.open_invoices.find((row) => row.document_id === form.promise_invoice?.document_id
    && row.document_version === form.promise_invoice.document_version && row.currency === form.promise_invoice.currency);
  const amount = majorAmount(form.promise_amount);
  if (!invoice || !amount || !form.promise_date || minorAmount(amount) > minorAmount(invoice.amount)) {
    throw new SalesWorkError("Выберите открытый счёт, дату и сумму обещания в пределах остатка.");
  }
  if (form.next_step_at && form.next_step_at.slice(0, 10) < form.promise_date) {
    throw new SalesWorkError("Назначьте проверку оплаты на дату обещания или позже.");
  }
  return {
    outcome, note, amount, promised_on: form.promise_date,
    document_id: invoice.document_id, document_version: invoice.document_version, currency: invoice.currency,
  };
}

export function SalesWorkContactEditor({ deal, queue, ref, next, saved, refusal, reportDraft, reportUndoBlocked }: {
  deal: WorkDeal;
  queue: WorkQueue;
  ref: Ref<WorkContactEditorHandle>;
  next: () => Promise<Successor>;
  saved: (successor: Successor, command: WorkCommand) => void;
  refusal: (context: WorkDraftContext) => void;
  reportDraft: (context: WorkDraftContext, outcome: WorkOutcome | null) => void;
  reportUndoBlocked: (blocked: boolean) => void;
}) {
  const [context, setContext] = useState<WorkDraftContext | null>(null);
  const [edit, setEdit] = useState<{ outcome: WorkOutcome; content: WorkDraft } | null>(null);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const [recovery, setRecovery] = useState(false);
  const [conflicts, setConflicts] = useState<Set<WorkOutcome>>(() => new Set());
  const [retry, setRetry] = useState(0);
  const auth = useRef<string | null>(null);
  const versions = useRef(new Map<WorkOutcome, ServerDraft>());
  const dirty = useRef(new Map<WorkOutcome, WorkDraft>());
  const attempts = useRef(new Map<WorkOutcome, LocalDraft>());
  const conflictsRef = useRef(new Set<WorkOutcome>());
  const pending = useRef<Pending | null>(null);
  const chain = useRef<Promise<boolean>>(Promise.resolve(true));
  const running = useRef(false);
  const mounted = useRef(false);
  const form = useRef<HTMLFormElement>(null);
  const confirmationBar = useRef<HTMLDivElement>(null);
  const invoiceBalanceId = useId();
  const { organization_id, installation_revision, date } = queue;
  const hasDraftConflict = edit !== null && conflicts.has(edit.outcome);
  const submitDisabled = !context || saving || (!recovery && (!edit || edit.outcome === "refusal" || hasDraftConflict));

  useEffect(() => {
    mounted.current = true;
    let active = true;
    const generation = captureAuthGeneration();
    auth.current = generation;
    void workDrafts(deal.deal_id, { organization_id, installation_revision }, date).then((data) => {
      if (!active || !generation || generation !== captureAuthGeneration()) return;
      const available = new Map<WorkOutcome, ServerDraft>();
      const unsaved = new Map<WorkOutcome, WorkDraft>();
      const outstanding = new Map<WorkOutcome, LocalDraft>();
      const conflicting = new Set<WorkOutcome>();
      for (const row of data.drafts) {
        available.set(row.outcome, row);
      }
      for (const outcome of labels) {
        const local = takeValue<DraftCache>(storageKey(data, generation, outcome));
        if (!local || typeof local.content?.note !== "string") continue;
        const server = data.drafts.find((row) => row.outcome === outcome);
        const revision = server?.revision ?? 0;
        if (sameDraft(server?.content, local.content)) continue;
        unsaved.set(outcome, local.content);
        if (local.conflict) conflicting.add(outcome);
        else if (local.attempt && local.attempt.revision === revision) outstanding.set(outcome, local.attempt);
        else if (revision !== local.revision && !(
          local.attempt?.revision === revision - 1 && sameDraft(server?.content, local.attempt.content)
        )) conflicting.add(outcome);
      }
      versions.current = available;
      dirty.current = unsaved;
      attempts.current = outstanding;
      conflictsRef.current = conflicting;
      setConflicts(new Set(conflicting));
      pending.current = takeValue<Pending>(storageKey(data, generation, "confirmation"));
      setRecovery(Boolean(pending.current));
      const latest = data.drafts.find((row) => row.content)?.outcome ?? null;
      reportDraft(data, latest);
      const first = [...unsaved.keys()][0] ?? latest;
      setEdit(first ? { outcome: first, content: unsaved.get(first) ?? available.get(first)?.content ?? preset(first) } : null);
      setContext(data);
      setError("");
    }).catch((reason: unknown) => {
      if (active) setError(reason instanceof Error ? reason.message : "Не удалось загрузить черновик.");
    });
    return () => { active = false; mounted.current = false; };
  }, [deal.deal_id, date, organization_id, installation_revision, reportDraft, retry]);

  const flushDraft = useCallback(() => {
    const write = async () => {
      const generation = auth.current;
      if (!context || !generation || generation !== captureAuthGeneration() || pending.current) return dirty.current.size === 0;
      try {
        for (const [outcome] of dirty.current) {
          if (conflictsRef.current.has(outcome)) continue;
          let content = dirty.current.get(outcome);
          while (content) {
            const revision = versions.current.get(outcome)?.revision ?? 0;
            const attempt = attempts.current.get(outcome) ?? { revision, content };
            attempts.current.set(outcome, attempt);
            const key = storageKey(context, generation, outcome);
            remember(key, { revision, content, attempt });
            let accepted;
            try {
              accepted = await saveWorkDraft(context, outcome, attempt.revision, attempt.content);
              if (accepted.revision > revision && generation === captureAuthGeneration()) {
                reportDraft(context, outcome);
              }
            } catch (reason) {
              if (!(reason instanceof SalesWorkError) || reason.status !== 409) throw reason;
              const updated = await workDrafts(context.deal_id, context, context.work_day);
              if (updated.principal !== context.principal || generation !== captureAuthGeneration()) return false;
              reportDraft(updated, updated.drafts.find((row) => row.content)?.outcome ?? null);
              const server = updated.drafts.find((row) => row.outcome === outcome);
              attempts.current.delete(outcome);
              if (server) versions.current.set(outcome, server);
              if (!server?.content || !sameDraft(server.content, attempt.content)) {
                conflictsRef.current.add(outcome);
                remember(key, {
                  revision: server?.revision ?? 0, content: dirty.current.get(outcome) ?? content, conflict: true,
                });
                if (mounted.current) setConflicts(new Set(conflictsRef.current));
                return false;
              }
              accepted = server;
            }
            if (generation !== captureAuthGeneration()) return false;
            attempts.current.delete(outcome);
            versions.current.set(outcome, { revision: accepted.revision, content: attempt.content });
            const newer = dirty.current.get(outcome);
            if (!newer || sameDraft(newer, attempt.content)) {
              dirty.current.delete(outcome);
              remember(key, null);
            } else {
              remember(key, { revision: accepted.revision, content: newer });
            }
            content = dirty.current.get(outcome);
          }
        }
        return dirty.current.size === 0;
      } catch (reason) {
        if (mounted.current) setError(reason instanceof Error ? reason.message : "Черновик пока сохранён только в этой вкладке.");
        return false;
      }
    };
    chain.current = chain.current.then(write, write);
    return chain.current;
  }, [context, reportDraft]);

  useImperativeHandle(ref, () => ({
    flushDraft: () => running.current ? Promise.resolve(false) : flushDraft(),
    hasUnconfirmedResult: () => !context || running.current || pending.current !== null,
  }), [context, flushDraft]);

  useLayoutEffect(() => {
    reportUndoBlocked(!context || saving || recovery);
    return () => reportUndoBlocked(false);
  }, [context, recovery, reportUndoBlocked, saving]);

  useEffect(() => {
    if (!edit || !context || recovery) return;
    const timer = window.setTimeout(() => void flushDraft(), 350);
    return () => window.clearTimeout(timer);
  }, [context, edit, flushDraft, recovery]);

  function update(outcome: WorkOutcome, content: WorkDraft) {
    if (!context || !auth.current || auth.current !== captureAuthGeneration() || running.current || pending.current) return;
    dirty.current.set(outcome, content);
    if (!remember(storageKey(context, auth.current, outcome), {
      revision: versions.current.get(outcome)?.revision ?? 0, content, attempt: attempts.current.get(outcome),
      conflict: conflictsRef.current.has(outcome),
    })) {
      setError("Не удалось сохранить черновик в этой вкладке. Дождитесь записи на сервер.");
    } else {
      setError("");
    }
    setEdit({ outcome, content });
  }

  function choose(outcome: WorkOutcome) {
    if (outcome === "refusal" && context && auth.current === captureAuthGeneration() && !running.current && !pending.current) {
      refusal(context);
      return;
    }
    const content = dirty.current.get(outcome) ?? versions.current.get(outcome)?.content ?? preset(outcome);
    update(outcome, content);
  }

  function patch(changes: Partial<WorkDraft>) {
    if (edit) update(edit.outcome, { ...edit.content, ...changes });
  }

  function resolveDraftConflict(keepLocal: boolean) {
    if (!edit || !context || !auth.current || auth.current !== captureAuthGeneration()) return;
    const outcome = edit.outcome;
    conflictsRef.current.delete(outcome);
    setConflicts(new Set(conflictsRef.current));
    if (keepLocal) {
      update(outcome, edit.content);
      void flushDraft();
      return;
    }
    dirty.current.delete(outcome);
    attempts.current.delete(outcome);
    remember(storageKey(context, auth.current, outcome), null);
    const server = versions.current.get(outcome)?.content;
    setEdit(server ? { outcome, content: server } : null);
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!context || running.current || auth.current !== captureAuthGeneration()) return;
    if (!pending.current && (!edit || edit.outcome === "refusal" || conflictsRef.current.has(edit.outcome))) return;
    const generation = auth.current;
    if (!generation) return;
    running.current = true;
    setSaving(true);
    setError("");
    const commandKey = storageKey(context, generation, "confirmation");
    let firstDispatch = false;
    try {
      let operation = pending.current;
      if (!operation) {
        if (!edit || edit.outcome === "refusal") return;
        const contact = referenceContact(edit.outcome, edit.content, deal);
        if (!edit.content.next_step.trim() || !edit.content.next_step_at) {
          throw new SalesWorkError("Заполните следующий шаг и срок по Минску.");
        }
        if (!await flushDraft()) return;
        const revision = versions.current.get(edit.outcome)?.revision;
        if (!revision) throw new SalesWorkError("Сервер не подтвердил черновик.");
        const key = crypto.randomUUID();
        const [receiptContext, due, successor] = await Promise.all([
          workContactContext(context, key),
          resolveDealNextStepWallTime(edit.content.next_step_at.length === 16 ? `${edit.content.next_step_at}:00` : edit.content.next_step_at),
          next(),
        ]);
        const old = receiptContext.snapshot;
        const command: WorkCommand = {
          version: 4, request_key: key, deal_id: deal.deal_id, organization_id: context.organization_id,
          installation_revision: context.installation_revision, expected_principal: context.principal,
          expected_owner_id: old.owner_id, expected_funnel: old.funnel, expected_stage: old.stage,
          expected_next_step: old.next_step, expected_next_step_at: old.next_step_at,
          expected_next_step_at_provenance: old.next_step_at_provenance,
          next_step: edit.content.next_step.trim(), next_step_at: due.utc_datetime,
          contact, draft: { work_day: context.work_day, revision },
        };
        if (!mounted.current || generation !== captureAuthGeneration()) return;
        operation = { command, successor, draftContent: edit.content };
        if (!remember(commandKey, operation)) throw new SalesWorkError("Не удалось сохранить ключ операции в этой вкладке.");
        pending.current = operation;
        setRecovery(true);
        firstDispatch = true;
      }
      const command = operation.command;
      const confirmed = firstDispatch ? null : await workContactContext(context, command.request_key);
      if (confirmed?.state === "committed") assertWorkReceipt(confirmed.receipt, command);
      else {
        try {
          await saveWorkContact(command);
        } catch (reason) {
          if (!(reason instanceof SalesWorkError) || reason.status !== 409) {
            if (firstDispatch && reason instanceof SalesWorkError && [400, 401, 403, 404, 422].includes(reason.status ?? 0)
              && mounted.current && generation === captureAuthGeneration() && remember(commandKey, null)) {
              pending.current = null;
              setRecovery(false);
            }
            throw reason;
          }
          const latestDrafts = await workDrafts(context.deal_id, context, command.draft.work_day);
          if (latestDrafts.principal !== context.principal || generation !== captureAuthGeneration()) return;
          const outcome = command.contact.outcome;
          const server = latestDrafts.drafts.find((row) => row.outcome === outcome);
          // Read after the draft. A committed command can itself advance the draft revision.
          const latest = await workContactContext(context, command.request_key);
          if (latest.state === "committed") assertWorkReceipt(latest.receipt, command);
          else {
            if (!mounted.current || generation !== captureAuthGeneration()) return;
            if (server && server.revision > command.draft.revision) {
              const content = recoveryDraft(operation);
              const key = storageKey(context, generation, outcome);
              if (!remember(key, { revision: server.revision, content, conflict: true })
                || !remember(commandKey, null)) {
                throw new SalesWorkError("Не удалось сохранить обе версии черновика в этой вкладке. Повторите проверку.");
              }
              versions.current.set(outcome, server);
              dirty.current.set(outcome, content);
              attempts.current.delete(outcome);
              conflictsRef.current.add(outcome);
              pending.current = null;
              reportDraft(latestDrafts, latestDrafts.drafts.find((row) => row.content)?.outcome ?? null);
              setConflicts(new Set(conflictsRef.current));
              setEdit({ outcome, content });
              setRecovery(false);
              return;
            }
            const current = latest.snapshot;
            if (firstDispatch || current.owner_id !== command.expected_owner_id || current.funnel !== command.expected_funnel
              || current.stage !== command.expected_stage || current.next_step !== command.expected_next_step
              || current.next_step_at !== command.expected_next_step_at) {
              if (!remember(commandKey, null)) throw reason;
              pending.current = null;
              if (mounted.current) setRecovery(false);
            }
            throw reason;
          }
        }
      }
      remember(commandKey, null);
      pending.current = null;
      if (!mounted.current || generation !== captureAuthGeneration()) return;
      setRecovery(false);
      setEdit(null);
      saved(operation.successor, command);
    } catch (reason) {
      if (mounted.current && generation === captureAuthGeneration()) {
        setError(reason instanceof Error ? reason.message : "Не удалось подтвердить контакт.");
      }
    } finally {
      running.current = false;
      if (mounted.current) setSaving(false);
    }
  }

  const invoiceRef = edit?.content.promise_invoice;
  const selectedInvoice = invoiceRef && deal.open_invoices.find((invoice) =>
    invoice.document_id === invoiceRef.document_id && invoice.document_version === invoiceRef.document_version
    && invoice.currency === invoiceRef.currency);
  const confirmation = edit && edit.outcome !== "refusal" ? edit : null;

  return <form ref={form} onSubmit={(event) => void submit(event)} className="space-y-3"
    onFocus={({ target }) => {
      const bar = confirmationBar.current;
      if (!bar || bar.contains(target) || !target.matches(":focus-visible")) return;
      const control = target.getBoundingClientRect();
      const overlay = bar.getBoundingClientRect();
      if (control.bottom > overlay.top && control.top < overlay.bottom) {
        target.scrollIntoView({ block: "center", inline: "nearest" });
      }
    }}
    onKeyDown={(event) => {
      if (event.ctrlKey && event.key === "Enter") {
        event.preventDefault();
        if (!submitDisabled) form.current?.requestSubmit();
      }
    }}>
    <fieldset disabled={!context || saving || recovery} className="space-y-3">
      <legend className="mb-2 font-semibold">Результат разговора</legend>
      <div className="flex flex-wrap gap-2">{labels.map((outcome) => <button
        type="button" key={outcome} aria-pressed={edit?.outcome === outcome}
        disabled={(outcome === "promise" && deal.open_invoices.length === 0)
          || (outcome === "refusal" && deal.book_bound === false)}
        onClick={() => choose(outcome)}
        className={`rounded-lg border border-line px-3 py-2 text-sm disabled:opacity-50 ${edit?.outcome === outcome ? "bg-accent-soft" : "bg-surface"}`}>
        {contactLabels[outcome]}
      </button>)}</div>
      {edit?.outcome === "refusal" && <button type="button" className="text-sm text-accent-ink underline"
        onClick={() => choose("refusal")}>Проверить основания отказа</button>}
      {edit && edit.outcome !== "refusal" && <>
        {edit.outcome === "promise" && <div className="grid gap-2 sm:grid-cols-3">
          <label className="text-sm">
            <span className="flex flex-wrap items-baseline justify-between gap-x-2">
              <span>Счёт</span>
              {selectedInvoice && <span id={invoiceBalanceId} className="min-w-0 break-words text-xs text-muted">
                Остаток: {selectedInvoice.amount} {selectedInvoice.currency}
              </span>}
            </span>
            <select aria-label="Счёт для обещания" aria-describedby={selectedInvoice ? invoiceBalanceId : undefined}
              required className={input}
            value={edit.content.promise_invoice?.document_id ?? ""} onChange={(event) => {
            const row = deal.open_invoices.find((invoice) => invoice.document_id === Number(event.currentTarget.value));
            patch({ promise_invoice: row ? { document_id: row.document_id, document_version: row.document_version, currency: row.currency } : undefined });
          }}><option value="">Выберите счёт</option>{deal.open_invoices.map((row) => <option value={row.document_id} key={row.document_id}>
            {row.number} · {row.amount} {row.currency}
          </option>)}</select></label>
          <label className="text-sm">Дата обещания<input type="date" required className={input} value={edit.content.promise_date}
            min={queue.date} onChange={(event) => {
              const promise_date = event.currentTarget.value;
              if (!/^\d{4}-\d{2}-\d{2}$/.test(promise_date)) {
                patch({ promise_date });
                return;
              }
              const previous = edit.content.promise_date || queue.date;
              const current = edit.content.next_step_at;
              const useSuggested = !current || current === paymentFollowUpDate(previous)
                || current.slice(0, 10) < promise_date;
              patch({ promise_date, next_step_at: useSuggested ? paymentFollowUpDate(promise_date) : current });
            }} /></label>
          <label className="text-sm">Сумма обещания<input required inputMode="decimal" className={input} value={edit.content.promise_amount}
            maxLength={48} onChange={(event) => patch({ promise_amount: event.currentTarget.value })} /></label>
        </div>}
        <div className="grid gap-2 sm:grid-cols-2">
          <label className="text-sm">Следующий шаг<input required maxLength={128} className={input} value={edit.content.next_step}
            onChange={(event) => patch({ next_step: event.currentTarget.value })} /></label>
          <label className="text-sm">Срок по Минску<input required type="datetime-local" className={input} value={edit.content.next_step_at}
            onChange={(event) => patch({ next_step_at: event.currentTarget.value })} /></label>
        </div>
        <label className="block text-sm">Заметка<textarea className={`${input} scroll-mb-24`} maxLength={1000} value={edit.content.note}
          onFocus={(event) => { if (window.innerWidth < 1024) event.currentTarget.scrollIntoView({ block: "center" }); }}
          onChange={(event) => patch({ note: event.currentTarget.value })} /></label>
      </>}
    </fieldset>
    {error && <p role="alert" className="text-sm text-red-700">{error}</p>}
    {hasDraftConflict && <div className="space-y-2 rounded-lg border border-line p-2 text-sm">
      <p role="alert">Черновик изменился в другой вкладке. Выберите, какую версию оставить.</p>
      <button type="button" className="mr-3 text-accent-ink underline" onClick={() => resolveDraftConflict(true)}>Оставить мою версию</button>
      <button type="button" className="text-accent-ink underline" onClick={() => resolveDraftConflict(false)}>Взять версию с сервера</button>
    </div>}
    {!context && error && <button type="button" className="text-sm text-accent-ink underline"
      onClick={() => setRetry((value) => value + 1)}>Повторить загрузку черновика</button>}
    <div ref={confirmationBar} className={`${confirmation || recovery ? "sticky bottom-0" : "lg:sticky lg:bottom-0"}
      flex flex-wrap items-center justify-between gap-2 border-t border-line bg-surface py-2`} aria-label="Подтверждение результата">
      {confirmation && <span className="text-sm text-muted">
        {contactLabels[confirmation.outcome]} · {confirmation.content.next_step_at.replace("T", " ")}
      </span>}
      <button type="submit" disabled={submitDisabled}
        className="ml-auto rounded-lg bg-accent px-3 py-2 text-sm font-semibold text-white disabled:opacity-50">
        {saving ? "Проверяем сохранение…" : recovery ? "Проверить сохранение" : "Сохранить и следующая"}
      </button>
    </div>
  </form>;
}
