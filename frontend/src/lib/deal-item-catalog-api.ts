import type {
  DealItemCatalogPrice,
  DealItemFull,
  DealItemOriginSelection,
  DealItemOriginSnapshot,
} from "./api";
import {
  CatalogOriginError,
  quantityCents,
  quantityText,
  buildOriginSelectionInput,
  type CatalogOriginFacts,
  type DealItemOriginSelectionInput,
} from "./catalog-origin-api";
import type { CatalogPriceAddCapture } from "./catalog-price-api";

const MAX_INT32 = 2_147_483_647;
const MAX_CENTS = 99_999_999_999_999n;
const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const DIGEST_PATTERN = /^[0-9a-f]{64}$/;
const EDIT_TOKEN_PATTERN = /^[0-9a-f]{64}$/;
const DATE_PATTERN = /^[0-9]{4}-[0-9]{2}-[0-9]{2}$/;
const DECIMAL_PATTERN = /^(0|[1-9][0-9]{0,11})(?:\.([0-9]{1,2}))?$/;
const MONEY_PATTERN = /^(0|[1-9][0-9]{0,11})\.([0-9]{2})$/;

export interface CatalogDealItemContext {
  organization_id: number;
  installation_revision: number;
}

export interface RepeatDealIdentity {
  id: number;
  crm_client_id: number | null;
  crm_contact_id: number | null;
  counterparty_id: number | null;
  branch_id: number | null;
  owner_id: number | null;
}
export interface RepeatSourceItem {
  id: number; deal_id: number; sku_id: number; code: string; unit: string; qty: string;
}
export interface CatalogRepeatContext {
  version: 1; target: RepeatDealIdentity; source: RepeatDealIdentity; source_item: RepeatSourceItem;
}
export interface CatalogRepeatEnvelope {
  version: 1; catalog_context: CatalogDealItemContext; target: RepeatDealIdentity;
  source: RepeatDealIdentity | null; items: RepeatSourceItem[]; empty: boolean;
}
export interface CatalogRepeatScope { dealId: number; organizationId: number; installationRevision: number }

export interface SavedCallItemContext {
  version: 1; call_id: number; call_token: string; creation_request_key: string;
  creation_request_hash: string; expected_principal: string; target: RepeatDealIdentity;
}
export function copySavedCallItemContext(value: unknown, dealId: number): SavedCallItemContext {
  if (!isRecord(value) || !hasExactKeys(value, ["version", "call_id", "call_token", "creation_request_key",
    "creation_request_hash", "expected_principal", "target"]) || value.version !== 1 || !positiveInt32(value.call_id)
    || typeof value.call_token !== "string" || !DIGEST_PATTERN.test(value.call_token)
    || typeof value.creation_request_hash !== "string" || !DIGEST_PATTERN.test(value.creation_request_hash)
    || !validUuid(value.creation_request_key) || value.creation_request_key !== String(value.creation_request_key).toLowerCase()
    || typeof value.expected_principal !== "string" || !/^app_user:[1-9][0-9]*$/.test(value.expected_principal)) return invalidInput();
  const target = decodeRepeatIdentity(value.target);
  if (target.id !== dealId) return invalidInput();
  return Object.freeze({ ...value, target: Object.freeze(target) }) as unknown as SavedCallItemContext;
}

function decodeRepeatIdentity(value: unknown): RepeatDealIdentity {
  const nullable = ["crm_client_id", "crm_contact_id", "counterparty_id", "branch_id", "owner_id"];
  if (!isRecord(value) || !hasExactKeys(value, ["id", ...nullable]) || !positiveInt32(value.id)
    || nullable.some(key => value[key] !== null && !positiveInt32(value[key]))) return invalidResponse();
  return structuredClone(value) as unknown as RepeatDealIdentity;
}
function decodeRepeatSourceItem(value: unknown): RepeatSourceItem {
  if (!isRecord(value) || !hasExactKeys(value, ["id", "deal_id", "sku_id", "code", "unit", "qty"])
    || !positiveInt32(value.id) || !positiveInt32(value.deal_id) || !positiveInt32(value.sku_id)
    || typeof value.code !== "string" || !value.code || typeof value.unit !== "string" || !value.unit.trim()
    || typeof value.qty !== "string" || canonicalQuantity(value.qty).text !== value.qty) return invalidResponse();
  return structuredClone(value) as unknown as RepeatSourceItem;
}
export function copyCatalogRepeatContext(value: unknown, dealId: number, skuId: number): CatalogRepeatContext {
  if (!isRecord(value) || !hasExactKeys(value, ["version", "target", "source", "source_item"]) || value.version !== 1) return invalidInput();
  const target = decodeRepeatIdentity(value.target), source = decodeRepeatIdentity(value.source), item = decodeRepeatSourceItem(value.source_item);
  if (target.id !== dealId || source.id >= target.id || item.deal_id !== source.id || item.sku_id !== skuId
    || source.branch_id !== target.branch_id || (target.crm_client_id !== null ? source.crm_client_id !== target.crm_client_id
      : target.counterparty_id === null || source.crm_client_id !== null || source.counterparty_id !== target.counterparty_id)) return invalidInput();
  return Object.freeze({ version: 1 as const, target: Object.freeze(target), source: Object.freeze(source), source_item: Object.freeze(item) });
}
export async function fetchCatalogRepeatContext(scope: CatalogRepeatScope): Promise<CatalogRepeatEnvelope> {
  if (![scope.dealId, scope.organizationId, scope.installationRevision].every(positiveInt32)) return invalidInput();
  const query = new URLSearchParams({ repeat_context_version: "1", expected_organization_id: String(scope.organizationId),
    expected_installation_revision: String(scope.installationRevision) });
  let response: Response;
  try { response = await fetch(`/api/sales/deals/${scope.dealId}/repeat-last-order?${query}`, { cache: "no-store" }); }
  catch { throw new DealItemCatalogApiError("unavailable"); }
  if (!response.ok) throw statusError(response.status, "read");
  try {
    const value: unknown = await response.json();
    if (!isRecord(value) || !hasExactKeys(value, ["version", "catalog_context", "target", "source", "items", "empty"])
      || value.version !== 1 || typeof value.empty !== "boolean" || !Array.isArray(value.items)) return invalidResponse();
    validateContext(value.catalog_context);
    if (value.catalog_context.organization_id !== scope.organizationId
      || value.catalog_context.installation_revision !== scope.installationRevision) return invalidResponse();
    const target = decodeRepeatIdentity(value.target);
    if (target.id !== scope.dealId) return invalidResponse();
    if (value.empty) {
      if (value.source !== null || value.items.length !== 0) return invalidResponse();
      return { version: 1, catalog_context: value.catalog_context, target, source: null, items: [], empty: true };
    }
    const source = decodeRepeatIdentity(value.source), items = value.items.map(decodeRepeatSourceItem);
    if (!items.length || new Set(items.map(item => item.id)).size !== items.length) return invalidResponse();
    for (const item of items) copyCatalogRepeatContext({ version: 1, target, source, source_item: item }, scope.dealId, item.sku_id);
    return { version: 1, catalog_context: value.catalog_context, target, source, items, empty: false };
  } catch { throw new DealItemCatalogApiError("invalid_response", response.status); }
}

export interface CatalogDealItemSelection {
  version_id: number;
  content_digest: string;
  selected_on: string;
  currency: string;
}

export interface CatalogDealItemAddInput {
  sku_id: number;
  qty: string;
  request_key: string;
  catalog_context: CatalogDealItemContext;
  catalog_price_selection: CatalogDealItemSelection;
}

export interface CatalogOriginDealItemAddInput {
  sku_id: number;
  qty: string;
  request_key: string;
  catalog_context: CatalogDealItemContext;
  origin_selection: DealItemOriginSelectionInput;
  unit_price?: number;
}

export interface CatalogDealItemReselectInput {
  request_key: string;
  expected_sku_id: number;
  catalog_context: CatalogDealItemContext;
  catalog_price_selection: CatalogDealItemSelection;
  expected_edit_token: string;
}

export interface FrozenCatalogAddCommand {
  readonly kind: "add";
  readonly dealId: number;
  readonly requestKey: string;
  readonly endpoint: string;
  readonly bodyJson: string;
}

export interface FrozenCatalogOriginAddCommand {
  readonly kind: "origin_add";
  readonly dealId: number;
  readonly requestKey: string;
  readonly endpoint: string;
  readonly bodyJson: string;
  readonly proof: Readonly<{
    organization_id: number;
    installation_revision: number;
    sku_id: number;
    sku_code: string;
    qty: string;
    unit_price: number | null;
    origin_selection: DealItemOriginSelectionInput;
    source: CatalogOriginFacts;
  }>;
}

export interface FrozenCatalogCombinedAddCommand {
  readonly kind: "combined_add";
  readonly dealId: number;
  readonly requestKey: string;
  readonly endpoint: string;
  readonly bodyJson: string;
  readonly proof: Readonly<{
    priceCapture: CatalogPriceAddCapture;
    origin: FrozenCatalogOriginAddCommand["proof"];
  }>;
}

export interface FrozenCatalogReselectCommand {
  readonly kind: "reselect";
  readonly dealId: number;
  readonly itemId: number;
  readonly expectedSkuId: number;
  readonly requestKey: string;
  readonly endpoint: string;
  readonly bodyJson: string;
}

export interface FrozenCatalogQuantityCommand {
  readonly kind: "quantity";
  readonly itemId: number;
  readonly originalQty: number;
  readonly endpoint: string;
  readonly bodyJson: string;
  readonly expectedCatalogPrice: Readonly<DealItemCatalogPrice>;
}

export interface HistoricalDealItemOriginal {
  id: number;
  sku_id: number;
  code: string;
  title: string;
  unit: string;
  qty: number;
  unit_price: number | null;
  last_price: number | null;
  min_price: number | null;
  catalog_price?: DealItemCatalogPrice;
  origin_selection?: DealItemOriginSelection;
}

export interface HistoricalDealItemReceipt {
  deal_id: number;
  request_key: string;
  status: "recorded";
  result_kind: "historical_original";
  original_result: HistoricalDealItemOriginal;
  version?: 1;
  request_hash?: string;
}

export type DealItemCatalogOriginalResult = Omit<DealItemFull, "edit_token" | "catalog_price"> & {
  readonly original_edit_token: string;
  readonly catalog_price: DealItemCatalogPrice;
};

/** Mutation responses acknowledge an original result; fetch a fresh list before binding a CAS token. */
export interface DealItemCatalogMutationAcknowledgement {
  readonly result_kind: "original_write_acknowledgement";
  readonly original_result: DealItemCatalogOriginalResult;
}

export interface DealItemOriginMutationAcknowledgement {
  readonly result_kind: "original_write_acknowledgement";
  readonly original_result: Omit<DealItemFull, "edit_token"> & {
    readonly original_edit_token: string;
    readonly origin_selection: DealItemOriginSelection;
  };
}

export type DealItemCatalogApiErrorCode =
  | "auth"
  | "forbidden"
  | "not_found"
  | "receipt_not_found"
  | "conflict"
  | "validation"
  | "request_rejected"
  | "unavailable"
  | "unconfirmed"
  | "invalid_response";

const ERROR_MESSAGES: Record<DealItemCatalogApiErrorCode, string> = {
  auth: "Сеанс завершён. Войдите снова.",
  forbidden: "Нет доступа к позиции сделки.",
  not_found: "Позиция или сделка не найдена.",
  receipt_not_found: "Исходный результат запроса пока не найден; сохраните тот же ключ.",
  conflict: "Данные изменились. Обновите позицию и повторите действие.",
  validation: "Проверьте переданные данные каталога.",
  request_rejected: "Запрос каталога отклонён сервером.",
  unavailable: "Не удалось прочитать данные каталога.",
  unconfirmed: "Результат записи не подтверждён. Сохраните исходную команду и сверяйте состояние по текущей строке.",
  invalid_response: "Сервер вернул некорректные данные каталога.",
};

export class DealItemCatalogApiError extends Error {
  constructor(
    readonly code: DealItemCatalogApiErrorCode,
    readonly status?: number,
    readonly requestKey?: string,
  ) {
    super(ERROR_MESSAGES[code]);
    this.name = "DealItemCatalogApiError";
  }
}

export class SavedCallItemWriteError extends DealItemCatalogApiError {
  constructor(readonly definiteRejection: boolean, status: number | undefined, requestKey: string) {
    super(definiteRejection ? "request_rejected" : "unconfirmed", status, requestKey);
  }
}

interface ExpectedSelection {
  organization_id: number;
  sku_id: number;
  version_id: number;
  content_digest: string;
  selected_on: string;
  currency: string;
}

function invalidInput(): never {
  throw new DealItemCatalogApiError("validation");
}

function invalidResponse(): never {
  throw new DealItemCatalogApiError("invalid_response");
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

function isRealDate(value: unknown): value is string {
  if (typeof value !== "string" || !DATE_PATTERN.test(value)) return false;
  const [year, month, day] = value.split("-").map(Number);
  if (year < 1 || month < 1 || month > 12) return false;
  const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
  const monthDays = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
  return day >= 1 && day <= monthDays[month - 1];
}

function codePointLength(value: string): number {
  return Array.from(value).length;
}

function validUuid(value: unknown): value is string {
  return typeof value === "string" && UUID_PATTERN.test(value);
}

function canonicalQuantity(value: unknown): { text: string; cents: bigint } {
  if (typeof value !== "string") return invalidInput();
  const match = DECIMAL_PATTERN.exec(value);
  if (!match) return invalidInput();
  const integer = BigInt(match[1]);
  const fraction = BigInt((match[2] ?? "").padEnd(2, "0") || "0");
  const cents = integer * 100n + fraction;
  if (cents <= 0n || cents > MAX_CENTS) return invalidInput();
  return { text: `${integer}.${fraction.toString().padStart(2, "0")}`, cents };
}

function canonicalMoneyCents(value: unknown, allowZero = true): bigint {
  if (typeof value !== "string") return invalidResponse();
  const match = MONEY_PATTERN.exec(value);
  if (!match) return invalidResponse();
  const cents = BigInt(match[1]) * 100n + BigInt(match[2]);
  if (cents > MAX_CENTS || (!allowZero && cents === 0n)) return invalidResponse();
  return cents;
}

function quantityCentsFromResponse(value: unknown): bigint {
  if (typeof value !== "number" || !Number.isFinite(value)) return invalidResponse();
  const parsed = DECIMAL_PATTERN.exec(String(value));
  if (!parsed) return invalidResponse();
  const cents = BigInt(parsed[1]) * 100n + BigInt((parsed[2] ?? "").padEnd(2, "0") || "0");
  if (cents <= 0n || cents > MAX_CENTS) return invalidResponse();
  return cents;
}

function halfUp(numerator: bigint, denominator: bigint): bigint {
  return (numerator * 2n + denominator) / (denominator * 2n);
}

function calculatedLine(qtyCents: bigint, grossUnitCents: bigint, rateCents: bigint) {
  const gross = halfUp(qtyCents * grossUnitCents, 100n);
  const net = halfUp(gross * 10_000n, 10_000n + rateCents);
  return { gross, net, tax: gross - net };
}

function validateContext(context: unknown): asserts context is CatalogDealItemContext {
  if (!isRecord(context) || !hasExactKeys(context, ["organization_id", "installation_revision"])
      || !positiveInt32(context.organization_id) || !positiveInt32(context.installation_revision)) {
    return invalidInput();
  }
}

function validateSelection(selection: unknown): asserts selection is CatalogDealItemSelection {
  if (!isRecord(selection) || !hasExactKeys(selection, ["version_id", "content_digest", "selected_on", "currency"])
      || !positiveInt32(selection.version_id)
      || typeof selection.content_digest !== "string" || !DIGEST_PATTERN.test(selection.content_digest)
      || !isRealDate(selection.selected_on)
      || typeof selection.currency !== "string" || !/^[A-Z]{3}$/.test(selection.currency)) {
    return invalidInput();
  }
}

function expectedSelection(
  context: CatalogDealItemContext,
  selection: CatalogDealItemSelection,
  skuId: number,
): ExpectedSelection {
  return {
    organization_id: context.organization_id,
    sku_id: skuId,
    version_id: selection.version_id,
    content_digest: selection.content_digest,
    selected_on: selection.selected_on,
    currency: selection.currency,
  };
}

function freezeCommand<T extends object>(command: T): Readonly<T> {
  return Object.freeze(command);
}

function freezeOriginProof(source: CatalogOriginFacts, selection: DealItemOriginSelectionInput): FrozenCatalogOriginAddCommand["proof"] {
  const copiedSource: CatalogOriginFacts = Object.freeze({
    ...source,
    warehouse: Object.freeze({ ...source.warehouse }),
    choices: Object.freeze(source.choices.map((choice) => Object.freeze({ ...choice }))),
  });
  const copiedSelection: DealItemOriginSelectionInput = Object.freeze({
    warehouses: Object.freeze(selection.warehouses.map((group) => Object.freeze({
      ...group,
      origin_slices: Object.freeze(group.origin_slices.map((slice) => Object.freeze({ ...slice }))),
    }))) as unknown as DealItemOriginSelectionInput["warehouses"],
  });
  return Object.freeze({
    organization_id: copiedSource.organizationId,
    installation_revision: copiedSource.installationRevision,
    sku_id: copiedSource.skuId,
    sku_code: copiedSource.skuCode,
    qty: copiedSelection.warehouses[0]?.qty ?? "",
    unit_price: null,
    origin_selection: copiedSelection,
    source: copiedSource,
  });
}

function canonicalOriginInput(source: CatalogOriginFacts, qty: string, value: unknown): DealItemOriginSelectionInput {
  if (!isRecord(value) || !hasExactKeys(value, ["warehouses"]) || !Array.isArray(value.warehouses)
      || value.warehouses.length !== 1) return invalidInput();
  const group = value.warehouses[0];
  if (!isRecord(group) || !hasExactKeys(group, [
    "warehouse_id", "warehouse", "warehouse_title", "qty", "origin_choices_digest", "origin_slices",
  ]) || !Array.isArray(group.origin_slices) || !group.origin_slices.length) return invalidInput();
  if (source.choices.length < 1) return invalidInput();
  const seenMovementIds = new Set<number>();
  const seenReceiptLineIds = new Set<number>();
  for (const choice of source.choices) {
    if (!positiveInt32(choice.source_movement_id) || !positiveInt32(choice.receipt_line_id)
        || seenMovementIds.has(choice.source_movement_id) || seenReceiptLineIds.has(choice.receipt_line_id)
        || !/^(0|[1-9][0-9]{0,11})\.[0-9]{2}$/.test(choice.free)
        || !positiveInt32(choice.receipt_id) || typeof choice.receipt_number !== "string" || !choice.receipt_number.trim()
        || !(choice.batch_ref === null || typeof choice.batch_ref === "string")
        || !(choice.qc_decided_at === null || typeof choice.qc_decided_at === "string")) return invalidInput();
    seenMovementIds.add(choice.source_movement_id);
    seenReceiptLineIds.add(choice.receipt_line_id);
  }
  const allocations: Record<string, string> = {};
  for (const slice of group.origin_slices) {
    if (!isRecord(slice) || !hasExactKeys(slice, ["source_movement_id", "receipt_line_id", "qty"])
        || !positiveInt32(slice.source_movement_id) || !positiveInt32(slice.receipt_line_id)
        || typeof slice.qty !== "string" || Object.hasOwn(allocations, String(slice.source_movement_id))) return invalidInput();
    allocations[String(slice.source_movement_id)] = slice.qty;
  }
  const canonical = buildOriginSelectionInput(source, qty, allocations);
  if (canonicalJson(canonical) !== canonicalJson(value)) return invalidInput();
  return canonical;
}

export function freezeCatalogOriginAddCommand(
  dealId: number,
  input: CatalogOriginDealItemAddInput,
  source: CatalogOriginFacts,
): FrozenCatalogOriginAddCommand {
  if (!positiveInt32(dealId) || !isRecord(input)
      || !hasExactKeys(input, [
        "sku_id", "qty", "request_key", "catalog_context", "origin_selection",
        ...(Object.hasOwn(input, "unit_price") ? ["unit_price"] : []),
      ]) || !positiveInt32(input.sku_id) || !validUuid(input.request_key)
      || typeof input.qty !== "string") return invalidInput();
  validateContext(input.catalog_context);
  if (input.sku_id !== source.skuId
      || input.catalog_context.organization_id !== source.organizationId
      || input.catalog_context.installation_revision !== source.installationRevision
      || typeof source.skuCode !== "string" || !source.skuCode.trim()
      || source.certified !== true || source.policy !== "receipt_bound_v1"
      || !DIGEST_PATTERN.test(source.digest)) return invalidInput();
  const quantity = canonicalQuantity(input.qty).text;
  const selection = canonicalOriginInput(source, quantity, input.origin_selection);
  const unitPrice = Object.hasOwn(input, "unit_price") ? input.unit_price : undefined;
  if (unitPrice !== undefined && (typeof unitPrice !== "number" || !Number.isFinite(unitPrice) || unitPrice < 0)) return invalidInput();
  const requestKey = input.request_key.toLowerCase();
  const body = {
    sku_id: input.sku_id,
    qty: quantity,
    request_key: requestKey,
    catalog_context: {
      organization_id: input.catalog_context.organization_id,
      installation_revision: input.catalog_context.installation_revision,
    },
    origin_selection: selection,
    ...(unitPrice !== undefined ? { unit_price: unitPrice } : {}),
  };
  const proof = freezeOriginProof(source, selection);
  const frozenProof = Object.freeze({ ...proof, qty: quantity, unit_price: unitPrice ?? null });
  return freezeCommand({
    kind: "origin_add" as const,
    dealId,
    requestKey,
    endpoint: `/api/sales/deals/${dealId}/items`,
    bodyJson: JSON.stringify(body),
    proof: frozenProof,
  });
}

function validateFrozenOriginAdd(command: FrozenCatalogOriginAddCommand): FrozenCatalogOriginAddCommand["proof"] {
  if (!isRecord(command) || command.kind !== "origin_add" || !positiveInt32(command.dealId)
      || !validUuid(command.requestKey) || command.requestKey !== command.requestKey.toLowerCase()
      || command.endpoint !== `/api/sales/deals/${command.dealId}/items` || !isRecord(command.proof)
      || !hasExactKeys(command.proof, [
        "organization_id", "installation_revision", "sku_id", "sku_code", "qty", "unit_price", "origin_selection", "source",
      ])) return invalidInput();
  const body = parseFrozenJson(command.bodyJson);
  const hasPrice = Object.hasOwn(body, "unit_price");
  if (!hasExactKeys(body, [
    "sku_id", "qty", "request_key", "catalog_context", "origin_selection", ...(hasPrice ? ["unit_price"] : []),
  ]) || body.request_key !== command.requestKey || !positiveInt32(body.sku_id)
      || typeof body.qty !== "string" || canonicalQuantity(body.qty).text !== body.qty) return invalidInput();
  validateContext(body.catalog_context);
  const proof = command.proof;
  if (!positiveInt32(proof.organization_id) || !positiveInt32(proof.installation_revision)
      || !positiveInt32(proof.sku_id) || proof.sku_id !== body.sku_id
      || typeof proof.sku_code !== "string" || !proof.sku_code.trim() || proof.qty !== body.qty
      || !isRecord(proof.source) || proof.source.organizationId !== proof.organization_id
      || proof.source.installationRevision !== proof.installation_revision || proof.source.skuId !== proof.sku_id
      || proof.source.skuCode !== proof.sku_code || proof.source.certified !== true
      || proof.source.policy !== "receipt_bound_v1"
      || body.catalog_context.organization_id !== proof.organization_id
      || body.catalog_context.installation_revision !== proof.installation_revision
      || !Array.isArray(proof.source.choices)) return invalidInput();
  const selection = canonicalOriginInput(proof.source, body.qty, body.origin_selection);
  if (canonicalJson(selection) !== canonicalJson(proof.origin_selection)
      || (hasPrice && (typeof body.unit_price !== "number" || !Number.isFinite(body.unit_price) || body.unit_price < 0))
      || proof.unit_price !== (hasPrice ? body.unit_price : null)) return invalidInput();
  return proof;
}

function expectedOriginSnapshot(proof: FrozenCatalogOriginAddCommand["proof"]): DealItemOriginSnapshot {
  const group = proof.origin_selection.warehouses[0];
  const requestedPairs = new Set(group.origin_slices.map((slice) => `${slice.source_movement_id}:${slice.receipt_line_id}`));
  const metadata = proof.source.choices.filter((choice) => requestedPairs.has(`${choice.source_movement_id}:${choice.receipt_line_id}`))
    .map((choice) => ({
      source_movement_id: choice.source_movement_id,
      receipt_line_id: choice.receipt_line_id,
      receipt_id: choice.receipt_id,
      receipt_number: choice.receipt_number,
      batch_ref: choice.batch_ref,
      qc_decided_at: choice.qc_decided_at,
    }));
  return {
    schema_version: 1,
    organization_id: proof.organization_id,
    installation_revision: proof.installation_revision,
    sku_id: proof.sku_id,
    sku_code: proof.sku_code,
    qty: proof.qty,
    warehouses: [{ ...group, metadata_rows: metadata }],
  };
}

function freezeCombinedOriginCommand(
  dealId: number,
  input: Omit<CatalogOriginDealItemAddInput, "unit_price">,
  source: CatalogOriginFacts,
): FrozenCatalogOriginAddCommand {
  try {
    return freezeCatalogOriginAddCommand(dealId, input, source);
  } catch (error) {
    if (error instanceof CatalogOriginError && error.code === "invalid_input") return invalidInput();
    throw error;
  }
}

const CATALOG_PRICE_CAPTURE_KEYS = [
  "organization_id", "sku_id", "currency", "as_of", "expected_installation_revision", "selection", "version",
] as const;
const CATALOG_PRICE_VERSION_CAPTURE_KEYS = [
  "id", "organization_id", "sku_id", "currency", "revision", "effective_from", "state",
  "gross_unit", "vat_rate", "vat_basis", "source_evidence", "actor", "content_digest",
] as const;

interface ValidatedCombinedAdd {
  expected: ExpectedSelection;
  qtyCents: bigint;
  expectedPrice: DealItemCatalogPrice;
  originProof: FrozenCatalogOriginAddCommand["proof"];
  expectedOrigin: DealItemOriginSnapshot;
}

function captureMoneyCents(value: unknown, allowZero: boolean): bigint {
  if (typeof value !== "string" || !MONEY_PATTERN.test(value)) return invalidInput();
  const match = MONEY_PATTERN.exec(value)!;
  const cents = BigInt(match[1]) * 100n + BigInt(match[2]);
  if (cents > MAX_CENTS || (!allowZero && cents === 0n)) return invalidInput();
  return cents;
}

function capturedText(value: unknown, minimum: number, maximum: number): value is string {
  return typeof value === "string" && value === value.trim()
    && Array.from(value).length >= minimum && Array.from(value).length <= maximum;
}

function copyCombinedPriceCapture(
  value: unknown,
  expected: ExpectedSelection,
  installationRevision: number,
): CatalogPriceAddCapture {
  if (!isRecord(value) || !hasExactKeys(value, CATALOG_PRICE_CAPTURE_KEYS)
      || !positiveInt32(value.organization_id) || !positiveInt32(value.sku_id)
      || !positiveInt32(value.expected_installation_revision)
      || typeof value.currency !== "string" || !/^[A-Z]{3}$/.test(value.currency)
      || !isRealDate(value.as_of)
      || value.organization_id !== expected.organization_id || value.sku_id !== expected.sku_id
      || value.expected_installation_revision !== installationRevision
      || value.currency !== expected.currency || value.as_of !== expected.selected_on) return invalidInput();

  const rawSelection = value.selection;
  if (!isRecord(rawSelection) || !hasExactKeys(rawSelection, ["version_id", "content_digest", "selected_on", "currency"])
      || !positiveInt32(rawSelection.version_id) || typeof rawSelection.content_digest !== "string"
      || !DIGEST_PATTERN.test(rawSelection.content_digest) || !isRealDate(rawSelection.selected_on)
      || typeof rawSelection.currency !== "string" || !/^[A-Z]{3}$/.test(rawSelection.currency)
      || rawSelection.version_id !== expected.version_id || rawSelection.content_digest !== expected.content_digest
      || rawSelection.selected_on !== expected.selected_on || rawSelection.currency !== expected.currency) return invalidInput();

  const rawVersion = value.version;
  if (!isRecord(rawVersion) || !hasExactKeys(rawVersion, CATALOG_PRICE_VERSION_CAPTURE_KEYS)
      || !positiveInt32(rawVersion.id) || !positiveInt32(rawVersion.organization_id)
      || !positiveInt32(rawVersion.sku_id) || !positiveInt32(rawVersion.revision)
      || rawVersion.organization_id !== expected.organization_id || rawVersion.sku_id !== expected.sku_id
      || rawVersion.currency !== expected.currency || !isRealDate(rawVersion.effective_from)
      || rawVersion.effective_from > expected.selected_on || rawVersion.state !== "active"
      || typeof rawVersion.content_digest !== "string" || !DIGEST_PATTERN.test(rawVersion.content_digest)
      || !capturedText(rawVersion.source_evidence, 1, 1000) || !capturedText(rawVersion.actor, 1, 200)
      || !capturedText(rawVersion.vat_basis, 1, 200)
      || rawVersion.id !== expected.version_id || rawVersion.content_digest !== expected.content_digest) return invalidInput();

  captureMoneyCents(rawVersion.gross_unit, false);
  const rateCents = captureMoneyCents(rawVersion.vat_rate, true);
  if (rateCents > 10_000n) return invalidInput();

  const selection = Object.freeze({
    version_id: rawSelection.version_id,
    content_digest: rawSelection.content_digest,
    selected_on: rawSelection.selected_on,
    currency: rawSelection.currency,
  });
  const version = Object.freeze({
    id: rawVersion.id,
    organization_id: rawVersion.organization_id,
    sku_id: rawVersion.sku_id,
    currency: rawVersion.currency,
    revision: rawVersion.revision,
    effective_from: rawVersion.effective_from,
    state: "active" as const,
    gross_unit: rawVersion.gross_unit as string,
    vat_rate: rawVersion.vat_rate as string,
    vat_basis: rawVersion.vat_basis as string,
    source_evidence: rawVersion.source_evidence,
    actor: rawVersion.actor,
    content_digest: rawVersion.content_digest,
  });
  return Object.freeze({
    organization_id: value.organization_id,
    sku_id: value.sku_id,
    currency: value.currency,
    as_of: value.as_of,
    expected_installation_revision: value.expected_installation_revision,
    selection,
    version,
  });
}

function moneyText(cents: bigint): string {
  if (cents < 0n || cents > MAX_CENTS) return invalidInput();
  return `${cents / 100n}.${(cents % 100n).toString().padStart(2, "0")}`;
}

function combinedExpectedPrice(capture: CatalogPriceAddCapture, qtyCents: bigint): DealItemCatalogPrice {
  const grossUnitCents = captureMoneyCents(capture.version.gross_unit, false);
  const rateCents = captureMoneyCents(capture.version.vat_rate, true);
  const line = calculatedLine(qtyCents, grossUnitCents, rateCents);
  return {
    version_id: capture.version.id,
    content_digest: capture.version.content_digest,
    revision: capture.version.revision,
    organization_id: capture.organization_id,
    sku_id: capture.sku_id,
    currency: capture.currency,
    effective_from: capture.version.effective_from,
    selected_on: capture.as_of,
    state: "active",
    gross_unit: capture.version.gross_unit!,
    vat_rate: capture.version.vat_rate!,
    vat_basis: capture.version.vat_basis!,
    source_evidence: capture.version.source_evidence,
    algorithm: "gross_net_first_half_up_v1",
    net: moneyText(line.net),
    tax: moneyText(line.tax),
    total: moneyText(line.gross),
  };
}

function validateFrozenCombinedAdd(command: FrozenCatalogCombinedAddCommand): ValidatedCombinedAdd {
  if (!isRecord(command) || !hasExactKeys(command, ["kind", "dealId", "requestKey", "endpoint", "bodyJson", "proof"])
      || command.kind !== "combined_add" || !positiveInt32(command.dealId)
      || !validUuid(command.requestKey) || command.requestKey !== command.requestKey.toLowerCase()
      || !isRecord(command.proof)
      || !hasExactKeys(command.proof, ["priceCapture", "origin"])) return invalidInput();

  const body = parseFrozenJson(command.bodyJson);
  if (!hasExactKeys(body, [
    "sku_id", "qty", "request_key", "catalog_context", "catalog_price_selection", "origin_selection",
    ...(Object.hasOwn(body, "repeat_context") ? ["repeat_context"] : []),
    ...(Object.hasOwn(body, "saved_call_context") ? ["saved_call_context"] : []),
  ]) || !positiveInt32(body.sku_id) || body.request_key !== command.requestKey
      || typeof body.qty !== "string" || canonicalQuantity(body.qty).text !== body.qty) return invalidInput();
  validateContext(body.catalog_context);
  validateSelection(body.catalog_price_selection);
  const savedCall = Object.hasOwn(body, "saved_call_context");
  if (command.endpoint !== `/api/sales/deals/${command.dealId}/items${savedCall ? "/from-saved-call" : ""}`
    || (savedCall && Object.hasOwn(body, "repeat_context"))) return invalidInput();
  if (savedCall) {
    const binding = copySavedCallItemContext(body.saved_call_context, command.dealId);
    if (binding.creation_request_key === command.requestKey) return invalidInput();
  }
  if (Object.hasOwn(body, "repeat_context")) copyCatalogRepeatContext(body.repeat_context, command.dealId, body.sku_id);
  const expected = expectedSelection(body.catalog_context, body.catalog_price_selection, body.sku_id);
  const qtyCents = canonicalQuantity(body.qty).cents;

  // Revalidate the source command through the existing price-only contract.
  const priceOnlyBody = {
    sku_id: body.sku_id,
    qty: body.qty,
    request_key: body.request_key,
    catalog_context: body.catalog_context,
    catalog_price_selection: body.catalog_price_selection,
  };
  const priceOnlyCommand = freezeCommand({
    kind: "add" as const,
    dealId: command.dealId,
    requestKey: command.requestKey,
    endpoint: `/api/sales/deals/${command.dealId}/items`,
    bodyJson: JSON.stringify(priceOnlyBody),
  });
  validateFrozenAdd(priceOnlyCommand);
  const priceCapture = copyCombinedPriceCapture(command.proof.priceCapture, expected, body.catalog_context.installation_revision);
  const expectedPrice = combinedExpectedPrice(priceCapture, qtyCents);

  const rawOriginProof = command.proof.origin;
  if (!isRecord(rawOriginProof) || !hasExactKeys(rawOriginProof, [
    "organization_id", "installation_revision", "sku_id", "sku_code", "qty", "unit_price", "origin_selection", "source",
  ]) || rawOriginProof.unit_price !== null || rawOriginProof.qty !== body.qty
      || rawOriginProof.organization_id !== body.catalog_context.organization_id
      || rawOriginProof.installation_revision !== body.catalog_context.installation_revision
      || rawOriginProof.sku_id !== body.sku_id || typeof rawOriginProof.sku_code !== "string") return invalidInput();

  const originCommand = freezeCombinedOriginCommand(command.dealId, {
    sku_id: body.sku_id,
    qty: body.qty,
    request_key: command.requestKey,
    catalog_context: body.catalog_context,
    origin_selection: body.origin_selection as DealItemOriginSelectionInput,
  }, rawOriginProof.source as CatalogOriginFacts);
  if (originCommand.requestKey !== command.requestKey
      || canonicalJson(originCommand.proof) !== canonicalJson(rawOriginProof)
      || canonicalJson(JSON.parse(originCommand.bodyJson).origin_selection) !== canonicalJson(body.origin_selection)) return invalidInput();

  return {
    expected,
    qtyCents,
    expectedPrice,
    originProof: originCommand.proof,
    expectedOrigin: expectedOriginSnapshot(originCommand.proof),
  };
}

/**
 * Combines the explicit frozen price command with an already validated origin
 * capture. No price lookup or request-key generation occurs in this function.
 */
export function freezeCombinedCatalogOriginAddCommand(
  dealId: number,
  priceCapture: CatalogPriceAddCapture,
  priceCommand: FrozenCatalogAddCommand,
  source: CatalogOriginFacts,
  originSelection: DealItemOriginSelectionInput,
  repeatContext?: CatalogRepeatContext,
): FrozenCatalogCombinedAddCommand {
  if (!positiveInt32(dealId) || priceCommand.dealId !== dealId) return invalidInput();
  const { expected } = validateFrozenAdd(priceCommand);
  const priceBody = parseFrozenJson(priceCommand.bodyJson);
  validateContext(priceBody.catalog_context);
  const copiedPriceCapture = copyCombinedPriceCapture(
    priceCapture,
    expected,
    priceBody.catalog_context.installation_revision,
  );
  const originCommand = freezeCombinedOriginCommand(dealId, {
    sku_id: expected.sku_id,
    qty: canonicalQuantity(priceBody.qty).text,
    request_key: priceCommand.requestKey,
    catalog_context: priceBody.catalog_context,
    origin_selection: originSelection,
  }, source);
  if (originCommand.requestKey !== priceCommand.requestKey) return invalidInput();
  const originBody = parseFrozenJson(originCommand.bodyJson);
  const combinedBody = {
    sku_id: priceBody.sku_id,
    qty: priceBody.qty,
    request_key: priceBody.request_key,
    catalog_context: priceBody.catalog_context,
    catalog_price_selection: priceBody.catalog_price_selection,
    origin_selection: originBody.origin_selection,
    ...(repeatContext === undefined ? {} : { repeat_context: copyCatalogRepeatContext(repeatContext, dealId, expected.sku_id) }),
  };
  const command = freezeCommand({
    kind: "combined_add" as const,
    dealId,
    requestKey: priceCommand.requestKey,
    endpoint: priceCommand.endpoint,
    bodyJson: JSON.stringify(combinedBody),
    proof: Object.freeze({ priceCapture: copiedPriceCapture, origin: originCommand.proof }),
  });
  validateFrozenCombinedAdd(command);
  return command;
}

export function repeatContextForCommand(command: FrozenCatalogCombinedAddCommand): CatalogRepeatContext | null {
  validateFrozenCombinedAdd(command);
  const body = parseFrozenJson(command.bodyJson);
  return Object.hasOwn(body, "repeat_context") ? copyCatalogRepeatContext(body.repeat_context, command.dealId, Number(body.sku_id)) : null;
}

export function freezeSavedCallCombinedAddCommand(
  dealId: number, capture: CatalogPriceAddCapture, price: FrozenCatalogAddCommand,
  source: CatalogOriginFacts, selection: DealItemOriginSelectionInput, context: SavedCallItemContext,
): FrozenCatalogCombinedAddCommand {
  const ordinary = freezeCombinedCatalogOriginAddCommand(dealId, capture, price, source, selection);
  const command = freezeCommand({ ...ordinary, endpoint: `/api/sales/deals/${dealId}/items/from-saved-call`,
    bodyJson: JSON.stringify({ ...parseFrozenJson(ordinary.bodyJson), saved_call_context: copySavedCallItemContext(context, dealId) }) });
  validateFrozenCombinedAdd(command);
  return command;
}

export function savedCallContextForCommand(command: FrozenCatalogCombinedAddCommand): SavedCallItemContext | null {
  validateFrozenCombinedAdd(command);
  const body = parseFrozenJson(command.bodyJson);
  return Object.hasOwn(body, "saved_call_context") ? copySavedCallItemContext(body.saved_call_context, command.dealId) : null;
}

export async function savedCallCommandRequestHash(command: FrozenCatalogCombinedAddCommand): Promise<string> {
  const context = savedCallContextForCommand(command);
  if (!context) return invalidInput();
  const body = parseFrozenJson(command.bodyJson);
  const fields = { deal_id: command.dealId, sku_id: body.sku_id, qty: body.qty, catalog_context: body.catalog_context,
    operation: "saved_call_combined_add_v1", catalog_price_selection: body.catalog_price_selection,
    origin_selection: body.origin_selection, saved_call_context: context };
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(canonicalJson(fields)));
  return [...new Uint8Array(digest)].map(byte => byte.toString(16).padStart(2, "0")).join("");
}

export async function repeatCommandRequestHash(command: FrozenCatalogCombinedAddCommand): Promise<string> {
  const repeat = repeatContextForCommand(command);
  if (!repeat) return invalidInput();
  const body = parseFrozenJson(command.bodyJson);
  // Match _deal_item_add_fields: UUID is the receipt key, not part of this digest.
  const fields = { deal_id: command.dealId, sku_id: body.sku_id, qty: body.qty,
    catalog_context: body.catalog_context, operation: "catalog_selection_add_v1",
    catalog_price_selection: body.catalog_price_selection, origin_selection: body.origin_selection, repeat_context: repeat };
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(canonicalJson(fields)));
  return [...new Uint8Array(digest)].map(byte => byte.toString(16).padStart(2, "0")).join("");
}

function validateCombinedOriginalResult(
  item: Record<string, unknown>,
  validated: ValidatedCombinedAdd,
): DealItemFull {
  if (!positiveInt32(item.sku_id) || item.sku_id !== validated.expected.sku_id
      || item.code !== validated.originProof.sku_code || item.unit_price !== null
      || quantityCentsFromResponse(item.qty) !== validated.qtyCents
      || !Object.hasOwn(item, "catalog_price") || !Object.hasOwn(item, "origin_selection")) return invalidResponse();
  const price = decodeCatalogPrice(item.catalog_price, item, validated.expected, validated.expectedPrice);
  if (price.sku_id !== item.sku_id) return invalidResponse();
  const origin = decodeOriginSelection(item.origin_selection, item);
  if (origin.state !== "selected"
      || canonicalJson(origin.snapshot) !== canonicalJson(validated.expectedOrigin)) return invalidResponse();
  return item as unknown as DealItemFull;
}

/** Sends a combined price-and-origin add once; uncertain outcomes keep this same command and UUID. */
export async function addCombinedCatalogOriginDealItem(
  command: FrozenCatalogCombinedAddCommand,
): Promise<DealItemCatalogMutationAcknowledgement> {
  const validated = validateFrozenCombinedAdd(command);
  const savedCall = savedCallContextForCommand(command);
  let response: Response;
  try {
    response = await fetch(command.endpoint, {
      method: "POST",
      cache: "no-store",
      headers: { "Content-Type": "application/json" },
      body: command.bodyJson,
      ...(savedCall ? { mode: "same-origin" as const, credentials: "same-origin" as const, redirect: "error" as const } : {}),
    });
  } catch {
    throw new DealItemCatalogApiError("unconfirmed", undefined, command.requestKey);
  }
  if (!response.ok && savedCall) {
    let rejected = false;
    try {
      const value: unknown = await response.json();
      rejected = [401, 403, 404, 405, 409, 422].includes(response.status) && isRecord(value)
        && ((typeof value.detail === "string" && value.detail.length > 0) || (Array.isArray(value.detail) && value.detail.length > 0
          && value.detail.every(entry => isRecord(entry) && typeof entry.msg === "string" && typeof entry.type === "string" && Array.isArray(entry.loc))));
    } catch { /* A malformed rejection cannot prove that nothing was recorded. */ }
    throw new SavedCallItemWriteError(rejected, response.status, command.requestKey);
  }
  if (!response.ok) throw statusError(response.status, "write", command.requestKey);
  if (response.status !== 201) throw new DealItemCatalogApiError("unconfirmed", response.status, command.requestKey);
  try {
    const item = decodeBoundDealItem(await responseJson(response), validated.expected, undefined, validated.expectedPrice);
    validateCombinedOriginalResult(item as unknown as Record<string, unknown>, validated);
    if (!item.edit_token || !item.origin_selection
        || !await originSelectionDigestMatches(item.origin_selection)) invalidResponse();
    return mutationAcknowledgement(item);
  } catch {
    throw new DealItemCatalogApiError("unconfirmed", response.status, command.requestKey);
  }
}

/**
 * Reads the original receipt with the existing no-store reader, then checks
 * both captures. The returned historical result intentionally has no live CAS token.
 */
export async function reconcileCombinedCatalogOriginReceipt(
  command: FrozenCatalogCombinedAddCommand,
): Promise<HistoricalDealItemReceipt> {
  const validated = validateFrozenCombinedAdd(command);
  let receipt: HistoricalDealItemReceipt;
  try {
    const repeat = repeatContextForCommand(command);
    const savedCall = savedCallContextForCommand(command);
    const body = parseFrozenJson(command.bodyJson);
    receipt = savedCall ? await getSavedCallItemReceipt(command, savedCall)
      : await getCatalogDealItemReceipt(command.dealId, command.requestKey,
        repeat ? body.catalog_context as CatalogDealItemContext : undefined);
    if (repeat && receipt.request_hash !== await repeatCommandRequestHash(command)) invalidResponse();
  } catch (error) {
    if (error instanceof DealItemCatalogApiError && error.code === "invalid_response") {
      throw new DealItemCatalogApiError("unconfirmed", error.status, command.requestKey);
    }
    throw error;
  }
  try {
    validateCombinedOriginalResult(receipt.original_result as unknown as Record<string, unknown>, validated);
    const original = receipt.original_result;
    if (!original.origin_selection
        || !await originSelectionDigestMatches(original.origin_selection)) invalidResponse();
    return receipt;
  } catch {
    throw new DealItemCatalogApiError("unconfirmed", 200, command.requestKey);
  }
}

async function getSavedCallItemReceipt(command: FrozenCatalogCombinedAddCommand, context: SavedCallItemContext): Promise<HistoricalDealItemReceipt> {
  const digest = await savedCallCommandRequestHash(command), body = parseFrozenJson(command.bodyJson);
  validateContext(body.catalog_context);
  const params = new URLSearchParams({ expected_organization_id: String(body.catalog_context.organization_id),
    expected_installation_revision: String(body.catalog_context.installation_revision),
    expected_principal: context.expected_principal, expected_request_hash: digest });
  let response: Response;
  try { response = await fetch(`${command.endpoint}/requests/${command.requestKey}?${params}`, {
    cache: "no-store", mode: "same-origin", credentials: "same-origin", redirect: "error",
  }); } catch { throw new DealItemCatalogApiError("unavailable", undefined, command.requestKey); }
  if (!response.ok) throw statusError(response.status, "receipt", command.requestKey);
  try {
    const value: unknown = await response.json();
    if (response.status !== 200 || !isRecord(value) || !hasExactKeys(value, ["version", "deal_id", "request_key", "request_hash", "status", "result_kind", "original_result"])
      || value.version !== 1 || value.deal_id !== command.dealId || value.request_key !== command.requestKey
      || value.request_hash !== digest || value.status !== "recorded" || value.result_kind !== "historical_original") return invalidResponse();
    return { version: 1, deal_id: command.dealId, request_key: command.requestKey, request_hash: digest,
      status: "recorded", result_kind: "historical_original", original_result: decodeHistoricalItem(value.original_result) };
  } catch { throw new DealItemCatalogApiError("unconfirmed", response.status, command.requestKey); }
}

export async function addOriginDealItem(
  command: FrozenCatalogOriginAddCommand,
): Promise<DealItemOriginMutationAcknowledgement> {
  const proof = validateFrozenOriginAdd(command);
  let response: Response;
  try {
    response = await fetch(command.endpoint, {
      method: "POST",
      cache: "no-store",
      headers: { "Content-Type": "application/json" },
      body: command.bodyJson,
    });
  } catch {
    throw new DealItemCatalogApiError("unconfirmed", undefined, command.requestKey);
  }
  if (!response.ok) throw statusError(response.status, "write", command.requestKey);
  if (response.status !== 201) throw new DealItemCatalogApiError("unconfirmed", response.status, command.requestKey);
  try {
    const payload = await responseJson(response);
    const [item] = decodeDealItemList([payload]);
    const originSelection = item.origin_selection;
    if (!item.edit_token || item.sku_id !== proof.sku_id || item.code !== proof.sku_code
        || quantityCentsFromResponse(item.qty) !== originQuantityCents(proof.qty)
        || item.unit_price !== proof.unit_price || item.catalog_price || !originSelection
        || originSelection.state !== "selected"
        || canonicalJson(originSelection.snapshot) !== canonicalJson(expectedOriginSnapshot(proof))
        || !await originSelectionDigestMatches(originSelection)) invalidResponse();
    const { edit_token: originalEditToken, ...originalResult } = item;
    return {
      result_kind: "original_write_acknowledgement",
      original_result: { ...originalResult, original_edit_token: originalEditToken, origin_selection: originSelection },
    };
  } catch {
    throw new DealItemCatalogApiError("unconfirmed", response.status, command.requestKey);
  }
}

export function freezeCatalogAddCommand(
  dealId: number,
  input: CatalogDealItemAddInput,
): FrozenCatalogAddCommand {
  if (!positiveInt32(dealId) || !isRecord(input)
      || !hasExactKeys(input, ["sku_id", "qty", "request_key", "catalog_context", "catalog_price_selection"])
      || !positiveInt32(input.sku_id) || !validUuid(input.request_key)) return invalidInput();
  validateContext(input.catalog_context);
  validateSelection(input.catalog_price_selection);
  const qty = canonicalQuantity(input.qty).text;
  const requestKey = input.request_key.toLowerCase();
  const bodyJson = JSON.stringify({
    sku_id: input.sku_id,
    qty,
    request_key: requestKey,
    catalog_context: {
      organization_id: input.catalog_context.organization_id,
      installation_revision: input.catalog_context.installation_revision,
    },
    catalog_price_selection: {
      version_id: input.catalog_price_selection.version_id,
      content_digest: input.catalog_price_selection.content_digest,
      selected_on: input.catalog_price_selection.selected_on,
      currency: input.catalog_price_selection.currency,
    },
  });
  return freezeCommand({
    kind: "add" as const,
    dealId,
    requestKey,
    endpoint: `/api/sales/deals/${dealId}/items`,
    bodyJson,
  });
}

export function freezeCatalogReselectCommand(
  dealId: number,
  itemId: number,
  input: CatalogDealItemReselectInput,
): FrozenCatalogReselectCommand {
  if (!positiveInt32(dealId) || !positiveInt32(itemId) || !isRecord(input)
      || !hasExactKeys(input, ["request_key", "expected_sku_id", "catalog_context", "catalog_price_selection", "expected_edit_token"])
      || !positiveInt32(input.expected_sku_id)
      || !validUuid(input.request_key)
      || typeof input.expected_edit_token !== "string" || !EDIT_TOKEN_PATTERN.test(input.expected_edit_token)) {
    return invalidInput();
  }
  validateContext(input.catalog_context);
  validateSelection(input.catalog_price_selection);
  const requestKey = input.request_key.toLowerCase();
  const bodyJson = JSON.stringify({
    catalog_context: {
      organization_id: input.catalog_context.organization_id,
      installation_revision: input.catalog_context.installation_revision,
    },
    catalog_price_selection: {
      version_id: input.catalog_price_selection.version_id,
      content_digest: input.catalog_price_selection.content_digest,
      selected_on: input.catalog_price_selection.selected_on,
      currency: input.catalog_price_selection.currency,
    },
    request_key: requestKey,
    expected_edit_token: input.expected_edit_token,
  });
  return freezeCommand({
    kind: "reselect" as const,
    dealId,
    itemId,
    expectedSkuId: input.expected_sku_id,
    requestKey,
    endpoint: `/api/sales/deals/${dealId}/items/${itemId}/catalog-price`,
    bodyJson,
  });
}

function parseFrozenJson(bodyJson: unknown): Record<string, unknown> {
  if (typeof bodyJson !== "string") return invalidInput();
  try {
    const value: unknown = JSON.parse(bodyJson);
    if (!isRecord(value)) return invalidInput();
    return value;
  } catch {
    return invalidInput();
  }
}

function validateFrozenAdd(command: FrozenCatalogAddCommand): { expected: ExpectedSelection; qtyCents: bigint } {
  if (!isRecord(command) || command.kind !== "add" || !positiveInt32(command.dealId)
      || !validUuid(command.requestKey) || command.requestKey !== command.requestKey.toLowerCase()
      || command.endpoint !== `/api/sales/deals/${command.dealId}/items`) return invalidInput();
  const body = parseFrozenJson(command.bodyJson);
  if (!hasExactKeys(body, ["sku_id", "qty", "request_key", "catalog_context", "catalog_price_selection"])
      || !positiveInt32(body.sku_id) || body.request_key !== command.requestKey
      || typeof body.qty !== "string" || canonicalQuantity(body.qty).text !== body.qty) return invalidInput();
  validateContext(body.catalog_context);
  validateSelection(body.catalog_price_selection);
  return {
    expected: expectedSelection(body.catalog_context, body.catalog_price_selection, body.sku_id),
    qtyCents: canonicalQuantity(body.qty).cents,
  };
}

function validateFrozenReselect(command: FrozenCatalogReselectCommand): ExpectedSelection {
  if (!isRecord(command) || command.kind !== "reselect" || !positiveInt32(command.dealId)
      || !positiveInt32(command.itemId) || !positiveInt32(command.expectedSkuId)
      || !validUuid(command.requestKey) || command.requestKey !== command.requestKey.toLowerCase()
      || command.endpoint !== `/api/sales/deals/${command.dealId}/items/${command.itemId}/catalog-price`) {
    return invalidInput();
  }
  const body = parseFrozenJson(command.bodyJson);
  if (!hasExactKeys(body, ["catalog_context", "catalog_price_selection", "request_key", "expected_edit_token"])
      || body.request_key !== command.requestKey
      || typeof body.expected_edit_token !== "string" || !EDIT_TOKEN_PATTERN.test(body.expected_edit_token)) {
    return invalidInput();
  }
  validateContext(body.catalog_context);
  validateSelection(body.catalog_price_selection);
  return expectedSelection(body.catalog_context, body.catalog_price_selection, command.expectedSkuId);
}

function isFiniteOptionalAmount(value: unknown): value is number | null {
  return value === null || (typeof value === "number" && Number.isFinite(value) && value >= 0);
}

const CATALOG_PRICE_KEYS = [
  "version_id", "content_digest", "revision", "organization_id", "sku_id", "currency",
  "effective_from", "selected_on", "state", "gross_unit", "vat_rate", "vat_basis",
  "source_evidence", "algorithm", "net", "tax", "total",
] as const;

function decodeCatalogPrice(
  value: unknown,
  item: Record<string, unknown>,
  expected?: ExpectedSelection,
  expectedPrice?: DealItemCatalogPrice,
): DealItemCatalogPrice {
  if (!isRecord(value) || !hasExactKeys(value, CATALOG_PRICE_KEYS)
      || !positiveInt32(value.version_id) || !positiveInt32(value.revision)
      || !positiveInt32(value.organization_id) || !positiveInt32(value.sku_id)
      || typeof value.content_digest !== "string" || !DIGEST_PATTERN.test(value.content_digest)
      || typeof value.currency !== "string" || !/^[A-Z]{3}$/.test(value.currency)
      || !isRealDate(value.effective_from) || !isRealDate(value.selected_on)
      || value.effective_from > value.selected_on || value.state !== "active"
      || typeof value.vat_basis !== "string" || !value.vat_basis.trim() || codePointLength(value.vat_basis) > 200
      || value.vat_basis !== value.vat_basis.trim()
      || typeof value.source_evidence !== "string" || !value.source_evidence.trim()
      || codePointLength(value.source_evidence) > 1000
      || value.source_evidence !== value.source_evidence.trim()
      || value.algorithm !== "gross_net_first_half_up_v1") return invalidResponse();

  const grossUnit = canonicalMoneyCents(value.gross_unit, false);
  const rate = canonicalMoneyCents(value.vat_rate);
  const net = canonicalMoneyCents(value.net);
  const tax = canonicalMoneyCents(value.tax);
  const total = canonicalMoneyCents(value.total);
  if (rate > 10_000n || total !== net + tax) return invalidResponse();
  const qty = quantityCentsFromResponse(item.qty);
  const calculated = calculatedLine(qty, grossUnit, rate);
  if (calculated.gross !== total || calculated.net !== net || calculated.tax !== tax) return invalidResponse();
  if (expected && (value.organization_id !== expected.organization_id || value.sku_id !== expected.sku_id
      || value.version_id !== expected.version_id || value.content_digest !== expected.content_digest
      || value.selected_on !== expected.selected_on || value.currency !== expected.currency)) {
    return invalidResponse();
  }
  if (expectedPrice && CATALOG_PRICE_KEYS.some((key) =>
    key !== "net" && key !== "tax" && key !== "total" && value[key] !== expectedPrice[key])) return invalidResponse();
  return value as unknown as DealItemCatalogPrice;
}

const LIVE_ITEM_KEYS = [
  "id", "sku_id", "code", "title", "unit", "qty", "unit_price", "last_price", "min_price",
] as const;

function originQuantityCents(value: unknown): bigint {
  if (typeof value !== "string" || !/^(0|[1-9][0-9]{0,11})\.([0-9]{2})$/.test(value)) return invalidResponse();
  const cents = BigInt(value.slice(0, value.indexOf(".")))*100n + BigInt(value.slice(value.indexOf(".") + 1));
  if (cents <= 0n || cents > MAX_CENTS) return invalidResponse();
  return cents;
}

function compareCodePoints(left: string, right: string): number {
  const a = Array.from(left, character => character.codePointAt(0)!);
  const b = Array.from(right, character => character.codePointAt(0)!);
  for (let index = 0; index < Math.min(a.length, b.length); index += 1) {
    if (a[index] !== b[index]) return a[index] - b[index];
  }
  return a.length - b.length;
}

function decodeOriginSelection(value: unknown, item: Record<string, unknown>): DealItemOriginSelection {
  if (!isRecord(value) || !hasExactKeys(value, ["snapshot", "selection_digest", "state"])
      || typeof value.selection_digest !== "string" || !DIGEST_PATTERN.test(value.selection_digest)
      || (value.state !== "selected" && value.state !== "stale_quantity") || !isRecord(value.snapshot)) {
    return invalidResponse();
  }
  const snapshot = value.snapshot;
  if (!hasExactKeys(snapshot, ["schema_version", "organization_id", "installation_revision", "sku_id", "sku_code", "qty", "warehouses"])
      || snapshot.schema_version !== 1 || !positiveInt32(snapshot.organization_id)
      || !positiveInt32(snapshot.installation_revision) || snapshot.sku_id !== item.sku_id
      || snapshot.sku_code !== item.code || typeof snapshot.sku_code !== "string"
      || !Array.isArray(snapshot.warehouses) || snapshot.warehouses.length < 1 || snapshot.warehouses.length > 100) {
    return invalidResponse();
  }
  const snapshotCents = originQuantityCents(snapshot.qty);
  if (value.state === "selected" && snapshotCents !== quantityCentsFromResponse(item.qty)) return invalidResponse();

  let previousWarehouse = "";
  let previousWarehouseId = 0;
  let warehouseTotal = 0n;
  const seenWarehouseIds = new Set<number>();
  const seenWarehouseNames = new Set<string>();
  const seenSourceIds = new Set<number>();
  const seenReceiptLineIds = new Set<number>();
  let totalSelectedSlices = 0;
  for (const rawWarehouse of snapshot.warehouses) {
    if (!isRecord(rawWarehouse) || !hasExactKeys(rawWarehouse, [
      "warehouse_id", "warehouse", "warehouse_title", "qty", "origin_choices_digest", "origin_slices", "metadata_rows",
    ]) || !positiveInt32(rawWarehouse.warehouse_id)
      || typeof rawWarehouse.warehouse !== "string" || !rawWarehouse.warehouse.trim() || rawWarehouse.warehouse.length > 128
      || typeof rawWarehouse.warehouse_title !== "string" || !rawWarehouse.warehouse_title.trim() || rawWarehouse.warehouse_title.length > 255
      || typeof rawWarehouse.origin_choices_digest !== "string" || !DIGEST_PATTERN.test(rawWarehouse.origin_choices_digest)
      || !Array.isArray(rawWarehouse.origin_slices) || !rawWarehouse.origin_slices.length || rawWarehouse.origin_slices.length > 100
      || !Array.isArray(rawWarehouse.metadata_rows) || !rawWarehouse.metadata_rows.length || rawWarehouse.metadata_rows.length > 100) {
      return invalidResponse();
    }
    const warehouse = rawWarehouse.warehouse;
    if (seenWarehouseIds.has(rawWarehouse.warehouse_id) || seenWarehouseNames.has(warehouse)
        || compareCodePoints(warehouse, previousWarehouse) < 0
        || (warehouse === previousWarehouse && rawWarehouse.warehouse_id <= previousWarehouseId)) {
      return invalidResponse();
    }
    previousWarehouse = warehouse;
    previousWarehouseId = rawWarehouse.warehouse_id;
    seenWarehouseIds.add(rawWarehouse.warehouse_id);
    seenWarehouseNames.add(warehouse);
    const groupCents = originQuantityCents(rawWarehouse.qty);
    warehouseTotal += groupCents;

    const slicePairs = new Set<string>();
    let previousSourceId = 0;
    let sliceTotal = 0n;
    for (const rawSlice of rawWarehouse.origin_slices) {
      if (!isRecord(rawSlice) || !hasExactKeys(rawSlice, ["source_movement_id", "receipt_line_id", "qty"])
          || !positiveInt32(rawSlice.source_movement_id) || rawSlice.source_movement_id <= previousSourceId
          || !positiveInt32(rawSlice.receipt_line_id) || seenSourceIds.has(rawSlice.source_movement_id)
          || seenReceiptLineIds.has(rawSlice.receipt_line_id)) return invalidResponse();
      previousSourceId = rawSlice.source_movement_id;
      seenSourceIds.add(rawSlice.source_movement_id);
      seenReceiptLineIds.add(rawSlice.receipt_line_id);
      const pair = `${rawSlice.source_movement_id}:${rawSlice.receipt_line_id}`;
      if (slicePairs.has(pair)) return invalidResponse();
      slicePairs.add(pair);
      sliceTotal += originQuantityCents(rawSlice.qty);
    }
    totalSelectedSlices += rawWarehouse.origin_slices.length;
    if (totalSelectedSlices > 100) return invalidResponse();
    if (sliceTotal !== groupCents || rawWarehouse.metadata_rows.length !== rawWarehouse.origin_slices.length) return invalidResponse();

    let previousMetadataSource = 0;
    const metadataPairs = new Set<string>();
    for (const rawMetadata of rawWarehouse.metadata_rows) {
      if (!isRecord(rawMetadata) || !hasExactKeys(rawMetadata, [
        "source_movement_id", "receipt_line_id", "receipt_id", "receipt_number", "batch_ref", "qc_decided_at",
      ]) || !positiveInt32(rawMetadata.source_movement_id) || rawMetadata.source_movement_id <= previousMetadataSource
        || !positiveInt32(rawMetadata.receipt_line_id) || !positiveInt32(rawMetadata.receipt_id)
        || typeof rawMetadata.receipt_number !== "string" || !rawMetadata.receipt_number.trim() || rawMetadata.receipt_number.length > 128
        || !(rawMetadata.batch_ref === null || (typeof rawMetadata.batch_ref === "string" && rawMetadata.batch_ref.length <= 64))
        || !(rawMetadata.qc_decided_at === null || (typeof rawMetadata.qc_decided_at === "string" && rawMetadata.qc_decided_at.length <= 64))) {
        return invalidResponse();
      }
      previousMetadataSource = rawMetadata.source_movement_id;
      const pair = `${rawMetadata.source_movement_id}:${rawMetadata.receipt_line_id}`;
      if (metadataPairs.has(pair)) return invalidResponse();
      metadataPairs.add(pair);
    }
    if (slicePairs.size !== metadataPairs.size || [...slicePairs].some((pair) => !metadataPairs.has(pair))) return invalidResponse();
  }
  if (warehouseTotal !== snapshotCents) return invalidResponse();
  return value as unknown as DealItemOriginSelection;
}

function hasLiveItemKeys(value: Record<string, unknown>): boolean {
  const keys: string[] = [...LIVE_ITEM_KEYS];
  if (Object.hasOwn(value, "edit_token")) keys.push("edit_token");
  if (Object.hasOwn(value, "catalog_price")) keys.push("catalog_price");
  if (Object.hasOwn(value, "origin_selection")) keys.push("origin_selection");
  return hasExactKeys(value, keys)
    && (!Object.hasOwn(value, "catalog_price") || isRecord(value.catalog_price))
    && (!Object.hasOwn(value, "origin_selection") || isRecord(value.origin_selection));
}

function decodeBoundDealItem(
  value: unknown,
  expected?: ExpectedSelection,
  expectedItemId?: number,
  expectedPrice?: DealItemCatalogPrice,
): DealItemFull {
  if (!isRecord(value) || !hasLiveItemKeys(value) || !positiveInt32(value.id) || !positiveInt32(value.sku_id)
      || (expectedItemId !== undefined && value.id !== expectedItemId)
      || typeof value.code !== "string"
      || typeof value.title !== "string"
      || typeof value.unit !== "string"
      || typeof value.qty !== "number" || !Number.isFinite(value.qty)
      || !isFiniteOptionalAmount(value.unit_price) || value.unit_price !== null
      || !isFiniteOptionalAmount(value.last_price) || !isFiniteOptionalAmount(value.min_price)
      || typeof value.edit_token !== "string" || !EDIT_TOKEN_PATTERN.test(value.edit_token)
      || !Object.hasOwn(value, "catalog_price") || value.catalog_price === null) return invalidResponse();
  const catalogPrice = decodeCatalogPrice(value.catalog_price, value, expected, expectedPrice);
  if (catalogPrice.sku_id !== value.sku_id) return invalidResponse();
  if (Object.hasOwn(value, "origin_selection")) decodeOriginSelection(value.origin_selection, value);
  return value as unknown as DealItemFull;
}

function canonicalJson(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(",")}]`;
  if (isRecord(value)) return `{${Object.keys(value).sort().map((key) => `${JSON.stringify(key)}:${canonicalJson(value[key])}`).join(",")}}`;
  return JSON.stringify(value) ?? "null";
}

async function originSelectionDigestMatches(selection: DealItemOriginSelection): Promise<boolean> {
  if (!globalThis.crypto?.subtle || typeof TextEncoder === "undefined") return false;
  try {
    const digest = await globalThis.crypto.subtle.digest(
      "SHA-256",
      new TextEncoder().encode(canonicalJson(selection.snapshot)),
    );
    const hex = [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
    return hex === selection.selection_digest;
  } catch {
    return false;
  }
}

async function validateOriginSelectionDigests(items: readonly DealItemFull[]): Promise<void> {
  for (const item of items) {
    if (item.origin_selection && !await originSelectionDigestMatches(item.origin_selection)) invalidResponse();
  }
}

/** Strictly validate list payloads for new callers; legacy wrappers keep their old behavior. */
export function decodeDealItemList(value: unknown): DealItemFull[] {
  if (!Array.isArray(value)) return invalidResponse();
  return value.map((row) => {
    if (!isRecord(row) || !hasLiveItemKeys(row) || !positiveInt32(row.id) || !positiveInt32(row.sku_id)
        || typeof row.code !== "string" || typeof row.title !== "string" || typeof row.unit !== "string"
        || typeof row.qty !== "number" || !Number.isFinite(row.qty)
        || !isFiniteOptionalAmount(row.unit_price) || !isFiniteOptionalAmount(row.last_price)
        || !isFiniteOptionalAmount(row.min_price)
        || (Object.hasOwn(row, "edit_token")
          && (typeof row.edit_token !== "string" || !EDIT_TOKEN_PATTERN.test(row.edit_token)))) {
      return invalidResponse();
    }
    if (Object.hasOwn(row, "catalog_price")) return decodeBoundDealItem(row);
    if (Object.hasOwn(row, "origin_selection")) decodeOriginSelection(row.origin_selection, row);
    return row as unknown as DealItemFull;
  });
}

async function fetchStrictDealItemList(endpoint: string, dealId: number): Promise<DealItemFull[]> {
  if (!positiveInt32(dealId)) return invalidInput();
  let response: Response;
  try {
    response = await fetch(endpoint, { cache: "no-store" });
  } catch {
    throw new DealItemCatalogApiError("unavailable");
  }
  if (!response.ok) throw statusError(response.status, "read");
  let payload: unknown;
  try {
    payload = await response.json() as unknown;
  } catch {
    throw new DealItemCatalogApiError("invalid_response", response.status);
  }
  try {
    const rows = decodeDealItemList(payload);
    await validateOriginSelectionDigests(rows);
    return rows;
  } catch {
    throw new DealItemCatalogApiError("invalid_response", response.status);
  }
}

export function fetchDealItemsStrict(dealId: number): Promise<DealItemFull[]> {
  return fetchStrictDealItemList(`/api/sales/deals/${dealId}/items`, dealId);
}

export function fetchLastOrderStrict(dealId: number): Promise<DealItemFull[]> {
  return fetchStrictDealItemList(`/api/sales/deals/${dealId}/repeat-last-order`, dealId);
}

function mutationAcknowledgement(item: DealItemFull): DealItemCatalogMutationAcknowledgement {
  const { edit_token: originalEditToken, ...originalFields } = item;
  if (!originalEditToken || !item.catalog_price) return invalidResponse();
  return {
    result_kind: "original_write_acknowledgement",
    original_result: {
      ...originalFields,
      original_edit_token: originalEditToken,
      catalog_price: item.catalog_price,
    },
  };
}

function decodeHistoricalItem(value: unknown): HistoricalDealItemOriginal {
  const fields = ["id", "sku_id", "code", "title", "unit", "qty", "unit_price", "last_price", "min_price"];
  const optionalFields = [
    ...(isRecord(value) && Object.hasOwn(value, "catalog_price") ? ["catalog_price"] : []),
    ...(isRecord(value) && Object.hasOwn(value, "origin_selection") ? ["origin_selection"] : []),
  ];
  if (!isRecord(value) || Object.hasOwn(value, "edit_token")
      || !hasExactKeys(value, [...fields, ...optionalFields])
      || !positiveInt32(value.id) || !positiveInt32(value.sku_id)
      || typeof value.code !== "string"
      || typeof value.title !== "string"
      || typeof value.unit !== "string"
      || typeof value.qty !== "number" || !Number.isFinite(value.qty)
      || !isFiniteOptionalAmount(value.unit_price)
      || !isFiniteOptionalAmount(value.last_price) || !isFiniteOptionalAmount(value.min_price)) {
    return invalidResponse();
  }
  if (Object.hasOwn(value, "catalog_price")) {
    if (!isRecord(value.catalog_price)) return invalidResponse();
    const price = decodeCatalogPrice(value.catalog_price, value);
    if (price.sku_id !== value.sku_id || value.unit_price !== null) return invalidResponse();
  }
  if (Object.hasOwn(value, "origin_selection")) decodeOriginSelection(value.origin_selection, value);
  return value as unknown as HistoricalDealItemOriginal;
}

function statusError(status: number, operation: "write" | "read" | "receipt", requestKey?: string) {
  if (status === 401) return new DealItemCatalogApiError("auth", status, requestKey);
  if (status === 403) return new DealItemCatalogApiError("forbidden", status, requestKey);
  if (status === 404) {
    return new DealItemCatalogApiError(operation === "receipt" ? "receipt_not_found" : "not_found", status, requestKey);
  }
  if (status === 409) return new DealItemCatalogApiError("conflict", status, requestKey);
  if (status === 422) return new DealItemCatalogApiError("validation", status, requestKey);
  if (status >= 500) {
    return new DealItemCatalogApiError(operation === "write" ? "unconfirmed" : "unavailable", status, requestKey);
  }
  return new DealItemCatalogApiError("request_rejected", status, requestKey);
}

async function responseJson(response: Response): Promise<unknown> {
  try {
    return await response.json() as unknown;
  } catch {
    return invalidResponse();
  }
}

async function sendCatalogWrite(
  endpoint: string,
  bodyJson: string,
  requestKey: string,
  expectedStatus: number,
  expected: ExpectedSelection,
  expectedItemId?: number,
  expectedQtyCents?: bigint,
): Promise<DealItemCatalogMutationAcknowledgement> {
  let response: Response;
  try {
    response = await fetch(endpoint, {
      method: "POST",
      cache: "no-store",
      headers: { "Content-Type": "application/json" },
      body: bodyJson,
    });
  } catch {
    throw new DealItemCatalogApiError("unconfirmed", undefined, requestKey);
  }
  if (!response.ok) throw statusError(response.status, "write", requestKey);
  if (response.status !== expectedStatus) throw new DealItemCatalogApiError("unconfirmed", response.status, requestKey);
  try {
    const item = decodeBoundDealItem(await responseJson(response), expected, expectedItemId);
    if (expectedQtyCents !== undefined && quantityCentsFromResponse(item.qty) !== expectedQtyCents) {
      return invalidResponse();
    }
    return mutationAcknowledgement(item);
  } catch {
    throw new DealItemCatalogApiError("unconfirmed", response.status, requestKey);
  }
}

export function addCatalogDealItem(command: FrozenCatalogAddCommand): Promise<DealItemCatalogMutationAcknowledgement> {
  const { expected, qtyCents } = validateFrozenAdd(command);
  return sendCatalogWrite(command.endpoint, command.bodyJson, command.requestKey, 201, expected, undefined, qtyCents);
}

export function reselectCatalogDealItem(
  command: FrozenCatalogReselectCommand,
): Promise<DealItemCatalogMutationAcknowledgement> {
  const expected = validateFrozenReselect(command);
  return sendCatalogWrite(command.endpoint, command.bodyJson, command.requestKey, 200, expected, command.itemId);
}

export async function getCatalogDealItemReceipt(
  dealId: number,
  requestKey: string,
  repeatScope?: CatalogDealItemContext,
): Promise<HistoricalDealItemReceipt> {
  if (!positiveInt32(dealId) || !validUuid(requestKey)) return invalidInput();
  const normalizedKey = requestKey.toLowerCase();
  if (repeatScope !== undefined) validateContext(repeatScope);
  const query = repeatScope ? `?${new URLSearchParams({ repeat_context_version: "1",
    expected_organization_id: String(repeatScope.organization_id), expected_installation_revision: String(repeatScope.installation_revision) })}` : "";
  let response: Response;
  try {
    response = await fetch(`/api/sales/deals/${dealId}/item-requests/${normalizedKey}${query}`, { cache: "no-store" });
  } catch {
    throw new DealItemCatalogApiError("unavailable", undefined, normalizedKey);
  }
  if (!response.ok) throw statusError(response.status, "receipt", normalizedKey);
  try {
    const value: unknown = await response.json();
    if (!isRecord(value)
        || !hasExactKeys(value, ["deal_id", "request_key", "status", "result_kind", "original_result",
          ...(repeatScope ? ["version", "request_hash"] : [])])
        || (repeatScope && (value.version !== 1 || typeof value.request_hash !== "string" || !DIGEST_PATTERN.test(value.request_hash)))
        || value.deal_id !== dealId || value.request_key !== normalizedKey
        || value.status !== "recorded" || value.result_kind !== "historical_original") return invalidResponse();
    const receipt = {
      deal_id: dealId,
      request_key: normalizedKey,
      status: "recorded",
      result_kind: "historical_original",
      original_result: decodeHistoricalItem(value.original_result),
      ...(repeatScope ? { version: 1 as const, request_hash: value.request_hash as string } : {}),
    } as const;
    if (receipt.original_result.origin_selection
        && !await originSelectionDigestMatches(receipt.original_result.origin_selection)) invalidResponse();
    return receipt;
  } catch (error) {
    const code = error instanceof DealItemCatalogApiError ? error.code : "invalid_response";
    throw new DealItemCatalogApiError(code, response.status, normalizedKey);
  }
}

export function freezeBoundCatalogQuantityCommand(
  item: DealItemFull,
  qty: string,
): FrozenCatalogQuantityCommand {
  if (!isRecord(item) || !positiveInt32(item.id) || !positiveInt32(item.sku_id)
      || !item.catalog_price || typeof item.edit_token !== "string" || !EDIT_TOKEN_PATTERN.test(item.edit_token)) {
    return invalidInput();
  }
  const canonicalQty = canonicalQuantity(qty).text;
  decodeBoundDealItem(item, {
    organization_id: item.catalog_price.organization_id,
    sku_id: item.sku_id,
    version_id: item.catalog_price.version_id,
    content_digest: item.catalog_price.content_digest,
    selected_on: item.catalog_price.selected_on,
    currency: item.catalog_price.currency,
  }, item.id);
  const bodyJson = JSON.stringify({ qty: canonicalQty, expected_edit_token: item.edit_token });
  return freezeCommand({
    kind: "quantity" as const,
    itemId: item.id,
    originalQty: item.qty,
    endpoint: `/api/sales/deal-items/${item.id}`,
    bodyJson,
    expectedCatalogPrice: Object.freeze({ ...item.catalog_price }),
  });
}

export async function updateBoundCatalogDealItemQuantity(
  command: FrozenCatalogQuantityCommand,
): Promise<DealItemCatalogMutationAcknowledgement> {
  if (!isRecord(command) || command.kind !== "quantity" || !positiveInt32(command.itemId)
      || command.endpoint !== `/api/sales/deal-items/${command.itemId}`
      || typeof command.originalQty !== "number" || !Number.isFinite(command.originalQty)) return invalidInput();
  const originalPrice = decodeCatalogPrice(command.expectedCatalogPrice, {
    sku_id: command.expectedCatalogPrice?.sku_id,
    qty: command.originalQty,
  });
  const body = parseFrozenJson(command.bodyJson);
  if (!hasExactKeys(body, ["qty", "expected_edit_token"])
      || typeof body.qty !== "string" || canonicalQuantity(body.qty).text !== body.qty
      || typeof body.expected_edit_token !== "string" || !EDIT_TOKEN_PATTERN.test(body.expected_edit_token)) {
    return invalidInput();
  }
  const requestedQty = canonicalQuantity(body.qty).cents;
  let response: Response;
  try {
    response = await fetch(command.endpoint, {
      method: "PATCH",
      cache: "no-store",
      headers: { "Content-Type": "application/json" },
      body: command.bodyJson,
    });
  } catch {
    throw new DealItemCatalogApiError("unconfirmed");
  }
  if (!response.ok) throw statusError(response.status, "write");
  if (response.status !== 200) throw new DealItemCatalogApiError("unconfirmed", response.status);
  try {
    const value = await responseJson(response);
    if (!isRecord(value) || quantityCentsFromResponse(value.qty) !== requestedQty) return invalidResponse();
    const item = decodeBoundDealItem(value, {
      organization_id: command.expectedCatalogPrice.organization_id,
      sku_id: command.expectedCatalogPrice.sku_id,
      version_id: command.expectedCatalogPrice.version_id,
      content_digest: command.expectedCatalogPrice.content_digest,
      selected_on: command.expectedCatalogPrice.selected_on,
      currency: command.expectedCatalogPrice.currency,
    }, command.itemId, originalPrice);
    return mutationAcknowledgement(item);
  } catch {
    throw new DealItemCatalogApiError("unconfirmed", response.status);
  }
}


export interface CatalogRepeatCandidate { rowKey?: string; repeatSourceItemId?: number; skuId: number; code: string; unit: string; repeatContext?: CatalogRepeatContext }

const ORIGIN_PENDING_PREFIX = "crm.catalog-origin-add-v1:";

export function originReceiptMatchesCommand(
  command: FrozenCatalogOriginAddCommand,
  receipt: HistoricalDealItemReceipt,
): boolean {
  try {
    const body = JSON.parse(command.bodyJson) as Record<string, unknown>;
    const original = receipt.original_result;
    const selection = original.origin_selection;
    if (!selection || selection.state !== "selected" || original.sku_id !== command.proof.sku_id
        || original.code !== command.proof.sku_code || quantityCents(String(original.qty)) !== quantityCents(command.proof.qty)
        || selection.snapshot.organization_id !== command.proof.organization_id
        || selection.snapshot.installation_revision !== command.proof.installation_revision
        || selection.snapshot.sku_id !== command.proof.sku_id || selection.snapshot.sku_code !== command.proof.sku_code
        || quantityCents(selection.snapshot.qty) !== quantityCents(command.proof.qty)) return false;
    const expectedGroup = (body.origin_selection as DealItemOriginSelectionInput).warehouses[0];
    const [savedGroup] = selection.snapshot.warehouses;
    if (selection.snapshot.warehouses.length !== 1 || !savedGroup
        || savedGroup.warehouse_id !== expectedGroup.warehouse_id || savedGroup.warehouse !== expectedGroup.warehouse
        || savedGroup.warehouse_title !== expectedGroup.warehouse_title
        || savedGroup.origin_choices_digest !== expectedGroup.origin_choices_digest
        || quantityCents(savedGroup.qty) !== quantityCents(expectedGroup.qty)
        || JSON.stringify(savedGroup.origin_slices) !== JSON.stringify(expectedGroup.origin_slices)) return false;
    const selectedPairs = new Set(expectedGroup.origin_slices.map(slice => `${slice.source_movement_id}:${slice.receipt_line_id}`));
    const expectedMetadata = command.proof.source.choices.filter(choice => selectedPairs.has(`${choice.source_movement_id}:${choice.receipt_line_id}`))
      .map(choice => ({ source_movement_id: choice.source_movement_id, receipt_line_id: choice.receipt_line_id,
        receipt_id: choice.receipt_id, receipt_number: choice.receipt_number, batch_ref: choice.batch_ref, qc_decided_at: choice.qc_decided_at }));
    if (JSON.stringify(savedGroup.metadata_rows) !== JSON.stringify(expectedMetadata)) return false;
    return !original.catalog_price && (Object.hasOwn(body, "unit_price")
      ? original.unit_price === body.unit_price
      : original.unit_price === null);
  } catch {
    return false;
  }
}

export const COMBINED_PENDING_PREFIX = "crm.catalog-combined-add-v2:";
export const CURRENCY_ATTEMPT_PREFIX = "crm.catalog-currency-cas-v1:";
const SETTLEMENT_PREFIX = "crm.catalog-settled-v1:";
export type PendingCommand = FrozenCatalogOriginAddCommand | FrozenCatalogCombinedAddCommand;
export interface StoredCatalogPending {
  key: string; raw: string; rowKey: string | null; command: PendingCommand; settled?: boolean; settlementOnly?: boolean;
  settlementEvidence?: { key: string; raw: string; receipt: HistoricalDealItemReceipt };
}
export interface StoredCurrencyAttempt { dealId: number; scope: CatalogRepeatScope; currency: string | null; expectedEditToken: string }

/** Validate persisted proofs without changing the original wire body or request key. */
function validateStoredCommand(value: unknown, deal: number): PendingCommand {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("Повреждён исходный запрос.");
  const command = value as PendingCommand;
  if (canonicalJson(Object.keys(command).sort()) !== canonicalJson(["bodyJson", "dealId", "endpoint", "kind", "proof", "requestKey"].sort())) throw new Error("Неизвестные поля исходного запроса.");
  if (command.dealId !== deal || ![`/api/sales/deals/${deal}/items`, `/api/sales/deals/${deal}/items/from-saved-call`].includes(command.endpoint)
    || typeof command.bodyJson !== "string" || typeof command.requestKey !== "string") throw new Error("Чужой или повреждённый исходный запрос.");
  const body = JSON.parse(command.bodyJson);
  let rebuilt: PendingCommand;
  if (command.kind === "origin_add") rebuilt = freezeCatalogOriginAddCommand(deal, body, command.proof.source);
  else if (command.kind === "combined_add") {
    const { origin_selection, repeat_context, saved_call_context, ...priceBody } = body;
    if (Object.hasOwn(body, "saved_call_context") && Object.hasOwn(body, "repeat_context")) throw new Error();
    rebuilt = Object.hasOwn(body, "saved_call_context")
      ? freezeSavedCallCombinedAddCommand(deal, command.proof.priceCapture, freezeCatalogAddCommand(deal, priceBody), command.proof.origin.source, origin_selection, saved_call_context)
      : freezeCombinedCatalogOriginAddCommand(deal, command.proof.priceCapture,
        freezeCatalogAddCommand(deal, priceBody), command.proof.origin.source, origin_selection, repeat_context);
  } else throw new Error("Неизвестный формат исходного запроса.");
  if (canonicalJson(JSON.parse(rebuilt.bodyJson)) !== canonicalJson(body) || canonicalJson(rebuilt.proof) !== canonicalJson(command.proof)
    || rebuilt.requestKey !== command.requestKey || rebuilt.endpoint !== command.endpoint) throw new Error("Сохранённое тело не совпадает с исходным выбором.");
  return command;
}


function pendingEntryFromStorage(key: string, raw: string, dealId: string): StoredCatalogPending {
  const stored = JSON.parse(raw);
  if (!stored || typeof stored !== "object" || Array.isArray(stored)) throw new Error();
  const wrapped = Object.hasOwn(stored, "command"), rowKey = wrapped ? stored.row_key : null;
  if (wrapped && (typeof rowKey !== "string" || !rowKey)) throw new Error();
  const command = validateStoredCommand(wrapped ? stored.command : stored, Number(dealId));
  const repeat = command.kind === "combined_add" ? repeatContextForCommand(command) : null;
  if (repeat) {
    const origin = (command as FrozenCatalogCombinedAddCommand).proof.origin;
    if (rowKey !== `repeat:${command.dealId}:${origin.organization_id}:${origin.installation_revision}:${repeat.source_item.id}`) throw new Error();
  }
  if (key.startsWith(COMBINED_PENDING_PREFIX)) {
    if (!wrapped || stored.schema !== 2 || command.kind !== "combined_add" || key !== COMBINED_PENDING_PREFIX + dealId + ":" + rowKey) throw new Error();
    if (canonicalJson(Object.keys(stored).sort()) !== canonicalJson(["command", "row_key", "schema"])) throw new Error();
  } else if (command.kind !== "origin_add" || key !== ORIGIN_PENDING_PREFIX + dealId + ":" + command.proof.sku_id) throw new Error();
  else if (wrapped && canonicalJson(Object.keys(stored).sort()) !== canonicalJson(["command", "row_key"])) throw new Error();
  return { key, raw, rowKey, command };
}

export function settlementFacts(item: HistoricalDealItemReceipt["original_result"] | DealItemFull) {
  return [item.id, item.sku_id, item.code, quantityText(quantityCents(String(item.qty))), item.unit_price ?? null,
    item.catalog_price ?? null, item.origin_selection ?? null];
}
export function catalogItemMatchesReceipt(item: DealItemFull, receipt: HistoricalDealItemReceipt): boolean {
  return canonicalJson(settlementFacts(item)) === canonicalJson(settlementFacts(receipt.original_result));
}
export function settlementKey(command: PendingCommand) {
  const origin = command.kind === "combined_add" ? command.proof.origin : command.proof;
  return `${SETTLEMENT_PREFIX}${command.dealId}:${origin.organization_id}:${origin.installation_revision}:${command.requestKey}`;
}

export function readCatalogRecords(dealId: string): { pending: StoredCatalogPending[]; settlements: StoredCatalogPending[] } {
  try {
    if (!/^[1-9]\d*$/.test(dealId) || !Number.isSafeInteger(Number(dealId))) throw new Error();
    const pending: StoredCatalogPending[] = [], settlements: StoredCatalogPending[] = [];
    const pendingPrefix = COMBINED_PENDING_PREFIX + dealId + ":", legacyPrefix = ORIGIN_PENDING_PREFIX + dealId + ":";
    const settledPrefix = SETTLEMENT_PREFIX + dealId + ":";
    for (let index = 0; index < sessionStorage.length; index += 1) {
      const key = sessionStorage.key(index);
      if (!key || (![pendingPrefix, legacyPrefix, settledPrefix].some(prefix => key.startsWith(prefix)))) continue;
      const raw = sessionStorage.getItem(key);
      if (raw === null) throw new Error();
      if (!key.startsWith(settledPrefix)) { pending.push(pendingEntryFromStorage(key, raw, dealId)); continue; }
      const saved = JSON.parse(raw);
      if (!saved || canonicalJson(Object.keys(saved).sort()) !== canonicalJson(["current_facts", "pending_key", "pending_raw", "receipt", "schema"])
        || saved.schema !== 1 || typeof saved.pending_key !== "string" || typeof saved.pending_raw !== "string") throw new Error();
      const entry = pendingEntryFromStorage(saved.pending_key, saved.pending_raw, dealId);
      if (key !== settlementKey(entry.command) || saved.receipt?.deal_id !== Number(dealId)
        || saved.receipt.request_key !== entry.command.requestKey || saved.receipt.status !== "recorded"
        || saved.receipt.result_kind !== "historical_original" || !Number.isSafeInteger(saved.receipt.original_result?.id)
        || saved.receipt.original_result.id <= 0
        || canonicalJson(saved.current_facts) !== canonicalJson(settlementFacts(saved.receipt.original_result))) throw new Error();
      settlements.push({ ...entry, settled: true, settlementOnly: true,
        settlementEvidence: { key, raw, receipt: saved.receipt } });
    }
    const seen = new Set<string>(), owners = new Set<string>();
    for (const entry of pending) {
      if (seen.has(entry.command.requestKey) || (entry.rowKey !== null && owners.has(entry.rowKey))) throw new Error();
      seen.add(entry.command.requestKey); if (entry.rowKey !== null) owners.add(entry.rowKey);
      const settled = settlements.find(record => record.command.requestKey === entry.command.requestKey);
      if (settled) { if (settled.key !== entry.key || settled.raw !== entry.raw) throw new Error(); entry.settled = true; }
    }
    return { pending: pending.sort((a, b) => Number(a.command.kind === "combined_add") - Number(b.command.kind === "combined_add")), settlements };
  } catch { throw new Error("Хранилище исходных запросов недоступно или повреждено. Новые записи заблокированы; нужна сверка."); }
}

export function readCatalogPending(dealId: string): StoredCatalogPending[] {
  return readCatalogRecords(dealId).pending;
}

/** Local evidence identifies candidates only; exclusion requires fresh server proof. No writes/replay. */
export async function catalogRepeatSettledRows(scope: CatalogRepeatScope, rows: readonly CatalogRepeatCandidate[], valid: () => boolean,
  readers = { reconcileCombinedCatalogOriginReceipt, getCatalogDealItemReceipt, fetchDealItemsStrict }): Promise<string[]> {
  const dealId = String(scope.dealId), records = readCatalogRecords(dealId);
  if (records.pending.length || readCurrencyAttempt(dealId))
    throw new Error("Есть сохранённый запрос. Сначала выполните сверку в подборе.");
  const checkCurrent = () => { if (!valid()) throw new Error("Контекст повтора заказа изменился."); };
  checkCurrent();
  const candidates: { rowKey: string; receipt: HistoricalDealItemReceipt }[] = [];
  for (const entry of records.settlements) {
    const lineage = entry.rowKey?.match(/^repeat:([1-9]\d*):([1-9]\d*):([1-9]\d*):([1-9]\d*)$/);
    const row = rows.find(candidate => candidate.rowKey === entry.rowKey
      || (lineage && Number(lineage[1]) === scope.dealId && Number(lineage[4]) === candidate.repeatSourceItemId));
    if (!row) continue;
    const proof = entry.command.kind === "combined_add" ? entry.command.proof.origin : entry.command.proof;
    if (entry.rowKey !== row.rowKey || proof.organization_id !== scope.organizationId || proof.installation_revision !== scope.installationRevision
      || proof.sku_id !== row.skuId || proof.sku_code !== row.code)
      throw new Error("Исходная запись найдена, но текущая позиция отличается. Повтор заблокирован.");
    if (candidates.some(candidate => candidate.rowKey === row.rowKey))
      throw new Error("Принадлежность исходной строки неоднозначна; требуется сверка.");
    const command = entry.command;
    const repeat = command.kind === "combined_add" ? repeatContextForCommand(command) : null;
    if (!repeat || !row.repeatContext || canonicalJson(repeat) !== canonicalJson(row.repeatContext))
      throw new Error("Сохранённая команда не подтверждает связь исходной строки. Требуется сверка.");
    const receipt = command.kind === "combined_add" ? await readers.reconcileCombinedCatalogOriginReceipt(command)
      : await readers.getCatalogDealItemReceipt(command.dealId, command.requestKey);
    checkCurrent();
    if ((command.kind === "origin_add" && !originReceiptMatchesCommand(command, receipt))
      || receipt.original_result.unit !== row.unit || canonicalJson(receipt) !== canonicalJson(entry.settlementEvidence?.receipt))
      throw new Error("История не совпала с исходной командой.");
    candidates.push({ rowKey: row.rowKey!, receipt });
  }
  if (candidates.length) {
    const currentItems = await readers.fetchDealItemsStrict(scope.dealId);
    checkCurrent();
    for (const { receipt } of candidates) {
      const original = receipt.original_result, matches = currentItems.filter(item => item.id === original.id);
      if (matches.length !== 1 || matches[0].unit !== original.unit
        || canonicalJson(settlementFacts(matches[0])) !== canonicalJson(settlementFacts(original)))
        throw new Error("Исходная запись найдена, но текущая позиция отличается. Повтор заблокирован.");
    }
  }
  // Do not accept a receipt if its local owner/evidence changed during either GET.
  if (readCurrencyAttempt(dealId) || canonicalJson(readCatalogRecords(dealId)) !== canonicalJson(records))
    throw new Error("Сохранённая команда изменилась; требуется сверка.");
  checkCurrent();
  return candidates.map(candidate => candidate.rowKey);
}


function decodeCurrencyAttempt(value: StoredCurrencyAttempt, dealId: string): StoredCurrencyAttempt {
  if (!value || value.dealId !== Number(dealId) || value.scope?.dealId !== value.dealId
    || canonicalJson(Object.keys(value).sort()) !== canonicalJson(["currency", "dealId", "expectedEditToken", "scope"])
    || canonicalJson(Object.keys(value.scope).sort()) !== canonicalJson(["dealId", "installationRevision", "organizationId"])
    || ![value.scope.organizationId, value.scope.installationRevision].every(id => Number.isInteger(id) && id > 0 && id <= 2_147_483_647)
    || !(value.currency === null || (typeof value.currency === "string" && /^[A-Z]{3}$/.test(value.currency) && value.currency.length === 3))
    || typeof value.expectedEditToken !== "string" || value.expectedEditToken.length !== 64 || !/^[a-f0-9]{64}$/.test(value.expectedEditToken)) throw new Error();
  return value;
}
export function readCurrencyAttempt(dealId: string): StoredCurrencyAttempt | null {
  try {
    const raw = sessionStorage.getItem(CURRENCY_ATTEMPT_PREFIX + dealId);
    if (raw === null) return null;
    const value = JSON.parse(raw);
    if (value?.schema === 2) {
      if (canonicalJson(Object.keys(value).sort()) !== canonicalJson(["attempt", "outcome", "schema"])) throw new Error();
      decodeCurrencyAttempt(value.attempt, dealId);
      const outcome = value.outcome;
      if (!outcome || typeof outcome !== "object") throw new Error();
      if (outcome.status === "not-sent") { if (canonicalJson(Object.keys(outcome)) !== canonicalJson(["status"])) throw new Error(); }
      else if (outcome.status === "rejected") {
        if (canonicalJson(Object.keys(outcome).sort()) !== canonicalJson(["httpStatus", "status"]) || ![401, 403, 404, 409, 422].includes(outcome.httpStatus)) throw new Error();
      } else if (outcome.status === "saved") {
        if (canonicalJson(Object.keys(outcome).sort()) !== canonicalJson(["editToken", "status"])
          || typeof outcome.editToken !== "string" || outcome.editToken.length !== 64 || !/^[a-f0-9]{64}$/.test(outcome.editToken)) throw new Error();
      } else throw new Error();
      // Only a witnessed terminal outcome is non-pending. A GET never creates this record.
      return null;
    }
    return decodeCurrencyAttempt(value, dealId);
  } catch { throw new Error("Свидетельство изменения валюты недоступно или повреждено. Запись заблокирована."); }
}

/** V2 is an additive protocol. Its values never enter the legacy pending reader. */
export interface CatalogV2Scope {
  readonly dealId: number;
  readonly organizationId: number;
  readonly installationRevision: number;
  readonly principal: string;
}
export type CatalogV2DealIdentity = Readonly<RepeatDealIdentity>;
export function catalogV2Exact(pattern: RegExp, value: unknown): value is string {
  return typeof value === "string" && pattern.exec(value)?.[0] === value;
}
export function copyCatalogV2Scope(value: unknown): CatalogV2Scope {
  if (!isRecord(value) || !hasExactKeys(value, ["dealId", "organizationId", "installationRevision", "principal"])
    || ![value.dealId, value.organizationId, value.installationRevision].every(positiveInt32)
    || !catalogV2Exact(/^app_user:[1-9][0-9]{0,9}$/, value.principal)
    || !positiveInt32(Number(value.principal.slice(9)))) return invalidInput();
  return Object.freeze({ dealId: value.dealId as number, organizationId: value.organizationId as number,
    installationRevision: value.installationRevision as number, principal: value.principal });
}
export function copyCatalogV2DealIdentity(value: unknown, dealId: number): CatalogV2DealIdentity {
  if (!positiveInt32(dealId)) return invalidInput();
  const identity = decodeRepeatIdentity(value);
  if (identity.id !== dealId) return invalidInput();
  return Object.freeze(identity);
}

export class CatalogV2WriteError extends DealItemCatalogApiError {
  constructor(readonly outcome: "not_sent" | "rejected" | "unknown", status?: number, requestKey?: string) {
    super(outcome === "unknown" ? "unconfirmed" : outcome === "rejected" ? "request_rejected" : "validation", status, requestKey);
  }
}
/** A malformed/error proxy response is never proof that the command was rejected. */
export function catalogV2DefiniteRejection(response: Response, value: unknown): boolean {
  if (response.redirected || ![401, 403, 404, 405, 409, 422].includes(response.status)) return false;
  return isRecord(value) && ((typeof value.detail === "string" && value.detail.length > 0)
    || (Array.isArray(value.detail) && value.detail.length > 0 && value.detail.every(row =>
      isRecord(row) && typeof row.msg === "string" && typeof row.type === "string" && Array.isArray(row.loc))));
}
/** Deadline includes body consumption. Only the caller's validated transport is invoked, once. */
export async function catalogV2ReadResponse(request: (signal: AbortSignal) => Promise<Response>): Promise<{ response: Response; payload: unknown }> {
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    const expired = new Promise<never>((_resolve, reject) => {
      timer = setTimeout(() => { controller.abort(); reject(new Error("Catalog v2 deadline expired")); }, 15_000);
    });
    const read = (async () => {
      const response = await request(controller.signal);
      let payload: unknown;
      try { payload = await response.json(); } catch { payload = undefined; }
      return { response, payload };
    })();
    return await Promise.race([read, expired]);
  } finally { clearTimeout(timer); controller.abort(); }
}

export interface CatalogV2AddInput extends Omit<CatalogDealItemAddInput, "catalog_context"> {
  catalog_context: CatalogDealItemContext & { version: 2; expected_principal: string };
  origin_selection?: DealItemOriginSelectionInput;
  repeat_context?: CatalogRepeatContext;
}
export interface FrozenCatalogV2AddCommand {
  readonly kind: "catalog_v2_add";
  readonly scope: CatalogV2Scope;
  readonly requestKey: string;
  readonly endpoint: string;
  readonly bodyJson: string;
  readonly proof: Readonly<{
    priceCapture: CatalogPriceAddCapture;
    origin: FrozenCatalogOriginAddCommand["proof"] | null;
  }>;
}

/** Pure capture: no UUID creation, HTTP, storage adoption or conversion of a v1 command. */
export function freezeCatalogV2AddCommand(
  dealId: number, value: CatalogV2AddInput, capture: CatalogPriceAddCapture, source?: CatalogOriginFacts,
): FrozenCatalogV2AddCommand {
  if (!isRecord(value) || !hasExactKeys(value, ["sku_id", "qty", "request_key", "catalog_context", "catalog_price_selection",
    ...(Object.hasOwn(value, "origin_selection") ? ["origin_selection"] : []),
    ...(Object.hasOwn(value, "repeat_context") ? ["repeat_context"] : [])])
    || !positiveInt32(value.sku_id) || !catalogV2Exact(DECIMAL_PATTERN, value.qty)
    || !catalogV2Exact(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/, value.request_key)
    || !isRecord(value.catalog_context) || !hasExactKeys(value.catalog_context,
      ["version", "organization_id", "installation_revision", "expected_principal"])
    || value.catalog_context.version !== 2) return invalidInput();
  const scope = copyCatalogV2Scope({ dealId, organizationId: value.catalog_context.organization_id,
    installationRevision: value.catalog_context.installation_revision, principal: value.catalog_context.expected_principal });
  validateSelection(value.catalog_price_selection);
  if (!catalogV2Exact(DIGEST_PATTERN, value.catalog_price_selection.content_digest)
    || !catalogV2Exact(DATE_PATTERN, value.catalog_price_selection.selected_on)
    || !catalogV2Exact(/^[A-Z]{3}$/, value.catalog_price_selection.currency)) return invalidInput();
  const context = { organization_id: scope.organizationId, installation_revision: scope.installationRevision };
  const qty = canonicalQuantity(value.qty).text;
  const price = copyCombinedPriceCapture(capture, expectedSelection(context, value.catalog_price_selection, value.sku_id), scope.installationRevision);
  if (!catalogV2Exact(MONEY_PATTERN, price.version.gross_unit) || !catalogV2Exact(MONEY_PATTERN, price.version.vat_rate)
    || !catalogV2Exact(DATE_PATTERN, price.version.effective_from)) return invalidInput();
  let origin: FrozenCatalogOriginAddCommand["proof"] | null = null;
  if (Object.hasOwn(value, "origin_selection")) {
    if (!source || !catalogV2Exact(DIGEST_PATTERN, source.digest)) return invalidInput();
    origin = freezeCombinedOriginCommand(dealId, { sku_id: value.sku_id, qty, request_key: value.request_key,
      catalog_context: context, origin_selection: value.origin_selection! }, source).proof;
  } else if (source !== undefined) return invalidInput();
  const repeat = Object.hasOwn(value, "repeat_context") ? copyCatalogRepeatContext(value.repeat_context, dealId, value.sku_id) : undefined;
  const body = { sku_id: value.sku_id, qty, request_key: value.request_key,
    catalog_context: { version: 2 as const, ...context, expected_principal: scope.principal },
    catalog_price_selection: price.selection,
    ...(origin ? { origin_selection: origin.origin_selection } : {}),
    ...(repeat ? { repeat_context: repeat } : {}) };
  return Object.freeze({ kind: "catalog_v2_add", scope, requestKey: value.request_key,
    endpoint: `/api/sales/deals/${dealId}/items/catalog-v2`, bodyJson: JSON.stringify(body),
    proof: Object.freeze({ priceCapture: price, origin }) });
}

export function copyFrozenCatalogV2AddCommand(value: unknown): FrozenCatalogV2AddCommand {
  if (!isRecord(value) || !hasExactKeys(value, ["kind", "scope", "requestKey", "endpoint", "bodyJson", "proof"])
    || value.kind !== "catalog_v2_add" || !isRecord(value.proof)
    || !hasExactKeys(value.proof, ["priceCapture", "origin"])) return invalidInput();
  const scope = copyCatalogV2Scope(value.scope);
  const body = parseFrozenJson(value.bodyJson);
  if (value.proof.origin !== null && !isRecord(value.proof.origin)) return invalidInput();
  const rebuilt = freezeCatalogV2AddCommand(scope.dealId, body as unknown as CatalogV2AddInput,
    value.proof.priceCapture as CatalogPriceAddCapture,
    value.proof.origin === null ? undefined : (value.proof.origin as unknown as FrozenCatalogOriginAddCommand["proof"]).source);
  if (value.endpoint !== rebuilt.endpoint || value.bodyJson !== rebuilt.bodyJson || value.requestKey !== rebuilt.requestKey
    || canonicalJson(scope) !== canonicalJson(rebuilt.scope) || canonicalJson(value.proof) !== canonicalJson(rebuilt.proof)) return invalidInput();
  return rebuilt;
}

/** Python request_fields: request UUID is the key, not part of the canonical digest. */
export async function catalogV2CommandRequestHash(value: FrozenCatalogV2AddCommand): Promise<string> {
  const command = copyFrozenCatalogV2AddCommand(value), body = parseFrozenJson(command.bodyJson);
  const fields = { operation: "catalog_selection_add_v2", deal_id: command.scope.dealId,
    sku_id: body.sku_id, qty: body.qty, catalog_context: body.catalog_context,
    catalog_price_selection: body.catalog_price_selection,
    ...(Object.hasOwn(body, "origin_selection") ? { origin_selection: body.origin_selection } : {}),
    ...(Object.hasOwn(body, "repeat_context") ? { repeat_context: body.repeat_context } : {}) };
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(canonicalJson(fields)));
  return [...new Uint8Array(digest)].map(byte => byte.toString(16).padStart(2, "0")).join("");
}

async function validateCatalogV2Original(
  item: HistoricalDealItemOriginal | DealItemFull, command: FrozenCatalogV2AddCommand,
): Promise<void> {
  const body = parseFrozenJson(command.bodyJson), price = command.proof.priceCapture;
  const expected = expectedSelection({ organization_id: command.scope.organizationId,
    installation_revision: command.scope.installationRevision }, price.selection, Number(body.sku_id));
  if (item.sku_id !== body.sku_id || item.unit_price !== null || !item.unit.trim()
    || quantityCentsFromResponse(item.qty) !== canonicalQuantity(body.qty).cents) invalidResponse();
  decodeCatalogPrice(item.catalog_price, item as unknown as Record<string, unknown>, expected,
    combinedExpectedPrice(price, canonicalQuantity(body.qty).cents));
  if (command.proof.origin) {
    if (item.code !== command.proof.origin.sku_code || !item.origin_selection || item.origin_selection.state !== "selected"
      || canonicalJson(item.origin_selection.snapshot) !== canonicalJson(expectedOriginSnapshot(command.proof.origin))
      || !await originSelectionDigestMatches(item.origin_selection)) invalidResponse();
  } else if (Object.hasOwn(item, "origin_selection")) invalidResponse();
}

/** One explicit v2 POST. The caller must preserve its immutable per-row pending command. */
export async function addCatalogV2DealItem(value: FrozenCatalogV2AddCommand, isCurrent: () => boolean = () => true): Promise<DealItemCatalogMutationAcknowledgement> {
  let command: FrozenCatalogV2AddCommand;
  try { if (!isCurrent()) throw new Error("stale"); command = copyFrozenCatalogV2AddCommand(value); await catalogV2CommandRequestHash(command); }
  catch { throw new CatalogV2WriteError("not_sent"); }
  if (!isCurrent()) throw new CatalogV2WriteError("not_sent");
  let response: Response, payload: unknown;
  try { ({ response, payload } = await catalogV2ReadResponse(signal => fetch(command.endpoint, { method: "POST", body: command.bodyJson, signal,
    headers: { "Content-Type": "application/json" }, cache: "no-store", mode: "same-origin", credentials: "same-origin", redirect: "error" }))); }
  catch { throw new CatalogV2WriteError("unknown", undefined, command.requestKey); }
  if (!response.ok) throw new CatalogV2WriteError(catalogV2DefiniteRejection(response, payload) ? "rejected" : "unknown", response.status, command.requestKey);
  try {
    if (response.redirected || response.status !== 201) invalidResponse();
    const item = decodeBoundDealItem(payload);
    if (!catalogV2Exact(EDIT_TOKEN_PATTERN, item.edit_token)) invalidResponse();
    await validateCatalogV2Original(item, command);
    return mutationAcknowledgement(item);
  } catch { throw new CatalogV2WriteError("unknown", response.status, command.requestKey); }
}

/** Historical exact-command evidence. This is not current-principal or live-item admission. */
export async function reconcileCatalogV2Receipt(value: FrozenCatalogV2AddCommand, isCurrent: () => boolean = () => true): Promise<HistoricalDealItemReceipt> {
  const command = copyFrozenCatalogV2AddCommand(value);
  const hash = await catalogV2CommandRequestHash(command);
  if (!isCurrent()) throw new CatalogV2WriteError("not_sent");
  const query = new URLSearchParams({ repeat_context_version: "1", expected_organization_id: String(command.scope.organizationId),
    expected_installation_revision: String(command.scope.installationRevision) });
  let response: Response, receipt: unknown;
  try { ({ response, payload: receipt } = await catalogV2ReadResponse(signal => fetch(`/api/sales/deals/${command.scope.dealId}/item-requests/${command.requestKey}?${query}`, {
    cache: "no-store", mode: "same-origin", credentials: "same-origin", redirect: "error", signal,
  }))); } catch { throw new DealItemCatalogApiError("unavailable", undefined, command.requestKey); }
  if (!response.ok) throw statusError(response.status, "receipt", command.requestKey);
  try {
    if (response.redirected || response.status !== 200 || !isRecord(receipt)
      || !hasExactKeys(receipt, ["version", "deal_id", "request_key", "request_hash", "status", "result_kind", "original_result"])
      || receipt.version !== 1 || receipt.deal_id !== command.scope.dealId || receipt.request_key !== command.requestKey
      || receipt.request_hash !== hash || receipt.status !== "recorded" || receipt.result_kind !== "historical_original") invalidResponse();
    const original = decodeHistoricalItem(receipt.original_result);
    await validateCatalogV2Original(original, command);
    return { version: 1, deal_id: command.scope.dealId, request_key: command.requestKey, request_hash: hash,
      status: "recorded", result_kind: "historical_original", original_result: original };
  } catch { throw new DealItemCatalogApiError("invalid_response", response.status, command.requestKey); }
}


/** Separate from v1 deal-only evidence. Never overwrite/delete an unbound record. */
export interface CatalogV2Pending {
  schema: 1; namespace: null; rowKey: string; rowSnapshot: string;
  identity: CatalogV2DealIdentity; command: FrozenCatalogV2AddCommand;
  phase: "dispatched" | "settled"; receipt?: HistoricalDealItemReceipt;
}
const CATALOG_V2_PENDING = "crm.catalog-v2-pending:";
function v2RecordKey(command: FrozenCatalogV2AddCommand) {
  const s = command.scope;
  return `${CATALOG_V2_PENDING}${s.organizationId}:${s.installationRevision}:${s.principal}:${s.dealId}:${command.requestKey}`;
}
export function readCatalogV2Pending(scope: CatalogV2Scope): CatalogV2Pending[] {
  copyCatalogV2Scope(scope);
  if (readCatalogRecords(String(scope.dealId)).pending.length) throw new Error("Принадлежность прежнего запроса подбору не подтверждена. Требуется отдельная сверка.");
  const records: CatalogV2Pending[] = [];
  for (let i = 0; i < sessionStorage.length; i += 1) {
    const key = sessionStorage.key(i);
    if (!key?.startsWith(CATALOG_V2_PENDING)) continue;
    const raw = sessionStorage.getItem(key); if (raw === null) throw new Error("Хранилище изменилось.");
    const record = JSON.parse(raw) as CatalogV2Pending;
    const command = copyFrozenCatalogV2AddCommand(record.command);
    if (v2RecordKey(command) !== key || record.schema !== 1 || record.namespace !== null
      || !record.rowKey || typeof record.rowSnapshot !== "string" || !["dispatched", "settled"].includes(record.phase))
      throw new Error("Исходный запрос повреждён; запись заблокирована.");
    copyCatalogV2DealIdentity(record.identity, command.scope.dealId);
    if (JSON.stringify(command.scope) === JSON.stringify(copyCatalogV2Scope(scope))) records.push(record);
  }
  return records;
}
export function saveCatalogV2Pending(record: CatalogV2Pending, previous?: CatalogV2Pending): void {
  const command = copyFrozenCatalogV2AddCommand(record.command), key = v2RecordKey(command);
  copyCatalogV2DealIdentity(record.identity, command.scope.dealId);
  const expected = previous ? JSON.stringify(previous) : null, raw = JSON.stringify(record);
  if (sessionStorage.getItem(key) !== expected) throw new Error("Исходный запрос изменился. Запись остановлена.");
  sessionStorage.setItem(key, raw);
  if (sessionStorage.getItem(key) !== raw) throw new Error("Не удалось подтвердить сохранение исходного запроса.");
}
export function clearCatalogV2Rejected(record: CatalogV2Pending): void {
  const key = v2RecordKey(record.command);
  if (sessionStorage.getItem(key) !== JSON.stringify(record)) throw new Error("Исходный запрос изменился.");
  sessionStorage.removeItem(key);
  if (sessionStorage.getItem(key) !== null) throw new Error("Исходный запрос не очищен.");
}
