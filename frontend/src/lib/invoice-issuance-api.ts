import type { DealDoc, DealItemCatalogPrice, DealItemOriginSelection, DealItemOriginSlice } from "./api";
import { DealItemCatalogApiError, fetchDealItemsStrict } from "./deal-item-catalog-api";
import { formatStockIssue, isStockIssue } from "./invoice-physical-shipment-api";
import type { DealCatalogPriceContextV2 } from "./catalog-price-api";

export type NetPrice = { item_id: number; unit_price_net: string; vat_rate: string };
export type CatalogPriceReference = { item_id: number; catalog_price_version_id: number; catalog_price_digest: string };
export type Price = NetPrice | CatalogPriceReference;
export type FixedInvoicePaymentTerm = { due_on: string; basis: string };
export type InvoiceInput = { fixed_payment_term?: FixedInvoicePaymentTerm; reserve_mode?: "stock" | "on_order"; organization_id: number; currency: string; document_date: string; valid_until: string; pricing: Price[]; pricing_evidence: string };
export type Allocation = { line_no: number; warehouse: string; qty: string; origin_slices?: DealItemOriginSlice[] };
export type InvoiceCommand = InvoiceInput & { request_key: string; expected_document_version: number; expected_basis_digest: string; allocations: Allocation[]; evidence?: string; journal_complete?: true; unreserved_confirmed?: true };
export type NetInvoiceLine = { line_no: number; item_id: number; sku_code: string; name: string; unit: string; qty: string; price: string; vat_rate: string; net: string; tax: string; total: string; currency: string; origin_selection_version?: 1; origin_selection_digest?: string };
export type CatalogInvoiceLine = { line_no: number; item_id: number; sku_id: number; sku_code: string; name: string; unit: string; qty: string; gross_unit: string; vat_rate: string; vat_basis: string; catalog_price_selected_on?: string; catalog_price_version: { id: number; content_digest: string; revision: number; organization_id: number; sku_id: number; currency: string; effective_from: string; source_evidence: string }; algorithm: "gross_net_first_half_up_v1"; net: string; tax: string; total: string; currency: string; origin_selection_version?: 1; origin_selection_digest?: string };
export type InvoiceLine = NetInvoiceLine | CatalogInvoiceLine;
export type Availability = { organization_id: number; source: "wms_physical"; rows: { sku_code: string; warehouse: string; physical: string | null; reserved: string; free: string | null; prohibit_negative_stock?: boolean }[]; basis_by_warehouse: Record<string, { version: string | null; cutoff: number | null }> };
export type InvoicePreview = Omit<InvoiceInput, "pricing"> & { payment_terms?: string | null; price_mode?: "catalog_gross_v1" | "mixed_v1"; deal_id: number; document_id: number | null; document_version: number; basis_digest: string; amount: string; lines: InvoiceLine[]; seller_profile: { profile_id: number; revision: number; digest: string; effective_from: string }; seller: Record<string, string | null>; buyer: { counterparty_id: number; revision: number; name: string; unp: string | null; requisites: Record<string, unknown>; requisites_digest: string }; availability: Availability | null };
export type InvoiceResult = { document: DealDoc; status: "issued"; organization_id: number; document_version: number; content_sha256: string; reservation_digest: string | null; replayed: boolean; reconciled?: true };
export type InvoiceItem = { id: number; sku_id: number; sku_code: string; name: string; qty: number; catalog_price?: DealItemCatalogPrice; origin_selection?: DealItemOriginSelection };
export type PendingInvoice = { dealId: string; documentId?: number; endpoint: string; body: string; command: InvoiceCommand };

const obj = (v: unknown): v is Record<string, unknown> => !!v && typeof v === "object" && !Array.isArray(v);
const id = (v: unknown): v is number => Number.isSafeInteger(v) && Number(v) > 0;
const hash = (v: unknown): v is string => typeof v === "string" && /^[a-f0-9]{64}$/.test(v);
const decimal = (v: unknown): v is string => typeof v === "string" && /^-?\d{1,12}(?:\.\d{1,2})?$/.test(v);
const CATALOG_ALGORITHM = "gross_net_first_half_up_v1" as const;
const MAX_CENTS = 100_000_000_000_000n;
type PriceMode = "net" | "catalog" | "mixed";
function catalogPricingMode(value: unknown): PriceMode {
  if (!Array.isArray(value) || !value.length) invalid();
  const modes = new Set<"net" | "catalog">(), seen = new Set<number>();
  for (const row of value) {
    if (!obj(row) || !id(row.item_id) || seen.has(row.item_id)) invalid();
    seen.add(row.item_id);
    const net = Object.hasOwn(row, "unit_price_net") || Object.hasOwn(row, "vat_rate");
    const catalog = Object.hasOwn(row, "catalog_price_version_id") || Object.hasOwn(row, "catalog_price_digest");
    if (net === catalog) invalid();
    modes.add(catalog ? "catalog" : "net");
    if (catalog) {
      if (Object.keys(row).sort().join(",") !== "catalog_price_digest,catalog_price_version_id,item_id"
        || !id(row.catalog_price_version_id) || !hash(row.catalog_price_digest)) invalid();
    } else if (Object.keys(row).sort().join(",") !== "item_id,unit_price_net,vat_rate"
      || typeof row.unit_price_net !== "string" || !/^\d{1,12}(?:\.\d{1,2})?$/.test(row.unit_price_net)
      || typeof row.vat_rate !== "string" || !/^\d{1,12}(?:\.\d{1,2})?$/.test(row.vat_rate)
      || units(row.vat_rate) > 10000n) invalid();
  }
  return modes.size === 2 ? "mixed" : modes.has("catalog") ? "catalog" : "net";
}
function requestPriceMode(request: unknown): PriceMode {
  if (!obj(request) || Object.hasOwn(request, "price_mode")) invalid();
  return catalogPricingMode(request.pricing);
}
function catalogCents(value: unknown, positive = false): bigint {
  if (typeof value !== "string" || !/^\d{1,12}\.\d{2}$/.test(value) || exact(value) !== value) invalid();
  const cents = units(value);
  if ((positive && cents <= 0n) || cents >= MAX_CENTS) invalid();
  return cents;
}
function halfUp(numerator: bigint, denominator: bigint): bigint {
  return (numerator + denominator / 2n) / denominator;
}
function isoDate(value: unknown): value is string {
  return typeof value === "string" && /^\d{4}-\d{2}-\d{2}$/.test(value)
    && !Number.isNaN(Date.parse(value)) && new Date(value).toISOString().slice(0, 10) === value;
}
export function exact(value: string): string {
  const text = value.trim().replace(",", ".");
  if (!/^\d{1,12}(?:\.\d{1,2})?$/.test(text)) throw new InvoiceError("Введите неотрицательное число с точностью до двух знаков.");
  const [whole, fraction = ""] = text.split(".");
  return `${BigInt(whole)}.${fraction.padEnd(2, "0")}`;
}
export function units(value: string): bigint {
  const [whole, fraction] = exact(value).split(".");
  return BigInt(whole) * 100n + BigInt(fraction);
}
function signedUnits(value: string): bigint {
  const negative = value.startsWith("-");
  const magnitude = units(negative ? value.slice(1) : value);
  return negative ? -magnitude : magnitude;
}
export class InvoiceError extends Error {
  constructor(message: string, public status?: number, public uncertain = false) { super(message); }
}

function invoiceDealFieldsMessage(value: unknown): string | undefined {
  const detail = obj(value) ? value.detail : undefined;
  if (obj(detail) && detail.code === "invoice_deal_fields_required" && typeof detail.message === "string") {
    return detail.message;
  }
}
function invalid(): never { throw new InvoiceError("Ответ не соответствует выбранной сделке, юрлицу или контракту счёта."); }
function endpoint(dealId: string, documentId?: number) {
  if (!/^[1-9]\d*$/.test(dealId) || !Number.isSafeInteger(Number(dealId)) || (documentId !== undefined && !id(documentId))) invalid();
  return documentId ? `/api/sales/documents/${documentId}/issue` : `/api/sales/deals/${dealId}/documents`;
}
async function request(url: string, body?: string, issuance = false): Promise<unknown> {
  let response: Response;
  try { response = await fetch(url, { method: body === undefined ? "GET" : "POST", cache: "no-store", headers: body === undefined ? undefined : { "Content-Type": "application/json" }, body }); }
  catch { throw new InvoiceError(issuance ? "Ответ на выпуск не получен. Результат неизвестен; повторите исходный запрос." : "Не удалось загрузить данные. Повторите запрос.", undefined, issuance); }
  if (!response.ok) {
    const labels: Record<number, string> = { 401: "Требуется вход.", 403: "Нет доступа к операции или выбранному юрлицу.", 404: "Сделка или документ недоступны.", 408: "Время ожидания истекло; результат выпуска может быть неизвестен.", 409: "Данные изменились, остатка недостаточно либо ключ требует сверки.", 422: "Проверьте реквизиты запроса, цены, ставки и распределение.", 503: "Сервис выпуска временно недоступен." };
    const detail = await response.json().catch(() => null);
    const fieldsMessage = response.status === 422 ? invoiceDealFieldsMessage(detail) : undefined;
    if (fieldsMessage) throw new InvoiceError(fieldsMessage, response.status);
    const issue = obj(detail) && isStockIssue(detail.detail) ? detail.detail : null;
    const text = issue ? ` ${formatStockIssue(issue)}`
      : obj(detail) && typeof detail.detail === "string" ? ` ${detail.detail}` : "";
    throw new InvoiceError(`${response.status}: ${labels[response.status] ?? "Ошибка запроса."}${text}`, response.status,
      issuance && (response.status === 408 || response.status >= 500));
  }
  try { return await response.json(); }
  catch { throw new InvoiceError("Некорректный ответ сервера. Результат выпуска требует проверки.", undefined, issuance); }
}
export async function invoiceItems(dealId: string): Promise<InvoiceItem[]> {
  endpoint(dealId);
  try {
    const rows = await fetchDealItemsStrict(Number(dealId));
    if (rows.some(row => row.qty <= 0)) invalid();
    return rows.map(row => ({ id: row.id, sku_id: row.sku_id, sku_code: row.code, name: row.title, qty: row.qty,
      ...(row.catalog_price ? { catalog_price: row.catalog_price } : {}),
      ...(row.origin_selection ? { origin_selection: row.origin_selection } : {}) }));
  } catch (error) {
    if (error instanceof DealItemCatalogApiError) throw new InvoiceError(error.status ? `${error.status}: ${error.message}` : error.message, error.status);
    throw error;
  }
}
export function validatePreview(
  value: unknown,
  dealId: string,
  input: InvoiceInput,
  documentId?: number,
  expectedItems?: readonly InvoiceItem[],
): InvoicePreview {
  const priceMode = requestPriceMode(input);
  const marker = priceMode === "mixed" ? "mixed_v1" : priceMode === "catalog" ? "catalog_gross_v1" : undefined;
  if (obj(value) && value.price_mode !== marker) invalid();
  if (priceMode !== "net" && !isoDate(input.document_date)) invalid();
  if (!obj(value) || value.deal_id !== Number(dealId) || value.organization_id !== input.organization_id || value.document_id !== (documentId ?? null)
    || !id(value.document_version) || !hash(value.basis_digest) || !decimal(value.amount) || value.currency !== input.currency
    || value.document_date !== input.document_date || value.valid_until !== input.valid_until || value.pricing_evidence !== input.pricing_evidence
    || !obj(value.seller) || value.seller.currency !== input.currency || !["name", "unp", "address", "account", "bank", "bik", "director"].every(k => typeof (value.seller as Record<string, unknown>)[k] === "string")
    || !obj(value.seller_profile) || !id(value.seller_profile.profile_id) || !id(value.seller_profile.revision) || !hash(value.seller_profile.digest)
    || !obj(value.buyer) || !id(value.buyer.counterparty_id) || !id(value.buyer.revision) || typeof value.buyer.name !== "string" || !(value.buyer.unp === null || typeof value.buyer.unp === "string") || !obj(value.buyer.requisites) || !hash(value.buyer.requisites_digest)
    || !Array.isArray(value.lines) || value.lines.length !== input.pricing.length) invalid();
  if (value.payment_terms != null && typeof value.payment_terms !== "string") invalid();
  const expectedTerm = input.fixed_payment_term == null ? null : normalizedPaymentTerm(input.fixed_payment_term);
  const actualTerm = value.fixed_payment_term == null ? null : normalizedPaymentTerm(value.fixed_payment_term);
  if (expectedTerm && (expectedTerm.due_on !== actualTerm?.due_on || expectedTerm.basis !== actualTerm.basis)) invalid();
  if (!expectedTerm && actualTerm && documentId == null) invalid();
  if (actualTerm) {
    if (value.payment_terms !== paymentTermText(actualTerm)) invalid();
  }
  const expectedById = expectedItems ? new Map(expectedItems.map(item => [item.id, item])) : null;
  if (expectedById && (expectedById.size !== expectedItems?.length || expectedItems?.length !== input.pricing.length)) invalid();
  const seen = new Set<number>();
  let invoiceAmount = 0n;
  for (const [index, line] of value.lines.entries()) {
    if (!obj(line) || line.line_no !== index + 1 || !id(line.item_id) || seen.has(line.item_id) || !["sku_code", "name", "unit"].every(k => typeof line[k] === "string")
      || !["qty", "vat_rate", "net", "tax", "total"].every(k => decimal(line[k])) || line.currency !== input.currency) invalid();
    const lineQty = typeof line.qty === "string" ? line.qty : invalid();
    const price = input.pricing.find(p => p.item_id === line.item_id);
    if (!price) invalid();
    const expectedItem = expectedById?.get(line.item_id);
    if (expectedById && (!expectedItem || line.sku_code !== expectedItem.sku_code
        || units(lineQty) !== units(exact(String(expectedItem.qty))))) invalid();
    const hasOriginVersion = Object.hasOwn(line, "origin_selection_version");
    const hasOriginDigest = Object.hasOwn(line, "origin_selection_digest");
    if (hasOriginVersion !== hasOriginDigest) invalid();
    if (hasOriginVersion && (!expectedItems || (input.reserve_mode ?? "stock") === "on_order")) invalid();
    if (expectedItems) {
      const origin = expectedItem?.origin_selection;
      if ((input.reserve_mode ?? "stock") === "on_order") {
        if (hasOriginVersion) invalid();
      } else if (origin) {
        if (origin.state !== "selected" || origin.snapshot.organization_id !== input.organization_id
            || origin.snapshot.sku_id !== expectedItem?.sku_id
            || units(origin.snapshot.qty) !== units(lineQty)
            || line.origin_selection_version !== 1
            || line.origin_selection_digest !== origin.selection_digest) invalid();
      } else if (hasOriginVersion) invalid();
    }
    if ("unit_price_net" in price) {
      if (["gross_unit", "catalog_price_version", "algorithm", "vat_basis", "catalog_price_selected_on"].some(key => Object.hasOwn(line, key))
        || !decimal(line.price) || line.price !== exact(price.unit_price_net) || line.vat_rate !== exact(price.vat_rate)) invalid();
      const quantity = catalogCents(line.qty, true), unit = catalogCents(line.price), rate = catalogCents(line.vat_rate);
      if (rate > 10000n) invalid();
      const net = halfUp(quantity * unit, 100n), tax = halfUp(net * rate, 10000n);
      if (catalogCents(line.net) !== net || catalogCents(line.tax) !== tax || catalogCents(line.total) !== net + tax) invalid();
    } else {
      if (!("catalog_price_version_id" in price) || Object.hasOwn(line, "price") || Object.hasOwn(line, "unit_price_net")
        || !id(line.sku_id) || !decimal(line.gross_unit) || !obj(line.catalog_price_version)
        || line.algorithm !== CATALOG_ALGORITHM || typeof line.vat_basis !== "string" || !line.vat_basis.trim() || line.vat_basis.length > 1000) invalid();
      const version = line.catalog_price_version;
      if (Object.keys(version).sort().join(",") !== "content_digest,currency,effective_from,id,organization_id,revision,sku_id,source_evidence"
        || version.id !== price.catalog_price_version_id || version.content_digest !== price.catalog_price_digest
        || !hash(version.content_digest) || !id(version.id) || !id(version.revision) || version.organization_id !== input.organization_id
        || version.sku_id !== line.sku_id || !id(version.sku_id) || version.currency !== input.currency
        || !isoDate(version.effective_from) || version.effective_from > input.document_date
        || typeof version.source_evidence !== "string" || !version.source_evidence.trim() || version.source_evidence.length > 1000) invalid();
      const quantity = catalogCents(line.qty, true);
      const grossUnit = catalogCents(line.gross_unit, true);
      const rate = catalogCents(line.vat_rate);
      if (rate > 10000n) invalid();
      const gross = halfUp(quantity * grossUnit, 100n);
      if (gross >= MAX_CENTS) invalid();
      const net = halfUp(gross * 10000n, 10000n + rate);
      const tax = gross - net;
      if (catalogCents(line.net) !== net || catalogCents(line.tax) !== tax || catalogCents(line.total) !== gross) invalid();
      if (Object.hasOwn(line, "catalog_price_selected_on")
        && (!isoDate(line.catalog_price_selected_on) || line.catalog_price_selected_on < version.effective_from)) invalid();
    }
    invoiceAmount += catalogCents(line.total);
    if (invoiceAmount >= MAX_CENTS) invalid();
    seen.add(line.item_id);
  }
  if (catalogCents(value.amount) !== invoiceAmount) invalid();
  if ((value.reserve_mode ?? "stock") !== (input.reserve_mode ?? "stock")) invalid();
  if (input.reserve_mode === "on_order") {
    if (value.availability !== null) invalid();
    return value as InvoicePreview;
  }
  const availability = value.availability;
  if (!obj(availability) || availability.organization_id !== input.organization_id || availability.source !== "wms_physical" || !Array.isArray(availability.rows) || !obj(availability.basis_by_warehouse)) invalid();
  const pairs = new Set<string>();
  for (const row of availability.rows) {
    if (!obj(row) || typeof row.sku_code !== "string" || typeof row.warehouse !== "string" || !row.warehouse.trim() || !decimal(row.reserved)
      || !(row.physical === null || decimal(row.physical)) || !(row.free === null || decimal(row.free))
      || (row.prohibit_negative_stock !== undefined && typeof row.prohibit_negative_stock !== "boolean")) invalid();
    const pair = JSON.stringify([row.sku_code, row.warehouse]);
    if (pairs.has(pair)) invalid();
    pairs.add(pair);
    const basis = availability.basis_by_warehouse[row.warehouse];
    if (!obj(basis) || !(basis.version === null || hash(basis.version)) || !(basis.cutoff === null || id(basis.cutoff))) invalid();
  }
  return value as InvoicePreview;
}
export async function previewInvoice(
  dealId: string,
  input: InvoiceInput,
  documentId?: number,
  expectedItems?: readonly InvoiceItem[],
) {
  endpoint(dealId, documentId);
  requestPriceMode(input);
  return validatePreview(
    await request(`/api/sales/deals/${dealId}/invoice-preview`, JSON.stringify({ ...input, ...(documentId ? { document_id: documentId } : {}) })),
    dealId,
    input,
    documentId,
    expectedItems,
  );
}
export function allocationError(
  preview: Pick<InvoicePreview, "reserve_mode" | "availability" | "lines">,
  allocations: Allocation[],
  expectedItems?: readonly InvoiceItem[],
): string | null {
  if (preview.reserve_mode === "on_order") return allocations.length ? "Под заказ не допускает складских распределений." : null;
  if (!preview.availability) return "Нет подтверждённой доступности склада.";
  const used = new Map<string, bigint>();
  try {
    if (!allocations.length) return "Распределите все строки по складам.";
    if (expectedItems) {
      const itemById = new Map(expectedItems.map(item => [item.id, item]));
      for (const line of preview.lines) {
        const item = itemById.get(line.item_id);
        if (!item) return "Состав строк счёта изменился. Обновите предпросмотр.";
        const saved = item.origin_selection?.state === "selected" ? item.origin_selection.snapshot.warehouses : [];
        const actual = allocations.filter(allocation => allocation.line_no === line.line_no);
        if (saved.length) {
          if (actual.length !== saved.length) return `Строка ${line.line_no}: распределение не совпадает с сохранёнными партиями.`;
          const ordered = <T extends { warehouse: string }>(rows: readonly T[]) => [...rows].sort((a, b) => a.warehouse.localeCompare(b.warehouse));
          const actualShape = ordered(actual).map(row => ({
            warehouse: row.warehouse,
            qty: exact(row.qty),
            origin_slices: row.origin_slices,
          }));
          const expectedShape = ordered(saved).map(row => ({
            warehouse: row.warehouse,
            qty: exact(row.qty),
            origin_slices: row.origin_slices,
          }));
          if (JSON.stringify(actualShape) !== JSON.stringify(expectedShape)) {
            return `Строка ${line.line_no}: сохранённые партии изменились. Обновите позиции сделки.`;
          }
        } else if (actual.some(allocation => Object.hasOwn(allocation, "origin_slices"))) {
          return `Строка ${line.line_no}: источники есть только у позиций с сохранённым выбором партий.`;
        }
      }
    }
    const pairs = new Set<string>();
    for (const allocation of allocations) {
      const line = preview.lines.find(l => l.line_no === allocation.line_no);
      if (!line) return "Неизвестная строка счёта.";
      const row = preview.availability.rows.find(r => r.sku_code === line.sku_code && r.warehouse === allocation.warehouse);
      if (!row || row.free === null || row.physical === null) return "Выберите склад с известной доступностью из серверного просмотра.";
      const qty = units(allocation.qty);
      if (qty <= 0n) return "Количество распределения должно быть больше нуля.";
      const pair = JSON.stringify([allocation.line_no, allocation.warehouse]);
      if (pairs.has(pair)) return "Объедините повторное распределение одной строки на один склад.";
      pairs.add(pair);
      const stockKey = JSON.stringify([line.sku_code, allocation.warehouse]);
      used.set(stockKey, (used.get(stockKey) ?? 0n) + qty);
      const free = signedUnits(row.free);
      if (row.prohibit_negative_stock === false) {
        if (units(row.reserved) !== 0n) return "Нельзя разрешить отрицательный остаток, пока товар зарезервирован другими документами.";
      } else if (row.free.startsWith("-") || (used.get(stockKey) ?? 0n) > free) {
        return "Распределение превышает наблюдаемый свободный остаток.";
      }
    }
    for (const line of preview.lines) {
      if (allocations.filter(a => a.line_no === line.line_no).reduce((s, a) => s + units(a.qty), 0n) !== units(line.qty)) return `Распределите полностью строку ${line.line_no}.`;
    }
  } catch { return "Проверьте точные количества распределения."; }
  return null;
}
export function prepareCommand(
  dealId: string,
  documentId: number | undefined,
  input: InvoiceInput,
  preview: InvoicePreview,
  allocations: Allocation[],
  evidence: string,
  expectedItems?: readonly InvoiceItem[],
): PendingInvoice {
  validatePreview(preview, dealId, input, documentId, expectedItems);
  const { fixed_payment_term: requestedTerm, ...originalInput } = input;
  const term = requestedTerm ?? preview.fixed_payment_term;
  const commandInput = term == null ? originalInput : { ...originalInput, fixed_payment_term: normalizedPaymentTerm(term) };
  if ((input.reserve_mode ?? "stock") !== (preview.reserve_mode ?? "stock")) invalid();
  if (input.reserve_mode === "on_order") {
    if (allocations.length || preview.availability !== null) invalid();
    const command: InvoiceCommand = { ...commandInput, pricing: input.pricing.map(p => ({ ...p })), request_key: crypto.randomUUID(),
      expected_document_version: preview.document_version, expected_basis_digest: preview.basis_digest, allocations: [], unreserved_confirmed: true };
    return { dealId, documentId, endpoint: endpoint(dealId, documentId), command, body: JSON.stringify({ ...(!documentId ? { kind: "invoice" } : {}), ...command }) };
  }
  const error = allocationError(preview, allocations, expectedItems);
  if (error || !evidence.trim()) throw new InvoiceError(error ?? "Укажите основание полноты журнала.");
  const command: InvoiceCommand = { ...commandInput, pricing: input.pricing.map(p => ({ ...p })), request_key: crypto.randomUUID(), expected_document_version: preview.document_version,
    expected_basis_digest: preview.basis_digest, allocations: allocations.map(a => ({ ...a, qty: exact(a.qty),
      ...(a.origin_slices ? { origin_slices: a.origin_slices.map(slice => ({ ...slice })) } : {}) })), evidence: evidence.trim(), journal_complete: true };
  return { dealId, documentId, endpoint: endpoint(dealId, documentId), command, body: JSON.stringify({ ...(!documentId ? { kind: "invoice" } : {}), ...command }) };
}
export async function issueInvoice(pending: PendingInvoice, options: { requireCurrentState?: boolean } = {}): Promise<InvoiceResult> {
  if (!obj(pending) || !obj(pending.command)) invalid();
  requestPriceMode(pending.command);
  if (pending.endpoint !== endpoint(pending.dealId, pending.documentId) || pending.body !== JSON.stringify({ ...(!pending.documentId ? { kind: "invoice" } : {}), ...pending.command })) invalid();
  const admission = beginInvoiceAdmission(pending.dealId);
  try {
    const key = pendingKey(pending.dealId), raw = JSON.stringify(pending);
    const snapshot = refreshInvoiceAdmission(admission);
    let saved: string | null;
    try { saved = sessionStorage.getItem(key); } catch { return storageFailure(); }
    if (saved === null || saved !== raw) storageFailure();
    assertInvoiceAdmissionAllowed(snapshot, { protocol: "v1", operation: "issuance",
      documentId: pending.documentId ?? null, action: "dispatch", key, ...(saved !== null ? { raw: saved } : {}) });
  const v = await request(pending.endpoint, pending.body, true);
  const expected = pending.command;
  const onOrder = expected.reserve_mode === "on_order";
  if (!obj(v) || v.status !== "issued" || v.organization_id !== expected.organization_id || v.document_version !== expected.expected_document_version || !hash(v.content_sha256) || (onOrder ? v.reservation_digest !== null : !hash(v.reservation_digest)) || typeof v.replayed !== "boolean"
    || !obj(v.document) || !id(v.document.id) || (pending.documentId !== undefined && v.document.id !== pending.documentId) || v.document.kind !== "invoice"
    || v.document.content_sha256 !== v.content_sha256 || v.document.version !== v.document_version || v.document.status !== "issued" || v.document.original_state !== "issued" || (v.document.reserve_mode ?? "stock") !== (expected.reserve_mode ?? "stock") || v.document.reserve_status !== (onOrder ? "unreserved" : "reserved") || typeof v.document.number !== "string" || typeof v.document.amount !== "number" || !Number.isFinite(v.document.amount) || v.document.amount < 0) {
    throw new InvoiceError("Ответ выпуска не совпадает с исходным запросом. Сохранён точный запрос для сверки/повтора.", undefined, true);
  }
  // DocumentOut has no deal_id: verify the returned original in the scoped list.
  let docs: unknown;
  try {
    docs = await request(`/api/sales/deals/${pending.dealId}/documents`);
  } catch (error) {
    throw new InvoiceError(options.requireCurrentState
      ? "Не удалось проверить текущее состояние документа сделки. Исходный запрос сохранён; повтор заблокирован."
      : "Выпуск ответил, но связь оригинала со сделкой пока не подтверждена. Повторите исходный запрос.",
    error instanceof InvoiceError ? error.status : undefined, true);
  }
  const issued = v.document;
  const matches = Array.isArray(docs) ? docs.filter(d => obj(d) && d.id === issued.id) : [];
  const scoped = matches[0];
  const sameOriginal = matches.length === 1 && obj(scoped) && scoped.kind === "invoice"
    && scoped.content_sha256 === v.content_sha256 && scoped.version === v.document_version
    && (scoped.reserve_mode ?? "stock") === (expected.reserve_mode ?? "stock");
  const sameCurrentState = !options.requireCurrentState || (sameOriginal && obj(scoped)
    && sameDocumentIdentity(scoped, issued as unknown as Record<string, unknown>, pending));
  if (!sameOriginal || !sameCurrentState) {
    throw new InvoiceError(options.requireCurrentState
      ? "Результат исходного запроса найден, но текущее состояние счёта или резерва изменилось. Запрос сохранён; выпуск заблокирован для сверки."
      : "Выпуск ответил, но связь оригинала со сделкой пока не подтверждена. Повторите исходный запрос.", undefined, true);
  }
    return v as InvoiceResult;
  } finally {
    releaseInvoiceAdmission(admission);
  }
}
const pendingKey = (dealId: string) => `erp-invoice-pending-v1:${dealId}`;
function pendingBody(pending: PendingInvoice): string {
  return JSON.stringify({ ...(!pending.documentId ? { kind: "invoice" } : {}), ...pending.command });
}
function validPending(pending: unknown): pending is PendingInvoice {
  if (!obj(pending) || !obj(pending.command) || typeof pending.dealId !== "string"
    || !/^[1-9]\d*$/.test(pending.dealId) || !Number.isSafeInteger(Number(pending.dealId))
    || (pending.documentId !== undefined && !id(pending.documentId))
    || typeof pending.body !== "string" || typeof pending.endpoint !== "string") return false;
  try {
    requestPriceMode(pending.command);
    return pending.endpoint === endpoint(pending.dealId, pending.documentId as number | undefined)
      && pending.body === pendingBody(pending as PendingInvoice);
  } catch { return false; }
}
function keysAre(value: Record<string, unknown>, keys: string[]): boolean {
  return Object.keys(value).sort().join(",") === [...keys].sort().join(",");
}
function sameDocumentIdentity(current: Record<string, unknown>, historical: Record<string, unknown>, pending: PendingInvoice): boolean {
  const expectedMode = pending.command.reserve_mode ?? "stock";
  return current.id === historical.id
    && current.id === (pending.documentId ?? historical.id)
    && current.kind === "invoice" && historical.kind === "invoice"
    && current.number === historical.number
    && current.status === "issued" && current.original_state === "issued"
    && current.version === historical.version && current.version === pending.command.expected_document_version
    && current.content_sha256 === historical.content_sha256
    && current.reserve_mode === expectedMode && historical.reserve_mode === expectedMode
    && current.reserve_status === historical.reserve_status
    && current.amount === historical.amount
    && (!Object.hasOwn(current, "organization_id") || current.organization_id === pending.command.organization_id)
    && (!Object.hasOwn(current, "deal_id") || current.deal_id === Number(pending.dealId));
}
function validateReconciledReceipt(value: unknown, pending: PendingInvoice): InvoiceResult {
  if (!obj(value) || !keysAre(value, ["status", "organization_id", "document_version", "content_sha256", "reservation_digest", "replayed", "document"])) invalid();
  const expected = pending.command, onOrder = expected.reserve_mode === "on_order";
  if (value.status !== "issued" || value.organization_id !== expected.organization_id
    || value.document_version !== expected.expected_document_version || !hash(value.content_sha256)
    || (onOrder ? value.reservation_digest !== null : !hash(value.reservation_digest))
    || value.replayed !== false || !obj(value.document)
    || !keysAre(value.document, ["id", "kind", "number", "status", "amount", "reserve_status", "reserve_mode", "version", "original_state", "content_sha256", "issued_at"])) invalid();
  const document = value.document;
  if (!id(document.id) || (pending.documentId !== undefined && document.id !== pending.documentId)
    || document.kind !== "invoice" || typeof document.number !== "string" || !document.number
    || document.status !== "issued" || document.original_state !== "issued"
    || document.version !== value.document_version || document.content_sha256 !== value.content_sha256
    || document.reserve_mode !== (expected.reserve_mode ?? "stock")
    || document.reserve_status !== (onOrder ? "unreserved" : "reserved")
    || typeof document.amount !== "number" || !Number.isFinite(document.amount) || document.amount < 0
    || typeof document.issued_at !== "string" || !document.issued_at) invalid();
  return value as unknown as InvoiceResult;
}
export type InvoiceReconciliation = { state: "not_observed" } | { state: "found"; result: InvoiceResult & { reconciled: true } };
export async function reconcileInvoice(pending: PendingInvoice): Promise<InvoiceReconciliation> {
  if (!validPending(pending)) invalid();
  const admission = beginInvoiceAdmission(pending.dealId);
  try {
  const key = pendingKey(pending.dealId), raw = JSON.stringify(pending);
  const snapshot = refreshInvoiceAdmission(admission);
  let saved: string | null;
  try { saved = sessionStorage.getItem(key); } catch { return storageFailure(); }
  if (saved !== null && saved !== raw) storageFailure();
  assertInvoiceAdmissionAllowed(snapshot, { protocol: "v1", operation: "issuance",
    documentId: pending.documentId ?? null, action: "reconcile", key, ...(saved !== null ? { raw: saved } : {}) });
  const documentId = pending.documentId ?? null;
  const responseValue = await request(`/api/sales/deals/${pending.dealId}/invoice-issuance/reconcile`, JSON.stringify({
    source: documentId === null ? "create" : "draft",
    document_id: documentId,
    command: pending.command,
  }));
  if (!obj(responseValue) || !keysAre(responseValue, ["state", "receipt", "current_document"])) invalid();
  if (responseValue.state === "not_observed") {
    if (responseValue.receipt !== null || responseValue.current_document !== null) invalid();
    return { state: "not_observed" };
  }
  if (responseValue.state !== "found") invalid();
  const receipt = validateReconciledReceipt(responseValue.receipt, pending);
  const currentValue = responseValue.current_document;
  if (!obj(currentValue) || !sameDocumentIdentity(currentValue, receipt.document as unknown as Record<string, unknown>, pending)) {
    throw new InvoiceError("Сверка нашла квитанцию, но текущий счёт изменился. Запрос сохранён; повторный выпуск заблокирован.", undefined, true);
  }
  const current = currentValue;
  let docs: unknown;
  try { docs = await request(`/api/sales/deals/${pending.dealId}/documents`); }
  catch (error) {
    throw new InvoiceError("Квитанция найдена, но актуальный список документов сделки не подтверждён. Запрос сохранён.",
      error instanceof InvoiceError ? error.status : undefined, true);
  }
  if (!Array.isArray(docs)) invalid();
  const matches = docs.filter(row => obj(row) && row.id === current.id);
  if (matches.length !== 1 || !sameDocumentIdentity(matches[0] as Record<string, unknown>, current, pending)) {
    throw new InvoiceError("Квитанция найдена, но текущий документ в сделке не совпадает. Запрос сохранён; повторный выпуск заблокирован.", undefined, true);
  }
  return { state: "found", result: { ...receipt, reconciled: true } };
  } finally {
    releaseInvoiceAdmission(admission);
  }
}
export function savePending(pending: PendingInvoice) {
  if (!obj(pending) || !obj(pending.command)) invalid();
  requestPriceMode(pending.command);
  const admission = beginInvoiceAdmission(pending.dealId);
  try {
    const key = pendingKey(pending.dealId), raw = JSON.stringify(pending);
    const snapshot = refreshInvoiceAdmission(admission);
    const before = sessionStorage.getItem(key);
    if (before !== null && before !== raw) storageFailure();
    assertInvoiceAdmissionAllowed(snapshot, { protocol: "v1", operation: "issuance",
      documentId: pending.documentId ?? null, action: "prepare", key, ...(before !== null ? { raw: before } : {}) });
    assertInvoiceAdmissionCurrent(admission);
    try {
      sessionStorage.setItem(key, raw);
      if (sessionStorage.getItem(key) !== raw) throw new Error("Storage readback mismatch");
    } catch { throw new InvoiceError("Не удалось сохранить исходный запрос в этой вкладке. Выпуск не отправлен."); }
  } finally { releaseInvoiceAdmission(admission); }
}
export function loadPending(dealId: string): PendingInvoice | null {
  const canonicalDeal = canonicalInvoiceDealId(dealId), admission = beginInvoiceAdmission(canonicalDeal);
  try {
    const key = pendingKey(dealId), snapshot = refreshInvoiceAdmission(admission);
    assertInvoiceAdmissionAllowed(snapshot, { protocol: "v1", operation: "issuance", documentId: null, action: "read", key });
    const raw = sessionStorage.getItem(key);
    if (!raw) return null;
    try {
      const value = JSON.parse(raw) as PendingInvoice;
      if (!obj(value) || value.dealId !== dealId || !obj(value.command) || !hash(value.command.expected_basis_digest)) invalid();
      requestPriceMode(value.command);
      if (value.command.fixed_payment_term != null) normalizedPaymentTerm(value.command.fixed_payment_term);
      if (value.endpoint !== endpoint(dealId, value.documentId)
        || value.body !== JSON.stringify({ ...(!value.documentId ? { kind: "invoice" } : {}), ...value.command })) invalid();
      return value;
    } catch {
      throw new InvoiceError("Сохранённый запрос повреждён. Проверьте историю счёта; новый выпуск заблокирован.");
    }
  } catch (error) {
    if (error instanceof InvoiceError) throw error;
    throw new InvoiceError("Сохранённый запрос повреждён. Проверьте историю счёта; новый выпуск заблокирован.");
  } finally { releaseInvoiceAdmission(admission); }
}
export function clearPending(dealId: string) {
  const admission = beginInvoiceAdmission(dealId);
  try {
    const key = pendingKey(dealId), snapshot = refreshInvoiceAdmission(admission);
    const before = sessionStorage.getItem(key);
    assertInvoiceAdmissionAllowed(snapshot, { protocol: "v1", operation: "issuance", documentId: null,
      action: "clear", key, ...(before !== null ? { raw: before } : {}) });
    if (before !== null) {
      assertInvoiceAdmissionCurrent(admission);
      sessionStorage.removeItem(key);
      if (sessionStorage.getItem(key) !== null) storageFailure();
    }
  } catch { storageFailure(); }
  finally { releaseInvoiceAdmission(admission); }
}
export function pendingMatchesStorage(pending: PendingInvoice): boolean {
  try { return sessionStorage.getItem(pendingKey(pending.dealId)) === JSON.stringify(pending); }
  catch { return false; }
}
export function clearPendingIfMatches(pending: PendingInvoice): boolean {
  if (!pendingMatchesStorage(pending)) return false;
  let admission: InvoiceAdmissionToken;
  try {
    admission = beginInvoiceAdmission(pending.dealId);
  } catch { return false; }
  try {
    const key = pendingKey(pending.dealId), raw = JSON.stringify(pending), snapshot = refreshInvoiceAdmission(admission);
    assertInvoiceAdmissionAllowed(snapshot, { protocol: "v1", operation: "issuance", documentId: pending.documentId ?? null,
      action: "clear", key, raw });
    if (sessionStorage.getItem(key) !== raw) return false;
    assertInvoiceAdmissionCurrent(admission);
    sessionStorage.removeItem(key);
    return sessionStorage.getItem(key) === null;
  } catch { return false; }
  finally { releaseInvoiceAdmission(admission); }
}

// Opt-in full360 protocol. Legacy transports and their pending keys stay separate.
export type InvoiceOwnerContextV2 = Readonly<{
  version: 2; expected_principal: string; organization_id: number; installation_revision: number;
  expected_deal_identity: DealCatalogPriceContextV2["deal_identity"];
}>;
export type InvoiceOwnerLease = Readonly<{
  context: InvoiceOwnerContextV2; key: string; nonce: number;
  isCurrent: () => boolean; canApplyResult: () => boolean; subscribe: (listener: () => void) => () => void;
}>;
export type InvoiceOwnerWitnessStore = Readonly<{ token: symbol }>;
const witnessStores = new WeakMap<InvoiceOwnerWitnessStore, Map<string, string>>();
export function createInvoiceOwnerWitnessStore(): InvoiceOwnerWitnessStore {
  const store = Object.freeze({ token: Symbol("invoice-owner-witness") });
  witnessStores.set(store, new Map()); return store;
}
type LeaseState = { valid: boolean; completed: boolean; external: () => boolean;
  listeners: Set<() => void>; witnesses: Map<string, string>;
  trustedV3: Map<string, Readonly<{ raw: string; generation: number }>> };
const leases = new WeakMap<InvoiceOwnerLease, LeaseState>();
let leaseSequence = 0;
const invoiceV3TrustGenerations = new Map<number, number>();
function invoiceV3TrustGeneration(dealId: number): number { return invoiceV3TrustGenerations.get(dealId) ?? 0; }
function revokeInvoiceV3TrustForDeal(dealId: number): void {
  invoiceV3TrustGenerations.set(dealId, invoiceV3TrustGeneration(dealId) + 1);
}
const pythonJson = (value: unknown): string => {
  if (value === null || typeof value === "boolean" || typeof value === "string") return JSON.stringify(value);
  if (typeof value === "number" && Number.isSafeInteger(value)) return String(value);
  if (Array.isArray(value)) return `[${value.map(pythonJson).join(", ")}]`;
  if (obj(value)) return `{${Object.keys(value).sort().map(key => `${JSON.stringify(key)}: ${pythonJson(value[key])}`).join(", ")}}`;
  throw new InvoiceError("Некорректные факты исходного запроса.");
};
const ownerFacts = (value: unknown): InvoiceOwnerContextV2 => {
  if (!obj(value) || !keysAre(value, ["version", "expected_principal", "organization_id", "installation_revision", "expected_deal_identity"])
    || value.version !== 2 || typeof value.expected_principal !== "string"
    || !/^app_user:[1-9][0-9]{0,9}$/.test(value.expected_principal)
    || value.expected_principal !== `app_user:${Number(value.expected_principal.slice(9))}`
    || Number(value.expected_principal.slice(9)) > 2147483647
    || !id(value.organization_id) || value.organization_id > 2147483647
    || !id(value.installation_revision) || value.installation_revision > 2147483647
    || !obj(value.expected_deal_identity)) invalid();
  const identity = value.expected_deal_identity;
  const fields = ["id", "crm_client_id", "crm_contact_id", "counterparty_id", "branch_id", "owner_id"];
  if (!keysAre(identity, fields) || !id(identity.id)
    || fields.some(field => field !== "id" && identity[field] !== null && !id(identity[field]))
    || fields.some(field => typeof identity[field] === "number" && (identity[field] as number) > 2147483647)) invalid();
  return Object.freeze({ ...value, expected_deal_identity: Object.freeze({ ...identity }) }) as InvoiceOwnerContextV2;
};
export function createInvoiceOwnerLease(context: DealCatalogPriceContextV2, current: () => boolean, store: InvoiceOwnerWitnessStore): InvoiceOwnerLease {
  const witnesses = witnessStores.get(store);
  if (!witnesses) throw new InvoiceError("Владелец журнала не подтверждён.");
  const facts = ownerFacts({ version: 2, expected_principal: context.current_principal,
    organization_id: context.organization_id, installation_revision: context.installation_revision,
    expected_deal_identity: context.deal_identity });
  const state: LeaseState = { valid: true, completed: false, external: current, listeners: new Set(), witnesses,
    trustedV3: new Map() };
  const lease: InvoiceOwnerLease = Object.freeze({ context: facts, key: pythonJson(facts), nonce: ++leaseSequence,
    isCurrent: () => state.valid && state.external(),
    canApplyResult: () => state.completed && state.external(),
    subscribe: (listener: () => void) => { state.listeners.add(listener); return () => { state.listeners.delete(listener); }; } });
  leases.set(lease, state); return lease;
}
export function invalidateInvoiceOwnerLease(lease: InvoiceOwnerLease | null): void {
  if (!lease) return;
  const state = leases.get(lease);
  if (!state) return;
  state.completed = false;
  if (!state.valid) return;
  state.valid = false; for (const listener of state.listeners) queueMicrotask(listener);
}
export function completeInvoiceOwnerLease(lease: InvoiceOwnerLease): boolean {
  const state = leases.get(lease), current = Boolean(state?.valid && state.external());
  if (state) { state.valid = false; state.completed = current; }
  return current;
}
export function assertInvoiceOwner(lease: InvoiceOwnerLease): void {
  if (!leases.has(lease) || !lease.isCurrent()) throw new InvoiceError("Контекст счёта изменился. Закройте окно и откройте его заново; исходные запросы сохранены.", undefined, true);
}
export async function invoiceOwnerRead<T>(lease: InvoiceOwnerLease, read: () => Promise<T>): Promise<T> {
  assertInvoiceOwner(lease); const result = await read(); assertInvoiceOwner(lease); return result;
}
export function verifyInvoiceV2Envelope(value: unknown, context: InvoiceOwnerContextV2): Record<string, unknown> {
  if (!obj(value) || value.version !== 2 || !obj(value.context)
    || !keysAre(value.context, ["current_principal", "organization_id", "installation_revision", "deal_identity"])
    || value.context.current_principal !== context.expected_principal
    || value.context.organization_id !== context.organization_id
    || value.context.installation_revision !== context.installation_revision
    || pythonJson(value.context.deal_identity) !== pythonJson(context.expected_deal_identity)) invalid();
  return value;
}
async function invoiceV2RequestInternal(lease: InvoiceOwnerLease, url: string, body?: string,
  mutation = false, allowV3Transport = false, timeoutMs = 15_000): Promise<unknown> {
  assertInvoiceOwner(lease);
  const deal = lease.context.expected_deal_identity.id, org = lease.context.organization_id;
  const allowedV2 = [`/api/sales/deals/${deal}/invoice-preview-v2`, `/api/sales/deals/${deal}/invoice-issuance-v2`,
    `/api/sales/deals/${deal}/invoice-issuance-v2/reconcile`, ...["ownership-preview-v2", "ownership-v2", "client-binding-preview-v2", "client-binding-v2"]
      .map(action => `/api/sales/organizations/${org}/deals/${deal}/${action}`)];
  const allowedV3 = allowV3Transport && [`/api/sales/deals/${deal}/invoice-issuance-v3`,
    `/api/sales/deals/${deal}/invoice-issuance-v3/reconcile`].includes(url);
  const allowed = body === undefined ? url === `/api/sales/deals/${deal}/documents`
    : allowedV2.includes(url) || allowedV3;
  if (!allowed) invalid();
  const controller = new AbortController(); let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([ (async () => {
      assertInvoiceOwner(lease);
      const response = await fetch(url, { method: body === undefined ? "GET" : "POST", body,
        headers: body === undefined ? undefined : { "Content-Type": "application/json" },
        credentials: "same-origin", redirect: "error", cache: "no-store", signal: controller.signal });
      const raw = await response.text();
      if (response.redirected || body !== undefined && !response.headers.get("cache-control")?.includes("no-store")) throw new InvoiceError("Приватный ответ не подтверждён.", undefined, mutation);
      let value: unknown;
      try { value = JSON.parse(raw); } catch { throw new InvoiceError("Некорректный ответ. Исходный запрос сохранён для сверки.", response.ok ? undefined : response.status, mutation); }
      if (!response.ok) {
        const fieldsMessage = response.status === 422 ? invoiceDealFieldsMessage(value) : undefined;
        const detail = obj(value) && typeof value.detail === "string"
          ? value.detail : "Операция не подтверждена; проверьте исходный контекст.";
        throw new InvoiceError(fieldsMessage ?? `${response.status}: ${detail}`,
          response.status, mutation && (response.status === 408 || response.status >= 500));
      }
      return value;
    })(), new Promise<never>((_resolve, reject) => { timer = setTimeout(() => {
      controller.abort(); reject(new InvoiceError("Время ожидания истекло. Исходный запрос сохранён для сверки.", 408, mutation));
    }, timeoutMs); }) ]);
  } catch (error) {
    if (error instanceof InvoiceError) throw error;
    throw new InvoiceError("Ответ не получен. Исходный запрос сохранён; автоматического повтора нет.", undefined, mutation);
  } finally { if (timer) clearTimeout(timer); }
}

type InvoiceV3PreflightDeadline = { readonly expiresAt: number; expired: boolean };
const INVOICE_V3_PREFLIGHT_TIMEOUT_MS = 15_000;
function preflightRemaining(deadline: InvoiceV3PreflightDeadline): number {
  if (deadline.expired) storageFailure();
  const remaining = deadline.expiresAt - performance.now();
  if (remaining <= 0) {
    deadline.expired = true;
    throw new InvoiceError("Время ожидания сверки истекло. Исходный запрос сохранён; новая отправка заблокирована.", 408, true);
  }
  return remaining;
}
async function preflightAwait<T>(start: () => Promise<T>, deadline: InvoiceV3PreflightDeadline): Promise<T> {
  const remaining = preflightRemaining(deadline);
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    const value = start();
    return await Promise.race([value, new Promise<never>((_resolve, reject) => {
      timer = setTimeout(() => {
        deadline.expired = true;
        reject(new InvoiceError("Время ожидания сверки истекло. Исходный запрос сохранён; новая отправка заблокирована.", 408, true));
      }, remaining);
    })]);
  } finally { if (timer) clearTimeout(timer); }
}
function assertInvoiceV3PreflightCurrent(admission: InvoiceAdmissionToken, deadline: InvoiceV3PreflightDeadline): void {
  preflightRemaining(deadline);
  assertInvoiceAdmissionCurrent(admission);
}

export async function invoiceV2Request(lease: InvoiceOwnerLease, url: string, body?: string, mutation = false): Promise<unknown> {
  const deal = lease.context.expected_deal_identity.id, organization = lease.context.organization_id;
  const publicPreviewUrls = [
    `/api/sales/deals/${deal}/invoice-preview-v2`,
    `/api/sales/organizations/${organization}/deals/${deal}/ownership-preview-v2`,
    `/api/sales/organizations/${organization}/deals/${deal}/client-binding-preview-v2`,
  ];
  const publicRead = body === undefined && url === `/api/sales/deals/${deal}/documents`;
  const publicPreview = body !== undefined && publicPreviewUrls.includes(url);
  if (!publicRead && !publicPreview) invalid();
  return invoiceV2RequestInternal(lease, url, body, mutation);
}
export type InvoiceV2Operation = "issuance" | "ownership" | "client";
export type FrozenInvoiceV2Request = Readonly<{ context: InvoiceOwnerContextV2; operation: InvoiceV2Operation;
  dealId: string; documentId: number | null; endpoint: string; body: string; requestHash: string | null }>;
export type InvoiceV2Journal = Readonly<{ version: 2; request: FrozenInvoiceV2Request;
  phase: "prepared" | "dispatched" | "unknown" | "confirmed" | "rejected"; result: unknown | null }>;
const JOURNAL_V2 = "erp-invoice-owned-v2:";
const flightsV2 = new Map<string, object>();
const preparingV2 = new Set<string>();
// The persistent workflow provider owns this witness beyond an individual root.
// It is deliberately not a cross-reload/backend namespace.
function ownerWitness(lease: InvoiceOwnerLease): Map<string, string> {
  const state = leases.get(lease); if (!state) return storageFailure(); return state.witnesses;
}
function strictEndpoint(context: InvoiceOwnerContextV2, operation: InvoiceV2Operation) {
  const deal = context.expected_deal_identity.id;
  return operation === "issuance" ? `/api/sales/deals/${deal}/invoice-issuance-v2`
    : `/api/sales/organizations/${context.organization_id}/deals/${deal}/${operation === "ownership" ? "ownership-v2" : "client-binding-v2"}`;
}
function journalKey(request: FrozenInvoiceV2Request) {
  return `${JOURNAL_V2}${request.dealId}:${request.operation}:${request.documentId ?? "new"}:${encodeURIComponent(pythonJson(request.context))}`;
}
export function frozenInvoiceV2Request(lease: InvoiceOwnerLease, operation: InvoiceV2Operation, payload: Record<string, unknown>, documentId: number | null = null, requestHash: string | null = null): FrozenInvoiceV2Request {
  assertInvoiceOwner(lease);
  return validateFrozenV2({ context: lease.context, operation, dealId: String(lease.context.expected_deal_identity.id), documentId,
    endpoint: strictEndpoint(lease.context, operation), body: JSON.stringify({ ...payload, context: lease.context }), requestHash });
}
function validateFrozenV2(value: unknown): FrozenInvoiceV2Request {
  if (!obj(value) || !keysAre(value, ["context", "operation", "dealId", "documentId", "endpoint", "body", "requestHash"])
    || !["issuance", "ownership", "client"].includes(String(value.operation))
    || typeof value.body !== "string" || value.documentId !== null && !id(value.documentId)) invalid();
  const context = ownerFacts(value.context), operation = value.operation as InvoiceV2Operation;
  if (value.dealId !== String(context.expected_deal_identity.id) || value.endpoint !== strictEndpoint(context, operation)
    || (operation === "issuance" ? !hash(value.requestHash) : value.requestHash !== null || value.documentId !== null)) invalid();
  let body: unknown; try { body = JSON.parse(value.body); } catch { invalid(); }
  if (!obj(body) || pythonJson(body.context) !== pythonJson(context)) invalid();
  if (operation === "issuance" && (!keysAre(body, ["context", "source", "document_id", "command"])
    || body.document_id !== value.documentId || body.source !== (value.documentId === null ? "create" : "draft") || !obj(body.command))) invalid();
  if (operation === "issuance") {
    const command = body.command as Record<string, unknown>;
    const required = ["organization_id", "currency", "document_date", "valid_until", "pricing", "pricing_evidence", "request_key", "expected_document_version", "expected_basis_digest", "allocations"];
    const optional = ["reserve_mode", "evidence", "journal_complete", "unreserved_confirmed", "fixed_payment_term"];
    if (command.fixed_payment_term != null) normalizedPaymentTerm(command.fixed_payment_term);
    if (required.some(key => !Object.hasOwn(command, key)) || Object.keys(command).some(key => !required.includes(key) && !optional.includes(key))
      || command.organization_id !== context.organization_id || typeof command.currency !== "string" || command.currency.length !== 3 || !/^[A-Z]{3}$/.test(command.currency)
      || !isoDate(command.document_date) || !isoDate(command.valid_until) || command.valid_until < command.document_date
      || typeof command.pricing_evidence !== "string" || !command.pricing_evidence.trim()
      || typeof command.request_key !== "string" || command.request_key.length < 8 || command.request_key.length > 64
      || !id(command.expected_document_version) || !hash(command.expected_basis_digest) || !Array.isArray(command.allocations)
      || command.allocations.length > 1000) invalid();
    requestPriceMode(command);
    if ((command.reserve_mode ?? "stock") === "on_order") {
      if (command.allocations.length || command.evidence != null || command.journal_complete != null || command.unreserved_confirmed !== true) invalid();
    } else if ((command.reserve_mode ?? "stock") !== "stock" || !command.allocations.length
      || typeof command.evidence !== "string" || !command.evidence.trim() || command.journal_complete !== true || command.unreserved_confirmed === true) invalid();
    for (const row of command.allocations) {
      if (!obj(row) || !id(row.line_no) || typeof row.warehouse !== "string" || !row.warehouse.trim()
        || typeof row.qty !== "string" || exact(row.qty) !== row.qty || units(row.qty) <= 0n
        || Object.keys(row).some(key => !["line_no", "warehouse", "qty", "origin_slices"].includes(key))) invalid();
      if (Object.hasOwn(row, "origin_slices") && (!Array.isArray(row.origin_slices) || !row.origin_slices.length
        || row.origin_slices.some(slice => !obj(slice) || !keysAre(slice, ["source_movement_id", "receipt_line_id", "qty"])
          || !id(slice.source_movement_id) || !id(slice.receipt_line_id) || typeof slice.qty !== "string" || exact(slice.qty) !== slice.qty || units(slice.qty) <= 0n))) invalid();
    }
  }
  return Object.freeze({ ...value, context }) as FrozenInvoiceV2Request;
}
function parseJournal(raw: string, key: string): InvoiceV2Journal {
  let value: unknown; try { value = JSON.parse(raw); } catch { invalid(); }
  if (!obj(value) || !keysAre(value, ["version", "request", "phase", "result"]) || value.version !== 2
    || !["prepared", "dispatched", "unknown", "confirmed", "rejected"].includes(String(value.phase))) invalid();
  const request = validateFrozenV2(value.request);
  if (journalKey(request) !== key || value.phase !== "confirmed" && value.result !== null) invalid();
  return Object.freeze({ ...value, request }) as InvoiceV2Journal;
}
function storageFailure(): never { throw new InvoiceError("Исходный запрос изменился или хранилище недоступно. Новая отправка заблокирована.", undefined, true); }
export function loadInvoiceV2Journal(lease: InvoiceOwnerLease, operation: InvoiceV2Operation, documentId: number | null = null): InvoiceV2Journal | null {
  const admission = beginInvoiceAdmission(lease.context.expected_deal_identity.id, lease);
  try {
  assertInvoiceOwner(lease);
  const snapshot = refreshInvoiceAdmission(admission);
  assertInvoiceAdmissionAllowed(snapshot, { protocol: "v2", operation, documentId, action: "read", contextKey: lease.key });
  const unresolvedWitnessV2 = ownerWitness(lease);
  try {
    const deal = lease.context.expected_deal_identity.id;
    // Presence only. Principal-less v1 content is never parsed, exposed or removed here.
    if (sessionStorage.getItem(`erp-invoice-pending-v1:${deal}`) !== null || sessionStorage.getItem(`erp-deal-ownership-pending-v1:${deal}`) !== null) storageFailure();
    for (const [key, expected] of unresolvedWitnessV2) {
      if (key.startsWith(`${JOURNAL_V2}${deal}:`) && sessionStorage.getItem(key) !== expected) storageFailure();
    }
    let found: InvoiceV2Journal | null = null;
    for (let index = 0; index < sessionStorage.length; index++) {
      const key = sessionStorage.key(index);
      if (!key?.startsWith(`${JOURNAL_V2}${deal}:`)) continue;
      const raw = sessionStorage.getItem(key); if (raw === null) storageFailure();
      const row = parseJournal(raw, key), sameContext = pythonJson(row.request.context) === lease.key;
      if (row.phase !== "rejected") unresolvedWitnessV2.set(key, raw);
      const sameTarget = row.request.operation === operation && row.request.documentId === documentId;
      if (row.phase === "rejected") continue;
      if (sameTarget && sameContext) { if (found) storageFailure(); found = row; continue; }
      const unresolved = row.phase !== "confirmed";
      if (unresolved && row.request.operation === operation || sameTarget && operation === "issuance") storageFailure();
    }
    return found;
  } catch (error) { if (error instanceof InvoiceError) throw error; return storageFailure(); }
  } finally { releaseInvoiceAdmission(admission); }
}
function journalCas(admission: InvoiceAdmissionToken, lease: InvoiceOwnerLease, request: FrozenInvoiceV2Request,
  before: string | null, next: InvoiceV2Journal, action: InvoiceAdmissionIntent["action"], allowStaleLease = false): void {
  if (pythonJson(request.context) !== lease.key) storageFailure();
  const snapshot = allowStaleLease
    ? readInvoiceAdmissionSnapshot(admission.dealId, lease)
    : refreshInvoiceAdmission(admission);
  const key = journalKey(request), raw = JSON.stringify(next);
  const intent: InvoiceAdmissionIntent = { protocol: "v2", operation: request.operation,
    documentId: request.documentId, action, contextKey: lease.key, key, ...(before !== null ? { raw: before } : {}) };
  writeInvoiceAdmissionValue(admission, snapshot, intent, key, before, raw, "v2", allowStaleLease);
}
function saveInvoiceV2JournalAdmitted(admission: InvoiceAdmissionToken, lease: InvoiceOwnerLease,
  requestValue: FrozenInvoiceV2Request): InvoiceV2Journal {
  assertInvoiceAdmissionCurrent(admission);
  const request = validateFrozenV2(requestValue);
  if (pythonJson(request.context) !== lease.key) storageFailure();
  const snapshot = refreshInvoiceAdmission(admission);
  const intent: InvoiceAdmissionIntent = { protocol: "v2", operation: request.operation,
    documentId: request.documentId, action: "prepare", contextKey: lease.key };
  assertInvoiceAdmissionAllowed(snapshot, intent);
  const key = journalKey(request); let before: string | null;
  try { before = sessionStorage.getItem(key); if (before !== null && parseJournal(before, key).phase !== "rejected") storageFailure(); }
  catch { return storageFailure(); }
  const row: InvoiceV2Journal = Object.freeze({ version: 2, request, phase: "prepared", result: null });
  journalCas(admission, lease, request, before, row, "prepare"); return row;
}
export function saveInvoiceV2Journal(lease: InvoiceOwnerLease, value: FrozenInvoiceV2Request): InvoiceV2Journal {
  const admission = beginInvoiceAdmission(lease.context.expected_deal_identity.id, lease);
  try { return saveInvoiceV2JournalAdmitted(admission, lease, value); }
  finally { releaseInvoiceAdmission(admission); }
}
function exactJournal(lease: InvoiceOwnerLease, request: FrozenInvoiceV2Request): { row: InvoiceV2Journal; raw: string } {
  const unresolvedWitnessV2 = ownerWitness(lease);
  try {
    const key = journalKey(request), raw = sessionStorage.getItem(key); if (raw === null) return storageFailure();
    if (unresolvedWitnessV2.has(key) && unresolvedWitnessV2.get(key) !== raw) return storageFailure();
    const row = parseJournal(raw, key);
    if (JSON.stringify(row.request) !== JSON.stringify(request)) return storageFailure();
    return { row, raw };
  } catch { return storageFailure(); }
}
export function matchingInvoiceV2Journal(lease: InvoiceOwnerLease, request: FrozenInvoiceV2Request): InvoiceV2Journal {
  const admission = beginInvoiceAdmission(lease.context.expected_deal_identity.id, lease);
  try {
    assertInvoiceOwner(lease);
    if (pythonJson(request.context) !== lease.key) storageFailure();
    const checked = validateFrozenV2(request), snapshot = refreshInvoiceAdmission(admission);
    const saved = exactJournal(lease, checked);
    assertInvoiceAdmissionAllowed(snapshot, { protocol: "v2", operation: checked.operation,
      documentId: checked.documentId, action: "read", contextKey: lease.key,
      key: journalKey(checked), raw: JSON.stringify(saved.row) });
    return saved.row;
  } finally { releaseInvoiceAdmission(admission); }
}
async function sendInvoiceV2JournalAdmitted<T>(admission: InvoiceAdmissionToken, lease: InvoiceOwnerLease,
  entry: InvoiceV2Journal, decode: (response: unknown) => T): Promise<T> {
  assertInvoiceOwner(lease); const request = validateFrozenV2(entry.request), key = journalKey(request);
  if (pythonJson(request.context) !== lease.key || flightsV2.has(key)) throw new InvoiceError("Исходный запрос уже выполняется.", undefined, true);
  const snapshot = refreshInvoiceAdmission(admission);
  const saved = exactJournal(lease, request);
  assertInvoiceAdmissionAllowed(snapshot, { protocol: "v2", operation: request.operation, documentId: request.documentId,
    action: "resume", contextKey: lease.key, key, raw: saved.raw });
  if (saved.row.phase === "confirmed" || saved.row.phase === "rejected") storageFailure();
  const wasUnknown = saved.row.phase !== "prepared", flight = {}; flightsV2.set(key, flight);
  let dispatched: string | null = null;
  try {
    assertInvoiceOwner(lease);
    const next: InvoiceV2Journal = { ...saved.row, phase: "dispatched", result: null };
    journalCas(admission, lease, request, saved.raw, next, "resume"); dispatched = JSON.stringify(next);
    const response = await invoiceV2RequestInternal(lease, request.endpoint, request.body, true);
    const result = decode(response);
    // Preserve the admitted A result even after A's lease expires. Never retarget B.
    journalCas(admission, lease, request, dispatched, { ...next, phase: "confirmed", result }, "resume", true);
    return result;
  } catch (error) {
    if (dispatched !== null) {
      const definite = !wasUnknown && error instanceof InvoiceError && error.status !== undefined
        && error.status < 500 && error.status !== 408 && !error.uncertain;
      journalCas(admission, lease, request, dispatched, { ...saved.row, phase: definite ? "rejected" : "unknown", result: null }, "resume", true);
    }
    throw error;
  } finally { if (flightsV2.get(key) === flight) flightsV2.delete(key); }
}
export async function sendInvoiceV2Journal<T>(lease: InvoiceOwnerLease, entry: InvoiceV2Journal, decode: (response: unknown) => T): Promise<T> {
  const request = validateFrozenV2(entry.request), admission = beginInvoiceAdmission(request.dealId, lease);
  try { return await sendInvoiceV2JournalAdmitted(admission, lease, entry, decode); }
  finally { releaseInvoiceAdmission(admission); }
}
function comparePythonText(left: string, right: string): number {
  const a = Array.from(left, char => char.codePointAt(0)!), b = Array.from(right, char => char.codePointAt(0)!);
  for (let index = 0; index < Math.min(a.length, b.length); index++) {
    if (a[index] !== b[index]) return a[index] - b[index];
  }
  return a.length - b.length;
}
async function invoiceRequestHash(request: FrozenInvoiceV2Request): Promise<string> {
  const body = JSON.parse(request.body), command = body.command as InvoiceCommand;
  requestPriceMode(command);
  const canonical: Record<string, unknown> = { ...command, reserve_mode: command.reserve_mode ?? "stock",
    evidence: command.evidence ?? null, journal_complete: command.journal_complete ?? null,
    unreserved_confirmed: command.unreserved_confirmed ?? false,
    pricing: [...command.pricing].sort((a, b) => a.item_id - b.item_id),
    allocations: [...command.allocations].sort((a, b) => a.line_no - b.line_no || comparePythonText(a.warehouse, b.warehouse)) };
  delete canonical.kind; delete canonical.document_id;
  if (command.fixed_payment_term == null) delete canonical.fixed_payment_term;
  else canonical.fixed_payment_term = normalizedPaymentTerm(command.fixed_payment_term);
  if (canonical.reserve_mode === "stock") { delete canonical.reserve_mode; delete canonical.unreserved_confirmed; }
  const raw = pythonJson({ operation: "erp_invoice_issue_v2", context: request.context,
    command: { operation: "erp_invoice_issue", deal_id: Number(request.dealId), document_id: request.documentId, ...canonical } });
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(raw));
  return [...new Uint8Array(digest)].map(value => value.toString(16).padStart(2, "0")).join("");
}
function legacyPendingView(request: FrozenInvoiceV2Request): PendingInvoice {
  return { dealId: request.dealId, documentId: request.documentId ?? undefined,
    endpoint: request.endpoint, body: request.body, command: JSON.parse(request.body).command as InvoiceCommand };
}
export function ownedInvoicePending(entry: InvoiceV2Journal): PendingInvoice {
  return legacyPendingView(validateFrozenV2(entry.request));
}
export async function prepareOwnedInvoice(lease: InvoiceOwnerLease, documentId: number | undefined, input: InvoiceInput,
  preview: InvoicePreview, allocations: Allocation[], evidence: string, items: readonly InvoiceItem[]): Promise<InvoiceV2Journal> {
  const dealId = lease.context.expected_deal_identity.id;
  const admission = beginInvoiceAdmission(dealId, lease);
  const preparationKey = `${lease.key}:${documentId ?? "new"}`;
  try {
    assertInvoiceOwner(lease);
    const initial = refreshInvoiceAdmission(admission);
    assertInvoiceAdmissionAllowed(initial, { protocol: "v2", operation: "issuance", documentId: documentId ?? null,
      action: "prepare", contextKey: lease.key });
    if (preparingV2.has(preparationKey)) throw new InvoiceError("Исходный запрос уже подготавливается.");
    preparingV2.add(preparationKey);
    const pending = prepareCommand(String(lease.context.expected_deal_identity.id), documentId, input, preview, allocations, evidence, items);
    let request = frozenInvoiceV2Request(lease, "issuance", { source: documentId === undefined ? "create" : "draft",
      document_id: documentId ?? null, command: pending.command }, documentId ?? null, "0".repeat(64));
    const requestHash = await invoiceRequestHash(request); assertInvoiceAdmissionCurrent(admission);
    request = Object.freeze({ ...request, requestHash });
    return saveInvoiceV2JournalAdmitted(admission, lease, request);
  } finally {
    preparingV2.delete(preparationKey);
    releaseInvoiceAdmission(admission);
  }
}
export async function previewOwnedInvoice(lease: InvoiceOwnerLease, input: InvoiceInput, documentId: number | undefined, items: readonly InvoiceItem[]): Promise<InvoicePreview> {
  assertInvoiceOwner(lease);
  const deal = lease.context.expected_deal_identity.id;
  const value = verifyInvoiceV2Envelope(await invoiceV2Request(lease, `/api/sales/deals/${deal}/invoice-preview-v2`,
    JSON.stringify({ context: lease.context, command: { ...input, document_id: documentId ?? null } })), lease.context);
  assertInvoiceOwner(lease);
  if (!keysAre(value, ["version", "context", "preview"])) invalid();
  return validatePreview(value.preview, String(deal), input, documentId, items);
}
async function checkInvoiceJournalHash(lease: InvoiceOwnerLease, entry: InvoiceV2Journal): Promise<FrozenInvoiceV2Request> {
  assertInvoiceOwner(lease); const request = validateFrozenV2(entry.request);
  if (request.operation !== "issuance" || pythonJson(request.context) !== lease.key
    || await invoiceRequestHash(request) !== request.requestHash) invalid();
  assertInvoiceOwner(lease); exactJournal(lease, request); return request;
}
function ownedIssueResult(value: unknown, request: FrozenInvoiceV2Request): InvoiceResult {
  const envelope = verifyInvoiceV2Envelope(value, request.context), pending = legacyPendingView(request);
  if (!keysAre(envelope, ["version", "context", "request_key", "request_hash", "result"])
    || envelope.request_key !== pending.command.request_key || envelope.request_hash !== request.requestHash || !obj(envelope.result)) invalid();
  const result = envelope.result, doc = result.document, expected = pending.command;
  if (result.status !== "issued" || result.organization_id !== expected.organization_id
    || result.document_version !== expected.expected_document_version || !hash(result.content_sha256)
    || typeof result.replayed !== "boolean" || (expected.reserve_mode === "on_order" ? result.reservation_digest !== null : !hash(result.reservation_digest))
    || !obj(doc) || !id(doc.id) || pending.documentId !== undefined && doc.id !== pending.documentId
    || doc.kind !== "invoice" || doc.status !== "issued" || doc.original_state !== "issued"
    || doc.content_sha256 !== result.content_sha256 || doc.version !== result.document_version
    || doc.reserve_mode !== (expected.reserve_mode ?? "stock") || doc.reserve_status !== (expected.reserve_mode === "on_order" ? "unreserved" : "reserved")
    || typeof doc.number !== "string" || typeof doc.amount !== "number" || !Number.isFinite(doc.amount) || doc.amount < 0) invalid();
  return result as unknown as InvoiceResult;
}
async function currentOwnedInvoice(lease: InvoiceOwnerLease, request: FrozenInvoiceV2Request, result: InvoiceResult): Promise<InvoiceResult> {
  assertInvoiceOwner(lease);
  const docs = await invoiceV2Request(lease, `/api/sales/deals/${request.dealId}/documents`);
  assertInvoiceOwner(lease);
  const matches = Array.isArray(docs) ? docs.filter(row => obj(row) && row.id === result.document.id) : [];
  if (matches.length !== 1 || !sameDocumentIdentity(matches[0] as Record<string, unknown>, result.document as unknown as Record<string, unknown>, legacyPendingView(request)))
    throw new InvoiceError("Результат сохранён, но актуальное состояние счёта требует сверки.", undefined, true);
  return result;
}
export async function issueOwnedInvoice(lease: InvoiceOwnerLease, entry: InvoiceV2Journal): Promise<InvoiceResult> {
  const requestValue = validateFrozenV2(entry.request), admission = beginInvoiceAdmission(requestValue.dealId, lease);
  try {
    const request = await checkInvoiceJournalHash(lease, entry);
    assertInvoiceAdmissionCurrent(admission);
    const result = await sendInvoiceV2JournalAdmitted(admission, lease, entry, value => ownedIssueResult(value, request));
    return await currentOwnedInvoice(lease, request, result);
  } finally { releaseInvoiceAdmission(admission); }
}
export async function reconcileOwnedInvoice(lease: InvoiceOwnerLease, entry: InvoiceV2Journal): Promise<InvoiceReconciliation> {
  const requestValue = validateFrozenV2(entry.request), admission = beginInvoiceAdmission(requestValue.dealId, lease);
  try {
  const request = await checkInvoiceJournalHash(lease, entry), pending = legacyPendingView(request);
  assertInvoiceAdmissionCurrent(admission);
  const snapshot = refreshInvoiceAdmission(admission), saved = exactJournal(lease, request);
  assertInvoiceAdmissionAllowed(snapshot, { protocol: "v2", operation: request.operation, documentId: request.documentId,
    action: "reconcile", contextKey: lease.key, key: journalKey(request), raw: saved.raw });
  const value = verifyInvoiceV2Envelope(await invoiceV2RequestInternal(lease,
    `/api/sales/deals/${request.dealId}/invoice-issuance-v2/reconcile`, request.body), request.context);
  if (!keysAre(value, ["version", "context", "request_key", "request_hash", "state", "receipt", "current_document"])
    || value.request_key !== pending.command.request_key || value.request_hash !== request.requestHash) invalid();
  if (value.state === "not_observed") {
    if (value.receipt !== null || value.current_document !== null) invalid();
    assertInvoiceOwner(lease); return { state: "not_observed" };
  }
  if (value.state !== "found") invalid();
  const receipt = validateReconciledReceipt(value.receipt, pending);
  journalCas(admission, lease, request, saved.raw, { ...saved.row, phase: "confirmed", result: receipt }, "reconcile", true);
  assertInvoiceOwner(lease);
  if (!obj(value.current_document) || !sameDocumentIdentity(value.current_document, receipt.document as unknown as Record<string, unknown>, pending))
    throw new InvoiceError("Квитанция сохранена; текущее состояние счёта изменилось.", undefined, true);
  const result = await currentOwnedInvoice(lease, request, receipt);
  return { state: "found", result: { ...result, reconciled: true } };
  } finally { releaseInvoiceAdmission(admission); }
}

// V3 wire preparation is deliberately pure: callers own transport, retry policy and storage.
export type InvoiceIssuanceV3FollowUp = Readonly<{ text: string; at: string }>;
export type InvoiceIssuanceV3Wire = Readonly<{
  version: 3; context: InvoiceOwnerContextV2; source: "create" | "draft"; document_id: number | null;
  command: Readonly<Record<string, unknown>>; follow_up: InvoiceIssuanceV3FollowUp | null;
}>;
export type FrozenInvoiceIssuanceV3 = Readonly<{
  wire: InvoiceIssuanceV3Wire; body: string; canonicalJson: string; requestKey: string; requestHash: string;
}>;
export type InvoiceIssuanceV3Document = Readonly<Record<string, unknown> & {
  id: number; kind: "invoice"; number: string; status: string; amount: number; reserve_status: string;
  reserve_mode: "stock" | "on_order" | null; version: number; original_state: string;
  content_sha256: string | null; issued_at: string | null; draft_edit_token: string; currency?: string;
}>;
export type InvoiceIssuanceV3Result = Readonly<{
  protocol_version: 3; document: InvoiceIssuanceV3Document; status: "issued"; organization_id: number;
  document_version: number; content_sha256: string; reservation_digest: string | null; replayed: boolean;
  follow_up: Readonly<{ state: "not_requested" | "applied" | "preserved"; requested: InvoiceIssuanceV3FollowUp | null }>;
}>;
export type InvoiceIssuanceV3Reconciliation =
  | Readonly<{ state: "not_observed"; receipt: null; current_document: null }>
  | Readonly<{ state: "found"; receipt: InvoiceIssuanceV3Result; current_document: InvoiceIssuanceV3Document }>;
export type InvoiceIssuanceV3Journal = Readonly<{
  version: 3; request: FrozenInvoiceIssuanceV3;
  phase: "prepared" | "dispatched" | "unknown" | "confirmed" | "rejected";
  result: InvoiceIssuanceV3Result | null;
}>;
export type InvoiceIssuanceRoute =
  | Readonly<{ kind: "fresh" }>
  | Readonly<{ kind: "exact_v2_issuance"; journal: InvoiceV2Journal }>
  | Readonly<{ kind: "exact_v3_issuance"; journal: InvoiceIssuanceV3Journal; trusted: boolean }>
  | Readonly<{ kind: "v2_replacement_preparation" }>
  | Readonly<{ kind: "v1_opaque_conflict" }>
  | Readonly<{ kind: "admission_conflict" }>
  | Readonly<{ kind: "foreign_or_corrupt_conflict" }>;
export class InvoiceIssuanceV3AckStorageError extends InvoiceError {
  constructor(readonly knownResult: InvoiceIssuanceV3Result) {
    super("Сервер подтвердил выпуск, но локальную квитанцию не удалось сохранить. Повторный выпуск заблокирован.", undefined, true);
    this.name = "InvoiceIssuanceV3AckStorageError";
  }
}
const JOURNAL_V3 = "erp-invoice-owned-v3:";

const V3_MAX_INT = 2_147_483_647;
function v3ScalarString(value: string): string {
  for (let i = 0; i < value.length; i++) {
    const code = value.charCodeAt(i);
    if (code >= 0xd800 && code <= 0xdbff) {
      const next = value.charCodeAt(i + 1);
      if (!(next >= 0xdc00 && next <= 0xdfff)) invalid();
      i++;
    } else if (code >= 0xdc00 && code <= 0xdfff) invalid();
  }
  return value;
}
function cloneV3Json(value: unknown, active = new Set<object>()): unknown {
  if (value === null || typeof value === "boolean") return value;
  if (typeof value === "string") return v3ScalarString(value);
  if (typeof value === "number") { if (!Number.isFinite(value)) invalid(); return value; }
  if (!value || typeof value !== "object" || active.has(value)) invalid();
  active.add(value);
  try {
    if (Array.isArray(value)) {
      if (Object.getPrototypeOf(value) !== Array.prototype) invalid();
      const keys = Reflect.ownKeys(value);
      if (keys.some(key => typeof key !== "string" || (key !== "length" && !/^(0|[1-9][0-9]*)$/.test(key)))) invalid();
      const result: unknown[] = [];
      for (let i = 0; i < value.length; i++) {
        const descriptor = Object.getOwnPropertyDescriptor(value, String(i));
        if (!descriptor || !("value" in descriptor) || !descriptor.enumerable) invalid();
        result.push(cloneV3Json(descriptor.value, active));
      }
      if (keys.length !== value.length + 1) invalid();
      return result;
    }
    const prototype = Object.getPrototypeOf(value);
    if (prototype !== Object.prototype && prototype !== null) invalid();
    const keys = Reflect.ownKeys(value);
    if (keys.some(key => typeof key !== "string")) invalid();
    const result: Record<string, unknown> = Object.create(null);
    for (const key of keys as string[]) {
      v3ScalarString(key);
      const descriptor = Object.getOwnPropertyDescriptor(value, key);
      if (!descriptor || !("value" in descriptor) || !descriptor.enumerable) invalid();
      result[key] = cloneV3Json(descriptor.value, active);
    }
    return result;
  } finally { active.delete(value); }
}
function freezeV3Tree<T>(value: T): T {
  if (value && typeof value === "object" && !Object.isFrozen(value)) {
    for (const key of Reflect.ownKeys(value as object)) {
      const child = (value as Record<PropertyKey, unknown>)[key];
      freezeV3Tree(child);
    }
    Object.freeze(value);
  }
  return value;
}
function v3Object(value: unknown, required: string[], optional: string[] = []): Record<string, unknown> {
  if (!obj(value) || Object.keys(value).some(key => !required.includes(key) && !optional.includes(key))
    || required.some(key => !Object.hasOwn(value, key))) invalid();
  return value;
}
function v3Integer(value: unknown, maximum = V3_MAX_INT): number {
  if (!Number.isSafeInteger(value) || (value as number) <= 0 || (value as number) > maximum) invalid();
  return value as number;
}
const V3_PYTHON_TRIM = /^[\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+|[\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+$/gu;
function v3Strip(value: string): string { return value.replace(V3_PYTHON_TRIM, ""); }
function v3Text(value: unknown, min: number, max: number, strip = false): string {
  if (typeof value !== "string") invalid();
  v3ScalarString(value);
  const normalized = strip ? v3Strip(value) : value;
  const length = [...normalized].length;
  if (length < min || length > max) invalid();
  return normalized;
}
export function paymentTermText(value: unknown): string {
  const term = normalizedPaymentTerm(value);
  return `Полная оплата не позднее ${term.due_on.split("-").reverse().join(".")}. Основание — ${term.basis}.`;
}
function normalizedPaymentTerm(value: unknown): FixedInvoicePaymentTerm {
  const term = v3Object(value, ["due_on", "basis"]);
  const due = v3IsoDate(term.due_on);
  if (due !== term.due_on) invalid();
  return { due_on: due, basis: v3Text(term.basis, 1, 200, true) };
}

function v3IsoDate(value: unknown): string {
  if (typeof value !== "string") invalid();
  const normalized = v3Strip(value);
  if (!/^[0-9]{4}-[0-9]{2}-[0-9]{2}$/.test(normalized)) invalid();
  const year = Number(normalized.slice(0, 4)), month = Number(normalized.slice(5, 7)), day = Number(normalized.slice(8, 10));
  const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
  const monthDays = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
  if (year < 1 || month < 1 || month > 12 || day < 1 || day > monthDays[month - 1]) invalid();
  return normalized;
}
const V3_PYTHON_SPACE = /[\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]/u;
function validateV3IssuedAt(value: unknown): string {
  if (typeof value !== "string") invalid();
  v3ScalarString(value);
  const match = /^([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.([0-9]{1,6}))?(?:Z|[+-]([0-9]{2}):([0-9]{2}))?$/.exec(value);
  if (!match || match[0] !== value) invalid();
  const year = Number(match[1]), month = Number(match[2]), day = Number(match[3]);
  const hour = Number(match[4]), minute = Number(match[5]), second = Number(match[6]);
  const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
  const monthDays = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
  const offsetHours = match[8] ? Number(match[8]) : 0, offsetMinutes = match[9] ? Number(match[9]) : 0;
  if (year < 1 || month < 1 || month > 12 || day < 1 || day > monthDays[month - 1]
    || hour > 23 || minute > 59 || second > 59 || offsetHours > 23 || offsetMinutes > 59) invalid();
  return value;
}
function normalizeV3Timestamp(value: unknown): string {
  if (typeof value !== "string") invalid();
  v3ScalarString(value);
  const match = /^([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.([0-9]{1,6}))?(Z|([+-])([0-9]{2}):([0-9]{2}))$/.exec(value);
  if (!match || match[0] !== value) invalid();
  const [, yearText, monthText, dayText, hourText, minuteText, secondText, fraction = "", , sign, offsetHourText, offsetMinuteText] = match;
  const year = Number(yearText), month = Number(monthText), day = Number(dayText);
  const hour = Number(hourText), minute = Number(minuteText), second = Number(secondText);
  const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
  const monthDays = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
  if (year < 1 || month < 1 || month > 12 || day < 1 || day > monthDays[month - 1]
    || hour > 23 || minute > 59 || second > 59) invalid();
  const offsetHours = offsetHourText ? Number(offsetHourText) : 0;
  const offsetMinutes = offsetMinuteText ? Number(offsetMinuteText) : 0;
  if (offsetHours > 23 || offsetMinutes > 59) invalid();
  const micros = Number(fraction.padEnd(6, "0") || "0");
  const local = new Date(0);
  local.setUTCFullYear(year, month - 1, day);
  local.setUTCHours(hour, minute, second, Math.floor(micros / 1000));
  if (local.getUTCFullYear() !== year || local.getUTCMonth() !== month - 1 || local.getUTCDate() !== day
    || local.getUTCHours() !== hour || local.getUTCMinutes() !== minute || local.getUTCSeconds() !== second) invalid();
  const offset = (offsetHours * 60 + offsetMinutes) * 60_000 * (sign === "+" ? 1 : -1);
  const utc = new Date(local.getTime() - offset);
  const utcYear = utc.getUTCFullYear();
  if (!Number.isFinite(utc.getTime()) || utcYear < 1 || utcYear > 9999) invalid();
  const whole = utc.toISOString().slice(0, 19);
  const utcMicros = utc.getUTCMilliseconds() * 1000 + micros % 1000;
  return `${whole}${utcMicros === 0 ? "" : `.${String(utcMicros).padStart(6, "0")}`}Z`;
}
function v3Money(value: unknown, maximum = 12, upperBound?: bigint): string {
  if (typeof value !== "string") invalid();
  const trimmed = v3Strip(value);
  if (!new RegExp(`^[0-9]{1,${maximum}}(?:\\.[0-9]{1,2})?$`).test(trimmed)) invalid();
  const normalized = exact(trimmed);
  if (upperBound !== undefined && units(normalized) > upperBound) invalid();
  return normalized;
}
function v3OriginSlice(value: unknown): Record<string, unknown> {
  const row = v3Object(value, ["source_movement_id", "receipt_line_id", "qty"]);
  const qty = row.qty;
  const quantityPattern = /^(?:0|[1-9][0-9]*)\.[0-9]{2}$/;
  if (typeof qty !== "string" || quantityPattern.exec(qty)?.[0] !== qty) invalid();
  const quantity = BigInt(qty.replace(".", ""));
  if (quantity <= 0n || quantity >= 100_000_000_000_000n) invalid();
  return { source_movement_id: v3Integer(row.source_movement_id), receipt_line_id: v3Integer(row.receipt_line_id), qty };
}
function v3Allocation(value: unknown): Record<string, unknown> {
  const row = v3Object(value, ["line_no", "warehouse", "qty"], ["origin_slices"]);
  const qty = v3Money(row.qty);
  if (units(qty) <= 0n) invalid();
  const result: Record<string, unknown> = {
    line_no: v3Integer(row.line_no), warehouse: v3Text(row.warehouse, 1, 128, true), qty,
  };
  if (Object.hasOwn(row, "origin_slices")) {
    if (!Array.isArray(row.origin_slices) || !row.origin_slices.length) invalid();
    result.origin_slices = row.origin_slices.map(v3OriginSlice);
  }
  return result;
}
function v3Price(value: unknown): Record<string, unknown> {
  if (!obj(value) || !id(value.item_id) || value.item_id > V3_MAX_INT) invalid();
  if (keysAre(value, ["item_id", "unit_price_net", "vat_rate"])) {
    const price = v3Money(value.unit_price_net), vat = v3Money(value.vat_rate, 12, 10_000n);
    return { item_id: value.item_id, unit_price_net: price, vat_rate: vat };
  }
  if (keysAre(value, ["item_id", "catalog_price_version_id", "catalog_price_digest"])) {
    const digest = typeof value.catalog_price_digest === "string" ? v3Strip(value.catalog_price_digest) : value.catalog_price_digest;
    if (!id(value.catalog_price_version_id) || value.catalog_price_version_id > V3_MAX_INT || !hash(digest)) invalid();
    return { item_id: value.item_id, catalog_price_version_id: value.catalog_price_version_id, catalog_price_digest: digest };
  }
  invalid();
}
function v3Command(value: unknown, organizationId: number): Record<string, unknown> {
  const fields = ["reserve_mode", "organization_id", "currency", "document_date", "valid_until", "document_id",
    "pricing", "pricing_evidence", "request_key", "expected_document_version", "expected_basis_digest", "allocations",
    "evidence", "journal_complete", "unreserved_confirmed", "fixed_payment_term"];
  const row = v3Object(value, ["organization_id", "currency", "document_date", "valid_until", "pricing",
    "pricing_evidence", "request_key", "expected_document_version", "expected_basis_digest", "allocations"],
    fields.filter(key => !["organization_id", "currency", "document_date", "valid_until", "pricing", "pricing_evidence",
      "request_key", "expected_document_version", "expected_basis_digest", "allocations"].includes(key)));
  if (Object.hasOwn(row, "document_id") && row.document_id !== null) invalid();
  const mode = row.reserve_mode === undefined ? "stock" : v3Text(row.reserve_mode, 1, 16, true);
  if (mode !== "stock" && mode !== "on_order") invalid();
  const currency = v3Text(row.currency, 3, 3, true);
  if (!/^[A-Z]{3}$/.test(currency)) invalid();
  const documentDate = v3IsoDate(row.document_date), validUntil = v3IsoDate(row.valid_until);
  if (validUntil < documentDate) invalid();
  const pricingEvidence = v3Text(row.pricing_evidence, 1, 1000, true);
  if (!Array.isArray(row.pricing) || !row.pricing.length || row.pricing.length > 1000) invalid();
  const pricing = row.pricing.map(v3Price);
  if (new Set(pricing.map(price => price.item_id)).size !== pricing.length) invalid();
  const requestKey = v3Text(row.request_key, 8, 64, true);
  const expectedVersion = v3Integer(row.expected_document_version, Number.MAX_SAFE_INTEGER);
  const basisDigest = typeof row.expected_basis_digest === "string" ? v3Strip(row.expected_basis_digest) : row.expected_basis_digest;
  if (!hash(basisDigest) || !Array.isArray(row.allocations) || row.allocations.length > 1000) invalid();
  const allocations = row.allocations.map(v3Allocation);
  const evidence = row.evidence === undefined || row.evidence === null ? null : v3Text(row.evidence, 1, 1000, true);
  const journal = row.journal_complete === undefined || row.journal_complete === null ? null : row.journal_complete;
  const unreserved = row.unreserved_confirmed === undefined ? false : row.unreserved_confirmed;
  if (typeof journal !== "boolean" && journal !== null || typeof unreserved !== "boolean") invalid();
  if (mode === "stock") {
    if (!allocations.length || evidence === null || journal === null || unreserved) invalid();
  } else if (allocations.length || evidence !== null || journal !== null || !unreserved) invalid();
  const command: Record<string, unknown> = {
    reserve_mode: mode, organization_id: v3Integer(row.organization_id), currency, document_date: documentDate,
    ...(row.fixed_payment_term == null ? {} : { fixed_payment_term: normalizedPaymentTerm(row.fixed_payment_term) }),
    valid_until: validUntil, document_id: null, pricing, pricing_evidence: pricingEvidence, request_key: requestKey,
    expected_document_version: expectedVersion, expected_basis_digest: basisDigest, allocations,
    evidence, journal_complete: journal, unreserved_confirmed: unreserved,
  };
  if (command.organization_id !== organizationId) invalid();
  return command;
}
function v3FollowUp(value: unknown): InvoiceIssuanceV3FollowUp {
  const row = v3Object(value, ["text", "at"]);
  const text = v3Text(row.text, 1, 128);
  if (!text || [...text].every(char => V3_PYTHON_SPACE.test(char))) invalid();
  return Object.freeze({ text, at: normalizeV3Timestamp(row.at) });
}
function validateV3Input(value: unknown): { wire: InvoiceIssuanceV3Wire; canonical: Record<string, unknown> } {
  const input = v3Object(value, ["version", "context", "source", "document_id", "command"], ["follow_up"]);
  if (input.version !== 3) invalid();
  const context = ownerFacts(input.context);
  if (input.source !== "create" && input.source !== "draft") invalid();
  const documentId = input.document_id === null ? null : v3Integer(input.document_id);
  if ((input.source === "create") !== (documentId === null)) invalid();
  const command = v3Command(input.command, context.organization_id);
  const followUp = input.follow_up === undefined || input.follow_up === null ? null : v3FollowUp(input.follow_up);
  const wire: InvoiceIssuanceV3Wire = {
    version: 3 as const, context, source: input.source, document_id: documentId,
    command: command as Readonly<Record<string, unknown>>, follow_up: followUp,
  };
  const canonicalCommand: Record<string, unknown> = { ...command };
  delete canonicalCommand.document_id;
  if (command.reserve_mode === "stock") {
    delete canonicalCommand.reserve_mode;
    delete canonicalCommand.unreserved_confirmed;
  }
  canonicalCommand.pricing = [...command.pricing as Record<string, unknown>[]].sort((a, b) => Number(a.item_id) - Number(b.item_id));
  canonicalCommand.allocations = [...command.allocations as Record<string, unknown>[]].sort((a, b) =>
    Number(a.line_no) - Number(b.line_no) || comparePythonText(String(a.warehouse), String(b.warehouse)));
  return {
    wire,
    canonical: {
      operation: "erp_invoice_issue_v3", version: 3, context,
      source: input.source, document_id: documentId,
      command: {
        operation: "erp_invoice_issue", deal_id: context.expected_deal_identity.id,
        document_id: documentId, ...canonicalCommand,
      },
      follow_up: followUp,
    },
  };
}
export async function freezeInvoiceIssuanceV3Request(value: unknown): Promise<FrozenInvoiceIssuanceV3> {
  const detached = cloneV3Json(value);
  const parsed = validateV3Input(detached);
  const wire = freezeV3Tree(parsed.wire);
  const body = JSON.stringify(wire);
  const canonicalJson = pythonJson(parsed.canonical);
  const digestPromise = crypto.subtle.digest("SHA-256", new TextEncoder().encode(canonicalJson));
  const digest = await digestPromise;
  const requestHash = [...new Uint8Array(digest)].map(byte => byte.toString(16).padStart(2, "0")).join("");
  return Object.freeze({ wire, body, canonicalJson, requestKey: String(wire.command.request_key), requestHash });
}

function v3Document(value: unknown, expectedCurrency: unknown): InvoiceIssuanceV3Document {
  const fields = ["id", "kind", "number", "status", "onec_ref", "amount", "payment_terms", "delivery_terms",
    "valid_until", "reserve_status", "reserve_mode", "version", "supersedes_id", "superseded_by_id",
    "replacement_reason", "original_state", "content_sha256", "issued_at", "draft_edit_token"];
  const doc = v3Object(value, fields, ["currency"]);
  if (Object.hasOwn(doc, "currency") && doc.currency !== expectedCurrency) invalid();
  if (!id(doc.id) || doc.id > V3_MAX_INT || doc.kind !== "invoice" || typeof doc.number !== "string" || !doc.number
    || typeof doc.status !== "string" || typeof doc.amount !== "number" || !Number.isFinite(doc.amount) || doc.amount < 0
    || typeof doc.reserve_status !== "string" || (doc.reserve_mode !== null && doc.reserve_mode !== "stock" && doc.reserve_mode !== "on_order")
    || !id(doc.version) || doc.version > V3_MAX_INT || typeof doc.original_state !== "string"
    || doc.content_sha256 !== null && !hash(doc.content_sha256)
    || doc.issued_at === null
    || typeof doc.draft_edit_token !== "string" || !hash(doc.draft_edit_token)) invalid();
  for (const key of ["onec_ref", "payment_terms", "delivery_terms", "valid_until", "replacement_reason"]) {
    if (doc[key] !== null && typeof doc[key] !== "string") invalid();
  }
  if (doc.valid_until !== null) v3IsoDate(doc.valid_until);
  validateV3IssuedAt(doc.issued_at);
  for (const key of ["supersedes_id", "superseded_by_id"]) {
    if (doc[key] !== null && (!id(doc[key]) || Number(doc[key]) > V3_MAX_INT)) invalid();
  }
  return doc as unknown as InvoiceIssuanceV3Document;
}
function v3ResponseContext(value: unknown, request: FrozenInvoiceIssuanceV3): void {
  const context = v3Object(value, ["current_principal", "organization_id", "installation_revision", "deal_identity"]);
  if (context.current_principal !== request.wire.context.expected_principal
    || context.organization_id !== request.wire.context.organization_id
    || context.installation_revision !== request.wire.context.installation_revision
    || pythonJson(context.deal_identity) !== pythonJson(request.wire.context.expected_deal_identity)) invalid();
}
function v3Result(value: unknown, request: FrozenInvoiceIssuanceV3, historical: boolean): InvoiceIssuanceV3Result {
  const result = v3Object(value, ["protocol_version", "document", "status", "organization_id", "document_version",
    "content_sha256", "reservation_digest", "replayed", "follow_up"]);
  const command = request.wire.command;
  const onOrder = command.reserve_mode === "on_order";
  if (result.protocol_version !== 3 || result.status !== "issued" || result.organization_id !== request.wire.context.organization_id
    || result.document_version !== command.expected_document_version || !hash(result.content_sha256)
    || (onOrder ? result.reservation_digest !== null : !hash(result.reservation_digest))
    || typeof result.replayed !== "boolean" || (historical && result.replayed !== false)) invalid();
  const follow = v3Object(result.follow_up, ["state", "requested"]);
  const requested = request.wire.follow_up;
  if (follow.requested !== null && (!obj(follow.requested) || pythonJson(follow.requested) !== pythonJson(requested))) invalid();
  if (requested === null ? follow.state !== "not_requested" || follow.requested !== null
    : (follow.state !== "applied" && follow.state !== "preserved") || pythonJson(follow.requested) !== pythonJson(requested)) invalid();
  const document = v3Document(result.document, command.currency);
  if (document.status !== "issued" || document.original_state !== "issued"
    || document.id !== (request.wire.source === "draft" ? request.wire.document_id : document.id)
    || document.version !== result.document_version || document.content_sha256 !== result.content_sha256
    || document.reserve_mode !== (command.reserve_mode as string) || document.reserve_status !== (onOrder ? "unreserved" : "reserved")) invalid();
  return result as unknown as InvoiceIssuanceV3Result;
}
export function decodeInvoiceIssuanceV3Issue(value: unknown, request: FrozenInvoiceIssuanceV3): InvoiceIssuanceV3Result {
  const response = cloneV3Json(value);
  const envelope = v3Object(response, ["version", "context", "request_key", "request_hash", "result"]);
  if (envelope.version !== 3 || envelope.request_key !== request.requestKey || envelope.request_hash !== request.requestHash) invalid();
  v3ResponseContext(envelope.context, request);
  return freezeV3Tree(v3Result(envelope.result, request, false));
}
export function decodeInvoiceIssuanceV3Reconcile(value: unknown, request: FrozenInvoiceIssuanceV3): InvoiceIssuanceV3Reconciliation {
  const response = cloneV3Json(value);
  const envelope = v3Object(response, ["version", "context", "request_key", "request_hash", "state", "receipt", "current_document"]);
  if (envelope.version !== 3 || envelope.request_key !== request.requestKey || envelope.request_hash !== request.requestHash) invalid();
  v3ResponseContext(envelope.context, request);
  if (envelope.state === "not_observed") {
    if (envelope.receipt !== null || envelope.current_document !== null) invalid();
    return Object.freeze({ state: "not_observed", receipt: null, current_document: null });
  }
  if (envelope.state !== "found") invalid();
  const receipt = v3Result(envelope.receipt, request, true);
  const current = v3Document(envelope.current_document, request.wire.command.currency);
  if (current.id !== receipt.document.id || current.version !== receipt.document.version
    || current.content_sha256 !== receipt.document.content_sha256) invalid();
  return freezeV3Tree({ state: "found" as const, receipt, current_document: current });
}

type InvoiceAdmissionProtocol = "v1" | "v2" | "v3";
type InvoiceAdmissionOperation = InvoiceV2Operation;
type InvoiceAdmissionToken = Readonly<{ dealId: number; token: object; lease?: InvoiceOwnerLease }>;
type InvoiceAdmissionRecord =
  | Readonly<{ protocol: "v1"; key: string; raw: string; operation: "issuance" | "ownership" }>
  | Readonly<{ protocol: "v2"; key: string; raw: string; journal: InvoiceV2Journal }>
  | Readonly<{ protocol: "v3"; key: string; raw: string; journal: InvoiceIssuanceV3Journal; trusted: boolean }>;
type InvoiceAdmissionSnapshot = Readonly<{ dealId: number; records: readonly InvoiceAdmissionRecord[] }>;
type InvoiceAdmissionIntent = Readonly<{
  protocol: InvoiceAdmissionProtocol; operation: InvoiceAdmissionOperation; documentId: number | null;
  action: "prepare" | "read" | "resume" | "dispatch" | "reconcile" | "clear";
  contextKey?: string; key?: string; raw?: string;
}>;

const activeInvoiceAdmissions = new Map<number, object>();
const invoiceJournalWitnesses = new Map<string, Readonly<{ dealId: number; raw: string }>>();
const LEGACY_INVOICE_PREFIX = "erp-invoice-pending-v1:";
const LEGACY_OWNERSHIP_PREFIX = "erp-deal-ownership-pending-v1:";

function canonicalInvoiceDealId(value: unknown): number {
  if (typeof value === "number" && Number.isSafeInteger(value) && value > 0) return value;
  if (typeof value === "string" && /^[1-9][0-9]*$/.test(value)) {
    const parsed = Number(value);
    if (Number.isSafeInteger(parsed) && parsed > 0 && String(parsed) === value) return parsed;
  }
  return storageFailure();
}

function releaseInvoiceAdmission(admission: InvoiceAdmissionToken): void {
  if (activeInvoiceAdmissions.get(admission.dealId) === admission.token)
    activeInvoiceAdmissions.delete(admission.dealId);
}

function assertInvoiceAdmissionToken(admission: InvoiceAdmissionToken): void {
  if (activeInvoiceAdmissions.get(admission.dealId) !== admission.token) storageFailure();
}

function assertInvoiceAdmissionCurrent(admission: InvoiceAdmissionToken): void {
  assertInvoiceAdmissionToken(admission);
  if (admission.lease) assertInvoiceOwner(admission.lease);
}

function v3JournalKey(request: FrozenInvoiceIssuanceV3): string {
  const deal = request.wire.context.expected_deal_identity.id;
  const target = request.wire.document_id === null ? "new" : String(request.wire.document_id);
  return `${JOURNAL_V3}${deal}:${target}`;
}

function parseV3FrozenJournalRequest(value: unknown): FrozenInvoiceIssuanceV3 {
  if (!obj(value) || !keysAre(value, ["wire", "body", "canonicalJson", "requestKey", "requestHash"])
    || typeof value.body !== "string" || typeof value.canonicalJson !== "string"
    || typeof value.requestKey !== "string" || !hash(value.requestHash)) invalid();
  const input = cloneV3Json(value.wire);
  const parsed = validateV3Input(input);
  const requestKey = String(parsed.wire.command.request_key);
  if (value.requestKey !== requestKey || value.body !== JSON.stringify(parsed.wire)
    || value.canonicalJson !== pythonJson(parsed.canonical)) invalid();
  return Object.freeze({ wire: freezeV3Tree(parsed.wire), body: value.body,
    canonicalJson: value.canonicalJson, requestKey, requestHash: value.requestHash });
}

function parseV3Journal(raw: string, key: string): InvoiceIssuanceV3Journal {
  let value: unknown;
  try { value = JSON.parse(raw); } catch { return storageFailure(); }
  if (!obj(value) || !keysAre(value, ["version", "request", "phase", "result"]) || value.version !== 3
    || !["prepared", "dispatched", "unknown", "confirmed", "rejected"].includes(String(value.phase))) invalid();
  const request = parseV3FrozenJournalRequest(value.request);
  if (v3JournalKey(request) !== key || value.phase !== "confirmed" && value.result !== null) invalid();
  const result = value.phase === "confirmed" ? v3Result(value.result, request, false) : null;
  return Object.freeze({ version: 3, request, phase: value.phase as InvoiceIssuanceV3Journal["phase"], result });
}

function namespaceDealId(key: string, prefix: string): { dealId: number; tail: string } {
  const remainder = key.slice(prefix.length);
  const match = /^([1-9][0-9]*)(?::|$)/.exec(remainder);
  if (!match) return storageFailure();
  const dealId = Number(match[1]);
  if (!Number.isSafeInteger(dealId) || dealId <= 0) return storageFailure();
  return { dealId, tail: remainder.slice(match[1].length) };
}

function readInvoiceAdmissionSnapshot(dealId: number, lease?: InvoiceOwnerLease): InvoiceAdmissionSnapshot {
  const records: InvoiceAdmissionRecord[] = [];
  const seen = new Set<string>();
  const v2Prefix = JOURNAL_V2;
  const v3Prefix = JOURNAL_V3;
  const witness = (key: string, raw: string, protocol: InvoiceAdmissionProtocol) => {
    if (protocol === "v1") return null;
    const prior = invoiceJournalWitnesses.get(key);
    if (prior && (prior.dealId !== dealId || prior.raw !== raw)) storageFailure();
    if (protocol === "v2") {
      const row = parseJournal(raw, key);
      if (row.phase === "rejected") invoiceJournalWitnesses.delete(key);
      else invoiceJournalWitnesses.set(key, { dealId, raw });
      if (lease) {
        const perLease = ownerWitness(lease);
        if (perLease.has(key) && perLease.get(key) !== raw) storageFailure();
        if (row.phase === "rejected") perLease.delete(key); else perLease.set(key, raw);
      }
      return row;
    }
    const row = parseV3Journal(raw, key);
    invoiceJournalWitnesses.set(key, { dealId, raw });
    if (lease) {
      const perLease = ownerWitness(lease);
      if (perLease.has(key) && perLease.get(key) !== raw) storageFailure();
      perLease.set(key, raw);
    }
    return row;
  };
  const readKey = (key: string, prefix: string, protocol: InvoiceAdmissionProtocol) => {
    const parsed = namespaceDealId(key, prefix);
    if (parsed.dealId !== dealId) return;
    const raw = sessionStorage.getItem(key);
    if (raw === null) storageFailure();
    seen.add(key);
    const row = witness(key, raw, protocol);
    if (protocol === "v1") {
      records.push({ protocol: "v1", key, raw, operation: prefix === LEGACY_OWNERSHIP_PREFIX ? "ownership" : "issuance" });
    } else if (protocol === "v2") records.push({ protocol: "v2", key, raw, journal: row as InvoiceV2Journal });
    else {
      const state = lease ? leases.get(lease) : undefined;
      const trust = state?.trustedV3.get(key), generation = invoiceV3TrustGeneration(dealId);
      if (trust && trust.generation !== generation) state?.trustedV3.delete(key);
      else if (trust && trust.raw !== raw) {
        revokeInvoiceV3TrustForDeal(dealId);
        storageFailure();
      }
      records.push({ protocol: "v3", key, raw, journal: row as InvoiceIssuanceV3Journal,
        trusted: trust?.generation === generation && trust.raw === raw });
    }
  };

  try {
    const length = sessionStorage.length;
    for (let index = 0; index < length; index++) {
      const key = sessionStorage.key(index);
      if (key === null) storageFailure();
      if (key.startsWith(LEGACY_INVOICE_PREFIX)) readKey(key, LEGACY_INVOICE_PREFIX, "v1");
      else if (key.startsWith(LEGACY_OWNERSHIP_PREFIX)) readKey(key, LEGACY_OWNERSHIP_PREFIX, "v1");
      else if (key.startsWith(v2Prefix)) readKey(key, v2Prefix, "v2");
      else if (key.startsWith(v3Prefix)) readKey(key, v3Prefix, "v3");
      else if (key.startsWith("erp-invoice-owned-") || key.startsWith("erp-invoice-pending-")
        || key.startsWith("erp-deal-ownership-pending-")) {
        const family = key.startsWith("erp-deal-ownership-pending-") ? "erp-deal-ownership-pending-"
          : key.startsWith("erp-invoice-pending-") ? "erp-invoice-pending-" : "erp-invoice-owned-";
        const unknown = /^[^:]+:([1-9][0-9]*)(?::|$)/.exec(key.slice(family.length));
        if (!unknown || !Number.isSafeInteger(Number(unknown[1]))) storageFailure();
        if (Number(unknown[1]) === dealId) storageFailure();
      }
    }
    for (const [key, prior] of invoiceJournalWitnesses) {
      if (prior.dealId === dealId && !seen.has(key)) storageFailure();
    }
    if (lease) {
      for (const [key, raw] of ownerWitness(lease)) {
        if (!key.startsWith(`${JOURNAL_V2}${dealId}:`) && !key.startsWith(`${JOURNAL_V3}${dealId}:`)) continue;
        if (sessionStorage.getItem(key) !== raw) storageFailure();
      }
    }
    return Object.freeze({ dealId, records: Object.freeze(records) });
  } catch (error) {
    revokeInvoiceV3TrustForDeal(dealId);
    if (error instanceof InvoiceError) throw error;
    return storageFailure();
  }
}

function invoiceAdmissionSnapshotBytes(snapshot: InvoiceAdmissionSnapshot): string {
  const rows = snapshot.records.map(record => [record.protocol, record.key, record.raw] as const)
    .sort((left, right) => left[1] < right[1] ? -1 : left[1] > right[1] ? 1 : 0);
  return JSON.stringify(rows);
}

function acquireInvoiceAdmission(dealValue: unknown, lease?: InvoiceOwnerLease): InvoiceAdmissionToken {
  const dealId = canonicalInvoiceDealId(dealValue);
  if (activeInvoiceAdmissions.has(dealId)) throw new InvoiceError("Операция со счётом уже выполняется. Дождитесь результата.", undefined, true);
  const token = {};
  const admission: InvoiceAdmissionToken = Object.freeze({ dealId, token, ...(lease ? { lease } : {}) });
  activeInvoiceAdmissions.set(dealId, token);
  try {
    if (lease) assertInvoiceOwner(lease);
    return admission;
  } catch (error) {
    releaseInvoiceAdmission(admission);
    throw error;
  }
}

function beginInvoiceAdmission(dealValue: unknown, lease?: InvoiceOwnerLease): InvoiceAdmissionToken {
  const admission = acquireInvoiceAdmission(dealValue, lease);
  try {
    readInvoiceAdmissionSnapshot(admission.dealId, lease);
    return admission;
  } catch (error) {
    releaseInvoiceAdmission(admission);
    throw error;
  }
}

export type LegacyOwnershipAdmission = InvoiceAdmissionToken;
export type LegacyOwnershipAdmissionAction = "read" | "prepare" | "dispatch" | "clear";
function legacyOwnershipIntent(admission: LegacyOwnershipAdmission, action: LegacyOwnershipAdmissionAction,
  raw?: string): InvoiceAdmissionIntent {
  return { protocol: "v1", operation: "ownership", documentId: null, action,
    key: `${LEGACY_OWNERSHIP_PREFIX}${admission.dealId}`, ...(raw !== undefined ? { raw } : {}) };
}
export function beginLegacyOwnershipAdmission(dealId: string, action: LegacyOwnershipAdmissionAction,
  raw?: string): LegacyOwnershipAdmission {
  const numericDealId = canonicalInvoiceDealId(dealId);
  if (String(numericDealId) !== dealId) return storageFailure();
  const admission = beginInvoiceAdmission(numericDealId);
  try {
    assertInvoiceAdmissionAllowed(refreshInvoiceAdmission(admission), legacyOwnershipIntent(admission, action, raw));
    return admission;
  } catch (error) {
    releaseInvoiceAdmission(admission);
    throw error;
  }
}
export function checkLegacyOwnershipAdmission(admission: LegacyOwnershipAdmission,
  action: LegacyOwnershipAdmissionAction, raw?: string): void {
  assertInvoiceAdmissionAllowed(refreshInvoiceAdmission(admission), legacyOwnershipIntent(admission, action, raw));
}
export function endLegacyOwnershipAdmission(admission: LegacyOwnershipAdmission): void {
  releaseInvoiceAdmission(admission);
}

function refreshInvoiceAdmission(admission: InvoiceAdmissionToken): InvoiceAdmissionSnapshot {
  assertInvoiceAdmissionCurrent(admission);
  return readInvoiceAdmissionSnapshot(admission.dealId, admission.lease);
}

function exactAdmissionRecord(record: InvoiceAdmissionRecord, intent: InvoiceAdmissionIntent): boolean {
  return intent.key === record.key && intent.raw !== undefined && intent.raw === record.raw;
}

function v3OwnerContextKey(request: FrozenInvoiceIssuanceV3): string {
  const context = request.wire.context;
  return pythonJson({ version: 2, expected_principal: context.expected_principal,
    organization_id: context.organization_id, installation_revision: context.installation_revision,
    expected_deal_identity: context.expected_deal_identity });
}

function assertInvoiceAdmissionAllowed(snapshot: InvoiceAdmissionSnapshot, intent: InvoiceAdmissionIntent): void {
  for (const record of snapshot.records) {
    if (record.protocol === "v1") {
      const sameLegacyKey = intent.protocol === "v1" && intent.key === record.key
        && (intent.raw === undefined || intent.raw === record.raw);
      if (sameLegacyKey && ["prepare", "read", "resume", "dispatch", "reconcile", "clear"].includes(intent.action)) continue;
      storageFailure();
    }
    if (record.protocol === "v2") {
      const row = record.journal;
      if (row.phase === "rejected") continue;
      if (intent.protocol === "v2" && exactAdmissionRecord(record, intent)
        && ["read", "resume", "dispatch", "reconcile"].includes(intent.action)) continue;
      const sameTarget = row.request.operation === intent.operation
        && row.request.documentId === intent.documentId;
      const sameContext = intent.contextKey !== undefined
        && pythonJson(row.request.context) === intent.contextKey;
      if (intent.protocol === "v2" && intent.action === "read" && sameTarget && sameContext) continue;
      const ownIssuance = row.request.operation === "issuance";
      const lifecycleActions = ["prepare", "read", "dispatch", "resume", "reconcile"];
      const confirmedIndependentOperation = intent.protocol === "v2" && row.phase === "confirmed" && sameContext
        && lifecycleActions.includes(intent.action)
        && (row.request.operation === "ownership" && intent.operation === "client"
          || ownIssuance && ["ownership", "client"].includes(intent.operation));
      if (confirmedIndependentOperation) continue;
      const confirmedOwnershipReadAfterClient = intent.protocol === "v2" && row.phase === "confirmed" && sameContext
        && row.request.operation === "client" && intent.operation === "ownership" && intent.action === "read";
      if (confirmedOwnershipReadAfterClient) continue;
      if (intent.operation === "issuance" && row.phase === "confirmed" && !ownIssuance) continue;
      if (intent.protocol === "v2" && intent.operation === "issuance" && ownIssuance
        && row.phase === "confirmed" && sameContext && intent.documentId !== null
        && row.request.documentId !== intent.documentId
        && lifecycleActions.includes(intent.action)) continue;
      if (intent.protocol === "v2" && intent.operation === "issuance" && intent.action === "read"
        && intent.documentId === null && ownIssuance && row.request.documentId !== null
        && row.phase === "confirmed" && sameContext) continue;
      storageFailure();
    }
    if (record.protocol === "v3") {
      const row = record.journal;
      if (row.phase === "rejected") {
        if (intent.protocol === "v3" && exactAdmissionRecord(record, intent)
          && ["read", "reconcile"].includes(intent.action)) continue;
        storageFailure();
      }
      if (intent.protocol === "v3" && exactAdmissionRecord(record, intent)
        && ["read", "resume", "dispatch", "reconcile"].includes(intent.action)) continue;
      const confirmedFollowUp = intent.protocol === "v2" && record.trusted && row.phase === "confirmed"
        && ["ownership", "client"].includes(intent.operation)
        && ["read", "prepare", "resume", "dispatch", "reconcile"].includes(intent.action)
        && intent.contextKey === v3OwnerContextKey(row.request);
      if (confirmedFollowUp) continue;
      storageFailure();
    }
  }
}

function writeInvoiceAdmissionValue(admission: InvoiceAdmissionToken, snapshot: InvoiceAdmissionSnapshot,
  intent: InvoiceAdmissionIntent, key: string, before: string | null, next: string,
  protocol: InvoiceAdmissionProtocol, allowStaleLease = false): void {
  if (allowStaleLease) assertInvoiceAdmissionToken(admission);
  else assertInvoiceAdmissionCurrent(admission);
  assertInvoiceAdmissionAllowed(snapshot, intent);
  try {
    if (sessionStorage.getItem(key) !== before) storageFailure();
    sessionStorage.setItem(key, next);
    if (sessionStorage.getItem(key) !== next) storageFailure();
    if (protocol === "v2") {
      const row = parseJournal(next, key);
      if (row.phase === "rejected") {
        invoiceJournalWitnesses.delete(key);
        if (admission.lease) ownerWitness(admission.lease).delete(key);
      } else {
        invoiceJournalWitnesses.set(key, { dealId: admission.dealId, raw: next });
        if (admission.lease) ownerWitness(admission.lease).set(key, next);
      }
    } else if (protocol === "v3") {
      parseV3Journal(next, key);
      invoiceJournalWitnesses.set(key, { dealId: admission.dealId, raw: next });
      if (admission.lease) {
        ownerWitness(admission.lease).set(key, next);
        leases.get(admission.lease)?.trustedV3.delete(key);
      }
    }
  } catch { storageFailure(); }
}

function v3LeaseMatches(lease: InvoiceOwnerLease, request: FrozenInvoiceIssuanceV3): void {
  if (pythonJson(request.wire.context) !== lease.key
    || request.wire.context.expected_deal_identity.id !== lease.context.expected_deal_identity.id) storageFailure();
}

function parseV3JournalEntry(value: unknown): InvoiceIssuanceV3Journal {
  let cloned: unknown;
  try { cloned = cloneV3Json(value); } catch { return storageFailure(); }
  if (!obj(cloned) || !obj(cloned.request)) return storageFailure();
  const request = parseV3FrozenJournalRequest(cloned.request);
  let raw: string;
  try { raw = JSON.stringify(cloned); } catch { return storageFailure(); }
  if (typeof raw !== "string") return storageFailure();
  return parseV3Journal(raw, v3JournalKey(request));
}

async function verifyFrozenV3Request(request: FrozenInvoiceIssuanceV3): Promise<FrozenInvoiceIssuanceV3> {
  const verified = await freezeInvoiceIssuanceV3Request(request.wire);
  if (verified.body !== request.body || verified.canonicalJson !== request.canonicalJson
    || verified.requestKey !== request.requestKey || verified.requestHash !== request.requestHash) storageFailure();
  return verified;
}

function exactV3Journal(lease: InvoiceOwnerLease, request: FrozenInvoiceIssuanceV3): { row: InvoiceIssuanceV3Journal; raw: string } {
  v3LeaseMatches(lease, request);
  const key = v3JournalKey(request);
  try {
    const raw = sessionStorage.getItem(key);
    if (raw === null) return storageFailure();
    const prior = invoiceJournalWitnesses.get(key);
    if (prior && (prior.dealId !== lease.context.expected_deal_identity.id || prior.raw !== raw)) return storageFailure();
    const owner = ownerWitness(lease);
    if (owner.has(key) && owner.get(key) !== raw) return storageFailure();
    const row = parseV3Journal(raw, key);
    if (JSON.stringify(row.request) !== JSON.stringify(request)) return storageFailure();
    return { row, raw };
  } catch {
    revokeInvoiceV3TrustForDeal(lease.context.expected_deal_identity.id);
    return storageFailure();
  }
}

function stableV3Json(value: unknown): string {
  if (value === null || typeof value === "string" || typeof value === "boolean") return JSON.stringify(value);
  if (typeof value === "number" && Number.isFinite(value)) return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map(stableV3Json).join(",")}]`;
  if (obj(value)) return `{${Object.keys(value).sort().map(key => `${JSON.stringify(key)}:${stableV3Json(value[key])}`).join(",")}}`;
  return storageFailure();
}

function sameV3HistoricalReceipt(expected: InvoiceIssuanceV3Result | null, actual: InvoiceIssuanceV3Result): boolean {
  if (!expected) return false;
  const withoutReplay = (receipt: InvoiceIssuanceV3Result) => {
    const fields = { ...receipt } as Record<string, unknown>;
    delete fields.replayed;
    return stableV3Json(fields);
  };
  return withoutReplay(expected) === withoutReplay(actual);
}

function trustConfirmedV3(admission: InvoiceAdmissionToken, lease: InvoiceOwnerLease,
  request: FrozenInvoiceIssuanceV3, exactRaw: string): void {
  assertInvoiceAdmissionCurrent(admission);
  const saved = exactV3Journal(lease, request);
  if (saved.raw !== exactRaw || saved.row.phase !== "confirmed" || !saved.row.result) storageFailure();
  const state = leases.get(lease);
  if (!state) storageFailure();
  state.trustedV3.set(v3JournalKey(request), Object.freeze({
    raw: exactRaw, generation: invoiceV3TrustGeneration(admission.dealId),
  }));
}

function v3AdmissionIntent(request: FrozenInvoiceIssuanceV3, action: InvoiceAdmissionIntent["action"],
  key?: string, raw?: string): InvoiceAdmissionIntent {
  return { protocol: "v3", operation: "issuance", documentId: request.wire.document_id,
    action, ...(key ? { key } : {}), ...(raw !== undefined ? { raw } : {}) };
}

function v3JournalCas(admission: InvoiceAdmissionToken, lease: InvoiceOwnerLease, request: FrozenInvoiceIssuanceV3,
  before: string | null, next: InvoiceIssuanceV3Journal, action: InvoiceAdmissionIntent["action"], allowStaleLease = false): void {
  v3LeaseMatches(lease, request);
  const snapshot = allowStaleLease ? readInvoiceAdmissionSnapshot(admission.dealId, lease) : refreshInvoiceAdmission(admission);
  const key = v3JournalKey(request), raw = JSON.stringify(next);
  writeInvoiceAdmissionValue(admission, snapshot, v3AdmissionIntent(request, action, key, before ?? undefined),
    key, before, raw, "v3", allowStaleLease);
}

export async function prepareInvoiceIssuanceV3(lease: InvoiceOwnerLease, value: unknown): Promise<InvoiceIssuanceV3Journal> {
  const parsed = validateV3Input(cloneV3Json(value));
  const dealId = canonicalInvoiceDealId(parsed.wire.context.expected_deal_identity.id);
  if (dealId !== lease.context.expected_deal_identity.id || pythonJson(parsed.wire.context) !== lease.key) storageFailure();
  const admission = beginInvoiceAdmission(dealId, lease);
  try {
    return await prepareInvoiceIssuanceV3Admitted(admission, lease, parsed);
  } finally { releaseInvoiceAdmission(admission); }
}

const INVOICE_V3_PREPARE_HASH_TIMEOUT_MS = 15_000;
async function awaitInvoiceV3PrepareHash<T>(pending: Promise<T>): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([pending, new Promise<never>((_resolve, reject) => {
      timer = setTimeout(() => reject(new InvoiceError("Подготовка запроса превысила время ожидания; запись не сохранена.")),
        INVOICE_V3_PREPARE_HASH_TIMEOUT_MS);
    })]);
  } finally { if (timer) clearTimeout(timer); }
}

async function prepareInvoiceIssuanceV3Admitted(admission: InvoiceAdmissionToken, lease: InvoiceOwnerLease,
  parsed: ReturnType<typeof validateV3Input>, boundedHash = false): Promise<InvoiceIssuanceV3Journal> {
  const dealId = canonicalInvoiceDealId(parsed.wire.context.expected_deal_identity.id);
  if (dealId !== lease.context.expected_deal_identity.id || pythonJson(parsed.wire.context) !== lease.key) storageFailure();
  const initial = refreshInvoiceAdmission(admission);
  const initialIntent: InvoiceAdmissionIntent = { protocol: "v3", operation: "issuance",
    documentId: parsed.wire.document_id, action: "prepare" };
  assertInvoiceAdmissionAllowed(initial, initialIntent);
  const hashPromise = freezeInvoiceIssuanceV3Request(parsed.wire);
  const request = boundedHash ? await awaitInvoiceV3PrepareHash(hashPromise) : await hashPromise;
  assertInvoiceAdmissionCurrent(admission);
  v3LeaseMatches(lease, request);
  const snapshot = refreshInvoiceAdmission(admission), key = v3JournalKey(request);
  if (boundedHash && invoiceAdmissionSnapshotBytes(initial) !== invoiceAdmissionSnapshotBytes(snapshot)) storageFailure();
  const intent = v3AdmissionIntent(request, "prepare", key);
  assertInvoiceAdmissionAllowed(snapshot, intent);
  let before: string | null;
  try { before = sessionStorage.getItem(key); } catch { return storageFailure(); }
  if (before !== null && parseV3Journal(before, key).phase !== "rejected") storageFailure();
  const row: InvoiceIssuanceV3Journal = Object.freeze({ version: 3, request, phase: "prepared", result: null });
  writeInvoiceAdmissionValue(admission, snapshot, intent, key, before, JSON.stringify(row), "v3");
  return row;
}

export async function prepareInvoiceIssuanceV3FromPreview(lease: InvoiceOwnerLease, documentId: number | undefined,
  input: InvoiceInput, preview: InvoicePreview, allocations: Allocation[], evidence: string,
  expectedItems: readonly InvoiceItem[], followUp: InvoiceIssuanceV3FollowUp | null = null): Promise<InvoiceIssuanceV3Journal> {
  const dealId = canonicalInvoiceDealId(lease.context.expected_deal_identity.id);
  const admission = beginInvoiceAdmission(dealId, lease);
  try {
    assertInvoiceOwner(lease);
    const initial = refreshInvoiceAdmission(admission);
    assertInvoiceAdmissionAllowed(initial, { protocol: "v3", operation: "issuance",
      documentId: documentId ?? null, action: "prepare" });
    if (input.organization_id !== lease.context.organization_id || preview.organization_id !== lease.context.organization_id
      || preview.deal_id !== dealId || preview.document_id !== (documentId ?? null)) invalid();
    if (!Array.isArray(expectedItems)) invalid();

    // Keep all existing preview, price, allocation and saved-origin checks. This pure
    // conversion is deliberately after admission because it allocates the request UUID.
    const pending = prepareCommand(String(dealId), documentId, input, preview, allocations, evidence, expectedItems);
    const command = pending.command;
    const wire = {
      version: 3 as const,
      context: cloneV3Json(lease.context),
      source: documentId === undefined ? "create" as const : "draft" as const,
      document_id: documentId ?? null,
      command: {
        reserve_mode: command.reserve_mode ?? "stock", organization_id: command.organization_id, currency: command.currency,
        document_date: command.document_date, valid_until: command.valid_until, document_id: null,
        ...(command.fixed_payment_term == null ? {} : { fixed_payment_term: normalizedPaymentTerm(command.fixed_payment_term) }),
        pricing: command.pricing, pricing_evidence: command.pricing_evidence, request_key: command.request_key,
        expected_document_version: command.expected_document_version, expected_basis_digest: command.expected_basis_digest,
        allocations: command.allocations, evidence: command.evidence ?? null, journal_complete: command.journal_complete ?? null,
        unreserved_confirmed: command.unreserved_confirmed ?? false,
      },
      follow_up: followUp === null ? null : cloneV3Json(followUp),
    };
    const captured = cloneV3Json(wire);
    const parsed = validateV3Input(captured);
    return await prepareInvoiceIssuanceV3Admitted(admission, lease, parsed, true);
  } finally { releaseInvoiceAdmission(admission); }
}

export async function preflightInvoiceIssuanceV3(lease: InvoiceOwnerLease): Promise<void> {
  const deadline: InvoiceV3PreflightDeadline = { expiresAt: performance.now() + INVOICE_V3_PREFLIGHT_TIMEOUT_MS, expired: false };
  const dealId = lease.context.expected_deal_identity.id;
  const admission = beginInvoiceAdmission(dealId, lease);
  try {
    assertInvoiceOwner(lease);
    const initial = refreshInvoiceAdmission(admission);
    const confirmed = initial.records.filter((record): record is Extract<InvoiceAdmissionRecord, { protocol: "v3" }> =>
      record.protocol === "v3" && record.journal.phase === "confirmed");
    for (const row of confirmed) v3LeaseMatches(lease, row.journal.request);
    const targets = confirmed.filter(row => !row.trusted);
    if (!targets.length) return;
    const initialBytes = invoiceAdmissionSnapshotBytes(initial);
    const validated: Array<Readonly<{ request: FrozenInvoiceIssuanceV3; key: string; raw: string }>> = [];
    for (const row of targets) {
      const request = row.journal.request;
      const verified = await preflightAwait(() => verifyFrozenV3Request(request), deadline);
      assertInvoiceV3PreflightCurrent(admission, deadline);
      const beforeReconcile = refreshInvoiceAdmission(admission);
      const saved = exactV3Journal(lease, verified);
      if (invoiceAdmissionSnapshotBytes(beforeReconcile) !== initialBytes || saved.raw !== row.raw
        || saved.row.phase !== "confirmed") storageFailure();

      const response = await preflightAwait(() => invoiceV2RequestInternal(lease,
        `/api/sales/deals/${dealId}/invoice-issuance-v3/reconcile`, verified.body, false, true,
        preflightRemaining(deadline)), deadline);
      assertInvoiceV3PreflightCurrent(admission, deadline);
      const outcome = decodeInvoiceIssuanceV3Reconcile(response, verified);
      if (outcome.state !== "found" || !sameV3HistoricalReceipt(saved.row.result, outcome.receipt)) storageFailure();

      const latest = refreshInvoiceAdmission(admission);
      assertInvoiceV3PreflightCurrent(admission, deadline);
      const exact = exactV3Journal(lease, verified);
      if (invoiceAdmissionSnapshotBytes(latest) !== initialBytes || exact.raw !== row.raw
        || exact.row.phase !== "confirmed" || !sameV3HistoricalReceipt(exact.row.result, outcome.receipt)) storageFailure();
      validated.push({ request: verified, key: row.key, raw: exact.raw });
    }

    const latest = refreshInvoiceAdmission(admission);
    assertInvoiceV3PreflightCurrent(admission, deadline);
    if (invoiceAdmissionSnapshotBytes(latest) !== initialBytes) storageFailure();
    const state = leases.get(lease);
    if (!state) storageFailure();
    for (const item of validated) {
      const exact = exactV3Journal(lease, item.request);
      if (exact.raw !== item.raw || exact.row.phase !== "confirmed") storageFailure();
    }
    assertInvoiceV3PreflightCurrent(admission, deadline);
    const generation = invoiceV3TrustGeneration(dealId);
    for (const item of validated) state.trustedV3.set(item.key, Object.freeze({ raw: item.raw, generation }));
  } finally { releaseInvoiceAdmission(admission); }
}

export function loadInvoiceIssuanceV3Journal(lease: InvoiceOwnerLease, documentId: number | null = null): InvoiceIssuanceV3Journal | null {
  const dealId = lease.context.expected_deal_identity.id;
  const admission = beginInvoiceAdmission(dealId, lease);
  try {
    assertInvoiceOwner(lease);
    const snapshot = refreshInvoiceAdmission(admission);
    const key = `${JOURNAL_V3}${dealId}:${documentId === null ? "new" : String(documentId)}`;
    const row = snapshot.records.find(record => record.protocol === "v3" && record.key === key);
    if (!row || row.protocol !== "v3") {
      assertInvoiceAdmissionAllowed(snapshot, { protocol: "v3", operation: "issuance", documentId,
        action: "read", key });
      return null;
    }
    v3LeaseMatches(lease, row.journal.request);
    assertInvoiceAdmissionAllowed(snapshot, v3AdmissionIntent(row.journal.request, "read", key, row.raw));
    if (row.journal.phase === "confirmed" && !row.trusted) storageFailure();
    return row.journal;
  } finally { releaseInvoiceAdmission(admission); }
}

/**
 * Classify the current invoice protocol from one guarded storage snapshot.
 * This never writes a journal, creates an operation key, or sends a request.
 */
export function readInvoiceIssuanceRoute(lease: InvoiceOwnerLease,
  documentId: number | null = null): InvoiceIssuanceRoute {
  assertInvoiceOwner(lease);
  if (documentId !== null && !id(documentId)) invalid();
  const dealId = lease.context.expected_deal_identity.id;
  const admission = acquireInvoiceAdmission(dealId, lease);
  try {
    let snapshot: InvoiceAdmissionSnapshot;
    try {
      snapshot = readInvoiceAdmissionSnapshot(dealId, lease);
    } catch {
      return { kind: "foreign_or_corrupt_conflict" };
    }
    assertInvoiceAdmissionCurrent(admission);

    // V1 payloads are principal-less. Presence blocks routing, and the opaque
    // record itself never crosses this API boundary.
    if (snapshot.records.some(record => record.protocol === "v1"))
      return { kind: "v1_opaque_conflict" };

    const v2Records = snapshot.records.filter((record): record is Extract<InvoiceAdmissionRecord, { protocol: "v2" }> =>
      record.protocol === "v2");
    const v3Records = snapshot.records.filter((record): record is Extract<InvoiceAdmissionRecord, { protocol: "v3" }> =>
      record.protocol === "v3");

    // Never treat a same-deal row from another principal, organization, install
    // revision, or deal identity as an absent protocol.
    if (v2Records.some(record => record.journal.request.dealId !== String(dealId)
      || pythonJson(record.journal.request.context) !== lease.key))
      return { kind: "foreign_or_corrupt_conflict" };
    if (v3Records.some(record => record.journal.request.wire.context.expected_deal_identity.id !== dealId
      || pythonJson(record.journal.request.wire.context) !== lease.key))
      return { kind: "foreign_or_corrupt_conflict" };

    // The admission matrix allows confirmed ownership/client records to live
    // beside invoice issuance only for the same lease context.
    const v2Issuance = v2Records.filter(record => record.journal.request.operation === "issuance"
      && record.journal.phase !== "rejected");
    if (v2Records.some(record => record.journal.request.operation !== "issuance"
      && !["confirmed", "rejected"].includes(record.journal.phase)))
      return { kind: "admission_conflict" };
    if (v2Issuance.length > 0 && v3Records.length > 0 || v3Records.length > 1)
      return { kind: "admission_conflict" };

    const exactV2 = v2Issuance.filter(record => record.journal.request.documentId === documentId);
    if (exactV2.length > 1) return { kind: "admission_conflict" };
    if (exactV2.length === 1) {
      const record = exactV2[0];
      try {
        assertInvoiceAdmissionAllowed(snapshot, { protocol: "v2", operation: "issuance", documentId,
          action: "read", contextKey: lease.key, key: record.key, raw: record.raw });
      } catch {
        return { kind: "admission_conflict" };
      }
      return { kind: "exact_v2_issuance", journal: record.journal };
    }

    if (v3Records.length === 1) {
      const record = v3Records[0];
      if (record.journal.request.wire.document_id !== documentId)
        return { kind: "admission_conflict" };
      try {
        assertInvoiceAdmissionAllowed(snapshot,
          v3AdmissionIntent(record.journal.request, "read", record.key, record.raw));
      } catch {
        return { kind: "admission_conflict" };
      }
      return { kind: "exact_v3_issuance", journal: record.journal, trusted: record.trusted };
    }

    if (v2Issuance.length > 0) {
      // Existing V2 only admits a distinct draft as a replacement target.
      // Keep that operation on V2; never reinterpret it as fresh V3 issuance.
      if (documentId === null || v2Issuance.some(record => record.journal.phase !== "confirmed"
        || record.journal.request.documentId === documentId))
        return { kind: "admission_conflict" };
      try {
        assertInvoiceAdmissionAllowed(snapshot, { protocol: "v2", operation: "issuance", documentId,
          action: "prepare", contextKey: lease.key });
      } catch {
        return { kind: "admission_conflict" };
      }
      return { kind: "v2_replacement_preparation" };
    }

    // A rejected V2 issuance is a known no-effect terminal and may be ignored,
    // matching loadInvoiceV2Journal. V2 ownership/client coexistence still
    // follows the existing admission matrix above.
    try {
      assertInvoiceAdmissionAllowed(snapshot, { protocol: "v3", operation: "issuance", documentId,
        action: "prepare", key: `${JOURNAL_V3}${dealId}:${documentId === null ? "new" : String(documentId)}` });
    } catch {
      return { kind: "admission_conflict" };
    }
    return { kind: "fresh" };
  } finally {
    releaseInvoiceAdmission(admission);
  }
}

export async function issueInvoiceIssuanceV3(lease: InvoiceOwnerLease, entry: InvoiceIssuanceV3Journal): Promise<InvoiceIssuanceV3Result> {
  const parsedEntry = parseV3JournalEntry(entry), request = parsedEntry.request;
  v3LeaseMatches(lease, request);
  const dealId = canonicalInvoiceDealId(request.wire.context.expected_deal_identity.id);
  const admission = beginInvoiceAdmission(dealId, lease);
  try {
    assertInvoiceOwner(lease);
    const initial = refreshInvoiceAdmission(admission), saved = exactV3Journal(lease, request);
    assertInvoiceAdmissionAllowed(initial, v3AdmissionIntent(request, "dispatch", v3JournalKey(request), saved.raw));
    if (saved.row.phase !== "prepared" || parsedEntry.phase !== "prepared" || JSON.stringify(parsedEntry) !== saved.raw) storageFailure();
    const verified = await verifyFrozenV3Request(request);
    assertInvoiceAdmissionCurrent(admission);
    const ready = exactV3Journal(lease, verified), snapshot = refreshInvoiceAdmission(admission);
    if (ready.raw !== saved.raw || ready.row.phase !== "prepared") storageFailure();
    assertInvoiceAdmissionAllowed(snapshot, v3AdmissionIntent(verified, "dispatch", v3JournalKey(verified), ready.raw));
    const dispatched: InvoiceIssuanceV3Journal = { ...ready.row, phase: "dispatched", result: null };
    const dispatchedRaw = JSON.stringify(dispatched);
    writeInvoiceAdmissionValue(admission, snapshot, v3AdmissionIntent(verified, "dispatch", v3JournalKey(verified), ready.raw),
      v3JournalKey(verified), ready.raw, dispatchedRaw, "v3");
    let result: InvoiceIssuanceV3Result;
    try {
      const response = await invoiceV2RequestInternal(lease, `/api/sales/deals/${dealId}/invoice-issuance-v3`, verified.body, true, true);
      result = decodeInvoiceIssuanceV3Issue(response, verified);
    } catch (error) {
      const failed: InvoiceIssuanceV3Journal = { ...dispatched, phase: "unknown", result: null };
      v3JournalCas(admission, lease, verified, dispatchedRaw, failed, "resume", true);
      if (error instanceof InvoiceError && error.uncertain) throw error;
      if (error instanceof InvoiceError) throw new InvoiceError(error.message, error.status, true);
      throw new InvoiceError("Ответ на выпуск не подтверждён. Исходный запрос сохранён для сверки.", undefined, true);
    }
    const confirmed: InvoiceIssuanceV3Journal = { ...dispatched, phase: "confirmed", result };
    try { v3JournalCas(admission, lease, verified, dispatchedRaw, confirmed, "resume", true); }
    catch { throw new InvoiceIssuanceV3AckStorageError(result); }
    trustConfirmedV3(admission, lease, verified, JSON.stringify(confirmed));
    return result;
  } finally { releaseInvoiceAdmission(admission); }
}

export async function reconcileInvoiceIssuanceV3(lease: InvoiceOwnerLease,
  entry: InvoiceIssuanceV3Journal): Promise<InvoiceIssuanceV3Reconciliation> {
  const parsedEntry = parseV3JournalEntry(entry), request = parsedEntry.request;
  v3LeaseMatches(lease, request);
  const dealId = canonicalInvoiceDealId(request.wire.context.expected_deal_identity.id);
  const admission = beginInvoiceAdmission(dealId, lease);
  try {
    assertInvoiceOwner(lease);
    const snapshot = refreshInvoiceAdmission(admission), saved = exactV3Journal(lease, request);
    const initialBytes = invoiceAdmissionSnapshotBytes(snapshot);
    if (JSON.stringify(parsedEntry) !== saved.raw || parsedEntry.phase !== saved.row.phase
      || !["prepared", "dispatched", "unknown", "confirmed", "rejected"].includes(saved.row.phase)) storageFailure();
    assertInvoiceAdmissionAllowed(snapshot, v3AdmissionIntent(request, "reconcile", v3JournalKey(request), saved.raw));
    const verified = await verifyFrozenV3Request(request);
    assertInvoiceAdmissionCurrent(admission);
    const current = exactV3Journal(lease, verified), refreshed = refreshInvoiceAdmission(admission);
    if (current.raw !== saved.raw || invoiceAdmissionSnapshotBytes(refreshed) !== initialBytes) storageFailure();
    assertInvoiceAdmissionAllowed(refreshed, v3AdmissionIntent(verified, "reconcile", v3JournalKey(verified), current.raw));
    const response = await invoiceV2RequestInternal(lease,
      `/api/sales/deals/${dealId}/invoice-issuance-v3/reconcile`, verified.body, false, true);
    const outcome = decodeInvoiceIssuanceV3Reconcile(response, verified);
    if (current.row.phase === "confirmed") {
      const latestSnapshot = refreshInvoiceAdmission(admission);
      const latest = exactV3Journal(lease, verified);
      if (latest.raw !== current.raw || invoiceAdmissionSnapshotBytes(latestSnapshot) !== initialBytes) storageFailure();
      if (outcome.state !== "found" || !sameV3HistoricalReceipt(latest.row.result, outcome.receipt)) {
        revokeInvoiceV3TrustForDeal(dealId);
        storageFailure();
      }
      trustConfirmedV3(admission, lease, verified, latest.raw);
      return outcome;
    }
    if (outcome.state === "not_observed") {
      const latestSnapshot = refreshInvoiceAdmission(admission);
      const latest = exactV3Journal(lease, verified);
      if (latest.raw !== current.raw || invoiceAdmissionSnapshotBytes(latestSnapshot) !== initialBytes) storageFailure();
      assertInvoiceAdmissionAllowed(latestSnapshot,
        v3AdmissionIntent(verified, "reconcile", v3JournalKey(verified), latest.raw));
      if (current.row.phase === "dispatched") {
        v3JournalCas(admission, lease, verified, current.raw, { ...current.row, phase: "unknown", result: null }, "reconcile");
      }
      return outcome;
    }
    const confirmed: InvoiceIssuanceV3Journal = { ...current.row, phase: "confirmed", result: outcome.receipt };
    try {
      v3JournalCas(admission, lease, verified, current.raw, confirmed, "reconcile", true);
    } catch {
      throw new InvoiceIssuanceV3AckStorageError(outcome.receipt);
    }
    trustConfirmedV3(admission, lease, verified, JSON.stringify(confirmed));
    return outcome;
  } finally { releaseInvoiceAdmission(admission); }
}
