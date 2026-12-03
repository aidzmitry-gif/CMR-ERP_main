"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { fetchFunnels, type FunnelRow } from "@/lib/api";
import { ObservationRules, ObservationStep } from "@/components/pipeline-observation-actions";

const windows = [7, 14, 30] as const;
const queues = {
  overdue: "Просрочено",
  today: "Сделать сегодня",
  missing: "Нет следующего шага",
  unknown_due_date: "Срок не подтверждён",
} as const;
type Queue = keyof typeof queues;
type DealRow = { deal_id: number; owner_id?: number | null; due_on?: string | null; days_on_stage?: number | null };
type TransitionRow = DealRow & { entered_on?: string; reached_on?: string | null; reason?: string; within_window?: boolean };
type Transition = {
  from_stage: string; to_stage: string; conversion_pct: number | null;
  eligible_count: number; reached_count: number; observing_count: number; small_sample: boolean | null;
  half_within_days: number | null; ninety_percent_within_days: number | null;
  completed: TransitionRow[]; observing: TransitionRow[]; excluded: TransitionRow[];
};
type Comparison = {
  available: boolean; reason?: string;
  previous_period?: { date_from: string; date_to: string; as_of: string };
  transitions: { status: string; change_percentage_points: number | null }[];
};
type Report = {
  current: { id: string; title: string; kind: string; count: number; deals: DealRow[] }[];
  current_totals: Record<"normal" | "won" | "lost" | "cond_lost" | "unknown" | "total", number>;
  current_unknown: number[];
  transitions: Transition[];
  steps: Record<Queue, DealRow[]> | null;
  attention: {
    title: string; stage: string; overdue_count: number; missing_count: number; over_norm_count: number;
    norm_days: number | null; affected_owner_ids: number[];
    overdue_deal_ids: number[]; missing_deal_ids: number[]; over_norm_deal_ids: number[];
  }[] | null;
  owners: { employee_id: number; name: string }[];
  deal_sources: { id: number; number: string; title: string; owner_name: string | null; can_edit_step: boolean; has_step: boolean }[];
  comparison?: Comparison;
  minimum_sample: number | null;
};

const panel = "min-w-0 rounded-xl border border-line bg-surface p-4";
const control = "min-h-10 rounded-lg border border-line bg-surface px-3 py-2 text-sm";
const link = "font-semibold text-accent underline underline-offset-2";
const urgencyTone = {
  overdue: "border-l-red-700 bg-red-50 text-red-950 dark:bg-red-950/40 dark:text-red-100",
  today: "border-l-amber-600 bg-amber-50 text-amber-950 dark:bg-amber-950/40 dark:text-amber-100",
  missing: "border-l-blue-600 bg-blue-50 text-blue-950 dark:bg-blue-950/40 dark:text-blue-100",
};
const dateLabel = (value: string) => value.split("-").reverse().join(".");
const datePattern = /^\d{4}-\d{2}-\d{2}$/;

export function PipelineObservations({ initial, today }: { initial: string; today: string }) {
  const initialQuery = new URLSearchParams(initial);
  const [funnel, setFunnel] = useState(initialQuery.get("funnel") || "new_clients");
  const [owner, setOwner] = useState(/^[1-9]\d*$/.test(initialQuery.get("owner_id") ?? "") ? initialQuery.get("owner_id")! : "");
  const requestedDate = initialQuery.get("as_of") ?? "";
  const [asOf, setAsOf] = useState(datePattern.test(requestedDate) && requestedDate <= today ? requestedDate : today);
  const [windowDays, setWindowDays] = useState(windows.find(n => String(n) === initialQuery.get("window_days")) ?? 14);
  const [detail, setDetail] = useState(initialQuery.get("detail") ?? "");
  const [retry, setRetry] = useState(0);
  const [editing, setEditing] = useState<{ id: number; label: string }>();
  const [notice, setNotice] = useState("");
  const [funnels, setFunnels] = useState<FunnelRow[]>([]);
  const [loaded, setLoaded] = useState<{ scope: string; report: Report | null }>();
  const [prior, setPrior] = useState<{ scope: string; report: Report | null }>();

  const month = Number(asOf.slice(5, 7));
  const quarter = Math.ceil(month / 3);
  const start = `${asOf.slice(0, 4)}-${String(quarter * 3 - 2).padStart(2, "0")}-01`;
  const filters = new URLSearchParams({ funnel, as_of: asOf, window_days: String(windowDays) });
  if (owner) filters.set("owner_id", owner);
  const navigation = new URLSearchParams(filters);
  if (detail) navigation.set("detail", detail);
  const query = new URLSearchParams(filters);
  query.set("date_from", start);
  query.set("date_to", asOf);
  query.set("comparison_quarter", `${asOf.slice(0, 4)}-Q${quarter}`);
  const sourceQuery = query.toString();
  const scope = `${sourceQuery}:${retry}`;
  const report = loaded?.scope === scope ? loaded.report : undefined;
  const earlier = detail.startsWith("prior:") ? report?.comparison?.previous_period : undefined;
  const priorQuery = earlier ? new URLSearchParams({
    ...Object.fromEntries(filters),
    ...earlier,
  }).toString() : null;

  useEffect(() => { void fetchFunnels().then(setFunnels).catch(() => setFunnels([])); }, []);
  useEffect(() => {
    const controller = new AbortController();
    void fetch(`/api/sales/pipeline/stage-observations?${sourceQuery}`, { cache: "no-store", signal: controller.signal })
      .then(async response => { if (!response.ok) throw new Error(); return await response.json() as Report; })
      .then(data => { if (!controller.signal.aborted) setLoaded({ scope, report: data }); })
      .catch(() => { if (!controller.signal.aborted) setLoaded({ scope, report: null }); });
    return () => controller.abort();
  }, [sourceQuery, scope]);
  useEffect(() => {
    if (!priorQuery) return;
    const controller = new AbortController();
    void fetch(`/api/sales/pipeline/stage-observations?${priorQuery}`, { cache: "no-store", signal: controller.signal })
      .then(async response => { if (!response.ok) throw new Error(); return await response.json() as Report; })
      .then(data => { if (!controller.signal.aborted) setPrior({ scope: priorQuery, report: data }); })
      .catch(() => { if (!controller.signal.aborted) setPrior({ scope: priorQuery, report: null }); });
    return () => controller.abort();
  }, [priorQuery, retry]);

  const savedQuery = navigation.toString();
  useEffect(() => {
    window.history.replaceState(null, "", `?${savedQuery}`);
  }, [savedQuery]);
  useEffect(() => {
    if (detail) document.getElementById("observation-list")?.focus({ preventScroll: false });
  }, [detail, report]);

  const top = report?.attention?.[0];
  const topCount = top ? new Set([...top.overdue_deal_ids, ...top.missing_deal_ids, ...top.over_norm_deal_ids]).size : 0;
  const largest = Math.max(1, ...(report?.current.map(stage => stage.count) ?? []));
  const stageTitle = (id: string) => report?.current.find(stage => stage.id === id)?.title ?? id;
  const ownerName = (id: number) => report?.owners.find(item => item.employee_id === id)?.name ?? `Сотрудник №${id}`;
  const toggle = (next: string) => setDetail(detail === next ? "" : next);
  const [kind, id] = detail.split(":");
  const transition = report?.transitions[Number(id)];
  const previous = prior?.scope === priorQuery ? prior?.report : undefined;
  let list: DealRow[] = [];
  let title = "";
  if (report && Object.hasOwn(queues, kind)) {
    title = queues[kind as Queue];
    list = report.steps?.[kind as Queue] ?? [];
  } else if (kind === "attention" && report?.current.some(stage => stage.id === id)) {
    const selected = report.attention?.find(stage => stage.stage === id);
    title = stageTitle(id);
    if (selected) list = [...new Set([
      ...selected.overdue_deal_ids, ...selected.missing_deal_ids, ...selected.over_norm_deal_ids,
    ])].map(deal_id => ({ deal_id }));
  } else if (kind === "stage" && report) {
    title = id === "unknown" ? "Не подтверждён этап" : stageTitle(id);
    list = id === "unknown" ? report.current_unknown.map(deal_id => ({ deal_id }))
      : report.current.find(stage => stage.id === id)?.deals ?? [];
  } else if (transition) {
    title = `${stageTitle(transition.from_stage)} → ${stageTitle(transition.to_stage)}`;
    if (kind === "completed") list = transition.completed;
    if (kind === "observing") list = transition.observing;
    if (kind === "excluded") list = transition.excluded;
    if (kind === "speed") list = transition.completed.filter(row => row.within_window);
    if (kind === "prior") list = previous?.transitions.find(row => row.from_stage === transition.from_stage
      && row.to_stage === transition.to_stage)?.completed ?? [];
  }
  const sources = new Map((kind === "prior" ? previous : report)?.deal_sources.map(item => [item.id, item]));

  return <div className="space-y-4">
    {report?.steps && <section aria-label="Срочные действия" className="grid grid-cols-3 gap-1.5 sm:gap-2">
      {(["overdue", "today", "missing"] as const).map(state =>
        <button type="button" key={state} aria-expanded={detail === state} onClick={() => toggle(state)}
          className={`flex min-w-0 flex-col items-start gap-1 rounded-xl border border-line border-l-4 p-2 text-left text-xs ring-accent hover:ring-1 sm:p-4 sm:text-sm ${urgencyTone[state]}`}>
          <span className="font-semibold">{queues[state]}</span>
          <span className="block text-2xl font-bold tabular-nums">{report.steps![state].length}</span>
          <span className="mt-auto text-[10px] leading-tight sm:text-xs">Открыть сделки →</span>
        </button>)}
    </section>}
    <section aria-label="Настройки воронки" className={`${panel} flex flex-wrap items-end gap-3`}>
      <div className="text-sm">
        <div className="mb-1 font-semibold">Срок наблюдения</div>
        <div role="group" aria-label="Срок наблюдения" className="flex flex-wrap gap-1">
          {windows.map(days => <button type="button" key={days} aria-pressed={windowDays === days}
            className={`min-h-10 rounded-lg border px-3 py-2 text-sm ${days === windowDays
              ? "border-teal-700 bg-teal-700 font-semibold text-white" : "border-line bg-surface"}`}
            onClick={() => { setWindowDays(days); setDetail(""); }}>{days} дней</button>)}
        </div>
      </div>
      <label className="min-w-0 text-sm">Воронка
        <select className={`${control} block w-full`} value={funnel} onChange={event => { setFunnel(event.target.value); setOwner(""); setDetail(""); }}>
          {!funnels.some(item => item.code === funnel) && <option value={funnel}>{funnel === "new_clients" ? "Новые клиенты" : funnel}</option>}
          {funnels.map(item => <option key={item.code} value={item.code}>{item.title}</option>)}
        </select>
      </label>
      <label className="min-w-0 text-sm">Ответственный
        <select aria-label="Ответственный" className={`${control} block max-w-full`} value={owner} onChange={event => { setOwner(event.target.value); setDetail(""); }}>
          <option value="">Все сотрудники</option>
          {owner && !report?.owners.some(item => String(item.employee_id) === owner) && <option value={owner}>Сотрудник №{owner}</option>}
          {report?.owners.map(item => <option key={item.employee_id} value={item.employee_id}>{item.name}</option>)}
        </select>
      </label>
      <label className="text-sm">Дата среза
        <input type="date" className={`${control} block`} max={today} value={asOf} onChange={event => {
          if (datePattern.test(event.target.value) && event.target.value <= today) { setAsOf(event.target.value); setDetail(""); }
        }} />
      </label>
      {report && <ObservationRules key={funnel} funnel={funnel} stages={report.current.filter(stage => stage.kind === "normal")}
        onSaved={() => setRetry(value => value + 1)} />}
    </section>
    {notice && <p role="status" className="text-sm text-ink">{notice}</p>}
    {report === undefined && <p role="status" className="text-muted">Загрузка воронки…</p>}
    {report === null && <p role="alert" className={panel}>Не удалось загрузить воронку.{" "}
      <button type="button" className={link} onClick={() => setRetry(value => value + 1)}>Повторить</button></p>}
    {report && <>
      {report.steps ? <section className={`${panel} flex flex-wrap items-center justify-between gap-3`} aria-label="Узкое место">
        <div>
          <h2 className="font-bold">Где нужна помощь</h2>
          {top ? <>
            <p className="text-lg font-bold">{top.title}</p>
            <p className="text-sm">Просрочено {top.overdue_count} · Без шага {top.missing_count}
              {top.norm_days !== null && ` · Дольше нормы ${top.over_norm_count} (норма ${top.norm_days} дн.)`}</p>
            <p className="text-sm text-muted">{top.affected_owner_ids.map(ownerName).join(", ") || "Ответственный не указан"}</p>
          </> : <p className="text-sm text-muted">Просрочек, отсутствующих шагов и нарушений заданных норм нет.</p>}
        </div>
        {top && <button type="button" className="min-h-10 rounded-lg bg-teal-700 px-3 py-2 text-sm font-semibold text-white hover:bg-teal-800"
          aria-expanded={detail === `attention:${top.stage}`} onClick={() => toggle(`attention:${top.stage}`)}>
          Разобрать сделки: {topCount} →
        </button>}
        {report.steps.unknown_due_date.length > 0 && <button type="button" className={link}
          onClick={() => toggle("unknown_due_date")}>Неподтверждённый срок: {report.steps.unknown_due_date.length}</button>}
      </section> : <p className="text-sm text-muted">Срочные действия и нормы показываются для сегодняшнего среза.</p>}

      {title && <section id="observation-list" tabIndex={-1} className={panel} aria-label="Сделки в списке">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="font-bold">{title}</h2>
          <button type="button" className={control} onClick={() => setDetail("")}>Закрыть список</button>
        </div>
        {kind === "prior" && earlier && <p className="text-sm text-muted">Срез {dateLabel(earlier.as_of)}</p>}
        {kind === "prior" && previous === undefined ? <p role="status">Загрузка предыдущего отрезка…</p>
          : kind === "prior" && previous === null ? <p role="alert">Не удалось открыть предыдущий отрезок.</p>
          : list.length === 0 ? <p className="text-sm text-muted">В списке нет сделок.</p>
          : <ul className="divide-y divide-line">
              {list.map(row => {
                const source = sources.get(row.deal_id);
                const query = new URLSearchParams({ analyticsReturn: savedQuery });
                const evidence = row as TransitionRow;
                const working = source?.can_edit_step && (kind === "stage" || kind === "attention" || Object.hasOwn(queues, kind));
                const stepLabel = source?.has_step ? "Изменить шаг" : "Назначить шаг";
                return <li key={row.deal_id} className="flex flex-wrap items-center justify-between gap-2 py-2">
                  <div className="min-w-0 break-words text-sm">
                    <strong>{source?.number || `№ ${row.deal_id}`} {source?.title}</strong>
                    {source?.owner_name && <p className="text-muted">{source.owner_name}</p>}
                    {row.due_on && <p>Срок {dateLabel(row.due_on)}</p>}
                    {row.days_on_stage != null && <p>{row.days_on_stage} дн. на этапе</p>}
                    {evidence.entered_on && <p>Вход {dateLabel(evidence.entered_on)}{evidence.reached_on && ` · Переход ${dateLabel(evidence.reached_on)}`}</p>}
                    {evidence.reason && <p>{evidence.reason === "missing_entry" ? "Не подтверждён вход в этап" : "История требует проверки"}</p>}
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    {working && <button type="button" className={control} onClick={() => {
                      setNotice(""); setEditing({ id: row.deal_id, label: stepLabel });
                    }}>{stepLabel}</button>}
                    <Link href={`/crm/deals/${row.deal_id}?${query}`} className={link}>Карточка 360 →</Link>
                  </div>
                </li>;
              })}
            </ul>}
      </section>}

      <div className="grid items-start gap-4 xl:grid-cols-[1.3fr_1fr]">
        <section className={panel} aria-label="Переходы">
          <h2 className="text-lg font-bold">Переходы за {windowDays} дней</h2>
          <p className="text-sm text-muted">Сравнение по одинаковому сроку наблюдения. Сроки задач не меняются.</p>
          {report.transitions.length === 0 && <p className="mt-2 text-sm text-muted">Нет настроенных переходов.</p>}
          {report.transitions.map((row, index) => {
            const compared = report.comparison?.transitions[index];
            return <article key={`${row.from_stage}:${row.to_stage}`} className="mt-3 border-t border-line pt-3">
              <h3 className="font-semibold">{stageTitle(row.from_stage)} → {stageTitle(row.to_stage)}</h3>
              <p className="text-sm"><strong className="text-xl tabular-nums">{row.conversion_pct === null ? "Нет данных" : `${row.conversion_pct}%`}</strong>
                {" · "}Перешли {row.reached_count} из {row.eligible_count}
                {row.small_sample && " · Мало данных"}</p>
              <div className="my-2 h-2 overflow-hidden rounded bg-sunken" aria-hidden="true">
                <div className="h-full bg-accent" style={{ width: `${row.conversion_pct ?? 0}%` }} />
              </div>
              <div className="flex flex-wrap gap-x-3 gap-y-1 text-sm">
                <button type="button" className={link} onClick={() => toggle(`completed:${index}`)}>Сделки в расчёте</button>
                <button type="button" className={link} onClick={() => toggle(`observing:${index}`)}>Ещё наблюдаем: {row.observing_count}</button>
                {row.excluded.length > 0 && <button type="button" className={link} onClick={() => toggle(`excluded:${index}`)}>Проверить историю: {row.excluded.length}</button>}
              </div>
              {compared && <p className="mt-2 text-sm text-muted">
                {compared.change_percentage_points !== null ? `${compared.change_percentage_points > 0 ? "+" : ""}${compared.change_percentage_points} п. п.`
                  : compared.status === "threshold_required" ? "Задайте порог выборки для сравнения"
                    : compared.status === "small_sample" ? "Мало данных для сравнения" : "Нет завершённых наблюдений для сравнения"}
                {" · "}<button type="button" className={link} onClick={() => toggle(`prior:${index}`)}>Предыдущий отрезок</button>
              </p>}
            </article>;
          })}
          {report.comparison && !report.comparison.available && <p className="mt-3 text-sm text-muted">Сравнение: нет подтверждённой истории предыдущего отрезка.</p>}
        </section>
        <div className="min-w-0 space-y-4">
          <section className={panel} aria-label="Текущая воронка">
            <h2 className="text-lg font-bold">Текущая воронка · {report.current_totals.total}</h2>
            <p className="text-sm text-muted">Длина полосы показывает количество сделок на этапе.</p>
            {report.current.filter(stage => stage.kind === "normal").map(stage => <div key={stage.id} className="mt-3">
              <button type="button" onClick={() => toggle(`stage:${stage.id}`)}
                className={`flex w-full min-w-0 justify-between gap-2 text-left text-sm ${link}`}>
                <span>{stage.title}</span><span className="tabular-nums">{stage.count}</span>
              </button>
              <div aria-hidden="true" className="mt-1 h-2 overflow-hidden rounded bg-sunken">
                <div className="h-full rounded bg-accent" style={{ width: `${100 * stage.count / largest}%` }} />
              </div>
            </div>)}
            <div className="mt-3 flex flex-wrap gap-3 border-t border-line pt-3 text-sm">
              {report.current.filter(stage => stage.kind !== "normal").map(stage => <button type="button" key={stage.id} className={link}
                onClick={() => toggle(`stage:${stage.id}`)}>{stage.title}: {stage.count}</button>)}
              {report.current_totals.unknown > 0 && <button type="button" className={link}
                onClick={() => toggle("stage:unknown")}>Не подтверждён этап: {report.current_totals.unknown}</button>}
            </div>
          </section>
          <section className={panel} aria-label="Скорость обработки">
            <h2 className="text-lg font-bold">Скорость обработки</h2>
            {report.transitions.map((row, index) => <p key={row.from_stage} className="mt-2 border-t border-line pt-2 text-sm">
              <strong>{stageTitle(row.from_stage)} → {stageTitle(row.to_stage)}</strong><br />
              {row.half_within_days === null ? "Нет данных"
                : `50% за ${row.half_within_days} дн. · 90% за ${row.ninety_percent_within_days} дн.`}
              {" · "}<button type="button" className={link} onClick={() => toggle(`speed:${index}`)}>Выборка: {row.reached_count}</button>
              {report.minimum_sample !== null && row.reached_count > 0 && row.reached_count < report.minimum_sample && " · Мало данных"}
            </p>)}
          </section>
        </div>
      </div>
    </>}
    {editing && <ObservationStep id={editing.id} label={editing.label} onClose={() => setEditing(undefined)}
      onSaved={() => { setEditing(undefined); setRetry(value => value + 1); setNotice("Следующий шаг сохранён."); }} />}
  </div>;
}
