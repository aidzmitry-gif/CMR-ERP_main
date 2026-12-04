"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { businessDate } from "@/lib/business-date";
import { kindTitle } from "@/lib/global-document-register";
import type { AccountMovement } from "./accounting-account-activity";
import { downloadTrialBalance, type ExportReport } from "./accounting-export";

type Status = "ready" | "blocked" | "closed";
type BlockingSource = {
  kind: string; id?: number; version?: number; source_key?: string; month?: string; number?: string; document_kind?: string;
};
export type QuarterVatReview = { side: "input" | "output"; month: string; review: "unregistered" | "incomplete"; quarter: string };
type Issue = {
  blocker?: string;
  automation_pending?: boolean;
  source_document?: BlockingSource;
  fx_quote_request?: { date: string; currencies: string[] };
};
type Readiness = Issue & {
  organization_id: number;
  quarter: string;
  status: Status;
  principal: string;
  basis_digest: string;
  blocking_month?: string;
  quarter_receipt_id?: number;
  historical_cutover?: { receipt_id: number; digest: string };
  months: (Issue & { month: string; status: Status; automatic_checks?: { checks: Record<string, string> } })[];
  shipment_cost_review?: {
    scheduled_time: string | null;
    pending_retry: { day: string; retry_after: string } | null;
    last_run: { day: string; completed_at: string } | null;
    quarter_coverage?: { registered_acts: number; matched_postings: number };
  };
};
type Receipt = {
  organization_id: number; quarter: string; receipt_id: number; digest: string;
  request_key: string; actor: string; active: boolean; created_at: string;
};
type CashMovement = Omit<AccountMovement, "dimensions"> & { dimensions?: { bank_statement?: string } };
type SavedSettlements = {
  totals_byn: { receivable: string; payable: string; unclassified?: string };
  osv_reconciliation?: { status: string };
  review_items?: { code: string; count: number }[];
  rows: {
    key: string; counterparty: string | null; document: string | null; document_number?: string | null;
    document_date?: string; balance_kind: string; closing_byn: string;
  }[];
};
type HistoricalActivity = { lines: number; inflow_cents: number; outflow_cents: number };
type HistoricalReport = Omit<ExportReport, "organization_id" | "trial_balance"> & {
  balance: { equity: string; difference: string };
  historical_pnl: { totals: { net_profit: number; net_sales: number; gross_profit: number; operating_profit: number } };
  historical_cashflow: { opening_cents: number; closing_cents: number; activities: Record<string, HistoricalActivity> };
  historical_vat: { signed_cents: Record<string, number>; purchase_events: number };
  historical_account_reconciliation: {
    month: string;
    accounts: { account: string; opening_cents: number; debit_cents: number; credit_cents: number; closing_cents: number }[];
  }[];
};
type Saved = {
  organization_id: number; quarter: string; receipt_id: number; digest: string;
  organization_name?: string | null;
  historical?: HistoricalReport;
  report: {
    from: string; to: string; status?: string; pending_documents?: number;
    trial_balance?: ExportReport["trial_balance"];
    pnl: { profit: string; income?: string; expenses?: string };
    balance: { equity: string; difference: string }; cashflow: { opening?: string; closing: string };
    pnl_movements?: { account: string; title: string; amount: string; side: "debit" | "credit"; category: "income" | "expense" }[];
    onec_sales?: { state: "confirmed"; source: string; number: string; entry_id: number; revenue: string; cost: string; gross_profit: string; original_number?: string }[];
    cash_movements?: CashMovement[];
    cash_opening_adjustment_movements?: CashMovement[];
    cash_valuation_movements?: CashMovement[];
  };
  trade_settlements?: SavedSettlements;
  late_cost_reviews?: Record<string, { entries: { entry_id: number; source_version: number; source: string }[] }>;
};
type HistoricalSaved = Pick<Saved, "organization_id" | "quarter" | "receipt_id" | "digest"> & { report: HistoricalReport };
type ReportKind = "pnl" | "balance" | "cashflow" | "trial" | "vat";
type Attempt = { request_key: string; expected_basis_digest: string; automatic_evidence: true; include_expense_plan_fact: true };
type PendingClose = { command: Attempt; principal: string };
type ActSource = {
  organization_id: number; entry_id: number; expense_id: number; source_version: number;
  document: {
    invoice_reference: string; supplier: string; amount: string; currency: string;
    expense_lines: { line_number: number; description: string; net_amount: string; input_vat: string }[];
  };
};
type OnecSource = {
  organization_id: number; source: string; number: string; day: string; document_kind: string;
  revenue: string; cost: string | null; state: "pending" | "confirmed";
  calculation_day?: string; ledger_line?: string; movement_lines?: number[]; zero_issue_line?: number | null;
  items?: { line: number; item_id: string; sku: string; state: "pending" | "confirmed" | "unconfirmed" | "shared_group";
    cost: string | null; movement_lines?: number[]; zero_issue_lines?: number[] }[];
};

const formatQuarter = /^[0-9]{4}-Q[1-4]$/;
const digestPattern = /^[a-f0-9]{64}$/;
const uuidPattern = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const labels = { ready: "К закрытию", blocked: "Требует внимания", closed: "Закрыт" };
const roman = ["I", "II", "III", "IV"];
const monthNames = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"];
const operationGroups = [
  ["Взаиморасчёты и валюта", ["settlements", "bank", "fx"]],
  ["Затраты и основные средства", ["stock", "depreciation"]],
  ["Расчёт себестоимости", ["costing"]],
  ["Финансовый результат", ["financial_result"]],
  ["Регламентированный учёт", ["documents", "tax", "trial_balance"]],
] as const;
const card = "rounded-xl border border-line bg-surface p-4";

class QuarterRequestError extends Error {
  constructor(readonly status: number, message: string) { super(message); }
}

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, { ...init, cache: "no-store" });
  const data = await response.json().catch(() => null);
  if (!response.ok) throw new QuarterRequestError(response.status, typeof data?.detail === "string" ? data.detail : "Не удалось получить данные квартала.");
  if (!data) throw new Error("ERP не вернула данные квартала.");
  return data as T;
}

function matchesScope(value: { organization_id: number; quarter: string }, org: string, quarter: string) {
  return value.organization_id === Number(org) && value.quarter === quarter;
}

function moveQuarter(quarter: string, change: number) {
  const q = Number(quarter.at(-1)) - 1 + change;
  return `${Number(quarter.slice(0, 4)) + Math.floor(q / 4)}-Q${(q + 4) % 4 + 1}`;
}

function monthLabel(month: string) { return monthNames[Number(month.slice(5, 7)) - 1] ?? month; }
function money(value: string) { return value.replace(".", ","); }

function fromCents(cents: number) {
  if (!Number.isSafeInteger(cents)) throw new Error("Сумма в сохранённом отчёте не подтверждена.");
  const magnitude = String(Math.abs(cents)).padStart(3, "0");
  return `${cents < 0 ? "-" : ""}${magnitude.slice(0, -2)}.${magnitude.slice(-2)}`;
}

function historicalReportView(saved: HistoricalSaved): Saved {
  const report = saved.report;
  if (report.status !== "closed_periods" || !Array.isArray(report.historical_account_reconciliation)
      || !report.historical_vat?.signed_cents) {
    throw new Error("В протоколе отсутствуют сохранённые отчёты 1С.");
  }
  return {
    ...saved, historical: report,
    report: {
      from: report.from, to: report.to, balance: report.balance,
      pnl: { profit: fromCents(report.historical_pnl.totals.net_profit) },
      cashflow: { opening: fromCents(report.historical_cashflow.opening_cents), closing: fromCents(report.historical_cashflow.closing_cents) },
    },
  };
}
function onecDocument(source?: string) {
  const prefix = "1c:sale-cost:";
  const document = source?.startsWith(prefix) ? source.slice(prefix.length) : "";
  return uuidPattern.test(document) ? document : null;
}
function OnecSourceDetails({ source }: { source: OnecSource }) {
  const hasSharedCost = source.items?.some(item => item.state === "shared_group");
  const showDocumentMovements = !source.items || source.items.some(item => item.cost === null);
  return <div className="space-y-1 break-words text-sm">
    <p>Дата {source.day.split("-").reverse().join(".")} · Выручка {money(source.revenue)} BYN</p>
    {source.cost === null ? <p>Ожидаются данные из 1С.</p> : <>
      <p>Подтверждённая себестоимость{source.items ? " реализации" : ""} <strong>{money(source.cost)} BYN</strong></p>
      <p>Расчёт за {monthLabel(source.calculation_day ?? source.day).toLowerCase()} · {source.ledger_line?.includes(",") ? "строки проводок" : "строка проводки"} 1С <span className={source.ledger_line && source.ledger_line.length <= 20 ? "whitespace-nowrap" : undefined}>№&nbsp;{source.ledger_line}</span></p>
      {showDocumentMovements && Boolean(source.movement_lines?.length) && <p>Строки регистра себестоимости № {source.movement_lines?.join(", ")}</p>}
      {source.zero_issue_line != null && <p>Складской расход с нулевой стоимостью · строка № {source.zero_issue_line}</p>}
    </>}
    {source.items && <div className="space-y-2 border-t border-line pt-2">
      {hasSharedCost && <p>1С рассчитала общую сумму для нескольких строк.</p>}
      <ul aria-label="Себестоимость по товарным строкам" className="space-y-2">
        {source.items.map(item => <li key={item.item_id}>
          <span className="font-medium">Строка {item.line} · {item.sku}</span>
          <p>{item.cost === null ? (
            item.state === "shared_group" ? "Себестоимость строки неизвестна"
              : item.state === "pending" ? "Ожидается расчёт" : "Себестоимость строки не подтверждена"
          ) : <strong>{money(item.cost)} BYN</strong>}</p>
          {!!item.movement_lines?.length && <p className="text-muted">{item.movement_lines.length === 1 ? "Строка" : "Строки"} расчёта № {item.movement_lines.join(", ")}</p>}
          {!!item.zero_issue_lines?.length && <p className="text-muted">{item.zero_issue_lines.length === 1 ? "Строка" : "Строки"} складского расхода № {item.zero_issue_lines.join(", ")}</p>}
        </li>)}
      </ul>
    </div>}
  </div>;
}
function pnlAccounts(movements: NonNullable<Saved["report"]["pnl_movements"]>) {
  const accounts = new Map<string, { label: string; cents: bigint }>();
  for (const line of movements) {
    if (!/^\d+\.\d{2}$/.test(line.amount)) continue;
    const key = `${line.category}:${line.account}`;
    const label = line.title === line.account ? line.account : `${line.account} · ${line.title}`;
    const bucket = accounts.get(key) ?? { label, cents: 0n };
    const normalSide = line.category === "income" ? "credit" : "debit";
    const amount = BigInt(line.amount.replace(".", ""));
    bucket.cents += line.side === normalSide ? amount : -amount;
    accounts.set(key, bucket);
  }
  return Array.from(accounts, ([key, row]) => {
    const magnitude = (row.cents < 0n ? -row.cents : row.cents).toString().padStart(3, "0");
    return { key, label: row.label,
      amount: `${row.cents < 0n ? "−" : ""}${magnitude.slice(0, -2)},${magnitude.slice(-2)} BYN` };
  });
}
function minskDate(date: string) {
  return new Intl.DateTimeFormat("ru-BY", { dateStyle: "short", timeStyle: "short", timeZone: "Europe/Minsk" }).format(new Date(date));
}

function reportDate(value: string) {
  return value.split("-").reverse().join(".");
}

function readPending(key: string, principal: string): PendingClose | null {
  try {
    const saved = JSON.parse(window.sessionStorage.getItem(key) ?? "null") as PendingClose | null;
    return saved?.principal === principal && uuidPattern.test(saved.command?.request_key)
      && digestPattern.test(saved.command?.expected_basis_digest) && saved.command.automatic_evidence === true
      && saved.command.include_expense_plan_fact === true ? saved : null;
  } catch { return null; }
}

function rememberPending(key: string, attempt: PendingClose | null) {
  try {
    if (attempt) window.sessionStorage.setItem(key, JSON.stringify(attempt));
    else window.sessionStorage.removeItem(key);
  } catch { /* Continue with the command in memory. */ }
}

function pendingKey(prefix: string, principal: string) { return `${prefix}/pending/${encodeURIComponent(principal)}`; }

function BlockerSource({ org, source }: { org: string; source: BlockingSource }) {
  const [details, setDetails] = useState("");
  const [onec, setOnec] = useState<OnecSource>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const base = `/api/accounting/organizations/${org}`;
  const shipment = source.kind === "physical_shipment" && source.source_key && uuidPattern.test(source.source_key);
  const act = source.kind === "additional_expense" && Number.isSafeInteger(source.id) && Number.isSafeInteger(source.version);
  const document = source.kind === "onec_sale_cost" && onecDocument(source.source_key);
  const sale = document && /^\d{4}-(0[1-9]|1[0-2])$/.test(source.month ?? "") && Number.isSafeInteger(source.version);
  if (!shipment && !act && !sale) return null;

  async function open() {
    setBusy(true);
    setError("");
    setOnec(undefined);
    try {
      if (shipment) {
        const result = await request<{ source_key: string; act_id: number; operation_date: string; cost_basis: { code?: string } }>(
          `${base}/shipments/${source.source_key}/source-valuation`,
        );
        if (result.source_key !== source.source_key) throw new Error("ERP вернула другую отгрузку.");
        setDetails(`Отгрузка № ${result.act_id} · ${result.operation_date}${result.cost_basis.code ? ` · ${result.cost_basis.code}` : ""}`);
      } else if (sale) {
        const result = await request<OnecSource & { month: string; version: number }>(
          `${base}/onec-sale-cost/${document}/source/${source.month}/${source.version}`,
        );
        if (result.organization_id !== Number(org) || result.source !== source.source_key
            || result.month !== source.month || result.version !== source.version) {
          throw new Error("ERP вернула другую реализацию 1С.");
        }
        setOnec(result);
      } else {
        const result = await request<{ organization_id: number; expense_id: number; version: number;
          document: ActSource["document"]; automation: { reason?: string } }>(
          `${base}/additional-expenses/${source.id}/source/${source.version}`,
        );
        if (result.organization_id !== Number(org) || result.expense_id !== source.id || result.version !== source.version) {
          throw new Error("ERP вернула другой акт.");
        }
        setDetails(`Акт ${result.document.invoice_reference} · редакция ${result.version} · ${result.document.amount} ${result.document.currency}${result.automation.reason ? ` · ${result.automation.reason}` : ""}`);
      }
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Не удалось открыть источник.");
    } finally {
      setBusy(false);
    }
  }

  return <div className="mt-2 space-y-2">
    <Button variant="secondary" className="max-w-full whitespace-normal" disabled={busy} onClick={() => void open()}>
      {sale ? `Открыть ${source.document_kind === "Исправление реализации" ? "исправление" : "реализацию"}${source.number ? ` № ${source.number}` : " 1С"}` : shipment ? "Посмотреть причину" : "Открыть акт"}
    </Button>
    {details && <p role="status" className="break-words text-sm">{details}</p>}
    {onec && <div role="status"><p className="font-medium">{onec.document_kind} 1С № {onec.number}</p><OnecSourceDetails source={onec} /></div>}
    {error && <p role="alert" className="text-sm">{error}</p>}
  </div>;
}

function SavedCashflow({ report }: { report: Saved["report"] }) {
  const groups = [
    { rows: report.cash_opening_adjustment_movements ?? [], label: "Ввод остатков" },
    { rows: report.cash_movements ?? [], label: "" },
    { rows: report.cash_valuation_movements ?? [], label: "Переоценка валюты" },
  ];
  const movements = groups.flatMap(({ rows, label }) => rows.map(row => ({
    ...row,
    label: label || (row.side === "debit" ? "Поступление" : "Выбытие"),
    dateLabel: row.date.split("-").reverse().join("."),
  })));
  return <div className={card}>
    <h3 className="font-semibold">Движение денежных средств</h3>
    {movements.length > 0 && <dl aria-label="Денежные движения" className="my-2 divide-y divide-line text-sm">
      {report.cashflow.opening && report.cashflow.opening !== "0.00" && <div className="flex justify-between gap-2 py-1">
        <dt>Деньги на начало</dt><dd className="whitespace-nowrap tabular-nums">{money(report.cashflow.opening)} BYN</dd>
      </div>}
      {movements.map(row => <div key={row.line_id} className="flex justify-between gap-2 py-1">
        <dt>{row.dateLabel} · {row.label}</dt>
        <dd className="whitespace-nowrap tabular-nums">{row.side === "credit" ? "−" : "+"}{money(row.amount)} BYN</dd>
      </div>)}
    </dl>}
    <p>Деньги на конец {money(report.cashflow.closing)} BYN</p>
    {movements.length > 0 && <details className="mt-3 border-t border-line pt-2 text-sm">
      <summary className="cursor-pointer font-medium">Документы и проводки</summary>
      <ul className="mt-1 divide-y divide-line">
        {movements.map(row => <li key={row.line_id} className="break-words py-1">
          <p>{row.dateLabel} · {row.label} · {row.side === "debit" ? "Дт" : "Кт"} {row.account} · {money(row.amount)} BYN</p>
          <p className="text-muted">Проводка № {row.entry_id} · строка № {row.line_id}</p>
          <p className="text-muted">{row.dimensions?.bank_statement ? `Банковская выписка · ${row.dimensions.bank_statement}` : row.source}</p>
        </li>)}
      </ul>
    </details>}
  </div>;
}

function SavedBalance({ balance, settlements }: { balance: Saved["report"]["balance"]; settlements?: SavedSettlements }) {
  const debts = settlements?.rows.filter(row => row.balance_kind === "receivable" || row.balance_kind === "payable") ?? [];
  const unclassified = settlements?.totals_byn.unclassified;
  const hasUnclassified = unclassified !== undefined && unclassified !== "0.00";
  const needsReview = hasUnclassified || settlements?.osv_reconciliation?.status === "mismatch" ||
    settlements?.review_items?.some(item => item.code === "incomplete_analytics" && item.count > 0);
  return <div className={card}>
    <h3 className="font-semibold">Баланс</h3>
    <p>Капитал {money(balance.equity)} BYN</p>
    <p>Расхождение {money(balance.difference)} BYN</p>
    {settlements && <dl aria-label="Долги на конец квартала" className="my-2 divide-y divide-line text-sm">
      <div className="flex justify-between gap-2 py-1">
        <dt>Долг покупателей</dt><dd className="whitespace-nowrap tabular-nums">{money(settlements.totals_byn.receivable)} BYN</dd>
      </div>
      <div className="flex justify-between gap-2 py-1">
        <dt>Долг поставщикам</dt><dd className="whitespace-nowrap tabular-nums">{money(settlements.totals_byn.payable)} BYN</dd>
      </div>
    </dl>}
    {needsReview && <p className="my-2 text-sm text-muted">Часть расчётов требует сверки.
      {hasUnclassified && <> Без классификации {money(unclassified)} BYN.</>}
    </p>}
    {debts.length > 0 && <details className="mt-3 border-t border-line pt-2 text-sm">
      <summary className="cursor-pointer font-medium">Документы расчётов</summary>
      <dl className="mt-1 divide-y divide-line">
        {debts.map(row => {
          const source = /^sales:document:([1-9][0-9]*)$/.exec(row.document ?? "");
          const label = row.document_number || (source ? `Документ продажи · ID ${source[1]}` : row.document);
          return <div key={row.key} className="flex justify-between gap-2 py-1">
            <dt className="min-w-0 break-words">{label}{row.document_date && <> от {reportDate(row.document_date)}</>}
              <span className="block text-muted">{row.balance_kind === "payable" ? "Поставщик" : "Покупатель"} · {row.counterparty}</span>
            </dt>
            <dd className="whitespace-nowrap tabular-nums">{money(row.closing_byn.replace(/^-/, ""))} BYN</dd>
          </div>;
        })}
      </dl>
    </details>}
  </div>;
}

function quantity(value?: string) {
  if (value === undefined) return "—";
  return value.replace(/(\.\d*?[1-9])0+$|\.0+$/, "$1").replace(".", ",");
}

function SavedTrialBalance({ rows }: { rows: ExportReport["trial_balance"] }) {
  const quantityFields = ["quantity_opening", "quantity_debit", "quantity_credit", "quantity_closing"] as const;
  const hasQuantities = rows.some(row => quantityFields.some(field => Number(row[field] ?? "0") !== 0));
  const dimensionLabels: Record<string, string> = { warehouse: "Склад", sku: "Номенклатура", lot: "Партия" };
  return <div className={card}>
    <h3 className="font-semibold">Оборотно-сальдовая ведомость</h3>
    {rows.length === 0 ? <p className="mt-2 text-sm text-muted">В сохранённом отчёте нет строк ОСВ.</p>
      : <div className="mt-2 overflow-x-auto"><table className="w-full text-right text-sm tabular-nums">
        <thead><tr>{["Счёт и аналитика", "На начало", "Дебет", "Кредит", "На конец",
          ...(hasQuantities ? ["Кол-во на начало", "Кол-во дебет", "Кол-во кредит", "Кол-во на конец"] : [])].map(label =>
          <th className={`whitespace-nowrap px-2 py-1 ${label === "Счёт и аналитика" ? "sticky left-0 z-20 bg-surface text-left" : ""}`} key={label} scope="col">{label}</th>)}</tr></thead>
        <tbody>{rows.map(row => {
          const dimensions = Object.entries(row.dimensions).map(([key, value]) =>
            `${dimensionLabels[key] ?? key} ${value}`,
          );
          return <tr key={`${row.account}/${row.currency}/${JSON.stringify(row.dimensions)}`} className="border-t border-line">
            <th className="sticky left-0 z-10 w-32 min-w-32 bg-surface px-2 py-1 text-left sm:w-64 sm:min-w-64" scope="row">
              <span className="break-words">{row.account} · {row.title}</span>
              <span className="block text-xs font-normal text-muted">{row.currency}</span>
              {dimensions.length > 0 && <span className="block break-words text-xs font-normal text-muted">{dimensions.join(" · ")}</span>}
            </th>
            {[row.opening, row.debit, row.credit, row.closing].map((amount, slot) =>
              <td className="whitespace-nowrap px-2 py-1" key={slot}>{money(amount)}</td>)
            }
            {hasQuantities && quantityFields.map(field =>
              <td className="whitespace-nowrap px-2 py-1" key={field}>{quantity(row[field])}</td>)
            }
          </tr>;
        })}</tbody>
      </table></div>}
  </div>;
}

function ReportAmounts({ rows }: { rows: readonly (readonly [string, number])[] }) {
  return <dl className="my-2 space-y-1 text-sm">{rows.map(([label, amount]) =>
    <div key={label} className="flex flex-wrap justify-between gap-x-3">
      <dt>{label}</dt><dd className="tabular-nums">{money(fromCents(amount))} BYN</dd>
    </div>)}</dl>;
}

type HistoricalSourceRow = {
  entry_id: number; line_id: number; date: string; direction: "Dr" | "Cr"; cents: number; posting_source: string;
  has_archived_document?: boolean;
};
type PostingLine = { id: number; account_code: string; account_title: string; side: string; amount: string };
type ArchivedDocument = Pick<Saved, "organization_id" | "receipt_id"> & {
  report_digest: string; line_id: number; kind: string; revision: number; source_sha256: string;
  number: string | null; date: string | null; amount: string | null; currency: string | null;
};
type HistoricalReportKind = "cashflow" | "vat";
const sourcePageSize = 25;

function reportSourcesPath(saved: Saved) {
  return `/api/accounting/organizations/${saved.organization_id}/quarters/${saved.quarter}/historical-onec-report/${saved.receipt_id}/sources`;
}

function ArchivedReportDocument({ saved, kind, line }: { saved: Saved; kind: HistoricalReportKind; line: number }) {
  const [document, setDocument] = useState<ArchivedDocument>();
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    void request<ArchivedDocument>(
      `${reportSourcesPath(saved)}/${kind}/${line}/document?digest=${saved.digest}`, { signal: controller.signal },
    ).then(result => {
      if (result.organization_id !== saved.organization_id || result.receipt_id !== saved.receipt_id
          || result.report_digest !== saved.digest || result.line_id !== line || !digestPattern.test(result.source_sha256)) {
        throw new Error("Архивная редакция не относится к этой строке отчёта.");
      }
      if (!controller.signal.aborted) setDocument(result);
    }).catch(cause => {
      if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : "Документ 1С недоступен.");
    });
    return () => controller.abort();
  }, [saved, kind, line]);
  if (error) return <p role="alert" className="text-sm">{error}</p>;
  if (!document) return <p role="status" className="text-sm text-muted">Открываем архивную редакцию…</p>;
  return <div className="mt-1 break-words border-l-2 border-line py-1 pl-2 text-sm">
    <p className="font-medium">{kindTitle(document.kind)}{document.number && ` № ${document.number}`}</p>
    <p className="text-muted">{document.date && `${reportDate(document.date.slice(0, 10))} · `}Редакция {document.revision}
      {document.amount && ` · ${money(document.amount)}${document.currency ? ` ${document.currency}` : ""}`}</p>
  </div>;
}

function HistoricalPosting({ org, row }: { org: number; row: HistoricalSourceRow }) {
  const [line, setLine] = useState<PostingLine>();
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    void request<{ id: number; source: string; lines: PostingLine[] }>(
      `/api/accounting/organizations/${org}/entries/${row.entry_id}`, { signal: controller.signal },
    ).then(posting => {
      const selected = posting.lines.find(item => item.id === row.line_id);
      if (posting.id !== row.entry_id || posting.source !== row.posting_source || !selected) {
        throw new Error("Проводка не совпадает со строкой сохранённого отчёта.");
      }
      if (!controller.signal.aborted) setLine(selected);
    }).catch(cause => {
      if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : "Проводка недоступна.");
    });
    return () => controller.abort();
  }, [org, row]);
  if (error) return <p role="alert" className="text-sm">{error}</p>;
  if (!line) return <p role="status" className="text-sm text-muted">Открываем проводку…</p>;
  return <p className="mt-1 break-words text-sm">Строка № {line.id} · {line.side === "debit" ? "Дт" : "Кт"} {line.account_code}
    {line.account_title && ` · ${line.account_title}`} · {money(line.amount)} BYN</p>;
}

function HistoricalSourcePage({ saved, kind, path, page, onPage }: {
  saved: Saved; kind: HistoricalReportKind; path: string; page: number; onPage: (page: number) => void;
}) {
  const [data, setData] = useState<{ rows: HistoricalSourceRow[]; total: number }>();
  const [error, setError] = useState("");
  const [selected, setSelected] = useState<{ line: number; detail: "posting" | "document" }>();
  useEffect(() => {
    const controller = new AbortController();
    void request<NonNullable<typeof data>>(`${path}&page=${page}&limit=${sourcePageSize}`, { signal: controller.signal })
      .then(result => { if (!controller.signal.aborted) setData(result); })
      .catch(cause => {
        if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : "Строки отчёта недоступны.");
      });
    return () => controller.abort();
  }, [path, page]);
  if (error) return <p role="alert" className="text-sm">{error}</p>;
  if (!data) return <p role="status" className="text-sm text-muted">Загружаем строки…</p>;
  if (!data.total) return <p className="text-sm text-muted">По этой сумме нет строк.</p>;
  return <>
    <ul className="my-2 divide-y divide-line">{data.rows.map(row => {
      const detail = selected?.line === row.line_id ? selected.detail : undefined;
      return <li key={row.line_id} className="py-2">
        <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 text-sm">
          <div className="flex flex-wrap gap-x-3">
            <button type="button" className="min-h-8 text-accent underline" aria-expanded={detail === "posting"}
              aria-label={`Проводка № ${row.entry_id}, строка № ${row.line_id}`}
              onClick={() => setSelected(detail === "posting" ? undefined : { line: row.line_id, detail: "posting" })}>
              Проводка № {row.entry_id}
            </button>
            {row.has_archived_document && <button type="button" className="min-h-8 text-accent underline" aria-expanded={detail === "document"}
              aria-label={`Документ 1С по строке № ${row.line_id}`}
              onClick={() => setSelected(detail === "document" ? undefined : { line: row.line_id, detail: "document" })}>
              Документ 1С
            </button>}
          </div>
          <span className="tabular-nums">{reportDate(row.date)} · {row.direction === "Dr" ? "Дт" : "Кт"} · {money(fromCents(row.cents))} BYN</span>
        </div>
        {detail === "posting" && <HistoricalPosting org={saved.organization_id} row={row} />}
        {detail === "document" && <ArchivedReportDocument saved={saved} kind={kind} line={row.line_id} />}
      </li>;
    })}</ul>
    {data.total > sourcePageSize && <nav className="flex flex-wrap items-center gap-2" aria-label="Страницы расшифровки">
      <Button variant="secondary" disabled={page === 1} onClick={() => onPage(page - 1)}>Назад</Button>
      <span className="text-sm">{page} из {Math.ceil(data.total / sourcePageSize)}</span>
      <Button variant="secondary" disabled={page * sourcePageSize >= data.total} onClick={() => onPage(page + 1)}>Дальше</Button>
    </nav>}
  </>;
}

function HistoricalSources({ saved, kind, group, title }: {
  saved: Saved; kind: HistoricalReportKind; group: string; title: string;
}) {
  const [page, setPage] = useState(1);
  const [open, setOpen] = useState(false);
  const url = reportSourcesPath(saved);
  const params = new URLSearchParams({ kind, digest: saved.digest, group });
  return <details onToggle={event => setOpen(event.currentTarget.open)} className="mb-2">
    <summary className="cursor-pointer py-1 text-sm text-accent" aria-label={`Проводки. ${title}`}>Проводки</summary>
    {open && <HistoricalSourcePage key={page} saved={saved} kind={kind} path={`${url}?${params}`} page={page} onPage={setPage} />}
  </details>;
}

function SavedQuarterReport({ saved, active, onClose }: { saved: Saved; active: boolean; onClose: () => void }) {
  const { pnl, balance } = saved.report;
  const historical = saved.historical;
  const reports: [ReportKind, string][] = [["pnl", "ОПиУ"], ["balance", "Баланс"], ["cashflow", "ДДС"]];
  if (historical) reports.push(["trial", "ОСВ"], ["vat", "НДС"]);
  else if (Array.isArray(saved.report.trial_balance)) reports.push(["trial", "ОСВ"]);
  const breakdown = useMemo(() => pnlAccounts(saved.report.pnl_movements ?? []), [saved.report.pnl_movements]);
  const sources = Object.values(saved.late_cost_reviews ?? {}).flatMap(review => review.entries)
    .filter(source => source.source.startsWith("procurement:additional-expense:"));
  const [source, setSource] = useState<ActSource>();
  const [onec, setOnec] = useState<OnecSource>();
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [reportKind, setReportKind] = useState<ReportKind>("pnl");
  const ordinaryTrial = reportKind === "trial" && !historical && Array.isArray(saved.report.trial_balance);
  const dialog = useRef<HTMLDialogElement | null>(null);
  const origin = useRef<HTMLButtonElement | null>(null);
  const sourceHeading = useRef<HTMLHeadingElement | null>(null);
  useEffect(() => {
    const current = dialog.current;
    if (!current || typeof current.showModal !== "function") return;
    current.showModal();
    return () => { if (current.open) current.close(); };
  }, []);
  useEffect(() => { if (source || onec) sourceHeading.current?.focus(); }, [source, onec]);

  async function downloadHistoricalTrial() {
    if (pending) return;
    setPending(true);
    setError("");
    try {
      const base = `/api/accounting/organizations/${saved.organization_id}/quarters/${saved.quarter}`;
      const archive = await request<Pick<HistoricalSaved, "receipt_id" | "organization_id" | "quarter" | "digest"> & {
        report: Omit<ExportReport, "organization_id">;
      }>(`${base}/historical-onec-report/${saved.receipt_id}?view=trial`);
      if (!matchesScope(archive, String(saved.organization_id), saved.quarter) || archive.receipt_id !== saved.receipt_id
          || archive.digest !== saved.digest || archive.report.from !== saved.report.from || archive.report.to !== saved.report.to
          || archive.report.status !== "closed_periods" || !Array.isArray(archive.report.trial_balance)) {
        throw new Error("ERP вернула ведомость по другому протоколу.");
      }
      downloadTrialBalance({ ...archive.report, organization_id: saved.organization_id });
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Не удалось скачать ОСВ.");
    } finally { setPending(false); }
  }

  function downloadSavedTrial() {
    const { trial_balance: rows, status, pending_documents: pendingDocuments } = saved.report;
    if (!Array.isArray(rows) || typeof status !== "string" || typeof pendingDocuments !== "number"
        || !Number.isSafeInteger(pendingDocuments) || pendingDocuments < 0) return;
    downloadTrialBalance({
      organization_id: saved.organization_id,
      from: saved.report.from,
      to: saved.report.to,
      status,
      pending_documents: pendingDocuments,
      trial_balance: rows,
    });
  }

  async function openOnec(row: NonNullable<Saved["report"]["onec_sales"]>[number], trigger: HTMLButtonElement) {
    const document = onecDocument(row.source);
    if (!document) return;
    setPending(true);
    setError("");
    setSource(undefined);
    setOnec(undefined);
    origin.current = trigger;
    try {
      const base = `/api/accounting/organizations/${saved.organization_id}/quarters/${saved.quarter}`;
      const result = await request<OnecSource & Pick<Saved, "quarter" | "receipt_id" | "digest"> & { entry_id: number }>(
        `${base}/financial-closing-history/${saved.receipt_id}/report/onec-sale-cost/${document}/${row.entry_id}?digest=${encodeURIComponent(saved.digest)}`,
      );
      if (!matchesScope(result, String(saved.organization_id), saved.quarter) || result.receipt_id !== saved.receipt_id
          || result.digest !== saved.digest || result.source !== row.source || result.entry_id !== row.entry_id
          || result.state !== "confirmed" || result.cost !== row.cost) {
        throw new Error("Основание 1С не совпадает с сохранённым отчётом.");
      }
      setOnec(result);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Основание 1С недоступно.");
    } finally {
      setPending(false);
    }
  }

  async function openSource(entry: (typeof sources)[number], trigger: HTMLButtonElement) {
    setPending(true);
    setError("");
    setOnec(undefined);
    origin.current = trigger;
    try {
      const document = await request<ActSource>(
        `/api/accounting/organizations/${saved.organization_id}/entries/${entry.entry_id}/additional-expense-source`,
      );
      if (document.organization_id !== saved.organization_id || document.entry_id !== entry.entry_id
          || document.source_version !== entry.source_version || `procurement:additional-expense:${document.expense_id}` !== entry.source) {
        throw new Error("Первичный документ не совпадает с сохранённым отчётом.");
      }
      setSource(document);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Акт недоступен.");
    } finally {
      setPending(false);
    }
  }

  return <dialog ref={dialog} aria-labelledby="quarter-saved-report" aria-modal="true" onCancel={event => { event.preventDefault(); onClose(); }}
    style={{ position: "fixed", inset: "50% auto auto 50%", transform: "translate(-50%, -50%)", margin: 0 }}
    className={`max-h-[min(85dvh,44rem)] w-[calc(100%_-_1.5rem)] ${ordinaryTrial ? "max-w-6xl" : "max-w-xl"} overflow-auto rounded-xl border border-line bg-surface p-4 text-ink shadow-xl backdrop:bg-black/45 sm:p-6`}>
    <h2 id="quarter-saved-report" className="text-xl font-semibold">Сохранённые отчёты</h2>
    <p className="mt-1 text-sm text-muted">Протокол № {saved.receipt_id}{historical ? " · Сверено с 1С" : active ? "" : " · Исторический"}</p>
    <p className="mt-1 flex flex-wrap gap-x-2 text-sm text-muted">
      <span>{reportDate(saved.report.from)}–{reportDate(saved.report.to)}</span>
      <span className="min-w-0 break-words">{saved.organization_name || `Юрлицо № ${saved.organization_id}`}</span>
    </p>
    <nav className="my-3 flex flex-wrap gap-2" aria-label="Виды отчётов">
      {reports.map(([id, name]) =>
        <Button key={id} variant={reportKind === id ? "primary" : "secondary"} aria-pressed={reportKind === id} onClick={() => setReportKind(id)}>{name}</Button>)}
    </nav>
    <div className="my-3">
      {reportKind === "pnl" && <div className={card}><h3 className="font-semibold">Отчёт о прибылях и убытках</h3><p>Прибыль <strong>{money(pnl.profit)} BYN</strong></p>
        {historical && <ReportAmounts rows={[
          ["Выручка без НДС", historical.historical_pnl.totals.net_sales],
          ["Валовая прибыль", historical.historical_pnl.totals.gross_profit],
          ["Прибыль от текущей деятельности", historical.historical_pnl.totals.operating_profit],
        ]} />}
        {pnl.income !== undefined && <p>Доходы {money(pnl.income)} BYN</p>}
        {pnl.expenses !== undefined && <p>Расходы {money(pnl.expenses)} BYN</p>}
        {(breakdown.length > 0 || Boolean(saved.report.onec_sales?.length)) && <details className="mt-3 border-t border-line pt-2 text-sm">
          <summary className="cursor-pointer font-medium">Как рассчитаны суммы</summary>
          <dl className="mt-2 space-y-1">{breakdown.map(row =>
            <div key={row.key} className="flex flex-wrap justify-between gap-x-3">
              <dt>{row.label}</dt><dd className="tabular-nums">{row.amount}</dd>
            </div>)}
            {saved.report.onec_sales?.map(sale =>
              <div key={sale.source} className="mt-2 border-t border-line pt-2">
                <dt className="font-medium">{sale.original_number
                  ? `Исправление 1С № ${sale.number} к реализации № ${sale.original_number}`
                  : `Реализация 1С № ${sale.number}`}</dt>
                <dd className="tabular-nums">Выручка {money(sale.revenue)} BYN · Себестоимость {money(sale.cost)} BYN · Валовая прибыль {money(sale.gross_profit)} BYN</dd>
                {onecDocument(sale.source) && <dd className="mt-1"><Button variant="secondary" disabled={pending}
                  aria-label={`Открыть основание · ${sale.original_number ? "Исправление" : "Реализация"} 1С № ${sale.number}`}
                  onClick={event => void openOnec(sale, event.currentTarget)}>Открыть основание</Button></dd>}
              </div>,
            )}</dl>
        </details>}</div>}
      {reportKind === "balance" && <SavedBalance balance={balance} settlements={saved.trade_settlements} />}
      {reportKind === "cashflow" && <><SavedCashflow report={saved.report} />
        {historical && <div className={`${card} mt-2`}>
          <ReportAmounts rows={[["Деньги на начало", historical.historical_cashflow.opening_cents]]} />
          {([["operating", "Текущая деятельность"], ["investing", "Инвестиционная деятельность"],
            ["financing", "Финансовая деятельность"], ["exchange_rate_effect", "Влияние курсов"]] as const).map(([key, title]) => {
            const movement = historical.historical_cashflow.activities[key];
            return movement && <section key={key} className="border-t border-line pt-2">
              <h4 className="text-sm font-semibold">{title}</h4>
              <ReportAmounts rows={[["Поступления", movement.inflow_cents], ["Выбытия", movement.outflow_cents]]} />
              {movement.lines > 0 && <HistoricalSources saved={saved} kind="cashflow" group={key} title={title} />}
            </section>;
          })}
        </div>}
      </>}
      {reportKind === "trial" && historical && <div className={card}>
        <h3 className="font-semibold">Оборотно-сальдовая ведомость</h3>
        {historical.historical_account_reconciliation.map(period => <details key={period.month} className="my-2 border-b border-line pb-2">
          <summary className="cursor-pointer font-medium">{monthLabel(period.month)}</summary>
          <div className="mt-2 overflow-x-auto"><table className="w-full text-right text-sm tabular-nums">
            <thead><tr>{["Счёт", "На начало", "Дебет", "Кредит", "На конец"].map(label =>
              <th className="whitespace-nowrap px-2 py-1" key={label} scope="col">{label}</th>)}</tr></thead>
            <tbody>{period.accounts.map(account => <tr key={account.account} className="border-t border-line">
              <th className="px-2 py-1" scope="row">{account.account}</th>
              {[account.opening_cents, account.debit_cents, account.credit_cents, account.closing_cents].map((amount, slot) =>
                <td className="whitespace-nowrap px-2 py-1" key={slot}>{money(fromCents(amount))}</td>)}
            </tr>)}</tbody>
          </table></div>
        </details>)}
        <Button variant="secondary" disabled={pending} onClick={() => void downloadHistoricalTrial()}>Скачать ОСВ с аналитикой</Button>
      </div>}
      {reportKind === "trial" && !historical && Array.isArray(saved.report.trial_balance) && <>
        <SavedTrialBalance rows={saved.report.trial_balance} />
        {typeof saved.report.status === "string" && typeof saved.report.pending_documents === "number"
          && Number.isSafeInteger(saved.report.pending_documents) && saved.report.pending_documents >= 0
          && <Button variant="secondary" onClick={downloadSavedTrial}>Скачать ОСВ с аналитикой</Button>}
      </>}
      {reportKind === "vat" && historical && <div className={card}>
        <h3 className="font-semibold">Регистр НДС</h3>
        {([
          ["input_accrual", "Входящий НДС"], ["input_distribution", "Распределённый входящий НДС"],
          ["output_accrual", "Начисленный НДС"], ["output_return", "НДС по возвратам"],
        ] as const).map(([key, label]) => {
          const amount = historical.historical_vat.signed_cents[key];
          return amount === undefined ? null : <div key={key}>
            <ReportAmounts rows={[[label, amount]]} />
            <HistoricalSources saved={saved} kind="vat" group={key} title={label} />
          </div>;
        })}
        <p className="text-sm">Записей в книге покупок: {historical.historical_vat.purchase_events}</p>
      </div>}
    </div>
    {error && <p role="alert">{error}</p>}
    {onec && <section className={card}>
      <h4 ref={sourceHeading} tabIndex={-1} className="font-semibold">{onec.document_kind} 1С № {onec.number}</h4>
      <OnecSourceDetails source={onec} />
      <Button className="mt-2" variant="secondary" onClick={() => { setOnec(undefined); origin.current?.focus(); }}>Вернуться к отчёту</Button>
    </section>}
    {sources.length > 0 && <div className="space-y-2"><h3 className="font-semibold">Акты, учтённые в отчёте</h3>
      {sources.map(entry => <Button key={entry.entry_id} variant="secondary" disabled={pending}
        className="max-w-full whitespace-normal" onClick={event => void openSource(entry, event.currentTarget)}>
        Открыть акт № {entry.source.split(":").at(-1)} · редакция {entry.source_version}
      </Button>)}
      {source && <section className={card}>
        <h4 ref={sourceHeading} tabIndex={-1} className="font-semibold">Акт {source.document.invoice_reference} · редакция {source.source_version}</h4>
        <p className="text-sm text-muted">{source.document.supplier} · {source.document.amount} {source.document.currency}</p>
        <ul className="my-2 text-sm">{source.document.expense_lines?.map(row =>
          <li key={row.line_number}>{row.description} · {row.net_amount} {source.document.currency} · НДС {row.input_vat}</li>)}</ul>
        <Button variant="secondary" onClick={() => { setSource(undefined); origin.current?.focus(); }}>Вернуться к отчёту</Button>
      </section>}
    </div>}
    <Button className="mt-3" variant="secondary" onClick={onClose}>Вернуться к кварталу</Button>
  </dialog>;
}

function QuarterWorkspace({ org, quarter, onBusyChange, onVatReview }: {
  org: string; quarter: string; onBusyChange: (busy: boolean) => void; onVatReview?: (review: QuarterVatReview) => void;
}) {
  const prefix = `/api/accounting/organizations/${org}/quarters/${quarter}`;
  const [readiness, setReadiness] = useState<Readiness>();
  const [receipts, setReceipts] = useState<Receipt[]>([]);
  const [saved, setSaved] = useState<Saved>();
  const [month, setMonth] = useState("");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [uncertain, setUncertain] = useState(false);
  const [error, setError] = useState("");
  const [historyError, setHistoryError] = useState("");
  const lock = useRef(false);
  const attempt = useRef<PendingClose | null>(null);
  const refreshScope = useRef<{ signal: AbortSignal; pending?: Promise<void> } | null>(null);
  const refresh = useCallback(async (initial = false) => {
    const scope = refreshScope.current;
    if (!scope || scope.signal.aborted) return;
    if (scope.pending) return scope.pending;
    const { signal } = scope;
    scope.pending = (async () => {
      if (!initial) setLoading(true);
      try {
        async function readReadiness() {
          const current = await request<Readiness>(`${prefix}/financial-closing-readiness?automatic_evidence=true&include_cost_review=true`, { signal });
          if (!matchesScope(current, org, quarter) || !digestPattern.test(current.basis_digest) || !current.principal) throw new Error("ERP вернула готовность другого квартала.");
          const cutover = current.historical_cutover;
          if (cutover && (current.status !== "closed" || current.quarter_receipt_id !== undefined
              || !Number.isSafeInteger(cutover.receipt_id) || cutover.receipt_id < 1 || !digestPattern.test(cutover.digest))) {
            throw new Error("ERP вернула несогласованный протокол переноса.");
          }
          return current;
        }

        let current = await readReadiness();
        const requested = new Set<string>();
        while (!signal.aborted && current.status === "blocked" && requested.size < current.months.length) {
          const quote = current.months.find(row => row.status === "blocked")?.fx_quote_request;
          if (!quote) break;
          const key = JSON.stringify([quote.date, [...quote.currencies].sort()]);
          if (requested.has(key)) break;
          requested.add(key);
          try {
            const queued = await request<Pick<Readiness, "organization_id" | "quarter">>(
              `${prefix}/financial-closing-fx-requests`, { method: "POST", signal },
            );
            if (signal.aborted) return;
            if (!matchesScope(queued, org, quarter)) throw new Error("ERP подтвердила запрос курса для другого квартала.");
            current = await readReadiness();
          } catch (cause) {
            if (!signal.aborted) setError(cause instanceof Error ? cause.message : "Не удалось запросить курс. Обновите готовность.");
            break;
          }
        }
        if (signal.aborted) return;
        setReadiness(current);
        setMonth(previous => current.months.some(row => row.month === previous)
          ? previous : current.blocking_month ?? current.months.find(row => row.status === "blocked")?.month ?? current.months[0]?.month ?? "");
      } catch (cause) {
        if (signal.aborted) return;
        setReadiness(undefined);
        setError(cause instanceof Error ? cause.message : "Не удалось проверить квартал.");
      } finally {
        if (!signal.aborted) setLoading(false);
      }
    })().finally(() => { scope.pending = undefined; });
    return scope.pending;
  }, [org, quarter, prefix]);

  useEffect(() => {
    if (!readiness?.principal || lock.current || attempt.current) return;
    attempt.current = readPending(pendingKey(prefix, readiness.principal), readiness.principal);
    if (attempt.current) setUncertain(true);
  }, [prefix, readiness?.principal]);

  useEffect(() => {
    const controller = new AbortController();
    refreshScope.current = { signal: controller.signal };
    void Promise.resolve().then(() => { if (!controller.signal.aborted) return refresh(true); });
    void request<{ organization_id: number; quarter: string; receipts: Receipt[] }>(
      `${prefix}/financial-closing-history`, { signal: controller.signal },
    ).then(history => {
      if (!controller.signal.aborted && matchesScope(history, org, quarter)) {
        setReceipts(old => [...old, ...history.receipts.filter(row => !old.some(item => item.receipt_id === row.receipt_id))]);
      }
    }).catch(cause => {
      if (!controller.signal.aborted) setHistoryError(cause instanceof Error ? cause.message : "Архив закрытия недоступен.");
    });
    return () => {
      controller.abort();
      refreshScope.current = null;
    };
  }, [org, quarter, prefix, refresh]);

  const retryAfter = readiness?.shipment_cost_review?.pending_retry?.retry_after;
  const waiting = !!(readiness?.automation_pending || readiness?.months.some(row => row.automation_pending));
  useEffect(() => {
    if ((!retryAfter && !waiting) || readiness?.status !== "blocked" || busy || uncertain) return;
    const wait = waiting || !retryAfter ? 10_000 : Math.min(60_000, Math.max(10_000, new Date(retryAfter).getTime() - Date.now()));
    const id = window.setInterval(() => { if (!document.hidden) void refresh(); }, wait);
    return () => { window.clearInterval(id); };
  }, [busy, readiness?.status, refresh, retryAfter, uncertain, waiting]);

  async function closeQuarter() {
    if (lock.current || (!attempt.current && (loading || readiness?.status !== "ready"))) return;
    lock.current = true;
    onBusyChange(true);
    setBusy(true);
    setError("");
    try {
      const recovering = !!attempt.current;
      if (!attempt.current && readiness) {
        attempt.current = { principal: readiness.principal, command: {
          request_key: crypto.randomUUID(), expected_basis_digest: readiness.basis_digest,
          automatic_evidence: true, include_expense_plan_fact: true,
        } };
        rememberPending(pendingKey(prefix, readiness.principal), attempt.current);
      }
      if (!attempt.current) return;
      const { command, principal } = attempt.current;
      const check = (receipt: Receipt) => {
        if (!matchesScope(receipt, org, quarter) || receipt.actor !== principal || receipt.request_key !== command.request_key
          || !Number.isSafeInteger(receipt.receipt_id) || receipt.receipt_id < 1 || !digestPattern.test(receipt.digest) || typeof receipt.active !== "boolean") {
          throw new Error("Не удалось сверить квитанцию закрытия.");
        }
        return receipt;
      };
      const recover = () => request<Receipt>(`${prefix}/financial-closing-status/${command.request_key}`).then(check);
      const post = () => request<Receipt>(`${prefix}/financial-closing-confirm`, {
        method: "POST", body: JSON.stringify(command),
        headers: { "Content-Type": "application/json", "X-Expected-Principal": principal },
      }).then(check);
      let receipt: Receipt;
      let replayed = false;
      try {
        try {
          if (recovering) {
            receipt = await recover().catch((cause: unknown) => {
              if (cause instanceof QuarterRequestError && cause.status === 404 && readiness?.principal === principal) {
                replayed = true;
                return post();
              }
              throw cause;
            });
          } else receipt = await post();
        } catch (cause) {
          const reviewChanged = replayed && cause instanceof QuarterRequestError
            && [400, 409, 422].includes(cause.status) && /^(Основание изменилось|Квартал уже закрыт или есть препятствия)\./.test(cause.message);
          if (cause instanceof QuarterRequestError
              && (reviewChanged || (!recovering && [400, 401, 403, 404, 409, 422].includes(cause.status)))) {
            attempt.current = null;
            rememberPending(pendingKey(prefix, principal), null);
            setUncertain(false);
            setError(cause.message);
            await refreshScope.current?.pending;
            await refresh();
            return;
          }
          receipt = await recover();
        }
      } catch {
        setUncertain(true);
        setError("Результат закрытия пока не подтверждён. Проверьте исходную команду.");
        return;
      }
      attempt.current = null;
      rememberPending(pendingKey(prefix, principal), null);
      setUncertain(false);
      setReceipts(rows => [receipt, ...rows.filter(row => row.receipt_id !== receipt.receipt_id)
        .map(row => receipt.active ? { ...row, active: false } : row)]);
      await refreshScope.current?.pending;
      await refresh();
    } finally {
      lock.current = false;
      setBusy(false);
      onBusyChange(false);
    }
  }

  async function openReport(id: number, cutover?: NonNullable<Readiness["historical_cutover"]>) {
    if (lock.current) return;
    lock.current = true;
    onBusyChange(true);
    setBusy(true);
    setError("");
    try {
      if (cutover) {
        const archive = await request<HistoricalSaved>(`${prefix}/historical-onec-report/${id}?view=summary`);
        if (!matchesScope(archive, org, quarter) || archive.receipt_id !== id || archive.digest !== cutover.digest) {
          throw new Error("ERP вернула другой сохранённый отчёт.");
        }
        setSaved(historicalReportView(archive));
      } else {
        const archive = await request<Saved>(`${prefix}/financial-closing-history/${id}/report`);
        const receipt = receipts.find(row => row.receipt_id === id);
        if (!matchesScope(archive, org, quarter) || archive.receipt_id !== id || !digestPattern.test(archive.digest)
            || (receipt && archive.digest !== receipt.digest)) throw new Error("ERP вернула другой сохранённый отчёт.");
        setSaved(archive);
      }
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Сохранённый отчёт недоступен.");
    } finally {
      lock.current = false;
      setBusy(false);
      onBusyChange(false);
    }
  }

  const selected = readiness?.months.find(row => row.month === month);
  const checks = selected?.automatic_checks?.checks;
  const issues = readiness?.months.filter(row => row.status === "blocked") ?? [];
  const blocker = readiness?.blocker ?? issues[0]?.blocker;
  const blockingSource = readiness?.source_document ?? issues[0]?.source_document;
  const vatKind = /^(input|output)_vat_(register|evidence)$/.exec(blockingSource?.kind ?? "");
  const vatMonth = blockingSource?.month;
  const historicalReceipts = receipts.filter(row => row.receipt_id !== readiness?.quarter_receipt_id);
  const cutover = readiness?.historical_cutover;
  const activeId = cutover?.receipt_id ?? readiness?.quarter_receipt_id;
  const review = readiness?.shipment_cost_review;
  const hasCostSummary = !!(checks?.costing || review?.pending_retry || review?.last_run || review?.scheduled_time
    || review?.quarter_coverage?.registered_acts);
  return <div className="space-y-3">
    {error && <p className={card} role="alert">{error}</p>}
    {loading && <p role="status">Проверяем готовность квартала…</p>}
    {!loading && !readiness && (uncertain
      ? <Button disabled={busy} onClick={() => void closeQuarter()}>Проверить результат закрытия</Button>
      : <Button variant="secondary" onClick={() => { setError(""); void refresh(); }}>Обновить готовность</Button>)}
    {readiness && <>
      <section className={`${card} flex flex-wrap items-center justify-between gap-3 border-l-4 ${blocker ? "border-l-amber-500" : "border-l-emerald-500"}`}>
        <div className="min-w-0">
          <h3 className="text-lg font-semibold">{readiness.status === "closed" ? "Квартал закрыт" : readiness.status === "ready" ? "Квартал готов к закрытию" : "Есть препятствие для закрытия"}</h3>
          {blocker && <p className="mt-1">{blocker}</p>}
          {blockingSource && <BlockerSource key={JSON.stringify(blockingSource)} org={org} source={blockingSource} />}
          {vatKind && vatMonth && onVatReview && readiness.months.some(row => row.month === vatMonth) &&
            <Button className="mt-2" variant="secondary" onClick={() => onVatReview({
              side: vatKind[1] === "input" ? "input" : "output", month: vatMonth, quarter,
              review: vatKind[2] === "register" ? "unregistered" : "incomplete",
            })}>Открыть строку НДС</Button>}
          {readiness.status === "ready" && <p className="mt-1 text-sm text-muted">ERP закроет месяцы по порядку и сохранит отчёты.</p>}
        </div>
        {uncertain && !cutover
          ? <Button disabled={busy} onClick={() => void closeQuarter()}>Проверить результат закрытия</Button>
          : activeId ? <Button disabled={busy} onClick={() => void openReport(activeId, cutover)}>Открыть сохранённые отчёты</Button>
            : readiness.status === "ready" ? <Button disabled={busy || loading} onClick={() => void closeQuarter()}>{busy ? "Закрываем квартал…" : "Закрыть квартал"}</Button>
              : <Button variant="secondary" disabled={loading || busy} onClick={() => { setError(""); void refresh(); }}>Обновить готовность</Button>}
      </section>
      <div className="grid gap-3 lg:grid-cols-[3fr_2fr]">
        <section className={card}><h3 className="mb-2 font-semibold">Месяцы квартала</h3>
          <div className="grid grid-cols-3 gap-1 sm:gap-2">{readiness.months.map(row =>
            <button key={row.month} type="button" aria-pressed={month === row.month}
              className={`min-w-0 rounded-lg border p-1.5 text-left text-sm sm:p-3 ${month === row.month ? "border-accent text-accent" : "border-line"}`}
              onClick={() => setMonth(row.month)}>{monthLabel(row.month)}<span className="block text-xs text-muted">{labels[row.status]}</span></button>)}</div>
        </section>
        <dl className={`${card} grid grid-cols-2 items-center gap-2`}><div><dt className="text-sm text-muted">Закрыто месяцев</dt>
          <dd className="font-semibold">{readiness.months.filter(row => row.status === "closed").length} из {readiness.months.length}</dd></div>
          <div><dt className="text-sm text-muted">Протокол</dt><dd className="font-semibold">{activeId ? `№ ${activeId}` : "—"}</dd></div></dl>
      </div>
      {saved && <SavedQuarterReport key={saved.digest} saved={saved}
        active={saved.receipt_id === activeId && Boolean(saved.historical) === Boolean(cutover)} onClose={() => setSaved(undefined)} />}
      <div className={`grid gap-3 ${hasCostSummary ? "lg:grid-cols-[3fr_2fr]" : ""}`}>
        <section className={card}><h3 className="text-lg font-semibold">Операции закрытия · {monthLabel(month)}</h3>
          {selected?.blocker && <p className="mt-2 text-sm">{selected.blocker}</p>}
          {checks ? operationGroups.map(([name, keys]) => <details className="border-b border-line py-2" key={name}>
            <summary className="cursor-pointer font-medium">{name}</summary>
            <ul className="space-y-1 p-2 text-sm">{keys.map(key => checks[key] && <li key={key} className="break-words">{checks[key]}</li>)}</ul>
          </details>) : selected?.status === "closed" && <p className="mt-2">Месяц закрыт. Результаты доступны в протоколе квартала.</p>}
        </section>
        {hasCostSummary && <section className={card}><h3 className="text-lg font-semibold">Сверка и себестоимость</h3>
          {review?.pending_retry && <p className="mt-2">Запланирован автоматический повтор с {minskDate(review.pending_retry.retry_after)} по Минску.</p>}
          {review?.last_run && <p className="mt-2">Последняя сверка завершена {minskDate(review.last_run.completed_at)} по Минску.</p>}
          {review?.quarter_coverage && review.quarter_coverage.registered_acts > 0 &&
            <p className="mt-2">Проводок по отгрузкам за квартал {review.quarter_coverage.matched_postings} из {review.quarter_coverage.registered_acts}.</p>}
          {checks?.costing && <p className="mt-2 text-sm">{checks.costing}</p>}
          {review?.scheduled_time && <p className="mt-2 text-sm text-muted">Плановая сверка в {review.scheduled_time} по Минску.</p>}
        </section>}
      </div>
      {historicalReceipts.length > 0 && <section className={card}><h3 className="mb-2 font-semibold">Предыдущие протоколы</h3>
        {historicalReceipts.map(row => <Button key={row.receipt_id} variant="secondary" disabled={busy} onClick={() => void openReport(row.receipt_id)}>
          Открыть протокол № {row.receipt_id}
        </Button>)}</section>}
      {historyError && <p role="status" className="text-sm text-muted">{historyError}</p>}
    </>}
  </div>;
}

export function AccountingQuarterClosing({ org, initialQuarter, onMonth, onBusyChange, onVatReview }: {
  org: string; initialQuarter?: string; onMonth: () => void; onBusyChange: (busy: boolean) => void;
  onVatReview?: (review: QuarterVatReview) => void;
}) {
  const today = businessDate();
  const [quarter, setQuarter] = useState(initialQuarter && formatQuarter.test(initialQuarter)
    ? initialQuarter : `${today.slice(0, 4)}-Q${Math.ceil(Number(today.slice(5, 7)) / 3)}`);
  const [busy, setBusy] = useState(false);
  return <section className="min-w-0 space-y-4" aria-label="Закрытие квартала">
    <header className="flex flex-wrap items-start justify-between gap-3">
      <h2 className="text-2xl font-bold">Закрытие {roman[Number(quarter.at(-1)) - 1]} квартала {quarter.slice(0, 4)}</h2>
      <div className="flex flex-wrap gap-1" aria-label="Период закрытия">
        <Button variant="secondary" disabled={busy} onClick={onMonth}>Месяц</Button><Button aria-current="page">Квартал</Button>
      </div>
    </header>
    <div className="flex gap-2">
      <Button variant="secondary" disabled={busy} onClick={() => setQuarter(moveQuarter(quarter, -1))} aria-label="Предыдущий квартал">←</Button>
      <span className="self-center text-sm text-muted">{quarter}</span>
      <Button variant="secondary" disabled={busy} onClick={() => setQuarter(moveQuarter(quarter, 1))} aria-label="Следующий квартал">→</Button>
    </div>
    <QuarterWorkspace key={`${org}:${quarter}`} org={org} quarter={quarter}
      onBusyChange={value => { setBusy(value); onBusyChange(value); }} onVatReview={onVatReview} />
  </section>;
}
