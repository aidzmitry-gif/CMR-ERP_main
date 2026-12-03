/** Read-only activity; each listing is scoped by the API to the requested record. */
const taskStatuses = ["open", "in_progress", "awaiting_control", "postponed", "done", "canceled"] as const;

export type LeadActivityTask = {
  id: number; title: string; kind: string;
  due_at: string | null; status: typeof taskStatuses[number]; overdue: boolean;
};
export type ActivityTask = LeadActivityTask & { deal_id: number | null };
export type ActivityMessage = {
  id: number; channel: string; direction: string; author: string;
  text: string; created_at: string;
};
export type ActivityResult<T> =
  | { status: "ok"; rows: T[] }
  | { status: "error"; reason: "access" | "missing" | "request" | "malformed" };

export function validActivityId(id: unknown): id is number {
  return typeof id === "number" && Number.isSafeInteger(id) && id > 0;
}

function record(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === "object" && !Array.isArray(value);
}

function validTask(row: unknown): row is LeadActivityTask {
  return record(row) && validActivityId(row.id)
    && typeof row.title === "string" && typeof row.kind === "string"
    && (row.due_at === null || typeof row.due_at === "string")
    && taskStatuses.some(status => status === row.status)
    && typeof row.overdue === "boolean";
}

async function read<T extends { id: number }>(
  entity: "deals" | "leads", id: number, feed: "tasks" | "messages",
  valid: (row: unknown) => row is T, signal?: AbortSignal,
): Promise<ActivityResult<T>> {
  if (!validActivityId(id)) return { status: "error", reason: "malformed" };
  try {
    const response = await fetch(`/api/sales/${entity}/${id}/${feed}`, { cache: "no-store", signal });
    if (!response.ok) return { status: "error", reason:
      response.status === 401 || response.status === 403 ? "access"
        : response.status === 404 ? "missing" : "request" };
    const rows: unknown = await response.json();
    if (!Array.isArray(rows) || !rows.every(valid)
      || new Set(rows.map((row) => row.id)).size !== rows.length) {
      return { status: "error", reason: "malformed" };
    }
    return { status: "ok", rows };
  } catch {
    return { status: "error", reason: "request" };
  }
}

export function readActivityTasks(dealId: number, signal?: AbortSignal) {
  return read<ActivityTask>("deals", dealId, "tasks", (row): row is ActivityTask =>
    record(row) && (row.deal_id === null || validActivityId(row.deal_id))
    && (row.deal_id === dealId || (Array.isArray(row.crm_links)
      && row.crm_links.some(link => record(link) && link.deal_id === dealId)))
    && validTask(row), signal);
}

export function readLeadActivityTasks(leadId: number, signal?: AbortSignal) {
  return read("leads", leadId, "tasks", validTask, signal);
}

export function readActivityMessages(dealId: number, signal?: AbortSignal) {
  return read<ActivityMessage>("deals", dealId, "messages", (row): row is ActivityMessage =>
    record(row) && validActivityId(row.id) && typeof row.channel === "string"
    && typeof row.direction === "string" && typeof row.author === "string"
    && typeof row.text === "string" && typeof row.created_at === "string", signal);
}
