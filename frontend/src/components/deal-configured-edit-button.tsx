"use client";

import { Pencil, X } from "lucide-react";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { DealFunnelTransfer, type DealTransferSource } from "@/components/deal-funnel-transfer";
import { DealCardClientPicker } from "@/components/deal-card-client-picker";
import { fetchCrmStaff, isoInstantMicros, updateDealFieldsIfCurrent, type CrmStaffMember } from "@/lib/api";
import { captureAuthGeneration } from "@/lib/auth-generation";
import { reconcileDealCardStep, saveDealCardStep, type DealCardStepAttempt, type DealCardStepScope } from "@/lib/deal-card-step";
import {
  DEAL_RULE_EDIT_FIELDS as RULE_FIELDS, DEAL_RULE_EDIT_REQUEST,
  dealRuleEditTarget, type DealRuleEditRequest,
} from "@/lib/sales-stages";
import { DEAL_NEXT_STEP_SAVED, minskManualAt, minskWallFromInstant } from "@/lib/board";
import { useUnsavedDocumentGuard } from "@/lib/use-unsaved-document-guard";
import type { ClientRow } from "@/lib/crm-directory";
import type { DealCardRules, DealCustomCardField } from "@/lib/types";

const INPUT = "w-full rounded-lg border border-line bg-surface px-3 py-2 text-sm text-ink outline-none focus:border-accent";
const INVALID_STEP = "Укажите следующий шаг, будущую дату и время по Минску.";

function RequiredMark({ show }: { show: boolean }) {
  return show ? <span aria-hidden="true" className="ml-1 text-accent-ink">* обязательно</span> : null;
}

function deadlineInputValue(value: string) {
  const match = /^(\d{1,2})\.(\d{1,2})\.(\d{4})$/.exec(value.trim());
  return match ? `${match[3]}-${match[2].padStart(2, "0")}-${match[1].padStart(2, "0")}` : value.trim();
}

export function DealConfiguredEditButton({
  dealId,
  editToken,
  title,
  company = "",
  amount,
  nextStep,
  nextStepAt,
  nextStepTaskId,
  nextStepTaskFingerprint,
  dealDate,
  expectedCloseDate = "",
  probability,
  priority = "",
  rules,
  shipDeadline = "",
  penaltyRatePct = null,
  penaltyCapPct = null,
  penaltyTerms = "",
  transferSource,
}: {
  dealId: string;
  editToken?: string;
  title: string;
  company?: string;
  amount: number;
  nextStep: string;
  nextStepAt?: string;
  nextStepTaskId?: number;
  nextStepTaskFingerprint?: string;
  dealDate: string;
  expectedCloseDate?: string;
  probability?: number;
  priority?: string;
  rules?: DealCardRules | null;
  shipDeadline?: string;
  penaltyRatePct?: number | null;
  penaltyCapPct?: number | null;
  penaltyTerms?: string;
  transferSource?: DealTransferSource;
}) {
  const router = useRouter();
  const [open, setOpen] = useState(false);
  const [transferSession, setTransferSession] = useState<string | null>(null);
  const transferring = transferSession !== null;
  const [focusField, setFocusField] = useState<string | null>(null);
  const [prepareTenderStep, setPrepareTenderStep] = useState(false);
  const [requiredForSubmission, setRequiredForSubmission] = useState<string[]>([]);
  const initial = useMemo(() => ({
    title,
    amount,
    next_step: nextStep,
    next_step_at: nextStepAt ? minskWallFromInstant(nextStepAt)?.slice(0, 16) ?? "" : "",
    deal_date: dealDate,
    expected_close_date: expectedCloseDate,
    probability: probability == null ? "" : String(probability),
    priority,
    ship_deadline: deadlineInputValue(shipDeadline),
    penalty_rate_pct: penaltyRatePct != null ? String(penaltyRatePct) : "",
    penalty_cap_pct: penaltyCapPct != null ? String(penaltyCapPct) : "",
    penalty_terms: penaltyTerms,
  }), [title, amount, nextStep, nextStepAt, dealDate, expectedCloseDate, probability, priority, shipDeadline,
    penaltyRatePct, penaltyCapPct, penaltyTerms]);
  const [form, setForm] = useState(initial);
  const [baseline, setBaseline] = useState(initial);
  const [customFields, setCustomFields] = useState<DealCustomCardField[]>([]);
  const [customDraft, setCustomDraft] = useState<Record<string, string>>({});
  const customRevision = useRef(0);
  const customChanges = Object.fromEntries(customFields.flatMap(field => {
    const entered = customDraft[field.id].trim();
    const value = (field.type === "number" ? entered.replace(",", ".") : entered) || null;
    return value === field.value ? [] : [[field.id, value]];
  }));
  const [client, setClient] = useState<ClientRow | null>(null);
  const [ownerId, setOwnerId] = useState<number | null>(null);
  const [owners, setOwners] = useState<CrmStaffMember[] | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [errorField, setErrorField] = useState<string | null>(null);
  const [reason, setReason] = useState("");
  const [unconfirmed, setUnconfirmed] = useState<DealCardStepAttempt | null>(null);
  const submitting = useRef(false);
  const editingToken = useRef<string | undefined>(undefined);
  const editingTaskId = useRef<number | null>(null);
  const editingTaskFingerprint = useRef<string | null>(null);
  const editingDueAt = useRef<string | null>(null);
  const editingStepScope = useRef<DealCardStepScope | null>(null);
  const editingRulesVersion = useRef<number | undefined>(undefined);
  const editingSession = useRef<string | null>(null);
  const dialogRef = useRef<HTMLDivElement>(null);
  const editTrigger = useRef<HTMLButtonElement>(null);
  const returnTrigger = useRef<HTMLButtonElement | null>(null);
  const onSaved = useRef<(() => void) | undefined>(undefined);
  const confirmClose = useUnsavedDocumentGuard(!transferring && open && (unconfirmed !== null || reason !== "" || client !== null || ownerId !== null ||
    Object.keys(customChanges).length > 0 || JSON.stringify(form) !== JSON.stringify(baseline)));
  const required = (id: string) => rules?.required.includes(id) || requiredForSubmission.includes(id);
  const completingSubmissionFields = requiredForSubmission.length > 0;
  const visible = (id: string) => required(id) || (!completingSubmissionFields && !rules?.hidden.includes(id));
  const editableCustomFields = completingSubmissionFields ? customFields.filter(field => required(field.id)) : customFields;
  const canEdit = rules?.can_edit !== false;
  const ruleVersion = rules === null ? 0 : rules?.version;
  const missingClient = (open && (focusField === "counterparty_id" || requiredForSubmission.includes("client"))) ||
    (rules?.problems.some(problem => problem.field_id === "client") ?? false);
  const taskProblem = rules?.problems.some(problem => problem.task_required) ?? false;
  const requiresTask = prepareTenderStep || (rules?.requires_task ?? taskProblem);
  const missingOwner = (requiresTask && rules?.owner_missing === true) ||
    (rules?.problems.some(problem => problem.field_id === "owner") ?? false);
  const canSelectOwner = (missingOwner || (open && (focusField === "owner_id" || requiredForSubmission.includes("owner"))))
    && rules?.can_assign_owner === true;
  const firstEditable = rules?.problems.find(problem => !problem.task_required
    && (RULE_FIELDS.has(problem.field_id) || rules.custom_fields?.some(field => field.id === problem.field_id))
    && (problem.field_id !== "owner" || canSelectOwner));
  const editMissing = firstEditable && (RULE_FIELDS.get(firstEditable.field_id) ?? firstEditable.field_id);
  const stepScope = rules?.step_scope ?? null;
  const planTask = requiresTask && (prepareTenderStep || taskProblem || form.next_step !== baseline.next_step ||
    form.next_step_at !== baseline.next_step_at);
  const oldDue = editingDueAt.current;
  const proposedDue = planTask && form.next_step_at
    ? (form.next_step_at === baseline.next_step_at && editingDueAt.current
      ? editingDueAt.current : minskManualAt(form.next_step_at))
    : null;
  const needsReason = planTask && oldDue !== null && proposedDue !== null
    && isoInstantMicros(oldDue) !== isoInstantMicros(proposedDue);

  const edit = useCallback((field: string | null = null, request?: DealRuleEditRequest) => {
    if (!canEdit) return;
    const tenderTask = request?.tenderTask;
    returnTrigger.current = request?.trigger ?? null;
    onSaved.current = request?.onSaved;
    editingToken.current = editToken;
    editingTaskId.current = nextStepTaskId ?? null;
    editingTaskFingerprint.current = nextStepTaskFingerprint ?? null;
    editingDueAt.current = nextStepAt && isoInstantMicros(nextStepAt) !== null
      ? (/(?:Z|[+-]\d{2}:\d{2})$/.test(nextStepAt) ? nextStepAt : nextStepAt + "Z") : null;
    editingStepScope.current = tenderTask?.scope ?? stepScope;
    editingRulesVersion.current = ruleVersion;
    editingSession.current = captureAuthGeneration();
    setFocusField(field);
    setPrepareTenderStep(tenderTask !== undefined);
    setRequiredForSubmission(request?.requiredFieldIds ?? []);
    setForm(initial);
    setBaseline(initial);
    const fields = rules?.custom_fields ?? [];
    customRevision.current = rules?.custom_revision ?? 0;
    setCustomFields(fields);
    setCustomDraft(Object.fromEntries(fields.map(field => [field.id, field.value ?? ""])));
    setClient(null);
    setOwnerId(null);
    setOwners(null);
    setReason("");
    setUnconfirmed(null);
    setError("");
    setErrorField(null);
    setOpen(true);
  }, [canEdit, editToken, initial, nextStepAt, nextStepTaskFingerprint, nextStepTaskId, rules, ruleVersion, stepScope]);

  useEffect(() => {
    if (!open || !canSelectOwner) return;
    let active = true;
    void fetchCrmStaff().then(rows => { if (active) setOwners(rows); });
    return () => { active = false; };
  }, [open, canSelectOwner]);

  useEffect(() => {
    function openRequiredField(event: Event) {
      const request = (event as CustomEvent<DealRuleEditRequest>).detail;
      if (open || !editToken || request?.dealId !== dealId ||
        request.generation !== captureAuthGeneration()) return;
      const target = dealRuleEditTarget(rules, request.fieldId, request.tenderTask);
      if (target) edit(target, request);
    }

    window.addEventListener(DEAL_RULE_EDIT_REQUEST, openRequiredField);
    return () => window.removeEventListener(DEAL_RULE_EDIT_REQUEST, openRequiredField);
  }, [dealId, edit, editToken, open, rules]);

  useLayoutEffect(() => {
    if (open && focusField) dialogRef.current?.querySelector<HTMLElement>(`[data-edit-field="${focusField}"]`)?.focus();
  }, [open, focusField]);

  useLayoutEffect(() => {
    if (!open || !errorField || saving) return;
    const field = dialogRef.current?.querySelector<HTMLElement>(`[data-edit-field="${errorField}"]`);
    field?.closest("label")?.scrollIntoView({ block: "nearest" });
    field?.focus({ preventScroll: true });
  }, [open, errorField, saving]);

  function reject(message: string, fieldId?: string) {
    setError(message);
    setErrorField(customFields.find(field => field.id === fieldId)?.id ?? null);
  }

  function close() {
    if (!submitting.current && confirmClose()) {
      closeEditor();
    }
  }

  function closeEditor() {
    setOpen(false);
    setTransferSession(null);
    setPrepareTenderStep(false);
    setRequiredForSubmission([]);
    const trigger = returnTrigger.current;
    (trigger?.isConnected ? trigger : editTrigger.current)?.focus();
  }

  function finishSaved() {
    closeEditor();
    onSaved.current?.();
    if (planTask) {
      window.dispatchEvent(new CustomEvent(DEAL_NEXT_STEP_SAVED, { detail: { dealId: Number(dealId) } }));
    }
    router.refresh();
  }

  async function save() {
    if (submitting.current || !canEdit) return;
    const session = editingSession.current;
    if (unconfirmed) {
      submitting.current = true;
      setSaving(true);
      try {
        const result = await reconcileDealCardStep(unconfirmed);
        if (result.state === "saved" && session === captureAuthGeneration()) {
          setUnconfirmed(null);
          finishSaved();
        } else {
          setError("Запись пока не подтверждена. Сверьте результат ещё раз или откройте карточку в другой вкладке.");
        }
      } finally {
        submitting.current = false;
        setSaving(false);
      }
      return;
    }
    if (session !== captureAuthGeneration()) {
      setError("Сеанс изменился. Закройте форму и откройте её заново.");
      return;
    }
    const token = editingToken.current;
    if (!token) { setError("Версия полей сделки не получена. Обновите карточку перед сохранением."); return; }
    const dueChanged = form.next_step_at !== baseline.next_step_at;
    const dueAt = dueChanged && form.next_step_at ? minskManualAt(form.next_step_at) : null;
    if (dueChanged && form.next_step_at && dueAt === null) {
      setError("Укажите корректный срок следующего шага.");
      return;
    }
    const probabilityChanged = form.probability !== baseline.probability;
    const probabilityValue = form.probability === "" ? null : Number(form.probability);
    if (probabilityChanged && probabilityValue !== null
      && (!Number.isInteger(probabilityValue) || probabilityValue < 0 || probabilityValue > 100)) {
      setError("Укажите целую вероятность от 0 до 100.");
      return;
    }
    if (planTask && (!form.next_step.trim() || !proposedDue || Date.parse(proposedDue) <= Date.now())) {
      setError(INVALID_STEP);
      return;
    }
    if (needsReason && !reason.trim()) {
      setError("Укажите причину переноса срока.");
      return;
    }
    submitting.current = true;
    setSaving(true);
    setError("");
    setErrorField(null);
    try {
      const fields = {
        ...(form.title !== baseline.title ? { title: form.title } : {}),
        ...(Object.keys(customChanges).length ? {
          custom_update: { revision: customRevision.current, values: customChanges },
        } : {}),
        ...(form.amount !== baseline.amount ? { amount: Number(form.amount) } : {}),
        ...(form.deal_date !== baseline.deal_date ? { deal_date: form.deal_date } : {}),
        ...(form.expected_close_date !== baseline.expected_close_date
          ? { expected_close_date: form.expected_close_date.trim() || null } : {}),
        ...(probabilityChanged ? { probability: probabilityValue } : {}),
        ...(form.priority !== baseline.priority ? { priority: form.priority } : {}),
        // Крайняя дата отгрузки + штраф; пустое поле → null. Смена даты → сигнал в закупки (бэк).
        ...(visible("deadline") && form.ship_deadline !== baseline.ship_deadline
          ? { ship_deadline: form.ship_deadline || null } : {}),
        ...(form.penalty_rate_pct !== baseline.penalty_rate_pct
          ? { penalty_rate_pct: form.penalty_rate_pct === "" ? null : Number(form.penalty_rate_pct) } : {}),
        ...(form.penalty_cap_pct !== baseline.penalty_cap_pct
          ? { penalty_cap_pct: form.penalty_cap_pct === "" ? null : Number(form.penalty_cap_pct) } : {}),
        ...(form.penalty_terms !== baseline.penalty_terms ? { penalty_terms: form.penalty_terms || null } : {}),
      };
      const counterpartyId = missingClient ? client?.id ?? null : null;
      const responsibleId = canSelectOwner ? ownerId : null;
      if (proposedDue) {
        const version = editingRulesVersion.current;
        if (!version) { setError("Версия правила не получена. Обновите карточку."); return; }
        const scope = editingStepScope.current;
        if (!scope) { setError("Подтвердите юрлицо сделки перед назначением задачи."); return; }
        const result = await saveDealCardStep({
          dealId, scope, editToken: token, ruleVersion: version, taskId: editingTaskId.current,
          taskFingerprint: editingTaskFingerprint.current,
          ownerId: responsibleId, counterpartyId, nextStep: form.next_step.trim(), dueAt: proposedDue,
          reason: reason.trim(), fields, prepareTenderSubmission: prepareTenderStep, session,
        });
        if (session !== captureAuthGeneration()) return;
        if (result.state === "unconfirmed") {
          setUnconfirmed(result.attempt);
          setError("Сервер ещё не подтвердил запись. Нажмите «Проверить сохранение».");
          return;
        }
        if (result.state === "rejected") { reject(result.message, result.fieldId); return; }
        finishSaved();
        return;
      }
      const result = await updateDealFieldsIfCurrent(dealId, {
        ...fields,
        ...(counterpartyId !== null ? { counterparty_id: counterpartyId } : {}),
        ...(responsibleId !== null ? { owner_id: responsibleId } : {}),
        ...(form.next_step !== baseline.next_step ? { next_step: form.next_step || null } : {}),
        ...(dueChanged ? { next_step_at: dueAt } : {}),
      }, token, editingRulesVersion.current);
      if (session !== captureAuthGeneration()) return;
      if (result === "conflict") { setError("Сделка или правила изменились. Скопируйте свои правки и обновите карточку перед сохранением."); return; }
      if (typeof result === "object") { reject(result.validationMessage, result.validationFieldId); return; }
      if (result !== "saved") { setError("Сервер не подтвердил сохранение. Изменения оставлены в форме; проверьте карточку перед повтором."); return; }
      finishSaved();
    } catch (failure) {
      setError(planTask && failure instanceof Error ? failure.message :
        "Результат сохранения неизвестен. Проверьте сделку перед повторной отправкой.");
    } finally {
      submitting.current = false;
      setSaving(false);
    }
  }

  return (
    <>
      {canEdit && <button
        ref={editTrigger}
        onClick={() => edit()}
        title="Редактировать сделку"
        className="flex h-8 w-8 items-center justify-center rounded-lg border border-line text-muted hover:bg-sunken"
      >
        <Pencil size={15} />
      </button>}
      {rules && (!rules.stage_available || rules.problems.length > 0) && (
        <div className="w-full rounded-lg bg-sunken px-3 py-2 text-xs text-ink" role="status">
          {!rules.stage_available ? "Проверьте этап сделки. Его нет в действующей воронке." : (
            <>
              <p className="font-semibold">Проверьте обязательные поля</p>
              <ul className="my-1 space-y-1">
                {rules.problems.map(problem => <li key={problem.field_id}>{problem.message}</li>)}
              </ul>
              {rules.can_edit && editToken && editMissing && (
                <button type="button" onClick={() => edit(editMissing)} className="text-accent-ink underline">Заполнить поля</button>
              )}
              {missingOwner && !canSelectOwner && <p>Ответственного назначает руководитель.</p>}
              {taskProblem && rules.can_edit && editToken && !editMissing && (!missingOwner || canSelectOwner) && (
                <button type="button" onClick={() => edit(canSelectOwner ? "owner_id" : "next_step")}
                  className="text-accent-ink underline">Запланировать шаг</button>
              )}
              {taskProblem && !rules.can_edit && (
                <a href="#deal-tasks" className="text-accent-ink underline">Открыть задачи</a>
              )}
            </>
          )}
        </div>
      )}
      {open && canEdit && (
        <div
          className={`fixed inset-0 z-50 flex items-center justify-center bg-black/30 ${transferring ? "p-3" : "p-4"}`}
          onClick={transferring ? undefined : close}
        >
          {transferring && transferSource ? <DealFunnelTransfer dealId={dealId} source={transferSource}
            session={transferSession} onClose={closeEditor} onTaskSaved={() => {
              window.dispatchEvent(new CustomEvent(DEAL_NEXT_STEP_SAVED, { detail: { dealId: Number(dealId) } }));
              router.refresh();
            }} onTransferred={finishSaved} /> : (
          <div
            ref={dialogRef}
            onClick={(e) => e.stopPropagation()}
            role="dialog"
            aria-label="Редактировать сделку"
            className="flex max-h-[90vh] w-full max-w-md flex-col overflow-hidden rounded-2xl bg-surface p-5 shadow-pop"
          >
            <div className="mb-4 flex shrink-0 items-center justify-between">
              <h3 className="text-lg font-semibold text-ink">Редактировать сделку</h3>
              <button onClick={close} disabled={saving} aria-label="Закрыть" className="text-faint hover:text-muted">
                <X size={20} />
              </button>
            </div>
            {transferSource && editToken && !prepareTenderStep && <button type="button"
              disabled={saving || unconfirmed !== null}
              onClick={() => {
                if (!confirmClose()) return;
                if (!editingSession.current || captureAuthGeneration() !== editingSession.current) {
                  setError("Сеанс изменился. Откройте форму заново.");
                  return;
                }
                setTransferSession(editingSession.current);
              }}
              className="mb-3 self-start text-left text-sm font-semibold text-accent-ink underline disabled:opacity-50">
              Перевести в другую воронку
            </button>}
            <div className="min-h-0 overflow-y-auto pr-1" data-deal-edit-scroll>
              <fieldset disabled={saving || unconfirmed !== null} className="min-w-0 space-y-3">
                {missingClient && <DealCardClientPicker initialName={company} selected={client} disabled={saving}
                  onSelect={setClient} />}
                {canSelectOwner && <label className="block">
                  <span className="mb-1 block text-xs font-medium text-muted">Ответственный<RequiredMark show /></span>
                  <select data-edit-field="owner_id" aria-required="true" disabled={saving} value={ownerId ?? ""}
                    onChange={event => setOwnerId(event.target.value ? Number(event.target.value) : null)} className={INPUT}>
                    <option value="">{owners === null ? "Загрузка сотрудников…" : "Выберите сотрудника CRM"}</option>
                    {owners?.map(owner => <option key={owner.employee_id} value={owner.employee_id}>{owner.full_name}</option>)}
                  </select>
                  {owners?.length === 0 && <span role="status" className="text-xs text-muted">
                    Список сотрудников недоступен или пуст.
                  </span>}
                </label>}
                {visible("title") && <label className="block">
                  <span className="mb-1 block text-xs font-medium text-muted">Описание<RequiredMark show={required("title")} /></span>
                  <input
                    data-edit-field="title"
                    aria-required={required("title") || undefined}
                    value={form.title}
                    onChange={(e) => setForm({ ...form, title: e.target.value })}
                    className={INPUT}
                  />
                </label>}
                {(!completingSubmissionFields || visible("amount")) && <div className="grid grid-cols-2 gap-3">
                  {visible("amount") && <label className="block">
                    <span className="mb-1 block text-xs font-medium text-muted">Сумма сделки<RequiredMark show={required("amount")} /></span>
                    <input
                      data-edit-field="amount"
                      aria-required={required("amount") || undefined}
                      type="number"
                      min={0}
                      value={form.amount}
                      onChange={(e) => setForm({ ...form, amount: Number(e.target.value) })}
                      className={INPUT}
                    />
                  </label>}
                  {!completingSubmissionFields && <label className="block">
                    <span className="mb-1 block text-xs font-medium text-muted">Дата</span>
                    <input
                      value={form.deal_date}
                      onChange={(e) => setForm({ ...form, deal_date: e.target.value })}
                      placeholder="12.05.2024"
                      className={INPUT}
                    />
                  </label>}
                </div>}
                {(required("closeDate") || focusField === "expected_close_date") && <label className="block">
                  <span className="mb-1 block text-xs font-medium text-muted">Плановая дата закрытия<RequiredMark show /></span>
                  <input data-edit-field="expected_close_date" aria-required="true" value={form.expected_close_date}
                    onChange={e => setForm({ ...form, expected_close_date: e.target.value })} className={INPUT}
                    placeholder="дд.мм.гггг" maxLength={32} />
                </label>}
                {(required("probability") || focusField === "probability") && <label className="block">
                  <span className="mb-1 block text-xs font-medium text-muted">Вероятность, %<RequiredMark show /></span>
                  <input data-edit-field="probability" aria-required="true" type="number" min={0} max={100}
                    value={form.probability} onChange={e => setForm({ ...form, probability: e.target.value })} className={INPUT} />
                </label>}
                {(required("priority") || focusField === "priority") && <label className="block">
                  <span className="mb-1 block text-xs font-medium text-muted">Приоритет<RequiredMark show /></span>
                  <select data-edit-field="priority" aria-required="true" value={form.priority}
                    onChange={e => setForm({ ...form, priority: e.target.value })} className={INPUT}>
                    <option value="">Выберите приоритет</option>
                    {["Высокий", "Средний", "Низкий"].map(value => <option key={value}>{value}</option>)}
                  </select>
                </label>}
                {(requiresTask || visible("nextStep") || visible("nextDate")) && <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  {(requiresTask || visible("nextStep")) && <label className="block">
                    <span className="mb-1 block text-xs font-medium text-muted">Следующий шаг<RequiredMark show={prepareTenderStep || required("nextStep")} /></span>
                    <input
                      data-edit-field="next_step"
                      aria-required={prepareTenderStep || required("nextStep") || undefined}
                      placeholder={prepareTenderStep ? "Сверить статус заявки" : "Уточнить дату поставки"}
                      value={form.next_step}
                      maxLength={128}
                      onChange={(event) => {
                        setForm({ ...form, next_step: event.target.value });
                        if (error === INVALID_STEP) setError("");
                      }}
                      className={INPUT}
                    />
                  </label>}
                  {(requiresTask || visible("nextDate")) && <label className="block">
                    <span className="mb-1 block text-xs font-medium text-muted">Срок (Минск)<RequiredMark show={requiresTask || required("nextDate")} /></span>
                    <input
                      type="datetime-local"
                      data-edit-field="next_step_at"
                      aria-required={requiresTask || required("nextDate") || undefined}
                      value={form.next_step_at}
                      onChange={(event) => {
                        setForm({ ...form, next_step_at: event.target.value });
                        if (error === INVALID_STEP) setError("");
                      }}
                      className={INPUT}
                    />
                  </label>}
                </div>}
                {planTask && <p className="text-xs text-muted">Задача появится у ответственного за сделку.</p>}
                {needsReason && <label className="block">
                  <span className="mb-1 block text-xs font-medium text-muted">Причина переноса<RequiredMark show /></span>
                  <input aria-required="true" aria-label="Причина переноса" value={reason} maxLength={500}
                    onChange={event => {
                      setReason(event.target.value);
                      if (event.target.value.trim() && error === "Укажите причину переноса срока.") setError("");
                    }} className={INPUT} />
                </label>}
                {visible("deadline") && <label className="block">
                  <span className="mb-1 block text-xs font-medium text-muted">
                    Крайняя дата отгрузки<RequiredMark show={required("deadline")} />
                  </span>
                  <input
                    data-edit-field="ship_deadline"
                    aria-label="Крайняя дата отгрузки"
                    aria-required={required("deadline") || undefined}
                    type="date"
                    value={form.ship_deadline}
                    onChange={(e) => setForm({ ...form, ship_deadline: e.target.value })}
                    className={INPUT}
                  />
                  <span className="mt-1 block text-[11px] text-faint">
                    Уходит сигналом в закупки — чтобы успели к сроку.
                  </span>
                </label>}
                {!completingSubmissionFields && <div className="grid grid-cols-2 gap-3">
                  <label className="block">
                    <span className="mb-1 block text-xs font-medium text-muted">Штраф, %/день</span>
                    <input
                      type="number"
                      min={0}
                      max={9999.99}
                      step={0.01}
                      value={form.penalty_rate_pct}
                      onChange={(e) => setForm({ ...form, penalty_rate_pct: e.target.value })}
                      placeholder="0.1"
                      className={INPUT}
                    />
                  </label>
                  <label className="block">
                    <span className="mb-1 block text-xs font-medium text-muted">
                      Потолок, % от суммы
                    </span>
                    <input
                      type="number"
                      min={0}
                      max={9999.99}
                      step={0.01}
                      value={form.penalty_cap_pct}
                      onChange={(e) => setForm({ ...form, penalty_cap_pct: e.target.value })}
                      placeholder="10"
                      className={INPUT}
                    />
                  </label>
                </div>}
                {!completingSubmissionFields && <label className="block">
                  <span className="mb-1 block text-xs font-medium text-muted">
                    Условия штрафа (примечание)
                  </span>
                  <input
                    value={form.penalty_terms}
                    onChange={(e) => setForm({ ...form, penalty_terms: e.target.value })}
                    placeholder="0,1% в день, до 10%"
                    maxLength={512}
                    className={INPUT}
                  />
                </label>}
                {editableCustomFields.length > 0 && <div className="space-y-3 border-t border-line pt-3">
                  {editableCustomFields.map(field => <label key={field.id} className="block">
                    <span className="mb-1 block text-xs font-medium text-muted">
                      {field.label}<RequiredMark show={required(field.id)} />
                      <span className="ml-1 font-normal text-faint">· {field.block}</span>
                    </span>
                    <input data-edit-field={field.id} aria-label={field.label}
                      aria-required={required(field.id) || undefined}
                      aria-invalid={errorField === field.id || undefined}
                      aria-describedby={errorField === field.id ? "deal-custom-field-error" : undefined}
                      type={field.type === "phone" ? "tel" : field.type === "number" ? "text" : field.type}
                      inputMode={field.type === "number" ? "decimal" : undefined}
                      value={customDraft[field.id]} maxLength={2000} className={INPUT}
                      onChange={event => {
                        setCustomDraft({ ...customDraft, [field.id]: event.target.value });
                        if (errorField === field.id) { setError(""); setErrorField(null); }
                      }} />
                    {errorField === field.id && <span id="deal-custom-field-error" role="alert"
                      className="mt-1 block text-xs text-red-700">{error}</span>}
                  </label>)}
                </div>}
              </fieldset>
            </div>
            {error && !errorField && <p role="alert" className="mt-3 text-sm text-red-700">{error}</p>}
            <div className="mt-4 flex shrink-0 flex-wrap justify-end gap-2">
              <button
                onClick={close}
                disabled={saving}
                className="rounded-lg border border-line px-4 py-2 text-sm font-medium text-muted"
              >
                Отмена
              </button>
              <button
                onClick={save}
                disabled={saving}
                className="rounded-lg bg-accent px-4 py-2 text-sm font-medium text-white hover:bg-accent-ink disabled:opacity-60"
              >
                {saving ? "Сохранение..." : unconfirmed ? "Проверить сохранение" : "Сохранить и закрыть"}
              </button>
            </div>
          </div>
          )}
        </div>
      )}
    </>
  );
}
