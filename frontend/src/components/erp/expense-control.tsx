"use client";

import { useInstanceOrganization,withInstanceOrganization } from "@/components/instance-organization-gate";

import * as api from "@/lib/expense-control-api";
import type { ReportMovement } from "@/lib/finance-ledger-entry";
import { useEffect,useRef,useState } from "react";

const field = "rounded border border-line bg-surface px-2 py-1 text-ink";
const button = `${field} disabled:opacity-50 disabled:cursor-not-allowed`;
const errorText = (e: unknown) => e instanceof Error ? e.message : "Не удалось проверить данные.";
const monthNames = ["Янв", "Фев", "Мар", "Апр", "Май", "Июн", "Июл", "Авг", "Сен", "Окт", "Ноя", "Дек"];
const parseCents = (value: string): bigint | null => {
  const negative = value.startsWith("-");
  const normalized = negative ? value.slice(1) : value;
  const [whole, fraction] = normalized.split(".");
  if (!whole || !fraction || !/^\d+$/.test(whole) || !/^\d{2}$/.test(fraction)) return null;
  const amount = BigInt(whole) * 100n + BigInt(fraction);
  return negative ? -amount : amount;
};
const formatCents = (value: bigint): string => {
  const negative = value < 0n;
  const absolute = negative ? -value : value;
  return `${negative ? "-" : ""}${absolute / 100n}.${String(absolute % 100n).padStart(2, "0")}`;
};
const formatDeviationPercent = (actual: string, plan: string | null): string | null => {
  if (plan === null) return null;
  const actualCents = parseCents(actual);
  const plannedCents = parseCents(plan);
  if (actualCents === null || plannedCents === null || plannedCents === 0n) return null;
  const delta = actualCents - plannedCents;
  const denominator = plannedCents < 0n ? -plannedCents : plannedCents;
  const numerator = (delta < 0n ? -delta : delta) * 10000n;
  const whole = numerator / denominator;
  const twiceRemainder = (numerator % denominator) * 2n;
  // Match the accounting API's Decimal rounding to the nearest even digit at a tie.
  const rounded = twiceRemainder > denominator || (twiceRemainder === denominator && whole % 2n !== 0n)
    ? whole + 1n : whole;
  return `${delta < 0n ? "-" : ""}${formatCents(rounded)}%`;
};
type ActualSlice = { actuals: api.ExpenseActuals | null; error: string | null };
type OpenExpenseEntry = (id: number, trigger: HTMLButtonElement, movement?: ReportMovement) => void;
const unavailableActuals = (error: unknown): ActualSlice => ({ actuals: null, error: errorText(error) });

function ActualsPanel({ title, actuals, error, scope, onEntry, catalog, canAttribute, onConfirmAttribution }: {
  title: string; actuals: api.ExpenseActuals | null; error: string | null; scope: api.Scope; onEntry?: OpenExpenseEntry;
  catalog: api.Catalog | null; canAttribute: boolean; onConfirmAttribution?: (body: api.AttributionBody) => Promise<api.AttributionReceipt | undefined>;
}) {
  const [unmatched, setUnmatched] = useState<api.UnmatchedExpenseLines | null>(null);
  const [listError, setListError] = useState("");
  const [selectedLineId, setSelectedLineId] = useState<number | null>(null);
  const [articleId, setArticleId] = useState("");
  const [evidence, setEvidence] = useState("");
  const [explanation, setExplanation] = useState("");
  const [preview, setPreview] = useState<api.AttributionPreview | null>(null);
  const [attributionError, setAttributionError] = useState("");
  const [attributionBusy, setAttributionBusy] = useState(false);
  const [receipt, setReceipt] = useState<api.AttributionReceipt | null>(null);
  const loading = useRef(false);
  const requestGeneration = useRef(0);
  useEffect(() => () => { requestGeneration.current += 1; }, []);
  const load = async (after?: number) => {
    if (!actuals || loading.current) return;
    loading.current = true;
    const expected = requestGeneration.current;
    try {
      const next = await api.getUnmatchedActuals(scope, actuals.year, actuals.month, actuals.basis, after);
      if (expected === requestGeneration.current) {
        setUnmatched(previous => previous && after ? { ...next, items: [...previous.items, ...next.items] } : next);
        setListError("");
        if (!after) { setSelectedLineId(null); setArticleId(""); setEvidence(""); setExplanation(""); setPreview(null); setAttributionError(""); }
      }
    } catch (e) { if (expected === requestGeneration.current) setListError(errorText(e)); }
    finally { if (expected === requestGeneration.current) loading.current = false; }
  };
  const selected = unmatched?.items.find(row => row.line_id === selectedLineId) ?? null;
  const activeArticles = (catalog?.articles ?? []).filter(article => article.active && catalog?.groups.some(group => group.id === article.group_id && group.active));
  const attributionEnabled = canAttribute && actuals?.basis === "accrual" && !!onConfirmAttribution;
  async function prepareAttribution() {
    if (!selected || !articleId || attributionBusy) return;
    const expected = requestGeneration.current;
    setAttributionBusy(true); setAttributionError(""); setReceipt(null);
    try {
      const next = await api.previewAttribution(scope, { source_line_id: selected.line_id, article_id: Number(articleId), effective_date: selected.posting_date });
      if (expected === requestGeneration.current) setPreview(next);
    } catch (e) { if (expected === requestGeneration.current) setAttributionError(errorText(e)); }
    finally { if (expected === requestGeneration.current) setAttributionBusy(false); }
  }
  async function confirmAttribution() {
    if (!selected || !preview || !onConfirmAttribution || attributionBusy) return;
    const expected = requestGeneration.current;
    setAttributionBusy(true); setAttributionError("");
    try {
      const result = await onConfirmAttribution({
        request_key: crypto.randomUUID(), source_line_id: selected.line_id, article_id: preview.article_id,
        effective_date: selected.posting_date, expected_basis_digest: preview.basis_digest,
        evidence: evidence.trim(), explanation: explanation.trim(),
      });
      if (expected !== requestGeneration.current || !result) return;
      setReceipt(result); setPreview(null); setSelectedLineId(null); setArticleId(""); setEvidence(""); setExplanation("");
      await load();
    } catch (e) { if (expected === requestGeneration.current) setAttributionError(errorText(e)); }
    finally { if (expected === requestGeneration.current) setAttributionBusy(false); }
  }
  if (!actuals && !error) return null;
  return <div aria-label={title} className="rounded border border-line p-3"><h3 className="font-semibold">{title}</h3>
    {actuals ? <>
      <p className="text-sm text-muted">Покрытие: {actuals.coverage}. {actuals.reason} Учтено строк: {actuals.matched_lines}; без статьи: {actuals.unmatched_lines ?? "не определено"}.</p>
      {actuals.unmatched_lines ? <button className={button} onClick={() => void load()}>Показать неразнесённые строки</button> : null}
      {listError && <p role="alert">{listError}</p>}
      {receipt && <p role="status">Атрибуция сохранена. Квитанция {receipt.request_key}.</p>}
      {unmatched && <div><p>Неразнесённых строк: {actuals.unmatched_lines}</p><ul>{unmatched.items.map(row => {
        const originalPayment = row.bank_source?.original_payment_entry_id;
        return <li key={row.line_id} className="my-2 break-words">
          {row.posting_date} · {row.bank_source ? `Строка выписки № ${row.bank_source.statement_id} от ${row.bank_source.statement_date}` : row.source} · {originalPayment ? "Возврат оплаты от поставщика" : row.operation} · {row.account_code} · {row.side === "debit" ? "Дт" : "Кт"} {row.amount} BYN · {" "}
          {!row.bank_source && <>{Object.entries(row.dimensions).map(([name, value]) => `${name}=${value}`).join(", ") || "без аналитики"} · </>}
          {originalPayment ? "По акту не подтверждена единая статья расходов" : row.reason}{" "}
          {onEntry && <button className="text-accent underline" onClick={event => onEntry(row.entry_id, event.currentTarget, {
            entry_id: row.entry_id, line_id: row.line_id, source: row.source, date: row.posting_date,
            account: row.account_code, side: row.side, amount: row.amount, currency: unmatched.currency,
          })}>Открыть проводку</button>}{" "}
          {onEntry && originalPayment && <button className="text-accent underline" onClick={event => onEntry(originalPayment, event.currentTarget)}>Исходная оплата</button>}
          {attributionEnabled && <button className={button} disabled={attributionBusy} onClick={() => { setSelectedLineId(row.line_id); setArticleId(""); setEvidence(""); setExplanation(""); setPreview(null); setAttributionError(""); setReceipt(null); }}>Разнести</button>}
        </li>;
      })}</ul>
      {selected && attributionEnabled && <div aria-label="Разнесение расхода" className="my-3 space-y-2 rounded border border-amber-400 p-3">
        <p>Строка {selected.line_id} от {selected.posting_date}: {selected.amount} BYN. Проводка не изменяется: будет создана отдельная квитанция.</p>
        {!activeArticles.length ? <p role="alert">Нет активной статьи расходов для выбранного юрлица.</p> : <>
          <label className="block">Статья расходов <select aria-label="Статья разнесения" className={field} value={articleId} disabled={attributionBusy} onChange={event => { setArticleId(event.target.value); setPreview(null); }}><option value="">Выберите статью</option>{activeArticles.map(article => {
            const group = catalog?.groups.find(item => item.id === article.group_id);
            return <option key={article.id} value={article.id}>{group?.title ?? "Без группы"} / {article.title}</option>;
          })}</select></label>
          <label className="block">Основание разнесения <input aria-label="Основание разнесения" className={`${field} w-full`} value={evidence} disabled={attributionBusy} onChange={event => setEvidence(event.target.value)} /></label>
          <label className="block">Пояснение разнесения <input aria-label="Пояснение разнесения" className={`${field} w-full`} value={explanation} disabled={attributionBusy} onChange={event => setExplanation(event.target.value)} /></label>
          <button className={button} disabled={attributionBusy || !articleId} onClick={() => void prepareAttribution()}>Проверить разнесение</button>
          {preview && <div aria-label="Предварительный просмотр разнесения" className="rounded border border-line p-2"><p>Подтверждён источник: проводка {preview.source_entry_id}, строка {preview.source_line_id}; статья: {preview.article_snapshot.group.title} / {preview.article_snapshot.title}.</p><p className="text-xs text-muted">Основание проверки: {preview.basis_digest}. Изменение источника, статьи, политики или периода потребует нового просмотра.</p><button className={button} disabled={attributionBusy || !evidence.trim() || !explanation.trim()} onClick={() => void confirmAttribution()}>Подтвердить разнесение</button></div>}
        </>}
        {attributionError && <p role="alert">{attributionError}</p>}
      </div>}
      {unmatched.next_after_line_id !== null && <button className={button} onClick={() => void load(unmatched.next_after_line_id ?? undefined)}>Показать ещё</button>}</div>}
      {actuals.rows.length ? <ul>{actuals.rows.map(row => <li key={row.article_id}>{row.group_title ?? "Без группы"} / {row.article_title}: {row.amount} BYN ({row.lines} строк)</li>)}</ul> : <p>{actuals.reason}</p>}
    </> : <p role="alert">Покрытие: неизвестно. {error}</p>}
  </div>;
}

type BudgetSelection = { basis: api.BudgetBasis; month: string };
const budgetLabels: Record<api.BudgetBasis, string> = {
  cash: "Денежные выплаты", accrual: "Начисления", bdr: "БДР", bdds: "БДДС", limit: "Лимиты закупок",
};

 function ExpenseControlWorkspace({ org, onEntry, initialBudget, onBudgetChanged }: {
   org?: string; onEntry?: OpenExpenseEntry; initialBudget?: BudgetSelection; onBudgetChanged?: () => void;
 }) {
  const selected = String(useInstanceOrganization().id);

  const [error] = useState("");

  const chosen = selected;
  const valid = /^[1-9]\d*$/.test(chosen) && Number.isSafeInteger(Number(chosen));
  return <section aria-label="Контроль расходов" className="space-y-4">
    <h2 className="text-xl font-semibold">Контроль расходов</h2>
    <p className="text-sm text-muted">Справочник, версии бюджета и утверждение главным бухгалтером. Начисления, оплаты и остатки обязательств за выбранный месяц показаны отдельно.</p>
    {error && <p role="alert">{error}</p>}
    {org === undefined && <span className="text-sm text-muted">Юрлицо задано в настройках.</span>}
    {org !== undefined && org !== selected ? <p role="alert">Юрлицо ссылки не совпадает с настройкой установки.</p> : valid
      ? <Book key={chosen} org={Number(chosen)} onEntry={onEntry} initialBudget={initialBudget} onBudgetChanged={onBudgetChanged} />
      : <p>Выберите юридическое лицо. Данные других книг не объединяются.</p>}
  </section>;
}

function Book({ org, onEntry, initialBudget, onBudgetChanged }: {
  org: number; onEntry?: OpenExpenseEntry; initialBudget?: BudgetSelection; onBudgetChanged?: () => void;
}) {
  const [ctx, setCtx] = useState<api.Context | null>(null);
  const [view, setView] = useState<api.BudgetView | null>(null);
  const [accrualActuals, setAccrualActuals] = useState<ActualSlice | null>(null);
  const [cashActuals, setCashActuals] = useState<ActualSlice | null>(null);
  const [saved, setSaved] = useState<api.Journal>({ raw: null, attempt: null });
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(true);
  const [year, setYear] = useState(initialBudget?.month.slice(0, 4) ?? String(new Date().getFullYear()));
  const [currency, setCurrency] = useState(initialBudget ? "BYN" : "");
  const [basis, setBasis] = useState<"" | api.BudgetBasis>(initialBudget?.basis ?? "");
  const [actualMonth, setActualMonth] = useState(String(initialBudget ? Number(initialBudget.month.slice(5)) : new Date().getMonth() + 1));
  const [evidence, setEvidence] = useState("");
  const [code, setCode] = useState("");
  const [title, setTitle] = useState("");
  const [group, setGroup] = useState("");
  const [cells, setCells] = useState<Record<number, string[]>>({});
  const [history, setHistory] = useState("");
  const epoch = useRef(0);
  const lock = useRef(false);
  const contextRef = useRef<api.Context | null>(null);
  const configured = currency === "BYN" && !!basis && /^20\d\d$|^2100$/.test(year);
  const pending = !!saved.attempt && ["pending", "uncertain"].includes(saved.attempt.outcome);

  function invalidateAccess(e: unknown) {
    if (!(e instanceof api.ExpenseError) || ![401, 403, 503].includes(e.status ?? 0)) return false;
    contextRef.current = null; setCtx(null); setView(null); setAccrualActuals(null); setCashActuals(null); setCells({}); setHistory("");
    setSaved({ raw: null, attempt: null }); setNotice(""); setEvidence(""); setCode(""); setTitle(""); setGroup("");
    return true; // Durable journal stays in storage for its original principal.
  }
  async function load(token: number) {
    const current = await api.context(org, undefined, basis);
    if (token !== epoch.current) return;
    contextRef.current = current;
    setCtx(current); setView(null); setAccrualActuals(null); setCashActuals(null); setCells({}); setHistory(""); setSaved({ raw: null, attempt: null });
    const scope = { org, principal: current.principal };
    const next = await api.journal(scope);
    const data = configured && basis ? await api.getBudgets(scope, Number(year), basis, Number(actualMonth)) : null;
    const slices = configured && (basis === "cash" || basis === "accrual") ? await Promise.allSettled([
      api.getActuals(scope, Number(year), Number(actualMonth), "accrual"),
      api.getActuals(scope, Number(year), Number(actualMonth), "cash"),
    ]) : null;
    if (token !== epoch.current) return;
    setSaved(next); setView(data);
    setAccrualActuals(slices ? slices[0].status === "fulfilled" ? { actuals: slices[0].value, error: null } : unavailableActuals(slices[0].reason) : null);
    setCashActuals(slices ? slices[1].status === "fulfilled" ? { actuals: slices[1].value, error: null } : unavailableActuals(slices[1].reason) : null);
    if (data) {
      const latest = data.versions[0];
      const inputs: Record<number, string[]> = {};
      const cashflowGroups = new Set(current.catalog.groups.filter(group => group.budget_cashflow).map(group => group.id));
      for (const a of current.catalog.articles.filter(a => a.active && (basis !== "bdds" || cashflowGroups.has(a.group_id)))) {
        inputs[a.id] = Array(12).fill("");
      }
      for (const row of latest?.lines ?? []) inputs[row.article_id] = row.months.map(v => v ?? "");
      setCells(inputs);
    }
  }
  useEffect(() => {
    const token = ++epoch.current;
    lock.current = true;
    void load(token).catch(e => { if (token === epoch.current) { invalidateAccess(e); setError(errorText(e)); } }).finally(() => {
      if (token === epoch.current) { lock.current = false; setBusy(false); }
    });
    return () => { epoch.current = token + 1; };
    // The parent remounts the entire book on any organization change.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [org]);

  async function run<T>(action: (token: number) => Promise<T>): Promise<T | undefined> {
    if (lock.current) return;
    const token = epoch.current; lock.current = true; setBusy(true); setError(""); setNotice("");
    try { return await action(token); }
    catch (e) {
      if (token === epoch.current) {
        setError(errorText(e));
        if (invalidateAccess(e)) return;
        const current = contextRef.current;
        if (current) try {
          const next = await api.journal({ org, principal: current.principal });
          if (token === epoch.current) setSaved(next);
        } catch (e) { if (token === epoch.current) setError(errorText(e)); }
      }
    } finally { if (token === epoch.current) { lock.current = false; setBusy(false); } }
  }
  async function send(token: number, kind: api.Attempt["kind"], body: api.CommandBody): Promise<api.CommandReceipt | undefined> {
    if (!ctx) throw new Error("Учётная запись не загружена.");
    const scope = { org, principal: ctx.principal };
    await api.context(org, ctx.principal);
    if (token !== epoch.current) return;
    const next = await api.begin(scope, kind, body, saved.raw);
    if (token !== epoch.current) return;
    setSaved(next);
    const result = await api.dispatch(next, "first");
    if (token !== epoch.current) return;
    setSaved(result.journal);
    await load(token);
    if (token === epoch.current) {
      setNotice(`Команда подтверждена. Квитанция ${result.receipt.request_key}.`);
      if (kind === "budget" || kind === "approval") onBudgetChanged?.();
    }
    return result.receipt;
  }
  function catalog(action: api.CatalogBody["action"], target_id: number | null = null) {
    void run(async token => {
      if (!ctx || !evidence.trim()) return;
      const create = action.startsWith("create");
      await send(token, "catalog", { request_key: crypto.randomUUID(), expected_revision: ctx.catalog.revision,
        evidence: evidence.trim(), action, code: create ? code.trim() : null, title: create ? title.trim() : null,
        group_id: action === "create_article" ? Number(group) : null, target_id });
    });
  }
  function budget() {
    void run(async token => {
      if (!ctx || !view || !basis || !configured) return;
      const lines = Object.entries(cells).map(([id, values]) => ({ article_id: Number(id), months: values.map(v => {
        const input = v.trim(); if (!input) return null;
        if (!/^-?(0|[1-9][0-9]{0,15})([.,][0-9]{1,2})?$/.test(input) || (input.startsWith("-") && basis !== "bdds")) {
          throw new Error("Введите сумму с точностью до копеек. Отрицательные выплаты доступны в БДДС.");
        }
        const [whole, fraction = ""] = input.replace(",", ".").split(".");
        const normalized = `${whole}.${fraction.padEnd(2, "0")}`;
        return normalized === "-0.00" ? "0.00" : normalized;
      }) })).sort((a, b) => a.article_id - b.article_id);
      await send(token, "budget", { request_key: crypto.randomUUID(), expected_revision: view.versions[0]?.revision ?? 0,
        expected_catalog_revision: ctx.catalog.revision, year: Number(year), currency: "BYN", basis, evidence: evidence.trim(), lines });
    });
  }
  function approve() {
    void run(async token => {
      const latest = view?.versions[0];
      if (!ctx || !view || !latest || !view.approval_enabled || ctx.role !== "chief" || !evidence.trim()) return;
      await send(token, "approval", {
        request_key: crypto.randomUUID(), budget_id: latest.id,
        expected_revision: latest.revision, evidence: evidence.trim(),
      });
    });
  }
  async function confirmAttribution(body: api.AttributionBody): Promise<api.AttributionReceipt | undefined> {
    return run(async token => {
      const receipt = await send(token, "attribution", body);
      if (!receipt) return undefined;
      if (receipt.kind !== "expense_article_attribution") throw new Error("Сервер вернул квитанцию другого типа.");
      return receipt;
    });
  }
  function recover(mode: "recover" | "retry") {
    void run(async token => {
      const result = await api.dispatch(saved, mode);
      if (token !== epoch.current) return;
      setSaved(result.journal); await load(token);
      if (token === epoch.current) {
        setNotice(`Исходная команда подтверждена: ${result.receipt.request_key}.`);
        if (saved.attempt?.kind === "budget" || saved.attempt?.kind === "approval") onBudgetChanged?.();
      }
    });
  }
  function configure(action: () => void) { action(); setView(null); setAccrualActuals(null); setCashActuals(null); setCells({}); setHistory(""); }
  const editable = !busy && !pending && !!ctx && ctx.role !== "reader";
  const chief = editable && ctx?.role === "chief";
  const historyBudget = view?.versions.find(v => String(v.revision) === history);
  // Fact is compared with the approved immutable version whenever one exists.
  // A newer draft is visible to the accountant but must not silently replace the approved plan.
  const planBudget = view?.approved_plan?.budget ?? view?.versions[0] ?? null;
  const planLabel = view?.approved_plan ? `утверждённая версия ${view.approved_plan.budget_revision}`
    : planBudget ? `черновик версии ${planBudget.revision}` : null;
  const planActuals = basis === "cash" ? cashActuals?.actuals ?? null : accrualActuals?.actuals ?? null;
  const commitments = view?.actuals.commitments;
  const commitmentsDate = commitments?.as_of?.split("-").reverse().join(".");
  const planFactRows = (() => {
    const rows = new Map<number, { article_id: number; group: string; article: string; plan: string | null; actual: string | null; lines: number }>();
    const missingArticleActual = planActuals?.coverage === "complete" && planActuals.unmatched_lines === 0 ? "0.00" : null;
    for (const line of planBudget?.lines ?? []) {
      const plan = line.months[Number(actualMonth) - 1] ?? null;
      rows.set(line.article_id, {
        article_id: line.article_id, group: line.article_snapshot.group.title, article: line.article_snapshot.title,
        plan, actual: plan === null ? null : missingArticleActual, lines: 0,
      });
    }
    for (const actual of planActuals?.rows ?? []) {
      const current = rows.get(actual.article_id);
      rows.set(actual.article_id, {
        article_id: actual.article_id, group: actual.group_title ?? current?.group ?? "Без группы",
        article: actual.article_title, plan: current?.plan ?? null, actual: actual.amount, lines: actual.lines,
      });
    }
    return [...rows.values()].sort((left, right) => left.group.localeCompare(right.group, "ru") || left.article.localeCompare(right.article, "ru"));
  })();
  const unplannedRows = planFactRows.filter(row => row.actual !== null && row.plan === null && parseCents(row.actual) !== 0n);
  const incompleteCoverage = planActuals !== null && planActuals.coverage !== "complete";
  return <div className="space-y-4">
    {busy && <p role="status">Проверка и сохранение…</p>}
    {error && <p role="alert" className="text-red-700">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {ctx && <p>Книга № {org}. Учётная запись: {ctx.principal}. Версия справочника: {ctx.catalog.revision}.</p>}
    <button className={button} disabled={busy} onClick={() => void run(load)}>Обновить сведения</button>
    {pending && <div className="rounded border border-amber-400 p-3">
      <p>Результат исходной команды не установлен. UUID: {JSON.parse(saved.attempt!.body).request_key}. Новая команда заблокирована.</p>
      <button className={button} disabled={busy} onClick={() => recover("recover")}>Проверить исходную команду</button>{" "}
      <button className={button} disabled={busy} onClick={() => recover("retry")}>Повторить исходную команду</button>
    </div>}
    {saved.attempt?.outcome === "rejected" && <p>Сервер отклонил команду. Обновите сведения перед исправлением.</p>}
    <div className="flex flex-wrap gap-3">
      <label>Год <input aria-label="Год бюджета" className={field} value={year} disabled={busy} onChange={e => configure(() => setYear(e.target.value))} /></label>
      <label>Валюта <select aria-label="Валюта бюджета" className={field} value={currency} disabled={busy} onChange={e => configure(() => setCurrency(e.target.value))}><option value="">Выберите валюту</option><option value="BYN">BYN</option></select></label>
      <label>Основа <select aria-label="Основа бюджета" className={field} value={basis} disabled={busy} onChange={e => configure(() => setBasis(e.target.value as typeof basis))}><option value="">Выберите основу</option>
        {Object.entries(budgetLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </select></label>
      <label>Месяц факта <select aria-label="Месяц факта" className={field} value={actualMonth} disabled={busy} onChange={e => configure(() => setActualMonth(e.target.value))}>{monthNames.map((name, index) => <option key={name} value={index + 1}>{name}</option>)}</select></label>
      <button className={button} disabled={busy || !configured} onClick={() => void run(load)}>Загрузить бюджет</button>
    </div>
    <p className="text-sm text-muted">В этом срезе поддерживается BYN, без пересчёта валют. Пустой месяц — неизвестно; явный 0 — нулевой черновой план. Таблица Google не импортируется.</p>
    {ctx && <>
      <label className="block">Основание изменения <input aria-label="Основание изменения" className={`${field} w-full`} value={evidence} disabled={!editable} onChange={e => setEvidence(e.target.value)} /></label>
      <details><summary>Справочник групп и статей</summary>
        <p className="my-2 text-sm">Контрагент, договор, офис/склад и подразделение не являются статьями расходов. Управление справочником доступно главному бухгалтеру.</p>
        {basis === "bdr" && !ctx.catalog.groups.some(g => g.budget_income)
          && <button className={button} disabled={!chief || !evidence.trim()} onClick={() => catalog("income_template")}>Добавить статьи доходов из шаблона</button>}
        {basis === "bdds" && !ctx.catalog.groups.some(g => g.budget_cashflow)
          && <button className={button} disabled={!chief || !evidence.trim()} onClick={() => catalog("cashflow_template")}>Добавить статьи движения денег из шаблона</button>}
        {!ctx.catalog.groups.length && <div className="rounded border border-line p-3"><p>Шаблон: 6 групп и 15 статей. Создаст только справочник в книге № {org}, без сумм и операций.</p>
          <ul>{ctx.template.map(g => <li key={g.code}>{g.title}: {g.articles.map(a => a.title).join("; ")}</li>)}</ul>
          <button className={button} disabled={!chief || !evidence.trim()} onClick={() => catalog("template")}>Создать справочник из шаблона в этой организации</button></div>}
        {ctx.catalog.groups.map(g => <div key={g.id} className="my-2 rounded border border-line p-3">
          <strong>{g.title}</strong> · {g.code} {!g.active && "(архив)"}{" "}
          {g.active && <button className={button} disabled={!chief || !evidence.trim()} onClick={() => catalog("archive_group", g.id)}>Архивировать группу {g.title}</button>}
          <ul>{ctx.catalog.articles.filter(a => a.group_id === g.id).map(a => <li key={a.id}>{a.title} · {a.code} {!a.active && "(архив)"}{" "}
            {a.active && <button className={button} disabled={!chief || !evidence.trim()} onClick={() => catalog("archive_article", a.id)}>Архивировать статью {a.title}</button>}</li>)}</ul>
        </div>)}
        <div className="flex flex-wrap gap-2"><label>Код <input aria-label="Код справочника" className={field} value={code} disabled={!chief} onChange={e => setCode(e.target.value)} /></label>
          <label>Название <input aria-label="Название справочника" className={field} value={title} disabled={!chief} onChange={e => setTitle(e.target.value)} /></label>
          <button className={button} disabled={!chief || !code.trim() || !title.trim() || !evidence.trim()} onClick={() => catalog("create_group")}>Создать группу</button>
          <select aria-label="Группа новой статьи" className={field} value={group} disabled={!chief} onChange={e => setGroup(e.target.value)}><option value="">Выберите группу</option>{ctx.catalog.groups.filter(g => g.active).map(g => <option key={g.id} value={g.id}>{g.title}</option>)}</select>
          <button className={button} disabled={!chief || !code.trim() || !title.trim() || !group || !evidence.trim()} onClick={() => catalog("create_article")}>Создать статью</button></div>
      </details>
      <p>{ctx.approval_blocker ?? "Утверждение доступно главному бухгалтеру после проверки последней версии."}</p>
      <button className={button} disabled={!chief || !view?.versions[0] || !evidence.trim()
        || view.approved_plan?.budget_revision === view.versions[0]?.revision} onClick={approve}>Утвердить бюджет</button>
    </>}
    <div className="grid gap-3 md:grid-cols-4">
      <div aria-label="Утверждённый план" className="rounded border border-line p-3"><strong>Утверждённый план</strong><p>{view?.approved_plan ? `Версия ${view.approved_plan.budget_revision}` : "— Неизвестно"}</p><p className="text-xs text-muted">{view?.approved_plan ? `Утвердил: ${view.approved_plan.approved_by}` : "Утверждение ещё не выполнено"}</p></div>
      {([["Начислено", accrualActuals], ["Оплачено", cashActuals]] as Array<[string, ActualSlice | null]>).map(([label, fact]) => {
        const value = fact?.actuals?.amount !== null && fact?.actuals?.amount !== undefined ? `${fact.actuals.amount} BYN` : "— Неизвестно";
        const quality = fact?.actuals ? `Покрытие: ${fact.actuals.coverage}. ${fact.actuals.reason}` : fact?.error ? `Покрытие: неизвестно. ${fact.error}` : "Данные ещё не загружены.";
        return <div key={String(label)} aria-label={String(label)} className="rounded border border-line p-3"><strong>{label}</strong><p>{value}</p><p className="text-xs text-muted">{quality}</p></div>;
      })}
      <div aria-label="Непогашенные обязательства" className="rounded border border-line p-3"><strong>Непогашенные обязательства</strong>
        <p>{commitments?.amount != null ? `${commitments.amount} BYN` : "— Неизвестно"}</p>
        <p className="text-xs text-muted">{commitmentsDate ? `На ${commitmentsDate}. ` : ""}{commitments?.reason ?? "Загрузите бюджет за выбранный месяц."}</p>
        {commitments?.amount == null && <p className="text-xs text-muted">Разность начислений и оплат не используется для расчёта обязательств.</p>}
      </div>
    </div>
    <ActualsPanel key={`accrual/${org}/${ctx?.principal ?? ""}/${accrualActuals?.actuals?.year ?? ""}/${accrualActuals?.actuals?.month ?? ""}/${accrualActuals?.actuals?.basis ?? ""}`} title="Фактические начисления расходов" actuals={accrualActuals?.actuals ?? null} error={accrualActuals?.error ?? null} scope={{ org, principal: ctx?.principal ?? "" }} onEntry={onEntry} catalog={ctx?.catalog ?? null} canAttribute={editable} onConfirmAttribution={confirmAttribution} />
    <ActualsPanel key={`cash/${org}/${ctx?.principal ?? ""}/${cashActuals?.actuals?.year ?? ""}/${cashActuals?.actuals?.month ?? ""}/${cashActuals?.actuals?.basis ?? ""}`} title="Фактические оплаты расходов" actuals={cashActuals?.actuals ?? null} error={cashActuals?.error ?? null} scope={{ org, principal: ctx?.principal ?? "" }} onEntry={onEntry} catalog={ctx?.catalog ?? null} canAttribute={editable} onConfirmAttribution={confirmAttribution} />
    {planActuals && (planFactRows.length > 0 || planBudget) && <div aria-label="План-факт расходов" className="rounded border border-line p-3"><h3 className="font-semibold">План-факт за {planActuals.month} месяц</h3><p className="text-sm text-muted">План: {planLabel ?? "не создан"}. Основа: {basis === "cash" ? "денежные выплаты" : "начисления"}. Отклонение = факт минус план; проценты не считаются при нулевом плане.</p>
      {incompleteCoverage && <p role="alert" className="my-2 rounded border border-amber-400 p-2">Предупреждение: покрытие факта {planActuals.coverage}; без статьи расходов: {planActuals.unmatched_lines ?? "не определено"}. План-факт не является полным до разметки этих проводок.</p>}
      {unplannedRows.length > 0 && <p role="alert" className="my-2 rounded border border-amber-400 p-2">Предупреждение: {unplannedRows.length} {unplannedRows.length === 1 ? "статья имеет" : "статей имеют"} факт без плана за выбранный месяц.</p>}
      <div className="overflow-x-auto"><table className="text-sm"><thead><tr><th className="p-2 text-left">Группа / статья</th><th className="p-2 text-right">План</th><th className="p-2 text-right">Факт</th><th className="p-2 text-right">Отклонение</th><th className="p-2 text-right">Отклонение, %</th></tr></thead><tbody>{planFactRows.map(row => {
        const delta = row.plan === null || row.actual === null ? null : (() => { const planned = parseCents(row.plan); const actual = parseCents(row.actual); return planned === null || actual === null ? null : formatCents(actual - planned); })();
        const percent = row.actual === null ? null : formatDeviationPercent(row.actual, row.plan);
        return <tr key={row.article_id}><th className="p-2 text-left">{row.group} / {row.article}</th><td className="p-2 text-right">{row.plan === null ? "не запланировано" : `${row.plan} BYN`}</td><td className="p-2 text-right">{row.actual === null ? "нет факта" : `${row.actual} BYN`}</td><td className="p-2 text-right">{delta === null ? "—" : `${delta} BYN`}</td><td className="p-2 text-right">{percent ?? (row.plan === "0.00" && row.actual !== null ? "— (план 0)" : "—")}</td></tr>;
      })}</tbody></table></div></div>}
    {view && ctx && <>
      <h3 className="font-semibold">Черновик {view.year} · BYN · {budgetLabels[view.basis]}</h3>
      <p>Последняя версия: {view.versions[0]?.revision ?? "ещё нет"}. Сохранение создаст новую версию; прежние останутся в истории.</p>
      {!Object.keys(cells).length ? <p>Создайте статьи расходов, чтобы подготовить черновик.</p> : <div className="overflow-x-auto"><table className="text-sm"><thead><tr><th>Группа / статья</th>{monthNames.map(m => <th key={m}>{m}</th>)}</tr></thead>
        <tbody>{Object.entries(cells).map(([id, values]) => { const a = ctx.catalog.articles.find(a => a.id === Number(id)); const g = ctx.catalog.groups.find(g => g.id === a?.group_id);
          return <tr key={id}><th className="p-2 text-left">{g?.title} / {a?.title ?? id}{!a?.active && " (архив)"}</th>{values.map((v, i) => <td key={i}><input className={`${field} w-24`} aria-label={`${a?.title ?? id} ${monthNames[i]}`} inputMode="decimal" value={v} placeholder="—" disabled={!editable || !a?.active}
            onChange={e => setCells(prev => ({ ...prev, [id]: prev[Number(id)].map((old, n) => n === i ? e.target.value : old) }))} /></td>)}</tr>;
        })}</tbody></table></div>}
      <button className={button} disabled={!editable || !evidence.trim() || !Object.keys(cells).length} onClick={budget}>Сохранить новую версию черновика</button>
      <label className="block">История версий <select aria-label="История версий" className={field} value={history} onChange={e => setHistory(e.target.value)}><option value="">Выберите версию для просмотра</option>{view.versions.map(v => <option key={v.id} value={v.revision}>Версия {v.revision} · {v.actor}</option>)}</select></label>
      {historyBudget && <div aria-label="Исторический черновик"><p>Версия {historyBudget.revision}. Основание: {historyBudget.evidence}</p><ul>{historyBudget.lines.map(l => <li key={l.article_id}>{l.article_snapshot.group.title} / {l.article_snapshot.title}: {l.months.map((v, i) => `${monthNames[i]} ${v ?? "неизвестно"}`).join("; ")}</li>)}</ul></div>}
    </>}
  </div>;
}

export const ExpenseControl = withInstanceOrganization(ExpenseControlWorkspace);
