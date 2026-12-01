"use client";

import { InvoiceCatalogAdmissionError, useDealCatalogWorkflow } from "./deal-catalog-workflow";
import type { InvoiceOwnerLease } from "@/lib/invoice-issuance-api";
import { DocumentVersions } from "@/components/document-versions";
import { DealDocumentCard, sameDocumentBasis } from "@/components/deal-document-card";
import { DealContractPrepare } from "@/components/deal-contract-prepare";
import { Card, CardBody, CardHeader } from "@/components/ui/card";
import { captureAuthGeneration } from "@/lib/auth-generation";

import { Check, FileText, Plus, X } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createDocumentResult, type DealDoc, type DocumentCreateOptions, decideDocument, fetchDocuments } from "@/lib/api";

const KINDS = [
  { value: "invoice", label: "Счёт" },
  { value: "contract", label: "Договор" },
  { value: "order", label: "Заказ" },
];

const KIND_LABEL: Record<string, string> = {
  invoice: "Счёт",
  contract: "Договор",
  order: "Заказ",
};

const STATUS: Record<string, { label: string; cls: string }> = {
  issued: { label: "Выпущен", cls: "bg-emerald-50 text-emerald-600" },
  draft: { label: "Черновик", cls: "bg-sunken text-muted" },
  pending_approval: { label: "На согласовании", cls: "bg-amber-50 text-amber-600" },
  posted: { label: "Выпущен в ERP", cls: "bg-emerald-50 text-emerald-600" },
  paid: { label: "Оплачен", cls: "bg-emerald-50 text-emerald-600" },
  rejected: { label: "Отклонён", cls: "bg-red-50 text-red-600" },
  cancelled: { label: "Аннулирован", cls: "bg-red-50 text-red-600" },
};

type DocumentDecisionReadback = { doc: DealDoc; settled: boolean };

// SALES-51: срок действия счёта и бейдж резерва (горящий = ≤1 дня до аннулирования).
function fmtDate(iso: string): string {
  const [y, m, d] = iso.split("-");
  return `${d}.${m}.${y}`;
}

function daysUntil(iso: string): number {
  const target = new Date(`${iso}T00:00:00`);
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  return Math.round((target.getTime() - today.getTime()) / 86_400_000);
}

function reserveBadge(d: DealDoc): { label: string; cls: string } | null {
  if (d.kind === "invoice" && d.reserve_mode === "on_order" && d.reserve_status === "unreserved")
    return { label: "Под заказ — товар не зарезервирован", cls: "bg-amber-50 text-amber-700" };
  if (d.reserve_status === "reserved" && d.valid_until) {
    const days = daysUntil(d.valid_until);
    const left =
      days < 0 ? "просрочен" : days === 0 ? "сегодня" : days === 1 ? "завтра" : `${days} дн.`;
    const cls = days <= 1 ? "bg-red-50 text-red-600" : "bg-sky-50 text-sky-600";
    return { label: `В резерве · до ${fmtDate(d.valid_until)} · ${left}`, cls };
  }
  if (d.reserve_status === "consumed")
    return { label: "Резерв использован при отгрузке", cls: "bg-emerald-50 text-emerald-600" };
  if (d.reserve_status === "released")
    return { label: "Резерв снят", cls: "bg-sunken text-muted" };
  return null;
}

function moneyCents(value: unknown): bigint | null {
  if (typeof value !== "string" || !/^(?:0|[1-9][0-9]*)(?:\.[0-9]{1,2})?$/.test(value)
    || /[^0-9.]/.test(value)) return null;
  const [whole, fraction = ""] = value.split(".");
  const cents = BigInt(whole) * 100n + BigInt(fraction.padEnd(2, "0"));
  return cents <= BigInt(Number.MAX_SAFE_INTEGER) ? cents : null;
}

function originalMoney(value: unknown, dealId: string, doc: DealDoc) {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("Missing invoice original");
  const snapshot = value as Record<string, unknown>;
  const cents = moneyCents(snapshot.amount);
  if (snapshot.schema_version !== 1 || snapshot.document_id !== doc.id || String(snapshot.deal_id) !== dealId
    || snapshot.kind !== "invoice" || snapshot.number !== doc.number || snapshot.version !== (doc.version ?? 1)
    || cents === null || cents !== moneyCents(String(doc.amount))
    || typeof snapshot.currency !== "string" || snapshot.currency.length !== 3 || /[^A-Z]/.test(snapshot.currency)
    || !Array.isArray(snapshot.items) || snapshot.items.length === 0
    || snapshot.items.some(item => !item || typeof item !== "object" || item.currency !== snapshot.currency)) {
    throw new Error("Invoice original does not match the current document");
  }
  const organizationId = typeof snapshot.organization_id === "number"
    && Number.isSafeInteger(snapshot.organization_id) && snapshot.organization_id > 0
    ? snapshot.organization_id : null;
  return { cents, currency: snapshot.currency, organizationId };
}

type PaymentDisplay =
  | { kind: "byn"; paid: string; remaining: string }
  | {
    kind: "foreign";
    currency: string;
    received: string | null;
    issued: string | null;
    advance: string | null;
    returnDue: string | null;
    returnPaid: string | null;
    status: "confirmed" | "no_confirmed_payments" | "reconciliation_required";
  };
type VerifiedInvoiceMoney = {
  request: number;
  doc: DealDoc;
  label: string;
  currency: string;
  payment: PaymentDisplay | null;
  debt: string | null;
};

function moneyLabel(cents: bigint, currency: string): string {
  const whole = new Intl.NumberFormat("ru-RU").format(cents / 100n);
  const fraction = String(cents % 100n).padStart(2, "0").replace(/0+$/, "");
  return `${whole}${fraction ? `,${fraction}` : ""} ${currency}`;
}

function bynPaymentDisplay(value: unknown, org: number, doc: DealDoc, invoiceCents: bigint): PaymentDisplay | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const summary = value as Record<string, unknown>;
  if (summary.organization_id !== org || summary.document_id !== doc.id
    || summary.document_version !== (doc.version ?? 1) || summary.currency !== "BYN") return null;
  if (summary.status === "reconciliation_required") {
    return { kind: "byn", paid: "Сверяет бухгалтерия", remaining: "Нет данных" };
  }
  if (summary.status === "no_confirmed_payments") {
    return { kind: "byn", paid: "Оплаты не подтверждены", remaining: "Нет данных" };
  }
  if (summary.status !== "confirmed") return null;
  const received = moneyCents(summary.received);
  const refunded = moneyCents(summary.refunded);
  const paid = moneyCents(summary.net_received);
  if (received === null || refunded === null || paid === null || received - refunded !== paid) return null;
  return { kind: "byn", paid: moneyLabel(paid, "BYN"),
    remaining: moneyLabel(paid < invoiceCents ? invoiceCents - paid : 0n, "BYN") };
}

function amountInCurrency(value: unknown, currency: string): string | null {
  const cents = moneyCents(value);
  return cents === null ? null : moneyLabel(cents, currency);
}

function foreignPaymentDisplay(value: unknown, org: number, doc: DealDoc, currency: string): PaymentDisplay | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const summary = value as Record<string, unknown>;
  if (summary.organization_id !== org || summary.document_id !== doc.id
    || summary.document_version !== (doc.version ?? 1) || summary.currency !== currency
    || !["USD", "EUR"].includes(currency)) return null;
  const status = summary.status;
  if (status !== "confirmed" && status !== "no_confirmed_payments" && status !== "reconciliation_required") return null;
  if (status === "reconciliation_required") {
    return { kind: "foreign", currency, received: null, issued: null, advance: null, returnDue: null, returnPaid: null, status };
  }
  const received = amountInCurrency(summary.received, currency);
  if (status === "confirmed") {
    const receivedCents = moneyCents(summary.received);
    const refundedCents = moneyCents(summary.refunded);
    const netReceivedCents = moneyCents(summary.net_received);
    if (receivedCents === null || refundedCents === null || netReceivedCents === null
      || receivedCents - refundedCents !== netReceivedCents) return null;
  }
  return {
    kind: "foreign",
    currency,
    received: status === "no_confirmed_payments" ? "Оплаты не подтверждены" : received,
    issued: amountInCurrency(summary.issued_gross, currency),
    advance: amountInCurrency(summary.advance_balance, currency),
    returnDue: amountInCurrency(summary.return_due, currency),
    returnPaid: amountInCurrency(summary.return_paid, currency),
    status,
  };
}

function foreignReceivableDisplay(value: unknown, org: number, doc: DealDoc, currency: string): string | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const receivable = value as Record<string, unknown>;
  if (receivable.organization_id !== org || receivable.document_id !== doc.id
    || receivable.document_version !== (doc.version ?? 1) || receivable.currency !== currency) return null;
  if (receivable.status === "no_posted_receivable") {
    return receivable.amount === null ? "Нет проведённого долга" : null;
  }
  if (receivable.status === "reconciliation_required" || receivable.status === "invoice_unavailable") return "Сверяет бухгалтерия";
  if (receivable.status !== "open" && receivable.status !== "settled") return null;
  const amount = moneyCents(receivable.amount);
  if (amount === null || (receivable.status === "settled" && amount !== 0n)) return null;
  return moneyLabel(amount, currency);
}

function activeInvoices(documents: DealDoc[]) {
  return documents.filter((doc) => doc.kind === "invoice"
    && ["issued", "posted", "paid"].includes(doc.status) && !doc.superseded_by_id);
}

function InvoiceMoney({ dealId, items, request }: { dealId: string; items: DealDoc[]; request: number | null }) {
  const current = activeInvoices(items);
  const [selectedInvoiceId, setSelectedInvoiceId] = useState<number | null>(null);
  const candidate = current.length === 1 ? current[0]
    : current.find(invoice => invoice.id === selectedInvoiceId) ?? null;
  const original = candidate?.original_state === "issued"
    && typeof candidate.amount === "number" && Number.isFinite(candidate.amount) && candidate.amount >= 0
    && Number.isSafeInteger(candidate.id) && candidate.id > 0
    ? candidate : null;
  const [verified, setVerified] = useState<VerifiedInvoiceMoney | null>(null);
  useEffect(() => {
    if (!original || request === null) return;
    const verifiedRequest = request;
    const documentBasis = original;
    const authGeneration = captureAuthGeneration();
    let active = true;
    const controller = new AbortController();
    const current = () => active && !controller.signal.aborted && captureAuthGeneration() === authGeneration;
    const deadline = setTimeout(() => {
      controller.abort();
      if (active && captureAuthGeneration() !== authGeneration) setVerified(null);
    }, 10_000);

    async function readMoney() {
      let next: VerifiedInvoiceMoney | null = null;
      const publish = (value: VerifiedInvoiceMoney) => {
        if (!current()) return;
        next = value;
        setVerified(value);
      };
      try {
        const read = {
          method: "GET", cache: "no-store", credentials: "same-origin", mode: "same-origin",
          redirect: "error", signal: controller.signal,
        } as const;
        // The saved original confirms the invoice currency and scope on every read.
        const response = await fetch(`/api/sales/documents/${documentBasis.id}/snapshot`, read);
        if (!current() || !response.ok || response.redirected
          || response.headers.get("cache-control") !== "private, no-store") return;
        const money = originalMoney(await response.json(), dealId, documentBasis);
        if (!current()) return;
        const invoice = {
          request: verifiedRequest, doc: documentBasis, label: moneyLabel(money.cents, money.currency), currency: money.currency,
          payment: null, debt: null,
        };
        publish(invoice);
        const organizationId = money.organizationId;
        if (organizationId === null) return;
        if (money.currency === "BYN") {
          const summary = await fetch(
            `/api/sales/organizations/${organizationId}/invoices/${documentBasis.id}/payment-summary`, read,
          );
          if (!current() || !summary.ok || summary.redirected
            || summary.headers.get("cache-control") !== "private, no-store") return;
          const summaryValue: unknown = await summary.json();
          const payment = bynPaymentDisplay(summaryValue, organizationId, documentBasis, money.cents);
          publish({ ...invoice, payment });
          return;
        }
        if (money.currency !== "USD" && money.currency !== "EUR") return;
        const base = `/api/sales/organizations/${organizationId}/invoices/${documentBasis.id}`;
        const readForeign = async (path: string): Promise<unknown> => {
          const response = await fetch(`${base}/${path}`, read);
          return current() && response.ok && !response.redirected
            && response.headers.get("cache-control") === "private, no-store" ? response.json() : null;
        };
        await Promise.allSettled([
          readForeign("payment-summary").then(value => {
            const payment = foreignPaymentDisplay(value, organizationId, documentBasis, money.currency);
            publish({ ...(next ?? invoice), payment });
          }),
          readForeign("posted-receivable").then(value => {
            const debt = foreignReceivableDisplay(value, organizationId, documentBasis, money.currency);
            publish({ ...(next ?? invoice), debt });
          }),
        ]);
      } catch { /* Missing or inaccessible original is unknown, never a guessed BYN amount. */ }
      finally {
        clearTimeout(deadline);
        if (active && captureAuthGeneration() !== authGeneration) setVerified(null);
      }
    }

    void readMoney();
    return () => {
      active = false;
      clearTimeout(deadline);
      controller.abort();
    };
  }, [dealId, original, request]);
  const invoice = original && verified?.request === request && verified.doc === original ? original : null;
  const money = invoice && verified ? verified.label : null;
  const payment = invoice && verified ? verified.payment : null;
  const debt = invoice && verified ? verified.debt : null;
  const currency = invoice && verified ? verified.currency : null;

  return (
    <Card role="region" aria-label="Оплата и деньги">
      <CardHeader><span aria-hidden>💵</span> Оплата и деньги</CardHeader>
      <CardBody>
        {current.length > 1 && <label className="mb-2 block text-[11px] text-muted">
          Счёт
          <select className="mt-1 min-h-10 w-full rounded-[8px] border border-line bg-surface px-3 text-sm"
            value={candidate?.id ?? ""}
            onChange={event => setSelectedInvoiceId(Number(event.target.value) || null)}>
            <option value="">Выберите счёт</option>
            {current.map(doc => <option key={doc.id} value={doc.id}>
              {doc.number} · версия {doc.version ?? 1}
            </option>)}
          </select>
        </label>}
        <dl className="grid grid-cols-2 gap-2.5">
          <div className="col-span-2 rounded-[10px] bg-sunken px-3 py-2.5">
            <dt className="text-[11px] text-muted">Сумма счёта (с НДС)</dt>
            <dd className="mt-0.5 text-[16px] font-extrabold tabular-nums text-ink">
              {money ?? "Нет данных"}
            </dd>
            {invoice && <a className="text-[11px] text-accent-ink underline"
              href={`/api/sales/documents/${invoice.id}/render`} target="_blank" rel="noreferrer">
              Счёт {invoice.number} · версия {invoice.version ?? 1}
            </a>}
            {!invoice && <p className="mt-1 text-[11px] text-muted">
              {current.length > 1 ? "Выберите счёт, чтобы увидеть суммы по нему." : "Сумма выпущенного счёта пока не подтверждена."}
            </p>}
          </div>
          {(!currency || currency === "BYN") && [["Оплачено", payment?.kind === "byn" ? payment.paid : null],
            ["Остаток по счёту", payment?.kind === "byn" ? payment.remaining : null]].map(([label, value]) =>
          <div key={label} className="rounded-[10px] bg-sunken px-3 py-2.5">
            <dt className="text-[11px] text-muted">{label}</dt>
            <dd className="mt-0.5 text-sm font-semibold text-muted">{value ?? "Нет данных"}</dd>
          </div>)}
          {currency !== null && currency !== "BYN" && <>
            {[
              ["Получено от клиента", payment?.kind === "foreign" ? payment.received : null],
              ["Долг за выданный товар", debt],
              ["Выдано по счёту до возвратов", payment?.kind === "foreign" ? payment.issued : null],
              ["Аванс по счёту", payment?.kind === "foreign" ? payment.advance : null],
              ["К возврату клиенту", payment?.kind === "foreign" ? payment.returnDue : null],
              ["Выплачено клиенту", payment?.kind === "foreign" ? payment.returnPaid : null],
            ].map(([label, value]) => <div key={label} className="rounded-[10px] bg-sunken px-3 py-2.5">
              <dt className="text-[11px] text-muted">{label}</dt>
              <dd className="mt-0.5 text-sm font-semibold text-muted">{value ?? "Нет данных"}</dd>
            </div>)}
            {payment?.kind === "foreign" && payment.status === "reconciliation_required" && <p role="status" className="col-span-2 text-xs text-muted">
              Бухгалтерия сверяет валютные операции. Точные суммы пока не подтверждены.
            </p>}
          </>}
        </dl>
      </CardBody>
    </Card>
  );
}

export type DocumentReadiness = {
  ready: boolean;
  canUse: (doc?: DealDoc) => boolean;
  capture: (doc?: DealDoc) => (() => boolean) | null;
  ownerCurrent: () => boolean;
  retain: (doc: DealDoc, owner: object, keep: boolean) => void;
  recordOutcome?: (doc: DealDoc, action: string, outcome: "confirmed" | "unknown", display: boolean) => void;
};

type DealDocumentsProps = { dealId: string; onContractChanged?: () => void; onScopeConfirmed?: () => void };

export function DealDocuments({ dealId, onContractChanged, onScopeConfirmed }: DealDocumentsProps) {
  const [session, setSession] = useState(captureAuthGeneration);
  useEffect(() => {
    const checkSession = () => setSession(captureAuthGeneration());
    window.addEventListener("focus", checkSession);
    document.addEventListener("visibilitychange", checkSession);
    return () => {
      window.removeEventListener("focus", checkSession);
      document.removeEventListener("visibilitychange", checkSession);
    };
  }, []);
  return <DealDocumentsForDeal key={`${dealId}:${session}`} dealId={dealId}
    session={session} onContractChanged={onContractChanged} onScopeConfirmed={onScopeConfirmed} />;
}

function DealDocumentsForDeal({ dealId, session, onContractChanged, onScopeConfirmed }: DealDocumentsProps & { session: string | null }) {
  const catalogWorkflow = useDealCatalogWorkflow();
  const createFlight = useRef<object | null>(null);
  const [documents, setDocuments] = useState<{ dealId: string; items: DealDoc[]; request: number } | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const activeDealId = useRef(dealId);
  const ownerCurrent = useCallback(() => activeDealId.current === dealId
    && captureAuthGeneration() === session, [dealId, session]);
  const loadRequest = useRef(0);
  const readState = useRef<{ ready: boolean; request: number; items: DealDoc[] }>({ ready: false, request: 0, items: [] });
  const retained = useRef(new Map<number, { doc: DealDoc; owners: Set<object> }>());
  const [retainedItems, setRetainedItems] = useState<DealDoc[]>([]);
  const freshItems = documents?.dealId === dealId ? documents.items : [];
  const items = [...freshItems, ...retainedItems.filter(doc => !freshItems.some(current => current.id === doc.id))];
  const ready = !loading && loadError !== dealId && documents?.dealId === dealId;
  const [kind, setKind] = useState(KINDS[0].value);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [contractOpen, setContractOpen] = useState(false);
  const [contractRetry, setContractRetry] = useState<DocumentCreateOptions | null>(null);
  const [onOrder, setOnOrder] = useState(false);
  const selection = useRef({ kind: KINDS[0].value, onOrder: false });
  const invoiceRequestKey = useRef<string | null>(null);
  const decisionReadback = useRef(new Map<number, DocumentDecisionReadback>());
  const [decisions, setDecisions] = useState(new Map<number, DocumentDecisionReadback>());
  const outcomes = useRef(new Map<string, { id: number; outcome: "confirmed" | "unknown" }>());
  const [notices, setNotices] = useState<{ key: string; id: number; outcome: "confirmed" | "unknown" }[]>([]);
  const recordOutcome = useCallback((doc: DealDoc, action: string, outcome: "confirmed" | "unknown", display: boolean) => {
    outcomes.current.set(`${doc.id}:${action}`, { id: doc.id, outcome });
    if (display && ownerCurrent()) {
      setNotices([...outcomes.current].map(([key, value]) => ({ key, ...value })));
      if (doc.kind === "contract" && outcome === "confirmed") onContractChanged?.();
    }
  }, [onContractChanged, ownerCurrent]);
  const retain = useCallback((doc: DealDoc, owner: object, keep: boolean) => {
    if (!ownerCurrent()) return;
    const entry = retained.current.get(doc.id);
    if (keep && !entry?.owners.has(owner)) {
      if (entry) entry.owners.add(owner); else retained.current.set(doc.id, { doc, owners: new Set([owner]) });
    } else if (!keep && entry?.owners.delete(owner)) {
      if (!entry.owners.size) retained.current.delete(doc.id);
    } else return;
    setRetainedItems([...retained.current.values()].map(value => value.doc));
  }, [ownerCurrent]);
  const gates = useMemo(() => {
    const canUse = (doc?: DealDoc) => ownerCurrent() && readState.current.ready && (!doc
      || readState.current.items.some(current => sameDocumentBasis(current, doc)));
    return { ownerCurrent, canUse, retain, recordOutcome, capture: (doc?: DealDoc) => {
      if (!canUse(doc)) return null;
      const request = readState.current.request;
      return () => canUse(doc) && readState.current.request === request;
    } };
  }, [ownerCurrent, retain, recordOutcome]);
  const readiness = useMemo<DocumentReadiness>(() => ({ ...gates, ready }), [gates, ready]);

  const createButton = useRef<HTMLButtonElement>(null);
  const restoreCreateFocus = useRef(false);
  const restoreCreateGuard = useRef<(() => boolean) | null>(null);
  useEffect(() => {
    if (busy || !restoreCreateFocus.current) return;
    restoreCreateFocus.current = false;
    const allowed = restoreCreateGuard.current; restoreCreateGuard.current = null;
    if ((!allowed || allowed()) && document.activeElement === document.body) createButton.current?.focus();
  }, [busy]);
  const refresh = useCallback(async (isCurrent: () => boolean = () => true, signal?: AbortSignal) => {
    if (!ownerCurrent() || !isCurrent()) return;
    const request = ++loadRequest.current;
    const canApply = () => loadRequest.current === request && ownerCurrent() && !signal?.aborted && isCurrent();
    readState.current = { ...readState.current, ready: false, request };
    setLoading(true);
    setLoadError(null);
    try {
      const items = await fetchDocuments(dealId, { throwOnError: true, ...(signal ? { signal } : {}) });
      if (canApply()) {
        readState.current = { ready: true, request, items };
        setDocuments({ dealId, items, request });
        let reconciled = false;
        for (const row of items) {
          const decision = decisionReadback.current.get(row.id);
          if (decision && !decision.settled && ["issued", "posted", "rejected"].includes(row.status)
            && row.kind === decision.doc.kind && row.number === decision.doc.number
            && row.version === decision.doc.version) {
            decisionReadback.current.set(row.id, { ...decision, settled: true });
            reconciled = true;
          }
        }
        if (reconciled) setDecisions(new Map(decisionReadback.current));
      }
    } catch (cause) {
      if (canApply() && cause instanceof Error && ["401", "403", "404"].includes(cause.message)) {
        readState.current = { ready: false, request, items: [] };
        retained.current.clear();
        setRetainedItems([]);
        setDocuments(null);
      }
    } finally {
      if (loadRequest.current === request && ownerCurrent()) {
        if (!readState.current.ready) setLoadError(dealId);
        setLoading(false);
      }
    }
  }, [dealId, ownerCurrent]);

  useEffect(() => {
    activeDealId.current = dealId;
    let returning = true;
    let foregroundRead: AbortController | null = null;
    const markAway = () => { returning = true; };
    const refreshVisible = () => {
      if (document.visibilityState !== "visible") {
        markAway();
      } else if (returning && !createFlight.current) {
        returning = false;
        foregroundRead?.abort();
        const controller = new AbortController();
        foregroundRead = controller;
        const deadline = setTimeout(() => controller.abort(), 10_000);
        void refresh(undefined, controller.signal).finally(() => {
          clearTimeout(deadline);
          if (foregroundRead === controller) foregroundRead = null;
        });
      }
    };
    // The keyed owner starts the initial registry read and closes command readiness during that read.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void refresh();
    window.addEventListener("blur", markAway);
    window.addEventListener("focus", refreshVisible);
    document.addEventListener("visibilitychange", refreshVisible);
    return () => {
      activeDealId.current = "";
      readState.current.ready = false;
      foregroundRead?.abort();
      window.removeEventListener("blur", markAway);
      window.removeEventListener("focus", refreshVisible);
      document.removeEventListener("visibilitychange", refreshVisible);
    };
  }, [dealId, refresh]);

  async function onCreate() {
    if (createFlight.current) return;
    const admitted = gates.capture(); if (!admitted) return;
    const { kind, onOrder } = selection.current;
    if (kind === "contract") {
      setError("");
      setContractOpen(true);
      return;
    }
    const flight = {}; createFlight.current = flight;
    setBusy(true);
    setError("");
    let current = ownerCurrent;
    let lease: InvoiceOwnerLease | null = null;
    try {
      if (kind === "invoice" && catalogWorkflow) {
        lease = await catalogWorkflow.admitOwnedInvoice(dealId);
        current = () => ownerCurrent() && Boolean(lease?.isCurrent());
        if (!admitted() || !current()) return;
      }
    let result: Awaited<ReturnType<typeof createDocumentResult>> | null;
    let requestKey: string | null = null;
    if (kind === "invoice" && catalogWorkflow) {
      const { INVOICE_ACKNOWLEDGED_ONLY_MESSAGE, isInvoiceAcknowledgedOnlyResult, isInvoicePendingIssuanceResult,
        openOwnedInvoiceIssuance } = await import("./invoice-issuance-dialog");
      if (!admitted() || !current()) return;
      if (!lease) throw new Error("Владелец счёта не подтверждён.");
      const scopeConfirmed = onScopeConfirmed ? () => { if (current()) onScopeConfirmed(); } : undefined;
      const issued = await openOwnedInvoiceIssuance(lease, undefined, onOrder ? "on_order" : "stock", undefined, scopeConfirmed);
      current = () => ownerCurrent() && Boolean(lease?.canApplyResult());
      if (!issued) result = null;
      else if (isInvoicePendingIssuanceResult(issued))
        result = { doc: null, error: "Запрос на выпуск сохранён. Откройте «Сформировать» для сверки." };
      else if (isInvoiceAcknowledgedOnlyResult(issued))
        result = { doc: null, error: INVOICE_ACKNOWLEDGED_ONLY_MESSAGE };
      else result = { doc: issued.document };
    } else {
      if (!admitted()) return;
      requestKey = kind === "invoice" && onOrder ? (invoiceRequestKey.current ??= crypto.randomUUID()) : null;
      result = requestKey ? await createDocumentResult(dealId, kind, { reserve_mode: "on_order", request_key: requestKey })
        : await createDocumentResult(dealId, kind);
    }
    if (result?.doc) gates.recordOutcome(result.doc, "create", "confirmed", current());
    if (!current()) return;
    // The opener becomes available when the action ends; do not steal a new focus.
    restoreCreateFocus.current = kind === "invoice" && document.activeElement === document.body;
    restoreCreateGuard.current = current;
    if (!result) return;
    if (!result.doc && !result.outcomeUnknown) setError(result.error ?? "Не удалось создать документ.");
    else if (invoiceRequestKey.current === requestKey) invoiceRequestKey.current = null;
    await refresh(current);
    } catch (cause) {
      if (admitted() && ownerCurrent() && (!lease || lease.isCurrent())) {
        setError(cause instanceof Error ? cause.message : "Подбор требует проверки.");
        if (kind === "invoice" && catalogWorkflow && cause instanceof InvoiceCatalogAdmissionError && cause.isCurrent()) void catalogWorkflow.open(dealId);
      }
    } finally {
      if (createFlight.current === flight) { createFlight.current = null; if (ownerCurrent()) setBusy(false); }
    }
  }

  async function submitContract(options: DocumentCreateOptions) {
    if (createFlight.current || !gates.canUse()) return null;
    const flight = {}; createFlight.current = flight;
    setBusy(true);
    const request = contractRetry ?? { ...options, request_key: crypto.randomUUID() };
    try {
      const result = await createDocumentResult(dealId, "contract", request);
      if (!ownerCurrent()) return null;
      setContractRetry(result.outcomeUnknown ? request : null);
      if (result.doc) gates.recordOutcome(result.doc, "create", "confirmed", true);
      if (result.doc || result.outcomeUnknown) await refresh(ownerCurrent);
      return ownerCurrent() ? result : null;
    } finally {
      if (createFlight.current === flight) {
        createFlight.current = null;
        if (ownerCurrent()) setBusy(false);
      }
    }
  }

  async function onDecide(docId: number, approved: boolean) {
    const doc = readState.current.items.find(item => item.id === docId);
    if (createFlight.current || decisionReadback.current.has(docId) || doc?.can_decide !== true
      || doc.status !== "pending_approval" || !gates.capture(doc)) return;
    const flight = {}; createFlight.current = flight;
    setBusy(true);
    setError("");
    try {
      const confirmed = await decideDocument(docId, approved, "Юрист").catch(() => false);
      if (!gates.ownerCurrent()) return;
      decisionReadback.current.set(docId, { doc, settled: confirmed });
      setDecisions(new Map(decisionReadback.current));
      if (confirmed) gates.recordOutcome(doc, "decision", "confirmed", true);
      await refresh(gates.ownerCurrent);
    } finally {
      if (createFlight.current === flight) { createFlight.current = null; if (gates.ownerCurrent()) setBusy(false); }
    }
  }

  return (
    <>
    <InvoiceMoney dealId={dealId} items={ready ? freshItems : []} request={ready ? documents.request : null} />
    <div className="mt-4 rounded-xl border border-line p-4">
      <div className="flex items-center gap-2 font-semibold text-ink">
        <FileText size={18} className="text-accent-ink" /> Документы
      </div>

      <div className="mt-3 flex gap-2">
        <select
          value={kind}
          disabled={busy || !ready}
          onChange={(e) => { if (!gates.canUse() || createFlight.current) return; selection.current = { kind: e.target.value, onOrder: false }; setKind(e.target.value); setOnOrder(false); setError(""); invoiceRequestKey.current = null; }}
          className="flex-1 rounded-lg border border-line bg-surface px-3 py-2 text-sm text-ink outline-none focus:border-accent"
        >
          {KINDS.map((k) => (
            <option key={k.value} value={k.value}>
              {k.label}
            </option>
          ))}
        </select>
        <button
          ref={createButton}
          onClick={onCreate}
          disabled={busy || !ready}
          className="inline-flex shrink-0 items-center gap-1.5 rounded-lg bg-accent px-3 py-2 text-sm font-medium text-white hover:bg-accent-ink disabled:opacity-60"
        >
          <Plus size={16} /> Сформировать
        </button>
      </div>

      {kind === "invoice" && <label className="mt-2 flex items-center gap-2 text-sm text-ink">
        <input type="checkbox" checked={onOrder} disabled={busy || !ready}
          onChange={(e) => { if (!gates.canUse() || createFlight.current) return; selection.current = { ...selection.current, onOrder: e.target.checked }; setOnOrder(e.target.checked); invoiceRequestKey.current = null; }} />
        Под заказ — без резерва
      </label>}
      {error && <p role="alert" className="text-sm text-red-600">{error}</p>}
      {contractOpen && <DealContractPrepare dealId={dealId} busy={busy} ready={ready} retry={contractRetry}
        onSubmit={submitContract} onClose={() => setContractOpen(false)} />}
      {kind === "contract" && ready && !busy && !contractOpen && contractRetry && <p role="alert" className="text-sm text-red-600">
        Создание договора не подтверждено. Проверьте список документов или нажмите «Сформировать» ещё раз.
      </p>}
      {ready && [...decisions.values()].filter(decision => !decision.settled).map(({ doc }) => <p key={doc.id} role="alert" className="text-sm text-red-600">
        Документ № {doc.number}. Результат согласования не подтверждён. Сверьте статус документа.
      </p>)}
      {notices.map(notice => <p key={notice.key} role={notice.outcome === "confirmed" ? "status" : "alert"} className="text-sm">
        {notice.outcome === "confirmed" ? `Изменение документа #${notice.id} подтверждено.` : `Документ #${notice.id}: результат операции не подтверждён, исходные данные сохранены.`}
      </p>)}
      {loadError === dealId && <div role="alert">
        <p>Не удалось загрузить документы.</p>
        <button type="button" onClick={() => void refresh()} disabled={loading}>Повторить загрузку документов</button>
      </div>}
      {loading && <p role="status">Загрузка документов…</p>}
      <ul className="mt-3 space-y-2">
        {!loading && loadError !== dealId && documents?.dealId === dealId && items.length === 0 && <li className="text-sm text-muted">Документов пока нет</li>}
        {items.map((d) => {
          const s = STATUS[d.status] ?? STATUS.draft;
          const rb = reserveBadge(d);
          return (
            <li
              key={d.id}
              className="flex items-center justify-between gap-2 rounded-lg bg-sunken px-3 py-2"
            >
              <div className="min-w-0 flex-1">
                <DealDocumentCard doc={d} refresh={refresh} readiness={readiness} label={`${KIND_LABEL[d.kind] ?? d.kind} · ${d.number}`} />
                <div className="mt-0.5 flex flex-wrap items-center gap-1">
                  <span className={`inline-block rounded-md px-2 py-0.5 text-xs font-medium ${s.cls}`}>
                    {s.label}
                  </span>
                  {d.status === "posted" && d.onec_ref && <span className="inline-block rounded-md bg-sky-50 px-2 py-0.5 text-xs font-medium text-sky-700">
                    Указана ссылка 1С: {d.onec_ref}
                  </span>}
                  {rb && (
                    <span
                      className={`inline-block rounded-md px-2 py-0.5 text-xs font-medium ${rb.cls}`}
                    >
                      {rb.label}
                    </span>
                  )}
                </div>
              </div>
              {d.status === "pending_approval" && d.can_decide === true && (
                <div className="flex shrink-0 gap-1.5">
                  <button
                    onClick={() => onDecide(d.id, true)}
                    disabled={busy || !ready || !freshItems.some(row => sameDocumentBasis(row, d)) || decisions.has(d.id)}
                    title="Согласовать и выпустить в ERP"
                    className="flex h-8 w-8 items-center justify-center rounded-lg bg-emerald-50 text-emerald-600 hover:bg-emerald-100"
                  >
                    <Check size={16} />
                  </button>
                  <button
                    onClick={() => onDecide(d.id, false)}
                    disabled={busy || !ready || !freshItems.some(row => sameDocumentBasis(row, d)) || decisions.has(d.id)}
                    title="Отклонить"
                    className="flex h-8 w-8 items-center justify-center rounded-lg bg-red-50 text-red-600 hover:bg-red-100"
                  >
                    <X size={16} />
                  </button>
                </div>
              )}
            </li>
          );
        })}
      </ul>
      <DocumentVersions dealId={dealId} docs={items} refresh={refresh} readiness={readiness} />
    </div>
    </>
  );
}
