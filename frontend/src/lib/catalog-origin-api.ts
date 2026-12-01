export interface OriginWarehouse {
  id: number;
  name: string;
  title: string;
}

export interface OriginSelectionContext {
  organizationId: number;
  installationRevision: number;
  skuId: number;
  skuCode: string;
  warehouse: OriginWarehouse;
}

export interface OriginChoice {
  source_movement_id: number;
  receipt_line_id: number;
  free: string;
  receipt_id: number;
  receipt_number: string;
  batch_ref: string | null;
  qc_decided_at: string | null;
  arrival_date?: string | null;
}

export interface CatalogOriginFacts extends OriginSelectionContext {
  policy: string;
  certified: boolean;
  digest: string;
  choices: readonly OriginChoice[];
}

export interface OriginSliceInput {
  source_movement_id: number;
  receipt_line_id: number;
  qty: string;
}

export interface OriginWarehouseInput {
  warehouse_id: number;
  warehouse: string;
  warehouse_title: string;
  qty: string;
  origin_choices_digest: string;
  origin_slices: OriginSliceInput[];
}

export interface DealItemOriginSelectionInput {
  warehouses: [OriginWarehouseInput];
}

export type CatalogOriginErrorCode = "auth" | "forbidden" | "stale" | "unavailable" | "invalid_response" | "invalid_input";

export class CatalogOriginError extends Error {
  constructor(readonly code: CatalogOriginErrorCode, readonly status?: number) {
    super({
      auth: "Сеанс завершён. Войдите снова.",
      forbidden: "Нет доступа к источникам выбранного склада.",
      stale: "Организация, SKU или склад изменились. Обновите подбор.",
      unavailable: "Не удалось проверить партии. Повторите чтение.",
      invalid_response: "Ответ с источниками партий требует сверки.",
      invalid_input: "Проверьте точное количество и выбранные партии.",
    }[code]);
    this.name = "CatalogOriginError";
  }
}

const MAX_INT32 = 2_147_483_647;
const MAX_QTY_CENTS = 99_999_999_999_999n;
const HASH_PATTERN = /^[0-9a-f]{64}$/;
const INT_PATTERN = /^(0|[1-9][0-9]{0,11})$/;
const DECIMAL_PATTERN = /^(0|[1-9][0-9]{0,11})(?:\.([0-9]{1,2}))?$/;
const CANONICAL_DECIMAL_PATTERN = /^(0|[1-9][0-9]{0,11})\.([0-9]{2})$/;

function record(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function exactKeys(value: Record<string, unknown>, keys: readonly string[]): boolean {
  const actual = Object.keys(value).sort();
  return actual.length === keys.length && actual.every((key, index) => key === [...keys].sort()[index]);
}

function positiveInt32(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0 && value <= MAX_INT32;
}

function observedDecimal(value: unknown): value is string {
  return typeof value === "string" && /^-?(0|[1-9][0-9]{0,11})(?:\.[0-9]{1,2})?$/.test(value);
}

function canonicalPositiveQuantity(value: unknown): { text: string; cents: bigint } {
  if (typeof value !== "string" || !DECIMAL_PATTERN.test(value)) throw new CatalogOriginError("invalid_input");
  const [whole, fraction = ""] = value.split(".");
  const cents = BigInt(whole) * 100n + BigInt(fraction.padEnd(2, "0"));
  if (cents <= 0n || cents > MAX_QTY_CENTS) throw new CatalogOriginError("invalid_input");
  return { text: `${BigInt(whole)}.${fraction.padEnd(2, "0")}`, cents };
}

function canonicalFree(value: unknown): bigint | null {
  if (typeof value !== "string" || !CANONICAL_DECIMAL_PATTERN.test(value)) return null;
  const [whole, fraction] = value.split(".");
  const cents = BigInt(whole) * 100n + BigInt(fraction);
  return cents <= MAX_QTY_CENTS ? cents : null;
}

function decodeOriginResponse(value: unknown, expected: OriginSelectionContext, metadataVersion: 1 | 2): CatalogOriginFacts {
  if (!record(value) || !exactKeys(value, [
    "organization", "warehouses", "selected_warehouse", "availability", "origin_choices", "origin_metadata",
  ])) throw new CatalogOriginError("invalid_response");
  const organization = value.organization;
  const warehouseList = value.warehouses;
  const selectedWarehouse = value.selected_warehouse;
  const availability = value.availability;
  const choices = value.origin_choices;
  const metadata = value.origin_metadata;
  if (!record(organization) || !positiveInt32(organization.id)
      || organization.id !== expected.organizationId
      || organization.revision !== expected.installationRevision
      || typeof organization.name !== "string" || !organization.name.trim()
      || !(organization.unp === null || typeof organization.unp === "string")
      || !record(warehouseList) || !exactKeys(warehouseList, ["items", "truncated"])
      || !Array.isArray(warehouseList.items) || warehouseList.items.length > 50
      || warehouseList.items.some((item) => !record(item) || !exactKeys(item, ["id", "name", "title", "is_active"])
        || !positiveInt32(item.id) || typeof item.name !== "string" || !item.name.trim()
        || typeof item.title !== "string" || !item.title.trim() || item.is_active !== true)
      || typeof warehouseList.truncated !== "boolean"
      || !record(selectedWarehouse) || !exactKeys(selectedWarehouse, ["id", "name", "title"])
      || !positiveInt32(selectedWarehouse.id) || selectedWarehouse.id !== expected.warehouse.id
      || selectedWarehouse.name !== expected.warehouse.name || selectedWarehouse.title !== expected.warehouse.title
      || !record(availability) || !exactKeys(availability, ["organization_id", "source", "rows", "basis_by_warehouse"])
      || availability.organization_id !== expected.organizationId || availability.source !== "wms_physical"
      || !Array.isArray(availability.rows) || availability.rows.length > 1 || !record(availability.basis_by_warehouse)
      || availability.rows.some((row) => {
        if (!record(row) || !(exactKeys(row, ["sku_id", "sku_code", "warehouse", "physical", "reserved", "free"])
          || exactKeys(row, ["sku_id", "sku_code", "warehouse", "physical", "reserved", "free", "prohibit_negative_stock"]))
          || row.sku_id !== expected.skuId || row.sku_code !== expected.skuCode || row.warehouse !== expected.warehouse.name
          || !(row.physical === null || observedDecimal(row.physical)) || !observedDecimal(row.reserved)
          || !(row.free === null || observedDecimal(row.free))) return true;
        return Object.hasOwn(row, "prohibit_negative_stock") && typeof row.prohibit_negative_stock !== "boolean";
      })
      || Object.keys(availability.basis_by_warehouse).some((name) => name !== expected.warehouse.name)
      || (availability.rows.length > 0 && !Object.hasOwn(availability.basis_by_warehouse, expected.warehouse.name))
      || (Object.hasOwn(availability.basis_by_warehouse, expected.warehouse.name)
        && (!record(availability.basis_by_warehouse[expected.warehouse.name])
          || !exactKeys(availability.basis_by_warehouse[expected.warehouse.name] as Record<string, unknown>, ["version", "cutoff"])
          || !((availability.basis_by_warehouse[expected.warehouse.name] as Record<string, unknown>).version === null
            || (typeof (availability.basis_by_warehouse[expected.warehouse.name] as Record<string, unknown>).version === "string"
              && Boolean((availability.basis_by_warehouse[expected.warehouse.name] as Record<string, unknown>).version)))
          || !((availability.basis_by_warehouse[expected.warehouse.name] as Record<string, unknown>).cutoff === null
            || (positiveInt32((availability.basis_by_warehouse[expected.warehouse.name] as Record<string, unknown>).cutoff)))))
      || !record(choices) || !exactKeys(choices, [
        "schema_version", "organization_id", "warehouse_id", "warehouse", "sku_id", "sku_code",
        "policy", "certified", "choices", "digest",
      ]) || choices.schema_version !== 1 || choices.organization_id !== expected.organizationId
      || choices.warehouse_id !== expected.warehouse.id || choices.warehouse !== expected.warehouse.name
      || choices.sku_id !== expected.skuId || choices.sku_code !== expected.skuCode
      || !((choices.policy === "receipt_bound_v1" && choices.certified === true)
        || (choices.policy === "legacy" && choices.certified === false))
      || typeof choices.certified !== "boolean" || !Array.isArray(choices.choices)
      || typeof choices.digest !== "string" || !HASH_PATTERN.test(choices.digest)
      || !record(metadata) || !exactKeys(metadata, ["schema_version", "origin_choices_digest", "rows"])
      || metadata.schema_version !== metadataVersion || metadata.origin_choices_digest !== choices.digest
      || !Array.isArray(metadata.rows)) throw new CatalogOriginError("invalid_response");

  const choiceRows: { source_movement_id: number; receipt_line_id: number; free: string }[] = [];
  const choicePairs = new Set<string>();
  const choiceMovementIds = new Set<number>();
  const choiceReceiptLineIds = new Set<number>();
  const metadataByPair = new Map<string, Omit<OriginChoice, "free">>();
  let priorSourceId = 0;
  for (const raw of choices.choices) {
    if (!record(raw) || !exactKeys(raw, ["source_movement_id", "receipt_line_id", "free"])
        || !positiveInt32(raw.source_movement_id) || raw.source_movement_id <= priorSourceId
        || !positiveInt32(raw.receipt_line_id) || typeof raw.free !== "string" || canonicalFree(raw.free) === null
        || choiceMovementIds.has(raw.source_movement_id) || choiceReceiptLineIds.has(raw.receipt_line_id)) {
      throw new CatalogOriginError("invalid_response");
    }
    priorSourceId = raw.source_movement_id;
    const pair = `${raw.source_movement_id}:${raw.receipt_line_id}`;
    if (choicePairs.has(pair)) throw new CatalogOriginError("invalid_response");
    choicePairs.add(pair);
    choiceMovementIds.add(raw.source_movement_id);
    choiceReceiptLineIds.add(raw.receipt_line_id);
    choiceRows.push({
      source_movement_id: raw.source_movement_id,
      receipt_line_id: raw.receipt_line_id,
      free: raw.free,
    });
  }

  let priorMetadataSource = 0;
  for (const raw of metadata.rows) {
    if (!record(raw) || !exactKeys(raw, [
      "source_movement_id", "receipt_line_id", "receipt_id", "receipt_number", "batch_ref", "qc_decided_at",
      ...(metadataVersion === 2 ? ["arrival_date"] : []),
    ]) || !positiveInt32(raw.source_movement_id) || raw.source_movement_id <= priorMetadataSource
      || !positiveInt32(raw.receipt_line_id) || !positiveInt32(raw.receipt_id)
      || typeof raw.receipt_number !== "string" || !raw.receipt_number.trim() || raw.receipt_number.length > 128
      || !(raw.batch_ref === null || (typeof raw.batch_ref === "string" && raw.batch_ref.length <= 64))
      || !(raw.qc_decided_at === null || (typeof raw.qc_decided_at === "string" && raw.qc_decided_at.length <= 64))
      || (metadataVersion === 2 && !(raw.arrival_date === null || validArrivalDate(raw.arrival_date)))) {
      throw new CatalogOriginError("invalid_response");
    }
    const row = raw as {
      source_movement_id: number;
      receipt_line_id: number;
      receipt_id: number;
      receipt_number: string;
      batch_ref: string | null;
      qc_decided_at: string | null;
      arrival_date?: string | null;
    };
    priorMetadataSource = row.source_movement_id;
    const pair = `${row.source_movement_id}:${row.receipt_line_id}`;
    if (metadataByPair.has(pair)) throw new CatalogOriginError("invalid_response");
    metadataByPair.set(pair, {
      source_movement_id: row.source_movement_id,
      receipt_line_id: row.receipt_line_id,
      receipt_id: row.receipt_id,
      receipt_number: row.receipt_number,
      batch_ref: row.batch_ref,
      qc_decided_at: row.qc_decided_at,
      ...(metadataVersion === 2 ? { arrival_date: row.arrival_date ?? null } : {}),
    });
  }

  const certified = choices.certified === true && choices.policy === "receipt_bound_v1";
  if (certified) {
    if (choicePairs.size !== metadataByPair.size || [...choicePairs].some((pair) => !metadataByPair.has(pair))) {
      throw new CatalogOriginError("invalid_response");
    }
  } else if (choiceRows.length !== 0 || metadataByPair.size !== 0) {
    throw new CatalogOriginError("invalid_response");
  }

  return Object.freeze({
    organizationId: expected.organizationId,
    installationRevision: expected.installationRevision,
    skuId: expected.skuId,
    skuCode: expected.skuCode,
    warehouse: Object.freeze({ ...expected.warehouse }),
    policy: choices.policy,
    certified,
    digest: choices.digest,
    choices: Object.freeze(choiceRows.map((choice) => {
      const metadataRow = metadataByPair.get(`${choice.source_movement_id}:${choice.receipt_line_id}`);
      if (!metadataRow) throw new CatalogOriginError("invalid_response");
      return Object.freeze({ ...choice, ...metadataRow });
    })),
  });
}

function validArrivalDate(value: unknown): value is string {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(value) || value.startsWith("0000-")) return false;
  const parsed = new Date(`${value}T00:00:00Z`);
  return Number.isFinite(parsed.getTime()) && parsed.toISOString().slice(0, 10) === value;
}

async function fetchOriginChoices(expected: OriginSelectionContext, metadataVersion: 1 | 2): Promise<CatalogOriginFacts> {
  if (!positiveInt32(expected.organizationId) || !positiveInt32(expected.installationRevision)
      || !positiveInt32(expected.skuId) || typeof expected.skuCode !== "string" || !expected.skuCode.trim()
      || !positiveInt32(expected.warehouse?.id) || typeof expected.warehouse.name !== "string" || !expected.warehouse.name.trim()
      || typeof expected.warehouse.title !== "string" || !expected.warehouse.title.trim()) {
    throw new CatalogOriginError("invalid_input");
  }
  const captured: OriginSelectionContext = Object.freeze({
    organizationId: expected.organizationId,
    installationRevision: expected.installationRevision,
    skuId: expected.skuId,
    skuCode: expected.skuCode,
    warehouse: Object.freeze({
      id: expected.warehouse.id,
      name: expected.warehouse.name,
      title: expected.warehouse.title,
    }),
  });
  let response: Response;
  try {
    response = await fetch("/api/sales/catalog-availability", {
      method: "POST",
      cache: "no-store",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        expected_organization_id: captured.organizationId,
        expected_organization_revision: captured.installationRevision,
        sku_ids: [captured.skuId],
        warehouse: captured.warehouse,
        include_origin_choices: true,
        include_origin_metadata: true,
        ...(metadataVersion === 2 ? { origin_metadata_version: 2 } : {}),
      }),
    });
  } catch {
    throw new CatalogOriginError("unavailable");
  }
  if (response.status === 401) throw new CatalogOriginError("auth", response.status);
  if (response.status === 403) throw new CatalogOriginError("forbidden", response.status);
  if (response.status === 409) throw new CatalogOriginError("stale", response.status);
  if (!response.ok) throw new CatalogOriginError(response.status >= 500 ? "unavailable" : "invalid_response", response.status);
  let value: unknown;
  try { value = await response.json() as unknown; }
  catch { throw new CatalogOriginError("invalid_response", response.status); }
  try { return decodeOriginResponse(value, captured, metadataVersion); }
  catch (error) {
    if (error instanceof CatalogOriginError) throw error;
    throw new CatalogOriginError("invalid_response", response.status);
  }
}

export function fetchCatalogOriginChoices(expected: OriginSelectionContext): Promise<CatalogOriginFacts> {
  return fetchOriginChoices(expected, 1);
}

export function fetchCatalogOriginChoicesV2(expected: OriginSelectionContext): Promise<CatalogOriginFacts> {
  return fetchOriginChoices(expected, 2);
}

export function quantityCents(value: string): bigint {
  return canonicalPositiveQuantity(value).cents;
}

export function quantityText(cents: bigint): string {
  if (cents <= 0n || cents > MAX_QTY_CENTS) throw new CatalogOriginError("invalid_input");
  return `${cents / 100n}.${(cents % 100n).toString().padStart(2, "0")}`;
}

export function soleCoveringOrigin(source: CatalogOriginFacts, requestedQty: string): Record<string, string> | null {
  if (!source.certified || source.policy !== "receipt_bound_v1") return null;
  const required = canonicalPositiveQuantity(requestedQty).cents;
  const positive = source.choices.filter((choice) => {
    const free = canonicalFree(choice.free);
    return free !== null && free > 0n;
  });
  if (positive.length !== 1) return null;
  const free = canonicalFree(positive[0].free);
  if (free === null || free < required) return null;
  return { [String(positive[0].source_movement_id)]: quantityText(required) };
}

export function buildOriginSelectionInput(
  source: CatalogOriginFacts,
  requestedQty: string,
  rawAllocations: Readonly<Record<string, string>>,
): DealItemOriginSelectionInput {
  if (!source.certified || source.policy !== "receipt_bound_v1" || !record(rawAllocations)
      || Object.keys(rawAllocations).length > 100) {
    throw new CatalogOriginError("invalid_input");
  }
  const knownMovementIds = new Set<number>();
  const knownReceiptLineIds = new Set<number>();
  for (const choice of source.choices) {
    if (!positiveInt32(choice.source_movement_id) || !positiveInt32(choice.receipt_line_id)
        || knownMovementIds.has(choice.source_movement_id) || knownReceiptLineIds.has(choice.receipt_line_id)
        || canonicalFree(choice.free) === null) throw new CatalogOriginError("invalid_input");
    knownMovementIds.add(choice.source_movement_id);
    knownReceiptLineIds.add(choice.receipt_line_id);
  }
  const requested = canonicalPositiveQuantity(requestedQty);
  const choices = new Map(source.choices.map((choice) => [String(choice.source_movement_id), choice]));
  const slices: OriginSliceInput[] = [];
  const sourceIds = new Set<number>();
  const receiptLineIds = new Set<number>();
  let total = 0n;
  for (const [sourceId, rawQty] of Object.entries(rawAllocations)) {
    if (!INT_PATTERN.test(sourceId)) throw new CatalogOriginError("invalid_input");
    const choice = choices.get(sourceId);
    const amount = canonicalPositiveQuantity(rawQty);
    const free = choice ? canonicalFree(choice.free) : null;
    if (!choice || free === null || amount.cents > free
        || sourceIds.has(choice.source_movement_id) || receiptLineIds.has(choice.receipt_line_id)) {
      throw new CatalogOriginError("invalid_input");
    }
    sourceIds.add(choice.source_movement_id);
    receiptLineIds.add(choice.receipt_line_id);
    total += amount.cents;
    if (total > requested.cents) throw new CatalogOriginError("invalid_input");
    slices.push({
      source_movement_id: choice.source_movement_id,
      receipt_line_id: choice.receipt_line_id,
      qty: amount.text,
    });
  }
  if (!slices.length || total !== requested.cents) throw new CatalogOriginError("invalid_input");
  slices.sort((left, right) => left.source_movement_id - right.source_movement_id);
  return {
    warehouses: [{
      warehouse_id: source.warehouse.id,
      warehouse: source.warehouse.name,
      warehouse_title: source.warehouse.title,
      qty: requested.text,
      origin_choices_digest: source.digest,
      origin_slices: slices,
    }],
  };
}
