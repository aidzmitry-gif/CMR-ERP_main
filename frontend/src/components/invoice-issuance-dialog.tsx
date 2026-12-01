"use client";

import { useInstanceOrganization,withInstanceOrganization } from "@/components/instance-organization-gate";

import { fetchRegisterOrganizations,type RegisterOrganization } from "@/lib/document-register-api";
import {
allocationError,clearPendingIfMatches,exact,
assertInvoiceOwner,completeInvoiceOwnerLease,invoiceOwnerRead,loadInvoiceV2Journal,matchingInvoiceV2Journal,ownedInvoicePending,prepareOwnedInvoice,previewOwnedInvoice,issueOwnedInvoice,reconcileOwnedInvoice,
readInvoiceIssuanceRoute,prepareInvoiceIssuanceV3FromPreview,issueInvoiceIssuanceV3,reconcileInvoiceIssuanceV3,
InvoiceError,InvoiceIssuanceV3AckStorageError,
invoiceItems,
issueInvoice,paymentTermText,loadPending,pendingMatchesStorage,prepareCommand,previewInvoice,reconcileInvoice,savePending,units,
type Allocation,type InvoiceInput,type InvoiceItem,type InvoicePreview,type InvoiceResult,type PendingInvoice,type InvoiceOwnerLease,type InvoiceV2Journal,
type InvoiceIssuanceRoute,type InvoiceIssuanceV3Journal,type InvoiceIssuanceV3Reconciliation,type InvoiceIssuanceV3Result
} from "@/lib/invoice-issuance-api";
import type { DealDoc } from "@/lib/api";
import { useUnsavedDocumentGuard } from "@/lib/use-unsaved-document-guard";
import { useCallback,useEffect,useLayoutEffect,useRef,useState } from "react";
import { createRoot } from "react-dom/client";
import { InvoiceDealPreparation } from "./invoice-deal-preparation";

const field = "block w-full rounded border border-line bg-surface p-2 text-ink";
const requisiteLabels: Record<string, string> = {
  address: "Адрес", legal_address: "Юридический адрес", postal_address: "Почтовый адрес",
  bank: "Банк", bank_name: "Банк", account: "Расчётный счёт", bank_account: "Расчётный счёт",
  bik: "БИК", bank_bic: "БИК", iban: "IBAN", unp: "УНП", director: "Руководитель",
  phone: "Телефон", email: "Электронная почта", registry_status: "Статус в реестре",
};
const requisiteLabel = (key: string) => requisiteLabels[key] ?? key.replaceAll("_", " ");
function requisiteText(value: unknown): string {
  if (value == null || value === "") return "Не указано";
  if (Array.isArray(value)) return value.map(requisiteText).join("; ");
  if (typeof value === "object") return Object.entries(value).map(([key, item]) => `${requisiteLabel(key)}: ${requisiteText(item)}`).join("; ");
  if (typeof value === "boolean") return value ? "Да" : "Нет";
  return String(value);
}
type Props = { draftPaymentTerms?: string; dealId: string; documentId?: number; initialMode?: "stock" | "on_order";
  ownerLease?: InvoiceOwnerLease; onScopeConfirmed?: () => void; onClose: (result: OwnedInvoiceIssuanceResult | null) => void };
function catalogPriceReference(price: InvoiceInput["pricing"][number]): price is Extract<InvoiceInput["pricing"][number], { catalog_price_version_id: number }> {
  return "catalog_price_version_id" in price;
}
function v3NullableString(value: unknown): string | null {
  if (value === null || typeof value === "string") return value;
  throw new InvoiceError("Текущий документ содержит некорректные факты. Повторный выпуск заблокирован.", undefined, true);
}
function v3NullableId(value: unknown): number | null {
  if (value === null || Number.isSafeInteger(value) && Number(value) > 0) return value as number | null;
  throw new InvoiceError("Текущий документ содержит некорректные факты. Повторный выпуск заблокирован.", undefined, true);
}
function v3InvoiceResult(receipt: InvoiceIssuanceV3Result, current: InvoiceIssuanceV3Result["document"], reconciled = false): InvoiceResult {
  const raw = current as Record<string, unknown>;
  if (typeof current.content_sha256 !== "string") throw new InvoiceError("Квитанция не содержит подтверждённую контрольную сумму документа.", undefined, true);
  const document: DealDoc = {
    id: current.id, kind: current.kind, number: current.number, status: current.status,
    onec_ref: v3NullableString(raw.onec_ref), amount: current.amount,
    payment_terms: v3NullableString(raw.payment_terms), delivery_terms: v3NullableString(raw.delivery_terms),
    draft_edit_token: current.draft_edit_token, valid_until: v3NullableString(raw.valid_until),
    reserve_mode: current.reserve_mode, reserve_status: current.reserve_status, version: current.version,
    supersedes_id: v3NullableId(raw.supersedes_id), superseded_by_id: v3NullableId(raw.superseded_by_id),
    original_state: current.original_state, content_sha256: current.content_sha256,
    replacement_reason: v3NullableString(raw.replacement_reason),
  };
  return { document, status: "issued", organization_id: receipt.organization_id,
    document_version: receipt.document_version, content_sha256: receipt.content_sha256,
    reservation_digest: receipt.reservation_digest, replayed: receipt.replayed, ...(reconciled ? { reconciled: true as const } : {}) };
}
function v3FoundInvoiceResult(found: Extract<InvoiceIssuanceV3Reconciliation, { state: "found" }>): InvoiceResult {
  return v3InvoiceResult(found.receipt, found.current_document, true);
}
function v3CurrentStateText(found: Extract<InvoiceIssuanceV3Reconciliation, { state: "found" }>): string {
  const current = found.current_document;
  const reserve = current.status !== "issued"
    ? `Активный резерв не подтверждён: текущий статус документа «${current.status}».`
    : current.reserve_mode === "on_order"
      ? `Текущий документ под заказ; статус резерва «${current.reserve_status}».`
      : current.reserve_status === "reserved"
        ? "По текущему документу резерв имеет статус «reserved»."
        : `Активный резерв не подтверждён: текущий статус резерва «${current.reserve_status}».`;
  return `Историческая квитанция подтверждает выпуск счёта ${found.receipt.document.number}. ${reserve}`;
}
function v3AcknowledgedStateText(receipt: InvoiceIssuanceV3Result): string {
  const doc = receipt.document;
  return `Сервер подтвердил выпуск счёта ${doc.number}. В исторической квитанции на момент выпуска статус документа «${doc.status}», статус резерва «${doc.reserve_status}». Текущее состояние ещё не сверено; повторная отправка заблокирована.`;
}
function v3SummaryScalar(value: unknown): string | number {
  return typeof value === "string" || typeof value === "number" ? value : "—";
}

export type InvoiceAcknowledgedOnlyResult = Readonly<{
  kind: "acknowledged_only";
  requestKey: string;
  receipt: InvoiceIssuanceV3Result;
  currentDocument: null;
}>;
type InvoicePendingIssuanceResult = Readonly<{ kind: "pending_issuance" }>;
export type OwnedInvoiceIssuanceResult = InvoiceResult | InvoiceAcknowledgedOnlyResult | InvoicePendingIssuanceResult;
export const INVOICE_ACKNOWLEDGED_ONLY_MESSAGE = "Выпуск подтверждён; текущее состояние документа и резерва не сверено";
export function isInvoiceAcknowledgedOnlyResult(value: OwnedInvoiceIssuanceResult | null): value is InvoiceAcknowledgedOnlyResult {
  return (value as InvoiceAcknowledgedOnlyResult | null)?.kind === "acknowledged_only";
}
export function isInvoicePendingIssuanceResult(value: OwnedInvoiceIssuanceResult | null): value is InvoicePendingIssuanceResult {
  return value !== null && "kind" in value && value.kind === "pending_issuance";
}

 function InvoiceIssuanceDialogWorkspace({ dealId, documentId, draftPaymentTerms, initialMode = "stock", onClose, ownerLease, onScopeConfirmed }: Props) {
  const organizationId = useInstanceOrganization().id;
  return <InvoiceDialogForScope key={`${organizationId}:${dealId}:${documentId ?? "new"}:${ownerLease?.nonce ?? "legacy"}`} organizationId={organizationId} dealId={dealId} documentId={documentId} draftPaymentTerms={draftPaymentTerms} initialMode={initialMode} onClose={onClose} ownerLease={ownerLease} onScopeConfirmed={onScopeConfirmed} />;
}

function InvoiceDialogForScope({ dealId, documentId, draftPaymentTerms, initialMode = "stock", onClose, ownerLease, organizationId, onScopeConfirmed }: Props & { organizationId: number }) {
  const [organizations, setOrganizations] = useState<RegisterOrganization[]>([]);
  const [items, setItems] = useState<InvoiceItem[]>([]);
  const org = String(organizationId);
  const [preparedOrg, setPreparedOrg] = useState("");
  const [mode, setMode] = useState<"stock" | "on_order">(initialMode);
  const [enteredCurrency, setEnteredCurrency] = useState<string | null>(null);
  const firstPriceCurrency = items[0]?.catalog_price?.currency;
  const defaultCurrency = documentId == null && firstPriceCurrency && /^[A-Z]{3}$/.test(firstPriceCurrency)
    && items.every(({ catalog_price }) => catalog_price?.currency === firstPriceCurrency
      && catalog_price.organization_id === organizationId)
    ? firstPriceCurrency : "";
  const currency = enteredCurrency ?? defaultCurrency;
  const [documentDate, setDocumentDate] = useState("");
  const [validUntil, setValidUntil] = useState("");
  const [usePaymentDate, setUsePaymentDate] = useState(false);
  const [payBy, setPayBy] = useState("");
  const [paymentBasis, setPaymentBasis] = useState("");
  const dueField = useRef<HTMLInputElement>(null);
  const basisField = useRef<HTMLInputElement>(null);
  const [pricing, setPricing] = useState<Record<number, { price: string; rate: string }>>({});
  const [pricingEvidence, setPricingEvidence] = useState("");
  const [evidence, setEvidence] = useState("");
  const [confirmed, setConfirmed] = useState(false);
  const [preview, setPreview] = useState<InvoicePreview | null>(null);
  const [allocations, setAllocations] = useState<Allocation[]>([]);
  const [pending, setPending] = useState<PendingInvoice | null>(null);
  const [ownedJournal, setOwnedJournal] = useState<InvoiceV2Journal | null>(null);
  const [ownedRoute, setOwnedRoute] = useState<InvoiceIssuanceRoute | null>(null);
  const [v3Journal, setV3Journal] = useState<InvoiceIssuanceV3Journal | null>(null);
  const [v3Found, setV3Found] = useState<Extract<InvoiceIssuanceV3Reconciliation, { state: "found" }> | null>(null);
  const [v3Acknowledged, setV3Acknowledged] = useState<{ requestKey: string; receipt: InvoiceIssuanceV3Result } | null>(null);
  const [explicitRetry, setExplicitRetry] = useState(false);
  const [completed, setCompleted] = useState<InvoiceResult | null>(null);
  const [busy, setBusy] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);
  const generation = useRef(0);
  const submitting = useRef(false);
  const capturedInput = useRef<InvoiceInput | null>(null);
  const root = useRef<HTMLDivElement>(null);
  const hasUnsavedInput = loaded && !pending && !completed && !v3Journal && !v3Acknowledged && !v3Found && (mode !== initialMode || currency !== defaultCurrency
    || usePaymentDate || payBy !== "" || paymentBasis !== "" || documentDate !== "" || validUntil !== "" || pricingEvidence !== "" || evidence !== ""
    || Object.values(pricing).some(value => value.price !== "" || value.rate !== ""));
  const confirmClose = useUnsavedDocumentGuard(hasUnsavedInput);
  const ownerCurrent = useCallback(() => !ownerLease || ownerLease.isCurrent(), [ownerLease]);
  const lastModalFocus = useRef<HTMLElement | null>(null);
  const focusedOnOpen = useRef(false);
  useEffect(() => {
    const forget = () => { lastModalFocus.current = null; };
    const outside = (event: Event) => { if (event.target instanceof Node && event.target !== document.body && event.target !== document.documentElement && !root.current?.contains(event.target)) forget(); };
    const hidden = () => { if (document.visibilityState !== "visible") forget(); };
    document.addEventListener("focusin", outside); document.addEventListener("pointerdown", outside, true);
    document.addEventListener("visibilitychange", hidden); window.addEventListener("blur", forget);
    return () => {
      forget(); document.removeEventListener("focusin", outside); document.removeEventListener("pointerdown", outside, true);
      document.removeEventListener("visibilitychange", hidden); window.removeEventListener("blur", forget);
    };
  }, []);
  useLayoutEffect(() => {
    const node = root.current, previous = lastModalFocus.current, active = document.activeElement;
    if ((!pending && !completed && !v3Journal && !v3Acknowledged && !v3Found) || !node || !previous || !ownerCurrent()
      || document.visibilityState !== "visible" || !document.hasFocus()) return;
    if (previous.isConnected && !node.contains(previous)) { lastModalFocus.current = null; return; }
    if (previous.isConnected && !previous.matches(":disabled")) return;
    // Repair only focus lost by this render. A deliberate move anywhere else wins.
    if (active !== document.body && active !== document.documentElement && active !== previous) return;
    node.focus({ preventScroll: true });
  });

  function close() {
    if (!confirmClose()) return;
    if (!ownerCurrent()) return onClose(null);
    if (v3Found) return onClose(v3FoundInvoiceResult(v3Found));
    if (v3Acknowledged) return onClose({ kind: "acknowledged_only", requestKey: v3Acknowledged.requestKey,
      receipt: v3Acknowledged.receipt, currentDocument: null });
    if (completed || !ownerLease) return onClose(completed);

    let outcome: InvoicePendingIssuanceResult | null = null;
    try {
      const route = readInvoiceIssuanceRoute(ownerLease, documentId ?? null);
      if ((route.kind === "exact_v2_issuance" || route.kind === "exact_v3_issuance") && route.journal.phase !== "rejected") {
        outcome = { kind: "pending_issuance" };
      }
    } catch { /* An unreadable journal cannot confirm an actionable request. */ }
    onClose(outcome);
  }

  useEffect(() => {
    const ticket = ++generation.current;
    let cancelled = false;
    capturedInput.current = null;
    async function load() {
      let journal: InvoiceV2Journal | null = null;
      let saved: PendingInvoice | null = null;
      if (ownerLease) {
        assertInvoiceOwner(ownerLease);
        if (ownerLease.context.organization_id !== Number(org) || ownerLease.context.expected_deal_identity.id !== Number(dealId)) throw new InvoiceError("Организация или сделка исходного окна изменилась.");
        const route = readInvoiceIssuanceRoute(ownerLease, documentId ?? null);
        if (ticket !== generation.current || !ownerCurrent()) return;
        setOwnedRoute(route); setOwnedJournal(null); setPending(null); setV3Journal(null); setV3Found(null);
        if (route.kind === "v1_opaque_conflict" || route.kind === "admission_conflict"
          || route.kind === "foreign_or_corrupt_conflict") {
          setOrganizations([]); setItems([]); setLoaded(true); setError("");
          return;
        }
        if (route.kind === "exact_v3_issuance") {
          setV3Journal(route.journal);
          if (route.journal.phase === "confirmed") {
            if (route.trusted && route.journal.result)
              setV3Acknowledged({ requestKey: route.journal.request.requestKey, receipt: route.journal.result });
            // StrictMode replays mount effects. Let the first setup be cancelled
            // before it can hold the per-deal gate for the duplicate setup.
            await Promise.resolve();
            if (cancelled || ticket !== generation.current || !ownerCurrent()) return;
            setBusy(true);
            try {
              const outcome = await reconcileInvoiceIssuanceV3(ownerLease, route.journal);
              if (ticket !== generation.current || !ownerCurrent()) return;
              if (outcome.state === "found") {
                setV3Acknowledged({ requestKey: route.journal.request.requestKey, receipt: outcome.receipt });
                const checked = readInvoiceIssuanceRoute(ownerLease, documentId ?? null);
                if (checked.kind !== "exact_v3_issuance" || checked.journal.phase !== "confirmed" || !checked.trusted)
                  throw new InvoiceError("Историческая квитанция сохранена, но текущую запись подтвердить не удалось. Повторный выпуск заблокирован.", undefined, true);
                setOwnedRoute(checked); setV3Journal(checked.journal); setV3Found(outcome);
              } else {
                setError("Текущая запись не подтверждена. Исторический запрос сохранён; повторная отправка заблокирована.");
              }
            } finally {
              if (ticket === generation.current && ownerCurrent()) setBusy(false);
            }
          }
          if (ticket === generation.current && ownerCurrent()) setLoaded(true);
          return;
        }
        if (route.kind === "exact_v2_issuance") journal = route.journal;
        saved = journal ? ownedInvoicePending(journal) : null;
      } else {
        setOwnedRoute(null); setOwnedJournal(null); setV3Journal(null); setV3Found(null);
        saved = loadPending(dealId);
      }
      const [orgs, lines] = await Promise.all([
        ownerLease ? invoiceOwnerRead(ownerLease, fetchRegisterOrganizations) : fetchRegisterOrganizations(),
        saved ? Promise.resolve([]) : ownerLease ? invoiceOwnerRead(ownerLease, () => invoiceItems(dealId)) : invoiceItems(dealId)]);
      if (ticket !== generation.current || !ownerCurrent()) return;
      if (saved && (saved.command.organization_id !== Number(org) || !orgs.some(o => o.id === saved.command.organization_id))) throw new InvoiceError("Нет доступа к юрлицу сохранённого запроса.", 403);
      setOrganizations(orgs); setItems(lines); setPending(saved); setOwnedJournal(journal); setExplicitRetry(false); setLoaded(true); setError("");
    }
    void load().catch(e => { if (ticket === generation.current && ownerCurrent()) { setLoaded(false); setError(e instanceof Error ? e.message : "Ошибка загрузки"); } });
    if (!focusedOnOpen.current) {
      focusedOnOpen.current = true;
      if (ownerCurrent() && document.visibilityState === "visible" && document.hasFocus()) root.current?.focus();
    }
    return () => { cancelled = true; generation.current += 1; };
  }, [dealId, documentId, attempt, org, ownerLease, ownerCurrent]);

  function invalidate() {
    generation.current += 1; setBusy(false); capturedInput.current = null; setPreview(null); setAllocations([]); setConfirmed(false); setError("");
  }
  function input(currentItems: readonly InvoiceItem[] = items): InvoiceInput {
    if (ownerLease) assertInvoiceOwner(ownerLease);
    if (!organizations.some(o => o.id === Number(org))) throw new InvoiceError("Выберите юрлицо.");
    if (preparedOrg !== org) throw new InvoiceError("Подтвердите организацию и покупателя сделки.");
    if (!/^[A-Z]{3}$/.test(currency)) throw new InvoiceError("Укажите код валюты из трёх заглавных букв.");
    const date = (v: string) => /^\d{4}-\d{2}-\d{2}$/.test(v) && !Number.isNaN(Date.parse(v)) && new Date(v).toISOString().slice(0, 10) === v;
    if (!date(documentDate) || !date(validUntil) || validUntil < documentDate) throw new InvoiceError("Укажите даты; срок действия не может быть раньше даты счёта.");
    if (!pricingEvidence.trim()) throw new InvoiceError("Укажите основание цен и ставок.");
    if (mode === "stock" && currentItems.some(item => item.origin_selection?.state !== undefined
        && (item.origin_selection.state !== "selected"
          || item.origin_selection.snapshot.organization_id !== Number(org)
          || item.origin_selection.snapshot.sku_id !== item.sku_id
          || units(item.origin_selection.snapshot.qty) !== units(exact(String(item.qty)))))) {
      throw new InvoiceError("Выбор партий устарел или не совпадает с количеством позиции. Со склада выпуск заблокирован; сверьте позицию сделки.");
    }
    return { ...(usePaymentDate ? { fixed_payment_term: { due_on: payBy, basis: paymentBasis.trim() } } : {}), reserve_mode: mode, organization_id: Number(org), currency, document_date: documentDate, valid_until: validUntil, pricing_evidence: pricingEvidence.trim(), pricing: currentItems.map(item => {
      if (item.catalog_price) {
        const saved = item.catalog_price;
        if (saved.organization_id !== Number(org) || saved.currency !== currency) throw new InvoiceError("Сохранённая цена каталога относится к другому юрлицу или валюте.");
        return { item_id: item.id, catalog_price_version_id: saved.version_id, catalog_price_digest: saved.content_digest };
      }
      const values = pricing[item.id] ?? { price: "", rate: "" };
      const rate = exact(values.rate);
      if (units(rate) > 10000n) throw new InvoiceError("Ставка должна быть от 0 до 100%. Применимость подтвердите отдельно.");
      return { item_id: item.id, unit_price_net: exact(values.price), vat_rate: rate };
    }) };
  }
  async function review() {
    if (ownerLease) { try { assertInvoiceOwner(ownerLease); } catch { return; } }
    if (usePaymentDate) {
      if (!/^\d{4}-\d{2}-\d{2}$/.test(payBy) || !dueField.current?.validity.valid) {
        setError("Укажите дату полной оплаты."); dueField.current?.focus(); return;
      }
      if (!paymentBasis.trim() || [...paymentBasis.trim()].length > 200) {
        setError("Укажите основание срока оплаты длиной до 200 знаков."); basisField.current?.focus(); return;
      }
    }
    const ticket = ++generation.current;
    setBusy(true); setError(""); setPreview(null); capturedInput.current = null; setConfirmed(false);
    try {
      const freshItems = ownerLease ? await invoiceOwnerRead(ownerLease, () => invoiceItems(dealId)) : await invoiceItems(dealId);
      if (ticket !== generation.current || !ownerCurrent()) return;
      setItems(freshItems);
      const values = input(freshItems);
      const result = ownerLease ? await previewOwnedInvoice(ownerLease, values, documentId, freshItems)
        : await previewInvoice(dealId, values, documentId, freshItems);
      if (ticket !== generation.current || !ownerCurrent()) return;
      capturedInput.current = values; setPreview(result);
      setAllocations(mode === "on_order" ? [] : result.lines.flatMap(line => {
        const item = freshItems.find(row => row.id === line.item_id);
        const selection = item?.origin_selection;
        if (selection?.state === "selected") return selection.snapshot.warehouses.map(group => ({
          line_no: line.line_no,
          warehouse: group.warehouse,
          qty: group.qty,
          origin_slices: group.origin_slices.map(slice => ({ ...slice })),
        }));
        return [{ line_no: line.line_no, warehouse: "", qty: line.qty }];
      }));
    } catch (e) { if (ticket === generation.current && ownerCurrent()) setError(e instanceof Error ? e.message : "Ошибка просмотра"); }
    finally { if (ticket === generation.current && ownerCurrent()) setBusy(false); }
  }
  async function submitOwned(retry = false) {
    if (!ownerLease || !ownedRoute || !ownerLease.isCurrent()) return;
    if (ownedRoute.kind === "fresh" || ownedRoute.kind === "exact_v3_issuance") return submitOwnedV3();
    if (ownedRoute.kind === "exact_v2_issuance" || ownedRoute.kind === "v2_replacement_preparation") return submitOwnedV2(retry);
  }
  async function submitOwnedV3() {
    if (!ownerLease || submitting.current || !ownerLease.isCurrent()) return;
    const ticket = generation.current; submitting.current = true; setBusy(true); setError("");
    let entry = v3Journal;
    let knownReceipt = v3Acknowledged?.receipt ?? null;
    let knownRequestKey = v3Acknowledged?.requestKey ?? null;
    try {
      assertInvoiceOwner(ownerLease);
      if (!entry && knownReceipt) throw new InvoiceError("Сервер подтвердил прежний выпуск, но его исходную запись нельзя сверить. Повторный выпуск заблокирован.", undefined, true);
      if (entry && knownRequestKey && entry.request.requestKey !== knownRequestKey)
        throw new InvoiceError("Подтверждённый выпуск относится к другой исходной записи. Новый выпуск заблокирован.", undefined, true);
      if (!entry) {
        if (ownedRoute?.kind !== "fresh" || !preview || !capturedInput.current || !confirmed)
          throw new InvoiceError("Получите просмотр и явно подтвердите выбранный режим выпуска.");
        entry = await prepareInvoiceIssuanceV3FromPreview(ownerLease, documentId, capturedInput.current,
          preview, allocations, evidence, items, null);
        if (ticket !== generation.current || !ownerLease.isCurrent()) return;
        setV3Journal(entry); setV3Found(null);
        setOwnedRoute({ kind: "exact_v3_issuance", journal: entry, trusted: false });
      }

      if (entry.phase === "prepared" && !knownReceipt) {
        try {
          knownReceipt = await issueInvoiceIssuanceV3(ownerLease, entry);
          knownRequestKey = entry.request.requestKey;
          if (ticket !== generation.current || !ownerLease.isCurrent()) return;
          setV3Acknowledged({ requestKey: knownRequestKey, receipt: knownReceipt });
        } catch (cause) {
          if (cause instanceof InvoiceIssuanceV3AckStorageError) {
            knownReceipt = cause.knownResult;
            knownRequestKey = entry.request.requestKey;
          }
          throw cause;
        }
        if (ticket !== generation.current || !ownerLease.isCurrent()) return;
      }

      const saved = readInvoiceIssuanceRoute(ownerLease, documentId ?? null);
      if (ticket !== generation.current || !ownerLease.isCurrent()) return;
      if (saved.kind !== "exact_v3_issuance") throw new InvoiceError("Исходный запрос счёта требует сверки. Новая отправка заблокирована.", undefined, true);
      setOwnedRoute(saved); setV3Journal(saved.journal); setV3Found(null);
      if (saved.journal.phase === "prepared")
        throw new InvoiceError("Подготовленный запрос не был отправлен. Повторная отправка пока заблокирована до сверки состояния.", undefined, true);

      const reconciled = await reconcileInvoiceIssuanceV3(ownerLease, saved.journal);
      if (ticket !== generation.current || !ownerLease.isCurrent()) return;
      if (reconciled.state === "not_observed") {
        const latest = readInvoiceIssuanceRoute(ownerLease, documentId ?? null);
        if (ticket !== generation.current || !ownerLease.isCurrent()) return;
        if (latest.kind !== "exact_v3_issuance") throw new InvoiceError("Исходный запрос требует сверки. Повторная отправка заблокирована.", undefined, true);
        setOwnedRoute(latest); setV3Journal(latest.journal);
        setError(knownReceipt
          ? `Сервер подтвердил выпуск счёта ${knownReceipt.document.number}, но текущую запись подтвердить не удалось. Повторная отправка и новый ключ заблокированы.`
          : "Подтверждение не найдено. Исходный запрос сохранён; повторная отправка и новый ключ заблокированы.");
        return;
      }
      knownReceipt = reconciled.receipt;
      knownRequestKey = saved.journal.request.requestKey;
      setV3Acknowledged({ requestKey: knownRequestKey, receipt: knownReceipt });
      const latest = readInvoiceIssuanceRoute(ownerLease, documentId ?? null);
      if (ticket !== generation.current || !ownerLease.isCurrent()) return;
      if (latest.kind !== "exact_v3_issuance" || latest.journal.phase !== "confirmed" || !latest.trusted)
        throw new InvoiceError("Историческая квитанция сохранена, но её текущий контекст не подтверждён. Повторный выпуск заблокирован.", undefined, true);
      setOwnedRoute(latest); setV3Journal(latest.journal); setV3Found(reconciled);
      setPending(null); setOwnedJournal(null); setExplicitRetry(false);
    } catch (cause) {
      if (ticket !== generation.current || !ownerLease.isCurrent()) return;
      if (cause instanceof InvoiceIssuanceV3AckStorageError) {
        knownReceipt = cause.knownResult;
        knownRequestKey ??= entry?.request.requestKey ?? null;
      }
      if (knownReceipt && knownRequestKey)
        setV3Acknowledged({ requestKey: knownRequestKey, receipt: knownReceipt });
      setV3Found(null);
      try {
        const latest = readInvoiceIssuanceRoute(ownerLease, documentId ?? null);
        setOwnedRoute(latest);
        if (latest.kind === "exact_v3_issuance") setV3Journal(latest.journal);
        else setV3Journal(null);
      } catch {
        setOwnedRoute({ kind: "admission_conflict" }); setV3Journal(null);
      }
      setError(knownReceipt
        ? `Сервер подтвердил выпуск счёта ${knownReceipt.document.number}, но текущее состояние не удалось сверить. Повторная отправка заблокирована.`
        : cause instanceof Error ? cause.message : "Результат не подтверждён. Исходный запрос сохранён; повторная отправка заблокирована.");
    } finally { submitting.current = false; if (ticket === generation.current && ownerLease.isCurrent()) setBusy(false); }
  }
  async function submitOwnedV2(retry = false) {
    if (!ownerLease || submitting.current || !ownerLease.isCurrent()) return;
    const ticket = generation.current; submitting.current = true; setBusy(true); setError("");
    let entry = ownedJournal;
    try {
      assertInvoiceOwner(ownerLease);
      const fresh = !entry;
      if (!entry) {
        if (!preview || !capturedInput.current || !confirmed) throw new InvoiceError("Получите просмотр и явно подтвердите выбранный режим выпуска.");
        entry = await prepareOwnedInvoice(ownerLease, documentId, capturedInput.current, preview, allocations, evidence, items);
        if (ticket !== generation.current || !ownerLease.isCurrent()) return;
        setOwnedJournal(entry); setPending(ownedInvoicePending(entry));
      }
      let result: InvoiceResult;
      if (fresh || retry) result = await issueOwnedInvoice(ownerLease, entry);
      else {
        const checked = await reconcileOwnedInvoice(ownerLease, entry);
        if (ticket !== generation.current || !ownerLease.isCurrent()) return;
        if (checked.state === "not_observed") {
          setExplicitRetry(true);
          setError("Квитанция пока не найдена. Это не доказывает отсутствие выпуска. Повтор исходного запроса возможен только отдельным нажатием с теми же фактами.");
          return;
        }
        result = checked.result;
      }
      if (ticket !== generation.current || !ownerLease.isCurrent()) return;
      setPending(null); setCompleted(result); setExplicitRetry(false);
      // The terminal record stays in the original scoped slot; no dealId-only deletion.
    } catch (cause) {
      if (ticket !== generation.current || !ownerLease.isCurrent()) return;
      setExplicitRetry(false);
      try {
        const saved = entry ? matchingInvoiceV2Journal(ownerLease, entry.request)
          : loadInvoiceV2Journal(ownerLease, "issuance", documentId ?? null);
        const rejected = saved?.phase === "rejected";
        setOwnedJournal(rejected ? null : saved); setPending(saved && !rejected ? ownedInvoicePending(saved) : null);
        if (rejected) invalidate();
      } catch { /* Retain the visible original and fail closed on unknown storage. */ }
      setError(cause instanceof Error ? cause.message : "Результат не подтверждён; исходный запрос сохранён.");
    } finally { submitting.current = false; if (ticket === generation.current && ownerLease.isCurrent()) setBusy(false); }
  }
  async function submit() {
    if (ownerLease) return submitOwned(explicitRetry);
    if (submitting.current) return;
    const ticket = generation.current;
    submitting.current = true; setBusy(true); setError("");
    let sent = pending;
    const replayingUnknown = Boolean(pending);
    try {
      if (!sent) {
        if (!preview || !capturedInput.current || !confirmed) throw new InvoiceError("Получите просмотр и явно подтвердите выбранный режим выпуска.");
        sent = prepareCommand(dealId, documentId, capturedInput.current, preview, allocations, evidence, items);
        savePending(sent); setPending(sent);
      }
      let result: InvoiceResult;
      if (replayingUnknown) {
        if (!pendingMatchesStorage(sent)) throw new InvoiceError("Сохранённый запрос изменился или недоступен. Выпуск заблокирован; проверьте историю счёта.", undefined, true);
        const reconciliation = await reconcileInvoice(sent);
        if (ticket !== generation.current) return;
        if (!pendingMatchesStorage(sent)) throw new InvoiceError("Сохранённый запрос изменился во время сверки. Выпуск заблокирован; проверьте историю счёта.", undefined, true);
        if (reconciliation.state === "found") result = reconciliation.result;
        else {
          // not_observed is only a snapshot. Replay the exact saved command once
          // after rechecking both the mounted scope and the saved bytes.
          if (ticket !== generation.current || !pendingMatchesStorage(sent)) {
            throw new InvoiceError("Сохранённый запрос или экран изменился. Повторный выпуск заблокирован.", undefined, true);
          }
          result = await issueInvoice(sent, { requireCurrentState: true });
        }
      } else result = await issueInvoice(sent);
      if (ticket !== generation.current) return;
      const cleared = clearPendingIfMatches(sent);
      setPending(null); setCompleted(result);
      if (!cleared) setError("Результат счёта подтверждён, но запись исходного запроса не удалось безопасно удалить. Новый выпуск заблокирован.");
    } catch (e) {
      if (ticket !== generation.current) return;
      const failure = e instanceof InvoiceError ? e : new InvoiceError("Результат запроса неизвестен. Повторите исходный запрос.", undefined, true);
      // A definite rejection of a first attempt did not issue anything. A retry
      // after uncertainty retains its original key even if a later attempt fails.
      if (sent && !replayingUnknown && failure.status && failure.status < 500 && !failure.uncertain) {
        if (clearPendingIfMatches(sent)) { setPending(null); invalidate(); }
        else { setPending(sent); setError("Исходный запрос отклонён, но его запись не удалось безопасно очистить. Новый выпуск заблокирован."); return; }
      }
      setError(failure.message);
    } finally { submitting.current = false; if (ticket === generation.current) setBusy(false); }
  }
  function trap(event: React.KeyboardEvent<HTMLDivElement>) {
    event.stopPropagation();
    if (event.key === "Escape") { event.preventDefault(); if (!busy) close(); }
    if (event.key !== "Tab") return;
    const controls = [...(root.current?.querySelectorAll<HTMLElement>(':is(button,input,select,textarea,a[href],[tabindex="0"]):not(:disabled)') ?? [])];
    const first = controls[0], last = controls.at(-1);
    if (!first) { event.preventDefault(); return; }
    if (event.shiftKey && (document.activeElement === first || document.activeElement === root.current)) { event.preventDefault(); last?.focus(); }
    else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
  }
  const title = completed ? `Счёт выпущен · сделка #${dealId} · документ #${completed.document.id}`
    : v3Found ? `Счёт подтверждён · сделка #${dealId} · документ #${v3Found.current_document.id}`
    : v3Acknowledged ? `Счёт подтверждён · сделка #${dealId} · документ #${v3Acknowledged.receipt.document.id}`
    : `Выпуск счёта · сделка #${dealId}${documentId ? ` · черновик #${documentId}` : ""}`;
  const allocationProblem = preview ? allocationError(preview, allocations, items) : null;
  const v3Command = v3Journal?.request.wire.command;
  const v3Prices = Array.isArray(v3Command?.pricing) ? v3Command.pricing as Readonly<Record<string, unknown>>[] : [];
  const v3Allocations = Array.isArray(v3Command?.allocations) ? v3Command.allocations as Readonly<Record<string, unknown>>[] : [];
  const v3AckMatchesJournal = Boolean(v3Acknowledged && v3Journal
    && v3Acknowledged.requestKey === v3Journal.request.requestKey);
  const routeConflict = ownedRoute?.kind === "v1_opaque_conflict" || ownedRoute?.kind === "admission_conflict"
    || ownedRoute?.kind === "foreign_or_corrupt_conflict";
  const showPreparation = loaded && !completed && !pending && !v3Journal && !v3Acknowledged && !v3Found && !routeConflict;
  if (ownerLease && !ownerLease.isCurrent()) return <div className="fixed inset-0 z-[300] flex items-center justify-center bg-black/50 p-3" onKeyDown={trap}>
    <div ref={root} onFocusCapture={event => { if (event.target instanceof HTMLElement) lastModalFocus.current = event.target; }} tabIndex={-1} role="dialog" aria-modal="true" aria-label="Выпуск счёта" className="max-h-[94vh] w-full max-w-5xl rounded-xl bg-surface p-5 text-ink shadow-xl">
      <p role="alert">Контекст счёта изменился. Данные исходного запроса сохранены; закройте окно и откройте его заново.</p>
      <button onClick={close} className="rounded border border-line p-2">Закрыть</button>
    </div>
  </div>;
  return <div className="fixed inset-0 z-[300] flex items-center justify-center bg-black/50 p-3" onPointerDown={e => e.stopPropagation()} onKeyDown={trap}>
    <div ref={root} onFocusCapture={event => { if (event.target instanceof HTMLElement) lastModalFocus.current = event.target; }} tabIndex={-1} role="dialog" aria-modal="true" aria-labelledby="invoice-issuance-title" className="max-h-[94vh] w-full max-w-5xl min-w-0 overflow-y-auto rounded-xl bg-surface p-5 text-ink shadow-xl">
      <div className="flex flex-wrap items-center justify-between gap-3"><h2 id="invoice-issuance-title" className="min-w-0 text-lg font-semibold [overflow-wrap:anywhere]">{title}</h2><button disabled={busy} onClick={close} className="rounded border border-line p-2">Закрыть</button></div>
      <p className="my-3 text-sm text-muted">Товарный счёт: согласованные цены и ставки, реквизиты из подтверждённых источников и выбранный режим поставки. Счета только на услуги пока недоступны. Новая версия выпускается после подтверждённого аннулирования старого счёта и сверки оплаты, отгрузки и резерва.</p>
      {error && <p role="alert" className="my-3 text-sm text-red-600">{error}</p>}
      {!loaded && <button disabled={busy} onClick={() => setAttempt(n => n + 1)} className="rounded border border-line p-2">Повторить загрузку</button>}
      {completed && <section role="status" className="space-y-3 rounded border border-emerald-600 p-3"><h3 className="font-semibold [overflow-wrap:anywhere]">Счёт {completed.document.number} выпущен; {completed.document.reserve_mode === "on_order" ? "под заказ — товар не зарезервирован" : "резерв подтверждён"}</h3><p>{completed.reconciled || completed.replayed ? "Подтверждён результат исходного запроса." : "Оригинал сохранён."}</p><a className="mr-4 underline" href={`/api/sales/documents/${completed.document.id}/render`} target="_blank" rel="noreferrer" onClick={() => onClose(completed)}>Открыть оригинал</a><button onClick={() => onClose(completed)}>Готово</button></section>}
      {loaded && ownerLease && routeConflict && <p role="status" className="my-3 text-sm text-amber-700">Сохранение счёта заблокировано: исходная запись требует отдельной сверки. Новые ключи и отправки не создаются.</p>}
      {ownerLease && v3Acknowledged && !v3Journal && !v3Found && <section role="status" className="space-y-3 rounded border border-amber-500 p-3">
        <h3 className="font-semibold [overflow-wrap:anywhere]">Подтверждённый выпуск счёта {v3Acknowledged.receipt.document.number}</h3>
        <p>{v3AcknowledgedStateText(v3Acknowledged.receipt)}</p>
        <p>Исходную запись не удалось загрузить. Повтор и новый ключ заблокированы.</p>
      </section>}
      {ownerLease && v3Journal && !v3Found && <section role="status" className="space-y-3 rounded border border-amber-500 p-3">
        <h3 className="font-semibold">Сохранён исходный запрос V3</h3>
        <p>Юрлицо #{v3SummaryScalar(v3Journal.request.wire.command.organization_id)} · {v3SummaryScalar(v3Journal.request.wire.command.currency)} · дата {v3SummaryScalar(v3Journal.request.wire.command.document_date)} · до {v3SummaryScalar(v3Journal.request.wire.command.valid_until)}. {v3Journal.request.wire.source === "draft" ? `Черновик #${v3Journal.request.wire.document_id}` : "Новый счёт"}.</p>
        {v3Journal.request.wire.command.fixed_payment_term != null && <p className="break-words">{paymentTermText(v3Journal.request.wire.command.fixed_payment_term)}</p>}
        <p>{v3Journal.request.wire.command.reserve_mode === "on_order" ? "Под заказ — без резерва" : "Со склада — с резервом"}</p>
        <ul className="text-sm">{v3Prices.map((price, index) => <li key={`${v3SummaryScalar(price.item_id)}:${index}`}>
          {typeof price.catalog_price_version_id === "number"
            ? `Позиция #${v3SummaryScalar(price.item_id)}: цена каталога, версия #${price.catalog_price_version_id}, digest ${v3SummaryScalar(price.catalog_price_digest)}.`
            : `Позиция #${v3SummaryScalar(price.item_id)}: нетто ${v3SummaryScalar(price.unit_price_net)} ${v3SummaryScalar(v3Command?.currency)}, НДС ${v3SummaryScalar(price.vat_rate)}%.`}
        </li>)}{v3Allocations.map((allocation, index) => <li key={`alloc:${index}`}>
          Строка {v3SummaryScalar(allocation.line_no)}: {v3SummaryScalar(allocation.warehouse)} · {v3SummaryScalar(allocation.qty)}
          {Array.isArray(allocation.origin_slices) && allocation.origin_slices.length > 0 && <ul>{(allocation.origin_slices as Readonly<Record<string, unknown>>[]).map((slice, sliceIndex) => <li key={`slice:${sliceIndex}`}>
            Движение #{v3SummaryScalar(slice.source_movement_id)} · строка поступления #{v3SummaryScalar(slice.receipt_line_id)} · количество {v3SummaryScalar(slice.qty)}
          </li>)}</ul>}
        </li>)}</ul>
        <p>Основание цен и ставок: {v3SummaryScalar(v3Command?.pricing_evidence)}.</p>
        {v3Command?.evidence != null && <p>Основание полноты физического журнала: {v3SummaryScalar(v3Command.evidence)}.</p>}
        <p>Следующий шаг: {v3Journal.request.wire.follow_up === null ? "не запрошен" : "сохранён в исходной команде"}.</p>
        <p className="break-all text-xs">Ключ: {v3Journal.request.requestKey}</p>
        {v3Acknowledged
          ? <p>{v3AckMatchesJournal ? v3AcknowledgedStateText(v3Acknowledged.receipt) : "Есть подтверждение другого сохранённого запроса. Выпуск заблокирован до отдельной сверки."}</p>
          : <p>{v3Journal.phase === "prepared" ? "Запрос подготовлен и ещё не отправлен." : `Текущий этап: ${v3Journal.phase}. Требуется сверка исходного запроса.`}</p>}
        <button disabled={busy || Boolean(v3Acknowledged && !v3AckMatchesJournal)} onClick={() => void submit()} className="rounded bg-accent px-4 py-2 text-white">
          {busy ? "Проверяем результат…" : v3Journal.phase === "prepared" && !v3Acknowledged ? "Выпустить подготовленный счёт" : "Сверить исходный запрос"}
        </button>
      </section>}
      {loaded && ownerLease && v3Found && <section role="status" className="space-y-3 rounded border border-emerald-600 p-3">
        <h3 className="font-semibold [overflow-wrap:anywhere]">Историческая квитанция: счёт {v3Found.receipt.document.number} выпущен</h3>
        <p>{v3CurrentStateText(v3Found)}</p>
        <p>Текущий документ #{v3Found.current_document.id}: статус «{v3Found.current_document.status}», резерв «{v3Found.current_document.reserve_status}».</p>
        <a className="mr-4 underline" href={`/api/sales/documents/${v3Found.current_document.id}/render`} target="_blank" rel="noreferrer" onClick={close}>Открыть оригинал</a>
        <button onClick={close}>Готово</button>
      </section>}
      {loaded && !completed && pending && <section className="space-y-3 rounded border border-amber-500 p-3">
        <h3 className="font-semibold">Сохранён исходный запрос; результат требует подтверждения</h3>
        <p>Юрлицо #{pending.command.organization_id} · {pending.command.currency} · дата {pending.command.document_date} · до {pending.command.valid_until}. {pending.documentId ? `Черновик #${pending.documentId}` : "Первый выпуск"}.</p>
        {pending.command.fixed_payment_term && <p className="break-words">{paymentTermText(pending.command.fixed_payment_term)}</p>}
        <p>{pending.command.reserve_mode === "on_order" ? "Под заказ — без резерва" : "Со склада — с резервом"}</p><p className="break-all text-xs">Ключ: {pending.command.request_key}</p>
        <ul className="text-sm">{pending.command.pricing.map(p => <li key={p.item_id}>{catalogPriceReference(p)
          ? `Позиция #${p.item_id}: сохранена ссылка на цену каталога, версия #${p.catalog_price_version_id}; повтор использует тот же выбор.`
          : `Позиция #${p.item_id}: нетто ${p.unit_price_net} ${pending.command.currency}, НДС ${p.vat_rate}%`}</li>)}{pending.command.allocations.map((a, i) => <li key={`allocation-${i}`}>Строка {a.line_no}: {a.warehouse} · {a.qty}</li>)}</ul>
        <p>Основание цен и ставок: {pending.command.pricing_evidence}. Журнал: {pending.command.evidence}.</p>
        <p>{ownerLease ? "Сверка не отправляет выпуск. Отдельный явный повтор сохраняет прежние ключ и факты. Закрытие окна сохраняет запрос в этой вкладке." : "Повтор использует тот же endpoint и полный состав запроса. Данные не редактируются и позиции повторно не добавляются. Закрытие окна сохраняет запрос в этой вкладке."}</p>
        <button disabled={busy} onClick={() => void submit()} className="rounded bg-accent px-4 py-2 text-white">{busy ? "Проверяем результат…" : ownerLease && !explicitRetry ? "Сверить исходный запрос" : "Повторить исходный запрос"}</button>
      </section>}
      {showPreparation && items.length === 0 && <p role="status">В сделке нет товарных строк. Добавьте товар из каталога, чтобы выпустить счёт.</p>}
      {showPreparation && <>
        <span className="text-sm text-muted">Юрлицо задано в настройках.</span>
        {org && <InvoiceDealPreparation org={org} dealId={dealId} ownerLease={ownerLease}
          allowInvoice={items.length > 0} onScopeConfirmed={onScopeConfirmed}
          onReady={ready => { setPreparedOrg(ready ? org : ""); if (!ready) invalidate(); }} />}
      </>}
      {showPreparation && items.length > 0 && <>
        <fieldset disabled={busy} className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <label>Режим выпуска<select aria-label="Режим выпуска" className={field} value={mode} onChange={e => { setMode(e.target.value as "stock" | "on_order"); invalidate(); }}><option value="stock">Со склада — с резервом</option><option value="on_order">Под заказ — без резерва</option></select></label>
          <label>Валюта<input aria-label="Валюта" className={field} maxLength={3} placeholder="Код валюты" value={currency} onChange={e => { setEnteredCurrency(e.target.value.toUpperCase()); invalidate(); }} /></label>
          <label>Дата счёта<input aria-label="Дата счёта" type="date" className={field} value={documentDate} onChange={e => { setDocumentDate(e.target.value); invalidate(); }} /></label>
          <label>Действителен до<input aria-label="Действителен до" type="date" className={field} value={validUntil} onChange={e => { setValidUntil(e.target.value); invalidate(); }} /></label>
          <div className="space-y-2 sm:col-span-2 lg:col-span-4">
            {draftPaymentTerms ? <div><p className="font-medium">Условия оплаты черновика</p>
              <p className="break-words">{draftPaymentTerms}</p><small>Для изменения условий вернитесь к редактированию черновика.</small></div> : <>
              <label><input type="checkbox" checked={usePaymentDate} onChange={e => { setUsePaymentDate(e.target.checked); invalidate(); }} /> Указать дату полной оплаты</label>
              {usePaymentDate && <div className="grid gap-3 sm:grid-cols-2">
                <label>Оплатить до включительно<input ref={dueField} type="date" required className={field} value={payBy} onChange={e => { setPayBy(e.target.value); invalidate(); }} /></label>
                <label>Основание срока<input ref={basisField} required className={field} placeholder="Например, договор № 12, п. 3" value={paymentBasis} onChange={e => { setPaymentBasis(e.target.value); invalidate(); }} /></label>
              </div>}
            </>}
          </div>
          <div className="min-w-0 overflow-x-auto sm:col-span-2 lg:col-span-4"><table className="w-full min-w-[36rem] text-sm"><thead><tr><th>Товар / строка</th><th>Количество</th><th>{items.some(item => item.catalog_price) ? "Цена" : "Цена нетто"}</th><th>Ставка НДС %</th></tr></thead><tbody>{items.map(item => <tr key={item.id}>
            <td>{item.name} · {item.sku_code} · #{item.id}</td><td>{item.qty}</td>
            <td>{item.catalog_price ? <><input aria-label={`Цена строки ${item.id}`} className={field} readOnly value={item.catalog_price.gross_unit} /><span className="text-xs">с НДС · {item.catalog_price.currency}</span></> : <><input aria-label={`Цена строки ${item.id}`} inputMode="decimal" className={field} value={pricing[item.id]?.price ?? ""} onChange={e => { setPricing(p => ({ ...p, [item.id]: { price: e.target.value, rate: p[item.id]?.rate ?? "" } })); invalidate(); }} />{items.some(row => row.catalog_price) && <span className="text-xs">без НДС</span>}</>}</td>
            <td>{item.catalog_price ? <input aria-label={`Ставка строки ${item.id}`} className={field} readOnly value={item.catalog_price.vat_rate} /> : <input aria-label={`Ставка строки ${item.id}`} inputMode="decimal" className={field} value={pricing[item.id]?.rate ?? ""} onChange={e => { setPricing(p => ({ ...p, [item.id]: { price: p[item.id]?.price ?? "", rate: e.target.value } })); invalidate(); }} />}</td>
          </tr>)}</tbody></table></div>
          <label className="sm:col-span-2 lg:col-span-4">Основание цен и ставок<textarea aria-label="Основание цен и ставок" maxLength={1000} className={field} value={pricingEvidence} onChange={e => { setPricingEvidence(e.target.value); invalidate(); }} /></label>
          <button disabled={!org || preparedOrg !== org} onClick={() => void review()} className="rounded border border-line p-2">{busy ? "Загрузка…" : "Получить предпросмотр"}</button>
        </fieldset>
        {preview && <section className="mt-4 space-y-3 border-t border-line pt-4">
          <h3 className="font-semibold">Проверьте реквизиты и суммы</h3>
          <p>Продавец: {preview.seller.name} · УНП {preview.seller.unp} · {preview.seller.address}. Банк {preview.seller.bank} · БИК {preview.seller.bik} · счёт {preview.seller.account}. Профиль #{preview.seller_profile.profile_id}, версия {preview.seller_profile.revision}.</p>
          <p>Покупатель: {preview.buyer.name} · УНП {preview.buyer.unp} · #{preview.buyer.counterparty_id}, версия {preview.buyer.revision}.</p>
          <dl className="grid gap-1 text-sm" aria-label="Реквизиты покупателя">{Object.entries(preview.buyer.requisites).map(([key, value]) => <div key={key} className="grid gap-1 sm:grid-cols-[12rem_1fr]"><dt className="text-muted">{requisiteLabel(key)}</dt><dd className="min-w-0 break-words">{requisiteText(value)}</dd></div>)}</dl>
          <p id="invoice-preview-scroll-help" className="text-xs text-muted">Если нужно, прокрутите таблицу по горизонтали.</p>
          <div role="region" aria-label="Строки и суммы счёта" aria-describedby="invoice-preview-scroll-help" tabIndex={0} className="min-w-0 overflow-x-auto"><table className="w-full min-w-[36rem] text-sm [&_td]:px-2 [&_th]:px-2"><thead><tr><th>Строка</th><th>Нетто</th><th>НДС</th><th>Всего</th></tr></thead><tbody>{preview.lines.map(line => <tr key={line.line_no}><td>{line.line_no} · {line.name}</td><td>{line.net}</td><td>{line.tax} ({line.vat_rate}%)</td><td>{line.total} {line.currency}</td></tr>)}</tbody></table></div>
          <div className="min-w-0 space-y-1 break-words"><p>Счёт действителен до {preview.valid_until.split("-").reverse().join(".")} включительно.</p>{preview.payment_terms && <p>{preview.payment_terms}</p>}</div>
          <p className="font-semibold">Всего: {preview.amount} {preview.currency}</p>
          {mode === "on_order" ? <fieldset disabled={busy} className="space-y-3"><p>Под заказ — товар не зарезервирован. Отгрузка потребует отдельного подтверждённого резерва.</p><label className="block"><input type="checkbox" checked={confirmed} onChange={e => setConfirmed(e.target.checked)} /> Подтверждаю выпуск без резерва и проверенные данные счёта</label><button disabled={!confirmed || busy} onClick={() => void submit()} className="rounded bg-accent px-4 py-2 text-white disabled:opacity-50">Выпустить счёт под заказ</button></fieldset> : <>
          <p className="text-sm">Доступность наблюдалась по физическому журналу WMS. Это не обещание наличия: сервер повторно проверит остаток при выпуске. Неизвестный остаток не считается нулём.</p>
          <fieldset disabled={busy} className="space-y-2">{allocations.map((a, i) => {
            const line = preview.lines.find(l => l.line_no === a.line_no)!;
            const sourceItem = items.find(item => item.id === line.item_id);
            const options = preview.availability!.rows.filter(r => r.sku_code === line.sku_code);
            if (a.origin_slices) {
              const metadata = sourceItem?.origin_selection?.snapshot.warehouses
                .find(group => group.warehouse === a.warehouse)?.metadata_rows ?? [];
              const metadataBySource = new Map(metadata.map(row => [row.source_movement_id, row]));
              return <div key={`${a.line_no}:${a.warehouse}`} className="rounded border border-line bg-sunken/50 p-2 text-sm">
                <div className="font-semibold">Строка {a.line_no} · {line.sku_code} · сохранённый склад {a.warehouse} · {a.qty}</div>
                <ul className="mt-1 text-xs text-muted">{a.origin_slices.map(slice => {
                  const row = metadataBySource.get(slice.source_movement_id);
                  return <li key={`${slice.source_movement_id}:${slice.receipt_line_id}`}>
                    Поступление {row?.receipt_number ?? "неизвестно"}{row?.batch_ref ? ` · партия ${row.batch_ref}` : ""} · количество {slice.qty}
                  </li>;
                })}</ul>
              </div>;
            }
            return <div key={i} className="flex flex-wrap items-end gap-2"><span>Строка {a.line_no} · {line.sku_code}</span>
              <label className="min-w-0 flex-1">Склад<select aria-label={`Склад распределения ${i + 1}`} className={field} value={a.warehouse} onChange={e => { setAllocations(rows => rows.map((r, n) => n === i ? { ...r, warehouse: e.target.value } : r)); setConfirmed(false); }}><option value="">Выберите склад</option>{options.map(r => <option key={r.warehouse} value={r.warehouse} disabled={r.free === null || r.physical === null}>{r.warehouse} · свободно {r.free ?? "неизвестно"} · физически {r.physical ?? "неизвестно"} · резерв {r.reserved}</option>)}</select></label>
              <label>Количество<input aria-label={`Количество распределения ${i + 1}`} inputMode="decimal" className={field} value={a.qty} onChange={e => { setAllocations(rows => rows.map((r, n) => n === i ? { ...r, qty: e.target.value } : r)); setConfirmed(false); }} /></label>
              <button className="rounded border border-line p-2" onClick={() => { setAllocations(rows => [...rows, { line_no: a.line_no, warehouse: "", qty: "" }]); setConfirmed(false); }}>Разделить строку {a.line_no}</button>
              <button className="rounded border border-line p-2" onClick={() => { setAllocations(rows => rows.filter((_, n) => n !== i)); setConfirmed(false); }}>Убрать распределение {i + 1}</button>
            </div>;
          })}
            {preview.lines.filter(l => !allocations.some(a => a.line_no === l.line_no)).map(line => <button key={line.line_no} onClick={() => setAllocations(rows => [...rows, { line_no: line.line_no, warehouse: "", qty: line.qty }])}>Добавить распределение строки {line.line_no}</button>)}
            <label className="block">Основание полноты физического журнала<textarea aria-label="Основание полноты физического журнала" className={field} maxLength={1000} value={evidence} onChange={e => { setEvidence(e.target.value); setConfirmed(false); }} /></label>
            <label className="block"><input type="checkbox" checked={confirmed} onChange={e => setConfirmed(e.target.checked)} /> Подтверждаю полноту физического журнала для выбранных складов и проверенные данные счёта</label>
            {allocationProblem && <p role="status" className="text-amber-700">{allocationProblem}</p>}
            <button disabled={busy || !confirmed || Boolean(allocationProblem) || !evidence.trim()} onClick={() => void submit()} className="rounded bg-accent px-4 py-2 text-white disabled:opacity-50">Выпустить счёт и зарезервировать</button>
          </fieldset></>}
        </section>}
      </>}
    </div>
  </div>;
}

function OwnedInvoiceBoundary(props: Props & { ownerLease: InvoiceOwnerLease }) {
  const [, redraw] = useState(0);
  useLayoutEffect(() => props.ownerLease.subscribe(() => redraw(value => value + 1)), [props.ownerLease]);
  // Keep this original owner's unsent form in memory, but remove its facts from
  // the rendered DOM on invalidation. Closing still uses the existing dirty guard.
  return <InvoiceDialogForScope {...props} organizationId={props.ownerLease.context.organization_id} />;
}
let active: { key: string; promise: Promise<OwnedInvoiceIssuanceResult | null>; token: object } | null = null;
export function openInvoiceIssuance(dealId: string, documentId?: number, initialMode?: "stock" | "on_order", ownerLease?: undefined, draftPaymentTerms?: string): Promise<InvoiceResult | null>;
export function openInvoiceIssuance(dealId: string, documentId: number | undefined, initialMode: "stock" | "on_order", ownerLease: InvoiceOwnerLease, draftPaymentTerms?: string, onScopeConfirmed?: () => void): Promise<OwnedInvoiceIssuanceResult | null>;
export function openInvoiceIssuance(dealId: string, documentId?: number, initialMode: "stock" | "on_order" = "stock",
                                    ownerLease?: InvoiceOwnerLease, draftPaymentTerms?: string, onScopeConfirmed?: () => void): Promise<OwnedInvoiceIssuanceResult | null> {
  if (ownerLease) { assertInvoiceOwner(ownerLease); if (ownerLease.context.expected_deal_identity.id !== Number(dealId)) throw new InvoiceError("Сделка не совпадает с владельцем окна."); }
  const key = `${dealId}:${documentId ?? "new"}:${initialMode}:${ownerLease ? `${ownerLease.key}:${ownerLease.nonce}` : "legacy"}`;
  if (active) return active.key === key ? active.promise : Promise.reject(new InvoiceError("Завершите открытый диалог выпуска другой сделки."));
  const host = document.createElement("div"); document.body.appendChild(host);
  const root = createRoot(host), priorFocus = document.activeElement, overflow = document.body.style.overflow;
  const token = {};
  document.body.style.overflow = "hidden";
  const promise = new Promise<OwnedInvoiceIssuanceResult | null>(resolve => {
    const props: Props = { dealId, documentId, initialMode, ownerLease, draftPaymentTerms, onScopeConfirmed, onClose: result => {
      const wasCurrent = !ownerLease || completeInvoiceOwnerLease(ownerLease);
      queueMicrotask(() => {
        const focusStillOwned = host.contains(document.activeElement) || document.activeElement === document.body;
        root.unmount(); host.remove();
        if (active?.token === token) {
          document.body.style.overflow = overflow;
          if (focusStillOwned && document.visibilityState === "visible" && document.hasFocus()
            && (!ownerLease || ownerLease.canApplyResult()) && priorFocus instanceof HTMLElement && priorFocus.isConnected
            && priorFocus !== document.body && priorFocus !== document.documentElement
            && !priorFocus.matches(":disabled") && !priorFocus.closest("[inert]")) priorFocus.focus();
          active = null;
        }
        resolve(wasCurrent && (!ownerLease || ownerLease.canApplyResult()) ? result : null);
      });
    } };
    root.render(ownerLease ? <OwnedInvoiceBoundary {...props} ownerLease={ownerLease} /> : <InvoiceIssuanceDialog {...props} />);
  });
  active = { key, promise, token }; return promise;
}
export function openOwnedInvoiceIssuance(owner: InvoiceOwnerLease, documentId?: number, initialMode: "stock" | "on_order" = "stock",
                                         draftPaymentTerms?: string, onScopeConfirmed?: () => void): Promise<OwnedInvoiceIssuanceResult | null> {
  assertInvoiceOwner(owner);
  return openInvoiceIssuance(String(owner.context.expected_deal_identity.id), documentId, initialMode, owner, draftPaymentTerms, onScopeConfirmed);
}

export const InvoiceIssuanceDialog = withInstanceOrganization(InvoiceIssuanceDialogWorkspace);
