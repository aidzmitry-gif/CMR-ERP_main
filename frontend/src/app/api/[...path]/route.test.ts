import { afterEach, describe, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";
import { cookies } from "next/headers";
import { currentDevUsername } from "@/lib/role-server";

vi.mock("next/headers", () => ({ cookies: vi.fn(async () => ({ get: () => undefined })) }));
vi.mock("@/lib/auth-session-server", () => ({ ensureFreshAccessToken: vi.fn(async () => "synthetic-token") }));
vi.mock("@/lib/role-server", () => ({ currentDevUsername: vi.fn(async () => "synthetic-user") }));

import { GET, PATCH, POST, PUT } from "./route";

const downloadPath = ["sales", "deals", "42", "timeline", "comments", "7", "attachments", "19", "download"];

function request(headers = new Headers()) {
  return {
    method: "GET",
    headers,
    nextUrl: { search: "" },
  } as Parameters<typeof GET>[0];
}

async function get(path = downloadPath, headers = new Headers()) {
  return GET(request(headers), { params: Promise.resolve({ path }) });
}

async function invoiceRouteWithRequest(
  method: "GET" | "POST" | "PATCH",
  path: string[],
  body = "{}",
  headers?: HeadersInit,
) {
  const url = `http://localhost/api/${path.join("/")}`;
  const req = new NextRequest(url, { method, ...(method === "GET" ? {} : { body, headers }) });
  const context = { params: Promise.resolve({ path }) };
  const response = method === "GET"
    ? await GET(req, context)
    : method === "POST" ? await POST(req, context) : await PATCH(req, context);
  return { request: req, response };
}

async function invoiceRoute(method: "GET" | "POST" | "PATCH", path: string[]) {
  return (await invoiceRouteWithRequest(method, path)).response;
}

afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

it("keeps tasks from a lead private and does not expose upstream failures", async () => {
  const path = ["sales", "leads", "17", "tasks"];
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(new Response("[]", { headers: {
    "content-type": "application/json", "cache-control": "public, max-age=600",
  } })).mockRejectedValueOnce(new Error("Internal upstream details")));
  const response = await get(path);
  expect(response.status).toBe(200);
  expect(response.headers.get("cache-control")).toBe("private, no-store");
  const failure = await get(path);
  expect(failure.status).toBe(500);
  expect(failure.headers.get("cache-control")).toBe("private, no-store");
  expect(await failure.text()).not.toContain("Internal upstream details");
});

it("does not proxy a role from an incomplete development session", async () => {
  vi.stubEnv("NEXT_PUBLIC_AUTH_MODE", "dev");
  vi.mocked(cookies).mockResolvedValueOnce({
    get: (name: string) => name === "aios_role" ? { name, value: "director" } : undefined,
  } as Awaited<ReturnType<typeof cookies>>);
  vi.mocked(currentDevUsername).mockResolvedValueOnce(undefined);
  const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => new Response(null, { status: 403 }));
  vi.stubGlobal("fetch", fetcher);
  expect((await get(["sales", "deals", "42"])).status).toBe(403);
  const headers = new Headers(fetcher.mock.calls[0][1].headers);
  expect(headers.has("X-User-Roles")).toBe(false);
  expect(headers.has("X-User")).toBe(false);
});

describe("paper print handoff BFF", () => {
  const cargo = "740ae61e-2465-4851-ab06-2dbaf847dc19";
  const office = ["accounting", "organizations", "7", "invoices", "50", "document-shipments", "cargo", cargo, "paper-print-handoff"];
  const warehouse = ["wms", "organizations", "7", "invoices", "50", "physical-shipments", "cargo", cargo, "paper-print-handoff"];

  const alternateWarehouse = warehouse.map((segment, index) => index === 2 ? "007"
    : index === 7 ? cargo.replaceAll("-", "") : segment);

  it.each([[...warehouse, "17"], [...alternateWarehouse, "017"]].map(path => [path] as const))(
    "preserves the warehouse print body and its security headers for %j", async path => {
      const html = "<!doctype html><title>ТН‑2 · AB 000226</title><p>Учебная копия</p>";
      const csp = "default-src 'none'; script-src 'self'";
      vi.stubGlobal("fetch", vi.fn(async () => new Response(html, { headers: {
        "content-type": "text/html; charset=utf-8", "content-security-policy": csp, "cache-control": "public, max-age=600",
      } })));
      const response = await get(path);
      expect(response.status).toBe(200);
      expect(await response.text()).toBe(html);
      expect(response.headers.get("content-security-policy")).toBe(csp);
      expect(response.headers.get("referrer-policy")).toBe("no-referrer");
      expect(response.headers.get("cache-control")).toBe("private, no-store");
    },
  );

  it.each([undefined, " "])("keeps a paper print error protected with upstream policy %s", async policy => {
    const headers = new Headers();
    if (policy !== undefined) headers.set("content-security-policy", policy);
    vi.stubGlobal("fetch", vi.fn(async () => new Response('{"detail":"Учебный отказ"}', { status: 409, headers })));
    const response = await get([...warehouse, "17"]);
    expect(response.status).toBe(409);
    expect(response.headers.get("content-security-policy")).toBe("default-src 'none'; frame-ancestors 'none'");
    expect(response.headers.get("cache-control")).toBe("private, no-store");
  });

  it.each([["GET", office], ["POST", office], ["GET", warehouse]] as const)("keeps %s handoff responses private", async (method, path) => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response('{"revision":17}', {
      headers: { "cache-control": "public, max-age=600" },
    })));
    const response = await invoiceRoute(method, path);
    expect(response.status).toBe(200);
    expect(await response.json()).toEqual({ revision: 17 });
    expect(response.headers.get("cache-control")).toBe("private, no-store");
  });

  it("refuses a redirect at the office draft recovery endpoint", async () => {
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () =>
      new Response(null, { status: 307, headers: { location: "https://example.invalid/" } }));
    vi.stubGlobal("fetch", fetcher);
    const response = await get(office);
    expect(response.status).toBe(502);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(response.headers.get("location")).toBeNull();
    expect(fetcher.mock.calls[0][1]).toMatchObject({ redirect: "manual", cache: "no-store" });
  });

  it("keeps an upstream connection failure private", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("synthetic failure")));
    const response = await get([...warehouse, "17"]);
    expect(response.status).toBe(500);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
  });

  it("leaves adjacent cargo routes on the ordinary proxy path", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response("neighbor", {
      headers: { "cache-control": "public, max-age=60" },
    })));
    const response = await get([...warehouse.slice(0, -1), "packaging"]);
    expect(response.headers.get("cache-control")).toBe("public, max-age=60");
    expect(response.headers.get("referrer-policy")).toBeNull();
  });
});

it("passes a bodyless call stream response through without creating an error", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(null, { status: 204 })));
  const response = await get(["sales", "calls", "stream"]);
  expect(response.status).toBe(204);
  expect(response.body).toBeNull();
});

describe.each(["queue", "history"])("seller work %s BFF", endpoint => {
  it.each([200, 403, 409, 422])("keeps the response private on %i", async status => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response("{}", {
      status, headers: { "cache-control": "public, max-age=600" },
    })));
    const response = await invoiceRoute("GET", ["sales", "work", endpoint]);
    expect(response.status).toBe(status);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
  });
});

it("keeps draft notes private and refuses to forward an upstream redirect", async () => {
  const path = ["sales", "work", "drafts", "42", "quote"];
  const req = new NextRequest(`http://localhost/api/${path.join("/")}?work_day=2026-11-18`, {
    method: "PUT", body: '{"content":{"note":"Учебная заметка"}}',
  });
  const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () =>
    new Response(null, { status: 307, headers: { location: "https://example.invalid/" } }));
  vi.stubGlobal("fetch", fetcher);
  const response = await PUT(req, { params: Promise.resolve({ path }) });
  expect(response.status).toBe(502);
  expect(response.headers.get("cache-control")).toBe("private, no-store");
  expect(response.headers.get("location")).toBeNull();
  expect(fetcher).toHaveBeenCalledTimes(1);
  expect(fetcher.mock.calls[0][1]).toMatchObject({ redirect: "manual", cache: "no-store", signal: req.signal });
});

it.each(["payment-summary", "posted-receivable"].flatMap(endpoint =>
  [200, 403, 404, 409].map(status => [endpoint, status] as const),
))("keeps invoice %s private on %i", async (endpoint, status) => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response("{}", {
    status, headers: { "cache-control": "public, max-age=600" },
  })));
  const response = await invoiceRoute("GET", ["sales", "organizations", "7", "invoices", "50", endpoint]);
  expect(response.status).toBe(status);
  expect(response.headers.get("cache-control")).toBe("private, no-store");
});

describe("foreign invoice receipt BFF", () => {
  const scope = ["sales", "organizations", "7", "invoices"];
  const variants = [
    ["GET", [...scope, "foreign-receipt-options"], 200],
    ["POST", [...scope, "50", "foreign-receipt", "preview"], 200],
    ["POST", [...scope, "50", "foreign-receipt", "confirm"], 201],
  ] as const;

  it.each(variants)("protects %s %j and forwards the abort signal", async (method, path, status) => {
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () =>
      new Response('{"state":"synthetic"}', { status, headers: { "cache-control": "public, max-age=600" } }));
    vi.stubGlobal("fetch", fetcher);
    const { request, response } = await invoiceRouteWithRequest(method, [...path]);
    expect(response.status).toBe(status);
    expect(await response.text()).toBe('{"state":"synthetic"}');
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][1]).toMatchObject({ redirect: "manual", cache: "no-store", signal: request.signal });
  });

  it.each(variants)("does not follow a redirect on %s %j", async (method, path) => {
    const fetcher = vi.fn(async () => new Response(null, { status: 307, headers: { location: "/other" } }));
    vi.stubGlobal("fetch", fetcher);
    const response = await invoiceRoute(method, [...path]);
    expect(response.status).toBe(502);
    expect(response.headers.get("location")).toBeNull();
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it("keeps an upstream conflict and a local failure private", async () => {
    vi.stubGlobal("fetch", vi.fn()
      .mockResolvedValueOnce(new Response('{"detail":"changed"}', { status: 409 }))
      .mockRejectedValueOnce(new Error("offline")));
    const path = [...scope, "50", "foreign-receipt", "confirm"];
    const conflict = await invoiceRoute("POST", path);
    expect(conflict.status).toBe(409);
    expect(await conflict.text()).toBe('{"detail":"changed"}');
    expect(conflict.headers.get("cache-control")).toBe("private, no-store");
    const failed = await invoiceRoute("POST", path);
    expect(failed.status).toBe(500);
    expect(failed.headers.get("cache-control")).toBe("private, no-store");
  });

  it("leaves other invoice operations on the existing proxy path", async () => {
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () =>
      new Response("{}", { status: 201 }));
    vi.stubGlobal("fetch", fetcher);
    const response = await invoiceRoute("POST", [...scope, "50", "settlements"]);
    expect(response.status).toBe(201);
    expect(fetcher.mock.calls[0][1].redirect).toBeUndefined();
  });
});

describe("late reservation reconcile BFF", () => {
  const path = ["sales", "deals", "42", "documents", "3", "reservation", "reconcile"];
  it.each([200, 403, 409, 422, 503])("keeps status %i private and forwards the abort signal", async status => {
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () =>
      new Response('{"state":"synthetic"}', { status, headers: { "cache-control": "public, max-age=600" } }));
    vi.stubGlobal("fetch", fetcher);
    const { request, response } = await invoiceRouteWithRequest("POST", path, '{"synthetic":true}');
    expect(response.status).toBe(status);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][1]).toMatchObject({ redirect: "manual", cache: "no-store" });
    expect(fetcher.mock.calls[0][1].signal).toBe(request.signal);
  });
  it.each([301, 302, 307, 308])("refuses redirect %i without exposing Location", async status => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(null, { status, headers: { location: "https://example.invalid/" } })));
    const response = await invoiceRoute("POST", path);
    expect(response.status).toBe(502);
    expect(response.headers.get("location")).toBeNull();
    expect(response.headers.get("cache-control")).toBe("private, no-store");
  });
  it("keeps malformed identifiers and local errors private", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => { throw new Error("offline"); }));
    const response = await invoiceRoute("POST", ["sales", "deals", "-1", "documents", "bad", "reservation", "reconcile"]);
    expect(response.status).toBe(500);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
  });
  it("refuses an already-followed redirect despite a 200 status", async () => {
    const upstream = new Response("synthetic", { status: 200 });
    Object.defineProperty(upstream, "redirected", { value: true });
    vi.stubGlobal("fetch", vi.fn(async () => upstream));
    const response = await invoiceRoute("POST", path);
    expect(response.status).toBe(502);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
  });
  it("does not change a neighboring route's policy", async () => {
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () =>
      new Response("neighbor", { headers: { "cache-control": "public, max-age=60" } }));
    vi.stubGlobal("fetch", fetcher);
    const response = await invoiceRoute("POST", [...path.slice(0, -1), "reconcile-extra"]);
    expect(response.headers.get("cache-control")).toBe("public, max-age=60");
    expect(fetcher.mock.calls[0][1].redirect).toBeUndefined();
  });
  it("aborts the upstream request when the browser cancels", async () => {
    const controller = new AbortController();
    let started!: () => void, rejectFetch!: (reason: unknown) => void;
    const fetchStarted = new Promise<void>(resolve => { started = resolve; });
    let removeListener = () => {};
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>((_url, init) => new Promise((_resolve, reject) => {
      rejectFetch = reject;
      const signal = init.signal!;
      const abort = () => reject(new DOMException("aborted", "AbortError"));
      signal.addEventListener("abort", abort, { once: true });
      removeListener = () => signal.removeEventListener("abort", abort);
      started();
      if (signal.aborted) abort();
    }));
    vi.stubGlobal("fetch", fetcher);
    const req = new NextRequest(`http://localhost/api/${path.join("/")}`, { method: "POST", body: '{"key":"test"}', signal: controller.signal });
    const response = POST(req, { params: Promise.resolve({ path }) });
    const bounded = <T>(promise: Promise<T>) => new Promise<T>((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error("abort test timed out")), 2000);
      promise.then(value => { clearTimeout(timer); resolve(value); }, error => { clearTimeout(timer); reject(error); });
    });
    try {
      await bounded(fetchStarted);
      expect(fetcher.mock.calls[0][0]).toContain(`/${path.join("/")}`);
      expect(new TextDecoder().decode(fetcher.mock.calls[0][1].body as ArrayBuffer)).toBe('{"key":"test"}');
      controller.abort();
      const result = await bounded(response);
      expect(result.status).toBe(500);
      expect(result.headers.get("cache-control")).toBe("private, no-store");
    } finally { controller.abort(); rejectFetch?.(new Error("test cleanup")); removeListener(); await bounded(response); }
  });
});

describe("late reservation create BFF cache policy", () => {
  const path = ["sales", "deals", "42", "documents", "3", "reservation"];

  it.each([201, 200, 401, 403, 422])("keeps status %i private without changing the response", async status => {
    const body = JSON.stringify({ state: "synthetic", status });
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () =>
      new Response(body, { status, headers: { "cache-control": "public, max-age=600" } }));
    vi.stubGlobal("fetch", fetcher);

    const response = await invoiceRoute("POST", path);
    expect(response.status).toBe(status);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(await response.text()).toBe(body);
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][0]).toContain(`/${path.join("/")}`);
    expect(fetcher.mock.calls[0][1]).toMatchObject({ method: "POST", cache: "no-store" });
  });

  it("keeps proxy exceptions generic and private", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => { throw new Error("synthetic reservation secret"); }));
    const response = await invoiceRoute("POST", path);
    expect(response.status).toBe(500);
    expect(await response.text()).toBe("Internal Server Error");
    expect(response.headers.get("cache-control")).toBe("private, no-store");
  });

  it("keeps one trailing slash on the exact route private", async () => {
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () =>
      new Response("created", { status: 201, headers: { "cache-control": "public, max-age=60" } }));
    vi.stubGlobal("fetch", fetcher);
    const response = await invoiceRoute("POST", [...path, ""]);
    expect(response.status).toBe(201);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["GET exact path", "GET", path],
    ["POST near path", "POST", [...path.slice(0, -1), "reservation-extra"]],
    ["POST extra segment", "POST", [...path, "reconcile-extra"]],
    ["POST duplicate slash", "POST", [...path, "", ""]],
  ] as const)("does not change %s", async (_name, method, routePath) => {
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () =>
      new Response("neighbor", { status: 200, headers: { "cache-control": "public, max-age=60" } }));
    vi.stubGlobal("fetch", fetcher);
    const response = await invoiceRoute(method, [...routePath]);
    expect(response.status).toBe(200);
    expect(response.headers.get("cache-control")).toBe("public, max-age=60");
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][1].redirect).toBeUndefined();
  });

  it("keeps malformed nonempty identifiers private on local failure", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => { throw new Error("synthetic reservation failure"); }));
    const response = await invoiceRoute("POST", ["sales", "deals", "-42", "documents", "bad", "reservation"]);
    expect(response.status).toBe(500);
    expect(await response.text()).toBe("Internal Server Error");
    expect(response.headers.get("cache-control")).toBe("private, no-store");
  });
});

describe("timeline attachment download proxy", () => {
  it("streams the same body and forwards only safe download headers", async () => {
    const stream = new ReadableStream<Uint8Array>();
    const arrayBuffer = vi.fn(() => { throw new Error("download must not buffer"); });
    const fetch = vi.fn().mockResolvedValue({
      status: 200, statusText: "OK", body: stream, arrayBuffer,
      headers: new Headers({
        "content-type": "application/pdf",
        "content-disposition": 'attachment; filename="Act.pdf"',
        location: "https://storage.example/secret",
        "set-cookie": "secret=1",
      }),
    });
    vi.stubGlobal("fetch", fetch);
    const res = await get();
    expect(res.status).toBe(200);
    expect(res.body).toBe(stream);
    expect(arrayBuffer).not.toHaveBeenCalled();
    expect(res.headers.get("content-type")).toBe("application/pdf");
    expect(res.headers.get("content-disposition")).toBe('attachment; filename="Act.pdf"');
    expect(res.headers.get("cache-control")).toBe("private, no-store");
    expect(res.headers.get("x-content-type-options")).toBe("nosniff");
    expect(res.headers.get("accept-ranges")).toBe("none");
    expect(res.headers.has("location")).toBe(false);
    expect(res.headers.has("set-cookie")).toBe(false);
    expect(fetch).toHaveBeenCalledWith(expect.stringContaining("/sales/deals/42/timeline/comments/7/attachments/19/download"),
      expect.objectContaining({ redirect: "manual", cache: "no-store" }));
    const upstreamHeaders = fetch.mock.calls[0][1].headers as Headers;
    expect(upstreamHeaders.get("authorization")).toBe("Bearer synthetic-token");
  });

  it("strips browser Range and If-Range before requesting the full attachment", async () => {
    const fetch = vi.fn().mockResolvedValue({
      status: 200, statusText: "OK", body: null,
      headers: new Headers({ "content-type": "application/octet-stream" }),
    });
    vi.stubGlobal("fetch", fetch);
    const res = await get(downloadPath, new Headers({
      range: "bytes=100-", "if-range": '"synthetic-etag"',
    }));
    const upstreamHeaders = fetch.mock.calls[0][1].headers as Headers;
    expect(upstreamHeaders.has("range")).toBe(false);
    expect(upstreamHeaders.has("if-range")).toBe(false);
    expect(res.status).toBe(200);
    expect(res.headers.get("accept-ranges")).toBe("none");
  });

  it.each([206, 416])("rejects unexpected upstream HTTP %i without a malformed range response", async (status) => {
    const arrayBuffer = vi.fn(() => { throw new Error("download must not buffer"); });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({
      status, statusText: "Unexpected range", body: null, arrayBuffer,
      headers: new Headers({ "content-range": "bytes 0-99/1000" }),
    }));
    const res = await get();
    expect(res.status).toBe(502);
    expect(res.headers.has("content-range")).toBe(false);
    expect(res.headers.get("accept-ranges")).toBe("none");
    expect(arrayBuffer).not.toHaveBeenCalled();
  });

  it.each([401, 403, 404])("preserves upstream HTTP %i without redirecting or buffering", async (status) => {
    const arrayBuffer = vi.fn(() => { throw new Error("download must not buffer"); });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({
      status, statusText: "Denied", body: null, arrayBuffer,
      headers: new Headers({ "content-type": "application/json" }),
    }));
    const res = await get();
    expect(res.status).toBe(status);
    expect(res.headers.get("cache-control")).toBe("private, no-store");
    expect(arrayBuffer).not.toHaveBeenCalled();
  });

  it("rejects upstream redirects without exposing their Location", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({
      status: 302, statusText: "Found", body: null,
      headers: new Headers({ location: "https://storage.example/private" }),
    }));
    const res = await get();
    expect(res.status).toBe(502);
    expect(res.headers.has("location")).toBe(false);
    expect(res.headers.get("cache-control")).toBe("private, no-store");
  });

  it("keeps ordinary API response buffering and never enables manual redirect for nonnumeric paths", async () => {
    const arrayBuffer = vi.fn(async () => new TextEncoder().encode("ordinary").buffer);
    const fetch = vi.fn().mockResolvedValue({
      status: 200, statusText: "OK", body: null, arrayBuffer,
      headers: new Headers({ "content-type": "text/plain", "content-disposition": "attachment" }),
    });
    vi.stubGlobal("fetch", fetch);
    const res = await get(["sales", "deals", "42", "timeline", "comments", "../7", "attachments", "19", "download"],
      new Headers({ range: "bytes=100-" }));
    expect(await res.text()).toBe("ordinary");
    expect(arrayBuffer).toHaveBeenCalledOnce();
    expect(res.headers.has("content-disposition")).toBe(false);
    expect(fetch.mock.calls[0][1].redirect).toBeUndefined();
    expect((fetch.mock.calls[0][1].headers as Headers).get("range")).toBe("bytes=100-");
  });
});

describe("backend download proxy", () => {
  it("preserves attachment filename, MIME protection and cache policy with exact bytes", async () => {
    const bytes = new Uint8Array([0, 1, 127, 128, 255]);
    const disposition = "attachment; filename*=UTF-8''invoice.pdf";
    vi.stubGlobal("fetch", vi.fn(async () => new Response(bytes, { headers: {
      "content-type": "application/pdf", "content-disposition": disposition,
      "x-content-type-options": "nosniff", "cache-control": "no-store",
      "set-cookie": "upstream-secret=not-forwarded", "x-internal-debug": "not-forwarded",
    } })));
    const response = await GET(new NextRequest("http://localhost/api/sales/deals/1/incoming-emails/r/attachments/0"), {
      params: Promise.resolve({ path: ["sales", "deals", "1", "incoming-emails", "r", "attachments", "0"] }),
    });
    expect(response.headers.get("content-disposition")).toBe(disposition);
    expect(response.headers.get("content-type")).toBe("application/pdf");
    expect(response.headers.get("x-content-type-options")).toBe("nosniff");
    expect(response.headers.get("cache-control")).toBe("no-store");
    expect(response.headers.has("set-cookie")).toBe(false);
    expect(response.headers.has("x-internal-debug")).toBe(false);
    expect(new Uint8Array(await response.arrayBuffer())).toEqual(bytes);
  });

  it("keeps the existing event stream path and no-cache policy", async () => {
    const upstream = new Response("data: hello\n\n", { headers: { "content-type": "text/event-stream" } });
    const buffered = vi.spyOn(upstream, "arrayBuffer");
    vi.stubGlobal("fetch", vi.fn(async () => upstream));
    const response = await GET(new NextRequest("http://localhost/api/sales/calls/stream"), {
      params: Promise.resolve({ path: ["sales", "calls", "stream"] }),
    });
    expect(response.headers.get("cache-control")).toBe("no-cache, no-transform");
    expect(await response.text()).toBe("data: hello\n\n");
    expect(buffered).not.toHaveBeenCalled();
  });
});

describe("private invoice response proxy", () => {
  const exactRoutes: Array<["POST" | "PATCH", string[], number]> = [
    ["POST", ["sales", "deals", "42", "invoice-preview"], 200],
    ["POST", ["sales", "deals", "42", "documents"], 201],
    ["POST", ["sales", "deals", "42", "invoice-issuance", "reconcile"], 200],
    ["POST", ["wms", "organizations", "7", "invoices", "11", "physical-shipments", "reconcile"], 200],
    ["POST", ["accounting", "organizations", "7", "invoices", "11", "document-shipments", "reconcile"], 200],
    ["POST", ["sales", "documents", "7", "issue"], 200],
    ["PATCH", ["sales", "documents", "7", "draft"], 200],
    ["POST", ["sales", "documents", "7", "revision"], 201],
  ];

  it.each(exactRoutes)("forces private no-store for %s /%s", async (method, path, status) => {
    const bytes = new Uint8Array([123, 34, 111, 107, 34, 58, 116, 114, 117, 101, 125]);
    vi.stubGlobal("fetch", vi.fn(async () => new Response(bytes, { status, statusText: "Synthetic response", headers: {
      "content-type": "application/json", "cache-control": "public, max-age=600",
    } })));
    const response = await invoiceRoute(method, path);
    expect(response.status).toBe(status);
    expect(response.statusText).toBe("Synthetic response");
    expect(response.headers.get("content-type")).toBe("application/json");
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(new Uint8Array(await response.arrayBuffer())).toEqual(bytes);
  });

  it("adds private no-store when the upstream omitted the header", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response('{"issued":true}', {
      status: 201, headers: { "content-type": "application/json" },
    })));
    const response = await invoiceRoute("POST", ["sales", "deals", "42", "documents"]);
    expect(response.status).toBe(201);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(await response.text()).toBe('{"issued":true}');
  });

  it("accepts one trailing slash on the exact private route", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response("preview", {
      status: 200, headers: { "content-type": "text/plain" },
    })));
    const response = await invoiceRoute("POST", ["sales", "deals", "42", "invoice-preview", ""]);
    expect(response.status).toBe(200);
    expect(await response.text()).toBe("preview");
    expect(response.headers.get("cache-control")).toBe("private, no-store");
  });

  it("keeps the private response policy for SSE on a matched invoice route", async () => {
    const upstream = new Response("data: private invoice\n\n", { headers: { "content-type": "text/event-stream" } });
    const buffered = vi.spyOn(upstream, "arrayBuffer");
    vi.stubGlobal("fetch", vi.fn(async () => upstream));
    const response = await invoiceRoute("POST", ["sales", "deals", "42", "invoice-preview"]);
    expect(response.status).toBe(200);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(await response.text()).toBe("data: private invoice\n\n");
    expect(buffered).not.toHaveBeenCalled();
  });

  it.each([
    ["POST", ["sales", "deals", "42", "documents-extra"]],
    ["GET", ["sales", "deals", "42", "invoice-preview"]],
    ["POST", ["wms", "organizations", "7", "invoices", "11", "physical-shipments", "reconcile-extra"]],
    ["POST", ["accounting", "organizations", "7", "invoices", "11", "physical-shipments", "reconcile"]],
    ["POST", ["wms", "organizations", "7", "invoices", "11", "document-shipments", "reconcile"]],
  ] as const)("does not override neighboring/non-private request %s /%s", async (method, path) => {
    const bytes = new Uint8Array([111, 107]);
    vi.stubGlobal("fetch", vi.fn(async () => new Response(bytes, { status: 201, statusText: "Upstream", headers: {
      "content-type": "application/octet-stream", "cache-control": "public, max-age=60",
    } })));
    const response = await invoiceRoute(method, [...path]);
    expect(response.status).toBe(201);
    expect(response.statusText).toBe("Upstream");
    expect(response.headers.get("cache-control")).toBe("public, max-age=60");
    expect(new Uint8Array(await response.arrayBuffer())).toEqual(bytes);
  });

  it("returns a generic private 500 if the local proxy fails and does not expose the error", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("sensitive upstream credential")));
    for (const path of [
      ["sales", "deals", "42", "documents"],
      ["sales", "deals", "42", "invoice-issuance", "reconcile"],
      ["wms", "organizations", "7", "invoices", "11", "physical-shipments", "reconcile"],
      ["accounting", "organizations", "7", "invoices", "11", "document-shipments", "reconcile"],
    ]) {
      const response = await invoiceRoute("POST", path);
      expect(response.status).toBe(500);
      expect(response.statusText).toBe("Internal Server Error");
      expect(response.headers.get("content-type")).toBe("text/plain; charset=utf-8");
      expect(response.headers.get("cache-control")).toBe("private, no-store");
      expect(await response.text()).toBe("Internal Server Error");
    }
  });

  it.each([
    ["wms", ["wms", "organizations", "7", "invoices", "11", "physical-shipments", "reconcile"]],
    ["accounting", ["accounting", "organizations", "7", "invoices", "11", "document-shipments", "reconcile"]],
  ] as const)("keeps %s reconcile private when credentials fail before fetch", async (_label, path) => {
    const { cookies } = await import("next/headers");
    vi.mocked(cookies).mockRejectedValueOnce(new Error("synthetic cookie failure"));
    const fetcher = vi.fn(); vi.stubGlobal("fetch", fetcher);
    const response = await invoiceRoute("POST", [...path]);
    expect(response.status).toBe(500);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(await response.text()).toBe("Internal Server Error");
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("keeps local proxy failures on neighboring paths unchanged", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("synthetic neighbor failure")));
    for (const path of [
      ["sales", "deals", "42", "documents-extra"],
      ["sales", "deals", "42", "invoice-issuance", "reconcile-extra"],
      ["wms", "organizations", "7", "invoices", "11", "physical-shipments", "reconcile-extra"],
      ["accounting", "organizations", "7", "invoices", "11", "physical-shipments", "reconcile"],
    ]) {
      await expect(invoiceRoute("POST", path)).rejects.toThrow("synthetic neighbor failure");
    }
  });
});


describe("G03 exact owned invoice v2 proxy", () => {
  const paths = [
    "sales/deals/42/invoice-preview-v2", "sales/deals/42/invoice-issuance-v2", "sales/deals/42/invoice-issuance-v2/reconcile",
    "sales/organizations/7/deals/42/ownership-preview-v2", "sales/organizations/7/deals/42/ownership-v2",
    "sales/organizations/7/deals/42/client-binding-preview-v2", "sales/organizations/7/deals/42/client-binding-v2",
  ];
  it.each(paths)("forces private no-store and manual redirect policy for %s", async path => {
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => new Response('{"synthetic":true}', { status: 201, headers: { "cache-control": "public, max-age=60", "content-type": "application/json" } }));
    vi.stubGlobal("fetch", fetcher); const response = await invoiceRoute("POST", path.split("/"));
    expect(response.status).toBe(201); expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(await response.text()).toBe('{"synthetic":true}'); expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][1]).toMatchObject({ redirect: "manual", cache: "no-store" });
  });
  it.each(paths)("keeps early credential failure private and generic for %s", async path => {
    const { cookies } = await import("next/headers");
    vi.mocked(cookies).mockRejectedValueOnce(new Error("private cookie detail"));
    const fetcher = vi.fn(); vi.stubGlobal("fetch", fetcher);
    const response = await invoiceRoute("POST", path.split("/"));
    expect(response.status).toBe(500); expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(await response.text()).toBe("Internal Server Error"); expect(fetcher).not.toHaveBeenCalled();
  });
  it.each([401, 403, 409, 503])("preserves upstream %s with private policy", async status => {
    vi.stubGlobal("fetch", vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => new Response('{"detail":"synthetic rejection"}', { status })));
    const response = await invoiceRoute("POST", paths[1].split("/"));
    expect(response.status).toBe(status); expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(await response.json()).toEqual({ detail: "synthetic rejection" });
  });
  it.each([301, 302, 307, 308])("never follows v2 redirect %s", async status => {
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => new Response("", { status, headers: { location: "https://example.invalid/private" } })); vi.stubGlobal("fetch", fetcher);
    const response = await invoiceRoute("POST", paths[1].split("/"));
    expect(response.status).toBe(502); expect(response.headers.get("cache-control")).toBe("private, no-store"); expect(fetcher).toHaveBeenCalledTimes(1);
  });
  it("keeps body-read failure private without leaking exception text", async () => {
    const upstream = new Response("body"); vi.spyOn(upstream, "arrayBuffer").mockRejectedValueOnce(new Error("sensitive body failure"));
    vi.stubGlobal("fetch", vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => upstream)); const response = await invoiceRoute("POST", paths[1].split("/"));
    expect(response.status).toBe(500); expect(response.headers.get("cache-control")).toBe("private, no-store"); expect(await response.text()).toBe("Internal Server Error");
  });
  it.each(["sales/deals/42/invoice-issuance-v2-extra", "sales/deals/４２/invoice-issuance-v2", "sales/organizations/7/deals/42/client-binding-v2-extra"])("does not widen exact v2 policy to %s", async path => {
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => new Response("ok", { headers: { "cache-control": "public, max-age=60" } })); vi.stubGlobal("fetch", fetcher);
    const response = await invoiceRoute("POST", path.split("/"));
    expect(response.headers.get("cache-control")).toBe("public, max-age=60"); expect(fetcher.mock.calls[0][1].redirect).toBeUndefined();
  });
});

describe("G04 exact invoice V3 proxy", () => {
  const issuePath = ["sales", "deals", "42", "invoice-issuance-v3"];
  const reconcilePath = [...issuePath, "reconcile"];
  const routes: Array<[string, string[], number]> = [
    ["issue", issuePath, 201],
    ["reconcile", reconcilePath, 200],
  ];
  const successCases: Array<[string, string[], number]> = [
    ...routes,
    ["issue trailing slash", [...issuePath, ""], 201],
    ["reconcile trailing slash", [...reconcilePath, ""], 200],
  ];
  const redirectCases: Array<[string, number, string[]]> = routes.flatMap(([name, path]) =>
    [301, 302, 303, 307, 308].map(status => [name, status, path]),
  );
  const upstreamErrorCases: Array<[string, number, string[]]> = routes.flatMap(([name, path]) =>
    [409, 503, 500].map(status => [name, status, path]),
  );

  it.each(successCases)("proxies exact %s route once with private no-store", async (_name, path, status) => {
    const body = '{"synthetic":"invoice v3"}';
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => new Response(body, {
      status, headers: { "content-type": "application/json", "cache-control": "public, max-age=600" },
    }));
    vi.stubGlobal("fetch", fetcher);

    const { request, response } = await invoiceRouteWithRequest("POST", path);

    expect(response.status).toBe(status);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(await response.text()).toBe(body);
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][0]).toContain(`/${path.join("/")}`);
    expect(fetcher.mock.calls[0][1]).toMatchObject({
      method: "POST", redirect: "manual", cache: "no-store", signal: request.signal,
    });
    expect(fetcher.mock.calls[0][1].body).toBeInstanceOf(ArrayBuffer);
  });

  it.each(routes)("forwards exact raw UTF-8 bytes for V3 %s", async (_name, path, status) => {
    const rawBody = '{\n  "note":"Проверка \\"сырого\\" тела \\\\ путь ☃",\n  "items":[1, 2]\n}\n';
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => new Response("ok", { status }));
    vi.stubGlobal("fetch", fetcher);

    const { request, response } = await invoiceRouteWithRequest(
      "POST", path, rawBody, { "content-type": "application/json" },
    );
    const sent = fetcher.mock.calls[0][1].body;

    expect(response.status).toBe(status);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(sent).toBeInstanceOf(ArrayBuffer);
    expect([...new Uint8Array(sent as ArrayBuffer)]).toEqual([...new TextEncoder().encode(rawBody)]);
    expect(new TextDecoder().decode(sent as ArrayBuffer)).toBe(rawBody);
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][1].signal).toBe(request.signal);
  });

  it.each(redirectCases)("rejects V3 %s redirect status %i", async (_name, status, path) => {
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => new Response("private redirect", {
      status, headers: { location: "https://private.example.invalid/invoice", "cache-control": "public, max-age=600" },
    }));
    vi.stubGlobal("fetch", fetcher);

    const { request, response } = await invoiceRouteWithRequest("POST", path);

    expect(response.status).toBe(502);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(response.headers.get("location")).toBeNull();
    expect(await response.text()).toBe("Invoice redirect refused");
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][1]).toMatchObject({ redirect: "manual", signal: request.signal });
  });

  it("rejects a response marked redirected even with a successful status", async () => {
    const upstream = {
      status: 200,
      statusText: "OK",
      redirected: true,
      headers: new Headers({ location: "https://private.example.invalid/invoice" }),
    } as Response;
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => upstream);
    vi.stubGlobal("fetch", fetcher);

    const { request, response } = await invoiceRouteWithRequest("POST", reconcilePath);

    expect(response.status).toBe(502);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(response.headers.get("location")).toBeNull();
    expect(await response.text()).toBe("Invoice redirect refused");
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][1]).toMatchObject({ redirect: "manual", signal: request.signal });
  });

  it.each(upstreamErrorCases)("keeps V3 %s upstream error %i private", async (_name, status, path) => {
    const body = JSON.stringify({ detail: "synthetic invoice failure", status });
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => new Response(body, {
      status, headers: { "content-type": "application/json", "cache-control": "public, max-age=600" },
    }));
    vi.stubGlobal("fetch", fetcher);

    const response = await invoiceRoute("POST", path);

    expect(response.status).toBe(status);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(await response.text()).toBe(body);
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it.each(routes)("keeps V3 %s fetch errors generic and private", async (_name, path) => {
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>()
      .mockRejectedValueOnce(new Error("synthetic private upstream error"));
    vi.stubGlobal("fetch", fetcher);

    const response = await invoiceRoute("POST", path);

    expect(response.status).toBe(500);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(await response.text()).toBe("Internal Server Error");
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it.each(routes)("keeps V3 %s credential failures private before fetch", async (_name, path) => {
    const { cookies } = await import("next/headers");
    vi.mocked(cookies).mockRejectedValueOnce(new Error("synthetic private cookie failure"));
    const fetcher = vi.fn();
    vi.stubGlobal("fetch", fetcher);

    const response = await invoiceRoute("POST", path);

    expect(response.status).toBe(500);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(await response.text()).toBe("Internal Server Error");
    expect(fetcher).not.toHaveBeenCalled();
  });

  const wrongMethodCases: Array<[string, "GET" | "PATCH", string[]]> = [
    ["GET issue", "GET", issuePath],
    ["PATCH issue", "PATCH", issuePath],
    ["GET reconcile", "GET", reconcilePath],
    ["PATCH reconcile", "PATCH", reconcilePath],
  ];
  it.each(wrongMethodCases)("does not widen V3 privacy to %s", async (_name, method, path) => {
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => new Response("ordinary", {
      status: 200, headers: { "cache-control": "public, max-age=600" },
    }));
    vi.stubGlobal("fetch", fetcher);

    const { request, response } = await invoiceRouteWithRequest(method, path);

    expect(response.status).toBe(200);
    expect(response.headers.get("cache-control")).toBe("public, max-age=600");
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][1].redirect).toBeUndefined();
    expect(fetcher.mock.calls[0][1].signal).toBeUndefined();
    expect(fetcher.mock.calls[0][1].method).toBe(method);
    if (method === "GET") expect(request.bodyUsed).toBe(false);
  });

  const neighboringCases: Array<[string, string[]]> = [
    ["unicode id", ["sales", "deals", "٤٢", "invoice-issuance-v3"]],
    ["newline id", ["sales", "deals", "42\n", "invoice-issuance-v3"]],
    ["near endpoint", ["sales", "deals", "42", "invoice-issuance-v3-extra"]],
    ["double trailing slash", [...issuePath, "", ""]],
  ];
  it.each(neighboringCases)("does not widen V3 privacy to %s", async (_name, path) => {
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => new Response("ordinary", {
      status: 201, headers: { "cache-control": "public, max-age=600" },
    }));
    vi.stubGlobal("fetch", fetcher);

    const { response } = await invoiceRouteWithRequest("POST", path);

    expect(response.status).toBe(201);
    expect(response.headers.get("cache-control")).toBe("public, max-age=600");
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][1].redirect).toBeUndefined();
    expect(fetcher.mock.calls[0][1].signal).toBeUndefined();
  });
});

describe("G03 exact document snapshot privacy", () => {
  const path = ["sales", "documents", "42", "snapshot"];

  it.each([200, 401, 403, 404, 409, 503])("preserves snapshot status and body with private no-store for %s", async status => {
    const body = JSON.stringify({ synthetic_snapshot: { document_id: 42 }, status });
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => new Response(body, {
      status, headers: { "content-type": "application/json", "cache-control": "public, max-age=3600" },
    }));
    vi.stubGlobal("fetch", fetcher);
    const response = await invoiceRoute("GET", path);
    expect(response.status).toBe(status); expect(await response.text()).toBe(body);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][0]).toMatch(/\/sales\/documents\/42\/snapshot$/);
    expect(fetcher.mock.calls[0][1]).toMatchObject({ method: "GET", cache: "no-store" });
    expect(fetcher.mock.calls[0][1].body).toBeUndefined();
  });

  it("adds private no-store to a snapshot without an upstream cache header", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response('{"document_id":42}', { headers: { "content-type": "application/json" } })));
    const response = await invoiceRoute("GET", path);
    expect(response.status).toBe(200); expect(await response.json()).toEqual({ document_id: 42 });
    expect(response.headers.get("cache-control")).toBe("private, no-store");
  });

  it.each(["credentials", "fetch", "body"])("keeps local snapshot %s failure private and generic", async phase => {
    const { cookies } = await import("next/headers");
    const upstream = new Response('{"document_id":42}');
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => {
      if (phase === "fetch") throw new Error("synthetic secret snapshot network fault");
      return upstream;
    });
    if (phase === "credentials") vi.mocked(cookies).mockRejectedValueOnce(new Error("synthetic secret snapshot cookie"));
    if (phase === "body") vi.spyOn(upstream, "arrayBuffer").mockRejectedValueOnce(new Error("synthetic secret snapshot body"));
    vi.stubGlobal("fetch", fetcher);
    const response = await invoiceRoute("GET", path);
    expect(response.status).toBe(500); expect(await response.text()).toBe("Internal Server Error");
    expect(response.headers.get("content-type")).toContain("text/plain");
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(fetcher).toHaveBeenCalledTimes(phase === "credentials" ? 0 : 1);
  });

  it.each([
    ["trailing-slash", ["sales", "documents", "42", "snapshot", ""], ""],
    ["query", path, "?untrusted=extra"],
    ["ascii-leading-zero", ["sales", "documents", "00042", "snapshot"], ""],
  ] as const)("keeps exact snapshot %s private", async (_name, segments, query) => {
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => new Response("{}"));
    vi.stubGlobal("fetch", fetcher);
    const req = new NextRequest(`http://localhost/api/${segments.join("/")}${query}`);
    const response = await GET(req, { params: Promise.resolve({ path: [...segments] }) });
    expect(response.status).toBe(200); expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(fetcher.mock.calls[0][0]).toContain(`/${segments.join("/")}${query}`);
  });

  it.each([
    ["unicode-id", "GET", ["sales", "documents", "٤٢", "snapshot"]],
    ["newline-id", "GET", ["sales", "documents", "42\n", "snapshot"]],
    ["nonnumeric-id", "GET", ["sales", "documents", "not-an-id", "snapshot"]],
    ["near-path", "GET", ["sales", "documents", "42", "snapshot-extra"]],
    ["extra-segment", "GET", ["sales", "documents", "42", "snapshot", "extra"]],
    ["wrong-resource", "GET", ["sales", "deals", "42", "snapshot"]],
    ["double-slash", "GET", ["sales", "documents", "42", "snapshot", "", ""]],
    ["post", "POST", path], ["patch", "PATCH", path], ["head", "HEAD", path],
  ] as const)("does not widen snapshot privacy to %s", async (_name, method, segments) => {
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => new Response("{}", {
      headers: { "cache-control": "public, max-age=60" },
    }));
    vi.stubGlobal("fetch", fetcher);
    // The shared exported handler sees the real method, including HEAD, without adding a new export.
    const req = new NextRequest(`http://localhost/api/${segments.join("/")}`, { method });
    const response = await GET(req, { params: Promise.resolve({ path: [...segments] }) });
    expect(response.headers.get("cache-control")).toBe("public, max-age=60");
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it("does not catch a neighboring snapshot failure as private", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => { throw new Error("synthetic neighboring snapshot fault"); }));
    await expect(invoiceRoute("GET", ["sales", "documents", "42", "snapshot-extra"]))
      .rejects.toThrow("synthetic neighboring snapshot fault");
  });
});

describe("G04 ordinary task-create command BFF", () => {
  const createPath = ["sales", "deals", "42", "task-commands"];
  const receiptPath = [...createPath, "550e8400-e29b-41d4-a716-446655440000"];
  const contextPath = ["sales", "deals", "42", "task-command-context"];
  const routes: Array<["POST" | "GET", string[], number]> = [
    ["POST", createPath, 201],
    ["GET", receiptPath, 200],
    ["GET", contextPath, 200],
  ];

  it.each(routes)("proxies exact %s task command path %s with status %i", async (method, path, status) => {
    const body = '{"state":"committed","synthetic":true}';
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => new Response(body, {
      status,
      headers: { "content-type": "application/json", "cache-control": "public, max-age=600" },
    }));
    vi.stubGlobal("fetch", fetcher);

    const { request, response } = await invoiceRouteWithRequest(method, [...path], '{"title":"Call"}', {
      "content-type": "application/json",
    });

    expect(response.status).toBe(status);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(await response.text()).toBe(body);
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][0]).toContain(`/${path.join("/")}`);
    expect(fetcher.mock.calls[0][1]).toMatchObject({
      method, redirect: "manual", cache: "no-store", signal: request.signal,
    });
    expect(fetcher.mock.calls[0][1].signal).toBe(request.signal);
    if (method === "POST") expect(fetcher.mock.calls[0][1].body).toBeInstanceOf(ArrayBuffer);
    else expect(fetcher.mock.calls[0][1].body).toBeUndefined();
  });

  it.each(routes)("passes through a real abort event for %s task command path %s", async (method, path) => {
    const controller = new AbortController();
    let markFetchStarted!: () => void;
    const fetchStarted = new Promise<void>(resolve => { markFetchStarted = resolve; });
    let rejectPendingFetch: ((reason?: unknown) => void) | undefined;
    let removeAbortListener: (() => void) | undefined;
    let responsePromise: Promise<Response> | undefined;
    let primaryError: unknown;
    let failed = false;
    const bounded = <T>(promise: Promise<T>, label: string) => new Promise<T>((resolve, reject) => {
      const timeout = setTimeout(() => reject(new Error(label)), 2_000);
      promise.then(
        value => { clearTimeout(timeout); resolve(value); },
        error => { clearTimeout(timeout); reject(error); },
      );
    });
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>((_url, init) =>
      new Promise<Response>((_resolve, reject) => {
        rejectPendingFetch = reject;
        const signal = init.signal;
        if (!signal) {
          markFetchStarted();
          reject(new Error("request signal missing"));
          return;
        }
        const rejectOnAbort = () => reject(new DOMException("Synthetic abort", "AbortError"));
        signal.addEventListener("abort", rejectOnAbort, { once: true });
        removeAbortListener = () => signal.removeEventListener("abort", rejectOnAbort);
        if (signal.aborted) rejectOnAbort();
        markFetchStarted();
      }),
    );
    vi.stubGlobal("fetch", fetcher);
    const request = new NextRequest(`http://localhost/api/${path.join("/")}`, {
      method,
      signal: controller.signal,
      ...(method === "POST" ? { body: '{"title":"Call"}' } : {}),
    });
    const context = { params: Promise.resolve({ path: [...path] }) };

    try {
      responsePromise = method === "GET" ? GET(request, context) : POST(request, context);
      const fetchEntry = Promise.race([
        fetchStarted,
        responsePromise.then(
          () => { throw new Error("Private proxy completed before entering fetch"); },
          error => { throw error; },
        ),
      ]);
      await bounded(fetchEntry, "Timed out waiting for task-command fetch entry");
      expect(fetcher).toHaveBeenCalledTimes(1);
      expect(fetcher.mock.calls[0][1].signal).toBe(request.signal);
      controller.abort();
      expect(request.signal.aborted).toBe(true);
      const response = await bounded(responsePromise, "Timed out draining aborted task-command proxy");
      expect(response.status).toBe(500);
      expect(response.headers.get("cache-control")).toBe("private, no-store");
      expect(await response.text()).toBe("Internal Server Error");
      expect(fetcher).toHaveBeenCalledTimes(1);
    } catch (error) {
      failed = true;
      primaryError = error;
    } finally {
      if (!controller.signal.aborted) controller.abort();
      rejectPendingFetch?.(new DOMException("Task-command test cleanup", "AbortError"));
      removeAbortListener?.();
      if (responsePromise) {
        try {
          await bounded(responsePromise.then(() => undefined, () => undefined),
            "Timed out cleaning up aborted task-command proxy");
        } catch (cleanupError) {
          if (!failed) {
            failed = true;
            primaryError = cleanupError;
          }
        }
      }
    }
    if (failed) throw primaryError;
  });

  it.each(routes)("accepts one trailing slash on %s task command path %s with status %i", async (method, path, status) => {
    const fetcher = vi.fn(async () => new Response("ok", { status }));
    vi.stubGlobal("fetch", fetcher);
    const { request, response } = await invoiceRouteWithRequest(method, [...path, ""]);
    expect(response.status).toBe(status);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][1]).toMatchObject({ redirect: "manual", signal: request.signal });
    expect(fetcher.mock.calls[0][1].signal).toBe(request.signal);
  });

  const redirectCases = routes.flatMap(([method, path]) =>
    [301, 302, 303, 307, 308].map(status => [method, path, status] as const),
  );
  it.each(redirectCases)("refuses redirect for %s task command path %s with status %i", async (method, path, status) => {
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => new Response("private redirect", {
      status,
      headers: { location: "https://private.example.invalid/task", "cache-control": "public, max-age=600" },
    }));
    vi.stubGlobal("fetch", fetcher);
    const { request, response } = await invoiceRouteWithRequest(method, [...path]);
    expect(response.status).toBe(502);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(response.headers.get("location")).toBeNull();
    expect(await response.text()).toBe("Request redirect refused");
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][1]).toMatchObject({ redirect: "manual", signal: request.signal });
    expect(fetcher.mock.calls[0][1].signal).toBe(request.signal);
  });

  it("refuses a response marked redirected even when upstream status is successful", async () => {
    const upstream = {
      status: 200,
      statusText: "OK",
      redirected: true,
      headers: new Headers({ location: "https://private.example.invalid/task" }),
    } as Response;
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => upstream);
    vi.stubGlobal("fetch", fetcher);
    const { request, response } = await invoiceRouteWithRequest("GET", [...receiptPath]);
    expect(response.status).toBe(502);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(response.headers.get("location")).toBeNull();
    expect(await response.text()).toBe("Request redirect refused");
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][1]).toMatchObject({ redirect: "manual", signal: request.signal });
  });

  const upstreamErrorCases = routes.flatMap(([method, path]) =>
    [401, 403, 404, 409, 422, 503].map(status => [method, path, status] as const),
  );
  it.each(upstreamErrorCases)("preserves upstream response for %s task command path %s with status %i", async (method, path, status) => {
    const body = JSON.stringify({ detail: "synthetic task-command result" });
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => new Response(body, {
      status, headers: { "content-type": "application/json", "cache-control": "public, max-age=600" },
    }));
    vi.stubGlobal("fetch", fetcher);
    const response = await invoiceRoute(method, [...path]);
    expect(response.status).toBe(status);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(await response.text()).toBe(body);
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  const failureCases = routes.flatMap(([method, path]) =>
    ["credentials", "fetch", "body"].map(phase => [method, path, phase] as const),
  );
  it.each(failureCases)("keeps %s task-command path %s %s failure generic and private", async (method, path, phase) => {
    const { cookies } = await import("next/headers");
    const upstream = new Response("synthetic body failure");
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => {
      if (phase === "fetch") throw new Error("synthetic task-command fetch secret");
      return upstream;
    });
    if (phase === "credentials") vi.mocked(cookies).mockRejectedValueOnce(new Error("synthetic task-command cookie secret"));
    if (phase === "body") vi.spyOn(upstream, "arrayBuffer").mockRejectedValueOnce(new Error("synthetic task-command body secret"));
    vi.stubGlobal("fetch", fetcher);

    const response = await invoiceRoute(method, [...path]);
    expect(response.status).toBe(500);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(await response.text()).toBe("Internal Server Error");
    expect(fetcher).toHaveBeenCalledTimes(phase === "credentials" ? 0 : 1);
  });

  it.each([
    ["invalid-id", "POST", "task-commands"], ["-42", "GET", "task-command-context"],
    ["４２", "GET", "task-command-context"],
  ] as const)("keeps malformed nonempty deal ID %s private on proxy failure", async (dealId, method, endpoint) => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("synthetic private failure")));
    const response = await invoiceRoute(method, ["sales", "deals", dealId, endpoint]);
    expect(response.status).toBe(500);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(await response.text()).toBe("Internal Server Error");
  });

  it("refuses redirects and remains private for a negative deal ID", async () => {
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => new Response("private redirect", {
      status: 302,
      headers: { location: "https://private.example.invalid/task", "cache-control": "public, max-age=600" },
    }));
    vi.stubGlobal("fetch", fetcher);
    const { request, response } = await invoiceRouteWithRequest(
      "POST", ["sales", "deals", "-42", "task-commands"],
    );
    expect(response.status).toBe(502);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(response.headers.get("location")).toBeNull();
    expect(await response.text()).toBe("Request redirect refused");
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][1]).toMatchObject({ redirect: "manual", signal: request.signal });
  });

  it("keeps a negative-ID upstream response private", async () => {
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => new Response("not found", {
      status: 404, headers: { "cache-control": "public, max-age=600" },
    }));
    vi.stubGlobal("fetch", fetcher);
    const response = await invoiceRoute("GET", ["sales", "deals", "-42", "task-commands", receiptPath[4]]);
    expect(response.status).toBe(404);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it("keeps a negative-ID task context backend validation response private", async () => {
    const body = JSON.stringify({ detail: "synthetic malformed deal ID" });
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => new Response(body, {
      status: 422, headers: { "content-type": "application/json", "cache-control": "public, max-age=600" },
    }));
    vi.stubGlobal("fetch", fetcher);
    const response = await invoiceRoute("GET", ["sales", "deals", "-42", "task-command-context"]);
    expect(response.status).toBe(422);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(await response.text()).toBe(body);
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][1]).toMatchObject({ redirect: "manual" });
  });

  it.each([
    ["POST neighbor", "POST", ["sales", "deals", "42", "task-commands-extra"]],
    ["GET create path", "GET", createPath],
    ["POST extra segment", "POST", [...createPath, "extra"]],
    ["GET empty request key", "GET", [...createPath, ""]],
    ["GET extra segment", "GET", [...receiptPath, "extra"]],
    ["GET double trailing slash", "GET", [...receiptPath, "", ""]],
    ["GET context neighbor", "GET", ["sales", "deals", "42", "task-command-context-extra"]],
    ["GET context extra segment", "GET", [...contextPath, "extra"]],
    ["GET context empty deal ID", "GET", ["sales", "deals", "", "task-command-context"]],
    ["GET context double trailing slash", "GET", [...contextPath, "", ""]],
    ["POST context method", "POST", contextPath],
    ["PATCH context method", "PATCH", contextPath],
    ["PATCH exact-looking path", "PATCH", createPath],
  ] as const)("does not widen task-command privacy to %s", async (_name, method, path) => {
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => new Response("ordinary", {
      status: 200, headers: { "cache-control": "public, max-age=60" },
    }));
    vi.stubGlobal("fetch", fetcher);
    const response = await invoiceRoute(method, [...path]);
    expect(response.status).toBe(200);
    expect(response.headers.get("cache-control")).toBe("public, max-age=60");
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][1].redirect).toBeUndefined();
    expect(fetcher.mock.calls[0][1].signal).toBeUndefined();
  });

  it("does not classify HEAD on the task context path as private", async () => {
    const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => new Response("ordinary", {
      status: 200, headers: { "cache-control": "public, max-age=60" },
    }));
    vi.stubGlobal("fetch", fetcher);
    const request = new NextRequest(`http://localhost/api/${contextPath.join("/")}`, { method: "HEAD" });
    const response = await GET(request, { params: Promise.resolve({ path: [...contextPath] }) });
    expect(response.status).toBe(200);
    expect(response.headers.get("cache-control")).toBe("public, max-age=60");
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][1].method).toBe("HEAD");
    expect(fetcher.mock.calls[0][1].redirect).toBeUndefined();
    expect(fetcher.mock.calls[0][1].signal).toBeUndefined();
  });
});
