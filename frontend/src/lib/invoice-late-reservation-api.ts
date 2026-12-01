import { exact, InvoiceError, type Allocation, type Availability, type InvoiceLine } from "./invoice-issuance-api";
import { quantityCents, quantityText, type OriginSliceInput } from "./catalog-origin-api";

export type ReservationOriginRequest = { line_no: number; warehouse: string };
export type ReservationOriginChoice = { source_movement_id: number; receipt_line_id: number; free: string };
export type ReservationOriginMetadata = {
  source_movement_id: number; receipt_line_id: number; receipt_id: number; receipt_number: string;
  batch_ref: string | null; qc_decided_at: string | null; arrival_date: string | null;
};
export type ReservationOriginPreview = {
  line_no: number; warehouse: string; sku_id: number; sku_code: string;
  origin_choices: {
    schema_version: 1; organization_id: number; warehouse_id: number; warehouse: string;
    sku_id: number; sku_code: string; policy: "legacy" | "receipt_bound_v1"; certified: boolean;
    choices: ReservationOriginChoice[]; digest: string;
  };
  origin_metadata: { schema_version: 2; origin_choices_digest: string; rows: ReservationOriginMetadata[] };
};
type ReservationLine = InvoiceLine & { sku_id?: number };
export type ReservationPreview = {
  organization_id: number; deal_id: number; document_id: number; document_version: number;
  content_sha256: string; lines: ReservationLine[]; availability: Availability;
  origin_previews?: ReservationOriginPreview[];
};
export type ReservationOriginDrafts = Record<string, Record<string, string>>;

const object = (v: unknown): v is Record<string, unknown> => !!v && typeof v === "object" && !Array.isArray(v);
const hash = (v: unknown) => typeof v === "string" && /^[a-f0-9]{64}$/.test(v);
const positive = (v: unknown): v is number => typeof v === "number" && Number.isSafeInteger(v) && v > 0 && v <= 2_147_483_647;
const canonicalNonnegative = (v: unknown): v is string => typeof v === "string" && /^(0|[1-9]\d{0,11})\.\d{2}$/.test(v);
const decimal = (v: unknown) => typeof v === "string" && /^-?\d{1,12}(?:\.\d{1,2})?$/.test(v);
const exactKeys = (value: Record<string, unknown>, keys: readonly string[]) => {
  const actual = Object.keys(value).sort(), expected = [...keys].sort();
  return actual.length === expected.length && actual.every((key, index) => key === expected[index]);
};
function validDate(v: unknown): v is string {
  if (typeof v !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(v) || v.startsWith("0000-")) return false;
  const parsed = new Date(`${v}T00:00:00Z`);
  return Number.isFinite(parsed.getTime()) && parsed.toISOString().slice(0, 10) === v;
}
const pairKey = (line: number, warehouse: string) => `${line}:${warehouse}`;
const sourceKey = (warehouse: string, sku: number, movement: number) => JSON.stringify([warehouse, sku, movement]);
export function isUnselectedOriginQuantity(value: string): boolean {
  if (!value.trim()) return true;
  try { return exact(value) === "0.00"; }
  catch { return false; }
}

function decodeOriginPreview(value: unknown, organizationId: number, expectedLine: ReservationLine,
  expectedRequest: ReservationOriginRequest): ReservationOriginPreview {
  if (!object(value) || !exactKeys(value, ["line_no", "warehouse", "sku_id", "sku_code", "origin_choices", "origin_metadata"])
      || value.line_no !== expectedRequest.line_no || value.warehouse !== expectedRequest.warehouse
      || value.sku_id !== expectedLine.sku_id || value.sku_code !== expectedLine.sku_code
      || !object(value.origin_choices) || !exactKeys(value.origin_choices, [
        "schema_version", "organization_id", "warehouse_id", "warehouse", "sku_id", "sku_code",
        "policy", "certified", "choices", "digest",
      ])) throw new InvoiceError("Источники поступлений не соответствуют строке исходного счёта.");
  const choices = value.origin_choices;
  const strict = choices.policy === "receipt_bound_v1";
  if (choices.schema_version !== 1 || choices.organization_id !== organizationId || !positive(choices.warehouse_id)
      || choices.warehouse !== expectedRequest.warehouse || choices.sku_id !== expectedLine.sku_id
      || choices.sku_code !== expectedLine.sku_code
      || !(strict && choices.certified === true || choices.policy === "legacy" && choices.certified === false)
      || !Array.isArray(choices.choices) || !hash(choices.digest)
      || !object(value.origin_metadata) || !exactKeys(value.origin_metadata, ["schema_version", "origin_choices_digest", "rows"])
      || value.origin_metadata.schema_version !== 2 || value.origin_metadata.origin_choices_digest !== choices.digest
      || !Array.isArray(value.origin_metadata.rows)) {
    throw new InvoiceError("Метаданные партий требуют сверки.");
  }
  const choicePairs = new Set<string>(), movements = new Set<number>(), receiptLines = new Set<number>();
  let priorMovement = 0;
  for (const raw of choices.choices) {
    if (!object(raw) || !exactKeys(raw, ["source_movement_id", "receipt_line_id", "free"])
        || !positive(raw.source_movement_id) || Number(raw.source_movement_id) <= priorMovement
        || !positive(raw.receipt_line_id) || !canonicalNonnegative(raw.free)
        || movements.has(Number(raw.source_movement_id)) || receiptLines.has(Number(raw.receipt_line_id))) {
      throw new InvoiceError("Список партий требует сверки.");
    }
    priorMovement = Number(raw.source_movement_id);
    movements.add(priorMovement); receiptLines.add(Number(raw.receipt_line_id));
    choicePairs.add(`${raw.source_movement_id}:${raw.receipt_line_id}`);
  }
  const metadataPairs = new Set<string>();
  let priorMetadataMovement = 0;
  for (const raw of value.origin_metadata.rows) {
    if (!object(raw) || !exactKeys(raw, ["source_movement_id", "receipt_line_id", "receipt_id", "receipt_number",
      "batch_ref", "qc_decided_at", "arrival_date"])
        || !positive(raw.source_movement_id) || Number(raw.source_movement_id) <= priorMetadataMovement
        || !positive(raw.receipt_line_id) || !positive(raw.receipt_id)
        || typeof raw.receipt_number !== "string" || !raw.receipt_number.trim() || raw.receipt_number.length > 128
        || !(raw.batch_ref === null || typeof raw.batch_ref === "string" && raw.batch_ref.length <= 64)
        || !(raw.qc_decided_at === null || typeof raw.qc_decided_at === "string" && raw.qc_decided_at.length <= 64)
        || !(raw.arrival_date === null || validDate(raw.arrival_date))) {
      throw new InvoiceError("Связь партии с документом поступления требует сверки.");
    }
    priorMetadataMovement = Number(raw.source_movement_id);
    const pair = `${raw.source_movement_id}:${raw.receipt_line_id}`;
    if (metadataPairs.has(pair)) throw new InvoiceError("Метаданные партии неоднозначны.");
    metadataPairs.add(pair);
  }
  if (strict ? choicePairs.size !== metadataPairs.size || [...choicePairs].some(pair => !metadataPairs.has(pair))
    : choicePairs.size !== 0 || metadataPairs.size !== 0) {
    throw new InvoiceError("Источники и документы поступлений не совпадают.");
  }
  return value as ReservationOriginPreview;
}

export async function previewReservation(dealId: string, documentId: number, organizationId: number, version: number,
  digest: string, originRequests: readonly ReservationOriginRequest[] = []): Promise<ReservationPreview> {
  const response = await fetch(`/api/sales/deals/${dealId}/documents/${documentId}/reservation-preview`, {
    method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ organization_id: organizationId, expected_document_version: version, expected_content_sha256: digest,
      ...(originRequests.length ? { origin_requests: originRequests } : {}) }),
  });
  if (!response.ok) throw new InvoiceError(`Просмотр резерва недоступен (${response.status}). Проверьте юрлицо и состояние счёта.`);
  const v: unknown = await response.json();
  const requested = new Set<string>();
  for (const request of originRequests) {
    if (!positive(request.line_no) || typeof request.warehouse !== "string" || !request.warehouse.trim()
        || requested.has(pairKey(request.line_no, request.warehouse))) throw new InvoiceError("Складские строки требуют сверки.");
    requested.add(pairKey(request.line_no, request.warehouse));
  }
  if (!object(v) || v.deal_id !== Number(dealId) || v.document_id !== documentId || v.organization_id !== organizationId
    || v.document_version !== version || v.content_sha256 !== digest || !hash(digest) || !Array.isArray(v.lines) || !v.lines.length
    || !v.lines.every((line, i) => object(line) && line.line_no === i + 1 && typeof line.name === "string" && typeof line.sku_code === "string" && typeof line.unit === "string" && decimal(line.qty) && Number(line.qty) > 0
      && (line.sku_id === undefined || positive(line.sku_id)))
    || !object(v.availability) || v.availability.organization_id !== organizationId || v.availability.source !== "wms_physical"
    || !Array.isArray(v.availability.rows) || !v.availability.rows.every(row => object(row) && typeof row.sku_code === "string"
      && typeof row.warehouse === "string" && row.warehouse.trim() && decimal(row.reserved)
      && (row.free === null || decimal(row.free)) && (row.physical === null || decimal(row.physical)))
    || (originRequests.length > 0 && (!Array.isArray(v.origin_previews) || v.origin_previews.length !== originRequests.length))
    || (originRequests.length === 0 && v.origin_previews !== undefined)) {
    throw new InvoiceError("Просмотр не соответствует исходному счёту или данным склада.");
  }
  if (originRequests.length) {
    const lines = v.lines as ReservationLine[];
    const lineByNumber = new Map(lines.map(line => [line.line_no, line]));
    const requestedByPair = new Map(originRequests.map(row => [pairKey(row.line_no, row.warehouse), row]));
    const facts = (v.origin_previews as unknown[]).map(raw => {
      if (!object(raw) || !positive(raw.line_no)) throw new InvoiceError("Метаданные источника требуют сверки.");
      const request = requestedByPair.get(pairKey(Number(raw.line_no), String(raw.warehouse)));
      const line = request && lineByNumber.get(request.line_no);
      if (!request || !line || !positive(line.sku_id)) throw new InvoiceError("В исходной строке нет неизменного SKU для выбора партии.");
      return decodeOriginPreview(raw, organizationId, line, request);
    });
    if (new Set(facts.map(fact => pairKey(fact.line_no, fact.warehouse))).size !== requested.size) {
      throw new InvoiceError("Не все источники выбранных складов проверены.");
    }
    return { ...v, origin_previews: facts } as ReservationPreview;
  }
  return v as ReservationPreview;
}

export function reservationOriginRequests(allocations: readonly Allocation[]): ReservationOriginRequest[] {
  const requests = new Map<string, ReservationOriginRequest>();
  for (const allocation of allocations) {
    if (allocation.warehouse.trim()) {
      const request = { line_no: allocation.line_no, warehouse: allocation.warehouse.trim() };
      requests.set(pairKey(request.line_no, request.warehouse), request);
    }
  }
  return [...requests.values()].sort((left, right) => left.line_no - right.line_no || left.warehouse.localeCompare(right.warehouse));
}

export function reservationOriginSignature(facts: readonly ReservationOriginPreview[]): string {
  return JSON.stringify([...facts].sort((left, right) =>
    left.line_no - right.line_no || left.warehouse.localeCompare(right.warehouse)));
}

function nonnegativeCents(value: string): bigint {
  if (!canonicalNonnegative(value)) throw new InvoiceError("Свободное количество партии требует сверки.");
  const [whole, fraction] = value.split(".");
  return BigInt(whole) * 100n + BigInt(fraction);
}

function factMap(facts: readonly ReservationOriginPreview[]) {
  return new Map(facts.map(fact => [pairKey(fact.line_no, fact.warehouse), fact]));
}

function metadataBySource(fact: ReservationOriginPreview) {
  return new Map(fact.origin_metadata.rows.map(row => [row.source_movement_id, row]));
}

export function suggestLateReservationOrigins(
  lines: readonly ReservationLine[], allocations: readonly Allocation[], facts: readonly ReservationOriginPreview[],
  existing: ReservationOriginDrafts = {}, manualTouched: ReadonlySet<string> = new Set(),
): ReservationOriginDrafts {
  const result: ReservationOriginDrafts = { ...existing };
  const lineByNumber = new Map(lines.map(line => [line.line_no, line]));
  const byFact = factMap(facts);
  const groups = new Map<string, Allocation[]>();
  for (const allocation of allocations) {
    const draftKey = pairKey(allocation.line_no, allocation.warehouse);
    if (manualTouched.has(draftKey)) {
      const manualDraft = { ...(existing[draftKey] ?? {}) };
      for (const [sourceId, qty] of Object.entries(manualDraft)) {
        if (isUnselectedOriginQuantity(qty)) delete manualDraft[sourceId];
      }
      result[draftKey] = manualDraft;
    } else result[draftKey] = {};
    const line = lineByNumber.get(allocation.line_no);
    const fact = byFact.get(pairKey(allocation.line_no, allocation.warehouse));
    if (!line || !fact || !positive(line.sku_id) || fact.origin_choices.policy !== "receipt_bound_v1") continue;
    const key = JSON.stringify([line.sku_id, allocation.warehouse]);
    groups.set(key, [...(groups.get(key) ?? []), allocation]);
  }
  for (const rows of groups.values()) {
    rows.sort((left, right) => left.line_no - right.line_no);
    const first = rows[0];
    const line = lineByNumber.get(first.line_no)!;
    const fact = byFact.get(pairKey(first.line_no, first.warehouse))!;
    if (rows.some(row => {
      const other = byFact.get(pairKey(row.line_no, row.warehouse));
      return !other || other.origin_choices.digest !== fact.origin_choices.digest
        || JSON.stringify(other.origin_choices.choices) !== JSON.stringify(fact.origin_choices.choices)
        || JSON.stringify(other.origin_metadata.rows) !== JSON.stringify(fact.origin_metadata.rows);
    })) continue;
    const metadata = metadataBySource(fact);
    const remaining = new Map(fact.origin_choices.choices.map(choice => [
      choice.source_movement_id, nonnegativeCents(choice.free),
    ]));
    if (!positive(line.sku_id)) continue;
    let manualIsComplete = true;
    for (const allocation of rows.filter(row => manualTouched.has(pairKey(row.line_no, row.warehouse)))) {
      const key = pairKey(allocation.line_no, allocation.warehouse);
      const byId = new Map(fact.origin_choices.choices.map(choice => [String(choice.source_movement_id), choice]));
      let required: bigint, total = 0n;
      try { required = quantityCents(exact(allocation.qty)); }
      catch { manualIsComplete = false; continue; }
      for (const [sourceId, rawQty] of Object.entries(result[key] ?? {})) {
        if (isUnselectedOriginQuantity(rawQty)) continue;
        const choice = byId.get(sourceId);
        if (!choice) { manualIsComplete = false; continue; }
        try {
          const amount = quantityCents(exact(rawQty));
          const available = remaining.get(choice.source_movement_id) ?? 0n;
          if (amount > available) { manualIsComplete = false; continue; }
          total += amount;
          remaining.set(choice.source_movement_id, available - amount);
        } catch { manualIsComplete = false; }
      }
      if (total !== required) {
        manualIsComplete = false;
      }
    }
    if (!manualIsComplete) continue;
    const autoRows = rows.filter(row => !manualTouched.has(pairKey(row.line_no, row.warehouse)));
    if (!autoRows.length) continue;
    const unknownPositiveOrigin = fact.origin_choices.choices.some(choice =>
      metadata.get(choice.source_movement_id)?.arrival_date === null && nonnegativeCents(choice.free) > 0n,
    );
    if (unknownPositiveOrigin) continue;
    const datedChoices = fact.origin_choices.choices.flatMap(choice => {
      const arrival = metadata.get(choice.source_movement_id)?.arrival_date;
      return arrival ? [{ choice, arrival }] : [];
    }).sort((left, right) => left.arrival.localeCompare(right.arrival)
      || left.choice.source_movement_id - right.choice.source_movement_id);
    for (const allocation of autoRows) {
      const key = pairKey(allocation.line_no, allocation.warehouse);
      let needed: bigint;
      try { needed = quantityCents(exact(allocation.qty)); }
      catch { continue; }
      const selected: Record<string, string> = {};
      for (const { choice } of datedChoices) {
        if (needed === 0n) break;
        const available = remaining.get(choice.source_movement_id) ?? 0n;
        if (available <= 0n) continue;
        const amount = available < needed ? available : needed;
        selected[String(choice.source_movement_id)] = quantityText(amount);
        remaining.set(choice.source_movement_id, available - amount);
        needed -= amount;
      }
      result[key] = selected;
    }
  }
  return result;
}

export function reservationOriginError(
  lines: readonly ReservationLine[], allocations: readonly Allocation[],
  facts: readonly ReservationOriginPreview[], drafts: ReservationOriginDrafts,
): string | null {
  const lineByNumber = new Map(lines.map(line => [line.line_no, line]));
  const byFact = factMap(facts);
  const aggregate = new Map<string, { amount: bigint; free: bigint }>();
  const factsByStock = new Map<string, string>();
  const policyByWarehouse = new Map<string, string>();
  for (const allocation of allocations) {
    const fact = byFact.get(pairKey(allocation.line_no, allocation.warehouse));
    const line = lineByNumber.get(allocation.line_no);
    if (!fact || !line || fact.sku_code !== line.sku_code || fact.sku_id !== line.sku_id) {
      return "Сначала проверьте партии по каждой строке и выбранному складу.";
    }
    const previousPolicy = policyByWarehouse.get(allocation.warehouse);
    if (previousPolicy !== undefined && previousPolicy !== fact.origin_choices.policy) {
      return "Политика партий для склада изменилась. Повторите проверку.";
    }
    policyByWarehouse.set(allocation.warehouse, fact.origin_choices.policy);
    if (fact.origin_choices.policy === "legacy") continue;
    const stockKey = JSON.stringify([fact.sku_id, allocation.warehouse]);
    const stockFacts = JSON.stringify([fact.origin_choices.digest, fact.origin_choices.choices, fact.origin_metadata.rows]);
    const previousFacts = factsByStock.get(stockKey);
    if (previousFacts !== undefined && previousFacts !== stockFacts) {
      return "Источники одного товара на складе различаются. Повторите проверку партий.";
    }
    factsByStock.set(stockKey, stockFacts);
    let required: bigint;
    try { required = quantityCents(exact(allocation.qty)); }
    catch { return "Введите точное количество строки."; }
    const choiceById = new Map(fact.origin_choices.choices.map(choice => [String(choice.source_movement_id), choice]));
    const selected = drafts[pairKey(allocation.line_no, allocation.warehouse)] ?? {};
    let total = 0n;
    for (const [sourceId, rawQty] of Object.entries(selected)) {
      if (isUnselectedOriginQuantity(rawQty)) continue;
      const choice = choiceById.get(sourceId);
      if (!choice) return "Партии изменились. Обновите источники и проверьте распределение заново.";
      let amount: bigint;
      try { amount = quantityCents(exact(rawQty)); }
      catch { return "Введите точное положительное количество по каждой партии."; }
      if (amount > nonnegativeCents(choice.free)) return "Распределение превышает свободное количество партии.";
      total += amount;
      const key = sourceKey(allocation.warehouse, fact.sku_id, choice.source_movement_id);
      const previous = aggregate.get(key) ?? { amount: 0n, free: nonnegativeCents(choice.free) };
      previous.amount += amount;
      aggregate.set(key, previous);
    }
    if (total !== required) return "Распределите по партиям всё количество этой строки и склада.";
  }
  for (const value of aggregate.values()) {
    if (value.amount > value.free) return "Несколько строк используют больше количества партии, чем доступно.";
  }
  return null;
}

export function reservationAllocationConfirmationError(
  preview: ReservationPreview, allocations: readonly Allocation[], facts: readonly ReservationOriginPreview[],
  drafts: ReservationOriginDrafts, target: Allocation,
): string | null {
  const line = preview.lines.find(row => row.line_no === target.line_no);
  if (!line) return "Неизвестная строка счёта.";
  if (allocations.filter(row => row.line_no === target.line_no && row.warehouse === target.warehouse).length !== 1) {
    return "Объедините повторное распределение одной строки на один склад.";
  }
  const warehouse = preview.availability.rows.find(row => row.sku_code === line.sku_code && row.warehouse === target.warehouse);
  if (!warehouse || warehouse.free === null || warehouse.physical === null) {
    return "Выберите склад с известной доступностью из серверного просмотра.";
  }
  try { quantityCents(exact(target.qty)); }
  catch { return "Количество распределения должно быть точным и больше нуля."; }

  let stockUse = 0n;
  for (const allocation of allocations) {
    const otherLine = preview.lines.find(row => row.line_no === allocation.line_no);
    if (!otherLine) return "Неизвестная строка счёта.";
    if (otherLine.sku_code !== line.sku_code || allocation.warehouse !== target.warehouse) continue;
    try { stockUse += quantityCents(exact(allocation.qty)); }
    catch { if (allocation === target) return "Количество распределения должно быть точным и больше нуля."; }
  }
  if (warehouse.prohibit_negative_stock === false) {
    try {
      if (exact(warehouse.reserved) !== "0.00") {
        return "Нельзя разрешить отрицательный остаток, пока товар зарезервирован другими документами.";
      }
    } catch { return "Проверьте точные количества распределения."; }
  } else {
    if (warehouse.free.startsWith("-")) return "Распределение превышает наблюдаемый свободный остаток.";
    try {
      const [whole, fraction] = exact(warehouse.free).split(".");
      if (stockUse > BigInt(whole) * 100n + BigInt(fraction)) return "Распределение превышает наблюдаемый свободный остаток.";
    } catch { return "Проверьте точные количества распределения."; }
  }

  const originProblem = reservationOriginError(preview.lines, [target], facts, drafts);
  if (originProblem) return originProblem;
  const targetFact = factMap(facts).get(pairKey(target.line_no, target.warehouse));
  if (!targetFact || targetFact.origin_choices.policy !== "receipt_bound_v1") return null;
  const group = allocations.filter(allocation => {
    const candidate = preview.lines.find(row => row.line_no === allocation.line_no);
    return candidate?.sku_id === line.sku_id && allocation.warehouse === target.warehouse;
  });
  const byFact = factMap(facts), byId = new Map(targetFact.origin_choices.choices.map(choice => [String(choice.source_movement_id), choice]));
  for (const allocation of group) {
    const other = byFact.get(pairKey(allocation.line_no, allocation.warehouse));
    if (!other || other.origin_choices.policy !== targetFact.origin_choices.policy
        || other.origin_choices.digest !== targetFact.origin_choices.digest
        || JSON.stringify(other.origin_choices.choices) !== JSON.stringify(targetFact.origin_choices.choices)
        || JSON.stringify(other.origin_metadata.rows) !== JSON.stringify(targetFact.origin_metadata.rows)) {
      return "Источники одного товара на складе различаются. Повторите проверку партий.";
    }
  }
  const sharedUse = new Map<number, bigint>();
  for (const allocation of group) {
    for (const [sourceId, rawQty] of Object.entries(drafts[pairKey(allocation.line_no, allocation.warehouse)] ?? {})) {
      if (isUnselectedOriginQuantity(rawQty)) continue;
      const choice = byId.get(sourceId);
      if (!choice) continue;
      try {
        const amount = quantityCents(exact(rawQty));
        sharedUse.set(choice.source_movement_id, (sharedUse.get(choice.source_movement_id) ?? 0n) + amount);
      } catch { /* An unfinished sibling stays unconfirmed; valid quantities still share capacity. */ }
    }
  }
  if (targetFact.origin_choices.choices.some(choice =>
    (sharedUse.get(choice.source_movement_id) ?? 0n) > nonnegativeCents(choice.free))) {
    return "Несколько строк используют больше количества партии, чем доступно.";
  }
  return null;
}

export function reservationWriteAllocations(
  lines: readonly ReservationLine[], allocations: readonly Allocation[],
  facts: readonly ReservationOriginPreview[], drafts: ReservationOriginDrafts,
): Allocation[] {
  const lineByNumber = new Map(lines.map(line => [line.line_no, line]));
  const byFact = factMap(facts);
  return allocations.map(allocation => {
    const fact = byFact.get(pairKey(allocation.line_no, allocation.warehouse));
    const line = lineByNumber.get(allocation.line_no);
    const base = { line_no: allocation.line_no, warehouse: allocation.warehouse, qty: exact(allocation.qty) };
    if (!fact || !line || fact.origin_choices.policy !== "receipt_bound_v1") return base;
    const byId = new Map(fact.origin_choices.choices.map(choice => [String(choice.source_movement_id), choice]));
    const origin_slices: OriginSliceInput[] = Object.entries(drafts[pairKey(allocation.line_no, allocation.warehouse)] ?? {})
      .filter(([, qty]) => !isUnselectedOriginQuantity(qty))
      .map(([sourceId, qty]) => {
        const choice = byId.get(sourceId);
        if (!choice) throw new InvoiceError("Партии изменились. Обновите источники и проверьте распределение заново.");
        return { source_movement_id: choice.source_movement_id, receipt_line_id: choice.receipt_line_id, qty: exact(qty) };
      })
      .sort((left, right) => left.source_movement_id - right.source_movement_id);
    return { ...base, origin_slices };
  });
}

export type ReservationCommand = {
  organization_id: number; expected_document_version: number; expected_content_sha256: string;
  request_key: string; allocations: Allocation[]; evidence: string; journal_complete: true;
};
export type PendingReservation = { dealId: string; documentId: number; command: ReservationCommand; body: string };
export type LateReservationHistoricalReceipt = {
  document_id: number; document_version: number; content_sha256: string;
  status_at_reservation: "issued" | "paid"; reservation_digest: string; created_at: string;
};
export type LateReservationCurrentDocument = {
  id: number; kind: "invoice"; version: number; content_sha256: string; reserve_mode: "on_order";
  status: "issued" | "posted" | "paid" | "cancelled"; reserve_status: "none" | "unreserved" | "reserved" | "consumed" | "released";
};
export type LateReservationReconcileResult = {
  version: 1; state: "found" | "not_observed"; request_key: string; request_hash: string;
  retry_allowed: false; reservation: LateReservationHistoricalReceipt | null;
  current_document: LateReservationCurrentDocument | null;
};
const key = (deal: string, doc: number) => `erp-late-reservation-v1:${deal}:${doc}`;
function journalMatches(p: PendingReservation): boolean {
  validate(p);
  return sessionStorage.getItem(key(p.dealId, p.documentId)) === JSON.stringify(p);
}
function validate(p: PendingReservation) {
  if (!/^[1-9]\d*$/.test(p.dealId) || !Number.isSafeInteger(Number(p.dealId)) || !Number.isSafeInteger(p.documentId) || p.documentId < 1
    || !object(p.command) || !hash(p.command.expected_content_sha256) || p.body !== JSON.stringify(p.command)) {
    throw new InvoiceError("Сохранённый запрос резерва повреждён. Требуется сверка счёта.");
  }
}
export function saveReservation(p: PendingReservation) {
  validate(p);
  const storageKey = key(p.dealId, p.documentId), expected = JSON.stringify(p);
  try {
    const current = sessionStorage.getItem(storageKey);
    if (current !== null && current !== expected) {
      throw new InvoiceError("Уже сохранён другой запрос резерва. Сначала сверьте его результат.");
    }
    if (current === null) sessionStorage.setItem(storageKey, expected);
    if (sessionStorage.getItem(storageKey) !== expected) throw new Error();
  }
  catch (e) {
    if (e instanceof InvoiceError) throw e;
    throw new InvoiceError("Не удалось сохранить запрос. Резерв не отправлен.");
  }
}
export function loadReservation(dealId: string, documentId: number): PendingReservation | null {
  const raw = sessionStorage.getItem(key(dealId, documentId));
  if (!raw) return null;
  try {
    const p = JSON.parse(raw) as PendingReservation;
    validate(p);
    if (p.dealId !== dealId || p.documentId !== documentId) throw new Error();
    return p;
  } catch { throw new InvoiceError("Сохранённый запрос резерва повреждён. Требуется сверка счёта."); }
}
/** Presence hint for rendering recovery after reload; it is not proof of an eligible new reservation. */
export function hasPendingReservationJournal(dealId: string, documentId: number): boolean {
  if (!/^[1-9]\d*$/.test(dealId) || !Number.isSafeInteger(Number(dealId))
      || !Number.isSafeInteger(documentId) || documentId < 1) return false;
  if (typeof window === "undefined") return false;
  try { return sessionStorage.getItem(key(dealId, documentId)) !== null; }
  catch { return true; }
}
export function discardUnsentReservation(p: PendingReservation): void {
  validate(p);
  const storageKey = key(p.dealId, p.documentId), expected = JSON.stringify(p);
  const current = sessionStorage.getItem(storageKey);
  if (current !== null && current !== expected) throw new InvoiceError("Сохранён другой запрос резерва. Сначала сверьте его результат.");
  if (current !== null) sessionStorage.removeItem(storageKey);
  if (sessionStorage.getItem(storageKey) !== null) throw new InvoiceError("Не удалось проверить локальный запрос. Повторите сверку.");
}
export async function submitReservation(p: PendingReservation): Promise<{ journalCleared: boolean }> {
  validate(p);
  // Persist before sending; every failure retains exactly the same command.
  saveReservation(p);
  try {
    const response = await fetch(`/api/sales/deals/${p.dealId}/documents/${p.documentId}/reservation`, {
      method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" }, body: p.body,
    });
    if (!response.ok) throw new Error(`Сервер вернул ${response.status}.`);
    const result: unknown = await response.json();
    if (!object(result) || !hash(result.reservation_digest) || typeof result.replayed !== "boolean" || !object(result.document)) throw new Error();
    const doc = result.document;
    if (doc.id !== p.documentId || doc.version !== p.command.expected_document_version
      || doc.content_sha256 !== p.command.expected_content_sha256 || doc.kind !== "invoice"
      || doc.reserve_mode !== "on_order" || doc.reserve_status !== "reserved") throw new Error();
    const readback = await fetch(`/api/sales/deals/${p.dealId}/documents`, { cache: "no-store" });
    if (!readback.ok) throw new Error();
    const rows: unknown = await readback.json();
    if (!Array.isArray(rows) || !rows.some(row => object(row) && row.id === p.documentId
      && row.version === doc.version && row.content_sha256 === doc.content_sha256 && row.kind === "invoice"
      && row.reserve_mode === "on_order" && row.reserve_status === "reserved")) throw new Error();
  } catch {
    throw new InvoiceError("Не удалось надёжно подтвердить резерв. Сверьте счёт и сохранённый запрос перед повтором.", undefined, true);
  }
  // The server response and readback are confirmed. A local cleanup failure
  // must not turn that confirmation into an unknown server outcome.
  try {
    const storageKey = key(p.dealId, p.documentId), expected = JSON.stringify(p);
    if (sessionStorage.getItem(storageKey) !== expected) return { journalCleared: false };
    sessionStorage.removeItem(storageKey);
    return { journalCleared: sessionStorage.getItem(storageKey) === null };
  } catch { return { journalCleared: false }; }
}

function decodeReservationReconcile(value: unknown, p: PendingReservation): LateReservationReconcileResult {
  if (!object(value) || !exactKeys(value, ["version", "state", "request_key", "request_hash", "retry_allowed", "reservation", "current_document"])
      || value.version !== 1 || value.request_key !== p.command.request_key || !hash(value.request_hash)
      || value.retry_allowed !== false) {
    throw new InvoiceError("Сверка не подтвердила исходный запрос. Журнал сохранён; повтор резерва заблокирован.");
  }
  if (value.state === "not_observed" && value.reservation === null && value.current_document === null) {
    return { version: 1, state: "not_observed", request_key: value.request_key as string,
      request_hash: value.request_hash as string, retry_allowed: false, reservation: null, current_document: null };
  }
  if (value.state !== "found" || !object(value.reservation) || !object(value.current_document)) {
    throw new InvoiceError("Ответ сверки неполный. Журнал сохранён; повтор резерва заблокирован.");
  }
  const receipt = value.reservation, current = value.current_document;
  if (!exactKeys(receipt, ["document_id", "document_version", "content_sha256", "status_at_reservation", "reservation_digest", "created_at"])
      || receipt.document_id !== p.documentId || receipt.document_version !== p.command.expected_document_version
      || receipt.content_sha256 !== p.command.expected_content_sha256
      || receipt.status_at_reservation !== "issued" && receipt.status_at_reservation !== "paid"
      || !hash(receipt.reservation_digest) || typeof receipt.created_at !== "string"
      || !/(?:Z|[+-]\d{2}:\d{2})$/.test(receipt.created_at) || !Number.isFinite(Date.parse(receipt.created_at))
      || !positive(current.id) || current.id !== p.documentId || current.kind !== "invoice"
      || !positive(current.version) || current.version !== p.command.expected_document_version
      || !hash(current.content_sha256) || current.content_sha256 !== p.command.expected_content_sha256
      || current.reserve_mode !== "on_order"
      || typeof current.status !== "string" || !["issued", "posted", "paid", "cancelled"].includes(current.status)
      || typeof current.reserve_status !== "string"
      || !["none", "unreserved", "reserved", "consumed", "released"].includes(current.reserve_status)) {
    throw new InvoiceError("Исторический результат или текущее состояние счёта требуют проверки. Журнал сохранён; повтор резерва заблокирован.");
  }
  return { version: 1, state: "found", request_key: value.request_key as string,
    request_hash: value.request_hash as string, retry_allowed: false,
    reservation: { document_id: receipt.document_id as number, document_version: receipt.document_version as number,
      content_sha256: receipt.content_sha256 as string, status_at_reservation: receipt.status_at_reservation as "issued" | "paid",
      reservation_digest: receipt.reservation_digest as string, created_at: receipt.created_at as string },
    current_document: { id: current.id as number, kind: "invoice", version: current.version as number,
      content_sha256: current.content_sha256 as string, reserve_mode: "on_order",
      status: current.status as LateReservationCurrentDocument["status"],
      reserve_status: current.reserve_status as LateReservationCurrentDocument["reserve_status"] } };
}

/** Read-only recovery for an uncertain exact command. It never creates or clears a reservation journal. */
export async function reconcileReservation(p: PendingReservation): Promise<LateReservationReconcileResult> {
  validate(p);
  if (typeof p.command.request_key !== "string" || p.command.request_key.length < 8 || p.command.request_key.length > 64
      || !positive(p.documentId) || !positive(p.command.organization_id)
      || !positive(p.command.expected_document_version)) {
    throw new InvoiceError("Исходный запрос повреждён. Сверка остановлена; повтор резерва заблокирован.");
  }
  try {
    if (!journalMatches(p)) throw new Error("Reservation journal changed");
    const response = await fetch(`/api/sales/deals/${p.dealId}/documents/${p.documentId}/reservation/reconcile`, {
      method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" }, body: p.body,
    });
    if (!response.ok) throw new Error("Reconcile request was not verified");
    const decoded = decodeReservationReconcile(await response.json(), p);
    if (!journalMatches(p)) throw new Error("Reservation journal changed");
    return decoded;
  } catch (error) {
    if (error instanceof InvoiceError) throw error;
    throw new InvoiceError("Не удалось безопасно сверить исходный запрос. Журнал сохранён; повтор резерва заблокирован.");
  }
}
