"use client";

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { DocumentReadiness } from "./deal-documents";
import { InvoiceCatalogAdmissionError, useDealCatalogWorkflow } from "./deal-catalog-workflow";
import { INVOICE_ACKNOWLEDGED_ONLY_MESSAGE, isInvoiceAcknowledgedOnlyResult, isInvoicePendingIssuanceResult,
  openInvoiceIssuance, openOwnedInvoiceIssuance } from "@/components/invoice-issuance-dialog";
import type { InvoiceAcknowledgedOnlyResult } from "@/components/invoice-issuance-dialog";
import { completeInvoiceOwnerLease, preflightInvoiceIssuanceV3, readInvoiceIssuanceRoute, reconcileInvoiceIssuanceV3,
  type InvoiceOwnerLease } from "@/lib/invoice-issuance-api";
import { captureAuthGeneration } from "@/lib/auth-generation";
import { InvoiceLateReservation } from "@/components/invoice-late-reservation";
import type { DealDoc } from "@/lib/api";
import { hasPendingReservationJournal } from "@/lib/invoice-late-reservation-api";
import { DEAL_DOCUMENT_VERSIONS_ID } from "@/lib/sales-stages";
import { contractDraftAmountLabel } from "@/lib/document-status-labels";

type VersionDoc = DealDoc & {
  version?: number;
  supersedes_id?: number | null;
  superseded_by_id?: number | null;
  original_state?: string;
  replacement_reason?: string | null;
};

type VersionProps = { dealId?: string; docs: VersionDoc[]; refresh: (isCurrent?: () => boolean) => Promise<void>; readiness?: DocumentReadiness };
type VersionOperation = { doc: VersionDoc; action: "revision" | "issue"; body: string | null;
  state: "dispatched" | "unknown" | "acknowledged_only" | "confirmed" | "rejected"; admitted?: (() => boolean) | null;
  acknowledgedOnly?: InvoiceAcknowledgedOnlyResult; ownerKey?: string; result?: unknown };
type RevisionDraft = { doc: VersionDoc; reason: string; requestKey: string | null };

export function DocumentVersions(props: VersionProps) {
  return <DocumentVersionsForDeal key={props.dealId ?? "legacy"} {...props} />;
}

function DocumentVersionsForDeal({ dealId, docs, refresh, readiness }: VersionProps) {
  const catalogWorkflow = useDealCatalogWorkflow();
  const activeDeal = useRef(dealId);
  const mounted = useRef(true), invoiceFlight = useRef<object | null>(null);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [editing, setEditing] = useState<number | null>(null);
  const [reason, setReason] = useState("");
  const [basis, setBasis] = useState<VersionDoc | null>(null);
  const [unknownCommands, setUnknownCommands] = useState<Set<string>>(new Set());
  const [ackOnlyOperations, setAckOnlyOperations] = useState<VersionOperation[]>([]);
  const [v3DraftRecoveryDocs, setV3DraftRecoveryDocs] = useState<Set<number>>(new Set());
  const [confirmed, setConfirmed] = useState(false);
  const retentionOwner = useRef({});
  const operations = useRef(new Map<string, VersionOperation>());
  const revisionDrafts = useRef(new Map<string, RevisionDraft>());
  const attempts = useRef(new Set<VersionOperation>());
  const commandKey = useCallback((id: number, action: "revision" | "issue") =>
    `${dealId ?? "legacy"}:${id}:${action}`, [dealId]);
  const uncertain = editing !== null && unknownCommands.has(commandKey(editing, "revision"));
  const retain = readiness?.retain;
  useEffect(() => {
    const heldAttempts = attempts.current, heldDrafts = revisionDrafts.current;
    return () => {
      for (const attempt of heldAttempts) retain?.(attempt.doc, attempt, false);
      for (const draft of heldDrafts.values()) retain?.(draft.doc, draft, false);
    };
  }, [retain]);
  useEffect(() => {
    const owner = retentionOwner.current;
    if (basis) retain?.(basis, owner, editing !== null || busy || uncertain);
    return () => { if (basis) retain?.(basis, owner, false); };
  }, [retain, basis, editing, busy, uncertain]);
  const [retainedReservations, setRetainedReservations] = useState<Set<number>>(new Set());
  const [pendingReservationDocs, setPendingReservationDocs] = useState<Set<number>>(new Set());
  const reserveRetain = useCallback((doc: DealDoc, owner: object, keep: boolean) => {
    retain?.(doc, owner, keep);
    setRetainedReservations(current => {
      if (current.has(doc.id) === keep) return current;
      const next = new Set(current); if (keep) next.add(doc.id); else next.delete(doc.id); return next;
    });
  }, [retain]);
  const reservationReadiness = useMemo(() => readiness ? { ...readiness, retain: reserveRetain } : undefined, [readiness, reserveRetain]);
  useEffect(() => {
    let active = true;
    queueMicrotask(() => {
      if (!active) return;
      setPendingReservationDocs(dealId
        ? new Set(docs.filter(doc => doc.kind === "invoice" && hasPendingReservationJournal(dealId, doc.id)).map(doc => doc.id))
        : new Set());
    });
    return () => { active = false; };
  }, [dealId, docs]);
  const history = useRef<HTMLDetailsElement>(null), summary = useRef<HTMLElement>(null);
  const hasVersions = docs.length > 0;
  useEffect(() => {
    if (!hasVersions) return;
    function openLinkedHistory() {
      const panel = history.current;
      if (!panel || location.hash !== `#${DEAL_DOCUMENT_VERSIONS_ID}`) return;
      panel.open = true;
      summary.current?.focus({ preventScroll: true });
      panel.scrollIntoView({ block: "start" });
    }
    openLinkedHistory();
    window.addEventListener("hashchange", openLinkedHistory);
    return () => window.removeEventListener("hashchange", openLinkedHistory);
  }, [hasVersions]);
  const returnFocus = useRef<{ origin: HTMLElement; docId: number; ready: boolean; current: () => boolean } | null>(null);
  useEffect(() => {
    const forget = () => { returnFocus.current = null; };
    const moved = (event: Event) => {
      if (returnFocus.current && event.target !== document.body && event.target !== returnFocus.current.origin) forget();
    };
    const hidden = () => { if (document.visibilityState !== "visible") forget(); };
    document.addEventListener("focusin", moved); document.addEventListener("pointerdown", moved, true);
    document.addEventListener("visibilitychange", hidden); window.addEventListener("blur", forget);
    return () => {
      forget(); document.removeEventListener("focusin", moved); document.removeEventListener("pointerdown", moved, true);
      document.removeEventListener("visibilitychange", hidden); window.removeEventListener("blur", forget);
    };
  }, []);
  useLayoutEffect(() => {
    const request = returnFocus.current;
    if (!request) return;
    if (!readiness) { returnFocus.current = null; return; }
    if (!request.ready) return;
    // canUse reads the caller's live ref. ready may lag behind that ref while
    // React commits a successful refresh; a finished failed read is not a wait.
    if (!readiness.canUse()) { returnFocus.current = null; return; }
    if (!request.current() || document.visibilityState !== "visible" || !document.hasFocus()) { returnFocus.current = null; return; }
    const currentDoc = docs.find(row => row.id === request.docId && row.kind === "invoice"
      && ["issued", "posted", "paid"].includes(row.status) && row.original_state === "issued");
    if (readiness && !readiness.ready) return;
    if (!currentDoc || readiness && !readiness.canUse(currentDoc)) { returnFocus.current = null; return; }
    const active = document.activeElement;
    returnFocus.current = null;
    if (active !== document.body && active !== document.documentElement
      && (active !== request.origin || request.origin.isConnected && !request.origin.matches(":disabled"))) return;
    summary.current?.focus();
  });

  // After a reload the operation ref is gone, while the V3 journal remains in
  // sessionStorage. Storage presence is only a non-authoritative UI hint; it
  // never opens the catalog workflow or grants access. The explicit action
  // below re-reads and classifies the journal under a fresh owner lease.
  useEffect(() => {
    let active = true;
    queueMicrotask(() => {
      if (!active) return;
      const hints = new Set<number>();
      if (dealId && readiness?.ready && readiness.ownerCurrent()) {
        try {
          for (const doc of docs) {
            if (doc.kind !== "invoice" || !["issued", "posted", "paid"].includes(doc.status)
              || doc.original_state !== "issued" || doc.superseded_by_id
              || operations.current.get(commandKey(doc.id, "issue"))?.state === "acknowledged_only"
              || !readiness.canUse(doc)) continue;
            if (sessionStorage.getItem(`erp-invoice-owned-v3:${dealId}:${doc.id}`) !== null) hints.add(doc.id);
          }
        } catch { hints.clear(); }
      }
      setV3DraftRecoveryDocs(hints);
    });
    return () => { active = false; };
  }, [commandKey, dealId, docs, readiness]);

  function updateAcknowledgements() {
    setAckOnlyOperations([...operations.current.values()]
      .filter(operation => operation.state === "acknowledged_only" && operation.acknowledgedOnly)
      .map(operation => ({ ...operation })));
  }

  async function recoverIssuedDraft(doc: VersionDoc) {
    if (invoiceFlight.current || !dealId || !catalogWorkflow || !readiness?.ready
      || !readiness.ownerCurrent() || !readiness.canUse(doc) || !v3DraftRecoveryDocs.has(doc.id)) return;
    const admitted = readiness.capture(doc);
    if (!admitted) return;
    const authGeneration = captureAuthGeneration();
    if (!authGeneration) return;
    const currentOwner = () => mounted.current && activeDeal.current === dealId && readiness.ownerCurrent()
      && captureAuthGeneration() === authGeneration;
    const currentDocument = () => currentOwner() && admitted();
    const flight = {}; invoiceFlight.current = flight;
    setBusy(true); setError(""); setConfirmed(false);
    let lease: InvoiceOwnerLease | null = null;
    try {
      lease = await catalogWorkflow.admitOwnedInvoice(dealId);
      if (!currentDocument() || !lease.isCurrent()) return;
      let route = readInvoiceIssuanceRoute(lease, doc.id);
      if (route.kind !== "exact_v3_issuance" || route.journal.request.wire.source !== "draft"
        || route.journal.request.wire.document_id !== doc.id
        || !["dispatched", "unknown", "confirmed"].includes(route.journal.phase))
        throw new Error("Исходный запрос нельзя безопасно сверить. Повторный выпуск заблокирован.");
      if (route.journal.phase === "confirmed" && !route.trusted) {
        await preflightInvoiceIssuanceV3(lease);
        if (!currentDocument() || !lease.isCurrent()) return;
        route = readInvoiceIssuanceRoute(lease, doc.id);
        if (route.kind !== "exact_v3_issuance" || route.journal.phase !== "confirmed" || !route.trusted)
          throw new Error("Исходная квитанция не подтверждена. Повторный выпуск заблокирован.");
      } else if (route.journal.phase !== "confirmed") {
        const requestKey = route.journal.request.requestKey;
        const reconciliation = await reconcileInvoiceIssuanceV3(lease, route.journal);
        if (!currentDocument() || !lease.isCurrent()) return;
        if (reconciliation.state === "not_observed") {
          if (!completeInvoiceOwnerLease(lease)) return;
          const canApply = () => currentOwner() && lease!.canApplyResult();
          setError("Результат выпуска пока не найден. Исходный запрос сохранён; повторный выпуск заблокирован.");
          try { await refresh(canApply); } catch { if (canApply()) setError("Исходный запрос сохранён; сверка не завершена."); }
          lease = null;
          return;
        }
        route = readInvoiceIssuanceRoute(lease, doc.id);
        if (route.kind !== "exact_v3_issuance" || route.journal.phase !== "confirmed" || !route.trusted
          || route.journal.request.requestKey !== requestKey)
          throw new Error("Историческая квитанция не совпала с исходным документом. Повторный выпуск заблокирован.");
      }
      if (route.kind !== "exact_v3_issuance" || route.journal.phase !== "confirmed" || !route.trusted)
        throw new Error("Исходная квитанция не подтверждена. Повторный выпуск заблокирован.");
      if (!currentDocument() || !lease.isCurrent() || !completeInvoiceOwnerLease(lease)) return;
      setConfirmed(true);
      const canApply = () => currentOwner() && lease!.canApplyResult();
      try { await refresh(canApply); }
      catch { if (canApply()) setError("Счёт сверён; список документов не удалось обновить."); }
      lease = null;
    } catch (cause) {
      const leaseStillOwnsContext = !lease || lease.isCurrent() || lease.canApplyResult();
      if (currentOwner() && leaseStillOwnsContext)
        setError(lease ? cause instanceof Error ? cause.message : "Не удалось сверить счёт. Повторный выпуск заблокирован."
          : "Контекст или доступ изменился. Исходный запрос сохранён; повторный выпуск заблокирован.");
    } finally {
      if (lease?.isCurrent()) completeInvoiceOwnerLease(lease);
      if (invoiceFlight.current === flight) invoiceFlight.current = null;
      if (mounted.current) setBusy(false);
    }
  }

  async function mutate(doc: VersionDoc, action: "revision" | "issue") {
    if (invoiceFlight.current) return;
    const key = commandKey(doc.id, action), previous = operations.current.get(key);
    const ackRecovery = action === "issue" && previous?.state === "acknowledged_only" && previous.acknowledgedOnly ? previous : null;
    const currentOwner = () => mounted.current && activeDeal.current === dealId && (!readiness || readiness.ownerCurrent());
    // A terminal operation belongs to its exact deal/document/action. Confirmed
    // results require a fresh list before the same action, not a global permanent lock.
    if (!ackRecovery && readiness && (previous?.state === "unknown" || previous?.state === "dispatched"
      || previous?.state === "confirmed" && previous.admitted?.())) {
      if (readiness.ownerCurrent()) await refresh(readiness.ownerCurrent); return;
    }
    const draft = action === "revision" ? revisionDrafts.current.get(key) : undefined;
    const original = draft?.doc ?? doc;
    let lease: InvoiceOwnerLease | null = null;
    const admitted = ackRecovery ? () => currentOwner() && (!lease || lease.isCurrent()) : readiness?.capture(original);
    if (ackRecovery ? !currentOwner() : readiness && !admitted) {
      if (ackRecovery && currentOwner()) setError(INVOICE_ACKNOWLEDGED_ONLY_MESSAGE);
      else if (!ackRecovery) setError("Документ изменился или ещё проверяется. Причина и исходная версия сохранены; сначала сверьте документы.");
      return;
    }
    const ownedInvoice = action === "issue" && doc.kind === "invoice" && catalogWorkflow;
    const invoiceDialog = action === "issue" && doc.kind === "invoice";
    const flight = {}; invoiceFlight.current = flight;
    returnFocus.current = null;
    const focusedOrigin = document.activeElement instanceof HTMLElement && history.current?.contains(document.activeElement)
      ? document.activeElement : null;
    if (action === "revision" || editing === null) setBasis(original);
    setBusy(true);
    setError("");
    setConfirmed(false);
    let dispatched = false, acknowledged = false, rejected = false;
    let attempt: VersionOperation | null = ackRecovery;
    try {
      if (action === "revision") {
        if (!draft) throw new Error("Откройте причину новой версии перед созданием.");
        draft.requestKey ??= crypto.randomUUID();
      }
      if (action === "issue" && doc.kind === "invoice") {
        if (!dealId) throw new Error("Откройте сделку для выпуска счёта.");
        lease = catalogWorkflow ? await catalogWorkflow.admitOwnedInvoice(dealId) : null;
        if (!currentOwner() || admitted && !admitted() || lease && !lease.isCurrent()) return;
        if (ackRecovery) {
          if (!lease) throw new Error(INVOICE_ACKNOWLEDGED_ONLY_MESSAGE);
          if (!ackRecovery.ownerKey || lease.key !== ackRecovery.ownerKey)
            throw new Error("Для сверки требуется исходный контекст окна. Повторная отправка заблокирована.");
          const route = readInvoiceIssuanceRoute(lease, doc.id);
          if (route.kind !== "exact_v3_issuance" || route.journal.request.requestKey !== ackRecovery.acknowledgedOnly!.requestKey
            || route.journal.request.wire.document_id !== doc.id || route.journal.phase === "prepared")
            throw new Error(INVOICE_ACKNOWLEDGED_ONLY_MESSAGE);
          ackRecovery.admitted = () => currentOwner() && lease!.canApplyResult();
          const reconciled = await reconcileInvoiceIssuanceV3(lease, route.journal);
          if (!currentOwner() || !lease.isCurrent()) return;
          if (reconciled.state === "not_observed") {
            const completedLease = completeInvoiceOwnerLease(lease);
            if (!currentOwner() || !completedLease) return;
            setError(INVOICE_ACKNOWLEDGED_ONLY_MESSAGE);
            try { await refresh(() => currentOwner() && lease!.canApplyResult()); }
            catch { if (currentOwner() && lease.canApplyResult()) setError(INVOICE_ACKNOWLEDGED_ONLY_MESSAGE); }
            return;
          }
          const latest = readInvoiceIssuanceRoute(lease, doc.id);
          if (latest.kind !== "exact_v3_issuance" || latest.journal.phase !== "confirmed" || !latest.trusted
            || latest.journal.request.requestKey !== ackRecovery.acknowledgedOnly!.requestKey)
            throw new Error(INVOICE_ACKNOWLEDGED_ONLY_MESSAGE);
          const completedLease = completeInvoiceOwnerLease(lease);
          if (!currentOwner() || !completedLease) return;
          ackRecovery.state = "confirmed";
          ackRecovery.acknowledgedOnly = undefined;
          ackRecovery.admitted = () => currentOwner() && lease!.canApplyResult();
          ackRecovery.result = reconciled;
          acknowledged = true;
          setConfirmed(true);
          const canApply = () => currentOwner() && lease!.canApplyResult();
          try { await refresh(canApply); }
          catch { if (canApply()) setError("Выпуск подтверждён; текущий документ сверён, но список документов не удалось обновить."); }
          return;
        }
        dispatched = true;
        if (!attempt) attempt = { doc: original, action, body: null, state: "dispatched", admitted };
        else {
          attempt.doc = original; attempt.action = action; attempt.body = null;
          attempt.admitted = () => currentOwner() && (!lease || lease.canApplyResult());
          if (!ackRecovery) attempt.state = "dispatched";
        }
        operations.current.set(key, attempt); attempts.current.add(attempt); retain?.(original, attempt, true);
        const mode = doc.reserve_mode === "on_order" ? "on_order" : "stock";
        const terms: [string] | [] = doc.payment_terms ? [doc.payment_terms] : [];
        const outcome = lease ? await openOwnedInvoiceIssuance(lease, doc.id, mode, ...terms)
          : doc.payment_terms ? await openInvoiceIssuance(dealId, doc.id, mode, undefined, doc.payment_terms)
            : await openInvoiceIssuance(dealId, doc.id, mode);
        const result = isInvoicePendingIssuanceResult(outcome) ? null : outcome;
        attempt.result = result;
        if (isInvoiceAcknowledgedOnlyResult(result)) {
          if (!currentOwner() || lease && !lease.canApplyResult()) return;
          acknowledged = true;
          attempt.state = "acknowledged_only";
          attempt.acknowledgedOnly = result;
          attempt.ownerKey = lease?.key;
          attempt.admitted = () => currentOwner() && (!lease || lease.canApplyResult());
          updateAcknowledgements();
          setError(INVOICE_ACKNOWLEDGED_ONLY_MESSAGE);
          const canApply = () => currentOwner() && (!lease || lease.canApplyResult());
          try { await refresh(canApply); }
          catch { if (canApply()) setError(INVOICE_ACKNOWLEDGED_ONLY_MESSAGE); }
          return;
        }
        if (result) readiness?.recordOutcome?.(original, "issue", "confirmed", currentOwner() && (!lease || lease.canApplyResult()));
        if (result) { acknowledged = true; attempt.state = "confirmed"; attempt.acknowledgedOnly = undefined; if (currentOwner() && (!lease || lease.canApplyResult())) setConfirmed(true); }
        else operations.current.delete(key); // The existing invoice journal owns unknown/cancel recovery.
        if (result && currentOwner() && (!lease || lease.canApplyResult())) {
          const canApply = () => currentOwner() && (!lease || lease.canApplyResult());
          const active = document.activeElement;
          const focusRequest = lease && focusedOrigin && document.visibilityState === "visible" && document.hasFocus()
            && (active === document.body || active === document.documentElement || active === focusedOrigin)
            ? { origin: focusedOrigin, docId: doc.id, ready: false, current: canApply } : null;
          returnFocus.current = focusRequest;
          try {
            await refresh(canApply);
            if (focusRequest && returnFocus.current === focusRequest) {
              if (readiness?.canUse() && canApply()) focusRequest.ready = true;
              else returnFocus.current = null;
            }
          } catch (cause) { if (returnFocus.current === focusRequest) returnFocus.current = null; throw cause; }
        }
        return;
      }
      if (admitted && !admitted()) return;
      const body = draft ? JSON.stringify({ reason: draft.reason, request_key: draft.requestKey }) : null;
      attempt = { doc: original, action, body, state: "dispatched", admitted }; dispatched = true;
      operations.current.set(key, attempt); attempts.current.add(attempt); retain?.(original, attempt, true);
      const res = await fetch(`/api/sales/documents/${doc.id}/${action}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        ...(body !== null ? { body } : {}),
      });
      if (!res.ok) {
        // Explicit pre-commit denials in sales revision/issue and their ACL/DTO
        // guards. 408/429 and any undocumented code do not prove non-commit.
        rejected = [403, 404, 409, 422].includes(res.status);
        attempt.state = rejected ? "rejected" : "unknown";
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || "Не удалось изменить документ");
      }
      acknowledged = true; attempt.result = { acknowledged: true }; attempt.state = "confirmed";
      readiness?.recordOutcome?.(original, action, "confirmed", currentOwner());
      if (!currentOwner()) return;
      setConfirmed(true);
      if (action === "revision") {
        if (draft) retain?.(draft.doc, draft, false);
        revisionDrafts.current.delete(key);
        if (editing === doc.id) { setEditing(null); setBasis(null); setReason(""); }
      }
      await refresh();
    } catch (e) {
      // The invoice root owns its durable pending/unknown protocol. A cancelled or
      // failed opening must remain reopenable without inventing a second command here.
      if (!invoiceDialog && dispatched && !acknowledged && !rejected && attempt) attempt.state = "unknown";
      if (!invoiceDialog && dispatched && !acknowledged && !rejected) readiness?.recordOutcome?.(original, action, "unknown", currentOwner());
      if (!currentOwner()) return;
      if (!invoiceDialog && readiness && dispatched && !acknowledged && !rejected) setUnknownCommands(current => new Set(current).add(key));
      if (!dispatched && admitted && !admitted()) return;
      if (ownedInvoice && (!currentOwner() || lease && !lease.isCurrent())) return;
      if (ackRecovery && attempt) {
        if (lease && !lease.isCurrent()) return;
        attempt.state = "acknowledged_only"; attempt.acknowledgedOnly = ackRecovery.acknowledgedOnly;
        setError(INVOICE_ACKNOWLEDGED_ONLY_MESSAGE); return;
      }
      if (ownedInvoice && dealId && (!admitted || admitted()) && e instanceof InvoiceCatalogAdmissionError && e.isCurrent()) void catalogWorkflow.open(dealId);
      setError(e instanceof Error ? e.message : "Ошибка запроса");
    } finally {
      if (ackRecovery && lease?.isCurrent()) completeInvoiceOwnerLease(lease);
      if (attempt && (attempt.state !== "unknown" && attempt.state !== "acknowledged_only" || !readiness)) retain?.(attempt.doc, attempt, false);
      if (invoiceDialog && attempt?.state === "dispatched") operations.current.delete(key);
      if (invoiceFlight.current === flight) invoiceFlight.current = null;
      if (mounted.current) {
        if (invoiceDialog) updateAcknowledgements();
        setBusy(false);
      }
    }
  }

  const ackOnlyOperation = ackOnlyOperations[0];
  const ackScopeCurrent = Boolean(ackOnlyOperation?.admitted?.());
  if (!docs.length && !ackOnlyOperation) return null;
  return (
    <details id={DEAL_DOCUMENT_VERSIONS_ID} ref={history} className="mt-3 scroll-mt-24 rounded-lg border border-line p-3">
      <summary ref={summary} tabIndex={0} className="cursor-pointer text-sm font-medium">История версий ({docs.length})</summary>
      <p className="my-2 text-xs text-muted">Новая версия создаётся как черновик. Для замены счёта сначала подтвердите аннулирование прежнего: возврат оплаты, отсутствие отгрузки и освобождение резерва.</p>
      {(error || ackOnlyOperation) && <p role="alert" className="text-sm text-red-600">
        {ackOnlyOperation ? ackScopeCurrent ? INVOICE_ACKNOWLEDGED_ONLY_MESSAGE
          : "Сверка результата доступна только после подтверждения исходного контекста окна." : error}
        {ackOnlyOperation && <button className="ml-2 underline" disabled={busy || Boolean(readiness && !readiness.ownerCurrent())}
          onClick={() => void mutate(ackOnlyOperation.doc, "issue")}>Сверить документы</button>}
      </p>}
      {confirmed && <p role="status">Операция с документом подтверждена.</p>}
      <ul className="space-y-3">
        {docs.map((doc) => {
          const old = docs.find(candidate => candidate.id === doc.supersedes_id);
          const replacementReady = doc.kind === "invoice" && !!doc.supersedes_id
            && old?.status === "cancelled" && old.reserve_status === "released";
          const hasActiveChild = docs.some(candidate => candidate.supersedes_id === doc.id && candidate.status !== "rejected");
          const ackOnlyForDoc = ackOnlyOperations.some(operation => operation.doc.id === doc.id);
          const draftAmountLabel = doc.status !== "draft" ? null : doc.kind === "contract" ? contractDraftAmountLabel
            : doc.kind === "invoice" ? "Итог выпуска не подтверждён; проверьте предпросмотр" : null;
          return (
          <li key={doc.id} className="border-t border-line pt-2 text-xs" aria-label={`Документ ${doc.id}`}>
            <div>{doc.kind === "invoice" ? "Счёт" : doc.kind === "contract" ? "Договор" : "Заказ"} · версия {doc.version ?? 1} · ID {doc.id} · {draftAmountLabel
              ?? <>{doc.amount.toFixed(2)} · валюта в оригинале</>}</div>
            {doc.reserve_mode === "on_order" && <p className="text-amber-700">
              {doc.status === "draft" ? "Черновик под заказ" : ["issued", "posted", "paid"].includes(doc.status) ? "Выпущен под заказ" : "Режим: под заказ"}
              {doc.reserve_status === "unreserved" ? " — товар не зарезервирован" : ""}.
            </p>}
            {dealId && (retainedReservations.has(doc.id) || pendingReservationDocs.has(doc.id)
              || doc.kind === "invoice" && doc.reserve_mode === "on_order" && ["unreserved", "reserved"].includes(doc.reserve_status)
                && ["issued", "paid"].includes(doc.status) && !doc.superseded_by_id)
              && <InvoiceLateReservation key={doc.id} dealId={dealId} doc={doc} refresh={refresh} readiness={reservationReadiness} />}
            {doc.supersedes_id && <div>Заменяет документ #{doc.supersedes_id}</div>}
            {doc.superseded_by_id && <div>Заменён документом #{doc.superseded_by_id}; оплата: {doc.status === "paid" ? "оплачен" : "не подтверждена"}</div>}
            {doc.replacement_reason && <div>Причина: {doc.replacement_reason}</div>}
            {doc.original_state === "legacy_unavailable" && <p className="text-amber-700">Первоначальный оригинал не сохранён. Историческое содержание неизвестно.</p>}
            {(doc.original_state === "issued" || doc.original_state === "approval_copy") && (
              <a className="mr-3 text-accent-ink underline" href={`/api/sales/documents/${doc.id}/render`} target="_blank" rel="noreferrer">
                {doc.original_state === "issued" ? "Оригинал" : "На согласовании"} #{doc.id}
              </a>
            )}
            {doc.kind === "invoice" && v3DraftRecoveryDocs.has(doc.id) && <button className="mr-3 underline"
              disabled={busy || !readiness?.ready || !readiness.ownerCurrent() || !readiness.canUse(doc)}
              onClick={() => void recoverIssuedDraft(doc)}>Сверить документы</button>}
            {doc.status === "draft" && (doc.kind !== "invoice" || !doc.supersedes_id || replacementReady) && <>
              {doc.kind !== "invoice" && <a className="mr-3 text-accent-ink underline" href={`/api/sales/documents/${doc.id}/preview`} target="_blank" rel="noreferrer">Предпросмотр черновика</a>}
              <button className="underline" disabled={busy || !!readiness && (!readiness.ready || !readiness.canUse(doc))} onClick={() => void mutate(doc, "issue")}>
                {doc.kind === "contract" ? "Отправить версию на согласование" : ackOnlyForDoc ? "Сверить документы" : "Выпустить версию"}
              </button>
            </>}
            {(!doc.superseded_by_id && ((doc.kind !== "invoice" && ["posted", "paid", "cancelled", "rejected"].includes(doc.status))
              || (doc.kind === "invoice" && doc.status === "cancelled" && doc.reserve_status === "released" && !hasActiveChild))) && (
              <button className="underline" disabled={busy || !!readiness && (!readiness.ready || !readiness.canUse(doc))} onClick={() => {
                if (readiness && !readiness.canUse(doc) || invoiceFlight.current) return;
                const key = commandKey(doc.id, "revision");
                const draft = revisionDrafts.current.get(key) ?? { doc, reason: "", requestKey: null };
                revisionDrafts.current.set(key, draft);
                setBasis(draft.doc); setEditing(doc.id); setReason(draft.reason); setConfirmed(false);
                retain?.(draft.doc, draft, true);
              }}>
                Новая версия #{doc.id}
              </button>
            )}
            {doc.kind === "invoice" && doc.status === "draft" && doc.supersedes_id && !replacementReady && <p className="text-amber-700">Выпуск замены доступен после подтверждённого аннулирования исходного счёта.</p>}
            {editing === doc.id && <div className="mt-2 flex flex-wrap gap-2">
              <input aria-label="Причина новой версии" className="rounded border border-line bg-surface p-2" value={reason}
                maxLength={500} disabled={busy || uncertain} onChange={(e) => {
                  if (invoiceFlight.current) return;
                  const key = commandKey(doc.id, "revision"), draft = revisionDrafts.current.get(key);
                  if (!draft || readiness && operations.current.get(key)?.state === "unknown") return;
                  draft.reason = e.target.value;
                  if (!readiness || operations.current.get(key)?.state !== "unknown") draft.requestKey = null;
                  setReason(e.target.value);
                }} />
              <button disabled={busy || reason.trim().length < 3 || !!readiness && !readiness.ready}
                onClick={() => readiness && (uncertain || !!basis && !readiness.canUse(basis)) ? void refresh(readiness.ownerCurrent) : void mutate(doc, "revision")}>
                {readiness && (uncertain || !!basis && !readiness.canUse(basis)) ? "Сверить документы" : "Создать черновик"}</button>
              {readiness && (uncertain || !!basis && !readiness.canUse(basis)) && <p role="alert">Ввод и исходная версия сохранены. Сверка только читает документы; повторная запись не отправляется.</p>}
            </div>}
          </li>
        ); })}
      </ul>
    </details>
  );
}
