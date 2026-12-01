import { beforeEach, describe, expect, it, vi } from "vitest";

const key = "crm-deal-board-return-v1";
const board = "/crm/deals?funnel=new_clients&owner_id=2901";
const selection = {
  dealId: "42", query: "Клиент учебный", view: "list", groupBy: "stage", stuckOnly: false, actFilter: null,
} as const;

function signIn(lastDigit: string) {
  document.cookie = `aios_auth_generation=123e4567-e89b-42d3-a456-42661417400${lastDigit}; Path=/`;
}

async function openDetail() {
  const { rememberDealBoardSelection } = await import("./deal-board-return");
  const url = new URL(rememberDealBoardSelection(new URLSearchParams(board.split("?")[1]), selection), location.origin);
  expect([...url.searchParams.keys()]).toEqual(["boardReturn"]);
  return url.searchParams.get("boardReturn") ?? undefined;
}

describe("контекст возврата в канбан", () => {
  beforeEach(() => {
    vi.resetModules();
    sessionStorage.clear();
    signIn("0");
  });

  it("после перезагрузки восстанавливает только выбранный возврат и удаляет запись", async () => {
    const token = await openDetail();
    vi.resetModules();
    const reloaded = await import("./deal-board-return");
    expect(reloaded.takeDealBoardSelection(board)).toBeNull();
    expect(reloaded.prepareDealBoardReturn("42", token)).toBe(board);
    expect(reloaded.takeDealBoardSelection(board)).toEqual(selection);
    expect(reloaded.takeDealBoardSelection(board)).toBeNull();
    expect(sessionStorage.getItem(key)).toBeNull();
  });

  it("восстанавливает поиск после обновления только в исходной записи истории", async () => {
    const originalUrl = location.href;
    const navigation = { currentEntry: { key: "original-board" } };
    vi.stubGlobal("navigation", navigation);
    try {
      history.replaceState(history.state, "", board);
      const token = await openDetail();
      navigation.currentEntry.key = "opened-directly";
      const current = await import("./deal-board-return");
      expect(current.takeDealBoardSelection(board)).toBeNull();

      vi.resetModules();
      const reloaded = await import("./deal-board-return");
      expect(reloaded.takeDealBoardSelection(board)).toBeNull();
      expect(reloaded.hasEarlyBoardReturn("42", token)).toBe(false);
      navigation.currentEntry.key = "original-board";
      expect(reloaded.hasEarlyBoardReturn("43", token)).toBe(false);
      expect(reloaded.hasEarlyBoardReturn("42", undefined)).toBe(false);
      history.replaceState(history.state, "", "/crm/deals?funnel=repeat_clients");
      expect(reloaded.hasEarlyBoardReturn("42", token)).toBe(false);
      history.replaceState(history.state, "", board);
      expect(reloaded.hasEarlyBoardReturn("42", token)).toBe(true);
      expect(reloaded.takeDealBoardSelection(board)).toEqual(selection);
      expect(reloaded.takeDealBoardSelection(board)).toBeNull();
    } finally {
      vi.unstubAllGlobals();
      history.replaceState(history.state, "", originalUrl);
    }
  });

  it("обычный возврат из другой сделки сбрасывает старый контекст", async () => {
    const current = await import("./deal-board-return");
    current.rememberDealBoardSelection(new URLSearchParams(), selection);
    expect(current.prepareDealBoardReturn("43", undefined)).toBeNull();
    expect(current.takeDealBoardSelection("/crm/deals")).toBeNull();
    expect(sessionStorage.getItem(key)).toBeNull();
  });

  it("после смены авторизации не переносит поиск прежнего пользователя", async () => {
    const token = await openDetail();
    vi.resetModules();
    signIn("1");
    const reloaded = await import("./deal-board-return");
    expect(reloaded.prepareDealBoardReturn("42", token)).toBeNull();
    expect(reloaded.takeDealBoardSelection(board)).toBeNull();
    expect(sessionStorage.getItem(key)).toBeNull();
  });

  it("из новой повторной сделки возвращает исходную карточку", async () => {
    const navigation = await import("./deal-board-return");
    const url = new URL(navigation.rememberDealBoardSelection(
      new URLSearchParams(board.split("?")[1]), selection, "73",
    ), location.origin);
    const token = url.searchParams.get("boardReturn") ?? undefined;
    expect(url.pathname).toBe("/crm/deals/73");
    expect(navigation.repeatOrderSourceOnArrival("42", token)).toBeUndefined();
    expect(navigation.repeatOrderSourceOnArrival("73", token)).toBe("42");
    expect(navigation.prepareDealBoardReturn("73", token)).toBe(board);
    expect(navigation.takeDealBoardSelection(board)).toEqual(selection);
  });

  it("не использует внешний адрес из повреждённой записи", async () => {
    const token = await openDetail();
    const saved = JSON.parse(sessionStorage.getItem(key) ?? "null");
    sessionStorage.setItem(key, JSON.stringify({ ...saved, href: "https://example.test/crm/deals" }));
    vi.resetModules();
    const reloaded = await import("./deal-board-return");
    expect(reloaded.prepareDealBoardReturn("42", token)).toBeNull();
    expect(sessionStorage.getItem(key)).toBeNull();
  });
});
