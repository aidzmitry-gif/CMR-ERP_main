"use client";

import { useEffect, useRef, useState } from "react";
import { captureAuthGeneration } from "@/lib/auth-generation";

type Request = { id: number; number: string; item: string; amount: string };
type Plan = { plan_id: string; plan_revision: number; expense_entry_id: number; amount: string };
type Candidate = Plan & {
  order_link_id: number; order_number: string; expense_id: number; expense_version: number;
  prepared_by_current_user: boolean;
};
type Handoff = Plan & { cash_on: string; payment: { entry_id: number; posting_date: string } | null };
type Workspace = {
  organization_id: number; principal: string; request_id: number; revision: number; request: Request;
  reservation: { state: "held" | "released"; article_id: number; cash_on: string; amount: string } | null;
  active_handoffs: Handoff[]; untransferred_amount: string | null;
  matched_orders: { id: number; number: string }[];
  candidates: Candidate[];
  preview: { available: string | null; available_after_request: string | null; exceeds_limit: boolean | null } | null;
  access: { write: boolean; exception: boolean; approve: boolean };
};
type Intent = {
  path: string; body: string; principal: string; key: string; success: string;
  requestId: number; plan?: Plan; revision: number; state: string; orderLinkId?: number;
};

const control = "min-h-10 max-w-full rounded-lg border border-line bg-surface px-2.5 py-2 text-sm";
const action = `${control} border-accent font-semibold text-accent disabled:opacity-50`;
const money = new Intl.NumberFormat("ru-BY", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const amount = (value: string | null | undefined) => value == null ? "Нет данных" : `${money.format(value as `${number}`)} BYN`;
const label = (request: Request) => request.number || `№${request.id}`;
const dateLabel = (date: string) => date.split("-").reverse().join(".");
const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i;

export function TreasuryRequestReserve({ root, article, month, today, open, onChanged }: {
  root: string; article: string; month: string; today: string; open: (entry: number) => void; onChanged: () => void;
}) {
  const [searchInput, setSearchInput] = useState("");
  const [search, setSearch] = useState("");
  const [options, setOptions] = useState<{ requests: Request[]; more: boolean }>();
  const [requestId, setRequestId] = useState("");
  const [date, setDate] = useState("");
  const [editingReserve, setEditingReserve] = useState(false);
  const [detail, setDetail] = useState<{ path: string; data: Workspace }>();
  const [selection, setSelection] = useState("");
  const [decision, setDecision] = useState<"release" | Handoff>();
  const [reason, setReason] = useState("");
  const [exceptionReason, setExceptionReason] = useState<{ scope: string; text: string }>();
  const [busy, setBusy] = useState(false);
  const [attempt, setAttempt] = useState<Intent>();
  const [error, setError] = useState("");
  const [optionsError, setOptionsError] = useState("");
  const [notice, setNotice] = useState("");
  const [retry, setRetry] = useState(0);
  const [session] = useState(captureAuthGeneration);
  const latch = useRef(false);

  const defaultDate = `${month}-01` < today ? today : `${month}-01`;
  const cashOn = date || defaultDate;
  const path = `${root}/procurement-limits/requests/${requestId}`;
  const detailPath = requestId ? `${path}?workspace=true&${new URLSearchParams({ ...(article ? { article_id: article } : {}), cash_on: cashOn })}` : "";
  const state = detail?.path === detailPath ? detail.data : undefined;
  const held = state?.reservation?.state === "held" ? state.reservation : undefined;
  const preview = state?.preview;
  const candidate = state?.candidates.find(row => `${row.order_link_id}:${row.plan_id}` === selection);
  const reasonReady = reason.trim().length >= 5;
  const exceptionScope = `${detailPath}:${state?.revision}:${preview?.available}`;
  const exceptionText = exceptionReason?.scope === exceptionScope ? exceptionReason.text : "";
  const canPreviewReserve = Boolean(preview && (!held
    || (editingReserve && (held.cash_on !== cashOn || String(held.article_id) !== article))));
  const locked = busy || Boolean(attempt);

  useEffect(() => {
    const controller = new AbortController();
    void fetch(`${root}/procurement-limits/requests?${new URLSearchParams({ search })}`, { cache: "no-store", signal: controller.signal })
      .then(async response => {
        if (!response.ok) throw new Error();
        const data = await response.json();
        if (!controller.signal.aborted) { setOptions(data); setOptionsError(""); }
      }).catch(() => {
        if (!controller.signal.aborted) setOptionsError("Не удалось загрузить заявки.");
      });
    return () => controller.abort();
  }, [root, search, retry]);

  useEffect(() => {
    if (!detailPath) return;
    const controller = new AbortController();
    void fetch(detailPath, { cache: "no-store", signal: controller.signal })
      .then(async response => {
        if (!response.ok) throw new Error();
        const data = await response.json() as Workspace;
        if (data.request_id !== Number(requestId) || root !== `/api/accounting/organizations/${data.organization_id}`
          || typeof data.principal !== "string" || !data.principal) throw new Error();
        if (!controller.signal.aborted) setDetail({ path: detailPath, data });
      }).catch(() => {
        if (!controller.signal.aborted) setError("Не удалось прочитать заявку или её лимит.");
      });
    return () => controller.abort();
  }, [detailPath, requestId, retry, root]);

  async function send(intent: Intent) {
    if (latch.current || captureAuthGeneration() !== session) return;
    latch.current = true;
    setBusy(true);
    setError("");
    setNotice("");
    setAttempt(intent);
    try {
      const response = await fetch(intent.path, {
        method: "POST", cache: "no-store", signal: AbortSignal.timeout(15_000), body: intent.body,
        headers: { "Content-Type": "application/json", "X-Expected-Principal": intent.principal },
      });
      if (captureAuthGeneration() !== session) return;
      if ([400, 401, 403, 404, 409, 422].includes(response.status)) {
        const explanation = (await response.json().catch(() => null))?.detail;
        setAttempt(undefined);
        setDecision(undefined);
        setSelection("");
        setReason("");
        setExceptionReason(undefined);
        setEditingReserve(false);
        setDate("");
        setError(typeof explanation === "string" ? explanation : "Действие отклонено. Проверьте заявку и права.");
        setDetail(undefined);
        setRetry(value => value + 1);
        return;
      }
      if (!response.ok) throw new Error();
      const receipt = await response.json();
      if (receipt.request_key !== intent.key || receipt.revision !== intent.revision || receipt.state !== intent.state
        || root !== `/api/accounting/organizations/${receipt.organization_id}`
        || (intent.plan ? receipt.plan_id !== intent.plan.plan_id || receipt.expense_entry_id !== intent.plan.expense_entry_id
          : receipt.request_id !== intent.requestId)
        || (intent.orderLinkId != null && receipt.procurement_reserve?.order_link_id !== intent.orderLinkId)) throw new Error();
      setNotice(intent.success);
      setAttempt(undefined);
      setDecision(undefined);
      setSelection("");
      setReason("");
      setExceptionReason(undefined);
      setEditingReserve(false);
      setDate("");
      setDetail(undefined);
      setRetry(value => value + 1);
      onChanged();
    } catch {
      setError("Ответ не подтверждён. Повтор отправит ту же команду с тем же ключом.");
    } finally {
      latch.current = false;
      setBusy(false);
    }
  }

  function post(url: string, values: Record<string, unknown>, targetState: string, success: string, plan?: Plan, orderLinkId?: number) {
    if (!state || locked || typeof crypto.randomUUID !== "function") return;
    const key = crypto.randomUUID();
    void send({ path: url, body: JSON.stringify({ ...values, request_key: key }), principal: state.principal,
      key, success, requestId: state.request_id, plan, orderLinkId, state: targetState, revision: Number(values.expected_revision) + 1 });
  }

  function planPath(plan: Plan) {
    return `${root}/supplier-expense-calendar/${plan.expense_entry_id}/payment-plans/${plan.plan_id}`;
  }

  function clearDecision() {
    setReason("");
    setExceptionReason(undefined);
    setDecision(undefined);
    setSelection("");
    setError("");
    setNotice("");
  }

  const canReserve = Boolean(state?.access.write && article && cashOn >= today && Number(state.request.amount) > 0
    && preview?.available != null && !state.active_handoffs.length && !decision && !candidate && canPreviewReserve
    && (!preview.exceeds_limit || (state.access.exception && exceptionText.trim().length >= 5)));

  return <section aria-label="Резерв заявки" className="space-y-3 border-t border-line pt-3">
    <h3 className="font-semibold">Резерв заявки</h3>
    <form className="flex flex-wrap items-end gap-2" onSubmit={event => {
      event.preventDefault();
      setSearch(searchInput.trim());
      setRetry(value => value + 1);
    }}>
      <label className="text-sm">Найти заявку<input className={`${control} block`} value={searchInput} maxLength={120}
        disabled={locked} onChange={event => setSearchInput(event.target.value)} /></label>
      <button type="submit" className={control} disabled={locked}>Найти</button>
      <label className="min-w-0 max-w-full text-sm">Заявка закупки<select aria-label="Заявка закупки" className={`${control} block`}
        value={requestId} disabled={locked} onChange={event => {
          setRequestId(event.target.value); setDate(""); setEditingReserve(false); clearDecision();
        }}>
        <option value="">Выберите заявку</option>
        {state && !options?.requests.some(row => row.id === state.request_id) &&
          <option value={state.request_id}>{label(state.request)} · {state.request.item}</option>}
        {options?.requests.map(row => <option key={row.id} value={row.id}>{label(row)} · {row.item}</option>)}
      </select></label>
    </form>
    {optionsError && <p role="alert" className="text-sm">{optionsError}</p>}
    {options?.more && <p className="text-xs text-muted">Показаны 30 последних совпадений. Уточните поиск по номеру или товару.</p>}
    {error && <p role="alert" className="text-sm text-red-700 dark:text-red-300">{error}</p>}
    {notice && <p role="status" className="text-sm font-medium text-money">{notice}</p>}
    {attempt && <button type="button" className={action} disabled={busy} onClick={() => void send(attempt)}>Повторить команду</button>}
    {requestId && !state && !error && <p role="status" className="text-sm text-muted">Загрузка заявки…</p>}
    {state && <div className="space-y-3 rounded-lg border border-line p-3 text-sm">
      <p className="break-words font-semibold">{label(state.request)} · {state.request.item} · {amount(state.request.amount)}</p>
      {held ? <p>Зарезервировано {amount(held.amount)} на {dateLabel(held.cash_on)} · В заявке осталось <strong>{amount(state.untransferred_amount)}</strong></p>
        : <p className="text-muted">Действующего резерва нет.</p>}
      {state.matched_orders.length > 0 && <p>Заказы по заявке {state.matched_orders.map(order => order.number || `№${order.id}`).join(", ")}</p>}
      {state.active_handoffs.length > 0 && <ul className="divide-y divide-line" aria-label="Передано в график">
        {state.active_handoffs.map(row => <li key={row.plan_id} className="flex flex-wrap items-center gap-2 py-2">
          <span>{row.payment ? row.payment.posting_date <= today ? "Оплата проведена" : "Выписка зарегистрирована"
            : "Передано в график"} <strong>{amount(row.amount)}</strong> · {dateLabel(row.cash_on)}</span>
          <button type="button" className={action} onClick={() => open(row.expense_entry_id)}>Проводка №{row.expense_entry_id}</button>
          {row.payment && <button type="button" className={action} onClick={() => open(row.payment!.entry_id)}>
            Банковская проводка №{row.payment.entry_id}
          </button>}
          {state.access.write && !row.payment && <button type="button" className={control} disabled={locked} onClick={() => {
            clearDecision(); setDecision(row);
          }}>Отменить план оплаты</button>}
        </li>)}
      </ul>}
      {canPreviewReserve && article && preview?.available != null && <p>Доступно для заявки {amount(preview.available)} · После резерва {amount(preview.available_after_request)}</p>}
      {canPreviewReserve && preview?.exceeds_limit && !decision && !candidate && <p className="text-red-700 dark:text-red-300">
        Требуется исключение директора. Утверждённая сумма лимита сохраняется.
      </p>}
      {state.access.write && !state.active_handoffs.length && <div className="flex flex-wrap items-end gap-2">
        {(!held || editingReserve) && <label>Плановая дата выплаты<input type="date" min={today} value={cashOn}
          className={`${control} block`} disabled={locked}
          onChange={event => { setDate(event.target.value); clearDecision(); }} /></label>}
        {canPreviewReserve && preview?.exceeds_limit && state.access.exception && !candidate && !decision &&
          <label className="min-w-0 flex-1 basis-52">Причина исключения<input className={`${control} block w-full`}
            disabled={locked} maxLength={250} value={exceptionText}
            onChange={event => setExceptionReason({ scope: exceptionScope, text: event.target.value })} /></label>}
        {(!held || editingReserve) && <button type="button" className={action} disabled={!canReserve || locked} onClick={() => post(path, {
          action: "reserve", expected_revision: state.revision, expected_request_amount: state.request.amount,
          currency: "BYN", article_id: Number(article), cash_on: cashOn,
          ...(preview?.exceeds_limit ? { exception_reason: exceptionText.trim(), expected_available: preview.available } : {}),
        }, "held", preview?.exceeds_limit ? "Исключение согласовано. Резерв создан." : "Резерв заявки сохранён.")}>
          {preview?.exceeds_limit && canPreviewReserve ? "Согласовать исключение" : held ? "Сохранить изменение" : "Поставить в резерв"}
        </button>}
        {held && <button type="button" className={control} disabled={locked} onClick={() => {
          setEditingReserve(!editingReserve); setDate(editingReserve ? "" : held.cash_on); clearDecision();
        }}>{editingReserve ? "Отменить изменение" : "Изменить резерв"}</button>}
        {held && <button type="button" className={control} disabled={locked} onClick={() => {
          clearDecision(); setDecision("release");
        }}>Снять резерв заявки</button>}
      </div>}
      {(!held || editingReserve) && !article && <p className="text-muted">Выберите статью лимита для резерва.</p>}
      {(!held || editingReserve) && article && preview?.available == null &&
        <p className="text-muted">Для выбранного месяца по статье нужен утверждённый лимит и завершённая сверка.</p>}
      {held && state.candidates.length > 0 && <div className="space-y-2 border-t border-line pt-2">
        <label className="block">Черновик оплаты<select aria-label="Черновик оплаты" className={`${control} block w-full`}
          value={selection} disabled={locked} onChange={event => { clearDecision(); setSelection(event.target.value); }}>
          <option value="">Выберите заказ и проведённый расход</option>
          {state.candidates.map(row => <option key={`${row.order_link_id}:${row.plan_id}`} value={`${row.order_link_id}:${row.plan_id}`}>
            Заказ {row.order_number || `№${row.order_link_id}`} · Расход №{row.expense_id} · {amount(row.amount)}
          </option>)}
        </select></label>
        {candidate && <p>Основание <button type="button" className={action} onClick={() => open(candidate.expense_entry_id)}>
          Проводка №{candidate.expense_entry_id}
        </button> · Расход №{candidate.expense_id}, версия {candidate.expense_version}</p>}
        {candidate && (!state.access.approve || candidate.prepared_by_current_user) && <p className="text-muted">
          Передачу подтверждает директор, который не создавал черновик.
        </p>}
      </div>}
      {held && !state.candidates.length && !state.active_handoffs.length &&
        <p className="text-muted">Подходящий черновик появится при наличии связанного заказа, проведённого расхода и совпадающей даты.</p>}
      {(decision || (candidate && state.access.approve && !candidate.prepared_by_current_user)) && <div className="space-y-2">
        <label className="block">{decision ? "Причина отмены" : "Основание связи заказа и расхода"}
          <input className={`${control} block w-full`} disabled={locked} maxLength={250}
            value={reason} onChange={event => setReason(event.target.value)} />
        </label>
        {decision && <button type="button" className={action} disabled={!reasonReady || locked} onClick={() => {
          if (decision === "release") post(path, { action: "release", reason: reason.trim(),
            expected_revision: state.revision }, "released", "Резерв заявки снят.");
          else if (uuid.test(decision.plan_id)) post(`${planPath(decision)}/cancel`, {
            expected_revision: decision.plan_revision, reason: reason.trim(),
          }, "cancelled", "План отменён. Сумма вернулась в резерв заявки.", decision);
        }}>{decision === "release" ? "Подтвердить снятие резерва" : "Подтвердить отмену плана"}</button>}
        {candidate && !decision && state.access.approve && !candidate.prepared_by_current_user &&
          <button type="button" className={action} disabled={!reasonReady || locked} onClick={() => {
            if (uuid.test(candidate.plan_id)) post(`${planPath(candidate)}/approve`, {
              expected_revision: candidate.plan_revision, limit_byn: candidate.amount,
              procurement_reserve: { order_link_id: candidate.order_link_id, reservation_revision: state.revision, evidence: reason.trim() },
            }, "approved", "План утверждён. Резерв передан в график оплаты.", candidate, candidate.order_link_id);
          }}>Утвердить и передать резерв</button>}
        <button type="button" className={control} disabled={locked} onClick={clearDecision}>Вернуться</button>
      </div>}
    </div>}
  </section>;
}
