export type DealNextStepSnapshotV3 = Readonly<{
  owner_id: number | null;
  funnel: string;
  stage: string;
  next_step: string | null;
  next_step_at: string | null;
  next_step_at_provenance: "unknown" | "not_applicable";
}>;

type MinskWallTimeResolution = Readonly<{
  wall_time: string;
  zone_key: "Europe/Minsk";
  tzdata_version: string;
  tzif_sha256: string;
  utc_datetime: string;
  utc_offset_seconds: number;
  context_fingerprint: string;
}>;

type DealNextStepApiErrorCode =
  | "invalid-input"
  | "invalid-context"
  | "invalid-resolution"
  | "read-failed"
  | "resolver-rejected"
  | "resolver-unavailable"
  | "crypto-unavailable";

class DealNextStepApiError extends Error {
  constructor(readonly code: DealNextStepApiErrorCode, readonly status?: number) {
    super("Контекст следующего шага не подтверждён; отправка команды не разрешена.");
    this.name = "DealNextStepApiError";
  }
}

const DIGEST = /^[0-9a-f]{64}$/;

const WALL_TIME = /^([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})$/;

const AWARE_TIME = /^([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.([0-9]{1,6}))?(Z|[+-][0-9]{2}:[0-9]{2})$/;

type JsonObject = Record<string, unknown>;

const object = (value: unknown): value is JsonObject => typeof value === "object" && value !== null && !Array.isArray(value)
  && (Object.getPrototypeOf(value) === Object.prototype || Object.getPrototypeOf(value) === null);

const exact = (value: unknown, keys: readonly string[]): value is JsonObject => object(value)
  && Object.keys(value).length === keys.length && keys.every(key => Object.hasOwn(value, key));

const safeInteger = (value: unknown): value is number => typeof value === "number" && Number.isSafeInteger(value);

const wholeMatch = (pattern: RegExp, value: string): RegExpExecArray | null => {
  const match = pattern.exec(value);
  return match?.[0] === value ? match : null;
};

const fail = (code: DealNextStepApiErrorCode): never => { throw new DealNextStepApiError(code); };

function isWellFormedUnicode(value: string): boolean {
  for (let index = 0; index < value.length; index += 1) {
    const unit = value.charCodeAt(index);
    if (unit >= 0xd800 && unit <= 0xdbff) {
      const next = value.charCodeAt(index + 1);
      if (!(next >= 0xdc00 && next <= 0xdfff)) return false;
      index += 1;
    } else if (unit >= 0xdc00 && unit <= 0xdfff) return false;
  }
  return true;
}

function validCalendar(match: RegExpExecArray): boolean {
  const [year, month, day, hour, minute, second] = match.slice(1, 7).map(Number);
  const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
  const days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
  return year > 0 && month >= 1 && month <= 12 && day >= 1 && day <= days[month - 1]
    && hour <= 23 && minute <= 59 && second <= 59;
}

function wallTime(value: unknown): value is string {
  if (typeof value !== "string" || !isWellFormedUnicode(value)) return false;
  const match = wholeMatch(WALL_TIME, value);
  return match !== null && validCalendar(match);
}

function awareTime(value: unknown): value is string {
  if (typeof value !== "string" || !isWellFormedUnicode(value)) return false;
  const match = wholeMatch(AWARE_TIME, value);
  if (match === null || !validCalendar(match)) return false;
  const zone = match[8];
  if (zone === "Z") return true;
  const offsetHour = Number(zone.slice(1, 3)), offsetMinute = Number(zone.slice(4, 6));
  return offsetHour <= 23 && offsetMinute <= 59;
}

export function canonicalUtc(value: unknown): string {
  if (!awareTime(value)) return fail("invalid-resolution");
  const match = wholeMatch(AWARE_TIME, value);
  if (match === null || !(match[8] === "Z" || match[8] === "+00:00")) return fail("invalid-resolution");
  const micros = (match[7] ?? "").padEnd(6, "0");
  const fraction = micros === "000000" ? "" : `.${micros}`;
  return `${value.slice(0, 19)}${fraction}Z`;
}

function wellFormedJsonStrings(value: unknown): boolean {
  if (typeof value === "string") return isWellFormedUnicode(value);
  if (Array.isArray(value)) return value.every(wellFormedJsonStrings);
  if (object(value)) return Object.keys(value).every(key => isWellFormedUnicode(key) && wellFormedJsonStrings(value[key]));
  return true;
}

function canonicalJson(value: unknown): string {
  if (!wellFormedJsonStrings(value)) return fail("invalid-input");
  if (Array.isArray(value)) return `[${value.map(item => canonicalJson(item)).join(",")}]`;
  if (object(value)) {
    return `{${Object.keys(value).sort().map(key => `${JSON.stringify(key)}:${canonicalJson(value[key])}`).join(",")}}`;
  }
  const encoded = JSON.stringify(value);
  if (encoded === undefined) return fail("invalid-input");
  return encoded;
}

export async function sha256Hex(value: unknown): Promise<string> {
  if (!globalThis.crypto?.subtle || typeof TextEncoder === "undefined") return fail("crypto-unavailable");
  try {
    const digest = await globalThis.crypto.subtle.digest("SHA-256", new TextEncoder().encode(canonicalJson(value)));
    return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("");
  } catch {
    return fail("invalid-input");
  }
}

const RESOLUTION_KEYS = ["wall_time", "zone_key", "tzdata_version", "tzif_sha256", "utc_datetime",
  "utc_offset_seconds", "context_fingerprint"] as const;

function resolutionOf(value: unknown, expectedWallTime: string): MinskWallTimeResolution {
  if (!exact(value, RESOLUTION_KEYS) || value.wall_time !== expectedWallTime || !wallTime(value.wall_time)
    || value.zone_key !== "Europe/Minsk" || typeof value.tzdata_version !== "string"
    || !/^[A-Za-z0-9][A-Za-z0-9.+!_-]{0,127}$/.test(value.tzdata_version)
    || typeof value.tzif_sha256 !== "string" || !wholeMatch(DIGEST, value.tzif_sha256)
    || !awareTime(value.utc_datetime) || !(value.utc_datetime.endsWith("Z") || value.utc_datetime.endsWith("+00:00"))
    || !safeInteger(value.utc_offset_seconds) || typeof value.context_fingerprint !== "string"
    || !wholeMatch(DIGEST, value.context_fingerprint)) return fail("invalid-resolution");
  return Object.freeze({ wall_time: value.wall_time, zone_key: "Europe/Minsk", tzdata_version: value.tzdata_version,
    tzif_sha256: value.tzif_sha256, utc_datetime: value.utc_datetime,
    utc_offset_seconds: value.utc_offset_seconds, context_fingerprint: value.context_fingerprint });
}

function fingerprintUtcTimestamp(value: string): string {
  const utc = canonicalUtc(value).slice(0, -1);
  const fractionAt = utc.indexOf(".");
  const whole = fractionAt < 0 ? utc : utc.slice(0, fractionAt);
  const micros = fractionAt < 0 ? "000000" : utc.slice(fractionAt + 1).padEnd(6, "0");
  return `${whole}.${micros}+00:00`;
}

async function verifyResolutionFingerprint(resolution: MinskWallTimeResolution): Promise<void> {
  // This checks response self-consistency; the browser trusts the same-origin server for TZif interpretation.
  const computed = await sha256Hex({
    contract: "minsk-wall-time-v1",
    zone_key: resolution.zone_key,
    tzdata_version: resolution.tzdata_version,
    tzif_sha256: resolution.tzif_sha256,
    wall_time: resolution.wall_time,
    utc_datetime: fingerprintUtcTimestamp(resolution.utc_datetime),
    utc_offset_seconds: resolution.utc_offset_seconds,
  });
  if (computed !== resolution.context_fingerprint) return fail("invalid-resolution");
}

async function getJson(path: string, resolver: boolean, signal?: AbortSignal): Promise<unknown> {
  let response: Response;
  try {
    response = await fetch(path, { method: "GET", cache: "no-store", mode: "same-origin",
      credentials: "same-origin", redirect: "error", ...(signal ? { signal } : {}) });
  } catch {
    return fail("read-failed");
  }
  let value: unknown;
  try { value = await response.json(); }
  catch { return fail("read-failed"); }
  if (response.status !== 200) {
    if (resolver && response.status === 422 && object(value) && object(value.detail)
      && typeof value.detail.code === "string" && ["invalid_input", "nonexistent", "ambiguous", "out_of_range"].includes(value.detail.code)) {
      throw new DealNextStepApiError("resolver-rejected", 422);
    }
    if (resolver && response.status === 503) throw new DealNextStepApiError("resolver-unavailable", 503);
    throw new DealNextStepApiError("read-failed", response.status);
  }
  return value;
}

export async function resolveDealNextStepWallTime(rawWallTime: string): Promise<MinskWallTimeResolution> {
  const requestedWallTime = rawWallTime;
  if (!wallTime(requestedWallTime)) return fail("invalid-input");
  const query = new URLSearchParams({ wall_time: requestedWallTime });
  const value = await getJson(`/api/sales/next-step-wall-time/resolve?${query}`, true);
  const resolution = resolutionOf(value, requestedWallTime);
  await verifyResolutionFingerprint(resolution);
  return resolution;
}
