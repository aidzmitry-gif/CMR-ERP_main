"use client";

import clsx from "clsx";
import { RefreshCw, Search, ShoppingCart, X } from "lucide-react";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import type { DealItemFull, SkuOption } from "@/lib/api";
import {
  buildOriginSelectionInput,
  CatalogOriginError,
  fetchCatalogOriginChoicesV2,
  quantityCents,
  quantityText,
} from "@/lib/catalog-origin-api";
import { proposeFifoOrigins } from "@/lib/catalog-fifo";
import {
  addOriginDealItem,
  freezeCatalogV2AddCommand, addCatalogV2DealItem, reconcileCatalogV2Receipt, catalogItemMatchesReceipt,
  readCatalogV2Pending, saveCatalogV2Pending, clearCatalogV2Rejected, CatalogV2WriteError, type CatalogV2Pending,
  COMBINED_PENDING_PREFIX, CURRENCY_ATTEMPT_PREFIX,
  originReceiptMatchesCommand, settlementFacts, settlementKey, readCatalogRecords, readCatalogPending, readCurrencyAttempt,
  repeatContextForCommand,
  savedCallContextForCommand, freezeSavedCallCombinedAddCommand, SavedCallItemWriteError,
  catalogRepeatSettledRows as verifyRepeatSettlements,
  type StoredCatalogPending, type StoredCurrencyAttempt,
  addCombinedCatalogOriginDealItem,
  DealItemCatalogApiError,
  fetchDealItemsStrict,
  freezeCombinedCatalogOriginAddCommand,
  getCatalogDealItemReceipt,
  reconcileCombinedCatalogOriginReceipt,
  type FrozenCatalogCombinedAddCommand,
  type HistoricalDealItemReceipt,
} from "@/lib/deal-item-catalog-api";
import { fetchDealCatalogPriceContextV2, freezeCatalogCurrencyV2Command, beginCatalogCurrencyV2Attempt,
  sendCatalogCurrencyV2Attempt, readCatalogCurrencyV2Evidence, type DealCatalogPriceContextV2,
  fetchDealCatalogPriceContext, prepareCatalogAddFromCurrentPrice, updateDealCatalogPriceCurrency,
  type CatalogPriceAddCapture, type DealCatalogPriceContext } from "@/lib/catalog-price-api";
import { marginOf, type SkuStock } from "@/lib/stock";
import { useCurrency } from "./currency-context";
import { catalogEmptyMessage, useNativeCatalogAvailability, pickerQuantity, pickerQuantityRaw, parsePickerQuantity, pickerQuantityBlockReason, PICKER_QUANTITY_ERROR, type CatalogPickerOriginDraft,
  type CatalogPickerExplicitChanges, type CatalogPickerScope, type PickerRow, type ProductPickerState } from "./product-picker";
import { orderedPickerColumns, compactSkuCode, type PickerWarehouseView } from "@/lib/catalog-picker-table";
import { PickerColumnsControl, usePickerColumns } from "./catalog-picker-columns";

/**
 * Компактная модалка подбора товара (порт sales-catalog-picker-compact.html —
 * 1С/Битрикс-стиль: дерево разделов + плотная таблица + попап «Ввод количества и цены»).
 * Данные/логика — общий `useProductPicker` (product-picker.tsx), тут только другая
 * презентация поверх того же стейта (не дублирует fetch/агрегацию остатков/маржу).
 *
 * ПОРОГ МАРЖИ («Макс. скидка N%», аналог 1С): в кодовой базе нет общей константы
 * AIOS_MIN_MARGIN на фронте (проверено — grep по MIN_MARGIN/FLOOR пуст), поэтому
 * заводим именованную локальную константу с явным полом.
 */
const MIN_MARGIN_FLOOR_PCT = 12; // нет общего порога маржи на фронте — если появится, взять из него

const VOLTAGE_PRESETS = [1.2, 1.5, 2, 3, 3.2, 3.6, 3.7, 6, 7.2, 12, 24, 36, 48, 72, 80, 96];
const CAPACITY_RANGES = [
  [0, 1], [1, 2], [2, 3], [3, 5], [5, 45], [45, 60], [60, 80],
  [80, 100], [100, 150], [150, 200], [200, 300], [300, 500],
  [500, 1000], [1000, Infinity],
] as const;
const capacityLabel = (lo: number, hi: number) => lo === 0 ? "до 1 Ач" : hi === Infinity ? "от 1000 Ач" : `${lo}–${hi} Ач`;
const capacityTooltip = (lo: number, hi: number) => lo === 0
  ? "Ёмкость больше 0 и до 1 Ач включительно; ноль и неизвестное значение не учитываются"
  : hi === Infinity
    ? `Ёмкость от ${lo} Ач включительно, без верхней границы; значение должно быть конечным`
    : `Ёмкость от ${lo} до ${hi} Ач, обе границы включены`;
const inCapacityRange = (value: number | null | undefined, lo: number, hi: number) =>
  value != null && Number.isFinite(value) && value > 0 && value >= lo && value <= hi;
const quickButtonClass = (selected: boolean) => clsx(
  "inline-flex h-[30px] shrink-0 items-center gap-1 rounded-md border px-2 text-[12px] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#245cf5] max-sm:h-9 disabled:cursor-not-allowed disabled:opacity-40",
  selected ? "border-[#245cf5] bg-[#245cf5] font-semibold text-white" : "border-line bg-surface text-muted hover:bg-accent/10",
);
const nativeQuantity = (value: string | null | undefined): number | null => {
  if (value == null || !/^-?\d+(?:\.\d+)?$/.test(value)) return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
};

function skuCategoryPath(sku: SkuOption): NonNullable<SkuOption["category_path"]> {
  const path = sku.category_path;
  if (Array.isArray(path) && path.length <= 32 && path.at(-1)?.id === sku.category_id
    && path.every(node => node && Number.isSafeInteger(node.id) && node.id > 0 && typeof node.name === "string" && node.name.trim())
    && new Set(path.map(node => node.id)).size === path.length) return path;
  return sku.category_id != null && sku.category_name ? [{ id: sku.category_id, name: sku.category_name }] : [];
}

interface RowVm {
  sku: SkuOption;
}

type OriginRowDraft = CatalogPickerOriginDraft;

function canonical(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  if (value && typeof value === "object") return `{${Object.entries(value).sort(([a], [b]) => a.localeCompare(b))
    .map(([key, item]) => `${JSON.stringify(key)}:${canonical(item)}`).join(",")}}`;
  return JSON.stringify(value) ?? "undefined";
}

export function catalogRepeatSettledRows(scope: CatalogPickerScope, rows: readonly PickerRow[], valid: () => boolean) {
  return verifyRepeatSettlements(scope, rows, valid, { reconcileCombinedCatalogOriginReceipt, getCatalogDealItemReceipt, fetchDealItemsStrict });
}

function persistCatalogSettlement(entry: StoredCatalogPending, receipt: HistoricalDealItemReceipt, current: DealItemFull) {
  const key = settlementKey(entry.command);
  const record = { schema: 1, pending_key: entry.key, pending_raw: entry.raw, receipt, current_facts: settlementFacts(current) };
  const raw = JSON.stringify(record), existing = sessionStorage.getItem(key);
  if (existing !== null) {
    if (canonical(JSON.parse(existing)) !== canonical(record)) throw new Error("Подтверждённая запись отличается от сохранённой.");
    return;
  }
  sessionStorage.setItem(key, raw);
  if (sessionStorage.getItem(key) !== raw) throw new Error("Не удалось сохранить подтверждение. Исходная команда сохранена для сверки.");
}


function persistCatalogPending(command: FrozenCatalogCombinedAddCommand, rowKey: string): StoredCatalogPending {
  const key = `${COMBINED_PENDING_PREFIX}${command.dealId}:${rowKey}`;
  const raw = JSON.stringify({ schema: 2, row_key: rowKey, command });
  try {
    if (sessionStorage.getItem(key) !== null) throw new Error();
    sessionStorage.setItem(key, raw);
    if (sessionStorage.getItem(key) !== raw) throw new Error();
    const saved = readCatalogPending(String(command.dealId)).find(item => item.key === key);
    if (!saved || saved.raw !== raw) throw new Error();
    return saved;
  } catch { throw new Error("Не удалось сохранить и прочитать исходную команду. POST не отправлен."); }
}

function clearCatalogPending(entry: StoredCatalogPending) {
  if (entry.settlementOnly) {
    if (sessionStorage.getItem(entry.key) !== null) throw new Error("Исходная команда появилась повторно; требуется сверка.");
    return;
  }
  if (sessionStorage.getItem(entry.key) !== entry.raw) throw new Error("Сохранённая команда изменилась; очистка заблокирована.");
  sessionStorage.removeItem(entry.key);
  if (sessionStorage.getItem(entry.key) !== null) throw new Error("Подтверждённый запрос не удалось очистить; нужна сверка.");
}
type CurrencyRejectionStatus = 401 | 403 | 404 | 409 | 422;
type CurrencyAttemptOutcome = { status: "not-sent" } | { status: "rejected"; httpStatus: CurrencyRejectionStatus } | { status: "saved"; editToken: string };
function currencyRejectionStatus(error: unknown): CurrencyRejectionStatus | null {
  if (!(error instanceof DealItemCatalogApiError)) return null;
  if (error.status === 401 && error.code === "auth") return 401;
  if (error.status === 403 && error.code === "forbidden") return 403;
  if (error.status === 404 && error.code === "not_found") return 404;
  if (error.status === 409 && error.code === "conflict") return 409;
  if (error.status === 422 && error.code === "validation") return 422;
  return null;
}
function finishCurrencyAttempt(attempt: StoredCurrencyAttempt, raw: string, outcome: CurrencyAttemptOutcome) {
  const key = CURRENCY_ATTEMPT_PREFIX + attempt.dealId, existing = sessionStorage.getItem(key);
  if (outcome.status === "not-sent" && existing !== raw && readCurrencyAttempt(String(attempt.dealId)) === null) return;
  const terminal = JSON.stringify({ schema: 2, attempt, outcome });
  if (existing === terminal) return;
  if (existing !== raw) throw new Error("Свидетельство попытки изменилось; дальнейшая запись заблокирована.");
  // Keep the original attempt alongside its known outcome. Never remove the only witness.
  sessionStorage.setItem(key, terminal);
  if (sessionStorage.getItem(key) !== terminal) throw new Error("Не удалось сохранить исход попытки; исходное свидетельство не удалялось.");
}


function catalogMoney(cents: bigint, currency: string): string {
  return `${cents / 100n}.${String(cents % 100n).padStart(2, "0")} ${currency}`;
}

function catalogCaptureCents(capture: CatalogPriceAddCapture, qty = "1.00"): bigint {
  const gross = capture.version.gross_unit;
  if (!gross || !/^\d+\.\d{2}$/.test(gross)) throw new Error("Цена не подтверждена");
  return (BigInt(gross.replace(".", "")) * quantityCents(qty) + 50n) / 100n;
}

function useCommittedCallback<Args extends unknown[], Result>(callback: (...args: Args) => Result) {
  const latest = useRef(callback);
  useLayoutEffect(() => { latest.current = callback; }, [callback]);
  return useCallback((...args: Args) => latest.current(...args), []);
}

export function CatalogPickerModal({
  dealId,
  counterparty = "",
  onClose,
  onCommitted,
  onItemsCommitted,
  state,
  errorMessage,
  saving = false,
}: {
  /** Реальная сделка — есть у deal-drawer и у звонка по СУЩЕСТВУЮЩЕЙ сделке. Для звонка по
   *  лиду/новому клиенту (сделки ещё нет) — не передаётся: «Перенести в документ» тогда не
   *  коммитит на бэк, а просто закрывает модалку (позиции остаются в общем `state.rows` —
   *  их подхватит commitOrder/createDeal вызывающей стороны, как раньше делал
   *  WarehousePickerModal). */
  dealId?: string;
  counterparty?: string;
  onClose: () => void;
  onCommitted?: () => void;
  /** Отдельный readback для подтверждённых строк, даже при частичном переносе/ошибке согласования. */
  onItemsCommitted?: (dealId: string) => void;
  /** Общий стейт подбора — переиспользуем из вызывающей стороны (окно звонка уже держит
   *  свой `useProductPicker`; drawer создаёт новый). Не дублируем fetch внутри модалки. */
  state: ProductPickerState;
  errorMessage?: string | null;
  saving?: boolean;
}) {
  const picker = state;
  const v2 = picker.catalogV2;
  const [v2Pending, setV2Pending] = useState<CatalogV2Pending[]>([]);
  const [v2CurrencyUnknown, setV2CurrencyUnknown] = useState(false);
  const { skus, unitlessSkuCount, catalogStatus, rows } =
    picker;
  const { fmt } = useCurrency();
  const columnSettings = usePickerColumns();
  const visibleColumns = orderedPickerColumns(columnSettings.columns).filter((c) => columnSettings.columns[c.id].visible);
  const [warehouseQuery, setWarehouseQuery] = useState("");
  const native = useNativeCatalogAvailability(skus, warehouseQuery);
  const nativeRows = useMemo(() => new Map(native.availability?.rows.map((row) => [row.sku_id, row]) ?? []), [native.availability]);
  const nativeView = (sku: SkuOption): PickerWarehouseView[] => {
    if (!native.selectedWarehouse) return [];
    const row = nativeRows.get(sku.id);
    return [{ warehouse: native.selectedWarehouse.title,
      on: nativeQuantity(row?.physical), reserved: nativeQuantity(row?.reserved),
      free: nativeQuantity(row?.free), prices: [] }];
  };

  const [query, setQuery] = useState("");
  const [exact, setExact] = useState(false);
  const [inStockOnly, setInStockOnly] = useState(false);
  const [categoryId, setCategoryId] = useState<number | null>(null);
  const [voltage, setVoltage] = useState<number | null>(null);
  const [capacityRange, setCapacityRange] = useState<number | null>(null);
  const [pageSelection, setPageSelection] = useState({ key: "", index: 0 });
  const [committing, setBusy] = useState(false);
  const [verifying, setVerifying] = useState(false);
  const [priceBusy, setPriceBusy] = useState<string | null>(null);
  const [contextStatus, setContextStatus] = useState<"loading" | "ready" | "error">("loading");
  const [contextError, setContextError] = useState<string | null>(null);
  const [storedPending, setStoredPending] = useState<StoredCatalogPending[]>([]);
  const [storageError, setStorageError] = useState<string | null>(null);
  const [currencyAttempt, setCurrencyAttempt] = useState<StoredCurrencyAttempt | null>(null);
  const [conditionsOpen, setConditionsOpen] = useState(false);
  const [dateInput, setDateInput] = useState("");
  const [currencyInput, setCurrencyInput] = useState("");
  const contextReadGeneration = useRef(0);
  const priceReadGeneration = useRef(0);
  const dealFlight = useRef<{ dealId: string; generation: number; scopeKey: string; ownerCurrent: () => boolean } | null>(null);
  const transferLock = useRef<{ ownerCurrent: () => boolean } | null>(null);
  const transferGeneration = useRef(0);
  useLayoutEffect(() => {
    dealFlight.current = null;
    transferLock.current = null;
    setBusy(false);
    setVerifying(false);
  }, [picker.catalogOwnerGeneration, dealId]);
  const busy = committing || verifying || saving || priceBusy !== null;
  const priceWarehousePending = Boolean(native.requestedWarehouse
    && (native.status !== "ready" || !native.selectedWarehouse));
  const [toast, setToast] = useState<string | null>(null);
  const toastTimer = useRef<number | null>(null);
  const toastMounted = useRef(true);
  const [legacyOriginDrafts, setLegacyOriginDrafts] = useState<Record<string, OriginRowDraft>>({});
  const callMode = !dealId && Boolean(picker.callRetentionStatus && picker.callRetentionStatus !== "none");
  const callDraft = callMode ? picker.callDraft : null;
  const callScopeKey = callDraft ? canonical(callDraft.scope) : null;
  const callNativeScopeMatches = Boolean(callDraft && native.organization?.id === callDraft.scope.organizationId
    && native.organization?.revision === callDraft.scope.installationRevision);
  const callUnmountInvalidation = useRef(callMode ? picker.invalidateCallConfirmations : undefined);
  useEffect(() => {
    const invalidate = callUnmountInvalidation.current;
    return () => { invalidate?.(); };
  }, []);
  const dealScope: CatalogPickerScope | null = dealId && /^[1-9]\d*$/.test(dealId)
    && Number(dealId) <= 2_147_483_647 && native.organization?.revision
    ? { dealId: Number(dealId), organizationId: native.organization.id, installationRevision: native.organization.revision } : null;
  const scopeKey = JSON.stringify(dealScope);
  const ownedDraft = dealScope && picker.catalogDraft
    && canonical(dealScope) === canonical(picker.catalogDraft.scope) ? picker.catalogDraft : null;
  const priceContext = ownedDraft?.context;
  const originDrafts: Record<string, OriginRowDraft> = dealId
    ? Object.fromEntries(Object.entries(ownedDraft?.rows ?? {}).flatMap(([key, draft]) => draft.originDraft ? [[key, draft.originDraft]] : []))
    : callMode ? callDraft?.origins ?? {} : legacyOriginDrafts;
  function setOriginDrafts(change: (drafts: Record<string, OriginRowDraft>) => Record<string, OriginRowDraft>) {
    if (dealId) { if (dealScope) picker.setCatalogOriginDrafts(dealScope, change); }
    else if (callMode) { if (callNativeScopeMatches) picker.setCallOriginDrafts(change); }
    else setLegacyOriginDrafts(change);
  }
  function cancelOriginReads() {
    originReadGeneration.current += 1;
    setOriginDrafts(current => {
      if (!Object.values(current).some(draft => draft.status === "loading")) return current;
      return Object.fromEntries(Object.entries(current).map(([key, draft]) => [key,
        draft.status === "loading" ? { ...draft, status: "idle", contextKey: undefined, confirmed: undefined } : draft]));
    });
  }
  const [originPanelRowKey, setOriginPanelRowKey] = useState<string | null>(null);
  const originReadGeneration = useRef(0);
  const originEditGenerations = useRef<Record<string, number>>({});
  const originScopeGeneration = useRef(0);
  const originQtyGenerations = useRef<Record<string, number>>({});
  const pendingStepRefresh = useRef<{ key: string; qty: string; scope: string } | null>(null);
  const originScopeSignature = JSON.stringify([dealId, native.organization?.id, native.organization?.revision,
    native.selectedWarehouse?.id, native.selectedWarehouse?.name, native.selectedWarehouse?.title]);
  const priorOriginScopeSignature = useRef(originScopeSignature);
  const committedOriginScopeSignature = useRef(originScopeSignature);
  if (priorOriginScopeSignature.current !== originScopeSignature) {
    priorOriginScopeSignature.current = originScopeSignature;
    originScopeGeneration.current += 1;
  }
  useLayoutEffect(() => {
    if (committedOriginScopeSignature.current !== originScopeSignature) {
      committedOriginScopeSignature.current = originScopeSignature;
      transferGeneration.current += 1;
      originReadGeneration.current += 1;
      transferLock.current = null;
      setVerifying(false);
      setBusy(false);
    }
  }, [originScopeSignature]);
  const [kbdIndex, setKbdIndex] = useState(-1);
  const [popover, setPopover] = useState<{ sku: SkuOption; row?: PickerRow } | null>(null);
  const popoverSku = popover?.sku;
  const popoverRow = popover?.row ? rows.find(row => row.rowKey === popover.row?.rowKey) : undefined;
  function setPopoverSku(sku: SkuOption | null, row = rows.find((r) => r.skuId === sku?.id)) {
    setPopover(sku ? { sku, row } : null);
  }
  const [transferError, setTransferError] = useState<string | null>(null);
  const searchRef = useRef<HTMLInputElement>(null);

  const agreedPriceOf = (row: PickerRow) => picker.agreedPriceOf(row, false);
  const rowKeyOf = (row: PickerRow) => row.rowKey ?? `legacy:${row.skuId}`;
  const basketSignature = JSON.stringify(rows.map((row) => ({
    rowKey: rowKeyOf(row), skuId: row.skuId, code: row.code, qty: row.qty, qtyText: pickerQuantityRaw(row), picked: row.picked,
    priceOverride: row.priceOverride, unitPrice: row.unitPrice,
  })));
  const originSignature = JSON.stringify(Object.keys(originDrafts).sort().map((key) => {
    const draft = originDrafts[key];
    return [key, draft.status, draft.contextKey, draft.qtyAtLoad, draft.facts?.digest,
      draft.allocations, draft.confirmed, draft.legacyConfirmed];
  }));
  const transferDataRef = useRef({ basketSignature, originSignature, rows, selectedRows: picker.pickedRows, dealId, counterparty, originScopeSignature });
  transferDataRef.current = { basketSignature, originSignature, rows, selectedRows: picker.pickedRows, dealId, counterparty, originScopeSignature };
  const conditionsSignature = canonical([ownedDraft?.conditions, priceContext?.edit_token,
    priceContext?.currency_active, priceContext?.organization_default_revision]);
  const settlementDraftSignature = canonical([ownedDraft?.rows, ownedDraft?.warehouse]);
  const workflowRef = useRef({ scopeKey, conditionsSignature });
  useLayoutEffect(() => { workflowRef.current = { scopeKey, conditionsSignature }; }, [scopeKey, conditionsSignature]);
  function currentOperation(row?: PickerRow, checkOrigins = true) {
    const quantityCurrent = picker.captureQuantityEditGuard();
    const generation = transferGeneration.current;
    const ownerCheck = picker.catalogOwnerIsCurrent;
    const rowCheck = picker.catalogRowIsCurrent;
    const captured = transferDataRef.current;
    const rowKey = row?.rowKey, raw = row ? pickerQuantityRaw(row) : null;
    return () => Boolean(dealId && toastMounted.current && ownerCheck(dealId)
      && generation === transferGeneration.current && quantityCurrent()
      && transferDataRef.current.dealId === dealId
      && workflowRef.current.scopeKey === scopeKey && workflowRef.current.conditionsSignature === conditionsSignature
      && (!checkOrigins || transferDataRef.current.originSignature === captured.originSignature)
      && (!row || (row.rowKey === rowKey && pickerQuantityRaw(row) === raw && rowCheck(dealId, row))));
  }
  const basketKeys = rows.map(row => row.rowKey).join("|");
  const markRows = useCommittedCallback(() => {
    if (dealId) picker.markCatalogRows(dealId);
  });
  useEffect(() => markRows(), [dealId, basketKeys, markRows]);
  useEffect(() => {
    if (!dealId) return;
    if (v2) return;
    try {
      setStoredPending(readCatalogPending(dealId));
      setCurrencyAttempt(readCurrencyAttempt(dealId));
      setStorageError(null);
    } catch (error) { setStorageError(error instanceof Error ? error.message : "Хранилище недоступно."); }
  }, [dealId, v2]);
  const loadDealCatalogContext = useCommittedCallback(() => {
    if (!dealId || !dealScope || !picker.catalogOwnerIsCurrent(dealId)) return;
    let alive = true;
    const ticket = ++contextReadGeneration.current;
    const ownerCheck = picker.catalogOwnerIsCurrent;
    picker.bindCatalogDraft(dealScope);
    priceReadGeneration.current += 1;
    setPriceBusy(null);
    setContextStatus("loading");
    setContextError(null);
    void (async () => {
      try {
        const context = await readFreshContext();
        if (!alive || ticket !== contextReadGeneration.current || !ownerCheck(dealId)) return;
        picker.setCatalogContext(dealScope, context);
        const attempt = v2 ? null : readCurrencyAttempt(dealId);
        setCurrencyAttempt(attempt);
        if (attempt) picker.setCatalogCurrencySave(dealScope, { ...attempt, status: "unknown" }, attempt.scope);
        setContextStatus("ready");
      } catch (error) {
        if (!alive || ticket !== contextReadGeneration.current || !ownerCheck(dealId)) return;
        setContextStatus("error");
        setContextError(error instanceof Error ? error.message : "Не удалось прочитать условия цены.");
      }
    })();
    return () => { alive = false; };
  });
  useEffect(() => loadDealCatalogContext(), [scopeKey, dealId, picker.catalogOwnerGeneration, loadDealCatalogContext]);
  const restoredWarehouse = useRef<string | null>(null);
  const restoreWarehouse = useCommittedCallback(() => {
    if (!dealId || !dealScope || !ownedDraft || native.status !== "ready" || restoredWarehouse.current === scopeKey) return;
    restoredWarehouse.current = scopeKey;
    if (!native.requestedWarehouse && ownedDraft.warehouse) native.selectWarehouse(ownedDraft.warehouse);
  });
  useEffect(() => restoreWarehouse(), [dealId, scopeKey, ownedDraft, native.status, restoreWarehouse]);
  const restoredCallWarehouse = useRef<string | null>(null);
  useEffect(() => {
    if (!callMode || !callDraft || !callNativeScopeMatches || native.status !== "ready" || restoredCallWarehouse.current === callScopeKey) return;
    restoredCallWarehouse.current = callScopeKey;
    if (!native.requestedWarehouse && callDraft.warehouse) native.selectWarehouse(callDraft.warehouse);
  }, [callMode, callScopeKey, callNativeScopeMatches, callDraft, native]);
  const casUnknown = Boolean(v2CurrencyUnknown || currencyAttempt || (ownedDraft?.currencySave.status === "unknown")
    || ownedDraft?.currencySave.status === "saving");
  const currentCapture = (row: PickerRow) => {
    const draft = row.rowKey ? ownedDraft?.rows[row.rowKey] : undefined;
    const capture = draft?.priceSnapshot;
    return pickerQuantity(row) !== null && contextStatus === "ready" && priceContext?.currency_active === true && draft?.priceConfirmed
      && capture?.currency === ownedDraft?.conditions.currency && capture?.as_of === ownedDraft?.conditions.asOf
      ? capture : null;
  };
  function tablePriceCapture(skuId: number): CatalogPriceAddCapture | null {
    if (!dealId || !ownedDraft || !priceContext || casUnknown || contextStatus !== "ready"
      || priceContext.currency_active !== true || priceContext.deal_id !== ownedDraft.scope.dealId
      || priceContext.organization_id !== ownedDraft.scope.organizationId
      || priceContext.installation_revision !== ownedDraft.scope.installationRevision
      || priceContext.currency !== ownedDraft.conditions.currency
      || !ownedDraft.conditions.asOf || !ownedDraft.conditions.currency) return null;
    const matchingRows = rows.filter(row => row.skuId === skuId);
    if (!matchingRows.length) return null;
    const captures = matchingRows.map(currentCapture);
    if (captures.some(capture => !capture)) return null;
    const capture = captures[0]!;
    const version = capture.version;
    if (capture.sku_id !== skuId || capture.organization_id !== ownedDraft.scope.organizationId
      || capture.expected_installation_revision !== ownedDraft.scope.installationRevision
      || capture.currency !== ownedDraft.conditions.currency || capture.as_of !== ownedDraft.conditions.asOf
      || capture.selection.version_id !== version.id || capture.selection.content_digest !== version.content_digest
      || capture.selection.selected_on !== capture.as_of || capture.selection.currency !== capture.currency
      || version.organization_id !== capture.organization_id || version.sku_id !== skuId
      || version.currency !== capture.currency || version.state !== "active" || version.effective_from > capture.as_of
      || !Number.isSafeInteger(version.id) || version.id <= 0
      || !/^[0-9a-f]{64}$/.test(version.content_digest)
      || !version.gross_unit || !/^(0|[1-9][0-9]{0,11})\.[0-9]{2}$/.test(version.gross_unit)) return null;
    const signature = (value: CatalogPriceAddCapture) => JSON.stringify([
      value.organization_id, value.sku_id, value.expected_installation_revision, value.currency, value.as_of,
      value.selection.version_id, value.selection.content_digest, value.selection.selected_on, value.selection.currency,
      value.version.id, value.version.organization_id, value.version.sku_id, value.version.currency,
      value.version.revision, value.version.effective_from, value.version.state, value.version.gross_unit,
      value.version.content_digest,
    ]);
    const exactIdentity = signature(capture);
    return captures.every(candidate => signature(candidate!) === exactIdentity) ? capture : null;
  }
  function catalogRowTotal(row: PickerRow): string {
    const capture = currentCapture(row);
    return capture ? catalogMoney(catalogCaptureCents(capture, rowOriginQty(row)), capture.currency) : "—";
  }
  function catalogOrderTotal(): string {
    let total = 0n;
    for (const row of picker.pickedRows) {
      const capture = currentCapture(row);
      if (!capture) return "Цена не подтверждена";
      total += catalogCaptureCents(capture, rowOriginQty(row));
    }
    return ownedDraft?.conditions.currency ? catalogMoney(total, ownedDraft.conditions.currency) : "Цена не подтверждена";
  }
  const quantityBlock = pickerQuantityBlockReason(rows);
  const manualOrderTotal = picker.pickedRows.reduce((total, row) => total + (agreedPriceOf(row) ?? 0) * row.qty, 0);
  const savedCallMode = Boolean(dealId && picker.savedCallItemBinding(dealId).kind !== "ordinary");
  const savedCallRecovery = Boolean(v2) || savedCallMode || storedPending.some(entry => entry.command.kind === "combined_add"
    && savedCallContextForCommand(entry.command) !== null);
  // Finish transient initialization before capturing a recovery scope.
  // Terminal price/warehouse errors must still permit historical receipt reconciliation.
  const recoveryLoading = native.status === "loading"
    || Boolean(dealScope && contextStatus === "loading")
    || Boolean(dealScope && ownedDraft?.warehouse && native.status === "ready"
      && !native.requestedWarehouse && restoredWarehouse.current !== scopeKey);
  const pendingCount = storedPending.length + v2Pending.length;
  const transferLabel = savedCallRecovery && pendingCount ? "Сверить исходные запросы" : "Перенести в документ";

  useEffect(() => {
    toastMounted.current = true;
    return () => {
      toastMounted.current = false;
      transferGeneration.current += 1;
      if (toastTimer.current !== null) window.clearTimeout(toastTimer.current);
      toastTimer.current = null;
    };
  }, []);

  function flash(msg: string) {
    if (!toastMounted.current) return;
    if (toastTimer.current !== null) window.clearTimeout(toastTimer.current);
    setToast(msg);
    toastTimer.current = window.setTimeout(() => {
      toastTimer.current = null;
      setToast(null);
    }, 1900);
  }

  function closePicker() {
    transferGeneration.current += 1;
    cancelOriginReads();
    if (callMode) picker.invalidateCallConfirmations();
    onClose();
  }

  function refreshPending() {
    if (!dealId || !picker.catalogOwnerIsCurrent(dealId)) return [];
    if (v2) {
      const evidence = readCatalogCurrencyV2Evidence(v2.scope);
      if (evidence.legacyConflict) throw new Error("Принадлежность прежнего изменения валюты не подтверждена.");
      setV2CurrencyUnknown(Boolean(evidence.evidence && evidence.evidence.phase !== "finished"));
      setV2Pending(readCatalogV2Pending(v2.scope).filter(entry => entry.phase !== "settled"
        || rows.some(row => row.rowKey === entry.rowKey)));
      return [];
    }
    const records = readCatalogRecords(dealId);
    const entries = [...records.pending, ...records.settlements.filter(entry =>
      !records.pending.some(pending => pending.command.requestKey === entry.command.requestKey)
      && rows.some(row => row.rowKey === entry.rowKey && picker.catalogRowIsCurrent(dealId, row)
        && settlementDraftRelation(entry, row) !== "changed"))];
    setStoredPending(entries);
    return entries;
  }

  function recordExplicitChanges(targetRows: PickerRow[], changes: CatalogPickerExplicitChanges): boolean {
    if (!dealId || !dealScope) return true;
    if (!picker.catalogOwnerIsCurrent(dealId)) return false;
    try {
      const records = readCatalogRecords(dealId);
      const commands = new Map([...records.pending, ...records.settlements].map(entry => [entry.command.requestKey, entry]));
      for (const row of targetRows) {
        if (!row.rowKey || !picker.catalogRowIsCurrent(dealId, row)) continue;
        for (const entry of commands.values()) {
          const command = entry.command, origin = command.kind === "combined_add" ? command.proof.origin : command.proof;
          if (entry.rowKey !== row.rowKey || command.dealId !== dealScope.dealId
            || origin.organization_id !== dealScope.organizationId || origin.installation_revision !== dealScope.installationRevision
            || origin.sku_id !== row.skuId || origin.sku_code !== row.code) continue;
          // Only user edit handlers call this, after the exact original command exists.
          picker.recordCatalogExplicitIntent(dealScope, row, command.requestKey, command.bodyJson, changes);
        }
      }
      return true;
    } catch (error) {
      setStorageError(error instanceof Error ? error.message : "Не удалось проверить исходную команду для явной правки.");
      return false;
    }
  }

  // Re-evaluate a retained marker after an explicit draft edit or reopening. Never
  // discard its receipt; an incomplete draft must still block a fresh request key.
  const readPendingAfterEdit = useCommittedCallback(() => {
    if (!dealId) return;
    try { refreshPending(); }
    catch (error) { setStorageError(error instanceof Error ? error.message : "Хранилище недоступно."); }
  });
  useEffect(() => readPendingAfterEdit(), [dealId, scopeKey, basketSignature, conditionsSignature, settlementDraftSignature, readPendingAfterEdit]);

  function beginDealFlight() {
    if (!dealId || !picker.catalogOwnerIsCurrent(dealId)) return null;
    const generation = transferGeneration.current;
    if (dealFlight.current?.ownerCurrent()) return null;
    const ownerCheck = picker.catalogOwnerIsCurrent;
    const flight = { dealId, generation, scopeKey,
      ownerCurrent: () => ownerCheck(dealId) && workflowRef.current.scopeKey === scopeKey };
    dealFlight.current = flight;
    setBusy(true);
    return flight;
  }

  function endDealFlight(flight: NonNullable<typeof dealFlight.current>) {
    if (dealFlight.current !== flight) return;
    dealFlight.current = null;
    if (toastMounted.current && flight.ownerCurrent()) setBusy(false);
  }

  async function readFreshContext() {
    if (!dealScope || !picker.catalogOwnerIsCurrent(String(dealScope.dealId))) throw new Error("Организация не подтверждена.");
    if (v2) {
      const context = await fetchDealCatalogPriceContextV2({ dealId: v2.scope.dealId, organizationId: v2.scope.organizationId,
        expectedInstallationRevision: v2.scope.installationRevision });
      if (!v2.isCurrent()) throw new Error("Открытие изменилось.");
      if (context.current_principal !== v2.scope.principal || canonical(context.deal_identity) !== canonical(v2.identity)) {
        v2.invalidate(); throw new Error("Пользователь или контекст сделки изменился.");
      }
      return context;
    }
    return fetchDealCatalogPriceContext({ dealId: dealScope.dealId, organizationId: dealScope.organizationId,
      expectedInstallationRevision: dealScope.installationRevision });
  }

  function contextStillMatches(context: DealCatalogPriceContext) {
    return Boolean(priceContext && context.deal_id === priceContext.deal_id
      && context.organization_id === priceContext.organization_id && context.installation_revision === priceContext.installation_revision
      && context.edit_token === priceContext.edit_token && context.currency === ownedDraft?.conditions.currency
      && context.currency_active === true && context.organization_default_revision === priceContext.organization_default_revision);
  }

  async function loadCatalogPrice(row: PickerRow) {
    if (picker.quantityWriteBlockReason()) { setTransferError(picker.quantityWriteBlockReason()); return; }
    if (!dealId || !dealScope || !ownedDraft?.conditions.asOf || !ownedDraft.conditions.currency
      || priceContext?.currency_active !== true || contextStatus !== "ready" || storageError || priceWarehousePending) return;
    const operationValid = currentOperation(row);
    if (!operationValid()) return;
    const priceTicket = ++priceReadGeneration.current;
    const valid = () => operationValid() && priceTicket === priceReadGeneration.current;
    setPriceBusy(rowKeyOf(row));
    setTransferError(null);
    const invalidatePrice = (target: PickerRow) => {
      if (!valid()) return false;
      const previous = target.rowKey ? ownedDraft.rows[target.rowKey] : undefined;
      picker.setCatalogRowDraft(dealScope, target, { priceSnapshot: undefined, priceConfirmed: false,
        priorPriceSnapshot: previous?.priceSnapshot ?? previous?.priorPriceSnapshot });
      return true;
    };
    try {
      if (v2 && readCatalogV2Pending(v2.scope).some(entry => entry.phase !== "settled" || rows.some(value => value.rowKey === entry.rowKey))) throw new Error("Сначала сверьте исходные запросы.");
      if (refreshPending().length) throw new Error("Сначала сверьте сохранённые исходные запросы. Новая цена пока не выбирается.");
      let context: Awaited<ReturnType<typeof readFreshContext>>;
      try { context = await readFreshContext(); }
      catch (error) {
        if (!valid()) return;
        const message = error instanceof Error ? error.message : "Не удалось проверить текущие условия цены.";
        setTransferError(message);
        invalidatePrice(row);
        return;
      }
      if (!valid()) return;
      if (!contextStillMatches(context)) {
        setTransferError("Условия сделки изменились. Сначала обновите условия цены.");
        for (const target of rows) {
          const previous = target.rowKey ? ownedDraft.rows[target.rowKey] : undefined;
          if ((previous?.priceConfirmed || previous?.priceSnapshot) && !invalidatePrice(target)) return;
        }
        return;
      }
      let prepared: Awaited<ReturnType<typeof prepareCatalogAddFromCurrentPrice>>;
      try {
        prepared = await prepareCatalogAddFromCurrentPrice({ dealId: dealScope.dealId,
          organizationId: dealScope.organizationId, expectedInstallationRevision: dealScope.installationRevision,
          skuId: row.skuId, qty: rowOriginQty(row), asOf: ownedDraft.conditions.asOf,
          currency: ownedDraft.conditions.currency, requestKey: crypto.randomUUID() });
      } catch (error) {
        if (!valid()) return;
        setTransferError(error instanceof Error ? error.message : "Цена не подтверждена.");
        invalidatePrice(row);
        return;
      }
      if (!valid()) return;
      const previous = row.rowKey ? ownedDraft.rows[row.rowKey] : undefined;
      if (prepared.status !== "ready") {
        picker.setCatalogRowDraft(dealScope, row, { priceSnapshot: undefined, priceConfirmed: false,
          priorPriceSnapshot: previous?.priceSnapshot ?? previous?.priorPriceSnapshot });
        throw new Error(prepared.status === "withdrawn" ? "Цена отозвана для выбранных условий." : "Цена не найдена для выбранных условий.");
      }
      picker.setCatalogRowDraft(dealScope, row, { priceSnapshot: prepared.capture, priceConfirmed: true,
        priorPriceSnapshot: previous?.priceSnapshot ?? previous?.priorPriceSnapshot });
    } catch (error) {
      if (valid()) setTransferError(error instanceof Error ? error.message : "Цена не подтверждена.");
    } finally { if (toastMounted.current && priceTicket === priceReadGeneration.current && picker.catalogOwnerIsCurrent(dealId)) setPriceBusy(null); }
  }

  async function reloadPriceContext() {
    const operationValid = currentOperation();
    if (!dealScope || !operationValid()) return;
    const contextTicket = ++contextReadGeneration.current;
    const valid = () => operationValid() && contextTicket === contextReadGeneration.current;
    priceReadGeneration.current += 1;
    setPriceBusy(null);
    setContextStatus("loading");
    try {
      const context = await readFreshContext();
      if (!valid()) return;
      picker.setCatalogContext(dealScope, context);
      setContextStatus("ready"); setContextError(null);
      // A matching GET is not a receipt for a CAS attempt. Never clear it here.
    } catch (error) {
      if (valid()) { setContextStatus("error"); setContextError(error instanceof Error ? error.message : "Условия недоступны."); }
    }
  }
  async function applyPriceConditionsV2() {
    if (!v2 || !dealScope || !priceContext || !ownedDraft || !v2.isCurrent()
      || picker.quantityWriteBlockReason() || storageError || casUnknown || !/^\d{4}-\d{2}-\d{2}$/.test(dateInput)
      || !Number.isFinite(Date.parse(dateInput + "T00:00:00Z"))
      || new Date(dateInput + "T00:00:00Z").toISOString().slice(0, 10) !== dateInput) return;
    const flight = beginDealFlight(); if (!flight) return;
    const valid = currentOperation();
    try {
      if (readCatalogV2Pending(v2.scope).some(entry => entry.phase !== "settled")) throw new Error("Сначала сверьте исходные запросы.");
      const context = await readFreshContext() as DealCatalogPriceContextV2;
      if (!valid()) return;
      if (context.edit_token !== priceContext.edit_token) throw new Error("Условия изменились. Обновите условия.");
      const currency = currencyInput || null;
      if (currency !== context.catalog_price_currency) {
        const command = freezeCatalogCurrencyV2Command(context, currency);
        if (!valid()) return;
        const attempt = beginCatalogCurrencyV2Attempt(command, crypto.randomUUID());
        if (!valid()) return; // Prepared evidence remains; never dispatch a stale opening.
        const result = await sendCatalogCurrencyV2Attempt(attempt, valid);
        // Transport records outcome in the original scope even after close/switch.
        if (!valid()) return;
        if (result.status !== "acknowledged" || result.evidence !== "recorded") {
          refreshPending(); throw new Error(result.status === "unknown" ? "Исход изменения валюты неизвестен; исходная команда сохранена." : "Изменение не подтверждено. Обновите условия.");
        }
        const fresh = await readFreshContext(); if (!valid()) return;
        if (fresh.edit_token !== result.acknowledgement.edit_token || fresh.catalog_price_currency !== currency)
          throw new Error("Валюта подтверждена, но текущие условия уже изменились.");
        picker.setCatalogContext(dealScope, fresh);
        picker.setCatalogConditions(dealScope, { asOf: dateInput, currency: fresh.currency });
      } else picker.setCatalogConditions(dealScope, { asOf: dateInput, currency: context.currency });
      setConditionsOpen(false); refreshPending();
    } catch (cause) { if (v2.isCurrent()) setTransferError(cause instanceof Error ? cause.message : "Условия не подтверждены."); }
    finally { endDealFlight(flight); }
  }
  async function applyPriceConditions() {
    if (v2) return applyPriceConditionsV2();
    if (picker.quantityWriteBlockReason()) { setTransferError(picker.quantityWriteBlockReason()); return; }
    if (!dealId || !dealScope || !priceContext || !ownedDraft || storageError || casUnknown || contextStatus !== "ready") return;
    if (!/^\d{4}-\d{2}-\d{2}$/.test(dateInput) || !Number.isFinite(Date.parse(dateInput + "T00:00:00Z"))
      || new Date(dateInput + "T00:00:00Z").toISOString().slice(0, 10) !== dateInput) return;
    const currency = currencyInput || null;
    const dateEdited = dateInput !== ownedDraft.conditions.asOf;
    const currencyEdited = currency !== priceContext.catalog_price_currency;
    const explicitChanges = (effectiveCurrency: string | null): CatalogPickerExplicitChanges => ({
      ...(dateEdited ? { asOf: dateInput } : {}),
      ...(currencyEdited ? { currency: { before: priceContext.catalog_price_currency, selected: currency, effective: effectiveCurrency } } : {}),
    });
    if (currency !== null && !priceContext.available_currencies.some(option => option.code === currency)) return;
    const flight = beginDealFlight(); if (!flight) return;
    const valid = currentOperation();
    priceReadGeneration.current += 1; setPriceBusy(null);
    let attempt: StoredCurrencyAttempt | null = null, raw: string | null = null;
    let sent = false, outcome: CurrencyAttemptOutcome | null = null, outcomeRecorded = false;
    const key = CURRENCY_ATTEMPT_PREFIX + dealId;
    const showKnownOutcome = (known: CurrencyAttemptOutcome) => {
      setCurrencyAttempt(null);
      picker.setCatalogCurrencySave(dealScope, { status: known.status === "rejected" && known.httpStatus === 409 ? "conflict" : known.status,
        currency, expectedEditToken: priceContext.edit_token, ...(known.status === "saved" ? { editToken: known.editToken } : {}) });
    };
    try {
      if (refreshPending().some(entry => !entry.settlementOnly) || readCurrencyAttempt(dealId)) throw new Error("Сначала сверьте прежний исходный запрос.");
      if (currency === priceContext.catalog_price_currency) {
        if (dateEdited && !recordExplicitChanges(rows, explicitChanges(priceContext.currency))) return;
        picker.setCatalogConditions(dealScope, { asOf: dateInput, currency: priceContext.currency });
        setConditionsOpen(false); return;
      }
      attempt = { dealId: Number(dealId), scope: { ...dealScope }, currency, expectedEditToken: priceContext.edit_token };
      raw = JSON.stringify(attempt);
      sessionStorage.setItem(key, raw);
      if (sessionStorage.getItem(key) !== raw || canonical(readCurrencyAttempt(dealId)) !== canonical(attempt)) throw new Error("Не удалось сохранить попытку. PATCH не отправлен.");
      setCurrencyAttempt(attempt);
      picker.setCatalogCurrencySave(dealScope, { status: "saving", currency, expectedEditToken: attempt.expectedEditToken });
      if (!valid() || picker.quantityWriteBlockReason(false)) throw new Error(picker.quantityWriteBlockReason(false) ?? "Подбор изменился; PATCH не отправлен.");
      sent = true;
      const result = await updateDealCatalogPriceCurrency({ dealId: attempt.dealId, currency, expectedEditToken: attempt.expectedEditToken });
      if (!valid()) return;
      outcome = result.status === "conflict" ? { status: "rejected", httpStatus: 409 } : { status: "saved", editToken: result.editToken };
      finishCurrencyAttempt(attempt, raw, outcome); outcomeRecorded = true; showKnownOutcome(outcome);
      if (outcome.status === "rejected") {
        setContextStatus("error"); setContextError("Условия сделки изменились. Запрос отклонён без записи; обновите условия."); return;
      }
      const contextTicket = ++contextReadGeneration.current;
      const context = await readFreshContext();
      if (!valid() || contextTicket !== contextReadGeneration.current) return;
      if (context.edit_token !== outcome.editToken || context.catalog_price_currency !== currency) throw new Error("Валюта сохранена, но текущие условия уже отличаются. Обновите условия.");
      if ((dateEdited || currencyEdited) && !recordExplicitChanges(rows, explicitChanges(context.currency))) return;
      picker.setCatalogContext(dealScope, context);
      picker.setCatalogConditions(dealScope, { asOf: dateInput, currency: context.currency });
      setConditionsOpen(false);
    } catch (error) {
      if (!valid()) return;
      if (attempt && raw) {
        if (!sent) outcome = { status: "not-sent" };
        else if (!outcome) {
          const rejected = currencyRejectionStatus(error);
          if (rejected !== null) outcome = { status: "rejected", httpStatus: rejected };
        }
        if (outcome) {
          showKnownOutcome(outcome);
          if (!outcomeRecorded) {
            try { finishCurrencyAttempt(attempt, raw, outcome); outcomeRecorded = true; }
            catch { setStorageError("Исход попытки известен, но его свидетельство не удалось завершить. Исходная запись не удалялась; дальнейшая запись заблокирована."); }
          }
          if (outcome.status !== "not-sent") setContextStatus("error");
        } else {
          setCurrencyAttempt(attempt);
          picker.setCatalogCurrencySave(dealScope, { status: "unknown", currency, expectedEditToken: attempt.expectedEditToken });
        }
      }
      const prefix = outcome?.status === "not-sent" ? "PATCH точно не отправлен. "
        : outcome?.status === "rejected" ? "PATCH отклонён без записи. "
        : outcome?.status === "saved" ? "Валюта сохранена. " : "";
      setTransferError(prefix + (error instanceof Error ? error.message : "Исход изменения валюты неизвестен."));
    } finally { endDealFlight(flight); }
  }


  function pendingMatchesLocal(entry: StoredCatalogPending, row: PickerRow): boolean {
    if (!entry.rowKey || row.rowKey !== entry.rowKey) return false;
    try {
      const command = entry.command, body = JSON.parse(command.bodyJson);
      if (Object.hasOwn(body, "repeat_context") && canonical(body.repeat_context) !== canonical(row.repeatContext)) return false;
      const origin = command.kind === "combined_add" ? command.proof.origin : command.proof;
      if (!dealScope || dealScope.dealId !== command.dealId || dealScope.organizationId !== origin.organization_id
        || dealScope.installationRevision !== origin.installation_revision) return false;
      if (row.skuId !== origin.sku_id || row.code !== origin.sku_code || rowOriginQty(row) !== body.qty) return false;
      if (command.kind === "origin_add") {
        const legacyPrice = row.priceOverride !== undefined ? row.priceOverride : row.unitPrice ?? null;
        return legacyPrice === (body.unit_price ?? null);
      }
      const draft = ownedDraft?.rows[entry.rowKey];
      const capture = draft?.priceSnapshot ?? draft?.priorPriceSnapshot;
      return Boolean(draft && capture && canonical(capture) === canonical(command.proof.priceCapture)
        && ownedDraft?.conditions.currency === capture.currency && ownedDraft.conditions.asOf === capture.as_of
        && canonical(buildOriginSelectionInput(origin.source, origin.qty, draft.allocations)) === canonical(origin.origin_selection));
    } catch { return false; }
  }

  function settlementDraftRelation(entry: StoredCatalogPending, row: PickerRow): "same" | "changed" | "unknown" {
    try {
      const command = entry.command, origin = command.kind === "combined_add" ? command.proof.origin : command.proof;
      const repeat = command.kind === "combined_add" ? repeatContextForCommand(command) : null;
      if (repeat && canonical(repeat) !== canonical(row.repeatContext)) return "unknown";
      if (!entry.rowKey || entry.rowKey !== row.rowKey || rows.filter(candidate => candidate.rowKey === entry.rowKey).length !== 1
        || !dealScope || dealScope.dealId !== command.dealId || dealScope.organizationId !== origin.organization_id
        || dealScope.installationRevision !== origin.installation_revision || row.skuId !== origin.sku_id || row.code !== origin.sku_code) return "unknown";
      const qty = rowOriginQty(row);
      const draft = ownedDraft?.rows[entry.rowKey], conditions = ownedDraft?.conditions, warehouse = ownedDraft?.warehouse;
      const intent = draft?.explicitIntents?.[command.requestKey];
      const changes = intent?.bodyJson === command.bodyJson && canonical(intent.scope) === canonical(dealScope) ? intent.changes : undefined;
      let unprovenDifference = false;
      if (qty !== origin.qty) {
        if (changes?.qty === qty) return "changed";
        unprovenDifference = true;
      }
      if (command.kind === "origin_add") return !unprovenDifference && pendingMatchesLocal(entry, row) ? "same" : "unknown";
      if (!draft || !conditions?.asOf || !conditions.currency || !warehouse) return "unknown";
      if (!/^\d{4}-\d{2}-\d{2}$/.test(conditions.asOf) || !Number.isFinite(Date.parse(conditions.asOf + "T00:00:00Z"))
        || new Date(conditions.asOf + "T00:00:00Z").toISOString().slice(0, 10) !== conditions.asOf
        || !/^[A-Z]{3}$/.test(conditions.currency)) return "unknown";
      const originalCapture = command.proof.priceCapture;
      const originalGroup = origin.origin_selection.warehouses[0];
      if (warehouse.id !== originalGroup.warehouse_id || warehouse.name !== originalGroup.warehouse) {
        if (changes?.warehouse?.id === warehouse.id && changes.warehouse.name === warehouse.name) return "changed";
        unprovenDifference = true;
      }
      if (conditions.asOf !== originalCapture.as_of) {
        if (changes?.asOf === conditions.asOf) return "changed";
        unprovenDifference = true;
      }
      if (conditions.currency !== originalCapture.currency) {
        const currencyEdit = changes?.currency;
        if (currencyEdit && currencyEdit.selected !== currencyEdit.before
          && currencyEdit.selected === priceContext?.catalog_price_currency && currencyEdit.effective === conditions.currency) return "changed";
        unprovenDifference = true;
      }
      const source = draft.originSnapshot ?? draft.priorOriginSnapshot ?? draft.originDraft?.facts ?? origin.source;
      if (source.organizationId !== origin.organization_id || source.installationRevision !== origin.installation_revision
        || source.skuId !== row.skuId || source.skuCode !== row.code || source.warehouse.id !== warehouse.id
        || source.warehouse.name !== warehouse.name) return "unknown";
      const group = buildOriginSelectionInput(source, qty, draft.allocations).warehouses[0];
      // Availability/digest refresh alone is not a new intent. Compare the chosen lots.
      if (canonical(group.origin_slices) !== canonical(originalGroup.origin_slices)) {
        if (canonical(changes?.allocations) === canonical(draft.allocations)) return "changed";
        unprovenDifference = true;
      }
      const capture = draft.priceSnapshot ?? draft.priorPriceSnapshot;
      if (!capture || capture.organization_id !== origin.organization_id || capture.expected_installation_revision !== origin.installation_revision
        || capture.sku_id !== row.skuId || capture.currency !== conditions.currency || capture.as_of !== conditions.asOf) return "unknown";
      // A new GET or confirmation can change price/context without a new order intent.
      return !unprovenDifference && canonical(capture) === canonical(originalCapture) ? "same" : "unknown";
    } catch { return "unknown"; }
  }

  async function pendingReadback(entry: StoredCatalogPending, valid: () => boolean, original: HistoricalDealItemReceipt["original_result"]) {
    const currentRows = await fetchDealItemsStrict(entry.command.dealId);
    if (!valid()) return false;
    const current = currentRows.find(item => item.id === original.id);
    return current && current.sku_id === original.sku_id && current.code === original.code
      && quantityCents(String(current.qty)) === quantityCents(String(original.qty))
      && current.unit_price === original.unit_price && canonical(current.catalog_price ?? null) === canonical(original.catalog_price ?? null)
      && canonical(current.origin_selection ?? null) === canonical(original.origin_selection ?? null) ? current : null;
  }

  async function reconcilePendingEntry(entry: StoredCatalogPending, retry: boolean) {
    if (entry.rowKey && rows.filter(candidate => candidate.rowKey === entry.rowKey).length > 1) throw new Error("Принадлежность исходной строки неоднозначна; требуется сверка.");
    const row = rows.find(candidate => candidate.rowKey === entry.rowKey);
    if (entry.settlementOnly && row && pickerQuantity(row) !== null && settlementDraftRelation(entry, row) === "unknown")
      throw new Error("Подтверждение сохранено, но восстановленный черновик неполон или неоднозначен. Новый запрос заблокирован; уточните условия, количество или партии.");
    const valid = currentOperation(row);
    if (!valid()) return false;
    const command = entry.command;
    const savedContext = command.kind === "combined_add" ? savedCallContextForCommand(command) : null;
    const savedReadOnly = savedCallMode || savedContext !== null;
    const unboundSavedCall = savedCallMode && !savedContext
      || savedContext !== null && (command.kind !== "combined_add" || !picker.savedCallCommandBelongs(command, String(command.dealId)));
    const unboundRepeat = (entry.rowKey?.startsWith("repeat:") || row?.repeatSourceItemId !== undefined)
      && (command.kind !== "combined_add" || !repeatContextForCommand(command));
    let receipt: HistoricalDealItemReceipt;
    try {
      receipt = command.kind === "combined_add" ? await reconcileCombinedCatalogOriginReceipt(command)
        : await getCatalogDealItemReceipt(command.dealId, command.requestKey);
    } catch (error) {
      if (!valid()) return false;
      if (!(error instanceof DealItemCatalogApiError) || error.code !== "receipt_not_found" || !retry || entry.settled || savedReadOnly) throw error;
      if (picker.quantityWriteBlockReason(false)) throw new Error(picker.quantityWriteBlockReason(false)!);
      if (unboundRepeat) throw new Error("Сохранённая команда не подтверждает связь исходной строки. Повтор заблокирован; требуется сверка.");
      if (casUnknown || readCurrencyAttempt(String(command.dealId))) throw new Error("Исход изменения валюты неизвестен; повтор записи заблокирован.");
      const context = await readFreshContext();
      if (!valid()) return false;
      const origin = command.kind === "combined_add" ? command.proof.origin : command.proof;
      if (context.organization_id !== origin.organization_id || context.installation_revision !== origin.installation_revision)
        throw new Error("Установка отличается от исходной команды. Повтор заблокирован.");
      if (sessionStorage.getItem(entry.key) !== entry.raw) throw new Error("Исходная команда изменилась.");
      if (picker.quantityWriteBlockReason(false)) throw new Error(picker.quantityWriteBlockReason(false)!);
      if (command.kind === "combined_add") await addCombinedCatalogOriginDealItem(command);
      else await addOriginDealItem(command);
      if (!valid()) return false;
      receipt = command.kind === "combined_add" ? await reconcileCombinedCatalogOriginReceipt(command)
        : await getCatalogDealItemReceipt(command.dealId, command.requestKey);
    }
    if (!valid()) return false;
    if (command.kind === "origin_add" && !originReceiptMatchesCommand(command, receipt)) throw new Error("История не совпала с исходной командой.");
    const matches = await pendingReadback(entry, valid, receipt.original_result);
    if (!valid()) return false;
    if (!matches) throw new Error("Исходная запись найдена, но текущая позиция отличается. Повтор заблокирован.");
    if (unboundRepeat) throw new Error("Сохранённая команда не подтверждает связь исходной строки. Подтверждение сохранено для сверки.");
    const remove = row && (entry.settlementOnly ? settlementDraftRelation(entry, row) === "same" : pendingMatchesLocal(entry, row));
    persistCatalogSettlement(entry, receipt, matches);
    if (unboundSavedCall) throw new Error("Исходная запись сверена, но принадлежность подбору звонка не подтверждена. Новая запись заблокирована; проверьте документы исходной сделки.");
    if (row && pickerQuantity(row) === null) {
      setTransferError(PICKER_QUANTITY_ERROR);
      refreshPending();
      return "cleanup-blocked";
    }
    if (entry.settlementOnly && row && settlementDraftRelation(entry, row) === "unknown")
      throw new Error("Подтверждение сохранено, но восстановленный черновик неполон или неоднозначен. Новый запрос заблокирован; уточните условия, количество или партии.");
    if (remove && !picker.settleCatalogSnapshot(String(command.dealId), row)) return false;
    onItemsCommitted?.(String(command.dealId));
    try { clearCatalogPending(entry); }
    catch (error) {
      setStorageError("Позиция подтверждена; исходный snapshot исключён. Служебную запись не удалось очистить; подтверждение сохранено для сверки.");
      setTransferError(error instanceof Error ? error.message : "Не удалось очистить подтверждённый запрос.");
      return "cleanup-blocked" as const;
    }
    refreshPending();
    return true;
  }

  function v2RowSnapshot(row: PickerRow) {
    const currentDraft = picker.catalogRetainedDraft();
    return canonical({ rowKey: row.rowKey, skuId: row.skuId, code: row.code,
      qty: pickerQuantity(row), picked: row.picked, repeatContext: row.repeatContext ?? null,
      conditions: currentDraft?.conditions, warehouse: currentDraft?.warehouse,
      allocations: currentDraft?.rows[rowKeyOf(row)]?.originDraft?.allocations ?? {} });
  }
  async function settleV2(entry: CatalogV2Pending) {
    if (!v2 || !dealId || !v2.isCurrent()) return false;
    const current = () => v2.isCurrent() && picker.catalogOwnerIsCurrent(dealId);
    const receipt = await reconcileCatalogV2Receipt(entry.command, current);
    if (!current()) return false;
    if (canonical(entry.identity) !== canonical(v2.identity)) throw new Error("Принадлежность исходной команды текущей сделке не подтверждена.");
    await readFreshContext(); if (!current()) return false;
    const items = await fetchDealItemsStrict(Number(dealId)); if (!current()) return false;
    const item = items.find(value => value.id === receipt.original_result.id);
    if (!item || !catalogItemMatchesReceipt(item, receipt)) throw new Error("Позиция отличается от исходной квитанции.");
    if (entry.phase !== "settled") saveCatalogV2Pending({ ...entry, phase: "settled", receipt }, entry);
    const row = picker.catalogRetainedRows().find(value => value.rowKey === entry.rowKey);
    if (row && (pickerQuantity(row) === null || v2RowSnapshot(row) !== entry.rowSnapshot))
      throw new Error("Квитанция сохранена; количество исходной строки изменилось. Подбор сохранён для сверки.");
    if (row && !picker.settleCatalogSnapshot(dealId, row)) return false;
    if (current()) onItemsCommitted?.(dealId);
    return true;
  }
  async function recoverV2() {
    if (!v2 || recoveryLoading || !v2.isCurrent()) return;
    const flight = beginDealFlight(); if (!flight) return;
    try {
      const entries = readCatalogV2Pending(v2.scope).filter(entry => entry.phase !== "settled" || rows.some(row => row.rowKey === entry.rowKey));
      for (const entry of entries) { if (!await settleV2(entry)) return; }
      if (v2.isCurrent()) { refreshPending(); flash("Исходные запросы сверены."); }
    } catch (cause) { if (v2.isCurrent()) setTransferError(cause instanceof Error ? cause.message : "Сверка не завершена."); }
    finally { endDealFlight(flight); }
  }
  async function transferV2() {
    if (!v2 || !dealScope || !dealId || !v2.isCurrent()) return;
    try {
      if (readCatalogV2Pending(v2.scope).some(entry => entry.phase !== "settled" || rows.some(row => row.rowKey === entry.rowKey))) return recoverV2();
    } catch (cause) { setStorageError(cause instanceof Error ? cause.message : "Хранилище недоступно."); return; }
    if (picker.quantityWriteBlockReason() || storageError || casUnknown || contextStatus !== "ready" || !native.selectedWarehouse) return;
    const flight = beginDealFlight(); if (!flight) return;
    let accepted = 0;
    const selected = [...picker.pickedRows];
    try {
      const currency = readCatalogCurrencyV2Evidence(v2.scope);
      if (currency.legacyConflict || currency.evidence && currency.evidence.phase !== "finished") throw new Error("Исход изменения валюты требует сверки.");
      for (const row of selected) {
        const valid = currentOperation(row), capture = currentCapture(row), draft = originDrafts[rowKeyOf(row)];
        if (!valid()) return;
        if (!row.rowKey || !capture || !draft?.facts || !draft.confirmed || !originConfirmationIsCurrent(row, draft, originContextKeyFor(row)))
          throw new Error("Подтвердите цену и точное распределение партий.");
        const context = await readFreshContext(); if (!valid()) return;
        if (!contextStillMatches(context)) throw new Error("Условия сделки изменились.");
        const requestKey = crypto.randomUUID();
        const prepared = await prepareCatalogAddFromCurrentPrice({ dealId: v2.scope.dealId, organizationId: v2.scope.organizationId,
          expectedInstallationRevision: v2.scope.installationRevision, skuId: row.skuId, qty: rowOriginQty(row),
          asOf: capture.as_of, currency: capture.currency, requestKey });
        if (!valid()) return;
        if (prepared.status !== "ready" || canonical(prepared.capture) !== canonical(capture)) throw new Error("Цена изменилась; подтвердите её заново.");
        const source = originContext(row); if (!source) throw new Error("Склад не подтверждён.");
        const facts = await fetchCatalogOriginChoicesV2(source); if (!valid()) return;
        const selection = buildOriginSelectionInput(facts, rowOriginQty(row), draft.allocations);
        if (canonical(facts) !== canonical(draft.facts) || canonical(selection) !== canonical(draft.confirmed.input)) throw new Error("Партии изменились.");
        const installation = await native.verifyCurrentContext(); if (!valid()) return;
        if (!installation || !native.selectionIsCurrent(source.warehouse)) throw new Error("Склад изменился.");
        const command = freezeCatalogV2AddCommand(v2.scope.dealId, { sku_id: row.skuId, qty: rowOriginQty(row), request_key: requestKey,
          catalog_context: { version: 2, organization_id: v2.scope.organizationId, installation_revision: v2.scope.installationRevision,
            expected_principal: v2.scope.principal }, catalog_price_selection: capture.selection, origin_selection: selection,
          ...(row.repeatContext ? { repeat_context: row.repeatContext } : {}) }, capture, facts);
        const entry: CatalogV2Pending = { schema: 1, namespace: null, rowKey: row.rowKey, rowSnapshot: v2RowSnapshot(row),
          identity: v2.identity, command, phase: "dispatched" };
        if (!valid()) return;
        saveCatalogV2Pending(entry); refreshPending();
        try { await addCatalogV2DealItem(command, valid); }
        catch (cause) {
          if (cause instanceof CatalogV2WriteError && cause.outcome !== "unknown") clearCatalogV2Rejected(entry);
          throw cause;
        }
        if (!valid()) return; // The immutable original remains for GET-only recovery.
        if (!await settleV2(entry)) return;
        accepted += 1;
      }
      if (v2.isCurrent() && accepted === selected.length && selected.length) { refreshPending(); onCommitted?.(); }
    } catch (cause) { if (v2.isCurrent()) setTransferError(`Перенесено позиций: ${accepted}/${selected.length}. ${cause instanceof Error ? cause.message : "Исход неизвестен."}`); }
    finally {
      try { if (v2.isCurrent()) refreshPending(); }
      catch (cause) { if (v2.isCurrent()) setStorageError(cause instanceof Error ? cause.message : "Хранилище недоступно."); }
      finally { endDealFlight(flight); }
    }
  }

  async function recoverCatalogPending(retry = false) {
    if (v2) return recoverV2();
    if (recoveryLoading) return;
    const flight = beginDealFlight();
    if (!flight) return;
    const valid = currentOperation();
    setTransferError(null);
    try {
      const entries = refreshPending();
      for (const entry of entries) {
        if (await reconcilePendingEntry(entry, retry) !== true) return;
        if (!valid()) return;
      }
      if (valid()) flash("Исходные запросы сверены.");
    } catch (error) {
      if (valid()) setTransferError(error instanceof Error ? error.message : "Сверка не завершена.");
    } finally { endDealFlight(flight); }
  }

  async function transferDealCatalog() {
    if (v2) return transferV2();
    if (!dealId || !picker.catalogOwnerIsCurrent(dealId)) return;
    try { if (refreshPending().length) { await recoverCatalogPending(); return; } }
    catch (error) { setStorageError(error instanceof Error ? error.message : "Хранилище недоступно."); return; }
    if (picker.quantityWriteBlockReason()) { setTransferError(picker.quantityWriteBlockReason()); return; }
    if (storageError || casUnknown || !dealScope || contextStatus !== "ready" || !ownedDraft
      || !native.selectedWarehouse || native.status !== "ready") return;
    const flight = beginDealFlight();
    if (!flight) return;
    const ownerValid = currentOperation();
    setTransferError(null);
    let acknowledged = 0;
    const selected = [...picker.pickedRows];
    try {
      if (readCurrencyAttempt(dealId)) throw new Error("Сначала нужна сверка неизвестного исхода изменения валюты.");
      for (const row of selected) {
        const valid = currentOperation(row), capture = currentCapture(row), draft = originDrafts[rowKeyOf(row)];
        if (!valid()) return;
        if (!row.rowKey) throw new Error("У строки нет устойчивого ключа. Перенос заблокирован.");
        if (row.repeatSourceItemId !== undefined && (!row.repeatContext || row.repeatContext.source_item.id !== row.repeatSourceItemId))
          throw new Error("Связь исходной строки не подтверждена. Перенос заблокирован.");
        if (!capture || !draft?.facts || !draft.confirmed || !originConfirmationIsCurrent(row, draft, originContextKeyFor(row)))
          throw new Error(`${row.title}: подтвердите точную цену и распределение партий.`);
        if (refreshPending().length) throw new Error("Найден исходный запрос; сначала сверьте его.");
        const context = await readFreshContext();
        if (!valid()) return;
        if (!contextStillMatches(context)) throw new Error("Условия сделки изменились. Обновите и подтвердите выбор.");
        const prepared = await prepareCatalogAddFromCurrentPrice({ dealId: dealScope.dealId,
          organizationId: dealScope.organizationId, expectedInstallationRevision: dealScope.installationRevision,
          skuId: row.skuId, qty: rowOriginQty(row), asOf: capture.as_of, currency: capture.currency, requestKey: crypto.randomUUID() });
        if (!valid()) return;
        if (prepared.status !== "ready" || canonical(prepared.capture) !== canonical(capture)) {
          picker.setCatalogRowDraft(dealScope, row, { priorPriceSnapshot: capture, priceSnapshot: undefined, priceConfirmed: false });
          throw new Error(`${row.title}: цена изменилась. Подтвердите её заново.`);
        }
        const sourceContext = originContext(row);
        if (!sourceContext) throw new Error("Склад не подтверждён.");
        const facts = await fetchCatalogOriginChoicesV2(sourceContext);
        if (!valid()) return;
        const selection = buildOriginSelectionInput(facts, rowOriginQty(row), draft.allocations);
        if (canonical(facts) !== canonical(draft.facts) || canonical(selection) !== canonical(draft.confirmed.input))
          throw new Error(`${row.title}: партии изменились. Сохранённый черновик требует повторного подтверждения.`);
        const installation = await native.verifyCurrentContext();
        if (!valid()) return;
        if (!installation || !native.selectionIsCurrent(sourceContext.warehouse)) throw new Error("Организация или склад изменились.");
        const savedBinding = await picker.readSavedCallItemBinding(dealId, valid);
        if (!valid()) return;
        if (savedBinding && row.repeatContext) throw new Error("Повтор заказа нельзя смешивать с исходным подбором звонка.");
        const command = savedBinding
          ? freezeSavedCallCombinedAddCommand(dealScope.dealId, prepared.capture, prepared.command, facts, selection, savedBinding)
          : freezeCombinedCatalogOriginAddCommand(dealScope.dealId, prepared.capture, prepared.command, facts, selection, row.repeatContext);
        const pending = persistCatalogPending(command, rowKeyOf(row));
        setStoredPending(readCatalogPending(dealId));
        if (!valid() || picker.quantityWriteBlockReason(false) || sessionStorage.getItem(pending.key) !== pending.raw) return;
        try { await addCombinedCatalogOriginDealItem(command); }
        catch (error) {
          if (!valid()) return;
          if ((savedBinding && error instanceof SavedCallItemWriteError && error.definiteRejection)
            || (!savedBinding && error instanceof DealItemCatalogApiError && error.status != null && error.status < 500
              && ["conflict", "validation", "request_rejected"].includes(error.code))) {
            clearCatalogPending(pending); refreshPending();
          }
          throw error;
        }
        if (!valid()) return;
        const settlement = await reconcilePendingEntry(pending, false);
        if (!settlement) return;
        acknowledged += 1;
        if (settlement === "cleanup-blocked") return;
      }
      if (acknowledged === selected.length && selected.length > 0 && ownerValid()) {
        flash(`✅ Перенесено в документ позиций: ${acknowledged}/${selected.length}`);
        onCommitted?.();
      }
    } catch (error) {
      if (ownerValid()) setTransferError(`Перенесено позиций: ${acknowledged}/${selected.length}. ${error instanceof Error ? error.message : "Исход не подтверждён."}`);
    } finally { endDealFlight(flight); }
  }

  function setPickerRowQtyText(row: PickerRow, raw: string, price?: number | null) {
    priceReadGeneration.current += 1;
    setPriceBusy(null);
    cancelOriginReads();
    transferGeneration.current += 1;
    if (pickerQuantity(row) !== parsePickerQuantity(raw))
      originQtyGenerations.current[rowKeyOf(row)] = (originQtyGenerations.current[rowKeyOf(row)] ?? 0) + 1;
    picker.setRowQtyText(row, raw, dealId ? undefined : price);
  }
  function setPickerRowQty(row: PickerRow, qty: number, price?: number | null) {
    setPickerRowQtyText(row, String(qty), price);
  }

  function stepPickerRowQty(row: PickerRow, direction: -1 | 1) {
    try {
      const current = quantityCents(rowOriginQty(row));
      if (direction < 0 && current <= 100n) { removePickerRow(row); return; }
      const next = current + BigInt(direction) * 100n;
      const draft = originDrafts[rowKeyOf(row)];
      pendingStepRefresh.current = dealId && draft?.facts && (draft.status === "ready" || draft.status === "loading")
        && draft.contextKey === originContextKeyFor(row)
        ? { key: rowKeyOf(row), qty: quantityText(next), scope: originScopeSignature } : null;
      setPickerRowQty(row, Number(quantityText(next)));
    } catch { /* Invalid quantities stay visible for correction in the editor. */ }
  }

  function removePickerRow(row: PickerRow) {
    cancelOriginReads();
    transferGeneration.current += 1;
    originQtyGenerations.current[rowKeyOf(row)] = (originQtyGenerations.current[rowKeyOf(row)] ?? 0) + 1;
    picker.removeRow(row);
  }

  function addPickerSku(sku: SkuOption, qty: number, price?: number | null) {
    cancelOriginReads();
    transferGeneration.current += 1;
    if (dealId) picker.addCatalogSkuWithQty(dealId, sku, qty);
    else picker.addSkuWithQty(sku, qty, price);
  }

  function originContext(row: PickerRow) {
    const organization = native.organization;
    const warehouse = native.selectedWarehouse;
    const revision = organization?.revision;
    if (!dealId || native.status !== "ready" || !organization || !Number.isSafeInteger(organization.id)
        || !Number.isSafeInteger(revision) || !warehouse || !Number.isSafeInteger(warehouse.id)) return null;
    return {
      organizationId: organization.id,
      installationRevision: revision as number,
      skuId: row.skuId,
      skuCode: row.code,
      warehouse: { id: warehouse.id, name: warehouse.name, title: warehouse.title },
    };
  }

  function originContextKeyFor(row: PickerRow): string | null {
    const context = originContext(row);
    return context ? JSON.stringify([dealId, context.organizationId, context.installationRevision,
      context.skuId, context.skuCode, context.warehouse.id, context.warehouse.name, context.warehouse.title]) : null;
  }

  function rowOriginQty(row: PickerRow): string {
    const quantity = pickerQuantity(row);
    if (quantity === null) throw new Error(PICKER_QUANTITY_ERROR);
    return quantity;
  }

  function originConfirmationIsCurrent(row: PickerRow, draft: OriginRowDraft | undefined, contextKey: string | null): boolean {
    if (draft?.status !== "ready" || !draft.confirmed || !contextKey) return false;
    try {
      return draft.confirmed.contextKey === contextKey
        && draft.confirmed.qty === rowOriginQty(row)
        && draft.confirmed.scopeGeneration === originScopeGeneration.current
        && draft.confirmed.qtyGeneration === (originQtyGenerations.current[rowKeyOf(row)] ?? 0);
    } catch { return false; }
  }

  async function loadOriginChoices(row: PickerRow, openPanel = true) {
    const ownedValid = currentOperation(row, false);
    if (openPanel) setOriginPanelRowKey(rowKeyOf(row));
    const context = originContext(row);
    const contextKey = originContextKeyFor(row);
    const warehouseAtStart = native.selectedWarehouse;
    if (!context || !contextKey || !warehouseAtStart) {
      setOriginDrafts(current => ({ ...current, [rowKeyOf(row)]: {
        ...(current[rowKeyOf(row)] ?? { allocations: {} }), status: "error", error: dealId
          ? "Сначала подтвердите организацию и выбранный склад." : "Источники можно сохранить только в существующей сделке.",
      } }));
      return;
    }
    if (!dealId) return;
    if (!ownedValid()) return;
    if (picker.quantityWriteBlockReason()) { setTransferError(picker.quantityWriteBlockReason()); return; }
    try {
      if (v2 && readCatalogV2Pending(v2.scope).some(entry => entry.phase !== "settled" || rows.some(value => value.rowKey === entry.rowKey))) throw new Error("Сначала сверьте исходные запросы.");
      if (refreshPending().some(entry => !entry.settlementOnly)) throw new Error("Сначала сверьте исходные запросы; прежние партии сохранены в их командах.");
    } catch (error) {
      setOriginDrafts(current => ({ ...current, [rowKeyOf(row)]: {
        ...(current[rowKeyOf(row)] ?? { allocations: {} }), status: "error", contextKey,
        error: error instanceof Error ? error.message : "Не удалось прочитать сохранённый запрос.",
      } }));
      return;
    }
    let qtyAtStart: string;
    try { qtyAtStart = rowOriginQty(row); }
    catch (error) {
      setOriginDrafts(current => ({ ...current, [rowKeyOf(row)]: { allocations: {}, status: "error", contextKey,
        error: error instanceof Error ? error.message : "Проверьте количество." } }));
      return;
    }
    const ticket = ++originReadGeneration.current;
    const transferTicket = transferGeneration.current;
    const basketAtStart = transferDataRef.current.basketSignature;
    const previous = originDrafts[rowKeyOf(row)];
    const editAtStart = originEditGenerations.current[rowKeyOf(row)] ?? 0;
    setOriginDrafts(current => ({ ...current, [rowKeyOf(row)]: {
      ...(current[rowKeyOf(row)] ?? { allocations: {} }), status: "loading", contextKey,
      confirmed: undefined, legacyConfirmed: false, error: undefined,
    } }));
    try {
      const installed = await native.verifyCurrentContext();
      if (!ownedValid()) return;
      if (!installed || !native.selectionIsCurrent(warehouseAtStart)) throw new CatalogOriginError("stale", 409);
      const facts = await fetchCatalogOriginChoicesV2(context);
      if (!ownedValid()) return;
      if (ticket !== originReadGeneration.current || transferTicket !== transferGeneration.current
          || transferDataRef.current.basketSignature !== basketAtStart
          || originContextKeyFor(row) !== contextKey || !native.selectionIsCurrent(warehouseAtStart)
          || !await native.verifyCurrentContext()) return;
      if (!ownedValid() || ticket !== originReadGeneration.current || transferTicket !== transferGeneration.current
          || transferDataRef.current.basketSignature !== basketAtStart
          || originContextKeyFor(row) !== contextKey || !native.selectionIsCurrent(warehouseAtStart)) return;
      setOriginDrafts(current => {
        const latest = current[rowKeyOf(row)];
        const editedDuringRead = (originEditGenerations.current[rowKeyOf(row)] ?? 0) !== editAtStart;
        const keepDraft = latest?.allocations ?? previous?.allocations ?? {};
        const quantityChanged = previous?.qtyAtLoad !== undefined && previous.qtyAtLoad !== Number(qtyAtStart);
        const shouldPropose = !latest?.manualEdited && !editedDuringRead
          && (quantityChanged || Object.keys(keepDraft).length === 0)
          && facts.certified && facts.policy === "receipt_bound_v1";
        const auto = shouldPropose
          ? proposeFifoOrigins(facts.choices.map(choice => ({ ...choice, arrival_date: choice.arrival_date ?? null })), qtyAtStart)
          : null;
        return { ...current, [rowKeyOf(row)]: {
          status: "ready", contextKey, qtyAtLoad: row.qty, facts,
          allocations: shouldPropose ? auto ?? {} : keepDraft,
          manualEdited: latest?.manualEdited,
          legacyConfirmed: editedDuringRead ? latest?.legacyConfirmed : false,
          error: undefined,
        } };
      });
    } catch (error) {
      if (ticket !== originReadGeneration.current || !ownedValid()) return;
      setOriginDrafts(current => ({ ...current, [rowKeyOf(row)]: {
        ...(current[rowKeyOf(row)] ?? { allocations: {} }), status: "error", contextKey, confirmed: undefined,
        error: error instanceof Error ? error.message : "Не удалось прочитать партии. Повторите чтение.",
      } }));
    }
  }

  useEffect(() => {
    const pending = pendingStepRefresh.current;
    if (!pending) return;
    if (pending.scope !== originScopeSignature) { pendingStepRefresh.current = null; return; }
    const row = rows.find(value => rowKeyOf(value) === pending.key);
    if (!row || pickerQuantity(row) !== pending.qty) return;
    pendingStepRefresh.current = null;
    void loadOriginChoices(row, false);
  // Wait for the committed basket change before reading fresh availability.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [basketSignature, originScopeSignature]);

  function editOriginAllocation(row: PickerRow, sourceMovementId: number, value: string) {
    const previous = originDrafts[rowKeyOf(row)];
    const changedAllocations = { ...(previous?.allocations ?? {}) };
    if (value === "") delete changedAllocations[String(sourceMovementId)];
    else changedAllocations[String(sourceMovementId)] = value;
    if (previous && previous.allocations[String(sourceMovementId)] !== value
      && !recordExplicitChanges([row], { allocations: changedAllocations })) return;
    originEditGenerations.current[rowKeyOf(row)] = (originEditGenerations.current[rowKeyOf(row)] ?? 0) + 1;
    setOriginDrafts(current => {
      const draft = current[rowKeyOf(row)];
      if (!draft) return current;
      const allocations = { ...draft.allocations };
      if (value === "") delete allocations[String(sourceMovementId)];
      else allocations[String(sourceMovementId)] = value;
      return { ...current, [rowKeyOf(row)]: {
        ...draft,
        allocations,
        manualEdited: true,
        confirmed: undefined, legacyConfirmed: false,
      } };
    });
  }

  function restoreAutomaticAllocation(row: PickerRow) {
    const key = rowKeyOf(row);
    const draft = originDrafts[key];
    const quantity = pickerQuantity(row);
    const warehouse = native.selectedWarehouse;
    if (!quantity || !warehouse || !native.selectionIsCurrent(warehouse) || !currentOperation(row, false)()
      || draft?.status !== "ready" || !draft.manualEdited || draft.contextKey !== originContextKeyFor(row)
      || draft.qtyAtLoad !== Number(quantity) || !draft.facts?.certified || draft.facts.policy !== "receipt_bound_v1") return;

    const allocations = proposeFifoOrigins(
      draft.facts.choices.map(choice => ({ ...choice, arrival_date: choice.arrival_date ?? null })), quantity,
    );
    if (!allocations) {
      setOriginDrafts(current => ({ ...current, [key]: {
        ...draft, error: "Автоматическое распределение недоступно. Проверьте даты поступлений и остатки по партиям.",
      } }));
      return;
    }
    if (canonical(draft.allocations) !== canonical(allocations) && !recordExplicitChanges([row], { allocations })) return;

    originEditGenerations.current[key] = (originEditGenerations.current[key] ?? 0) + 1;
    setOriginDrafts(current => ({ ...current, [key]: {
      ...draft, allocations, manualEdited: false, confirmed: undefined, legacyConfirmed: false, error: undefined,
    } }));
  }

  function confirmOriginAllocation(row: PickerRow) {
    if (picker.quantityWriteBlockReason()) { setTransferError(picker.quantityWriteBlockReason()); return; }
    const draft = originDrafts[rowKeyOf(row)];
    const contextKey = originContextKeyFor(row);
    if (draft?.status !== "ready" || !draft.facts || !contextKey || draft.contextKey !== contextKey) {
      setTransferError("Склад или организация изменились. Обновите партии; прежнее распределение не подтверждено.");
      return;
    }
    try {
      const qty = rowOriginQty(row);
      const input = buildOriginSelectionInput(draft.facts, qty, draft.allocations);
      setOriginDrafts(current => ({ ...current, [rowKeyOf(row)]: {
        ...draft, confirmed: { contextKey, qty, input, scopeGeneration: originScopeGeneration.current,
          qtyGeneration: originQtyGenerations.current[rowKeyOf(row)] ?? 0 }, legacyConfirmed: false, error: undefined,
      } }));
    } catch (error) {
      setOriginDrafts(current => ({ ...current, [rowKeyOf(row)]: {
        ...draft, confirmed: undefined,
        error: error instanceof Error ? error.message : "Распределите количество по партиям точно.",
      } }));
    }
  }

  function clearOriginAllocation(row: PickerRow) {
    originEditGenerations.current[rowKeyOf(row)] = (originEditGenerations.current[rowKeyOf(row)] ?? 0) + 1;
    setOriginDrafts(current => ({ ...current, [rowKeyOf(row)]: {
      ...(current[rowKeyOf(row)] ?? { allocations: {} }), confirmed: undefined, allocations: {}, manualEdited: true, legacyConfirmed: true,
    } }));
  }

  const q = query.trim().toLowerCase();
  const { categories, pathsBySku } = useMemo(() => {
    const names = new Map<number, string>();
    const pathsBySku = new Map<number, number[]>();
    for (const sku of skus) {
      const path = skuCategoryPath(sku);
      pathsBySku.set(sku.id, path.map(node => node.id));
      for (const node of path) names.set(node.id, node.name);
    }
    return { pathsBySku, categories: [...names].sort((a, b) => a[1].localeCompare(b[1], "ru")) };
  }, [skus]);
  const voltages = useMemo(() => [...new Set([...VOLTAGE_PRESETS, ...skus.map((s) => s.voltage_v)
    .filter((v): v is number => v != null && Number.isFinite(v) && v > 0)])].sort((a, b) => a - b), [skus]);
  // Каталог показывает первую строку SKU; каждую повторённую строку правят в корзине.
  const rowBySkuId = new Map<number, PickerRow>();
  for (const row of rows) if (!rowBySkuId.has(row.skuId)) rowBySkuId.set(row.skuId, row);

  const filtered: RowVm[] = useMemo(() => {
    return skus
      .map((sku) => ({ sku }))
      .filter(({ sku }) => {
        if (!q) return true;
        const hay = exact ? `${sku.title} ${sku.code}`.toLowerCase() : `${sku.title} ${sku.code}`.toLowerCase();
        if (exact) return hay.includes(q);
        return q.split(/\s+/).every((w) => hay.includes(w));
      })
      .filter(({ sku }) => !inStockOnly || (native.status === "ready" && native.selectedWarehouse
        && (nativeQuantity(nativeRows.get(sku.id)?.free) ?? 0) > 0));
  }, [skus, q, exact, inStockOnly, native.status, native.selectedWarehouse, nativeRows]);
  // Counts use search, stock and category only; facet choices do not erase their presets.
  const categoryCounts = useMemo(() => {
    const counts = new Map<number, number>();
    for (const { sku } of filtered) for (const id of pathsBySku.get(sku.id) ?? []) {
      counts.set(id, (counts.get(id) ?? 0) + 1);
    }
    return counts;
  }, [filtered, pathsBySku]);
  const measureBase = useMemo(() => categoryId === null ? filtered : filtered.filter(({ sku }) =>
    pathsBySku.get(sku.id)?.includes(categoryId)), [filtered, pathsBySku, categoryId]);
  const faceted = useMemo(() => measureBase.filter(({ sku }) => {
    if (voltage !== null && sku.voltage_v !== voltage) return false;
    if (capacityRange !== null) {
      const value = sku.capacity_ah;
      const [lo, hi] = CAPACITY_RANGES[capacityRange];
      if (!inCapacityRange(value, lo, hi)) return false;
    }
    return true;
  }), [measureBase, voltage, capacityRange]);
  const filterKey = JSON.stringify([q, exact, inStockOnly, categoryId, voltage, capacityRange]);
  const page = pageSelection.key === filterKey ? Math.min(pageSelection.index, Math.max(0, Math.ceil(faceted.length / 100) - 1)) : 0;
  const pageRows = faceted.slice(page * 100, (page + 1) * 100);

  const groupLabel = categoryId === null ? "Все товары" : categories.find(([id]) => id === categoryId)?.[1] ?? "Категория";

  function highlight(title: string): React.ReactNode {
    if (!q) return title;
    const low = title.toLowerCase();
    for (const w of q.split(/\s+/)) {
      const i = low.indexOf(w);
      if (i >= 0) {
        return (
          <>
            {title.slice(0, i)}
            <mark className="rounded bg-accent/20 px-px text-accent-ink">{title.slice(i, i + w.length)}</mark>
            {title.slice(i + w.length)}
          </>
        );
      }
    }
    return title;
  }

  async function repeat() {
    if (!dealId) return flash("Повтор заказа доступен только для существующей сделки");
    if (dealFlight.current || busy) return;
    cancelOriginReads();
    transferGeneration.current += 1;
    originScopeGeneration.current += 1;
    const flight = beginDealFlight();
    if (!flight) return;
    const valid = currentOperation();
    try {
      const n = await picker.repeatLastOrder(dealId, valid);
      if (!toastMounted.current || !picker.catalogOwnerIsCurrent(dealId)) return;
      cancelOriginReads();
      flash(n ? `✅ Добавлено из прошлого заказа: ${n}` : "Исходные позиции уже учтены в подборе.");
    } catch (error) {
      if (valid()) setTransferError(error instanceof Error ? error.message : "Не удалось проверить позиции прошлого заказа.");
    } finally { endDealFlight(flight); }
  }
  async function transfer() {
    if (dealId) { if (!busy) await transferDealCatalog(); return; }
    if (callMode && !callNativeScopeMatches) { setTransferError("Контекст звонка и организация склада не совпадают. Подбор сохранён."); return; }
    if (transferLock.current || busy) return;
    if (picker.quantityWriteBlockReason()) { setTransferError(picker.quantityWriteBlockReason()); return; }
    if (!native.selectedWarehouse) { setTransferError("Выберите подтверждённый склад перед переносом"); return; }
    if (!picker.pickedRows.length) return flash("Отметьте хотя бы одну позицию");
    const warehouseAtStart = native.selectedWarehouse;
    const generationAtStart = transferGeneration.current;
    const data = transferDataRef.current;
    const flight = { ownerCurrent: picker.captureOwnerGuard() };
    transferLock.current = flight;
    const quantityCurrent = picker.captureQuantityEditGuard();
    setVerifying(true);
    try {
      const verified = await native.verifyCurrentContext();
      if (!toastMounted.current || !flight.ownerCurrent() || !quantityCurrent() || generationAtStart !== transferGeneration.current) return;
      if (!verified || !native.selectionIsCurrent(warehouseAtStart)) {
        setTransferError("Организация изменилась или недоступна. Обновите подбор"); return;
      }
      if (transferDataRef.current.rows !== data.rows || transferDataRef.current.basketSignature !== data.basketSignature
        || transferDataRef.current.dealId !== data.dealId || transferDataRef.current.counterparty !== data.counterparty) {
        setTransferError("Подбор изменился во время проверки. Проверьте строки и повторите перенос."); return;
      }
      closePicker();
    } catch {
      if (toastMounted.current && generationAtStart === transferGeneration.current) setTransferError("Не удалось проверить подбор. Позиции сохранены.");
    } finally {
      if (transferLock.current === flight) {
        transferLock.current = null;
        if (toastMounted.current && flight.ownerCurrent()) setVerifying(false);
      }
    }
  }


  function onSearchKey(e: React.KeyboardEvent<HTMLInputElement>) {
    if (!pageRows.length) return;
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setKbdIndex((i) => Math.min(pageRows.length - 1, i + 1));
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setKbdIndex((i) => Math.max(0, i - 1));
    } else if (e.key === "Enter") {
      if (kbdIndex >= 0 && pageRows[kbdIndex]) {
        e.preventDefault();
        setPopoverSku(pageRows[kbdIndex].sku);
      }
    }
  }

  const escapePicker = useCommittedCallback((event: KeyboardEvent) => {
    if (event.key !== "Escape" || committing || saving) return;
    if (conditionsOpen) {
      event.preventDefault();
      event.stopImmediatePropagation();
      setConditionsOpen(false);
    } else if (popoverSku) setPopover(null);
    else closePicker();
  });
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => escapePicker(event);
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [escapePicker]);

  // Автофокус на поиск при открытии — клавиатура ↑↓/Enter работает сразу без лишнего клика.
  useEffect(() => {
    searchRef.current?.focus();
  }, []);

  const pickedCount = picker.pickedRows.length;

  return (
    <div
      role="dialog"
      aria-modal
      aria-label="Подбор товара"
      aria-busy={busy}
      inert={committing || saving}
      className="fixed inset-0 z-[70] flex items-center justify-center bg-ink/45 p-4"
      onClick={(event) => { if (event.target === event.currentTarget) closePicker(); }}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className="flex h-[90vh] max-h-[900px] w-[1600px] max-w-[96vw] flex-col overflow-hidden rounded-2xl bg-surface shadow-pop"
      >
        {/* header */}
        <header className="flex items-start gap-2 border-b border-line px-3 py-2.5 sm:items-center sm:gap-3 sm:px-4">
          <div className="min-w-0 flex-1">
            <div className="line-clamp-2 break-words text-[14px] font-bold text-ink sm:block sm:truncate">
              🛒 Подбор товара · {counterparty || "Контрагент не указан"}
            </div>
            <div className="text-[11px] text-faint">Выберите товары и количество → добавьте в подбор → перенесите в документ</div>
          </div>
          <div className="hidden flex-1 sm:block" />
          <Button className="hidden sm:inline-flex" variant="primary" size="sm" onClick={transfer} disabled={busy || (dealId ? Boolean(storageError) || (pendingCount > 0 && recoveryLoading) || (!pendingCount && (casUnknown || contextStatus !== "ready" || !native.selectedWarehouse || !pickedCount)) : !native.selectedWarehouse || !pickedCount)} icon={<ShoppingCart size={13} />}>
            {transferLabel}
          </Button>
          <button
            type="button"
            onClick={closePicker}
            aria-label="Закрыть"
            className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-faint hover:bg-sunken"
          >
            <X size={16} />
          </button>
        </header>

        {errorMessage && <p role="alert" className="border-b border-line px-4 py-2 text-sm text-danger">{errorMessage}</p>}
        {transferError && <p role="alert" className="border-b border-line px-4 py-2 text-sm text-danger">{transferError}</p>}
        {dealId && <div className="space-y-2 border-b border-line px-3.5 py-2 text-[12px]" aria-label="Условия цены каталога">
          <div className="flex flex-wrap items-center gap-2">
            <span>Дата цены: <b>{ownedDraft?.conditions.asOf ?? "не задана"}</b></span>
            <span>Валюта: <b>{ownedDraft?.conditions.currency ?? "не указана"}</b></span>
            <span className="text-muted">Источник: {priceContext?.currency_source === "deal" ? "сделка" : priceContext?.currency_source === "organization" ? "настройка организации" : "не задан"}</span>
            <button type="button" disabled={busy || contextStatus !== "ready" || casUnknown || Boolean(storageError) || (v2Pending.length > 0 || storedPending.some(entry => !entry.settlementOnly))}
              className="underline disabled:opacity-50" onClick={() => {
                setDateInput(ownedDraft?.conditions.asOf ?? ""); setCurrencyInput(priceContext?.catalog_price_currency ?? ""); setConditionsOpen(true);
              }}>Изменить условия</button>
            <button type="button" disabled={busy || !dealScope} className="underline disabled:opacity-50" onClick={() => void reloadPriceContext()}>Обновить условия</button>
          </div>
          {contextStatus === "loading" && <p role="status">Проверяем условия сделки…</p>}
          {contextError && <p role="alert" className="text-danger">{contextError}</p>}
          {priceContext?.currency_active === false && <p role="status">Валюта {priceContext.currency} отключена. Код сохранён; другая валюта не подставляется.</p>}
          {contextStatus === "ready" && priceContext?.currency === null && <p role="status">Валюта цены не указана. Цена не запрашивается.</p>}
          {storageError && <p role="alert" className="text-danger">{storageError}</p>}
          {casUnknown && <p role="alert" className="text-danger">Исход изменения валюты неизвестен. Чтение текущих условий не подтверждает прежнюю запись; новые записи заблокированы до внешней сверки.</p>}
          {pendingCount > 0 && <div role="status" className="flex flex-wrap items-center gap-2">
            <span>Сохранено исходных запросов: {pendingCount}. Сначала требуется сверка.</span>
            <button type="button" disabled={busy || recoveryLoading} className="underline disabled:opacity-50" onClick={() => void recoverCatalogPending()}>Сверить исходные запросы</button>
            {!savedCallRecovery && <button type="button" disabled={busy || recoveryLoading || casUnknown || Boolean(storageError) || !dealScope} className="underline disabled:opacity-50"
              onClick={() => void recoverCatalogPending(true)}>Повторить сохранённые запросы</button>}
          </div>}
        </div>}

        <div className="flex flex-wrap items-center gap-2 border-b border-line px-3.5 py-2 text-[12px]">
          <span className="font-semibold text-ink">Организация: {native.organization?.name ?? "не подтверждена"}</span>
          <input aria-label="Поиск склада" value={warehouseQuery} maxLength={100}
            disabled={busy}
            onChange={(event) => { transferGeneration.current += 1; cancelOriginReads(); setWarehouseQuery(event.target.value); }} placeholder="Найти склад"
            className="min-w-[120px] flex-1 rounded border border-line bg-surface px-2 py-1 text-ink sm:max-w-[220px]" />
          <select aria-label="Склад для подбора" disabled={busy} value={native.requestedWarehouse?.id ?? ""}
            onChange={(event) => {
              const selected = [...native.warehouses.items, native.requestedWarehouse]
                .find((item) => item?.id === Number(event.target.value)) ?? null;
              const savedWarehouse = ownedDraft?.warehouse;
              if (selected && native.selectionIsCurrent(selected) && savedWarehouse?.id === selected.id
                && savedWarehouse.name === selected.name && savedWarehouse.title === selected.title) return;
              transferGeneration.current += 1;
              cancelOriginReads();
              if (selected && (selected.id !== ownedDraft?.warehouse?.id || selected.name !== ownedDraft?.warehouse?.name)
                && !recordExplicitChanges(rows, { warehouse: { id: selected.id, name: selected.name } })) return;
              native.selectWarehouse(selected);
              if (dealScope) picker.setCatalogWarehouse(dealScope, selected);
              else if (callMode && callNativeScopeMatches) picker.setCallWarehouse(selected);
            }} className="max-w-full rounded border border-line bg-surface px-2 py-1 text-ink">
            <option value="">Выберите склад</option>
            {native.requestedWarehouse && !native.warehouses.items.some((item) => item.id === native.requestedWarehouse?.id) &&
              <option value={native.requestedWarehouse.id}>{native.requestedWarehouse.title}</option>}
            {native.warehouses.items.map((item) => <option key={item.id} value={item.id}>{item.title}</option>)}
          </select>
          {native.warehouses.truncated && <span className="text-muted">Список неполный — уточните поиск</span>}
          {native.status === "loading" && <span className="text-muted">Проверяем склад…</span>}
          {(native.status === "error" || native.status === "stale") && <span role="alert" className="text-danger">
            {native.status === "stale" ? "Организация или склад изменились." : "Не удалось получить доступность."}
            <button type="button" onClick={() => { transferGeneration.current += 1; cancelOriginReads(); native.retry(); }} className="ml-1 underline">Повторить</button>
          </span>}
          {!native.selectedWarehouse && native.status === "ready" && <span className="text-muted">Для переноса выберите склад</span>}
        </div>

        {/* toolbar */}
        <div className="flex flex-wrap items-center gap-2 border-b border-line px-3.5 py-2">
          <div className="relative min-w-[220px] flex-1">
            <Search size={13} className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-faint" />
            <input
              ref={searchRef}
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                setKbdIndex(-1);
              }}
              onKeyDown={onSearchKey}
              placeholder="Название / артикул — напр. «6СТ-190»"
              autoComplete="off"
              className="w-full rounded-lg border border-line bg-surface py-1.5 pl-7 pr-3 text-[13px] text-ink outline-none focus:border-accent"
            />
          </div>
          <label className="inline-flex items-center gap-1.5 whitespace-nowrap text-[12px] text-muted">
            <input
              type="checkbox"
              checked={exact}
              onChange={(e) => setExact(e.target.checked)}
              className="h-[15px] w-[15px] accent-accent"
            />
            по точному соответствию
          </label>
          <label className="inline-flex items-center gap-1.5 whitespace-nowrap text-[12px] text-muted">
            <input
              type="checkbox"
              checked={inStockOnly}
              disabled={!native.selectedWarehouse}
              onChange={(e) => setInStockOnly(e.target.checked)}
              className="h-[15px] w-[15px] accent-accent"
            />
            только в наличии
          </label>
          <button
            type="button"
            onClick={repeat}
            disabled={busy || Boolean(v2 && contextStatus !== "ready")}
            className="whitespace-nowrap rounded-lg border border-line bg-surface px-2.5 py-1.5 text-[12px] font-semibold text-accent-ink hover:bg-accent/10"
          >
            <RefreshCw size={11} className="mr-1 inline" /> Прошлый заказ
          </button>
          {/* «🧰 Комплект ТО» — нет данных о комплектах в API, честно не рендерим (не выдумываем) */}
          <PickerColumnsControl {...columnSettings} />
          <span className="text-[11px] text-muted">{faceted.length ? page * 100 + 1 : 0}–{Math.min((page + 1) * 100, faceted.length)} из {faceted.length}</span>
          <button type="button" aria-label="Предыдущие товары" disabled={page === 0} className="px-1 disabled:opacity-40"
            onClick={() => { setPageSelection({ key: filterKey, index: page - 1 }); setKbdIndex(-1); }}>←</button>
          <button type="button" aria-label="Следующие товары" disabled={(page + 1) * 100 >= faceted.length} className="px-1 disabled:opacity-40"
            onClick={() => { setPageSelection({ key: filterKey, index: page + 1 }); setKbdIndex(-1); }}>→</button>
          <span className="ml-auto whitespace-nowrap text-[11px] text-faint">↑↓ · Enter — подобрать</span>
        </div>

        <div className="space-y-1 border-b border-line bg-sunken/40 px-3.5 py-1.5 text-[11px]">
          <div className="flex items-center gap-1 overflow-x-auto whitespace-nowrap" role="group" aria-label="Категория">
            <span className="mr-1 font-semibold text-muted">Категория</span>
            {([[null, "Все"], ...categories] as [number | null, string][]).map(([id, name]) => {
              const count = id === null ? filtered.length : categoryCounts.get(id) ?? 0;
              const selected = categoryId === id;
              return <button key={id ?? "all"} type="button" aria-pressed={selected} disabled={count === 0 && !selected && id !== null}
                onClick={() => { setCategoryId(id); setKbdIndex(-1); }} className={quickButtonClass(selected)}>
                {selected && <span aria-hidden="true">✓</span>}{name}
                <span aria-hidden="true" className={clsx("rounded px-1 tabular-nums", selected ? "bg-white/20 text-white" : "bg-sunken text-muted")}>{count}</span>
              </button>;
            })}
          </div>
          <div className="flex items-center gap-1 overflow-x-auto whitespace-nowrap" role="group" aria-label="Напряжение">
            <span className="mr-1 font-semibold text-muted">Напряжение</span>
            {[null, ...voltages].map((value) => {
              const count = value === null ? measureBase.length : measureBase.filter(({ sku }) => sku.voltage_v === value).length;
              const selected = voltage === value;
              return <button key={value ?? "all"} type="button" aria-pressed={selected} disabled={count === 0 && !selected && value !== null}
                onClick={() => { setVoltage(value); setKbdIndex(-1); }} className={quickButtonClass(selected)}>
                {selected && <span aria-hidden="true">✓</span>}{value === null ? "Все" : `${value} В`}
                <span aria-hidden="true" className={clsx("rounded px-1 tabular-nums", selected ? "bg-white/20 text-white" : "bg-sunken text-muted")}>{count}</span>
              </button>;
            })}
          </div>
          <div className="flex items-center gap-1 overflow-x-auto whitespace-nowrap" role="group" aria-label="Ёмкость">
            <span className="mr-1 font-semibold text-muted">Ёмкость</span>
            <button type="button" aria-pressed={capacityRange === null} onClick={() => { setCapacityRange(null); setKbdIndex(-1); }}
              className={quickButtonClass(capacityRange === null)}>
              {capacityRange === null && <span aria-hidden="true">✓</span>}Все
              <span aria-hidden="true" className={clsx("rounded px-1 tabular-nums", capacityRange === null ? "bg-white/20 text-white" : "bg-sunken text-muted")}>{measureBase.length}</span>
            </button>
            {CAPACITY_RANGES.map(([lo, hi], index) => {
              const count = measureBase.filter(({ sku }) => inCapacityRange(sku.capacity_ah, lo, hi)).length;
              const selected = capacityRange === index;
              return <button key={lo} type="button" aria-pressed={selected} disabled={count === 0 && !selected}
                title={capacityTooltip(lo, hi)}
                onClick={() => { setCapacityRange(index); setKbdIndex(-1); }} className={quickButtonClass(selected)}>
                {selected && <span aria-hidden="true">✓</span>}{capacityLabel(lo, hi)}
                <span aria-hidden="true" className={clsx("rounded px-1 tabular-nums", selected ? "bg-white/20 text-white" : "bg-sunken text-muted")}>{count}</span>
              </button>;
            })}
          </div>
        </div>

        {/* On narrow screens table and basket share one vertical scroll region. */}
        <div className="flex min-h-0 flex-1 flex-col overflow-y-auto overflow-x-hidden sm:flex-row sm:overflow-hidden">
          <div className="min-w-0 shrink-0 overflow-x-auto sm:min-h-0 sm:flex-1 sm:overflow-auto">
            <table aria-label="Товары по складам" className="table-fixed text-[12.5px]"
              style={{ width: visibleColumns.reduce((sum, c) => sum + columnSettings.columns[c.id].width, 0) }}>
              <colgroup>{visibleColumns.map((c) => <col key={c.id} style={{ width: columnSettings.columns[c.id].width }} />)}</colgroup>
              <thead className="sticky top-0 z-[1] bg-sunken text-left text-[10px] font-bold uppercase tracking-wide text-muted">
                <tr>
                  {visibleColumns.map((c) => <th key={c.id} scope="col" aria-label={c.label} className="relative px-2 py-2">
                    {c.label}
                    <span role="separator" aria-label={`Ширина: ${c.label}`} aria-orientation="vertical"
                      aria-valuemin={c.min} aria-valuemax={c.max} aria-valuenow={columnSettings.columns[c.id].width}
                      tabIndex={0} onPointerDown={(e) => columnSettings.startResize(c.id, e)}
                      onKeyDown={(e) => {
                        if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
                          e.preventDefault(); columnSettings.resize(c.id, columnSettings.columns[c.id].width + (e.key === "ArrowRight" ? 10 : -10));
                        }
                      }} className="absolute bottom-0 right-0 top-0 w-2 cursor-col-resize touch-none border-r border-line hover:bg-accent/20 focus:bg-accent/20" />
                  </th>)}
                </tr>
              </thead>
              <tbody>
                {faceted.length === 0 && (
                  <tr>
                    <td colSpan={visibleColumns.length} className="px-4 py-9 text-center text-faint">
                      {catalogEmptyMessage(catalogStatus, skus.length > 0, unitlessSkuCount)}
                      {unitlessSkuCount > 0 && skus.length > 0 && (
                        <div role="status" className="mt-2 text-amber-700">
                          Не показано товаров без единицы: {unitlessSkuCount}. Исправьте карточки SKU.
                        </div>
                      )}
                      {catalogStatus === "auth" && (
                        <div className="mt-3">
                          <a href="/login" className="text-accent-ink underline">
                            Войти через Keycloak
                          </a>
                        </div>
                      )}
                    </td>
                  </tr>
                )}
                {faceted.length > 0 && (
                  <>
                    <tr>
                      <td colSpan={visibleColumns.length} className="px-2.5 pb-0.5 pt-2 text-[10.5px] font-bold uppercase tracking-wide text-faint">
                        {groupLabel} · {faceted.length}. Доступность — только выбранный склад; — = нет подтверждённых данных.
                        {unitlessSkuCount > 0 && <span className="ml-2 font-normal normal-case text-amber-700">Не показано товаров без единицы: {unitlessSkuCount}. Исправьте карточки SKU.</span>}
                      </td>
                    </tr>
                    {pageRows.map(({ sku }, i) => {
                      const row = rowBySkuId.get(sku.id);
                      const tableCapture = tablePriceCapture(sku.id);
                      const observed = native.selectedWarehouse ? nativeRows.get(sku.id) : undefined;
                      const dataRows = native.selectedWarehouse
                        ? [{ warehouse: native.selectedWarehouse.title, on: observed?.physical ?? null,
                          reserved: observed?.reserved ?? null, free: observed?.free ?? null, prices: [] as number[] }]
                        : [{ warehouse: "—", on: null, reserved: null, free: null, prices: [] as number[] }];
                      return (
                        <tr
                          key={sku.id}
                          data-row
                          onClick={() => setPopoverSku(sku)}
                          className={clsx(
                            "cursor-pointer border-b border-line last:border-0 hover:bg-sunken",
                            row && "bg-money-soft",
                            kbdIndex === i && "bg-accent/10",
                          )}
                        >
                          {visibleColumns.map((c) => c.id === "quantity" ? (
                          <td key={c.id} className="px-2 py-1.5 text-center" onClick={(e) => e.stopPropagation()}>
                            {row ? (
                              <div className="inline-flex items-center gap-1">
                                <button
                                  type="button"
                                  onClick={() => stepPickerRowQty(row, -1)}
                                  className="flex h-6 w-6 items-center justify-center rounded-md border border-line bg-surface text-ink hover:bg-sunken"
                                >
                                  −
                                </button>
                                <span
                                  onClick={() => setPopoverSku(sku)}
                                  className="min-w-[28px] cursor-pointer text-center font-bold tabular-nums text-ink underline decoration-dotted underline-offset-2"
                                >
                                  {pickerQuantityRaw(row)}
                                </span>
                                <button
                                  type="button"
                                  onClick={() => stepPickerRowQty(row, 1)}
                                  className="flex h-6 w-6 items-center justify-center rounded-md border border-line bg-surface text-ink hover:bg-sunken"
                                >
                                  +
                                </button>
                              </div>
                            ) : (
                              <button
                                type="button"
                                onClick={() => setPopoverSku(sku)}
                                className="whitespace-nowrap rounded-md bg-accent px-2 py-1 text-[11.5px] font-bold text-white hover:bg-accent-ink"
                              >
                                Подобрать
                              </button>
                            )}
                          </td>
                          ) : (
                            <td key={c.id} className="overflow-hidden px-2 py-1.5 align-top text-ink">
                              {c.id === "title" ? <div className="whitespace-normal break-words font-semibold" title={sku.title}>
                                {highlight(sku.title)}<span className="ml-1 text-[10px] font-normal text-muted">{sku.unit}</span>
                                {!dealId && row?.priceOverride != null && <div className="mt-1 text-[11px] font-semibold text-accent-ink">{callMode ? "Ранее введённая цена" : "Цена в подборе"}: {fmt(row.priceOverride)} ✎</div>}
                              </div> : c.id === "code" ? <span title={sku.code} className="block truncate font-mono text-[11px] text-muted">{compactSkuCode(sku.code)}</span>
                                : <>
                                  {dataRows.map((wh) => <div key={wh.warehouse}
                                    style={{ minHeight: Math.max(1, wh.prices.length) * 20 + 4 }}
                                    className="tabular-nums" title={wh.warehouse === "—" ? "Нет подтверждённых данных по складам" : wh.warehouse}>
                                    {c.id === "warehouse" ? <span className="block truncate text-muted">{wh.warehouse}</span>
                                      : c.id === "price" ? tableCapture
                                        ? <div className="whitespace-nowrap font-semibold">{catalogMoney(catalogCaptureCents(tableCapture), tableCapture.currency)}</div>
                                        : <span title="Цена не подтверждена">—</span>
                                      : (c.id === "on" || c.id === "reserved" || c.id === "free") && (wh[c.id] == null ? <span title="Количество неизвестно">—</span> : <span className={c.id === "free" ? "font-bold text-money" : ""}>{wh[c.id]}</span>)}
                                  </div>)}
                                </>}
                            </td>
                          ))}
                        </tr>
                      );
                    })}
                  </>
                )}
              </tbody>
            </table>
          </div>

          {/* Корзина — что подобрано; тут же правим (кол-во / убрать / исключить из счёта) без ухода из окна */}
          <aside className="flex w-full shrink-0 flex-col border-t border-line bg-surface sm:w-[220px] sm:max-w-[30vw] sm:border-l sm:border-t-0">
            <div className="flex items-center gap-2 border-b border-line px-3 py-2">
              <ShoppingCart size={13} className="text-muted" />
              <span className="text-[11px] font-bold uppercase tracking-wide text-faint">Корзина</span>
              <span className="ml-auto rounded bg-sunken px-1.5 text-[11px] font-bold text-muted">{rows.length}</span>
            </div>
            <div className="min-h-0 flex-1 sm:overflow-auto">
              {rows.length === 0 ? (
                <p className="px-3 py-8 text-center text-[11.5px] leading-snug text-faint">
                  Пусто. Добавляйте товар из таблицы — он появится здесь, и его можно поправить до переноса в счёт.
                </p>
              ) : (
                rows.map((r) => {
                  const price = agreedPriceOf(r);
                  const capture = dealId ? currentCapture(r) : null;
                  const priorPrice = r.rowKey ? ownedDraft?.rows[r.rowKey]?.priorPriceSnapshot : undefined;
                  const rowKey = rowKeyOf(r);
                  const sourceDraft = originDrafts[rowKey];
                  const sourceContextKey = originContextKeyFor(r);
                  let displayedQty = "";
                  try { displayedQty = rowOriginQty(r); } catch { /* invalid local quantity remains visible */ }
                  const sourceContextCurrent = Boolean(sourceDraft?.facts && sourceContextKey
                    && sourceDraft.contextKey === sourceContextKey);
                  const sourceConfirmed = Boolean(sourceContextCurrent
                    && originConfirmationIsCurrent(r, sourceDraft, sourceContextKey));
                  const sourcePanelOpen = originPanelRowKey === rowKey;
                  return (
                    <div key={rowKey} className={clsx("border-b border-line px-3 py-2", !r.picked && "opacity-45")}>
                      <div className="flex items-start gap-2">
                        <input
                          type="checkbox"
                          checked={r.picked}
                          onChange={() => picker.toggleRow(r)}
                          aria-label="Включить в счёт"
                          title="Включить/исключить из счёта (не удаляя)"
                          className="mt-0.5 h-3.5 w-3.5 shrink-0 accent-accent"
                        />
                        <div className="min-w-0 flex-1 text-[12px] font-semibold leading-tight text-ink">{r.title}</div>
                        <button
                          type="button"
                          onClick={() => removePickerRow(r)}
                          aria-label="Убрать из корзины"
                          className="shrink-0 text-faint hover:text-danger"
                        >
                          <X size={13} />
                        </button>
                      </div>
                      {pickerQuantity(r) === null && <p role="alert" className="text-[11px] text-danger">{PICKER_QUANTITY_ERROR}</p>}
                      <div className="mt-1.5 flex items-center gap-1.5 pl-6">
                        <button
                          type="button"
                          onClick={() => stepPickerRowQty(r, -1)}
                          className="flex h-5 w-5 items-center justify-center rounded border border-line bg-surface text-ink hover:bg-sunken"
                        >
                          −
                        </button>
                        <span className="min-w-[24px] text-center text-[12px] font-bold tabular-nums text-ink">{pickerQuantityRaw(r)}</span>
                        <button
                          type="button"
                          onClick={() => stepPickerRowQty(r, 1)}
                          className="flex h-5 w-5 items-center justify-center rounded border border-line bg-surface text-ink hover:bg-sunken"
                        >
                          +
                        </button>
                        <button
                          type="button"
                          onClick={() => setPopoverSku({ id: r.skuId, code: r.code, title: r.title, unit: r.unit }, r)}
                          title="Изменить количество/цену"
                          className="text-[10.5px] text-faint underline decoration-dotted underline-offset-2 hover:text-accent-ink"
                        >
                          × {dealId ? capture ? catalogMoney(catalogCaptureCents(capture), capture.currency) : "Цена не подтверждена" : price != null ? fmt(price) : "Цена не подтверждена"}
                          {!dealId && r.priceOverride != null ? " ✎" : ""}
                        </button>
                        <span className="ml-auto text-[12px] font-bold text-ink">{dealId ? catalogRowTotal(r) : price != null && pickerQuantity(r) !== null ? fmt(price * r.qty) : "—"}</span>
                      </div>
                      {dealId && <div className="mt-1 space-y-1 pl-6 text-[10.5px]">
                        <button type="button" disabled={Boolean(quantityBlock) || busy || priceWarehousePending || contextStatus !== "ready" || priceContext?.currency_active !== true || Boolean(storageError) || pendingCount > 0}
                          className="font-medium text-accent-ink underline disabled:opacity-50" onClick={() => void loadCatalogPrice(r)}>Проверить и подтвердить цену</button>
                        {capture && <p role="status">Цена подтверждена: {capture.as_of} · {capture.currency} · версия {capture.version.revision}. Сумма с НДС, без пересчёта валют.</p>}
                        {priorPrice && !capture && <p className="text-muted">Прежний снимок: {priorPrice.version.gross_unit} {priorPrice.currency} · {priorPrice.as_of}. Не подтверждён для текущих условий.</p>}
                      </div>}
                      <div className="mt-1 pl-6">
                        <button type="button" disabled={Boolean(quantityBlock) || busy || !dealId || !native.selectedWarehouse || native.status !== "ready"}
                          aria-expanded={sourcePanelOpen} aria-controls={`origin-panel-${rowKey}`}
                          onClick={() => {
                            if (sourcePanelOpen) { setOriginPanelRowKey(null); return; }
                            setOriginPanelRowKey(rowKey);
                            if (!sourceContextCurrent) void loadOriginChoices(r);
                          }} className="inline-flex min-h-8 items-center gap-1 whitespace-nowrap rounded border border-line px-2 text-[11px] font-medium text-accent-ink disabled:opacity-50">
                          {sourcePanelOpen ? "Скрыть партии" : "Партии"}
                          <span aria-hidden="true">{sourcePanelOpen ? "▴" : "▾"}</span>
                        </button>
                        {sourceDraft?.confirmed && !sourceConfirmed && <span role="status" className="ml-2 text-[10.5px] text-amber-700">
                          Количество или контекст изменились; прежний выбор не подтверждён.
                        </span>}
                        {sourceConfirmed && <span role="status" className="ml-2 text-[10.5px] text-emerald-700">Распределение проверено для {displayedQty}</span>}
                        {sourcePanelOpen && <div id={`origin-panel-${rowKey}`} role="group" aria-label={`Партии ${r.title}`} className="mt-2 space-y-2 rounded border border-line bg-sunken/40 p-2 text-[11px]">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="font-semibold">Источники · {native.selectedWarehouse?.title ?? "склад не выбран"}</span>
                            <button type="button" disabled={busy || sourceDraft?.status === "loading"}
                              onClick={() => void loadOriginChoices(r)} className="underline decoration-dotted disabled:opacity-50">
                              {sourceDraft?.status === "loading" ? "Читаем…" : sourceDraft?.facts ? "Обновить источники" : "Загрузить источники"}
                            </button>
                          </div>
                          {sourceDraft?.status === "loading" && <p role="status">Проверяем выбранный склад и поступления…</p>}
                          {sourceDraft?.error && <p role="alert" className="text-danger">{sourceDraft.error}</p>}
                          {sourceDraft?.facts && !sourceContextCurrent && <p role="status" className="text-amber-700">
                            Склад или организация изменились. Показанный ниже выбор — черновик прежнего контекста; перенос заблокирован до обновления.
                          </p>}
                          {sourceContextCurrent && sourceDraft.facts && !sourceDraft.facts.certified && <p role="status" className="text-muted">
                            {dealId ? "Подтверждённые источники партий недоступны; перенос с ценой каталога заблокирован." : "Обычный учёт остатка. Подтверждённые источники партий недоступны; позицию можно перенести обычным способом."}
                          </p>}
                          {sourceContextCurrent && sourceDraft.facts?.certified && sourceDraft.facts.choices.length === 0 && <p role="status" className="text-amber-700">
                            Подтверждённых поступлений с доступным количеством нет. Источник не выбран.
                          </p>}
                          {sourceDraft?.facts && sourceDraft.facts.choices.length > 0 && <>
                            {sourceContextCurrent && sourceDraft.facts.certified && <>
                              <p className="text-muted">Распределите ровно {displayedQty} по подтверждённым партиям. Доступность перепроверяется перед переносом.</p>
                              <ul className="space-y-1">{sourceDraft.facts.choices.map(choice => <li key={`${choice.source_movement_id}:${choice.receipt_line_id}`} className="grid grid-cols-2 gap-x-2 gap-y-1 rounded border border-line p-1.5">
                                <div className="col-span-2 min-w-0 break-words">
                                  <div className="font-semibold">Поступление {choice.receipt_number}</div>
                                  <div>дата поступления {choice.arrival_date
                                    ? <time dateTime={choice.arrival_date} className="whitespace-nowrap">{choice.arrival_date}</time>
                                    : "неизвестна"}</div>
                                  {choice.batch_ref && <div>Партия {choice.batch_ref}</div>}
                                  {choice.qc_decided_at && <div className="text-muted">QC {choice.qc_decided_at}</div>}
                                </div>
                                <span className="min-w-0 break-words">Свободно {choice.free}</span>
                                <label className="flex min-w-0 flex-col gap-0.5">Выбрано
                                  <input type="text" inputMode="decimal" autoComplete="off" value={sourceDraft.allocations[String(choice.source_movement_id)] ?? ""}
                                    disabled={busy || !sourceContextCurrent}
                                    aria-label={`Количество из поступления ${choice.receipt_number}`}
                                    onChange={event => editOriginAllocation(r, choice.source_movement_id, event.target.value)}
                                    className="w-full min-w-0 rounded border border-line bg-surface px-1.5 py-1 text-right tabular-nums" />
                                </label>
                              </li>)}</ul>
                              <div className="flex flex-wrap items-center gap-2">
                                {sourceDraft.manualEdited && <button type="button" disabled={busy || Boolean(quantityBlock)
                                  || sourceDraft.status !== "ready" || sourceDraft.qtyAtLoad !== Number(pickerQuantity(r))}
                                  onClick={() => restoreAutomaticAllocation(r)} className="rounded border border-line px-2 py-1 font-medium text-accent-ink disabled:opacity-50">
                                  Распределить автоматически
                                </button>}
                                <button type="button" disabled={busy || sourceDraft.status !== "ready" || !sourceContextCurrent || !sourceDraft.facts.certified}
                                  onClick={() => confirmOriginAllocation(r)} className="rounded border border-line px-2 py-1 font-semibold text-accent-ink disabled:opacity-50">
                                  Подтвердить распределение
                                </button>
                                {sourceDraft.confirmed && !sourceConfirmed && <span className="text-amber-700">Проверьте новое количество и подтвердите заново.</span>}
                              </div>
                            </>}
                            {!sourceContextCurrent && <ul className="text-muted">{sourceDraft.facts.choices.map(choice => <li key={`${choice.source_movement_id}:${choice.receipt_line_id}`}>
                              Черновик: поступление {choice.receipt_number} · выбрано {sourceDraft.allocations[String(choice.source_movement_id)] ?? "не указано"}
                            </li>)}</ul>}
                          </>}
                          {!dealId && <button type="button" disabled={busy} onClick={() => clearOriginAllocation(r)} className="text-left underline decoration-dotted">
                            Перенести обычным способом без закрепления партий
                          </button>}
                        </div>}
                      </div>
                    </div>
                  );
                })
              )}
            </div>
            <div className="border-t border-line px-3 py-2 text-[12px]">
              <div className="flex items-center justify-between">
                <span className="text-muted">Итого{pickedCount < rows.length ? ` (${pickedCount} в счёт)` : ""}</span>
                <b className="text-ink">{quantityBlock ? "Количество не подтверждено" : dealId ? catalogOrderTotal() : picker.pickedRows.some((r) => agreedPriceOf(r) == null) ? "Цена не подтверждена" : fmt(manualOrderTotal)}</b>
              </div>
            </div>
          </aside>
        </div>

        {/* footer */}
        <footer className="flex flex-col gap-2 border-t border-line px-4 py-2.5">
          <div role="status" className={toast ? "max-w-full self-center break-words rounded-lg bg-ink px-4 py-2 text-[12.5px] font-semibold text-canvas shadow-pop" : "sr-only"}>
            {toast}
          </div>
          <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:gap-3">
            <div className="min-w-0 text-[12.5px] text-muted">
              Подобрано: <b className="text-ink">{pickedCount}</b>
              {pickedCount > 0 && (
                <>
                  {" "}
                  · сумма <b className="text-ink">{quantityBlock ? "Количество не подтверждено" : dealId ? catalogOrderTotal() : picker.pickedRows.some((r) => agreedPriceOf(r) == null) ? "Цена не подтверждена" : fmt(manualOrderTotal)}</b>
                </>
              )}
            </div>
            <div className="hidden flex-1 sm:block" />
            <Button className="hidden sm:inline-flex" variant="secondary" size="sm" onClick={closePicker}>
              Отмена
            </Button>
            <Button
              variant="primary"
              size="sm"
              className="w-full sm:w-auto"
              onClick={transfer}
              disabled={busy || (dealId ? Boolean(storageError) || (pendingCount > 0 && recoveryLoading) || (!pendingCount && (casUnknown || contextStatus !== "ready" || !native.selectedWarehouse || !pickedCount)) : !native.selectedWarehouse || !pickedCount)}
              icon={<ShoppingCart size={13} />}
            >
              {transferLabel}
            </Button>
          </div>
        </footer>

      </div>

      {conditionsOpen && dealId && <div className="absolute inset-0 z-40 flex items-center justify-center bg-ink/30 p-4">
        <form role="dialog" aria-label="Условия цены из сделки" className="w-full max-w-sm space-y-3 rounded-xl border border-line bg-surface p-4 shadow-pop"
          onSubmit={event => { event.preventDefault(); void applyPriceConditions(); }}>
          <h2 className="font-bold text-ink">Условия цены из сделки</h2>
          <label className="block text-[12px]">Дата цены
            <input type="date" min="0001-01-01" required aria-label="Дата цены" value={dateInput} disabled={busy}
              onChange={event => setDateInput(event.target.value)} className="mt-1 w-full rounded border border-line bg-surface p-2" />
          </label>
          <label className="block text-[12px]">Валюта сделки
            <select aria-label="Валюта цены сделки" value={currencyInput} disabled={busy || casUnknown}
              onChange={event => setCurrencyInput(event.target.value)} className="mt-1 w-full rounded border border-line bg-surface p-2">
              <option value="">Из настройки организации</option>
              {currencyInput && !priceContext?.available_currencies.some(option => option.code === currencyInput)
                && <option value={currencyInput} disabled>{currencyInput} · отключена</option>}
              {priceContext?.available_currencies.map(option => <option key={option.code} value={option.code}>{option.code}{option.title ? ` — ${option.title}` : ""}</option>)}
            </select>
          </label>
          <p className="text-[11px] text-muted">Изменение условий снимает подтверждение цены и партий. Количество и ручное распределение сохраняются.</p>
          <div className="flex justify-end gap-2">
            <Button type="button" variant="secondary" disabled={busy} onClick={() => setConditionsOpen(false)}>Отмена</Button>
            <Button type="submit" disabled={busy || casUnknown || Boolean(storageError)}>Применить условия</Button>
          </div>
        </form>
      </div>}
      {popoverSku && (
        <QtyPricePopover
          sku={popoverSku}
          st={undefined}
          warehouseRows={nativeView(popoverSku)}
          existingQtyText={popoverRow ? pickerQuantityRaw(popoverRow) : undefined}
          onQtyTextChange={popoverRow ? raw => setPickerRowQtyText(popoverRow, raw) : undefined}
          basePrice={null}
          existingPrice={dealId ? null : popoverRow ? callMode ? popoverRow.priceOverride ?? popoverRow.unitPrice ?? null : agreedPriceOf(popoverRow) : undefined}
          unconfirmedPrice={callMode}
          catalogMode={Boolean(dealId)}
          onCancel={() => setPopoverSku(null)}
          onOk={(qty, price) => {
            // Количество и цена меняются атомарно у выбранного снимка строки.
            if (popover?.row) {
              if (!popoverRow || pickerQuantity(popoverRow) === null) return;
              if (!dealId) setPickerRowQtyText(popoverRow, pickerQuantityRaw(popoverRow), price);
              const draft = originDrafts[rowKeyOf(popoverRow)];
              if (dealId && draft?.facts && draft.qtyAtLoad !== Number(pickerQuantity(popoverRow))) {
                void loadOriginChoices(popoverRow, false);
              }
            } else {
              addPickerSku(popoverSku, qty, price);
            }
            setPopoverSku(null);
            flash(`✓ Подобрано: ${popoverSku.title.slice(0, 28)}`);
          }}
        />
      )}
    </div>
  );
}

/**
 * 1С-попап «Ввод количества и цены»: количество, per-warehouse таблица (В резерве/
 * Доступно/Подобрано из groupStockBySku), цена+скидка, «Макс. скидка N%» — потолок
 * скидки, при котором маржа не ниже MIN_MARGIN_FLOOR_PCT. Превышение — не блокирует
 * (согласование РОПа), только подсвечивает.
 */
function QtyPricePopover({
  sku,
  st,
  warehouseRows,
  existingQtyText,
  onQtyTextChange,
  existingPrice,
  catalogMode = false,
  unconfirmedPrice = false,
  basePrice,
  onCancel,
  onOk,
}: {
  sku: SkuOption;
  st?: SkuStock;
  warehouseRows?: PickerWarehouseView[];
  existingQtyText?: string;
  onQtyTextChange?: (raw: string) => void;
  /** Уже отредактированная ранее цена строки (PickerRow.priceOverride) — при повторном
   *  открытии попапа показываем ЕЁ, а не сбрасываем на цену со склада. */
  existingPrice?: number | null;
  catalogMode?: boolean;
  unconfirmedPrice?: boolean;
  basePrice: number | null;
  onCancel: () => void;
  onOk: (qty: number, price: number | null) => void;
}) {
  const [localQtyText, setLocalQtyText] = useState("1");
  const qtyText = existingQtyText ?? localQtyText;
  const setQtyText = (raw: string) => onQtyTextChange ? onQtyTextChange(raw) : setLocalQtyText(raw);
  const parsedQty = parsePickerQuantity(qtyText);
  const qty = parsedQty === null ? null : Number(parsedQty);
  const initialPrice = existingPrice !== undefined ? existingPrice : basePrice;
  const [priceText, setPriceText] = useState(initialPrice == null ? "" : String(initialPrice));
  const price = priceText.trim() === "" ? null : Number(priceText.replace(/\s/g, "").replace(",", "."));
  const priceValid = price == null || (Number.isFinite(price) && price >= 0);
  const [discount, setDiscount] = useState(
    existingPrice != null && basePrice != null && basePrice > 0 ? Math.round((1 - existingPrice / basePrice) * 100 * 10) / 10 : 0,
  );

  const cost = st?.cost ?? null;
  const maxDiscount = cost != null && basePrice != null && basePrice > 0 ? Math.max(0, (1 - cost / (1 - MIN_MARGIN_FLOOR_PCT / 100) / basePrice) * 100) : null;
  const currentDiscount = priceValid && price != null && basePrice != null && basePrice > 0 ? (1 - price / basePrice) * 100 : 0;
  const overFloor = maxDiscount != null && currentDiscount > maxDiscount + 0.5;
  const m = priceValid && price != null ? marginOf({ ...(st ?? { price: 0, cost: null, free: 0, forecast: 0, warehouses: [] }), price }) : null;

  function applyDiscount(pct: number) {
    if (basePrice == null) return;
    setDiscount(pct);
    const cents = basePrice * (100 - pct);
    // HALF_UP до копеек; компенсация двоичной погрешности на границе вроде 1.005.
    setPriceText(String(Math.round(cents + Number.EPSILON * Math.abs(cents)) / 100));
  }

  return (
    <div className="fixed inset-0 z-[80]" onClick={(event) => event.stopPropagation()}>
      <div
        role="dialog"
        aria-modal
        aria-label={`Количество и цена: ${sku.title}`}
        onClick={(e) => e.stopPropagation()}
        className="absolute left-1/2 top-1/2 w-[388px] max-w-[94vw] -translate-x-1/2 -translate-y-1/2 rounded-xl border border-line-strong bg-surface p-3.5 shadow-pop"
      >
        <div className="text-[13.5px] font-extrabold text-ink">{sku.title}</div>
        <div className="mt-0.5 text-[11px] text-faint">
          арт. {sku.code}
          {m ? (
            <span className="ml-1.5 font-semibold text-money">GP {Math.round(m.pct)}%</span>
          ) : (
            <span className="ml-1.5 font-semibold">маржа —</span>
          )}
        </div>

        <div className="mt-2.5 flex items-center gap-2">
          <span className="w-[74px] shrink-0 text-[11.5px] text-muted">Количество</span>
          <input
            aria-label="Количество товара"
            aria-invalid={qty === null}
            value={qtyText}
            onChange={(e) => setQtyText(e.target.value)}
            inputMode="decimal"
            className="w-[88px] rounded-lg border border-line bg-surface px-2 py-1.5 text-right text-[13px] text-ink outline-none focus:border-accent"
          />
          <span className="text-[11.5px] text-muted">{sku.unit}</span>
        </div>

        {warehouseRows && warehouseRows.length > 0 ? (
          <table className="mt-2.5 w-full border-collapse text-[11.5px]">
            <thead>
              <tr>
                <th className="border-b border-line px-1.5 py-1 text-left text-[9.5px] font-bold uppercase text-faint">Склад</th>
                <th className="border-b border-line px-1.5 py-1 text-right text-[9.5px] font-bold uppercase text-faint">В резерве</th>
                <th className="border-b border-line px-1.5 py-1 text-right text-[9.5px] font-bold uppercase text-faint">Доступно</th>
                <th className="border-b border-line px-1.5 py-1 text-right text-[9.5px] font-bold uppercase text-faint">Подобрано</th>
              </tr>
            </thead>
            <tbody>
        {warehouseRows.map((r) => (
                <tr key={r.warehouse}>
                  <td className="border-b border-line px-1.5 py-1">{r.warehouse}</td>
                  <td className="border-b border-line px-1.5 py-1 text-right font-semibold text-amber-600">{r.reserved ?? "—"}</td>
                  <td className="border-b border-line px-1.5 py-1 text-right font-bold text-money">{r.free ?? "—"}</td>
                  <td className="border-b border-line px-1.5 py-1 text-right">
                    <button
                      type="button"
                      disabled={r.free == null || r.free <= 0}
                      onClick={() => { if (r.free != null && r.free > 0) setQtyText(quantityText(quantityCents(String(r.free)))); }}
                      className="rounded border border-line bg-surface px-1.5 font-bold text-accent-ink hover:bg-accent/10"
                    >
                      {r.free == null || qty == null ? "—" : Math.min(qty, r.free)} →
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : (
          <div className="mt-2.5 text-[11px] text-faint">нет данных по складам — услуга или остаток не пришёл из 1С</div>
        )}

        {!catalogMode && <div className="mt-2.5 flex flex-wrap items-center gap-2">
          <div className="flex items-center gap-1.5">
            <span className="text-[11px] text-muted">Цена</span>
            <input
              aria-label="Цена за единицу"
              value={priceText}
              onChange={(e) => {
                const text = e.target.value;
                const v = text.trim() === "" ? null : Number(text.replace(/\s/g, "").replace(",", "."));
                setPriceText(text);
                setDiscount(v != null && Number.isFinite(v) && basePrice != null && basePrice > 0 ? Math.round((1 - v / basePrice) * 100 * 10) / 10 : 0);
              }}
              className="w-[74px] rounded-lg border border-line bg-surface px-2 py-1.5 text-right text-[12.5px] text-ink outline-none focus:border-accent"
            />
            <span className="text-[11px] text-muted">Br</span>
          </div>
          <div className="flex items-center gap-1.5">
            <span className="text-[11px] text-muted">Скидка</span>
            <input
              aria-label="Скидка, %"
              disabled={basePrice == null || basePrice <= 0}
              value={discount}
              onChange={(e) => applyDiscount(parseFloat(e.target.value.replace(",", ".")) || 0)}
              className="w-[74px] rounded-lg border border-line bg-surface px-2 py-1.5 text-right text-[12.5px] text-ink outline-none focus:border-accent"
            />
            <span className="text-[11px] text-muted">%</span>
          </div>
          <span
            className={clsx(
              "ml-auto whitespace-nowrap rounded-md px-2 py-0.5 text-[11px] font-bold",
              maxDiscount == null
                ? "bg-sunken text-faint"
                : overFloor
                  ? "bg-red-50 text-danger dark:bg-red-500/10"
                  : "bg-money-soft text-money",
            )}
          >
            {maxDiscount == null ? "Макс. скидка — (нет себеса)" : `Макс. скидка ${Math.floor(maxDiscount)}%`}
          </span>
        </div>}
        {qty == null && <p role="alert" className="mt-1.5 text-[11px] text-danger">Введите положительное количество максимум с двумя знаками после запятой.</p>}

        {catalogMode ? <p className="mt-1.5 text-[11px] text-faint">Точная цена подтверждается в корзине по дате и валюте сделки.</p>
          : (price == null || unconfirmedPrice) && <p className="mt-1.5 text-[11px] text-faint">Цена не подтверждена</p>}
        {!priceValid && <p role="alert" className="mt-1.5 text-[11px] text-danger">Укажите цену не меньше нуля или оставьте поле пустым.</p>}

        {overFloor && (
          <p className="mt-1.5 text-[11px] text-danger">
            ⚠ Скидка ниже порога маржи {MIN_MARGIN_FLOOR_PCT}% — на согласование РОПу.
          </p>
        )}

        <div className="mt-3 flex justify-end gap-2">
          <button
            type="button"
            onClick={onCancel}
            className="rounded-lg border border-line bg-surface px-3.5 py-2 text-[12.5px] font-bold text-muted hover:bg-sunken"
          >
            Отмена
          </button>
          <button
            type="button"
            onClick={() => { if (qty != null) onOk(qty, price); }}
            disabled={!priceValid || qty == null}
            className="rounded-lg bg-accent px-3.5 py-2 text-[12.5px] font-bold text-white hover:bg-accent-ink disabled:opacity-60"
          >
            {existingQtyText == null ? "Добавить в подбор" : "Сохранить в подборе"}
          </button>
        </div>
      </div>
    </div>
  );
}
