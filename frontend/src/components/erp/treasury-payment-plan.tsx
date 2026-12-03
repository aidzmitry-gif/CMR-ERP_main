"use client";

import { useEffect, useRef, useState, type FormEvent } from "react";
import { captureAuthGeneration } from "@/lib/auth-generation";

type Plan = {
  expense_entry_id: number; plan_id: string; revision: number; status: string;
  amount: string; currency: "BYN" | "USD" | "EUR"; bank_mapping_id: number; planned_on: string;
  rate: string | null; rate_scale: number | null; rate_date: string | null; rate_source: string | null;
};
type RescheduledPlan = Pick<Plan, "expense_entry_id" | "plan_id" | "revision" | "planned_on"> & {
  state: "planned";
};
type Schedule = { payment_plans: Plan[]; access: { can_revise_payment_plans: boolean } };
type Frozen = { body: string; plan: Plan; nextDate: string; session: string | null };

const statuses: Record<string, string> = {
  planned: "Черновик", approved: "Утверждён", fulfilled: "Оплачен",
  requires_reconciliation: "Требует сверки", statement_recorded: "Выписка записана",
};
const input = "min-h-10 max-w-full rounded-lg border border-line bg-canvas px-3 py-2 text-sm";
const money = new Intl.NumberFormat("ru-BY", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const formattedDate = (date: string) => date.split("-").reverse().join(".");

export function TreasuryPaymentPlan({ root, entryId, date, today }: {
  root: string; entryId: number; date: string; today: string;
}) {
  const [data, setData] = useState<Schedule>();
  const [editing, setEditing] = useState<Plan>();
  const [nextDate, setNextDate] = useState("");
  const [reason, setReason] = useState("");
  const [error, setError] = useState("");
  const [confirmed, setConfirmed] = useState("");
  const [retry, setRetry] = useState(0);
  const [busy, setBusy] = useState(false);
  const [attempt, setAttempt] = useState<Frozen>();
  const latch = useRef(false);
  const [session] = useState(captureAuthGeneration);

  useEffect(() => {
    if (date > today) return;
    const controller = new AbortController();
    void fetch(`${root}/supplier-expense-calendar/payment-plans?as_of=${date}`, { cache: "no-store", signal: controller.signal })
      .then(async response => {
        if (!response.ok) throw new Error();
        const result = await response.json() as Schedule;
        if (!controller.signal.aborted) setData(result);
      }).catch(() => {
        if (!controller.signal.aborted) setError("Не удалось загрузить график оплаты.");
      });
    return () => controller.abort();
  }, [root, date, today, retry]);

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!editing || latch.current || captureAuthGeneration() !== session ||
      (!attempt && (!nextDate || nextDate === editing.planned_on || !reason.trim()))) return;
    latch.current = true;
    setBusy(true);
    setError("");
    const frozen = attempt ?? {
      plan: editing, nextDate, session,
      body: JSON.stringify({
        request_key: crypto.randomUUID(), expected_revision: editing.revision, planned_on: nextDate,
        reason: reason.trim(), amount: editing.amount, currency: editing.currency, bank_mapping_id: editing.bank_mapping_id,
        rate: editing.rate === null ? null : {
          currency: editing.currency, rate: editing.rate, rate_scale: editing.rate_scale,
          rate_date: editing.rate_date, rate_source: editing.rate_source,
        },
      }),
    };
    setAttempt(frozen);
    try {
      const response = await fetch(`${root}/supplier-expense-calendar/${entryId}/payment-plans/${frozen.plan.plan_id}`, {
        method: "PUT", headers: { "Content-Type": "application/json" }, cache: "no-store",
        signal: AbortSignal.timeout(15_000), body: frozen.body,
      });
      if (captureAuthGeneration() !== frozen.session) return;
      if ([400, 401, 403, 404, 409, 422].includes(response.status)) {
        setAttempt(undefined);
        setError(response.status === 409 ? "График изменился. Закройте форму и откройте текущую версию."
          : "Дата не сохранена. Проверьте право записи, календарь и состояние плана.");
        return;
      }
      if (!response.ok) throw new Error();
      const saved = await response.json() as RescheduledPlan;
      if (saved.plan_id !== frozen.plan.plan_id || saved.revision !== frozen.plan.revision + 1
        || saved.expense_entry_id !== entryId || saved.planned_on !== frozen.nextDate
        || saved.state !== "planned") throw new Error();
      setData(schedule => schedule && {
        ...schedule,
        payment_plans: schedule.payment_plans.map(plan => plan.plan_id === saved.plan_id
          && plan.expense_entry_id === saved.expense_entry_id && plan.revision < saved.revision
          ? { ...plan, revision: saved.revision, planned_on: saved.planned_on, status: saved.state }
          : plan),
      });
      setAttempt(undefined);
      setEditing(undefined);
      setConfirmed(`Ожидаемая дата обновлена: ${formattedDate(saved.planned_on)}. Версия ${saved.revision}.`);
      setRetry(value => value + 1);
    } catch {
      setError("Ответ не подтверждён. Повтор использует тот же запрос.");
    } finally {
      latch.current = false;
      setBusy(false);
    }
  }

  const plans = data?.payment_plans.filter(plan => plan.expense_entry_id === entryId && plan.status !== "cancelled") ?? [];
  return <div className="space-y-2 border-t border-line pt-3">
    <h3 className="font-semibold">Ожидаемая оплата</h3>
    {error && <p role="alert" className="text-sm text-red-700 dark:text-red-300">{error}</p>}
    {confirmed && <p role="status" className="text-sm">{confirmed}</p>}
    {!plans.length && <p className="text-sm text-muted">{data ? "Нет действующего графика оплаты."
      : date > today ? "График доступен на текущую или прошлую дату." : error ? "График недоступен." : "Загрузка графика…"}</p>}
    {plans.map(plan => <div key={plan.plan_id} className="flex flex-wrap items-center justify-between gap-2 text-sm">
      <span>{formattedDate(plan.planned_on)} · {money.format(Number(plan.amount))} {plan.currency} · {statuses[plan.status] ?? plan.status}</span>
      {data?.access?.can_revise_payment_plans && date === today && ["planned", "approved"].includes(plan.status) && !editing
        && <button type="button" className={input} onClick={() => {
          setEditing(plan); setNextDate(plan.planned_on); setReason(""); setError(""); setConfirmed("");
        }}>Перенести ожидаемую дату</button>}
    </div>)}
    {editing && <form onSubmit={save} className="space-y-2">
      {editing.status === "approved" && <p className="text-sm text-muted">Новый срок нужно утвердить в графике оплаты.</p>}
      <fieldset disabled={busy || Boolean(attempt)} className="flex flex-wrap items-end gap-2">
        <label className="text-sm">Новая ожидаемая дата<input type="date" min={today} required
          className={`${input} block`} value={nextDate} onChange={event => setNextDate(event.target.value)} /></label>
        <label className="min-w-0 text-sm">Причина<input className={`${input} block`} maxLength={1000} required
          placeholder="Поставщик согласовал перенос" value={reason} onChange={event => setReason(event.target.value)} /></label>
      </fieldset>
      <div className="flex flex-wrap gap-2">
        <button type="submit" className={`${input} bg-accent text-white`} disabled={busy || (!attempt && nextDate === editing.planned_on)}>
          {attempt ? "Проверить сохранение" : "Сохранить ожидаемую дату"}</button>
        {!attempt && <button type="button" className={input} disabled={busy} onClick={() => setEditing(undefined)}>Отмена</button>}
      </div>
    </form>}
  </div>;
}
