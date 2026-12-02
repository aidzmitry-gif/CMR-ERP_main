import { businessDate as today } from "./business-date";
import { fetchRegisterDocument } from "./document-register-api";

export type Scope = { organization_id: number; deal_id: number; document_id: number };
export type Identity = { organization_id: number; document_id: number; document_version: number; content_sha256: string };
export type ExecutionMode = "document" | "wms";
export type ExecutionContext = { version: 2; expected_principal: string; installation_revision: number; installation_request_id: string; organization_unp: string };
export type StockIssueReason = "unknown_stock" | "reserved_by_other_documents" | "insufficient_stock";
export type StockIssue = { code: "stock_shortage"; reason: StockIssueReason; message: string; sku_code: string; warehouse: string; requested: string; physical: string | null; reserved: string; reserved_other: string; available: string | null; shortage: string | null };
export type OriginSlice = { source_movement_id: number; receipt_line_id: number; qty: string };
export type ReservedOriginSlice = OriginSlice & { arrival_date: string | null };
export type OriginPolicy = { version: 1; warehouses: { warehouse_id: number; name: string; mode: "legacy" | "receipt_bound_v1" }[] };
export type Line = { execution_mode?: ExecutionMode; origin_mode?: "legacy" | "receipt_bound_v1"; reserved_origin_slices?: ReservedOriginSlice[]; prohibit_negative_stock?: boolean; stock_issue?: StockIssue | null; line_no: number; sku_code: string; warehouse: string; original_qty: string; remaining_qty: string; physical: string | null; reserved: string | null; free: string | null; blocking_reason: null | "fully_shipped" | "remainder_released" | "physical_stock_unknown" | "physical_reserves_exceed_stock" | "stock_shortage" };
export type Preview = { identity: Identity; execution_context: ExecutionContext; origin_policy?: OriginPolicy; lines: Line[]; reservation_digest: string; remaining_digest: string; physical_digest: string };
export type ShipmentLine = { line_no: number; warehouse: string; qty: string; origin_slices?: OriginSlice[] };
export type Body = { source_key: string; expected_version: number; expected_content_sha256: string; expected_reservation_digest: string; expected_remaining_digest: string; expected_physical_digest: string; execution_context?: ExecutionContext; operation_date: string; evidence: string; lines: ShipmentLine[] };
export type Pending = { execution_mode?: ExecutionMode; scope: Scope; body: Body; skus: { line_no: number; warehouse: string; sku_code: string }[]; origin_policy?: OriginPolicy };
export type Receipt = { act_id: number; source_key: string; digest: string; request_hash: string; snapshot: { organization_id: number; document_id: number; document_version: number; content_sha256: string; source_key: string; request_hash: string; reservation_digest: string; kind: string; operation_date: string; evidence: string; actor: string; execution_mode?: ExecutionMode; origin_policy?: OriginPolicy; command?: unknown; command_digest?: string; lines: { line_no: number; warehouse: string; sku_code: string; qty: string; movement_id: number; before_id: number; after_id: number; source: string; warehouse_id?: number; origin_slices?: OriginSlice[] }[] } };
export type Reconciliation = { state: "found"; command_digest: string; receipt: Receipt } | { state: "not_observed"; command_digest: string; identity: Identity };
const obj = (x: unknown): x is Record<string, unknown> => !!x && typeof x === "object" && !Array.isArray(x);
const exactKeys = (x: unknown, keys: readonly string[]): x is Record<string, unknown> => obj(x)
  && Object.keys(x).length === keys.length && keys.every(key => Object.hasOwn(x, key));
const id = (x: unknown): x is number => typeof x === "number" && Number.isSafeInteger(x) && x > 0;
const hash = (x: unknown): x is string => typeof x === "string" && /^[a-f0-9]{64}$/.test(x);
const uuid = (x: unknown): x is string => typeof x === "string" && /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(x);
const amount = (x: unknown): x is string => typeof x === "string" && /^-?\d{1,12}\.\d{2}$/.test(x);
export const lineKey = (x: { line_no: number; warehouse: string }) => JSON.stringify([x.line_no, x.warehouse]);
export function units(x: string): bigint {
  if (!/^\d{1,12}(?:\.\d{1,2})?$/.test(x)) throw new Error("Укажите количество с точностью до сотых.");
  const [whole, fraction = ""] = x.split(".");
  return BigInt(whole) * BigInt(100) + BigInt(fraction.padEnd(2, "0"));
}
export function selectableLimit(lines: readonly Line[], target: Line): bigint | null {
  if (target.blocking_reason && target.blocking_reason !== "stock_shortage") return null;
  const remaining = units(target.remaining_qty);
  if (remaining <= 0n) return null;
  const shortageGroup = lines.filter(line => line.sku_code === target.sku_code
    && line.warehouse === target.warehouse && line.blocking_reason === "stock_shortage");
  if (!shortageGroup.length) return target.blocking_reason === null ? remaining : null;
  let available: bigint | null = null;
  for (const line of shortageGroup) {
    const value = line.stock_issue?.available;
    if (value === undefined || value === null || value.startsWith("-")) return null;
    const amount = units(value);
    if (amount <= 0n) return null;
    if (available === null || amount < available) available = amount;
  }
  return available;
}
export function quantity(x: string): string {
  const n = units(x);
  if (n <= BigInt(0) || n >= BigInt("100000000000000")) throw new Error("Количество должно быть положительным.");
  return `${n / BigInt(100)}.${String(n % BigInt(100)).padStart(2, "0")}`;
}
export { today };
export const returnOriginDateError = "Дата выдачи раньше зачисления возвратной партии. Укажите дату зачисления или более позднюю дату.";
export class ShipmentError extends Error {
  constructor(message: string, readonly status?: number, readonly code?: string, readonly stockIssue?: StockIssue) { super(message); }
}
function invalid(): never { throw new ShipmentError("Ответ не соответствует выбранному счёту или операции. Результат требует проверки."); }
function parseOriginSlices(value: unknown, expected: string, withArrivalDate: boolean, allowEmpty = false): (OriginSlice & { arrival_date?: string | null })[] {
  if (!Array.isArray(value) || (!allowEmpty && value.length === 0)) invalid();
  const rows: (OriginSlice & { arrival_date?: string | null })[] = [];
  let total = 0n, previousId = 0;
  const receiptLines = new Set<number>();
  for (const row of value) {
    const keys = withArrivalDate
      ? ["source_movement_id", "receipt_line_id", "qty", "arrival_date"]
      : ["source_movement_id", "receipt_line_id", "qty"];
    if (!exactKeys(row, keys) || !id(row.source_movement_id) || row.source_movement_id > 2_147_483_647
      || !id(row.receipt_line_id) || row.receipt_line_id > 2_147_483_647
      || row.source_movement_id <= previousId || receiptLines.has(row.receipt_line_id)
      || !amount(row.qty) || quantity(row.qty) !== row.qty || units(row.qty) <= 0n
      || (withArrivalDate && row.arrival_date !== null && !validDate(row.arrival_date))) invalid();
    previousId = row.source_movement_id;
    receiptLines.add(row.receipt_line_id);
    total += units(row.qty);
    rows.push(row as OriginSlice & { arrival_date?: string | null });
  }
  if (total !== units(expected) || (rows.length === 0 && (!allowEmpty || units(expected) !== 0n))) invalid();
  return rows;
}
function shipmentOrigins(line: Line, qty: string): OriginSlice[] | undefined {
  if (line.origin_mode !== "receipt_bound_v1") return undefined;
  const slices = parseOriginSlices(line.reserved_origin_slices, line.remaining_qty, true,
    units(line.remaining_qty) === 0n);
  const target = units(qty), reserved = units(line.remaining_qty);
  if (target <= 0n || target > reserved || !slices.length) invalid();
  const stripDate = (rows: readonly (OriginSlice & { arrival_date?: string | null })[]) =>
    rows.map(({ source_movement_id, receipt_line_id, qty: amount }) => ({ source_movement_id, receipt_line_id, qty: amount }));
  if (target === reserved) return stripDate(slices);
  if (slices.length === 1) {
    return [{ source_movement_id: slices[0].source_movement_id, receipt_line_id: slices[0].receipt_line_id, qty }];
  }
  if (slices.some(row => row.arrival_date === null || row.arrival_date === undefined)) {
    throw new ShipmentError("В резерве есть партии без даты поступления. Уточните их до частичной отгрузки.", 409, "physical_line_origin_arrival_date_ambiguous");
  }
  let left = target;
  const selected: OriginSlice[] = [];
  const fifo = [...slices].sort((a, b) => {
    const aDate = a.arrival_date as string, bDate = b.arrival_date as string;
    return aDate < bDate ? -1 : aDate > bDate ? 1 : a.source_movement_id - b.source_movement_id;
  });
  for (const row of fifo) {
    const take = units(row.qty) < left ? units(row.qty) : left;
    if (take > 0n) selected.push({ source_movement_id: row.source_movement_id, receipt_line_id: row.receipt_line_id,
      qty: `${take / 100n}.${String(take % 100n).padStart(2, "0")}` });
    left -= take;
    if (left === 0n) break;
  }
  if (left !== 0n) invalid();
  return selected.sort((a, b) => a.source_movement_id - b.source_movement_id);
}
function storageHold(): never {
  throw new ShipmentError("Сохранённый запрос недоступен или повреждён. Новая отгрузка заблокирована до восстановления операции.", undefined, "pending_storage");
}
const stockIssueReasons: Record<StockIssueReason, string> = {
  unknown_stock: "физический остаток неизвестен",
  reserved_by_other_documents: "остаток зарезервирован другими документами",
  insufficient_stock: "недостаточно физического остатка",
};
export function isStockIssue(value: unknown): value is StockIssue {
  return obj(value) && value.code === "stock_shortage"
    && ["unknown_stock", "reserved_by_other_documents", "insufficient_stock"].includes(value.reason as string)
    && typeof value.message === "string" && !!value.message.trim()
    && typeof value.sku_code === "string" && !!value.sku_code.trim()
    && typeof value.warehouse === "string" && !!value.warehouse.trim()
    && amount(value.requested) && amount(value.reserved) && amount(value.reserved_other)
    && [value.physical, value.available, value.shortage].every(x => x === null || amount(x));
}
export function formatStockIssue(issue: StockIssue): string {
  const reason = stockIssueReasons[issue.reason];
  const available = issue.available ?? "не определён";
  const shortage = issue.shortage ?? "не определён";
  return `${issue.message} Товар ${issue.sku_code}, склад ${issue.warehouse}; запрошено ${issue.requested}; доступно ${available}; дефицит ${shortage}; причина: ${reason}.`;
}
function base(s: Scope, mode: ExecutionMode = "wms") {
  if (![s.organization_id, s.document_id, s.deal_id].every(id)) invalid();
  return `/api/${mode === "document" ? "accounting" : "wms"}/organizations/${s.organization_id}/invoices/${s.document_id}/${mode === "document" ? "document-shipments" : "physical-shipments"}`;
}
async function json(url: string, body?: unknown) {
  let r: Response;
  try { r = await fetch(url, { cache: "no-store", ...(body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }) }); }
  catch { throw new ShipmentError("Связь прервана. Результат операции пока неизвестен."); }
  let data: unknown;
  try { data = await r.json(); } catch { throw new ShipmentError("Не удалось прочитать ответ. Результат операции требует проверки."); }
  if (!r.ok) {
    const messages: Record<number, string> = { 401: "Войдите в систему.", 403: "Недостаточно прав для этого юрлица или действия.", 404: "Акт пока не найден. Запрос ещё мог выполняться.", 409: "Основания или состояние операции изменились.", 422: "Проверьте дату, строки и количества." };
    const detail = obj(data) ? data.detail : undefined;
    const issue = isStockIssue(detail) ? detail : undefined;
    const code = typeof detail === "string" ? detail
      : obj(detail) && typeof detail.code === "string" ? detail.code : undefined;
    if (r.status === 422 && body !== undefined && /\/(?:physical|document)-shipments$/.test(url)
        && code === "shipment_deal_fields_required" && obj(detail) && typeof detail.message === "string") {
      throw new ShipmentError(detail.message, r.status, code);
    }
    const originMessages: Record<string, string> = {
      physical_line_origin_arrival_date_ambiguous: "В резерве есть партии без даты поступления. Уточните их до частичной отгрузки.",
      physical_line_origin_fifo_mismatch: "Порядок зарезервированных партий изменился. Обновите основания отгрузки.",
      physical_line_origin_exceeds_reservation: "Количество по зарезервированным партиям изменилось. Обновите основания отгрузки.",
      physical_return_origin_before_admission: returnOriginDateError,
    };
    throw new ShipmentError(issue ? formatStockIssue(issue)
      : (code && originMessages[code]) || messages[r.status] || "Сервис недоступен. Результат требует проверки.", r.status, code, issue);
  }
  return data;
}
export function parsePreview(x: unknown, expected: Identity): Preview {
  if (!obj(x) || !obj(x.identity) || Object.entries(expected).some(([k,v]) => x.identity && (x.identity as Record<string,unknown>)[k] !== v)
    || ![x.reservation_digest,x.remaining_digest,x.physical_digest].every(hash) || !Array.isArray(x.lines) || !x.lines.length) invalid();
  const execution_context = checkedExecutionContext(x.execution_context);
  const origin_policy = Object.hasOwn(x, "origin_policy") ? checkedOriginPolicy(x.origin_policy) : undefined;
  if (!origin_policy && obj(x.remaining) && Array.isArray(x.remaining.origin_remaining)
    && x.remaining.origin_remaining.length > 0) {
    throw new ShipmentError(
      "Для подготовки отгрузки по партиям нужно право чтения всех складов резерва. Попросите директора или технического специалиста предоставить доступ.",
      403,
      "physical_origin_read_scope_required",
    );
  }
  const seen = new Set<string>();
  for (const r of x.lines) {
    if (!obj(r) || !id(r.line_no) || typeof r.sku_code !== "string" || !r.sku_code || typeof r.warehouse !== "string" || !r.warehouse
      || !["document", "wms"].includes(r.execution_mode as string)
      || (r.origin_mode !== undefined && !["legacy", "receipt_bound_v1"].includes(r.origin_mode as string))
      || typeof r.prohibit_negative_stock !== "boolean" || !(r.stock_issue === null || isStockIssue(r.stock_issue))
      || !amount(r.original_qty) || !amount(r.remaining_qty) || ![r.physical,r.reserved,r.free].every(v => v === null || amount(v))
      || ![null,"fully_shipped","remainder_released","physical_stock_unknown","physical_reserves_exceed_stock","stock_shortage"].includes(r.blocking_reason as string | null)) invalid();
    if (r.origin_mode === "receipt_bound_v1") {
      parseOriginSlices(r.reserved_origin_slices, r.remaining_qty, true, units(r.remaining_qty) === 0n);
    } else if (Object.hasOwn(r, "reserved_origin_slices")) invalid();
    if (origin_policy && r.origin_mode === undefined) invalid();
    if (r.origin_mode === "receipt_bound_v1" && !origin_policy) invalid();
    if (origin_policy) {
      const frozen = origin_policy.warehouses.find(row => row.name === r.warehouse);
      if (!frozen || (r.origin_mode !== undefined && frozen.mode !== r.origin_mode)) invalid();
    }
    if (units(r.original_qty) <= BigInt(0) || units(r.remaining_qty) > units(r.original_qty)) invalid();
    if (["fully_shipped", "remainder_released"].includes(r.blocking_reason as string) && units(r.remaining_qty) !== BigInt(0)) invalid();
    if ((r.blocking_reason === "stock_shortage") !== (r.stock_issue !== null)
      || (r.stock_issue !== null && (r.stock_issue.sku_code !== r.sku_code || r.stock_issue.warehouse !== r.warehouse))) invalid();
    const key = lineKey(r as Line); if (seen.has(key)) invalid(); seen.add(key);
    if (r.blocking_reason === null && units(r.remaining_qty) === BigInt(0)) invalid();
    if (r.blocking_reason === null && r.prohibit_negative_stock
      && (r.physical === null || r.free === null || (r.free as string).startsWith("-"))) invalid();
  }
  return { ...x, execution_context, ...(origin_policy ? { origin_policy } : {}) } as Preview;
}
export async function previewShipment(s: Scope) {
  const identity = await shipmentIdentity(s);
  const request = { expected_version: identity.document_version, expected_content_sha256: identity.content_sha256 };
  let data: unknown;
  try { data = await json(`${base(s)}/preview`, request); }
  catch (error) {
    if (!(error instanceof ShipmentError) || error.status !== 403) throw error;
    data = await json(`${base(s, "document")}/preview`, request);
  }
  return parsePreview(data, identity);
}
export function prepare(s: Scope, p: Preview, values: Record<string,string>, date: string, evidence: string): Pending {
  const execution_context = Object.freeze({ ...checkedExecutionContext(p.execution_context) });
  if (!/^\d{4}-\d{2}-\d{2}$/.test(date) || date > today() || !Number.isFinite(Date.parse(date)) || new Date(`${date}T12:00:00Z`).toISOString().slice(0,10) !== date) throw new ShipmentError("Укажите действительную дату, не позднее сегодняшней.");
  if (!evidence.trim() || evidence.length > 1000) throw new ShipmentError("Укажите основание отгрузки (до 1000 символов).");
  const selected = p.lines.filter(l => (values[lineKey(l)] || "").trim() !== "");
  if (!selected.length) throw new ShipmentError("Укажите количество хотя бы одной строки.");
  const modes = new Set(selected.map(l => l.execution_mode ?? "wms"));
  if (modes.size !== 1) throw new ShipmentError("Проведите отдельно строки складов с WMS и без WMS.");
  const execution_mode = [...modes][0];
  const groupLimits = new Map<string,bigint|null>();
  for (const line of p.lines) {
    if (line.blocking_reason !== "stock_shortage") continue;
    groupLimits.set(JSON.stringify([line.sku_code,line.warehouse]), selectableLimit(p.lines,line));
  }
  const groupUsed = new Map<string,bigint>();
  const lines = selected.map(l => {
    const qty = quantity(values[lineKey(l)]), qtyUnits = units(qty), limit = selectableLimit(p.lines,l);
    if (limit === null || qtyUnits > units(l.remaining_qty)) throw new ShipmentError("Количество превышает доступный остаток строки.");
    const key = JSON.stringify([l.sku_code,l.warehouse]);
    if (groupLimits.has(key)) {
      const total = (groupUsed.get(key) ?? 0n) + qtyUnits, cap = groupLimits.get(key);
      if (cap === null || cap === undefined || total > cap) throw new ShipmentError("Суммарная отгрузка товара со склада превышает подтверждённый доступный остаток.");
      groupUsed.set(key,total);
    }
    const line = { line_no:l.line_no,warehouse:l.warehouse,qty };
    const origin_slices = shipmentOrigins(l, qty);
    return origin_slices ? { ...line, origin_slices } : line;
  });
  return { execution_mode, scope:s, body: { source_key:crypto.randomUUID(),expected_version:p.identity.document_version,expected_content_sha256:p.identity.content_sha256,expected_reservation_digest:p.reservation_digest,expected_remaining_digest:p.remaining_digest,expected_physical_digest:p.physical_digest,execution_context,operation_date:date,evidence:evidence.trim(),lines }, skus:selected.map(l => ({line_no:l.line_no,warehouse:l.warehouse,sku_code:l.sku_code})),
    ...(p.origin_policy ? { origin_policy: checkedOriginPolicy(p.origin_policy) } : {}) };
}
function canonical(x: unknown): string {
  if (Array.isArray(x)) return `[${x.map(canonical).join(",")}]`;
  if (obj(x)) return `{${Object.keys(x).sort(comparePythonText).map(k => `${JSON.stringify(k)}:${canonical(x[k])}`).join(",")}}`;
  return JSON.stringify(x);
}
function comparePythonText(left: string, right: string): number {
  const a = Array.from(left, character => character.codePointAt(0)!);
  const b = Array.from(right, character => character.codePointAt(0)!);
  for (let index = 0; index < Math.min(a.length, b.length); index++) {
    if (a[index] !== b[index]) return a[index] - b[index];
  }
  return a.length - b.length;
}
export async function fingerprint(x: unknown) { return Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(canonical(x))))).map(b=>b.toString(16).padStart(2,"0")).join(""); }
async function shipmentCommandDigest(p: Pending) {
  if (p.origin_policy) return fingerprint({
    organization_id: p.scope.organization_id,
    document_id: p.scope.document_id,
    document_version: p.body.expected_version,
    content_sha256: p.body.expected_content_sha256,
    execution_mode: p.execution_mode ?? "wms",
    origin_policy: p.origin_policy,
    data: p.body,
  });
  return fingerprint({ organization_id:p.scope.organization_id, document_id:p.scope.document_id, data:p.body });
}
export async function verifyReceipt(x: unknown, p: Pending): Promise<Receipt> {
  if (!obj(x) || !id(x.act_id) || x.source_key !== p.body.source_key || !hash(x.digest) || !hash(x.request_hash) || !obj(x.snapshot)) invalid();
  const snap = x.snapshot;
  if ((snap.execution_mode ?? "wms") !== (p.execution_mode ?? "wms")) invalid();
  if (snap.organization_id !== p.scope.organization_id || snap.document_id !== p.scope.document_id || snap.document_version !== p.body.expected_version
    || snap.content_sha256 !== p.body.expected_content_sha256 || snap.reservation_digest !== p.body.expected_reservation_digest
    || snap.source_key !== p.body.source_key || snap.request_hash !== x.request_hash || snap.operation_date !== p.body.operation_date
    || snap.evidence !== p.body.evidence || snap.kind !== "internal_physical_shipment" || typeof snap.actor !== "string" || !snap.actor
    || !Array.isArray(snap.lines) || snap.lines.length !== p.body.lines.length) invalid();
  const seen = new Set<string>(); const movementIds = new Set<number>();
  for (const l of snap.lines) {
    if (!obj(l) || !id(l.line_no) || typeof l.warehouse !== "string") invalid();
    const key = lineKey(l as Body["lines"][number]), expected = p.body.lines.find(e=>lineKey(e) === key), sku = p.skus.find(e=>lineKey(e) === key);
    if (!expected || !sku || seen.has(key) || l.qty !== expected.qty || l.sku_code !== sku.sku_code || ![l.movement_id,l.before_id,l.after_id].every(id) || typeof l.source !== "string" || !l.source || movementIds.has(l.movement_id as number)) invalid();
    const hasOrigins = Object.hasOwn(l, "origin_slices");
    if (expected.origin_slices) {
      if (!hasOrigins || canonical(parseOriginSlices(l.origin_slices, expected.qty, false)) !== canonical(expected.origin_slices)) invalid();
    } else if (hasOrigins) invalid();
    seen.add(key); movementIds.add(l.movement_id as number);
  }
  if (await fingerprint(snap) !== x.digest) invalid();
  const hasCommand = Object.hasOwn(snap, "command") || Object.hasOwn(snap, "command_digest");
  if (hasCommand) {
    const command = snap.command;
    if (!p.origin_policy || !hash(snap.command_digest) || snap.command_digest !== x.request_hash || !obj(command)
      || !exactKeys(command, ["organization_id", "document_id", "document_version", "content_sha256", "execution_mode", "origin_policy", "data"])
      || command.organization_id !== p.scope.organization_id || command.document_id !== p.scope.document_id
      || command.document_version !== p.body.expected_version || command.content_sha256 !== p.body.expected_content_sha256
      || command.execution_mode !== (p.execution_mode ?? "wms") || !obj(command.origin_policy)
      || canonical(command.origin_policy) !== canonical(p.origin_policy)
      || !obj(snap.origin_policy) || canonical(snap.origin_policy) !== canonical(p.origin_policy)
      || !obj(command.data) || canonical(command.data) !== canonical(p.body)
      || await fingerprint(command) !== x.request_hash) invalid();
  } else if (p.origin_policy || await fingerprint({ organization_id:p.scope.organization_id, document_id:p.scope.document_id, data:p.body }) !== x.request_hash) invalid();
  return x as Receipt;
}
export async function createShipment(value: Pending) {
  const p = checkedPending(value, value?.scope);
  if (!p.origin_policy && p.body.lines.some(line => Object.hasOwn(line, "origin_slices"))) {
    throw new ShipmentError("Старый запрос с партиями можно только сверить с подтверждённым актом; повторная отгрузка заблокирована.", 409, "native_pending_found_only");
  }
  if (!p.body.execution_context) throw new ShipmentError("Старый запрос без контекста можно только сверить с уже созданным актом; повторная отгрузка заблокирована.", 409, "physical_shipment_command_context_required");
  return verifyReceipt(await json(base(p.scope, p.execution_mode), p.body), p);
}
export async function reconcileShipment(value: Pending): Promise<Reconciliation> {
  const p = checkedPending(value, value?.scope);
  const raw = await json(`${base(p.scope, p.execution_mode)}/reconcile`, p.body);
  if (!obj(raw) || raw.source_key !== p.body.source_key || !hash(raw.command_digest)) invalid();
  if (raw.state === "found" && exactKeys(raw, ["state", "source_key", "command_digest", "act"])) {
    let receiptPending = p;
    const foundSnapshot = obj(raw.act) && obj(raw.act.snapshot) ? raw.act.snapshot : undefined;
    if (!p.origin_policy && foundSnapshot !== undefined
      && (Object.hasOwn(foundSnapshot, "command") || Object.hasOwn(foundSnapshot, "command_digest"))) {
      const origin_policy = checkedOriginPolicy(foundSnapshot.origin_policy);
      receiptPending = checkedPending({ ...p, origin_policy }, p.scope);
    }
    const receipt = await verifyReceipt(raw.act, receiptPending);
    if (receipt.request_hash !== raw.command_digest) invalid();
    return { state: "found", command_digest: raw.command_digest as string, receipt };
  }
  if (raw.state === "not_observed" && exactKeys(raw, ["state", "source_key", "command_digest", "identity"])) {
    if (!p.origin_policy && p.body.lines.some(line => Object.hasOwn(line, "origin_slices"))) {
      throw new ShipmentError("Запрос с партиями нельзя повторить без сохранённой политики. Сначала подтвердите, что акт не создавался.", 409, "native_pending_found_only");
    }
    if (!p.body.execution_context) throw new ShipmentError("Старый запрос без контекста нельзя безопасно повторить; он сохранён для ручной сверки.", 409, "physical_shipment_command_context_required");
    const identity = checkedIdentity(raw.identity, p.scope);
    if (identity.document_version !== p.body.expected_version || identity.content_sha256 !== p.body.expected_content_sha256) invalid();
    const expectedDigest = await shipmentCommandDigest(p);
    if (raw.command_digest !== expectedDigest) {
      throw new ShipmentError("Сверка вернула неизвестный хэш команды. Повтор заблокирован, сохранённый запрос оставлен без изменений.", 409, "physical_shipment_command_digest_unknown");
    }
    return { state: "not_observed", command_digest: raw.command_digest as string, identity };
  }
  return invalid();
}
export const storageKey = (s: Scope) => `wms-physical-pending:v1:${s.organization_id}:${s.deal_id}:${s.document_id}`;
const scopeKeys = ["organization_id", "deal_id", "document_id"] as const;
const legacyBodyKeys = ["source_key", "expected_version", "expected_content_sha256", "expected_reservation_digest",
  "expected_remaining_digest", "expected_physical_digest", "operation_date", "evidence", "lines"] as const;
const versionedBodyKeys = [...legacyBodyKeys.slice(0, 6), "execution_context", ...legacyBodyKeys.slice(6)];
const lineKeys = ["line_no", "warehouse", "qty"] as const;
const originLineKeys = [...lineKeys, "origin_slices"] as const;
const skuKeys = ["line_no", "warehouse", "sku_code"] as const;
function checkedScope(value: unknown): Scope {
  if (!exactKeys(value, scopeKeys) || !scopeKeys.every(key => id(value[key]))) invalid();
  return value as unknown as Scope;
}
function checkedExecutionContext(value: unknown): ExecutionContext {
  if (!exactKeys(value, ["version", "expected_principal", "installation_revision", "installation_request_id", "organization_unp"])
    || value.version !== 2 || !Number.isSafeInteger(value.installation_revision) || (value.installation_revision as number) <= 0
    || typeof value.expected_principal !== "string" || !/^app_user:[1-9][0-9]*$/.test(value.expected_principal)
    || typeof value.installation_request_id !== "string" || !value.installation_request_id.trim() || value.installation_request_id.length > 36
    || typeof value.organization_unp !== "string" || !value.organization_unp.length || value.organization_unp.length > 9) invalid();
  return value as unknown as ExecutionContext;
}
export function checkedOriginPolicy(value: unknown): OriginPolicy {
  if (!exactKeys(value, ["version", "warehouses"]) || value.version !== 1
    || !Array.isArray(value.warehouses) || value.warehouses.length === 0) invalid();
  const ids = new Set<number>(), names = new Set<string>();
  let previous: OriginPolicy["warehouses"][number] | undefined;
  for (const row of value.warehouses) {
    if (!exactKeys(row, ["warehouse_id", "name", "mode"]) || !id(row.warehouse_id)
      || row.warehouse_id > 2_147_483_647 || typeof row.name !== "string" || !row.name.trim()
      || Array.from(row.name).length > 128 || !["legacy", "receipt_bound_v1"].includes(row.mode as string)
      || ids.has(row.warehouse_id) || names.has(row.name)) invalid();
    const current = row as OriginPolicy["warehouses"][number];
    if (previous && (current.warehouse_id < previous.warehouse_id
      || (current.warehouse_id === previous.warehouse_id && current.name <= previous.name))) invalid();
    ids.add(current.warehouse_id); names.add(current.name); previous = current;
  }
  return value as unknown as OriginPolicy;
}
function checkedIdentity(value: unknown, scope: Scope): Identity {
  if (!exactKeys(value, ["organization_id", "document_id", "document_version", "content_sha256"])
    || value.organization_id !== scope.organization_id || value.document_id !== scope.document_id
    || !id(value.document_version) || !hash(value.content_sha256)) invalid();
  return value as unknown as Identity;
}
function validDate(value: unknown): value is string {
  return typeof value === "string" && /^\d{4}-\d{2}-\d{2}$/.test(value)
    && Number.isFinite(Date.parse(`${value}T12:00:00Z`))
    && new Date(`${value}T12:00:00Z`).toISOString().slice(0, 10) === value;
}
function checkedPending(value: unknown, expected?: Scope): Pending {
  if (!obj(value) || !(exactKeys(value, ["scope", "body", "skus"])
      || exactKeys(value, ["execution_mode", "scope", "body", "skus"])
      || exactKeys(value, ["scope", "body", "skus", "origin_policy"])
      || exactKeys(value, ["execution_mode", "scope", "body", "skus", "origin_policy"]))
    || (Object.hasOwn(value, "execution_mode") && value.execution_mode !== "wms" && value.execution_mode !== "document")) invalid();
  const scope = checkedScope(value.scope), expectedScope = expected === undefined ? undefined : checkedScope(expected);
  if (expectedScope && scopeKeys.some(key => scope[key] !== expectedScope[key])) invalid();
  const body = value.body;
  if (!obj(body)) invalid();
  const versioned = Object.hasOwn(body, "execution_context");
  const bodyKeysValid = versioned ? exactKeys(body, versionedBodyKeys) : exactKeys(body, legacyBodyKeys);
  if (!bodyKeysValid
    || !uuid(body.source_key) || !id(body.expected_version)
    || ![body.expected_content_sha256, body.expected_reservation_digest, body.expected_remaining_digest, body.expected_physical_digest].every(hash)
    || !validDate(body.operation_date)
    || typeof body.evidence !== "string" || !body.evidence.trim() || body.evidence.length > 1000
    || !Array.isArray(body.lines) || !body.lines.length || body.lines.length > 1000
    || !Array.isArray(value.skus) || value.skus.length !== body.lines.length) invalid();
  if (versioned) {
    checkedExecutionContext(body.execution_context);
    Object.freeze(body.execution_context);
  }

  const lineKeysSeen = new Set<string>();
  for (const line of body.lines) {
    const hasOrigins = obj(line) && Object.hasOwn(line, "origin_slices");
    if (!(exactKeys(line, lineKeys) || exactKeys(line, originLineKeys)) || !id(line.line_no) || typeof line.warehouse !== "string" || !line.warehouse.trim()
      || Array.from(line.warehouse).length > 128
      || !amount(line.qty) || quantity(line.qty) !== line.qty || units(line.qty) <= BigInt(0)) invalid();
    if (hasOrigins) parseOriginSlices(line.origin_slices, line.qty, false);
    const key = lineKey(line as Body["lines"][number]);
    if (lineKeysSeen.has(key)) invalid();
    lineKeysSeen.add(key);
  }
  const originPolicy = Object.hasOwn(value, "origin_policy") ? checkedOriginPolicy(value.origin_policy) : undefined;
  if (originPolicy) {
    for (const line of body.lines) {
      const policy = originPolicy.warehouses.find(row => row.name === line.warehouse);
      if (!policy || (policy.mode === "receipt_bound_v1") !== Object.hasOwn(line, "origin_slices")) invalid();
    }
  }
  const skuKeysSeen = new Set<string>();
  for (const sku of value.skus) {
    if (!exactKeys(sku, skuKeys) || !id(sku.line_no) || typeof sku.warehouse !== "string" || !sku.warehouse.trim()
      || Array.from(sku.warehouse).length > 128
      || typeof sku.sku_code !== "string" || !sku.sku_code.trim()) invalid();
    const key = lineKey(sku as Pending["skus"][number]);
    if (skuKeysSeen.has(key) || !lineKeysSeen.has(key)) invalid();
    skuKeysSeen.add(key);
  }
  return value as Pending;
}
function samePending(a: Pending, b: Pending): boolean {
  return canonical(a.scope) === canonical(b.scope)
    && canonical(a.body) === canonical(b.body)
    && canonical(a.skus) === canonical(b.skus)
    && (a.execution_mode ?? "wms") === (b.execution_mode ?? "wms");
}
function readPendingRaw(s: Scope): string | null {
  const scope = checkedScope(s);
  try { return sessionStorage.getItem(storageKey(scope)); }
  catch { return storageHold(); }
}
export function savePending(value: Pending) {
  const p = checkedPending(value, value?.scope);
  let raw: string;
  try { raw = JSON.stringify(p); } catch { storageHold(); }
  const key = storageKey(p.scope), currentRaw = readPendingRaw(p.scope);
  if (currentRaw !== null) {
    let current: Pending;
    try { current = checkedPending(JSON.parse(currentRaw), p.scope); } catch { storageHold(); }
    if (!samePending(current!, p)) {
      throw new ShipmentError("Для этого счёта уже сохранён другой запрос. Он не заменён; сначала восстановите его результат.", undefined, "pending_storage");
    }
    return;
  }
  try {
    sessionStorage.setItem(key, raw!);
    if (sessionStorage.getItem(key) !== raw!) storageHold();
  } catch { storageHold(); }
}
export function loadPending(s: Scope): Pending | null {
  const scope = checkedScope(s), raw = readPendingRaw(scope);
  if (raw === null) return null;
  try { return checkedPending(JSON.parse(raw), scope); }
  catch { return storageHold(); }
}
export function clearPending(expected: Pending) {
  const p = checkedPending(expected, expected?.scope);
  const key = storageKey(p.scope), current = loadPending(p.scope);
  if (current === null) return;
  if (!samePending(current, p)) {
    throw new ShipmentError("В хранилище находится другой запрос. Сохранённая отгрузка не удалена.", undefined, "pending_storage");
  }
  try {
    sessionStorage.removeItem(key);
    if (sessionStorage.getItem(key) !== null) storageHold();
  } catch { storageHold(); }
}
export function assertPendingCurrent(expected: Pending): Pending {
  const p = checkedPending(expected, expected?.scope), current = loadPending(p.scope);
  if (current === null || !samePending(current, p)) {
    throw new ShipmentError("Сохранённый запрос изменился или исчез. Повторная отгрузка остановлена до сверки.", undefined, "pending_storage");
  }
  return current;
}

export async function shipmentIdentity(s: Scope): Promise<Identity> {
  try {
    const r=await fetchRegisterDocument(String(s.organization_id),String(s.deal_id),s.document_id);
    if(r.kind!=="invoice"||!hash(r.content_sha256)) invalid();
    return {organization_id:s.organization_id,document_id:s.document_id,document_version:r.version,content_sha256:r.content_sha256};
  } catch (error) {
    // A verified accounting endpoint independently authorizes the exact source.
    // This read cannot mutate the document or widen CRM access.
    if (!(error instanceof Error) || !("status" in error) || error.status !== 403) throw error;
    const data = await json(`/api/accounting/organizations/${s.organization_id}/deals/${s.deal_id}/stock-issue-invoices/${s.document_id}`);
    if (!obj(data) || data.organization_id !== s.organization_id || data.deal_id !== s.deal_id
      || data.document_id !== s.document_id || !id(data.document_version) || !hash(data.content_sha256)) invalid();
    return {organization_id:s.organization_id,document_id:s.document_id,document_version:data.document_version,content_sha256:data.content_sha256};
  }
}
export async function shipmentHistory(s: Scope, identity: Identity, after=0): Promise<{items:Receipt[];next_after_id:number|null}> {
  const request={expected_version:identity.document_version,expected_content_sha256:identity.content_sha256,after_id:after,limit:25};
  let data: unknown;
  try { data=await json(`${base(s)}/history`,request); }
  catch (error) {
    if (!(error instanceof ShipmentError) || error.status !== 403) throw error;
    data=await json(`${base(s, "document")}/history`,request);
  }
  if(!obj(data)||!obj(data.identity)||Object.entries(identity).some(([k,v])=>(data.identity as Record<string,unknown>)[k]!==v)||!Array.isArray(data.items)||!(data.next_after_id===null||id(data.next_after_id))) invalid();
  const items:Receipt[]=[];
  for(const item of data.items){
    if(!obj(item)||!obj(item.snapshot)||!Array.isArray(item.snapshot.lines)||!uuid(item.source_key)||!id(item.act_id)||item.act_id<=(items.at(-1)?.act_id??after)) invalid();
    const snap=item.snapshot;
    if(snap.document_version!==identity.document_version||snap.content_sha256!==identity.content_sha256||!obj(snap.before)||!obj(snap.physical)||!hash(snap.reservation_digest)||typeof snap.operation_date!=="string"||typeof snap.evidence!=="string") invalid();
    const lines=snap.lines as Receipt["snapshot"]["lines"];
    if(lines.some(l=>!obj(l)||!id(l.line_no)||typeof l.warehouse!=="string"||typeof l.sku_code!=="string"||!amount(l.qty))) invalid();
    const recoveredLines = lines.map(l => {
      const base = { line_no: l.line_no, warehouse: l.warehouse, qty: l.qty };
      return Object.hasOwn(l, "origin_slices")
        ? { ...base, origin_slices: parseOriginSlices(l.origin_slices, l.qty, false) }
        : base;
    });
    const hasCommand = Object.hasOwn(snap, "command") || Object.hasOwn(snap, "command_digest");
    let p: Pending;
    if (hasCommand) {
      const origin_policy = checkedOriginPolicy(snap.origin_policy);
      if (!obj(snap.command) || !exactKeys(snap.command, ["organization_id", "document_id", "document_version", "content_sha256", "execution_mode", "origin_policy", "data"])
        || snap.command.organization_id !== s.organization_id || snap.command.document_id !== s.document_id
        || canonical(snap.command.origin_policy) !== canonical(origin_policy) || !obj(snap.command.data)
        || (snap.execution_mode !== "wms" && snap.execution_mode !== "document")) invalid();
      p = checkedPending({execution_mode:snap.execution_mode,scope:s,body:snap.command.data,
        skus:lines.map(l=>({line_no:l.line_no,warehouse:l.warehouse,sku_code:l.sku_code})),origin_policy},s);
      if (p.body.expected_reservation_digest !== snap.reservation_digest
        || p.body.expected_remaining_digest !== await fingerprint(snap.before)
        || p.body.expected_physical_digest !== await fingerprint(snap.physical)) invalid();
      await verifyReceipt(item,p);
    } else {
      if (lines.some(l=>Object.hasOwn(l,"origin_slices")) || Object.hasOwn(snap,"origin_policy")) invalid();
      p={scope:s,body:{source_key:item.source_key,expected_version:identity.document_version,expected_content_sha256:identity.content_sha256,expected_reservation_digest:snap.reservation_digest,expected_remaining_digest:await fingerprint(snap.before),expected_physical_digest:await fingerprint(snap.physical),operation_date:snap.operation_date,evidence:snap.evidence,lines:recoveredLines},skus:lines.map(l=>({line_no:l.line_no,warehouse:l.warehouse,sku_code:l.sku_code}))};
    }
    // Request line order is not recorded separately; verify the immutable snapshot hash and identity.
    // Server validates historical request hash. Do not reconstruct an order-dependent request hash.
    const verifiedHash=await fingerprint(snap);
    if(item.digest!==verifiedHash||snap.organization_id!==s.organization_id||snap.document_id!==s.document_id||snap.source_key!==item.source_key||snap.request_hash!==item.request_hash||!hash(item.request_hash)||snap.kind!=="internal_physical_shipment"||typeof snap.actor!=="string"||!snap.actor) invalid();
    const keys=new Set<string>(), moves=new Set<number>();
    for(const l of lines){if(![l.movement_id,l.before_id,l.after_id].every(id)||keys.has(lineKey(l))||moves.has(l.movement_id)||quantity(l.qty)!==l.qty)invalid();keys.add(lineKey(l));moves.add(l.movement_id);}
    if(!p.body.lines.length) invalid();
    items.push(item as Receipt);
  }
  if(data.next_after_id!==null&&data.next_after_id!==items.at(-1)?.act_id) invalid();
  return {items,next_after_id:data.next_after_id as number|null};
}
