import {
  AUTH_GENERATION_COOKIE_NAME,
  isCanonicalAuthGeneration,
} from "@/lib/auth-generation";

const YEAR = 60 * 60 * 24 * 365;

export type AuthGenerationCookieOptions = {
  path: "/";
  httpOnly: false;
  sameSite: "lax";
  maxAge: number;
  secure: boolean;
};

export type PreparedAuthGenerationCookie = {
  value: string;
  options: AuthGenerationCookieOptions;
};

export type AuthGenerationCookieSetter = (
  name: string,
  value: string,
  options: AuthGenerationCookieOptions,
) => void;

export function authGenerationCookieOptions(
  nodeEnv: string | undefined,
): AuthGenerationCookieOptions | null {
  if (nodeEnv !== "production" && nodeEnv !== "development" && nodeEnv !== "test") return null;
  return {
    path: "/",
    httpOnly: false,
    sameSite: "lax",
    maxAge: YEAR,
    secure: nodeEnv === "production",
  };
}

/** Prepare before changing credentials; an unsupported runtime or crypto error fails closed. */
export function prepareAuthGenerationCookie(
  nodeEnv: string | undefined = process.env.NODE_ENV,
): PreparedAuthGenerationCookie | null {
  const options = authGenerationCookieOptions(nodeEnv);
  if (!options) return null;

  try {
    const value = globalThis.crypto.randomUUID();
    if (!isCanonicalAuthGeneration(value)) return null;
    return { value, options };
  } catch {
    return null;
  }
}

export function writeAuthGenerationCookie(
  set: AuthGenerationCookieSetter,
  prepared: PreparedAuthGenerationCookie,
): void {
  set(AUTH_GENERATION_COOKIE_NAME, prepared.value, prepared.options);
}
