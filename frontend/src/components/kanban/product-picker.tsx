"use client";

import { Plus, Receipt, RefreshCw, Search, ShoppingCart, X } from "lucide-react";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { fetchInstanceOrganization, type InstanceOrganization } from "@/lib/instance-organization";
import { Button } from "@/components/ui/button";
import {
  addDealItem,
  createPriceQuote,
  fetchSkuCatalog,
  fetchStock,
  issueDocument,
  saveInvoiceStepIfEmpty,
  type DealItemFull,
  type SkuOption,
  type StockRow,
} from "@/lib/api";
// Чистая доменная логика подбора (агрегация остатков/срок/маржа) живёт в src/lib/stock.ts
// с юнит-тестами (конвенция frontend/CLAUDE.md); здесь — только UI-обёртка.
import { aggregateStock, groupStockBySku, marginOf, srokOf, type SkuStock, type SkuWarehouseStock } from "@/lib/stock";
import { minskPresetAt } from "@/lib/board";
import { quantityCents, quantityText, type CatalogOriginFacts, type DealItemOriginSelectionInput } from "@/lib/catalog-origin-api";
import { fetchDealCatalogPriceContextV2, fetchDealCatalogPriceContext, type CatalogPriceAddCapture, type DealCatalogPriceContext } from "@/lib/catalog-price-api";
import { catalogRepeatSettledRows, copyCatalogRepeatContext, fetchCatalogRepeatContext,
  reconcileCombinedCatalogOriginReceipt, getCatalogDealItemReceipt, fetchDealItemsStrict,
  readCatalogV2Pending, reconcileCatalogV2Receipt, readCatalogRecords, readCurrencyAttempt, savedCallContextForCommand, copySavedCallItemContext, catalogItemMatchesReceipt,
  type CatalogV2DealIdentity, type CatalogV2Scope, type FrozenCatalogCombinedAddCommand, type HistoricalDealItemReceipt, type SavedCallItemContext, type CatalogRepeatContext, type CatalogRepeatEnvelope } from "@/lib/deal-item-catalog-api";
import { useCurrency } from "./currency-context";
import { fetchCallCreationContext, fetchCallCreatedDealIdentity, matchesCallCreatedDealIdentity, matchesCallCreationReceipt, type CallCreatedDealIdentity, type CallCreationContext, type FrozenCallCreation } from "@/lib/call-deal-creation-api";

/** Слайс 6 (A): текст авто-назначенного следующего шага после выставления счёта — тот же,
 *  что в drawer-preview/CardMenu/call-window.tsx. */
const INVOICE_NEXT_STEP = "Проверить оплату счёта";

/**
 * Подбор товара — общая логика/UI для окна звонка (call-window.tsx, встроенная колонка)
 * и модалки подбора из сокращённой сделки (deal-drawer-preview.tsx). Вынесено из
 * call-window.tsx, где раньше жило только там (см. память mockup-reuse-canonical-shell —
 * пикер по мотивам sales-deal-picker.html, упрощённый под уже рабочий стек без дерева категорий).
 */

export interface PickerRow {
  /** Stable identity for this basket line; duplicate SKU lines remain independent. */
  rowKey?: string;
  skuId: number;
  code: string;
  title: string;
  unit: string;
  qty: number;
  /** Owned editor text; qty is only a cache and must never bypass this validation. */
  qtyText?: string;
  picked: boolean;
  /** Цена клиенту, отредактированная вручную (попап «Ввод количества и цены» в
   *  CatalogPickerModal) — перебивает цену строки. undefined = без правки, null = цена не подтверждена. */
  priceOverride?: number | null;
  /** Согласованная цена повторяемой строки; null нельзя заменять текущей складской ценой. */
  unitPrice?: number | null;
  /** A catalog draft must use its checked catalog command, never the legacy NET writer. */
  catalogManaged?: boolean;
  /** Lineage of a drawer repeat; same-SKU source lines are independent. */
  repeatSourceItemId?: number;
  repeatContext?: CatalogRepeatContext;
}

export interface CatalogV2PickerBinding {
  scope: CatalogV2Scope;
  identity: CatalogV2DealIdentity;
  invalidate: () => void;
  isCurrent: () => boolean;
}

export interface CatalogPickerScope {
  dealId: number;
  organizationId: number;
  installationRevision: number;
}

export interface CatalogPickerConditions {
  asOf: string | null;
  currency: string | null;
}

export interface CatalogPickerExplicitChanges {
  qty?: string;
  asOf?: string;
  currency?: { before: string | null; selected: string | null; effective: string | null };
  allocations?: Record<string, string>;
  warehouse?: { id: number; name: string };
}

export interface CatalogPickerRowDraft {
  allocations: Record<string, string>;
  priceSnapshot?: CatalogPriceAddCapture;
  priorPriceSnapshot?: CatalogPriceAddCapture;
  originSnapshot?: CatalogOriginFacts;
  priorOriginSnapshot?: CatalogOriginFacts;
  originSelection?: DealItemOriginSelectionInput;
  priceConfirmed: boolean;
  originsConfirmed: boolean;
  originDraft?: CatalogPickerOriginDraft;
  /** Recorded only by explicit editor actions after this exact command existed. */
  explicitIntents?: Record<string, { scope: CatalogPickerScope; bodyJson: string; changes: CatalogPickerExplicitChanges }>;
}

export interface CatalogPickerOriginDraft {
  status: "idle" | "loading" | "ready" | "error";
  contextKey?: string;
  qtyAtLoad?: number;
  facts?: CatalogOriginFacts;
  allocations: Record<string, string>;
  manualEdited?: boolean;
  confirmed?: { contextKey: string; qty: string; input: DealItemOriginSelectionInput; scopeGeneration: number; qtyGeneration: number };
  legacyConfirmed?: boolean;
  error?: string;
}

export interface CatalogPickerCurrencyAttempt {
  status: "saving" | "saved" | "conflict" | "rejected" | "not-sent" | "unknown";
  currency: string | null;
  expectedEditToken: string;
  editToken?: string;
}

export interface CatalogPickerDraft {
  scope: CatalogPickerScope;
  conditions: CatalogPickerConditions;
  rows: Record<string, CatalogPickerRowDraft>;
  currencySave: { status: "idle" } | (CatalogPickerCurrencyAttempt & { scope: CatalogPickerScope });
  context?: DealCatalogPriceContext;
  warehouse?: NativeWarehouse | null;
  repeatRows?: Record<string, { sourceItemId: number; skuId: number; code: string; unit: string; settled?: boolean }>;
}

export interface CallPickerScope {
  callId: number;
  principal: string;
  organizationId: number;
  installationRevision: number;
  callToken: string;
}
export type CallPickerBinding =
  | { status: "loading" | "error"; callId: number; verification: number }
  | { status: "verified"; scope: CallPickerScope; verification: number; isCurrent: () => boolean };
export interface SavedCallCreationHandle {
  readonly scope: CallPickerScope;
  readonly token: object;
  readonly flight: object;
  readonly rows: readonly PickerRow[];
}
interface SavedCallCreation {
  token: object;
  flight: object | null;
  phase: "preparing" | "dispatched" | "unknown" | "created" | "not-sent" | "rejected";
  command?: FrozenCallCreation;
  result?: CallCreationContext;
  error?: string;
}
interface CallPickerDraft {
  scope: CallPickerScope;
  initialized: boolean;
  origins: Record<string, CatalogPickerOriginDraft>;
  warehouse: NativeWarehouse | null;
  creation?: SavedCallCreation;
  targetScope?: CatalogPickerScope;
  targetIdentity?: CallCreatedDealIdentity;
  invoice?: { token: object; flight: object | null; dealId: string; mode: "stock" | "on_order"; opened: boolean;
    phase: "preparing" | "not-opened" | "open" | "unconfirmed" | "issued"; result?: Awaited<ReturnType<typeof issueDocument>> };
}
export interface SavedCallInvoiceHandle {
  scope: CallPickerScope; token: object; flight: object; dealId: string; mode: "stock" | "on_order";
}
interface RetainedCallPickerDraft extends CallPickerDraft {
  rows: PickerRow[];
  query: string;
}

interface OwnedPickerState {
  owner: string | null;
  generation: number;
  rows: PickerRow[];
  query: string;
  catalogByOwner: Record<string, CatalogPickerDraft>;
  callSelection: string;
  callDraft: CallPickerDraft | null;
  callConflict: boolean;
  /** Inactive call slots only. Active rows remain solely in this owned state's rows. */
  retainedCalls: Record<string, RetainedCallPickerDraft>;
  retainedDeals?: Record<string, { rows: PickerRow[]; query: string }>;
}

function callScopeKey(scope: CallPickerScope): string {
  return JSON.stringify([scope.callId, scope.principal, scope.organizationId, scope.installationRevision, scope.callToken]);
}
function validCallScope(scope: CallPickerScope): boolean {
  return [scope.callId, scope.organizationId, scope.installationRevision].every(value => Number.isSafeInteger(value) && value > 0)
    && typeof scope.principal === "string" && /^app_user:[1-9][0-9]*$/.exec(scope.principal)?.[0] === scope.principal
    && typeof scope.callToken === "string" && /^[0-9a-f]{64}$/.exec(scope.callToken)?.[0] === scope.callToken;
}
function invalidateCallOrigins(origins: Record<string, CatalogPickerOriginDraft>): Record<string, CatalogPickerOriginDraft> {
  return Object.fromEntries(Object.entries(origins).map(([key, draft]) => [key, { ...draft,
    allocations: { ...draft.allocations }, confirmed: undefined, legacyConfirmed: false,
    contextKey: undefined, status: "idle" as const, error: undefined }]));
}
function switchPickerOwner(current: OwnedPickerState, owner: string | null, selection: string, binding?: CallPickerBinding): OwnedPickerState {
  const retainedCalls = { ...current.retainedCalls };
  if (current.callDraft) retainedCalls[callScopeKey(current.callDraft.scope)] = {
    ...current.callDraft, rows: current.rows, query: current.query, origins: invalidateCallOrigins(current.callDraft.origins),
  };
  let rows: PickerRow[] = [], query = "", callDraft: CallPickerDraft | null = null, callConflict = false;
  if (binding?.status === "verified" && validCallScope(binding.scope) && owner === `call:${binding.scope.callId}`) {
    const key = callScopeKey(binding.scope), stored = retainedCalls[key];
    callConflict = !stored && Object.values(retainedCalls).some(draft => draft.scope.callId === binding.scope.callId);
    if (!callConflict) {
      rows = stored?.rows ?? []; query = stored?.query ?? "";
      callDraft = { scope: { ...binding.scope }, initialized: stored?.initialized ?? false,
        origins: invalidateCallOrigins(stored?.origins ?? {}), warehouse: stored?.warehouse ?? null,
        creation: stored?.creation, targetScope: stored?.targetScope, targetIdentity: stored?.targetIdentity, invoice: stored?.invoice };
      delete retainedCalls[key];
    }
  }
  return { ...current, owner, generation: current.generation + 1, rows, query,
    catalogByOwner: Object.fromEntries(Object.entries(current.catalogByOwner).map(([key, draft]) => [key, invalidateCatalogDraft(draft)])),
    callSelection: selection, callDraft, callConflict, retainedCalls };
}

export interface ProductPickerCommitResult {
  ok: number;
  total: number;
  successfulRows: PickerRow[];
  blockedReason?: "catalog-managed" | "stale-owner" | "destination-mismatch" | "in-flight" | "invalid-quantity";
}

function sameCatalogScope(left: CatalogPickerScope, right: CatalogPickerScope): boolean {
  return left.dealId === right.dealId && left.organizationId === right.organizationId
    && left.installationRevision === right.installationRevision;
}

function invalidateCatalogRow(draft: CatalogPickerRowDraft): CatalogPickerRowDraft {
  return { ...draft, allocations: { ...draft.allocations },
    priorPriceSnapshot: draft.priceSnapshot ?? draft.priorPriceSnapshot,
    priorOriginSnapshot: draft.originSnapshot ?? draft.priorOriginSnapshot,
    priceSnapshot: undefined, originSnapshot: undefined, originSelection: undefined,
    priceConfirmed: false, originsConfirmed: false,
    originDraft: draft.originDraft ? { ...draft.originDraft, contextKey: undefined,
      confirmed: undefined, legacyConfirmed: false, status: "idle" } : undefined };
}

function invalidateCatalogDraft(draft: CatalogPickerDraft): CatalogPickerDraft {
  return { ...draft, rows: Object.fromEntries(Object.entries(draft.rows)
    .map(([key, row]) => [key, invalidateCatalogRow(row)])) };
}

let pickerRowSequence = 0;
function nextPickerRowKey(): string {
  try {
    const bytes = new Uint8Array(16);
    crypto.getRandomValues(bytes);
    return [...bytes].map(value => value.toString(16).padStart(2, "0")).join("");
  } catch {
    pickerRowSequence += 1;
    return `${Date.now().toString(36)}-${pickerRowSequence.toString(36)}`;
  }
}

export const PICKER_QUANTITY_ERROR = "Введите положительное количество максимум с двумя знаками после запятой.";

export function parsePickerQuantity(raw: string): string | null {
  const text = raw.trim().replace(",", ".");
  if (!/^\d+(?:\.\d{1,2})?$/.test(text)) return null;
  try { return quantityText(quantityCents(text)); } catch { return null; }
}

export function pickerQuantityRaw(row: PickerRow): string { return row.qtyText ?? String(row.qty); }
export function pickerQuantity(row: PickerRow): string | null { return parsePickerQuantity(pickerQuantityRaw(row)); }
export function pickerQuantityBlockReason(rows: readonly PickerRow[]): string | null {
  return rows.some(row => pickerQuantity(row) === null) ? PICKER_QUANTITY_ERROR : null;
}

function canonicalPickerQuantity(value: number): number | null {
  try { return Number(quantityText(quantityCents(String(value)))); }
  catch { return null; }
}

/** Validate the entire repeat before any basket mutation. Historical prices/lots are excluded. */
export function prepareCatalogRepeatRows(scope: CatalogPickerScope, items: readonly DealItemFull[], catalog: readonly SkuOption[], envelope?: CatalogRepeatEnvelope): PickerRow[] {
  if (![scope.dealId, scope.organizationId, scope.installationRevision]
    .every(id => Number.isInteger(id) && id > 0 && id <= 2_147_483_647)) throw new Error("Организация не подтверждена.");
  const seen = new Set<number>();
  return items.map((item, index) => {
    const label = `Не удалось проверить позиции прошлого заказа. Строка ${index + 1} (ID ${item.id}): `;
    const matches = catalog.filter(sku => sku.id === item.sku_id);
    const sku = matches[0];
    if (!Number.isInteger(item.id) || item.id <= 0 || item.id > 2_147_483_647 || seen.has(item.id))
      throw new Error(label + "неверный или повторяющийся ID позиции.");
    if (matches.length !== 1 || !sku.code || !sku.title || item.code !== sku.code)
      throw new Error(label + "SKU отсутствует или не совпадает с каталогом.");
    if (!sku.unit.trim() || item.unit !== sku.unit) throw new Error(label + "единица не подтверждена.");
    if (canonicalPickerQuantity(item.qty) !== item.qty) throw new Error(label + "количество не подтверждено.");
    seen.add(item.id);
    const sourceItem = envelope?.items.find(source => source.id === item.id);
    if (envelope && (!sourceItem || sourceItem.sku_id !== item.sku_id || sourceItem.code !== item.code || sourceItem.unit !== item.unit
      || quantityCents(sourceItem.qty) !== quantityCents(String(item.qty)))) throw new Error(label + "исходный снимок изменился.");
    const repeatContext = envelope ? copyCatalogRepeatContext({ version: 1, target: envelope.target, source: envelope.source,
      source_item: sourceItem }, scope.dealId, sku.id) : undefined;
    return { rowKey: `repeat:${scope.dealId}:${scope.organizationId}:${scope.installationRevision}:${item.id}`,
      repeatSourceItemId: item.id, skuId: sku.id, code: sku.code, title: sku.title, unit: sku.unit,
      qty: item.qty, picked: true, catalogManaged: true, ...(repeatContext ? { repeatContext } : {}) };
  });
}

export interface NativeWarehouse { id: number; name: string; title: string }
export interface NativeAvailabilityRow {
  sku_id: number; sku_code: string; warehouse: string;
  physical: string | null; reserved: string; free: string | null;
}
interface NativeAvailability {
  organization_id: number; source: "wms_physical";
  rows: NativeAvailabilityRow[];
  basis_by_warehouse: Record<string, { version: string | null; cutoff: number | null }>;
}
interface NativeCatalogResponse {
  organization: InstanceOrganization;
  warehouses: { items: NativeWarehouse[]; truncated: boolean };
  selected_warehouse: NativeWarehouse | null;
  availability: NativeAvailability | null;
}

/** Only the live catalog modal calls this hook. Legacy 1C stock stays separate. */
const nativeDecimal = (value: unknown) => typeof value === "string" && /^-?(?:0|[1-9]\d*)(?:\.\d+)?$/.test(value)
  && Number.isFinite(Number(value));

export function useNativeCatalogAvailability(skusForAvailability: SkuOption[], warehouseQuery: string) {
  const [state, setState] = useState<{
    status: "loading" | "ready" | "error" | "stale";
    loadedKey: string | null;
    organization: InstanceOrganization | null;
    warehouses: NativeCatalogResponse["warehouses"];
    selectedWarehouse: NativeWarehouse | null;
    availability: NativeAvailability | null;
  }>({ status: "loading", loadedKey: null, organization: null, warehouses: { items: [], truncated: false }, selectedWarehouse: null, availability: null });
  const [selectedWarehouse, selectWarehouse] = useState<NativeWarehouse | null>(null);
  const [retryKey, retry] = useState(0);
  const contextRef = useRef<string | null>(null);
  const mountedRef = useRef(true);
  const generationRef = useRef(0);
  const idsKey = JSON.stringify(skusForAvailability.map(sku => [sku.id, sku.code]));
  const warehouseKey = selectedWarehouse ? `${selectedWarehouse.id}:${selectedWarehouse.name}:${selectedWarehouse.title}` : "";
  const requestKey = JSON.stringify([idsKey, warehouseQuery, warehouseKey, retryKey]);
  const generationKeyRef = useRef(requestKey);
  useLayoutEffect(() => {
    if (generationKeyRef.current !== requestKey) {
      generationKeyRef.current = requestKey;
      generationRef.current += 1;
    }
  }, [requestKey]);

  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; generationRef.current += 1; };
  }, []);

  useEffect(() => {
    let alive = true;
    void (async () => {
      try {
        const organization = await fetchInstanceOrganization();
        if (!alive) return;
        const contextKey = `${organization.id}:${organization.revision ?? "fallback"}`;
        const chosen = contextRef.current !== null && contextRef.current !== contextKey ? null : selectedWarehouse;
        const skuPairs = JSON.parse(idsKey) as Array<[number, string]>;
        const ids = skuPairs.map(([id]) => id);
        const codeById = new Map(skuPairs);
        const chunks = chosen ? (ids.length ? Array.from({ length: Math.ceil(ids.length / 100) }, (_, index) => ids.slice(index * 100, (index + 1) * 100)) : [[]]) : [[]];
        const responses: NativeCatalogResponse[] = [];
        for (const chunk of chunks) {
          const response = await fetch("/api/sales/catalog-availability", {
            method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ expected_organization_id: organization.id,
              expected_organization_revision: organization.revision ?? null,
              sku_ids: chunk, warehouse: chosen, warehouse_query: warehouseQuery }),
          });
          if (response.status === 409) throw new Error("stale");
          if (!response.ok) throw new Error("unavailable");
          const body = await response.json() as NativeCatalogResponse;
          if (body.organization?.id !== organization.id || body.organization.name !== organization.name
            || body.organization.unp !== organization.unp
            || (body.organization.revision ?? null) !== (organization.revision ?? null)
            || !body.warehouses || !Array.isArray(body.warehouses.items)
            || typeof body.warehouses.truncated !== "boolean"
            || body.warehouses.items.some((item) => !Number.isSafeInteger(item.id) || item.id <= 0
              || typeof item.name !== "string" || !item.name || typeof item.title !== "string" || !item.title)
            || (chosen && (body.selected_warehouse?.id !== chosen.id || body.selected_warehouse.name !== chosen.name
              || body.selected_warehouse.title !== chosen.title || body.availability?.source !== "wms_physical"
              || body.availability.organization_id !== organization.id || !Array.isArray(body.availability.rows)
            || !body.availability.basis_by_warehouse || typeof body.availability.basis_by_warehouse !== "object"
            || Array.isArray(body.availability.basis_by_warehouse)))
            || (!chosen && (body.selected_warehouse !== null || body.availability !== null))) {
            throw new Error("invalid");
          }
          if (chosen) {
            const requested = new Map(chunk.map((id) => [id, codeById.get(id)]));
            const seen = new Set<number>();
            for (const row of body.availability!.rows) {
              if (!row || !Number.isSafeInteger(row.sku_id) || seen.has(row.sku_id)
                || !requested.has(row.sku_id) || typeof row.sku_code !== "string" || !row.sku_code
                || requested.get(row.sku_id) !== row.sku_code || row.warehouse !== chosen.name
                || (row.physical !== null && !nativeDecimal(row.physical))
                || !nativeDecimal(row.reserved) || (row.free !== null && !nativeDecimal(row.free))) {
                throw new Error("invalid");
              }
              seen.add(row.sku_id);
            }
            const keys = Object.keys(body.availability!.basis_by_warehouse);
            if (keys.some((key) => key !== chosen.name) || (body.availability!.rows.length > 0 && keys.length !== 1)) {
              throw new Error("invalid");
            }
            const basis = body.availability!.basis_by_warehouse[chosen.name];
            if (basis !== undefined && (!basis || typeof basis !== "object" || Array.isArray(basis)
              || !Object.hasOwn(basis, "version") || !Object.hasOwn(basis, "cutoff")
              || (basis.version !== null && (typeof basis.version !== "string" || !basis.version))
              || (basis.cutoff !== null && (!Number.isSafeInteger(basis.cutoff) || basis.cutoff <= 0)))) throw new Error("invalid");
          }
          responses.push(body);
        }
        if (!alive) return;
        contextRef.current = contextKey;
        const first = responses[0];
        const basisByWarehouse: NativeAvailability["basis_by_warehouse"] = {};
        for (const part of responses) {
          const basis = chosen && part.availability?.basis_by_warehouse[chosen.name];
          if (basis) {
            if (basisByWarehouse[chosen.name] && JSON.stringify(basisByWarehouse[chosen.name]) !== JSON.stringify(basis)) throw new Error("invalid");
            basisByWarehouse[chosen.name] = basis;
          }
        }
        setState({ status: "ready", loadedKey: requestKey, organization, warehouses: first.warehouses,
          selectedWarehouse: first.selected_warehouse,
          availability: first.availability ? { ...first.availability,
            rows: responses.flatMap((part) => part.availability?.rows ?? []),
            basis_by_warehouse: basisByWarehouse } : null });
        if (!chosen && selectedWarehouse) selectWarehouse(null);
      } catch (error) {
        if (!alive) return;
        const stale = error instanceof Error && error.message === "stale";
        if (stale) selectWarehouse(null);
        setState((before) => ({ ...before, loadedKey: requestKey, status: stale ? "stale" : "error",
          selectedWarehouse: stale ? null : before.selectedWarehouse,
          availability: null }));
      }
    })();
    return () => { alive = false; };
  }, [idsKey, requestKey, selectedWarehouse, warehouseQuery]);

  const verifiedWarehouse = state.status === "ready" && state.loadedKey === requestKey && selectedWarehouse
    && state.selectedWarehouse?.id === selectedWarehouse.id
    && state.selectedWarehouse.name === selectedWarehouse.name
    && state.selectedWarehouse.title === selectedWarehouse.title ? state.selectedWarehouse : null;
  const latestRef = useRef({ requestKey, verifiedWarehouse,
    status: state.status, loadedKey: state.loadedKey });
  useLayoutEffect(() => {
    latestRef.current = { requestKey, verifiedWarehouse, status: state.status, loadedKey: state.loadedKey };
  }, [requestKey, verifiedWarehouse, state.status, state.loadedKey]);
  function selectionIsCurrent(warehouse: NativeWarehouse) {
    const latest = latestRef.current;
    return mountedRef.current && latest.status === "ready" && latest.loadedKey === latest.requestKey
      && latest.verifiedWarehouse?.id === warehouse.id && latest.verifiedWarehouse.name === warehouse.name
      && latest.verifiedWarehouse.title === warehouse.title;
  }
  async function verifyCurrentContext() {
    if (!verifiedWarehouse || !state.organization) return false;
    const expectedGeneration = generationRef.current;
    const expectedKey = requestKey;
    const expectedOrganization = state.organization;
    try {
      const current = await fetchInstanceOrganization();
      if (!mountedRef.current || generationRef.current !== expectedGeneration
        || latestRef.current.requestKey !== expectedKey || !selectionIsCurrent(verifiedWarehouse)) return false;
      const same = current.id === expectedOrganization.id && (current.revision ?? null) === (expectedOrganization.revision ?? null);
      if (!same) { generationRef.current += 1; selectWarehouse(null); retry((value) => value + 1); }
      return same;
    } catch { return false; }
  }
  return { ...state, status: state.loadedKey === requestKey ? state.status : "loading" as const,
    selectedWarehouse: verifiedWarehouse,
    requestedWarehouse: selectedWarehouse,
    selectWarehouse: (warehouse: NativeWarehouse | null) => {
      generationRef.current += 1;
      selectWarehouse(warehouse ? { id: warehouse.id, name: warehouse.name, title: warehouse.title } : null);
    },
    selectionIsCurrent, verifyCurrentContext,
    retry: () => { generationRef.current += 1; retry((value) => value + 1); } };
}

const EMPTY_PICKER_SKUS: SkuOption[] = [];
const EMPTY_PICKER_STOCK_ROWS: StockRow[] = [];
const EMPTY_PICKER_STOCK: Record<string, SkuStock & { unitPrice?: number | null }> = {};
const EMPTY_PICKER_WAREHOUSES: Record<string, SkuWarehouseStock> = {};

/**
 * Стейт подбора: справочник+остатки (грузятся при `active`), строки корзины, поиск,
 * повтор прошлого заказа, добавление в сделку. `active` — грузить данные только когда
 * пикер реально открыт (окно звонка/модалка), а не всегда в фоне.
 */
export function useProductPicker(active: boolean, refetchKey?: string, callBinding?: CallPickerBinding, catalogV2?: CatalogV2PickerBinding) {
  const [load, setLoad] = useState({ active, refetchKey });
  if (load.active !== active || load.refetchKey !== refetchKey) setLoad({ active, refetchKey });
  const [loadedCatalog, setLoadedCatalog] = useState<{
    load: typeof load; skus: SkuOption[]; unitless: number; status: "ready" | "auth" | "forbidden" | "error";
  } | null>(null);
  const [loadedStock, setLoadedStock] = useState<{
    load: typeof load; rows: StockRow[]; stock: typeof EMPTY_PICKER_STOCK; warehouses: typeof EMPTY_PICKER_WAREHOUSES;
  } | null>(null);
  const catalog = loadedCatalog?.load === load ? loadedCatalog : null;
  const availability = loadedStock?.load === load ? loadedStock : null;
  const skus = catalog?.skus ?? EMPTY_PICKER_SKUS;
  const unitlessSkuCount = catalog?.unitless ?? 0;
  const catalogStatus = catalog?.status ?? "loading";
  const stockSnapshot = availability?.rows ?? EMPTY_PICKER_STOCK_ROWS;
  const stock = availability?.stock ?? EMPTY_PICKER_STOCK;
  const warehouseStock = availability?.warehouses ?? EMPTY_PICKER_WAREHOUSES;
  const owner = refetchKey ?? null;
  const ownerIndex = JSON.stringify([owner]);
  const callMode = Boolean(owner?.startsWith("call:"));
  const callSelection = callBinding ? JSON.stringify([callBinding.status, callBinding.verification,
    callBinding.status === "verified" ? callScopeKey(callBinding.scope) : callBinding.callId]) : "";
  const [owned, setOwned] = useState<OwnedPickerState>(() => ({
    owner, generation: 0, rows: [], query: "", catalogByOwner: {},
    callSelection: "", callDraft: null, callConflict: false, retainedCalls: {},
  }));
  // React retries this component before committing the new owner. No render of
  // B (or a lead) may expose A's rows while waiting for a reset effect.
  if (owned.owner !== owner || owned.callSelection !== callSelection) {
    if (catalogV2) {
      const retainedDeals = { ...owned.retainedDeals };
      if (owned.owner && owned.rows.length) retainedDeals[owned.owner] = { rows: owned.rows, query: owned.query };
      const restored = owner ? retainedDeals[owner] : undefined;
      if (owner) delete retainedDeals[owner];
      setOwned({ ...owned, owner, generation: owned.generation + 1, rows: restored?.rows ?? [], query: restored?.query ?? "",
        retainedDeals, catalogByOwner: Object.fromEntries(Object.entries(owned.catalogByOwner)
          .filter(([key]) => key === ownerIndex || Boolean(retainedDeals[JSON.parse(key)[0]]))
          .map(([key, value]) => [key, invalidateCatalogDraft(value)])) });
    } else setOwned(switchPickerOwner(owned, owner, callSelection, callBinding));
  }
  const selectedOwner = owned.owner === owner && owned.callSelection === callSelection;
  const readableCall = (!catalogV2 || catalogV2.isCurrent()) && (!callMode || (callBinding?.status === "verified" && callBinding.isCurrent()));
  const rows = selectedOwner && readableCall ? owned.rows : [];
  const query = selectedOwner && readableCall ? owned.query : "";
  const catalogDraft = selectedOwner && readableCall ? owned.catalogByOwner[ownerIndex] ?? null : null;
  const callDraft = selectedOwner && readableCall ? owned.callDraft : null;
  const callRetentionStatus = !callMode ? "none" : callBinding?.status !== "verified" ? callBinding?.status ?? "error"
    : !selectedOwner || !readableCall ? "loading" : owned.callConflict ? "scope-conflict"
      : !callDraft ? "error" : callDraft.initialized ? "verified" : "uninitialized";
  const ownedRef = useRef(owned);
  const ownedMutationVersion = useRef(0);
  const quantityEditVersion = useRef(0);
  const commitFlightRef = useRef<{ owner: string | null; generation: number } | null>(null);
  const repeatFlightRef = useRef<{ owner: string | null; generation: number; isCurrent: () => boolean } | null>(null);
  const settledCatalogSnapshots = useRef(new WeakSet<PickerRow>());
  useLayoutEffect(() => { ownedRef.current = owned; }, [owned]);

  function ownerIsCurrent() {
    return (!catalogV2 || catalogV2.isCurrent()) && ownedRef.current.owner === owner && ownedRef.current.generation === owned.generation
      && (!callMode || (ownedRef.current.callSelection === callSelection && ownedRef.current.callDraft !== null
        && callBinding?.status === "verified" && callBinding.isCurrent()));
  }
  function updateOwned(change: (current: OwnedPickerState) => OwnedPickerState) {
    const current = ownedRef.current;
    if (!ownerIsCurrent()) return;
    let next = change(current);
    if (next === current) return;
    if (next.callDraft && next.rows !== current.rows && !next.callDraft.initialized)
      next = { ...next, callDraft: { ...next.callDraft, initialized: true } };
    ownedMutationVersion.current += 1;
    // Event handlers and async continuations must see edits before React rerenders.
    ownedRef.current = next;
    setOwned(next);
  }
  function setRows(change: (current: PickerRow[]) => PickerRow[]) {
    updateOwned(current => ({ ...current, rows: change(current.rows) }));
  }
  function setQuery(value: string) {
    updateOwned(current => ({ ...current, query: value }));
  }
  function setCallOriginDrafts(change: (drafts: Record<string, CatalogPickerOriginDraft>) => Record<string, CatalogPickerOriginDraft>) {
    if (!callMode) return;
    updateOwned(current => current.callDraft ? { ...current, callDraft: { ...current.callDraft, initialized: true,
      origins: structuredClone(change(structuredClone(current.callDraft.origins))) } } : current);
  }
  function setCallWarehouse(warehouse: NativeWarehouse | null) {
    if (!callMode) return;
    const captured = warehouse ? { ...warehouse } : null;
    updateOwned(current => current.callDraft && JSON.stringify(current.callDraft.warehouse) !== JSON.stringify(captured)
      ? { ...current, callDraft: { ...current.callDraft, warehouse: captured, origins: invalidateCallOrigins(current.callDraft.origins) } } : current);
  }
  function invalidateCallConfirmations() {
    if (!callMode) return;
    updateOwned(current => current.callDraft ? { ...current,
      callDraft: { ...current.callDraft, origins: invalidateCallOrigins(current.callDraft.origins) } } : current);
  }
  function callSlot(scope: CallPickerScope, current = ownedRef.current) {
    const key = callScopeKey(scope);
    return current.callDraft && callScopeKey(current.callDraft.scope) === key
      ? current.callDraft : current.retainedCalls[key];
  }
  function hasSavedCallState(callId: number) {
    const current = ownedRef.current;
    return [{ slot: current.callDraft, rows: current.rows, query: current.query },
      ...Object.values(current.retainedCalls).map(slot => ({ slot, rows: slot.rows, query: slot.query }))]
      .some(({ slot, rows, query }) => slot?.scope.callId === callId
        && (rows.length > 0 || query !== "" || slot.initialized || Boolean(slot.creation)
          || slot.warehouse !== null || Object.keys(slot.origins).length > 0));
  }
  function changeCallSlot(scope: CallPickerScope, change: (slot: CallPickerDraft) => CallPickerDraft) {
    const current = ownedRef.current, key = callScopeKey(scope), slot = callSlot(scope, current);
    if (!slot) return false;
    const updated = change(slot);
    if (updated === slot) return false;
    const next = current.callDraft === slot ? { ...current, callDraft: updated }
      : { ...current, retainedCalls: { ...current.retainedCalls, [key]: { ...current.retainedCalls[key], ...updated } } };
    // Receipt evidence belongs to the original slot even when another call is active.
    ownedRef.current = next; setOwned(next);
    return true;
  }
  function beginSavedCallCreation(readOnly = false): { handle: SavedCallCreationHandle; command?: FrozenCallCreation } {
    if (!callMode || !ownerIsCurrent() || !ownedRef.current.callDraft) throw new Error("Контекст звонка не подтверждён.");
    const current = ownedRef.current, slot = current.callDraft!, old = slot.creation;
    if (!old?.command && !readOnly) {
      const error = pickerQuantityBlockReason(current.rows);
      if (error) throw new Error(error);
      if (!current.rows.some(row => row.picked)) throw new Error("Отметьте хотя бы одну позицию.");
    }
    if (old?.flight) throw new Error("Создание уже проверяется. Дождитесь результата.");
    if (old?.command && !["unknown", "created", "dispatched"].includes(old.phase))
      throw new Error("Свидетельство команды сохранено. Требуется отдельная сверка; новая отправка запрещена.");
    const creation: SavedCallCreation = old?.command ? { ...old, flight: {} }
      : { token: {}, flight: {}, phase: "preparing" };
    const handle = { scope: { ...slot.scope }, token: creation.token, flight: creation.flight!, rows: current.rows };
    changeCallSlot(slot.scope, value => ({ ...value, creation }));
    return { handle, command: creation.command };
  }
  function savedCallCreationCurrent(handle: SavedCallCreationHandle, requireRows = true) {
    const current = ownedRef.current, slot = current.callDraft;
    return ownerIsCurrent() && slot !== null && callScopeKey(slot.scope) === callScopeKey(handle.scope)
      && slot.creation?.token === handle.token && slot.creation.flight === handle.flight
      && (!requireRows || (current.rows === handle.rows && pickerQuantityBlockReason(current.rows) === null && current.rows.some(row => row.picked)));
  }
  function setSavedCallCreation(handle: SavedCallCreationHandle, patch: Partial<Pick<SavedCallCreation, "phase" | "command" | "error">>) {
    changeCallSlot(handle.scope, slot => {
      if (slot.creation?.token !== handle.token || slot.creation.flight !== handle.flight) return slot;
      if (patch.command && (slot.creation.command || patch.command.scope.callId !== handle.scope.callId
        || patch.command.scope.organizationId !== handle.scope.organizationId
        || patch.command.scope.installationRevision !== handle.scope.installationRevision
        || patch.command.expectedPrincipal !== handle.scope.principal)) throw new Error("Команда звонка изменилась.");
      return { ...slot, creation: { ...slot.creation, ...patch,
        phase: slot.creation.result ? "created" : patch.phase ?? slot.creation.phase } };
    });
  }
  function observeSavedCallCreation(context: CallCreationContext): CallPickerScope | null {
    const current = ownedRef.current, slots = [current.callDraft, ...Object.values(current.retainedCalls)];
    const slot = slots.find(value => value?.creation?.command && matchesCallCreationReceipt(context, value.creation.command));
    if (!slot) return null;
    changeCallSlot(slot.scope, value => ({ ...value,
      creation: { ...value.creation!, phase: "created", result: context,
        error: context.state === "created" ? undefined : "Связь звонка изменилась. Подбор сохранён; требуется сверка." } }));
    return context.state === "created" ? { ...slot.scope } : null;
  }
  function finishSavedCallCreation(handle: SavedCallCreationHandle) {
    changeCallSlot(handle.scope, slot => slot.creation?.token === handle.token && slot.creation.flight === handle.flight
      ? { ...slot, creation: { ...slot.creation, flight: null } } : slot);
  }
  function handoffSavedCallCreation(handle: SavedCallCreationHandle, result: CallCreationContext,
    context: DealCatalogPriceContext, items: readonly DealItemFull[], identity: CallCreatedDealIdentity) {
    if (!savedCallCreationCurrent(handle) || result.state !== "created") throw new Error("Подбор или связь звонка изменились. Позиции сохранены.");
    const current = ownedRef.current, slot = current.callDraft!, command = slot.creation?.command, receipt = result.receipt;
    if (!command || !receipt || !matchesCallCreationReceipt(result, command) || result.call.deal_id !== receipt.original_result.id)
      throw new Error("Создание сделки не подтверждено исходной командой.");
    if (!matchesCallCreatedDealIdentity(identity, receipt.original_result)) throw new Error("Клиент или владелец созданной сделки изменился. Подбор сохранён для сверки.");
    const scope = { dealId: receipt.original_result.id, organizationId: slot.scope.organizationId, installationRevision: slot.scope.installationRevision };
    if (context.deal_id !== scope.dealId || context.organization_id !== scope.organizationId || context.installation_revision !== scope.installationRevision)
      throw new Error("Доступ к созданной сделке не подтверждён.");
    const prior = current.catalogByOwner[ownerIndex];
    if (Object.entries(current.catalogByOwner).some(([key, draft]) => key !== ownerIndex && draft.scope.dealId === scope.dealId)
      || (prior && !sameCatalogScope(prior.scope, scope))) throw new Error("У созданной сделки уже есть другой подбор. Данные сохранены.");
    const records = readCatalogRecords(String(scope.dealId)), currency = readCurrencyAttempt(String(scope.dealId));
    if (!slot.targetScope && (prior || items.length || records.pending.length || records.settlements.length || currency))
      throw new Error("У созданной сделки есть позиции или сохранённые запросы. Требуется сверка.");
    if (slot.targetScope && !sameCatalogScope(slot.targetScope, scope)) throw new Error("Сделка подбора изменилась.");
    if (slot.targetScope) return scope.dealId; // Existing owned pending/conditions are handled by the modal, never overwritten.
    const origins = invalidateCallOrigins(slot.origins);
    const draft: CatalogPickerDraft = { scope, context, conditions: { asOf: context.as_of, currency: context.currency },
      warehouse: slot.warehouse, currencySave: { status: "idle" }, rows: Object.fromEntries(current.rows.map(row => {
        if (!row.rowKey) throw new Error("Строка подбора не идентифицирована.");
        const origin = origins[row.rowKey];
        return [row.rowKey, { allocations: { ...origin?.allocations }, originDraft: origin, priceConfirmed: false, originsConfirmed: false }];
      })) };
    const next = { ...current, rows: current.rows.map(row => ({ ...row, catalogManaged: true })),
      callDraft: { ...slot, origins, targetScope: scope, targetIdentity: { id: identity.id, crm_client_id: identity.crm_client_id,
        crm_contact_id: identity.crm_contact_id, counterparty_id: identity.counterparty_id, branch_id: identity.branch_id, owner_id: identity.owner_id } },
      catalogByOwner: { ...current.catalogByOwner, [ownerIndex]: draft } };
    ownedMutationVersion.current += 1; ownedRef.current = next; setOwned(next);
    return scope.dealId;
  }
  function currentCallTarget() {
    const slot = ownedRef.current.callDraft, context = slot?.creation?.result, command = slot?.creation?.command;
    return slot?.targetScope && context?.state === "created" && command && matchesCallCreationReceipt(context, command)
      && context.call.deal_id === slot.targetScope.dealId ? slot.targetScope : null;
  }
  function savedCallItemBinding(dealId: string): { kind: "ordinary" } | { kind: "blocked"; reason: string }
    | { kind: "saved-call"; scope: CallPickerScope; target: CatalogPickerScope } {
    if (!callMode) return { kind: "ordinary" };
    const slot = ownedRef.current.callDraft, target = currentCallTarget();
    if (!ownerIsCurrent() || !slot || !target || String(target.dealId) !== dealId || !slot.targetIdentity)
      return { kind: "blocked", reason: "Подтверждённая связь звонка со сделкой недоступна. Подбор сохранён." };
    return { kind: "saved-call", scope: { ...slot.scope }, target: { ...target } };
  }
  async function readSavedCallItemBinding(dealId: string, valid: () => boolean): Promise<SavedCallItemContext | null> {
    const binding = savedCallItemBinding(dealId);
    if (binding.kind === "ordinary") return null;
    if (binding.kind === "blocked") throw new Error(binding.reason);
    const slot = ownedRef.current.callDraft!, command = slot.creation!.command!, identity = slot.targetIdentity!;
    const generation = ownedRef.current.generation;
    const check = () => {
      if (!valid() || !ownerIsCurrent() || ownedRef.current.generation !== generation
        || ownedRef.current.callDraft?.creation?.command !== command || currentCallTarget()?.dealId !== Number(dealId))
        throw new Error("Контекст звонка изменился. Исходный подбор сохранён.");
    };
    check();
    const current = await fetchCallCreationContext({ callId: binding.scope.callId, organizationId: binding.scope.organizationId,
      installationRevision: binding.scope.installationRevision }); check();
    if (current.state !== "created" || !matchesCallCreationReceipt(current, command)
      || current.call.deal_id !== Number(dealId) || current.current_principal !== binding.scope.principal)
      throw new Error("Связь звонка изменилась. Проверьте документы исходной сделки.");
    const target = await fetchCallCreatedDealIdentity(Number(dealId)); check();
    if (Object.keys(identity).some(key => identity[key as keyof CallCreatedDealIdentity] !== target[key as keyof CallCreatedDealIdentity]))
      throw new Error("Клиент или владелец сделки изменился. Подбор сохранён для явной сверки.");
    return copySavedCallItemContext({ version: 1, call_id: binding.scope.callId, call_token: current.call_token,
      creation_request_key: current.receipt!.request_key, creation_request_hash: current.receipt!.request_hash,
      expected_principal: current.current_principal, target }, Number(dealId));
  }
  function savedCallCommandBelongs(itemCommand: FrozenCatalogCombinedAddCommand, dealId: string): boolean {
    try {
      const context = savedCallContextForCommand(itemCommand);
      const binding = savedCallItemBinding(dealId), slot = ownedRef.current.callDraft, command = slot?.creation?.command;
      const origin = itemCommand.proof.origin;
      return Boolean(context && binding.kind === "saved-call" && command && slot?.targetIdentity
        && context.call_id === binding.scope.callId && context.expected_principal === binding.scope.principal
        && Object.keys(slot.targetIdentity).every(key => context.target[key as keyof CallCreatedDealIdentity] === slot.targetIdentity![key as keyof CallCreatedDealIdentity])
        && origin.organization_id === binding.scope.organizationId && origin.installation_revision === binding.scope.installationRevision
        && origin.organization_id === binding.target.organizationId && origin.installation_revision === binding.target.installationRevision
        && context.target.id === Number(dealId) && context.creation_request_key === command.requestKey
        && context.creation_request_hash === command.requestHash);
    } catch { return false; }
  }
  function beginSavedCallInvoice(dealId: string, mode: "stock" | "on_order") {
    const binding = savedCallItemBinding(dealId);
    if (binding.kind !== "saved-call") throw new Error(binding.kind === "blocked" ? binding.reason : "Контекст звонка недоступен.");
    const prior = ownedRef.current.callDraft!.invoice;
    if (prior?.phase === "issued" && prior.result) return { result: prior.result };
    if (prior?.flight) throw new Error("Выпуск уже открыт. Дождитесь результата.");
    const token = {}, flight = {}, selectedMode = prior?.opened ? prior.mode : mode;
    changeCallSlot(binding.scope, slot => ({ ...slot, invoice: { token, flight, dealId, mode: selectedMode,
      opened: prior?.opened ?? false, phase: "preparing", result: prior?.result } }));
    return { handle: { scope: binding.scope, token, flight, dealId, mode: selectedMode } as SavedCallInvoiceHandle };
  }
  function savedCallInvoiceCurrent(handle: SavedCallInvoiceHandle) {
    const slot = ownedRef.current.callDraft;
    return ownerIsCurrent() && slot !== null && callScopeKey(slot.scope) === callScopeKey(handle.scope)
      && slot.invoice?.token === handle.token && slot.invoice.flight === handle.flight;
  }
  function recordSavedCallInvoiceResult(handle: SavedCallInvoiceHandle, result: Awaited<ReturnType<typeof issueDocument>>) {
    changeCallSlot(handle.scope, slot => slot.invoice?.token !== handle.token || slot.invoice.flight !== handle.flight ? slot
      : { ...slot, invoice: { ...slot.invoice, result: { ...result }, phase: result.ok ? "issued" : slot.invoice.opened ? "unconfirmed" : "not-opened" } });
  }
  function markSavedCallInvoiceOpened(handle: SavedCallInvoiceHandle) {
    if (!savedCallInvoiceCurrent(handle)) throw new Error("Контекст открытия счёта изменился.");
    changeCallSlot(handle.scope, slot => ({ ...slot, invoice: { ...slot.invoice!, opened: true, phase: "open" } }));
  }
  function finishSavedCallInvoice(handle: SavedCallInvoiceHandle) {
    changeCallSlot(handle.scope, slot => slot.invoice?.token !== handle.token || slot.invoice.flight !== handle.flight ? slot
      : { ...slot, invoice: { ...slot.invoice, flight: null, phase: ["open", "preparing"].includes(slot.invoice.phase)
        ? slot.invoice.opened ? "unconfirmed" : "not-opened" : slot.invoice.phase } });
  }
  async function verifySavedCallInvoice(handle: SavedCallInvoiceHandle, valid: () => boolean) {
    const check = () => {
      const reason = invoiceDraftBlockReason(handle.dealId);
      if (!valid() || !savedCallInvoiceCurrent(handle) || reason) throw new Error(reason ?? "Контекст счёта изменился.");
    };
    check();
    await readSavedCallItemBinding(handle.dealId, valid); check();
    const records = readCatalogRecords(handle.dealId);
    if (records.pending.length || !records.settlements.length) throw new Error("Позиции сделки не подтверждены исходными запросами.");
    const originals: HistoricalDealItemReceipt[] = [];
    const ids = new Set<number>();
    for (const record of records.settlements) {
      const context = record.command.kind === "combined_add" ? savedCallContextForCommand(record.command) : null;
      if (!context || record.command.kind !== "combined_add" || !savedCallCommandBelongs(record.command, handle.dealId)) throw new Error("В сделке есть запросы другого происхождения. Проверьте документы исходной сделки.");
      if (record.command.kind !== "combined_add") throw new Error("Позиция не подтверждена строгим запросом.");
      const receipt = await reconcileCombinedCatalogOriginReceipt(record.command); check();
      if (ids.has(receipt.original_result.id)) throw new Error("Принадлежность подтверждённых позиций неоднозначна.");
      ids.add(receipt.original_result.id); originals.push(receipt);
    }
    const items = await fetchDealItemsStrict(Number(handle.dealId)); check();
    if (items.length !== ids.size || new Set(items.map(item => item.id)).size !== ids.size
      || items.some(item => !ids.has(item.id) || !catalogItemMatchesReceipt(item, originals.find(receipt => receipt.original_result.id === item.id)!)))
      throw new Error("Состав или данные позиций изменились. Проверьте документы исходной сделки.");
    await readSavedCallItemBinding(handle.dealId, valid); check();
  }
  function scopeBelongsToOwner(scope: CatalogPickerScope) {
    return [scope.dealId, scope.organizationId, scope.installationRevision]
      .every(value => Number.isInteger(value) && value > 0 && value <= 2_147_483_647)
      && ((catalogV2 && sameCatalogScope(catalogV2.scope, scope)) || owner === String(scope.dealId) || owner === `deal:${scope.dealId}`
        || (callMode && ownerIsCurrent() && currentCallTarget() !== null
          && sameCatalogScope(currentCallTarget()!, scope)));
  }
  function catalogOwnerIsCurrent(dealId: string) {
    return ownerIsCurrent() && ((catalogV2 && String(catalogV2.scope.dealId) === dealId) || owner === dealId || owner === `deal:${dealId}`
      || (callMode && String(currentCallTarget()?.dealId) === dealId));
  }
  /** Read current owned state and durable evidence immediately before issuance. */
  function invoiceDraftBlockReason(dealId: string): string | null {
    if (!/^[1-9]\d*$/.test(dealId) || Number(dealId) > 2_147_483_647 || !catalogOwnerIsCurrent(dealId))
      return "Контекст подбора изменился. Сверьте позиции исходной сделки.";
    const current = ownedRef.current, draft = current.catalogByOwner[ownerIndex];
    const quantityBlock = pickerQuantityBlockReason(current.rows);
    if (quantityBlock) return quantityBlock;
    if (repeatFlightRef.current?.owner === owner && repeatFlightRef.current.generation === current.generation
      && repeatFlightRef.current.isCurrent())
      return "Повтор уже выполняется. Дождитесь результата.";
    if (commitFlightRef.current?.owner === owner && commitFlightRef.current.generation === current.generation)
      return "Перенос уже выполняется. Дождитесь результата.";
    if (current.rows.some(row => row.catalogManaged || row.repeatSourceItemId !== undefined
      || Boolean(row.rowKey && draft?.rows[row.rowKey]))
      || Object.values(draft?.repeatRows ?? {}).some(row => !row.settled))
      return "Цена и партии требуют подтверждения. Откройте подбор товара со склада.";
    if (draft && ["saving", "unknown"].includes(draft.currencySave.status))
      return "Исход изменения валюты неизвестен; нужна сверка.";
    try {
      if (readCurrencyAttempt(dealId) || readCatalogRecords(dealId).pending.length)
        return "Есть сохранённый запрос. Сначала выполните сверку в подборе.";
    } catch (error) { return error instanceof Error ? error.message : "Хранилище исходных запросов недоступно; нужна сверка."; }
    return null;
  }
  function captureCatalogRepeatGuard(dealId: string) {
    const version = ownedMutationVersion.current, snapshot = ownedRef.current;
    return () => catalogOwnerIsCurrent(dealId) && ownedMutationVersion.current === version && ownedRef.current === snapshot;
  }
  function importCatalogRepeat(scope: CatalogPickerScope, context: DealCatalogPriceContext,
    items: readonly DealItemFull[], catalog: readonly SkuOption[], settledRowKeys: readonly string[], isCurrent: () => boolean,
    envelope?: CatalogRepeatEnvelope) {
    const prepared = prepareCatalogRepeatRows(scope, items, catalog, envelope);
    if (!isCurrent() || !scopeBelongsToOwner(scope)) throw new Error("Организация или склад изменились.");
    if (context.deal_id !== scope.dealId || context.organization_id !== scope.organizationId
      || context.installation_revision !== scope.installationRevision || !context.currency || context.currency_active !== true)
      throw new Error("Цена не подтверждена");
    const current = ownedRef.current, previous = current.catalogByOwner[ownerIndex];
    if (previous && (!sameCatalogScope(previous.scope, scope)
      || ["saving", "unknown"].includes(previous.currencySave.status)
      || (previous.conditions.asOf !== null && previous.conditions.asOf !== context.as_of)
      || (previous.conditions.currency !== null && previous.conditions.currency !== context.currency)
      || (previous.context && (previous.context.edit_token !== context.edit_token
        || previous.context.organization_default_revision !== context.organization_default_revision))))
      throw new Error("Условия цены изменились. Проверьте текущий подбор.");
    const repeatRows = { ...previous?.repeatRows }, acknowledged = new Set(settledRowKeys), added: PickerRow[] = [];
    for (const row of prepared) {
      const key = row.rowKey!, known = repeatRows[key], existing = current.rows.find(candidate => candidate.rowKey === key);
      if ((known && (known.sourceItemId !== row.repeatSourceItemId || known.skuId !== row.skuId || known.code !== row.code || known.unit !== row.unit))
        || (existing && (existing.skuId !== row.skuId || existing.code !== row.code || existing.unit !== row.unit
          || JSON.stringify(existing.repeatContext) !== JSON.stringify(row.repeatContext))))
        throw new Error("Не удалось проверить позиции прошлого заказа.");
      if (known?.settled && !acknowledged.has(key))
        throw new Error("Подтверждение сохранено. Требуется серверная сверка исходной строки.");
      if (!existing && !acknowledged.has(key)) added.push(row);
      repeatRows[key] = { sourceItemId: row.repeatSourceItemId!, skuId: row.skuId, code: row.code, unit: row.unit,
        settled: acknowledged.has(key) };
    }
    const draft: CatalogPickerDraft = { ...previous, scope: { ...scope },
      conditions: { asOf: context.as_of, currency: context.currency }, context: structuredClone(context),
      rows: { ...previous?.rows }, currencySave: previous?.currencySave ?? { status: "idle" }, repeatRows };
    const next = { ...current, rows: [...current.rows, ...added],
      catalogByOwner: { ...current.catalogByOwner, [ownerIndex]: draft } };
    // Reserve this exact import synchronously, before another click can observe it.
    ownedMutationVersion.current += 1;
    ownedRef.current = next;
    setOwned(next);
    return added.length;
  }
  function catalogRowIsCurrent(dealId: string, row: PickerRow) {
    return catalogOwnerIsCurrent(dealId) && ownedRef.current.rows.includes(row)
      && !settledCatalogSnapshots.current.has(row);
  }
  /** Caller has durably recorded receipt + strict readback before invoking settlement. */
  function settleCatalogSnapshot(dealId: string, row: PickerRow) {
    if (!catalogRowIsCurrent(dealId, row) || pickerQuantity(row) === null) return false;
    settledCatalogSnapshots.current.add(row);
    updateOwned(current => {
      const draft = current.catalogByOwner[ownerIndex], repeat = row.rowKey && draft?.repeatRows?.[row.rowKey];
      return { ...current, rows: current.rows.filter(candidate => candidate !== row),
        catalogByOwner: repeat && row.rowKey ? { ...current.catalogByOwner, [ownerIndex]: { ...draft,
          repeatRows: { ...draft.repeatRows, [row.rowKey]: { ...repeat, settled: true } } } } : current.catalogByOwner };
    });
    return true;
  }
  function markCatalogRows(dealId: string) {
    if (!catalogOwnerIsCurrent(dealId)) return;
    updateOwned(current => ({ ...current,
      rows: current.rows.map(row => row.catalogManaged ? row : { ...row, catalogManaged: true }) }));
  }
  function addCatalogSkuWithQty(dealId: string, sku: SkuOption, qty: number) {
    if (!catalogOwnerIsCurrent(dealId)) return;
    const exactQty = canonicalPickerQuantity(qty);
    if (exactQty === null) return;
    const row: PickerRow = { rowKey: nextPickerRowKey(), skuId: sku.id, code: sku.code,
      title: sku.title, unit: sku.unit, qty: exactQty, picked: true, catalogManaged: true };
    setRows(current => [...current, row]);
  }
  /** Parent-hook lifetime ownership: modal unmount never discards conditions or an unknown CAS. */
  function bindCatalogDraft(scope: CatalogPickerScope) {
    if (!scopeBelongsToOwner(scope)) return;
    const capturedScope = { ...scope };
    updateOwned(current => {
      const previous = current.catalogByOwner[ownerIndex];
      const draft: CatalogPickerDraft = previous
        ? { ...invalidateCatalogDraft(previous), scope: capturedScope,
          context: sameCatalogScope(previous.scope, capturedScope) ? previous.context : undefined,
          warehouse: sameCatalogScope(previous.scope, capturedScope) ? previous.warehouse : null }
        : { scope: capturedScope, conditions: { asOf: null, currency: null }, rows: {}, currencySave: { status: "idle" } };
      return { ...current, catalogByOwner: { ...current.catalogByOwner, [ownerIndex]: draft } };
    });
  }
  function setCatalogContext(scope: CatalogPickerScope, context: DealCatalogPriceContext) {
    const captured = structuredClone(context);
    if (captured.deal_id !== scope.dealId || captured.organization_id !== scope.organizationId
      || captured.installation_revision !== scope.installationRevision) return;
    const capturedScope = { ...scope };
    updateOwned(current => {
      const draft = current.catalogByOwner[ownerIndex];
      if (!draft || !sameCatalogScope(draft.scope, capturedScope)) return current;
      return { ...current, catalogByOwner: { ...current.catalogByOwner, [ownerIndex]: {
        ...invalidateCatalogDraft(draft), context: captured,
        conditions: { asOf: draft.conditions.asOf ?? captured.as_of, currency: captured.currency },
      } } };
    });
  }
  function setCatalogWarehouse(scope: CatalogPickerScope, warehouse: NativeWarehouse | null) {
    const capturedScope = { ...scope }, captured = warehouse ? { id: warehouse.id, name: warehouse.name, title: warehouse.title } : null;
    updateOwned(current => {
      const draft = current.catalogByOwner[ownerIndex];
      if (!draft || !sameCatalogScope(draft.scope, capturedScope)) return current;
      if (JSON.stringify(draft.warehouse ?? null) === JSON.stringify(captured)) return current;
      return { ...current, catalogByOwner: { ...current.catalogByOwner,
        [ownerIndex]: { ...invalidateCatalogDraft(draft), warehouse: captured } } };
    });
  }
  function setCatalogOriginDrafts(scope: CatalogPickerScope,
    change: (drafts: Record<string, CatalogPickerOriginDraft>) => Record<string, CatalogPickerOriginDraft>) {
    const capturedScope = { ...scope };
    updateOwned(current => {
      const draft = current.catalogByOwner[ownerIndex];
      if (!draft || !sameCatalogScope(draft.scope, capturedScope)) return current;
      const previous = Object.fromEntries(Object.entries(draft.rows)
        .flatMap(([key, row]) => row.originDraft ? [[key, row.originDraft]] : []));
      const next = change(previous);
      const nextRows = { ...draft.rows };
      for (const row of current.rows) {
        if (!row.rowKey || !next[row.rowKey]) continue;
        const origin = structuredClone(next[row.rowKey]);
        nextRows[row.rowKey] = { ...nextRows[row.rowKey], priceConfirmed: nextRows[row.rowKey]?.priceConfirmed ?? false,
          allocations: { ...origin.allocations }, originDraft: origin, originSnapshot: origin.contextKey ? origin.facts : undefined,
          originSelection: origin.confirmed?.input, originsConfirmed: Boolean(origin.confirmed) };
      }
      return { ...current, catalogByOwner: { ...current.catalogByOwner, [ownerIndex]: { ...draft, rows: nextRows } } };
    });
  }
  function setCatalogConditions(scope: CatalogPickerScope, conditions: CatalogPickerConditions) {
    const capturedScope = { ...scope };
    const captured = { ...conditions };
    updateOwned(current => {
      const draft = current.catalogByOwner[ownerIndex];
      if (!draft || !sameCatalogScope(draft.scope, capturedScope)) return current;
      return { ...current, catalogByOwner: { ...current.catalogByOwner,
        [ownerIndex]: { ...invalidateCatalogDraft(draft), conditions: captured } } };
    });
  }
  function setCatalogRowDraft(scope: CatalogPickerScope, row: PickerRow, patch: Partial<CatalogPickerRowDraft>) {
    const capturedScope = { ...scope };
    const captured = structuredClone(patch);
    updateOwned(current => {
      const draft = current.catalogByOwner[ownerIndex];
      if (!draft || !sameCatalogScope(draft.scope, capturedScope) || !row.rowKey || !current.rows.includes(row)) return current;
      const previous = draft.rows[row.rowKey] ?? { allocations: {}, priceConfirmed: false, originsConfirmed: false };
      const next = { ...previous, ...captured, allocations: { ...(captured.allocations ?? previous.allocations) } };
      return { ...current, rows: current.rows.map(value => value === row && !value.catalogManaged ? { ...value, catalogManaged: true } : value),
        catalogByOwner: { ...current.catalogByOwner,
          [ownerIndex]: { ...draft, rows: { ...draft.rows, [row.rowKey]: next } } } };
    });
  }
  function setCatalogCurrencySave(scope: CatalogPickerScope, attempt: CatalogPickerCurrencyAttempt, attemptScope = scope) {
    if (attemptScope.dealId !== scope.dealId) return;
    const capturedScope = { ...scope };
    const captured = { ...attempt, scope: { ...attemptScope } };
    updateOwned(current => {
      const draft = current.catalogByOwner[ownerIndex];
      if (!draft || !sameCatalogScope(draft.scope, capturedScope)) return current;
      return { ...current, catalogByOwner: { ...current.catalogByOwner,
        [ownerIndex]: { ...draft, currencySave: captured } } };
    });
  }

  function recordCatalogExplicitIntent(scope: CatalogPickerScope, row: PickerRow, requestKey: string,
    bodyJson: string, changes: CatalogPickerExplicitChanges) {
    const capturedScope = { ...scope }, capturedChanges = structuredClone(changes);
    updateOwned(current => {
      const draft = current.catalogByOwner[ownerIndex];
      if (!draft || !sameCatalogScope(draft.scope, capturedScope) || !row.rowKey || !current.rows.includes(row)) return current;
      const previous = draft.rows[row.rowKey] ?? { allocations: {}, priceConfirmed: false, originsConfirmed: false };
      const priorIntent = previous.explicitIntents?.[requestKey];
      const priorChanges: CatalogPickerExplicitChanges = priorIntent?.bodyJson === bodyJson && sameCatalogScope(priorIntent.scope, capturedScope) ? priorIntent.changes : {};
      const mergedChanges = { ...priorChanges, ...capturedChanges };
      // Preserve the selector's first value so returning to it revokes currency intent.
      if (capturedChanges.currency && priorChanges.currency)
        mergedChanges.currency = { ...capturedChanges.currency, before: priorChanges.currency.before };
      const next = { ...previous, explicitIntents: { ...previous.explicitIntents,
        [requestKey]: { scope: capturedScope, bodyJson, changes: mergedChanges } } };
      return { ...current, catalogByOwner: { ...current.catalogByOwner,
        [ownerIndex]: { ...draft, rows: { ...draft.rows, [row.rowKey]: next } } } };
    });
  }

  // refetchKey (id открытой сделки/лида) в deps: остатки/цены перезагружаются и при прямой
  // смене контекста звонка (сделка→сделка без промежуточного закрытия), а не только по active.
  useEffect(() => {
    if (!load.active) return;
    let alive = true;
    void (async () => {
      try {
        const catalog = await fetchSkuCatalog();
        if (alive) setLoadedCatalog({ load, skus: catalog.items, unitless: catalog.unitlessCount, status: "ready" });
      } catch (error) {
        if (alive) {
          const code = error && typeof error === "object" && "code" in error ? error.code : null;
          const status = error instanceof Error && error.name === "SkuCatalogError"
            ? code === "auth" ? "auth" : code === "forbidden" ? "forbidden" : "error"
            : "error";
          setLoadedCatalog({ load, skus: EMPTY_PICKER_SKUS, unitless: 0, status });
        }
      }
    })();
    void fetchStock().then((response) => {
      if (alive) {
        const stockRows = Array.isArray(response) ? response : [];
        const aggregated = aggregateStock(stockRows);
        const stock = Object.fromEntries(Object.entries(aggregated).map(([code, item]) => [code, {
          ...item,
          // aggregateStock использует 0 для итогов, даже если raw-цена отсутствовала.
          unitPrice: stockRows.some((r) => r.sku_code === code && typeof r.price === "number"
            && Number.isFinite(r.price) && r.price >= 0 && r.price === item.price) ? item.price : null,
        }]));
        setLoadedStock({ load, rows: stockRows, stock, warehouses: groupStockBySku(stockRows) });
      }
    });
    return () => {
      alive = false;
    };
  }, [load]);

  const inOrder = new Set(rows.map((r) => r.skuId));
  const candidates = skus
    .filter((s) => !inOrder.has(s.id))
    .filter((s) =>
      query.trim()
        ? `${s.title} ${s.code}`.toLowerCase().includes(query.trim().toLowerCase())
        : true,
    )
    .slice(0, 6);

  function addSku(s: SkuOption) {
    const row: PickerRow = { rowKey: nextPickerRowKey(), skuId: s.id, code: s.code,
      title: s.title, unit: s.unit, qty: 1, picked: true };
    setRows((r) => [...r, row]);
    setQuery("");
  }
  /** Добавляет отдельную строку: у повторов одного SKU могут различаться цена и источник. */
  function addSkuWithQty(s: SkuOption, qty: number, priceOverride?: number | null) {
    const exactQty = canonicalPickerQuantity(qty);
    if (exactQty == null) return;
    const row: PickerRow = { rowKey: nextPickerRowKey(), skuId: s.id, code: s.code,
      title: s.title, unit: s.unit, qty: exactQty, picked: true, priceOverride };
    setRows((r) => [...r, row]);
  }
  function setRowQtyText(row: PickerRow, raw: string, priceOverride?: number | null) {
    if (!ownerIsCurrent() || !ownedRef.current.rows.includes(row)) return;
    if (raw !== pickerQuantityRaw(row)) quantityEditVersion.current += 1;
    const nextQty = parsePickerQuantity(raw), changed = nextQty !== pickerQuantity(row)
      || (nextQty === null && raw !== pickerQuantityRaw(row));
    // Read immutable commands before recording manual intent. Storage failures keep
    // the raw edit, but cannot supply proof for a new command.
    const draftAtEdit = ownedRef.current.catalogByOwner[ownerIndex];
    let entries: ReturnType<typeof readCatalogRecords>["pending"] = [];
    if (changed && draftAtEdit) {
      try { const records = readCatalogRecords(String(draftAtEdit.scope.dealId)); entries = [...records.pending, ...records.settlements]; }
      catch { /* No proof. The storage gate still blocks writes. */ }
    }
    updateOwned(current => {
      if (!current.rows.includes(row)) return current;
      const draft = current.catalogByOwner[ownerIndex];
      const rowDraft = row.rowKey && draft ? draft.rows[row.rowKey]
        ?? { allocations: {}, priceConfirmed: false, originsConfirmed: false } : undefined;
      let nextDraft = rowDraft;
      if (rowDraft && changed) {
        const explicitIntents = structuredClone(rowDraft.explicitIntents ?? {});
        // An incomplete edit or undo must not retain earlier quantity proof.
        for (const intent of Object.values(explicitIntents)) delete intent.changes.qty;
        if (nextQty && draft && row.rowKey) for (const entry of entries) {
          const command = entry.command, origin = command.kind === "combined_add" ? command.proof.origin : command.proof;
          if (entry.rowKey !== row.rowKey || command.dealId !== draft.scope.dealId
            || origin.organization_id !== draft.scope.organizationId || origin.installation_revision !== draft.scope.installationRevision
            || origin.sku_id !== row.skuId || origin.sku_code !== row.code) continue;
          const prior = explicitIntents[command.requestKey];
          explicitIntents[command.requestKey] = { scope: { ...draft.scope }, bodyJson: command.bodyJson,
            changes: { ...(prior?.bodyJson === command.bodyJson ? prior.changes : {}), qty: nextQty } };
        }
        nextDraft = { ...invalidateCatalogRow(rowDraft), explicitIntents };
      }
      return { ...current,
        rows: current.rows.map(value => value === row ? { ...value, qtyText: raw,
          ...(nextQty ? { qty: Number(nextQty) } : {}),
          ...(priceOverride !== undefined ? { priceOverride } : {}) } : value),
        callDraft: current.callDraft && changed ? { ...current.callDraft, origins: invalidateCallOrigins(current.callDraft.origins) } : current.callDraft,
        catalogByOwner: draft && row.rowKey && nextDraft ? { ...current.catalogByOwner,
          [ownerIndex]: { ...draft, rows: { ...draft.rows, [row.rowKey]: nextDraft } } }
          : current.catalogByOwner };
    });
  }
  function setRowQty(row: PickerRow, qty: number, priceOverride?: number | null) {
    setRowQtyText(row, String(qty), priceOverride);
  }
  function captureOwnerGuard() {
    return () => ownerIsCurrent();
  }
  function quantityWriteBlockReason(checkSnapshot = true): string | null {
    if (!ownerIsCurrent()) return "Контекст подбора изменился. Сверьте позиции исходной сделки.";
    const invalid = pickerQuantityBlockReason(ownedRef.current.rows);
    if (invalid) return invalid;
    return !checkSnapshot || ownedRef.current.rows === rows ? null : "Подбор изменился. Проверьте количество и повторите действие.";
  }
  function captureQuantityEditGuard() {
    const version = quantityEditVersion.current;
    return () => ownerIsCurrent() && quantityEditVersion.current === version;
  }
  function captureQuantityGuard() {
    const version = ownedMutationVersion.current, snapshot = ownedRef.current;
    return () => ownerIsCurrent() && ownedMutationVersion.current === version && ownedRef.current === snapshot
      && pickerQuantityBlockReason(ownedRef.current.rows) === null;
  }
  /** Ручная правка цены строки (попап «Ввод количества и цены»). undefined — вернуть цену со склада. */
  function setRowPrice(skuId: number, price: number | null | undefined) {
    setRows((r) => r.map((x) => (x.skuId === skuId ? { ...x, priceOverride: price } : x)));
  }
  function toggleRow(row: PickerRow) {
    setRows((r) => r.map((x) => (x === row ? { ...x, picked: !x.picked } : x)));
  }
  function removeRow(row: PickerRow) {
    setRows((r) => r.filter((x) => x !== row));
  }
  /** Убирает только успешно отправленные снимки строк, включая отдельные строки одного SKU. */
  function removeCommittedRows(committedRows: PickerRow[]) {
    setRows((r) => r.filter((x) => !committedRows.includes(x)));
  }
  function reset() {
    if (catalogV2) return; // Scoped baskets survive navigation and close.
    if (callMode) return; // A context lifecycle reset is never an explicit discard of a saved-call draft.
    if (!ownerIsCurrent()) return;
    updateOwned(current => ({ ...current, generation: current.generation + 1, rows: [], query: "",
      catalogByOwner: Object.fromEntries(Object.entries(current.catalogByOwner)
        .map(([key, draft]) => [key, invalidateCatalogDraft(draft)])) }));
  }

  /** Both repeat buttons stage only server-bound catalog rows; no legacy fallback. */
  async function repeatLastOrder(dealId: string, externalCurrent: () => boolean = () => true): Promise<number> {
    if (!/^[1-9]\d*$/.test(dealId) || Number(dealId) > 2_147_483_647 || !catalogOwnerIsCurrent(dealId))
      throw new Error("Контекст повтора заказа изменился.");
    if (repeatFlightRef.current?.owner === owner && repeatFlightRef.current.generation === owned.generation
      && repeatFlightRef.current.isCurrent())
      throw new Error("Повтор уже выполняется. Дождитесь результата.");
    const captured = captureCatalogRepeatGuard(dealId);
    const flight = { owner, generation: owned.generation, isCurrent: () => captured() && externalCurrent() };
    repeatFlightRef.current = flight;
    const valid = () => repeatFlightRef.current === flight && flight.isCurrent();
    const check = () => { if (!valid()) throw new Error("Контекст повтора заказа изменился."); };
    try {
      const organization = await fetchInstanceOrganization(); check();
      if (!organization.revision) throw new Error("Организация не подтверждена.");
      const scope = { dealId: Number(dealId), organizationId: organization.id, installationRevision: organization.revision };
      const envelope = await fetchCatalogRepeatContext(scope); check();
      if (envelope.empty) throw new Error("Прошлых заказов нет");
      const catalog = await fetchSkuCatalog(); check();
      const items: DealItemFull[] = envelope.items.map(source => {
        const qty = Number(source.qty);
        if (!Number.isFinite(qty) || quantityCents(String(qty)) !== quantityCents(source.qty))
          throw new Error(`Строка ${source.id}: количество не подтверждено.`);
        return { id: source.id, sku_id: source.sku_id, code: source.code, unit: source.unit, qty,
          title: catalog.items.find(sku => sku.id === source.sku_id)?.title ?? "", unit_price: null, last_price: null, min_price: null };
      });
      const prepared = prepareCatalogRepeatRows(scope, items, catalog.items, envelope);
      const context = await (catalogV2 ? fetchDealCatalogPriceContextV2 : fetchDealCatalogPriceContext)({ dealId: scope.dealId, organizationId: scope.organizationId,
        expectedInstallationRevision: scope.installationRevision }); check();
      if (catalogV2 && (!("current_principal" in context) || !("deal_identity" in context) || context.current_principal !== catalogV2.scope.principal
        || JSON.stringify(context.deal_identity) !== JSON.stringify(catalogV2.identity))) {
        catalogV2.invalidate(); throw new Error("Пользователь или контекст изменился.");
      }
      const currentOrganization = await fetchInstanceOrganization(); check();
      if (currentOrganization.id !== scope.organizationId || currentOrganization.revision !== scope.installationRevision)
        throw new Error("Организация или склад изменились.");
      const settled: string[] = [];
      if (catalogV2) {
        const records = readCatalogV2Pending(catalogV2.scope);
        if (records.some(entry => entry.phase !== "settled")) throw new Error("Сначала сверьте сохранённые запросы.");
        for (const row of prepared) {
          const entry = records.find(value => value.rowKey === row.rowKey);
          if (!entry) continue;
          if (JSON.stringify(entry.identity) !== JSON.stringify(catalogV2.identity)
            || JSON.stringify(JSON.parse(entry.command.bodyJson).repeat_context) !== JSON.stringify(row.repeatContext))
            throw new Error("Исходная строка изменилась.");
          const receipt = await reconcileCatalogV2Receipt(entry.command, valid); check();
          const currentItems = await fetchDealItemsStrict(scope.dealId); check();
          const item = currentItems.find(value => value.id === receipt.original_result.id);
          if (!item || !catalogItemMatchesReceipt(item, receipt)) throw new Error("Позиция изменилась после переноса.");
          settled.push(row.rowKey!);
        }
      } else settled.push(...await catalogRepeatSettledRows(scope, prepared, valid,
        { reconcileCombinedCatalogOriginReceipt, getCatalogDealItemReceipt, fetchDealItemsStrict }));
      check();
      const currentEnvelope = await fetchCatalogRepeatContext(scope); check();
      if (JSON.stringify(currentEnvelope) !== JSON.stringify(envelope)) throw new Error("Состав прошлого заказа изменился. Повторите чтение.");
      return importCatalogRepeat(scope, context, items, catalog.items, settled, valid, envelope);
    } finally { if (repeatFlightRef.current === flight) repeatFlightRef.current = null; }
  }

  const isCatalogManaged = (row: PickerRow) => Boolean(callMode || row.catalogManaged
    || (row.rowKey && catalogDraft?.rows[row.rowKey]));
  // Catalog snapshots carry GROSS and must never enter the legacy NET display/calculation.
  const agreedPriceOf = (r: PickerRow, allowLegacyStock = true) => isCatalogManaged(r) ? null : r.priceOverride !== undefined
    ? r.priceOverride : r.unitPrice !== undefined ? r.unitPrice : allowLegacyStock ? stock[r.code]?.unitPrice ?? null : null;
  const priceOf = (r: PickerRow) => agreedPriceOf(r) ?? 0;

  const pickedRows = rows.filter((r) => r.picked);
  const hasCatalogManagedRows = (callMode && rows.length > 0) || pickedRows.some(isCatalogManaged) || pickerQuantityBlockReason(rows) !== null;
  const orderTotal = hasCatalogManagedRows ? null : pickedRows.reduce((sum, r) => sum + priceOf(r) * r.qty, 0);
  // Себес/маржа — ТОЛЬКО по позициям «в наличии» (себес из 1С); под-заказ — предрасчёт (позже).
  const costedRows = pickedRows.filter((r) => stock[r.code]?.cost != null);
  const costedRevenue = hasCatalogManagedRows ? null : costedRows.reduce((s, r) => s + priceOf(r) * r.qty, 0);
  const orderCost = hasCatalogManagedRows ? null : costedRows.reduce((s, r) => s + (stock[r.code]?.cost ?? 0) * r.qty, 0);
  const orderMargin = costedRevenue === null || orderCost === null ? null : costedRevenue - orderCost;
  const hasUnderOrder = pickedRows.some((r) => stock[r.code]?.cost == null);

  /** Согласованная цена сохраняется вместе с позицией; котировки — только история. */
  async function commitToDeal(
    dealId: string,
    counterparty: string,
    allowLegacyStock = true,
    rowsToCommit: readonly PickerRow[] = pickedRows,
  ): Promise<ProductPickerCommitResult> {
    const commitRows = [...rowsToCommit];
    if (!ownerIsCurrent() || commitRows.some(row => !ownedRef.current.rows.includes(row))) {
      return { ok: 0, total: commitRows.length, successfulRows: [], blockedReason: "stale-owner" };
    }
    const createsDeal = owner !== null && /^(?:lead:|lead-|new:)/.test(owner);
    const destination = owner?.startsWith("deal:") ? owner.slice(5) : owner;
    if (!createsDeal && destination !== dealId) {
      return { ok: 0, total: commitRows.length, successfulRows: [], blockedReason: "destination-mismatch" };
    }
    if (pickerQuantityBlockReason(ownedRef.current.rows)) {
      return { ok: 0, total: commitRows.length, successfulRows: [], blockedReason: "invalid-quantity" };
    }
    const managed = ownedRef.current.catalogByOwner[ownerIndex]?.rows;
    if (commitRows.some(row => row.catalogManaged || Boolean(row.rowKey && managed?.[row.rowKey]))) {
      return { ok: 0, total: commitRows.length, successfulRows: [], blockedReason: "catalog-managed" };
    }
    const inFlight = commitFlightRef.current;
    if (inFlight?.owner === owner && inFlight.generation === owned.generation) {
      return { ok: 0, total: commitRows.length, successfulRows: [], blockedReason: "in-flight" };
    }
    const flight = { owner, generation: owned.generation };
    commitFlightRef.current = flight;
    try {
      const results = await Promise.allSettled(commitRows.map((r) => addDealItem(dealId, r.skuId, Number(pickerQuantity(r)!), agreedPriceOf(r, allowLegacyStock))));
      if (!ownerIsCurrent()) return { ok: 0, total: commitRows.length, successfulRows: [], blockedReason: "stale-owner" };
      const successfulRows = commitRows.filter((_, index) => {
        const result = results[index];
        return result.status === "fulfilled" && result.value;
      });
      const invalidQuantity = pickerQuantityBlockReason(ownedRef.current.rows);
      if (invalidQuantity || commitRows.some(row => !ownedRef.current.rows.includes(row)))
        return { ok: successfulRows.length, total: commitRows.length, successfulRows,
          blockedReason: invalidQuantity ? "invalid-quantity" : "stale-owner" };
      await Promise.allSettled(
        successfulRows.map((r) => {
          const p = agreedPriceOf(r, allowLegacyStock);
          return p != null ? createPriceQuote(r.code, counterparty, p) : Promise.resolve(true);
        }),
      );
      if (!ownerIsCurrent()) return { ok: 0, total: commitRows.length, successfulRows: [], blockedReason: "stale-owner" };
      // Only the caller removes acknowledged snapshots; sibling or edited rows survive.
      return { ok: successfulRows.length, total: commitRows.length, successfulRows };
    } finally {
      if (commitFlightRef.current === flight) commitFlightRef.current = null;
    }
  }

  return {
    catalogV2,
    catalogRetainedRows: () => ownedRef.current.rows,
    catalogRetainedDraft: () => ownedRef.current.catalogByOwner[ownerIndex],
    catalogRowsForOwner: (key: string) => ownedRef.current.owner === key ? ownedRef.current.rows : ownedRef.current.retainedDeals?.[key]?.rows ?? [],
    stockSnapshot,
    skus,
    unitlessSkuCount,
    catalogStatus,
    stock,
    warehouseStock,
    rows,
    catalogDraft,
    callDraft,
    callRetentionStatus,
    beginSavedCallCreation,
    hasSavedCallState,
    savedCallCreationCurrent,
    setSavedCallCreation,
    observeSavedCallCreation,
    finishSavedCallCreation,
    handoffSavedCallCreation,
    savedCallItemBinding,
    readSavedCallItemBinding,
    savedCallCommandBelongs,
    beginSavedCallInvoice,
    savedCallInvoiceCurrent,
    recordSavedCallInvoiceResult,
    markSavedCallInvoiceOpened,
    finishSavedCallInvoice,
    verifySavedCallInvoice,
    setCallOriginDrafts,
    setCallWarehouse,
    invalidateCallConfirmations,
    catalogOwnerGeneration: owned.generation,
    bindCatalogDraft,
    catalogOwnerIsCurrent,
    invoiceDraftBlockReason,
    captureCatalogRepeatGuard,
    importCatalogRepeat,
    catalogRowIsCurrent,
    settleCatalogSnapshot,
    markCatalogRows,
    addCatalogSkuWithQty,
    setCatalogContext,
    setCatalogWarehouse,
    setCatalogOriginDrafts,
    setCatalogConditions,
    setCatalogRowDraft,
    setCatalogCurrencySave,
    recordCatalogExplicitIntent,
    query,
    setQuery,
    candidates,
    addSku,
    addSkuWithQty,
    setRowQty,
    setRowQtyText,
    quantityWriteBlockReason,
    captureOwnerGuard,
    captureQuantityGuard,
    captureQuantityEditGuard,
    setRowPrice,
    toggleRow,
    removeRow,
    removeCommittedRows,
    reset,
    repeatLastOrder,
    pickedRows,
    orderTotal,
    costedRows,
    costedRevenue,
    orderCost,
    orderMargin,
    hasUnderOrder,
    agreedPriceOf,
    commitToDeal,
  };
}

export type ProductPickerState = ReturnType<typeof useProductPicker>;

/** Текст пустой таблицы каталога (не путать auth/error с «ещё грузится»). */
export function catalogEmptyMessage(
  status: ProductPickerState["catalogStatus"],
  hasSkus: boolean,
  unitlessSkuCount = 0,
): string {
  if (hasSkus) return "Ничего не найдено — измените запрос или снимите фильтры";
  if (unitlessSkuCount > 0) return `Не показано товаров без единицы измерения: ${unitlessSkuCount}. Исправьте карточки SKU.`;
  if (status === "loading") return "Загрузка номенклатуры…";
  if (status === "auth") {
    return "Нет доступа к номенклатуре — выйдите и войдите через Keycloak (нужен JWT).";
  }
  if (status === "forbidden") return "Нет доступа к каталогу. Обратитесь к администратору.";
  if (status === "error") return "Не удалось загрузить номенклатуру. Обновите страницу.";
  return "Номенклатура пуста.";
}

/**
 * Презентационная часть: строки корзины (qty/остаток/срок/маржа) + поиск/кандидаты +
 * итог/маржа заказа. БЕЗ CTA-кнопок (Добавить в сделку/Счёт/Повторить заказ) — их
 * компонует вызывающий, т.к. действие зависит от контекста (звонок по лиду создаёт
 * сделку; звонок/модалка по существующей сделке — добавляют позиции в неё).
 */
export function ProductPicker({
  state,
  fmt,
}: {
  state: ProductPickerState;
  fmt: (value: number) => string;
}) {
  const {
    rows,
    stock,
    query,
    setQuery,
    candidates,
    skus,
    unitlessSkuCount,
    catalogStatus,
    addSku,
    setRowQtyText,
    toggleRow,
    removeRow,
    agreedPriceOf,
  } = state;

  return (
    <div>
      {rows.length > 0 && (
        <div className="mb-2 space-y-1.5">
          {rows.map((r, rowIndex) => {
            const st = stock[r.code];
            const price = agreedPriceOf(r);
            const s = srokOf(st);
            const m = price == null || st == null ? null : marginOf({ ...st, price });
            return (
              <div
                key={r.rowKey ?? `${r.skuId}-${rowIndex}`}
                className="flex items-center gap-2 rounded-lg border border-line bg-sunken px-2.5 py-1.5"
              >
                <input
                  type="checkbox"
                  checked={r.picked}
                  onChange={() => toggleRow(r)}
                  className="h-4 w-4 accent-money"
                  aria-label={`Включить ${r.title}`}
                />
                <div className="min-w-0 flex-1">
                  <div className="truncate text-[12.5px] font-semibold text-ink">{r.title}</div>
                  <div className="truncate text-[11px] text-faint">
                    {price == null ? "Цена не подтверждена · " : `${fmt(price)} · `}своб {st?.free ?? 0}
                    {st?.forecast ? ` · в пути ${st.forecast}` : ""} ·{" "}
                    <span className={s.cls}>{s.label}</span>
                    {m ? (
                      <span className="text-money"> · маржа {Math.round(m.pct)}%</span>
                    ) : st?.free === 0 ? (
                      <span className="text-faint"> · себес из предрасчёта</span>
                    ) : null}
                    {price != null && pickerQuantity(r) !== null ? (
                      <span className="ml-1 font-semibold text-ink">
                        · {fmt(price * r.qty)}
                      </span>
                    ) : null}
                  </div>
                </div>
                <input
                  value={pickerQuantityRaw(r)}
                  onChange={(e) => setRowQtyText(r, e.target.value)}
                  aria-invalid={pickerQuantity(r) === null}
                  inputMode="decimal"
                  className="w-12 rounded-md border border-line bg-surface px-1.5 py-1 text-center text-[12.5px] tabular-nums text-ink outline-none focus:border-accent"
                  aria-label={`Количество ${r.title}`}
                />
                <button
                  type="button"
                  onClick={() => removeRow(r)}
                  aria-label="Убрать позицию"
                  className="text-faint hover:text-danger"
                >
                  <X size={14} />
                </button>
              </div>
            );
          })}
        </div>
      )}

      {pickerQuantityBlockReason(rows) && <p role="alert" className="text-[11px] text-danger">{PICKER_QUANTITY_ERROR}</p>}
      {/* Поиск/подбор из справочника */}
      <div className="flex items-center gap-1.5 rounded-lg border border-line bg-surface px-2.5 py-1.5">
        <Search size={13} className="text-faint" />
        <input
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="Подобрать товар по названию / коду…"
          className="min-w-0 flex-1 bg-transparent text-[12.5px] text-ink outline-none"
        />
      </div>
      {unitlessSkuCount > 0 && (
        <p role="status" className="mt-1 px-2 text-[11px] text-amber-700">
          Не показано товаров без единицы измерения: {unitlessSkuCount}. Исправьте карточки SKU.
        </p>
      )}
      {(query.trim() || rows.length === 0) && (
        <div className="mt-1 space-y-1">
          {candidates.map((s) => {
            const st = stock[s.code];
            const sk = srokOf(st);
            const m = marginOf(st);
            return (
              <button
                key={s.id}
                type="button"
                onClick={() => addSku(s)}
                className="flex w-full items-start gap-2 rounded-lg px-2 py-1.5 text-left hover:bg-sunken"
              >
                <Plus size={13} className="mt-0.5 shrink-0 text-accent-ink" />
                <span className="min-w-0 flex-1">
                  <span className="flex items-center gap-2">
                    <span className="min-w-0 flex-1 truncate text-[12.5px] text-ink">
                      {s.title}
                    </span>
                    <span className="shrink-0 text-[11px] text-faint">{s.code}</span>
                  </span>
                  <span className="mt-0.5 block truncate text-[11px] text-faint">
                    {st?.price ? `${fmt(st.price)} · ` : ""}своб {st?.free ?? 0}
                    {st?.forecast ? ` · в пути ${st.forecast}` : ""} ·{" "}
                    <span className={sk.cls}>{sk.label}</span>
                    {m ? (
                      <span className="text-money"> · маржа {Math.round(m.pct)}%</span>
                    ) : st?.free === 0 ? (
                      <span className="text-faint"> · предрасчёт</span>
                    ) : null}
                  </span>
                </span>
              </button>
            );
          })}
          {candidates.length === 0 && (
            <div className="px-2 py-1.5 text-[12px] text-faint">
              {catalogEmptyMessage(catalogStatus, skus.length > 0, unitlessSkuCount)}
            </div>
          )}
          {/* Провенанс данных (mdm-1c-data-provenance-ui): подчёркиваем, что остатки/цены —
              demo-зеркало 1С, а не боевые числа. */}
          <div className="px-2 pt-0.5 text-[11px] text-faint">
            номенклатура · 1С (MDM); цена — из реализаций периода; остатки склада — когда
            подключим регистр 1С
          </div>
        </div>
      )}
    </div>
  );
}

/** Итог + маржа заказа (общий футер под ProductPicker, используется звонком и модалкой).
 * `reserve` — намерение запросить резерв при выпуске счёта, ещё не факт резерва. */
export function ProductPickerTotals({
  state,
  fmt,
  reserve = false,
}: {
  state: ProductPickerState;
  fmt: (v: number) => string;
  reserve?: boolean;
}) {
  const { pickedRows, orderTotal, costedRows, costedRevenue, orderCost, orderMargin, hasUnderOrder } = state;
  if (!pickedRows.length) return null;
  return (
    <>
      {(orderTotal === null || orderTotal > 0) && (
        <div className="flex items-center justify-between rounded-lg bg-sunken px-3 py-2 text-[12.5px]">
          <span className="text-muted">Итого{reserve ? " · резерв при выпуске" : ""}</span>
          <span className="font-bold text-ink">
            {orderTotal === null ? "Не подтверждено" : <>{fmt(orderTotal)}
              <span className="ml-1 font-normal text-faint">· с НДС {fmt(orderTotal * 1.2)}</span></>}
          </span>
        </div>
      )}
      {(orderMargin === null || (costedRows.length > 0 && costedRevenue !== null && costedRevenue > 0)) && (
        <div className="flex items-center justify-between rounded-lg bg-money-soft px-3 py-2 text-[12px]">
          <span className="font-semibold text-money">
            Маржа{hasUnderOrder ? " · в наличии" : ""}
          </span>
          <span className="font-bold text-money">
            {orderMargin === null || orderCost === null ? "Не подтверждена" : <>
              {fmt(orderMargin)} ({costedRevenue ? Math.round((orderMargin / costedRevenue) * 100) : 0}%)
              <span className="ml-1 font-normal text-faint">· себес {fmt(orderCost)}</span></>}
          </span>
        </div>
      )}
      {hasUnderOrder && (
        <p className="text-[11px] text-faint">
          Под-заказ позиции — себестоимость из предварительного расчёта (скоро); пока в марже не учтены.
        </p>
      )}
    </>
  );
}

/**
 * Полноэкранная модалка подбора товара для контекстов БЕЗ своего окна-кокпита
 * (сокращённая сделка — deal-drawer-preview.tsx). Окно звонка (call-window.tsx) уже
 * само модалка — там используется `ProductPicker`/`ProductPickerTotals` напрямую,
 * встроенными в свою колонку.
 */
export function ProductPickerModal({
  dealId,
  counterparty,
  onClose,
  onCommitted,
}: {
  dealId: string;
  counterparty: string;
  onClose: () => void;
  onCommitted?: () => void;
}) {
  const picker = useProductPicker(true, dealId);
  const { fmt } = useCurrency();
  const [busy, setBusy] = useState(false);
  const [toast, setToast] = useState<string | null>(null);
  const [onOrder, setOnOrder] = useState(false);
  const invoiceRequestKey = useRef<string | null>(null);
  const invoiceFlight = useRef<{ dealId: string; generation: number } | null>(null);
  const invoiceCommittedRows = useRef(new Map<string, string>());
  const issuedInvoice = useRef<{ dealId: string; generation: number; result: Awaited<ReturnType<typeof issueDocument>> } | null>(null);
  const invoiceMounted = useRef(false);

  useLayoutEffect(() => {
    invoiceMounted.current = true;
    return () => { invoiceMounted.current = false; };
  }, []);

  useEffect(() => {
    // Выбор относится только к открытой сделке.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setOnOrder(false);
    setBusy(false);
    setToast(null);
    invoiceRequestKey.current = null;
    invoiceCommittedRows.current = new Map<string, string>();
    issuedInvoice.current = null;
  }, [dealId]);

  function flash(msg: string) {
    setToast(msg);
    const ownerIsCurrent = picker.catalogOwnerIsCurrent;
    window.setTimeout(() => {
      if (invoiceMounted.current && ownerIsCurrent(dealId)) setToast(null);
    }, 1900);
  }

  async function repeat() {
    setBusy(true);
    try {
      const n = await picker.repeatLastOrder(dealId);
      if (picker.catalogOwnerIsCurrent(dealId)) flash(n ? `✅ Добавлено из прошлого заказа: ${n}` : "Исходные позиции уже учтены в подборе.");
    } catch (error) {
      if (picker.catalogOwnerIsCurrent(dealId)) flash(error instanceof Error ? error.message : "Не удалось проверить позиции прошлого заказа.");
    } finally { if (picker.catalogOwnerIsCurrent(dealId)) setBusy(false); }
  }

  async function addToDeal() {
    if (!picker.pickedRows.length) return flash("Отметьте хотя бы одну позицию");
    setBusy(true);
    const { ok, total, blockedReason } = await picker.commitToDeal(dealId, counterparty);
    setBusy(false);
    if (blockedReason === "invalid-quantity") { flash(PICKER_QUANTITY_ERROR); return; }
    if (blockedReason) { flash("Цена и партии требуют подтверждения. Откройте подбор товара со склада."); return; }
    flash(`✅ Добавлено в сделку позиций: ${ok}/${total}`);
    onCommitted?.();
  }

  async function issueInvoice() {
    if (!invoiceMounted.current || !picker.catalogOwnerIsCurrent(dealId)) return;
    const issued = issuedInvoice.current;
    if (issued?.dealId === dealId && issued.generation === picker.catalogOwnerGeneration) return flash(issued.result.message);
    const blocked = picker.quantityWriteBlockReason() ?? picker.invoiceDraftBlockReason(dealId);
    if (blocked) return flash(blocked);
    if (invoiceFlight.current?.dealId === dealId && invoiceFlight.current.generation === picker.catalogOwnerGeneration) return;
    if (!picker.pickedRows.length) return flash("Отметьте хотя бы одну позицию");
    const flight = { dealId, generation: picker.catalogOwnerGeneration }, committedRows = invoiceCommittedRows.current;
    const snapshot = (row: PickerRow) => JSON.stringify([row.skuId, row.code, row.unit, pickerQuantity(row) ?? ["invalid", pickerQuantityRaw(row)], picker.agreedPriceOf(row)]);
    const changed = picker.rows.some(row => row.rowKey && committedRows.has(row.rowKey)
      && committedRows.get(row.rowKey) !== snapshot(row));
    const selected = [...picker.pickedRows];
    if (changed || selected.some(row => !row.rowKey) || new Set(selected.map(row => row.rowKey)).size !== selected.length)
      return flash("Подтверждённая позиция изменилась. Проверьте позиции сделки перед выпуском счёта.");
    // Capture values before ADD. React may replace the row while it awaits its acknowledgement.
    const captures = new Map(selected.map(row => [row.rowKey!, snapshot(row)]));
    const pending = selected.filter(row => !committedRows.has(row.rowKey!));
    invoiceFlight.current = flight;
    const validOwner = () => invoiceMounted.current && invoiceFlight.current === flight
      && invoiceCommittedRows.current === committedRows && picker.catalogOwnerIsCurrent(dealId);
    const current = picker.captureCatalogRepeatGuard(dealId);
    // Вкладку печати открываем СИНХРОННО (до await) — иначе popup-блокировщик съест окно.
    const win = window.open("about:blank", "_blank");
    setBusy(true);
    try {
      if (pending.length) {
        const result = await picker.commitToDeal(dealId, counterparty, true, pending);
        if (!validOwner()) { win?.close(); return; }
        for (const row of result.successfulRows) {
          if (!row.rowKey || !pending.includes(row) || !captures.has(row.rowKey)) {
            win?.close(); flash("Подтверждение позиции требует сверки. Выпуск счёта заблокирован."); return;
          }
          committedRows.set(row.rowKey, captures.get(row.rowKey)!);
        }
        if (result.blockedReason || result.total !== pending.length || result.ok !== pending.length
          || result.successfulRows.length !== pending.length) {
          picker.removeCommittedRows(result.successfulRows);
          win?.close();
          flash(result.blockedReason ? "Цена и партии требуют подтверждения. Откройте подбор товара со склада."
            : `⚠️ Перенос позиций не подтверждён: ${result.ok}/${result.total}. Проверьте позиции сделки.`);
          return;
        }
      }
      const freshBlock = picker.invoiceDraftBlockReason(dealId);
      if (!current() || freshBlock) { win?.close(); flash(freshBlock ?? "Контекст подбора изменился. Сверьте позиции исходной сделки."); return; }
      const requestKey = onOrder ? (invoiceRequestKey.current ??= crypto.randomUUID()) : null;
      const result = requestKey
        ? await issueDocument(dealId, "invoice", { reserve_mode: "on_order", request_key: requestKey })
        : await issueDocument(dealId, "invoice");
      if (!validOwner()) { win?.close(); return; }
      const { ok, message, renderUrl } = result;
      if (ok) issuedInvoice.current = { dealId, generation: flight.generation, result: { ...result } };
      if (ok && invoiceRequestKey.current === requestKey) invoiceRequestKey.current = null;
      if (!current() || picker.invoiceDraftBlockReason(dealId)) {
        if (win && ok && renderUrl) win.location.href = renderUrl; else win?.close();
        flash(message + " Подбор изменился; позиции сохранены для сверки.");
        return;
      }
      if (win && ok && renderUrl) win.location.href = renderUrl;
      else win?.close();
      flash(message);
      if (ok) {
        picker.removeCommittedRows(selected);
        // Слайс 6 (A): успешный счёт ВСЕГДА назначает шаг «Проверить оплату» (+3 дн) — то же
        // правило, что в drawer-preview/CardMenu/call-window.tsx.
        const step = await saveInvoiceStepIfEmpty(dealId, INVOICE_NEXT_STEP, minskPresetAt(3, Date.now()));
        if (!validOwner()) return;
        if (step.status !== "saved" && step.status !== "preserved")
          flash("Счёт создан; следующий шаг не подтверждён. Проверьте сделку.");
        onCommitted?.();
      }
    } catch (error) {
      const currentOwner = validOwner();
      win?.close();
      if (currentOwner) flash(error instanceof Error ? error.message : "Исход выпуска счёта неизвестен. Проверьте документы сделки.");
    } finally {
      // страховка от залипшего busy/окна-пустышки, если issue-путь когда-нибудь бросит
      if (invoiceFlight.current === flight) {
        const currentOwner = validOwner();
        invoiceFlight.current = null;
        if (currentOwner) setBusy(false);
      }
    }
  }

  return (
    <div
      role="dialog"
      aria-modal
      aria-label="Подбор товара"
      className="fixed inset-0 z-[70] flex items-center justify-center bg-ink/45 p-4"
      onClick={onClose}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className="flex max-h-[88vh] w-[640px] max-w-[96vw] flex-col overflow-hidden rounded-2xl bg-surface shadow-pop"
      >
        <header className="flex items-center justify-between border-b border-line px-5 py-3.5">
          <div className="min-w-0 truncate text-[14px] font-bold text-ink">
            Подбор товара · {counterparty || "Контрагент не указан"}
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Закрыть"
            className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-faint hover:bg-sunken"
          >
            <X size={16} />
          </button>
        </header>

        <div className="min-h-0 flex-1 space-y-3 overflow-y-auto p-4">
          <div className="flex items-center justify-between gap-2">
            <span className="text-[12px] font-bold uppercase tracking-wide text-muted">
              Товар со склада
            </span>
            <button
              type="button"
              onClick={repeat}
              disabled={busy}
              className="inline-flex items-center gap-1 text-[11px] font-semibold text-accent-ink hover:text-accent"
            >
              <RefreshCw size={11} /> Повторить прошлый заказ
            </button>
          </div>
          <ProductPicker state={picker} fmt={fmt} />
          <ProductPickerTotals state={picker} fmt={fmt} />
          <label className="mt-2 flex items-center gap-2 text-sm text-ink">
            <input type="checkbox" checked={onOrder} disabled={busy}
              onChange={(e) => { setOnOrder(e.target.checked); invoiceRequestKey.current = null; }} />
            Под заказ — без резерва
          </label>
        </div>

        <footer className="grid grid-cols-2 gap-2 border-t border-line px-5 py-3.5">
          <Button
            variant="money"
            onClick={addToDeal}
            disabled={busy || !picker.pickedRows.length}
            icon={<ShoppingCart size={14} />}
          >
            Добавить в сделку
          </Button>
          <Button
            variant="secondary"
            onClick={issueInvoice}
            disabled={busy || !picker.pickedRows.length}
            icon={<Receipt size={14} />}
          >
            Выставить счёт
          </Button>
        </footer>

        {toast && (
          <div className="pointer-events-none absolute bottom-4 left-1/2 z-10 -translate-x-1/2 rounded-lg bg-ink px-4 py-2 text-[12.5px] font-semibold text-canvas shadow-pop">
            {toast}
          </div>
        )}
      </div>
    </div>
  );
}
