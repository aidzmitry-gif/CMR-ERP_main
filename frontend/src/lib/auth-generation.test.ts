import { afterEach, describe, expect, it, vi } from "vitest";

import {
  AUTH_GENERATION_COOKIE_NAME,
  captureAuthGeneration,
  parseAuthGenerationCookie,
} from "./auth-generation";

const GENERATION_A1 = "123e4567-e89b-42d3-a456-426614174000";
const GENERATION_B = "223e4567-e89b-42d3-a456-426614174000";
const GENERATION_A2 = "323e4567-e89b-42d3-a456-426614174000";

afterEach(() => vi.unstubAllGlobals());

describe("auth generation cookie capture", () => {
  it("returns the exact single canonical UUIDv4 and ignores unrelated cookies", () => {
    expect(parseAuthGenerationCookie(
      `theme=dark; \t${AUTH_GENERATION_COOKIE_NAME}=${GENERATION_A1}; role=sales`,
    )).toBe(GENERATION_A1);
  });

  it("returns null when the target cookie is absent", () => {
    expect(parseAuthGenerationCookie("theme=dark; role=sales")).toBeNull();
  });

  it("returns null for an empty target value", () => {
    expect(parseAuthGenerationCookie(`${AUTH_GENERATION_COOKIE_NAME}=`)).toBeNull();
  });

  it("rejects duplicate target cookies even when their values match", () => {
    expect(parseAuthGenerationCookie(
      `${AUTH_GENERATION_COOKIE_NAME}=${GENERATION_A1}; ${AUTH_GENERATION_COOKIE_NAME}=${GENERATION_A1}`,
    )).toBeNull();
  });

  it("rejects duplicate target cookies with different values", () => {
    expect(parseAuthGenerationCookie(
      `${AUTH_GENERATION_COOKIE_NAME}=${GENERATION_A1}; ${AUTH_GENERATION_COOKIE_NAME}=${GENERATION_B}`,
    )).toBeNull();
  });

  it.each([
    ["CR", "\r"],
    ["LF", "\n"],
    ["non-breaking space", "\u00a0"],
  ])("rejects %s before a target cookie", (_label, whitespace) => {
    expect(parseAuthGenerationCookie(
      `${whitespace}${AUTH_GENERATION_COOKIE_NAME}=${GENERATION_A1}`,
    )).toBeNull();
  });

  it.each([
    `${AUTH_GENERATION_COOKIE_NAME} =bad; ${AUTH_GENERATION_COOKIE_NAME}=${GENERATION_A1}`,
    `${AUTH_GENERATION_COOKIE_NAME}=${GENERATION_A1}; ${AUTH_GENERATION_COOKIE_NAME} =bad`,
  ])("rejects a malformed spaced-name candidate next to a valid cookie: %s", (header) => {
    expect(parseAuthGenerationCookie(header)).toBeNull();
  });

  it.each([
    `${AUTH_GENERATION_COOKIE_NAME}; ${AUTH_GENERATION_COOKIE_NAME}=${GENERATION_A1}`,
    `${AUTH_GENERATION_COOKIE_NAME}=${GENERATION_A1}; ${AUTH_GENERATION_COOKIE_NAME}`,
  ])("rejects a bare target candidate next to a valid cookie: %s", (header) => {
    expect(parseAuthGenerationCookie(header)).toBeNull();
  });

  it.each([
    ["uppercase UUID", GENERATION_A1.toUpperCase()],
    ["wrong UUID version", "123e4567-e89b-12d3-a456-426614174000"],
    ["wrong UUID variant", "123e4567-e89b-42d3-7456-426614174000"],
    ["truncated UUID", GENERATION_A1.slice(0, -1)],
    ["percent-escaped UUID", GENERATION_A1.replaceAll("-", "%2D")],
    ["surrounding value whitespace", ` ${GENERATION_A1} `],
    ["extra value suffix", `${GENERATION_A1}x`],
    ["braced UUID", `{${GENERATION_A1}}`],
  ])("rejects noncanonical format: %s", (_label, value) => {
    expect(parseAuthGenerationCookie(`${AUTH_GENERATION_COOKIE_NAME}=${value}`)).toBeNull();
  });

  it("captures the exact current browser cookie value", () => {
    vi.stubGlobal("document", {
      cookie: `theme=dark; ${AUTH_GENERATION_COOKIE_NAME}=${GENERATION_A1}`,
    });

    expect(captureAuthGeneration()).toBe(GENERATION_A1);
  });

  it("fails closed when document is unavailable during SSR", () => {
    vi.stubGlobal("document", undefined);

    expect(captureAuthGeneration()).toBeNull();
  });

  it("fails closed when reading document.cookie throws", () => {
    const unreadableDocument = Object.defineProperty({}, "cookie", {
      get() {
        throw new Error("cookie read denied");
      },
    });
    vi.stubGlobal("document", unreadableDocument);

    expect(captureAuthGeneration()).toBeNull();
  });

  it("can be imported without document during SSR", async () => {
    vi.resetModules();
    vi.stubGlobal("document", undefined);

    try {
      const importedModule = await import("./auth-generation");
      expect(importedModule.parseAuthGenerationCookie(
        `${AUTH_GENERATION_COOKIE_NAME}=${GENERATION_A1}`,
      )).toBe(GENERATION_A1);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("preserves distinct synthetic generations across an A-to-B-to-A identity cycle", () => {
    let currentCookie = `${AUTH_GENERATION_COOKIE_NAME}=${GENERATION_A1}`;
    vi.stubGlobal("document", {
      get cookie() {
        return currentCookie;
      },
    });

    const firstA = captureAuthGeneration();
    currentCookie = `${AUTH_GENERATION_COOKIE_NAME}=${GENERATION_B}`;
    const between = captureAuthGeneration();
    currentCookie = `${AUTH_GENERATION_COOKIE_NAME}=${GENERATION_A2}`;
    const secondA = captureAuthGeneration();

    expect([firstA, between, secondA]).toEqual([GENERATION_A1, GENERATION_B, GENERATION_A2]);
    expect(secondA).not.toBe(firstA);
  });
});
