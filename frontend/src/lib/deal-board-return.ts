import { captureAuthGeneration, isCanonicalAuthGeneration } from "@/lib/auth-generation";

const BOARD_PATH = "/crm/deals";
const BOARD_FILTERS = ["funnel", "priority", "owner", "attn", "owner_id", "starred",
  "invoice_currency", "invoice_from", "invoice_to", "organization_columns"] as const;
const SELECTION_KEY = "crm-deal-board-return-v1";

export interface DealBoardSelection {
  dealId: string;
  query: string;
  view: "board" | "list";
  groupBy: "stage" | "dates";
  stuckOnly: boolean;
  actFilter: "today" | "tomorrow" | null;
}

interface BoardVisit {
  token: string;
  generation: string;
  href: string;
  selection: DealBoardSelection;
  destinationDealId?: string;
  boardEntryKey?: string;
  returning: boolean;
}

let pending: BoardVisit | null = null;

export function dealBoardHref(search: Pick<URLSearchParams, "get">): string {
  const filters = new URLSearchParams();
  for (const key of BOARD_FILTERS) {
    const value = search.get(key);
    if (value !== null) filters.set(key, value);
  }
  const query = filters.toString();
  return query ? `${BOARD_PATH}?${query}` : BOARD_PATH;
}

export function rememberDealBoardSelection(
  search: Pick<URLSearchParams, "get">, selection: DealBoardSelection,
  destinationDealId = selection.dealId,
): string {
  const detailPath = `${BOARD_PATH}/${encodeURIComponent(destinationDealId)}`;
  const generation = captureAuthGeneration();
  if (!generation || typeof globalThis.crypto?.randomUUID !== "function") {
    storeSelection(null);
    return detailPath;
  }
  const token = globalThis.crypto.randomUUID();
  const destination = destinationDealId === selection.dealId ? {} : { destinationDealId };
  const boardEntryKey = window.location.pathname === BOARD_PATH ? currentEntryKey() : undefined;
  storeSelection({ token, generation, href: dealBoardHref(search), selection, ...destination, boardEntryKey, returning: false });
  return `${detailPath}?boardReturn=${token}`;
}

function currentEntryKey(): string | undefined {
  const browser = window as Window & { navigation?: { currentEntry?: { key: string } | null } };
  return browser.navigation?.currentEntry?.key || undefined;
}

function storeSelection(value: BoardVisit | null): void {
  pending = value;
  try {
    if (value) sessionStorage.setItem(SELECTION_KEY, JSON.stringify(value));
    else sessionStorage.removeItem(SELECTION_KEY);
  } catch {
    // Same-document navigation still works if browser storage is unavailable.
  }
}

function restoreSelection(): BoardVisit | null {
  try {
    const raw = sessionStorage.getItem(SELECTION_KEY);
    if (raw === null) return null;
    const visit = JSON.parse(raw) as Partial<BoardVisit> | null;
    const selection = visit?.selection;
    if (
      visit && isCanonicalAuthGeneration(visit.token) && isCanonicalAuthGeneration(visit.generation)
      && typeof visit.href === "string"
      && (visit.href === BOARD_PATH || (
        visit.href.startsWith(`${BOARD_PATH}?`)
        && dealBoardHref(new URLSearchParams(visit.href.slice(BOARD_PATH.length + 1))) === visit.href
      ))
      && typeof visit.returning === "boolean" && selection
      && (visit.destinationDealId === undefined || /^[1-9]\d*$/.test(visit.destinationDealId))
      && (visit.boardEntryKey === undefined || typeof visit.boardEntryKey === "string")
      && typeof selection.dealId === "string" && /^[1-9]\d*$/.test(selection.dealId)
      && typeof selection.query === "string" && (selection.view === "board" || selection.view === "list")
      && (selection.groupBy === "stage" || selection.groupBy === "dates")
      && typeof selection.stuckOnly === "boolean"
      && (selection.actFilter === null || selection.actFilter === "today" || selection.actFilter === "tomorrow")
    ) return visit as BoardVisit;
    storeSelection(null);
  } catch {
    storeSelection(null);
  }
  return null;
}

function currentSelection() {
  const visit = pending ?? restoreSelection();
  if (visit && visit.generation !== captureAuthGeneration()) {
    storeSelection(null);
    return null;
  }
  return visit;
}

export function hasDealBoardReturn(dealId: string, token: string | null): boolean {
  const visit = currentSelection();
  return Boolean(visit && visit.token === token && (visit.destinationDealId ?? visit.selection.dealId) === dealId);
}

export function hasEarlyBoardReturn(dealId: string, token: string | undefined): boolean {
  if (!token || window.location.pathname !== BOARD_PATH) return false;
  const visit = currentSelection();
  return Boolean(visit?.boardEntryKey && currentEntryKey() === visit.boardEntryKey
    && visit.token === token && (visit.destinationDealId ?? visit.selection.dealId) === dealId
    && visit.href === dealBoardHref(new URLSearchParams(window.location.search)));
}

export function repeatOrderSourceOnArrival(dealId: string, token: string | undefined): string | undefined {
  const visit = currentSelection();
  if (visit && visit.token === token && visit.destinationDealId === dealId) return visit.selection.dealId;
}

export function prepareDealBoardReturn(dealId: string, token: string | undefined): string | null {
  const visit = currentSelection();
  if (!visit || token !== visit.token || dealId !== (visit.destinationDealId ?? visit.selection.dealId)) {
    if (visit) storeSelection(null);
    return null;
  }
  storeSelection({ ...visit, returning: true });
  return visit.href;
}

export function takeDealBoardSelection(href: string): DealBoardSelection | null {
  const visit = currentSelection();
  if (!visit || visit.href !== href) return null;
  const fromOriginalEntry = visit.boardEntryKey ? currentEntryKey() === visit.boardEntryKey : Boolean(pending);
  if (!visit.returning && !fromOriginalEntry) return null;
  storeSelection(null);
  return visit.selection;
}
