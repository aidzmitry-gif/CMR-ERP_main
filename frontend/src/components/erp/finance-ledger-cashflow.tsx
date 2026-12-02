"use client";

import { useInstanceOrganization,withInstanceOrganization } from "@/components/instance-organization-gate";

import { businessDate } from "@/lib/business-date";
import { checkedReportEntry, focusReportLine, type ReportEntryDetail } from "@/lib/finance-ledger-entry";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useRef,useState } from "react";

type Row = { entry_id: number; source: string; date: string; account: string; title: string; line_id: number; currency: string; ledger_currency?: string; valuation_only?: boolean; side: "debit" | "credit"; amount: string; dimensions: Record<string, string>; cash_activity: string | null };
type Bucket = { inflow: string; outflow: string; net: string };
type Summary = { opening: string; external_inflow: string; external_outflow: string; external_net: string; internal_net: string; internal_count: number; unclassified_inflow: string; unclassified_outflow: string; unclassified_net: string; unclassified_count: number; opening_adjustment_net: string; opening_adjustment_count: number; closing: string; activities: Record<"operating" | "investing" | "financing", Bucket> };
type Report = { organization_id: number; from: string; to: string; status: string; pending_documents: number; review_items?: { code: string; count: number; message: string }[]; cashflow_ledger: Summary; cash_movements: Row[] };
const activityLabels: Record<string, string> = { operating: "Текущая деятельность", investing: "Инвестиционная деятельность", financing: "Финансовая деятельность", internal: "Внутреннее перемещение" };
type Applied = { org: string; start: string; end: string };
const today = () => businessDate();
const cell = (value: unknown) => { const text = String(value ?? ""); return /[;"\r\n]/.test(text) ? `"${text.replaceAll('"', '""')}"` : text; };
export function cashflowCsv(report: Report, applied: Applied) {
  const summary = report.cashflow_ledger;
  const rows: unknown[][] = [["Организация", applied.org], ["С", applied.start], ["По", applied.end], ["Статус", report.status], ["Необработанные документы", report.pending_documents], ["Валюта итогов", "BYN"]];
  const labels: Record<string, string> = { opening: "Остаток на начало", external_inflow: "Внешние поступления", external_outflow: "Внешние выплаты", external_net: "Чистый внешний поток", internal_net: "Внутренний поток", internal_count: "Внутренние строки", unclassified_inflow: "Неклассифицированные поступления", unclassified_outflow: "Неклассифицированные выплаты", unclassified_net: "Неклассифицированный поток", unclassified_count: "Неклассифицированные строки", opening_adjustment_net: "Ввод остатков", opening_adjustment_count: "Строки ввода остатков", closing: "Остаток на конец" };
  for (const [key, label] of Object.entries(labels)) rows.push([label, summary[key as keyof Summary]]);
  for (const [key, bucket] of Object.entries(summary.activities)) rows.push([activityLabels[key], "Поступления", bucket.inflow, "Выплаты", bucket.outflow, "Чистый поток", bucket.net]);
  for (const item of report.review_items ?? []) rows.push(["Проверка", item.message, item.count]);
  rows.push([], ["Источник", "Дата", "Проводка", "Счёт", "Наименование", "Направление", "Сумма BYN", "Валюта позиции или строки", "Валюта строки при переоценке", "Оценка", "Вид", "Аналитика"]);
  for (const row of report.cash_movements) rows.push([row.source, row.date, row.entry_id, row.account, row.title, row.side === "debit" ? "Поступление" : "Выбытие", row.amount, row.currency, row.ledger_currency ?? "", row.valuation_only ? "Переоценка" : "", activityLabels[row.cash_activity ?? ""] ?? "Не классифицировано", JSON.stringify(row.dimensions)]);
  return rows.map(row => row.map(cell).join(";")).join("\r\n");
}
function errorText(value: unknown, fallback: string) { return typeof (value as { detail?: unknown })?.detail === "string" ? (value as { detail: string }).detail : fallback; }
const isAmount = (value: unknown): value is string => typeof value === "string" && /^-?\d+\.\d{2}$/.test(value);
const isCount = (value: unknown) => typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
const isDimensions = (value: unknown) => value !== null && typeof value === "object" && !Array.isArray(value) && Object.values(value).every(item => typeof item === "string");
function movementAmount(row: Row) { return row.valuation_only ? `${row.amount} BYN · валюта позиции: ${row.currency}${row.ledger_currency ? ` (переоценка; валюта строки: ${row.ledger_currency})` : " (переоценка)"}` : `${row.amount} BYN${row.currency !== "BYN" ? ` · валюта строки: ${row.currency}` : ""}`; }
function valid(value: unknown, applied: Applied): Report {
  const r = value as Partial<Report>, s = r?.cashflow_ledger as Partial<Summary> | undefined;
  const fields = ["opening", "external_inflow", "external_outflow", "external_net", "internal_net", "unclassified_inflow", "unclassified_outflow", "unclassified_net", "opening_adjustment_net", "closing"];
  const invalid = !r || r.organization_id !== Number(applied.org) || r.from !== applied.start || r.to !== applied.end
    || typeof r.status !== "string" || !isCount(r.pending_documents)
    || (r.review_items !== undefined && (!Array.isArray(r.review_items) || !r.review_items.every(item => item && typeof item.code === "string" && typeof item.message === "string" && isCount(item.count))))
    || !s || fields.some(key => !isAmount(s[key as keyof Summary]))
    || !isCount(s.internal_count) || !isCount(s.unclassified_count) || !isCount(s.opening_adjustment_count)
    || !s.activities || ["operating", "investing", "financing"].some(key => {
      const bucket = s.activities![key as keyof typeof s.activities];
      return !bucket || !isAmount(bucket.inflow) || !isAmount(bucket.outflow) || !isAmount(bucket.net);
    })
    || !Array.isArray(r.cash_movements) || !r.cash_movements.every(row => row && Number.isSafeInteger(row.entry_id) && Number.isSafeInteger(row.line_id)
      && typeof row.source === "string" && typeof row.date === "string" && typeof row.account === "string" && typeof row.title === "string"
      && isAmount(row.amount) && typeof row.currency === "string" && (row.ledger_currency === undefined || typeof row.ledger_currency === "string") && (row.valuation_only === undefined || typeof row.valuation_only === "boolean") && (!row.valuation_only || typeof row.ledger_currency === "string") && (row.side === "debit" || row.side === "credit")
      && (row.cash_activity === null || typeof row.cash_activity === "string") && isDimensions(row.dimensions));
  if (invalid) throw new Error("Ответ ДДС имеет неверный формат или не соответствует выбранной организации и периоду.");
  return r as Report;
}

 function FinanceLedgerCashflowWorkspace() {
  const now = today(), org = String(useInstanceOrganization().id), [start, setStart] = useState(`${now.slice(0, 7)}-01`), [end, setEnd] = useState(now), [applied, setApplied] = useState<Applied | null>(null), [report, setReport] = useState<Report | null>(null), [error, setError] = useState(""), [detail, setDetail] = useState<ReportEntryDetail | null>(null), [detailError, setDetailError] = useState("");
  const sequence = useRef(0), detailSequence = useRef(0);

  async function apply() { if (!org) { setError("Выберите организацию."); return; } if (!start || !end || start > end) { setError("Проверьте даты периода."); return; } const next = { org, start, end }, token = ++sequence.current; detailSequence.current += 1; setError(""); setDetail(null); setDetailError(""); setReport(null); setApplied(null); try { const response = await fetch(`/api/accounting/organizations/${encodeURIComponent(org)}/reports?start=${start}&end=${end}`, { cache: "no-store" }); const body: unknown = await response.json(); if (!response.ok) throw new Error(errorText(body, "Не удалось загрузить ДДС бухгалтерской книги.")); const result = valid(body, next); if (sequence.current === token) { setReport(result); setApplied(next); } } catch (e) { if (sequence.current === token) setError(e instanceof Error ? e.message : "Не удалось загрузить ДДС бухгалтерской книги."); } }
  async function open(row: Row) {
    if (!applied) return;
    const token = ++detailSequence.current;
    setDetail(null);
    setDetailError("");
    try {
      const response = await fetch(`/api/accounting/organizations/${applied.org}/entries/${row.entry_id}`, { cache: "no-store" });
      const body: unknown = await response.json();
      if (!response.ok) throw new Error(errorText(body, "Не удалось загрузить операцию."));
      const entry = checkedReportEntry(body, applied.org, row);
      if (detailSequence.current === token) setDetail(entry);
    } catch (error) {
      if (detailSequence.current === token) {
        setDetailError(error instanceof Error ? error.message : "Не удалось загрузить операцию.");
      }
    }
  }

  function download() { if (!report || !applied) return; const url = URL.createObjectURL(new Blob(["\uFEFF" + cashflowCsv(report, applied)], { type: "text/csv;charset=utf-8" })); const a = document.createElement("a"); a.href = url; a.download = `ledger-cashflow-${applied.org}-${applied.start}-${applied.end}.csv`; a.click(); URL.revokeObjectURL(url); }
  const s = report?.cashflow_ledger;
  return <section aria-label="ДДС бухгалтерской книги" className="space-y-4 rounded-xl border border-line bg-surface p-4"><div><h2 className="text-lg font-bold text-ink">ДДС бухгалтерской книги</h2><p className="text-sm text-muted">Движение денежных средств по бухгалтерским проводкам выбранной организации. Все суммы — BYN; валюта строки или позиции не является суммой операции.</p></div><div className="flex flex-wrap gap-3"><span className="text-sm text-muted">Юрлицо задано в настройках.</span><label className="text-sm">С<Input aria-label="Начало периода ДДС" type="date" value={start} onChange={e => setStart(e.target.value)} /></label><label className="text-sm">По<Input aria-label="Конец периода ДДС" type="date" value={end} onChange={e => setEnd(e.target.value)} /></label><div className="self-end"><Button variant="secondary" onClick={() => void apply()}>Применить</Button></div></div>{error && <p role="alert" className="text-red-700">{error}</p>}{report && applied && s && <div className="space-y-4"><div className="flex justify-between gap-2"><p className="text-sm text-muted">Применено: организация {applied.org}, {applied.start} — {applied.end}</p><Button size="sm" variant="secondary" onClick={download}>Скачать CSV</Button></div><p className="rounded-lg bg-amber-50 p-3 text-sm">{report.status === "closed_periods" && !s.unclassified_count && !s.opening_adjustment_count && s.internal_net === "0.00" && !report.pending_documents && !report.review_items?.length ? "Периоды закрыты; регламентированная отчётность не подтверждена." : "Предварительные данные: требуется проверка."}</p><div className="rounded-lg border border-line p-3"><p>Необработанные документы: {report.pending_documents}</p>{report.review_items?.map(item => <p key={item.code}>{item.message} ({item.count})</p>)}</div><div className="grid gap-3 sm:grid-cols-3"><Metric label="Поступления" value={s.external_inflow} /><Metric label="Выбытия" value={s.external_outflow} /><Metric label="Чистый внешний поток" value={s.external_net} /><Metric label="Остаток на начало" value={s.opening} /><Metric label="Остаток на конец" value={s.closing} /></div><div className="rounded-lg border border-line p-3 text-sm">{s.unclassified_count > 0 && <p role="status">Неразобранные строки: {s.unclassified_count}; валовые {s.unclassified_inflow} / {s.unclassified_outflow} BYN.</p>}{s.internal_net !== "0.00" && <p role="status">Несверенный внутренний поток: {s.internal_net} BYN.</p>}{s.opening_adjustment_count > 0 && <p role="status">Ввод остатков внутри периода: {s.opening_adjustment_count}, {s.opening_adjustment_net} BYN.</p>}{["operating", "investing", "financing"].map(key => <p key={key}>{activityLabels[key]} — поступления / выплаты / чистый поток: {s.activities[key as keyof typeof s.activities].inflow} / {s.activities[key as keyof typeof s.activities].outflow} / {s.activities[key as keyof typeof s.activities].net} BYN</p>)}</div><div className="overflow-x-auto"><table className="min-w-full text-left text-sm"><caption>Денежные движения</caption><thead><tr><th>Дата</th><th>Источник</th><th>Счёт</th><th>Направление</th><th>Сумма</th><th>Вид</th><th>Аналитика</th><th>Операция</th></tr></thead><tbody>{report.cash_movements.map(row => <tr key={row.line_id}><td>{row.date}</td><td>{row.source}</td><td>{row.account} · {row.title}</td><td>{row.side === "debit" ? "Поступление" : "Выбытие"}</td><td>{movementAmount(row)}</td><td>{activityLabels[row.cash_activity ?? ""] ?? "Не классифицировано"}</td><td>{Object.entries(row.dimensions).map(([key, value]) => `${key}: ${value}`).join(", ") || "—"}</td><td><Button size="sm" variant="ghost" onClick={() => void open(row)}>Открыть</Button></td></tr>)}</tbody></table></div>{detailError && <p role="alert" className="text-red-700">{detailError}</p>}{detail && <div className="rounded-lg border border-line p-3"><h3 className="font-semibold">Операция № {detail.id}</h3><p>{detail.posting_date} · {detail.source} · {detail.operation}</p><p>{detail.explanation}</p><ul>{detail.lines.map(line => <li key={line.id}
        aria-current={line.id === detail.reportLineId || undefined}
        tabIndex={line.id === detail.reportLineId ? -1 : undefined}
        ref={line.id === detail.reportLineId ? focusReportLine : undefined}
      >
        {line.id === detail.reportLineId && <strong>Строка отчёта № {line.id} · </strong>}{line.account_code} · {line.account_title}: {line.side === "debit" ? "Дебет" : "Кредит"} {line.amount} BYN{line.currency !== "BYN" ? ` · валюта строки: ${line.currency}` : ""}</li>)}</ul></div>}</div>}</section>;
}
function Metric({ label, value }: { label: string; value: string }) { return <div className="rounded-xl bg-sunken p-4"><p className="text-sm text-muted">{label}</p><p className="text-xl font-bold">{value} BYN</p></div>; }

export const FinanceLedgerCashflow = withInstanceOrganization(FinanceLedgerCashflowWorkspace);
