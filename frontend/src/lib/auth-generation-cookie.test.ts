import { afterEach, describe, expect, it, vi } from "vitest";

import { AUTH_GENERATION_COOKIE_NAME } from "@/lib/auth-generation";
import {
  authGenerationCookieOptions,
  prepareAuthGenerationCookie,
  writeAuthGenerationCookie,
} from "@/lib/auth-generation-cookie";

const YEAR = 60 * 60 * 24 * 365;

afterEach(() => vi.unstubAllGlobals());

describe("auth generation cookie writer", () => {
  it("prepares a fresh canonical UUIDv4 for each generation", () => {
    const first = prepareAuthGenerationCookie("test");
    const second = prepareAuthGenerationCookie("test");

    expect(first?.value).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
    expect(second?.value).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
    expect(second?.value).not.toBe(first?.value);
  });

  it("uses Secure only in production with host-only browser-readable attributes", () => {
    expect(authGenerationCookieOptions("production")).toEqual({
      path: "/", httpOnly: false, sameSite: "lax", maxAge: YEAR, secure: true,
    });
  });

  it.each(["development", "test"])("keeps local HTTP mode usable in %s", (nodeEnv) => {
    expect(authGenerationCookieOptions(nodeEnv)).toEqual({
      path: "/", httpOnly: false, sameSite: "lax", maxAge: YEAR, secure: false,
    });
  });

  it("fails closed for an unknown runtime mode", () => {
    expect(authGenerationCookieOptions(undefined)).toBeNull();
    expect(prepareAuthGenerationCookie("preview")).toBeNull();
  });

  it("fails closed when cryptographic UUID generation throws", () => {
    vi.stubGlobal("crypto", {
      randomUUID() {
        throw new Error("crypto unavailable");
      },
    });

    expect(prepareAuthGenerationCookie("test")).toBeNull();
  });

  it("writes the prepared value exactly once with the selected attributes", () => {
    const prepared = prepareAuthGenerationCookie("test");
    const setter = vi.fn();

    expect(prepared).not.toBeNull();
    writeAuthGenerationCookie(setter, prepared!);

    expect(setter).toHaveBeenCalledTimes(1);
    expect(setter).toHaveBeenCalledWith(AUTH_GENERATION_COOKIE_NAME, prepared!.value, {
      path: "/", httpOnly: false, sameSite: "lax", maxAge: YEAR, secure: false,
    });
  });
});
