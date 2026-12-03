"use client";

import {
  DndContext,
  DragOverlay,
  PointerSensor,
  useDraggable,
  useDroppable,
  useSensor,
  useSensors,
  type DragEndEvent,
  type DragStartEvent,
} from "@dnd-kit/core";
import clsx from "clsx";
import { Calendar, Clock, LayoutGrid, LayoutList, List, Plus, Search } from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { Children, useEffect, useId, useMemo, useRef, useState, type RefObject } from "react";
import { FunnelTotals } from "@/components/funnel-totals";
import { CreateDealModal } from "@/components/kanban/create-deal-modal";
import { StageHeading, type StageDefinitionPatch } from "@/components/kanban/stage-heading";
import { DealCard, type DealCardPatch } from "@/components/kanban/deal-card";
import { CallWindow } from "@/components/calls/call-window";
import { DealDrawerPreview } from "@/components/kanban/deal-drawer-preview";
import { ActionCockpit, type CockpitTab } from "@/components/kanban/action-cockpit";
import { dealBoardHref, rememberDealBoardSelection, takeDealBoardSelection } from "@/lib/deal-board-return";
import { captureAuthGeneration } from "@/lib/auth-generation";
import { boardCreateDraftKey, readBoardCreateDraft, writeBoardCreateDraft,
  type BoardCreateAttempt, type CreateDealDraft } from "@/lib/deal-board-create-draft";
import { createRepeatOrder } from "@/lib/repeat-order";
import { lossGate } from "@/lib/deal-loss-api";
import { LoseDealModal } from "@/components/kanban/lose-deal-modal";
import {
  createDeal,
  createDealTask,
  fetchApprovals,
  fetchCalls,
  fetchDocuments,
  fetchLossReasons,
  fetchPlans,
  fetchDealTransitionSnapshot,
  getKpis,
  logActivity,
  parseDealTransitionSnapshot,
  updateDeal,
  updateDealStage,
  type DealBoardScope,
  type DealInput,
} from "@/lib/api";
import {
  approvalBadge,
  closeabilityQueue,
  dateBucketId,
  daysInStage,
  focusQueue,
  groupByDateBucket,
  invoiceBadge,
  invoicesAtRisk,
  isClosedStageId,
  isOpenStage,
  isStuck,
  LOSS_REASONS,
  marginForecastResult,
  minskPresetAt,
  moveDealToStage,
  nextStepFields,
  patchStages,
  probabilityFor,
  recomputeStages,
  reviveDays,
  shouldAutoAssignNextStep,
  sortDealsForBoard,
  stageWeightedSum,
  waitAgeMsFor,
  type ApprovalBadgeResult,
  type DealTransitionSnapshot,
  type InvoiceBadgeResult,
  type InvoiceRiskEntry,
  type NextStepPatch,
  weightedAmount,
} from "@/lib/board";
import { nextStepPreset, presetDateISO, STAGE_BY_ID } from "@/lib/sales-stages";
import { useCurrency } from "./currency-context";
import { computeFunnel } from "@/lib/funnel";
import { getKpisForOwner } from "@/lib/planning-api";
import type { Deal, Kpi, LossReason, Stage } from "@/lib/types";

/** Бейджи/плашки Сделки 2.0, вычисляемые для карточки из стадии и текущего времени. */
type CardExtras = {
  days: number | null;
  stuck: boolean;
  probability: number;
  weighted: number;
  lostReasonTitle?: string;
  wonResult: boolean;
  /** «Просрочено»/«Сегодня»/«Завтра» по next_step_at — чип срочности + цветная левая кромка. */
  actBucket: "overdue" | "today" | "tomorrow" | null;
  /** Открытая сделка без следующего шага — янтарный маркер «нет шага». */
  noStep: boolean;
  /** Слайс 5 (C): первая стадия списка (новая заявка) без шага — дни без первого касания;
   *  null — не первая стадия ИЛИ шаг уже есть (DealCard тогда решает через noStep как раньше). */
  noTouchDays: number | null;
  /** «Условный отказ» дольше порога без касания — чип «реанимировать · N дн» (слайс 3). */
  reviveDays: number | null;
  onLose?: () => void;
  /** Открыть окно звонка прямо с карточки канбана (тот же кокпит, что у drawer-preview). */
  onCall?: () => void;
  /** Меню карточки (⋯): ответственный/приоритет/избранное → оптимистичный патч + PATCH бэку. */
  onUpdate?: (fields: DealCardPatch) => void;
  /** Визуальный gate: сервер остаётся источником истины для CRM-реестра и PATCH owner_id. */
  canAssignOwner?: boolean;
  /** Стадия сделки — композер «след. шаг» подбирает пресеты по ней (слайс 4). */
  stageId?: string;
  /** Слайс 4 («след. шаг в 2 клика»): назначить/очистить следующий шаг из композера
   *  карточки → оптимистичный патч + PATCH бэку (dealId уже закрыт в замыкании). */
  onNextStep?: (patch: NextStepPatch) => void;
  /** Слайс 6 (C): статус счёта колонки «Счёт» — предвычисленный бейдж (invoiceBadge,
   *  board.ts) по последнему счёту сделки. Не задан/null — карточка бейдж не рисует. */
  invoiceBadge?: InvoiceBadgeResult | null;
  /** Цикл 11: непрочитанных вх. сообщений по сделке — сырой сигнал для inboundSignal
   *  (board.ts), из батч-фетча чатов (см. эффект ниже). DealCard сам резолвит бейдж. */
  unread?: number;
  /** Цикл 11: есть пропущенный вх. звонок без ответа — из батч-фетча fetchCalls(status=missed). */
  missed?: number;
  /** Цикл 17: возраст ожидания ответа (now - waiting_since) в мс — считаем здесь (тот же
   *  паттерн, что days/reviveDays: время режется в cardExtras, резолвер board.ts получает
   *  готовое число), не в DealCard. null — waiting_since ещё нет с бэка (graceful в inboundSignal). */
  waitAgeMs?: number | null;
  /** Цикл 14: результат последнего согласования РОП по сделке (approvalBadge, board.ts) —
   *  предвычислено из батч-фетча fetchApprovals({}) (см. эффект ниже). null/не задан — карточка
   *  бейдж не рисует (нет согласования или статус pending — не шумим). */
  approval?: ApprovalBadgeResult | null;
};

/** Слайс 4 (D): дефолтный (первый) пресет стадии → патч для авто-назначения при
 *  смене стадии drag&drop (без ручного выбора в композере). Общая для основной доски
 *  и секций «Все вместе» — обе держат свой `setStages`, но пресет считается одинаково. */
function autoNextStepPatch(stageId: string): NextStepPatch {
  const preset = nextStepPreset(stageId);
  return { text: preset.label, atISO: presetDateISO(preset.offsetDays, Date.now()) };
}

/** Цикл 16: канонический путь «Выиграна» — `POST /sales/deals/{id}/win` (SALES-40): бэк сам
 *  проставляет `closed_date`, переводит стадию в `won` (через `record_stage`) и эмитит
 *  `sales.deal.won` (→ audit, план/факт по закрытым датам, дальше по цепочке в исполнение).
 *  Голый PATCH стадии (`updateDealStage`) ничего из этого не делает — сделка «зависает»
 *  выигранной только на фронте. Локально (не в api.ts — хотспот другой полосы), тот же
 *
 *  ponytail: все call site'ы решают «звать winDeal или голый PATCH» суффиксом
 *  `targetStage.endsWith("won")` — кастомный код стадии "*won" из редактора стадий тоже
 *  триггернёт /win. Потолок принят: редактор стадий пока не даёт создавать произвольные
 *  коды на проде (только фиксированный набор), апгрейд — явный флаг «канонический won»
 *  на стадии, если это изменится. */
/** ФИКС (адверсарная верификация цикла 16): текст ошибки — общий для всех call site'ов
 *  winDeal (dnd основной доски/FunnelSection, drawer stage-select/кнопка «Выиграна»), чтобы
 *  откат карточки после `winDeal → false` выглядел одинаково независимо от того, откуда
 *  пришло действие. */
const WIN_FAILED_MSG = "Не удалось закрыть сделку как выигранную — попробуйте ещё раз.";
const WIN_UNCONFIRMED_MSG = "Результат закрытия пока не подтверждён. Обновите доску и проверьте этап сделки.";

const STAGE_FAILED_MSG = "Не удалось изменить стадию сделки. Повторите попытку.";
const TRANSITION_PENDING_MSG = "Изменение сделки ещё сохраняется. Повторите действие после завершения.";

/** One in-flight transition per deal across the main board, sections and drawer. */
async function runTransition<T>(pending: RefObject<Set<string>>, id: string, action: () => Promise<T>) {
  if (pending.current.has(id)) return null;
  pending.current.add(id);
  try { return await action(); }
  finally { pending.current.delete(id); }
}

async function checkStageRejection(response: Response) {
  if (response.status === 409) {
    throw new Error("Сделка изменилась во время перехода. Обновите доску и проверьте стадию и следующий шаг.");
  }
  if (response.status === 422) {
    const detail = (await response.json().catch(() => null))?.detail;
    if (detail?.code === "crm_stage_fields_required" && Array.isArray(detail.missing)
      && detail.missing.some((field: unknown) => field === "next_step" || field === "next_step_at")) {
      throw new Error("Укажите следующий шаг и его срок, затем повторите переход.");
    }
  }
}

async function winDeal(
  dealId: string,
  source: { stageId: string; funnel: string } | undefined,
  target: string | undefined,
  isCurrent: () => boolean,
  selectStage = false,
): Promise<boolean | DealTransitionSnapshot> {
  const command = selectStage && source && target
    ? { expected_funnel: source.funnel, expected_stage: source.stageId, target_stage: target }
    : undefined;
  if (!isCurrent() || (selectStage && !command)) return false;
  const generation = captureAuthGeneration();
  let response: Response | undefined;
  try {
    response = await fetch(`/api/sales/deals/${dealId}/${selectStage ? "win-stage" : "win"}`, {
      method: "POST",
      cache: "no-store",
      ...(command && {
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(command),
      }),
    });
  } catch {
    // The stage may already be committed when the response is lost.
  }
  if (!isCurrent()) return false;
  if (response?.ok && !selectStage) return true;
  if (response && !response.ok && response.status < 500) {
    if (selectStage) await checkStageRejection(response);
    return false;
  }
  if (response?.ok) {
    const confirmed = parseDealTransitionSnapshot(await response.json().catch(() => null), dealId);
    if (!isCurrent()) return false;
    if (confirmed && confirmed.funnel === source?.funnel && confirmed.stage === target) return confirmed;
  }
  if (generation && source) {
    const read = await fetchDealTransitionSnapshot(dealId);
    if (!isCurrent()) return false;
    if (read.status === "found" && read.snapshot.funnel === source.funnel
      && read.snapshot.stage === (target ?? read.winningStage)) return read.snapshot;
  }
  throw new Error(WIN_UNCONFIRMED_MSG);
}

// Configured boards commit the stage and an optional new step in the same request.
async function saveBoardStage(
  dealId: string, source: { stageId: string; funnel: string } | undefined, target: string,
  options: {
    configured: boolean; winning: boolean; allowAutomatic: boolean;
    isCurrent: () => boolean; nextStepUnchanged: () => boolean;
  },
): Promise<boolean | DealTransitionSnapshot> {
  const { configured, winning, allowAutomatic, isCurrent, nextStepUnchanged } = options;
  if (!configured) return winning ? winDeal(dealId, source, target, isCurrent) : updateDealStage(dealId, target);
  if (!source) return false;
  const read = await fetchDealTransitionSnapshot(dealId);
  if (read.status !== "found" || !isCurrent() || !nextStepUnchanged()) return false;
  const expected = read.snapshot;
  if (expected.funnel !== source.funnel || expected.stage !== source.stageId) {
    throw new Error("Стадия сделки изменилась. Обновите доску и проверьте переход.");
  }
  if (target === expected.stage) return expected;
  if (winning) return winDeal(dealId, source, target, isCurrent, true);
  const preset = nextStepPreset(target);
  const nextStep = allowAutomatic && !expected.next_step && expected.next_step_at === null
    ? { text: preset.label, at: minskPresetAt(preset.offsetDays, Date.now()) } : undefined;
  const response = await fetch(`/api/sales/deals/${dealId}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ stage: target, expected_transition: expected, ...(nextStep && { next_step_if_empty: nextStep }) }),
  });
  await checkStageRejection(response);
  if (!response.ok) return false;
  const confirmed = parseDealTransitionSnapshot(await response.json().catch(() => null), dealId);
  if (confirmed?.funnel === expected.funnel && confirmed.stage === target) return confirmed;
  throw new Error("Сервер не подтвердил новую стадию. Обновите доску, чтобы проверить результат.");
}

function fieldsFromConfirmedStage(snapshot: DealTransitionSnapshot): Partial<Deal> {
  return {
    nextStep: snapshot.next_step ?? undefined,
    nextStepAt: snapshot.next_step_at ?? undefined,
    todo: undefined,
    actionDate: undefined,
    actionTime: undefined,
  };
}

/** Цикл 17: локальный тип чата для батча inboundSignals — только поля, нужные доске
 *  (api.ts ChatItem не трогаем, там waiting_since нет и хотспот другой полосы). Тот же
 *  паттерн raw-фетча через прокси, что winDeal/margin-forecast выше. deal_id — на случай
 *  будущих строк без привязки к сделке (как call.deal_id у fetchCalls). */
type ChatSignal = { deal_id: number | null; unread: number; waiting_since: string | null };

async function fetchChatSignals(): Promise<ChatSignal[]> {
  try {
    const res = await fetch("/api/sales/chats", { cache: "no-store" });
    if (!res.ok) return [];
    return (await res.json()) as ChatSignal[];
  } catch {
    return [];
  }
}

/** Цикл 17: гашение бейджа «клиент ждёт» — после отправки сообщения по сделке помечаем
 *  входящие прочитанными на бэке (fire-and-forget, паттерн winDeal); саму карту inboundSignals
 *  чистит вызывающий (DealsWorkspace) сразу, не дожидаясь ответа — бейдж гаснет без ре-фетча.
 *  ponytail: read гасит ВСЕ входящие сделки (все каналы) — принято: drawer показывает
 *  объединённую переписку сделки. */
async function markChatRead(dealId: string): Promise<void> {
  try {
    await fetch(`/api/sales/deals/${dealId}/messages/read`, { method: "POST", cache: "no-store" });
  } catch {
    // тихо: локальное гашение уже произошло, ре-фетч чатов на следующем маунте поправит счётчик
  }
}

/** Кап карточек в колонке (F): сотни сделок не душат доску DOM'ом; остальное — по кнопке. */
const CARD_CAP = 50;

/** Стадии, где реально бывает выставленный неоплаченный счёт (invoice → protected →
 *  contract — прогрессия sales-stages.ts, счёт может пережить сделку дальше по воронке).
 *  Порядок = порядок конкатенации батча ниже: invoice ПЕРВОЙ — сохраняет инвариант «карточки
 *  колонки «Счёт» получают надмножество прежнего охвата» (см. INVOICE_DOCS_CAP). */
const RISK_STAGE_IDS = ["invoice", "protected", "contract"] as const;

/** Кап батч-фетча статуса счёта (слайс 6, C + цикл 12 «Счета под риском»): витрина первых
 *  сделок трёх стадий {@link RISK_STAGE_IDS} (в порядке sortDealsForBoard), не весь пайплайн —
 *  сотни fetchDocuments разом душат бэк. Поднят с 12 (одна колонка «Счёт») до 40 (три стадии,
 *  цикл 12 расширил охват под очередь «Счета под риском» — риск-счета живут и на protected/
 *  contract, не только в invoice) — см. эффект ниже. ponytail: если стадии регулярно
 *  больше — грузить по видимости/скроллу, а не линейно увеличивать кап. */
const INVOICE_DOCS_CAP = 40;

/** Кнопка «Показать ещё N (из M)» под капом карточек колонки. */
function ShowMore({ total, limit, onMore }: { total: number; limit: number; onMore: () => void }) {
  if (total <= limit) return null;
  return (
    <button
      onClick={onMore}
      className="flex items-center justify-center rounded-xl border border-dashed border-line-strong py-2 text-xs font-medium text-muted hover:bg-sunken"
    >
      Показать ещё {Math.min(CARD_CAP, total - limit)} (из {total})
    </button>
  );
}

const PERIODS = [
  { key: "day", label: "День" },
  { key: "week", label: "Неделя" },
  { key: "month", label: "Месяц" },
  { key: "quarter", label: "Квартал" },
  { key: "year", label: "Год" },
];

/** П1 (решение оператора по сайту вариантов): скорборд — 8 метрик эталонного макета в его
 *  порядке, подписи макетные. Ключи без данных в бэке (расчётные: оплаты, валовая, новые
 *  сделки, конверсия, чек) — честный placeholder «нет данных», НЕ 0, до бэк-расчёта.
 *  Свёрнуто видна одна строка — первые {@link KPI_COLLAPSED_COUNT}; остальные (хвост первичных
 *  + все /sales/kpis) — под кнопкой «Ещё N показателей», ОДНОЙ сплошной сеткой (без пустых дыр). */
const PRIMARY_CELLS: { key: string; label: string; headline?: boolean }[] = [
  { key: "ship_plan", label: "Выручка (отгрузки)", headline: true },
  { key: "payments_vat", label: "Оплаты с НДС" },
  { key: "gross_profit", label: "Прибыль валовая" },
  { key: "new_deals_count", label: "Новые сделки" },
  { key: "won_count", label: "Успешные" },
  { key: "invoice_payment_conv", label: "Конв. счёт→оплата" },
  { key: "calls_all", label: "Звонки (хол.)" },
  { key: "avg_deal", label: "Средний чек" },
];

/** Сколько карточек План/Факт видно в свёрнутом виде — ровно одна строка сетки (xl:6). */
const KPI_COLLAPSED_COUNT = 6;

/** Период в винительном падеже для chip-прогноза («Закроем месяц на ~X% плана»). */
const PERIOD_ACC: Record<string, string> = {
  day: "день", week: "неделю", month: "месяц", quarter: "квартал", year: "год",
};

/** period=«YYYY-MM» — произвольный месяц (input type=month), не relative-ключ. */
const MONTH_PERIOD_RE = /^(\d{4})-(\d{2})$/;

/** Подзаголовок шапки скорборда: контекст периода (как sb-sub макета). */
function periodSubLabel(period: string, now: number | null): string {
  if (now == null) return "";
  const d = new Date(now);
  const y = d.getFullYear();
  const monthMatch = MONTH_PERIOD_RE.exec(period);
  if (monthMatch) {
    const mi = Number(monthMatch[2]) - 1;
    const m = MONTH_NOM[mi] ?? "";
    return `${m[0]?.toUpperCase() ?? ""}${m.slice(1)} ${monthMatch[1]} · выбранный месяц`;
  }
  if (period === "day") return `${d.getDate()} ${MONTH_GEN[d.getMonth()]} ${y} · сегодня`;
  if (period === "week") return "текущая неделя";
  if (period === "month") {
    const m = MONTH_NOM[d.getMonth()];
    return `${m[0].toUpperCase()}${m.slice(1)} ${y}`;
  }
  if (period === "quarter") return `${Math.floor(d.getMonth() / 3) + 1} квартал ${y}`;
  return `${y} год`;
}

function pluralDeals(n: number): string {
  const d10 = n % 10;
  const d100 = n % 100;
  if (d10 === 1 && d100 !== 11) return "сделка";
  if (d10 >= 2 && d10 <= 4 && (d100 < 12 || d100 > 14)) return "сделки";
  return "сделок";
}

function pluralWorkdays(n: number): string {
  const d10 = n % 10;
  const d100 = n % 100;
  if (d10 === 1 && d100 !== 11) return "рабочий день";
  if (d10 >= 2 && d10 <= 4 && (d100 < 12 || d100 > 14)) return "рабочих дня";
  return "рабочих дней";
}

const MONTH_GEN = [
  "января", "февраля", "марта", "апреля", "мая", "июня",
  "июля", "августа", "сентября", "октября", "ноября", "декабря",
];
const MONTH_NOM = [
  "январь", "февраль", "март", "апрель", "май", "июнь",
  "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь",
];

/** Рабочих дней (пн–пт) с текущей даты до конца месяца включительно. */
function workingDaysLeft(now: number): number {
  const d = new Date(now);
  const year = d.getFullYear();
  const month = d.getMonth();
  const lastDay = new Date(year, month + 1, 0).getDate();
  let count = 0;
  for (let day = d.getDate(); day <= lastDay; day++) {
    const wd = new Date(year, month, day).getDay();
    if (wd !== 0 && wd !== 6) count++;
  }
  return count;
}

/** Цикл 15: прогноз маржи воронки — `GET /sales/pipeline/margin-forecast` (та же форма,
 *  что читает pipeline-analytics.tsx). Локальный тип — паттерн, принятый в компонентах
 *  (pipeline-analytics.tsx/deal-metrics.tsx), api.ts не трогаем ради двух полей. */
type MarginForecast = {
  gross_weighted: number | null;
  deals_priced: number;
  deals_total: number;
  reason: string | null;
};

/** Баннер планирования: под конец месяца напоминает составить план на следующий и
 *  согласовать с РОПом (порт sales-board-mockup.html). Считается от текущей даты;
 *  `now` приходит после маунта (см. DealsWorkspace) — до него баннера нет. */
function PlanBanner({ now }: { now: number | null }) {
  if (now == null) return null;
  const left = workingDaysLeft(now);
  if (left > 7) return null; // нудж только в последнюю рабочую неделю месяца
  const d = new Date(now);
  const cur = MONTH_GEN[d.getMonth()];
  const next = MONTH_NOM[(d.getMonth() + 1) % 12];
  return (
    <div className="mt-4 flex flex-wrap items-center gap-3 rounded-xl border border-amber-300/60 bg-amber-50 px-4 py-3 text-[13px] text-amber-900 dark:bg-amber-500/10 dark:text-amber-200">
      <span aria-hidden>📋</span>
      <span>
        До конца {cur} — <b>{left} {pluralWorkdays(left)}</b>. Пора составить личный план на{" "}
        <b>{next}</b> и согласовать с РОПом.
      </span>
      <Link
        href="/crm/rop/planning"
        className="ml-auto rounded-lg bg-accent px-3.5 py-1.5 text-[12.5px] font-semibold text-white hover:bg-accent-ink"
      >
        Составить план на {next}
      </Link>
    </div>
  );
}

/** Вертикальный разделитель pipeline-строки — модульный: React-компилятор запрещает
 *  создавать компоненты во время рендера. */
const Sep = () => <span className="hidden h-4 w-px bg-line sm:block" aria-hidden />;

/** Pipeline-строка под скорбордом (порт макета): живые срезы открытого pipeline —
 *  кол-во/сумма/взвешенный прогноз (SALES-44)/висяки (SALES-43). Маржа (цикл 15) — реальный
 *  прогноз `GET /sales/pipeline/margin-forecast` (marginForecastResult, board.ts); честная
 *  деградация «маржа не рассчитана» вместо демо-ставки, если фасад landed_cost не подключён. */
function PipelineRow({
  stages,
  now,
  fmt,
  chip,
  planGap,
  marginForecast,
}: {
  stages: Stage[];
  now: number | null;
  fmt: (value: number) => string;
  /** П3 (макет): chip-прогноз закрытия периода («Закроем месяц на ~X% плана»). */
  chip?: string | null;
  /** Гэп до плана периода (слайс 3): сколько выручки не хватает и ≈сколько это сделок
   * со средним чеком. null — плана/чека в данных нет (honest-empty, строка не рисуется). */
  planGap?: { gap: number; deals: number; avg: number } | null;
  /** Цикл 15: сырой ответ margin-forecast (батч на всю доску, см. эффект в DealsWorkspace) —
   *  резолвит marginForecastResult (board.ts); null — фетч не пришёл/упал (honest-null). */
  marginForecast: MarginForecast | null;
}) {
  const open = stages.filter(isOpenStage);
  const count = open.reduce((n, s) => n + s.deals.length, 0);
  const sum = open.reduce((n, s) => n + s.deals.reduce((a, d) => a + d.amount, 0), 0);
  const weighted = open.reduce((n, s) => n + stageWeightedSum(s), 0);
  const margin = marginForecastResult(marginForecast);
  const stuck =
    now == null
      ? null
      : stages.reduce((n, s) => n + s.deals.filter((d) => isStuck(d, s.id, now)).length, 0);
  return (
    <div className="mt-4 flex flex-wrap items-center gap-x-5 gap-y-2 rounded-xl bg-surface px-4 py-3 text-[13px] shadow-card">
      <span className="text-muted">
        В работе: <b className="text-ink">{count}</b> {pluralDeals(count)}
      </span>
      <Sep />
      <span className="text-muted">
        Сумма pipeline: <b className="text-ink">{fmt(sum)}</b>
      </span>
      <Sep />
      <span className="text-muted">
        Взвешенный прогноз <span className="text-faint">(выручка)</span>:{" "}
        <b className="text-accent-ink">≈ {fmt(weighted)}</b>
      </span>
      <Sep />
      <span className="text-muted">
        Прогноз маржи <span className="text-faint">(вал. прибыль)</span>:{" "}
        {margin ? (
          <b className="text-money" title={margin.title ?? undefined}>
            ≈ {fmt(margin.amount)}
          </b>
        ) : (
          // ФИКС (адверсарная верификация): reason (цикл 15) объявлен в MarginForecast, но не
          // показан — продавец не отличал «фасад закупок не подключён» от «нет позиций с ценой».
          <b className="font-normal text-muted" title={marginForecast?.reason ?? undefined}>
            маржа не рассчитана
          </b>
        )}
      </span>
      <Sep />
      <span className="text-muted">
        Висяки: <b className="text-amber-600 dark:text-amber-400">{stuck ?? "—"}</b>
      </span>
      {planGap && (
        <>
          <Sep />
          <span
            className="text-muted"
            title="План выручки периода минус факт; сделки — по среднему чеку (факт won или плановый)."
          >
            До плана: <b className="text-ink">{fmt(planGap.gap)}</b> · ≈{planGap.deals}{" "}
            {pluralDeals(planGap.deals)} со ср. чеком {fmt(planGap.avg)}
          </span>
        </>
      )}
      {chip && (
        <span className="ml-auto rounded-lg bg-accent-soft px-2.5 py-1 text-[12.5px] font-semibold text-accent-ink">
          {chip}
        </span>
      )}
    </div>
  );
}

function DraggableDeal({
  deal,
  extras,
  fmt,
  onPreview,
  onOpen,
}: {
  deal: Deal;
  extras: CardExtras;
  fmt: (value: number) => string;
  onPreview: (d: Deal) => void;
  onOpen: (d: Deal) => void;
}) {
  const { attributes, listeners, setNodeRef, isDragging } = useDraggable({ id: deal.id });
  // Click vs double-click: первый клик → setTimeout(230ms) → onPreview;
  // второй клик в окне таймера → clear + onOpen. Глушим встроенный <Link>
  // у DealCard через preventDefault — навигация идёт через router.push в onOpen.
  // Не мешаем клику по интерактивным дочерним (кнопка «Отказ», меню карточки ⋯).
  const clickTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => () => {
    if (clickTimer.current) clearTimeout(clickTimer.current);
  }, []);

  function handleClickCapture(e: React.MouseEvent) {
    const target = e.target as HTMLElement;
    // Кнопки (отказ/звонок) и попап меню ⋯ (data-card-menu) — не глушим их клики.
    if (target.closest("button") || target.closest("[data-card-menu]")) return;
    e.preventDefault();
    e.stopPropagation();
    if (clickTimer.current) {
      clearTimeout(clickTimer.current);
      clickTimer.current = null;
      onOpen(deal);
      return;
    }
    clickTimer.current = setTimeout(() => {
      clickTimer.current = null;
      onPreview(deal);
    }, 230);
  }

  return (
    <div
      ref={setNodeRef}
      data-testid={`deal-card-${deal.id}`}
      {...attributes}
      {...listeners}
      onClickCapture={handleClickCapture}
      className={isDragging ? "opacity-40" : ""}
    >
      <DealCard deal={deal} fmt={fmt} {...extras} />
    </div>
  );
}

function Column({
  stage,
  onStageSaved,
  onAdd,
  fmt,
  stuckCount = 0,
  children,
}: {
  stage: Stage;
  onStageSaved?: (patch: StageDefinitionPatch) => void;
  onAdd?: () => void;
  fmt: (value: number) => string;
  /** Застрявших сделок в колонке (isStuck) — янтарный счётчик в шапке при N>0. */
  stuckCount?: number;
  children: React.ReactNode;
}) {
  const { setNodeRef, isOver } = useDroppable({ id: stage.id });
  // Взвешенная сумма по колонке (SALES-44) — только для открытого pipeline с карточками.
  // Охват — тот же isOpenStage, что и в итоге PipelineRow: иначе cond_lost (5%) показал бы
  // «взвешенно» в колонке, не входя в общий прогноз → Σ колонок ≠ итогу строки.
  const showWeighted = isOpenStage(stage) && stage.deals.length > 0;
  const weighted = stageWeightedSum(stage);
  // F: кап рендера карточек — длинные колонки не рисуют сотни DOM-узлов разом.
  const [limit, setLimit] = useState(CARD_CAP);
  const items = Children.toArray(children);
  return (
    <div className="flex w-[300px] shrink-0 flex-col gap-3">
      <div className="overflow-hidden rounded-xl bg-surface shadow-card">
        <div className="h-1" style={{ backgroundColor: stage.color }} />
        <div className="px-4 py-3">
          <div className="flex items-center justify-between gap-2 font-semibold text-ink">
            <StageHeading stage={stage} onSaved={onStageSaved} />
            <span className="shrink-0 rounded-md bg-sunken px-2 text-xs font-semibold leading-5 text-faint">
              {stage.count}
            </span>
          </div>
          <div className="mt-0.5 text-xs text-muted">
            {stage.count} {pluralDeals(stage.count)} · {fmt(stage.sum)}
          </div>
          {showWeighted && (
            <div className="mt-0.5 text-[11px] font-semibold text-accent-ink">
              взвешенно: {fmt(weighted)}
            </div>
          )}
          {stuckCount > 0 && (
            <div className="mt-0.5 text-[11px] font-semibold text-amber-600 dark:text-amber-400">
              🕒 застряло: {stuckCount}
            </div>
          )}
        </div>
      </div>
      <div
        ref={setNodeRef}
        data-testid={`stage-column-${stage.id}`}
        className={clsx(
          "flex min-h-20 flex-col gap-3 rounded-xl p-1 transition-colors",
          isOver && "bg-accent-soft ring-2 ring-accent",
        )}
      >
        {items.slice(0, limit)}
        <ShowMore total={items.length} limit={limit} onMore={() => setLimit((l) => l + CARD_CAP)} />
        {onAdd && <button
          onClick={onAdd}
          className="flex items-center justify-center gap-1.5 rounded-xl border border-dashed border-line-strong py-2.5 text-xs font-medium text-muted hover:bg-sunken"
        >
          <Plus size={14} /> Добавить сделку
        </button>}
      </div>
    </div>
  );
}

/** «Все вместе» (мокап sales-board-mockup.html, COMBINED, ~1912-1915): доска одной
 *  воронки — заголовок секции + канбан с горизонтальным скроллом колонок. Своя
 *  DndContext на секцию (перенос сделки внутри своей же воронки), reuse Column/DraggableDeal —
 *  логика канбана не дублируется. */
function FunnelSection({
  title,
  funnel,
  organizationColumns,
  color,
  initialStages,
  fmt,
  now,
  cardExtras,
  onPreview,
  onOpen,
  onAddDeal,
  canEditStages = true,
  onError,
  onRequestLoss,
  beginStageChange,
  transitions,
  nextStepEdits,
}: {
  onRequestLoss: (dealId: string) => void;
  beginStageChange: (dealId: string) => () => boolean;
  title: string;
  funnel: string;
  organizationColumns: boolean;
  color: string;
  initialStages: Stage[];
  fmt: (value: number) => string;
  /** Время маунта родителя — для сортировки «деньги × срочность» (sortDealsForBoard). */
  now: number | null;
  cardExtras: (deal: Deal, stageId: string, stages: Stage[]) => CardExtras;
  onPreview: (d: Deal) => void;
  onOpen: (d: Deal) => void;
  onAddDeal?: (stageId: string, sectionStages: Stage[]) => void;
  canEditStages?: boolean;
  /** ФИКС (адверсарная верификация): секция владеет своим стейтом стадий — откат карточки
   *  после неудачного winDeal делает она сама, но сообщение об ошибке рисует родитель
   *  (общий boardMsg-баннер над всей доской, см. DealsWorkspace). */
  onError?: (message: string) => void;
  transitions: RefObject<Set<string>>;
  nextStepEdits: RefObject<Map<string, symbol>>;
}) {
  const [stages, setStages] = useState<Stage[]>(initialStages);
  const [active, setActive] = useState<Deal | null>(null);
  const sensors = useSensors(useSensor(PointerSensor, { activationConstraint: { distance: 8 } }));
  const dndId = useId();

  // Родитель SSR-рефрешит (router.refresh()) после создания сделки в секции — синхронизируем
  // локальный стейт с новым `initialStages`, иначе секция не увидит новую карточку.
  useEffect(() => {
    setStages(initialStages);
  }, [initialStages]);

  function handleDragStart(e: DragStartEvent) {
    const id = String(e.active.id);
    setActive(stages.flatMap((s) => s.deals).find((d) => d.id === id) ?? null);
  }

  async function handleDragEnd(e: DragEndEvent) {
    setActive(null);
    const dealId = String(e.active.id);
    const targetStage = e.over ? String(e.over.id) : null;
    if (!targetStage) return;
    if (transitions.current.has(dealId)) { onError?.(TRANSITION_PENDING_MSG); return; }
    const isCurrent = beginStageChange(dealId);
    const source = stages.find((stage) => stage.deals.some((deal) => deal.id === dealId));
    const found = source?.deals.find((deal) => deal.id === dealId);
    const nextStepEdit = nextStepEdits.current.get(dealId);
    const winning = targetStage.endsWith("won");
    const shouldAutoFill = Boolean(found && shouldAutoAssignNextStep(found, targetStage));
    let needsLoss = false;
    try {
      const ok = await runTransition(transitions, dealId, async () => {
        needsLoss = await lossGate(dealId, targetStage);
        if (!isCurrent() || needsLoss) return false;
        return saveBoardStage(dealId, source && { stageId: source.id, funnel }, targetStage, {
          configured: organizationColumns || funnel === "tenders", winning, allowAutomatic: shouldAutoFill,
          isCurrent, nextStepUnchanged: () => nextStepEdits.current.get(dealId) === nextStepEdit,
        });
      });
      if (!isCurrent()) return;
      if (needsLoss) { onRequestLoss(dealId); return; }
      if (!ok) {
        onError?.(ok === null ? TRANSITION_PENDING_MSG : winning ? WIN_FAILED_MSG : STAGE_FAILED_MSG);
        return;
      }
      const savedFields = typeof ok === "object" && nextStepEdits.current.get(dealId) === nextStepEdit
        ? fieldsFromConfirmedStage(ok) : null;
      setStages((prev) => {
        const updated = moveDealToStage(prev, dealId, targetStage);
        return savedFields ? patchStages(updated, dealId, savedFields) : updated;
      });
      if (ok === true && nextStepEdits.current.get(dealId) === nextStepEdit && shouldAutoFill) {
        patchSectionNextStep(dealId, autoNextStepPatch(targetStage));
      }
    } catch (error) {
      if (isCurrent()) onError?.(error instanceof Error ? error.message : STAGE_FAILED_MSG);
    }
  }

  /** Патч полей из меню карточки (⋯): доска секции живёт в локальном стейте —
   *  оптимистично правим здесь + fire-and-forget PATCH бэку. */
  function patchSectionDeal(dealId: string, fields: DealCardPatch) {
    setStages((prev) => patchStages(prev, dealId, fields));
    void updateDeal(dealId, fields);
  }

  /** Слайс 4: назначить/очистить следующий шаг из композера карточки секции «Все вместе» —
   *  тот же оптимистичный патч + PATCH бэку, что и на основной доске (handleNextStep),
   *  но пишет в локальный стейт секции. Гашение legacy — в nextStepFields (board.ts). */
  function patchSectionNextStep(dealId: string, patch: NextStepPatch) {
    nextStepEdits.current.set(dealId, Symbol());
    setStages((prev) => patchStages(prev, dealId, nextStepFields(patch)));
    void updateDeal(dealId, { next_step: patch.text, next_step_at: patch.atISO });
  }

  const total = stages.reduce((n, s) => n + s.count, 0);

  return (
    <div className="mt-5">
      <div
        className="mb-2.5 flex items-center gap-2 border-l-[3px] pl-2.5 text-sm font-bold text-ink"
        style={{ borderColor: color }}
      >
        <span aria-hidden>▦</span>
        {title}
        <span className="text-xs font-normal text-faint">
          · {total} {pluralDeals(total)}
        </span>
      </div>
      <DndContext id={dndId} sensors={sensors} onDragStart={handleDragStart} onDragEnd={handleDragEnd}>
        <div className="flex gap-4 overflow-x-auto pb-2 thin-scroll">
          {stages.map((stage) => {
            const extrasByDeal = sortDealsForBoard(stage.deals, stage.id, now).map(
              (deal) => [deal, cardExtras(deal, stage.id, stages)] as const,
            );
            return (
              <Column
                key={stage.id}
                stage={stage}
                fmt={fmt}
                onStageSaved={canEditStages ? (patch) => setStages((previous) => previous.map((row) => row.id === stage.id ? { ...row, ...patch } : row)) : undefined}
                stuckCount={extrasByDeal.filter(([, x]) => x.stuck).length}
                onAdd={onAddDeal ? () => onAddDeal(stage.id, stages) : undefined}
              >
                {extrasByDeal.map(([deal, extras]) => (
                  <DraggableDeal
                    key={deal.id}
                    deal={deal}
                    extras={{
                      ...extras,
                      onUpdate: (f) => patchSectionDeal(deal.id, f),
                      onNextStep: (patch) => patchSectionNextStep(deal.id, patch),
                    }}
                    fmt={fmt}
                    onPreview={onPreview}
                    onOpen={onOpen}
                  />
                ))}
              </Column>
            );
          })}
        </div>
        <DragOverlay>
          {active ? (
            <div className="w-[280px] rotate-2">
              <DealCard deal={active} fmt={fmt} />
            </div>
          ) : null}
        </DragOverlay>
      </DndContext>
    </div>
  );
}

/** Колонка группировки «По датам действий» (П4) — как {@link Column}, но без drag&drop
 * (перенос карточки сюда не меняет её дату шага) и с фикс. цветом бакета вместо стадии. */
function DateColumn({
  bucket,
  fmt,
  children,
}: {
  bucket: { id: string; title: string; color: string; deals: Deal[] };
  fmt: (value: number) => string;
  children: React.ReactNode;
}) {
  const sum = bucket.deals.reduce((a, d) => a + d.amount, 0);
  // F: тот же кап карточек, что и в стадийной колонке (бакет «Без даты» собирает сотни сделок).
  const [limit, setLimit] = useState(CARD_CAP);
  const items = Children.toArray(children);
  return (
    <div className="flex w-[300px] shrink-0 flex-col gap-3">
      <div className="overflow-hidden rounded-xl bg-surface shadow-card">
        <div className="h-1" style={{ backgroundColor: bucket.color }} />
        <div className="px-4 py-3">
          <div className="flex items-center justify-between gap-2 font-semibold text-ink">
            <span className="truncate">{bucket.title}</span>
            <span className="shrink-0 rounded-md bg-sunken px-2 text-xs font-semibold leading-5 text-faint">
              {bucket.deals.length}
            </span>
          </div>
          <div className="mt-0.5 text-xs text-muted">
            {bucket.deals.length} {pluralDeals(bucket.deals.length)} · {fmt(sum)}
          </div>
        </div>
      </div>
      <div className="flex min-h-20 flex-col gap-3 rounded-xl p-1">
        {bucket.deals.length > 0 ? (
          <>
            {items.slice(0, limit)}
            <ShowMore
              total={items.length}
              limit={limit}
              onMore={() => setLimit((l) => l + CARD_CAP)}
            />
          </>
        ) : (
          <div className="rounded-xl border border-dashed border-line-strong py-4 text-center text-xs text-faint">
            Пусто
          </div>
        )}
      </div>
    </div>
  );
}

/** Карточка сделки для группировки «По датам действий» — тот же клик-превью/двойной клик
 * что и {@link DraggableDeal}, но без dnd-kit хуков (тащить между датами тут нельзя). */
function StaticDealCard({
  deal,
  extras,
  fmt,
  onPreview,
  onOpen,
}: {
  deal: Deal;
  extras: CardExtras;
  fmt: (value: number) => string;
  onPreview: (d: Deal) => void;
  onOpen: (d: Deal) => void;
}) {
  const clickTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => () => {
    if (clickTimer.current) clearTimeout(clickTimer.current);
  }, []);

  function handleClickCapture(e: React.MouseEvent) {
    const target = e.target as HTMLElement;
    if (target.closest("button") || target.closest("[data-card-menu]")) return;
    e.preventDefault();
    e.stopPropagation();
    if (clickTimer.current) {
      clearTimeout(clickTimer.current);
      clickTimer.current = null;
      onOpen(deal);
      return;
    }
    clickTimer.current = setTimeout(() => {
      clickTimer.current = null;
      onPreview(deal);
    }, 230);
  }

  return (
    <div data-testid={`deal-card-${deal.id}`} onClickCapture={handleClickCapture}>
      <DealCard deal={deal} fmt={fmt} {...extras} />
    </div>
  );
}

// ── План/Факт: компактный скорборд (перенос блока с sales-board-mockup.html) ────
// Доля прошедшего времени периода (0..1) из реального `now` — база метки темпа и прогноза run-rate.
function periodElapsed(now: number, period: string): number {
  const d = new Date(now);
  const clamp = (x: number) => Math.max(0.02, Math.min(1, x));
  const dayFrac = (d.getHours() * 60 + d.getMinutes()) / (24 * 60);
  if (period === "day") {
    const cur = d.getHours() * 60 + d.getMinutes();
    return clamp((cur - 9 * 60) / (18 * 60 - 9 * 60)); // рабочий день 9:00–18:00
  }
  if (period === "week") {
    const dow = (d.getDay() + 6) % 7; // 0=Пн … 6=Вс
    return clamp((Math.min(dow, 5) + (dow < 5 ? dayFrac : 0)) / 5); // Пн–Пт
  }
  if (period === "month") {
    const dim = new Date(d.getFullYear(), d.getMonth() + 1, 0).getDate();
    return clamp((d.getDate() - 1 + dayFrac) / dim);
  }
  if (period === "quarter") {
    const qs = new Date(d.getFullYear(), Math.floor(d.getMonth() / 3) * 3, 1).getTime();
    const qe = new Date(d.getFullYear(), Math.floor(d.getMonth() / 3) * 3 + 3, 1).getTime();
    return clamp((now - qs) / (qe - qs));
  }
  const ys = new Date(d.getFullYear(), 0, 1).getTime();
  const ye = new Date(d.getFullYear() + 1, 0, 1).getTime();
  return clamp((now - ys) / (ye - ys));
}

/** Светофор выполнения (Сделки 2.0): ≥100 зелёный · ≥70 янтарь · иначе красный. */
function kpiTone(pct: number): { bar: string; text: string; dot: string } {
  if (pct >= 100) return { bar: "bg-emerald-500", text: "text-emerald-600 dark:text-emerald-400", dot: "bg-emerald-500" };
  if (pct >= 70) return { bar: "bg-amber-500", text: "text-amber-600 dark:text-amber-400", dot: "bg-amber-500" };
  return { bar: "bg-red-500", text: "text-red-600 dark:text-red-400", dot: "bg-red-500" };
}

/** Цвет прогноза (продажи: больше — лучше). */
function projClass(pct: number): string {
  if (pct >= 100) return "text-emerald-600 dark:text-emerald-400";
  if (pct >= 85) return "text-amber-600 dark:text-amber-400";
  return "text-red-600 dark:text-red-400";
}

/** Ячейка-заглушка для метрик макета без данных в бэке: честное «нет данных», НЕ 0. */
function PlanFactPlaceholder({ label }: { label: string }) {
  return (
    <div className="min-w-0 bg-surface px-4 py-3">
      <div className="min-h-[2.2em] text-[11.5px] leading-tight text-muted">{label}</div>
      <div className="mt-1.5 text-[22px] font-bold leading-none tracking-tight text-faint">—</div>
      <div className="relative mt-2 h-1.5 overflow-hidden rounded-full bg-sunken" />
      <div className="mt-1.5 text-[11px] text-faint">нет данных · появится с бэк-расчётом</div>
    </div>
  );
}

/** Ячейка План/Факт: разметка как в скорборде мокапа (плоская, без карточки-бокса). */
function PlanFactCell({
  kpi,
  fmt,
  elapsed,
  onLog,
  label,
  headline = false,
  subnote,
}: {
  kpi: Kpi;
  fmt: (v: number) => string;
  elapsed: number | null;
  onLog?: () => void;
  /** Переопределение подписи (первичный ряд использует подписи макета). */
  label?: string;
  /** Первая метрика макета — крупнее (cell.headline). */
  headline?: boolean;
  /** Доп. строка под значением (напр. «из них N хол.»). */
  subnote?: string;
}) {
  const t = kpiTone(kpi.percent);
  const value = kpi.money ? fmt(kpi.value) : kpi.value;
  const target = kpi.money ? fmt(kpi.target) : kpi.target;
  // прогноз run-rate — только когда прошло ≥10% периода (иначе оценка неустойчива).
  const showProj = elapsed != null && elapsed >= 0.1 && kpi.target > 0;
  const projVal = showProj ? Math.round(kpi.value / elapsed) : 0;
  const projPct = showProj ? Math.round((projVal / kpi.target) * 100) : 0;
  return (
    <div className="min-w-0 bg-surface px-4 py-3">
      <div className="flex items-start justify-between gap-2">
        <div className="min-h-[2.2em] text-[11.5px] leading-tight text-muted">{label ?? kpi.label}</div>
        {onLog && !kpi.money && (
          <button
            onClick={onLog}
            title="Отметить (+1)"
            className="flex h-5 w-5 shrink-0 items-center justify-center rounded-md text-faint hover:bg-sunken hover:text-accent-ink"
          >
            <Plus size={14} />
          </button>
        )}
      </div>
      <div
        className={clsx(
          "mt-1.5 font-bold leading-none tracking-tight text-ink",
          headline ? "text-[26px]" : "text-[22px]",
        )}
      >
        {value}
      </div>
      <div className="mt-1 text-[12.5px] font-normal text-faint">из {target}</div>
      {subnote && <div className="mt-0.5 text-[11px] text-faint">{subnote}</div>}
      <div className="relative mt-2 h-1.5 overflow-hidden rounded-full bg-sunken">
        <div className={`h-full rounded-full ${t.bar}`} style={{ width: `${Math.min(kpi.percent, 100)}%` }} />
        {elapsed != null && (
          <span
            className="absolute -top-px -bottom-px w-0.5 bg-ink/40"
            style={{ left: `${Math.min(elapsed * 100, 100)}%` }}
            title={`нужно к этому моменту: ${Math.round(elapsed * 100)}%`}
          />
        )}
      </div>
      <div className={`mt-1.5 flex items-center gap-1.5 text-[11px] font-semibold ${t.text}`}>
        <span className={`h-1.5 w-1.5 rounded-full ${t.dot}`} />
        {kpi.percent}% выполнено
      </div>
      {showProj && (
        <div className="mt-1 text-[11px] text-muted">
          → идём на <span className="font-bold text-ink">{kpi.money ? fmt(projVal) : projVal}</span>{" "}
          <span className={`font-bold ${projClass(projPct)}`}>({projPct}%)</span>
        </div>
      )}
    </div>
  );
}

/** Цвет заголовка секции в «Все вместе» (мокап sales-board-mockup.html, COMBINED) по
 *  коду воронки; неизвестный код (созданный через редактор стадий) — акцентный дефолт. */
const FUNNEL_SECTION_COLOR: Record<string, string> = {
  new_clients: "#2563EB",
  repeat_clients: "#FB923C",
  tenders: "#14B8A6",
};

export function DealsWorkspace({
  funnel = "new_clients",
  boardDemo = false,
  initialStages,
  initialKpis,
  funnelTabs,
  combinedStages: initialCombinedStages,
  organizationColumns = false,
  organizationColumnsUnavailable = false,
  directBoardCreationScope,
  demoData = false,
  authError = false,
  kpiAccessDenied = false,
  ownerId,
  canAssignOwner = false,
}: {
  funnel?: string;
  boardDemo?: boolean;
  initialStages: Stage[];
  initialKpis: Kpi[];
  funnelTabs?: React.ReactNode;
  /** «Все вместе» (funnel=all): доска каждой воронки своей секцией, одна под другой. */
  combinedStages?: { code: string; title: string; stages: Stage[]; demo?: boolean }[];
  organizationColumns?: boolean;
  organizationColumnsUnavailable?: boolean;
  directBoardCreationScope?: DealBoardScope;
  /** SSR-фетч доски упал в mock-fallback (backend недоступен) — показать плашку «демо». */
  demoData?: boolean;
  /** SSR-фетч доски вернул 401/403 — не показывать пустую/демо-доску без пояснения. */
  authError?: boolean;
  /** Общие KPI могут быть закрыты при разрешённой личной доске. */
  kpiAccessDenied?: boolean;
  /** Владелец плана: когда задан, «План» скорборда берётся из согласованного PlanTarget. */
  ownerId?: number;
  /** Только admin/director/commercial получают UI выбора owner_id. */
  canAssignOwner?: boolean;
}) {
  const router = useRouter();
  const pathname = usePathname();
  const { fmt } = useCurrency();
  // SSR может показать доску раньше, чем React подключит обработчики кликов.
  // Этот маркер даёт E2E надёжную границу гидрации без искусственных задержек.
  const [clientReady, setClientReady] = useState(false);
  const [stages, setStages] = useState<Stage[]>(initialStages);
  const [combinedStages, setCombinedStages] = useState(initialCombinedStages);
  const previousInitial = useRef({ stages: initialStages, combined: initialCombinedStages });
  // All board sections and the drawer share the same per-deal ordering.
  // A superseded preflight must never dispatch a stage write or roll back newer UI.
  const stageOperations = useRef(new Map<string, number>());
  function beginStageChange(dealId: string) {
    const generation = captureAuthGeneration();
    const token = (stageOperations.current.get(dealId) ?? 0) + 1;
    stageOperations.current.set(dealId, token);
    return () => stageOperations.current.get(dealId) === token && captureAuthGeneration() === generation;
  }
  useEffect(() => {
    if (previousInitial.current.stages === initialStages && previousInitial.current.combined === initialCombinedStages) return;
    previousInitial.current = { stages: initialStages, combined: initialCombinedStages };
    let current = true;
    queueMicrotask(() => { if (current) { setStages(initialStages); setCombinedStages(initialCombinedStages); } });
    return () => { current = false; };
  }, [initialStages, initialCombinedStages]);
  const [kpis, setKpis] = useState<Kpi[]>(initialKpis);
  // Доска по владельцу (owner-план) стартует с «месяца»: оверрайд согласованным планом на бэке
  // применяется только к месячному периоду (месячная цель когерентна лишь с месячным фактом).
  const [period, setPeriod] = useState(ownerId != null ? "month" : "day");
  const [activeDeal, setActiveDeal] = useState<Deal | null>(null);
  // single-click по сделке открывает drawer-preview (sales-card-expanded.html);
  // double-click уходит на /crm/deals/[id] (полная страница, sales-card-full.html).
  const [previewDeal, setPreviewDeal] = useState<Deal | null>(null);
  // Цикл 13 (решение оператора): три прежние отдельные очереди-панели («Фокус дня»/
  // «Счета под риском»/«Дожать до плана») объединены в один кокпит «Что делать» с
  // 3 вкладками — один open-стейт + текущая вкладка вместо трёх независимых панелей.
  const [cockpitOpen, setCockpitOpen] = useState(false);
  const [cockpitTab, setCockpitTab] = useState<CockpitTab>("now");
  // callDeal = открыто окно звонка по этой сделке (тот же кокпит, что и у лида).
  const [callDeal, setCallDeal] = useState<Deal | null>(null);
  const [createOpening, setCreateOpening] = useState<{
    stageId: string;
    funnel: string;
    draftKey: string | null;
    boardScope?: DealBoardScope;
    sectionStages?: Stage[];
    authGeneration: string | null;
    draft?: CreateDealDraft;
    attempt?: BoardCreateAttempt;
  } | null>(null);
  const createDrafts = useRef(new Map<string, CreateDealDraft>());
  const [query, setQuery] = useState("");

  useEffect(() => {
    setClientReady(true);
  }, []);

  // Фильтры шапки — не локальный state: кнопка «Фильтры» живёт в шапке страницы (FiltersMenu,
  // решение оператора), отдельное поддерево React от доски. Тот же URL-паттерн, что у `funnel`:
  // ?priority= (приоритет), ?owner= (ответственный), ?attn= (внимание: overdue | no_step).
  const searchParams = useSearchParams();
  const priority = searchParams.get("priority");
  const ownerFilter = searchParams.get("owner");
  const attn = searchParams.get("attn");
  const [view, setView] = useState<"board" | "list">("board");
  // П4 (слайс 4): переключатель группировки канбана — по стадиям (умолчание) / по датам
  // следующего действия (next_step_at). Действует только для view="board".
  const [groupBy, setGroupBy] = useState<"stage" | "dates">("stage");
  const [stuckOnly, setStuckOnly] = useState(false);
  // Быстрый фильтр «действие сегодня/завтра» (мокап: actSeg «🔴 На сегодня / 🟠 На завтра»,
  // повторный клик снимает). Дата — next_step_at через канон dateBucketId (board.ts).
  const [actFilter, setActFilter] = useState<"today" | "tomorrow" | null>(null);
  const boardHref = dealBoardHref(searchParams);

  function openDeal(dealId: string) {
    router.push(rememberDealBoardSelection(searchParams, { dealId, query, view, groupBy, stuckOnly, actFilter }));
  }

  useEffect(() => {
    let active = true;
    queueMicrotask(() => {
      if (!active) return;
      const selection = takeDealBoardSelection(boardHref);
      if (!selection) return;
      setQuery(selection.query);
      setView(selection.view);
      setGroupBy(selection.groupBy);
      setStuckOnly(selection.stuckOnly);
      setActFilter(selection.actFilter);
      const sourceStages = initialCombinedStages?.flatMap((section) => section.stages) ?? initialStages;
      const selected = sourceStages.flatMap((stage) => stage.deals).find((deal) => deal.id === selection.dealId);
      setPreviewDeal(selected ?? null);
    });
    return () => { active = false; };
  }, [boardHref, initialCombinedStages, initialStages]);

  const [now, setNow] = useState<number | null>(null);
  const [boardMsg, setBoardMsg] = useState<string | null>(null);
  const [lossReasons, setLossReasons] = useState<LossReason[]>(LOSS_REASONS);
  const [losing, setLosing] = useState<{ dealId: string; label: string; onClosed?: () => void } | null>(null);
  const transitions = useRef(new Set<string>());
  const nextStepEdits = useRef(new Map<string, symbol>());
  // П1: второй ряд метрик под стрелкой «Ещё N показателей» (состояние переживает перезагрузку).
  const [moreKpis, setMoreKpis] = useState(false);
  // П2: «план продаж согласован РОПом» в подзаголовке — если на текущий месяц есть approved-план.
  const [planApproved, setPlanApproved] = useState(false);
  // Слайс 6 (C) + цикл 12: последний счёт сделки — dealId → {validUntil, status,
  // reserveStatus, number, amount}; наполняется батч-фетчем после маунта (см. эффект ниже).
  // Обслуживает и бейдж колонки «Счёт» (invoiceBadge), и очередь «Счета под риском»
  // (invoicesAtRisk, board.ts) — общий набор полей, один батч на обоих потребителей.
  const [invoiceDocs, setInvoiceDocs] = useState<
    Map<
      string,
      { validUntil: string | null; status: string; reserveStatus: string; number: string; amount: number }
    >
  >(new Map());
  // Цикл 12 + находка opus: сколько сделок поздних стадий не влезло в INVOICE_DOCS_CAP —
  // честный хвост «+N не проверено» в очереди «Счета под риском» (не роняем счета молча).
  // Производное от initialStages (не state+effect — иначе setState-в-эффекте).
  const invoiceScanUncovered = useMemo(() => {
    const candidates = RISK_STAGE_IDS.reduce((n, stageId) => {
      const s = initialStages.find((st) => st.id === stageId);
      return n + (s ? s.deals.length : 0);
    }, 0);
    return Math.max(0, candidates - INVOICE_DOCS_CAP);
  }, [initialStages]);
  // Цикл 11: входящий сигнал «клиент ждёт ответа» — dealId → {unread, missed}; наполняется
  // батч-фетчем ниже (два агрегатных вызова на всю доску, не по колонке/сделке).
  // Цикл 17: + waitingSince (created_at старейшего непрочитанного, ISO) — возраст ожидания
  // на бейдже карточки (formatWaitAge, board.ts); null — непрочитанных нет либо бэк старый.
  const [inboundSignals, setInboundSignals] = useState<
    Map<string, { unread: number; missed: number; waitingSince: string | null }>
  >(new Map());
  // Цикл 14: статус одобрения РОП — dealId → status последнего согласования (по max id среди
  // approvals с entity_ref==="deal:{id}"); наполняется ОДНИМ агрегатным батчем fetchApprovals({})
  // после маунта (см. эффект ниже), тот же паттерн, что invoiceDocs/inboundSignals выше.
  const [approvals, setApprovals] = useState<Map<string, string>>(new Map());
  // Цикл 15: прогноз маржи воронки — ОДИН агрегатный фетч на всю доску (не по колонке/сделке),
  // тот же паттерн, что invoiceDocs/inboundSignals/approvals выше; резолвит marginForecastResult
  // (board.ts) в PipelineRow. null — фетч ещё не пришёл/упал (honest-null, см. эффект ниже).
  const [marginForecast, setMarginForecast] = useState<MarginForecast | null>(null);

  // Время фиксируем после маунта: иначе SSR и клиент посчитают «дни в стадии» (SALES-43) по
  // разным часам и React ругнётся на расхождение гидрации. До маунта (now=null) бейджи дней
  // и фильтр висяков ничего не показывают. Заодно тянем актуальный справочник причин отказа.
  useEffect(() => {
    queueMicrotask(() => setNow(Date.now()));
    void fetchLossReasons().then((reasons) => {
      if (reasons.length) setLossReasons(reasons);
    });
    // П1: восстановить состояние стрелки «Ещё показатели».
    try {
      if (localStorage.getItem("deals_kpis_more") === "1") setMoreKpis(true);
    } catch {}
    // П2: согласован ли план текущего месяца (для подзаголовка шапки скорборда).
    const d = new Date();
    const periodKey = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
    void fetchPlans({ period_type: "month", period_key: periodKey }).then((plans) => {
      if (plans.some((p) => p.status === "approved")) setPlanApproved(true);
    });
  }, []);

  // Слайс 6 (C) + цикл 12: статус счёта — ленивый батч по загрузке доски, первые
  // INVOICE_DOCS_CAP сделок ПО ТРЁМ СТАДИЯМ {@link RISK_STAGE_IDS} (было — только колонка
  // «Счёт»; цикл 12 расширил охват под очередь «Счета под риском», не сузив прежний —
  // invoice-стадия конкатенируется первой, поэтому карточки колонки «Счёт» получают строгое
  // надмножество прежнего топ-12, ревью f4f825d остаётся в силе). Однократно от начальной
  // доски SSR (initialStages), не от живого `stages` — иначе drag&drop/фильтры триггерили бы
  // рефетч.
  useEffect(() => {
    // кап берём в ПОРЯДКЕ РЕНДЕРА колонок (sortDealsForBoard по каждой стадии), а не в
    // порядке ответа бэка (по id) — иначе бейджи/риск-очередь доставались бы случайному
    // подмножеству (ревью f4f825d)
    // кап-хвост «+N не проверено» считается отдельным useMemo (invoiceScanUncovered) —
    // здесь только цели фетча в порядке рендера колонок.
    const targets = RISK_STAGE_IDS.flatMap((stageId) => {
      const s = initialStages.find((st) => st.id === stageId);
      return s ? sortDealsForBoard(s.deals, stageId, Date.now()) : [];
    }).slice(0, INVOICE_DOCS_CAP);
    void Promise.all(
      targets.map((d) => fetchDocuments(d.id).then((docs) => [d.id, docs] as const)),
    ).then((results) => {
      const map = new Map<
        string,
        { validUntil: string | null; status: string; reserveStatus: string; number: string; amount: number }
      >();
      for (const [dealId, docs] of results) {
        const latest = docs.filter((doc) => doc.kind === "invoice").sort((a, b) => b.id - a.id)[0];
        if (latest) {
          map.set(dealId, {
            validUntil: latest.valid_until,
            status: latest.status,
            reserveStatus: latest.reserve_status,
            number: latest.number,
            amount: latest.amount,
          });
        }
      }
      setInvoiceDocs(map);
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Цикл 11: «клиент ждёт ответа» — ленивый батч ДВУХ агрегатных вызовов (не пер-сделочный,
  // не по колонке — в отличие от invoiceDocs выше это сигнал для ВСЕЙ доски: тёплый клиент
  // не должен быть виден только в одной колонке). Однократно от маунта; ignore-флаг —
  // как в соседних эффектах, гейт от записи в размонтированный компонент.
  useEffect(() => {
    let ignore = false;
    void Promise.all([fetchChatSignals(), fetchCalls({ status: "missed" })]).then(([chats, calls]) => {
      if (ignore) return;
      const map = new Map<string, { unread: number; missed: number; waitingSince: string | null }>();
      for (const chat of chats) {
        if (chat.deal_id == null || !chat.unread) continue;
        map.set(String(chat.deal_id), { unread: chat.unread, missed: 0, waitingSince: chat.waiting_since });
      }
      for (const call of calls) {
        if (call.deal_id == null || call.direction !== "in") continue;
        const key = String(call.deal_id);
        const cur = map.get(key) ?? { unread: 0, missed: 0, waitingSince: null };
        map.set(key, { ...cur, missed: cur.missed + 1 });
      }
      setInboundSignals(map);
    });
    return () => {
      ignore = true;
    };
  }, []);

  // Цикл 14: статус одобрения РОП — ОДИН агрегатный вызов fetchApprovals({}) на всю доску
  // (бэк отдаёт ВСЕ согласования без параметров), как и invoiceDocs/inboundSignals выше;
  // мапим на dealId по entity_ref==="deal:{id}", берём статус согласования с MAX id (последнее).
  useEffect(() => {
    let ignore = false;
    void fetchApprovals({}).then((list) => {
      if (ignore) return;
      const map = new Map<string, string>();
      const maxId = new Map<string, number>();
      for (const a of list) {
        if (!a.entity_ref.startsWith("deal:")) continue;
        const dealId = a.entity_ref.slice("deal:".length);
        const prevMax = maxId.get(dealId);
        if (prevMax == null || a.id > prevMax) {
          maxId.set(dealId, a.id);
          map.set(dealId, a.status);
        }
      }
      setApprovals(map);
    });
    return () => {
      ignore = true;
    };
  }, []);

  // Цикл 15: прогноз маржи воронки — ОДИН агрегатный GET /sales/pipeline/margin-forecast на
  // всю доску (тот же паттерн, что invoiceDocs/inboundSignals/approvals выше); заменяет
  // DEMO_MARGIN_RATE в PipelineRow. Воронка — из URL (?funnel=, тот же код, что SSR отрисовал
  // текущую доску); «Все вместе» (combinedStages) — маржа ПЕРВОЙ секции, тот же ponytail-охват,
  // что уже принят у focusQueue/PipelineRow (см. комментарии выше). funnel/combinedStages
  // намеренно НЕ в deps — смена воронки идёт через key-remount секции (проверено верификацией),
  // ре-триггерить эффект по ним не нужно.
  //
  // ФИКС (адверсарная верификация): эндпоинт поддерживает owner=, а фронт его не слал — при
  // доске, отфильтрованной по менеджеру (?owner=), count/sum считались по отфильтрованным
  // stages, а маржа — по всей воронке (несогласованные числа в PipelineRow). ownerFilter — в
  // deps: смена ответственного теперь рефетчит прогноз.
  // ponytail: снимок на момент загрузки — при dnd weighted живёт, маржа не рефетчится
  // (пересчитать на клиенте нельзя без landed cost); рефетч по смене owner/маунту достаточен.
  useEffect(() => {
    let ignore = false;
    const funnel = combinedStages?.[0]?.code ?? searchParams.get("funnel") ?? "new_clients";
    const params = new URLSearchParams({ funnel });
    if (ownerFilter) params.set("owner", ownerFilter);
    void fetch(`/api/sales/pipeline/margin-forecast?${params.toString()}`, {
      cache: "no-store",
    })
      .then((r) => (r.ok ? (r.json() as Promise<MarginForecast>) : null))
      .then((data) => {
        if (!ignore) setMarginForecast(data);
      })
      .catch(() => {
        if (!ignore) setMarginForecast(null);
      });
    return () => {
      ignore = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ownerFilter]);

  function toggleMoreKpis() {
    // Запись вне updater-а: side-effect внутри setState под StrictMode дёргается дважды.
    const next = !moreKpis;
    setMoreKpis(next);
    try {
      localStorage.setItem("deals_kpis_more", next ? "1" : "0");
    } catch {}
  }

  const sensors = useSensors(useSensor(PointerSensor, { activationConstraint: { distance: 8 } }));
  // Стабильный id для DndContext: dnd-kit иначе сидит aria-describedby модульным
  // счётчиком, который расходится между SSR и клиентом → ошибка гидрации. useId
  // даёт одинаковое значение на сервере и при гидрации.
  const dndId = useId();

  function handleDragStart(e: DragStartEvent) {
    const id = String(e.active.id);
    setActiveDeal(stages.flatMap((s) => s.deals).find((d) => d.id === id) ?? null);
  }

  function findDeal(id: string): { deal: Deal; stageId: string; funnel: string; combined?: boolean } | null {
    for (const s of stages) {
      const deal = s.deals.find((d) => d.id === id);
      if (deal) return { deal, stageId: s.id, funnel: combinedStages?.[0]?.code ?? funnel };
    }
    // «Все вместе» + группировка «По датам»/«Список» (см. рендер ниже) сплющивают все секции
    // в один список — сделка может жить только в combinedStages, не в основном `stages`.
    if (combinedStages) {
      for (const sec of combinedStages) {
        for (const s of sec.stages) {
          const deal = s.deals.find((d) => d.id === id);
          if (deal) return { deal, stageId: s.id, funnel: sec.code, combined: true };
        }
      }
    }
    return null;
  }

  /** Открыть модалку отказа (SALES-40): причина обязательна, без неё сделку не слить. */
  function openLose(dealId: string, onClosed?: () => void) {
    beginStageChange(dealId);
    const found = findDeal(dealId);
    if (!found) return;
    setLosing({ dealId, label: `№ ${found.deal.number} · ${found.deal.company}`, onClosed });
  }

  async function handleDragEnd(e: DragEndEvent) {
    setActiveDeal(null);
    const dealId = String(e.active.id);
    const targetStage = e.over ? String(e.over.id) : null;
    if (!targetStage) return;
    if (transitions.current.has(dealId)) { setBoardMsg(TRANSITION_PENDING_MSG); return; }
    const isCurrent = beginStageChange(dealId);
    const found = findDeal(dealId);
    const nextStepEdit = nextStepEdits.current.get(dealId);
    const winning = targetStage.endsWith("won");
    const shouldAutoFill = Boolean(found?.deal && shouldAutoAssignNextStep(found.deal, targetStage));
    let needsLoss = false;
    try {
      const ok = await runTransition(transitions, dealId, async () => {
        needsLoss = await lossGate(dealId, targetStage);
        if (!isCurrent() || needsLoss) return false;
        return saveBoardStage(dealId, found ?? undefined, targetStage, {
          configured: organizationColumns || (found?.funnel ?? funnel) === "tenders", winning,
          allowAutomatic: shouldAutoFill, isCurrent, nextStepUnchanged: () => nextStepEdits.current.get(dealId) === nextStepEdit,
        });
      });
      if (!isCurrent()) return;
      if (needsLoss) { openLose(dealId); return; }
      if (!ok) {
        setBoardMsg(ok === null ? TRANSITION_PENDING_MSG : winning ? WIN_FAILED_MSG : STAGE_FAILED_MSG);
        return;
      }
      const savedFields = typeof ok === "object" && nextStepEdits.current.get(dealId) === nextStepEdit
        ? fieldsFromConfirmedStage(ok) : null;
      setStages((prev) => {
        const updated = moveDealToStage(prev, dealId, targetStage);
        return savedFields ? patchStages(updated, dealId, savedFields) : updated;
      });
      if (ok === true && nextStepEdits.current.get(dealId) === nextStepEdit && shouldAutoFill) {
        handleNextStep(dealId, autoNextStepPatch(targetStage));
      }
    } catch (error) {
      if (isCurrent()) setBoardMsg(error instanceof Error ? error.message : STAGE_FAILED_MSG);
    }
  }

  async function handleCreate(
    input: DealInput, onStageValidation?: (message: string) => void, draft?: CreateDealDraft,
  ): Promise<boolean> {
    if (!createOpening || captureAuthGeneration() !== createOpening.authGeneration) return false;
    const { draftKey, boardScope, attempt } = createOpening;
    const scoped = { ...input, funnel: createOpening.funnel };
    let created;
    if (boardScope) {
      if (!draftKey || !draft) return false;
      const pending = attempt ?? { input: scoped, requestKey: crypto.randomUUID() };
      try {
        if (!attempt) writeBoardCreateDraft(draftKey, { draft, attempt: pending });
      } catch {
        onStageValidation?.("Не удалось сохранить данные для безопасного повтора. Проверьте настройки хранилища браузера.");
        return false;
      }
      const updateAttempt = (value?: BoardCreateAttempt) => {
        setCreateOpening((current) => current?.draftKey === draftKey ? { ...current, attempt: value } : current);
      };
      updateAttempt(pending);
      let rejected = false;
      created = await createDeal(
        pending.input, onStageValidation, { ...boardScope, request_key: pending.requestKey },
        (status, code) => { rejected = !attempt || status === 422 || code === "board_deal_number_taken"; },
      );
      // After an uncertain response, a later access error cannot establish whether the first request committed.
      if (!created && rejected && captureAuthGeneration() === createOpening.authGeneration) {
        try {
          writeBoardCreateDraft(draftKey, { draft });
          updateAttempt();
        } catch {
          // Keep the safe retry available if the attempt could not be cleared.
        }
      }
    } else {
      if (organizationColumns) return false;
      created = onStageValidation ? await createDeal(scoped, onStageValidation) : await createDeal(scoped);
    }
    if (!created) return false;
    if (captureAuthGeneration() !== createOpening.authGeneration) {
      setCreateOpening((current) => current?.draftKey === draftKey ? null : current);
      return true;
    }
    if (boardScope || createOpening.sectionStages) {
      // Scoped and combined boards keep their own SSR state; refresh them after a confirmed create.
      router.refresh();
    } else {
      setStages((prev) =>
        recomputeStages(prev.map((s) => (s.id === input.stage ? { ...s, deals: [...s.deals, created] } : s))),
      );
    }
    if (draftKey) {
      createDrafts.current.delete(draftKey);
      try { sessionStorage.removeItem(draftKey); } catch { /* A retained attempt remains idempotent. */ }
    }
    setCreateOpening(null);
    return true;
  }

  // KPI-загрузчик: с owner_id (если задан) «План» денег-метрик приходит из согласованного
  // PlanTarget продавца (getKpisForOwner), иначе — обычный getKpis (доска без владельца).
  const reloadKpis = (p: string) => (ownerId != null ? getKpisForOwner(p, ownerId) : getKpis(p));

  async function handleLog(kpiKey: string) {
    if (!(await logActivity(kpiKey))) return;
    const fresh = await reloadKpis(period);
    if (fresh.length) setKpis(fresh);
  }

  async function handlePeriod(p: string) {
    setPeriod(p);
    const fresh = await reloadKpis(p);
    if (fresh.length) setKpis(fresh);
  }

  // Владелец задан → перечитать KPI с owner_id один раз (SSR-initialKpis его не знает),
  // чтобы «План» денег-метрик сразу показал согласованный PlanTarget. Смену периода
  // обрабатывает handlePeriod — здесь только начальная подмена под владельца.
  useEffect(() => {
    if (ownerId == null) return;
    let alive = true;
    void getKpisForOwner(period, ownerId).then((fresh) => {
      if (alive && fresh.length) setKpis(fresh);
    });
    return () => {
      alive = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ownerId]);

  function openModal(stageId: string, section?: { code: string; stages: Stage[]; demo?: boolean }) {
    if (section ? section.demo : boardDemo) {
      setBoardMsg("Воронка временно недоступна. Обновите доску перед созданием сделки.");
      return;
    }
    if (organizationColumns && !directBoardCreationScope) {
      setBoardMsg("Создание сделки из доски юрлица недоступно для вашего доступа.");
      return;
    }
    const authGeneration = captureAuthGeneration();
    const selectedFunnel = section?.code ?? funnel;
    const boardScope = directBoardCreationScope;
    const draftKey = authGeneration ? boardCreateDraftKey(authGeneration, selectedFunnel, stageId, boardScope) : null;
    let record;
    try {
      if (draftKey) record = readBoardCreateDraft(draftKey);
    } catch (error) {
      if (boardScope) {
        setBoardMsg(error instanceof Error ? error.message : "Не удалось открыть сохранённую форму.");
        return;
      }
    }
    setCreateOpening({
      stageId, funnel: selectedFunnel, draftKey, sectionStages: section?.stages, boardScope, authGeneration,
      draft: record?.draft ?? (draftKey ? createDrafts.current.get(draftKey) : undefined), attempt: record?.attempt,
    });
  }

  // Поиск (номер/контрагент/описание) + приоритет + «только висяки» (SALES-43) +
  // «действие сегодня/завтра». Общая функция — те же фильтры действуют и на секции
  // «Все вместе» (иначе тулбар в комбинированном виде был бы декорацией).
  // useMemo обязателен: FunnelSection ресетит свой локальный drag&drop-стейт по ссылке
  // initialStages — без мемоизации любой ре-рендер (клик по карточке, открытие звонка)
  // пересоздавал бы filteredCombined и «отбрасывал» перетащенную карточку в старую колонку.
  const q = query.trim().toLowerCase();
  const { filteredStages, filteredCombined } = useMemo(() => {
    const applyDealFilters = (s: Stage): Stage => {
      let deals = s.deals;
      if (q) {
        deals = deals.filter((d) =>
          `${d.number} ${d.company} ${d.description ?? ""}`.toLowerCase().includes(q),
        );
      }
      if (priority) deals = deals.filter((d) => d.priority === priority);
      if (ownerFilter) deals = deals.filter((d) => d.owner === ownerFilter);
      // «Внимание» (FiltersMenu): просроченный шаг / нет шага — только по открытым стадиям
      // (та же логика, что у чипов actBucket/«нет шага» на карточке).
      if (attn === "overdue") {
        deals = deals.filter(
          (d) => !isClosedStageId(s.id) && now != null && dateBucketId(d, now) === "overdue",
        );
      } else if (attn === "no_step") {
        deals = deals.filter((d) => !isClosedStageId(s.id) && !d.nextStep && !d.todo);
      } else if (attn === "revive") {
        // «Реанимировать»: условные отказы старше порога без касания (reviveDays, board.ts).
        deals = deals.filter((d) => now != null && reviveDays(d, s.id, now) != null);
      }
      if (stuckOnly) deals = deals.filter((d) => now != null && isStuck(d, s.id, now));
      if (actFilter) deals = deals.filter((d) => now != null && dateBucketId(d, now) === actFilter);
      return { ...s, deals, count: deals.length, sum: deals.reduce((a, d) => a + d.amount, 0) };
    };
    return {
      filteredStages: stages.map(applyDealFilters),
      filteredCombined: combinedStages?.map((sec) => ({
        ...sec,
        stages: sec.stages.map(applyDealFilters),
      })),
    };
  }, [stages, combinedStages, q, priority, ownerFilter, attn, stuckOnly, now, actFilter]);

  // Слайс 5 (A): очередь «Фокус дня» — строится от ТЕКУЩЕЙ отфильтрованной основной доски
  // (filteredStages), поэтому «Чья доска» (слайс 3) и остальные фильтры автоматически дают
  // «мой фокус» без отдельной логики. ponytail: в «Все вместе» секции («Все вместе»,
  // filteredCombined) держат свой стейт ВНУТРИ FunnelSection (не поднят наверх, см.
  // FunnelSection.stages) — точная объединённая очередь потребовала бы либо поднять их
  // стейт сюда, либо звать focusQueue на секцию и мержить бакет-в-бакет (порядок важнее
  // конкатенации). Пока в «Все вместе» фокус показывает только `filteredStages` (первая
  // секция) — тот же охват, что уже использует PipelineRow выше. Апгрейд — при переносе
  // per-section стейта наверх.
  const focusResult = useMemo(() => focusQueue(filteredStages, now), [filteredStages, now]);

  // Цикл 12: очередь «Счета под риском» — тот же паттерн, что focusResult выше: строится
  // из invoiceDocs (батч по RISK_STAGE_IDS, см. эффект выше) поверх ТЕКУЩЕЙ отфильтрованной
  // доски (filteredStages), поэтому «Чья доска»/фильтры автоматически сужают и эту очередь.
  // Тот же ponytail, что у focusQueue: секции «Все вместе» здесь не участвуют.
  const invoiceRiskResult = useMemo(() => {
    if (now == null || invoiceDocs.size === 0) return { items: [], total: 0 };
    const dealById = new Map<string, Deal>();
    for (const s of filteredStages) for (const d of s.deals) dealById.set(d.id, d);
    const entries: InvoiceRiskEntry[] = [];
    for (const [dealId, doc] of invoiceDocs) {
      const deal = dealById.get(dealId);
      if (deal) entries.push({ deal, doc });
    }
    return invoicesAtRisk(entries, now);
  }, [invoiceDocs, filteredStages, now]);

  // Цикл 13: очередь «Дожать до плана» — тот же паттерн, что focusResult/invoiceRiskResult
  // выше: строится из ТЕКУЩЕЙ отфильтрованной доски (filteredStages), поэтому «Чья доска»/
  // фильтры автоматически сужают и эту очередь. Тот же ponytail «Все вместе» вне охвата.
  const closeabilityResult = useMemo(
    () => closeabilityQueue(filteredStages, now),
    [filteredStages, now],
  );

  // Гэп до плана (слайс 3, D → поднято на уровень компонента в цикле 13): план выручки
  // минус факт; ≈сделок — по среднему чеку (факт avg_deal → плановый avg_deal → средний чек
  // won-сделок доски). Раньше жил ТОЛЬКО внутри IIFE скорборда — теперь единственный источник
  // здесь, скорборд (ниже) и кнопка/шапка «Дожать до плана» читают ОДНО и то же значение
  // (без дублирования формулы). Нет плана/чека → honest-empty (null).
  const planGap = useMemo(() => {
    const ship = kpis.find((k) => k.id === "ship_plan");
    if (!ship || ship.target <= 0 || ship.target <= ship.value) return null;
    const gap = ship.target - ship.value;
    const avgKpi = kpis.find((k) => k.id === "avg_deal");
    const wonDeals = stages.find((s) => s.id === "won")?.deals ?? [];
    const wonAvg = wonDeals.length
      ? wonDeals.reduce((a, d) => a + d.amount, 0) / wonDeals.length
      : 0;
    const avg =
      avgKpi && avgKpi.value > 0 ? avgKpi.value : avgKpi && avgKpi.target > 0 ? avgKpi.target : wonAvg;
    if (avg <= 0) return null;
    return { gap, deals: Math.ceil(gap / avg), avg: Math.round(avg) };
  }, [kpis, stages]);

  // Цикл 13 (решение оператора): единая кнопка-триггер кокпита вместо трёх прежних —
  // видна, только если хоть в одной из трёх очередей есть что показать («не шуметь»,
  // тот же принцип, что раньше был у «Счета под риском»/«Дожать до плана»).
  const cockpitAnyTotal =
    focusResult.total > 0 || invoiceRiskResult.total > 0 || closeabilityResult.total > 0;
  const invoiceHasCrit = invoiceRiskResult.items.some((i) => i.severity === "crit");
  // Акцент кнопки — если ЛЮБАЯ из трёх очередей горит (invoice crit ИЛИ реальный гэп
  // до плана ИЛИ фокус-crit), а не только та, что определяет дефолтную вкладку.
  const cockpitAnyCrit =
    invoiceHasCrit ||
    (Boolean(planGap) && closeabilityResult.total > 0) ||
    focusResult.crit;
  // Дефолтная вкладка при открытии — самая срочная НЕПУСТАЯ очередь: счёт-crit важнее
  // гэпа до плана важнее фокуса (деньги, которые прямо сейчас утекают, — первым делом);
  // если crit нигде нет — первая непустая по тому же приоритету.
  function pickCockpitTab(): CockpitTab {
    if (invoiceRiskResult.total > 0 && invoiceHasCrit) return "invoices";
    if (closeabilityResult.total > 0 && planGap) return "close";
    if (focusResult.total > 0) return "now";
    if (invoiceRiskResult.total > 0) return "invoices";
    if (closeabilityResult.total > 0) return "close";
    return "now";
  }
  // Бейдж на кнопке = счётчик той же самой «самой срочной непустой» очереди, что откроется по клику.
  const cockpitBadgeCount =
    {
      now: focusResult.total,
      invoices: invoiceRiskResult.total,
      close: closeabilityResult.total,
    }[pickCockpitTab()] ?? 0;

  const reasonByCode = new Map(lossReasons.map((r) => [r.code, r.title]));

  /** «Просрочено»/«Сегодня»/«Завтра» для чипа срочности карточки: только по открытым
   *  сделкам — у выигранных/проигранных «дедлайн следующего шага» смысла не имеет. */
  function actBucketFor(deal: Deal, closed: boolean): "overdue" | "today" | "tomorrow" | null {
    if (closed || now == null) return null;
    const b = dateBucketId(deal, now);
    return b === "overdue" || b === "today" || b === "tomorrow" ? b : null;
  }

  /** Оптимистичный патч полей сделки из меню карточки (⋯) + fire-and-forget PATCH бэку.
   *  Имена полей совпадают с DealUpdate бэка (owner/priority/starred) — шлём как есть. */
  function patchDealFields(dealId: string, fields: DealCardPatch) {
    setStages((prev) => patchStages(prev, dealId, fields));
    void updateDeal(dealId, fields);
  }

  /** Слайс 4 («след. шаг в 2 клика»): назначить/очистить следующий шаг — из композера
   *  карточки (ручной выбор) или авто-назначения при смене стадии (handleDragEnd/drawer).
   *  Гашение legacy todo/actionDate/actionTime — в nextStepFields (board.ts).
   *  Оптимистично, fire-and-forget PATCH. */
  function handleNextStep(dealId: string, patch: NextStepPatch) {
    nextStepEdits.current.set(dealId, Symbol());
    setStages((prev) => patchStages(prev, dealId, nextStepFields(patch)));
    void updateDeal(dealId, { next_step: patch.text, next_step_at: patch.atISO });
  }

  /** Общая часть бейджей карточки — всё, что считается одинаково на основной доске и в
   *  секциях «Все вместе». Различия вызывающие дописывают оверрайдами поверх спреда
   *  (см. cardExtras/combinedCardExtras ниже), поэтому формулы живут здесь в одном месте.
   *  `stageList` — стадии ТОГО списка, в котором рисуется карточка (вся доска vs одна секция):
   *  его первая стадия = стадия новой заявки (тот же критерий «первая стадия списка», что и
   *  focusQueue в board.ts — согласовано намеренно). */
  function baseExtras(deal: Deal, stageId: string, stageList: Stage[]): Omit<CardExtras, "wonResult"> {
    const code = deal.lostReasonCode;
    const closed = isClosedStageId(stageId);
    const hasNoStep = !closed && !deal.nextStep && !deal.todo;
    const isFirstStage = stageList[0]?.id === stageId;
    // Цикл 11: сырые unread/missed из батч-фетча (см. эффект выше) — резолвит DealCard.
    const inbound = inboundSignals.get(deal.id);
    return {
      actBucket: actBucketFor(deal, closed),
      noStep: hasNoStep,
      noTouchDays:
        hasNoStep && isFirstStage && now != null ? (daysInStage(deal.stageChangedAt, now) ?? 0) : null,
      reviveDays: now != null ? reviveDays(deal, stageId, now) : null,
      days: now != null ? daysInStage(deal.stageChangedAt, now) : null,
      // FIX-2: isStuck (board.ts) сам гейтит закрытые стадии (won/lost/cond_lost) — единый
      // хелпер для карточки, списка, счётчика колонки, фильтра «Висяки» и PipelineRow.
      stuck: now != null && isStuck(deal, stageId, now),
      probability: probabilityFor(deal, stageId),
      weighted: weightedAmount(deal, stageId),
      lostReasonTitle: code ? (reasonByCode.get(code) ?? code) : undefined,
      onCall: () => setCallDeal(deal),
      canAssignOwner,
      stageId,
      unread: inbound?.unread,
      missed: inbound?.missed,
      waitAgeMs: waitAgeMsFor(inbound?.waitingSince, now),
      approval: approvalBadge(approvals.get(deal.id)),
    };
  }

  /** Вычислить бейджи/плашки Сделки 2.0 для карточки по её стадии и текущему времени. */
  function cardExtras(deal: Deal, stageId: string): CardExtras {
    // Слайс 6 (C): статус счёта — из батч-фетча invoiceDocs (только колонка «Счёт», см. эффект выше).
    const invDoc = invoiceDocs.get(deal.id);
    const invBadge = invDoc && now != null
      ? invoiceBadge({ status: invDoc.status, validUntil: invDoc.validUntil }, now)
      : null;
    return {
      ...baseExtras(deal, stageId, filteredStages),
      wonResult: stageId === "won",
      onLose: stageId === "won" || stageId === "lost" ? undefined : () => openLose(deal.id),
      onUpdate: (fields) => patchDealFields(deal.id, fields),
      onNextStep: (patch) => handleNextStep(deal.id, patch),
      invoiceBadge: invBadge,
    };
  }
  // «Все вместе» + «По датам»/«Список» (см. рендер ниже) сплющивают ВСЕ секции воронок —
  // не только текущую `stages` (первая секция из SSR) — иначе список/бакеты дат теряли бы
  // сделки остальных воронок. Id стадий канонические и общие для всех воронок (sales-stages.ts),
  // поэтому probabilityFor/weightedAmount/STAGE_BY_ID работают одинаково в обоих случаях.
  const flatDeals = filteredCombined
    ? filteredCombined.flatMap((sec) =>
        sec.stages.flatMap((s) =>
          s.deals.map((d) => ({ deal: d, stageTitle: `${sec.title} · ${s.title}`, stageId: s.id })),
        ),
      )
    : filteredStages.flatMap((s) => s.deals.map((d) => ({ deal: d, stageTitle: s.title, stageId: s.id })));

  // Цикл 10: активен ли хоть один фильтр (поиск/приоритет/ответственный/внимание/висяки/
  // действие сегодня-завтра). Нужен, чтобы честно объяснить пустую доску: «ничего не попало
  // под фильтры» (с кнопкой сброса) vs «сделок пока нет» — без этого продавец не понимает,
  // баг это или так и задумано (мандат «удобно в использовании»).
  const hasActiveFilter = Boolean(query || priority || ownerFilter || attn || stuckOnly || actFilter);
  const clearFilters = () => {
    setQuery("");
    setStuckOnly(false);
    setActFilter(null);
    // сбрасываем URL-фильтры (priority/owner/attn из FiltersMenu), но СОХРАНЯЕМ выбранную
    // воронку (?funnel=): сброс фильтров не должен выкидывать из «Все вместе» на дефолт.
    const funnel = searchParams.get("funnel");
    router.push(funnel ? `${pathname}?funnel=${encodeURIComponent(funnel)}` : pathname);
  };

  /** Секции используют общий подтверждаемый workflow отказа. */
  function combinedCardExtras(deal: Deal, stageId: string, sectionStages: Stage[]): CardExtras {
    // Слайс 5 (C): «первая стадия» и все прочие формулы — по стадиям ЭТОЙ секции, не всей доски.
    const wonId = sectionStages.find((s) => s.id.endsWith("won"))?.id;
    return {
      ...baseExtras(deal, stageId, sectionStages),
      wonResult: stageId === wonId,
      onLose: () => openLose(deal.id),
      // onUpdate/onNextStep добавляет FunnelSection (доска секции — её локальный стейт).
    };
  }

  return (
    <>
      {clientReady && <span data-testid="deals-client-ready" className="sr-only" />}
      <main className="min-w-0 flex-1 overflow-auto p-3 sm:p-6">
        {authError && (
          <div
            role="alert"
            className="mb-3 flex items-center gap-2 rounded-lg border border-red-300/60 bg-red-50 px-3 py-2 text-[12.5px] font-semibold text-red-800 dark:bg-red-500/10 dark:text-red-200"
          >
            Нет доступа к доске сделок. Проверьте вход в систему или обратитесь к администратору.
          </div>
        )}
        {organizationColumnsUnavailable && (
          <p role="alert" className="mb-3 rounded-lg border border-line bg-sunken px-3 py-2 text-sm text-muted">
            Не удалось загрузить данные доски юрлица.
          </p>
        )}
        {kpiAccessDenied && !authError && (
          <p role="status" className="mb-3 rounded-lg border border-line bg-sunken px-3 py-2 text-sm text-muted">
            Общие показатели отдела недоступны для вашего доступа. Ниже показаны доступные вам сделки.
          </p>
        )}
        {demoData && (
          <div
            role="status"
            className="mb-3 flex items-center gap-2 rounded-lg border border-amber-300/60 bg-amber-50 px-3 py-2 text-[12.5px] font-semibold text-amber-900 dark:bg-amber-500/10 dark:text-amber-200"
          >
            ⚠️ Демо-данные: backend недоступен, показана демонстрационная доска — изменения не сохранятся.
          </div>
        )}
        {/* ФИКС (адверсарная верификация цикла 16): winDeal вернул false (не 409 — тот
            идемпотентен) — оптимистичный перенос в won откачен, сообщаем об этом здесь вместо
            тихого расхождения фронта с бэком. */}
        {boardMsg && (
          <div
            role="status"
            className="mb-3 flex items-center gap-2 rounded-lg border border-red-300/60 bg-red-50 px-3 py-2 text-[12.5px] font-semibold text-red-800 dark:bg-red-500/10 dark:text-red-200"
          >
            ⚠️ {boardMsg}
            <button
              type="button"
              onClick={() => setBoardMsg(null)}
              className="ml-auto text-red-700/70 hover:text-red-900 dark:text-red-300/70 dark:hover:text-red-100"
              aria-label="Скрыть сообщение"
            >
              ✕
            </button>
          </div>
        )}
        {/* Тулбар (поиск/переключатель ЮЛ/«Стадии»/«План»/«Фильтры») переехал в шапку
            страницы и в строки скорборда/воронок (решение оператора) — тут пусто. */}

        <PlanBanner now={now} />

        {/* План / Факт по периодам: первичный ряд = 8 метрик макета (П1), бейдж темпа +
            подзаголовок + pulse (П2), остальные метрики — под стрелкой «Ещё N». Не sticky
            (решение оператора): скорборд прокручивается вместе с доской, не «ездит». */}
        {(() => {
          const elapsed = now != null ? periodElapsed(now, period) : null;
          const kpiByKey = new Map(kpis.map((k) => [k.id, k]));
          const secondary = kpis.filter((k) => !PRIMARY_CELLS.some((c) => c.key === k.id));
          // Скрыто в свёрнутом виде: хвост первичных (после первой строки) + все вторичные.
          const hiddenKpis = PRIMARY_CELLS.length - KPI_COLLAPSED_COUNT + secondary.length;
          // Бейдж темпа (П2): выполнение headline-метрики против прошедшего времени периода.
          const ship = kpiByKey.get("ship_plan");
          const elapsedPct = elapsed != null ? Math.round(elapsed * 100) : null;
          let pace: { cls: string; text: string } | null = null;
          if (ship && ship.target > 0 && elapsedPct != null && elapsed! >= 0.05) {
            const diff = ship.percent - elapsedPct;
            pace =
              diff >= 5
                ? { cls: "bg-emerald-50 text-emerald-700 dark:bg-emerald-500/15 dark:text-emerald-300", text: `🟢 Опережаем график на ${diff} п.п.` }
                : diff <= -5
                  ? { cls: "bg-red-50 text-red-700 dark:bg-red-500/15 dark:text-red-300", text: `🔴 Отстаём на ${-diff} п.п.` }
                  : { cls: "bg-amber-50 text-amber-700 dark:bg-amber-500/15 dark:text-amber-300", text: "🟡 Идём в графике" };
          }
          // Chip прогноза закрытия (П3) — run-rate по headline.
          let chip: string | null = null;
          if (ship && ship.target > 0 && elapsed != null && elapsed >= 0.1) {
            const projPct = Math.round((ship.value / elapsed / ship.target) * 100);
            chip = `Закроем ${PERIOD_ACC[period] ?? period} на ~${projPct}% плана`;
          }
          // Гэп до плана (слайс 3, D) — вынесен в useMemo `planGap` на уровень компонента
          // (цикл 13): и скорборд ниже, и кнопка/шапка «Дожать до плана» читают ОДНО и то же
          // значение, без дублирования формулы.
          const sub = periodSubLabel(period, now);
          return (
            <>
              <section className="mt-5">
                <div className="mb-3 flex flex-wrap items-center justify-between gap-2 pt-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span
                      className="h-2 w-2 rounded-full bg-emerald-500 shadow-[0_0_0_4px_rgba(34,197,94,.15)]"
                      aria-hidden
                    />
                    <h2 className="font-semibold text-ink">План / Факт</h2>
                    {/* «План» (планирование продавца/РОП) — в одну линию правее заголовка
                        (решение оператора; раньше жил в верхнем тулбаре). */}
                    <Link
                      href="/crm/deals/planning"
                      className="inline-flex items-center gap-2 rounded-lg border border-line bg-surface px-3.5 py-2 text-sm font-medium text-muted hover:bg-sunken hover:text-ink"
                    >
                      План
                    </Link>
                    {sub && (
                      <span className="text-[12px] text-muted">
                        — {sub}
                        {planApproved && " · план продаж согласован РОПом"}
                      </span>
                    )}
                    {pace && (
                      <span
                        className={clsx(
                          "inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-[12px] font-semibold",
                          pace.cls,
                        )}
                      >
                        {pace.text}
                        {elapsedPct != null && (
                          <span className="font-normal opacity-75">· прошло {elapsedPct}% периода</span>
                        )}
                      </span>
                    )}
                  </div>
                  <div className="flex flex-wrap items-center justify-end gap-2">
                    {hiddenKpis > 0 && (
                      <button
                        onClick={toggleMoreKpis}
                        className="rounded-lg border border-line bg-surface px-2.5 py-1 text-xs font-medium text-muted hover:text-ink"
                      >
                        {moreKpis ? "Свернуть ▴" : `Ещё ${hiddenKpis} показателей ▾`}
                      </button>
                    )}
                    {/* Период — выпадающий список (решение оператора: раньше группа кнопок). */}
                    <select
                      aria-label="Период"
                      value={PERIODS.some((p) => p.key === period) ? period : ""}
                      onChange={(e) => handlePeriod(e.target.value)}
                      className="rounded-lg border border-line bg-surface px-2 py-1 text-xs font-medium text-ink outline-none"
                    >
                      {PERIODS.map((p) => (
                        <option key={p.key} value={p.key}>
                          {p.label}
                        </option>
                      ))}
                    </select>
                    {/* Произвольный месяц+год (period=YYYY-MM — GET /sales/kpis его понимает). */}
                    <input
                      type="month"
                      value={MONTH_PERIOD_RE.test(period) ? period : ""}
                      onChange={(e) => e.target.value && handlePeriod(e.target.value)}
                      title="Показатели за выбранный месяц"
                      aria-label="Выбрать месяц и год"
                      className={clsx(
                        "rounded-lg border px-2 py-1 text-xs font-medium outline-none",
                        MONTH_PERIOD_RE.test(period)
                          ? "border-accent bg-accent-soft text-accent-ink"
                          : "border-line bg-surface text-muted",
                      )}
                    />
                    {/* «Только висяки» + «Аналитика» перенесены из тулбара на строку заголовка
                        скорборда — левее CTA «Создать сделку», в одну линию (решение оператора). */}
                    <button
                      onClick={() => setStuckOnly((v) => !v)}
                      className={clsx(
                        "inline-flex items-center gap-2 rounded-lg border bg-surface px-3.5 py-2 text-sm font-medium hover:bg-sunken",
                        stuckOnly ? "border-amber-400 text-amber-700 dark:text-amber-300" : "border-line text-muted",
                      )}
                    >
                      <Clock size={16} /> Висяки
                    </button>
                    <Link
                      href="/crm/deals/analytics"
                      className="inline-flex items-center gap-2 rounded-lg border border-line bg-surface px-3.5 py-2 text-sm font-medium text-muted hover:bg-sunken hover:text-ink"
                    >
                      Аналитика
                    </Link>
                    {/* Первичный CTA доски перенесён из тулбара на строку заголовка скорборда
                        (решение оператора «в одну строку» — эффективнее по вертикали). */}
                    {!boardDemo && (!organizationColumns || directBoardCreationScope) && <button
                      onClick={() => {
                        const first = combinedStages?.[0];
                        openModal(stages[0]?.id ?? "new", first);
                      }}
                      className="inline-flex items-center gap-2 rounded-lg bg-accent px-4 py-2 text-sm font-medium text-white shadow-sm hover:bg-accent-ink"
                    >
                      <Plus size={16} /> Создать сделку
                    </button>}
                  </div>
                </div>
                <div className="overflow-hidden rounded-2xl bg-line shadow-card">
                  {/* overflow-x-auto — страховка на узких/зумленных экранах: если даже две
                      колонки не влезают, появляется горизонтальный скролл, ничего не теряется. */}
                  <div className="overflow-x-auto thin-scroll">
                    {/* Одна сплошная сетка (решение оператора): свёрнуто — ровно одна строка
                        (KPI_COLLAPSED_COUNT=6 первых метрик), развёрнуто — ВСЕ метрики подряд в
                        той же сетке, без пустых дыр между первичными и вторичными. Лесенка ширин
                        2→3→6; ячейка min-w-0 — суммы переносятся, не обрезаются. */}
                    <div className="grid grid-cols-2 gap-px md:grid-cols-3 xl:grid-cols-6">
                      {(moreKpis ? PRIMARY_CELLS : PRIMARY_CELLS.slice(0, KPI_COLLAPSED_COUNT)).map(
                        (cell) => {
                          const kpi = kpiByKey.get(cell.key);
                          if (!kpi) return <PlanFactPlaceholder key={cell.key} label={cell.label} />;
                          const coldCalls =
                            cell.key === "calls_all" ? kpiByKey.get("calls_cold") : undefined;
                          return (
                            <PlanFactCell
                              key={cell.key}
                              kpi={kpi}
                              fmt={fmt}
                              elapsed={elapsed}
                              onLog={() => handleLog(kpi.id)}
                              label={cell.label}
                              headline={cell.headline}
                              subnote={coldCalls ? `из них ${coldCalls.value} хол.` : undefined}
                            />
                          );
                        },
                      )}
                      {moreKpis &&
                        secondary.map((kpi) => (
                          <PlanFactCell
                            key={kpi.id}
                            kpi={kpi}
                            fmt={fmt}
                            elapsed={elapsed}
                            onLog={() => handleLog(kpi.id)}
                          />
                        ))}
                    </div>
                  </div>
                </div>
              </section>

              {authError ? (
                <p role="status" className="mt-4 rounded-xl bg-surface px-4 py-3 text-[13px] text-muted shadow-card">
                  Итоги по сделкам недоступны: нет доступа к доске.
                </p>
              ) : (
                <PipelineRow
                  stages={stages}
                  now={now}
                  fmt={fmt}
                  chip={chip}
                  planGap={planGap}
                  marginForecast={marginForecast}
                />
              )}
            </>
          );
        })()}

        {/* Ряд над канбаном (мокап): слева — поиск + воронки + быстрые фильтры дат «в одну
            линию по стадиям»; справа — группировка/вид. Поиск/воронки/чипы жили в верхнем
            тулбаре, но по решению оператора вынесены сюда, вплотную к колонкам. */}
        <div className="mt-5 flex flex-wrap items-center gap-2">
          <div className="flex min-w-0 max-w-full flex-wrap items-center gap-2">
            {/* Поиск сделок — левее «Все вместе», в одну строку (решение оператора). */}
            <div className="relative w-64 max-w-full shrink-0">
              <Search size={16} className="absolute left-3 top-1/2 -translate-y-1/2 text-faint" />
              <input
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="Поиск сделок..."
                className="w-full rounded-lg border border-line bg-surface py-2 pl-9 pr-3 text-sm text-ink outline-none placeholder:text-faint focus:border-accent"
              />
            </div>
            {funnelTabs}
            {/* Фильтр по ответственному — единственная ручка ?owner= в секции «Ответственный»
                меню «Фильтры» (шапка страницы). Дублирующий сегмент-переключатель «Чья доска»
                убран по решению оператора: фильтр остаётся в «Фильтрах». */}
            {/* Цикл 13 (решение оператора): единая точка входа в кокпит «Что делать» вместо
                трёх прежних отдельных кнопок («Фокус дня»/«Счета под риском»/«Дожать до
                плана») — один оверлей ActionCockpit с 3 вкладками (см. рендер ниже). Скрыта
                при пустой очереди по ВСЕМ трём («не шуметь», как раньше у двух из трёх кнопок).
                Бейдж/акцент — той же самой «самой срочной непустой» очереди, что откроется
                по клику (pickCockpitTab выше). */}
            {cockpitAnyTotal && (
              <button
                type="button"
                onClick={() => {
                  // FIX-R2 (ревью 62c1a7d): клик по кокпиту в окне отложенного клика по
                  // карточке (230мс до onPreview) не должен открыть ОБА оверлея разом —
                  // симметрично onSelectDeal кокпита (тот уже гасит cockpitOpen при выборе).
                  setPreviewDeal(null);
                  setCockpitTab(pickCockpitTab());
                  setCockpitOpen(true);
                }}
                title="Что делать — фокус дня, счета под риском, дожать до плана"
                className={clsx(
                  "inline-flex items-center gap-1.5 rounded-lg border bg-surface px-3.5 py-2 text-sm font-medium hover:bg-sunken",
                  cockpitOpen ? "border-accent text-accent-ink" : "border-line text-muted",
                )}
              >
                ▶ Что делать
                <span
                  className={clsx(
                    "rounded-full px-1.5 py-0.5 text-[11px] font-bold",
                    cockpitAnyCrit ? "bg-red-600 text-white" : "bg-accent-soft text-accent-ink",
                  )}
                >
                  {cockpitBadgeCount}
                </span>
              </button>
            )}
            {/* Быстрый фильтр «действие сегодня/завтра» (мокап actSeg); повторный клик — снять */}
            {(["today", "tomorrow"] as const).map((k) => (
              <button
                key={k}
                onClick={() => setActFilter((v) => (v === k ? null : k))}
                title="Показать сделки, по которым действие сегодня/завтра"
                className={clsx(
                  "inline-flex items-center gap-2 rounded-lg border bg-surface px-3.5 py-2 text-sm font-medium hover:bg-sunken",
                  actFilter === k
                    ? k === "today"
                      ? "border-red-400 text-red-700 dark:text-red-300"
                      : "border-orange-400 text-orange-700 dark:text-orange-300"
                    : "border-line text-muted",
                )}
              >
                {k === "today" ? "🔴 На сегодня" : "🟠 На завтра"}
              </button>
            ))}
          </div>
          {/* Группировка/вид — видны и в «Все вместе» (эталон sales-board-mockup.html держит
              их всегда): «По датам»/«Список» там выходят из стопки секций в плоский список
              (см. ветки рендера ниже), «По стадиям»+«Канбан» — обратно в стопку воронок. */}
          <div className="ml-auto flex items-center gap-2">
              {/* П4: группировка канбана — по стадиям / по датам следующего действия. */}
              {view === "board" && (
                <div className="flex items-center gap-0.5 rounded-lg border border-line bg-surface p-0.5">
                <button
                  onClick={() => setGroupBy("stage")}
                  title="По стадиям"
                  aria-label="По стадиям"
                  className={clsx(
                    "rounded-md p-1.5",
                    groupBy === "stage" ? "bg-accent-soft text-accent-ink" : "text-faint hover:text-muted",
                  )}
                >
                  <LayoutList size={14} />
                </button>
                <button
                  onClick={() => setGroupBy("dates")}
                  title="По датам действий"
                  aria-label="По датам действий"
                  className={clsx(
                    "rounded-md p-1.5",
                    groupBy === "dates" ? "bg-accent-soft text-accent-ink" : "text-faint hover:text-muted",
                  )}
                >
                  <Calendar size={14} />
                </button>
              </div>
            )}
            <div className="flex items-center gap-0.5 rounded-lg border border-line bg-surface p-0.5">
              <button
                onClick={() => setView("board")}
                title="Канбан"
                className={clsx(
                  "rounded-md p-1.5",
                  view === "board" ? "bg-accent-soft text-accent-ink" : "text-faint hover:text-muted",
                )}
              >
                <LayoutGrid size={16} />
              </button>
              <button
                onClick={() => setView("list")}
                title="Список"
                className={clsx(
                  "rounded-md p-1.5",
                  view === "list" ? "bg-accent-soft text-accent-ink" : "text-faint hover:text-muted",
                )}
              >
                <List size={16} />
              </button>
            </div>
          </div>
        </div>

        {/* Цикл 10: честное пустое состояние доски. Список даёт свою строку «Сделок не найдено»
            (в теле таблицы), поэтому баннер — только для канбана/по-датам/«Все вместе». Когда
            активен фильтр — объясняем причину и даём сброс одним кликом; иначе — нейтральное
            «сделок пока нет» (не пугаем пустой доской новую воронку). */}
        {flatDeals.length === 0 && view !== "list" && (
          <div
            role="status"
            className="mt-3 rounded-xl border border-line bg-surface px-4 py-8 text-center text-sm text-muted"
          >
            {hasActiveFilter ? (
              <>
                Под текущие фильтры не попала ни одна сделка.{" "}
                <button
                  type="button"
                  onClick={clearFilters}
                  className="font-semibold text-accent-ink hover:text-accent"
                >
                  Сбросить фильтры
                </button>
              </>
            ) : (
              "Сделок пока нет — создайте первую кнопкой «Создать сделку»."
            )}
          </div>
        )}

        {view === "board" && groupBy === "dates" && now != null ? (
          /* П4: группировка по датам действий (next_step_at) — честные бакеты, без drag&drop
           * (перенос между бакетами = смена next_step_at, не текущее действие карточки).
           * Как в эталоне (sales-board-mockup.html): группировка выходит из стопки секций
           * «Все вместе» в один плоский срез — flatDeals уже учитывает combinedStages. */
          <div className="mt-3 flex gap-4 overflow-x-auto pb-2 thin-scroll">
            {groupByDateBucket(flatDeals.map((f) => f.deal), now).map((bucket) => (
              <DateColumn key={bucket.id} bucket={bucket} fmt={fmt}>
                {bucket.deals.map((deal) => {
                  const found = findDeal(deal.id);
                  const extras = cardExtras(deal, found?.stageId ?? "new");
                  // Сделка из секции «Все вместе» живёт не в `stages` — Lose-модалка (openLose)
                  // двигает только `stages`, локально не отразит перенос для combined-сделки.
                  if (found?.combined) extras.onLose = () => openLose(deal.id);
                  return (
                    <StaticDealCard
                      key={deal.id}
                      deal={deal}
                      extras={extras}
                      fmt={fmt}
                      onPreview={setPreviewDeal}
                      onOpen={(d) => openDeal(d.id)}
                    />
                  );
                })}
              </DateColumn>
            ))}
          </div>
        ) : view === "list" ? (
          /* Список — плоский срез (работает и для «Все вместе»: flatDeals уже включает
             combinedStages при необходимости, см. вычисление выше). */
          <div className="mt-3 overflow-hidden rounded-xl bg-surface shadow-card">
            <table className="w-full text-sm">
              <thead className="border-b border-line text-left text-xs text-muted">
                <tr>
                  <th className="px-4 py-2.5 font-medium">Номер</th>
                  <th className="px-4 py-2.5 font-medium">Контрагент</th>
                  <th className="px-4 py-2.5 font-medium">Описание</th>
                  <th className="px-4 py-2.5 font-medium">Стадия</th>
                  <th className="px-4 py-2.5 text-right font-medium">Вероятн.</th>
                  <th className="px-4 py-2.5 text-right font-medium">Сумма</th>
                  <th className="px-4 py-2.5 text-right font-medium">Взвешенно</th>
                </tr>
              </thead>
              <tbody>
                {flatDeals.length === 0 && (
                  <tr>
                    <td colSpan={7} className="px-4 py-6 text-center text-muted">
                      Сделок не найдено
                    </td>
                  </tr>
                )}
                {flatDeals.map(({ deal, stageTitle, stageId }) => {
                  // Вероятность/взвешенно — те же probabilityFor/weightedAmount и то же правило
                  // показа (prob > 0), что на карточке доски: won → ≈сумма, lost (0%) → «—».
                  // (isOpenStage — критерий для АГРЕГАТОВ: итог строки и колонки, не для per-deal.)
                  const prob = probabilityFor(deal, stageId);
                  const weighted = weightedAmount(deal, stageId);
                  // SALES-43/40: дни-в-стадии/висяк + причина отказа — те же значения, что cardExtras.
                  const days = now != null ? daysInStage(deal.stageChangedAt, now) : null;
                  const stuck = now != null && isStuck(deal, stageId, now);
                  const lostTitle = deal.lostReasonCode
                    ? (reasonByCode.get(deal.lostReasonCode) ?? deal.lostReasonCode)
                    : undefined;
                  return (
                  <tr key={deal.id} className="border-b border-line last:border-0 hover:bg-sunken">
                    <td className="px-4 py-2.5">
                      <Link
                        href={`/crm/deals/${deal.id}`}
                        onNavigate={(event) => {
                          event.preventDefault();
                          openDeal(deal.id);
                        }}
                        className="font-medium text-accent-ink"
                      >
                        {deal.number}
                      </Link>
                    </td>
                    <td className="px-4 py-2.5 text-ink">{deal.company}</td>
                    <td className="px-4 py-2.5 text-muted">{deal.description}</td>
                    <td className="px-4 py-2.5">
                      <span className="inline-flex items-center gap-1.5 text-muted">
                        <span
                          className="h-1.5 w-1.5 rounded-full"
                          style={{ background: STAGE_BY_ID[stageId]?.color ?? "#64748B" }}
                          aria-hidden
                        />
                        {stageTitle}
                        {days != null && (
                          <span className={stuck ? "font-semibold text-amber-600 dark:text-amber-400" : "text-faint"}>
                            · {days} дн{stuck ? " · висяк" : ""}
                          </span>
                        )}
                      </span>
                      {lostTitle && (
                        <div className="mt-0.5 text-[11px] text-red-700 dark:text-red-300">Причина: {lostTitle}</div>
                      )}
                    </td>
                    <td className="px-4 py-2.5 text-right tabular-nums text-muted">{prob}%</td>
                    <td className="px-4 py-2.5 text-right font-medium text-ink">
                      {fmt(deal.amount)}
                    </td>
                    <td className="px-4 py-2.5 text-right tabular-nums font-semibold text-accent-ink">
                      {prob > 0 ? `≈ ${fmt(weighted)}` : "—"}
                    </td>
                  </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        ) : filteredCombined ? (
          /* «Все вместе» (мокап COMBINED): доска каждой воронки — своя секция, drag&drop
           * работает внутри секции (см. FunnelSection). Не дублирует канбан-логику —
           * переиспользует Column/DraggableDeal. */
          <>
            {filteredCombined.map((section) => (
              <FunnelSection
                key={section.code}
                title={section.title}
                funnel={section.code}
                organizationColumns={organizationColumns}
                color={FUNNEL_SECTION_COLOR[section.code] ?? "var(--accent)"}
                initialStages={section.stages}
                fmt={fmt}
                now={now}
                cardExtras={combinedCardExtras}
                onPreview={setPreviewDeal}
                onOpen={(d) => openDeal(d.id)}
                onAddDeal={organizationColumns && !directBoardCreationScope ? undefined : (stageId, sectionStages) =>
                  openModal(stageId, { code: section.code, stages: sectionStages, demo: section.demo })}
                canEditStages={!organizationColumns}
                onError={setBoardMsg}
                onRequestLoss={openLose}
                beginStageChange={beginStageChange}
                transitions={transitions}
                nextStepEdits={nextStepEdits}
              />
            ))}
          </>
        ) : (
          /* Канбан с drag&drop */
          <DndContext id={dndId} sensors={sensors} onDragStart={handleDragStart} onDragEnd={handleDragEnd}>
            <div className="mt-3 flex gap-4 overflow-x-auto pb-2 thin-scroll">
              {filteredStages.map((stage) => (
                <Column
                  key={stage.id}
                  stage={stage}
                  fmt={fmt}
                  onStageSaved={!organizationColumns ? (patch) => setStages((previous) => previous.map((row) => row.id === stage.id ? { ...row, ...patch } : row)) : undefined}
                  stuckCount={
                    now == null ? 0 : stage.deals.filter((d) => isStuck(d, stage.id, now)).length
                  }
                  onAdd={organizationColumns && !directBoardCreationScope ? undefined : () => openModal(stage.id)}
                >
                  {/* B (слайс 3): порядок «деньги × срочность» — sortDealsForBoard (board.ts). */}
                  {sortDealsForBoard(stage.deals, stage.id, now).map((deal) => (
                    <DraggableDeal
                      key={deal.id}
                      deal={deal}
                      extras={cardExtras(deal, stage.id)}
                      fmt={fmt}
                      onPreview={setPreviewDeal}
                      onOpen={(d) => openDeal(d.id)}
                    />
                  ))}
                </Column>
              ))}
            </div>
            <DragOverlay>
              {activeDeal ? (
                <div className="w-[280px] rotate-2">
                  <DealCard deal={activeDeal} fmt={fmt} />
                </div>
              ) : null}
            </DragOverlay>
          </DndContext>
        )}

        {/* Итоги — по выбранной воронке; в «Все вместе» единой суммы по разнородным
            воронкам нет (won/lost — разные коды на секцию), поэтому блок скрыт. */}
        {!combinedStages && <div className="[overflow-wrap:anywhere] max-sm:[&_.grid]:grid-cols-1"><FunnelTotals data={computeFunnel(filteredStages)} fmt={fmt} /></div>}
      </main>

      {createOpening && (
        <CreateDealModal
          directBoardCreation={Boolean(createOpening.boardScope)}
          pendingAttempt={Boolean(createOpening.attempt)}
          stages={createOpening.sectionStages ?? stages}
          defaultStage={createOpening.stageId}
          initialDraft={createOpening.draft}
          isCurrent={() => captureAuthGeneration() === createOpening.authGeneration}
          onDraft={(draft) => {
            const { draftKey, authGeneration, attempt } = createOpening;
            if (!draftKey || attempt || captureAuthGeneration() !== authGeneration) return;
            createDrafts.current.set(draftKey, draft);
            try { writeBoardCreateDraft(draftKey, { draft }); } catch { /* Keep the local draft. */ }
          }}
          onClose={() => setCreateOpening(null)}
          onCreate={handleCreate}
          canAssignOwner={canAssignOwner}
        />
      )}

      {losing && (
        <LoseDealModal
          key={losing.dealId}
          dealId={losing.dealId}
          dealLabel={losing.label}
          reasons={lossReasons}
          onCancel={() => setLosing(null)}
          onPending={(requestId) => setBoardMsg(requestId ? `Запрос отказа сделки ${losing.dealId} ожидает завершения. Откройте «Отказ», чтобы продолжить.` : null)}
          onFinalized={(receipt, record) => {
            beginStageChange(String(receipt.snapshot.deal_id));
            setStages(prev => moveDealToStage(patchStages(prev, String(receipt.snapshot.deal_id), {
              lostReasonCode: record.command.reason_code, lostComment: record.command.comment ?? undefined, probability: 0,
            }), String(receipt.snapshot.deal_id), receipt.snapshot.to_stage));
            setCombinedStages(prev => prev?.map(section => ({ ...section,
              stages: moveDealToStage(patchStages(section.stages, String(receipt.snapshot.deal_id), {
                lostReasonCode: record.command.reason_code, lostComment: record.command.comment ?? undefined, probability: 0,
              }), String(receipt.snapshot.deal_id), receipt.snapshot.to_stage),
            })));
            setBoardMsg("Отказ сделки подтверждён сервером.");
            router.refresh();
          }}
        />
      )}

      {/* Цикл 13 (решение оператора): кокпит «Что делать» — единый оверлей с 3 вкладками
          (⚡ Сейчас / 🧾 Счета / 🏁 Дожать) вместо трёх прежних отдельных панелей
          (FocusPanel/InvoiceRiskPanel/CloseabilityPanel). Клик по элементу очереди на
          любой вкладке закрывает кокпит и открывает тот же drawer-preview, что и клик
          по карточке на доске. */}
      <ActionCockpit
        open={cockpitOpen}
        onClose={() => setCockpitOpen(false)}
        tab={cockpitTab}
        onTabChange={setCockpitTab}
        focusResult={focusResult}
        invoiceRiskResult={invoiceRiskResult}
        invoiceScanUncovered={invoiceScanUncovered}
        closeabilityResult={closeabilityResult}
        planGap={planGap}
        stageTitle={(stageId) => filteredStages.find((s) => s.id === stageId)?.title ?? stageId}
        fmt={fmt}
        onSelectDeal={(deal) => {
          setCockpitOpen(false);
          setPreviewDeal(deal);
        }}
      />

      {/* Drawer-preview сделки: открывается single-click по карточке на доске.
          Цель — работа из канбана без проваливания в полную карточку: stage-mover,
          inline next-step, быстрая задача, ChannelButtons, Win/Lose. */}
      <DealDrawerPreview
        deal={previewDeal}
        stages={stages}
        onClose={() => setPreviewDeal(null)}
        onOpenDeal={openDeal}
        onRepeatOrder={async (dealId, isCurrent) => {
          const targetDealId = await createRepeatOrder(dealId, isCurrent);
          if (!targetDealId || !isCurrent()) return;
          const href = rememberDealBoardSelection(searchParams, { dealId, query, view, groupBy, stuckOnly, actFilter }, targetDealId);
          router.push(href + "#deal-items");
        }}
        onMoveStage={async (dealId, stageId) => {
          if (transitions.current.has(dealId)) { setBoardMsg(TRANSITION_PENDING_MSG); return; }
          const isCurrent = beginStageChange(dealId);
          const found = findDeal(dealId);
          const nextStepEdit = nextStepEdits.current.get(dealId);
          const winning = stageId.endsWith("won");
          const shouldAutoFill = Boolean(found?.deal && shouldAutoAssignNextStep(found.deal, stageId));
          try {
          let needsLoss = false;
          const ok = await runTransition(transitions, dealId, async () => {
            needsLoss = await lossGate(dealId, stageId);
            if (!isCurrent() || needsLoss) return false;
            return saveBoardStage(dealId, found ?? undefined, stageId, {
              configured: organizationColumns || (found?.funnel ?? funnel) === "tenders", winning,
              allowAutomatic: shouldAutoFill, isCurrent, nextStepUnchanged: () => nextStepEdits.current.get(dealId) === nextStepEdit,
            });
          });
          if (!isCurrent()) return;
          if (needsLoss) { openLose(dealId); return; }
          if (!ok) {
            setBoardMsg(ok === null ? TRANSITION_PENDING_MSG : winning ? WIN_FAILED_MSG : STAGE_FAILED_MSG);
            return;
          }
          const savedFields = typeof ok === "object" && nextStepEdits.current.get(dealId) === nextStepEdit
            ? fieldsFromConfirmedStage(ok) : null;
          if (!combinedStages) setStages((prev) => {
            const updated = moveDealToStage(prev, dealId, stageId);
            return savedFields ? patchStages(updated, dealId, savedFields) : updated;
          });
          if (combinedStages) router.refresh();
          if (savedFields) setPreviewDeal((p) => p?.id === dealId ? { ...p, ...savedFields } : p);
          if (ok === true && nextStepEdits.current.get(dealId) === nextStepEdit && shouldAutoFill) {
            const patch = autoNextStepPatch(stageId);
            handleNextStep(dealId, patch);
            setPreviewDeal((p) => p && p.id === dealId
              ? { ...p, nextStep: patch.text ?? undefined, nextStepAt: patch.atISO ?? undefined } : p);
          }
          } catch (error) {
            if (isCurrent()) setBoardMsg(error instanceof Error ? error.message : STAGE_FAILED_MSG);
          }
        }}
        onUpdateFields={(dealId, fields) => {
          // Оптимистично патчим во всех колонках; UI-маппинг snake→camel для starred/next_step.
          const camel: Partial<Deal> = {};
          if ("next_step" in fields) camel.nextStep = String(fields.next_step ?? "");
          // без этой ветки авто-шаг после счёта обновлял текст, но чип срочности/бакет
          // жили старой датой до перезагрузки (ревью f4f825d)
          if ("next_step_at" in fields)
            camel.nextStepAt = fields.next_step_at == null ? undefined : String(fields.next_step_at);
          // Запись шага гасит legacy-todo, как handleNextStep/patchSectionNextStep, — иначе
          // dealStepText показывал бы старый todo при новой дате (верификация арки; mock-данные)
          if ("next_step" in fields || "next_step_at" in fields) {
            nextStepEdits.current.set(dealId, Symbol());
            camel.todo = undefined;
            camel.actionDate = undefined;
            camel.actionTime = undefined;
          }
          if ("starred" in fields) camel.starred = Boolean(fields.starred);
          if ("priority" in fields)
            camel.priority = fields.priority as Deal["priority"];
          setStages((prev) => patchStages(prev, dealId, camel));
          setPreviewDeal((p) => (p && p.id === dealId ? { ...p, ...camel } : p));
          void updateDeal(dealId, fields);
        }}
        onAddTask={(dealId, title) => {
          // Создаём fire-and-forget; в drawer'е список задач не показываем (он в полной карточке).
          void createDealTask(dealId, { title });
        }}
        onWin={async (dealId) => {
          if (transitions.current.has(dealId)) { setBoardMsg(TRANSITION_PENDING_MSG); return; }
          const isCurrent = beginStageChange(dealId);
          const found = findDeal(dealId);
          const nextStepEdit = nextStepEdits.current.get(dealId);
          try {
          let needsLoss = false;
          const ok = await runTransition(transitions, dealId, async () => {
            needsLoss = await lossGate(dealId, "won");
            if (!isCurrent() || needsLoss) return false;
            return winDeal(dealId, found ?? undefined, undefined, isCurrent);
          });
          if (!isCurrent()) return;
          if (needsLoss) { openLose(dealId); return; }
          if (!ok) {
            setBoardMsg(ok === null ? TRANSITION_PENDING_MSG : WIN_FAILED_MSG);
            return;
          }
          setPreviewDeal(null);
          const recovered = typeof ok === "object" ? ok : undefined;
          if (combinedStages || (recovered && !stages.some((stage) => stage.id === recovered.stage))) {
            router.refresh();
          } else setStages((prev) => {
            const target = recovered?.stage ?? prev.find((stage) => stage.id.endsWith("won"))?.id;
            if (!target) return prev;
            const updated = moveDealToStage(prev, dealId, target);
            return recovered && nextStepEdits.current.get(dealId) === nextStepEdit
              ? patchStages(updated, dealId, fieldsFromConfirmedStage(recovered))
              : updated;
          });
          } catch (error) {
            if (isCurrent()) setBoardMsg(error instanceof Error ? error.message : STAGE_FAILED_MSG);
          }
        }}
        onLose={(dealId) => {
          // Просим причину через ту же модалку, что и при drag-в-отказ.
          openLose(dealId);
          setPreviewDeal(null);
        }}
        onCall={(d) => setCallDeal(d)}
        onMessageSent={(dealId) => {
          // Цикл 17: гашение бейджа «клиент ждёт» сразу (не дожидаясь ре-фетча чатов) —
          // messages/read fire-and-forget на бэке (markChatRead) + локальный сброс здесь.
          void markChatRead(dealId);
          setInboundSignals((prev) => {
            const cur = prev.get(dealId);
            if (!cur) return prev;
            const next = new Map(prev);
            next.set(dealId, { ...cur, unread: 0, waitingSince: null });
            return next;
          });
        }}
        now={now}
        reasonByCode={reasonByCode}
        approvals={approvals}
      />

      {/* Окно звонка по сделке — единый кокпит (скрипт сделки + подбор товара →
          позиции сделки реальным addDealItem). Тот же компонент, что и в лидах. */}
      <CallWindow
        context={
          callDeal
            ? {
                kind: "deal",
                dealId: callDeal.id,
                number: callDeal.number,
                company: callDeal.company,
              }
            : null
        }
        onClose={() => setCallDeal(null)}
      />
    </>
  );
}
