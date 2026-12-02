import { fetchChats } from "@/lib/api";

export type ChatRow = {
  kind: "customer" | "staff";
  id: number;
  name: string;
  number?: string | null;
  dealId: number | null;
  channel: string;
  snippet: string;
  messageId: number | null;
  unread: number;
  matches?: number;
  createdAt?: string | null;
};
export type StaffMessage = { id: number; sender_id: number; text: string; created_at: string };
export type StaffHistory = {
  viewer_id: number; name: string; deal_id: number | null;
  messages: StaffMessage[]; more_before: boolean; more_after: boolean;
};
type ArchiveStaffItem = {
  id: number; name: string; number: string | null; deal_id: number | null; message_id: number | null;
  snippet: string; unread: number; message_matches: number; created_at: string | null;
};
type ArchiveCustomerItem = {
  deal_id: number; number: string; company: string; channel: string; message_id: number; created_at: string;
  snippet: string; message_matches: number;
};
type Archive<T, Cursor> = { rows: T[]; next_cursor: Cursor | null };

export async function chatRequest<T>(url: string, options?: { method?: string; signal?: AbortSignal; data?: object }): Promise<T> {
  const response = await fetch(url, {
    cache: "no-store", signal: options?.signal, method: options?.method,
    ...(options?.data ? { headers: { "content-type": "application/json" }, body: JSON.stringify(options.data) } : {}),
  });
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    const detail = data.detail;
    throw new ChatRequestError(response.status,
      typeof detail === "string" ? detail : detail?.message ?? "Не удалось загрузить переписку.", detail?.code);
  }
  return response.json() as Promise<T>;
}

export class ChatRequestError extends Error {
  constructor(public status: number, message: string, public code?: string) { super(message); }
}

export function chatAccessChanged(error: unknown) {
  return error instanceof ChatRequestError && ([401, 403, 404].includes(error.status) || error.code === "STAFF_CHAT_SCOPE_CHANGED");
}

export async function customerRows(q: string, cursor: string | null, signal?: AbortSignal): Promise<Archive<ChatRow, string>> {
  if (!q) {
    const rows = await fetchChats();
    if (!rows) throw new Error("Не удалось загрузить чаты клиентов.");
    return { rows: rows.map(row => ({
      kind: "customer", id: row.deal_id, name: row.company, dealId: row.deal_id, number: row.number,
      channel: row.channel, snippet: row.last_text, messageId: row.message_id ?? null, unread: row.unread ?? 0,
      createdAt: row.created_at,
    })), next_cursor: null };
  }
  const params = new URLSearchParams({ q });
  if (cursor) params.set("cursor", cursor);
  const page = await chatRequest<Archive<ArchiveCustomerItem, string>>(`/api/sales/chats/search?${params}`, { signal });
  return { rows: page.rows.map(row => ({
    kind: "customer", id: row.deal_id, name: row.company, dealId: row.deal_id, number: row.number,
    channel: row.channel, snippet: row.snippet, messageId: row.message_id, unread: 0,
    matches: row.message_matches, createdAt: row.created_at,
  })), next_cursor: page.next_cursor };
}

export async function staffRows(url: string, q: string, cursor: number | null, signal?: AbortSignal): Promise<Archive<ChatRow, number>> {
  const page = await chatRequest<Archive<ArchiveStaffItem, number>>(
    url + `&q=${encodeURIComponent(q)}` + (cursor ? `&before=${cursor}` : ""), { signal },
  );
  return { rows: page.rows.map(row => ({
    kind: "staff", id: row.id, name: row.name, dealId: row.deal_id, number: row.number,
    channel: "Обсуждение", snippet: row.snippet, messageId: row.message_id, unread: row.unread,
    matches: q ? row.message_matches : undefined, createdAt: row.created_at,
  })), next_cursor: page.next_cursor };
}

export function staffUrl(organizationId: number, revision: number, suffix = "") {
  return `/api/sales/organizations/${organizationId}/staff-chats${suffix}?installation_revision=${revision}`;
}
