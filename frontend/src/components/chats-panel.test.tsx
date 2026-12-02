import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("next/link", () => ({
  default: ({ children, href, onClick }: {
    children: React.ReactNode; href: string; onClick?: React.MouseEventHandler<HTMLAnchorElement>;
  }) => (
    <a href={href} onClick={onClick}>{children}</a>
  ),
}));
vi.mock("@/lib/api", () => ({ fetchChats: vi.fn() }));
const navigation = vi.hoisted(() => ({ push: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => navigation }));

import { ChatsPanel as OrganizationChatsPanel, LegacyChatsPanel as ChatsPanel } from "@/components/chats-panel";
import * as api from "@/lib/api";
import { INSTALLATION_STORAGE_KEY } from "@/lib/installation-events";
import { rememberDealBoardSelection } from "@/lib/deal-board-return";
import { openWorkDeal } from "@/lib/sales-work-return";

const active = "11111111-1111-4111-8111-111111111111";
const replacement = "22222222-2222-4222-8222-222222222222";

function chat(deal: number, message_id: number, text: string): api.ChatItem {
  return { deal_id: deal, message_id, number: "CRM-" + deal, company: "Клиент " + deal, last_text: text,
    channel: "email", direction: "in" };
}

const mock = (fn: unknown) => fn as ReturnType<typeof vi.fn>;
const renderChatsPanel = () => render(<ChatsPanel titleId="test-chat-panel-title" />);

beforeEach(() => {
  vi.resetAllMocks();
  const jsdomWindow = (globalThis as typeof globalThis & { jsdom: { window: Window } }).jsdom.window;
  vi.stubGlobal("localStorage", jsdomWindow.localStorage);
  jsdomWindow.localStorage.removeItem(INSTALLATION_STORAGE_KEY);
  sessionStorage.clear();
  window.history.replaceState(null, "", "/");
  document.cookie = "aios_auth_generation=" + active + "; Path=/";
});
afterEach(() => vi.unstubAllGlobals());

describe("Панель чатов юрлица", () => {
  const org = { id: 1, name: "Учебное юрлицо", unp: "100000001" };
  const json = (data: object) => Response.json(data);

  it("shows a retry on organization failure and uses the legacy feed only for a valid legacy organization", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(new Response(null, { status: 503 }))
      .mockResolvedValueOnce(json({ configuration: "AIOS_SELLER_UNP", organization: org })));
    mock(api.fetchChats).mockResolvedValue([]);
    render(<OrganizationChatsPanel titleId="org-chat" />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Юрлицо установки не настроено или сервис недоступен");
    expect(api.fetchChats).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Повторить загрузку чатов" }));
    await waitFor(() => expect(api.fetchChats).toHaveBeenCalledOnce());
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("keeps the open discussion and draft visible while its list refreshes", async () => {
    const thread = () => json({ rows: [{ id: 23, name: "Учебный директор", deal_id: 7, number: "CRM-7",
      message_id: 17, snippet: "Подтверждена выдача", unread: 0, created_at: "2026-11-28T10:00:00Z" }], next_cursor: null });
    let finishInitial!: (response: Response) => void;
    let finishRefresh!: (response: Response) => void;
    const lists = vi.fn()
      .mockReturnValueOnce(new Promise(resolve => { finishInitial = resolve; }))
      .mockReturnValueOnce(new Promise(resolve => { finishRefresh = resolve; }));
    vi.stubGlobal("fetch", vi.fn((path: string) => {
      const url = new URL(path, "http://localhost");
      if (url.pathname.endsWith("instance-organization"))
        return Promise.resolve(json({ configuration: "platform_settings", organization: org, revision: 1 }));
      if (url.pathname.endsWith("preferences")) return Promise.resolve(json({ split_groups: true }));
      if (url.pathname.endsWith("staff-chats/23")) return Promise.resolve(json({
        viewer_id: 10, name: "Учебный директор", deal_id: 7, more_before: false, more_after: false,
        messages: [{ id: 17, sender_id: 20, text: "Подтверждена выдача", created_at: "2026-11-28T10:00:00Z" }],
      }));
      if (url.pathname.endsWith("staff-chats")) return lists();
      return Promise.reject(new Error("Unexpected chat request"));
    }));
    mock(api.fetchChats).mockResolvedValue([]);
    render(<OrganizationChatsPanel titleId="org-chat" />);
    const open = await screen.findByRole("button", { name: "Раскрыть панель чатов" });
    const rail = open.parentElement!;
    fireEvent.click(open);
    fireEvent.pointerLeave(rail);
    expect(await screen.findByText("Загрузка списка чатов…")).toBeInTheDocument();
    await waitFor(() => expect(lists).toHaveBeenCalledTimes(1));
    await act(async () => finishInitial(thread()));
    fireEvent.click(await screen.findByRole("button", { name: /Учебный директор/ }));
    const conversation = within(await screen.findByRole("region", { name: "Переписка с Учебный директор" }));
    expect(await conversation.findByText("Подтверждена выдача")).toBeInTheDocument();
    const reply = conversation.getByRole("textbox", { name: /Ваш ответ/ });
    fireEvent.change(reply, { target: { value: "Черновик ответа" } });
    fireEvent.focus(window);
    await waitFor(() => expect(lists).toHaveBeenCalledTimes(2));
    expect(screen.queryByText(/Загрузка (списка чатов|переписки)/)).not.toBeInTheDocument();
    expect(conversation.getByText("Подтверждена выдача")).toBeVisible();
    expect(conversation.getByRole("link", { name: "Открыть сделку 360" })).toHaveAttribute("href", "/crm/deals/7");
    expect(reply).toHaveValue("Черновик ответа");
    await act(async () => finishRefresh(thread()));
    expect(reply).toHaveValue("Черновик ответа");
  });

  it("keeps the first reply field mounted when a new discussion appears in the refreshed list", async () => {
    let finishRefresh!: (response: Response) => void;
    const refreshedList = new Promise<Response>(resolve => { finishRefresh = resolve; });
    const lists = vi.fn().mockResolvedValueOnce(json({ rows: [], next_cursor: null })).mockReturnValue(refreshedList);
    mock(api.fetchChats).mockResolvedValue([]);
    vi.stubGlobal("fetch", vi.fn((path: string, options?: RequestInit) => {
      const { pathname } = new URL(path, "http://localhost");
      if (pathname.endsWith("instance-organization"))
        return Promise.resolve(json({ configuration: "platform_settings", organization: org, revision: 1 }));
      if (pathname.endsWith("preferences")) return Promise.resolve(json({ split_groups: true }));
      if (pathname.endsWith("employees")) return Promise.resolve(json([{ id: 20, name: "Учебный директор" }]));
      if (pathname.endsWith("staff-chats/23")) return Promise.resolve(json({
        viewer_id: 10, name: "Учебный директор", deal_id: null, more_before: false, more_after: false, messages: [],
      }));
      if (pathname.endsWith("staff-chats"))
        return options?.method === "POST"
          ? Promise.resolve(json({ id: 23, name: "Учебный директор", deal_id: null }))
          : lists();
      return Promise.reject(new Error("Unexpected chat request"));
    }));

    render(<OrganizationChatsPanel titleId="new-staff-thread" />);
    fireEvent.click(await screen.findByRole("button", { name: "Раскрыть панель чатов" }));
    await screen.findByText("Диалогов пока нет");
    fireEvent.click(screen.getByRole("button", { name: "Написать сотруднику" }));
    await screen.findByRole("option", { name: "Учебный директор" });
    fireEvent.change(screen.getByRole("combobox", { name: "Сотрудник" }), { target: { value: "20" } });
    fireEvent.click(screen.getByRole("button", { name: "Открыть", exact: true }));
    const reply = await screen.findByRole("textbox", { name: /Ваш ответ/ });
    fireEvent.change(reply, { target: { value: "Первое сообщение" } });
    reply.focus();
    await waitFor(() => expect(lists).toHaveBeenCalledTimes(2));

    await act(async () => finishRefresh(json({ rows: [{
      id: 23, name: "Учебный директор", deal_id: null, message_id: null, snippet: "", unread: 0,
    }], next_cursor: null })));
    expect(screen.getByRole("textbox", { name: /Ваш ответ/ })).toBe(reply);
    expect(reply).toHaveFocus();
    expect(reply).toHaveValue("Первое сообщение");
    expect(screen.getByRole("button", { name: "Отправить сотруднику" })).toBeEnabled();
  });

  it("discards a stale second page after switching A → B → A and keeps results when adding a space", async () => {
    let releasePage!: (response: Response) => void;
    let staleSignal: AbortSignal | undefined;
    let currentRequests = 0;
    const results = (name: string, next_cursor: string | null) => json({
      rows: [{ deal_id: 7, number: "CRM-7", company: name, channel: "email",
        message_id: 1, created_at: "2026-11-22", snippet: "Текст", message_matches: 1 }],
      next_cursor,
    });
    vi.stubGlobal("fetch", vi.fn((path: string, options?: RequestInit) => {
      const url = new URL(path, "http://localhost");
      if (url.pathname.endsWith("instance-organization")) {
        return Promise.resolve(json({ configuration: "platform_settings", organization: org, revision: 1 }));
      }
      if (url.pathname.endsWith("preferences")) return Promise.resolve(json({ split_groups: true }));
      if (url.pathname.endsWith("staff-chats")) return Promise.resolve(json({ rows: [], next_cursor: null }));
      if (url.searchParams.has("cursor")) {
        staleSignal = options?.signal ?? undefined;
        return new Promise(resolve => { releasePage = resolve; });
      }
      if (url.searchParams.get("q") === "Б") return Promise.resolve(results("Клиент Б", null));
      currentRequests++;
      return Promise.resolve(results(currentRequests === 1 ? "Первый ответ А" : "Актуальный ответ А",
        currentRequests === 1 ? "earlier" : null));
    }));
    mock(api.fetchChats).mockResolvedValue([]);
    render(<OrganizationChatsPanel titleId="org-chat" />);
    fireEvent.click(await screen.findByRole("button", { name: "Раскрыть панель чатов" }));
    const query = screen.getByRole("searchbox");
    fireEvent.change(query, { target: { value: "А" } });
    expect(await screen.findByText("Первый ответ А")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Показать ещё" }));
    fireEvent.change(query, { target: { value: "Б" } });
    expect(await screen.findByText("Клиент Б")).toBeInTheDocument();
    fireEvent.change(query, { target: { value: "А" } });
    expect(await screen.findByText("Актуальный ответ А")).toBeInTheDocument();
    expect(staleSignal?.aborted).toBe(true);
    await act(async () => releasePage(results("Запоздалый ответ А", null)));
    expect(screen.queryByText("Запоздалый ответ А")).not.toBeInTheDocument();
    fireEvent.change(query, { target: { value: "А " } });
    expect(screen.getByText("Актуальный ответ А")).toBeInTheDocument();
    expect(currentRequests).toBe(2);
  });
});

describe("ChatsPanel (Лента)", () => {
  it("uses distinct stable accessible title IDs for rail and compact dialog", () => {
    mock(api.fetchChats).mockResolvedValue([]);
    const { container } = render(<>
      <ChatsPanel titleId="crm-chat-rail-title" />
      <ChatsPanel compact titleId="crm-chat-dialog-title" />
    </>);
    expect(container.querySelector("#crm-chat-rail-title")).toBeInTheDocument();
    expect(container.querySelector("#crm-chat-dialog-title")).toBeInTheDocument();
    expect(container.querySelector("dialog")).toHaveAttribute("aria-labelledby", "crm-chat-dialog-title");
  });

  it("рендерит список диалогов из API", async () => {
    mock(api.fetchChats).mockResolvedValue([
      { deal_id: 5, number: "CRM-5", company: "ООО Чат", last_text: "Уточните сроки", channel: "whatsapp", direction: "in" },
    ]);
    renderChatsPanel();
    expect(await screen.findByText("ООО Чат")).toBeInTheDocument();
    expect(screen.getByText(/Уточните сроки/)).toBeInTheDocument();
    expect(screen.getByText("CRM-5")).toBeInTheDocument();
  });

  it("opens the exact previewed message inside the same open deal", async () => {
    mock(api.fetchChats).mockResolvedValue([chat(8, 31, "Точная строка")]);
    window.history.replaceState(null, "", "/crm/deals/8?boardReturn=preserved#crm-message-12");
    const { container } = renderChatsPanel();
    await screen.findByText("Точная строка", { exact: false });
    const row = container.querySelector('a[href="/crm/deals/8#crm-message-31"]')!;
    expect(row).toBeInTheDocument();
    fireEvent.click(row);
    expect(window.location.hash).toBe("#crm-message-31");
    expect(window.location.search).toBe("?boardReturn=preserved");
  });

  it.each(["board", "work"] as const)("keeps the original %s return across deal messages", async (from) => {
    const href = from === "board"
      ? rememberDealBoardSelection(new URLSearchParams("funnel=repeat_clients"),
        { dealId: "8", query: "Клиент", view: "list", groupBy: "stage", stuckOnly: false, actFilter: null })
      : openWorkDeal({ dealId: 8, view: "planned", page: 3, search: "Клиент" })!;
    const tokenName = from + "Return";
    const token = new URL(href, location.origin).searchParams.get(tokenName);
    window.history.replaceState(null, "", href);
    mock(api.fetchChats).mockResolvedValue([chat(9, 31, "Другая сделка"), chat(10, 44, "Следующая сделка")]);
    renderChatsPanel();
    fireEvent.click((await screen.findByText(/Другая сделка/)).closest("a")!);
    const forwarded = `/crm/deals/9?${tokenName}=${token}&returnDeal=8#crm-message-31`;
    expect(navigation.push).toHaveBeenLastCalledWith(forwarded);
    window.history.replaceState(null, "", forwarded);
    fireEvent.click(screen.getByText(/Следующая сделка/).closest("a")!);
    expect(navigation.push).toHaveBeenLastCalledWith(`/crm/deals/10?${tokenName}=${token}&returnDeal=8#crm-message-44`);
  });

  it("does not forward a work token from a different sign-in or a wrong source", async () => {
    const href = openWorkDeal({ dealId: 8, view: "todo", page: 2, search: "Исходная очередь" })!;
    const token = new URL(href, location.origin).searchParams.get("workReturn");
    window.history.replaceState(null, "", `/crm/deals/8?workReturn=${token}&returnDeal=99`);
    mock(api.fetchChats).mockResolvedValue([chat(9, 31, "Другая сделка")]);
    renderChatsPanel();
    const target = (await screen.findByText(/Другая сделка/)).closest("a")!;
    const cancelBrowserNavigation = (event: MouseEvent) => event.preventDefault();
    window.addEventListener("click", cancelBrowserNavigation);
    try {
      fireEvent.click(target);
      window.history.replaceState(null, "", href);
      document.cookie = "aios_auth_generation=" + replacement + "; Path=/";
      fireEvent.click(target);
      expect(navigation.push).not.toHaveBeenCalled();
    } finally {
      window.removeEventListener("click", cancelBrowserNavigation);
    }
  });

  it("clears old feed on login change and ignores the result of an older request", async () => {
    let oldRead!: (rows: api.ChatItem[]) => void;
    let freshRead!: (rows: api.ChatItem[]) => void;
    mock(api.fetchChats).mockResolvedValueOnce([chat(8, 31, "Прежний диалог")])
      .mockReturnValueOnce(new Promise(resolve => { oldRead = resolve; }))
      .mockReturnValueOnce(new Promise(resolve => { freshRead = resolve; }));
    renderChatsPanel();
    expect(await screen.findByText("Прежний диалог", { exact: false })).toBeInTheDocument();
    fireEvent.focus(window);
    document.cookie = "aios_auth_generation=" + replacement + "; Path=/";
    fireEvent(document, new Event("visibilitychange"));
    expect(screen.queryByText("Прежний диалог", { exact: false })).not.toBeInTheDocument();
    await act(async () => oldRead([chat(8, 32, "Устаревший ответ")]));
    expect(screen.queryByText("Устаревший ответ", { exact: false })).not.toBeInTheDocument();
    await act(async () => freshRead([chat(9, 44, "Мой диалог")]));
    expect(await screen.findByText("Мой диалог", { exact: false })).toBeInTheDocument();
  });

  it("показывает пустое состояние без диалогов", async () => {
    mock(api.fetchChats).mockResolvedValue([]);
    renderChatsPanel();
    expect(await screen.findByText("Диалогов пока нет")).toBeInTheDocument();
  });

  it("рендерит аватарку контрагента (инициалы) в свёрнутой рейке", async () => {
    mock(api.fetchChats).mockResolvedValue([
      { deal_id: 7, number: "CRM-7", company: "ООО Чат", last_text: "Привет", channel: "tg", direction: "in" },
    ]);
    renderChatsPanel();
    // Свёрнутая рейка всегда показывает аватарку — инициалы видны без раскрытия.
    expect(await screen.findByText("ОЧ")).toBeInTheDocument();
  });

  it("показывает красный бейдж непрочитанных, когда unread > 0", async () => {
    mock(api.fetchChats).mockResolvedValue([
      { deal_id: 8, number: "CRM-8", company: "Гамма", last_text: "?", channel: "wa", direction: "in", unread: 3 },
    ]);
    renderChatsPanel();
    const badge = await screen.findByTitle("Непрочитанных: 3");
    expect(badge).toBeInTheDocument();
    expect(badge).toHaveTextContent("3");
  });

  it("не показывает бейдж, когда поле unread отсутствует", async () => {
    mock(api.fetchChats).mockResolvedValue([
      { deal_id: 9, number: "CRM-9", company: "ООО Дельта", last_text: "ok", channel: "wa", direction: "out" },
    ]);
    renderChatsPanel();
    await screen.findByText("ОД");
    expect(screen.queryByTitle(/Непрочитанных/)).not.toBeInTheDocument();
  });
});

describe("CHAT_LOAD_240: truthful conversation loading", () => {
  it("shows loading until a successful empty response arrives", async () => {
    let finish!: (items: []) => void;
    mock(api.fetchChats).mockReturnValue(new Promise((resolve) => { finish = resolve; }));
    renderChatsPanel();
    expect(screen.getByText("Загрузка диалогов…")).toBeInTheDocument();
    expect(screen.queryByText("Диалогов пока нет")).not.toBeInTheDocument();
    await act(async () => { finish([]); });
    expect(await screen.findByText("Диалогов пока нет")).toBeInTheDocument();
  });

  it("shows a failure instead of an empty list for an unavailable response", async () => {
    mock(api.fetchChats).mockResolvedValue(null);
    renderChatsPanel();
    expect(await screen.findByRole("alert")).toHaveTextContent("Не удалось загрузить диалоги");
    expect(screen.queryByText("Диалогов пока нет")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Повторить загрузку диалогов" })).toBeEnabled();
    expect(api.fetchChats).toHaveBeenCalledTimes(1);
  });

  it("contains an unexpected request rejection in the failure state", async () => {
    mock(api.fetchChats).mockRejectedValue(new Error("synthetic network failure"));
    renderChatsPanel();
    expect(await screen.findByRole("alert")).toHaveTextContent("Не удалось загрузить диалоги");
    expect(screen.queryByText("Диалогов пока нет")).not.toBeInTheDocument();
  });

  it("retries only on request and shows the returned conversations", async () => {
    let finish!: (items: api.ChatItem[]) => void;
    mock(api.fetchChats).mockResolvedValueOnce(null).mockImplementationOnce(
      () => new Promise((resolve) => { finish = resolve; }),
    );
    renderChatsPanel();
    fireEvent.click(await screen.findByRole("button", { name: "Повторить загрузку диалогов" }));
    expect(screen.getByText("Загрузка диалогов…")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByText("Диалогов пока нет")).not.toBeInTheDocument();
    await act(async () => { finish([
      { deal_id: 24, number: "CRM-24", company: "Тестовый клиент", last_text: "Ответ", channel: "tg", direction: "in", unread: 2 },
    ]); });
    expect(await screen.findByText("Тестовый клиент")).toBeInTheDocument();
    expect(screen.getByTitle("Непрочитанных: 2")).toBeInTheDocument();
    expect(api.fetchChats).toHaveBeenCalledTimes(2);
  });
});
