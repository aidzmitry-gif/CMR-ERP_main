import { daysInStage, ensureLostStage, serverStepInstant, STUCK_DAYS, type DealTransitionSnapshot } from "@/lib/board";
import { progressionIndex, STAGE_BY_ID, TERMINAL_STAGES, type SalesStage } from "@/lib/sales-stages";
import { KPIS, STAGES } from "@/lib/mock-data";
import type { Deal, DealDetail, Kpi, KpiIcon, KpiTone, Lead, LeadAttachment, LeadHandoffStat, LeadPlan, LeadSourceStat, LeadStatus, LossReason, Manager, Stage } from "@/lib/types";
import { toPriority } from "@/lib/types";

// Базовый URL бэкенда для серверных компонентов (SSR-fetch).
const BASE = process.env.BACKEND_URL ?? "http://127.0.0.1:8000";

// SSR-фетчи ходят на BASE напрямую, минуя /api-прокси, поэтому роль надо пробросить
// заголовком вручную (роль читает серверный хелпер `role-server.ts` из cookie). На клиенте
// (вызовы через /api/*) роль добавляет прокси `app/api/[...path]/route.ts`.
// Опциональный accessToken — OIDC Bearer (см. auth-headers-server / TOKEN_COOKIE).
function roleHeaders(roles?: string, accessToken?: string, devUsername?: string): Record<string, string> | undefined {
  const headers: Record<string, string> = {};
  if (roles) headers["X-User-Roles"] = roles;
  if (devUsername) headers["X-User"] = devUsername;
  if (accessToken) headers.Authorization = "Bearer " + accessToken;
  return Object.keys(headers).length ? headers : undefined;
}

interface ApiDeal {
  id: number;
  edit_token?: string;
  number: string;
  title: string;
  counterparty: string;
  amount: number;
  priority: string;
  stage: string;
  owner: string;
  /** Канонический владелец сделки — ID сотрудника HR. Текст owner остаётся только display-полем. */
  owner_id?: number | null;
  next_step: string | null;
  next_step_at?: string | null;
  deal_date: string | null;
  closed_date: string | null;
  focus: boolean;
  starred: boolean;
  // Сделки 2.0 — дополнения DealRead (SALES-40/43/44); бэкенд может их не прислать (старый контракт).
  probability?: number | null;
  expected_close_date?: string | null;
  stage_changed_at?: string | null;
  lost_reason_code?: string | null;
  lost_comment?: string | null;
  // Крайняя дата отгрузки + штраф за опоздание (дата уходит сигналом в закупки).
  ship_deadline?: string | null;
  penalty_rate_pct?: number | null;
  penalty_cap_pct?: number | null;
  penalty_terms?: string | null;
  // Живой бейдж «🚚 под приход» (П6 UI ТЗ) — из аудита событий, не колонка БД.
  supply_arrived_at?: string | null;
  supply_arrived_sku?: string | null;
}

interface ApiStage {
  id: string;
  title: string;
  description?: string;
  color: string;
  count: number;
  sum: number;
  deals: ApiDeal[];
}

function mapDeal(d: ApiDeal): Deal {
  return {
    id: String(d.id),
    number: d.number,
    company: d.counterparty,
    description: d.title,
    // Number(d.amount ?? 0) — симметрично fetchDealDetail; страховка от null/NaN в борде.
    amount: Number(d.amount ?? 0),
    priority: toPriority(d.priority),
    owner: d.owner,
    date: d.deal_date ?? undefined,
    closedDate: d.closed_date ?? undefined,
    nextStep: d.next_step ?? undefined,
    nextStepAt: d.next_step_at ?? undefined,
    starred: d.starred,
    // Сделки 2.0: вероятность/прогноз (SALES-44), история стадий (SALES-43), причина отказа (SALES-40)
    probability: d.probability ?? undefined,
    expectedCloseDate: d.expected_close_date ?? undefined,
    stageChangedAt: d.stage_changed_at ?? undefined,
    lostReasonCode: d.lost_reason_code ?? undefined,
    lostComment: d.lost_comment ?? undefined,
    supplyArrivedAt: d.supply_arrived_at ?? undefined,
    supplyArrivedSku: d.supply_arrived_sku ?? undefined,
  };
}

/** Доска сделок из API; при недоступности бэкенда — fallback на mock.
 * В обоих случаях гарантируем колонку «отказ» (SALES-40) через {@link ensureLostStage}. */
export async function fetchBoardStages(
  roles?: string,
  funnel?: string,
  accessToken?: string,
): Promise<Stage[]> {
  return (await fetchBoardResult(roles, funnel, accessToken)).stages;
}

/** Доска + признак фоллбэка: `demo=true` — backend недоступен, отданы мок-стадии
 * (STAGES из mock-data). `authError=true` — 401/403, не подменяем демо-доской.
 * Страница доски показывает по нему плашку «демо-данные»,
 * чтобы фоллбэк не выглядел как реальная воронка. */
export async function fetchBoardResult(
  roles?: string,
  funnel?: string,
  accessToken?: string,
  devUsername?: string,
  organizationColumns = false,
): Promise<{
  stages: Stage[];
  demo: boolean;
  authError?: boolean;
  organizationColumnsUnavailable?: boolean;
  organizationScopeKey?: string;
  directBoardCreationScope?: DealBoardScope;
}> {
  try {
    const query = new URLSearchParams();
    if (funnel) query.set("funnel", funnel);
    if (organizationColumns) query.set("organization_columns", "true");
    const qs = query.size ? `?${query}` : "";
    const res = await fetch(`${BASE}/sales/board${qs}`, {
      cache: "no-store",
      headers: roleHeaders(roles, accessToken, devUsername),
    });
    if (res.status === 401 || res.status === 403) {
      return { stages: [], demo: false, authError: true };
    }
    if (!res.ok) throw new Error(String(res.status));
    const data = (await res.json()) as {
      stages: ApiStage[];
      organization_columns_version?: number | null;
      organization_scope?: DealBoardScope | null;
      direct_creation_available?: boolean | null;
    };
    let organizationScopeKey: string | undefined;
    let directBoardCreationScope: DealBoardScope | undefined;
    if (organizationColumns) {
      const scope = data.organization_scope;
      if (!scope || !Number.isSafeInteger(scope.organization_id) || scope.organization_id < 1
        || !Number.isSafeInteger(scope.installation_revision) || scope.installation_revision < 1
        || typeof data.organization_columns_version !== "number"
        || !Number.isSafeInteger(data.organization_columns_version) || data.organization_columns_version < 0) {
        return { stages: [], demo: false, organizationColumnsUnavailable: true };
      }
      organizationScopeKey = `${scope.organization_id}/${scope.installation_revision}`;
      if (data.direct_creation_available === true) directBoardCreationScope = scope;
    }
    const stages = data.stages.map((s) => ({
      id: s.id,
      title: s.title,
      description: typeof s.description === "string" ? s.description : "",
      color: s.color,
      count: s.count,
      sum: s.sum,
      deals: s.deals.map(mapDeal),
    }));
    return {
      demo: false,
      ...(organizationScopeKey ? { organizationScopeKey } : {}),
      ...(directBoardCreationScope ? { directBoardCreationScope } : {}),
      stages: organizationColumns ? stages : ensureLostStage(stages),
    };
  } catch {
    if (organizationColumns) return { stages: [], demo: false, organizationColumnsUnavailable: true };
    return { stages: ensureLostStage(STAGES), demo: true };
  }
}

/** Стадия воронки из редактора (бэк sales.stage) — полный ряд для CRUD. */
export interface StageRow {
  code: string;
  title: string;
  description?: string;
  sort_order: number;
  probability: number;
  kind: "normal" | "won" | "cond_lost" | "lost";
  color: string;
  is_active: boolean;
  funnel: string;
}

/** Воронка sales (мульти-воронки): код + титул + счётчик активных сделок. */
export interface FunnelRow {
  code: string;
  title: string;
  active_deals: number;
}

/** Сводка «передано в исполнение» по выигранной сделке (П10 ТЗ). */
export interface DealHandoff {
  deal_id: number;
  number: string;
  counterparty: string;
  amount: number;
  owner: string;
  funnel: string;
  items: { sku_code: string; title: string; qty: number }[];
  gross_profit: number | null;
  handed_off_at: string | null;
}

/** Прочитать handoff-сводку по сделке; null — событие ещё не эмитнуто. */
export async function fetchDealHandoff(dealId: string): Promise<DealHandoff | null> {
  try {
    const res = await fetch(`/api/sales/deals/${encodeURIComponent(dealId)}/handoff`, {
      cache: "no-store",
    });
    if (!res.ok) return null;
    const body = await res.json();
    return body as DealHandoff | null;
  } catch {
    return null;
  }
}

export type PlanStatus = "draft" | "pending_approval" | "approved" | "rejected";

/** Личный план показателя продавца (PlanTarget). */
export interface PlanRow {
  id: number;
  owner_id: number;
  metric: string;
  period_type: "day" | "week" | "month" | "quarter" | "year";
  period_key: string;
  target: number;
  status: PlanStatus;
  approved_by: string | null;
  approved_at: string | null;
}

/** Прочитать планы по фильтрам (полная страница плана). */
export async function fetchPlans(params: {
  owner_id?: number;
  period_type?: string;
  period_key?: string;
}): Promise<PlanRow[]> {
  try {
    const qs = new URLSearchParams();
    if (params.owner_id != null) qs.set("owner_id", String(params.owner_id));
    if (params.period_type) qs.set("period_type", params.period_type);
    if (params.period_key) qs.set("period_key", params.period_key);
    const res = await fetch(`/api/sales/plans?${qs.toString()}`, { cache: "no-store" });
    if (!res.ok) throw new Error(String(res.status));
    return (await res.json()) as PlanRow[];
  } catch {
    return [];
  }
}

/** Поставить/изменить draft план по (owner, metric, period). */
export async function upsertPlan(input: Omit<PlanRow, "id" | "status" | "approved_by" | "approved_at">): Promise<PlanRow | null> {
  try {
    const res = await fetch("/api/sales/plans", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(input),
    });
    if (!res.ok) return null;
    return (await res.json()) as PlanRow;
  } catch {
    return null;
  }
}

export async function submitPlan(planId: number): Promise<boolean> {
  try {
    const res = await fetch(`/api/sales/plans/${planId}/submit`, { method: "POST" });
    return res.ok;
  } catch {
    return false;
  }
}

export async function decidePlan(planId: number, approved: boolean, comment?: string): Promise<boolean> {
  try {
    const res = await fetch(`/api/sales/plans/${planId}/decide`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ approved, comment }),
    });
    return res.ok;
  } catch {
    return false;
  }
}

/** Список воронок sales для переключателя на доске (клиент, через /api-прокси). */
export async function fetchFunnels(): Promise<FunnelRow[]> {
  try {
    const res = await fetch("/api/sales/funnels", { cache: "no-store" });
    if (!res.ok) throw new Error(String(res.status));
    return (await res.json()) as FunnelRow[];
  } catch {
    return [];
  }
}

/** То же для SSR (page.tsx «Все вместе»): относительный `/api/...` на сервере не работает —
 * ходим на BASE напрямую с ручным пробросом роли (как fetchBoardResult/fetchKpis). */
export async function fetchFunnelsServer(roles?: string, accessToken?: string, devUsername?: string): Promise<FunnelRow[]> {
  try {
    const res = await fetch(`${BASE}/sales/funnels`, {
      cache: "no-store",
      headers: roleHeaders(roles, accessToken, devUsername),
    });
    if (!res.ok) throw new Error(String(res.status));
    return (await res.json()) as FunnelRow[];
  } catch {
    return [];
  }
}

/** Создать стадию (редактор стадий). */
export async function createStage(input: StageRow): Promise<boolean> {
  try {
    const res = await fetch("/api/sales/stages", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(input),
    });
    return res.ok;
  } catch {
    return false;
  }
}

/** Частично обновить стадию (имя/порядок/вероятность/тип/цвет/активность). */
export async function updateStage(code: string, patch: Partial<StageRow>): Promise<boolean> {
  try {
    const res = await fetch(`/api/sales/stages/${encodeURIComponent(code)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    return res.ok;
  } catch {
    return false;
  }
}

/** Удалить стадию; 409 (с detail), если в стадии есть сделки. */
export async function deleteStage(code: string): Promise<{ ok: boolean; detail?: string }> {
  try {
    const res = await fetch(`/api/sales/stages/${encodeURIComponent(code)}`, { method: "DELETE" });
    if (res.ok) return { ok: true };
    const body = (await res.json().catch(() => ({}))) as { detail?: string };
    return { ok: false, detail: body.detail };
  } catch {
    return { ok: false };
  }
}

/** Активная стадия сделки для DealDetail: idx прогрессии + заголовок (канон) +
 *  «дней в стадии»/«протухает» (SALES-43, из stage_changed_at). undefined — нет канон-стадии. */
function dealStage(
  stageId: string,
  stageChangedAt?: string | null,
  metadata?: (SalesStage & { kind?: "normal" | "won" | "cond_lost" | "lost" }) | null,
  stages?: SalesStage[],
): DealDetail["stage"] {
  const s = metadata === undefined ? STAGE_BY_ID[stageId] : metadata;
  if (!s || s.id !== stageId) return undefined;
  const days = daysInStage(stageChangedAt ?? undefined, Date.now());
  const kind = metadata?.kind;
  return {
    idx: stages ? stages.findIndex((stage) => stage.id === stageId) : progressionIndex(stageId),
    id: stageId,
    title: s.title,
    ...(kind === "normal" || kind === "won" || kind === "cond_lost" || kind === "lost" ? { kind } : {}),
    ...(metadata ? { color: s.color } : {}),
    daysInStage: days ?? undefined,
    isStale: days != null && days >= STUCK_DAYS && !TERMINAL_STAGES.has(stageId),
  };
}

/** Недоступная карточка остаётся недоступной, без подмены демо-данными. */
export async function fetchDealDetail(
  id: string,
  roles?: string,
  accessToken?: string,
  devUsername?: string,
): Promise<DealDetail | null> {
  try {
    const res = await fetch(`${BASE}/sales/deals/${id}`, {
      cache: "no-store",
      headers: roleHeaders(roles, accessToken, devUsername),
    });
    if (!res.ok) throw new Error(String(res.status));
    const d = (await res.json()) as ApiDeal & {
      funnel?: string;
      stage_entered_at?: string | null;
      stage_info?: (SalesStage & { kind?: "normal" | "won" | "cond_lost" | "lost" }) | null;
      active_stages?: (SalesStage & { kind: "normal" | "won" | "cond_lost" | "lost" })[];
      card_rules?: DealDetail["cardRules"];
      card_edit_token?: string;
      next_step_task?: { id: number; fingerprint?: string | null } | null;
      items?: { title: string; last_price: number | null; min_price: number | null }[];
      counterparty_ref?: {
        id: number;
        name: string;
        unp: string | null;
        sources: string[];
        is_active: boolean;
        merged_into_id: number | null;
      } | null;
    };
    const cp = d.counterparty_ref;
    const isTender = d.funnel === "tenders";
    const tenderStages = isTender
      ? d.active_stages?.filter((stage) => stage.kind === "normal" || stage.kind === "won") ?? []
      : undefined;
    // Бэкенд хранит naive UTC; полная SSR-карточка показывает явное время организации.
    const stepAt = d.next_step_at
      ? new Date(/(?:Z|[+-]\d{2}:\d{2})$/i.test(d.next_step_at) ? d.next_step_at : `${d.next_step_at}Z`)
      : null;
    return {
      number: d.number,
      funnelCode: d.funnel,
      tenderStages,
      cardRules: d.card_rules,
      cardEditToken: typeof d.card_edit_token === "string" && /^[0-9a-f]{64}$/.test(d.card_edit_token)
        ? d.card_edit_token : undefined,
      company: d.counterparty,
      // Контрагент из MDM (резолв по имени на бэке): id/УНП/источники для <SourceTag> и
      // связанных блоков. None с бэка → undefined → honest-empty (нет в витрине).
      counterparty: cp
        ? {
            id: cp.id,
            unp: cp.unp ?? undefined,
            sourceSystem: (["erp", "1c", "bitrix"] as const).find((s) => cp.sources.includes(s)),
            isGolden: cp.is_active && cp.merged_into_id == null,
            mergedIntoId: cp.merged_into_id ?? undefined,
          }
        : undefined,
      description: d.title,
      editToken: typeof d.edit_token === "string" && /^[0-9a-f]{64}$/.test(d.edit_token) ? d.edit_token : undefined,
      // Number(d.amount ?? 0) — на пустой/null сделке formatByn не нарисует «NaN BYN».
      amount: Number(d.amount ?? 0),
      priority: toPriority(d.priority),
      nextStep: d.next_step ?? "",
      nextStepAt: d.next_step_at ?? undefined,
      nextStepTask: d.next_step_task && Number.isSafeInteger(d.next_step_task.id) && d.next_step_task.id > 0
        ? { id: d.next_step_task.id, fingerprint: d.next_step_task.fingerprint ?? null } : undefined,
      contact: d.owner || "",
      datetime: stepAt && Number.isFinite(stepAt.getTime())
        ? `${stepAt.toLocaleString("ru-RU", {
            timeZone: "Europe/Minsk", day: "2-digit", month: "2-digit", year: "numeric",
            hour: "2-digit", minute: "2-digit",
          })} (Минск)`
        : "",
      // позиции номенклатуры с ценами клиенту (Price Engine); сообщения — отдельный блок
      itemsTitle: "Номенклатура",
      items: (d.items ?? []).map((i) => ({
        title: i.title,
        lastPrice: i.last_price ?? undefined,
        minPrice: i.min_price ?? undefined,
      })),
      messages: [],
      focus: d.focus,
      starred: d.starred,
      dealDate: d.deal_date ?? "",
      // Активная стадия из бэка: idx прогрессии + заголовок (канон sales-stages.ts) +
      // «дней в стадии»/«протухает» (SALES-43) из stage_changed_at.
      stage: isTender
        ? dealStage(d.stage, d.stage_entered_at ?? d.stage_changed_at, d.stage_info, tenderStages)
        : dealStage(d.stage, d.stage_changed_at, d.stage_info),
      // Вероятность/прогноз (SALES-44): явный override; нет — UI возьмёт дефолт по стадии.
      probability: d.probability ?? undefined,
      expectedCloseDate: d.expected_close_date ?? undefined,
      // Причина отказа (SALES-40) — бэк отдаёт в DealRead, detail её раньше ронял.
      lostReasonCode: d.lost_reason_code ?? undefined,
      lostComment: d.lost_comment ?? undefined,
      // Крайняя дата отгрузки + штраф за опоздание (дата уходит в закупки).
      shipDeadline: d.ship_deadline ?? undefined,
      penaltyRatePct: d.penalty_rate_pct ?? undefined,
      penaltyCapPct: d.penalty_cap_pct ?? undefined,
      penaltyTerms: d.penalty_terms ?? undefined,
    };
  } catch {
    return null;
  }
}

export interface DealInput {
  crm_client_id?: number;
  number: string;
  title: string;
  counterparty: string;
  amount: number;
  priority: string;
  stage: string;
  owner: string;
  /** Канонический владелец сделки. Передавать можно только ID из CRM-реестра. */
  owner_id?: number | null;
  next_step?: string;
  next_step_at?: string;
}

export type DealBoardScope = { organization_id: number; installation_revision: number };
type BoardDealCreationContext = DealBoardScope & { request_key: string };

export type LinkedCrmClient = {
  id: number;
  name: string;
  owner_id: number;
  counterparty_id: number;
};

/** Resolve a visible MDM counterparty to the owner's CRM relationship before creating a deal. */
export async function linkCrmClientToCounterparty(
  counterpartyId: number, requestKey: string, ownerId?: number,
): Promise<LinkedCrmClient | null> {
  if (!Number.isSafeInteger(counterpartyId) || counterpartyId <= 0) return null;
  try {
    const response = await fetch("/api/sales/clients", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ counterparty_id: counterpartyId, request_key: requestKey,
        ...(ownerId ? { owner_id: ownerId } : {}) }),
    });
    if (!response.ok) return null;
    const value: unknown = await response.json();
    if (!value || typeof value !== "object") return null;
    const client = value as Record<string, unknown>;
    if (client.source !== "crm" || !Number.isSafeInteger(client.id) || (client.id as number) <= 0
      || typeof client.name !== "string" || !client.name.trim()
      || !Number.isSafeInteger(client.owner_id) || (client.owner_id as number) <= 0
      || client.counterparty_id !== counterpartyId) return null;
    return {
      id: client.id as number,
      name: client.name,
      owner_id: client.owner_id as number,
      counterparty_id: counterpartyId,
    };
  } catch {
    return null;
  }
}

/** Минимальная запись CRM-реестра, безопасная для выбора владельца сделки. */
export interface CrmStaffMember {
  employee_id: number;
  full_name: string;
  department: string;
  employee_status: string | null;
  user_status: string | null;
  role: string | null;
  allowed_roles: { slug: string }[];
}

const CRM_OWNER_ROLES = new Set(["sales_head", "sales", "sales_cli"]);

/** Строгий клиентский предикат: неизвестный статус/роль не становятся кандидатом владельца. */
export function isActiveCrmOwner(value: unknown): value is CrmStaffMember {
  if (!value || typeof value !== "object") return false;
  const staff = value as Partial<CrmStaffMember>;
  return Number.isInteger(staff.employee_id)
    && (staff.employee_id as number) > 0
    && typeof staff.full_name === "string"
    && staff.full_name.trim().length > 0
    && staff.department === "Продажи"
    && staff.employee_status === "active"
    && staff.user_status === "active"
    && typeof staff.role === "string"
    && CRM_OWNER_ROLES.has(staff.role)
    && Array.isArray(staff.allowed_roles)
    && staff.allowed_roles.some((option) => option && typeof option.slug === "string" && option.slug === staff.role);
}

/** Реестр доступен только супер-ролям на сервере; дополнительно отбрасываем небезопасные строки. */
export async function fetchCrmStaff(): Promise<CrmStaffMember[]> {
  try {
    const res = await fetch("/api/system/users/crm-staff", { cache: "no-store" });
    if (!res.ok) return [];
    const body: unknown = await res.json();
    return Array.isArray(body) ? body.filter(isActiveCrmOwner) : [];
  } catch {
    return [];
  }
}

export interface SkuOption {
  id: number;
  code: string;
  title: string;
  unit: string;
  category_id?: number | null;
  category_name?: string | null;
  category_path?: { id: number; name: string }[];
  voltage_v?: number | null;
  capacity_ah?: number | null;
}

export interface SkuCatalogResult {
  items: SkuOption[];
  unitlessCount: number;
}

export interface DealItemFull {
  id: number;
  sku_id: number;
  code: string;
  title: string;
  unit: string;
  qty: number;
  /** Согласованная цена строки. Отсутствие на старом backend также означает неизвестную цену. */
  unit_price?: number | null;
  last_price: number | null;
  min_price: number | null;
  /** Отпечаток текущих количества и цены для защиты от параллельного изменения. */
  edit_token?: string;
  /** Точный выбранный прайс каталога; отсутствует у legacy-строк. */
  catalog_price?: DealItemCatalogPrice;
  /** Сохранённое распределение по подтверждённым источникам WMS; отсутствует у legacy-строк. */
  origin_selection?: DealItemOriginSelection;
}

export interface DealItemOriginSlice {
  source_movement_id: number;
  receipt_line_id: number;
  qty: string;
}

export interface DealItemOriginMetadataRow {
  source_movement_id: number;
  receipt_line_id: number;
  receipt_id: number;
  receipt_number: string;
  batch_ref: string | null;
  qc_decided_at: string | null;
}

export interface DealItemOriginWarehouse {
  warehouse_id: number;
  warehouse: string;
  warehouse_title: string;
  qty: string;
  origin_choices_digest: string;
  origin_slices: DealItemOriginSlice[];
  metadata_rows: DealItemOriginMetadataRow[];
}

export interface DealItemOriginSnapshot {
  schema_version: 1;
  organization_id: number;
  installation_revision: number;
  sku_id: number;
  sku_code: string;
  qty: string;
  warehouses: DealItemOriginWarehouse[];
}

export interface DealItemOriginSelection {
  snapshot: DealItemOriginSnapshot;
  selection_digest: string;
  state: "selected" | "stale_quantity";
}

/** Сохранённые факты выбранной версии каталожной цены; суммы передаются строками. */
export interface DealItemCatalogPrice {
  version_id: number;
  content_digest: string;
  revision: number;
  organization_id: number;
  sku_id: number;
  currency: string;
  effective_from: string;
  selected_on: string;
  state: "active";
  gross_unit: string;
  vat_rate: string;
  vat_basis: string;
  source_evidence: string;
  algorithm: "gross_net_first_half_up_v1";
  net: string;
  tax: string;
  total: string;
}

/** Справочник номенклатуры для подбора (клиент, через /api). */
export class SkuCatalogError extends Error {
  constructor(readonly code: "auth" | "forbidden" | "unavailable" | "invalid") {
    super({
      auth: "Сеанс завершён. Войдите снова, чтобы загрузить каталог.",
      forbidden: "Нет доступа к каталогу. Обратитесь к администратору.",
      unavailable: "Не удалось загрузить каталог. Попробуйте ещё раз.",
      invalid: "Не удалось прочитать каталог. Попробуйте ещё раз.",
    }[code]);
    this.name = "SkuCatalogError";
  }
}

export async function fetchSkuCatalog(forPicker = true): Promise<SkuCatalogResult> {
  let res: Response;
  try {
    const qs = forPicker ? "?for_picker=1" : "";
    res = await fetch(`/api/sales/skus${qs}`, { cache: "no-store" });
  } catch {
    throw new SkuCatalogError("unavailable");
  }
  if (res.status === 401) throw new SkuCatalogError("auth");
  if (res.status === 403) throw new SkuCatalogError("forbidden");
  if (!res.ok) throw new SkuCatalogError("unavailable");
  let data: unknown;
  try { data = await res.json(); } catch { throw new SkuCatalogError("invalid"); }
  if (!Array.isArray(data) || !data.every((row: unknown) => {
    if (!row || typeof row !== "object") return false;
    const sku = row as Record<string, unknown>;
    return typeof sku.id === "number" && Number.isSafeInteger(sku.id) && sku.id > 0
      && typeof sku.code === "string" && sku.code.trim().length > 0
      && typeof sku.title === "string" && sku.title.trim().length > 0
      && typeof sku.unit === "string";
  })) throw new SkuCatalogError("invalid");
  const items: SkuOption[] = [];
  let unitlessCount = 0;
  for (const row of data as SkuOption[]) {
    // Match Python str.isspace plus JavaScript trim without rewriting the stored unit.
    if (/^[\s\u001c-\u001f\u0085]*$/u.test(row.unit)) {
      unitlessCount += 1;
      continue;
    }
    items.push(row);
  }
  return { items, unitlessCount };
}

/** Справочник номенклатуры для подбора (клиент, через /api). */
export async function fetchSkus(forPicker = true): Promise<SkuOption[]> {
  try {
    const qs = forPicker ? "?for_picker=1" : "";
    const res = await fetch(`/api/sales/skus${qs}`, { cache: "no-store" });
    if (!res.ok) return [];
    return (await res.json()) as SkuOption[];
  } catch {
    return [];
  }
}

/** Строка остатка/цены по складу (demo-зеркало 1С, владелец — integrations). */
export interface StockRow {
  sku_code: string;
  warehouse: string;
  qty_available: number;
  qty_reserved: number;
  qty_forecast: number; // «в пути» / прогноз прихода
  price: number;
  cost?: number | null; // себестоимость из 1С (для маржи «в наличии»); null — не дана
}

/** Остатки и цены по складам (для подбора товара со склада в окне звонка). */
export async function fetchStock(): Promise<StockRow[]> {
  try {
    const res = await fetch("/api/integrations/1c/stock", { cache: "no-store" });
    if (!res.ok) return [];
    return (await res.json()) as StockRow[];
  } catch {
    return [];
  }
}

/**
 * Зафиксировать котировку цены SKU клиенту (Price Engine, POST /prices).
 * История last/min по (sku_code, counterparty); согласованная цена хранится в самой позиции.
 */
export async function createPriceQuote(
  skuCode: string,
  counterparty: string,
  price: number,
): Promise<boolean> {
  try {
    const res = await fetch("/api/sales/prices", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sku_code: skuCode, counterparty, price }),
    });
    return res.ok;
  } catch {
    return false;
  }
}

/** Позиции номенклатуры сделки (с ценами клиенту). */
export async function fetchDealItems(dealId: string): Promise<DealItemFull[]> {
  try {
    const res = await fetch(`/api/sales/deals/${dealId}/items`, { cache: "no-store" });
    if (!res.ok) return [];
    return (await res.json()) as DealItemFull[];
  } catch {
    return [];
  }
}

/** Позиции последней сделки того же контрагента — «повторить прошлый заказ»
 * (honest empty [], если предыдущих заказов нет — не 404). */
export async function fetchLastOrder(dealId: string): Promise<DealItemFull[]> {
  try {
    const res = await fetch(`/api/sales/deals/${dealId}/repeat-last-order`, { cache: "no-store" });
    if (!res.ok) return [];
    return (await res.json()) as DealItemFull[];
  } catch {
    return [];
  }
}

/** Добавить позицию в сделку. */
export async function addDealItem(dealId: string, skuId: number, qty: number, unitPrice?: number | null, requestKey?: string): Promise<boolean> {
  try {
    const res = await fetch(`/api/sales/deals/${dealId}/items`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sku_id: skuId, qty, unit_price: unitPrice, request_key: requestKey }),
    });
    return res.ok;
  } catch {
    return false;
  }
}

/** Изменить количество и при явной передаче — согласованную цену позиции. */
export async function updateDealItem(itemId: number, qty: number, unitPrice?: number | null): Promise<boolean> {
  try {
    const res = await fetch(`/api/sales/deal-items/${itemId}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ qty, unit_price: unitPrice }),
    });
    return res.ok;
  } catch {
    return false;
  }
}

/** Удалить позицию из сделки. */
export async function deleteDealItem(itemId: number): Promise<boolean> {
  try {
    const res = await fetch(`/api/sales/deal-items/${itemId}`, { method: "DELETE" });
    return res.ok;
  } catch {
    return false;
  }
}

export type DealItemWriteResult = "saved" | "conflict" | "unconfirmed";

/** Успехом считаем только ответ сервера на запись именно показанной редакции строки. */
export async function updateDealItemIfCurrent(itemId: number, qty: number, unitPrice: number | null,
  editToken: string): Promise<DealItemWriteResult> {
  try {
    const res = await fetch(`/api/sales/deal-items/${itemId}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ qty, unit_price: unitPrice, expected_edit_token: editToken }),
    });
    if (res.status === 409) return "conflict";
    return res.ok ? "saved" : "unconfirmed";
  } catch {
    return "unconfirmed";
  }
}

export async function deleteDealItemIfCurrent(itemId: number, editToken: string): Promise<DealItemWriteResult> {
  try {
    const res = await fetch(`/api/sales/deal-items/${itemId}`, {
      method: "DELETE", headers: { "If-Match": editToken },
    });
    if (res.status === 409) return "conflict";
    return res.ok ? "saved" : "unconfirmed";
  } catch {
    return "unconfirmed";
  }
}

// --- Задачи по сделке (SALES-41) ---

export interface DealTaskView {
  id: number;
  deal_id: number | null;
  title: string;
  kind: string;
  description?: string | null;
  description_in_bbcode?: boolean | null;
  source_responsible_id?: string | null;
  source_status_code?: string | null;
  assignee_id: number | null;
  due_at: string | null;
  status: string; // open | in_progress | awaiting_control | postponed | done | declined; manual canceled remains possible
  result: string | null;
  overdue: boolean;
  imported?: boolean;
  crm_links?: Array<{ ordinal: number; deal_id: number | null }>;
  hidden_link_count?: number;
}

/** Задачи сделки (открытые — первыми; overdue — флаг просрочки). */
export async function fetchDealTasks(dealId: string): Promise<DealTaskView[]> {
  const res = await fetch(`/api/sales/deals/${encodeURIComponent(dealId)}/tasks`, { cache: "no-store" });
  if (!res.ok) throw new Error(`Task list HTTP ${res.status}`);
  const rows: unknown = await res.json();
  if (!Array.isArray(rows)) throw new Error("Invalid task list");
  return rows as DealTaskView[];
}

/** Общий список CRM, включая задачи без сделки; пустая страница отличается от ошибки. */
export async function fetchAllCrmTasks(offset: number, limit = 50): Promise<DealTaskView[]> {
  const res = await fetch(`/api/sales/tasks?limit=${limit}&offset=${offset}`, { cache: "no-store" });
  if (!res.ok) throw new Error(`Task list HTTP ${res.status}`);
  const rows: unknown = await res.json();
  if (!Array.isArray(rows)) throw new Error("Invalid task list");
  return rows as DealTaskView[];
}

/** Поставить задачу по сделке. */
export async function createDealTask(
  dealId: string,
  task: { title: string; kind?: string; due_at?: string | null },
): Promise<boolean> {
  try {
    const res = await fetch(`/api/sales/deals/${dealId}/tasks`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(task),
    });
    return res.ok;
  } catch {
    return false;
  }
}

/** Отметить задачу выполненной. */
export async function completeDealTask(taskId: number, result?: string): Promise<boolean> {
  try {
    const res = await fetch(`/api/sales/tasks/${taskId}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ status: "done", result: result ?? "" }),
    });
    return res.ok;
  } catch {
    return false;
  }
}

export type ContactTarget = string | { clientId: number };

function contactUrl(target: ContactTarget) {
  return typeof target === "string" ? `/api/sales/deals/${target}/contacts` : `/api/sales/clients/${target.clientId}/contacts`;
}

export interface DealContact {
  crm_client_id?: number;
  id: number;
  full_name: string;
  phone: string | null;
  email: string | null;
  is_primary: boolean;
  deal_position?: number | null;
  deal_is_primary?: boolean | null;
}

export type FetchContactsResult =
  | { status: "ok"; data: DealContact[] }
  | { status: "http_error"; httpStatus: number }
  | { status: "network_error" }
  | { status: "malformed_response" };

function isDealContact(value: unknown): value is DealContact {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const contact = value as Record<string, unknown>;
  return typeof contact.id === "number"
    && Number.isSafeInteger(contact.id)
    && contact.id > 0
    && (contact.crm_client_id === undefined || (typeof contact.crm_client_id === "number" && Number.isSafeInteger(contact.crm_client_id) && contact.crm_client_id > 0))
    && typeof contact.full_name === "string"
    && (typeof contact.phone === "string" || contact.phone === null)
    && (typeof contact.email === "string" || contact.email === null)
    && typeof contact.is_primary === "boolean"
    && (contact.deal_position === undefined || contact.deal_position === null
      || (typeof contact.deal_position === "number" && Number.isSafeInteger(contact.deal_position) && contact.deal_position >= 0))
    && (contact.deal_is_primary === undefined || contact.deal_is_primary === null
      || typeof contact.deal_is_primary === "boolean");
}

function isDealContactList(value: unknown): value is DealContact[] {
  return Array.isArray(value) && value.every(isDealContact);
}

/** Контакты контрагента сделки с различимым результатом загрузки. */
export async function fetchContactsResult(dealId: ContactTarget): Promise<FetchContactsResult> {
  try {
    const res = await fetch(contactUrl(dealId), { cache: "no-store" });
    if (!res.ok) return { status: "http_error", httpStatus: res.status };
    let data: unknown;
    try {
      data = await res.json();
    } catch {
      return { status: "malformed_response" };
    }
    return isDealContactList(data) && (typeof dealId === "string" || data.every((contact) => contact.crm_client_id === dealId.clientId))
      ? { status: "ok", data }
      : { status: "malformed_response" };
  } catch {
    return { status: "network_error" };
  }
}

/** Legacy wrapper: channels and older callers still receive an array. */
export async function fetchContacts(dealId: string): Promise<DealContact[]> {
  const result = await fetchContactsResult(dealId);
  return result.status === "ok" ? result.data : [];
}

/** Добавить контакт контрагенту сделки. */
export async function addContact(
  dealId: ContactTarget,
  contact: { full_name: string; phone?: string; email?: string; is_primary?: boolean; request_key?: string },
): Promise<boolean> {
  try {
    const res = await fetch(contactUrl(dealId), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(contact),
    });
    return res.ok;
  } catch {
    return false;
  }
}

/** Назначить контакт основным. */
export async function setPrimaryContact(contactId: number, clientId?: number): Promise<boolean> {
  try {
    const res = await fetch(clientId === undefined ? `/api/sales/contacts/${contactId}/primary` : `/api/sales/clients/${clientId}/contacts/${contactId}/primary`, { method: "PATCH" });
    return res.ok;
  } catch {
    return false;
  }
}

export interface ChatItem {
  deal_id: number;
  message_id?: number;
  number: string;
  company: string;
  last_text: string;
  channel: string;
  direction: string;
  unread?: number;
  created_at?: string | null;
}

/** Диалоги для панели «Чаты и дела» (сделки с последним сообщением). */
export async function fetchChats(): Promise<ChatItem[] | null> {
  try {
    const res = await fetch("/api/sales/chats", { cache: "no-store" });
    if (!res.ok) return null;
    const data: unknown = await res.json();
    if (!Array.isArray(data) || !data.every((item: unknown) => {
      if (!item || typeof item !== "object") return false;
      const chat = item as Partial<ChatItem>;
      return Number.isSafeInteger(chat.deal_id) && Number(chat.deal_id) > 0
        && typeof chat.number === "string" && typeof chat.company === "string"
        && typeof chat.last_text === "string" && typeof chat.channel === "string"
        && typeof chat.direction === "string"
        && (chat.message_id === undefined || (
          Number.isInteger(chat.message_id) && chat.message_id > 0 && chat.message_id <= 2_147_483_647
        ))
        && (chat.unread === undefined || (Number.isSafeInteger(chat.unread) && chat.unread >= 0));
    })) return null;
    return data as ChatItem[];
  } catch {
    return null;
  }
}

export interface SystemEvent {
  id: number;
  event_type: string;
  created_at: string;
  processed: boolean;
}

/** Последние доменные события (для уведомлений в шапке). */
export async function fetchEvents(): Promise<SystemEvent[]> {
  try {
    const res = await fetch("/api/system/events", { cache: "no-store" });
    if (!res.ok) return [];
    return (await res.json()) as SystemEvent[];
  } catch {
    return [];
  }
}

export interface RegistryInfo {
  unp: string;
  name: string;
  address: string;
  status: string;
  short_name?: string | null;
  status_code?: string | null;
  registered_at?: string | null;
  closed_at?: string | null;
  source: "mns_grp" | "demo";
  source_url: string | null;
  fetched_at: string;
}

const REGISTRY_ERRORS = {
  bad_input: "УНП — 9 цифр",
  not_found: "По УНП ничего не найдено",
  unauthenticated: "Войдите в систему для поиска по УНП",
  forbidden: "Нет доступа к поиску по УНП",
  unconfigured: "Реестр МНС не подключён",
  timeout: "Реестр МНС не ответил вовремя. Повторите запрос позже",
  unreachable: "Реестр МНС недоступен. Повторите запрос позже",
  unavailable: "Поиск по УНП временно недоступен",
  rate_limited: "Слишком много запросов к реестру МНС. Повторите позже",
  upstream_access_denied: "Источник МНС отклонил доступ",
  upstream_error: "Ошибка сервиса МНС. Повторите запрос позже",
  invalid_upstream: "Реестр вернул некорректные данные. Реквизиты не применены",
  network_error: "Не удалось связаться с сервером. Проверьте подключение",
} as const;

type RegistryFailure = keyof typeof REGISTRY_ERRORS;
export type RegistryLookupResult =
  | { status: "found"; data: RegistryInfo }
  | { status: RegistryFailure; message: string; retryAfter?: number };

/** Строгий результат для интерфейсов. Ошибка сервиса не превращается в not_found. */
export async function lookupCounterpartyResult(unp: string): Promise<RegistryLookupResult> {
  const clean = unp.trim();
  const failure = (status: RegistryFailure): RegistryLookupResult => ({ status, message: REGISTRY_ERRORS[status] });
  if (!/^[0-9]{9}$/.test(clean)) return failure("bad_input");
  let res: Response;
  try {
    res = await fetch(`/api/integrations/egr/${encodeURIComponent(clean)}`, { cache: "no-store" });
  } catch {
    return failure("network_error");
  }
  let body: unknown;
  try { body = await res.json(); } catch { body = null; }
  if (!res.ok) {
    if (res.status === 401) return failure("unauthenticated");
    if (res.status === 403) return failure("forbidden");
    if (res.status === 404) return failure("not_found");
    if (res.status === 422) return failure("bad_input");
    if (res.status === 429) {
      const retry = res.headers.get("retry-after") ?? "";
      const retryAfter = /^[0-9]{1,9}$/.test(retry) ? Math.min(300, Math.max(1, Number(retry))) : undefined;
      return { status: "rate_limited", message: REGISTRY_ERRORS.rate_limited, retryAfter };
    }
    const code = (body as { detail?: { code?: unknown } } | null)?.detail?.code;
    if (res.status === 503) {
      return failure(code === "timeout" || code === "unreachable" || code === "unconfigured" ? code : "unavailable");
    }
    return failure(code === "invalid_upstream" || code === "upstream_access_denied" ? code : "upstream_error");
  }
  if (!body || typeof body !== "object" || Array.isArray(body)) return failure("invalid_upstream");
  const data = body as RegistryInfo;
  if (data.unp !== clean || typeof data.name !== "string" || !data.name.trim()
    || typeof data.address !== "string" || typeof data.status !== "string"
    || (data.source !== "demo" && data.source !== "mns_grp")
    || (data.source === "demo" ? data.source_url !== null : typeof data.source_url !== "string")
    || typeof data.fetched_at !== "string" || !/(Z|\+00:00)$/.test(data.fetched_at)
    || !Number.isFinite(Date.parse(data.fetched_at))) return failure("invalid_upstream");
  return { status: "found", data };
}

/** Совместимый wrapper для необязательного обогащения старых потребителей. */
export async function lookupCounterparty(unp: string): Promise<RegistryInfo | null> {
  const result = await lookupCounterpartyResult(unp);
  return result.status === "found" ? result.data : null;
}

const CREATE_STAGE_FIELD_LABELS = new Map([
  ["contact", "контакт клиента"],
  ["need", "потребность клиента в поле «Описание»"],
  ["invoice", "выпущенный счёт по сделке"],
  ["contract", "выпущенный договор по сделке"],
  ["invoice_contract_link", "связь действующих версий счёта и договора"],
  ["next_step", "следующий шаг"],
  ["next_step_at", "актуальная дата следующего шага"],
  ["meeting_task", "предстоящую встречу по сделке"],
  ["tender_submission", "факт подачи заявки"],
]);

/** Создать сделку (клиентский вызов через прокси /api). */
export async function createDeal(
  input: DealInput, onStageValidation?: (message: string) => void, boardScope?: BoardDealCreationContext,
  onBoardRejection?: (status: number, code?: string) => void,
): Promise<Deal | null> {
  try {
    const res = await fetch("/api/sales/deals", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(boardScope ? { ...input, board_scope: boardScope } : input),
    });
    if (!res.ok) {
      if (boardScope || (onStageValidation && res.status === 422)) {
        const detail = (await res.json().catch(() => null))?.detail;
        if (boardScope && res.status >= 400 && res.status < 500 && ![408, 425, 429].includes(res.status)) {
          onBoardRejection?.(res.status, typeof detail?.code === "string" ? detail.code : undefined);
        }
        if (!onStageValidation) return null;
        const missing = detail?.missing;
        if (res.status === 422 && detail?.code === "crm_stage_fields_required"
          && Array.isArray(missing) && missing.length > 0 && missing.length <= CREATE_STAGE_FIELD_LABELS.size
          && missing.every((field) => CREATE_STAGE_FIELD_LABELS.has(field))) {
          onStageValidation(`Для создания на этой стадии заполните: ${missing.map((field) => CREATE_STAGE_FIELD_LABELS.get(field)).join(", ")}.`);
        } else if (typeof detail?.message === "string" && (
          (res.status === 422 && ["crm_deal_rule_fields_required", "crm_deal_identity_required", "crm_custom_value_invalid"].includes(detail.code))
          || (boardScope && detail.code === "board_deal_number_taken")
        )) {
          const message = detail.message.trim();
          if (message) onStageValidation(detail.code === "crm_deal_rule_fields_required"
            ? `${message.replace(/\.$/, "")}. Создайте сделку на первом этапе и заполните обязательные поля в карточке.`
            : message);
        } else if (typeof detail === "string" && (boardScope || detail === "Филиал не принадлежит выбранному активному контрагенту")) {
          onStageValidation(detail);
        }
      }
      return null;
    }
    const created = (await res.json()) as ApiDeal;
    if (boardScope && (!Number.isSafeInteger(created?.id) || created.id <= 0 || created.number !== input.number)) {
      throw new Error("Deal creation response was not confirmed");
    }
    return mapDeal(created);
  } catch {
    if (boardScope) onStageValidation?.("Ответ о сохранении не получен. Повторите с теми же данными, чтобы подтвердить результат.");
    return null;
  }
}

/** Сменить стадию сделки (drag&drop). */
export async function updateDealStage(id: string, stage: string): Promise<boolean> {
  try {
    const res = await fetch(`/api/sales/deals/${id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ stage }),
    });
    return res.ok;
  } catch {
    return false;
  }
}

export function parseDealTransitionSnapshot(raw: unknown, id: string): DealTransitionSnapshot | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw) || !/^[1-9]\d*$/.test(id)) return null;
  const row = raw as Record<string, unknown>;
  if (row.id !== Number(id) || typeof row.funnel !== "string" || !row.funnel
    || typeof row.stage !== "string" || !row.stage
    || !("next_step" in row) || !(row.next_step === null || typeof row.next_step === "string")
    || !("next_step_at" in row) || !(row.next_step_at === null || typeof row.next_step_at === "string")
    || (typeof row.next_step_at === "string" && serverStepInstant(row.next_step_at) === null)) return null;
  return {
    version: 1, funnel: row.funnel, stage: row.stage,
    next_step: row.next_step, next_step_at: row.next_step_at,
  } as DealTransitionSnapshot;
}

export type DealTransitionRead =
  | { status: "found"; snapshot: DealTransitionSnapshot; winningStage?: string }
  | { status: "forbidden" | "unknown" };

export async function fetchDealTransitionSnapshot(id: string): Promise<DealTransitionRead> {
  if (!/^[1-9]\d*$/.test(id)) return { status: "unknown" };
  try {
    const res = await fetch(`/api/sales/deals/${id}`, { cache: "no-store" });
    if (res.status === 401 || res.status === 403 || res.status === 404) return { status: "forbidden" };
    if (!res.ok) return { status: "unknown" };
    const deal = await res.json() as ApiDeal & { active_stages?: (SalesStage & { kind: string })[] };
    const snapshot = parseDealTransitionSnapshot(deal, id);
    if (!snapshot) return { status: "unknown" };
    const winners = Array.isArray(deal.active_stages) ? deal.active_stages.filter((stage) => stage?.kind === "won") : [];
    const winningStage = winners.length === 1 && typeof winners[0].id === "string" ? winners[0].id : undefined;
    return { status: "found", snapshot, ...(winningStage ? { winningStage } : {}) };
  } catch {
    return { status: "unknown" };
  }
}

export type DealTransitionWrite =
  | { status: "saved"; snapshot: DealTransitionSnapshot }
  | { status: "invalid"; validationMessage?: string }
  | { status: "conflict" | "forbidden" | "unknown" };

function sameStepDate(a: string | null, b: string | null): boolean {
  if (a === null || b === null) return a === b;
  const first = serverStepInstant(a);
  return first !== null && first === serverStepInstant(b);
}

export type DealStepFields = { next_step?: string | null; next_step_at?: string | null };

/** Manual step edits use the same four-field CAS, with no automatic retry. */
export async function updateDealStepIfCurrent(
  id: string, fields: DealStepFields, expected: DealTransitionSnapshot,
): Promise<DealTransitionWrite> {
  if (!/^[1-9]\d*$/.test(id) || !Object.keys(fields).length
    || Object.keys(fields).some((key) => key !== "next_step" && key !== "next_step_at")
    || ("next_step" in fields && !(fields.next_step === null || typeof fields.next_step === "string"))
    || ("next_step_at" in fields && !(fields.next_step_at === null
      || (typeof fields.next_step_at === "string" && /(?:Z|[+-]\d{2}:\d{2})$/i.test(fields.next_step_at)
        && serverStepInstant(fields.next_step_at) !== null)))) return { status: "invalid" };
  try {
    const res = await fetch(`/api/sales/deals/${id}`, {
      method: "PATCH", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...fields, expected_transition: expected }),
    });
    if (res.status === 409) return { status: "conflict" };
    if (res.status === 401 || res.status === 403 || res.status === 404) return { status: "forbidden" };
    if (res.status === 422) return { status: "invalid" };
    if (!res.ok) return { status: "unknown" };
    const snapshot = parseDealTransitionSnapshot(await res.json(), id);
    if (!snapshot || snapshot.funnel !== expected.funnel || snapshot.stage !== expected.stage
      || snapshot.next_step !== ("next_step" in fields ? fields.next_step : expected.next_step)
      || !sameStepDate(snapshot.next_step_at,
        "next_step_at" in fields ? fields.next_step_at ?? null : expected.next_step_at)) return { status: "unknown" };
    return { status: "saved", snapshot };
  } catch {
    return { status: "unknown" };
  }
}

/** Invoice follow-up is conditional: an existing user step/date always wins. */
export async function saveInvoiceStepIfEmpty(
  id: string, text: string, awareAt: string,
): Promise<DealTransitionWrite | { status: "preserved"; snapshot: DealTransitionSnapshot }> {
  const read = await fetchDealTransitionSnapshot(id);
  if (read.status !== "found") return { status: read.status };
  if (read.snapshot.next_step || read.snapshot.next_step_at !== null) {
    return { status: "preserved", snapshot: read.snapshot };
  }
  return updateDealStepIfCurrent(id, { next_step: text, next_step_at: awareAt }, read.snapshot);
}

/** Частично обновить сделку (фокус/звезда/приоритет/поля). */
export async function updateDeal(
  id: string,
  fields: Record<string, unknown>,
): Promise<boolean> {
  try {
    const res = await fetch(`/api/sales/deals/${id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(fields),
    });
    return res.ok;
  } catch {
    return false;
  }
}

/** Save the card editor only if its original fields are still current. */
/** Compare the stored UTC microseconds without rounding a server deadline to browser milliseconds. */
export function isoInstantMicros(value: string): bigint | null {
  const match = /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,6}))?(Z|[+-]\d{2}:\d{2})?$/.exec(value);
  if (!match || match[0] !== value) return null;
  const [, local, fraction, zone = "Z"] = match;
  const wall = new Date(local + "Z");
  const utc = Date.parse(local + zone);
  if (!Number.isFinite(utc) || !Number.isFinite(wall.getTime()) || !wall.toISOString().startsWith(local)) return null;
  return BigInt(utc) * 1000n + BigInt((fraction ?? "").padEnd(6, "0"));
}

function customFieldReceipt(value: unknown) {
  if (!value || typeof value !== "object") return null;
  const { values, revision } = value as Record<string, unknown>;
  if (typeof revision !== "number" || !Number.isSafeInteger(revision) || revision < 0 ||
      !values || typeof values !== "object" || Array.isArray(values)) return null;
  return { revision, values: values as Record<string, unknown> };
}

function matchesCustomFieldReceipt(request: unknown, result: unknown) {
  const expected = customFieldReceipt(request);
  const actual = customFieldReceipt(result);
  if (!expected || !actual || actual.revision !== expected.revision + 1) return false;
  const entries = Object.entries(expected.values);
  return Object.keys(actual.values).length === entries.length && entries.every(([key, value]) =>
    (value === null || typeof value === "string") &&
    Object.hasOwn(actual.values, key) && actual.values[key] === (typeof value === "string" ? value.trim() || null : null));
}

export async function updateDealFieldsIfCurrent(
  id: string,
  fields: Record<string, unknown>,
  editToken: string,
  ruleVersion?: number,
): Promise<"saved" | "conflict" | "unconfirmed" | { validationMessage: string; validationFieldId?: string }> {
  if (!/^[0-9a-f]{64}$/.test(editToken) || !/^[1-9]\d*$/.test(id)) return "unconfirmed";
  try {
    const res = await fetch(`/api/sales/deals/${id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...fields, expected_edit_token: editToken, expected_card_rule_version: ruleVersion }),
    });
    if (res.status === 409) return "conflict";
    if (res.status === 422 && ruleVersion !== undefined) {
      const detail = (await res.json().catch(() => null))?.detail;
      const message = typeof detail === "string" ? detail : detail?.message;
      if (typeof message !== "string" || !message.trim()) return "unconfirmed";
      const fieldId = typeof detail?.fieldId === "string" && /^custom-[0-9a-f]{32}$/.test(detail.fieldId)
        ? detail.fieldId : undefined;
      return { validationMessage: message, validationFieldId: fieldId };
    }
    if (!res.ok) return "unconfirmed";
    const receipt: unknown = await res.json();
    if (!receipt || typeof receipt !== "object") return "unconfirmed";
    const saved = receipt as Record<string, unknown>;
    if (saved.id !== Number(id) || typeof saved.edit_token !== "string"
        || !/^[0-9a-f]{64}$/.test(saved.edit_token)) return "unconfirmed";
    const editorFields = new Set(["title", "amount", "next_step", "next_step_at", "deal_date", "ship_deadline",
      "penalty_rate_pct", "penalty_cap_pct", "penalty_terms", "probability", "expected_close_date", "priority",
      "counterparty_id", "owner_id"]);
    const numbers = new Set(["amount", "penalty_rate_pct", "penalty_cap_pct", "probability", "counterparty_id", "owner_id"]);
    for (const [key, expected] of Object.entries(fields)) {
      if (key === "custom_update") {
        if (!matchesCustomFieldReceipt(expected, saved.custom_update)) return "unconfirmed";
        continue;
      }
      if (!editorFields.has(key)) return "unconfirmed";
      const actual = saved[key];
      if (key === "next_step_at" && expected !== null) {
        const expectedInstant = typeof expected === "string" ? isoInstantMicros(expected) : null;
        if (expectedInstant === null || typeof actual !== "string"
            || isoInstantMicros(actual) !== expectedInstant) return "unconfirmed";
      } else if (numbers.has(key)) {
        if (expected === null ? actual !== null : typeof actual !== "number"
            || !Number.isFinite(actual) || actual !== expected) return "unconfirmed";
      } else if (actual !== expected) return "unconfirmed";
    }
    return "saved";
  } catch {
    return "unconfirmed";
  }
}

/** Справочник причин отказа (SALES-40) для выпадашки модалки.
 * При недоступности бэка — пусто; вызывающий код берёт локальный fallback (`LOSS_REASONS`). */
export async function fetchLossReasons(): Promise<LossReason[]> {
  try {
    const res = await fetch("/api/sales/loss-reasons", { cache: "no-store" });
    if (!res.ok) return [];
    return (await res.json()) as LossReason[];
  } catch {
    return [];
  }
}

interface ApiKpi {
  key: string;
  title: string;
  target: number;
  actual: number;
  percent: number;
  unit: string;
  icon: string;
  tone: string;
}

function mapKpi(k: ApiKpi): Kpi {
  return {
    id: k.key,
    label: k.title,
    value: k.actual,
    target: k.target,
    percent: k.percent,
    money: k.unit === "money",
    icon: k.icon as KpiIcon,
    tone: k.tone as KpiTone,
  };
}

/** KPI + признак фоллбэка (как fetchBoardResult): `demo=true` — backend недоступен, отданы мок-KPI;
 * `authError=true` — 401/403, пусто (НЕ подменяем демо-деньгами, иначе фейковый «План по сумме»
 * рисуется как реальные деньги — PLATFORM #1). Страница обязана свести demo/authError во флаги,
 * иначе мок-деньги отрисуются как настоящие без пометки. */
export async function fetchKpisResult(
  roles?: string,
  accessToken?: string,
  devUsername?: string,
): Promise<{ kpis: Kpi[]; demo: boolean; authError?: boolean }> {
  try {
    const res = await fetch(`${BASE}/sales/kpis`, {
      cache: "no-store",
      headers: roleHeaders(roles, accessToken, devUsername),
    });
    if (res.status === 401 || res.status === 403) {
      return { kpis: [], demo: false, authError: true };
    }
    if (!res.ok) throw new Error(String(res.status));
    const data = (await res.json()) as ApiKpi[];
    return { kpis: data.map(mapKpi), demo: false };
  } catch {
    return { kpis: KPIS, demo: true };
  }
}

/** KPI «План на сегодня» (SSR), только массив — для потребителей, которым флаг не нужен
 * (напр. Control Tower рядом с fetchBoardStages). Денежный экран сделок берёт fetchKpisResult. */
export async function fetchKpis(roles?: string, accessToken?: string): Promise<Kpi[]> {
  return (await fetchKpisResult(roles, accessToken)).kpis;
}

/** Перечитать KPI с клиента за период (после отметки активности / смены периода). */
export async function getKpis(period = "day"): Promise<Kpi[]> {
  try {
    const res = await fetch(`/api/sales/kpis?period=${encodeURIComponent(period)}`, { cache: "no-store" });
    if (!res.ok) throw new Error(String(res.status));
    return ((await res.json()) as ApiKpi[]).map(mapKpi);
  } catch {
    return [];
  }
}

/** Отметить факт активности (для роста KPI). */
export async function logActivity(kpiKey: string, value = 1): Promise<boolean> {
  try {
    const res = await fetch("/api/sales/activities", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ kpi_key: kpiKey, value }),
    });
    return res.ok;
  } catch {
    return false;
  }
}

export interface Approval {
  id: number;
  kind: string;
  entity_ref: string;
  subject: string;
  route: string;
  status: string;
  requested_by: string;
  decided_by: string | null;
}

/** Согласования по сделке (клиент, через /api). */
export async function fetchApprovals(params: { entityRef?: string; status?: string } = {}): Promise<Approval[]> {
  try {
    const q = new URLSearchParams();
    if (params.entityRef) q.set("entity_ref", params.entityRef);
    if (params.status) q.set("status", params.status);
    const res = await fetch(`/api/approvals?${q.toString()}`, { cache: "no-store" });
    if (!res.ok) throw new Error(String(res.status));
    return (await res.json()) as Approval[];
  } catch {
    return [];
  }
}

/** Отправить сделку на согласование. */
export async function requestApproval(dealId: string, kind: string): Promise<boolean> {
  try {
    const res = await fetch(`/api/sales/deals/${dealId}/request-approval`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ kind, requested_by: "Менеджер" }),
    });
    return res.ok;
  } catch {
    return false;
  }
}

/** Принять решение по согласованию. */
export async function decideApproval(id: number, approved: boolean, by: string): Promise<boolean> {
  try {
    const res = await fetch(`/api/approvals/${id}/${approved ? "approve" : "reject"}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ by }),
    });
    return res.ok;
  } catch {
    return false;
  }
}

export interface DealDoc {
  id: number;
  kind: string;
  number: string;
  status: string;
  can_decide?: boolean;
  onec_ref: string | null;
  amount: number;
  currency?: string | null;
  payment_terms?: string | null;
  delivery_terms?: string | null;
  draft_edit_token?: string;
  valid_until: string | null; // SALES-51: срок действия счёта (резерв), ISO-дата
  reserve_mode?: "stock" | "on_order" | null;
  reserve_status: string; // none | unreserved | reserved | consumed | released
  version?: number;
  supersedes_id?: number | null;
  superseded_by_id?: number | null;
  original_state?: string;
  content_sha256?: string | null;
  replacement_reason?: string | null;

}

/** Документы сделки (счета/договоры/заказы) — клиент, через /api. */
export async function fetchDocuments(dealId: string, options: boolean | { throwOnError: boolean } = false): Promise<DealDoc[]> {
  const strict = typeof options === "boolean" ? options : options.throwOnError;
  try {
    const res = await fetch(`/api/sales/deals/${dealId}/documents`, { cache: "no-store" });
    if (!res.ok) throw new Error(String(res.status));
    const documents: unknown = await res.json();
    if (!Array.isArray(documents)) throw new Error("Invalid documents response");
    return documents as DealDoc[];
  } catch (error) {
    if (strict) throw error instanceof Error ? error : new Error("Не удалось загрузить документы сделки.");
    return [];
  }
}

/** Сформировать документ сделки (счёт/договор/заказ). Договор уходит на согласование. */
export interface DocumentCreateOptions {
  reserve_mode?: "stock" | "on_order";
  request_key?: string;
  contract_invoice?: { document_id: number; version: number };
  expected_invoice_review?: string;
  contract_date?: string;
  template_code?: string;
}

export type DocumentCreateResult = { doc: DealDoc | null; error?: string; outcomeUnknown?: true; conflict?: true };

export async function createDocumentResult(dealId: string, kind: string, options?: DocumentCreateOptions): Promise<DocumentCreateResult> {
  const fallback = "Не удалось создать документ. Проверьте данные и состояние версии.";
  const recoverContract = kind === "contract" && Boolean(options?.request_key);
  const unconfirmed: DocumentCreateResult = recoverContract
    ? { doc: null, outcomeUnknown: true }
    : { doc: null, error: fallback };
  if (options?.reserve_mode === "on_order" && kind !== "invoice") return { doc: null, error: "Под заказ можно выставить только счёт." };
  try {
    if (kind === "invoice") {
      const { openInvoiceIssuance } = await import("@/components/invoice-issuance-dialog");
      const result = await openInvoiceIssuance(dealId, undefined, options?.reserve_mode);
      return result
        ? { doc: result.document }
        : { doc: null, error: "Выпуск не подтверждён; сохранённый запрос можно продолжить." };
    }
    const fromTemplate = kind === "contract" && Boolean(options?.template_code);
    const res = await fetch(`/api/sales/deals/${encodeURIComponent(dealId)}/${fromTemplate ? "contract" : "documents"}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...(!fromTemplate && { kind }), requested_by: "Менеджер", ...options }),
    });
    if (recoverContract && (res.redirected || res.status >= 500 || res.status === 408)) return unconfirmed;
    if (!res.ok) {
      const body = await res.json().catch(() => null);
      const detail = body?.detail;
      return { doc: null, error: res.status >= 400 && res.status < 500 && typeof detail === "string" ? detail : fallback,
        ...(res.status === 409 && options?.expected_invoice_review ? { conflict: true as const } : {}) };
    }
    const doc = (await res.json()) as DealDoc;
    if (recoverContract && (!doc || doc.kind !== "contract" || !Number.isSafeInteger(doc.id) || doc.id <= 0
      || typeof doc.number !== "string" || !doc.number.trim())) return unconfirmed;
    return { doc };
  } catch {
    return unconfirmed;
  }
}

export async function createDocument(dealId: string, kind: string, options?: DocumentCreateOptions): Promise<DealDoc | null> {
  return (await createDocumentResult(dealId, kind, options)).doc;
}

/** Итог выставления документа: сообщение для тоста + URL печатной формы (у счёта).
 * Единый источник текста/URL для трёх мест (окно звонка, drawer-preview, модалка подбора)
 * — чтобы контракт createDocument/рендера не расходился по копиям. Само окно печати
 * вызывающий открывает СИНХРОННО (до await), иначе popup-блокировщик съест вкладку. */
export interface DocIssueResult {
  ok: boolean;
  message: string;
  renderUrl?: string;
  replayed?: boolean;
}

export async function issueDocument(dealId: string, kind: "invoice" | "contract", options?: DocumentCreateOptions): Promise<DocIssueResult> {
  if (kind === "invoice") {
    try {
      const { openInvoiceIssuance } = await import("@/components/invoice-issuance-dialog");
      const result = await openInvoiceIssuance(dealId, undefined, options?.reserve_mode);
      return result ? { ok: true, message: `Счёт ${result.document.number} выпущен`, renderUrl: `/api/sales/documents/${result.document.id}/render`, replayed: result.replayed }
        : { ok: false, message: "Выпуск не подтверждён; сохранённый запрос можно продолжить." };
    } catch (e) { return { ok: false, message: e instanceof Error ? e.message : "Не удалось открыть выпуск счёта" }; }
  }
  const doc = await createDocument(dealId, kind, options);
  if (!doc) return { ok: false, message: "⚠️ Не удалось создать договор" };
  return { ok: true, message: `✅ Договор ${doc.number} отправлен на согласование` };
}

/** Решение по документу на согласовании (договор): выпустить в ERP или отклонить. */
export async function decideDocument(docId: number, approved: boolean, by: string): Promise<boolean> {
  try {
    const res = await fetch(`/api/sales/documents/${docId}/decide`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ approved, by }),
    });
    return res.ok;
  } catch {
    return false;
  }
}

export interface DealMsg {
  id: number;
  channel: string;
  direction: string;
  author: string;
  text: string;
  created_at: string;
}

/** Омниканальная история переписки по сделке (клиент, через /api). */
export async function fetchMessages(dealId: string, readBook?: (book: string) => void): Promise<DealMsg[]> {
  const suffix = readBook ? "?with_context=true" : "";
  const res = await fetch(`/api/sales/deals/${dealId}/messages${suffix}`, { cache: "no-store" });
  if (!res.ok) throw new Error(String(res.status));
  const data: unknown = await res.json();
  let rows = data;
  let book: string | undefined;
  if (readBook) {
    if (!data || typeof data !== "object" || !("messages" in data) || !("book" in data)
      || typeof data.book !== "string" || !/^(?:0:0|[1-9]\d*:[1-9]\d*)$/.test(data.book)) {
      throw new Error("malformed_response");
    }
    rows = data.messages;
    book = data.book;
  }
  if (!Array.isArray(rows) || !rows.every((row) => row && Number.isSafeInteger(row.id) && row.id > 0
    && [row.channel, row.direction, row.author, row.text, row.created_at].every((value) => typeof value === "string"))) {
    throw new Error("malformed_response");
  }
  if (book) readBook?.(book);
  return rows as DealMsg[];
}

/** Отправить сообщение по сделке (канал + текст). */
export async function sendMessage(
  dealId: string, channel: string, text: string, requestKey?: string, expectedBook?: string,
): Promise<boolean> {
  try {
    const res = await fetch(`/api/sales/deals/${dealId}/messages`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ channel, text, author: "Менеджер", direction: "out",
        request_key: requestKey, expected_book: expectedBook }),
    });
    return res.ok;
  } catch {
    return false;
  }
}

/** AI-черновик ответа клиенту (AI-слой, Итерация 1). null — AI выключен / ошибка. */
export async function aiDraftReply(dealId: string): Promise<string | null> {
  try {
    const res = await fetch(`/api/sales/deals/${dealId}/ai/draft-reply`, { method: "POST" });
    if (!res.ok) return null;
    return ((await res.json()) as { text: string }).text;
  } catch {
    return null;
  }
}

/** AI-ассистент сделки: резюме / следующий шаг. null — AI выключен / ошибка. */
export async function aiAssist(dealId: string, kind: string): Promise<string | null> {
  try {
    const res = await fetch(`/api/sales/deals/${dealId}/ai/assist`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ kind }),
    });
    if (!res.ok) return null;
    return ((await res.json()) as { text: string }).text;
  } catch {
    return null;
  }
}

// ──────────────────────── Телефония (SALES-50) ────────────────────────

/** Карточка звонка из SSE-потока `/sales/calls/stream` (плоский dict backend `_card`). */
export interface CallCard {
  id: number;
  call_id: string;
  direction: string; // in | out
  phone: string | null;
  did?: string | null;
  agent_ext?: string | null;
  owner: string;
  counterparty_id?: number | null;
  contact_id?: number | null;
  deal_id?: number | null;
  status: string; // ringing | answered | missed | busy | ended | failed
  duration_sec?: number | null;
  recording_url?: string | null;
}

/** Запись журнала звонков (CallOut). */
export interface CallRow {
  id: number;
  call_id: string;
  direction: string;
  phone_e164: string | null;
  owner: string;
  status: string;
  result?: string | null;
  comment?: string | null;
  deal_id?: number | null;
  counterparty_id?: number | null;
  contact_id?: number | null;
  /** CRM client link is supplied only when the server resolves one unambiguous visible client. */
  crm_client_id?: number | null;
  duration_sec?: number | null;
  recording_url?: string | null;
  started_at: string;
}

/**
 * Подписка на поток карточек звонков продавца (всплывающее окно входящего).
 * EventSource ходит на /api-прокси (он добавляет роль из cookie + стримит SSE).
 * Возвращает функцию отписки.
 */
export function subscribeCalls(onCard: (card: CallCard) => void): () => void {
  // SSR / тестовая среда (jsdom) без EventSource — подписка не нужна, возвращаем no-op.
  if (typeof EventSource === "undefined") return () => {};
  const es = new EventSource("/api/sales/calls/stream");
  es.onmessage = (e) => {
    try {
      onCard(JSON.parse(e.data) as CallCard);
    } catch {
      /* heartbeat/комментарий потока — игнор */
    }
  };
  return () => es.close();
}

async function postCall(url: string, body: unknown): Promise<boolean> {
  try {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    return res.ok;
  } catch {
    return false;
  }
}

export type FetchCallsParams = {
  status?: string;
  owner?: string;
  date?: string;
  deal_id?: number | string;
  counterparty_id?: number;
  unlinked?: boolean;
};

export type FetchCallsResult = { ok: true; rows: CallRow[] } | { ok: false; error: string };

function positiveOptionalId(value: unknown): boolean {
  return value === undefined || value === null || (Number.isSafeInteger(value) && (value as number) > 0);
}

function isCallRow(value: unknown): value is CallRow {
  if (typeof value !== "object" || value === null) return false;
  const row = value as Record<string, unknown>;
  return Number.isSafeInteger(row.id) && (row.id as number) > 0
    && typeof row.call_id === "string" && typeof row.direction === "string"
    && (typeof row.phone_e164 === "string" || row.phone_e164 === null)
    && typeof row.owner === "string" && typeof row.status === "string"
    && typeof row.started_at === "string"
    && (row.result === undefined || row.result === null || typeof row.result === "string")
    && (row.comment === undefined || row.comment === null || typeof row.comment === "string")
    && positiveOptionalId(row.deal_id) && positiveOptionalId(row.counterparty_id)
    && positiveOptionalId(row.contact_id) && positiveOptionalId(row.crm_client_id)
    && (row.duration_sec === undefined || row.duration_sec === null
      || (typeof row.duration_sec === "number" && Number.isFinite(row.duration_sec) && row.duration_sec >= 0))
    && (row.recording_url === undefined || row.recording_url === null || typeof row.recording_url === "string");
}

/** Журнал звонков с фильтрами (клиент, через /api); сохраняет ошибку отдельно от пустого результата. */
export async function fetchCallsResult(
  params: FetchCallsParams = {},
  signal?: AbortSignal,
): Promise<FetchCallsResult> {
  try {
    if (params.counterparty_id != null && (!Number.isSafeInteger(params.counterparty_id) || params.counterparty_id <= 0)) {
      return { ok: false, error: "Не удалось загрузить журнал звонков." };
    }
    const q = new URLSearchParams();
    if (params.status) q.set("status", params.status);
    if (params.owner) q.set("owner", params.owner);
    if (params.date) q.set("date", params.date);
    if (params.deal_id != null && params.deal_id !== "") q.set("deal_id", String(params.deal_id));
    if (params.counterparty_id != null) q.set("counterparty_id", String(params.counterparty_id));
    if (params.unlinked) q.set("unlinked", "true");
    const qs = q.toString();
    const res = await fetch(`/api/sales/calls${qs ? `?${qs}` : ""}`, {
      cache: "no-store",
      ...(signal ? { signal } : {}),
    });
    if (!res.ok) return { ok: false, error: "Не удалось загрузить журнал звонков." };
    const value: unknown = await res.json();
    if (!Array.isArray(value) || !value.every(isCallRow)) {
      return { ok: false, error: "Сервер вернул некорректные данные звонков." };
    }
    const rows = value as CallRow[];
    if (params.counterparty_id != null && rows.some((row) => row.counterparty_id !== params.counterparty_id)) {
      return { ok: false, error: "Сервер вернул звонки другого клиента." };
    }
    if (params.unlinked && rows.some((row) => row.deal_id !== null)) {
      return { ok: false, error: "Сервер вернул звонки с уже привязанными сделками." };
    }
    return { ok: true, rows };
  } catch {
    return { ok: false, error: "Не удалось загрузить журнал звонков." };
  }
}

/** Backward-compatible list helper; strict call-review views use fetchCallsResult. */
export async function fetchCalls(params: FetchCallsParams = {}): Promise<CallRow[]> {
  const result = await fetchCallsResult(params);
  return result.ok ? result.rows : [];
}

/** Звонки сделки (SSR → backend напрямую; для ленты карточки сделки). */
export async function fetchDealCalls(
  dealId: string | number,
  roles?: string,
  accessToken?: string,
): Promise<CallRow[]> {
  try {
    const res = await fetch(`${BASE}/sales/calls?deal_id=${encodeURIComponent(String(dealId))}`, {
      cache: "no-store",
      headers: roleHeaders(roles, accessToken),
    });
    if (!res.ok) throw new Error(String(res.status));
    return (await res.json()) as CallRow[];
  } catch {
    return [];
  }
}

/** Заметка по звонку. */
export async function callComment(id: number, comment: string): Promise<boolean> {
  return postCall(`/api/sales/calls/${id}/comment`, { comment });
}

/** Итог/классификация звонка. */
export async function callResult(id: number, result: string): Promise<boolean> {
  return postCall(`/api/sales/calls/${id}/result`, { result });
}

/** Привязать звонок к сделке (deal_id) или создать новую (create=true). */
export async function callLinkDeal(
  id: number,
  body: { deal_id?: number; create?: boolean },
): Promise<boolean> {
  return postCall(`/api/sales/calls/${id}/link-deal`, body);
}

/** Симуляция входящего звонка (dev): прямой приём события телефонии, минуя АТС. */
export async function triggerIncomingCall(payload: Record<string, unknown>): Promise<boolean> {
  return postCall("/api/sales/telephony/incoming", payload);
}

interface ApiLead {
  owner_id?: number | null;
  crm_client_id?: number | null;
  crm_contact_id?: number | null;
  id: number;
  source: string;
  name: string;
  company: string;
  phone: string | null;
  email: string | null;
  region: string;
  product: string;
  message: string;
  status: string;
  score: number;
  qualification: string;
  reason: string;
  assigned_to: string;
  funnel: string;
  deal_id: number | null;
  reject_reason: string;
  next_step_at: string | null;
  next_step_note: string;
  created_at: string;
  first_action_at: string | null;
  items_count?: number;
  items_total?: number;
  utm_source?: string;
  utm_campaign?: string;
  is_key?: boolean;
  counterparty_id?: number | null;
  customer_kind?: string;
  revived_from_id?: number | null;
  routed_at?: string | null;
  converted_at?: string | null;
  attempt_count?: number;
  callback_at?: string | null;
  last_touch_at?: string | null;
  snooze_until?: string | null;
}

function mapLead(l: ApiLead): Lead {
  return {
    ownerId: l.owner_id, crmClientId: l.crm_client_id, crmContactId: l.crm_contact_id,
    id: l.id,
    source: l.source,
    name: l.name,
    company: l.company,
    phone: l.phone ?? undefined,
    email: l.email ?? undefined,
    region: l.region,
    product: l.product,
    message: l.message,
    status: l.status as LeadStatus,
    score: l.score,
    qualification: l.qualification,
    reason: l.reason,
    assignedTo: l.assigned_to,
    funnel: l.funnel,
    dealId: l.deal_id ?? undefined,
    rejectReason: l.reject_reason,
    nextStepAt: l.next_step_at,
    nextStepNote: l.next_step_note,
    createdAt: l.created_at,
    firstActionAt: l.first_action_at,
    itemsCount: l.items_count ?? 0,
    itemsTotal: l.items_total ?? 0,
    utmSource: l.utm_source,
    utmCampaign: l.utm_campaign,
    isKey: l.is_key ?? false,
    counterpartyId: l.counterparty_id ?? undefined,
    customerKind: l.customer_kind ?? "",
    revivedFromId: l.revived_from_id ?? undefined,
    routedAt: l.routed_at ?? null,
    convertedAt: l.converted_at ?? null,
    attemptCount: l.attempt_count ?? 0,
    callbackAt: l.callback_at ?? null,
    lastTouchAt: l.last_touch_at ?? null,
    snoozeUntil: l.snooze_until ?? null,
  };
}

/** Недозвон (Цикл 15): +1 попытка контакта; callbackAt — срок перезвона (без него бэк
 *  ставит «через 2 часа»). Возвращает обновлённый лид или null при ошибке/409. */
export async function logLeadAttempt(id: number, callbackAt?: string): Promise<Lead | null> {
  try {
    const init: RequestInit = { method: "POST" };
    if (callbackAt) {
      init.headers = { "Content-Type": "application/json" };
      init.body = JSON.stringify({ callback_at: localToNaiveUtc(callbackAt) });
    }
    const res = await fetch(`/api/leads/${id}/attempt`, init);
    if (!res.ok) return null;
    return mapLead((await res.json()) as ApiLead);
  } catch {
    return null;
  }
}

/** Лиды на приёме (вход воронки) из API (SSR); fallback — пусто. */
export async function fetchLeads(roles?: string, accessToken?: string): Promise<Lead[]> {
  try {
    const res = await fetch(`${BASE}/leads`, {
      cache: "no-store",
      headers: roleHeaders(roles, accessToken),
    });
    if (!res.ok) throw new Error(String(res.status));
    return ((await res.json()) as ApiLead[]).map(mapLead);
  } catch {
    return [];
  }
}

/** Один лид по id (SSR, кокпит /crm/leads/[id]) — точечный GET вместо «скачать все и найти».
 *  null — не найден/сбой. Заодно будит созревший «не сейчас» (wake-on-read на бэке). */
export async function fetchLead(id: number, roles?: string, accessToken?: string, username?: string): Promise<Lead | null> {
  try {
    const res = await fetch(`${BASE}/leads/${id}`, {
      cache: "no-store",
      headers: roleHeaders(roles, accessToken, username),
    });
    if (!res.ok) return null;
    return mapLead((await res.json()) as ApiLead);
  } catch {
    return null;
  }
}

/** Лиды из API (клиент, через /api) — для обновления приёма после входящих заявок.
 *  null (не пустой массив!) при сетевой ошибке/не-2xx — чтобы вызывающий поллинг НЕ
 *  подменял живую доску пустотой при разовом сбое сети (пустой [] = реально нет лидов). */
export async function fetchLeadsClient(): Promise<Lead[] | null> {
  try {
    const res = await fetch("/api/leads", { cache: "no-store" });
    if (!res.ok) throw new Error(String(res.status));
    return ((await res.json()) as ApiLead[]).map(mapLead);
  } catch {
    return null;
  }
}

/** Заявка с сайта (контакт-форма) → публичный коннектор приёма лидов. */
export async function submitWebLead(payload: Record<string, string>): Promise<boolean> {
  return postCall("/api/integrations/web/lead", payload);
}

/** Входящее письмо (вебхук форвардера) → публичный коннектор приёма лидов. */
export async function submitEmailLead(payload: Record<string, string>): Promise<boolean> {
  return postCall("/api/integrations/email/inbound", payload);
}

export interface LeadInput {
  owner_id?: number;
  crm_client_id?: number;
  crm_contact_id?: number | null;
  request_key?: string;
  source: string;
  name?: string;
  company?: string;
  phone?: string;
  email?: string;
  region?: string;
  product?: string;
  message?: string;
}

/** Дубль по телефону/e-mail (409 от POST /leads) — уже есть открытый лид с этим контактом. */
export class LeadDuplicateError extends Error {
  constructor(public duplicateOf: number) {
    super(`Дубль лида #${duplicateOf}`);
  }
}

/** Принять лид из канала (клиент, через /api). Кидает LeadDuplicateError на 409-дубль. */
export async function createLead(input: LeadInput): Promise<Lead | null> {
  let res: Response;
  try {
    res = await fetch("/api/leads", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(input),
    });
  } catch {
    return null;
  }
  if (res.status === 409) {
    const body = (await res.json().catch(() => ({}))) as { detail?: { duplicate_of?: number } };
    throw new LeadDuplicateError(body.detail?.duplicate_of ?? 0);
  }
  if (!res.ok) return null;
  return mapLead((await res.json()) as ApiLead);
}

export interface LeadQualifyResult {
  id: number;
  status: LeadStatus;
  score: number;
  qualification: string;
  reason: string;
  ai_rationale: string | null;
  model: string | null;
}

/** Квалифицировать лид (Lead Qualifier): балл + вердикт (+ AI-обоснование, если включён). */
export async function qualifyLead(id: number): Promise<LeadQualifyResult | null> {
  try {
    const res = await fetch(`/api/leads/${id}/qualify`, { method: "POST" });
    if (!res.ok) return null;
    return (await res.json()) as LeadQualifyResult;
  } catch {
    return null;
  }
}

export interface LeadRouteResult {
  id: number;
  status: LeadStatus;
  assigned_to: string;
  funnel: string;
  rationale?: string; // Цикл 8: почему этот менеджер (конверсия/загрузка или ручной выбор)
}

/** Распределить лид на менеджера по правилам (география/продукт/нагрузка/воронка).
 *  `opts.assignedTo` — лид уходит именно этому менеджеру (ручной выбор), без него —
 *  прежнее авто-распределение по правилам. `opts.nextStepAt`/`opts.nextStepNote` —
 *  опционально сохраняются на лиде вместе с раздачей (работает и в авто-, и в ручном режиме). */
/** Локальное naive-время (пресеты/`datetime-local`) → naive-UTC строка бэкенда.
 *  Бэк хранит метки в наивном UTC; без конвертации «завтра 10:00» отображался бы
 *  чипом шага как 13:00 (Минск = UTC+3). Уже-UTC строки (с Z) только чистим от Z. */
export function localToNaiveUtc(local: string): string {
  if (!local) return local;
  if (local.endsWith("Z")) return local.slice(0, -1);
  const d = new Date(local);
  if (Number.isNaN(d.getTime())) return local;
  return d.toISOString().slice(0, 19);
}

export async function routeLead(
  id: number,
  opts?: { assignedTo?: string; nextStepAt?: string; nextStepNote?: string },
): Promise<LeadRouteResult | null> {
  try {
    const init: RequestInit = { method: "POST" };
    const body: Record<string, string> = {};
    if (opts?.assignedTo) body.assigned_to = opts.assignedTo;
    if (opts?.nextStepAt) body.next_step_at = localToNaiveUtc(opts.nextStepAt);
    if (opts?.nextStepNote) body.next_step_note = opts.nextStepNote;
    if (Object.keys(body).length > 0) {
      init.headers = { "Content-Type": "application/json" };
      init.body = JSON.stringify(body);
    }
    const res = await fetch(`/api/leads/${id}/route`, init);
    if (!res.ok) return null;
    return (await res.json()) as LeadRouteResult;
  } catch {
    return null;
  }
}

/** Экспресс-передача лида (Цикл 2): квалификация + раздача + следующий шаг одним вызовом.
 *  `opts` — как у routeLead (assignedTo/nextStepAt/nextStepNote), все опциональны.
 *  Бэк вернёт 422, если пересчитанный балл оказался нецелевым (detail — текст для UI),
 *  409 — если лид не в new/qualified. */
export async function expressLead(
  id: number,
  opts?: { assignedTo?: string; nextStepAt?: string; nextStepNote?: string },
): Promise<Lead | { error: string } | null> {
  try {
    const init: RequestInit = { method: "POST" };
    const body: Record<string, string> = {};
    if (opts?.assignedTo) body.assigned_to = opts.assignedTo;
    if (opts?.nextStepAt) body.next_step_at = localToNaiveUtc(opts.nextStepAt);
    if (opts?.nextStepNote) body.next_step_note = opts.nextStepNote;
    if (Object.keys(body).length > 0) {
      init.headers = { "Content-Type": "application/json" };
      init.body = JSON.stringify(body);
    }
    const res = await fetch(`/api/leads/${id}/express`, init);
    if (res.status === 422) {
      const err = (await res.json().catch(() => ({}))) as { detail?: string };
      return { error: err.detail ?? "Экспресс недоступен" };
    }
    if (!res.ok) return null;
    return mapLead((await res.json()) as ApiLead);
  } catch {
    return null;
  }
}

/** Отклонить лид (терминальный статус, как converted). Причина — одна из REJECT_REASONS
 *  (иначе бэк вернёт 422). 409, если лид уже converted/rejected. Для «не сейчас» (Цикл 16)
 *  snoozeDays задаёт дату авто-возврата в «Новые» (без него бэк ставит 90 дней). */
export async function rejectLead(
  id: number,
  reason: string,
  snoozeDays?: number,
): Promise<{ id: number; status: LeadStatus; reject_reason: string } | null> {
  try {
    const res = await fetch(`/api/leads/${id}/reject`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(snoozeDays ? { reason, snooze_days: snoozeDays } : { reason }),
    });
    if (!res.ok) return null;
    return (await res.json()) as { id: number; status: LeadStatus; reject_reason: string };
  } catch {
    return null;
  }
}

/** Список менеджеров для ручного выбора при раздаче лида (регионы/продукты/текущая загрузка). */
export async function fetchLeadManagers(): Promise<Manager[]> {
  try {
    const res = await fetch(`/api/leads/managers`, { cache: "no-store" });
    if (!res.ok) return [];
    return (await res.json()) as Manager[];
  } catch {
    return [];
  }
}

interface ApiLeadSourceStat {
  source: string;
  utm_campaign: string;
  total: number;
  target: number;
  converted: number;
  rejected: number;
  avg_score: number;
  target_pct: number;
  conversion_pct: number;
  pipeline: number;
}

/** Результат привязки контакта к компании (Цикл 11): POST /leads/{id}/link-contact. */
export interface LinkContactResult {
  contactId: number;
  counterpartyId: number;
  created: boolean; // true — контакт создан; false — уже был в компании
  fullName: string;
}

/** Добавить контакт лида в существующую компанию без дублей (Цикл 11).
 *  Возвращает результат, {error} при 4xx или null при сбое. */
export async function linkLeadContact(
  leadId: number,
  opts?: { counterpartyId?: number; fullName?: string; phone?: string; email?: string; isPrimary?: boolean },
): Promise<LinkContactResult | { error: string } | null> {
  try {
    const res = await fetch(`/api/leads/${leadId}/link-contact`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        counterparty_id: opts?.counterpartyId,
        full_name: opts?.fullName ?? "",
        phone: opts?.phone,
        email: opts?.email,
        is_primary: opts?.isPrimary ?? false,
      }),
    });
    if (!res.ok) {
      const body = (await res.json().catch(() => null)) as { detail?: string } | null;
      return { error: body?.detail ?? "Не удалось добавить контакт" };
    }
    const b = (await res.json()) as {
      contact_id: number;
      counterparty_id: number;
      created: boolean;
      full_name: string;
    };
    return { contactId: b.contact_id, counterpartyId: b.counterparty_id, created: b.created, fullName: b.full_name };
  } catch {
    return null;
  }
}

/** Отчёт качества источников/кампаний (Цикл 4): GET /leads/stats/sources — лениво, при открытии панели. */
export async function fetchLeadSourceStats(days?: number): Promise<LeadSourceStat[]> {
  try {
    const qs = days ? `?days=${days}` : "";
    const res = await fetch(`/api/leads/stats/sources${qs}`, { cache: "no-store" });
    if (!res.ok) return [];
    return ((await res.json()) as ApiLeadSourceStat[]).map((s) => ({
      source: s.source,
      utmCampaign: s.utm_campaign,
      total: s.total,
      target: s.target,
      converted: s.converted,
      rejected: s.rejected,
      avgScore: s.avg_score,
      targetPct: s.target_pct,
      conversionPct: s.conversion_pct,
      pipeline: s.pipeline ?? 0,
    }));
  } catch {
    return [];
  }
}

interface ApiLeadHandoffStat {
  manager: string;
  assigned: number;
  converted: number;
  pipeline: number;
  conversion_pct: number;
  pending?: number;
  pending_pipeline?: number;
  stale?: number;
}

/** Скорборд передач лидоруба продавцам (Цикл 7): GET /leads/stats/handoffs — лениво. */
export async function fetchLeadHandoffStats(days?: number): Promise<LeadHandoffStat[]> {
  try {
    const qs = days ? `?days=${days}` : "";
    const res = await fetch(`/api/leads/stats/handoffs${qs}`, { cache: "no-store" });
    if (!res.ok) return [];
    return ((await res.json()) as ApiLeadHandoffStat[]).map((s) => ({
      manager: s.manager,
      assigned: s.assigned,
      converted: s.converted,
      pipeline: s.pipeline,
      conversionPct: s.conversion_pct,
      pending: s.pending ?? 0,
      pendingPipeline: s.pending_pipeline ?? 0,
      stale: s.stale ?? 0,
    }));
  } catch {
    return [];
  }
}

interface ApiLeadPlan {
  leads_target: number;
  qualified_target: number;
  converted_target: number;
  reaction_target_min: number;
  leads_fact: number;
  qualified_fact: number;
  converted_fact: number;
  reaction_fact_min: number | null;
}

function mapLeadPlan(p: ApiLeadPlan): LeadPlan {
  return {
    leadsTarget: p.leads_target,
    qualifiedTarget: p.qualified_target,
    convertedTarget: p.converted_target,
    reactionTargetMin: p.reaction_target_min,
    leadsFact: p.leads_fact,
    qualifiedFact: p.qualified_fact,
    convertedFact: p.converted_fact,
    reactionFactMin: p.reaction_fact_min,
  };
}

/** Результат «Разобрать целевых» (Цикл 6): POST /leads/express-bulk. */
export interface LeadBulkExpressResult {
  expressed: number[]; // id распределённых лидов
  skippedNonTarget: number; // нецелевые новые лиды — пропущены (разбирают вручную)
}

/** Разобрать все целевые новые лиды одним действием (Цикл 6). null — при сбое API. */
export async function expressBulkLeads(): Promise<LeadBulkExpressResult | null> {
  try {
    const res = await fetch(`/api/leads/express-bulk`, { method: "POST" });
    if (!res.ok) return null;
    const body = (await res.json()) as { expressed: number[]; skipped_non_target: number };
    return { expressed: body.expressed, skippedNonTarget: body.skipped_non_target };
  } catch {
    return null;
  }
}

/** План/факт лидоруба за сегодня (Цикл 5): GET /leads/plan. null — если API недоступен. */
export async function fetchLeadPlan(): Promise<LeadPlan | null> {
  try {
    const res = await fetch(`/api/leads/plan`, { cache: "no-store" });
    if (!res.ok) return null;
    return mapLeadPlan((await res.json()) as ApiLeadPlan);
  } catch {
    return null;
  }
}

/** Задать дневную норму лидоруба (Цикл 5): PUT /leads/plan → обновлённый план/факт. */
export async function saveLeadPlan(targets: {
  leadsTarget: number;
  qualifiedTarget: number;
  convertedTarget: number;
  reactionTargetMin: number;
}): Promise<LeadPlan | null> {
  try {
    const res = await fetch(`/api/leads/plan`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        leads_target: targets.leadsTarget,
        qualified_target: targets.qualifiedTarget,
        converted_target: targets.convertedTarget,
        reaction_target_min: targets.reactionTargetMin,
      }),
    });
    if (!res.ok) return null;
    return mapLeadPlan((await res.json()) as ApiLeadPlan);
  } catch {
    return null;
  }
}

export interface LeadConvertResult {
  lead_id: number;
  status: LeadStatus;
  /** id созданной сделки. Появляется не сразу: sales создаёт сделку асинхронно по
   *  событию `leads.lead.converted` (§2.4), здесь мы её дожидаемся поллингом. */
  deal_id?: number;
}

/** Дождаться, пока relay проставит лиду `deal_id` (сделку создаёт sales по событию). */
async function pollLeadDealId(id: number, tries = 12): Promise<number | undefined> {
  for (let i = 0; i < tries; i++) {
    await new Promise((r) => setTimeout(r, 1000));
    try {
      const res = await fetch(`/api/leads/${id}`, { cache: "no-store" });
      if (res.ok) {
        const dealId = ((await res.json()) as ApiLead).deal_id;
        if (dealId) return dealId;
      }
    } catch {
      // сеть моргнула — пробуем следующий тик
    }
  }
  return undefined;
}

/** Конвертировать распределённый лид. Сам convert лишь помечает лид и публикует
 *  `leads.lead.converted`; сделку создаёт модуль sales (§2.4) — её id подтягиваем
 *  поллингом, чтобы вернуть UI готовую ссылку «Открыть сделку». */
export async function convertLead(id: number, checkOnly = false): Promise<LeadConvertResult | null> {
  try {
    let res = checkOnly
      ? await fetch(`/api/leads/${id}`, { cache: "no-store" })
      : await fetch(`/api/leads/${id}/convert`, { method: "POST" });
    // Повтор после потерянного ответа не создаёт вторую сделку: читаем результат первого.
    if (!checkOnly && res.status === 409) {
      res = await fetch(`/api/leads/${id}`, { cache: "no-store" });
    }
    if (!res.ok) return null;
    const data = (await res.json()) as LeadConvertResult;
    if (data.status !== "converted") return null;
    const conv: LeadConvertResult = { lead_id: id, status: data.status, deal_id: data.deal_id ?? undefined };
    if (conv.deal_id) return conv;
    return { ...conv, deal_id: await pollLeadDealId(id) };
  } catch {
    return null;
  }
}

/** Позиция подобранного КП на лиде (Цикл 3): корзина каталог-пикера, сохранённая на лиде. */
export interface LeadCartItem {
  skuId: number;
  skuCode: string;
  name: string;
  qty: number;
  price: number; // цена клиенту (уже со скидкой), BYN
  discountPct: number;
}

interface ApiLeadItem {
  id: number;
  lead_id: number;
  sku_id: number;
  sku_code: string;
  name: string;
  qty: number;
  price: number;
  discount_pct: number;
  created_at: string;
}

function mapLeadItem(it: ApiLeadItem): LeadCartItem {
  return {
    skuId: it.sku_id,
    skuCode: it.sku_code,
    name: it.name,
    qty: it.qty,
    price: it.price,
    discountPct: it.discount_pct,
  };
}

/** Подобранный КП лида (позиции каталог-пикера). */
export async function fetchLeadItems(leadId: number): Promise<LeadCartItem[]> {
  try {
    const res = await fetch(`/api/leads/${leadId}/items`, { cache: "no-store" });
    if (!res.ok) return [];
    return ((await res.json()) as ApiLeadItem[]).map(mapLeadItem);
  } catch {
    return [];
  }
}

/** Заменить весь подбор лида (replace-all — весь список корзины пикера целиком). */
export async function saveLeadItems(leadId: number, items: LeadCartItem[]): Promise<boolean> {
  try {
    const res = await fetch(`/api/leads/${leadId}/items`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(
        items.map((it) => ({
          sku_id: it.skuId,
          sku_code: it.skuCode,
          name: it.name,
          qty: it.qty,
          price: it.price,
          discount_pct: it.discountPct,
        })),
      ),
    });
    return res.ok;
  } catch {
    return false;
  }
}

/** Перенести подбор лида вместе с согласованными ценами в строки сделки.
 * Котировки сохраняются отдельно только как история цен. */
export async function commitLeadItemsToDeal(
  dealId: string,
  counterparty: string,
  items: LeadCartItem[],
): Promise<{ ok: number; total: number }> {
  const results = await Promise.all(items.map((it) => addDealItem(dealId, it.skuId, it.qty, it.price ?? null)));
  await Promise.all(
    items.map((it, index) => (results[index] && it.price != null ? createPriceQuote(it.skuCode, counterparty, it.price) : Promise.resolve(true))),
  );
  return { ok: results.filter(Boolean).length, total: items.length };
}

function mapAttachment(raw: {
  id: number;
  lead_id: number;
  filename: string;
  content_type: string;
  size_bytes: number;
  source: string;
  created_at: string;
}): LeadAttachment {
  return {
    id: raw.id,
    leadId: raw.lead_id,
    filename: raw.filename,
    contentType: raw.content_type,
    sizeBytes: raw.size_bytes,
    source: raw.source,
    createdAt: raw.created_at,
  };
}

/** Вложения лида (сканы тендерных заявок/писем/ручная загрузка). */
export async function fetchLeadAttachments(leadId: number): Promise<LeadAttachment[]> {
  try {
    const res = await fetch(`/api/leads/${leadId}/attachments`, { cache: "no-store" });
    if (!res.ok) return [];
    return ((await res.json()) as Parameters<typeof mapAttachment>[0][]).map(mapAttachment);
  } catch {
    return [];
  }
}

export interface UploadAttachmentResult {
  attachment?: LeadAttachment;
  error?: string; // detail из 422 или общая ошибка сети
}

/** Загрузить файл вложения: читаем как data-URI на клиенте (сервер multipart не парсит —
 *  тот же паттерн, что у логотипа продавца в sales), шлём JSON. */
export async function uploadLeadAttachment(
  leadId: number,
  file: File,
  source: string = "manual",
): Promise<UploadAttachmentResult> {
  try {
    const dataUrl = await new Promise<string>((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result as string);
      reader.onerror = () => reject(reader.error);
      reader.readAsDataURL(file);
    });
    const res = await fetch(`/api/leads/${leadId}/attachments`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ filename: file.name, data_url: dataUrl, source }),
    });
    if (!res.ok) {
      const body = await res.json().catch(() => null);
      return { error: body?.detail ?? "Не удалось загрузить файл" };
    }
    return { attachment: mapAttachment(await res.json()) };
  } catch {
    return { error: "Не удалось загрузить файл" };
  }
}

/** Прямая ссылка на скачивание/просмотр вложения — content-type решает браузер. */
export function leadAttachmentDownloadUrl(leadId: number, attachmentId: number): string {
  return `/api/leads/${leadId}/attachments/${attachmentId}/download`;
}

/** Удалить вложение лида (ошибочно загруженный файл с ПДн). true — удалено (204/404). */
export async function deleteLeadAttachment(leadId: number, attachmentId: number): Promise<boolean> {
  try {
    const res = await fetch(`/api/leads/${leadId}/attachments/${attachmentId}`, { method: "DELETE" });
    return res.ok || res.status === 404; // 404 — уже нет, цель достигнута
  } catch {
    return false;
  }
}

export interface OwnerMetrics {
  approvals_pending: number;
  approvals_total: number;
  audit_count: number;
  events_count: number;
  counterparties: number;
  skus: number;
  modules: string[];
  widgets: { key: string; title: string }[];
}

export interface OwnerDashboard {
  metrics: OwnerMetrics;
  stages: Stage[];
  kpis: Kpi[];
}

/** AI-инсайт по здоровью бизнеса (AI Control Tower). null — AI выключен / ошибка. */
export async function fetchOwnerInsight(): Promise<string | null> {
  try {
    const res = await fetch("/api/system/owner/insight", { cache: "no-store" });
    if (!res.ok) return null;
    return ((await res.json()) as { text: string }).text;
  } catch {
    return null;
  }
}

/** Панель владельца (Control Tower): кросс-модульные метрики + воронка + KPI (SSR). */
export async function fetchOwnerDashboard(
  roles?: string,
  accessToken?: string,
): Promise<OwnerDashboard | null> {
  try {
    const [metricsRes, stages, kpis] = await Promise.all([
      fetch(`${BASE}/system/owner`, {
        cache: "no-store",
        headers: roleHeaders(roles, accessToken),
      }),
      fetchBoardStages(roles, undefined, accessToken),
      fetchKpis(roles, accessToken),
    ]);
    if (!metricsRes.ok) throw new Error(String(metricsRes.status));
    const metrics = (await metricsRes.json()) as OwnerMetrics;
    return { metrics, stages, kpis };
  } catch {
    return null;
  }
}

/** Лого продавца для печатных форм (счёт/договор) — honest null, если не загружено. */
export async function fetchBranding(): Promise<string | null> {
  try {
    const res = await fetch("/api/sales/branding", { cache: "no-store" });
    if (!res.ok) return null;
    return ((await res.json()) as { logo_data_url: string | null }).logo_data_url;
  } catch {
    return null;
  }
}

/** Загрузить/заменить лого. ``logoDataUrl`` — data-URI, собирается на клиенте (FileReader). */
export async function updateBranding(logoDataUrl: string): Promise<boolean> {
  try {
    const res = await fetch("/api/sales/branding", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ logo_data_url: logoDataUrl }),
    });
    return res.ok;
  } catch {
    return false;
  }
}
