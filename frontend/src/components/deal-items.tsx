"use client";

import { Package, Plus, Trash2 } from "lucide-react";
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type Dispatch, type SetStateAction } from "react";
import {
  type DealItemFull,
  deleteDealItemIfCurrent,
  updateDealItemIfCurrent,
} from "@/lib/api";
import {
  DealItemCatalogApiError,
  fetchDealItemsStrict,
  freezeBoundCatalogQuantityCommand,
  updateBoundCatalogDealItemQuantity,
  type FrozenCatalogQuantityCommand,
} from "@/lib/deal-item-catalog-api";
import { useCurrency } from "@/components/kanban/currency-context";
import { CatalogPickerModal } from "@/components/kanban/catalog-picker-modal";
import { useDealCatalogWorkflow } from "@/components/deal-catalog-workflow";
import { COST_SRC_LABEL, fetchDealMargin, type MarginLine, marginBySku } from "@/lib/margin";
import { DealProcurementDemands } from "@/components/deal-procurement-demands";
import { useUnsavedDocumentGuard } from "@/lib/use-unsaved-document-guard";

type ItemDraft = { qty: string; price: string };
type ItemListState = { items: DealItemFull[]; loading: boolean; error: string | null };
type DealItemError = { message: string; localQuantityItemId?: number };
type BlockedItems = Record<number, true>;
type RecordState<T> = Partial<Record<string, T>>;
type RecordSetter<T> = Dispatch<SetStateAction<RecordState<T>>>;

const EMPTY_LIST: ItemListState = { items: [], loading: true, error: null };
const EMPTY_DRAFTS: Record<number, ItemDraft> = {};
const EMPTY_BLOCKED: BlockedItems = {};
const ITEM_READ_ERROR = "Не удалось прочитать позиции. Последние данные сохранены; повторите чтение перед следующим сохранением.";

function updateRecord<T>(
  setter: RecordSetter<T>,
  key: string,
  update: (current: T | undefined) => T,
) {
  setter((previous) => ({ ...previous, [key]: update(previous[key]) }));
}

function sameCatalogPrice(left: DealItemFull["catalog_price"], right: DealItemFull["catalog_price"]): boolean {
  if (!left || !right) return false;
  return left.version_id === right.version_id
    && left.content_digest === right.content_digest
    && left.revision === right.revision
    && left.organization_id === right.organization_id
    && left.sku_id === right.sku_id
    && left.currency === right.currency
    && left.effective_from === right.effective_from
    && left.selected_on === right.selected_on
    && left.state === right.state
    && left.gross_unit === right.gross_unit
    && left.vat_rate === right.vat_rate
    && left.vat_basis === right.vat_basis
    && left.source_evidence === right.source_evidence
    && left.algorithm === right.algorithm;
}

export function DealItems({ dealId, counterparty, canOpenProcurement }: {
  dealId: string;
  counterparty?: string;
  canOpenProcurement?: boolean;
}) {
  const workflow = useDealCatalogWorkflow();
  const { fmt } = useCurrency(); // legacy-цены/себес форматируются по выбранному ЮЛ.
  const [itemLists, setItemLists] = useState<RecordState<ItemListState>>({});
  const [marginsByDeal, setMarginsByDeal] = useState<RecordState<Map<string, MarginLine>>>({});
  const [draftsByDeal, setDraftsByDeal] = useState<RecordState<Record<number, ItemDraft>>>({});
  const [busyByDeal, setBusyByDeal] = useState<RecordState<boolean>>({});
  const [errorsByDeal, setErrorsByDeal] = useState<RecordState<DealItemError | null>>({});
  const [blockedByDeal, setBlockedByDeal] = useState<RecordState<BlockedItems>>({});
  const viewRef = useRef({ dealId, generation: 0 });
  const mounted = useRef(true);
  const list = itemLists[dealId] ?? EMPTY_LIST;
  const items = list.items;
  const margin = marginsByDeal[dealId] ?? new Map<string, MarginLine>();
  const drafts = draftsByDeal[dealId] ?? EMPTY_DRAFTS;
  const busy = busyByDeal[dealId] ?? false;
  const error = errorsByDeal[dealId] ?? null;
  const blocked = blockedByDeal[dealId] ?? EMPTY_BLOCKED;
  const itemReadGeneration = useRef(new Map<string, number>());

  const pendingDrafts = Object.values(draftsByDeal).some((value) => value != null && Object.keys(value).length > 0);
  useUnsavedDocumentGuard(pendingDrafts || Boolean(workflow?.picker.catalogRetainedRows().length));

  useLayoutEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  useLayoutEffect(() => {
    if (viewRef.current.dealId === dealId) return;
    viewRef.current = { dealId, generation: viewRef.current.generation + 1 };

  }, [dealId]);

  function openCatalog() {
    if (!mounted.current || busy || viewRef.current.dealId !== dealId) return;
    if (!workflow) { setDealError(dealId, "Контекст подбора не подтверждён. Обновите карточку сделки."); return; }
    void workflow.open(dealId);
  }

  const refresh = useCallback(async (targetDealId: string, pickerViewGeneration?: number): Promise<DealItemFull[] | null> => {
    const pickerRefresh = pickerViewGeneration !== undefined;
    const currentView = () => mounted.current && (!pickerRefresh
      || (viewRef.current.dealId === targetDealId && viewRef.current.generation === pickerViewGeneration));
    if (!currentView()) return null;
    const generation = (itemReadGeneration.current.get(targetDealId) ?? 0) + 1;
    itemReadGeneration.current.set(targetDealId, generation);
    updateRecord<ItemListState>(setItemLists, targetDealId, (current) => ({
      items: current?.items ?? [], loading: true, error: pickerRefresh ? current?.error ?? null : null,
    }));
    try {
      const rows = await fetchDealItemsStrict(Number(targetDealId));
      if (!currentView() || itemReadGeneration.current.get(targetDealId) !== generation) return null;
      updateRecord<ItemListState>(setItemLists, targetDealId, current => ({
        items: rows, loading: false, error: pickerRefresh ? current?.error ?? null : null,
      }));
      if (!pickerRefresh) updateRecord(setBlockedByDeal, targetDealId, () => ({}));
      void fetchDealMargin(targetDealId).then((result) => {
        if (currentView() && itemReadGeneration.current.get(targetDealId) === generation) {
          updateRecord(setMarginsByDeal, targetDealId, () => marginBySku(result));
        }
      }).catch(() => undefined);
      return rows;
    } catch {
      if (!currentView() || itemReadGeneration.current.get(targetDealId) !== generation) return null;
      updateRecord<ItemListState>(setItemLists, targetDealId, (current) => ({
        items: current?.items ?? [], loading: false, error: ITEM_READ_ERROR,
      }));
      return null;
    }
  }, []);

  useEffect(() => {
    void refresh(dealId);
  }, [dealId, refresh]);

  function setDealError(targetDealId: string, message: string | null, localQuantityItemId?: number) {
    updateRecord(setErrorsByDeal, targetDealId, () => message == null
      ? null
      : { message, ...(localQuantityItemId == null ? {} : { localQuantityItemId }) });
  }

  function setDealBusy(targetDealId: string, value: boolean) {
    updateRecord(setBusyByDeal, targetDealId, () => value);
  }

  function removeDraft(targetDealId: string, itemId: number) {
    updateRecord(setDraftsByDeal, targetDealId, (current) => {
      const next = { ...(current ?? {}) };
      delete next[itemId];
      return next;
    });
  }

  function clearOwnedLocalQuantityError(targetDealId: string, itemId: number) {
    updateRecord(setErrorsByDeal, targetDealId, (current) =>
      current?.localQuantityItemId === itemId ? null : current ?? null);
  }

  function markBlocked(targetDealId: string, itemId: number, value: boolean) {
    updateRecord(setBlockedByDeal, targetDealId, (current) => {
      const next = { ...(current ?? {}) };
      if (value) next[itemId] = true;
      else delete next[itemId];
      return next;
    });
  }

  function listBlocksWrites(targetDealId: string): boolean {
    const current = itemLists[targetDealId] ?? EMPTY_LIST;
    return current.loading || current.error != null;
  }

  function editItem(item: DealItemFull, field: "qty" | "price", value: string) {
    const targetDealId = dealId;
    const errorOwner = errorsByDeal[targetDealId];
    const currentList = itemLists[targetDealId] ?? EMPTY_LIST;
    const currentBlocked = blockedByDeal[targetDealId] ?? EMPTY_BLOCKED;
    if (field === "qty" && item.catalog_price
        && !currentList.loading && currentList.error == null
        && !(busyByDeal[targetDealId] ?? false) && currentBlocked[item.id] !== true
        && (errorOwner == null || errorOwner.localQuantityItemId != null)) {
      try {
        const requested = freezeBoundCatalogQuantityCommand(item, value);
        const persisted = freezeBoundCatalogQuantityCommand(item, String(item.qty));
        if (errorOwner?.localQuantityItemId === item.id) {
          clearOwnedLocalQuantityError(targetDealId, item.id);
        }
        if (requested.bodyJson === persisted.bodyJson) {
          removeDraft(targetDealId, item.id);
          return;
        }
      } catch {
        // Keep an invalid local quantity and its error editable until a valid value is entered.
      }
    }
    updateRecord(setDraftsByDeal, targetDealId, (current) => ({
      ...(current ?? {}),
      [item.id]: {
        ...((current ?? {})[item.id] ?? {
          qty: String(item.qty), price: item.unit_price == null ? "" : String(item.unit_price),
        }),
        [field]: value,
      },
    }));
  }

  async function onSaveBound(item: DealItemFull, draft: ItemDraft, targetDealId: string) {
    if (listBlocksWrites(targetDealId) || (blockedByDeal[targetDealId] ?? EMPTY_BLOCKED)[item.id]) {
      setDealError(targetDealId, "Сначала успешно обновите позиции, чтобы использовать актуальную редакцию.");
      return;
    }
    const quantity = Number(draft.qty);
    if (!Number.isFinite(quantity) || quantity <= 0) {
      setDealError(targetDealId, "Укажите количество больше нуля.", item.id);
      return;
    }
    let command: FrozenCatalogQuantityCommand;
    try {
      command = freezeBoundCatalogQuantityCommand(item, draft.qty);
    } catch (failure) {
      if (failure instanceof DealItemCatalogApiError && failure.code === "validation") {
        setDealError(targetDealId, "Количество должно быть больше нуля и содержать не более двух знаков после запятой.", item.id);
        return;
      }
      markBlocked(targetDealId, item.id, true);
      updateRecord<ItemListState>(setItemLists, targetDealId, (current) => ({
        items: current?.items ?? [], loading: false, error: ITEM_READ_ERROR,
      }));
      setDealError(targetDealId, "Редакция каталожной позиции неизвестна. Обновите позиции перед сохранением.");
      return;
    }

    setDealBusy(targetDealId, true);
    setDealError(targetDealId, null);
    markBlocked(targetDealId, item.id, true);
    let outcome: "acknowledged" | "conflict" | "uncertain" | "rejected" = "acknowledged";
    try {
      await updateBoundCatalogDealItemQuantity(command);
    } catch (failure) {
      outcome = failure instanceof DealItemCatalogApiError && failure.code === "conflict"
        ? "conflict"
        : failure instanceof DealItemCatalogApiError && ["auth", "forbidden", "not_found", "validation", "request_rejected"].includes(failure.code)
          ? "rejected" : "uncertain";
    }

    try {
      const latest = await refresh(targetDealId);
      if (!latest) return; // failed strict GET leaves this row blocked and its draft intact.
      const observed = latest.find((row) => row.id === item.id);
      const targetObserved = observed != null && observed.qty === quantity
        && sameCatalogPrice(observed.catalog_price, item.catalog_price);
      if (outcome === "acknowledged" && targetObserved) {
        removeDraft(targetDealId, item.id);
        setDealError(targetDealId, null);
      } else if (outcome === "uncertain" && targetObserved) {
        removeDraft(targetDealId, item.id);
        setDealError(targetDealId, "После чтения текущая строка совпадает с введённым количеством. Это показывает состояние сейчас, но не подтверждает выполнение предыдущей команды.");
      } else if (outcome === "conflict") {
        setDealError(targetDealId, "Позицию изменили параллельно. Введённое количество сохранено; сверьте обновлённую строку перед повтором.");
      } else if (outcome === "acknowledged") {
        setDealError(targetDealId, "Ответ на сохранение получен, но актуальная строка отличается. Введённое количество сохранено; проверьте позицию.");
      } else if (outcome === "rejected") {
        setDealError(targetDealId, "Сохранение отклонено. Введённое количество сохранено; проверьте актуальную строку перед следующим действием.");
      } else {
        setDealError(targetDealId, "Результат сохранения не подтверждён. Введённое количество сохранено; актуальная строка обновлена для ручной сверки.");
      }
    } finally {
      setDealBusy(targetDealId, false);
    }
  }

  async function onSave(item: DealItemFull) {
    const targetDealId = dealId;
    const draft = (draftsByDeal[targetDealId] ?? EMPTY_DRAFTS)[item.id];
    if (!draft) return;
    if (listBlocksWrites(targetDealId)) {
      setDealError(targetDealId, "Сначала успешно обновите позиции, чтобы использовать актуальную редакцию.");
      return;
    }
    if (item.catalog_price) {
      await onSaveBound(item, draft, targetDealId);
      return;
    }
    const quantity = Number(draft.qty);
    const price = draft.price.trim() === "" ? null : Number(draft.price);
    if (!Number.isFinite(quantity) || quantity <= 0 || (price !== null && (!Number.isFinite(price) || price < 0))) {
      setDealError(targetDealId, "Укажите количество больше нуля и цену не меньше нуля либо оставьте цену пустой.");
      return;
    }
    setDealBusy(targetDealId, true);
    setDealError(targetDealId, null);
    try {
      if (!item.edit_token) {
        setDealError(targetDealId, "Редакция позиции неизвестна. Обновите страницу перед сохранением; введённые данные сохранены.");
        return;
      }
      const result = await updateDealItemIfCurrent(item.id, quantity, price, item.edit_token);
      if (result !== "saved") {
        if (result === "conflict") await refresh(targetDealId);
        setDealError(targetDealId, result === "conflict"
          ? "Позицию изменил другой сотрудник. Введённые данные сохранены; обновите страницу и сверьте значения."
          : "Сохранение не подтверждено. Введённые данные сохранены; проверьте состояние позиции перед повтором.");
        return;
      }
      removeDraft(targetDealId, item.id);
      await refresh(targetDealId);
    } catch {
      setDealError(targetDealId, "Сохранение не подтверждено. Введённые данные сохранены; проверьте состояние позиции перед повтором.");
    } finally {
      setDealBusy(targetDealId, false);
    }
  }

  async function onDelete(item: DealItemFull) {
    const targetDealId = dealId;
    if (listBlocksWrites(targetDealId)) {
      setDealError(targetDealId, "Сначала успешно обновите позиции, чтобы использовать актуальную редакцию.");
      return;
    }
    if (blocked[item.id]) {
      setDealError(targetDealId, "Сначала обновите позиции, чтобы получить актуальную редакцию.");
      return;
    }
    if (!item.edit_token) {
      setDealError(targetDealId, "Редакция позиции неизвестна. Обновите страницу перед удалением.");
      return;
    }
    setDealBusy(targetDealId, true);
    setDealError(targetDealId, null);
    try {
      const result = await deleteDealItemIfCurrent(item.id, item.edit_token);
      if (result !== "saved") {
        if (result === "conflict") await refresh(targetDealId);
        setDealError(targetDealId, result === "conflict" ? "Позиция изменилась. Обновите страницу перед удалением."
          : "Удаление не подтверждено. Проверьте состояние позиции перед повтором.");
        return;
      }
      await refresh(targetDealId);
    } catch {
      setDealError(targetDealId, "Удаление не подтверждено. Проверьте состояние позиции перед повтором.");
    } finally {
      setDealBusy(targetDealId, false);
    }
  }

  return (
    <div id="deal-items" className="mt-4 scroll-mt-3 rounded-xl border border-line p-4">
      <div className="flex items-center gap-2 font-semibold text-ink">
        <Package size={18} className="text-accent-ink" />
        Номенклатура <span className="font-medium text-accent-ink">({items.length} поз.)</span>
      </div>

      {list.error && (
        <div role="alert" className="mt-3 flex flex-wrap items-center gap-2 text-sm text-red-600">
          <span>{list.error}</span>
          <button type="button" onClick={() => void refresh(dealId)} disabled={busy}
            className="rounded-lg border border-line px-2 py-1 text-accent-ink disabled:opacity-60">
            Повторить чтение позиций
          </button>
        </div>
      )}
      {error && <p role="alert" className="mt-3 text-sm text-red-600">{error.message}</p>}

      <ul className="mt-3 space-y-2">
        {items.length === 0 && list.loading && <li role="status" className="text-sm text-muted">Загружаем позиции…</li>}
        {items.length === 0 && !list.loading && !list.error && <li className="text-sm text-muted">Позиций пока нет</li>}
        {items.map((item) => {
          const ml = margin.get(item.code);
          const hasCost = ml != null && ml.unit_landed_cost != null;
          const marginPct = hasCost && item.unit_price != null && item.unit_price > 0
            ? (item.unit_price - ml.unit_landed_cost!) / item.unit_price * 100 : null;
          return (
          <li key={item.id} className="flex flex-wrap items-center gap-2 rounded-lg bg-sunken px-3 py-2">
            <span className="mt-0.5 h-1.5 w-1.5 shrink-0 rounded-full bg-line-strong" />
            <div className="min-w-0 flex-1">
              <div className="truncate text-sm text-muted">{item.title}</div>
              <div className="text-xs text-ink">
                {item.catalog_price
                  ? `Цена с НДС: ${item.catalog_price.gross_unit} ${item.catalog_price.currency}`
                  : item.unit_price == null ? "Цена не подтверждена" : `Согласованная цена: ${fmt(item.unit_price)}`}
              </div>
              {!item.catalog_price && item.last_price != null && (
                <span className="text-xs text-faint">
                  История: последняя {fmt(item.last_price)}
                  {item.min_price != null && item.min_price < item.last_price
                    ? ` · мин ${fmt(item.min_price)}`
                    : ""}
                </span>
              )}
              {item.origin_selection && (
                <div role="status" className={item.origin_selection.state === "selected" ? "text-[11px] text-muted" : "text-[11px] text-amber-700"}>
                  {item.origin_selection.state === "selected"
                    ? `Сохранённый выбор партий (не текущий остаток): ${item.origin_selection.snapshot.warehouses.map(group => `${group.warehouse} · ${group.qty}`).join("; ")}`
                    : "Выбор партий устарел после изменения количества. Выпуск со склада заблокирован до повторной сверки."}
                </div>
              )}
              {hasCost ? (
                <div className="flex flex-wrap items-baseline gap-x-1.5 text-[11px] font-semibold text-money">
                  <span>
                    себес {fmt(ml!.unit_landed_cost!)}
                    {marginPct != null ? ` · маржа ${Math.round(marginPct)}%` : ""}
                  </span>
                  {ml!.cost_source != null && (
                    <span className="font-normal text-faint">· {COST_SRC_LABEL[ml!.cost_source]}</span>
                  )}
                </div>
              ) : ml != null && ml.status === "no_cost" ? (
                <div className="text-[11px] text-faint">себестоимость не рассчитана</div>
              ) : null}
            </div>
            <input
              type="number"
              min={1}
              step="any"
              aria-label={`Количество ${item.title}`}
              disabled={busy}
              value={drafts[item.id]?.qty ?? item.qty}
              onChange={(e) => editItem(item, "qty", e.target.value)}
              className="w-16 shrink-0 rounded-lg border border-line bg-surface px-2 py-1 text-sm text-ink outline-none focus:border-accent"
            />
            <span className="shrink-0 text-xs text-muted">{item.unit}</span>
            {item.catalog_price ? (
              <span aria-label={`Цена за единицу ${item.title}`} className="w-36 text-xs text-ink">
                {item.catalog_price.gross_unit} {item.catalog_price.currency}
              </span>
            ) : (
              <input
                type="number"
                min={0}
                step="any"
                aria-label={`Цена за единицу ${item.title}`}
                placeholder="Не подтверждена"
                disabled={busy}
                value={drafts[item.id]?.price ?? item.unit_price ?? ""}
                onChange={(e) => editItem(item, "price", e.target.value)}
                className="w-28 rounded-lg border border-line bg-surface px-2 py-1 text-sm text-ink outline-none focus:border-accent"
              />
            )}
            <button
              onClick={() => void onSave(item)}
              disabled={busy || list.loading || list.error != null || blocked[item.id] === true || !drafts[item.id]}
              aria-label={`Сохранить позицию ${item.title}`}
              className="rounded-lg px-2 py-1 text-sm font-medium text-accent-ink disabled:opacity-60"
            >
              Сохранить
            </button>
            <button
              onClick={() => void onDelete(item)}
              disabled={busy || list.loading || list.error != null || blocked[item.id] === true}
              title="Удалить позицию"
              className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-faint hover:bg-red-50 hover:text-red-600 disabled:opacity-60"
            >
              <Trash2 size={15} />
            </button>
          </li>
          );
        })}
      </ul>

      <div className="mt-3 flex flex-wrap items-center gap-2">
        <button type="button" onClick={openCatalog} disabled={busy}
          className="inline-flex shrink-0 items-center gap-1.5 rounded-lg bg-accent px-3 py-2 text-sm font-medium text-white hover:bg-accent-ink disabled:opacity-60">
          <Plus size={16} /> Добавить товар
        </button>
      </div>
      {workflow?.loading && <p role="status">Проверяем контекст подбора…</p>}
      {workflow?.error && <p role="alert">{workflow.error}</p>}
      {workflow?.opening?.dealId === dealId && <CatalogPickerModal key={workflow.opening.epoch}
        dealId={dealId} counterparty={counterparty} state={workflow.picker} saving={busy}
        onClose={workflow.close} onCommitted={workflow.close}
        onItemsCommitted={target => {
          if (target === dealId && workflow.opening && workflow.isCurrent(workflow.opening))
            void refresh(target, viewRef.current.generation);
        }} />}
      {/* Провенанс: SKU = MDM-витрина из 1С; себес/маржа — из фасада цены/себеса. */}
      <div className="mt-1.5 text-[10px] text-faint">
        номенклатура · справочник из 1С (через MDM); себес/маржа — из фасада цены/себеса (как в
        метриках сделки); цены last/мин — из истории сделок CRM / Price Engine
      </div>
      <DealProcurementDemands dealId={dealId} items={items} canOpenProcurement={canOpenProcurement} />
    </div>
  );
}
