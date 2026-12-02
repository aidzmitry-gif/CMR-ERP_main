import { parsePreview, returnOriginDateError, type Body, type ExecutionContext, type Identity, type Preview, type Scope } from "./invoice-physical-shipment-api";

type Paper = {
  kind: "tn" | "ttn"; series: string; number: string; state: "registered" | "cancelled";
  registration_id: number; digest: string; release_block_reason?: string;
};
type Electronic = {
  number: string; state: "pending" | "accepted" | "rejected"; submission_id: number;
  attempt_digest: string; reason?: string | null; release_block_reason?: string;
};
export type Cargo = {
  confirmation_id: number; revision: number; digest: string;
  state: "needs_document" | "awaiting_operator" | "document_confirmed" | "issued" | "blocked";
  cargo_block_reason?: string;
  cargo: {
    source_key: string; operation_date: string;
    lines: { line_no: number; sku_code: string; warehouse: string; qty: string;
      origin_slices?: { receipt_line_id: number; qty: string }[] }[];
  };
  packaging: { places: number; gross_mass_kg: string };
  paper: Paper | null;
  electronic: Electronic | null;
  act_id: number | null;
};
export type CargoPage = { items: Cargo[]; next_before_id: number | null };
type ProductLabel = { line_no: number; sku_code: string; name?: string; unit?: string;
  price?: string; gross_unit?: string; currency?: string };
export type AccountingWaybillIdentity = Identity & { productLabels: ReadonlyMap<number, ProductLabel> };
export type WarehouseCargo = Cargo & {
  may_issue: boolean; may_correct_packaging: boolean; request_key: string;
  waybill_digest: string | null; waybill_reference: string | null; execution_context: ExecutionContext;
};
export type WarehouseCargoScope = { organizationId: number; documentId: number; sourceKey: string };
type Packaging = { places: number; gross_mass_kg: string };
export type CargoPackaging = Packaging & { correction_reason: string };
type OpenCargo = { confirmation_id: number; source_key: string; revision: number; packaging: Packaging };
export type CargoPreparation = {
  scope: Scope; preview: Preview; shipping_warehouses: string[]; open_cargo: OpenCargo[]; next_before_id: number | null;
};
export type InitialCargoCommand = {
  shipment: Body; request_key: string; expected_revision: 0; expected_cargo_digest: string;
} & Packaging;

const object = (value: unknown): value is Record<string, unknown> => typeof value === "object" && value !== null && !Array.isArray(value);
const id = (value: unknown): value is number => typeof value === "number" && Number.isSafeInteger(value) && value > 0;
const hash = (value: unknown): value is string => typeof value === "string" && /^[a-f0-9]{64}$/.test(value);
const uuid = (value: unknown): value is string => typeof value === "string" && /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(value);
const string = (value: unknown): value is string => typeof value === "string" && !!value.trim();
const decimal = (value: unknown): value is string => typeof value === "string" && /^\d+(\.\d+)?$/.test(value) && Number(value) > 0;
const date = (value: unknown): value is string => typeof value === "string" && /^\d{4}-\d{2}-\d{2}$/.test(value);
function isPackaging(value: unknown): value is Packaging {
  return object(value) && id(value.places) && decimal(value.gross_mass_kg);
}

function invalid(): never {
  throw new Error("Ответ не соответствует выбранному счёту или отгрузке. Обновите данные.");
}
function base(scope: Scope) {
  if (![scope.organization_id, scope.deal_id, scope.document_id].every(id)) invalid();
  return `/api/accounting/organizations/${scope.organization_id}`;
}
function documents(scope: Scope) {
  return `${base(scope)}/invoices/${scope.document_id}/document-shipments`;
}
export function paperWaybillPreviewHref(scope: Scope, row: Cargo, kind: "tn" | "ttn") {
  const query = new URLSearchParams({
    kind, confirmation_id: String(row.confirmation_id), confirmation_digest: row.digest,
  });
  if (row.paper?.state === "registered" && row.paper.kind === kind) {
    query.set("registration_id", String(row.paper.registration_id));
    query.set("registration_digest", row.paper.digest);
  }
  return `${documents(scope)}/cargo/${row.cargo.source_key}/paper-preview?${query}`;
}

export class WaybillConnectionError extends Error {
  constructor(message = "Не удалось связаться с сервером. Проверьте состояние накладной.") {
    super(message);
  }
}

export class WaybillAccessError extends Error {}
export class WaybillInvoiceSourceError extends Error {}
class WaybillNotFoundError extends Error {}

async function request(url: string, signal: AbortSignal, body?: object) {
  let response: Response;
  try {
    response = await fetch(url, { cache: "no-store", signal, ...(body === undefined ? {} : {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    }) });
  } catch {
    throw new WaybillConnectionError();
  }
  if (response.status === 401) throw new WaybillAccessError("Сеанс завершён. Войдите снова.");
  if (response.status === 403) {
    throw new WaybillAccessError(url.startsWith("/api/wms/")
      ? "Нет права на это действие в выбранном складе."
      : "Нет права оформлять накладные по этому счёту.");
  }
  if (body === undefined && [502, 503, 504].includes(response.status)) {
    throw new WaybillConnectionError("Подготовка накладной временно недоступна.");
  }
  const data: unknown = await response.json().catch((cause: unknown) => {
    if (response.ok && cause instanceof TypeError) throw new WaybillConnectionError();
    return null;
  });
  if (!response.ok) {
    if (response.status === 404) throw new WaybillNotFoundError("Счёт или подтверждённый груз недоступен.");
    const detail = object(data) ? data.detail : null;
    if (response.status === 409 && detail === "physical_return_origin_before_admission") {
      throw new Error(returnOriginDateError);
    }
    const labels: Record<number, string> = {
      409: "Состояние груза или накладной изменилось. Проверьте обновлённые данные.",
      422: url.endsWith("/packaging") ? "Проверьте массу, количество мест и причину исправления." : "Проверьте реквизиты накладной.",
    };
    if (response.status === 409 && body === undefined && url.includes("/document-shipments/cargo?")) {
      if (detail === "physical_act_original_changed") throw new WaybillInvoiceSourceError(labels[409]);
      if (detail === "cargo_confirmation_basis_changed") {
        throw new Error("Груз подтверждён по другой версии счёта. Заново подготовьте груз для текущей версии счёта.");
      }
    }
    if (response.status === 422 && url.endsWith("/issue") && object(detail)
        && detail.code === "shipment_deal_fields_required" && typeof detail.message === "string") {
      throw new Error(detail.message);
    }
    if (response.status === 409 && url.endsWith("/issue") && object(detail) && detail.code === "shipment_posting_blocked") {
      const reasons: Record<string, string> = {
        missing_package: "Связать счёт и договор",
        purchase_not_posted: "Провести поступление партии",
        earlier_shipment_pending: "Провести предыдущую отгрузку этой партии",
      };
      const reason = typeof detail.reason === "string" ? reasons[detail.reason] : undefined;
      throw new Error(reason
        ? "Товар не выдан. Попросите бухгалтера выполнить действие «" + reason + "», затем повторите выдачу."
        : "Товар не выдан. Попросите бухгалтера проверить основания проводок, затем повторите выдачу.");
    }
    if (response.status === 503 && typeof detail === "string" && detail.startsWith("Оператор электронной ТТН")) {
      throw new Error("Оператор электронной ТТН‑1 не подключён.");
    }
    if (response.status === 409 && url.endsWith("/paper-waybill")) {
      if (detail === "Бланк не подтверждён для этого юрлица и даты накладной. Сверьте его по реестру.") {
        throw new Error("Сохраните сверку бланка по реестру для этого юрлица и даты накладной.");
      }
      if (detail === "Этот бланк уже зарегистрирован. Укажите другой бланк.") {
        throw new Error("Этот бланк уже зарегистрирован. Укажите другой бланк.");
      }
    }
    if (response.status === 409 && url.endsWith("/electronic-waybill")
        && object(detail) && typeof detail.message === "string") {
      if (detail.code === "electronic_waybill_stale_cargo") {
        throw new Error(detail.message);
      }
      if (detail.code === "electronic_waybill_product_fields_incomplete") {
        const lines = Array.isArray(detail.invoice_lines) ? detail.invoice_lines.filter(id) : [];
        throw new Error(lines.length ? detail.message + " Строки счёта " + lines.join(", ") + "." : detail.message);
      }
      if (detail.code === "electronic_waybill_header_fields_incomplete") {
        const fields = Array.isArray(detail.fields) ? detail.fields : [];
        const corrections = [];
        if (fields.includes("DeliveryNoteID"))
          corrections.push("Укажите номер электронной накладной в одну строку, до 43 символов.");
        if (fields.includes("ContractName") || fields.includes("ContractID"))
          corrections.push("Проверьте, что подтверждённый договор связан с этим счётом.");
        throw new Error(corrections.join(" ") || detail.message);
      }
    }
    throw new Error(labels[response.status] || "Подготовка накладной временно недоступна.");
  }
  if (!object(data)) invalid();
  return data;
}
export async function accountingWaybillIdentity(scope: Scope, signal: AbortSignal, sourceKey?: string): Promise<AccountingWaybillIdentity> {
  if (sourceKey !== undefined && !uuid(sourceKey)) invalid();
  const query = sourceKey === undefined ? "" : `?source_key=${sourceKey}`;
  const data = await request(`${base(scope)}/deals/${scope.deal_id}/stock-issue-invoices/${scope.document_id}${query}`, signal);
  if (data.organization_id !== scope.organization_id || data.document_id !== scope.document_id
      || data.deal_id !== scope.deal_id || !id(data.document_version) || !hash(data.content_sha256)) invalid();
  const productLabels = new Map<number, ProductLabel>();
  if (data.product_labels !== undefined) {
    if (!Array.isArray(data.product_labels)) invalid();
    for (const label of data.product_labels) {
      if (!object(label) || !id(label.line_no) || !string(label.sku_code)
          || (label.name !== undefined && !string(label.name))
          || (label.unit !== undefined && !string(label.unit))
          || (label.price !== undefined && !string(label.price))
          || (label.gross_unit !== undefined && !string(label.gross_unit))
          || (label.currency !== undefined && !string(label.currency)) || productLabels.has(label.line_no)) invalid();
      productLabels.set(label.line_no, {
        line_no: label.line_no, sku_code: label.sku_code, name: label.name, unit: label.unit,
        price: label.price, gross_unit: label.gross_unit, currency: label.currency,
      });
    }
  }
  return { organization_id: scope.organization_id, document_id: scope.document_id,
    document_version: data.document_version, content_sha256: data.content_sha256, productLabels };
}
function checkedCargo(entry: unknown, scope: Scope, identity: Identity): Cargo {
  if (!object(entry) || !id(entry.confirmation_id) || !id(entry.revision) || !hash(entry.digest)
      || !["needs_document", "awaiting_operator", "document_confirmed", "issued", "blocked"].includes(String(entry.state))
      || (entry.cargo_block_reason !== undefined && (entry.state !== "blocked" || !string(entry.cargo_block_reason)))
      || !(entry.state === "issued" ? id(entry.act_id) : entry.act_id === null)
      || !object(entry.cargo) || !object(entry.packaging)
      || !id(entry.packaging.places) || !decimal(entry.packaging.gross_mass_kg)) invalid();
  const cargo = entry.cargo;
  if (cargo.organization_id !== scope.organization_id || cargo.document_id !== scope.document_id
      || cargo.deal_id !== scope.deal_id || cargo.document_version !== identity.document_version
      || cargo.content_sha256 !== identity.content_sha256 || !uuid(cargo.source_key) || !date(cargo.operation_date)
      || !Array.isArray(cargo.lines) || !cargo.lines.length || !cargo.lines.every(line => object(line)
        && id(line.line_no) && string(line.sku_code) && string(line.warehouse) && decimal(line.qty)
        && (line.origin_slices === undefined || Array.isArray(line.origin_slices) && line.origin_slices.length > 0
          && line.origin_slices.every(slice => object(slice) && id(slice.receipt_line_id) && decimal(slice.qty))))) invalid();
  const paper = entry.paper, electronic = entry.electronic;
  if (paper !== null && (!object(paper) || !["tn", "ttn"].includes(String(paper.kind))
      || !["registered", "cancelled"].includes(String(paper.state))
      || !string(paper.series) || !string(paper.number) || !id(paper.registration_id) || !hash(paper.digest)
      || (paper.release_block_reason !== undefined
        && (entry.state !== "blocked" || paper.state !== "registered" || !string(paper.release_block_reason))))) invalid();
  if (electronic !== null && (!object(electronic) || !["pending", "accepted", "rejected"].includes(String(electronic.state))
      || !string(electronic.number) || !id(electronic.submission_id) || !hash(electronic.attempt_digest)
      || !(electronic.reason === undefined || electronic.reason === null || typeof electronic.reason === "string")
      || (electronic.release_block_reason !== undefined
        && (entry.state !== "blocked" || electronic.state !== "accepted" || !string(electronic.release_block_reason))))) invalid();
  if (entry.state === "awaiting_operator" && (!object(electronic) || electronic.state !== "pending")) invalid();
  if (entry.state === "document_confirmed"
      && !(object(paper) && paper.state === "registered") && !(object(electronic) && electronic.state === "accepted")) invalid();
  return entry as unknown as Cargo;
}
function sourceIdentity(identity: Identity) {
  return { expected_version: identity.document_version, expected_content_sha256: identity.content_sha256 };
}
export async function accountingCargo(scope: Scope, identity: Identity, signal: AbortSignal, before?: number, sourceKey?: string): Promise<CargoPage> {
  if (sourceKey !== undefined && !uuid(sourceKey)) invalid();
  const cursor = before === 0 ? undefined : before;
  const params = new URLSearchParams({
    expected_version: String(identity.document_version), expected_content_sha256: identity.content_sha256,
    ...(cursor ? { before_id: String(cursor) } : {}),
    ...(sourceKey ? { source_key: sourceKey } : {}),
  });
  const data = await request(`${documents(scope)}/cargo?${params}`, signal);
  if (data.organization_id !== scope.organization_id || data.document_id !== scope.document_id || !Array.isArray(data.items)) invalid();
  const items = data.items.map(row => checkedCargo(row, scope, identity));
  if (sourceKey && items.some(row => row.cargo.source_key !== sourceKey)) invalid();
  if (!(data.next_before_id === null || id(data.next_before_id) && items.at(-1)?.confirmation_id === data.next_before_id)
      || new Set(items.map(row => row.cargo.source_key)).size !== items.length
      || items.some((row, index) => row.confirmation_id >= (index > 0 ? items[index - 1].confirmation_id : (cursor ?? Infinity)))) invalid();
  return { items, next_before_id: data.next_before_id };
}
export type PaperTransport = {
  carrier: string; vehicle: string; driver: string; trip: string; loading: string; destination: string;
};

export type PaperKind = "tn" | "ttn";
export type PrintLayout = "inline" | "appendix";
type BlankNumber = { series: string; number: string };
type PaperBlank = BlankNumber & { kind: PaperKind; document_date: string };
export type PaperContact = { id: number; full_name: string };
type Recipient = { name: string; address: string | null; branch_name: string | null; contacts: PaperContact[]; suggested_contact_id: number | null };
export type PaperDraft = Partial<PaperTransport> & {
  blank: PaperBlank;
  handover?: { recipient_contact?: PaperContact; authority?: { kind: "power_of_attorney"; number: string; document_date: string; issuer: string } };
};
type PaperTransfer = { assignee_id: number; layout: PrintLayout; matches_cargo: boolean };
const blankNumber = (value: unknown): value is BlankNumber => object(value)
  && typeof value.series === "string" && /^[A-ZА-ЯЁ0-9-]{1,32}$/.test(value.series)
  && typeof value.number === "string" && /^\d{1,32}$/.test(value.number);
const paperKind = (value: unknown): value is PaperKind => value === "tn" || value === "ttn";
const printLayout = (value: unknown): value is PrintLayout => value === "inline" || value === "appendix";
const contact = (value: unknown): value is PaperContact => object(value) && id(value.id) && string(value.full_name);

export async function officePaperCargo(scope: Scope, identity: Identity, sourceKey: string, signal: AbortSignal) {
  if (!uuid(sourceKey)) invalid();
  const params = new URLSearchParams({ ...sourceIdentity(identity), expected_version: String(identity.document_version),
    source_key: sourceKey, include_paper_recipient: "true" });
  const data = await request(`${documents(scope)}/cargo?${params}`, signal);
  if (data.organization_id !== scope.organization_id || data.document_id !== scope.document_id
    || !Array.isArray(data.items) || data.items.length !== 1 || data.next_before_id !== null) invalid();
  const row = checkedCargo(data.items[0], scope, identity);
  const recipient = data.paper_recipient;
  if (row.cargo.source_key !== sourceKey || !object(recipient) || !string(recipient.name)
    || !(recipient.address === null || string(recipient.address))
    || !(recipient.branch_name === null || string(recipient.branch_name)) || !Array.isArray(recipient.contacts)
    || !recipient.contacts.every(contact) || !(recipient.suggested_contact_id === null || id(recipient.suggested_contact_id)
      && recipient.contacts.some(item => item.id === recipient.suggested_contact_id))) invalid();
  return { row, recipient: recipient as Recipient };
}

const cargoQuery = (row: Cargo) => ({ confirmation_id: String(row.confirmation_id), confirmation_digest: row.digest });
const officeHandoffPath = (scope: Scope, row: Cargo) => `${documents(scope)}/cargo/${row.cargo.source_key}/paper-print-handoff`;

export async function paperBlankOptions(scope: Scope, row: Cargo, kind: PaperKind, signal: AbortSignal, prefix = "") {
  const params = new URLSearchParams({ ...cargoQuery(row), kind, ...(prefix ? { number_prefix: prefix } : {}) });
  const data = await request(`${documents(scope)}/cargo/${row.cargo.source_key}/paper-blank-options?${params}`, signal);
  if (data.kind !== kind || data.document_date !== row.cargo.operation_date || !Array.isArray(data.options)
    || !data.options.every(blankNumber) || typeof data.has_more !== "boolean"
    || !(data.suggested === null || blankNumber(data.suggested) && data.options.length === 1
      && data.options[0].series === data.suggested.series && data.options[0].number === data.suggested.number)) invalid();
  return { options: data.options as BlankNumber[], suggested: data.suggested as BlankNumber | null, more: data.has_more };
}

export async function savePaperBlankCheck(scope: Scope, blank: PaperBlank, evidence: {
  owner_unp: string | null; source_reference: string; result: "confirmed" | "wrong_owner" | "invalid" | "not_found";
}, requestKey: string, signal: AbortSignal) {
  if (!blankNumber(blank) || !uuid(requestKey) || !paperKind(blank.kind) || !date(blank.document_date)) invalid();
  const data = await request(`${base(scope)}/paper-waybill-blank-checks`, signal, { ...blank, ...evidence, request_key: requestKey });
  if (!id(data.id) || data.result !== evidence.result) invalid();
}

export async function officePaperHandoff(scope: Scope, row: Cargo, signal: AbortSignal) {
  const data = await request(`${officeHandoffPath(scope, row)}?${new URLSearchParams({ ...cargoQuery(row), include_saved_draft: "true" })}`, signal);
  if (!(data.revision === 0 || id(data.revision)) || !Array.isArray(data.assignees) || !data.assignees.every(contact)) invalid();
  const selection = data.selection;
  const saved = data.saved_draft;
  if (!(selection === null || object(selection) && id(selection.assignee_id) && printLayout(selection.layout)
    && typeof selection.matches_cargo === "boolean")) invalid();
  if (saved !== null && (!object(saved) || !object(saved.blank) || !paperKind(saved.blank.kind)
    || saved.blank.document_date !== row.cargo.operation_date || !blankNumber(saved.blank) || !selection?.matches_cargo)) invalid();
  return { revision: data.revision, assignees: data.assignees as PaperContact[],
    selection: selection as PaperTransfer | null, saved: saved as PaperDraft | null };
}

export async function changePaperHandoff(scope: Scope, row: Cargo, revision: number,
  selection: { assignee_id: number; layout: PrintLayout; draft: PaperDraft } | null, signal: AbortSignal, requestKey: string) {
  if (!uuid(requestKey)) invalid();
  const data = await request(officeHandoffPath(scope, row), signal, {
    request_key: requestKey, expected_revision: revision, confirmation_id: row.confirmation_id,
    confirmation_digest: row.digest, selection,
  });
  if (!id(data.revision) || data.state !== (selection ? "ready" : "revoked")) invalid();
  return data.revision;
}

export async function warehousePaperHandoff(scope: WarehouseCargoScope, signal: AbortSignal) {
  const endpoint = `${warehouseEndpoint(scope)}/paper-print-handoff`;
  try {
    const data = await request(endpoint, signal);
    const { revision, kind, layout } = data;
    if (!id(revision) || !paperKind(kind) || !printLayout(layout) || !blankNumber(data)) invalid();
    return { kind, layout, series: data.series, number: data.number, href: `${endpoint}/${revision}` };
  } catch (cause) {
    if (cause instanceof WaybillNotFoundError || cause instanceof WaybillAccessError) return null;
    throw cause;
  }
}

export function officeWaybillHref(scope: Scope, sourceKey: string) {
  if (![scope.organization_id, scope.document_id, scope.deal_id].every(id) || !uuid(sourceKey)) invalid();
  return `/erp/office/waybill?org=${scope.organization_id}&invoice=${scope.document_id}&deal=${scope.deal_id}&cargo=${sourceKey}`;
}

export type Registration =
  | { kind: "tn"; series: string; number: string; reference: string; handover?: PaperDraft["handover"] }
  | { kind: "ttn"; series: string; number: string; reference: string; transport: PaperTransport; handover?: PaperDraft["handover"] }
  | { kind: "electronic"; number: string };
export async function registerWaybill(
  scope: Scope, identity: Identity, row: Cargo, data: Registration, requestKey: string, signal: AbortSignal,
) {
  if (row.state !== "needs_document" || !uuid(requestKey)) invalid();
  const basis = { ...sourceIdentity(identity), source_key: row.cargo.source_key, request_key: requestKey,
    cargo_confirmation_id: row.confirmation_id, expected_cargo_confirmation_digest: row.digest };
  if (data.kind === "electronic") {
    await request(`${documents(scope)}/electronic-waybill`, signal, { ...basis, document_number: data.number });
  } else {
    await request(`${documents(scope)}/paper-waybill`, signal, { ...basis, kind: data.kind,
      series: data.series, number: data.number, registered_date: row.cargo.operation_date, signed_original_reference: data.reference,
      ...(data.kind === "ttn" ? { transport: data.transport } : {}),
      ...(data.handover ? { handover: data.handover } : {}),
    });
  }
}
export async function checkWaybillReceipt(scope: Scope, identity: Identity, row: Cargo, signal: AbortSignal) {
  if (row.state !== "awaiting_operator" || !row.electronic) invalid();
  await request(`${documents(scope)}/electronic-waybill/${row.electronic.submission_id}/check`, signal, {
    ...sourceIdentity(identity), expected_attempt_digest: row.electronic.attempt_digest,
  });
}
export async function cancelWaybill(scope: Scope, identity: Identity, row: Cargo, reason: string, requestKey: string, signal: AbortSignal) {
  if (row.paper?.state !== "registered"
      || !(row.state === "document_confirmed" || row.paper.release_block_reason || row.cargo_block_reason)
      || !uuid(requestKey)) invalid();
  await request(`${documents(scope)}/paper-waybill/${row.paper.registration_id}/cancel`, signal, {
    ...sourceIdentity(identity), request_key: requestKey, expected_registration_digest: row.paper.digest, reason,
  });
}

export function warehouseCargoHref(documentId: number, sourceKey: string) {
  const params = new URLSearchParams({ invoice: String(documentId), cargo: sourceKey });
  return `/erp/wms/operations?${params}`;
}

export function warehousePreparationHref(documentId: number) {
  return `/erp/wms/operations?${new URLSearchParams({ invoice: String(documentId), prepare: "1" })}`;
}

function physicalEndpoint(organizationId: number, documentId: number) {
  if (!id(organizationId) || !id(documentId)) invalid();
  return `/api/wms/organizations/${organizationId}/invoices/${documentId}/physical-shipments`;
}

export async function cargoPreparation(organizationId: number, documentId: number, signal: AbortSignal, before?: number): Promise<CargoPreparation> {
  const path = physicalEndpoint(organizationId, documentId);
  const data = await request(`${path}/cargo-preparation${before ? `?before_id=${before}` : ""}`, signal);
  const preview = data.preview;
  if (!object(preview) || !object(preview.identity) || !id(preview.identity.document_version)
      || !hash(preview.identity.content_sha256) || !id(data.deal_id)) invalid();
  const identity = { organization_id: organizationId, document_id: documentId,
    document_version: preview.identity.document_version, content_sha256: preview.identity.content_sha256 };
  const result = parsePreview(preview, identity);
  const warehouseNames = new Set(result.lines.filter(line => line.execution_mode === "wms").map(line => line.warehouse));
  if (!Array.isArray(data.shipping_warehouses) || !data.shipping_warehouses.every(name => string(name) && warehouseNames.has(name))
      || !Array.isArray(data.open_cargo) || !data.open_cargo.every((item, index, items) => object(item)
        && id(item.confirmation_id) && item.confirmation_id < (items[index - 1]?.confirmation_id ?? before ?? Infinity)
        && uuid(item.source_key) && id(item.revision) && isPackaging(item.packaging))
      || !(data.next_before_id === null || id(data.next_before_id)
        && data.open_cargo.at(-1)?.confirmation_id === data.next_before_id)) invalid();
  return { scope: { organization_id: organizationId, document_id: documentId, deal_id: data.deal_id },
    preview: result, shipping_warehouses: data.shipping_warehouses, open_cargo: data.open_cargo, next_before_id: data.next_before_id };
}

export function packingValues(places: string, mass: string): Packaging | null {
  const gross_mass_kg = mass.trim().replace(",", ".");
  const count = Number(places);
  if (!/^\d+$/.test(places) || count < 1 || count > 1_000_000
    || !/^\d{1,11}(\.\d{1,3})?$/.test(gross_mass_kg) || Number(gross_mass_kg) <= 0) return null;
  return { places: count, gross_mass_kg };
}

export async function prepareInitialCargo(
  scope: Scope, shipment: Body, packaging: Packaging, signal: AbortSignal,
): Promise<InitialCargoCommand> {
  const data = await request(`${physicalEndpoint(scope.organization_id, scope.document_id)}/cargo-preview`, signal, shipment);
  const cargo = data.cargo;
  if (data.state !== "cargo_preview" || !hash(data.cargo_digest) || !object(cargo)
      || cargo.organization_id !== scope.organization_id || cargo.deal_id !== scope.deal_id
      || cargo.document_id !== scope.document_id || cargo.source_key !== shipment.source_key
      || cargo.document_version !== shipment.expected_version || cargo.content_sha256 !== shipment.expected_content_sha256) invalid();
  return { shipment, ...packaging, request_key: crypto.randomUUID(), expected_revision: 0, expected_cargo_digest: data.cargo_digest };
}

export async function confirmInitialCargo(scope: Scope, command: InitialCargoCommand, signal: AbortSignal) {
  const data = await request(`${physicalEndpoint(scope.organization_id, scope.document_id)}/cargo-confirm`, signal, command);
  const cargo = data.cargo;
  if (data.state !== "cargo_confirmed" || data.revision !== 1 || !id(data.confirmation_id)
      || data.request_key !== command.request_key || !object(cargo) || cargo.source_key !== command.shipment.source_key
      || cargo.document_id !== scope.document_id || cargo.organization_id !== scope.organization_id
      || cargo.deal_id !== scope.deal_id || data.cargo_digest !== command.expected_cargo_digest) invalid();
}

function warehouseEndpoint(scope: WarehouseCargoScope) {
  if (!uuid(scope.sourceKey)) invalid();
  return `${physicalEndpoint(scope.organizationId, scope.documentId)}/cargo/${scope.sourceKey}`;
}

export async function warehouseCargo(scope: WarehouseCargoScope, signal: AbortSignal): Promise<WarehouseCargo> {
  const data = await request(warehouseEndpoint(scope), signal);
  const cargo = data.cargo;
  if (!object(cargo) || !id(cargo.deal_id) || !id(cargo.document_version) || !hash(cargo.content_sha256)
      || cargo.source_key !== scope.sourceKey) invalid();
  const expected = { organization_id: scope.organizationId, document_id: scope.documentId };
  const row = checkedCargo(data, { ...expected, deal_id: cargo.deal_id }, {
    ...expected, document_version: cargo.document_version, content_sha256: cargo.content_sha256,
  });
  const context = data.execution_context;
  if (!object(context) || context.version !== 2 || !id(context.installation_revision)
      || !string(context.expected_principal) || !/^app_user:[1-9]\d*$/.test(context.expected_principal)
      || !string(context.installation_request_id) || !string(context.organization_unp)
      || typeof data.may_issue !== "boolean" || typeof data.may_correct_packaging !== "boolean" || !uuid(data.request_key)
      || (data.may_correct_packaging && (row.state === "issued"
        || (row.state === "blocked" && !row.paper?.release_block_reason && !row.electronic?.release_block_reason)))
      || !(data.waybill_digest === null && data.waybill_reference === null
        || hash(data.waybill_digest) && string(data.waybill_reference))
      || (data.may_issue && (row.state !== "document_confirmed" || !hash(data.waybill_digest)))) invalid();
  return data as unknown as WarehouseCargo;
}

export async function correctWarehousePackaging(
  scope: WarehouseCargoScope, row: WarehouseCargo, packaging: CargoPackaging, requestKey: string, signal: AbortSignal,
) {
  if (!row.may_correct_packaging || row.cargo.source_key !== scope.sourceKey || !uuid(requestKey)) invalid();
  const data = await request(`${warehouseEndpoint(scope)}/packaging`, signal, {
    ...packaging, request_key: requestKey, confirmation_id: row.confirmation_id,
    confirmation_digest: row.digest, execution_context: row.execution_context,
  });
  if (data.state !== "cargo_confirmed" || data.request_key !== requestKey
      || data.revision !== row.revision + 1 || !id(data.confirmation_id) || data.previous_digest !== row.digest
      || !object(data.cargo) || data.cargo.source_key !== scope.sourceKey
      || data.cargo.document_id !== scope.documentId || data.cargo.organization_id !== scope.organizationId) invalid();
}

export async function issueWarehouseCargo(scope: WarehouseCargoScope, row: WarehouseCargo, signal: AbortSignal) {
  if (row.state !== "document_confirmed" || !row.may_issue || !row.waybill_digest || row.cargo.source_key !== scope.sourceKey) invalid();
  const data = await request(`${warehouseEndpoint(scope)}/issue`, signal, {
    confirmation_id: row.confirmation_id, confirmation_digest: row.digest,
    waybill_digest: row.waybill_digest, execution_context: row.execution_context,
  });
  if (data.state !== "issued" || data.confirmation_id !== row.confirmation_id || data.source_key !== scope.sourceKey || !id(data.act_id)) invalid();
  return data.act_id;
}
