import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("next/link", () => ({
  default: ({ children, href, onNavigate }: {
    children: React.ReactNode;
    href: string;
    onNavigate?: (event: { preventDefault: () => void }) => void;
  }) => (
    <a href={href} onClick={(event) => onNavigate?.(event)}>{children}</a>
  ),
}));
// next/navigation: useRouter — для прокидывания router.push в double-click → /crm/deals/[id];
// replace — hoisted-спай (router.replace, если понадобится проверить навигацию по фильтрам).
// useSearchParams — фильтры читаются из URL (FiltersMenu в шапке); mockSearchParams per-test.
let mockSearchParams = new URLSearchParams();
const routerReplace = vi.hoisted(() => vi.fn());
const routerRefresh = vi.hoisted(() => vi.fn());
const routerPush = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush, refresh: routerRefresh, replace: routerReplace, prefetch: vi.fn() }),
  useSearchParams: () => mockSearchParams,
  usePathname: () => "/crm/deals",
}));
vi.mock("@/lib/api", async (importOriginal) => {
  const { fetchDealTransitionSnapshot, parseDealTransitionSnapshot } = await importOriginal<typeof import("@/lib/api")>();
  return {
    fetchDealTransitionSnapshot,
    parseDealTransitionSnapshot,
    createDeal: vi.fn(),
    getKpis: vi.fn().mockResolvedValue([]),
    logActivity: vi.fn().mockResolvedValue(true),
    updateDealStage: vi.fn().mockResolvedValue(true),
    updateDeal: vi.fn().mockResolvedValue(true),
    createDealTask: vi.fn().mockResolvedValue(true),
    fetchChats: vi.fn().mockResolvedValue([]),
    fetchCalls: vi.fn().mockResolvedValue([]), // цикл 11 — батч «клиент ждёт ответа» (пропущенные звонки)
    lookupCounterpartyResult: vi.fn().mockResolvedValue({ status: "not_found", message: "По УНП ничего не найдено" }),
    fetchLossReasons: vi.fn().mockResolvedValue([]),
    fetchPlans: vi.fn().mockResolvedValue([]),
    fetchLeadManagers: vi.fn().mockResolvedValue([]),
    fetchDocuments: vi.fn().mockResolvedValue([]), // слайс 6 (C) — батч-статус счёта колонки «Счёт»
    fetchContacts: vi.fn().mockResolvedValue([]), // ChannelButtons (drawer-preview) — FIX-R2 открывает drawer
    fetchDealItems: vi.fn().mockResolvedValue([]), // слайс 9 — скидочный гейт (drawer-preview)
    requestApproval: vi.fn(),
    fetchApprovals: vi.fn().mockResolvedValue([]), // цикл 14 — батч статуса одобрения РОП
    fetchLastOrder: vi.fn().mockResolvedValue([]), // цикл 14 — «Повторить заказ» (drawer-preview)
    addDealItem: vi.fn().mockResolvedValue(true),
    createPriceQuote: vi.fn().mockResolvedValue(true),
  };
});
const lossMocks = vi.hoisted(() => ({ gate: vi.fn(), stage: "lost" }));
vi.mock("@/lib/deal-loss-api", () => ({ lossGate: lossMocks.gate }));
vi.mock("@/components/kanban/lose-deal-modal", () => ({ LoseDealModal: ({ dealId, onPending, onFinalized }: {
  dealId: string; onPending: (id: string) => void;
  onFinalized: (receipt: unknown, record: unknown) => void;
}) => <div role="dialog" aria-label="Отказ сделки">Отказ сделки
  <button onClick={() => onPending("pending-request")}>Тестовый pending</button>
  <button onClick={() => onFinalized({ snapshot: { deal_id: Number(dealId), to_stage: lossMocks.stage } },
    { command: { reason_code: "price", comment: null } })}>Тестовое завершение</button>
</div> }));
// @dnd-kit не работает в jsdom — мокаем DndContext, чтобы вызвать обработчики drag.
vi.mock("@dnd-kit/core", () => ({
  DndContext: ({
    children,
    onDragStart,
    onDragEnd,
  }: {
    children: React.ReactNode;
    onDragStart: (e: { active: { id: string } }) => void;
    onDragEnd: (e: { active: { id: string }; over: { id: string } | null }) => void;
  }) => (
    <div>
      <button data-testid="dnd-start" onClick={() => onDragStart({ active: { id: "1" } })} />
      <button data-testid="dnd-start-2" onClick={() => onDragStart({ active: { id: "2" } })} />
      <button data-testid="dnd-end" onClick={() => onDragEnd({ active: { id: "1" }, over: { id: "won" } })} />
      <button data-testid="dnd-end-lost" onClick={() => onDragEnd({ active: { id: "1" }, over: { id: "lost" } })} />
      <button data-testid="dnd-end-scoped-loss" onClick={() => onDragEnd({ active: { id: "1" }, over: { id: lossMocks.stage } })} />
      <button data-testid="dnd-end-null" onClick={() => onDragEnd({ active: { id: "1" }, over: null })} />
      {/* Слайс 4 (D): "1" (CRM-1, без шага) / "2" (CRM-2, шаг уже есть) → стадия "qual" (открыта) */}
      <button data-testid="dnd-end-qual" onClick={() => onDragEnd({ active: { id: "1" }, over: { id: "qual" } })} />
      <button data-testid="dnd-end-new" onClick={() => onDragEnd({ active: { id: "1" }, over: { id: "new" } })} />
      <button data-testid="dnd-end-2-qual" onClick={() => onDragEnd({ active: { id: "2" }, over: { id: "qual" } })} />
      {children}
    </div>
  ),
  DragOverlay: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  PointerSensor: class {},
  useSensor: () => ({}),
  useSensors: () => [],
  useDraggable: () => ({ attributes: {}, listeners: {}, setNodeRef: () => {}, isDragging: false }),
  useDroppable: () => ({ setNodeRef: () => {}, isOver: false }),
}));

import { DealsWorkspace } from "@/components/kanban/deals-workspace";
import { DealBoardBackLink } from "@/components/kanban/deal-board-back-link";
import * as api from "@/lib/api";
import { nextStepPreset } from "@/lib/sales-stages";
import type { Stage } from "@/lib/types";

const mock = (fn: unknown) => fn as ReturnType<typeof vi.fn>;
const authGeneration = "123e4567-e89b-42d3-a456-426614174000";
const dealUrl = "/api/sales/deals/1";

function dealStageResponse(stage: string, funnel = "new_clients", activeStages?: { id: string; kind: string }[]) {
  return new Response(JSON.stringify({
    id: 1, funnel, stage, next_step: "Срок согласован", next_step_at: null, active_stages: activeStages,
  }));
}

/** Цикл 16: won-переход зовёт канонический `POST /win` через сырой `fetch` (winDeal в
 *  deals-workspace.tsx — НЕ через api.ts, поэтому не покрыт моком `@/lib/api` выше). Стаб
 *  per-test; `afterEach` ниже возвращает нативный fetch. */
function stubWinFetch(status = 200) {
  const fetchMock = vi.fn().mockResolvedValue({ ok: status >= 200 && status < 300, status });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

afterEach(() => {
  vi.unstubAllGlobals();
  routerPush.mockClear();
  document.cookie = "aios_auth_generation=; Path=/; Max-Age=0";
  try {
    localStorage.clear();
  } catch {}
});

/** Роутер по URL для тестов, где нужны РАЗНЫЕ ответы fetch (margin-forecast/chats/win) —
 *  а не единый статус, как в stubWinFetch. Незнакомые URL — честный 404 (все вызывающие
 *  сайты graceful-деградируют на !ok). */
function stubFetchRouter(handlers: Record<string, () => Promise<{ ok: boolean; json?: () => Promise<unknown> }>>) {
  const fetchMock = vi.fn((url: string) => {
    for (const key of Object.keys(handlers)) {
      if (String(url).includes(key)) return handlers[key]();
    }
    return Promise.resolve({ ok: false, json: async () => ({}) });
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

const stages: Stage[] = [
  {
    id: "new",
    title: "Новая заявка",
    color: "#000",
    count: 2,
    sum: 300,
    deals: [
      // без nextStep/todo → маркер «нет шага» + фильтр ?attn=no_step
      { id: "1", number: "CRM-1", company: "ООО Доска", description: "Поставка", amount: 100, priority: "Средний", owner: "И" },
      // шаг в прошлом → чип «Просрочено» + фильтр ?attn=overdue
      { id: "2", number: "CRM-2", company: "ООО Просрочка", description: "Опт", amount: 200, priority: "Средний", owner: "Петров", nextStep: "Позвонить", nextStepAt: "2020-01-01T10:00:00" },
    ],
  },
  { id: "won", title: "Закрыто: Успешно", color: "#000", count: 0, sum: 0, deals: [] },
  { id: "lost", title: "Закрыто: Отказ", color: "#EF4444", count: 0, sum: 0, deals: [] },
];

beforeEach(() => {
  vi.clearAllMocks();
  lossMocks.stage = "lost";
  lossMocks.gate.mockImplementation(async (_id: string, stage: string) => stage.endsWith("lost") || stage === "custom_reject");
  mockSearchParams = new URLSearchParams();
});

describe("DealsWorkspace (канбан)", () => {
  it("восстанавливает поиск и выбранное превью при возврате из карточки 360", async () => {
    document.cookie = "aios_auth_generation=123e4567-e89b-42d3-a456-426614174000; Path=/";
    mockSearchParams = new URLSearchParams({ funnel: "repeat_clients", owner: "И" });
    const board = render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    fireEvent.change(screen.getByPlaceholderText("Поиск сделок..."), { target: { value: "Поставка" } });
    fireEvent.click(screen.getByTestId("deal-card-1"));
    const drawer = await screen.findByRole("dialog", { name: "Превью сделки CRM-1" });
    fireEvent.click(within(drawer).getByRole("button", { name: "Открыть полную карточку" }));

    const detailUrl = new URL(routerPush.mock.lastCall?.[0], window.location.origin);
    expect(detailUrl.pathname).toBe("/crm/deals/1");
    expect([...detailUrl.searchParams.keys()]).toEqual(["boardReturn"]);
    board.unmount();

    const detail = render(<DealBoardBackLink dealId="1" token={detailUrl.searchParams.get("boardReturn") ?? undefined} />);
    fireEvent.click(screen.getByRole("link", { name: "К сделкам" }));
    const returnUrl = new URL(routerPush.mock.lastCall?.[0], window.location.origin);
    expect(returnUrl.pathname).toBe("/crm/deals");
    expect(returnUrl.searchParams.get("funnel")).toBe("repeat_clients");
    expect(returnUrl.searchParams.get("owner")).toBe("И");
    detail.unmount();

    mockSearchParams = returnUrl.searchParams;
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    await waitFor(() => expect(screen.getByPlaceholderText("Поиск сделок...")).toHaveValue("Поставка"));
    expect(within(screen.getByRole("dialog")).getByText("ООО Доска")).toBeVisible();
  });

  it("рендерит колонки стадий и карточку сделки", () => {
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    expect(screen.getByText("Новая заявка")).toBeInTheDocument();
    expect(screen.getByText("Закрыто: Успешно")).toBeInTheDocument();
    expect(screen.getByText("ООО Доска")).toBeInTheDocument();
  });

  it("поиск фильтрует карточки по контрагенту", () => {
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    fireEvent.change(screen.getByPlaceholderText("Поиск сделок..."), {
      target: { value: "несуществующий" },
    });
    expect(screen.queryByText("ООО Доска")).toBeNull();
  });

  it("пустая доска под фильтром: объясняет причину и даёт «Сбросить фильтры» (цикл 10)", () => {
    mockSearchParams = new URLSearchParams();
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    fireEvent.change(screen.getByPlaceholderText("Поиск сделок..."), {
      target: { value: "нет-такой-сделки" },
    });
    expect(screen.getByText(/Под текущие фильтры не попала ни одна сделка/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Сбросить фильтры" })).toBeInTheDocument();
  });

  it("пустая доска без фильтров: нейтральное «Сделок пока нет», без кнопки сброса (цикл 10)", () => {
    mockSearchParams = new URLSearchParams();
    render(<DealsWorkspace initialStages={[]} initialKpis={[]} />);
    expect(screen.getByText(/Сделок пока нет/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Сбросить фильтры" })).toBeNull();
  });

  it("кнопка «Создать сделку» открывает модалку", () => {
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    fireEvent.click(screen.getByRole("button", { name: /Создать сделку/ }));
    expect(screen.getByText("Новая сделка")).toBeInTheDocument();
  });

  it("переключение в режим списка показывает таблицу сделок", () => {
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    fireEvent.click(screen.getByTitle("Список"));
    expect(screen.getByRole("table")).toBeInTheDocument();
    expect(screen.getByText("CRM-1")).toBeInTheDocument();
  });

  it("фильтр по приоритету (?priority= из шапки FiltersMenu) скрывает несоответствующие сделки", () => {
    mockSearchParams = new URLSearchParams({ priority: "Высокий" });
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    expect(screen.queryByText("ООО Доска")).toBeNull(); // сделка «Средний» отфильтрована
  });

  it("отметка KPI вызывает logActivity и перечитывает показатели", async () => {
    // id должен быть среди первых KPI_COLLAPSED_COUNT (6) первичных ячеек — свёрнуто видна
    // одна строка, остальные под «Ещё N» (скрыты по умолчанию), кнопка «Отметить» не видна.
    const kpis = [
      { id: "new_deals_count", label: "Новые сделки", value: 1, target: 40, percent: 3, icon: "phone" as const, tone: "blue" as const },
    ];
    mock(api.getKpis).mockResolvedValue(kpis);
    render(<DealsWorkspace initialStages={stages} initialKpis={kpis} />);
    fireEvent.click(screen.getByTitle("Отметить (+1)"));
    await waitFor(() => expect(api.logActivity).toHaveBeenCalledWith("new_deals_count"));
    expect(api.getKpis).toHaveBeenCalled();
  });

  it("смена периода (выпадающий список) перечитывает KPI", async () => {
    mock(api.getKpis).mockResolvedValue([]);
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    fireEvent.change(screen.getByRole("combobox", { name: "Период" }), {
      target: { value: "month" },
    });
    await waitFor(() => expect(api.getKpis).toHaveBeenCalledWith("month"));
  });

  it("drag&drop в won зовёт канонический POST /win, не голый PATCH стадии (цикл 16)", async () => {
    const fetchMock = stubWinFetch(200);
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    fireEvent.click(screen.getByTestId("dnd-start")); // handleDragStart → activeDeal
    fireEvent.click(screen.getByTestId("dnd-end")); // handleDragEnd → перенос в "won"
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/sales/deals/1/win",
        expect.objectContaining({ method: "POST" }),
      ),
    );
    expect(api.updateDealStage).not.toHaveBeenCalled(); // won идёт мимо PATCH стадии
    expect(within(screen.getByTestId("stage-column-won")).getByText("ООО Доска")).toBeInTheDocument();
  });

  it("409 от /win rolls back because a pending refusal may have raced the gate", async () => {
    stubWinFetch(409);
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    fireEvent.click(screen.getByTestId("dnd-end"));
    await screen.findByText(/Не удалось закрыть сделку как выигранную/);
    expect(within(screen.getByTestId("stage-column-new")).getByText("ООО Доска")).toBeInTheDocument();
    expect(within(screen.getByTestId("stage-column-won")).queryByText("ООО Доска")).toBeNull();
  });

  it("500 от /win без подтверждённого сеанса оставляет стадию прежней и показывает неопределённый результат", async () => {
    const fetchMock = stubWinFetch(500);
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    fireEvent.click(screen.getByTestId("dnd-start"));
    fireEvent.click(screen.getByTestId("dnd-end")); // handleDragEnd → оптимистично в "won"
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    // Бэк won НЕ закрыл (нет closed_date/sales.deal.won) — откат в исходную стадию "new".
    await waitFor(() =>
      expect(within(screen.getByTestId("stage-column-new")).getByText("ООО Доска")).toBeInTheDocument(),
    );
    expect(within(screen.getByTestId("stage-column-won")).queryByText("ООО Доска")).toBeNull();
    expect(await screen.findByText(/Результат закрытия пока не подтверждён/)).toBeInTheDocument();
    expect(fetchMock.mock.calls.some(([url]) => url === dealUrl)).toBe(false);
  });

  it.each([false, true])("после потери ответа на закрытие перечитывает сделку без повторной записи (доска юрлица %s)", async (configured) => {
    document.cookie = `aios_auth_generation=${authGeneration}; Path=/`;
    const winUrl = `${dealUrl}/${configured ? "win-stage" : "win"}`;
    let committed = false;
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (url === winUrl && init?.method === "POST") {
        committed = true;
        throw new TypeError("Connection lost after the write");
      }
      if (url === dealUrl) return dealStageResponse(committed ? "won" : "new");
      return new Response(null, { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} organizationColumns={configured} />);
    fireEvent.click(screen.getByTestId("dnd-end"));
    const won = within(screen.getByTestId("stage-column-won"));
    await won.findByText("ООО Доска");
    expect(won.getByText("Срок согласован")).toBeInTheDocument();
    const writes = fetchMock.mock.calls.filter(([url, init]) => url === winUrl && init?.method === "POST");
    expect(writes).toHaveLength(1);
    if (configured) expect(JSON.parse(String(writes[0][1]?.body))).toEqual({
      expected_funnel: "new_clients", expected_stage: "new", target_stage: "won",
    });
    expect(fetchMock.mock.calls.filter(([url]) => url === dealUrl)).toHaveLength(configured ? 2 : 1);
    expect(api.updateDeal).not.toHaveBeenCalled();
  });

  it("подтверждает этап кнопки «Выиграна» по справочнику текущей сделки", async () => {
    document.cookie = `aios_auth_generation=${authGeneration}; Path=/`;
    const customStages = stages.map((stage) => stage.id === "won" ? { ...stage, id: "contract_signed" } : stage);
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (url === `${dealUrl}/win` && init?.method === "POST") throw new TypeError("Connection lost");
      if (url === dealUrl) return dealStageResponse("contract_signed", "new_clients", [
        { id: "new", kind: "normal" }, { id: "contract_signed", kind: "won" },
      ]);
      return new Response(null, { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<DealsWorkspace initialStages={customStages} initialKpis={[]} />);
    fireEvent.click(screen.getByTestId("deal-card-1"));
    const drawer = await screen.findByRole("dialog", { name: "Превью сделки CRM-1" });
    fireEvent.click(within(drawer).getByRole("button", { name: "Выиграна" }));
    await within(screen.getByTestId("stage-column-contract_signed")).findByText("ООО Доска");
    expect(screen.queryByRole("dialog", { name: "Превью сделки CRM-1" })).toBeNull();
    expect(fetchMock.mock.calls.filter(([url]) => url === `${dealUrl}/win`)).toHaveLength(1);
    expect(fetchMock.mock.calls.filter(([url]) => url === dealUrl)).toHaveLength(1);
  });

  it.each([
    ["won", "repeat_clients"],
    ["alternate_won", "new_clients"],
  ])("не подтверждает закрытие по этапу %s воронки %s, если цель была другой", async (stage, funnel) => {
    document.cookie = `aios_auth_generation=${authGeneration}; Path=/`;
    const fetchMock = vi.fn(async (url: string) => {
      if (url === `${dealUrl}/win`) throw new TypeError("Connection lost");
      if (url === dealUrl) return dealStageResponse(stage, funnel);
      return new Response(null, { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    fireEvent.click(screen.getByTestId("dnd-end"));
    await screen.findByText(/Результат закрытия пока не подтверждён/);
    expect(within(screen.getByTestId("stage-column-new")).getByText("ООО Доска")).toBeInTheDocument();
    expect(within(screen.getByTestId("stage-column-won")).queryByText("ООО Доска")).toBeNull();
    expect(fetchMock.mock.calls.filter(([url]) => url === `${dealUrl}/win`)).toHaveLength(1);
  });

  it("не перечитывает результат после явного 409 на доске юрлица", async () => {
    document.cookie = `aios_auth_generation=${authGeneration}; Path=/`;
    const fetchMock = vi.fn(async (url: string) => {
      if (url === `${dealUrl}/win-stage`) return new Response(null, { status: 409 });
      if (url === dealUrl) return dealStageResponse("new");
      return new Response(null, { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} organizationColumns />);
    fireEvent.click(screen.getByTestId("dnd-end"));
    await screen.findByText(/Сделка изменилась во время перехода/);
    expect(within(screen.getByTestId("stage-column-new")).getByText("ООО Доска")).toBeInTheDocument();
    expect(fetchMock.mock.calls.filter(([url]) => url === dealUrl)).toHaveLength(1);
    expect(fetchMock.mock.calls.filter(([url]) => url === `${dealUrl}/win-stage`)).toHaveLength(1);
  });

  it("игнорирует результат чтения, если за время запроса сменился сеанс", async () => {
    document.cookie = `aios_auth_generation=${authGeneration}; Path=/`;
    let resolveRead!: (value: Response) => void;
    const reading = new Promise<Response>((resolve) => { resolveRead = resolve; });
    const fetchMock = vi.fn(async (url: string) => {
      if (url === `${dealUrl}/win`) throw new TypeError("Connection lost");
      if (url === dealUrl) return reading;
      return new Response(null, { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    fireEvent.click(screen.getByTestId("dnd-end"));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(dealUrl, { cache: "no-store" }));
    document.cookie = "aios_auth_generation=123e4567-e89b-42d3-a456-426614174001; Path=/";
    await act(async () => resolveRead(dealStageResponse("won")));
    expect(within(screen.getByTestId("stage-column-new")).getByText("ООО Доска")).toBeInTheDocument();
    expect(within(screen.getByTestId("stage-column-won")).queryByText("ООО Доска")).toBeNull();
    expect(screen.queryByText(/Результат закрытия пока не подтверждён/)).toBeNull();
    expect(fetchMock.mock.calls.filter(([url]) => url === `${dealUrl}/win`)).toHaveLength(1);
  });

  it("переносит выигранную сделку и сохраняет следующий шаг, изменённый во время чтения", async () => {
    document.cookie = `aios_auth_generation=${authGeneration}; Path=/`;
    let resolveRead!: (value: Response) => void;
    const reading = new Promise<Response>((resolve) => { resolveRead = resolve; });
    const fetchMock = vi.fn(async (url: string) => {
      if (url === `${dealUrl}/win`) throw new TypeError("Connection lost");
      if (url === dealUrl) return reading;
      return new Response(null, { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    fireEvent.click(screen.getByTestId("dnd-end"));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(dealUrl, { cache: "no-store" }));

    fireEvent.click(screen.getByText("+ след. шаг"));
    const newStep = nextStepPreset("new").label;
    fireEvent.click(screen.getByText(newStep));
    fireEvent.click(screen.getByRole("button", { name: "Сегодня" }));
    fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
    expect(api.updateDeal).toHaveBeenCalledWith("1", expect.objectContaining({ next_step: newStep }));

    await act(async () => resolveRead(dealStageResponse("won")));
    const won = within(screen.getByTestId("stage-column-won"));
    expect(won.getByText("ООО Доска")).toBeInTheDocument();
    expect(won.getByText(newStep)).toBeInTheDocument();
    expect(won.queryByText("Срок согласован")).toBeNull();
  });

  it("drag без цели не сохраняет стадию", () => {
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    fireEvent.click(screen.getByTestId("dnd-end-null")); // over=null → ранний выход
    expect(api.updateDealStage).not.toHaveBeenCalled();
  });

  // --- Сделки 2.0 ---

  it("тулбар содержит фильтр «Висяки» (SALES-43)", () => {
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    expect(screen.getByRole("button", { name: /Висяки/ })).toBeInTheDocument();
  });

  it("шапка рабочей колонки показывает взвешенную сумму (SALES-44)", () => {
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    // сделка amount=100 в стадии new (дефолт 10%) → взвешенно 10 ₽
    expect(screen.getByText(/взвешенно:/)).toBeInTheDocument();
  });

  it("lost drag opens the shared workflow without an optimistic move or PATCH", async () => {
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    fireEvent.click(screen.getByTestId("dnd-end-lost"));
    await screen.findByRole("dialog", { name: "Отказ сделки" });
    expect(api.updateDealStage).not.toHaveBeenCalled();
    expect(within(screen.getByTestId("stage-column-new")).getByText("ООО Доска")).toBeInTheDocument();
  });

  it("rejected normal stage change rolls the card back", async () => {
    vi.mocked(api.updateDealStage).mockResolvedValueOnce(false);
    render(<DealsWorkspace initialStages={[...stages, { id: "qual", title: "Квалификация", color: "#000", count: 0, sum: 0, deals: [] }]} initialKpis={[]} />);
    fireEvent.click(screen.getByTestId("dnd-end-qual"));
    expect(await screen.findByText(/Не удалось изменить стадию сделки/)).toBeInTheDocument();
    expect(within(screen.getByTestId("stage-column-new")).getByTestId("deal-card-1")).toBeInTheDocument();
    expect(api.updateDeal).not.toHaveBeenCalled();
  });

  it("overlapping transitions wait for the previous result and preserve the confirmed stage on failures", async () => {
    let fail!: (ok: boolean) => void;
    vi.mocked(api.updateDealStage).mockReturnValueOnce(new Promise(resolve => { fail = resolve; }));
    const initial = [...stages, { id: "qual", title: "Квалификация", color: "#000", count: 0, sum: 0, deals: [] }];
    render(<DealsWorkspace initialStages={initial} initialKpis={[]} />);
    fireEvent.click(screen.getByTestId("dnd-end-qual"));
    fireEvent.click(screen.getByTestId("dnd-end-new"));
    expect(await screen.findByText(/Изменение сделки ещё сохраняется/)).toBeInTheDocument();
    expect(api.updateDealStage).toHaveBeenCalledTimes(1);
    await act(async () => { fail(false); });
    vi.mocked(api.updateDealStage).mockResolvedValueOnce(false);
    fireEvent.click(screen.getByTestId("dnd-end-qual"));
    await waitFor(() => expect(api.updateDealStage).toHaveBeenCalledTimes(2));
    expect(within(screen.getByTestId("stage-column-new")).getByTestId("deal-card-1")).toBeInTheDocument();
  });

  it("a manual next step survives a pending stage response", async () => {
    let finish!: (ok: boolean) => void;
    vi.mocked(api.updateDealStage).mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
    const initial = [...stages, { id: "qual", title: "Квалификация", color: "#000", count: 0, sum: 0, deals: [] }];
    render(<DealsWorkspace initialStages={initial} initialKpis={[]} />);
    fireEvent.click(screen.getByTestId("dnd-end-qual"));
    fireEvent.click(screen.getByText("+ след. шаг"));
    fireEvent.click(screen.getByText(nextStepPreset("new").label));
    fireEvent.click(screen.getByRole("button", { name: "Сегодня" }));
    fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
    await waitFor(() => expect(api.updateDeal).toHaveBeenCalledTimes(1));
    const saved = vi.mocked(api.updateDeal).mock.calls[0][1];
    await act(async () => { finish(true); });
    expect(api.updateDeal).toHaveBeenCalledTimes(1);
    expect(vi.mocked(api.updateDeal).mock.calls[0][1]).toEqual(saved);
  });

  it("pending remains in place; only the shared workflow finalized callback moves it", async () => {
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    fireEvent.click(screen.getByTestId("dnd-end-lost"));
    fireEvent.click(await screen.findByRole("button", { name: "Тестовый pending" }));
    expect(within(screen.getByTestId("stage-column-new")).getByText("ООО Доска")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Тестовое завершение" }));
    expect(within(screen.getByTestId("stage-column-lost")).getByText("ООО Доска")).toBeInTheDocument();
    expect(api.updateDealStage).not.toHaveBeenCalled();
  });

  it("pending request also intercepts a win gesture", async () => {
    lossMocks.gate.mockResolvedValue(true);
    const fetcher = stubWinFetch(200);
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    fireEvent.click(screen.getByTestId("dnd-end"));
    await screen.findByRole("dialog", { name: "Отказ сделки" });
    expect(fetcher.mock.calls.some(([url]) => String(url).endsWith("/win"))).toBe(false);
    expect(within(screen.getByTestId("stage-column-new")).getByText("ООО Доска")).toBeInTheDocument();
  });

  it.each([false, true])("loss drag waits for a pending stage gate (combined=%s)", async combined => {
    let release!: (value: boolean) => void;
    lossMocks.gate.mockImplementationOnce(() => new Promise<boolean>(resolve => { release = resolve; }));
    const board = [...stages, { id: "qual", title: "Квалификация", color: "#000", count: 0, sum: 0, deals: [] }];
    render(<DealsWorkspace initialStages={combined ? [] : board} initialKpis={[]}
      combinedStages={combined ? [{ code: "repeat_clients", title: "Повторные", stages: board }] : undefined} />);
    fireEvent.click(screen.getByTestId("dnd-end-qual"));
    fireEvent.click(screen.getByTestId("dnd-end-lost"));
    expect(await screen.findByText(/Изменение сделки ещё сохраняется/)).toBeInTheDocument();
    expect(screen.queryByRole("dialog", { name: "Отказ сделки" })).toBeNull();
    await act(async () => release(false));
    fireEvent.click(screen.getByTestId("dnd-end-lost"));
    fireEvent.click(await screen.findByRole("button", { name: "Тестовое завершение" }));
    await waitFor(() => expect(within(screen.getByTestId("stage-column-lost")).getByText("ООО Доска")).toBeInTheDocument());
    expect(api.updateDealStage).toHaveBeenCalledTimes(1);
    expect(within(screen.getByTestId("stage-column-lost")).getByText("ООО Доска")).toBeInTheDocument();
  });

  it.each([false, true])("loss drag waits for a pending stage write (combined=%s)", async combined => {
    let release!: (value: boolean) => void;
    mock(api.updateDealStage).mockImplementationOnce(() => new Promise<boolean>(resolve => { release = resolve; }));
    const board = [...stages, { id: "qual", title: "Квалификация", color: "#000", count: 0, sum: 0, deals: [] }];
    render(<DealsWorkspace initialStages={combined ? [] : board} initialKpis={[]}
      combinedStages={combined ? [{ code: "repeat_clients", title: "Повторные", stages: board }] : undefined} />);
    fireEvent.click(screen.getByTestId("dnd-end-qual"));
    await waitFor(() => expect(api.updateDealStage).toHaveBeenCalledWith("1", "qual"));
    fireEvent.click(screen.getByTestId("dnd-end-lost"));
    expect(await screen.findByText(/Изменение сделки ещё сохраняется/)).toBeInTheDocument();
    expect(screen.queryByRole("dialog", { name: "Отказ сделки" })).toBeNull();
    await act(async () => release(false));
    fireEvent.click(screen.getByTestId("dnd-end-lost"));
    fireEvent.click(await screen.findByRole("button", { name: "Тестовое завершение" }));
    await waitFor(() => expect(within(screen.getByTestId("stage-column-lost")).getByText("ООО Доска")).toBeInTheDocument());
    expect(within(screen.getByTestId("stage-column-lost")).getByText("ООО Доска")).toBeInTheDocument();
    expect(screen.queryByText(/Смена стадии не подтверждена/)).not.toBeInTheDocument();
  });

  it.each(["stage", "win"])("drawer %s preflight is superseded by its direct refusal button", async action => {
    const fetcher = stubWinFetch(200);
    const board = [...stages, { id: "qual", title: "Квалификация", color: "#000", count: 0, sum: 0, deals: [] }];
    render(<DealsWorkspace initialStages={board} initialKpis={[]} />);
    fireEvent.click(screen.getByTestId("deal-card-1"));
    const drawer = await screen.findByRole("dialog", { name: /Превью сделки/ });
    let release!: (value: boolean) => void;
    lossMocks.gate.mockImplementationOnce(() => new Promise<boolean>(resolve => { release = resolve; }));
    if (action === "stage") fireEvent.change(within(drawer).getByLabelText("Стадия сделки"), { target: { value: "qual" } });
    else fireEvent.click(within(drawer).getByRole("button", { name: "Выиграна" }));
    fireEvent.click(within(drawer).getByRole("button", { name: "Отказ" }));
    fireEvent.click(await screen.findByRole("button", { name: "Тестовое завершение" }));
    await act(async () => release(false));
    expect(api.updateDealStage).not.toHaveBeenCalled();
    expect(fetcher.mock.calls.some(([url]) => String(url).endsWith("/win"))).toBe(false);
    expect(within(screen.getByTestId("stage-column-lost")).getByText("ООО Доска")).toBeInTheDocument();
  });

  it("context failure does not optimistically change stage", async () => {
    lossMocks.gate.mockRejectedValue(new Error("Текущий доступ изменился"));
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    fireEvent.click(screen.getByTestId("dnd-end-lost"));
    await screen.findByText(/Текущий доступ изменился/);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(api.updateDealStage).not.toHaveBeenCalled();
  });

  it.each(["rp_lost", "tn_lost", "custom_reject"])("combined drag %s waits for receipt and uses its exact target", async target => {
    lossMocks.stage = target;
    const section = [stages[0], { ...stages[2], id: target }];
    render(<DealsWorkspace initialStages={[]} initialKpis={[]} combinedStages={[{code:"repeat_clients", title:"Повторные", stages:section}]} />);
    fireEvent.click(screen.getByTestId("dnd-end-scoped-loss"));
    await screen.findByRole("dialog");
    expect(api.updateDealStage).not.toHaveBeenCalled();
    expect(within(screen.getByTestId("stage-column-new")).getByText("ООО Доска")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", {name:"Тестовое завершение"}));
    await waitFor(() => expect(within(screen.getByTestId(`stage-column-${target}`)).getByText("ООО Доска")).toBeInTheDocument());
  });

  // --- Слайс 3: «Все вместе» (мульти-воронки, П5 ТЗ) ---

  it("«Все вместе»: рендерит секцию на каждую воронку с заголовком и её колонками", () => {
    const tenderStages: Stage[] = [
      {
        id: "tn_announced",
        title: "Объявлен",
        color: "#3B82F6",
        count: 1,
        sum: 500,
        deals: [
          { id: "9", number: "T-1", company: "Госзакупки РБ", description: "Тендер", amount: 500, priority: "Средний", owner: "И" },
        ],
      },
    ];
    render(
      <DealsWorkspace
        initialStages={stages}
        initialKpis={[]}
        combinedStages={[
          { code: "new_clients", title: "Новые клиенты", stages },
          { code: "tenders", title: "Тендеры", stages: tenderStages },
        ]}
      />,
    );
    expect(screen.getByText("Новые клиенты")).toBeInTheDocument();
    expect(screen.getByText("Тендеры")).toBeInTheDocument();
    // колонки обеих воронок на странице разом (не переключение, а стек)
    expect(screen.getByText("Новая заявка")).toBeInTheDocument();
    expect(screen.getByText("Объявлен")).toBeInTheDocument();
    expect(screen.getByText("Госзакупки РБ")).toBeInTheDocument();
    // переключатель вида/группировки виден и в комбинированном режиме (эталон
    // sales-board-mockup.html держит его всегда — «По датам»/«Список» выходят из стопки
    // секций в плоский срез, см. deals-workspace.tsx).
    expect(screen.getByTitle("Список")).toBeInTheDocument();
  });

  it("«Все вместе» + «Список»: сплющивает сделки ВСЕХ секций в таблицу (не только первой)", () => {
    const tenderStages: Stage[] = [
      {
        id: "tn_announced",
        title: "Объявлен",
        color: "#3B82F6",
        count: 1,
        sum: 500,
        deals: [
          { id: "9", number: "T-1", company: "Госзакупки РБ", description: "Тендер", amount: 500, priority: "Средний", owner: "И" },
        ],
      },
    ];
    render(
      <DealsWorkspace
        initialStages={stages}
        initialKpis={[]}
        combinedStages={[
          { code: "new_clients", title: "Новые клиенты", stages },
          { code: "tenders", title: "Тендеры", stages: tenderStages },
        ]}
      />,
    );
    fireEvent.click(screen.getByTitle("Список"));
    // сделка из ПЕРВОЙ секции (stages, тоже переданной как initialStages)
    expect(screen.getByText("ООО Доска")).toBeInTheDocument();
    // сделка из ВТОРОЙ секции (tenderStages) — раньше flatDeals читал только initialStages
    // и терял сделки остальных воронок «Все вместе»
    expect(screen.getByText("Госзакупки РБ")).toBeInTheDocument();
  });

  // --- П4 (слайс 4): группировка «По датам действий» ---

  it("группа «По датам действий» показывает сделку в бакете «Без даты» (нет next_step_at)", async () => {
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    fireEvent.click(screen.getByTitle("По датам действий"));
    // дат-вид гейтится гидрационным `now` (ставится микротаском) — ждём появления
    expect(await screen.findByText("Без даты")).toBeInTheDocument();
    // «Просрочено» встречается и как заголовок бакета, и как чип на карточке CRM-2
    expect(screen.getAllByText("Просрочено").length).toBeGreaterThan(0);
    expect(screen.getByText("ООО Доска")).toBeInTheDocument(); // карточка всё ещё видна
    // Стадийные колонки скрыты в режиме дат.
    expect(screen.queryByText("Новая заявка")).toBeNull();
  });

  it("переключатель группировки скрыт в режиме списка", () => {
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    fireEvent.click(screen.getByTitle("Список"));
    expect(screen.queryByTitle("По датам действий")).toBeNull();
  });

  it("возврат к «По стадиям» восстанавливает канбан-колонки", () => {
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    fireEvent.click(screen.getByTitle("По датам действий"));
    fireEvent.click(screen.getByTitle("По стадиям"));
    expect(screen.getByText("Новая заявка")).toBeInTheDocument();
    expect(screen.queryByText("Без даты")).toBeNull();
  });

  it("чип «На сегодня» фильтрует по дате действия; повторный клик снимает фильтр", () => {
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    // у сделки нет next_step_at → бакет «Без даты» → «На сегодня» её скрывает
    fireEvent.click(screen.getByRole("button", { name: /На сегодня/ }));
    expect(screen.queryByText("ООО Доска")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /На сегодня/ })); // повторный клик — снять
    expect(screen.getByText("ООО Доска")).toBeInTheDocument();
  });

  it("фильтры действуют и в «Все вместе»: поиск скрывает карточки секций", () => {
    render(
      <DealsWorkspace
        initialStages={stages}
        initialKpis={[]}
        combinedStages={[{ code: "new_clients", title: "Новые клиенты", stages }]}
      />,
    );
    expect(screen.getByText("ООО Доска")).toBeInTheDocument();
    fireEvent.change(screen.getByPlaceholderText("Поиск сделок..."), {
      target: { value: "несуществующий" },
    });
    expect(screen.queryByText("ООО Доска")).toBeNull();
  });

  // --- Слайс 2: фильтры «Ответственный»/«Внимание», чипы срочности, кап карточек ---

  it("?owner= фильтрует по ответственному", () => {
    mockSearchParams = new URLSearchParams({ owner: "Петров" });
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    expect(screen.queryByText("ООО Доска")).toBeNull();
    expect(screen.getByText("ООО Просрочка")).toBeInTheDocument();
  });

  it("?attn=no_step оставляет только сделки без следующего шага", () => {
    mockSearchParams = new URLSearchParams({ attn: "no_step" });
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    expect(screen.getByText("ООО Доска")).toBeInTheDocument();
    expect(screen.queryByText("ООО Просрочка")).toBeNull();
  });

  it("?attn=overdue оставляет только просроченные (считается после тика now)", async () => {
    mockSearchParams = new URLSearchParams({ attn: "overdue" });
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    await waitFor(() => expect(screen.getByText("ООО Просрочка")).toBeInTheDocument());
    expect(screen.queryByText("ООО Доска")).toBeNull();
  });

  it("сделка с шагом в прошлом получает чип «Просрочено», без шага — маркер «нет шага»", async () => {
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    expect(screen.getByText("нет шага")).toBeInTheDocument(); // CRM-1 — не зависит от now
    await waitFor(() => expect(screen.getByText("Просрочено")).toBeInTheDocument()); // CRM-2
  });

  it("колонка рендерит максимум 50 карточек; «Показать ещё» раскрывает остальные", () => {
    const many: Stage[] = [
      {
        id: "new",
        title: "Новая заявка",
        color: "#000",
        count: 60,
        sum: 60,
        deals: Array.from({ length: 60 }, (_, i) => ({
          id: `d${i}`,
          number: `CRM-${i}`,
          company: `Компания ${i}`,
          description: "",
          amount: 1,
          priority: "Средний" as const,
          owner: "И",
        })),
      },
    ];
    render(<DealsWorkspace initialStages={many} initialKpis={[]} />);
    expect(screen.getAllByTestId(/^deal-card-/)).toHaveLength(50);
    fireEvent.click(screen.getByRole("button", { name: "Показать ещё 10 (из 60)" }));
    expect(screen.getAllByTestId(/^deal-card-/)).toHaveLength(60);
    expect(screen.queryByRole("button", { name: /Показать ещё/ })).toBeNull();
  });

  it("demoData показывает плашку «демо-данные»; без него плашки нет", () => {
    const { unmount } = render(
      <DealsWorkspace initialStages={stages} initialKpis={[]} demoData />,
    );
    expect(screen.getByText(/Демо-данные: backend недоступен/)).toBeInTheDocument();
    unmount();
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    expect(screen.queryByText(/Демо-данные: backend недоступен/)).toBeNull();
  });

  it("authError показывает плашку доступа, не демо-доску", () => {
    render(<DealsWorkspace initialStages={[]} initialKpis={[]} authError />);
    expect(screen.getByRole("alert")).toHaveTextContent(/Нет доступа к доске сделок/i);
    expect(screen.queryByText(/Демо-данные/i)).not.toBeInTheDocument();
  });

  it("does not report empty pipeline totals when the board is unavailable", () => {
    const { rerender } = render(<DealsWorkspace initialStages={[]} initialKpis={[]} authError />);
    expect(screen.getByText("Итоги по сделкам недоступны: нет доступа к доске.")).toBeInTheDocument();
    expect(screen.queryByText(/В работе:/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Сумма pipeline:/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Взвешенный прогноз/)).not.toBeInTheDocument();
    rerender(<DealsWorkspace initialStages={[]} initialKpis={[]} />);
    expect(screen.queryByText("Итоги по сделкам недоступны: нет доступа к доске.")).not.toBeInTheDocument();
    expect(screen.getByText(/В работе:/)).toHaveTextContent("0 сделок");
    expect(screen.getByText(/Сумма pipeline:/)).toBeInTheDocument();
  });

  it("keeps permitted deals visible with a separate KPI restriction message", () => {
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} kpiAccessDenied />);
    expect(screen.getByRole("status")).toHaveTextContent("Общие показатели отдела недоступны");
    expect(screen.queryByText(/Нет доступа к доске сделок/i)).not.toBeInTheDocument();
    expect(screen.getByText("ООО Доска")).toBeInTheDocument();
  });

  // --- Слайс 3 + FIX-2 ---

  const condStage: Stage = {
    id: "cond_lost",
    title: "Условный отказ",
    color: "#F97316",
    count: 1,
    sum: 100,
    deals: [
      { id: "c1", number: "CRM-9", company: "ООО Спячка", description: "", amount: 100, priority: "Средний", owner: "И", stageChangedAt: "2020-01-01T00:00:00" },
    ],
  };

  it("FIX-2: cond_lost не «висяк» ни на доске, ни в списке, ни в «Все вместе» — но с чипом «реанимировать»", async () => {
    const { unmount } = render(<DealsWorkspace initialStages={[condStage]} initialKpis={[]} />);
    // now тикает после маунта: появляется «реанимировать · N дн», а «застряло»/«висяк» — нет
    await waitFor(() =>
      expect(screen.getByText(/реанимировать · \d+ дн/)).toBeInTheDocument(),
    );
    expect(screen.queryByText(/застряло:/)).toBeNull();
    fireEvent.click(screen.getByTitle("Список"));
    expect(screen.getByText(/· \d+ дн/)).toBeInTheDocument(); // дни в списке есть
    expect(screen.queryByText(/дн · висяк/)).toBeNull(); // пометки «висяк» нет
    unmount();
    // «Все вместе»: combinedCardExtras считает так же, как cardExtras (единый isStuck)
    render(
      <DealsWorkspace
        initialStages={[condStage]}
        initialKpis={[]}
        combinedStages={[{ code: "new_clients", title: "Новые клиенты", stages: [condStage] }]}
      />,
    );
    await waitFor(() =>
      expect(screen.getByText(/реанимировать · \d+ дн/)).toBeInTheDocument(),
    );
    expect(screen.queryByText(/застряло:/)).toBeNull();
  });

  it("?attn=revive оставляет только условные отказы старше порога", async () => {
    mockSearchParams = new URLSearchParams({ attn: "revive" });
    render(<DealsWorkspace initialStages={[...stages, condStage]} initialKpis={[]} />);
    await waitFor(() => expect(screen.getByText("ООО Спячка")).toBeInTheDocument());
    expect(screen.queryByText("ООО Доска")).toBeNull();
    expect(screen.queryByText("ООО Просрочка")).toBeNull();
  });

  // --- Слайс 4: «след. шаг в 2 клика» ---

  // "qual" — открытая стадия отсутствующая в базовой фикстуре `stages` (только new/won/lost) —
  // нужна как цель dnd, куда МОЖНО приземлиться (moveDealToStage требует стадию-строку в стейте).
  const stagesWithQual: Stage[] = [
    stages[0], // "new": CRM-1 (id "1", без шага) + CRM-2 (id "2", шаг уже есть)
    { id: "qual", title: "Квалифицирован", color: "#8B5CF6", count: 0, sum: 0, deals: [] },
    stages[1], // won
    stages[2], // lost
  ];

  it("D: dnd сделки БЕЗ шага на открытую стадию — авто-назначает пресет (updateDeal next_step/next_step_at)", async () => {
    render(<DealsWorkspace initialStages={stagesWithQual} initialKpis={[]} />);
    fireEvent.click(screen.getByTestId("dnd-start"));
    fireEvent.click(screen.getByTestId("dnd-end-qual")); // "1" (CRM-1, без шага) → qual
    await waitFor(() => expect(api.updateDealStage).toHaveBeenCalledWith("1", "qual"));
    expect(api.updateDeal).toHaveBeenCalledWith(
      "1",
      expect.objectContaining({ next_step: expect.any(String), next_step_at: expect.any(String) }),
    );
  });

  it("D: dnd сделки С шагом на открытую стадию — не перетирает next_step (только смена стадии)", async () => {
    render(<DealsWorkspace initialStages={stagesWithQual} initialKpis={[]} />);
    fireEvent.click(screen.getByTestId("dnd-start-2"));
    fireEvent.click(screen.getByTestId("dnd-end-2-qual")); // "2" (CRM-2, шаг уже есть) → qual
    await waitFor(() => expect(api.updateDealStage).toHaveBeenCalledWith("2", "qual"));
    expect(api.updateDeal).not.toHaveBeenCalled();
  });

  it("D: dnd на won (закрытая стадия) — авто-шага нет, даже если у сделки его не было", async () => {
    const fetchMock = stubWinFetch(200);
    render(<DealsWorkspace initialStages={stagesWithQual} initialKpis={[]} />);
    fireEvent.click(screen.getByTestId("dnd-start")); // "1" — без шага
    fireEvent.click(screen.getByTestId("dnd-end")); // → won
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith("/api/sales/deals/1/win", expect.anything()));
    expect(api.updateDeal).not.toHaveBeenCalled();
  });

  it("E: назначить шаг с карточки (композер, пресет стадии + «Сегодня») → чип срочности «Сегодня» на карточке", async () => {
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    // CRM-1 (id "1", стадия "new") — без шага: заглушка «+ след. шаг» кликабельна.
    fireEvent.click(screen.getByText("+ след. шаг"));
    fireEvent.click(screen.getByText(nextStepPreset("new").label)); // 1-й пресет стадии "new"
    fireEvent.click(screen.getByRole("button", { name: "Сегодня" })); // пресет срока
    fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
    await waitFor(() =>
      expect(api.updateDeal).toHaveBeenCalledWith(
        "1",
        expect.objectContaining({ next_step: nextStepPreset("new").label }),
      ),
    );
    // dateBucketId (board.ts) читает nextStepAt → actBucketFor → чип «Сегодня» на карточке.
    await waitFor(() => expect(screen.getByText("Сегодня")).toBeInTheDocument());
  });

  it("FIX-R2 (ревью 62c1a7d): «Что делать» гасит уже открытый drawer-preview (не открывает оба оверлея разом)", async () => {
    vi.useFakeTimers();
    try {
      render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
      // Одиночный клик по карточке → onPreview срабатывает через 230мс (см. DraggableDeal).
      fireEvent.click(screen.getByTestId("deal-card-1"));
      await act(async () => {
        vi.advanceTimersByTime(250);
      });
      const drawer = screen.getByRole("dialog", { hidden: true, name: /Превью сделки/ });
      expect(drawer).toHaveAttribute("aria-hidden", "false");
      fireEvent.click(screen.getByRole("button", { name: /Что делать/ }));
      expect(drawer).toHaveAttribute("aria-hidden", "true");
    } finally {
      vi.useRealTimers();
    }
  });

  // --- Цикл 13 (решение оператора): кокпит «Что делать» — одна кнопка, 3 вкладки
  // (⚡ Сейчас / 🧾 Счета / 🏁 Дожать) вместо трёх прежних отдельных кнопок-панелей. ---

  it("кокпит: одна кнопка «Что делать» — три прежние отдельные кнопки-триггеры больше не рендерятся", async () => {
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    // Очереди зависят от гидрационного `now` (queueMicrotask после маунта, см. эффект в
    // deals-workspace.tsx) — до него все три total=0 и кнопка не рендерится; ждём появления.
    expect(await screen.findByRole("button", { name: /Что делать/ })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^🎯 Фокус дня/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /^🧾 Счета под риском/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /^🏁 Дожать до плана/ })).toBeNull();
  });

  it("кокпит: кнопка «Что делать» скрыта, если все три очереди пусты (доска без открытых сделок)", async () => {
    const closedOnly: Stage[] = [{ id: "won", title: "Закрыто: Успешно", color: "#000", count: 0, sum: 0, deals: [] }];
    render(<DealsWorkspace initialStages={closedOnly} initialKpis={[]} />);
    // Флеш гидрационного `now`, чтобы честно проверить состояние ПОСЛЕ маунта, а не гонку.
    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.queryByRole("button", { name: /Что делать/ })).toBeNull();
  });

  it("кокпит: клик открывает вкладку «Сейчас» с очередью focusQueue (CRM-1 без шага) и клик по строке открывает drawer", async () => {
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    fireEvent.click(await screen.findByRole("button", { name: /Что делать/ }));
    const panel = screen.getByRole("dialog", { hidden: true, name: "Что делать" });
    // Эмодзи вкладок — в aria-hidden span, вне доступного имени кнопки, поэтому матчим по тексту.
    expect(within(panel).getByRole("button", { name: /Сейчас/ })).toBeInTheDocument();
    expect(within(panel).getByRole("button", { name: /Счета/ })).toBeInTheDocument();
    expect(within(panel).getByRole("button", { name: /Дожать/ })).toBeInTheDocument();
    expect(within(panel).getByText("ООО Доска")).toBeInTheDocument(); // CRM-1 — без шага, в очереди
    fireEvent.click(within(panel).getByText("ООО Доска"));
    expect(screen.getByRole("dialog", { hidden: true, name: /Превью сделки/ })).toHaveAttribute(
      "aria-hidden",
      "false",
    );
  });

  it("кокпит: вкладка «Счета» пуста (fetchDocuments → []) — честное пустое состояние, счётчик 0", async () => {
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    fireEvent.click(await screen.findByRole("button", { name: /Что делать/ }));
    const panel = screen.getByRole("dialog", { hidden: true, name: "Что делать" });
    fireEvent.click(within(panel).getByRole("button", { name: /Счета/ }));
    expect(within(panel).getByText("Всё под контролем ✨")).toBeInTheDocument();
    expect(within(panel).getByRole("button", { name: /Счета/ })).toHaveTextContent("Счета0");
  });

  it("цикл 12: просроченный posted-счёт на стадии «invoice» — кокпит открывается сразу на вкладке «Счета» (самая срочная), список + переход в drawer", async () => {
    const riskStages: Stage[] = [
      ...stages,
      {
        id: "invoice",
        title: "Счёт отправлен",
        color: "#0EA5E9",
        count: 1,
        sum: 500,
        deals: [
          {
            id: "10",
            number: "CRM-10",
            company: "ООО Риск",
            description: "Поставка",
            amount: 500,
            priority: "Средний",
            owner: "И",
          },
        ],
      },
    ];
    mock(api.fetchDocuments).mockImplementation(async (dealId: string) =>
      dealId === "10"
        ? [
            {
              id: 1,
              kind: "invoice",
              number: "СЧ-100",
              status: "posted",
              onec_ref: null,
              amount: 500,
              valid_until: "2020-01-01", // далеко в прошлом — «просрочен» → severity crit
              reserve_status: "reserved",
            },
          ]
        : [],
    );
    render(<DealsWorkspace initialStages={riskStages} initialKpis={[]} />);
    const trigger = await screen.findByRole("button", { name: /Что делать/ });
    // Счёт-crit важнее гэпа до плана и важнее «Фокус дня» — pickCockpitTab открывает «Счета» сразу.
    fireEvent.click(trigger);
    const panel = screen.getByRole("dialog", { hidden: true, name: "Что делать" });
    expect(within(panel).getByText(/просрочен \d+ дн/)).toBeInTheDocument();
    expect(within(panel).getByText(/СЧ-100/)).toBeInTheDocument();
    // Клик по элементу очереди закрывает кокпит и открывает drawer-preview той же сделки.
    fireEvent.click(within(panel).getByText("ООО Риск"));
    expect(screen.getByRole("dialog", { hidden: true, name: /Превью сделки/ })).toHaveAttribute(
      "aria-hidden",
      "false",
    );
  });

  it("кокпит: вкладка «Дожать» показывает контекст гэпа до плана и открытые сделки, ранжированные по закрываемости", async () => {
    const kpis = [
      { id: "ship_plan", label: "Выручка", value: 100, target: 1000, percent: 10, icon: "ruble" as const, tone: "blue" as const, money: true },
      { id: "avg_deal", label: "Средний чек", value: 200, target: 200, percent: 100, icon: "ruble" as const, tone: "blue" as const, money: true },
    ];
    render(<DealsWorkspace initialStages={stages} initialKpis={kpis} />);
    fireEvent.click(await screen.findByRole("button", { name: /Что делать/ }));
    const panel = screen.getByRole("dialog", { hidden: true, name: "Что делать" });
    fireEvent.click(within(panel).getByRole("button", { name: /Дожать/ }));
    expect(within(panel).getByText(/До плана:/)).toBeInTheDocument();
    expect(within(panel).getByText("ООО Доска")).toBeInTheDocument(); // открытая сделка стадии "new"
  });

  // --- Цикл 15: прогноз маржи воронки (PipelineRow) ---

  it("цикл 15: прогноз маржи показывает РЕАЛЬНУЮ сумму из margin-forecast, с чипом «оценено по N из M» при частичном охвате", async () => {
    stubFetchRouter({
      "margin-forecast": () =>
        Promise.resolve({
          ok: true,
          json: async () => ({ gross_weighted: 123.6, deals_priced: 2, deals_total: 3, reason: null }),
        }),
    });
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    const marginEl = await screen.findByText("≈ 124 ₽"); // Math.round(123.6)
    expect(marginEl).toHaveAttribute("title", "оценено по 2 из 3 сделок");
  });

  it("цикл 15: без реального прогноза (fetch не даёт данных) — честное «маржа не рассчитана», не демо-ставка/0", async () => {
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    expect(await screen.findByText("маржа не рассчитана")).toBeInTheDocument();
    expect(screen.queryByText(/≈ \d+ ₽/, { selector: "b.text-money" })).toBeNull();
  });

  // --- SALES-43: «Висяки» в строке pipeline ---

  it("PipelineRow «Висяки» считает открытые сделки старше порога STUCK_DAYS", async () => {
    const stuckStages: Stage[] = [
      {
        id: "new",
        title: "Новая заявка",
        color: "#000",
        count: 1,
        sum: 100,
        deals: [
          { id: "s1", number: "CRM-S1", company: "ООО Завис", description: "", amount: 100, priority: "Средний", owner: "И", stageChangedAt: "2020-01-01T00:00:00" },
        ],
      },
    ];
    render(<DealsWorkspace initialStages={stuckStages} initialKpis={[]} />);
    // «1» рендерится в отдельном <b> — getByText(regex) сверяет только прямые текстовые
    // узлы элемента, поэтому число проверяем через toHaveTextContent (рекурсивно).
    const label = await screen.findByText(/Висяки:/);
    await waitFor(() => expect(label.closest("span")).toHaveTextContent("Висяки: 1"));
  });

  // --- Слайс 3 (D): гэп до плана в строке pipeline ---

  it("PipelineRow «До плана» считает разницу плана и факта + число сделок по среднему чеку", async () => {
    const kpis = [
      { id: "ship_plan", label: "Выручка", value: 100, target: 1000, percent: 10, icon: "ruble" as const, tone: "blue" as const, money: true },
      { id: "avg_deal", label: "Средний чек", value: 200, target: 200, percent: 100, icon: "ruble" as const, tone: "blue" as const, money: true },
    ];
    render(<DealsWorkspace initialStages={stages} initialKpis={kpis} />);
    // gap = 1000-100=900; deals = ceil(900/200)=5; avg=200. Сумма в <b> — прямой текст
    // элемента её не содержит (см. комментарий у теста «Висяки»), сверяем toHaveTextContent.
    const label = await screen.findByText(/До плана:/);
    expect(label).toHaveTextContent("До плана: 900 ₽ · ≈5 сделок со ср. чеком 200 ₽");
  });

  // --- Режим «Список»: вероятность/взвешенная сумма/висяк/причина отказа ---

  it("список: показывает вероятность, взвешенную сумму и маркер «висяк» для зависшей открытой сделки", async () => {
    const listStages: Stage[] = [
      {
        id: "new",
        title: "Новая заявка",
        color: "#000",
        count: 1,
        sum: 100,
        deals: [
          { id: "s1", number: "CRM-S1", company: "ООО Завис", description: "", amount: 100, priority: "Средний", owner: "И", stageChangedAt: "2020-01-01T00:00:00" },
        ],
      },
    ];
    render(<DealsWorkspace initialStages={listStages} initialKpis={[]} />);
    fireEvent.click(screen.getByTitle("Список"));
    const row = (await screen.findByText("ООО Завис")).closest("tr")!;
    expect(within(row).getByText("10%")).toBeInTheDocument(); // STAGE_PROBABILITY.new
    expect(within(row).getByText("≈ 10 ₽")).toBeInTheDocument(); // 100 × 10%
    expect(await within(row).findByText(/· \d+ дн · висяк/)).toBeInTheDocument();
  });

  it("список: показывает причину отказа сделки (SALES-40)", () => {
    const lostReasonStages: Stage[] = [
      {
        id: "new",
        title: "Новая заявка",
        color: "#000",
        count: 1,
        sum: 100,
        deals: [
          { id: "s1", number: "CRM-S1", company: "ООО Отказник", description: "", amount: 100, priority: "Средний", owner: "И", lostReasonCode: "competitor" },
        ],
      },
    ];
    render(<DealsWorkspace initialStages={lostReasonStages} initialKpis={[]} />);
    fireEvent.click(screen.getByTitle("Список"));
    expect(screen.getByText(/Причина: Ушёл к конкуренту/)).toBeInTheDocument();
  });

  // --- П4: кап карточек и в группировке «По датам действий» (DateColumn) ---

  it("группа «По датам действий»: бакет капает на 50 карточек, «Показать ещё» раскрывает остальные", async () => {
    const nativeQueue = globalThis.queueMicrotask;
    const held: VoidFunction[] = [];
    vi.stubGlobal("queueMicrotask", (fn: VoidFunction) => {
      if (fn.toString().includes("setNow")) held.push(fn);
      else nativeQueue(fn);
    });
    const todayIso = new Date().toISOString();
    const many: Stage[] = [
      {
        id: "new",
        title: "Новая заявка",
        color: "#000",
        count: 60,
        sum: 60,
        deals: Array.from({ length: 60 }, (_, i) => ({
          id: `t${i}`,
          number: `CRM-T${i}`,
          company: `Комп ${i}`,
          description: "",
          amount: 1,
          priority: "Средний" as const,
          owner: "И",
          nextStep: "Позвонить",
          nextStepAt: todayIso,
        })),
      },
    ];
    render(<DealsWorkspace initialStages={many} initialKpis={[]} />);
    fireEvent.click(screen.getByTitle("По датам действий"));
    // До гидрации 50 карточек и кнопка принадлежат стадии, а не бакету дат.
    expect(held).toHaveLength(1);
    expect(screen.queryByText("Сегодня", { selector: "span.truncate" })).not.toBeInTheDocument();
    await act(async () => { held[0](); });
    expect(await screen.findByText("Сегодня", { selector: "span.truncate" })).toBeInTheDocument();
    await waitFor(() => expect(screen.getAllByTestId(/^deal-card-/)).toHaveLength(50));
    fireEvent.click(screen.getByRole("button", { name: "Показать ещё 10 (из 60)" }));
    await waitFor(() => expect(screen.getAllByTestId(/^deal-card-/)).toHaveLength(60));
  });

  // --- «Все вместе»: свой обработчик drag&drop секции (FunnelSection.handleDragEnd) ---

  it("«Все вместе»: dnd в won ВНУТРИ секции зовёт канонический POST /win (свой путь FunnelSection, не общий handleDragEnd)", async () => {
    const fetchMock = stubWinFetch(200);
    render(
      <DealsWorkspace
        initialStages={stages}
        initialKpis={[]}
        combinedStages={[{ code: "new_clients", title: "Новые клиенты", stages }]}
      />,
    );
    fireEvent.click(screen.getByTestId("dnd-start"));
    fireEvent.click(screen.getByTestId("dnd-end"));
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/sales/deals/1/win",
        expect.objectContaining({ method: "POST" }),
      ),
    );
    expect(api.updateDealStage).not.toHaveBeenCalled();
  });

  it("«Все вместе»: сбой /win внутри секции откатывает карточку и всплывает общим boardMsg-баннером (onError)", async () => {
    const fetchMock = stubWinFetch(500);
    render(
      <DealsWorkspace
        initialStages={stages}
        initialKpis={[]}
        combinedStages={[{ code: "new_clients", title: "Новые клиенты", stages }]}
      />,
    );
    fireEvent.click(screen.getByTestId("dnd-start"));
    fireEvent.click(screen.getByTestId("dnd-end"));
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    expect(await screen.findByText(/Результат закрытия пока не подтверждён/)).toBeInTheDocument();
  });

  // --- П1: развернуть/свернуть вторичные метрики скорборда + восстановление из localStorage ---

  it("«Ещё N показателей» разворачивает вторичные метрики; повторный клик сворачивает", () => {
    const kpis = [
      { id: "ship_plan", label: "Выручка", value: 10, target: 100, percent: 10, icon: "ruble" as const, tone: "blue" as const, money: true },
      { id: "extra_metric", label: "Доп. метрика", value: 5, target: 10, percent: 50, icon: "ruble" as const, tone: "blue" as const },
    ];
    render(<DealsWorkspace initialStages={stages} initialKpis={kpis} />);
    expect(screen.queryByText("Доп. метрика")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Ещё \d+ показателей/ }));
    expect(screen.getByText("Доп. метрика")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Свернуть/ }));
    expect(screen.queryByText("Доп. метрика")).toBeNull();
  });

  // ponytail: восстановление moreKpis из localStorage не тестируем здесь — в этом окружении
  // (Node 22 + vitest/jsdom без --localstorage-file) глобальный `localStorage` недоступен даже
  // как `window.localStorage`; компонент это уже переживает (try/catch), но тест не смог бы
  // реально управлять хранилищем.

  // --- Произвольный месяц (input type=month) + подзаголовок периода ---

  it("выбор произвольного месяца (input[type=month]) зовёт getKpis с period=YYYY-MM и меняет подзаголовок", async () => {
    mock(api.getKpis).mockResolvedValue([]);
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} />);
    fireEvent.change(screen.getByLabelText("Выбрать месяц и год"), { target: { value: "2026-03" } });
    await waitFor(() => expect(api.getKpis).toHaveBeenCalledWith("2026-03"));
    expect(await screen.findByText(/Март 2026 · выбранный месяц/)).toBeInTheDocument();
  });

  // --- ownerId: доска владельца стартует с периода «месяц» ---

  it("с заданным ownerId скорборд стартует с периода «месяц» (не «день»)", () => {
    render(<DealsWorkspace initialStages={stages} initialKpis={[]} ownerId={7} />);
    expect(screen.getByRole("combobox", { name: "Период" })).toHaveValue("month");
  });
});
