"use client";

import { useInstanceOrganization,withInstanceOrganization } from "@/components/instance-organization-gate";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { forgetExpense,pendingExpense,rememberExpense,type ExpenseCommand } from "@/lib/additional-expense-journal";
import type { LateCostPending } from "@/lib/late-cost-journal";
import { canonical } from "@/lib/procurement-machine";
import Link from "next/link";
import { useCallback,useEffect,useRef,useState } from "react";
import { AccountingLateCostConfirmation } from "./accounting-late-cost-confirmation";
import { AccountingLateCostPosted } from "./accounting-late-cost-posted";
import { AccountingLateCostPreview } from "./accounting-late-cost-preview";
import { mixedExpenseReady, ProcurementAdditionalExpenseMixedEditor, type MixedDocument } from "./procurement-additional-expense-mixed-editor";

type Source = { receipt_id: number; version: number; line_number: number };
type Document = { invoice_reference: string; supplier: string; contract: string; document_date: string;
  operation_date: string; currency: string; amount: string; explanation: string; receipt_lines: Source[];
  expense_scope?: "period" | "itemized_inventory"; expense_lines?: Record<string, unknown>[]; registration?: Record<string, unknown> };
type SavedDocument = Document & { expense_scope?: "period" | "itemized_inventory"; onec_origin?: unknown;
  expense_lines?: Record<string, unknown>[]; late_recognition?: { recognize_on: string } };
type Revision = { version: number; document: SavedDocument; actor: string; created_at: string };
type Expense = { id: number; organization_id: number; key: string; version: number; posted: boolean;
  posting?: { entry_id: number; version: number; digest: string; command_version?: number } | null;
  automation?: { state: "queued" | "waiting" | "held" | "posted"; reason: string | null }; revisions: Revision[] };
type ExpenseStatus = Pick<Expense, "posted" | "posting" | "automation">;
type ExpenseIdentity = Pick<Expense, "id" | "organization_id" | "key" | "version">;
type ReceiptDocument = { invoice_reference: string; items: { sku: string; lot: string; quantity: string }[] };
type Receipt = { id: number; version: number; document: ReceiptDocument };
type Context = { organization_id: number; principal: string; can_write: boolean };
type ExpenseSaveBody = { key?: string; expected_version?: number; document: SavedDocument };
const blank = (): Document => ({ invoice_reference: "", supplier: "", contract: "", document_date: "", operation_date: "",
  currency: "", amount: "", explanation: "", receipt_lines: [] });
const sourceKey = (source: Source) => `${source.receipt_id}:${source.version}:${source.line_number}`;
const expenseStatusInterval = 4_000;
const heldExpenseStatusInterval = 15_000;
const expenseStatusBatchSize = 20;
const expensePageSize = 100;

function expenseStatus(expense: Expense): string {
  if (expense.posted) return "проведён";
  const automation = expense.automation;
  if (automation?.state === "queued") return "в очереди на проведение";
  if (automation?.state === "waiting") return automation.reason ?? "ожидает данных";
  if (automation?.state === "held") return automation.reason ? `К исправлению. ${automation.reason}` : "проведение приостановлено";
  return "черновик";
}

function confirmedPosting(posting: Expense["posting"], version: number): boolean {
  return !!posting && posting.version === version && Number.isSafeInteger(posting.entry_id)
    && posting.entry_id > 0 && typeof posting.digest === "string" && /^[a-f0-9]{64}$/.test(posting.digest);
}

function confirmedStatus(value: unknown, expected: ExpenseIdentity): ExpenseStatus | null {
  if (value === null || typeof value !== "object") return null;
  const next = value as Partial<Expense>;
  if (next.organization_id !== expected.organization_id || next.id !== expected.id
      || next.key !== expected.key || next.version !== expected.version) return null;
  const { posted, posting, automation } = next;
  if (posted === true) {
    if (automation?.state !== "posted" || !confirmedPosting(posting, expected.version)) return null;
  } else if (posted !== false || posting != null || !automation || !["queued", "waiting", "held"].includes(automation.state)
      || (automation.reason !== null && typeof automation.reason !== "string")) return null;
  return { posted, posting, automation };
}

function confirmedExpenseState(expense: Expense): boolean {
  if (!Number.isSafeInteger(expense.version) || expense.version < 1) return false;
  if (expense.automation !== undefined) return confirmedStatus(expense, expense) !== null;
  return expense.posted === true ? confirmedPosting(expense.posting, expense.version)
    : expense.posted === false && expense.posting == null;
}

function withExpenseStatus(row: Expense, status: ExpenseStatus): Expense {
  if (row.posted || (!status.posted && row.automation?.state === status.automation?.state
      && row.automation?.reason === status.automation?.reason)) return row;
  return { ...row, ...status };
}

function exactAmount(value: unknown): string | null {
  const match = typeof value === "string" && /^(\d+)(?:\.(\d{1,2}))?$/.exec(value);
  if (!match) return null;
  const [, whole, fraction = ""] = match;
  return `${whole.replace(/^0+(?=\d)/, "")}.${fraction.padEnd(2, "0")}`;
}

function expenseInput(document: SavedDocument): SavedDocument {
  if (!document.expense_lines) return document;
  return { ...document, expense_lines: document.expense_lines.map(line => {
    const input = { ...line };
    delete input.supplier_service;
    if (input.inventory_allocation && typeof input.inventory_allocation === "object") {
      const allocation = input.inventory_allocation as { targets?: unknown[]; basis?: string };
      input.inventory_allocation = { ...allocation, targets: allocation.targets?.map(target => {
        if (!target || typeof target !== "object") return target;
        const row = { ...(target as Record<string, unknown>) };
        const amount = exactAmount(row.amount);
        if (amount !== null) row.amount = amount;
        return row;
      }) };
    }
    for (const field of ["net_amount", "input_vat"]) {
      const amount = exactAmount(input[field]);
      if (amount !== null) input[field] = amount;
    }
    return input;
  }), registration: document.registration ? {
    ...document.registration,
    ...(document.registration.period_allocations_by_line && typeof document.registration.period_allocations_by_line === "object"
      ? { period_allocations_by_line: Object.fromEntries(Object.entries(document.registration.period_allocations_by_line as Record<string, unknown[]>).map(([line, parts]) => [line,
        Array.isArray(parts) ? parts.map(part => {
          if (!part || typeof part !== "object") return part;
          const share = { ...(part as Record<string, unknown>) };
          const amount = exactAmount(share.amount);
          if (amount !== null) share.amount = amount;
          return share;
        }) : parts])) } : {}),
  } : undefined };
}

function savedInput(document: SavedDocument) {
  const normalized = expenseInput(document);
  return { ...normalized, amount: exactAmount(document.amount) };
}

function defaultLateCostPostingDate(document: SavedDocument): string {
  if (document.late_recognition) return document.late_recognition.recognize_on;
  const { document_date, operation_date } = document;
  return document_date > operation_date && document_date.slice(0, 7) === operation_date.slice(0, 7)
    ? document_date : operation_date;
}

type HeaderField = "invoice_reference" | "supplier" | "contract" | "document_date" | "operation_date" | "currency" | "amount" | "explanation";
const labels: [HeaderField, string, string][] = [
  ["invoice_reference", "Номер первичного документа", "text"], ["supplier", "Поставщик услуги", "text"], ["contract", "Договор", "text"],
  ["document_date", "Дата документа", "date"], ["operation_date", "Дата хозяйственной операции", "date"],
  ["currency", "Валюта документа (код из 3 букв)", "text"], ["amount", "Сумма по документу", "text"], ["explanation", "Содержание расхода", "text"]];

const documentFields = new Set<string>([...labels.map(([key]) => key), "receipt_lines",
  "registration", "late_recognition", "expense_scope", "expense_lines", "onec_origin"]);

function readableDocument(document: Document | undefined): document is Document {
  return !!document && labels.every(([key]) => typeof document[key] === "string")
    && Object.keys(document).every(key => documentFields.has(key))
    && exactAmount(document.amount) !== null && Array.isArray(document.receipt_lines)
    && document.receipt_lines.every(line => line && [line.receipt_id, line.version, line.line_number]
      .every(value => Number.isSafeInteger(value) && value > 0));
}

function verifiedHistory(next: Expense, previous: Expense | null): boolean {
  return Array.isArray(next.revisions) && next.revisions.length === next.version
    && next.revisions.every((revision, index) => revision?.version === index + 1
      && typeof revision.actor === "string" && !!revision.actor
      && typeof revision.created_at === "string" && !!revision.created_at && readableDocument(revision.document))
    && (!previous || (previous.revisions.length === previous.version
      && previous.revisions.every((revision, index) => canonical(revision) === canonical(next.revisions[index]))));
}

function changedExpenseFields(previous: Document, next: Document): string[] {
  const changes = labels.flatMap(([key, label]) => {
    const same = key === "amount" ? exactAmount(next.amount) === exactAmount(previous.amount) : next[key] === previous[key];
    return same ? [] : [`${label} — ${next[key]}`];
  });
  const nextSources = next.receipt_lines.map(sourceKey);
  if (canonical(nextSources) !== canonical(previous.receipt_lines.map(sourceKey))) {
    const sources = next.receipt_lines.map(line => `№ ${line.receipt_id}, версия ${line.version}, строка ${line.line_number}`);
    changes.push(`Поступления — ${sources.join(". ")}`);
  }
  return changes;
}

async function read<T>(path: string, signal?: AbortSignal, principal?: string): Promise<T> {
  const headers = principal !== undefined ? { "X-Expected-Principal": principal } : undefined;
  const result = await fetch(`/api/procurement${path}`, { cache: "no-store", signal, headers });
  const data = await result.json();
  if (!result.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Не удалось загрузить документы.");
  return data as T;
}

function verifiedSave(saved: Expense | null, sent: ExpenseCommand, body: ExpenseSaveBody, org: string,
                      previous: Expense | null, readback = false): { saved: Expense; message: string } | null {
  const confirmedVersion = body.expected_version === undefined ? 1 : body.expected_version + 1;
  const expectedKey = body.key ?? previous?.key;
  const latest = Array.isArray(saved?.revisions) ? saved.revisions.at(-1) : undefined;
  if (!saved || !Number.isSafeInteger(saved.id) || saved.id <= 0 || saved.organization_id !== Number(org)
    || typeof saved.key !== "string" || !saved.key || (expectedKey !== undefined && saved.key !== expectedKey)
    || (sent.method === "PUT" && !sent.path.endsWith(`/${saved.id}`))
    || (previous && saved.id !== previous.id) || !confirmedExpenseState(saved)
    || latest?.version !== saved.version || !readableDocument(latest.document)
    || saved.version < confirmedVersion || (readback && !verifiedHistory(saved, previous))) return null;
  if (readback && previous?.posted && confirmedPosting(previous.posting, previous.version)
    && canonical(saved.posting) !== canonical(previous.posting)) return null;
  const confirmed = saved.revisions.find(revision => revision?.version === confirmedVersion);
  if (!readableDocument(confirmed?.document) || confirmed.actor !== sent.principal
    || canonical(savedInput(confirmed.document)) !== canonical(savedInput(body.document))) return null;
  if (saved.version > confirmedVersion) {
    const action = sent.method === "PUT" ? "Ваша правка сохранена" : "Документ создан";
    const posting = saved.posted ? " Текущая версия проведена." : "";
    return { saved, message: `${action} в версии ${confirmedVersion}. Открыта актуальная версия ${saved.version}.${posting}` };
  }
  return { saved, message: saved.posted ? `Документ № ${saved.id} сохранён и уже проведён.` : saved.automation
    ? `Документ № ${saved.id}, версия ${saved.version} сохранён.`
    : `Черновик № ${saved.id}, версия ${saved.version} сохранён.` };
}

async function readSavedExpense(sent: ExpenseCommand, body: ExpenseSaveBody, org: string,
                                previous: Expense | null, signal?: AbortSignal) {
  const path = body.key ? `${sent.path}/by-key?${new URLSearchParams({ key: body.key })}` : sent.path;
  const timeout = AbortSignal.timeout(5_000);
  const saved = await read<Expense | null>(path, signal ? AbortSignal.any([signal, timeout]) : timeout, sent.principal).catch(() => null);
  return verifiedSave(saved, sent, body, org, previous, true);
}

function postedReceipts(value: unknown): Receipt[] | null {
  if (!Array.isArray(value)) return null;
  const receipts: Receipt[] = [];
  for (const row of value as { id: number; posting: { version: number } | null; revisions: Omit<Receipt, "id">[] }[]) {
    if (!row || !Number.isSafeInteger(row.id) || row.id <= 0) return null;
    if (row.posting === null) continue;
    if (!row.posting || !Number.isSafeInteger(row.posting.version) || row.posting.version <= 0 || !Array.isArray(row.revisions)) return null;
    const revision = row.revisions.find(entry => entry?.version === row.posting?.version);
    const document = revision?.document;
    if (!document || typeof document.invoice_reference !== "string" || !Array.isArray(document.items) ||
      !document.items.length || document.items.some(item => !item || typeof item.sku !== "string" ||
        typeof item.lot !== "string" || typeof item.quantity !== "string")) return null;
    receipts.push({ id: row.id, version: row.posting.version, document });
  }
  return receipts;
}

 function ProcurementAdditionalExpensesWorkspace() {
  const org = String(useInstanceOrganization().id);
  const [, setLocked] = useState(false), [error] = useState("");
  return <main className="min-w-0 flex-1 space-y-4 overflow-auto p-6">
    <h1 className="text-2xl font-semibold">Дополнительные расходы</h1>
    <p className="text-sm text-muted">Документы перевозчика, брокера и других поставщиков услуг, связанные с поступлениями. Черновики ожидают бухгалтерской обработки. Зарегистрированные документы обрабатываются автоматически.</p>
    <span className="text-sm text-muted">Юрлицо задано в настройках.</span>
    {error && <p role="alert">{error}</p>}
    {org && <ExpenseBook key={org} org={org} onLock={setLocked} />}
  </main>;
}

function ExpenseBook({ org, onLock }: { org: string; onLock: (locked: boolean) => void }) {
  const [rows, setRows] = useState<Expense[]>([]);
  const [receiptLookup, setReceiptLookup] = useState<{ rows: Receipt[]; error?: string } | null>(null);
  const [context, setContext] = useState<Context | null>(null), [error, setError] = useState(""), [notice, setNotice] = useState("");
  const [document, setDocument] = useState<Document>(blank), [selected, setSelected] = useState<Expense | null>(null);
  const [mixedEditorActive, setMixedEditorActive] = useState(false);
  const [busy, setBusy] = useState(false), [pending, setPending] = useState(false), [loaded, setLoaded] = useState(false);
  const [hasMore, setHasMore] = useState(false);
  const [postingLocked, setPostingLocked] = useState(false), [preparedPosting, setPreparedPosting] = useState<LateCostPending | null>(null);
  useEffect(() => { onLock(busy || pending || postingLocked); }, [busy, pending, postingLocked, onLock]);
  const active = useRef(true), sending = useRef(false), command = useRef<ExpenseCommand | null>(null);
  const statusOffset = useRef(0);
  const expenseOffset = useRef(0);
  const viewChanges = useRef(0);
  const base = `/organizations/${org}`;
  const savedDocument = selected?.revisions[selected.revisions.length - 1].document;
  const periodExpense = savedDocument?.expense_scope === "period";
  const storedItemizedExpense = document.expense_scope === "itemized_inventory" || savedDocument?.expense_scope === "itemized_inventory";
  const itemizedExpense = mixedEditorActive;
  const loadReceipts = loaded && !periodExpense && !itemizedExpense && receiptLookup === null;
  const receipts = receiptLookup?.rows ?? [];
  const importedExpense = Boolean(savedDocument?.onec_origin);
  const readOnlyStored = importedExpense || periodExpense;
  const automaticPending = selected?.automation?.state === "queued" || selected?.automation?.state === "waiting";
  const canPreviewLegacyCost = !readOnlyStored && !automaticPending && !storedItemizedExpense;
  const unsaved = savedDocument !== undefined && Object.keys(savedDocument).some(key =>
    JSON.stringify(savedDocument[key as keyof Document]) !== JSON.stringify(document[key as keyof Document]));
  const selectedId = selected?.id;
  const watchingHeldStatus = selected?.automation?.state === "held";
  const watchingStatus = (automaticPending || watchingHeldStatus) && !selected?.posted && !busy && !pending && !postingLocked && !unsaved;
  const statusInterval = watchingHeldStatus ? heldExpenseStatusInterval : expenseStatusInterval;
  const finishSave = useCallback((sent: ExpenseCommand, saved: Expense, message: string) => {
    forgetExpense(sessionStorage, org, sent);
    command.current = null;
    if (!active.current) return;
    setPending(false); onLock(false); setSelected(saved); setPreparedPosting(null);
    setDocument(structuredClone(saved.revisions[saved.revisions.length - 1].document));
    setRows(previous => [saved, ...previous.filter(row => row.id !== saved.id)]);
    setNotice(message);
  }, [org, onLock]);

  useEffect(() => {
    active.current = true;
    const controller = new AbortController();
    void Promise.all([read<Context>(`${base}/additional-expense-context`, controller.signal),
      read<Expense[]>(`${base}/additional-expenses?limit=${expensePageSize}`, controller.signal)])
      .then(async ([ctx, expenses]) => { if (!controller.signal.aborted) {
        if (String(ctx.organization_id) !== org || !ctx.principal || typeof ctx.can_write !== "boolean"
          || !Array.isArray(expenses)) throw new Error("Некорректный ответ загрузки.");
        expenseOffset.current = expenses.length;
        setContext(ctx); setRows(expenses); setHasMore(expenses.length === expensePageSize);
        const recovered = pendingExpense(sessionStorage, org, ctx.principal);
        if (recovered) {
          const body = JSON.parse(recovered.body) as ExpenseSaveBody;
          const opened = recovered.method === "PUT"
            ? expenses.find(row => `${base}/additional-expenses/${row.id}` === recovered.path) ?? null : null;
          command.current = recovered; setPending(true); onLock(true);
          setDocument(body.document); setSelected(opened);
          setNotice("Проверяем сохранение документа…");
          const prior = opened ?? expenses.find(row => body.key !== undefined && row.key === body.key) ?? null;
          const proof = await readSavedExpense(recovered, body, org, prior, controller.signal);
          if (controller.signal.aborted) return;
          if (proof) finishSave(recovered, proof.saved, proof.message);
          else setNotice(ctx.can_write
            ? "Результат сохранения пока не подтверждён. Можно повторить исходный запрос."
            : "Результат сохранения пока не подтверждён. Можно проверить его ещё раз.");
        }
        setLoaded(true);
      } }).catch((e: Error) => { if (!controller.signal.aborted) setError(e.message); });
    return () => { active.current = false; controller.abort(); };
  }, [base, org, onLock, finishSave]);

  useEffect(() => {
    if (!loadReceipts) return;
    const controller = new AbortController();
    void read<unknown>(`${base}/receipt-documents`, controller.signal).then(sources => {
      if (controller.signal.aborted) return;
      const rows = postedReceipts(sources);
      if (!rows) throw new Error("Некорректный ответ склада.");
      setReceiptLookup({ rows });
    }).catch((reason: unknown) => {
      if (!controller.signal.aborted) {
        const detail = reason instanceof Error ? reason.message : "";
        setReceiptLookup({ rows: [], error: detail ? `Не удалось загрузить поступления. ${detail}` : "Не удалось загрузить поступления." });
      }
    });
    return () => controller.abort();
  }, [base, loadReceipts]);

  useEffect(() => {
    if (selectedId !== undefined || busy || pending || postingLocked) return;
    const candidates = rows.filter(row => String(row.organization_id) === org && !row.posted
      && row.automation && row.automation.state !== "posted");
    if (!candidates.length) return;
    const controller = new AbortController();
    async function refresh() {
      try {
        if (globalThis.document.hidden || sending.current) return;
        const offset = statusOffset.current % candidates.length;
        const batch = candidates.slice(offset, offset + expenseStatusBatchSize);
        statusOffset.current = (offset + batch.length) % candidates.length;
        const params = new URLSearchParams(batch.map(row => ["ids", String(row.id)]));
        const statuses = await read<unknown>(`${base}/additional-expenses/statuses?${params}`, controller.signal);
        if (controller.signal.aborted || sending.current || !Array.isArray(statuses) || statuses.length > batch.length) return;
        const byId = new Map(statuses.map(status => [status?.id, status]));
        const requested = new Map(batch.map(row => [row.id, row]));
        setRows(previous => {
          const next = previous.map(row => {
            const original = requested.get(row.id);
            if (!original || original.key !== row.key || original.version !== row.version) return row;
            const status = confirmedStatus(byId.get(row.id), row);
            return status ? withExpenseStatus(row, status) : row;
          });
          return next.some((row, index) => row !== previous[index]) ? next : previous;
        });
      } catch {
        // Retry the list without replacing the last verified states.
      } finally {
        if (!controller.signal.aborted) timer = setTimeout(() => void refresh(), heldExpenseStatusInterval);
      }
    }
    let timer = setTimeout(() => void refresh(), heldExpenseStatusInterval);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [base, org, rows, selectedId, busy, pending, postingLocked]);

  useEffect(() => {
    if (!watchingStatus || !selected) return;
    const openedExpense: Expense = selected;
    const { id: selectedId, key: selectedKey, version } = openedExpense;
    const controller = new AbortController();
    function update(current: Expense | null, status: ExpenseStatus) {
      if (!current || current.posted || current.id !== selectedId
          || current.key !== selectedKey || current.version !== version) return current;
      return withExpenseStatus(current, status);
    }
    async function refresh() {
      try {
        if (globalThis.document.hidden || sending.current) return;
        const changeAtRequest = viewChanges.current;
        const next = await read<Expense>(`${base}/additional-expenses/${selectedId}`, controller.signal);
        if (controller.signal.aborted || sending.current || changeAtRequest !== viewChanges.current
            || !next || next.organization_id !== Number(org)
            || next.id !== selectedId || next.key !== selectedKey || !Number.isSafeInteger(next.version)) return;
        if (next.version > version) {
          controller.abort();
          if (!confirmedStatus(next, next) || !verifiedHistory(next, openedExpense)) {
            setNotice(`Сервер сообщил о версии ${next.version}. Историю сверить не удалось. Открыта версия ${version}. Обновите страницу.`);
            return;
          }
          setPreparedPosting(null);
          setSelected(next);
          setDocument(structuredClone(next.revisions[next.version - 1].document));
          setRows(previous => previous.map(row => row.id === selectedId && row.key === selectedKey
            && row.organization_id === next.organization_id && row.version <= version ? next : row));
          setNotice(`Документ № ${selectedId} обновлён до версии ${next.version}.`);
          return;
        }
        const status = confirmedStatus(next, { organization_id: Number(org), id: selectedId, key: selectedKey, version });
        if (!status) return;
        setSelected(current => update(current, status));
        setRows(previous => previous.map(row => update(row, status) ?? row));
      } catch {
        // Preserve the last confirmed status and retry while the same act is open.
      } finally {
        if (!controller.signal.aborted) timer = setTimeout(() => void refresh(), statusInterval);
      }
    }
    let timer = setTimeout(() => void refresh(), statusInterval);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [base, org, selected, statusInterval, watchingStatus]);

  async function more() {
    if (sending.current || pending) return;
    sending.current = true; setBusy(true); setError("");
    try {
      const next = await read<Expense[]>(`${base}/additional-expenses?limit=${expensePageSize}&offset=${expenseOffset.current}`);
      if (active.current) {
        if (!Array.isArray(next)) throw new Error("Некорректный ответ загрузки.");
        expenseOffset.current += next.length;
        setRows(previous => [...previous, ...next.filter(row => !previous.some(old => old.id === row.id))]);
        setHasMore(next.length === expensePageSize);
      }
    } catch (e) { if (active.current) setError((e as Error).message); }
    finally { sending.current = false; if (active.current) setBusy(false); }
  }
  function choose(row: Expense | null) {
    if (sending.current || pending || postingLocked) return;
    viewChanges.current += 1;
    setPreparedPosting(null);
    if (receiptLookup?.error) setReceiptLookup(null);
    setMixedEditorActive(false);
    setSelected(row); setDocument(row ? structuredClone(row.revisions[row.revisions.length - 1].document) : blank());
    setNotice(""); setError("");
  }
  function editDocument(update: (previous: Document) => Document) {
    viewChanges.current += 1;
    setDocument(update);
  }
  async function save() {
    if (postingLocked) return;
    if ((selected?.posted || readOnlyStored) && !pending) return;
    if (sending.current || !context || (!context.can_write && !command.current)) return;
    if (mixedEditorActive && !mixedExpenseReady(document)) {
      setError("Сверьте суммы партий, заказов и статей с первичным актом."); return;
    }
    const retry = command.current !== null;
    if (!command.current) {
      if (!document.receipt_lines.length) { setError("Выберите хотя бы одну строку проведённого поступления."); return; }
      const normalized = Object.fromEntries(Object.entries(expenseInput(document as SavedDocument))
        .map(([key, value]) => [key, typeof value === "string" ? value.trim() : value]));
      command.current = { path: `${base}/additional-expenses${selected ? `/${selected.id}` : ""}`, method: selected ? "PUT" : "POST",
        body: JSON.stringify(selected ? { expected_version: selected.version, document: normalized } : { key: crypto.randomUUID(), document: normalized }), principal: context.principal };
    }
    const sent = command.current;
    sending.current = true; setBusy(true); setPending(true); onLock(true); setError(""); setNotice("");
    try {
      const body = JSON.parse(sent.body) as ExpenseSaveBody;
      const unconfirmed = "Ответ сохранения не подтверждён. Повторите тот же запрос.";
      const previous = selected ?? rows.find(row => body.key !== undefined && row.key === body.key) ?? null;
      async function recoverSave() {
        const proof = await readSavedExpense(sent, body, org, previous);
        if (proof) finishSave(sent, proof.saved, proof.message);
        return proof !== null;
      }
      if (!context.can_write) {
        if (!await recoverSave()) setNotice("Результат сохранения пока не подтверждён. Можно проверить его ещё раз.");
        return;
      }
      rememberExpense(sessionStorage, org, sent);

      let result: Response;
      try {
        result = await fetch(`/api/procurement${sent.path}`, { method: sent.method,
          headers: { "Content-Type": "application/json", "X-Expected-Principal": sent.principal }, body: sent.body });
      } catch (error) {
        if (await recoverSave()) return;
        throw error;
      }
      if (!result.ok) {
        if (result.status >= 500 && await recoverSave()) return;
        const expectedVersion = body.expected_version;
        if (sent.method === "PUT" && result.status === 409 && expectedVersion !== undefined) {
          const rejected = await result.json().catch(() => null) as { detail?: unknown } | null;
          const changedVersion = rejected?.detail === "Additional expense version changed; reload the document";
          const alreadyPosted = rejected?.detail === "Posted additional expense requires a separate correction workflow";
          if (changedVersion || alreadyPosted) {
            const current = await read<Expense>(sent.path, AbortSignal.timeout(5_000), sent.principal).catch(() => null);
            if (current && Number.isSafeInteger(current.id) && current.id > 0
                && sent.path === `${base}/additional-expenses/${current.id}`
                && current.organization_id === Number(org) && typeof current.key === "string" && current.key
                && (!selected || current.key === selected.key) && Number.isSafeInteger(current.version)
                && Array.isArray(current.revisions)
                && (current.posted === true ? confirmedPosting(current.posting, current.version)
                  : current.posted === false && current.posting == null)) {
              const latest = current.revisions.at(-1);
              if (latest?.version === current.version && Array.isArray(latest.document?.receipt_lines)) {
                if (alreadyPosted && current.version === expectedVersion && current.posted
                    && readableDocument(latest.document)
                    && (current.automation === undefined || current.automation?.state === "posted")) {
                  const changes = changedExpenseFields(latest.document, body.document);
                  const review = changes.length ? ` Ваш ввод для сверки. ${changes.join(". ")}.` : "";
                  finishSave(sent, current, `ERP уже провела версию ${current.version} документа № ${current.id}. Правка не сохранилась. Исправление оформляется отдельной операцией.${review}`);
                  return;
                }
                if (changedVersion && current.version > expectedVersion && current.revisions.length === current.version
                    && current.revisions.every((revision, index) => revision?.version === index + 1 && readableDocument(revision.document))
                    && (current.automation === undefined || confirmedStatus(current, current))) {
                  const original = current.revisions[expectedVersion - 1];
                  const successor = current.revisions[expectedVersion];
                  const known = selected?.revisions.find(revision => revision.version === expectedVersion);
                  const sameOriginal = !known || (known.actor === original.actor
                    && canonical(savedInput(known.document)) === canonical(savedInput(original.document)));
                  if (sameOriginal && typeof successor.actor === "string"
                      && successor.actor && (successor.actor !== sent.principal
                        || changedExpenseFields(successor.document, body.document).length > 0)) {
                    const changes = changedExpenseFields(original.document, body.document);
                    const review = changes.length ? ` Ваш ввод для сверки. ${changes.join(". ")}.` : "";
                    finishSave(sent, current, `Открыта актуальная версия ${current.version} документа № ${current.id}. Ваша правка не сохранена.${review}`);
                    return;
                  }
                }
              }
            }
            if (changedVersion) {
              throw new Error("Версия документа или пользователь изменились. Не удалось сверить историю документа. Повторите тот же запрос.");
            }
          }
          if (rejected?.detail === "Current principal differs from the saved command") {
            throw new Error("Версия документа или пользователь изменились. Откройте страницу под пользователем, который отправил правку.");
          }
        }
        if ([401, 403, 404, 409, 422].includes(result.status)) {
          if (!retry) {
            forgetExpense(sessionStorage, org, sent); command.current = null;
            if (active.current) { setPending(false); onLock(false); }
            if (result.status === 422) {
              const rejected = await result.json().catch(() => null) as { detail?: unknown } | null;
              const detail = rejected?.detail;
              if (typeof detail === "string" && /^Поступление №\d+, версия \d+, строка \d+\./.test(detail)) {
                throw new Error(detail);
              }
            }
          }
          throw new Error(result.status === 409 ? "Версия документа или пользователь изменились. Откройте страницу заново и проверьте историю перед новой правкой." : "Сохранение отклонено. Проверьте реквизиты, ссылки и права доступа.");
        }
        throw new Error("Результат сохранения неизвестен. Повторите тот же запрос.");
      }
      let saved: Expense | null;
      try {
        saved = await result.json() as Expense | null;
      } catch {
        if (await recoverSave()) return;
        throw new Error(unconfirmed);
      }
      const proof = verifiedSave(saved, sent, body, org, selected);
      if (!proof) throw new Error(unconfirmed);
      finishSave(sent, proof.saved, proof.message);
    } catch (e) { if (active.current) setError((e as Error).message); }
    finally { sending.current = false; if (active.current) setBusy(false); }
  }
  return <>
    {error && <p role="alert" className="text-red-700">{error}</p>}{notice && <p role="status">{notice}</p>}
    {!loaded && !error && !notice && <p role="status">Загрузка документов…</p>}
    <fieldset disabled={postingLocked} className="min-w-0 space-y-4">
    {loaded && <section className="space-y-3 rounded-xl border border-line p-4"><h2 className="font-semibold">Реестр документов расходов</h2>
      {!rows.length && <p>Документов пока нет.</p>}
      {rows.map(row => { const latest = row.revisions[row.revisions.length - 1]; return <div key={row.id} className="flex flex-wrap items-center gap-3 border-b border-line py-2">
        <Button variant="secondary" disabled={busy || pending} onClick={() => choose(row)}>Открыть № {row.id}</Button>
        <span>{latest.document.invoice_reference} · {latest.document.supplier} · {latest.document.amount} {latest.document.currency} · версия {row.version} · {expenseStatus(row)}</span>
      </div>; })}
      {hasMore && <Button variant="secondary" disabled={busy || pending} onClick={() => void more()}>Показать ещё</Button>}
      {context?.can_write && <Button disabled={busy || pending} onClick={() => choose(null)}>Новый документ</Button>}
    </section>}
    {loaded && <form className="space-y-3 rounded-xl border border-line p-4" onSubmit={event => { event.preventDefault(); void save(); }}>
      <h2 className="font-semibold">{selected ? `Документ № ${selected.id} · версия ${selected.version}` : itemizedExpense ? "Новый акт с распределением" : "Новый расход"}</h2>
      {selected?.automation && !selected.posted && <p role="status">Статус: {expenseStatus(selected)}</p>}
      <fieldset disabled={!context?.can_write || busy || pending || selected?.posted || readOnlyStored} className="min-w-0 space-y-3">
        <legend>{itemizedExpense ? "Реквизиты и распределение акта" : periodExpense ? "Реквизиты документа" : "Реквизиты и строки поступлений"}</legend>
        {importedExpense && <p>Документ из 1С доступен для просмотра. Исправления оформляются отдельным документом.</p>}
        {periodExpense && <p>Расход периода не связан со складским поступлением.</p>}
        {!itemizedExpense && !selected && <Button type="button" variant="secondary" data-testid="mixed-expense-toggle" onClick={() => {
          setMixedEditorActive(true);
          editDocument(previous => ({ ...previous, currency: "BYN", amount: "0.00", expense_scope: "itemized_inventory", expense_lines: [], receipt_lines: [] }));
        }}>
          Акт с распределением по товарам, заказам и статьям
        </Button>}
        {!itemizedExpense && selected && storedItemizedExpense && !selected.posted && !readOnlyStored
          && <Button type="button" variant="secondary" data-testid="mixed-expense-toggle" onClick={() => setMixedEditorActive(true)}>
            Открыть распределение по строкам
          </Button>}
        <div className="grid gap-3 md:grid-cols-2">{labels.filter(([key]) => !itemizedExpense || !["supplier", "contract", "currency", "amount"].includes(key)).map(([key, label, type]) => <label key={key}>{label}<Input
          data-testid={itemizedExpense ? ({ invoice_reference: "mixed-invoice-reference", document_date: "mixed-document-date", operation_date: "mixed-operation-date", explanation: "mixed-explanation" } as Record<string, string>)[key] : undefined}
          required type={type} value={document[key]}
          maxLength={key === "explanation" ? 700 : key === "currency" ? 3 : 200}
          pattern={key === "amount" ? "[0-9]+(\\.[0-9]{1,2})?" : key === "currency" ? "[A-Z]{3}" : undefined}
          onChange={event => {
            const value = event.target.value;
            editDocument(previous => {
              const next: Document = { ...previous, [key]: value };
              if (mixedEditorActive && previous.registration && key === "document_date") {
                next.registration = { ...previous.registration };
                delete next.registration.contract_id;
                next.contract = "";
              }
              if (mixedEditorActive && previous.registration && key === "operation_date") {
                next.registration = { ...previous.registration };
                delete next.registration.period_allocations_by_line;
              }
              return next;
            });
          }} /></label>)}</div>
        {itemizedExpense && <ProcurementAdditionalExpenseMixedEditor key={`${selected?.id ?? "new"}:${selected?.version ?? 0}`} org={org}
          document={document as MixedDocument} disabled={!context?.can_write || busy || pending || selected?.posted || readOnlyStored}
          readOnly={selected?.posted ?? false}
          onChange={next => editDocument(() => next)} />}
        {!itemizedExpense && loadReceipts && <p role="status">Загружаем поступления…</p>}
        {!itemizedExpense && !periodExpense && receipts.map(row => <div key={row.id} className="space-y-2 border-t border-line pt-3">
          <Link className="text-accent underline" href={`/erp/procurement/receipts?org=${org}&receipt=${row.id}`}>{row.document.invoice_reference} · версия {row.version}</Link>
          {row.document.items.map((item, index) => { const source = { receipt_id: row.id, version: row.version, line_number: index + 1 }; const key = sourceKey(source);
            return <label key={key} className="flex items-start gap-2"><input type="checkbox" checked={document.receipt_lines.some(line => sourceKey(line) === key)} onChange={event => {
              const checked = event.target.checked; editDocument(previous => ({ ...previous, receipt_lines: checked ? [...previous.receipt_lines, source] : previous.receipt_lines.filter(line => sourceKey(line) !== key) }));
            }} /><span>Строка {index + 1}: {item.sku} · партия {item.lot} · {item.quantity}</span></label>;
          })}</div>)}
        {!selected?.posted && !readOnlyStored && receiptLookup && !receiptLookup.error && !receipts.length
          && <p>Проведённых поступлений нет. Сначала проведите исходную накладную.</p>}
      </fieldset>
      {!periodExpense && receiptLookup?.error && <div className="space-y-2"><p role="alert">{receiptLookup.error}</p>
        <Button type="button" variant="secondary" onClick={() => setReceiptLookup(null)}>Повторить загрузку поступлений</Button>
      </div>}
      {(pending || (context?.can_write && !selected?.posted && !readOnlyStored)) && <Button type="submit" data-testid={itemizedExpense ? "mixed-expense-save" : undefined}
        disabled={busy || (!pending && (mixedEditorActive ? !mixedExpenseReady(document) : !document.receipt_lines.length))}>
        {context?.can_write ? (busy ? "Сохранение…" : pending ? "Повторить тот же запрос" : mixedEditorActive ? "Сохранить акт" : selected?.automation ? "Сохранить документ" : "Сохранить черновик")
          : busy ? "Проверяем сохранение…" : "Проверить сохранение"}
      </Button>}
      {pending && <p role="status">Запрос ещё не подтверждён. Реквизиты и юрлицо заблокированы до выяснения результата.</p>}
    </form>}
    {selected?.posted && <p role="status">Документ проведён{selected.posting ? ` · операция № ${selected.posting.entry_id}` : ""}. Исправления оформляются отдельной операцией.</p>}
    {selected?.posted && selected.posting && <AccountingLateCostPosted key={`${org}:${selected.id}:${selected.version}:${selected.posting.entry_id}`}
      org={org} expenseId={selected.id} version={selected.version} entryId={selected.posting.entry_id}
      mode={selected.posting.command_version === 3 ? "pool" : selected.posting.command_version === 2 ? "material" : "legacy"} />}
    {selected && !selected.posted && !readOnlyStored && unsaved && <p role="status">{canPreviewLegacyCost
      ? "Сохраните изменения документа перед расчётом и подготовкой проводок." : "Сохраните изменения документа."}</p>}
    {selected && savedDocument && !selected.posted && canPreviewLegacyCost && !unsaved && <AccountingLateCostPreview key={`${org}:${selected.id}:${selected.version}`} org={org} expenseId={selected.id}
      version={selected.version} currency={savedDocument.currency} initialDate={defaultLateCostPostingDate(savedDocument)}
      initialRateDate={savedDocument.operation_date} disabled={busy || pending || postingLocked} onPrepared={setPreparedPosting} />}
    {selected && <section className="space-y-2 rounded-xl border border-line p-4"><h2 className="font-semibold">История документа</h2>
      {selected.revisions.map(revision => <details key={revision.version}><summary>Версия {revision.version} · {revision.actor} · {revision.created_at}</summary>
        <p>{revision.document.invoice_reference} · {revision.document.operation_date} · {revision.document.amount} {revision.document.currency}</p>
        <p>{revision.document.explanation}</p><ul>{revision.document.receipt_lines.map(line => <li key={sourceKey(line)}>Поступление № {line.receipt_id}, версия {line.version}, строка {line.line_number}</li>)}</ul>
      </details>)}
    </section>}
    </fieldset>
    {context && <AccountingLateCostConfirmation key={`${org}:${context.principal}`} org={org} principal={context.principal}
      prepared={unsaved || !canPreviewLegacyCost ? null : preparedPosting} disabled={busy || pending || !context.can_write} onLock={setPostingLocked}
      onPosted={async id => {
        const changeAtRequest = viewChanges.current;
        const expectedKey = selected?.id === id ? selected.key : undefined;
        const saved = await read<Expense | null>(`${base}/additional-expenses/${id}`);
        if (!active.current) return;
        const latest = Array.isArray(saved?.revisions) ? saved.revisions.at(-1) : undefined;
        if (!saved || saved.id !== id || saved.organization_id !== Number(org)
          || typeof saved.key !== "string" || !saved.key || (expectedKey !== undefined && saved.key !== expectedKey) || !saved.posted
          || !confirmedExpenseState(saved) || latest?.version !== saved.version || !readableDocument(latest.document)) {
          throw new Error("Проведение подтверждено. Не удалось сверить карточку документа.");
        }
        setRows(previous => [saved, ...previous.filter(row => row.id !== saved.id)]);
        if (changeAtRequest !== viewChanges.current || sending.current) return;
        setSelected(saved); setDocument(latest.document); setPreparedPosting(null); setNotice("");
      }} />}
  </>;
}

export const ProcurementAdditionalExpenses = withInstanceOrganization(ProcurementAdditionalExpensesWorkspace);
