export const AUTH_GENERATION_COOKIE_NAME = "aios_auth_generation";

const UUID_V4_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

export function isCanonicalAuthGeneration(value: unknown): value is string {
  return typeof value === "string" && UUID_V4_PATTERN.test(value);
}

/** Parse one exact browser cookie value; this is a UI fence, not authentication. */
export function parseAuthGenerationCookie(cookieHeader: unknown): string | null {
  if (typeof cookieHeader !== "string") return null;

  const values: string[] = [];
  for (const part of cookieHeader.split(";")) {
    let leadingWhitespaceLength = 0;
    while (leadingWhitespaceLength < part.length && /\s/u.test(part[leadingWhitespaceLength])) {
      leadingWhitespaceLength += 1;
    }
    const leadingWhitespace = part.slice(0, leadingWhitespaceLength);
    const entry = part.slice(leadingWhitespaceLength);

    if (leadingWhitespace && !/^[ \t]+$/.test(leadingWhitespace)) {
      if (entry.startsWith(AUTH_GENERATION_COOKIE_NAME)) return null;
      continue;
    }
    if (!entry.startsWith(AUTH_GENERATION_COOKIE_NAME)) continue;
    const suffix = entry.slice(AUTH_GENERATION_COOKIE_NAME.length);
    if (suffix.startsWith("=")) {
      values.push(suffix.slice(1));
      continue;
    }
    if (suffix.length === 0 || /\s/u.test(suffix[0])) return null;
  }

  if (values.length !== 1) return null;
  return isCanonicalAuthGeneration(values[0]) ? values[0] : null;
}

/** Read only when called in the browser; import and SSR never access document.cookie. */
export function captureAuthGeneration(): string | null {
  try {
    if (typeof document === "undefined") return null;
    const cookieHeader = document.cookie;
    return parseAuthGenerationCookie(cookieHeader);
  } catch {
    return null;
  }
}
