import {
  DealItemCatalogApiError,
  CatalogV2WriteError,
  CURRENCY_ATTEMPT_PREFIX,
  catalogV2DefiniteRejection,
  catalogV2Exact,
  catalogV2ReadResponse,
  copyCatalogV2DealIdentity,
  copyCatalogV2Scope,
  freezeCatalogAddCommand,
  type CatalogV2DealIdentity,
  type CatalogV2Scope,
  type CatalogDealItemAddInput,
  type FrozenCatalogAddCommand,
} from "./deal-item-catalog-api";

const MAX_INT32 = 2_147_483_647;
const MAX_MONEY_CENTS = 99_999_999_999_999n;
const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const DIGEST_PATTERN = /^[0-9a-f]{64}$/;
const DATE_PATTERN = /^[0-9]{4}-[0-9]{2}-[0-9]{2}$/;
const CURRENCY_PATTERN = /^[A-Z]{3}$/;
const EDIT_TOKEN_PATTERN = /^[0-9a-f]{64}$/;
const MONEY_PATTERN = /^(0|[1-9][0-9]{0,11})\.([0-9]{2})$/;

export interface CatalogPriceAddInput {
  organizationId: number;
  skuId: number;
  currency: string;
  asOf: string;
  expectedInstallationRevision: number;
  dealId: number;
  qty: string;
  requestKey: string;
}

/** Explicit server context for choosing a catalog price from an existing deal. */
export interface DealCatalogPriceContextInput {
  dealId: number;
  organizationId: number;
  expectedInstallationRevision: number;
}

export interface DealCatalogPriceContext {
  readonly deal_id: number;
  readonly organization_id: number;
  readonly installation_revision: number;
  readonly catalog_price_currency: string | null;
  readonly organization_default_currency: string | null;
  readonly organization_default_revision: number;
  readonly currency: string | null;
  readonly currency_source: "deal" | "organization" | "none";
  readonly currency_active: boolean | null;
  readonly available_currencies: readonly Readonly<{ code: string; title: string }>[];
  readonly as_of: string;
  readonly edit_token: string;
}

export interface DealCatalogPriceCurrencyUpdateInput {
  dealId: number;
  currency: string | null;
  expectedEditToken: string;
}

export type DealCatalogPriceCurrencyUpdate =
  | { status: "saved"; currency: string | null; editToken: string }
  | { status: "conflict" };

export interface CatalogPriceVersionSnapshot {
  readonly id: number;
  readonly organization_id: number;
  readonly sku_id: number;
  readonly currency: string;
  readonly revision: number;
  readonly effective_from: string;
  readonly state: "active" | "withdrawn";
  readonly gross_unit: string | null;
  readonly vat_rate: string | null;
  readonly vat_basis: string | null;
  readonly source_evidence: string;
  readonly actor: string;
  readonly content_digest: string;
}

export interface CatalogPriceAddCapture {
  readonly organization_id: number;
  readonly sku_id: number;
  readonly currency: string;
  readonly as_of: string;
  readonly expected_installation_revision: number;
  readonly selection: Readonly<{
    version_id: number;
    content_digest: string;
    selected_on: string;
    currency: string;
  }>;
  readonly version: CatalogPriceVersionSnapshot;
}

export type CatalogPriceAddPreparation =
  | { status: "ready"; capture: CatalogPriceAddCapture; command: FrozenCatalogAddCommand }
  | { status: "no-current-price" }
  | { status: "withdrawn"; version: CatalogPriceVersionSnapshot };

interface CapturedInput {
  organizationId: number;
  skuId: number;
  currency: string;
  asOf: string;
  expectedInstallationRevision: number;
  dealId: number;
  qty: string;
  requestKey: string;
}

interface CatalogPriceEnvelope {
  organization_id: number;
  sku_id: number;
  currency: string;
  as_of: string;
  installation_revision: number;
  version: unknown;
}

function invalidInput(): never {
  throw new DealItemCatalogApiError("validation");
}

function invalidResponse(status?: number): never {
  throw new DealItemCatalogApiError("invalid_response", status);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function hasExactKeys(value: Record<string, unknown>, keys: readonly string[]): boolean {
  const actual = Object.keys(value).sort();
  const expected = [...keys].sort();
  return actual.length === expected.length && actual.every((key, index) => key === expected[index]);
}

function positiveInt32(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0 && value <= MAX_INT32;
}

function nonnegativeInt32(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 && value <= MAX_INT32;
}

function realIsoDate(value: unknown): value is string {
  if (typeof value !== "string" || !DATE_PATTERN.test(value)) return false;
  const [year, month, day] = value.split("-").map(Number);
  if (year < 1 || month < 1 || month > 12) return false;
  const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
  const monthDays = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
  return day >= 1 && day <= monthDays[month - 1];
}

function captureInput(value: unknown): CapturedInput {
  if (!isRecord(value) || !hasExactKeys(value, [
    "organizationId", "skuId", "currency", "asOf", "expectedInstallationRevision", "dealId", "qty", "requestKey",
  ]) || !positiveInt32(value.organizationId) || !positiveInt32(value.skuId)
      || typeof value.currency !== "string" || !CURRENCY_PATTERN.test(value.currency)
      || !realIsoDate(value.asOf) || !positiveInt32(value.expectedInstallationRevision)
      || !positiveInt32(value.dealId) || typeof value.qty !== "string"
      || typeof value.requestKey !== "string" || !UUID_PATTERN.test(value.requestKey)) {
    return invalidInput();
  }
  return {
    organizationId: value.organizationId,
    skuId: value.skuId,
    currency: value.currency,
    asOf: value.asOf,
    expectedInstallationRevision: value.expectedInstallationRevision,
    dealId: value.dealId,
    qty: value.qty,
    requestKey: value.requestKey,
  };
}

function responseUrl(input: CapturedInput): string {
  const query = new URLSearchParams({
    currency: input.currency,
    as_of: input.asOf,
    expected_installation_revision: String(input.expectedInstallationRevision),
  });
  return `/api/sales/organizations/${input.organizationId}/skus/${input.skuId}/catalog-price?${query.toString()}`;
}

function safeText(value: unknown, minimum: number, maximum: number): value is string {
  return typeof value === "string" && value === value.trim()
    && Array.from(value).length >= minimum && Array.from(value).length <= maximum;
}

function moneyCents(value: unknown): bigint | null {
  if (typeof value !== "string") return null;
  const match = MONEY_PATTERN.exec(value);
  if (!match) return null;
  const cents = BigInt(match[1]) * 100n + BigInt(match[2]);
  return cents <= MAX_MONEY_CENTS ? cents : null;
}

function copyVersion(value: unknown, input: CapturedInput): CatalogPriceVersionSnapshot {
  const keys = [
    "id", "organization_id", "sku_id", "currency", "revision", "effective_from", "state",
    "gross_unit", "vat_rate", "vat_basis", "source_evidence", "actor", "content_digest",
  ];
  if (!isRecord(value) || !hasExactKeys(value, keys)
      || !positiveInt32(value.id) || !positiveInt32(value.organization_id)
      || !positiveInt32(value.sku_id) || !positiveInt32(value.revision)
      || value.organization_id !== input.organizationId || value.sku_id !== input.skuId
      || value.currency !== input.currency || !realIsoDate(value.effective_from)
      || value.effective_from > input.asOf
      || typeof value.content_digest !== "string" || !DIGEST_PATTERN.test(value.content_digest)
      || !safeText(value.actor, 1, 200) || !safeText(value.source_evidence, 1, 1000)) {
    return invalidResponse();
  }

  let grossUnit: string | null;
  let vatRate: string | null;
  let vatBasis: string | null;
  if (value.state === "withdrawn") {
    if (value.gross_unit !== null || value.vat_rate !== null || value.vat_basis !== null) return invalidResponse();
    grossUnit = null;
    vatRate = null;
    vatBasis = null;
  } else if (value.state === "active") {
    if (typeof value.gross_unit !== "string" || typeof value.vat_rate !== "string"
        || typeof value.vat_basis !== "string") return invalidResponse();
    const grossCents = moneyCents(value.gross_unit);
    const vatCents = moneyCents(value.vat_rate);
    if (grossCents == null || grossCents === 0n || vatCents == null || vatCents > 10_000n
        || !safeText(value.vat_basis, 1, 200)) {
      return invalidResponse();
    }
    grossUnit = value.gross_unit;
    vatRate = value.vat_rate;
    vatBasis = value.vat_basis;
  } else {
    return invalidResponse();
  }

  return Object.freeze({
    id: value.id,
    organization_id: value.organization_id,
    sku_id: value.sku_id,
    currency: value.currency,
    revision: value.revision,
    effective_from: value.effective_from,
    state: value.state,
    gross_unit: grossUnit,
    vat_rate: vatRate,
    vat_basis: vatBasis,
    source_evidence: value.source_evidence,
    actor: value.actor,
    content_digest: value.content_digest,
  });
}

function parseEnvelope(value: unknown, input: CapturedInput): CatalogPriceEnvelope {
  if (!isRecord(value) || !hasExactKeys(value, [
    "organization_id", "sku_id", "currency", "as_of", "installation_revision", "version",
  ]) || !positiveInt32(value.organization_id) || !positiveInt32(value.sku_id)
      || !positiveInt32(value.installation_revision)
      || value.organization_id !== input.organizationId || value.sku_id !== input.skuId
      || value.currency !== input.currency || value.as_of !== input.asOf
      || value.installation_revision !== input.expectedInstallationRevision) {
    return invalidResponse();
  }
  return value as unknown as CatalogPriceEnvelope;
}

function httpError(status: number): DealItemCatalogApiError {
  if (status === 401) return new DealItemCatalogApiError("auth", status);
  if (status === 403) return new DealItemCatalogApiError("forbidden", status);
  if (status === 404) return new DealItemCatalogApiError("not_found", status);
  if (status === 409) return new DealItemCatalogApiError("conflict", status);
  if (status === 422) return new DealItemCatalogApiError("validation", status);
  if (status >= 500) return new DealItemCatalogApiError("unavailable", status);
  return new DealItemCatalogApiError("request_rejected", status);
}

function captureDealCatalogPriceContextInput(value: unknown): DealCatalogPriceContextInput {
  if (!isRecord(value) || !hasExactKeys(value, ["dealId", "organizationId", "expectedInstallationRevision"])
      || !positiveInt32(value.dealId) || !positiveInt32(value.organizationId)
      || !positiveInt32(value.expectedInstallationRevision)) return invalidInput();
  return {
    dealId: value.dealId,
    organizationId: value.organizationId,
    expectedInstallationRevision: value.expectedInstallationRevision,
  };
}

function decodeDealCatalogPriceContext(value: unknown, input: DealCatalogPriceContextInput): DealCatalogPriceContext {
  const keys = [
    "deal_id", "organization_id", "installation_revision", "catalog_price_currency",
    "organization_default_currency", "organization_default_revision", "currency", "currency_source",
    "currency_active", "available_currencies", "as_of", "edit_token",
  ];
  if (!isRecord(value) || !hasExactKeys(value, keys)
      || !positiveInt32(value.deal_id) || value.deal_id !== input.dealId
      || !positiveInt32(value.organization_id) || value.organization_id !== input.organizationId
      || !positiveInt32(value.installation_revision)
      || value.installation_revision !== input.expectedInstallationRevision
      || !nonnegativeInt32(value.organization_default_revision)
      || !realIsoDate(value.as_of)
      || typeof value.edit_token !== "string" || !EDIT_TOKEN_PATTERN.test(value.edit_token)) {
    return invalidResponse(200);
  }

  const isCurrency = (candidate: unknown): candidate is string | null =>
    candidate === null || (typeof candidate === "string" && candidate.length === 3 && CURRENCY_PATTERN.test(candidate));
  if (!isCurrency(value.catalog_price_currency) || !isCurrency(value.organization_default_currency)
      || !isCurrency(value.currency)
      || (value.currency_source !== "deal" && value.currency_source !== "organization" && value.currency_source !== "none")
      || !(value.currency_active === null || typeof value.currency_active === "boolean")
      || (value.organization_default_currency !== null && value.organization_default_revision === 0)) {
    return invalidResponse(200);
  }

  const sourceMatches = value.currency_source === "deal"
    ? value.catalog_price_currency !== null && value.currency === value.catalog_price_currency
    : value.currency_source === "organization"
      ? value.catalog_price_currency === null && value.organization_default_currency !== null
        && value.currency === value.organization_default_currency
      : value.catalog_price_currency === null && value.organization_default_currency === null && value.currency === null;
  if (!sourceMatches || (value.currency === null ? value.currency_active !== null : typeof value.currency_active !== "boolean")) {
    return invalidResponse(200);
  }

  if (!Array.isArray(value.available_currencies)) return invalidResponse(200);
  const seen = new Set<string>();
  const availableCurrencies = value.available_currencies.map((option: unknown) => {
    if (!isRecord(option) || !hasExactKeys(option, ["code", "title"])
        || typeof option.code !== "string" || option.code.length !== 3 || !CURRENCY_PATTERN.test(option.code)
        || seen.has(option.code) || typeof option.title !== "string"
        // PostgreSQL varchar(64) counts characters; no trim/nonempty constraint exists.
        || Array.from(option.title).length > 64) return invalidResponse(200);
    seen.add(option.code);
    return Object.freeze({ code: option.code, title: option.title });
  });
  if (value.currency !== null && seen.has(value.currency) !== value.currency_active) return invalidResponse(200);

  return Object.freeze({
    deal_id: value.deal_id,
    organization_id: value.organization_id,
    installation_revision: value.installation_revision,
    catalog_price_currency: value.catalog_price_currency,
    organization_default_currency: value.organization_default_currency,
    organization_default_revision: value.organization_default_revision,
    currency: value.currency,
    currency_source: value.currency_source,
    currency_active: value.currency_active,
    available_currencies: Object.freeze(availableCurrencies),
    as_of: value.as_of,
    edit_token: value.edit_token,
  });
}

/** Read the price-selection context for one deal and the caller's current installation. */
export async function fetchDealCatalogPriceContext(value: DealCatalogPriceContextInput): Promise<DealCatalogPriceContext> {
  const input = captureDealCatalogPriceContextInput(value);
  const query = new URLSearchParams({
    expected_organization_id: String(input.organizationId),
    expected_installation_revision: String(input.expectedInstallationRevision),
  });
  let response: Response;
  try {
    response = await fetch("/api/sales/deals/" + input.dealId + "/catalog-price-context?" + query.toString(), {
      cache: "no-store",
      credentials: "same-origin",
    });
  } catch {
    throw new DealItemCatalogApiError("unavailable");
  }
  if (!response.ok) throw httpError(response.status);
  if (response.status !== 200) throw new DealItemCatalogApiError("request_rejected", response.status);

  let payload: unknown;
  try {
    payload = await response.json() as unknown;
  } catch {
    return invalidResponse(response.status);
  }
  return decodeDealCatalogPriceContext(payload, input);
}

/** Persist the deal-specific override with the server-issued v2 CAS token exactly once. */
export async function updateDealCatalogPriceCurrency(
  value: DealCatalogPriceCurrencyUpdateInput,
): Promise<DealCatalogPriceCurrencyUpdate> {
  if (!isRecord(value) || !hasExactKeys(value, ["dealId", "currency", "expectedEditToken"])
      || !positiveInt32(value.dealId)
      || !(value.currency === null || (typeof value.currency === "string" && CURRENCY_PATTERN.test(value.currency)))
      || typeof value.expectedEditToken !== "string" || !EDIT_TOKEN_PATTERN.test(value.expectedEditToken)) {
    return invalidInput();
  }
  const input = Object.freeze({
    dealId: value.dealId,
    currency: value.currency,
    expectedEditToken: value.expectedEditToken,
  });
  let response: Response;
  try {
    response = await fetch("/api/sales/deals/" + input.dealId, {
      method: "PATCH",
      cache: "no-store",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        catalog_price_currency: input.currency,
        expected_edit_token: input.expectedEditToken,
      }),
    });
  } catch {
    throw new DealItemCatalogApiError("unconfirmed");
  }
  if (response.status === 409) return { status: "conflict" };
  if (!response.ok) {
    if (response.status >= 500) throw new DealItemCatalogApiError("unconfirmed", response.status);
    throw httpError(response.status);
  }
  if (response.status !== 200) throw new DealItemCatalogApiError("unconfirmed", response.status);

  let receipt: unknown;
  try {
    receipt = await response.json() as unknown;
  } catch {
    throw new DealItemCatalogApiError("unconfirmed", response.status);
  }
  if (!isRecord(receipt) || receipt.id !== input.dealId
      || receipt.catalog_price_currency !== input.currency
      || typeof receipt.edit_token !== "string" || !EDIT_TOKEN_PATTERN.test(receipt.edit_token)) {
    throw new DealItemCatalogApiError("unconfirmed", response.status);
  }
  return { status: "saved", currency: input.currency, editToken: receipt.edit_token };
}

export async function prepareCatalogAddFromCurrentPrice(
  value: CatalogPriceAddInput,
): Promise<CatalogPriceAddPreparation> {
  // Copy all caller-controlled fields before the first await; never bind a response to later mutations.
  const input = captureInput(value);
  const url = responseUrl(input);
  let response: Response;
  try {
    response = await fetch(url, { cache: "no-store", credentials: "same-origin" });
  } catch {
    throw new DealItemCatalogApiError("unavailable");
  }
  if (!response.ok) throw httpError(response.status);
  if (response.status !== 200) throw new DealItemCatalogApiError("request_rejected", response.status);

  let payload: unknown;
  try {
    payload = await response.json() as unknown;
  } catch {
    return invalidResponse(response.status);
  }
  const envelope = parseEnvelope(payload, input);
  if (envelope.version === null) return { status: "no-current-price" };

  const version = copyVersion(envelope.version, input);
  if (version.state === "withdrawn") return { status: "withdrawn", version };

  const selection = Object.freeze({
    version_id: version.id,
    content_digest: version.content_digest,
    selected_on: input.asOf,
    currency: input.currency,
  });
  const addInput: CatalogDealItemAddInput = {
    sku_id: input.skuId,
    qty: input.qty,
    request_key: input.requestKey,
    catalog_context: {
      organization_id: input.organizationId,
      installation_revision: input.expectedInstallationRevision,
    },
    catalog_price_selection: selection,
  };
  const command = freezeCatalogAddCommand(input.dealId, addInput);
  const capture = Object.freeze({
    organization_id: input.organizationId,
    sku_id: input.skuId,
    currency: input.currency,
    as_of: input.asOf,
    expected_installation_revision: input.expectedInstallationRevision,
    selection,
    version,
  });
  return { status: "ready", capture, command };
}

/** Additive principal-bound wire. The legacy readers and currency PATCH stay unchanged. */
export interface DealCatalogPriceContextV2 extends DealCatalogPriceContext {
  readonly version: 2;
  readonly current_principal: string;
  readonly deal_identity: CatalogV2DealIdentity;
}
export function decodeDealCatalogPriceContextV2(value: unknown, valueInput: DealCatalogPriceContextInput): DealCatalogPriceContextV2 {
  const input = captureDealCatalogPriceContextInput(valueInput);
  if (!isRecord(value) || value.version !== 2 || !Object.hasOwn(value, "current_principal")
    || !Object.hasOwn(value, "deal_identity")) return invalidResponse();
  const { version, current_principal, deal_identity, ...base } = value;
  const context = decodeDealCatalogPriceContext(base, input);
  if (!catalogV2Exact(EDIT_TOKEN_PATTERN, context.edit_token) || !catalogV2Exact(DATE_PATTERN, context.as_of)) return invalidResponse();
  const scope = copyCatalogV2Scope({ dealId: input.dealId, organizationId: input.organizationId,
    installationRevision: input.expectedInstallationRevision, principal: current_principal });
  return Object.freeze({ ...context, version, current_principal: scope.principal,
    deal_identity: copyCatalogV2DealIdentity(deal_identity, input.dealId) });
}

export async function fetchDealCatalogPriceContextV2(value: DealCatalogPriceContextInput): Promise<DealCatalogPriceContextV2> {
  const input = captureDealCatalogPriceContextInput(value);
  const query = new URLSearchParams({ context_version: "2", expected_organization_id: String(input.organizationId),
    expected_installation_revision: String(input.expectedInstallationRevision) });
  let response: Response, payload: unknown;
  try { ({ response, payload } = await catalogV2ReadResponse(signal => fetch(`/api/sales/deals/${input.dealId}/catalog-price-context?${query}`, {
    cache: "no-store", mode: "same-origin", credentials: "same-origin", redirect: "error", signal,
  }))); } catch { throw new DealItemCatalogApiError("unavailable"); }
  if (!response.ok) throw httpError(response.status);
  try {
    if (response.status !== 200 || response.redirected) return invalidResponse(response.status);
    return decodeDealCatalogPriceContextV2(payload, input);
  } catch { throw new DealItemCatalogApiError("invalid_response", response.status); }
}

export interface FrozenCatalogCurrencyV2Command {
  readonly kind: "catalog_currency_v2";
  readonly scope: CatalogV2Scope;
  readonly endpoint: string;
  readonly bodyJson: string;
}
interface CurrencyV2Body {
  version: 2; expected_principal: string; organization_id: number; installation_revision: number;
  expected_organization_default_revision: number; expected_deal_identity: CatalogV2DealIdentity;
  expected_edit_token: string; catalog_price_currency: string | null;
}
export interface CatalogCurrencyV2Acknowledgement {
  readonly version: 2; readonly deal_id: number; readonly current_principal: string;
  readonly organization_id: number; readonly installation_revision: number;
  readonly organization_default_revision: number; readonly deal_identity: CatalogV2DealIdentity;
  readonly expected_edit_token: string; readonly catalog_price_currency: string | null; readonly edit_token: string;
}
function currencyV2Body(value: unknown, scope: CatalogV2Scope): CurrencyV2Body {
  if (!isRecord(value) || !hasExactKeys(value, ["version", "expected_principal", "organization_id", "installation_revision",
    "expected_organization_default_revision", "expected_deal_identity", "expected_edit_token", "catalog_price_currency"])
    || value.version !== 2 || value.expected_principal !== scope.principal || value.organization_id !== scope.organizationId
    || value.installation_revision !== scope.installationRevision || !nonnegativeInt32(value.expected_organization_default_revision)
    || !catalogV2Exact(EDIT_TOKEN_PATTERN, value.expected_edit_token)
    || !(value.catalog_price_currency === null || catalogV2Exact(CURRENCY_PATTERN, value.catalog_price_currency))) return invalidInput();
  return { version: 2, expected_principal: scope.principal, organization_id: scope.organizationId,
    installation_revision: scope.installationRevision, expected_organization_default_revision: value.expected_organization_default_revision,
    expected_deal_identity: copyCatalogV2DealIdentity(value.expected_deal_identity, scope.dealId),
    expected_edit_token: value.expected_edit_token, catalog_price_currency: value.catalog_price_currency };
}
export function freezeCatalogCurrencyV2Command(value: DealCatalogPriceContextV2, currency: string | null): FrozenCatalogCurrencyV2Command {
  const context = decodeDealCatalogPriceContextV2(value, { dealId: value.deal_id, organizationId: value.organization_id,
    expectedInstallationRevision: value.installation_revision });
  if (currency !== null && (!catalogV2Exact(CURRENCY_PATTERN, currency)
    || !context.available_currencies.some(option => option.code === currency))) return invalidInput();
  const scope = copyCatalogV2Scope({ dealId: context.deal_id, organizationId: context.organization_id,
    installationRevision: context.installation_revision, principal: context.current_principal });
  const body = currencyV2Body({ version: 2, expected_principal: scope.principal, organization_id: scope.organizationId,
    installation_revision: scope.installationRevision, expected_organization_default_revision: context.organization_default_revision,
    expected_deal_identity: context.deal_identity, expected_edit_token: context.edit_token, catalog_price_currency: currency }, scope);
  return Object.freeze({ kind: "catalog_currency_v2", scope,
    endpoint: `/api/sales/deals/${scope.dealId}/catalog-price-context`, bodyJson: JSON.stringify(body) });
}
export function copyFrozenCatalogCurrencyV2Command(value: unknown): FrozenCatalogCurrencyV2Command {
  if (!isRecord(value) || !hasExactKeys(value, ["kind", "scope", "endpoint", "bodyJson"])
    || value.kind !== "catalog_currency_v2" || typeof value.bodyJson !== "string") return invalidInput();
  const scope = copyCatalogV2Scope(value.scope);
  const body = currencyV2Body(JSON.parse(value.bodyJson), scope);
  const endpoint = `/api/sales/deals/${scope.dealId}/catalog-price-context`;
  if (value.endpoint !== endpoint || value.bodyJson !== JSON.stringify(body)) return invalidInput();
  return Object.freeze({ kind: "catalog_currency_v2", scope, endpoint, bodyJson: value.bodyJson });
}
function sameCurrencyV2Identity(a: CatalogV2DealIdentity, b: CatalogV2DealIdentity): boolean {
  return (Object.keys(a) as (keyof CatalogV2DealIdentity)[]).every(key => a[key] === b[key]);
}
/** Bound to this HTTP command; never constructed from the current-context GET. */
export function decodeCatalogCurrencyV2Acknowledgement(value: unknown, frozen: FrozenCatalogCurrencyV2Command): CatalogCurrencyV2Acknowledgement {
  const command = copyFrozenCatalogCurrencyV2Command(frozen), scope = command.scope;
  const body = currencyV2Body(JSON.parse(command.bodyJson), scope);
  if (!isRecord(value) || !hasExactKeys(value, ["version", "deal_id", "current_principal", "organization_id", "installation_revision",
    "organization_default_revision", "deal_identity", "expected_edit_token", "catalog_price_currency", "edit_token"])
    || value.version !== 2 || value.deal_id !== scope.dealId || value.current_principal !== scope.principal
    || value.organization_id !== scope.organizationId || value.installation_revision !== scope.installationRevision
    || value.organization_default_revision !== body.expected_organization_default_revision
    || value.expected_edit_token !== body.expected_edit_token || value.catalog_price_currency !== body.catalog_price_currency
    || !catalogV2Exact(EDIT_TOKEN_PATTERN, value.edit_token)) return invalidResponse();
  const identity = copyCatalogV2DealIdentity(value.deal_identity, scope.dealId);
  if (!sameCurrencyV2Identity(identity, body.expected_deal_identity)) return invalidResponse();
  return Object.freeze({ version: 2, deal_id: scope.dealId, current_principal: scope.principal,
    organization_id: scope.organizationId, installation_revision: scope.installationRevision,
    organization_default_revision: body.expected_organization_default_revision, deal_identity: identity,
    expected_edit_token: body.expected_edit_token, catalog_price_currency: body.catalog_price_currency, edit_token: value.edit_token });
}

const CURRENCY_V2_PREFIX = "crm.catalog-currency-cas-v2:";
const CURRENCY_V2_HOLD = "server-namespace-unverified" as const;
type CurrencyV2Outcome = Readonly<{ status: "acknowledged"; acknowledgement: CatalogCurrencyV2Acknowledgement }>
  | Readonly<{ status: "rejected"; httpStatus: number }> | Readonly<{ status: "not_sent" }>;
export type CatalogCurrencyV2Result = (CurrencyV2Outcome & { readonly evidence: "recorded" | "unconfirmed" })
  | Readonly<{ status: "unknown"; httpStatus?: number; evidence: "unconfirmed" }>;
export interface CatalogCurrencyV2Evidence {
  readonly schema: 1; readonly namespace: null; readonly attemptId: string;
  readonly command: FrozenCatalogCurrencyV2Command;
  readonly phase: "prepared" | "dispatched" | "finished";
  readonly outcome?: CurrencyV2Outcome;
}
/** Principal and numeric bindings are identifying metadata; this is not an authorization token. */
export interface CatalogCurrencyV2AttemptHandle {
  readonly attemptId: string; readonly scope: CatalogV2Scope; readonly prepared: boolean;
}
interface LiveCurrencyV2Attempt {
  command: FrozenCatalogCurrencyV2Command; previousRaw: string | null; preparedRaw: string;
  dispatchedRaw?: string; phase: "prepared" | "dispatched" | "finished"; outcome?: CurrencyV2Outcome;
}
const liveCurrencyV2Attempts = new WeakMap<CatalogCurrencyV2AttemptHandle, LiveCurrencyV2Attempt>();
function currencyV2StorageKey(scope: CatalogV2Scope): string {
  return `${CURRENCY_V2_PREFIX}${scope.organizationId}:${scope.installationRevision}:${scope.principal}:${scope.dealId}`;
}
function currencyV2EvidenceError(): never {
  throw new Error("Свидетельство изменения валюты недоступно или принадлежность не подтверждена. Запись заблокирована.");
}
function decodeCurrencyV2Evidence(raw: string, scope: CatalogV2Scope): CatalogCurrencyV2Evidence {
  const value: unknown = JSON.parse(raw);
  if (!isRecord(value) || !hasExactKeys(value, ["schema", "namespace", "attemptId", "command", "phase",
    ...(Object.hasOwn(value, "outcome") ? ["outcome"] : [])]) || value.schema !== 1 || value.namespace !== null
    || !catalogV2Exact(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/, value.attemptId)) return currencyV2EvidenceError();
  const command = copyFrozenCatalogCurrencyV2Command(value.command);
  if (JSON.stringify(command.scope) !== JSON.stringify(scope)) return currencyV2EvidenceError();
  if (value.phase === "prepared" || value.phase === "dispatched") {
    if (Object.hasOwn(value, "outcome")) return currencyV2EvidenceError();
    return Object.freeze({ schema: 1, namespace: null, attemptId: value.attemptId, command, phase: value.phase });
  }
  if (value.phase !== "finished" || !isRecord(value.outcome)) return currencyV2EvidenceError();
  const outcome = value.outcome;
  let checked: CurrencyV2Outcome;
  if (outcome.status === "acknowledged" && hasExactKeys(outcome, ["status", "acknowledgement"])) {
    checked = Object.freeze({ status: "acknowledged", acknowledgement: decodeCatalogCurrencyV2Acknowledgement(outcome.acknowledgement, command) });
  } else if (outcome.status === "rejected" && hasExactKeys(outcome, ["status", "httpStatus"])
    && typeof outcome.httpStatus === "number" && [401, 403, 404, 405, 409, 422].includes(outcome.httpStatus)) {
    checked = Object.freeze({ status: "rejected", httpStatus: outcome.httpStatus });
  } else if (outcome.status === "not_sent" && hasExactKeys(outcome, ["status"])) checked = Object.freeze({ status: "not_sent" });
  else return currencyV2EvidenceError();
  return Object.freeze({ schema: 1, namespace: null, attemptId: value.attemptId, command, phase: "finished", outcome: checked });
}
export function readCatalogCurrencyV2Evidence(value: CatalogV2Scope): Readonly<{
  evidence: CatalogCurrencyV2Evidence | null; legacyConflict: boolean; recovery: typeof CURRENCY_V2_HOLD;
}> {
  try {
    const scope = copyCatalogV2Scope(value), raw = sessionStorage.getItem(currencyV2StorageKey(scope));
    // Presence only: never parse/adopt/remove the principal-less v1 witness.
    const legacyConflict = sessionStorage.getItem(CURRENCY_ATTEMPT_PREFIX + scope.dealId) !== null;
    return Object.freeze({ evidence: raw === null ? null : decodeCurrencyV2Evidence(raw, scope), legacyConflict, recovery: CURRENCY_V2_HOLD });
  } catch { return currencyV2EvidenceError(); }
}
function writeCurrencyV2Evidence(key: string, expectedRaw: string | null, raw: string): void {
  if (sessionStorage.getItem(key) !== expectedRaw) return currencyV2EvidenceError();
  sessionStorage.setItem(key, raw);
  if (sessionStorage.getItem(key) !== raw) return currencyV2EvidenceError();
}

/** Explicit new attempt only. A restored prepared/dispatched record never grants a live handle. */
export function beginCatalogCurrencyV2Attempt(value: FrozenCatalogCurrencyV2Command, attemptId: string): CatalogCurrencyV2AttemptHandle {
  const command = copyFrozenCatalogCurrencyV2Command(value), scope = command.scope;
  if (!catalogV2Exact(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/, attemptId)) return invalidInput();
  let previousRaw: string | null;
  try {
    const current = readCatalogCurrencyV2Evidence(scope);
    if (current.legacyConflict || (current.evidence && (current.evidence.phase !== "finished" || current.evidence.attemptId === attemptId))) return currencyV2EvidenceError();
    previousRaw = sessionStorage.getItem(currencyV2StorageKey(scope));
    if (previousRaw !== null && JSON.stringify(decodeCurrencyV2Evidence(previousRaw, scope)) !== JSON.stringify(current.evidence)) return currencyV2EvidenceError();
    if (previousRaw === null && current.evidence !== null) return currencyV2EvidenceError();
  } catch { return currencyV2EvidenceError(); }
  const preparedRaw = JSON.stringify({ schema: 1, namespace: null, attemptId, command, phase: "prepared" });
  let prepared = true;
  try { writeCurrencyV2Evidence(currencyV2StorageKey(scope), previousRaw, preparedRaw); }
  catch { prepared = false; }
  const handle = Object.freeze({ attemptId, scope, prepared });
  liveCurrencyV2Attempts.set(handle, { command, previousRaw, preparedRaw, phase: prepared ? "prepared" : "finished",
    ...(prepared ? {} : { outcome: Object.freeze({ status: "not_sent" as const }) }) });
  return handle;
}

/** Records only a locally witnessed outcome. It accepts neither a GET nor caller-supplied ACK. */
export function settleCatalogCurrencyV2Attempt(handle: CatalogCurrencyV2AttemptHandle): CatalogCurrencyV2Result {
  const live = liveCurrencyV2Attempts.get(handle);
  if (!live?.outcome) return currencyV2EvidenceError();
  const raw = JSON.stringify({ schema: 1, namespace: null, attemptId: handle.attemptId,
    command: live.command, phase: "finished", outcome: live.outcome });
  let evidence: "recorded" | "unconfirmed" = "unconfirmed";
  try {
    const key = currencyV2StorageKey(live.command.scope), current = sessionStorage.getItem(key);
    if (current === raw) evidence = "recorded";
    else if (current === live.preparedRaw || current === live.dispatchedRaw
      || (live.outcome.status === "not_sent" && current === live.previousRaw)) {
      writeCurrencyV2Evidence(key, current, raw); evidence = "recorded";
    }
  } catch { /* Keep the exact outcome in this live slot and retain uncertain storage. */ }
  return Object.freeze({ ...live.outcome, evidence });
}

/** Sole currency v2 sender: dispatched readback precedes its one possible fetch. */
export async function sendCatalogCurrencyV2Attempt(handle: CatalogCurrencyV2AttemptHandle, isCurrent: () => boolean = () => true): Promise<CatalogCurrencyV2Result> {
  const live = liveCurrencyV2Attempts.get(handle);
  if (!live) throw new CatalogV2WriteError("not_sent");
  if (live.outcome) return settleCatalogCurrencyV2Attempt(handle);
  if (live.phase !== "prepared") return Object.freeze({ status: "unknown", evidence: "unconfirmed" });
  live.phase = "dispatched";
  live.dispatchedRaw = JSON.stringify({ schema: 1, namespace: null, attemptId: handle.attemptId, command: live.command, phase: "dispatched" });
  try {
    if (sessionStorage.getItem(CURRENCY_ATTEMPT_PREFIX + handle.scope.dealId) !== null) return currencyV2EvidenceError();
    writeCurrencyV2Evidence(currencyV2StorageKey(handle.scope), live.preparedRaw, live.dispatchedRaw);
  } catch {
    live.phase = "finished"; live.outcome = Object.freeze({ status: "not_sent" });
    return settleCatalogCurrencyV2Attempt(handle);
  }
  if (!isCurrent()) {
    live.phase = "finished"; live.outcome = Object.freeze({ status: "not_sent" });
    return settleCatalogCurrencyV2Attempt(handle);
  }
  let response: Response, payload: unknown;
  try { ({ response, payload } = await catalogV2ReadResponse(signal => fetch(live.command.endpoint, { method: "PATCH", body: live.command.bodyJson, signal,
    headers: { "Content-Type": "application/json" }, cache: "no-store", mode: "same-origin", credentials: "same-origin", redirect: "error" }))); }
  catch { return Object.freeze({ status: "unknown", evidence: "unconfirmed" }); }
  if (!response.ok) {
    if (!catalogV2DefiniteRejection(response, payload)) return Object.freeze({ status: "unknown", httpStatus: response.status, evidence: "unconfirmed" });
    live.outcome = Object.freeze({ status: "rejected", httpStatus: response.status });
  } else {
    try {
      if (response.status !== 200 || response.redirected) return invalidResponse();
      live.outcome = Object.freeze({ status: "acknowledged", acknowledgement: decodeCatalogCurrencyV2Acknowledgement(payload, live.command) });
    } catch { return Object.freeze({ status: "unknown", httpStatus: response.status, evidence: "unconfirmed" }); }
  }
  live.phase = "finished";
  return settleCatalogCurrencyV2Attempt(handle);
}
