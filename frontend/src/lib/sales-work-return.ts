import { captureAuthGeneration, isCanonicalAuthGeneration } from "@/lib/auth-generation";
import type { WorkQuery } from "@/lib/sales-work-api";

const prefix = "crm.work.return.v1:";

export type WorkNavigation = WorkQuery & { historyPage?: number };
export type WorkInvoiceTarget = { organizationId: number; documentId: number };

export function workQueryFromParams(params: URLSearchParams): WorkNavigation {
  const page = Number(params.get("page"));
  const dealId = Number(params.get("selected"));
  const mobile = params.get("mobile");
  const historyPage = Number(params.get("historyPage"));
  return {
    view: params.get("view") === "planned" ? "planned" : "todo",
    page: Number.isInteger(page) && page >= 1 && page <= 100_000 ? page : 1,
    search: (params.get("search") ?? "").slice(0, 120),
    dealId: Number.isInteger(dealId) && dealId > 0 && dealId < 2 ** 31 ? dealId : undefined,
    ...(mobile === "list" || mobile === "action" ? { mobile } : {}),
    ...(Number.isInteger(historyPage) && historyPage >= 1 && historyPage <= 100_000 ? { historyPage } : {}),
  };
}

export function workPath(query: WorkNavigation) {
  const params = new URLSearchParams({ view: query.view, page: String(query.page) });
  if (query.search) params.set("search", query.search);
  if (query.dealId) params.set("selected", String(query.dealId));
  if (query.mobile) params.set("mobile", query.mobile);
  if (query.historyPage) params.set("historyPage", String(query.historyPage));
  return `/crm/work?${params}`;
}

export function openWorkDeal(query: WorkQuery & { dealId: number }, invoice?: WorkInvoiceTarget) {
  const auth = captureAuthGeneration();
  if (!auth) return null;
  try {
    const token = crypto.randomUUID();
    sessionStorage.setItem(prefix + token, JSON.stringify({ auth, path: workPath(query) }));
    const params = new URLSearchParams({ workReturn: token });
    if (invoice) {
      params.set("org", String(invoice.organizationId));
      params.set("invoice", String(invoice.documentId));
    }
    return `/crm/deals/${query.dealId}?${params}${invoice ? "#document-register" : ""}`;
  } catch {
    return null;
  }
}

export function workReturnPath(dealId: string, token: string | undefined) {
  if (!isCanonicalAuthGeneration(token)) return null;
  try {
    const record: { auth?: unknown; path?: unknown } | null = JSON.parse(sessionStorage.getItem(prefix + token) ?? "null");
    if (!record || !isCanonicalAuthGeneration(record.auth) || record.auth !== captureAuthGeneration()
        || typeof record.path !== "string" || !record.path.startsWith("/crm/work?")) return null;
    const query = workQueryFromParams(new URLSearchParams(record.path.slice("/crm/work?".length)));
    return String(query.dealId) === dealId ? workPath(query) : null;
  } catch {
    return null;
  }
}
