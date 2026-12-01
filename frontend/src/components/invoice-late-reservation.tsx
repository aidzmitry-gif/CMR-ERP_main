"use client";

import { useInstanceOrganization,withInstanceOrganization } from "@/components/instance-organization-gate";
import { captureAuthGeneration } from "@/lib/auth-generation";
import type { DealDoc } from "@/lib/api";
import { fetchRegisterOrganizations,type RegisterOrganization } from "@/lib/document-register-api";
import { fetchInstanceOrganization } from "@/lib/instance-organization";
import { INSTALLATION_CHANGED,INSTALLATION_STORAGE_KEY } from "@/lib/installation-events";
import { allocationError,exact,InvoiceError,type Allocation } from "@/lib/invoice-issuance-api";
import {
  discardUnsentReservation,loadReservation,previewReservation,reconcileReservation,reservationOriginError,reservationOriginRequests,reservationOriginSignature,
  reservationAllocationConfirmationError,reservationWriteAllocations,submitReservation,suggestLateReservationOrigins,isUnselectedOriginQuantity,
  type LateReservationReconcileResult,type PendingReservation,type ReservationOriginDrafts,type ReservationOriginPreview,type ReservationPreview,
} from "@/lib/invoice-late-reservation-api";
import { useEffect,useId,useLayoutEffect,useRef,useState } from "react";
import type { DocumentReadiness } from "./deal-documents";

function reservationEligible(doc: DealDoc): boolean {
  return doc.kind === "invoice" && doc.reserve_mode === "on_order"
    && (doc.status === "issued" || doc.status === "paid")
    && doc.reserve_status === "unreserved" && !doc.superseded_by_id;
}

function installationKey(value: { id: number; unp: string; revision?: number }): string {
  return `${value.id}:${value.unp}:${value.revision ?? 0}`;
}

const invoiceStatusLabel: Record<string, string> = {
  issued: "выставлен", posted: "проведён", paid: "оплачен", cancelled: "отменён",
};
const reserveStatusLabel: Record<string, string> = {
  none: "не применяется", unreserved: "не зарезервирован", reserved: "зарезервирован",
  consumed: "израсходован", released: "освобождён",
};

function InvoiceLateReservationWorkspace({ dealId, doc, refresh, readiness }: {
  dealId: string; doc: DealDoc; refresh: () => Promise<void>; readiness?: DocumentReadiness;
}) {
  const evidenceHelpId = useId();
  const [, setOrgs] = useState<RegisterOrganization[]>([]);
  const installation = useInstanceOrganization();
  const org = String(installation.id);
  const installationIdentity = installationKey(installation);
  const [preview, setPreview] = useState<ReservationPreview | null>(null);
  const [allocations, setAllocations] = useState<Allocation[]>([]);
  const [originPreviews, setOriginPreviews] = useState<ReservationOriginPreview[]>([]);
  const [originDrafts, setOriginDrafts] = useState<ReservationOriginDrafts>({});
  const [manualOriginTouched, setManualOriginTouched] = useState<ReadonlySet<string>>(() => new Set());
  const [confirmedAllocations, setConfirmedAllocations] = useState<ReadonlySet<string>>(() => new Set());
  const [openAllocations, setOpenAllocations] = useState<ReadonlySet<string>>(() => new Set());
  const [originsLoaded, setOriginsLoaded] = useState(false);
  const [originsStale, setOriginsStale] = useState(false);
  const [pending, setPending] = useState<PendingReservation | null>(null);
  const [unsent, setUnsent] = useState<PendingReservation | null>(null);
  const [reconcileResult, setReconcileResult] = useState<LateReservationReconcileResult | null>(null);
  const [evidence, setEvidence] = useState("");
  const [confirmed, setConfirmed] = useState(false);
  const [error, setError] = useState("");
  const [loaded, setLoaded] = useState(false);
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(false);
  const [journalWarning, setJournalWarning] = useState(false);
  const [reviseUnsent, setReviseUnsent] = useState(false);
  const lock = useRef(false), reconcileFlight = useRef<object | null>(null);
  const [basis] = useState(doc);
  const mounted = useRef(true), retentionOwner = useRef({});
  const currentDocRef = useRef(doc);
  const installationRef = useRef(installationIdentity), installationEpoch = useRef(0);
  const pendingRef = useRef<PendingReservation | null>(null);
  const dispatched = useRef<PendingReservation | null>(null);
  // Only this mounted workspace can know that a candidate failed before fetch.
  const knownUnsent = useRef<PendingReservation | null>(null);
  function rememberUnsent(value: PendingReservation | null) {
    knownUnsent.current = value;
    setUnsent(value);
  }
  useLayoutEffect(() => {
    currentDocRef.current = doc;
    installationRef.current = installationIdentity;
    pendingRef.current = pending;
  }, [doc, installationIdentity, pending]);
  const confirmedJournal = useRef(false);
  const retain = readiness?.retain;
  const ownerCurrent = () => mounted.current && (!readiness || readiness.ownerCurrent());
  const currentBasis = !readiness || readiness.ready && readiness.canUse(basis);
  const canStartReservation = reservationEligible(doc);
  useEffect(() => {
    mounted.current = true;
    const changed = () => { installationEpoch.current += 1; };
    const storageChanged = (event: StorageEvent) => { if (event.key === INSTALLATION_STORAGE_KEY) changed(); };
    window.addEventListener(INSTALLATION_CHANGED, changed);
    window.addEventListener("storage", storageChanged);
    window.addEventListener("focus", changed);
    window.addEventListener("blur", changed);
    return () => {
      mounted.current = false;
      window.removeEventListener(INSTALLATION_CHANGED, changed);
      window.removeEventListener("storage", storageChanged);
      window.removeEventListener("focus", changed);
      window.removeEventListener("blur", changed);
    };
  }, []);
  useEffect(() => {
    const owner = retentionOwner.current;
    retain?.(basis, owner, busy || !done && (!!preview || !!pending));
    return () => retain?.(basis, owner, false);
  }, [retain, basis, preview, pending, busy, done]);
  useEffect(() => {
    let active = true;
    fetchRegisterOrganizations().then(rows => {
      const saved = loadReservation(dealId, doc.id);
      if (saved && (saved.command.organization_id !== Number(org) || !rows.some(r => r.id === saved.command.organization_id))) throw new Error("Нет доступа к юрлицу сохранённого запроса.");
      if (active) { setOrgs(rows); setPending(saved); setReconcileResult(null); setLoaded(true); }
    }).catch(e => { if (active) setError(e instanceof Error ? e.message : "Ошибка загрузки"); });
    return () => { active = false; };
  }, [dealId, doc.id, org]);

  function changeAllocations(change: (rows: Allocation[]) => Allocation[]) {
    setAllocations(change);
    setOriginsStale(true);
    setConfirmedAllocations(new Set());
    setConfirmed(false);
  }

  async function readPreview(originRequestRows: ReturnType<typeof reservationOriginRequests>, admitted?: () => boolean) {
    const fresh = await previewReservation(dealId, doc.id, Number(org), doc.version!, doc.content_sha256!, originRequestRows);
    if (!ownerCurrent() || admitted && !admitted()) return;
    if (!reservationEligible(currentDocRef.current)) {
      setError("Резерв недоступен для текущего состояния счёта.");
      return;
    }
    if (!originRequestRows.length) {
      setPreview(fresh);
      setOriginPreviews([]); setOriginsLoaded(false); setOriginsStale(false); setConfirmedAllocations(new Set());
      if (!preview) setAllocations(fresh.lines.map(line => ({ line_no: line.line_no, warehouse: "", qty: line.qty })));
      setConfirmed(false);
      return;
    }
    const facts = fresh.origin_previews ?? [];
    const sameFacts = originsLoaded && reservationOriginSignature(facts) === reservationOriginSignature(originPreviews);
    setPreview(fresh);
    setOriginPreviews(facts);
    setOriginsLoaded(true);
    setOriginsStale(originsLoaded && !sameFacts);
    setConfirmedAllocations(new Set());
    const suggestions = suggestLateReservationOrigins(fresh.lines, allocations, facts, originDrafts, manualOriginTouched);
    setOriginDrafts(current => {
      const next = { ...current };
      for (const [key, values] of Object.entries(suggestions)) {
        if (!manualOriginTouched.has(key)) next[key] = values;
      }
      return next;
    });
    setConfirmed(false);
    if (originsLoaded && !sameFacts) setError("Список партий или его доступное количество изменились. Проверьте новое распределение.");
  }

  async function run(send: boolean) {
    if (lock.current || !loaded || !ownerCurrent()) return;
    const retryUnsent = !!(send && pending && knownUnsent.current
      && JSON.stringify(pending) === JSON.stringify(knownUnsent.current));
    const needsEligibility = !send || !pending || retryUnsent;
    if (needsEligibility && !reservationEligible(currentDocRef.current)) {
      if (ownerCurrent()) setError("Резерв недоступен для текущего состояния счёта.");
      return;
    }
    if (send && (pending && !retryUnsent || dispatched.current && !retryUnsent) && !confirmedJournal.current) {
      if (ownerCurrent()) setError("Исход запроса неизвестен. Доступна только сверка; повторный резерв заблокирован.");
      return;
    }
    if (send && confirmedJournal.current) {
      if (ownerCurrent()) {
        lock.current = true; setBusy(true);
        try { await refresh(); }
        catch { if (ownerCurrent()) setError("Резерв подтверждён; обновление списка не завершено."); }
        finally { lock.current = false; if (mounted.current) setBusy(false); }
      }
      return;
    }
    if (readiness && (send && (pending || dispatched.current) && !retryUnsent || !readiness.canUse(basis))) {
      if (readiness.ownerCurrent() && readiness.ready) await refresh(); return;
    }
    const admitted = readiness?.capture(basis);
    if (readiness && !admitted) return;
    lock.current = true; setBusy(true); setError("");
    retain?.(basis, retentionOwner.current, true);
    let acknowledged = false;
    let finalPreviewComplete = false;
    try {
      if (!send) {
        setConfirmed(false); setConfirmedAllocations(new Set()); setOriginsStale(true);
        if (admitted && !admitted()) return;
        const requests = preview ? reservationOriginRequests(allocations) : [];
        if (preview && allocations.length && requests.length !== allocations.length) {
          throw new InvoiceError("Выберите склад для каждой строки перед проверкой партий.");
        }
        await readPreview(requests, admitted ?? undefined);
      } else {
        let request = pending;
        if (request && retryUnsent) {
          const saved = loadReservation(dealId, doc.id);
          if (saved && JSON.stringify(saved) !== JSON.stringify(request)) {
            throw new InvoiceError("Сохранён другой запрос резерва. Сначала сверьте его результат.");
          }
          if (!preview || !confirmed || !originsLoaded || originsStale || !evidence.trim()
              || allocationError(preview, allocations)
              || reservationOriginError(preview.lines, allocations, originPreviews, originDrafts)
              || allocations.some(row => !confirmedAllocations.has(`${row.line_no}:${row.warehouse}`))
              || JSON.stringify(reservationWriteAllocations(preview.lines, allocations, originPreviews, originDrafts)) !== JSON.stringify(request.command.allocations)
              || evidence.trim() !== request.command.evidence) {
            throw new InvoiceError("Распределение изменилось. Требуется проверить запрос резерва.");
          }
          const requests = reservationOriginRequests(allocations);
          if (requests.length !== allocations.length) throw new InvoiceError("Проверьте склад каждой строки.");
          const fresh = await previewReservation(dealId, doc.id, Number(org), preview.document_version, preview.content_sha256, requests);
          finalPreviewComplete = true;
          if (!ownerCurrent() || admitted && !admitted()) return;
          if (!reservationEligible(currentDocRef.current)) {
            setReviseUnsent(true); setError("Счёт изменил состояние. Новый резерв не отправлен."); return;
          }
          if (reservationOriginSignature(fresh.origin_previews ?? []) !== reservationOriginSignature(originPreviews)
              || JSON.stringify(fresh.availability) !== JSON.stringify(preview.availability)) {
            setReviseUnsent(true);
            setError("Складские данные изменились. Вернитесь к распределению и проверьте партии заново.");
            return;
          }
        }
        if (!request) {
          if (!preview || !confirmed || !evidence.trim()) throw new Error("Подтвердите журнал склада и основание.");
          if (!allocations.length || allocations.some(row => !confirmedAllocations.has(`${row.line_no}:${row.warehouse}`))) {
            throw new Error("Подтвердите каждое распределение отдельно.");
          }
          const problem = allocationError(preview, allocations);
          if (problem) throw new Error(problem);
          const originProblem = reservationOriginError(preview.lines, allocations, originPreviews, originDrafts);
          if (!originsLoaded || originsStale || originProblem) throw new Error(originProblem ?? "Обновите партии перед подтверждением резерва.");
          if (admitted && !admitted()) return;
          const requests = reservationOriginRequests(allocations);
          if (requests.length !== allocations.length) throw new Error("Проверьте склад каждой строки.");
          const fresh = await previewReservation(dealId, doc.id, Number(org), preview.document_version,
            preview.content_sha256, requests);
          finalPreviewComplete = true;
          if (!ownerCurrent() || admitted && !admitted()) return;
          if (!reservationEligible(currentDocRef.current)) {
            setError("Счёт изменил состояние. Новый резерв не отправлен."); return;
          }
          const freshFacts = fresh.origin_previews ?? [];
          if (reservationOriginSignature(freshFacts) !== reservationOriginSignature(originPreviews)
              || JSON.stringify(fresh.availability) !== JSON.stringify(preview.availability)) {
            setPreview(fresh); setOriginPreviews(freshFacts); setOriginsStale(true); setConfirmed(false); setConfirmedAllocations(new Set());
            setError("Складские данные устарели. Проверьте доступность и партии перед резервом.");
            return;
          }
          const command = { organization_id: preview.organization_id, expected_document_version: preview.document_version,
            expected_content_sha256: preview.content_sha256, request_key: crypto.randomUUID(),
            allocations: reservationWriteAllocations(preview.lines, allocations, originPreviews, originDrafts),
            evidence: evidence.trim(), journal_complete: true as const };
          request = { dealId, documentId: doc.id, command, body: JSON.stringify(command) };
          rememberUnsent(request);
          setPending(request);
        }
        if (admitted && !admitted()) return;
        if (!reservationEligible(currentDocRef.current)) {
          if (request && retryUnsent) setReviseUnsent(true);
          setError("Счёт изменил состояние. Новый резерв не отправлен."); return;
        }
        dispatched.current = request;
        const result = await submitReservation(request);
        rememberUnsent(null);
        readiness?.recordOutcome?.(basis, "reservation", "confirmed", ownerCurrent());
        acknowledged = true;
        if (!result.journalCleared) {
          confirmedJournal.current = true;
          if (ownerCurrent()) setJournalWarning(true);
        } else if (ownerCurrent()) { setDone(true); setPending(null); }
        if (ownerCurrent()) await refresh();
      }
    } catch (e) {
      // submitReservation throws a certain InvoiceError before its POST only
      // for validation/storage failure. Do not turn a proven unsent attempt into unknown.
      if (send && !acknowledged && e instanceof InvoiceError && !e.uncertain) {
        if (!pending && dispatched.current) rememberUnsent(dispatched.current);
        dispatched.current = null;
        // A failed retry says nothing about an earlier attempt. Keep its identity.
      }
      if (send && !acknowledged && e instanceof InvoiceError && e.uncertain) rememberUnsent(null);
      if (!send || !finalPreviewComplete && !retryUnsent && !knownUnsent.current) {
        setOriginsStale(true); setConfirmed(false); setConfirmedAllocations(new Set());
      }
      if (send && dispatched.current && !acknowledged) readiness?.recordOutcome?.(basis, "reservation", "unknown", ownerCurrent());
      if (ownerCurrent()) setError(acknowledged ? "Резерв подтверждён; обновление списка не завершено."
        : send && pending && !retryUnsent && e instanceof InvoiceError && !e.uncertain
          ? "Повтор не отправлен. Результат первоначального запроса пока неизвестен."
          : e instanceof Error ? e.message : "Ошибка запроса");
    }
    finally { lock.current = false; if (mounted.current) setBusy(false); }
  }

  async function reconcilePending() {
    if (lock.current || !loaded || !pending || !ownerCurrent()) return;
    const request = pending, serialized = JSON.stringify(request);
    const currentOrg = installationIdentity, orgId = Number(org), epoch = installationEpoch.current;
    const authGeneration = captureAuthGeneration();
    const admitted = readiness?.capture();
    if (!readiness || !admitted || !admitted() || !authGeneration
        || request.command.organization_id !== orgId) {
      setError("Контекст пользователя, сделки или юрлица не подтверждён. Исходный запрос сохранён.");
      return;
    }
    const pendingMatches = () => {
      if (!pendingRef.current || JSON.stringify(pendingRef.current) !== serialized) return false;
      try {
        const saved = loadReservation(dealId, request.documentId);
        return saved !== null && JSON.stringify(saved) === serialized;
      } catch { return false; }
    };
    if (!pendingMatches()) {
      setError("Локальный запрос изменился или недоступен. Сверка не выполнена; журнал не изменён.");
      return;
    }
    const flight = {};
    reconcileFlight.current = flight;
    lock.current = true; setBusy(true); setError(""); setReconcileResult(null);
    retain?.(basis, retentionOwner.current, true);
    const contextCurrent = () => mounted.current && reconcileFlight.current === flight
      && ownerCurrent() && admitted() && installationRef.current === currentOrg
      && installationEpoch.current === epoch && Number(org) === orgId
      && captureAuthGeneration() === authGeneration;
    const liveInstallationMatches = (live: Awaited<ReturnType<typeof fetchInstanceOrganization>>) =>
      installationKey(live) === currentOrg && Number(org) === orgId;
    let stage: "admission" | "reconcile" | "apply" = "admission";
    try {
      const admissionInstallation = await fetchInstanceOrganization();
      if (!contextCurrent()) return;
      if (!liveInstallationMatches(admissionInstallation)) {
        setError("Юрлицо или его настройки изменились. Обновите страницу перед сверкой.");
        return;
      }
      if (!pendingMatches()) {
        setError("Локальный запрос изменился или недоступен. Результат сверки не применён; журнал не изменён.");
        return;
      }
      stage = "reconcile";
      const result = await reconcileReservation(request);
      if (!contextCurrent()) return;
      if (!pendingMatches()) {
        setError("Локальный запрос изменился или недоступен. Результат сверки не применён; журнал не изменён.");
        return;
      }
      stage = "apply";
      const applyInstallation = await fetchInstanceOrganization();
      if (!contextCurrent()) return;
      if (!liveInstallationMatches(applyInstallation)) {
        setError("Юрлицо или его настройки изменились. Результат сверки не применён; обновите страницу.");
        return;
      }
      if (!pendingMatches()) {
        setError("Локальный запрос изменился или недоступен. Результат сверки не применён; журнал не изменён.");
        return;
      }
      if (result.state === "found") readiness.recordOutcome?.(basis, "reservation", "confirmed", true);
      setReconcileResult(result);
    } catch (error) {
      if (contextCurrent()) {
        if (!pendingMatches()) setError("Локальный запрос изменился или недоступен. Результат сверки не применён; журнал не изменён.");
        else if (stage !== "reconcile") setError("Не удалось подтвердить настройки юрлица. Исходный запрос сохранён; повторный резерв заблокирован.");
        else setError(error instanceof Error ? error.message
          : "Сверка не подтверждена. Исходный запрос сохранён; повторный резерв заблокирован.");
      }
    } finally {
      if (reconcileFlight.current === flight) {
        reconcileFlight.current = null; lock.current = false;
        if (mounted.current) setBusy(false);
      }
    }
  }

  function returnToDistribution() {
    if (lock.current || !loaded || !ownerCurrent() || !reviseUnsent || !pending || !knownUnsent.current
        || dispatched.current || confirmedJournal.current || JSON.stringify(pending) !== JSON.stringify(knownUnsent.current)) return;
    if (readiness) {
      if (!readiness.ready || !readiness.canUse(basis)) return;
      const admitted = readiness.capture(basis);
      if (!admitted || !admitted()) return;
    }
    lock.current = true;
    try {
      discardUnsentReservation(pending);
      rememberUnsent(null);
      setPending(null); setReviseUnsent(false); setError("");
      setOriginsStale(true); setConfirmed(false); setConfirmedAllocations(new Set());
    } catch (e) {
      if (ownerCurrent()) setError(e instanceof Error ? e.message : "Не удалось проверить локальный запрос.");
    } finally { lock.current = false; }
  }

  const allocationProblem = preview ? allocationError(preview, allocations) : null;
  const originProblem = preview ? reservationOriginError(preview.lines, allocations, originPreviews, originDrafts) : "";
  const selectedWarehouses = allocations.some(row => row.warehouse.trim());
  const requests = reservationOriginRequests(allocations);
  const factsByPair = new Set(originPreviews.map(fact => `${fact.line_no}:${fact.warehouse}`));
  const sourceFactsCurrent = originsLoaded && !originsStale
    && requests.length === allocations.length && originPreviews.length === requests.length
    && requests.every(request => factsByPair.has(`${request.line_no}:${request.warehouse}`));
  const allocationInputsValid = sourceFactsCurrent && !allocationProblem && !originProblem;
  const allAllocationsConfirmed = allocationInputsValid && allocations.length > 0
    && allocations.every(row => confirmedAllocations.has(`${row.line_no}:${row.warehouse}`));
  const coveredLines = preview?.lines.filter(line => {
    const rows = allocations.filter(row => row.line_no === line.line_no);
    return rows.length > 0 && allocationError({ ...preview, lines: [line] }, rows) === null
      && rows.every(row => confirmedAllocations.has(`${row.line_no}:${row.warehouse}`)
        && allocationConfirmationProblem(row) === null);
  }).length ?? 0;
  const knownUnsentPending = !!pending && !!unsent && JSON.stringify(unsent) === JSON.stringify(pending);

  function allocationConfirmationProblem(allocation: Allocation): string | null {
    if (!preview || !originsLoaded || originsStale
        || !factsByPair.has(`${allocation.line_no}:${allocation.warehouse}`)) {
      return "Повторите проверку источников для выбранного склада.";
    }
    return reservationAllocationConfirmationError(preview, allocations, originPreviews, originDrafts, allocation);
  }

  function confirmAllocation(allocation: Allocation) {
    const key = `${allocation.line_no}:${allocation.warehouse}`;
    const problem = allocationConfirmationProblem(allocation);
    if (problem) { setError(problem); return; }
    setError("");
    setConfirmedAllocations(current => new Set(current).add(key));
    setOpenAllocations(current => { const next = new Set(current); next.delete(key); return next; });
  }

  function returnAllocationToAuto(allocation: Allocation) {
    const key = `${allocation.line_no}:${allocation.warehouse}`;
    const manual = new Set(manualOriginTouched); manual.delete(key);
    setManualOriginTouched(manual);
    setConfirmedAllocations(new Set()); setConfirmed(false); setError("");
    if (preview) {
      const suggestions = suggestLateReservationOrigins(preview.lines, allocations, originPreviews, originDrafts, manual);
      setOriginDrafts(current => {
        const next = { ...current };
        for (const [draftKey, values] of Object.entries(suggestions)) {
          if (!manual.has(draftKey)) next[draftKey] = values;
        }
        return next;
      });
    }
  }

  if (done) return <><p role="status">Резерв подтверждён. Оригинал счёта сохранён.</p>{error && <p role="alert">{error}</p>}</>;
  if (loaded && !pending && doc.reserve_mode === "on_order" && doc.reserve_status === "reserved") return <p>Товар зарезервирован.</p>;
  if (!pending && !canStartReservation) return <>
    {error && <p role="alert">{error}</p>}
    <p role="status">{loaded ? "Резерв недоступен для текущего состояния счёта." : "Проверяется сохранённый запрос резерва…"}</p>
  </>;
  return <details className="-mx-2 mt-2 min-w-0 rounded border border-line p-2 sm:mx-0 sm:p-3">
    <summary className="min-w-0 max-w-full [overflow-wrap:anywhere]">{pending ? "Сверка сохранённого запроса резерва" : "Зарезервировать поступивший товар"}</summary>
    {error && <p role="alert" className="my-2 text-red-600">{error}</p>}
    {pending ? <><p>{reconcileResult?.state === "found"
      ? "Подтверждение найдено. Исходный запрос сохранён; новый резерв заблокирован."
      : reconcileResult?.state === "not_observed"
        ? "Подтверждение не найдено. Исходный запрос сохранён; повторный резерв заблокирован."
        : journalWarning ? "Резерв подтверждён. Локальный журнал требует проверки; повторная отправка заблокирована."
          : `Запрос резерва для юрлица #${pending.command.organization_id} ожидает сверки. Не создавайте новый запрос.`}</p>
      {reconcileResult?.state === "found" && reconcileResult.reservation && reconcileResult.current_document && <div role="status" className="my-2 space-y-1 text-sm">
        <p>Исторический результат: резерв найден. На момент операции счёт был {invoiceStatusLabel[reconcileResult.reservation.status_at_reservation]}.</p>
        <p>Текущее состояние при сверке: счёт {invoiceStatusLabel[reconcileResult.current_document.status]}, товар {reserveStatusLabel[reconcileResult.current_document.reserve_status]}.</p>
        <p>Исходный запрос сохранён. Повторная запись резерва заблокирована.</p>
      </div>}
      {reconcileResult?.state === "not_observed" && <p role="status" className="my-2 text-sm">
        Подтверждение не найдено в доступных данных. Это не доказывает, что запись не произошла; исходный запрос сохранён, повторный резерв заблокирован.
      </p>}
      <button disabled={!loaded || busy || (knownUnsentPending
          ? !canStartReservation || !!readiness && (!readiness.ready || !readiness.ownerCurrent())
          : !readiness || !readiness.ready || !readiness.ownerCurrent())}
          onClick={() => reviseUnsent ? returnToDistribution() : knownUnsentPending ? void run(true) : void reconcilePending()}>
        {reviseUnsent ? "Вернуться к распределению" : knownUnsentPending ? "Проверить и отправить резерв" : "Сверить документы"}
      </button>
      {pending && !knownUnsentPending && <p>Сверка читает сохранённый запрос и не отправляет резерв повторно.</p>}</> : <fieldset disabled={!loaded || busy || !!readiness && !readiness.ready} className="min-w-0 max-w-full">
      <div className="my-2 flex min-w-0 max-w-full flex-wrap items-center gap-2">
        <span className="text-sm text-muted">Юрлицо задано в настройках.</span>
        <button disabled={!org || !doc.version || !doc.content_sha256} onClick={() => void run(false)}>
          {currentBasis ? preview && selectedWarehouses ? "Проверить партии" : "Проверить доступность" : "Сверить документы"}
        </button>
      </div>
      {!currentBasis && <p role="alert">Исходный документ изменился или недоступен. Распределение сохранено; новый резерв заблокирован.</p>}
      {preview && <><p>Резерв по строкам оригинала счёта. Физическая отгрузка оформляется отдельно.</p>
        {preview.lines.map(line => <div key={line.line_no} className="my-2 min-w-0 max-w-full">
          <p className="min-w-0 max-w-full [overflow-wrap:anywhere]">{line.line_no}. {line.name} · {line.sku_code} · {line.qty} {line.unit}</p>
          <p className="min-w-0 max-w-full [overflow-wrap:anywhere] text-sm text-muted">В оригинале · не резерв: исторический выбор не сохранён в снимке этого счёта.</p>
        </div>)}
        {allocations.map((allocation, index) => {
          const line = preview.lines.find(item => item.line_no === allocation.line_no);
          const fact = originPreviews.find(item => item.line_no === allocation.line_no && item.warehouse === allocation.warehouse);
          const selectedAvailability = preview.availability.rows.find(row => row.sku_code === line?.sku_code && row.warehouse === allocation.warehouse);
          const metadata = fact ? new Map(fact.origin_metadata.rows.map(row => [row.source_movement_id, row])) : new Map();
          const draftKey = `${allocation.line_no}:${allocation.warehouse}`;
          const isOpen = openAllocations.has(draftKey);
          const isManual = manualOriginTouched.has(draftKey);
          const isConfirmed = confirmedAllocations.has(draftKey);
          const currentParts = fact?.origin_choices.policy === "receipt_bound_v1"
            ? Object.entries(originDrafts[draftKey] ?? {}).flatMap(([sourceId, rawQty]) => {
              if (isUnselectedOriginQuantity(rawQty)) return [];
              const receipt = metadata.get(Number(sourceId));
              let qty: string;
              try { qty = exact(rawQty); } catch { return [`${receipt?.receipt_number ?? "Поступление"}: ввод не завершён`]; }
              return [`${receipt?.receipt_number ?? "Поступление"}${receipt?.batch_ref ? ` · партия ${receipt.batch_ref}` : ""} — ${qty} ${line?.unit ?? ""}`];
            }) : [];
          return <div className="my-3 min-w-0 max-w-full rounded border border-line p-2" key={`${draftKey}:${index}`}>
            <div className="my-2 flex min-w-0 max-w-full flex-wrap items-end gap-2">
              <span>Строка {allocation.line_no}</span>
              <select aria-label={`Склад распределения ${index + 1}`} className="min-w-0 max-w-full" value={allocation.warehouse} onChange={event => changeAllocations(rows => rows.map((row, rowIndex) => rowIndex === index ? { ...row, warehouse: event.target.value } : row))}>
                <option value="">Выберите склад</option>{preview.availability.rows.filter(row => row.sku_code === line?.sku_code).map(row => <option key={row.warehouse} value={row.warehouse} disabled={row.free === null || row.physical === null || allocations.some(other => other !== allocation && other.line_no === allocation.line_no && other.warehouse === row.warehouse)}>{row.warehouse} · свободно {row.free ?? "неизвестно"}</option>)}
              </select>
              {allocation.warehouse && <span className="basis-full min-w-0 max-w-full text-sm text-muted [overflow-wrap:anywhere] sm:hidden">
                Свободно на выбранном складе: {selectedAvailability?.free ?? "неизвестно"}
              </span>}
              <label className="flex min-w-0 max-w-full flex-col gap-1">
                <span className="min-w-0 max-w-full [overflow-wrap:anywhere]">Количество распределения</span>
                <input aria-label={`Количество распределения ${index + 1}`} className="min-w-0 max-w-full" inputMode="decimal" value={allocation.qty} onChange={event => changeAllocations(rows => rows.map((row, rowIndex) => rowIndex === index ? { ...row, qty: event.target.value } : row))} />
              </label>
              <button type="button" className="min-w-0 max-w-full [overflow-wrap:anywhere]" onClick={() => changeAllocations(rows => rows.filter((_, rowIndex) => rowIndex !== index))}>Убрать распределение {index + 1}</button>
            </div>
            {allocation.warehouse && fact?.origin_choices.policy === "receipt_bound_v1" && <section aria-label={`Партии строки ${allocation.line_no}`} className="min-w-0 max-w-full space-y-2">
              <p className="min-w-0 max-w-full [overflow-wrap:anywhere] text-sm">{isConfirmed ? "Проверено, резерв ещё не создан." : isManual ? "Ручной выбор: подтвердите распределение в панели." : "Предложено автоматически: раннее поступление первым. Подтвердите предложение."}</p>
              <p className="min-w-0 max-w-full [overflow-wrap:anywhere] text-sm">{currentParts.length ? `Текущие партии: ${currentParts.join("; ")}` : "Текущие партии не выбраны."}</p>
              <div className="flex flex-wrap items-center gap-2">
                <button type="button" hidden={isOpen || isManual || isConfirmed}
                  disabled={!!allocationConfirmationProblem(allocation)} onClick={() => confirmAllocation(allocation)}>Подтвердить предложение</button>
                <button type="button" aria-expanded={isOpen} aria-controls={`late-origins-${index}`}
                  onClick={() => setOpenAllocations(current => {
                    const next = new Set(current);
                    if (isOpen) next.delete(draftKey);
                    else next.add(draftKey);
                    return next;
                  })}>
                  {isOpen ? "Скрыть партии" : "Изменить партии"}
                </button>
              </div>
              <section id={`late-origins-${index}`} hidden={!isOpen} aria-label={`Текущие поступления строки ${allocation.line_no}`} className="min-w-0 max-w-full space-y-2">
                <p className="text-sm">Количество источника общее для всех строк этого SKU и склада. Пустое/нулевое значение означает, что партия не выбрана.</p>
                {fact.origin_choices.choices.map(choice => {
                  const receipt = metadata.get(choice.source_movement_id);
                  return <label key={choice.source_movement_id} className="flex min-w-0 max-w-full flex-wrap items-center gap-2 text-sm">
                    <span className="min-w-0 max-w-full [overflow-wrap:anywhere]">Поступление {receipt?.receipt_number ?? "неизвестно"}{receipt?.batch_ref ? ` · партия ${receipt.batch_ref}` : ""}
                      {receipt?.arrival_date ? ` · дата ${receipt.arrival_date}` : " · дата поступления неизвестна — выберите вручную"}
                      {` · свободно ${choice.free}`}</span>
                    <input aria-label={`Количество партии ${allocation.line_no} ${allocation.warehouse} ${choice.source_movement_id}`}
                      className="min-w-0 max-w-full" inputMode="decimal" value={originDrafts[draftKey]?.[String(choice.source_movement_id)] ?? ""}
                      onChange={event => {
                        const raw = event.target.value;
                        setOriginDrafts(current => {
                          const values = { ...(current[draftKey] ?? {}) }, sourceId = String(choice.source_movement_id);
                          if (isUnselectedOriginQuantity(raw)) delete values[sourceId]; else values[sourceId] = raw;
                          return { ...current, [draftKey]: values };
                        });
                        setManualOriginTouched(current => new Set(current).add(draftKey));
                        setConfirmedAllocations(new Set()); setConfirmed(false);
                      }} />
                  </label>;
                })}
                <div className="flex flex-wrap items-center gap-2">
                  {isManual && <button type="button" onClick={() => returnAllocationToAuto(allocation)}>Вернуть авто</button>}
                  <button type="button" aria-label={`Подтвердить распределение строки ${allocation.line_no}`}
                    disabled={!!allocationConfirmationProblem(allocation)} onClick={() => confirmAllocation(allocation)}>Подтвердить распределение</button>
                </div>
              </section>
            </section>}
            {allocation.warehouse && fact?.origin_choices.policy === "legacy" && <>
              <p className="text-sm">Для этого склада партии не привязаны; сервер проверит текущую политику при резерве.</p>
              <p className="text-sm">Текущие партии не выбраны; исторический выбор не сохранён.</p>
              <button type="button" aria-label={`Подтвердить распределение строки ${allocation.line_no}`}
                disabled={!!allocationConfirmationProblem(allocation)} onClick={() => confirmAllocation(allocation)}>
                {isConfirmed ? "Распределение проверено" : "Подтвердить распределение"}
              </button>
            </>}
            {allocation.warehouse && !fact && <p role="status" className="text-sm">Проверьте партии для выбранного склада.</p>}
          </div>;
        })}
        {preview.lines.map(line => <button type="button" key={line.line_no} className="mr-3 underline" onClick={() => changeAllocations(rows => [...rows, { line_no: line.line_no, warehouse: "", qty: line.qty }])}>Добавить склад для строки {line.line_no}</button>)}
        {originsStale && <p role="alert">Складские данные устарели. Повторите проверку доступности и партий.</p>}
        {allocationProblem && <p role="status" className="text-amber-700">{allocationProblem}</p>}
        {originProblem && <p role="status" className="text-amber-700">{originProblem}</p>}
        {!sourceFactsCurrent && selectedWarehouses && <p role="status">Подтвердить можно после проверки источников по всем выбранным строкам.</p>}
        <p className="mt-3 font-semibold [overflow-wrap:anywhere]">Счёт {doc.number} · версия {doc.version}</p>
        <p role="status" className={coveredLines === preview.lines.length ? "text-green-700" : "text-amber-700"}>
          Покрытие: {coveredLines} из {preview.lines.length} строк подтверждено. {coveredLines === preview.lines.length && "Резерв ещё не создан."}
        </p>
        <label className="my-2 block">
          <span className="block font-medium">Основание проверки склада</span>
          <input className="mt-1 w-full min-w-0 rounded border border-line bg-surface px-2 py-1.5"
            aria-describedby={evidenceHelpId} maxLength={1000} value={evidence}
            onChange={event => { setEvidence(event.target.value); setConfirmed(false); }} />
        </label>
        <p id={evidenceHelpId} className="text-muted">Укажите, по каким поступлениям или сверке проверены остатки.</p>
        <label className="my-2 flex items-start gap-2">
          <input type="checkbox" className="mt-0.5 shrink-0" checked={confirmed}
            onChange={event => setConfirmed(event.target.checked)} />
          <span>Подтверждаю полноту журнала склада</span>
        </label>
        <button className="max-w-full rounded bg-accent px-3 py-2 font-medium text-white disabled:opacity-60"
          disabled={!currentBasis || !allAllocationsConfirmed || !confirmed || !evidence.trim() || !!allocationProblem || !!originProblem}
          onClick={() => void run(true)}>Подтвердить резерв</button>
      </>}
    </fieldset>}
  </details>;
}

export const InvoiceLateReservation = withInstanceOrganization(InvoiceLateReservationWorkspace);
