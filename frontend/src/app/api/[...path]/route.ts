// Прокси клиентских вызовов на backend FastAPI с проброской dev-роли и OIDC-заделом.
// Заменяет прежний rewrite `/api/:path*` (next.config.mjs): помимо переадресации
// добавляет заголовок `X-User-Roles` из cookie `aios_role`, чтобы backend применял
// матрицу доступа (config/access.py) и к мутациям из браузера, а не только к SSR.
// Authorization пробрасывается явно (см. `lib/api-proxy-headers.ts`) — готовность к auth_mode=oidc.

import { cookies } from "next/headers";
import type { NextRequest } from "next/server";

import { ROLE_COOKIE } from "@/lib/access";
import { buildBackendProxyHeaders } from "@/lib/api-proxy-headers";
import { parseAuthGenerationCookie } from "@/lib/auth-generation";
import { ensureFreshAccessToken } from "@/lib/auth-session-server";
import { frontendAuthMode } from "@/lib/auth-mode";
import { currentDevUsername } from "@/lib/role-server";

const BASE = process.env.BACKEND_URL ?? "http://127.0.0.1:8000";

function isTimelineAttachmentDownload(segments: string[]): boolean {
  return segments.length === 9
    && segments[0] === "sales" && segments[1] === "deals"
    && /^\d+$/.test(segments[2]) && segments[3] === "timeline"
    && segments[4] === "comments" && /^\d+$/.test(segments[5])
    && segments[6] === "attachments" && /^\d+$/.test(segments[7])
    && segments[8] === "download";
}

function isOwnedInvoiceV2(method: string, segments: string[]): boolean {
  const path = segments.at(-1) === "" ? segments.slice(0, -1) : segments;
  if (method !== "POST" || path[0] !== "sales") return false;
  if (path[1] === "deals" && /^[0-9]+$/.test(path[2] ?? "")) {
    return path.length === 4 && ["invoice-preview-v2", "invoice-issuance-v2"].includes(path[3])
      || path.length === 5 && path[3] === "invoice-issuance-v2" && path[4] === "reconcile";
  }
  return path.length === 6 && path[1] === "organizations" && /^[0-9]+$/.test(path[2])
    && path[3] === "deals" && /^[0-9]+$/.test(path[4])
    && ["ownership-preview-v2", "ownership-v2", "client-binding-preview-v2", "client-binding-v2"].includes(path[5]);
}

function isOwnedInvoiceV3(method: string, segments: string[]): boolean {
  const path = segments.at(-1) === "" ? segments.slice(0, -1) : segments;
  if (method !== "POST" || path[0] !== "sales" || path[1] !== "deals") return false;
  const dealId = path[2] ?? "";
  if (dealId.length === 0 || /[^0-9]/.test(dealId)) return false;
  if (path.length === 4) return path[3] === "invoice-issuance-v3";
  return path.length === 5 && path[3] === "invoice-issuance-v3" && path[4] === "reconcile";
}

function isOwnedNextStepTaskV3(method: string, segments: string[]): boolean {
  const path = segments.at(-1) === "" ? segments.slice(0, -1) : segments;
  const dealPath = path[0] === "sales" && path[1] === "deals" && /^[0-9]+$/.test(path[2] ?? "");
  if (method === "POST") return dealPath && path.length === 4 && path[3] === "next-step-task-commands";
  if (method !== "GET") return false;
  if (dealPath && path.length === 5 && path[3] === "next-step-task-commands" && path[4].length > 0) return true;
  return path.length === 3 && path[0] === "sales" && path[1] === "next-step-wall-time" && path[2] === "resolve";
}

function isOwnedDealTaskCreateCommand(method: string, segments: string[]): boolean {
  const path = segments.at(-1) === "" ? segments.slice(0, -1) : segments;
  const dealPath = path[0] === "sales" && path[1] === "deals" && (path[2]?.length ?? 0) > 0;
  if (method === "POST") return dealPath && path.length === 4 && path[3] === "task-commands";
  if (method === "GET") {
    if (dealPath && path.length === 4 && path[3] === "task-command-context") return true;
    return dealPath && path.length === 5 && path[3] === "task-commands" && path[4].length > 0;
  }
  return false;
}

function isLateReservationReconcile(method: string, segments: string[]): boolean {
  const path = segments.at(-1) === "" ? segments.slice(0, -1) : segments;
  return method === "POST" && path.length === 7 && path[0] === "sales" && path[1] === "deals"
    && (path[2]?.length ?? 0) > 0 && path[3] === "documents" && (path[4]?.length ?? 0) > 0
    && path[5] === "reservation" && path[6] === "reconcile";
}

function isLateReservationCreate(method: string, segments: string[]): boolean {
  const path = segments.at(-1) === "" ? segments.slice(0, -1) : segments;
  return method === "POST" && path.length === 6 && path[0] === "sales" && path[1] === "deals"
    && (path[2]?.length ?? 0) > 0 && path[3] === "documents" && (path[4]?.length ?? 0) > 0
    && path[5] === "reservation";
}

function isPrivateInvoiceResponse(method: string, segments: string[]): boolean {
  if (isOwnedInvoiceV2(method, segments) || isOwnedInvoiceV3(method, segments)) return true;
  const path = segments.length > 0 && segments[segments.length - 1] === ""
    ? segments.slice(0, -1) : segments;
  const shipmentEndpoint = path[0] === "wms" ? "physical-shipments"
    : path[0] === "accounting" ? "document-shipments" : null;
  if (method === "POST" && shipmentEndpoint !== null && path.length === 7
    && path[1] === "organizations" && /^[0-9]+$/.test(path[2] ?? "")
    && path[3] === "invoices" && /^[0-9]+$/.test(path[4] ?? "")
    && path[5] === shipmentEndpoint && path[6] === "reconcile") return true;
  if (method === "POST" && path.length === 5 && path[0] === "sales" && path[1] === "deals"
    && /^[0-9]+$/.test(path[2]) && path[3] === "invoice-issuance" && path[4] === "reconcile") return true;
  if (method === "GET" && path.length === 6 && path[0] === "sales" && path[1] === "organizations"
    && /^[0-9]+$/.test(path[2]) && path[3] === "invoices" && /^[0-9]+$/.test(path[4])
    && (path[5] === "payment-summary" || path[5] === "posted-receivable")) return true;
  if (method === "GET") return path.length === 4 && path[0] === "sales" && path[1] === "documents"
    && path[2].length > 0 && !/[^0-9]/.test(path[2]) && path[3] === "snapshot";
  if (path.length !== 4 || path[0] !== "sales" || !/^[0-9]+$/.test(path[2])) return false;
  if (method === "POST") {
    return (path[1] === "deals" && (path[3] === "invoice-preview" || path[3] === "documents"))
      || (path[1] === "documents" && (path[3] === "issue" || path[3] === "revision"));
  }
  return method === "PATCH" && path[1] === "documents" && path[3] === "draft";
}
function isSalesWorkCommand(method: string, segments: string[]): boolean {
  const path = segments.at(-1) === "" ? segments.slice(0, -1) : segments;
  if (path[0] !== "sales" || path[1] !== "work") return false;
  if (path[2] === "drafts") {
    return (method === "GET" && path.length === 4) || (method === "PUT" && path.length === 5);
  }
  return method === "POST" && path.length === 7 && path[2] === "deals" && /^[1-9]\d*$/.test(path[3])
    && (path[4] === "contacts" || path[4] === "refusals")
    && /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(path[5]) && path[6] === "undo";
}

function isForeignInvoiceReceipt(method: string, segments: string[]): boolean {
  const path = segments.at(-1) === "" ? segments.slice(0, -1) : segments;
  if (path[0] !== "sales" || path[1] !== "organizations"
    || !/^\d+$/.test(path[2] ?? "") || path[3] !== "invoices") return false;
  if (method === "GET") return path.length === 5 && path[4] === "foreign-receipt-options";
  return method === "POST" && path.length === 7 && /^\d+$/.test(path[4] ?? "")
    && path[5] === "foreign-receipt" && (path[6] === "preview" || path[6] === "confirm");
}

function isTenderResponse(method: string, segments: string[]): boolean {
  const path = segments.at(-1) === "" ? segments.slice(0, -1) : segments;
  return path.length === 4 && path[0] === "sales" && path[1] === "deals" && /^[1-9]\d*$/.test(path[2])
    && ((method === "GET" && path[3] === "tender") || (method === "POST" && path[3] === "tender-commands"));
}

function isPaperWaybillPreview(method: string, segments: string[]): boolean {
  return (method === "GET" || method === "POST") && segments.length === 9
    && segments[0] === "accounting" && segments[1] === "organizations" && Boolean(segments[2])
    && segments[3] === "invoices" && Boolean(segments[4])
    && segments[5] === "document-shipments" && segments[6] === "cargo"
    && Boolean(segments[7]) && segments[8] === "paper-preview";
}

function isPaperPrintHandoff(method: string, segments: string[]): boolean {
  const [module, scope, org, invoices, document, workflow, cargo, key, action, revision] = segments;
  if (scope !== "organizations" || !org || invoices !== "invoices" || !document || cargo !== "cargo"
    || !key || action !== "paper-print-handoff") {
    return false;
  }
  if (module === "accounting" && workflow === "document-shipments") {
    return segments.length === 9 && (method === "GET" || method === "POST");
  }
  return module === "wms" && workflow === "physical-shipments" && method === "GET"
    && (segments.length === 9 || (segments.length === 10 && Boolean(revision)));
}

function isReceivingMethod(method: string, segments: string[]): boolean {
  const path = segments.at(-1) === "" ? segments.slice(0, -1) : segments;
  return (method === "GET" || method === "PUT") && path.length === 4
    && path[0] === "sales" && path[1] === "deals" && path[2].length > 0
    && path[3] === "receiving-method";
}

function isPrivateResponse(method: string, segments: string[]): boolean {
  const path = segments.at(-1) === "" ? segments.slice(0, -1) : segments;
  const salesWorkRead = path[0] === "sales" && path[1] === "work" && (
    (method === "GET" && path.length === 3 && (path[2] === "queue" || path[2] === "history"))
    || (method === "POST" && path.length === 4 && path[2] === "queue" && path[3] === "continuation")
  );
  const leadTasks = method === "GET" && path.length === 4 && path[0] === "sales" && path[1] === "leads"
    && path[2].length > 0 && path[3] === "tasks";
  const documentBranding = path.length === 4 && path[0] === "sales" && path[1] === "organizations"
    && path[3] === "document-branding";
  const privateChat = path[0] === "sales" && (
    (path[1] === "organizations" && path[3] === "staff-chats")
    || (method === "GET" && path[1] === "chats" && path[2] === "search")
  );
  return privateChat || documentBranding || salesWorkRead || leadTasks
    || isTenderResponse(method, segments) || isPrivateInvoiceResponse(method, segments)
    || isForeignInvoiceReceipt(method, segments)
    || isSalesWorkCommand(method, segments)
    || isOwnedNextStepTaskV3(method, segments)
    || isOwnedDealTaskCreateCommand(method, segments)
    || isLateReservationCreate(method, segments)
    || isLateReservationReconcile(method, segments)
    || isReceivingMethod(method, path)
    || isPaperPrintHandoff(method, segments)
    || isPaperWaybillPreview(method, path);
}

async function proxy(req: NextRequest, segments: string[]): Promise<Response> {
  const privateResponse = isPrivateResponse(req.method, segments);
  const ownedInvoiceV2 = isOwnedInvoiceV2(req.method, segments);
  const ownedInvoiceV3 = isOwnedInvoiceV3(req.method, segments);
  const ownedNextStepTaskV3 = isOwnedNextStepTaskV3(req.method, segments);
  const ownedDealTaskCreateCommand = isOwnedDealTaskCreateCommand(req.method, segments);
  const tender = isTenderResponse(req.method, segments);
  const receiving = isReceivingMethod(req.method, segments);
  if (receiving && req.method === "PUT") {
    const generation = parseAuthGenerationCookie(req.headers.get("cookie"));
    if (!generation || req.headers.get("X-Auth-Generation") !== generation) {
      return new Response("Session changed", { status: 403, headers: { "cache-control": "private, no-store" } });
    }
  }
  const workCommand = isSalesWorkCommand(req.method, segments);
  const lateReservationReconcile = isLateReservationReconcile(req.method, segments);
  const jar = await cookies();
  const role = jar.get(ROLE_COOKIE)?.value;
  const accessToken = await ensureFreshAccessToken();
  const target = `${BASE}/${segments.join("/")}${req.nextUrl.search}`;

  const devUsername = await currentDevUsername();
  const headers = buildBackendProxyHeaders(req.headers, {
    devRole: frontendAuthMode() === "oidc" || devUsername ? role : undefined,
    devUsername, accessToken: accessToken ?? undefined,
  });

  const attachmentDownload = req.method === "GET" && isTimelineAttachmentDownload(segments);
  const paperPreview = isPaperWaybillPreview(req.method, segments);
  const paperHandoff = isPaperPrintHandoff(req.method, segments);
  const foreignInvoiceReceipt = isForeignInvoiceReceipt(req.method, segments);
  const init: RequestInit = { method: req.method, headers, cache: "no-store" };
  if (ownedInvoiceV2 || ownedInvoiceV3 || ownedNextStepTaskV3 || ownedDealTaskCreateCommand || lateReservationReconcile
    || workCommand || tender || receiving || paperPreview || paperHandoff || foreignInvoiceReceipt) {
    init.redirect = "manual";
    init.signal = req.signal;
  }
  if (attachmentDownload) {
    // This route serves full downloads only; do not request a partial body that
    // would need Content-Range/If-Range semantics in the browser response.
    headers.delete("range");
    headers.delete("if-range");
    init.redirect = "manual";
  }
  if (paperPreview && req.method === "POST") {
    if (req.headers.get("sec-fetch-site") !== "same-origin") {
      return new Response("Preview requires a same-origin form", { status: 403, headers: { "cache-control": "private, no-store" } });
    }
    if (req.headers.get("content-type")?.split(";", 1)[0] !== "application/x-www-form-urlencoded") {
      return new Response("Unsupported preview form", { status: 415, headers: { "cache-control": "private, no-store" } });
    }
    const raw = await req.text();
    if (raw.length > 8192) return new Response("Preview form is too large", { status: 413, headers: { "cache-control": "private, no-store" } });
    const entries = [...new URLSearchParams(raw)];
    if (entries.length !== 1 || entries[0][0] !== "transport") {
      return new Response("Invalid preview form", { status: 422, headers: { "cache-control": "private, no-store" } });
    }
    headers.set("content-type", "application/json");
    init.body = entries[0][1];
    init.redirect = "manual";
    init.signal = req.signal;
  } else if (req.method !== "GET" && req.method !== "HEAD") {
    init.body = await req.arrayBuffer();
  }

  const res = await fetch(target, init);
  if (ownedInvoiceV2 && (res.redirected || res.status >= 300 && res.status < 400)) {
    return new Response("Invoice redirect refused", { status: 502,
      headers: { "content-type": "text/plain; charset=utf-8", "cache-control": "private, no-store" } });
  }
  if (ownedInvoiceV3 && (res.redirected || res.status >= 300 && res.status < 400)) {
    return new Response("Invoice redirect refused", { status: 502,
      headers: { "content-type": "text/plain; charset=utf-8", "cache-control": "private, no-store" } });
  }
  if (ownedNextStepTaskV3 && (res.redirected || res.status >= 300 && res.status < 400)) {
    return new Response("Request redirect refused", { status: 502,
      headers: { "content-type": "text/plain; charset=utf-8", "cache-control": "private, no-store" } });
  }
  if ((ownedDealTaskCreateCommand || workCommand || tender || receiving || paperPreview || paperHandoff || foreignInvoiceReceipt)
    && (res.redirected || res.status >= 300 && res.status < 400)) {
    return new Response("Request redirect refused", { status: 502,
      headers: { "content-type": "text/plain; charset=utf-8", "cache-control": "private, no-store" } });
  }
  if (lateReservationReconcile && (res.redirected || res.status >= 300 && res.status < 400)) {
    return new Response("Request redirect refused", { status: 502,
      headers: { "content-type": "text/plain; charset=utf-8", "cache-control": "private, no-store" } });
  }
  if (attachmentDownload) {
    const out = new Headers({
      "cache-control": "private, no-store",
      "x-content-type-options": "nosniff",
      "accept-ranges": "none",
    });
    if (res.status === 206 || res.status === 416 || (res.status >= 300 && res.status < 400)) {
      return new Response("Download unavailable", { status: 502, headers: out });
    }
    const contentType = res.headers.get("content-type");
    if (contentType) out.set("content-type", contentType);
    const disposition = res.headers.get("content-disposition");
    if (disposition?.toLowerCase().startsWith("attachment;")) {
      out.set("content-disposition", disposition);
    } else if (res.ok) {
      out.set("content-disposition", "attachment");
    }
    return new Response(res.body, { status: res.status, statusText: res.statusText, headers: out });
  }
  const out = new Headers();
  const contentType = res.headers.get("content-type");
  if (contentType) out.set("content-type", contentType);
  const malformedTimelineDownload = segments[0] === "sales" && segments[1] === "deals"
    && segments[3] === "timeline" && segments[4] === "comments"
    && segments[6] === "attachments" && segments[8] === "download";
  for (const name of ["content-disposition", "x-content-type-options", "cache-control"]) {
    const value = res.headers.get(name);
    if (value && !(name === "content-disposition" && malformedTimelineDownload)) out.set(name, value);
  }
  if (paperPreview || paperHandoff) {
    out.set("referrer-policy", "no-referrer");
  }
  if (paperPreview || (paperHandoff && segments.length === 10)) {
    out.set("content-security-policy", res.headers.get("content-security-policy")?.trim()
      || "default-src 'none'; frame-ancestors 'none'");
  }
  if (privateResponse) out.set("cache-control", "private, no-store");
  // SSE/поток: пробрасываем тело стримом, НЕ буферизуем. Иначе text/event-stream
  // (окно входящего звонка, /sales/calls/stream) «висит» до закрытия апстрима и
  // карточки звонка не доходят до клиента.
  if (contentType?.includes("text/event-stream")) {
    out.set("cache-control", privateResponse ? "private, no-store" : "no-cache, no-transform");
    out.set("connection", "keep-alive");
    return new Response(res.body, { status: res.status, statusText: res.statusText, headers: out });
  }
  const bodyForbidden = res.status === 204 || res.status === 205 || res.status === 304;
  const body = bodyForbidden ? null : await res.arrayBuffer();
  return new Response(body, { status: res.status, statusText: res.statusText, headers: out });
}

type Ctx = { params: Promise<{ path: string[] }> };
const handler = async (req: NextRequest, ctx: Ctx) => {
  const segments = (await ctx.params).path;
  try {
    return await proxy(req, segments);
  } catch (error) {
    if (!isPrivateResponse(req.method, segments)) throw error;
    return new Response("Internal Server Error", {
      status: 500,
      statusText: "Internal Server Error",
      headers: { "content-type": "text/plain; charset=utf-8", "cache-control": "private, no-store" },
    });
  }
};

export {
  handler as GET,
  handler as POST,
  handler as PUT,
  handler as PATCH,
  handler as DELETE,
};
