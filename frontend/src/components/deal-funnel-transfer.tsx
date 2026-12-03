"use client";

import { X } from "lucide-react";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { fetchFunnels, isoInstantMicros, type FunnelRow } from "@/lib/api";
import { captureAuthGeneration } from "@/lib/auth-generation";
import { minskManualAt, minskWallFromInstant, serverStepInstant } from "@/lib/board";
import { reconcileDealCardStep, saveDealCardStep, type DealCardStepAttempt } from "@/lib/deal-card-step";
import { readTransferBasis, transferRequest, transferTarget, TransferRequestError, type TransferDealRead } from "@/lib/deal-funnel-transfer";

type StageChoice = { id: string; title: string; kind: string };
export type DealTransferSource = { number: string; funnel: string; stage: string; stageTitle: string };
type Field = { id: string; key: string; title: string; type: string; example: string; custom?: boolean };

const NATIVE_FIELDS: Field[] = [
  { id: "title", key: "title", title: "Описание", type: "text", example: "Например, повторная поставка" },
  { id: "amount", key: "amount", title: "Сумма", type: "number", example: "Например, 1500" },
  { id: "probability", key: "probability", title: "Вероятность, %", type: "number", example: "Например, 70" },
  { id: "priority", key: "priority", title: "Приоритет", type: "text", example: "Например, Средний" },
  { id: "nextStep", key: "next_step", title: "Следующий шаг", type: "text", example: "Например, уточнить объём" },
  { id: "nextDate", key: "next_step_at", title: "Срок по Минску", type: "datetime-local", example: "" },
  { id: "deadline", key: "ship_deadline", title: "Крайняя дата отгрузки", type: "text", example: "Например, 25.11.2026" },
  { id: "closeDate", key: "expected_close_date", title: "Плановая дата закрытия", type: "text", example: "Например, 25.11.2026" },
];

const INPUT = "w-full min-w-0 rounded-lg border border-line bg-surface px-3 py-2 text-sm text-ink placeholder:text-muted focus-visible:outline-accent";
const GRID = "grid items-start gap-3 sm:grid-cols-2";
const PRIMARY = "min-h-10 rounded-lg bg-accent px-3 py-2 text-sm font-semibold text-white disabled:opacity-50";
const SECONDARY = "min-h-10 rounded-lg border border-line px-3 py-2 text-sm text-ink disabled:opacity-50";

function expired(date: string | null | undefined) {
  const instant = date ? serverStepInstant(date) : null;
  return instant !== null && instant <= Date.now();
}

export function DealFunnelTransfer({ dealId, source: openSource, session, onClose, onTaskSaved, onTransferred }: {
  dealId: string;
  source: DealTransferSource;
  session: string | null;
  onClose: () => void;
  onTaskSaved: () => void;
  onTransferred: () => void;
}) {
  const [source] = useState(openSource);
  const dealPath = `/api/sales/deals/${dealId}`;
  const path = `${dealPath}/funnel-transition`;
  const [funnels, setFunnels] = useState<FunnelRow[]>([]);
  const [stages, setStages] = useState<StageChoice[]>([]);
  const [funnel, setFunnel] = useState("");
  const [stage, setStage] = useState("");
  const [basis, setBasis] = useState<Awaited<ReturnType<typeof readTransferBasis>>>();
  const preview = basis?.preview;
  const [drafts, setDrafts] = useState<Record<string, Record<string, string>>>({});
  const [attempt, setAttempt] = useState<DealCardStepAttempt>();
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [refreshNeeded, setRefreshNeeded] = useState(false);
  const [forcedExpired, setForcedExpired] = useState(false);
  const [confirmAttempt, setConfirmAttempt] = useState<Record<string, unknown>>();
  const locked = useRef(false);
  const form = useRef<HTMLFormElement>(null);
  const currentSession = () => session !== null && captureAuthGeneration() === session;
  const draftKey = `${funnel}/${stage}`;
  const draft = drafts[draftKey] ?? {};
  const setValue = (name: string, value: string) => setDrafts(old => ({ ...old, [draftKey]: { ...old[draftKey], [name]: value } }));
  const rules = preview?.target_card_rules;
  const taskProblem = rules?.problems.some(problem => problem.task_required) ?? false;
  const overdue = Boolean(rules?.requires_task && (forcedExpired || (taskProblem && preview?.renewable_task_id != null)));
  const taskNeeded = Boolean(rules?.requires_task && (overdue || taskProblem));
  const renewing = taskNeeded && overdue && preview?.renewable_task_id != null;
  const stepText = renewing ? preview?.expected_transition.next_step ?? "" : draft.nextStep ?? preview?.expected_transition.next_step ?? "";
  const dueText = draft.nextDate ?? (preview?.expected_transition.next_step_at
    ? minskWallFromInstant(preview.expected_transition.next_step_at)?.slice(0, 16) ?? "" : "");
  const fields = NATIVE_FIELDS.filter(field => rules?.required.includes(field.id)
    && !(rules.requires_task && (field.id === "nextStep" || field.id === "nextDate")));
  for (const custom of rules?.custom_fields ?? []) {
    if (rules?.required.includes(custom.id) || custom.value !== null) {
      fields.push({ id: custom.id, key: custom.id, title: custom.label, type: custom.type === "phone" ? "tel" : custom.type,
        example: custom.type === "number" ? "Например, 10" : custom.type === "text" ? "Введите значение" : "", custom: true });
    }
  }
  const repairProblem = rules?.problems.find(problem => problem.field_id === "client" || problem.field_id === "owner");

  useEffect(() => {
    let active = true;
    void fetchFunnels().then(rows => {
      if (!active || captureAuthGeneration() !== session) return;
      setFunnels(rows);
      if (!rows.length) setError("Не удалось загрузить список воронок.");
    });
    return () => { active = false; };
  }, [session]);

  useEffect(() => {
    function escape(event: KeyboardEvent) {
      if (event.key === "Escape" && !locked.current) { event.preventDefault(); onClose(); }
    }
    window.addEventListener("keydown", escape);
    return () => window.removeEventListener("keydown", escape);
  }, [onClose]);

  useEffect(() => {
    if (!funnel) return;
    const controller = new AbortController();
    const options = new URLSearchParams({ funnel, organization_columns: "true" });
    void transferRequest<{ stages: StageChoice[] }>(`/api/sales/board?${options}`, undefined, controller.signal)
      .then(result => result.stages.filter(row => row.kind === "normal"))
      .catch(async () => {
        if (controller.signal.aborted) return [];
        const rows = await transferRequest<{ code: string; title: string; kind: string; is_active: boolean }[]>(
          `/api/sales/stages?funnel=${encodeURIComponent(funnel)}`, undefined, controller.signal);
        return rows.filter(row => row.is_active && row.kind === "normal").map(row => ({ ...row, id: row.code }));
      }).then(rows => {
        if (!controller.signal.aborted && captureAuthGeneration() === session) setStages(rows);
      }).catch(() => { if (!controller.signal.aborted) setError("Не удалось загрузить рабочие этапы."); });
    return () => controller.abort();
  }, [funnel, session]);

  useEffect(() => {
    if (!funnel || !stage) return;
    const controller = new AbortController();
    void readTransferBasis(dealPath, dealId, funnel, stage, source, controller.signal).then(value => {
      if (!controller.signal.aborted && captureAuthGeneration() === session) setBasis(value);
    }).catch(issue => {
      if (!controller.signal.aborted) { setError(issue.message); setRefreshNeeded(true); }
    }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [dealId, dealPath, funnel, session, source, stage]);

  function resetTarget() {
    setBasis(undefined);
    setError("");
    setForcedExpired(false);
    setRefreshNeeded(false);
  }

  function focus(name: string) {
    requestAnimationFrame(() => form.current?.querySelector<HTMLElement>(`[data-transfer-field="${CSS.escape(name)}"]`)?.focus());
  }

  function checkSession() {
    if (!currentSession()) throw new Error("Сеанс изменился. Откройте форму заново.");
  }

  async function refreshPreview() {
    const value = await readTransferBasis(dealPath, dealId, funnel, stage, source);
    checkSession();
    setBasis(value);
    setForcedExpired(false);
    setRefreshNeeded(false);
    return value.preview;
  }

  async function run(action: () => Promise<void>) {
    if (locked.current) return;
    locked.current = true;
    setBusy(true);
    setError("");
    try {
      checkSession();
      await action();
    } catch (issue) {
      if (issue instanceof TransferRequestError) {
        if (issue.status === 409) setRefreshNeeded(true);
        if (issue.field) focus(issue.field === "nextStep" && overdue ? "nextDate" : issue.field);
      }
      setError(issue instanceof Error ? issue.message : "Не удалось проверить результат.");
    } finally {
      locked.current = false;
      setBusy(false);
    }
  }

  async function prepare() {
    const scope = rules?.step_scope;
    if (!basis || !preview || !scope) return;
    const due = minskManualAt(dueText);
    if (!attempt && (!stepText.trim() || !due || expired(due))) {
      setError(!stepText.trim() ? "Укажите следующий шаг." : "Укажите будущий срок по Минску.");
      focus(!stepText.trim() ? "nextStep" : "nextDate");
      return;
    }
    if (renewing && !attempt && due) {
      try {
        await transferRequest(`${path}/task-deadline`, {
          ...transferTarget(preview), ...scope, expected_edit_token: preview.expected_edit_token,
          expected_task_id: preview.renewable_task_id, expected_principal: preview.renewal_principal, next_step_at: due,
        });
      } catch (issue) {
        if (issue instanceof TransferRequestError && [400, 401, 403, 404, 422].includes(issue.status)) throw issue;
        const confirmed = await refreshPreview();
        if (confirmed.renewable_task_id !== preview.renewable_task_id || !confirmed.expected_transition.next_step_at
          || isoInstantMicros(confirmed.expected_transition.next_step_at) !== isoInstantMicros(due)) throw issue;
      }
    } else {
      const result = attempt ? await reconcileDealCardStep(attempt) : await saveDealCardStep({
          dealId, scope, editToken: preview.expected_edit_token, ruleVersion: basis.deal.card_rules?.version ?? 0,
          taskId: basis.deal.next_step_task?.id ?? null, taskFingerprint: basis.deal.next_step_task?.fingerprint ?? null,
          ownerId: null, counterpartyId: null, nextStep: stepText.trim(), dueAt: due!,
          reason: preview.expected_transition.next_step_at ? "Подготовка перевода между воронками" : "",
          prepareFunnelTransition: transferTarget(preview), session,
        }).catch(issue => { setRefreshNeeded(true); throw issue; });
      if (result.state === "unconfirmed") {
        setAttempt(result.attempt);
        throw new Error("Проверьте результат создания задачи перед повторной отправкой.");
      }
      if (result.state === "rejected") throw new TransferRequestError(result.status ?? 422, result.message, result.fieldId);
      setAttempt(undefined);
    }
    checkSession();
    onTaskSaved();
    try {
      await refreshPreview();
    } catch (issue) {
      setRefreshNeeded(true);
      throw issue;
    }
    focus(fields[0]?.id ?? "confirm");
  }

  function fieldValue(field: Field) {
    return draft[field.id] ?? (field.custom ? rules?.custom_fields?.find(item => item.id === field.id)?.value ?? ""
      : field.id === "nextDate" ? dueText : String(basis?.deal[field.key] ?? ""));
  }

  async function verifyTransfer(fieldsToCheck: Record<string, unknown>) {
    const actual = await transferRequest<TransferDealRead>(dealPath);
    checkSession();
    if (actual.id !== Number(dealId) || actual.funnel !== funnel || actual.stage !== stage) return false;
    return Object.entries(fieldsToCheck).every(([key, value]) => {
      if (key === "custom_update") {
        const { values } = value as { values: Record<string, string | null> };
        return Object.entries(values).every(([id, expected]) => actual.card_rules?.custom_fields?.find(field => field.id === id)?.value === expected);
      }
      if (key === "next_step_at" && typeof value === "string" && typeof actual[key] === "string") {
        return isoInstantMicros(value) === isoInstantMicros(actual[key]);
      }
      return actual[key] === value;
    });
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    await run(async () => {
      if (confirmAttempt) {
        if (await verifyTransfer(confirmAttempt)) { onTransferred(); return; }
        setConfirmAttempt(undefined);
        await refreshPreview();
        setError("Проверьте актуальные требования перед новым подтверждением.");
        return;
      }
      if (!preview || refreshNeeded || taskNeeded || repairProblem) return;
      if (rules?.requires_task && expired(preview.expected_transition.next_step_at)) {
        const latest = await refreshPreview();
        if (!expired(latest.expected_transition.next_step_at)
          && !latest.target_card_rules?.problems.some(problem => problem.task_required)) {
          setError("Срок задачи уже обновлён. Проверьте его и подтвердите перевод.");
          focus("confirm");
          return;
        }
        if (latest.renewable_task_id == null) {
          setError("Срок задачи прошёл. Обновите требования, чтобы проверить связанную задачу.");
          setRefreshNeeded(true);
          return;
        }
        setForcedExpired(true);
        focus("nextDate");
        return;
      }
      const changes: Record<string, unknown> = {};
      const custom: Record<string, string | null> = {};
      for (const field of fields) {
        const value = fieldValue(field).trim();
        const input = form.current?.querySelector<HTMLInputElement>(`[data-transfer-field="${CSS.escape(field.id)}"]`);
        if (input && (!input.validity.valid || (input.required && !value))) {
          setError(value ? `Проверьте поле «${field.title}».` : `Заполните поле «${field.title}».`);
          focus(field.id);
          return;
        }
        if (!Object.hasOwn(draft, field.id)) continue;
        if (field.custom) {
          custom[field.id] = value || null;
        } else if (field.key === "next_step_at") {
          changes[field.key] = minskManualAt(value);
        } else {
          changes[field.key] = field.type === "number" ? Number(value) : value;
        }
      }
      if (Object.keys(custom).length) changes.custom_update = { revision: rules?.custom_revision ?? 0, values: custom };
      try {
        const saved = await transferRequest<TransferDealRead>(dealPath, {
          ...changes, funnel, stage, expected_transition: preview.expected_transition,
          expected_edit_token: preview.expected_edit_token, target_stage_id: preview.target_stage_id,
          target_card_rule_version: preview.target_card_rule_version,
        });
        checkSession();
        if (saved.id !== Number(dealId) || saved.funnel !== funnel || saved.stage !== stage) throw new Error("Сверьте результат перевода.");
      } catch (issue) {
        if (issue instanceof TransferRequestError && [400, 401, 403, 404, 409, 422].includes(issue.status)) {
          if (issue.field === "nextStep") {
            const latest = await refreshPreview();
            if (latest.renewable_task_id != null && latest.target_card_rules?.problems.some(problem => problem.task_required)) {
              setError(issue.message);
              focus("nextDate");
              return;
            }
          }
          throw issue;
        }
        setConfirmAttempt(changes);
        if (!await verifyTransfer(changes)) throw new Error("Результат перевода неизвестен. Сначала проверьте сделку.");
      }
      onTransferred();
    });
  }

  const frozen = busy || Boolean(attempt) || Boolean(confirmAttempt);
  const sourceName = funnels.find(row => row.code === source.funnel)?.title ?? source.stageTitle;
  return (
    <form ref={form} noValidate onSubmit={event => void submit(event)} onClick={event => event.stopPropagation()} role="dialog" aria-modal="true"
      aria-label="Перевести сделку" className="flex max-h-[calc(100dvh-1.5rem)] w-full max-w-xl flex-col overflow-hidden rounded-2xl border border-line bg-surface text-ink shadow-pop">
      <header className="flex shrink-0 items-start justify-between gap-2 border-b border-line px-4 py-3 sm:px-5">
        <div><h3 className="text-lg font-bold">Перевести сделку</h3><p className="text-sm text-muted">Сделка № {source.number}</p></div>
        <button type="button" aria-label="Закрыть" onClick={onClose} disabled={busy} className="rounded-md p-2 text-muted"><X size={18} /></button>
      </header>
      <div className="min-h-0 space-y-3 overflow-y-auto px-4 py-3 sm:px-5" data-transfer-scroll>
        <p className="text-xs text-muted">Сейчас: {sourceName}{sourceName !== source.stageTitle ? ` · ${source.stageTitle}` : ""}</p>
        <div className={GRID}>
          <label className="grid gap-1 text-sm font-medium"><span id="transfer-funnel-label">Целевая воронка</span><select autoFocus
            aria-labelledby="transfer-funnel-label" className={INPUT} disabled={frozen} value={funnel}
            onChange={event => { resetTarget(); setStages([]); setStage(""); setLoading(false); setFunnel(event.target.value); }}>
            <option value="">Выберите воронку</option>{funnels.filter(row => row.code !== source.funnel).map(row => <option key={row.code} value={row.code}>{row.title}</option>)}
          </select></label>
          <label className="grid gap-1 text-sm font-medium"><span id="transfer-stage-label">Целевой этап</span><select
            aria-labelledby="transfer-stage-label" className={INPUT} disabled={!funnel || frozen} value={stage}
            onChange={event => { resetTarget(); setStage(event.target.value); setLoading(Boolean(event.target.value)); }}>
            <option value="">{funnel ? "Выберите этап" : "Сначала выберите воронку"}</option>{stages.map(row => <option key={row.id} value={row.id}>{row.title}</option>)}
          </select></label>
        </div>
        {loading && <p role="status" className="text-sm text-muted">Загрузка требований…</p>}
        {rules?.requires_task && <section className="space-y-2 rounded-xl border border-line bg-sunken p-3" aria-label="Связанная задача">
          <h4 className="text-sm font-semibold">Связанная задача</h4>
          {taskNeeded || attempt ? <>
            <p className="text-xs text-muted">{renewing ? "Срок задачи прошёл. Укажите новый срок по Минску."
              : "Целевой этап требует задачу. Она будет назначена ответственному за сделку."}</p>
            <div className={GRID}>
              <label className="grid gap-1 text-sm font-medium">Следующий шаг<input className={INPUT} data-transfer-field="nextStep" maxLength={128}
                placeholder="Например, уточнить объём" value={stepText} readOnly={Boolean(renewing || attempt)} disabled={busy} onChange={event => setValue("nextStep", event.target.value)} /></label>
              <label className="grid gap-1 text-sm font-medium"><span id="transfer-due-label">Срок по Минску</span><input className={INPUT} type="datetime-local"
                aria-labelledby="transfer-due-label" aria-describedby="transfer-due-example" data-transfer-field="nextDate" value={dueText}
                readOnly={Boolean(attempt)} disabled={busy} onChange={event => setValue("nextDate", event.target.value)} />
                <small id="transfer-due-example" className="font-normal text-muted">Например, завтра в 10:00</small></label>
            </div>
            <button type="button" className={PRIMARY} onClick={() => void run(prepare)} disabled={busy || refreshNeeded || !rules.step_scope || Boolean(repairProblem)}>
              {attempt ? "Проверить задачу" : renewing ? "Обновить срок задачи" : "Создать связанную задачу"}</button>
          </> : <p role="status" className="text-sm">{preview?.expected_transition.next_step} · {preview?.expected_transition.next_step_at &&
            minskWallFromInstant(preview.expected_transition.next_step_at)?.slice(0, 16).replace("T", " ")}</p>}
        </section>}
        {repairProblem && <p role="status" className="text-sm text-muted">{repairProblem.message}. Заполните поле в карточке сделки перед переводом.</p>}
        {fields.length > 0 && <section className="space-y-2 border-t border-line pt-3">
          <h4 className="text-sm font-semibold">Поля для выбранного этапа</h4>
          <div className={GRID}>{fields.map(field => {
            const required = rules?.required.includes(field.id) ?? false;
            return <label key={field.id} className="grid gap-1 text-sm font-medium">
              <span>{field.title}{required && <span aria-hidden="true"> *</span>}</span>
              <input className={INPUT} data-transfer-field={field.id} type={field.type} required={required} disabled={frozen}
                min={field.id === "probability" ? 0 : undefined} max={field.id === "probability" ? 100 : undefined}
                step={field.id === "probability" ? 1 : field.type === "number" ? "any" : undefined}
                value={fieldValue(field)} placeholder={field.example} onChange={event => setValue(field.id, event.target.value)} />
            </label>;
          })}</div>
        </section>}
        {error && <p role="alert" className="text-sm text-red-700">{error}</p>}
        {refreshNeeded && <button type="button" className={SECONDARY} disabled={busy} onClick={() => void run(async () => { await refreshPreview(); })}>Обновить требования</button>}
      </div>
      <footer className="flex shrink-0 flex-wrap justify-end gap-2 border-t border-line px-4 py-2 sm:px-5">
        <button type="button" disabled={busy} className={`${SECONDARY} max-sm:flex-1`} onClick={onClose}>Отмена</button>
        <button type="submit" data-transfer-field="confirm" disabled={busy || attempt !== undefined || (!confirmAttempt && (!preview || loading || refreshNeeded || taskNeeded || Boolean(repairProblem)))}
          className={`${PRIMARY} max-sm:flex-1`}>{confirmAttempt ? "Проверить перевод" : "Перевести сделку"}</button>
      </footer>
    </form>
  );
}
