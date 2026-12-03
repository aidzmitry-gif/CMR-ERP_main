"use client";

import Link from "next/link";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { useInstanceOrganization, withInstanceOrganization } from "@/components/instance-organization-gate";
import { TreasuryPaymentPlan } from "@/components/erp/treasury-payment-plan";
import { TreasuryRequestReserve } from "@/components/erp/treasury-request-reserve";
import { ExpenseControl } from "@/components/erp/expense-control";
import type { Catalog } from "@/lib/expense-control-api";

export type TreasuryTab = "aging" | "calendar" | "budget";
type Value = string | null;
type Source = {
  entry_id: number; line_id?: number; posting_date?: string; date?: string; amount?: string;
  amount_byn?: string; source?: string; currency?: string; kind?: string; side?: string;
};
type ExpenseSource = { entry_id: number; document_number?: string };
type Payable = {
  key: string; supplier: string | null; contract: string | null; document_number: string | null; source: ExpenseSource | null;
  currency: string | null; outstanding: string; book_amount_byn: string; status: string; overdue_days: number | null;
  term: { due_on: string } | null; payments: Source[];
};
type Settlement = {
  key: string; counterparty: string | null; contract: string | null; document: string | null; document_number?: string | null;
  closing_byn: string; account: string; balance_kind: string; movements: Source[];
};
type CustomerTerm = { deal_id: number; document_id: number; document_number: string; contract_due_on: string | null };
type PaymentPlan = {
  plan_id: string; cash_on: string; planned_on: string; contract_due_on: string | null; cash_currency: string | null;
  cash_amount: string | null; expense_source: ExpenseSource; status: string;
};
type Bucket = {
  from: string; to: string; recorded_inflow: Value; recorded_outflow: Value; approved_outflow: Value;
  outflow: Value; projected_balance: Value; minimum_projected_balance: Value; minimum_on: string | null;
  expected_customer_inflow?: Value;
};
type Projection = {
  currency: string; opening_balance: Value; minimum_projected_balance: Value; first_shortfall_on: string | null; buckets: Bucket[];
};
type Forecast = {
  as_of: string; projected_from: string; projected_to: string; currencies: Projection[];
  actual_movements: Source[]; recorded_future_movements: Source[]; supplier_payments: PaymentPlan[];
  unscheduled_payables: {
    amount: Value; currency: string | null; source?: ExpenseSource; supplier?: string; contract_due_on?: string | null;
  }[];
  can_view_customer_expectations?: boolean;
  with_customer_expectations?: { currencies: Projection[] };
  customer_expectations?: { items: {
    deal_id: number; document_id: number; document_number: string; currency: string;
    status: string; promised_on: string; expected_amount: Value;
  }[] };
};
type BudgetRow = {
  article_id: number | null; code?: string; article_title: string; plan: Value; actual: Value;
  variance: Value; variance_percent?: Value; forecast: Value; actual_sources?: Source[]; registered_future_sources?: Source[];
};
type Flow = { inflow: Value; outflow: Value; net: Value };
type Budget = {
  basis: string; actual_as_of?: string | null; actual_coverage?: string;
  approval: { budget_revision: number } | null; totals: BudgetRow;
  rows: BudgetRow[]; income?: { rows: BudgetRow[] };
  financial_result?: BudgetRow;
  cashflow?: {
    actual_as_of: string | null; actual: Flow | null; plan: Flow; forecast: Flow | null; registered_future: Flow;
    actual_sources: Source[]; registered_future_sources: Source[]; approved_supplier_sources: PaymentPlan[]; requires_reconciliation: boolean;
  };
};
type Entry = {
  id: number; source: string; explanation: string; posting_date: string;
  bank_statement?: {
    external_reference: string; reference: string; occurred_on: string; amount: string; currency: string;
    bank_source_id: number; bank_mapping_id?: number; bank_mapping_version?: number;
  };
  lines: { id: number; account_code: string; amount: string; side: string }[];
};

const card = "min-w-0 rounded-xl border border-line bg-surface p-3 sm:p-4";
const control = "min-h-10 max-w-full rounded-lg border border-line bg-surface px-2.5 py-2 text-sm";
const action = "font-semibold text-accent underline underline-offset-2";
const fmt = new Intl.NumberFormat("ru-BY", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const amount = (value: Value | undefined) => value != null && /^-?\d+(\.\d+)?$/.test(value)
  ? fmt.format(value as `${number}`) : "Нет данных";
const dateLabel = (day: string | null | undefined) => day ? day.split("-").reverse().join(".") : "Не указан";
const today = () => new Intl.DateTimeFormat("sv-SE", { timeZone: "Europe/Minsk", dateStyle: "short" }).format(new Date());
const initialDate = (value: string | null, fallback: string) => value && /^\d{4}-\d{2}-\d{2}$/.test(value)
  && Number.isFinite(Date.parse(value)) ? value : fallback;
type Load<T> = { path: string; data: T | null; status: number };

function useBookRead<T>(path: string | null) {
  const [result, setResult] = useState<Load<T>>();
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    if (!path) return;
    const controller = new AbortController();
    void fetch(path, { cache: "no-store", signal: controller.signal }).then(async response => {
      const data = response.ok ? await response.json() as T : null;
      if (!controller.signal.aborted) setResult({ path, data, status: response.status });
    }).catch(() => { if (!controller.signal.aborted) setResult({ path, data: null, status: 0 }); });
    return () => controller.abort();
  }, [path, retry]);
  return { current: path && result?.path === path ? result : undefined, retry: () => setRetry(value => value + 1) };
}

function ReadState({ status, retry }: { status?: number; retry: () => void }) {
  if (status === undefined) return <p role="status" className="text-sm text-muted">Загрузка данных книги…</p>;
  if (status === 403) return <p role="alert" className={card}>Нет доступа к данным книги.</p>;
  if (status === 404) return <p role="status" className={card}>Данных для выбранного периода нет.</p>;
  return <p role="alert" className={card}>Данные не получены.{" "}
    <button type="button" className={action} onClick={retry}>Повторить загрузку</button></p>;
}

function Metrics({ entries }: { entries: [string, string][] }) {
  return <dl className="grid grid-cols-2 gap-2 md:grid-cols-4">{entries.map(([title, value]) =>
    <div key={title} className={card}>
      <dt className="text-xs text-muted">{title}</dt>
      <dd className="break-words text-lg font-bold tabular-nums sm:text-xl">{value}</dd>
    </div>)}</dl>;
}

function SourceButton({ id, open }: { id: number; open: (id: number) => void }) {
  return <button type="button" className={action} data-testid={`finance-entry-${id}`}
    onClick={() => open(id)}>Проводка №{id}</button>;
}

function Sources({ rows, open }: { rows: Source[]; open: (id: number) => void }) {
  return rows.length ? <ul className="divide-y divide-line">
    {rows.map((row, index) => <li key={`${row.entry_id}:${row.line_id ?? index}`} className="flex flex-wrap items-center justify-between gap-2 py-2 text-sm">
      <div><SourceButton id={row.entry_id} open={open} /> <span className="text-muted">{dateLabel(row.posting_date ?? row.date)}</span></div>
      {(row.amount ?? row.amount_byn) != null && <span className="font-semibold tabular-nums">{amount(row.amount ?? row.amount_byn)} {row.currency ?? "BYN"}</span>}
    </li>)}
  </ul> : <p className="py-2 text-sm text-muted">Проводок в этом списке нет.</p>;
}

function SidePanel({ title, close, children }: { title: string; close: () => void; children: ReactNode }) {
  const panel = useRef<HTMLElement>(null);
  useEffect(() => { panel.current?.focus(); }, [title]);
  return <section ref={panel} tabIndex={-1} aria-label={title} className={`${card} space-y-2`}
    onKeyDown={event => { if (event.key === "Escape") { event.stopPropagation(); close(); } }}>
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h2 className="min-w-0 break-words font-bold">{title}</h2>
      <button type="button" onClick={close} className={control}>Вернуться к списку</button>
    </div>
    {children}
  </section>;
}

function EntryDetail({ root, id, close }: { root: string; id: number; close: () => void }) {
  const { current, retry } = useBookRead<Entry>(`${root}/entries/${id}`);
  const entry = current?.data;
  const bank = entry?.bank_statement;
  return <SidePanel title={`Проводка №${id}`} close={close}>
    {entry?.id === id ? <>
      <p className="min-w-0 whitespace-normal [overflow-wrap:anywhere] text-sm">
        {dateLabel(entry.posting_date)} · {entry.explanation || entry.source}
      </p>
      {bank && <section className="rounded-lg border border-line bg-sunken p-3">
        <h3 className="font-semibold">Строка банковской выписки</h3>
        <p className="min-w-0 whitespace-normal [overflow-wrap:anywhere] text-sm">{bank.external_reference}</p>
        <p className="text-sm">Дата операции {dateLabel(bank.occurred_on)} · <strong>{amount(bank.amount)} {bank.currency}</strong></p>
        <p className="min-w-0 [overflow-wrap:anywhere] text-xs text-muted">
          Источник №{bank.bank_source_id} · {bank.reference}
          {bank.bank_mapping_id && ` · Привязка №${bank.bank_mapping_id}, версия ${bank.bank_mapping_version}`}
        </p>
      </section>}
      <ul className="divide-y divide-line">{entry.lines.map(line => <li key={line.id} className="flex justify-between gap-2 py-2 text-sm">
        <span>{line.side === "debit" ? "Дебет" : "Кредит"} {line.account_code}</span>
        <span className="tabular-nums">{amount(line.amount)} BYN</span>
      </li>)}</ul>
    </> : <ReadState status={current?.status} retry={retry} />}
  </SidePanel>;
}

function sum(items: Value[]) {
  let cents = 0n;
  for (const value of items) {
    if (value == null || !/^-?\d+(\.\d{1,2})?$/.test(value)) return "Нет данных";
    const [whole, fraction = ""] = value.replace(/^-/, "").split(".");
    const part = BigInt(whole + fraction.padEnd(2, "0"));
    cents += value.startsWith("-") ? -part : part;
  }
  const digits = (cents < 0n ? -cents : cents).toString().padStart(3, "0");
  return amount(`${cents < 0n ? "-" : ""}${digits.slice(0, -2)}.${digits.slice(-2)}`);
}
const weekAfter = (value: string) => {
  const date = new Date(`${value}T00:00:00Z`);
  date.setUTCDate(date.getUTCDate() + 7);
  return date.toISOString().slice(0, 10);
};

function Debts({ root, initial, open }: { root: string; initial: URLSearchParams; open: (id: number) => void }) {
  const [side, setSide] = useState(initial.get("side") === "ap" ? "ap" : "ar");
  const [asOf, setAsOf] = useState(() => initialDate(initial.get("as_of"), today()));
  const [filter, setFilter] = useState("all");
  const [includePaid, setIncludePaid] = useState(false);
  const [search, setSearch] = useState("");
  const [selected, setSelected] = useState("");
  const debtTrigger = useRef<HTMLButtonElement>(null);
  const q = new URLSearchParams({ start: asOf.slice(0, 7) + "-01", end: asOf });
  if (side === "ar") q.set("include_customer_terms", "true");
  const ledger = useBookRead<{ rows: Settlement[]; customer_terms?: Record<string, CustomerTerm> }>(
    `${root}/reports/trade-settlements?${q}`,
  );
  const supplier = useBookRead<{ payables: Payable[] }>(side === "ap" ? `${root}/supplier-expense-calendar?as_of=${asOf}` : null);
  const report = ledger.current?.data;
  const payables = supplier.current?.data?.payables ?? [];
  const terms = new Map(payables.map(row => [row.key, row]));
  const rows = report?.rows.filter(row => row.balance_kind === (side === "ap" ? "payable" : "receivable")) ?? [];
  const paid = includePaid ? report?.rows.filter(row => row.balance_kind === "settled" && row.account.split(".")[0] === (side === "ap" ? "60" : "62")) ?? [] : [];
  const listed = [...rows, ...paid];
  const customerTerm = (row: Settlement) => report?.customer_terms?.[row.key];
  const due = (row: Settlement) => side === "ap" ? terms.get(row.key)?.term?.due_on : customerTerm(row)?.contract_due_on;
  const byStatus = (row: Settlement) => {
    if (row.balance_kind === "settled") return "paid";
    const date = due(row);
    if (!date) return "unknown";
    if (date < asOf) return "overdue";
    if (date === asOf) return "today";
    return date <= weekAfter(asOf) ? "week" : "later";
  };
  const active = listed.find(row => row.key === selected);
  const info = active && terms.get(active.key);
  const invoice = active && customerTerm(active);
  const bankMovements = active?.movements.filter(row => ["bank_payment", "bank_receipt", "bank_receipt_rounding"].includes(row.kind ?? "")) ?? [];
  const paidToDate = sum(bankMovements.map(row => row.amount_byn == null ? null
    : row.side === (side === "ap" ? "debit" : "credit") ? row.amount_byn : `-${row.amount_byn}`));
  const filtered = listed.filter(row => (filter === "all" || byStatus(row) === filter)
    && [row.counterparty, row.document_number, row.document, row.contract, customerTerm(row)?.document_number]
      .join(" ").toLocaleLowerCase("ru").includes(search.trim().toLocaleLowerCase("ru")));
  const totals = (data: Settlement[]) => `${sum(data.map(row => row.closing_byn.replace(/^-/, "")))} BYN`;
  const termState = side === "ar" || supplier.current ? "Нет сроков" : "Уточняем…";
  const hasTerms = rows.some(row => Boolean(due(row)));

  return <div className="space-y-3">
    <div className="flex flex-wrap items-end justify-between gap-2">
      <h2 className="text-lg font-bold">Взаиморасчёты</h2>
      <label className="text-sm">Дата остатков <input type="date" className={control} value={asOf} onChange={event => {
        if (event.target.value) { setAsOf(event.target.value); setSelected(""); }
      }} /></label>
    </div>
    <div role="group" aria-label="Направление задолженности" className="flex flex-wrap gap-2">
      {[["ar", "Нам должны"], ["ap", "Мы должны"]].map(([id, name]) => <button key={id}
        type="button" aria-pressed={side === id} className={`${control} ${side === id ? "border-accent font-bold text-accent" : ""}`}
        onClick={() => { setSide(id); setSelected(""); setFilter("all"); }}>{name}</button>)}
    </div>
    {report ? <>
      <Metrics entries={[
        ["Открытый остаток", totals(rows)],
        ["Просрочено", hasTerms ? totals(rows.filter(row => byStatus(row) === "overdue")) : termState],
        ["Ближайшие 7 дней", hasTerms ? totals(rows.filter(row => ["today", "week"].includes(byStatus(row)))) : termState],
        ["Срок требует сверки", totals(rows.filter(row => byStatus(row) === "unknown"))],
      ]} />
      <div className="flex flex-wrap items-end gap-2">
        <label className="text-sm">Поиск <input className={control} placeholder="Контрагент или документ"
          value={search} onChange={event => setSearch(event.target.value)} /></label>
        <label className="text-sm">Срок <select aria-label="Срок" className={control} value={filter} onChange={event => setFilter(event.target.value)}>
          <option value="all">Все долги</option><option value="overdue">Просрочено</option><option value="week">Ближайшие 7 дней</option>
          <option value="today">Срок сегодня</option>
          <option value="unknown">Срок требует сверки</option>
        </select></label>
        <label className="flex min-h-10 items-center gap-2 text-sm"><input type="checkbox" checked={includePaid}
          onChange={event => setIncludePaid(event.target.checked)} /> С закрытыми</label>
      </div>
      {side === "ap" && !supplier.current?.data && <ReadState status={supplier.current?.status} retry={supplier.retry} />}
      {active && <SidePanel title={invoice?.document_number || active.document_number || active.document || active.counterparty || "Документ расчётов"} close={() => {
        setSelected("");
        requestAnimationFrame(() => debtTrigger.current?.focus());
      }}>
        <p className="text-sm">{active.counterparty} · Договор {active.contract || "не подтверждён"}</p>
        <dl className="grid grid-cols-2 gap-2 text-sm">
          <div><dt>Открытый остаток по книге</dt><dd className="font-bold">{totals([active])}</dd></div>
          <div><dt>Договорный срок</dt><dd className="font-bold">{dateLabel(due(active))}</dd></div>
          <div><dt>{side === "ap" ? "Выплачено" : "Получено"}</dt><dd>{paidToDate} BYN</dd></div>
          {info?.currency && info.currency !== "BYN" && <div><dt>Остаток в валюте документа</dt><dd>{amount(info.outstanding)} {info.currency}</dd></div>}
        </dl>
        {info?.source && <>
          <p><SourceButton id={info.source.entry_id} open={open} /></p>
          <TreasuryPaymentPlan key={`${info.source.entry_id}:${asOf}`} root={root} entryId={info.source.entry_id} date={asOf} today={today()} />
        </>}
        <Sources rows={active.movements} open={open} />
        {invoice && <p><Link className={action} href={`/crm/deals/${invoice.deal_id}`}>Открыть сделку 360 →</Link></p>}
        <Link className={action} href={`/erp/finance?tab=calendar&as_of=${asOf}`}>Открыть платёжный календарь →</Link>
      </SidePanel>}
      <section className={card} aria-label={side === "ap" ? "Долги поставщикам" : "Долги покупателей"}>
        {!filtered.length && <p className="text-sm text-muted">В выбранном списке нет открытых долгов.</p>}
        <ul className="divide-y divide-line">{filtered.map(row => <li key={row.key}>
          <button type="button" aria-expanded={selected === row.key} onClick={event => {
            debtTrigger.current = event.currentTarget;
            setSelected(row.key);
          }}
            className="grid w-full grid-cols-[minmax(0,1fr)_auto] items-center gap-2 py-2 text-left text-sm">
            <span className="min-w-0 break-words"><span className={action}>{row.counterparty || "Контрагент требует сверки"}</span><br />
              <span className="text-muted">{customerTerm(row)?.document_number || row.document_number || row.document || "Документ требует сверки"}</span></span>
            <span className="text-right"><strong className="tabular-nums">{totals([row])}</strong><br />
              <span className={byStatus(row) === "overdue" ? "text-red-700 dark:text-red-300" : "text-muted"}>
                {row.balance_kind === "settled" ? "Закрыт" : dateLabel(due(row))}</span></span>
          </button>
        </li>)}</ul>
        <p className="border-t border-line pt-2 text-right text-sm">Итог по списку <strong>{totals(filtered)}</strong></p>
      </section>
    </> : <ReadState status={ledger.current?.status} retry={ledger.retry} />}
  </div>;
}

function PaymentCalendar({ org, initial, open }: { org: number; initial: URLSearchParams; open: (id: number) => void }) {
  const [asOf, setAsOf] = useState(() => initialDate(initial.get("as_of"), today()));
  const [mode, setMode] = useState("week");
  const [currency, setCurrency] = useState("BYN");
  const [withExpected, setWithExpected] = useState(false);
  const [bucket, setBucket] = useState<{ from: string; to: string }>();
  const params = new URLSearchParams({ organization_id: String(org), as_of: asOf, mode, weeks: "13", days: "90" });
  if (withExpected) params.set("include_customer_expectations", "true");
  const { current, retry } = useBookRead<Forecast>(`/api/finance/cashflow-forecast?${params}`);
  const report = current?.data;
  const projection = (withExpected ? report?.with_customer_expectations?.currencies : report?.currencies)
    ?.find(row => row.currency === currency);
  const chosen = bucket && projection?.buckets.find(row => row.from === bucket.from && row.to === bucket.to);
  const currentCurrency = (row: Source) => !row.currency || row.currency === currency;
  const future = (report?.recorded_future_movements ?? []).filter(currentCurrency)
    .filter(row => !chosen || (row.posting_date ?? "") >= chosen.from && (row.posting_date ?? "") <= chosen.to);
  const payments = (report?.supplier_payments ?? []).filter(row => row.status === "approved" && row.cash_currency === currency
    && (!chosen || row.cash_on >= chosen.from && row.cash_on <= chosen.to));
  const withoutDate = (report?.unscheduled_payables ?? []).filter(row => row.currency === currency);
  const expected = (report?.customer_expectations?.items ?? []).filter(row => row.currency === currency
    && row.status === "expected" && (!chosen || row.promised_on >= chosen.from && row.promised_on <= chosen.to));
  return <div className="space-y-3">
    <div className="flex flex-wrap items-end justify-between gap-2">
      <h2 className="text-lg font-bold">Платёжный календарь</h2>
      <div className="flex flex-wrap items-end gap-2">
        <label className="text-sm">Дата среза <input type="date" value={asOf} className={control}
          onChange={event => { if (event.target.value) {setAsOf(event.target.value); setBucket(undefined);} }} /></label>
        <label className="text-sm">Валюта <select className={control} value={currency}
          onChange={event => {setCurrency(event.target.value); setBucket(undefined);}}>
          {!report?.currencies.some(row => row.currency === currency) && <option>{currency}</option>}
          {report?.currencies.map(row => <option key={row.currency}>{row.currency}</option>)}
        </select></label>
        <div role="group" aria-label="Группировка календаря" className="flex gap-1">
          {[["week", "По неделям"], ["day", "По дням"]].map(([id, label]) => <button key={id}
            type="button" className={control} aria-pressed={mode === id} onClick={() => {setMode(id); setBucket(undefined);}}>{label}</button>)}
        </div>
      </div>
    </div>
    {(withExpected || report?.can_view_customer_expectations) && <label className="flex min-h-10 items-center gap-2 text-sm">
      <input type="checkbox" checked={withExpected} onChange={event => {
        setWithExpected(event.target.checked);
        setBucket(undefined);
      }} /> Включить обещания покупателей
    </label>}
    {report ? <>
      <p className="text-sm text-muted">{dateLabel(report.projected_from)} – {dateLabel(report.projected_to)} · {currency}</p>
      <Metrics entries={[
        ["Начальные деньги", amount(projection?.opening_balance)],
        ["Минимальный остаток", amount(projection?.minimum_projected_balance)],
        ["Остаток на конец", amount(projection?.buckets.at(-1)?.projected_balance)],
        ["Без ожидаемой даты", sum(withoutDate.map(row => row.amount))],
      ]} />
      {projection?.first_shortfall_on && <p role="status" className="rounded-lg border border-amber-400 p-3 text-sm">
        Первая дата нехватки денег {dateLabel(projection.first_shortfall_on)}
      </p>}
      <div className="grid gap-3 xl:grid-cols-2">
        <section className={card} aria-label="Прогноз по периодам">
          <ul className="max-h-96 divide-y divide-line overflow-auto">{projection?.buckets.map(row => <li key={row.from}>
            <button type="button" aria-pressed={chosen?.from === row.from} onClick={() => setBucket(chosen?.from === row.from ? undefined : row)}
              className="flex w-full flex-wrap items-center justify-between gap-2 py-2 text-left text-sm">
              <span className={action}>{dateLabel(row.from)}{row.to !== row.from && ` – ${dateLabel(row.to)}`}</span>
              <span className="tabular-nums">Поступит {amount(row.recorded_inflow)}
                {withExpected && ` · Ожидается ${amount(row.expected_customer_inflow)}`}
                {" "}· Выплаты {amount(row.outflow)} · Остаток {amount(row.projected_balance)}</span>
            </button>
          </li>)}</ul>
          {!projection && <p className="text-sm text-muted">Данных по выбранной валюте нет.</p>}
        </section>
        <section className={card} aria-label="Источники календаря">
          <h3 className="font-semibold">Факт на дату среза</h3>
          <Sources rows={report.actual_movements.filter(currentCurrency)} open={open} />
          <h3 className="mt-3 font-semibold">{chosen ? `Основания с ${dateLabel(chosen.from)}` : "Зарегистрированные будущие движения"}</h3>
          <Sources rows={future} open={open} />
          <h3 className="mt-3 font-semibold">График платежей поставщикам</h3>
          {payments.length ? <ul className="divide-y divide-line">{payments.map(item => <li key={item.plan_id} className="py-2 text-sm">
            <SourceButton id={item.expense_source.entry_id} open={open} /> · {amount(item.cash_amount)} {item.cash_currency}<br />
            <span>Ожидается {dateLabel(item.planned_on)} · Договорный срок {dateLabel(item.contract_due_on)}</span>
          </li>)}</ul> : <p className="text-sm text-muted">В выбранном интервале нет планов.</p>}
          {withoutDate.length > 0 && <details className="mt-3">
            <summary className={action}>Без ожидаемой даты ({withoutDate.length})</summary>
            <ul className="divide-y divide-line">{withoutDate.map((row, index) => <li key={row.source?.entry_id ?? index}
              className="py-2 text-sm">
              {row.supplier ?? "Требуется сверка"} · {amount(row.amount)} {currency}
              {row.source && <> · <SourceButton id={row.source.entry_id} open={open} /></>}
              {row.contract_due_on && <p className="text-muted">Договорный срок {dateLabel(row.contract_due_on)}</p>}
            </li>)}</ul>
          </details>}
          {withExpected && <section className="mt-3" aria-label="Обещания покупателей">
            <h3 className="font-semibold">Обещания покупателей</h3>
            {expected.length ? <ul className="divide-y divide-line">{expected.map(row => <li key={row.document_id} className="py-2 text-sm">
              <Link className={action} href={`/crm/deals/${row.deal_id}`}>{row.document_number}</Link>
              {" "}· {dateLabel(row.promised_on)} · {amount(row.expected_amount)} {row.currency}
            </li>)}</ul> : <p className="text-sm text-muted">В интервале нет подтверждённых обещаний для прогноза.</p>}
          </section>}
        </section>
      </div>
    </> : <ReadState status={current?.status} retry={retry} />}
  </div>;
}

function ProcurementLimits({ root, month, open }: { root: string; month: string; open: (id: number) => void }) {
  const [article, setArticle] = useState("");
  const [requested, setRequested] = useState("");
  const articles = useBookRead<{ catalog: Catalog }>(`${root}/expense-catalog`);
  const query = new URLSearchParams({ year: month.slice(0, 4), month: String(Number(month.slice(5))), article_id: article });
  const validAmount = /^\d{1,14}([.,]\d{1,2})?$/.test(requested);
  if (validAmount) query.set("requested", requested.replace(",", "."));
  const limit = useBookRead<{
    limit: Value; paid: Value; reserved: Value; available: Value; available_after_request: Value;
    exceeds_limit: boolean | null; coverage: string; paid_sources: Source[]; registered_future_sources: Source[];
    approval: { budget_revision: number } | null; reserved_sources: PaymentPlan[];
    request_reservations: { request_id: number; amount: string; remaining_amount?: string }[];
    unmatched_paid_lines: number; unmatched_future_lines: number; plans_requiring_review: PaymentPlan[];
  }>(article ? `${root}/procurement-limits?${query}` : null);
  const report = limit.current?.data;
  return <section className={`${card} space-y-3`} aria-label="Лимиты закупок">
    <div className="flex flex-wrap items-end gap-2">
      <label className="max-w-full text-sm">Статья <select aria-label="Статья" className={`${control} block`} value={article}
        onChange={event => setArticle(event.target.value)}>
        <option value="">Выберите статью</option>
        {articles.current?.data?.catalog.articles.filter(row => row.active).map(row =>
          <option key={row.id} value={row.id}>{row.title}</option>)}
      </select></label>
      <label className="text-sm">Проверить сумму, BYN <input className={`${control} block`} value={requested}
        aria-invalid={Boolean(requested && !validAmount)} inputMode="decimal" onChange={event => setRequested(event.target.value)} /></label>
    </div>
    {requested && !validAmount && <p role="status" className="text-sm text-muted">Введите сумму с точностью до копеек.</p>}
    {!articles.current?.data && <ReadState status={articles.current?.status} retry={articles.retry} />}
    {report ? <>
      <p className="text-sm text-muted">{report.approval ? `Версия лимита ${report.approval.budget_revision}` : "Лимит не утверждён."}
        {report.approval && report.limit == null && " Для этой статьи лимит не указан."}</p>
      <Metrics entries={[
        ["Утверждено", amount(report.limit)], ["Оплачено", amount(report.paid)],
        ["В резерве", amount(report.reserved)], ["Доступно", amount(report.available)],
      ]} />
      {report.available_after_request != null && <p role="status" className={report.exceeds_limit ? "font-semibold text-red-700 dark:text-red-300" : "font-semibold"}>
        {report.exceeds_limit ? `Превышение ${amount(report.available_after_request.replace(/^-/, ""))}`
          : `После заявки доступно ${amount(report.available_after_request)}`} BYN
      </p>}
      {report.coverage === "requires_review" && <p role="status" className="text-sm">Доступный лимит требует сверки.
        {" "}Строк выплат для сверки {report.unmatched_paid_lines + report.unmatched_future_lines}.
        {" "}Планов для сверки {report.plans_requiring_review.length}.</p>}
      <details><summary className={action}>Основания оплат и резервов</summary>
        <Sources rows={[...report.paid_sources, ...report.registered_future_sources]} open={open} />
        {report.reserved_sources.length > 0 && <ul className="divide-y divide-line">{report.reserved_sources.map(row => <li key={row.plan_id} className="py-2 text-sm">
          <SourceButton id={row.expense_source.entry_id} open={open} /> · {amount(row.cash_amount)} BYN в графике
        </li>)}</ul>}
        {report.request_reservations.length > 0 && <ul className="divide-y divide-line">{report.request_reservations.map(row => <li key={row.request_id} className="py-2 text-sm">
          Заявка №{row.request_id} · {amount(row.remaining_amount ?? row.amount)} BYN в резерве
        </li>)}</ul>}
      </details>
    </> : article && <ReadState status={limit.current?.status} retry={limit.retry} />}
    <TreasuryRequestReserve root={root} article={article} month={month} today={today()} open={open} onChanged={limit.retry} />
  </section>;
}

function BudgetAnalysis({ root, initial, open }: { root: string; initial: URLSearchParams; open: (id: number) => void }) {
  const [basis, setBasis] = useState<"bdr" | "bdds" | "limit">(() => {
    const value = initial.get("basis");
    return value === "bdds" || value === "limit" ? value : "bdr";
  });
  const quarterValue = initial.get("quarter") ?? "";
  const [period, setPeriod] = useState(/^20\d{2}-Q[1-4]$/.test(quarterValue) ? "quarter" : "month");
  const todayMonth = today().slice(0, 7);
  const monthValue = initial.get("month") ?? "";
  const [month, setMonth] = useState(/^20\d{2}-(0[1-9]|1[0-2])$/.test(monthValue) ? monthValue : todayMonth);
  const [quarter, setQuarter] = useState(/^20\d{2}-Q[1-4]$/.test(quarterValue) ? quarterValue
    : `${todayMonth.slice(0, 4)}-Q${Math.ceil(Number(todayMonth.slice(5)) / 3)}`);
  const [selected, setSelected] = useState("");
  const [versions, setVersions] = useState(false);
  const q = new URLSearchParams({ currency: "BYN", basis });
  if (period === "quarter") q.set("quarter", quarter);
  else {q.set("year", month.slice(0, 4)); q.set("month", String(Number(month.slice(5))));}
  const { current, retry } = useBookRead<Budget>(basis === "limit" ? null
    : `${root}/expense-budgets/${period === "quarter" ? "quarter-" : ""}analysis?${q}`);
  const report = current?.data;
  const cash = report?.cashflow;
  const rows = [...(report?.income?.rows ?? []), ...(report?.rows ?? [])];
  const keyOf = (row: BudgetRow) => row.code ?? `${row.article_id}:${row.article_title}`;
  const active = rows.find(row => keyOf(row) === selected);
  return <div className="space-y-3">
    <div className="flex flex-wrap items-end justify-between gap-2">
      <h2 className="text-lg font-bold">Бюджет</h2>
      <div className="flex flex-wrap items-end gap-2">
        <div role="group" aria-label="Вид бюджета" className="flex gap-1">
          {([["bdr", "БДР"], ["bdds", "БДДС"], ["limit", "Лимиты"]] as const).map(([id, label]) => <button key={id} type="button"
            className={`${control} ${basis === id ? "border-accent font-bold text-accent" : ""}`}
            aria-pressed={basis === id} onClick={() => {setBasis(id); setSelected(""); if (id === "limit") setPeriod("month");}}>{label}</button>)}
        </div>
        {basis !== "limit" && <label className="text-sm">Период <select aria-label="Период" className={control} value={period} onChange={event => {setPeriod(event.target.value); setSelected("");}}>
          <option value="month">Месяц</option><option value="quarter">Квартал</option>
        </select></label>}
        {period === "month" || basis === "limit" ? <label className="text-sm">Месяц <input type="month" className={control}
          value={month} onChange={event => {if (event.target.value) {setMonth(event.target.value); setSelected("");}}} /></label>
          : <label className="text-sm">Квартал <select aria-label="Квартал" className={control} value={quarter} onChange={event => {setQuarter(event.target.value); setSelected("");}}>
            {[1, 2, 3, 4].map(number => `${quarter.slice(0, 4)}-Q${number}`).map(value => <option key={value}>{value}</option>)}
          </select></label>}
      </div>
    </div>
    <details onToggle={event => { if (event.currentTarget.open) setVersions(true); }} className={card}>
      <summary className={action}>Версии и утверждение бюджета</summary>
      {versions && <ExpenseControl onEntry={open} initialBudget={{ basis, month }} onBudgetChanged={retry} />}
    </details>
    {basis === "limit" ? <ProcurementLimits root={root} month={month} open={open} /> : report ? <>
      <p className="text-sm text-muted">Факт на {dateLabel(cash?.actual_as_of ?? report.actual_as_of)} · {report.approval ? `Версия плана ${report.approval.budget_revision}` : "Утверждённый план отсутствует"} · BYN</p>
      <Metrics entries={[
        ["План", amount(report.totals.plan)], ["Факт", amount(report.totals.actual)],
        ["Отклонение", amount(report.totals.variance)], ["Прогноз", amount(report.totals.forecast)],
      ]} />
      {cash?.requires_reconciliation && <p role="status" className="rounded-lg border border-amber-400 p-3 text-sm">Часть денежных движений требует сверки.</p>}
      {cash && <div className="grid gap-3 md:grid-cols-2">
        <section className={card}><h3 className="font-semibold">Фактические движения</h3>
          <Sources rows={cash.actual_sources} open={open} /></section>
        <section className={card}><h3 className="font-semibold">Будущие движения и планы</h3>
          <Sources rows={cash.registered_future_sources} open={open} />
          {cash.approved_supplier_sources.map(row => <p key={row.plan_id} className="py-1 text-sm">
            {dateLabel(row.cash_on)} · {amount(row.cash_amount)} {row.cash_currency} · <SourceButton id={row.expense_source.entry_id} open={open} />
          </p>)}
        </section>
      </div>}
      {report.financial_result && <p className="text-sm font-semibold">Финансовый результат · план {amount(report.financial_result.plan)} · факт {amount(report.financial_result.actual)}</p>}
      {active && <SidePanel title={active.article_title} close={() => setSelected("")}>
        <p className="text-sm">Факт и зарегистрированные движения статьи</p>
        <Sources rows={[...(active.actual_sources ?? []), ...(active.registered_future_sources ?? [])]} open={open} />
      </SidePanel>}
      <section className={card} aria-label="Статьи бюджета">
        {rows.length === 0 && <p className="text-sm text-muted">Статей за выбранный период нет.</p>}
        <ul className="divide-y divide-line">{rows.map(row => <li key={keyOf(row)} className="py-2 text-sm">
          <button type="button" className={`text-left ${action}`} onClick={() => setSelected(keyOf(row))}>{row.article_title}</button>
          <p className="tabular-nums text-muted">План {amount(row.plan)} · Факт {amount(row.actual)} · Отклонение {amount(row.variance)}
            {row.variance_percent != null && ` (${amount(row.variance_percent)} %)`} · Прогноз {amount(row.forecast)}</p>
        </li>)}</ul>
      </section>
    </> : <ReadState status={current?.status} retry={retry} />}
  </div>;
}

function TreasuryWorkspace({ tab, query }: { tab: TreasuryTab; query: string }) {
  const org = useInstanceOrganization();
  const parameters = new URLSearchParams(query);
  const root = `/api/accounting/organizations/${org.id}`;
  const [entry, setEntry] = useState<number>();
  const sourceTrigger = useRef<HTMLElement | null>(null);
  const open = (id: number) => {
    sourceTrigger.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setEntry(id);
  };
  return <div className={entry ? "grid items-start gap-3 xl:grid-cols-[minmax(0,1fr)_minmax(17rem,0.67fr)]" : ""}>
    {entry && <aside className="min-w-0 xl:sticky xl:top-0 xl:col-start-2 xl:row-start-1">
      <EntryDetail id={entry} root={root} close={() => {
        setEntry(undefined);
        requestAnimationFrame(() => sourceTrigger.current?.focus());
      }} />
    </aside>}
    <div className="min-w-0 xl:col-start-1 xl:row-start-1">
      {tab === "aging" && <Debts root={root} initial={parameters} open={open} />}
      {tab === "calendar" && <PaymentCalendar org={org.id} initial={parameters} open={open} />}
      {tab === "budget" && <BudgetAnalysis root={root} initial={parameters} open={open} />}
    </div>
  </div>;
}

export const TreasuryPlanning = withInstanceOrganization(TreasuryWorkspace);
