import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const historyMock = vi.hoisted(() => ({ fetch: vi.fn(), book: "0:0" }));
vi.mock("@/lib/api", () => ({
  fetchMessages: async (dealId: string, readBook?: (book: string) => void) => {
    const book = historyMock.book;
    const messages = await historyMock.fetch(dealId);
    readBook?.(book);
    return messages;
  },
  sendMessage: vi.fn(),
  aiDraftReply: vi.fn(),
}));

import { DealMessages } from "@/components/deal-messages";
import * as api from "@/lib/api";
import { INSTALLATION_CHANGED, INSTALLATION_STORAGE_KEY } from "@/lib/installation-events";

const mock = (fn: unknown) => fn as ReturnType<typeof vi.fn>;

const session = "eecccccc-1111-4111-8111-aaaaaaaaaaaa";
const otherSession = "aaeeeeee-2222-4222-8222-cccccccccccc";

beforeEach(() => {
  vi.resetAllMocks();
  historyMock.book = "0:0";
  const jsdomWindow = (globalThis as typeof globalThis & { jsdom: { window: Window } }).jsdom.window;
  vi.stubGlobal("localStorage", jsdomWindow.localStorage);
  jsdomWindow.localStorage.removeItem(INSTALLATION_STORAGE_KEY);
  sessionStorage.clear();
  document.cookie = `aios_auth_generation=${session}; Path=/`;
  window.history.replaceState(null, "", "/");
});

afterEach(() => vi.unstubAllGlobals());

describe("DealMessages (история общения)", () => {
  it("separates history and drafts when the active organization changes", async () => {
    mock(historyMock.fetch).mockResolvedValueOnce([
      { id: 12, channel: "email", direction: "in", author: "Клиент", text: "Сообщение из первого юрлица",
        created_at: "2026-07-03T10:00" },
    ]).mockResolvedValue([]);
    historyMock.book = "1:1";
    const first = render(<DealMessages dealId="16" />);
    expect(await screen.findByText("Сообщение из первого юрлица")).toBeInTheDocument();
    fireEvent.change(screen.getByPlaceholderText("Написать сообщение..."), { target: { value: "Черновик первого" } });
    historyMock.book = "2:2";
    fireEvent(window, new Event(INSTALLATION_CHANGED));
    expect(screen.queryByText("Сообщение из первого юрлица")).not.toBeInTheDocument();
    expect(screen.getByPlaceholderText("Написать сообщение...")).toHaveValue("");
    expect(screen.getByText("Сеанс изменился. Откройте сделку заново.")).toBeInTheDocument();
    first.unmount();

    const second = render(<DealMessages dealId="16" />);
    await screen.findByText("Переписки пока нет");
    expect(screen.getByPlaceholderText("Написать сообщение...")).toHaveValue("");
    fireEvent.change(screen.getByPlaceholderText("Написать сообщение..."), { target: { value: "Черновик второго" } });
    second.unmount();

    historyMock.book = "1:1";
    render(<DealMessages dealId="16" />);
    await screen.findByText("Переписки пока нет");
    expect(screen.getByPlaceholderText("Написать сообщение...")).toHaveValue("Черновик первого");
  });

  it("clears prior history on focus when the server book changed without a browser marker", async () => {
    historyMock.book = "1:1";
    historyMock.fetch.mockResolvedValueOnce([
      { id: 21, channel: "email", direction: "in", author: "Клиент", text: "Данные первого юрлица",
        created_at: "2026-07-03T10:00" },
    ]).mockResolvedValueOnce([]);
    render(<DealMessages dealId="24" />);
    expect(await screen.findByText("Данные первого юрлица")).toBeInTheDocument();
    fireEvent.change(screen.getByPlaceholderText("Написать сообщение..."), { target: { value: "Личный черновик" } });
    historyMock.book = "2:2";
    fireEvent.focus(window);
    expect(await screen.findByRole("alert")).toHaveTextContent("Сеанс изменился");
    expect(screen.queryByText("Данные первого юрлица")).not.toBeInTheDocument();
    expect(screen.getByPlaceholderText("Написать сообщение...")).toHaveValue("");
    expect(screen.getByRole("button", { name: "Сохранить запись в историю" })).toBeDisabled();
  });
  it("opens the exact message from a link after asynchronous history loads", async () => {
    window.history.replaceState(null, "", "/#crm-message-28");
    let finish!: (messages: api.DealMsg[]) => void;
    mock(historyMock.fetch).mockReturnValue(new Promise(resolve => { finish = resolve; }));
    render(<DealMessages dealId="2" />);
    expect(screen.getByRole("status")).toHaveTextContent("Загрузка истории");
    await act(async () => finish([
      { id: 28, channel: "email", direction: "in", author: "Клиент", text: "Оригинал накладной", created_at: "2026-06-02T14:00" },
      { id: 30, channel: "email", direction: "out", author: "Продавец", text: "Последний ответ", created_at: "2026-06-02T14:05" },
    ]));
    expect(screen.getByText("Оригинал накладной").closest("#crm-message-28")).toHaveFocus();
    window.history.replaceState(null, "", "/#crm-message-30");
    fireEvent(window, new Event("hashchange"));
    expect(screen.getByText("Последний ответ").closest("#crm-message-30")).toHaveFocus();
    document.cookie = `aios_auth_generation=${otherSession}; Path=/`;
    window.history.replaceState(null, "", "/#crm-message-28");
    fireEvent(window, new Event("hashchange"));
    expect(screen.getByText("Оригинал накладной").closest("#crm-message-28")).not.toHaveFocus();
  });

  it("показывает пустое состояние, когда переписки нет", async () => {
    mock(historyMock.fetch).mockResolvedValue([]);
    render(<DealMessages dealId="1" />);
    expect(await screen.findByText("Переписки пока нет")).toBeInTheDocument();
    expect(screen.getByText(/Клиенту сообщение не отправляется/)).toBeInTheDocument();
  });

  it.each(["false", "rejection"])("при %s сохраняет текст и позволяет повторить запись", async (failure) => {
    vi.mocked(historyMock.fetch).mockResolvedValue([]);
    if (failure === "false") vi.mocked(api.sendMessage).mockResolvedValueOnce(false);
    else vi.mocked(api.sendMessage).mockRejectedValueOnce(new Error("offline"));
    vi.mocked(api.sendMessage).mockResolvedValueOnce(true);
    render(<DealMessages dealId="1" />);
    await screen.findByText("Переписки пока нет");
    const input = screen.getByPlaceholderText("Написать сообщение...");
    fireEvent.change(input, { target: { value: "Согласовали доставку" } });
    fireEvent.click(screen.getByRole("button", { name: "Сохранить запись в историю" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Не удалось сохранить запись");
    expect(input).toHaveValue("Согласовали доставку");
    const save = screen.getByRole("button", { name: "Сохранить запись в историю" });
    expect(save).toBeEnabled();
    fireEvent.click(save);
    await waitFor(() => expect(input).toHaveValue(""));
    expect(api.sendMessage).toHaveBeenCalledTimes(2);
    expect(vi.mocked(api.sendMessage).mock.calls[0][3]).toEqual(expect.any(String));
    expect(vi.mocked(api.sendMessage).mock.calls[1][3]).toBe(vi.mocked(api.sendMessage).mock.calls[0][3]);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("повторный Enter во время сохранения не создаёт вторую запись", async () => {
    vi.mocked(historyMock.fetch).mockResolvedValue([]);
    let finish!: (value: boolean) => void;
    vi.mocked(api.sendMessage).mockReturnValue(new Promise(resolve => { finish = resolve; }));
    render(<DealMessages dealId="1" />);
    await screen.findByText("Переписки пока нет");
    const input = screen.getByPlaceholderText("Написать сообщение...");
    fireEvent.change(input, { target: { value: "Подтверждение" } });
    fireEvent.keyDown(input, { key: "Enter" });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(api.sendMessage).toHaveBeenCalledTimes(1);
    finish(true);
    await waitFor(() => expect(input).toHaveValue(""));
  });

  it("рендерит загруженные сообщения по каналам", async () => {
    mock(historyMock.fetch).mockResolvedValue([
      { id: 1, channel: "whatsapp", direction: "in", author: "Клиент", text: "Когда отгрузка?", created_at: "2026-06-02T14:00" },
    ]);
    render(<DealMessages dealId="2" />);
    expect(await screen.findByText("Когда отгрузка?")).toBeInTheDocument();
    expect(screen.getByText("Клиент")).toBeInTheDocument();
    expect(screen.getAllByText(/WhatsApp/).length).toBeGreaterThan(0);
  });

  it("сохраняет запись по Enter", async () => {
    mock(historyMock.fetch).mockResolvedValue([]);
    mock(api.sendMessage).mockResolvedValue(true);
    render(<DealMessages dealId="3" />);
    await screen.findByText("Переписки пока нет");

    const input = screen.getByPlaceholderText("Написать сообщение...");
    fireEvent.change(input, { target: { value: "Здравствуйте" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => expect(api.sendMessage).toHaveBeenCalledWith("3", "whatsapp", "Здравствуйте", expect.any(String), "0:0"));
  });

  it("AI-черновик подставляется в поле ввода", async () => {
    mock(historyMock.fetch).mockResolvedValue([]);
    mock(api.aiDraftReply).mockResolvedValue("Черновик ответа клиенту");
    render(<DealMessages dealId="4" />);
    await screen.findByText("Переписки пока нет");

    fireEvent.click(screen.getByText(/AI-черновик ответа/));
    await waitFor(() => expect(api.aiDraftReply).toHaveBeenCalledWith("4"));
    const input = screen.getByPlaceholderText("Написать сообщение...") as HTMLInputElement;
    await waitFor(() => expect(input.value).toBe("Черновик ответа клиенту"));
  });

  it("показывает заглушку, если AI вернул null", async () => {
    mock(historyMock.fetch).mockResolvedValue([]);
    mock(api.aiDraftReply).mockResolvedValue(null);
    render(<DealMessages dealId="5" />);
    await screen.findByText("Переписки пока нет");
    fireEvent.click(screen.getByText(/AI-черновик ответа/));
    expect(await screen.findByText(/AI-слой выключен/)).toBeInTheDocument();
  });

  it("сохраняет выбранный канал записи", async () => {
    mock(historyMock.fetch).mockResolvedValue([]);
    mock(api.sendMessage).mockResolvedValue(true);
    render(<DealMessages dealId="6" />);
    await screen.findByText("Переписки пока нет");
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "telegram" } });
    const input = screen.getByPlaceholderText("Написать сообщение...");
    fireEvent.change(input, { target: { value: "Привет" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(api.sendMessage).toHaveBeenCalledWith("6", "telegram", "Привет", expect.any(String), "0:0"));
  });

  it("distinguishes failed history from empty and retries", async () => {
    vi.mocked(historyMock.fetch).mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce([]);
    render(<DealMessages dealId="1" />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Не удалось загрузить историю");
    expect(screen.queryByText("Переписки пока нет")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Повторить загрузку истории" }));
    expect(await screen.findByText("Переписки пока нет")).toBeInTheDocument();
  });

  it("does not show a late history or AI draft from the previous deal", async () => {
    let finish!: (rows: api.DealMsg[]) => void;
    let draft!: (text: string) => void;
    historyMock.fetch.mockResolvedValueOnce([])
      .mockReturnValueOnce(new Promise((resolve) => { finish = resolve; })).mockResolvedValueOnce([]);
    vi.mocked(api.aiDraftReply).mockReturnValueOnce(new Promise((resolve) => { draft = resolve; }));
    const view = render(<DealMessages dealId="1" />);
    await screen.findByText("Переписки пока нет");
    fireEvent.click(screen.getByRole("button", { name: /AI-черновик/ }));
    fireEvent.focus(window);
    view.rerender(<DealMessages dealId="2" />);
    await screen.findByText("Переписки пока нет");
    await act(async () => {
      finish([{id:1,channel:"phone",direction:"in",author:"Old",text:"Foreign history",created_at:"2026-09-13T10:00:00Z"}]);
      draft("Old AI draft");
    });
    expect(screen.queryByText("Foreign history")).not.toBeInTheDocument();
    expect(screen.getByPlaceholderText("Написать сообщение...")).toHaveValue("");
  });

  it("changes the replay key after the user edits failed input", async () => {
    vi.mocked(historyMock.fetch).mockResolvedValue([]);
    vi.mocked(api.sendMessage).mockResolvedValue(false);
    render(<DealMessages dealId="1" />);
    await screen.findByText("Переписки пока нет");
    const input = screen.getByPlaceholderText("Написать сообщение...");
    fireEvent.change(input, {target:{value:"First"}});
    fireEvent.keyDown(input,{key:"Enter"});
    await screen.findByRole("alert");
    const first = vi.mocked(api.sendMessage).mock.calls[0][3];
    fireEvent.change(input,{target:{value:"Changed"}});
    fireEvent.keyDown(input,{key:"Enter"});
    await waitFor(() => expect(api.sendMessage).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.sendMessage).mock.calls[1][3]).not.toBe(first);
  });

  it("restores the exact deal draft and replay key after returning to the card", async () => {
    vi.mocked(historyMock.fetch).mockResolvedValue([]);
    vi.mocked(api.sendMessage).mockResolvedValueOnce(false).mockResolvedValueOnce(true);
    const view = render(<DealMessages dealId="11" />);
    await screen.findByText("Переписки пока нет");
    const input = () => screen.getByPlaceholderText("Написать сообщение...");
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "telegram" } });
    fireEvent.change(input(), { target: { value: "Первый черновик" } });
    fireEvent.keyDown(input(), { key: "Enter" });
    await screen.findByRole("alert");
    const original = vi.mocked(api.sendMessage).mock.calls[0];
    view.rerender(<DealMessages dealId="12" />);
    await screen.findByText("Переписки пока нет");
    expect(input()).toHaveValue("");
    fireEvent.change(input(), { target: { value: "Второй черновик" } });
    view.rerender(<DealMessages dealId="11" />);
    await screen.findByText("Переписки пока нет");
    expect(input()).toHaveValue("Первый черновик");
    expect(screen.getByRole("combobox")).toHaveValue("telegram");
    fireEvent.keyDown(input(), { key: "Enter" });
    await waitFor(() => expect(input()).toHaveValue(""));
    expect(vi.mocked(api.sendMessage).mock.calls[1]).toEqual(original);
    view.rerender(<DealMessages dealId="12" />);
    await screen.findByText("Переписки пока нет");
    expect(input()).toHaveValue("Второй черновик");
    view.rerender(<DealMessages dealId="11" />);
    await screen.findByText("Переписки пока нет");
    expect(input()).toHaveValue("");
  });

  it("does not restore or send a draft after the login generation changes", async () => {
    vi.mocked(historyMock.fetch).mockResolvedValue([]);
    const first = render(<DealMessages dealId="13" />);
    await screen.findByText("Переписки пока нет");
    const input = screen.getByPlaceholderText("Написать сообщение...");
    fireEvent.change(input, { target: { value: "Запись предыдущего сотрудника" } });
    document.cookie = `aios_auth_generation=${otherSession}; Path=/`;
    fireEvent.keyDown(input, { key: "Enter" });
    expect(api.sendMessage).not.toHaveBeenCalled();
    first.unmount();
    render(<DealMessages dealId="13" />);
    await screen.findByText("Переписки пока нет");
    expect(screen.getByPlaceholderText("Написать сообщение...")).toHaveValue("");
  });

  it("clears visible history and the draft when returning after a login change", async () => {
    vi.mocked(historyMock.fetch).mockResolvedValue([
      { id: 1, channel: "email", direction: "out", author: "Manager", text: "Previous history", created_at: "2026-09-03T10:00" },
    ]);
    render(<DealMessages dealId="15" />);
    await screen.findByText("Previous history");
    const input = screen.getByPlaceholderText("Написать сообщение...");
    fireEvent.change(input, { target: { value: "Previous draft" } });
    document.cookie = `aios_auth_generation=${otherSession}; Path=/`;
    fireEvent.focus(window);
    expect(input).toHaveValue("");
    expect(screen.queryByText("Previous history")).not.toBeInTheDocument();
    expect(await screen.findByRole("alert")).toHaveTextContent("Сеанс изменился");
  });

  it("keeps the retry key when editing only surrounding whitespace", async () => {
    vi.mocked(historyMock.fetch).mockResolvedValue([]);
    vi.mocked(api.sendMessage).mockResolvedValueOnce(false).mockResolvedValueOnce(true);
    render(<DealMessages dealId="16" />);
    await screen.findByText("Переписки пока нет");
    const input = screen.getByPlaceholderText("Написать сообщение...");
    fireEvent.change(input, { target: { value: "Та же запись" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await screen.findByRole("alert");
    fireEvent.change(input, { target: { value: "  Та же запись  " } });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(input).toHaveValue(""));
    expect(vi.mocked(api.sendMessage).mock.calls[1]).toEqual(vi.mocked(api.sendMessage).mock.calls[0]);
  });

  it("retains text and sends no record when the tab cannot save the retry key", async () => {
    vi.mocked(historyMock.fetch).mockResolvedValue([]);
    vi.mocked(api.sendMessage).mockResolvedValue(true);
    const view = render(<DealMessages dealId="14" />);
    await screen.findByText("Переписки пока нет");
    const input = () => screen.getByPlaceholderText("Написать сообщение...");
    fireEvent.change(input(), { target: { value: "Сохранённый черновик" } });
    const storage = sessionStorage;
    vi.stubGlobal("sessionStorage", {
      getItem: storage.getItem.bind(storage),
      removeItem: storage.removeItem.bind(storage),
      setItem: () => { throw new DOMException("Storage quota", "QuotaExceededError"); },
    });
    try {
      fireEvent.keyDown(input(), { key: "Enter" });
      expect(screen.getByRole("alert")).toHaveTextContent("Не удалось сохранить черновик");
      expect(api.sendMessage).not.toHaveBeenCalled();
      expect(input()).toHaveValue("Сохранённый черновик");
    } finally {
      vi.unstubAllGlobals();
    }
    view.unmount();
    render(<DealMessages dealId="14" />);
    await screen.findByText("Переписки пока нет");
    expect(input()).toHaveValue("Сохранённый черновик");
    fireEvent.keyDown(input(), { key: "Enter" });
    await waitFor(() => expect(input()).toHaveValue(""));
    expect(api.sendMessage).toHaveBeenCalledTimes(1);
  });
});
