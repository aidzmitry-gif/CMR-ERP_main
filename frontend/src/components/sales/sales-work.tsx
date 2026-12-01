"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import { captureAuthGeneration } from "@/lib/auth-generation";
import { formatMinskDeadline } from "@/lib/format";
import { INSTALLATION_CHANGED, INSTALLATION_STORAGE_KEY } from "@/lib/installation-events";
import {
  contactLabels, SalesWorkError, sameWorkScope, undoWorkContact, workDrafts, workHistory, workQueue, workSuccessor,
  type WorkDeal, type WorkDraftContext, type WorkHistory, type WorkOutcome, type WorkQuery,
  type WorkOrderKey, type WorkQueue, type WorkUndoTarget,
} from "@/lib/sales-work-api";
import { openWorkDeal, workPath, workQueryFromParams, type WorkInvoiceTarget, type WorkNavigation } from "@/lib/sales-work-return";
import { hasPendingWorkContact, SalesWorkContactEditor, type WorkContactEditorHandle } from "@/components/sales/sales-work-contact";
import { LoseDealModal, type WorkRefusalForm } from "@/components/kanban/lose-deal-modal";

const button = "rounded-lg border border-line bg-surface px-3 py-2 text-sm font-semibold disabled:opacity-50";

type WorkUndo = { target: WorkUndoTarget; label: string };

function describeWorkUndo(command: WorkUndoTarget, dealLabel: string, outcome: WorkOutcome): WorkUndo {
  const { deal_id, request_key, expected_principal, organization_id, installation_revision, kind } = command;
  return {
    target: { deal_id, request_key, expected_principal, organization_id, installation_revision, kind },
    label: `${dealLabel} · ${contactLabels[outcome]}`,
  };
}

type Refusal = {
  scope: Pick<WorkDraftContext, "deal_id" | "organization_id" | "installation_revision" | "principal" | "work_day">;
  next: WorkQueue["successor"];
  auth: string;
  label: string;
  form?: WorkRefusalForm;
  open?: false;
};

type SavedContinuation = Pick<WorkQueue, "organization_id" | "installation_revision" | "employee_id" | "date"> & {
  auth: string | null;
  query: WorkQuery & { dealId: number };
  order?: WorkOrderKey | null;
  visited: number[];
};

function readContinuation(auth: string | null, query: WorkQuery): SavedContinuation | null {
  if (!auth || !query.dealId) return null;
  const saved = window.history.state?.salesWorkContinuation as SavedContinuation | undefined;
  return saved?.auth === auth && saved.query?.dealId === query.dealId && saved.query.view === query.view
    && saved.query.page === query.page && saved.query.search === query.search && Array.isArray(saved.visited) ? saved : null;
}

function refusalKey(auth: string, dealId: number) {
  return `crm.work.refusal.v1:${auth}:${dealId}`;
}

function readRefusal(auth: string | null, dealId: number | undefined, queue: WorkQueue, includeClosed = false) {
  if (!auth || !dealId) return null;
  try {
    const saved = JSON.parse(sessionStorage.getItem(refusalKey(auth, dealId)) ?? "null") as Refusal | null;
    if (saved?.auth === auth && saved.scope.deal_id === dealId && saved.scope.work_day === queue.date
      && sameWorkScope(saved.scope, queue) && (includeClosed || saved.open !== false)) return saved;
  } catch { /* An unavailable continuation never replaces the loaded queue. */ }
  return null;
}

export function workDate(value: string) {
  return /^\d{4}-\d{2}-\d{2}$/.test(value) ? value.split("-").reverse().join(".") : "—";
}

function stepReason(deal: WorkDeal) {
  if (deal.open_invoices.some((invoice) => (invoice.overdue_days ?? 0) > 0)) return "Просрочена оплата";
  if (deal.new_deal) return "Новая заявка";
  return {
    missing: "Нет следующего шага", unverified: "Проверить срок", overdue: "Просрочен следующий шаг",
    today: "Сегодня", future: "Запланировано",
  }[deal.step_status];
}

export function WorkInvoices({ deal, queue }: { deal: WorkDeal; queue: WorkQueue }) {
  if (!deal.open_invoices.length && queue.invoice_balance_access === "available") return null;
  return <section aria-label="Оплата по счетам" className="space-y-2">
    {queue.invoice_balance_access === "unavailable" && <p className="text-sm text-muted">Остатки по счетам недоступны.</p>}
    {deal.open_invoices.map((invoice) => <article key={invoice.document_id} className="rounded-lg border border-line p-3">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        <h3 className="break-words font-semibold">Счёт {invoice.number}</h3>
        {invoice.original_amount && <p className="text-sm text-muted">Сумма счёта {invoice.original_amount} {invoice.currency}</p>}
      </div>
      <dl className="mt-2 grid gap-2 text-sm sm:grid-cols-3">
        <div><dt className="text-muted">Остаток</dt><dd className="font-semibold">{invoice.amount} {invoice.currency}</dd></div>
        <div><dt className="text-muted">Договорный срок</dt><dd>{invoice.fixed_payment_term ? workDate(invoice.fixed_payment_term.due_on) : "Не зафиксирован"}</dd></div>
        <div><dt className="text-muted">Последнее обещание</dt><dd>{invoice.last_own_promise
          ? `${invoice.last_own_promise.amount} ${invoice.currency} к ${workDate(invoice.last_own_promise.promised_on)}`
          : "Не зафиксировано"}</dd></div>
      </dl>
      {invoice.fixed_payment_term && <details className="mt-2 text-sm"><summary className="cursor-pointer text-accent-ink">Основание срока</summary><p className="mt-1 break-words">{invoice.fixed_payment_term.basis}</p></details>}
    </article>)}
  </section>;
}

function WorkPages({ page, total, pageSize, go }: { page: number; total: number; pageSize: number; go: (value: number) => void }) {
  const last = Math.max(1, Math.ceil(total / pageSize));
  if (last <= 1) return null;
  return <nav aria-label="Страницы" className="flex flex-wrap items-center justify-between gap-2 border-t border-line p-2 text-sm">
    <button className={button} disabled={page <= 1} onClick={() => go(page - 1)}>Назад</button>
    <label>Страница <input key={page} aria-label="Номер страницы" type="number" min="1" max={last}
      defaultValue={page} className="w-16 rounded border border-line bg-surface p-1"
      onBlur={(event) => {
        const value = Number(event.currentTarget.value);
        if (Number.isInteger(value) && value >= 1 && value <= last && value !== page) go(value);
        else event.currentTarget.value = String(page);
      }}
      onKeyDown={(event) => { if (event.key === "Enter") event.currentTarget.blur(); }} /> из {last}</label>
    <button className={button} disabled={page >= last} onClick={() => go(page + 1)}>Вперёд</button>
  </nav>;
}

export function SalesWork({ initial: { historyPage: initialHistoryPage, ...initial } }: { initial: WorkNavigation }) {
  const router = useRouter();
  const [query, setQuery] = useState(initial);
  const [search, setSearch] = useState(initial.search);
  const [queue, setQueue] = useState<WorkQueue | null>(null);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [recoveryDeal, setRecoveryDeal] = useState<WorkDeal | null>(null);
  const [mobileAction, setMobileAction] = useState(initial.mobile ? initial.mobile === "action" : Boolean(initial.dealId));
  const [missing, setMissing] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [historyOpen, setHistoryOpen] = useState(initialHistoryPage !== undefined);
  const [history, setHistory] = useState<WorkHistory | null>(null);
  const [historyPage, setHistoryPage] = useState(initialHistoryPage ?? 1);
  const [historyError, setHistoryError] = useState("");
  const [attempt, setAttempt] = useState(0);
  const [notice, setNotice] = useState("");
  const [finished, setFinished] = useState(false);
  const [refusal, setRefusal] = useState<Refusal | null>(null);
  const [undo, setUndo] = useState<WorkUndo | null>(null);
  const [undoBusy, setUndoBusy] = useState(false);
  const [undoChecking, setUndoChecking] = useState(false);
  const [contactUndoBlocked, setContactUndoBlocked] = useState(false);
  const [undoError, setUndoError] = useState("");
  const activeAuth = useRef<string | null>(null);
  const selectedRow = useRef<HTMLButtonElement>(null);
  const editor = useRef<WorkContactEditorHandle>(null);
  const visited = useRef(new Set<number>());
  const keepUnselected = useRef(false);
  const nextAfterSave = useRef<SavedContinuation | null>(null);
  const undoFlight = useRef(false);
  const undoEpoch = useRef(0);
  const undoRecovery = useRef(false);
  const undoLanding = useRef<number | null>(null);
  const mobileMode = useRef<"list" | "action">(initial.mobile ?? (initial.dealId ? "action" : "list"));
  const historyLocation = useRef(initialHistoryPage);

  const replaceWorkLocation = useCallback((location: WorkQuery, continuation?: SavedContinuation) => {
    if (window.location.pathname !== "/crm/work") return;
    window.history.replaceState(
      continuation ? { salesWorkContinuation: continuation } : null, "",
      workPath({ ...location, historyPage: historyLocation.current }),
    );
  }, []);

  const clearContinuation = useCallback(() => {
    nextAfterSave.current = null;
    if (window.history.state?.salesWorkContinuation) window.history.replaceState(null, "", window.location.href);
  }, []);

  const showHistory = useCallback((page?: number) => {
    historyLocation.current = page;
    setHistoryOpen(page !== undefined);
    if (page !== undefined) setHistoryPage(page);
    setHistory(null);
    setHistoryError("");
    const location = workQueryFromParams(new URLSearchParams(window.location.search));
    replaceWorkLocation(location, readContinuation(activeAuth.current, location) ?? undefined);
  }, [replaceWorkLocation]);

  const reportDraft = useCallback((context: WorkDraftContext, outcome: WorkOutcome | null) => {
    if (activeAuth.current !== captureAuthGeneration()) return;
    setQueue((current) => {
      if (!current || !sameWorkScope(current, context) || current.date !== context.work_day) return current;
      const row = current.rows.find((deal) => deal.deal_id === context.deal_id);
      if (!row || (row.draft_outcome ?? null) === outcome) return current;
      return { ...current, rows: current.rows.map((deal) => deal === row ? { ...deal, draft_outcome: outcome } : deal) };
    });
  }, []);

  useEffect(() => {
    if (search.trim() === query.search) return;
    let cancelled = false;
    const timer = window.setTimeout(() => void (async () => {
      if (editor.current && !await editor.current.flushDraft()) return;
      if (cancelled) return;
      setLoading(true); setSelectedId(null); setMissing(false); setMobileAction(false); setNotice(""); setFinished(false);
      mobileMode.current = "list";
      visited.current.clear();
      keepUnselected.current = false;
      clearContinuation();
      setQuery({ view: query.view, page: 1, search: search.trim() });
    })(), 250);
    return () => { cancelled = true; window.clearTimeout(timer); };
  }, [clearContinuation, query.search, query.view, search]);

  useEffect(() => {
    let active = true;
    let generation = 0;
    const auth = captureAuthGeneration();
    activeAuth.current = auth;
    const invalidate = () => {
      generation += 1;
      clearContinuation();
      setRefusal(null);
      undoEpoch.current += 1;
      undoRecovery.current = false;
      setUndo(null);
      setUndoChecking(false);
      setUndoError("");
      setQueue(null);
      showHistory();
      setHistoryPage(1);
      setSelectedId(null);
      setRecoveryDeal(null);
      setLoading(false);
      setError("Сеанс или юрлицо изменились. Откройте очередь заново.");
    };
    const onStorage = (event: StorageEvent) => {
      if (event.key === INSTALLATION_STORAGE_KEY || event.key === null) invalidate();
    };
    const onFocus = () => { if (captureAuthGeneration() !== auth) invalidate(); };
    const next = nextAfterSave.current;
    const postSave = next?.auth === auth && next.query === query ? next : readContinuation(auth, query);
    if (postSave) {
      visited.current = new Set(postSave.visited);
      setNotice("Результат сохранён.");
    }
    const load = postSave
      ? workSuccessor(postSave.query, postSave.visited, postSave)
      : workQueue(query);
    void load.then(async (data) => {
      if (!active || generation) return;
      if (captureAuthGeneration() !== auth) { invalidate(); return; }
      if (data.view !== query.view || data.page_size !== 50 || !Array.isArray(data.rows)) {
        throw new Error("Сервер не подтвердил состав очереди.");
      }
      if (postSave && (!sameWorkScope(data, postSave) || data.employee_id !== postSave.employee_id || data.date !== postSave.date)) {
        invalidate();
        return;
      }
      if (undoLanding.current !== null && undoLanding.current === query.dealId) {
        undoLanding.current = null;
        if (!data.located_deal_id && data.alternate_location) {
          setQuery({ ...query, ...data.alternate_location });
          return;
        }
      }
      let recovered: WorkDeal | null = null;
      if (auth && query.dealId && !postSave && !data.located_deal_id && data.alternate_location) {
        const dealId = query.dealId;
        try {
          const context = await workDrafts(dealId, data, data.date);
          if (!active || generation) return;
          if (auth !== captureAuthGeneration()) { invalidate(); return; }
          if (hasPendingWorkContact(context, auth)) {
            const alternate = await workQueue({ ...query, ...data.alternate_location });
            if (!active || generation) return;
            if (auth !== captureAuthGeneration()) { invalidate(); return; }
            if (sameWorkScope(alternate, data) && alternate.employee_id === data.employee_id
                && alternate.date === data.date && alternate.located_deal_id === dealId) {
              recovered = alternate.rows.find((row) => row.deal_id === dealId) ?? null;
            }
          }
        } catch {
          // The ordinary queue and its explicit alternate link remain available.
        }
        if (!active || generation) return;
        if (auth !== captureAuthGeneration()) { invalidate(); return; }
      }
      const exact = query.dealId ? data.located_deal_id ?? (postSave ? data.successor?.deal_id : null)
        : keepUnselected.current ? null : data.rows[0]?.deal_id;
      const id = recovered?.deal_id ?? (exact && data.rows.some((row) => row.deal_id === exact) ? exact : null);
      if (postSave && id === null) {
        keepUnselected.current = true;
        setFinished(true);
        mobileMode.current = "list";
        setMobileAction(false);
      }
      setQueue(data);
      setSelectedId(id);
      setRecoveryDeal(recovered);
      setMissing(Boolean(!postSave && query.dealId && !id));
      setRefusal(readRefusal(auth, postSave ? id ?? undefined : query.dealId, data));
      setError("");
      replaceWorkLocation({
        ...query, page: data.page, dealId: id ?? (postSave ? undefined : query.dealId), mobile: mobileMode.current,
      });
      if (postSave) nextAfterSave.current = null;
    }).catch((reason: unknown) => {
      if (!active || generation) return;
      setQueue(null);
      setSelectedId(null);
      setError(reason instanceof Error ? reason.message : "Не удалось загрузить очередь.");
    }).finally(() => { if (active && !generation) setLoading(false); });
    window.addEventListener(INSTALLATION_CHANGED, invalidate);
    window.addEventListener("storage", onStorage);
    window.addEventListener("focus", onFocus);
    return () => {
      active = false;
      window.removeEventListener(INSTALLATION_CHANGED, invalidate);
      window.removeEventListener("storage", onStorage);
      window.removeEventListener("focus", onFocus);
    };
  }, [attempt, clearContinuation, query, replaceWorkLocation, showHistory]);

  const organizationId = queue?.organization_id;
  const installationRevision = queue?.installation_revision;
  const workDay = queue?.date;
  useEffect(() => {
    if (!organizationId || !installationRevision || !workDay) return;
    let active = true;
    let sequence = 0;
    const auth = activeAuth.current;
    const refreshUndo = async () => {
      if (undoFlight.current || undoRecovery.current || auth !== captureAuthGeneration()) return;
      const call = ++sequence;
      const epoch = undoEpoch.current;
      setUndoChecking(true);
      try {
        const data = await workHistory(1);
        if (!active || call !== sequence || epoch !== undoEpoch.current || auth !== captureAuthGeneration()
            || data.organization_id !== organizationId || data.installation_revision !== installationRevision) return;
        const latest = data.rows.find((row) => row.can_undo);
        if (!latest || latest.work_day !== workDay || !data.principal) {
          setUndo(null);
          return;
        }
        const dealLabel = [latest.client, latest.deal_number].filter(Boolean).join(" · ");
        setUndo(describeWorkUndo({
          organization_id: organizationId, installation_revision: installationRevision,
          deal_id: latest.deal_id, request_key: latest.request_key, expected_principal: data.principal,
          kind: latest.contact.outcome === "refusal" ? "refusals" : undefined,
        }, dealLabel, latest.contact.outcome));
      } catch { /* Preserve the named target if the history request could not be confirmed. */ }
      finally { if (active && call === sequence) setUndoChecking(false); }
    };
    void refreshUndo();
    window.addEventListener("focus", refreshUndo);
    return () => { active = false; window.removeEventListener("focus", refreshUndo); };
  }, [organizationId, installationRevision, workDay]);

  useEffect(() => {
    if (!historyOpen || !queue) return;
    let active = true;
    const auth = activeAuth.current;
    void workHistory(historyPage).then((data) => {
      if (!active || auth !== captureAuthGeneration()) return;
      if (!sameWorkScope(data, queue)) throw new Error("Юрлицо изменилось. Перечитайте очередь.");
      const last = Math.max(1, Math.ceil(data.total / data.page_size));
      if (historyPage > last) {
        showHistory(last);
        return;
      }
      setHistory(data);
      setHistoryError("");
    }).catch((reason: unknown) => {
      if (!active) return;
      setHistory(null);
      setHistoryError(reason instanceof Error ? reason.message : "Не удалось загрузить историю.");
    });
    return () => { active = false; };
  }, [historyOpen, historyPage, queue, showHistory]);

  useEffect(() => { selectedRow.current?.scrollIntoView?.({ block: "nearest" }); }, [selectedId]);

  const selected = queue?.rows.find((row) => row.deal_id === selectedId)
    ?? (recoveryDeal?.deal_id === selectedId ? recoveryDeal : null);
  async function navigate(next: WorkQuery) {
    if (editor.current && !await editor.current.flushDraft()) return;
    if (query.view !== next.view || query.search !== next.search) visited.current.clear();
    setRefusal(null);
    keepUnselected.current = false;
    clearContinuation();
    mobileMode.current = next.dealId ? "action" : "list";
    setNotice(""); setFinished(false); setMobileAction(mobileMode.current === "action");
    setLoading(true);
    setMissing(false);
    setSelectedId(null);
    setQuery(next);
  }
  async function select(dealId: number) {
    if (!queue || (editor.current && !await editor.current.flushDraft())) return;
    setRefusal(null);
    setMissing(false);
    setNotice(""); setFinished(false);
    setSelectedId(dealId);
    mobileMode.current = "action";
    setMobileAction(true);
    replaceWorkLocation({ ...query, page: queue.page, dealId, mobile: "action" });
  }
  function showList() {
    setRefusal(null);
    mobileMode.current = "list";
    setMobileAction(false);
    replaceWorkLocation({
      ...query, page: queue?.page ?? query.page, dealId: selectedId ?? query.dealId, mobile: "list",
    });
  }
  async function openCard(dealId: number, invoice?: WorkInvoiceTarget) {
    if (!queue || (editor.current && !await editor.current.flushDraft())) return;
    const href = openWorkDeal({ ...query, page: queue.page, dealId, mobile: "action" }, invoice);
    if (href) router.push(href);
    else setError("Не удалось подготовить возврат в очередь в этой вкладке.");
  }

  async function successor() {
    if (!queue || !selected) throw new Error("Выберите сделку.");
    const result = await workSuccessor({ ...query, page: queue.page, dealId: selected.deal_id }, [...visited.current].slice(-10000));
    if (!sameWorkScope(result, queue) || result.employee_id !== queue.employee_id || result.located_deal_id !== selected.deal_id) {
      throw new Error("Сделка вышла из списка. Перечитайте очередь.");
    }
    return result.successor && { ...result.successor, order: result.successor_order };
  }

  function afterSave(next: WorkQueue["successor"], dealId: number, savedUndo?: WorkUndo) {
    if (!queue || !dealId) return;
    setRefusal(null);
    undoEpoch.current += 1;
    undoRecovery.current = false;
    setUndo(savedUndo ?? null);
    setUndoError("");
    visited.current.add(dealId);
    keepUnselected.current = !next;
    mobileMode.current = next ? "action" : "list";
    const followingQuery = { ...query, page: next?.page ?? queue.page, dealId: next?.deal_id, mobile: mobileMode.current };
    nextAfterSave.current = next && {
      auth: activeAuth.current,
      query: { ...followingQuery, dealId: next.deal_id },
      organization_id: queue.organization_id, installation_revision: queue.installation_revision,
      employee_id: queue.employee_id, date: queue.date, order: next.order,
      visited: [...visited.current].slice(-10000),
    };
    replaceWorkLocation(followingQuery, nextAfterSave.current ?? undefined);
    setMobileAction(Boolean(next));
    setNotice("Результат сохранён.");
    setFinished(!next);
    setLoading(true);
    setMissing(false);
    setSelectedId(null);
    setQuery(nextAfterSave.current?.query ?? followingQuery);
  }

  async function undoLatest() {
    const auth = activeAuth.current;
    if (undoFlight.current || undoChecking || contactUndoBlocked || refusal || editor.current?.hasUnconfirmedResult()
        || !undo || !queue || !sameWorkScope(undo.target, queue)
        || !auth || auth !== captureAuthGeneration()) return;
    undoFlight.current = true;
    setUndoBusy(true);
    setUndoError("");
    try {
      if (editor.current && !await editor.current.flushDraft()) return;
      if (auth !== captureAuthGeneration() || editor.current?.hasUnconfirmedResult()) return;
      undoEpoch.current += 1;
      undoRecovery.current = true;
      const result = await undoWorkContact(undo.target);
      if (auth !== captureAuthGeneration()) return;
      undoRecovery.current = false;
      visited.current.clear();
      keepUnselected.current = false;
      undoLanding.current = result.deal_id;
      mobileMode.current = "action";
      setMobileAction(true);
      setUndo(null);
      setNotice("Последнее действие отменено. Черновик восстановлен.");
      setFinished(false);
      showHistory();
      setSearch("");
      setMissing(false);
      setSelectedId(null);
      setLoading(true);
      setQuery({ view: "todo", page: 1, search: "", dealId: result.deal_id });
    } catch (reason: unknown) {
      if (auth === captureAuthGeneration()) {
        if (reason instanceof SalesWorkError && (reason.status === 404 || reason.status === 409)) {
          undoRecovery.current = false;
          setUndo(null);
        }
        setUndoError(reason instanceof Error ? reason.message : "Не удалось подтвердить отмену.");
      }
    } finally {
      undoFlight.current = false;
      setUndoBusy(false);
    }
  }

  async function openRefusal(scope: WorkDraftContext) {
    const auth = captureAuthGeneration();
    if (!auth || !queue || !selected || scope.deal_id !== selected.deal_id || !sameWorkScope(scope, queue)) return;
    try {
      if (editor.current && !await editor.current.flushDraft()) return;
      const next = await successor();
      if (auth !== activeAuth.current || auth !== captureAuthGeneration()) return;
      const saved: Refusal = {
        scope: {
          deal_id: scope.deal_id, organization_id: scope.organization_id, installation_revision: scope.installation_revision,
          principal: scope.principal, work_day: scope.work_day,
        },
        next, auth, label: `${selected.client || selected.title} · ${selected.deal_number}`,
        form: readRefusal(auth, scope.deal_id, queue, true)?.form,
      };
      sessionStorage.setItem(refusalKey(auth, scope.deal_id), JSON.stringify(saved));
      setRefusal(saved);
    } catch (reason: unknown) {
      setError(reason instanceof Error ? reason.message : "Не удалось открыть отказ из очереди.");
    }
  }

  function closeRefusal(forget = false) {
    if (!refusal) return;
    try {
      const key = refusalKey(refusal.auth, refusal.scope.deal_id);
      if (!forget && refusal.form) sessionStorage.setItem(key, JSON.stringify({ ...refusal, open: false }));
      else sessionStorage.removeItem(key);
    }
    catch { /* The saved command can still be verified on return. */ }
    setRefusal(null);
  }

  return <main className="min-h-0 min-w-0 flex-1 scroll-pb-24 overflow-auto bg-canvas p-3 text-ink md:p-5">
    <div className="mx-auto flex min-h-full max-w-[1400px] flex-col gap-3">
      <header className="flex flex-wrap items-center gap-2">
        <h1 className="mr-auto text-xl font-bold">Моя работа</h1>
        <button className={button} aria-pressed={historyOpen} onClick={async () => {
          if (editor.current && !await editor.current.flushDraft()) return;
          showHistory(historyOpen ? undefined : historyPage);
        }}>
          {historyOpen ? "К очереди" : "История контактов"}
        </button>
        <Link className={button} href="/crm/deals">К сделкам</Link>
      </header>
      {queue && <div className="flex flex-wrap gap-x-5 gap-y-1 rounded-lg border border-line bg-surface px-3 py-2 text-sm">
        <span>{workDate(queue.date)} · Минск</span>
        <span>Связаться {queue.todo}</span><span>Запланировано {queue.planned}</span>
        <span>Контакты разобраны {queue.handled_today}</span>
      </div>}
      {error && <div role="alert" className="rounded-lg border border-line bg-surface p-3">{error}
        <button className={`${button} ml-2`} onClick={() => { setLoading(true); setAttempt((value) => value + 1); }}>Повторить</button>
      </div>}
      {(notice || undo) && <div role="status" className="flex flex-wrap items-center gap-2 rounded-lg border border-line bg-surface p-2">
        {notice && <span>{notice}</span>}
        {undo && <span className="min-w-0 break-words text-sm">Отмена результата — {undo.label}</span>}
        {undo && <button className={button} disabled={undoBusy || undoChecking || loading || contactUndoBlocked || !!refusal} onClick={() => void undoLatest()}>
          {undoBusy ? "Проверяем отмену…" : "Отменить последнее"}
        </button>}
        {finished && <button className={button} onClick={() => { setSearch(""); void navigate({ view: "todo", page: 1, search: "" }); }}>Продолжить общую очередь</button>}
      </div>}
      {undoError && <p role="alert" className="text-sm text-red-700">{undoError}</p>}
      {historyOpen ? <section aria-label="История контактов" className="rounded-xl border border-line bg-surface p-3">
        {historyError && <p role="alert">{historyError}</p>}
        {!history && !historyError && <p role="status">Загрузка истории…</p>}
        {history && <>
          {!history.rows.length && <p>Сохранённых контактов пока нет.</p>}
          <ul className="divide-y divide-line">{history.rows.map((row) => <li key={`${row.contact.outcome}:${row.request_key}`} className="py-3">
            <strong>{row.client} · {row.deal_number}</strong>
            <p className="text-sm text-muted">{contactLabels[row.contact.outcome]} · {formatMinskDeadline(row.saved_at, true)} · {row.saved_by}</p>
            {row.undone_at && <p className="text-sm font-semibold">Отменено · {formatMinskDeadline(row.undone_at, true)}</p>}
            {row.contact.outcome === "refusal" && <p className="mt-1 break-words">{row.contact.reason}</p>}
            {row.contact.note && <p className="mt-1 break-words">{row.contact.note}</p>}
            {row.next_step && row.next_step_due && <p className="text-sm">{row.next_step} · {formatMinskDeadline(row.next_step_due, true)}</p>}
            {row.contact.outcome === "promise" && <p className="text-sm">Обещание {row.contact.amount} {row.contact.currency} к {workDate(row.contact.promised_on)}</p>}
          </li>)}</ul>
          <WorkPages page={history.page} total={history.total} pageSize={history.page_size} go={showHistory} />
        </>}
      </section> : <div className="grid min-h-0 flex-1 gap-3 lg:grid-cols-[minmax(275px,340px)_minmax(0,1fr)]">
        <section aria-label="Очередь продавца" className={`${mobileAction ? "hidden lg:flex" : "flex"} min-w-0 flex-col rounded-xl border border-line bg-surface`}>
          <div className="space-y-2 border-b border-line p-3">
            <div className="flex flex-wrap gap-2">
              <button aria-pressed={query.view === "todo"} className={button} onClick={() => void navigate({ view: "todo", page: 1, search: search.trim() })}>Связаться</button>
              <button aria-pressed={query.view === "planned"} className={button} onClick={() => void navigate({ view: "planned", page: 1, search: search.trim() })}>Запланировано</button>
              {queue && <button className={button} onClick={() => { setSearch(""); void navigate({ view: "planned", page: 1, search: "" }); }}>На сегодня {queue.planned_today}</button>}
            </div>
            <input aria-label="Поиск по клиенту, сделке или счёту" value={search} maxLength={120}
              placeholder="Клиент, сделка или счёт" onChange={(event) => setSearch(event.currentTarget.value)}
              className="w-full rounded-lg border border-line bg-canvas p-2 text-sm" />
            {queue && !loading && <p className="text-sm text-muted">{queue.total
              ? `${(queue.page - 1) * queue.page_size + 1}–${(queue.page - 1) * queue.page_size + queue.rows.length} из ${queue.total}`
              : (query.search ? "Ничего не найдено" : "Клиентов в этом списке нет")}</p>}
          </div>
          {loading && <p role="status" className="p-3 text-sm">Загрузка очереди…</p>}
          {queue && !loading && <>
            <ul className="max-h-[53dvh] min-h-0 divide-y divide-line overflow-auto">
              {queue.rows.map((deal) => <li key={deal.deal_id}>
                <button type="button" ref={deal.deal_id === selectedId ? selectedRow : undefined} aria-pressed={deal.deal_id === selectedId}
                  className={`block w-full break-words px-3 py-2 text-left hover:bg-sunken ${deal.deal_id === selectedId ? "bg-accent-soft" : ""}`}
                  onClick={() => void select(deal.deal_id)}>
                  <strong>{deal.client || deal.title}</strong>
                  <span className="block text-xs text-muted">{deal.deal_number} · {deal.stage_title}</span>
                  <span className="block text-sm">{stepReason(deal)}</span>
                  {deal.next_step_due && <span className="block text-xs text-muted">{formatMinskDeadline(deal.next_step_due)}</span>}
                  {deal.draft_outcome && <span className="mt-1 inline-block rounded bg-accent-soft px-1.5 py-0.5 text-xs font-medium text-accent-ink">
                    Черновик · {contactLabels[deal.draft_outcome]}
                  </span>}
                </button>
              </li>)}
            </ul>
            <WorkPages page={queue.page} total={queue.total} pageSize={queue.page_size}
              go={(page) => void navigate({ view: query.view, search: query.search, page })} />
          </>}
        </section>
        <section aria-label="Выбранная сделка" className={`${mobileAction || missing ? "block" : "hidden lg:block"} min-w-0 rounded-xl border border-line bg-surface p-3 md:p-4`}>
          <button className={`${button} mb-3 lg:hidden`} onClick={showList}>К списку</button>
          {missing && queue ? <div className="space-y-3">
            <p>Выбранной сделки больше нет в этом списке.</p>
            {queue.alternate_location && <button className={button} onClick={() => void navigate({ ...query, ...queue.alternate_location })}>Открыть эту сделку</button>}
            <button className={button} onClick={() => { setMissing(false); showList(); }}>Выбрать клиента из списка</button>
          </div> : selected && queue && !loading ? <div className="space-y-4">
            <div className="flex flex-wrap items-start justify-between gap-2">
              <div className="min-w-0"><h2 className="break-words text-lg font-bold">{selected.client || selected.title}</h2>
                <p className="text-sm text-muted">{selected.deal_number} · {selected.stage_title}</p></div>
              <button className={button} onClick={() => void openCard(selected.deal_id)}>Открыть 360</button>
            </div>
            <WorkInvoices deal={selected} queue={queue} />
            <div className="rounded-lg bg-sunken p-3 text-sm">
              <strong>Текущий шаг</strong>
              <p>{selected.next_step ?? "Пока не запланирован"}{selected.next_step_due && ` · ${formatMinskDeadline(selected.next_step_due)}`}</p>
              {selected.next_step_task?.assignee_name && <p>Исполнитель {selected.next_step_task.assignee_name}</p>}
            </div>
            <SalesWorkContactEditor key={`${queue.organization_id}:${queue.installation_revision}:${queue.date}:${selected.deal_id}`}
              ref={editor} deal={selected} queue={queue} next={successor}
              saved={(next, command) => afterSave(next, command.deal_id, describeWorkUndo(
                command, `${selected.client || selected.title} · ${selected.deal_number}`, command.contact.outcome,
              ))}
               reportDraft={reportDraft} reportUndoBlocked={setContactUndoBlocked} refusal={(scope) => void openRefusal(scope)} />
          </div> : !loading && <p className="text-sm text-muted">Выберите клиента из списка.</p>}
        </section>
      </div>}
      {refusal && queue && !loading && !historyOpen
        && (refusal.scope.deal_id === selectedId || (missing && refusal.scope.deal_id === query.dealId))
        && queue.date === refusal.scope.work_day && sameWorkScope(queue, refusal.scope) &&
        <LoseDealModal dealId={String(refusal.scope.deal_id)} dealLabel={refusal.label}
          onCancel={() => closeRefusal()} onFinalized={(_, record) => {
            if (refusal.auth !== captureAuthGeneration()) return;
            closeRefusal(true);
            const scope = refusal.scope;
            afterSave(refusal.next, scope.deal_id, record.command.work?.draft ? describeWorkUndo({
              deal_id: scope.deal_id, organization_id: scope.organization_id, installation_revision: scope.installation_revision,
              expected_principal: scope.principal, request_key: record.request_id, kind: "refusals",
            }, refusal.label, "refusal") : undefined);
          }}
          work={{
            organizationId: refusal.scope.organization_id,
            workDay: refusal.scope.work_day,
            identity: { principal: refusal.scope.principal, installation_revision: refusal.scope.installation_revision },
            onReview: (documentId) => void openCard(refusal.scope.deal_id, documentId === undefined ? undefined : {
              organizationId: refusal.scope.organization_id, documentId,
            }),
            form: refusal.form,
            rememberForm: (form) => {
              if (refusal.auth !== captureAuthGeneration()) return;
              const saved = { ...refusal, form };
              try { sessionStorage.setItem(refusalKey(saved.auth, saved.scope.deal_id), JSON.stringify(saved)); }
              catch { /* The edit remains in the current form. */ }
              setRefusal(saved);
            },
          }} />}
    </div>
  </main>;
}
