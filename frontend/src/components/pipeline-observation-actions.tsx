"use client";

import { useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { captureAuthGeneration } from "@/lib/auth-generation";
import { updateDealFieldsIfCurrent } from "@/lib/api";
import { DEAL_NEXT_STEP_SAVED, minskManualAt, minskPresetAt, minskWallFromInstant, serverStepInstant } from "@/lib/board";
import { retryDealCardStep, saveDealCardStep, type DealCardStepReplay, type DealCardStepScope } from "@/lib/deal-card-step";

const input = "min-h-10 w-full rounded-lg border border-line bg-canvas px-3 py-2";
const button = "min-h-10 rounded-lg border border-line px-3 py-2 text-sm font-semibold";

function ActionDialog({ title, children, busy, onClose }: {
  title: string; children: ReactNode; busy: boolean; onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => { dialog.current?.showModal(); }, []);
  return <dialog ref={dialog} aria-label={title} className="m-auto w-[calc(100%-24px)] max-w-lg rounded-xl border border-line bg-surface p-4 text-ink backdrop:bg-black/40"
    onCancel={event => { event.preventDefault(); if (!busy) onClose(); }}>
    <h2 className="mb-3 text-lg font-bold">{title}</h2>{children}
  </dialog>;
}

type StepSource = {
  id: number; owner_id: number | null; closed_date?: string | null;
  next_step: string | null; next_step_at: string | null;
  card_edit_token: string;
  stage_info: { kind: string } | null;
  card_rules: { version: number; can_edit: boolean; requires_task?: boolean; step_scope: DealCardStepScope | null; hidden: string[] } | null;
  next_step_task: { id: number; fingerprint: string } | null;
};

export function ObservationStep({ id, label, onClose, onSaved }: {
  id: number; label: string; onClose: () => void; onSaved: () => void;
}) {
  const [source, setSource] = useState<StepSource>();
  const [text, setText] = useState("");
  const [due, setDue] = useState("");
  const [reason, setReason] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [attempt, setAttempt] = useState<DealCardStepReplay>();
  const [session] = useState(captureAuthGeneration);
  useEffect(() => {
    const controller = new AbortController();
    void fetch(`/api/sales/deals/${id}`, { cache: "no-store", signal: controller.signal })
      .then(async response => {
        if (!response.ok) throw new Error("Не удалось открыть сделку.");
        const data = await response.json() as StepSource;
        if (controller.signal.aborted) return;
        if (data.id !== id || data.closed_date || data.stage_info?.kind !== "normal"
            || data.card_rules?.can_edit === false || (data.card_rules?.requires_task && !data.card_rules.step_scope)
            || data.card_rules?.hidden?.includes("next_step") || !data.owner_id) {
          throw new Error("Следующий шаг недоступен для изменения. Проверьте этап и ответственного в карточке.");
        }
        const currentDue = data.next_step_at ? serverStepInstant(data.next_step_at) : null;
        setText(data.next_step ?? "");
        setDue(minskWallFromInstant(currentDue && currentDue > Date.now()
          ? new Date(currentDue).toISOString() : minskPresetAt(1, Date.now())) ?? "");
        setSource(data);
      }).catch((cause: Error) => { if (!controller.signal.aborted) setError(cause.message); });
    return () => controller.abort();
  }, [id]);

  const newDate = minskManualAt(due);
  const oldDate = source?.next_step_at ? serverStepInstant(source.next_step_at) : null;
  const moved = oldDate !== null && newDate !== null && Date.parse(newDate) !== oldDate;
  const changed = source && newDate !== null
    && (text.trim() !== (source.next_step ?? "").trim() || oldDate !== Date.parse(newDate));
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const rules = source?.card_rules;
    if (busy || !source || !newDate || (!changed && !attempt)
      || captureAuthGeneration() !== session) return;
    setBusy(true);
    setError("");
    try {
      if (!rules?.step_scope) {
        const result = await updateDealFieldsIfCurrent(String(id), {
          next_step: text.trim(), next_step_at: newDate,
        }, source.card_edit_token, rules?.version ?? 0);
        if (result === "saved") {
          window.dispatchEvent(new CustomEvent(DEAL_NEXT_STEP_SAVED, { detail: { dealId: id } }));
          onSaved();
        } else setError(typeof result === "object" ? result.validationMessage || "Проверьте поля сделки."
          : result === "conflict" ? "Следующий шаг уже изменился. Откройте форму заново."
            : "Сохранение не подтверждено. Откройте карточку и проверьте шаг.");
        return;
      }
      const result = attempt ? await retryDealCardStep(attempt) : await saveDealCardStep({
        dealId: String(id), scope: rules.step_scope, ruleVersion: rules.version, editToken: source.card_edit_token,
        taskId: source.next_step_task?.id ?? null, taskFingerprint: source.next_step_task?.fingerprint ?? null,
        ownerId: null, counterpartyId: null, nextStep: text.trim(), dueAt: newDate, reason: reason.trim(), session,
      });
      if (result.state === "saved") {
        window.dispatchEvent(new CustomEvent(DEAL_NEXT_STEP_SAVED, { detail: { dealId: id } }));
        onSaved();
      } else if (result.state === "unconfirmed") {
        setAttempt(result.attempt);
        setError("Сохранение ещё подтверждается. Повтор использует тот же запрос.");
      } else { setAttempt(undefined); setError(result.message); }
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Не удалось сохранить следующий шаг.");
    } finally { setBusy(false); }
  }

  return <ActionDialog title={label} busy={busy || Boolean(attempt)} onClose={onClose}>
    {error && <p role="alert" className="mb-3 text-sm text-red-700 dark:text-red-300">{error}</p>}
    {!source && !error && <p role="status" className="mb-3 text-sm">Загрузка текущего шага…</p>}
    <form className="space-y-3" onSubmit={submit}>
      {source && <fieldset disabled={busy || Boolean(attempt)} className="space-y-2">
        <label className="block text-sm">Что сделать<input autoFocus className={input} required maxLength={128}
          placeholder="Например, уточнить срок поставки" value={text} onChange={event => setText(event.target.value)} /></label>
        <label className="block text-sm">Дата и время по Минску<input className={input} required
          type="datetime-local" value={due} onChange={event => setDue(event.target.value)} /></label>
        {moved && source.card_rules?.step_scope && <label className="block text-sm">Почему меняется срок<input className={input} required maxLength={500}
          placeholder="Например, клиент попросил перезвонить завтра" value={reason} onChange={event => setReason(event.target.value)} /></label>}
      </fieldset>}
      <div className="flex flex-wrap justify-end gap-2">
        {!attempt && <button type="button" className={button} disabled={busy} onClick={onClose}>Отмена</button>}
        {source && <button type="submit" className={`${button} bg-accent text-white`} disabled={busy || !text.trim() || !newDate || (!changed && !attempt)}>
          {attempt ? "Проверить или повторить" : "Сохранить шаг"}</button>}
      </div>
    </form>
  </ActionDialog>;
}

type Authority = { organization_id: number; installation_revision: number; actor_user_id: number };
type RuleVersion = { version: number; rules: { minimum_sample: number | null; stage_days: Record<string, number> } };

export function ObservationRules({ funnel, stages, onSaved }: {
  funnel: string; stages: { id: string; title: string }[]; onSaved: () => void;
}) {
  const [authority, setAuthority] = useState<Authority>();
  const [visible, setVisible] = useState(false);
  const [version, setVersion] = useState<RuleVersion>();
  const [minimum, setMinimum] = useState("");
  const [norms, setNorms] = useState<Record<string, string>>({});
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [session] = useState(captureAuthGeneration);
  const path = authority
    ? `/api/sales/organizations/${authority.organization_id}/crm-config/stage-observation-rules/${encodeURIComponent(funnel)}?installation_revision=${authority.installation_revision}`
    : "";
  useEffect(() => {
    const controller = new AbortController();
    void fetch("/api/sales/crm-config/context", { cache: "no-store", signal: controller.signal })
      .then(async response => response.ok ? await response.json() as { authority: Authority } : null)
      .then(data => { if (data && !controller.signal.aborted) setAuthority(data.authority); })
      .catch(() => undefined);
    return () => controller.abort();
  }, []);
  useEffect(() => {
    if (!visible || !path) return;
    const controller = new AbortController();
    void fetch(path, { cache: "no-store", signal: controller.signal }).then(async response => {
      if (!response.ok) throw new Error();
      const data = await response.json() as RuleVersion;
      if (controller.signal.aborted) return;
      setVersion(data);
      setMinimum(String(data.rules.minimum_sample ?? ""));
      setNorms(Object.fromEntries(Object.entries(data.rules.stage_days).map(([id, days]) => [id, String(days)])));
    }).catch(() => { if (!controller.signal.aborted) setError("Не удалось загрузить нормы воронки."); });
    return () => controller.abort();
  }, [visible, path]);
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!authority || !version || busy || captureAuthGeneration() !== session) return;
    setBusy(true);
    setError("");
    try {
      const response = await fetch(path, {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          expected_version: version.version, expected_actor_user_id: authority.actor_user_id, reason,
          rules: {
            minimum_sample: minimum ? Number(minimum) : null,
            stage_days: Object.fromEntries(stages.filter(stage => norms[stage.id]).map(stage => [stage.id, Number(norms[stage.id])])),
          },
        }),
      });
      if (!response.ok) throw new Error(response.status === 409 ? "Настройки изменились. Откройте заново." : "Не удалось сохранить нормы.");
      setVisible(false);
      onSaved();
    } catch (cause) { setError(cause instanceof Error ? cause.message : "Не удалось сохранить нормы."); }
    finally { setBusy(false); }
  }
  if (!authority) return null;
  return <>
    <button type="button" className={button} onClick={() => {
      setVersion(undefined); setReason(""); setError(""); setVisible(true);
    }}>Нормы и предупреждения</button>
    {visible && <ActionDialog title="Нормы и предупреждения" busy={busy} onClose={() => setVisible(false)}>
      {error && <p role="alert" className="mb-3 text-sm text-red-700 dark:text-red-300">{error}</p>}
      {!version && !error && <p role="status">Загрузка норм…</p>}
      <form onSubmit={submit} className="space-y-3">
        {version && <fieldset disabled={busy} className="max-h-[55vh] space-y-2 overflow-auto">
          <label className="block text-sm">Минимальный размер выборки<input className={input} value={minimum}
            onChange={event => setMinimum(event.target.value)} type="number" min={5} max={500} placeholder="Порог не задан" /></label>
          {stages.map(stage => <label key={stage.id} className="block text-sm">{stage.title}, дней
            <input className={input} type="number" min={1} max={365} placeholder="Без нормы" value={norms[stage.id] ?? ""}
              onChange={event => setNorms(values => ({ ...values, [stage.id]: event.target.value }))} /></label>)}
          <label className="block text-sm">Причина изменения<input className={input} value={reason} required minLength={3} maxLength={500}
            onChange={event => setReason(event.target.value)} /></label>
        </fieldset>}
        <div className="flex justify-end gap-2">
          <button type="button" className={button} disabled={busy} onClick={() => setVisible(false)}>Отмена</button>
          {version && <button type="submit" className={`${button} bg-accent text-white`} disabled={busy}>Сохранить нормы</button>}
        </div>
      </form>
    </ActionDialog>}
  </>;
}
