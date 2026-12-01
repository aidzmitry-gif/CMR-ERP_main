export type RegisterOrganization = { id: number; name: string; unp: string };
export type ShipmentDocumentReference = {
  act_id: number; document_id: number; document_version: number; content_sha256: string;
  source_key: string; operation_date: string; actor: string; evidence: string; line_count: number;
  status: "verified_internal_act"; tn_ttn_status: "not_certified"; document_url: string;
  can_open_wms_original?: false;
  draft_summaries?: Pick<ShipmentPreparationDraftSummary, "kind" | "number" | "revision">[] | null;
};
export type ShipmentPreparationDraftSummary = {
  kind: "tn" | "ttn"; number: string | null; date: string | null; revision: number;
  saved_by: string; saved_at: string; status: "preparation_draft";
};
export type ShipmentDraftRegistryItem = {
  source_key: string; status: "verified" | "unavailable";
  preparation_documents: ShipmentPreparationDraftSummary[];
};
export type ShipmentDraftRegistry = { organization_id: number; items: ShipmentDraftRegistryItem[] };
export type PaperWaybill = {
  id: number; document_id: number; number: string; series: string; kind: "tn" | "ttn";
  date: string; status: "registered" | "issued" | "cancelled" | "superseded";
  cargo_revision: number; act_id: number | null;
};
export type ElectronicWaybill = Omit<PaperWaybill, "series" | "kind" | "status"> & {
  status: "pending" | "accepted" | "rejected" | "issued" | "superseded";
};
export type WaybillTransport = { vehicle?: string; driver?: string; destination?: string };
type WaybillCargo = {
  invoice_number?: string;
  document_version: number;
  packaging: { places: number; gross_mass_kg: string };
  lines: { line_no: number; sku_code: string; qty: string; product_name?: string }[];
  document_transport?: WaybillTransport;
  transport_update?: WaybillTransport;
};
export type PaperWaybillDetail = PaperWaybill & WaybillCargo;
export type ElectronicWaybillDetail = ElectronicWaybill & WaybillCargo;
export type DocumentRegisterItem = {
  id: number; deal_id: number; organization_id: number; kind: string; number: string;
  version: number; status: string; amount: string; currency: string | null;
  payment_terms: string | null; delivery_terms: string | null; draft_edit_token: string | null;
  created_at: string | null; issued_at: string | null; valid_until: string | null;
  expiry_reminder_at?: string | null;
  reserve_status: string; onec_ref: string | null; original_state: string;
  content_sha256: string | null; replacement_reason: string | null;
  supersedes_id: number | null; superseded_by_id: number | null;
  original_available: boolean; preview_available: boolean;
  cancellation_allowed?: boolean;
};
export type DocumentRegisterPage = {
  organization_id: number; deal_id: number;
  client_identity: { status: "unresolved"; counterparty_id: null } | { status: "confirmed"; counterparty_id: number; snapshot: { id: number; name: string; unp: string | null; revision: number; is_active: boolean; merged_into_id: number | null } };
  coverage: { sales_documents: "available"; settlements: "separate_chief_register"; shipments: "unavailable" | "internal_acts_only"; tn_ttn: "not_connected" | "not_certified" };
  shipment_documents: ShipmentDocumentReference[];
  paper_waybills?: PaperWaybill[];
  electronic_waybills?: ElectronicWaybill[];
  items: DocumentRegisterItem[]; next_after_id: number | null;
};

export class DocumentRegisterError extends Error {
  constructor(message: string, readonly status?: number) { super(message); }
}
export class DocumentRegisterOrganizationPending extends DocumentRegisterError {
  constructor() { super("Юрлицо сделки ещё не подтверждено. Реестр откроется после подтверждения.", 404); }
}
export function registerId(value: string): boolean { return /^[1-9]\d*$/.test(value) && Number.isSafeInteger(Number(value)); }
const object = (value: unknown): value is Record<string, unknown> => !!value && typeof value === "object" && !Array.isArray(value);
const positive = (value: unknown): value is number => typeof value === "number" && Number.isSafeInteger(value) && value > 0;
const nullableString = (value: unknown) => value === null || typeof value === "string";
const hash = (value: unknown) => typeof value === "string" && /^[0-9a-f]{64}$/.test(value);
const uuid = (value: unknown): value is string => typeof value === "string"
  && /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(value);

type RegisterScope = { organizationId: number; dealId: number };

async function response(path: string, register?: RegisterScope): Promise<Response> {
  let result: Response;
  try { result = await fetch(path, { cache: "no-store", method: "GET" }); }
  catch { throw new DocumentRegisterError("Сеть недоступна. Повторите загрузку реестра."); }
  if (!result.ok) {
    if (result.status === 404 && register) {
      let value: unknown;
      try { value = await result.json(); } catch { /* Keep the generic error for an unverified response. */ }
      if (object(value) && object(value.detail) && value.detail.code === "deal_organization_pending"
        && value.detail.organization_id === register.organizationId && value.detail.deal_id === register.dealId)
        throw new DocumentRegisterOrganizationPending();
    }
    const labels: Record<number, string> = { 401: "Войдите в систему.", 403: "Недостаточно прав для выбранной книги и сделки.", 404: "Документ или сделка недоступны в выбранном юрлице.", 409: "Требуется сверка версии или оригинала.", 422: "Некорректные параметры реестра.", 503: "Сервис юридических лиц недоступен." };
    throw new DocumentRegisterError(`${result.status}: ${labels[result.status] || "Не удалось загрузить документы."}`, result.status);
  }
  return result;
}
async function json(path: string, register?: RegisterScope): Promise<unknown> {
  const result = await response(path, register);
  try { return await result.json(); }
  catch { throw new DocumentRegisterError("Сервис вернул некорректный ответ."); }
}
function validClientIdentity(value: unknown): boolean {
  if (!object(value)) return false;
  if (value.status === "unresolved") return value.counterparty_id === null;
  const snapshot = value.snapshot;
  return value.status === "confirmed" && positive(value.counterparty_id) && object(snapshot)
    && snapshot.id === value.counterparty_id && typeof snapshot.name === "string"
    && nullableString(snapshot.unp) && positive(snapshot.revision) && typeof snapshot.is_active === "boolean"
    && (snapshot.merged_into_id === null || positive(snapshot.merged_into_id));
}
function invalid(): never { throw new DocumentRegisterError("Сервис вернул некорректный или чужой реестр."); }
function scope(org: string, dealId: string) {
  if (!registerId(org) || !registerId(dealId)) throw new DocumentRegisterError("Выберите юрлицо и точную сделку.");
  return `/api/sales/organizations/${org}/deals/${dealId}`;
}

function preparationDraft(value: unknown): value is ShipmentPreparationDraftSummary {
  return object(value) && (value.kind === "tn" || value.kind === "ttn")
    && nullableString(value.number) && nullableString(value.date) && positive(value.revision)
    && typeof value.saved_by === "string" && typeof value.saved_at === "string"
    && Number.isFinite(Date.parse(value.saved_at)) && value.status === "preparation_draft";
}

export async function fetchShipmentPreparationRegister(org: string, sourceKeys: string[]): Promise<ShipmentDraftRegistry> {
  if (!registerId(org) || !Array.isArray(sourceKeys) || sourceKeys.length < 1 || sourceKeys.length > 100
    || sourceKeys.some((key) => !uuid(key)) || new Set(sourceKeys.map((key) => key.toLowerCase())).size !== sourceKeys.length) invalid();
  const params = new URLSearchParams();
  sourceKeys.forEach((key) => params.append("source_key", key.toLowerCase()));
  const value = await json(`/api/accounting/organizations/${org}/shipment-tn-ttn-drafts?${params}`);
  if (!object(value) || value.organization_id !== Number(org) || !Array.isArray(value.items)
    || value.items.length !== sourceKeys.length) invalid();
  const expected = new Set(sourceKeys.map((key) => key.toLowerCase()));
  const seen = new Set<string>();
  for (const item of value.items) {
    if (!object(item) || !uuid(item.source_key) || !expected.has(item.source_key.toLowerCase())
      || seen.has(item.source_key.toLowerCase()) || !["verified", "unavailable"].includes(item.status as string)
      || !Array.isArray(item.preparation_documents) || !item.preparation_documents.every(preparationDraft)) invalid();
    const drafts = item.preparation_documents as ShipmentPreparationDraftSummary[];
    if (item.status === "unavailable" && drafts.length > 0) invalid();
    if (new Set(drafts.map((draft) => draft.kind)).size !== drafts.length) invalid();
    seen.add(item.source_key.toLowerCase());
  }
  if (seen.size !== expected.size) invalid();
  return value as ShipmentDraftRegistry;
}

function item(value: unknown, org: string, dealId: string): DocumentRegisterItem {
  if (!object(value) || !positive(value.id) || value.organization_id !== Number(org) || value.deal_id !== Number(dealId)
    || !positive(value.version) || typeof value.amount !== "string" || !/^-?\d+(\.\d+)?$/.test(value.amount)
    || !["kind", "number", "status", "reserve_status", "original_state"].every((key) => typeof value[key] === "string")
    || !["currency", "created_at", "issued_at", "valid_until", "onec_ref", "content_sha256", "replacement_reason"].every((key) => nullableString(value[key]))
    || !["payment_terms", "delivery_terms", "draft_edit_token"].every((key) => nullableString(value[key]))
    || (value.draft_edit_token !== null && !hash(value.draft_edit_token))
    || (value.draft_edit_token !== null && (value.status !== "draft" || value.original_state !== "draft"))
    || !["supersedes_id", "superseded_by_id"].every((key) => value[key] === null || positive(value[key]))
    || typeof value.original_available !== "boolean" || typeof value.preview_available !== "boolean"
    || (value.cancellation_allowed !== undefined && typeof value.cancellation_allowed !== "boolean")) invalid();
  if (value.expiry_reminder_at !== undefined && value.expiry_reminder_at !== null
    && (typeof value.expiry_reminder_at !== "string" || !Number.isFinite(Date.parse(value.expiry_reminder_at)))) invalid();
  return value as DocumentRegisterItem;
}
function shipment(value: unknown, org: string): value is ShipmentDocumentReference {
  return object(value) && positive(value.act_id) && positive(value.document_id) && positive(value.document_version)
    && hash(value.content_sha256) && typeof value.source_key === "string" && /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(value.source_key)
    && typeof value.operation_date === "string" && Number.isFinite(Date.parse(value.operation_date))
    && typeof value.actor === "string" && typeof value.evidence === "string" && typeof value.line_count === "number" && Number.isInteger(value.line_count) && value.line_count > 0
    && value.status === "verified_internal_act" && value.tn_ttn_status === "not_certified"
    && (value.can_open_wms_original === undefined || value.can_open_wms_original === false)
    && (value.draft_summaries === undefined || value.draft_summaries === null
      || (Array.isArray(value.draft_summaries) && value.draft_summaries.length <= 2
        && value.draft_summaries.every((draft) => object(draft) && (draft.kind === "tn" || draft.kind === "ttn")
          && nullableString(draft.number) && positive(draft.revision))
        && new Set(value.draft_summaries.map((draft) => draft.kind)).size === value.draft_summaries.length))
    && value.document_url === `/api/wms/organizations/${org}/physical-shipments/by-key/${value.source_key}/document`;
}

function waybillReference(value: unknown): value is Omit<PaperWaybill, "series" | "kind" | "status"> & { status: string } {
  return object(value) && positive(value.id) && positive(value.document_id) && positive(value.cargo_revision)
    && typeof value.number === "string" && typeof value.status === "string"
    && typeof value.date === "string" && /^\d{4}-\d{2}-\d{2}$/.test(value.date)
    && (value.status === "issued" ? positive(value.act_id) : value.act_id === null);
}

function paperWaybill(value: unknown): value is PaperWaybill {
  return object(value) && (value.kind === "tn" || value.kind === "ttn") && typeof value.series === "string"
    && waybillReference(value) && ["registered", "issued", "cancelled", "superseded"].includes(value.status);
}

function electronicWaybill(value: unknown): value is ElectronicWaybill {
  return waybillReference(value) && !("kind" in value)
    && ["pending", "accepted", "rejected", "issued", "superseded"].includes(value.status);
}

function registerWaybills<T extends { id: number; document_id: number }>(
  rows: unknown, invoiceIds: Set<number>, valid: (row: unknown) => row is T,
) {
  return rows === undefined || (Array.isArray(rows) && rows.every((row) => valid(row) && invoiceIds.has(row.document_id))
    && new Set(rows.map((row) => row.id)).size === rows.length);
}

export async function fetchRegisterOrganizations(): Promise<RegisterOrganization[]> {
  const value = await json("/api/sales/document-register/organizations");
  if (!Array.isArray(value) || !value.every((row) => object(row) && positive(row.id) && typeof row.name === "string" && typeof row.unp === "string")) invalid();
  return value as RegisterOrganization[];
}
export async function fetchDocumentRegister(org: string, dealId: string, kind = "", after = 0): Promise<DocumentRegisterPage> {
  const base = scope(org, dealId);
  if (!Number.isSafeInteger(after) || after < 0 || !["", "invoice", "contract", "order"].includes(kind)) invalid();
  const params = new URLSearchParams({ after_id: String(after), limit: "50" });
  if (kind) params.set("kind", kind);
  const value = await json(`${base}/document-register?${params}`, { organizationId: Number(org), dealId: Number(dealId) });
  if (!object(value) || value.organization_id !== Number(org) || value.deal_id !== Number(dealId) || !Array.isArray(value.items)
    || !(value.next_after_id === null || positive(value.next_after_id))
    || !validClientIdentity(value.client_identity)
    || !object(value.coverage) || value.coverage.sales_documents !== "available" || value.coverage.settlements !== "separate_chief_register"
    || !["unavailable", "internal_acts_only"].includes(value.coverage.shipments as string)
    || !["not_connected", "not_certified"].includes(value.coverage.tn_ttn as string)
    || !Array.isArray(value.shipment_documents) || !value.shipment_documents.every((row) => shipment(row, org))) invalid();
  const items = value.items.map((row) => item(row, org, dealId));
  if (items.some((row, i) => row.id <= (i ? items[i - 1].id : after)) || (value.next_after_id !== null && value.next_after_id !== items.at(-1)?.id)) invalid();
  const invoiceIds = new Set(items.filter((row) => row.kind === "invoice").map((row) => row.id));
  if (!registerWaybills(value.paper_waybills, invoiceIds, paperWaybill)
      || !registerWaybills(value.electronic_waybills, invoiceIds, electronicWaybill)) invalid();
  return { ...value, items } as DocumentRegisterPage;
}

function waybillTransport(value: unknown): value is WaybillTransport {
  return object(value) && Object.entries(value).every(([key, field]) =>
    ["vehicle", "driver", "destination"].includes(key) && typeof field === "string" && field.trim());
}

async function fetchWaybill<T>(org: string, dealId: string, documentId: number, id: number,
  channel: "paper-waybills" | "electronic-waybills", valid: (row: unknown) => row is T): Promise<T & WaybillCargo> {
  if (!positive(documentId) || !positive(id)) invalid();
  const value = await json(`${scope(org, dealId)}/document-register/${documentId}/${channel}/${id}`);
  if (!object(value) || value.organization_id !== Number(org) || value.deal_id !== Number(dealId)
    || value.id !== id || value.document_id !== documentId || !positive(value.document_version)
    || (value.invoice_number !== undefined && (typeof value.invoice_number !== "string" || !value.invoice_number.trim()))
    || !object(value.packaging) || !positive(value.packaging.places) || typeof value.packaging.gross_mass_kg !== "string"
    || !Array.isArray(value.lines) || value.lines.length === 0 || !value.lines.every((row) => object(row)
      && positive(row.line_no) && typeof row.sku_code === "string" && typeof row.qty === "string"
      && (row.product_name === undefined || (typeof row.product_name === "string" && !!row.product_name.trim())))
    || (value.document_transport !== undefined && !waybillTransport(value.document_transport))
    || (value.transport_update !== undefined && (channel !== "paper-waybills" || value.kind !== "ttn" || value.status !== "issued"
      || !waybillTransport(value.transport_update)))
    || !valid(value)) invalid();
  return value as T & WaybillCargo;
}

export function fetchPaperWaybill(org: string, dealId: string, documentId: number, id: number): Promise<PaperWaybillDetail> {
  return fetchWaybill(org, dealId, documentId, id, "paper-waybills", paperWaybill);
}

export function fetchElectronicWaybill(org: string, dealId: string, documentId: number, id: number): Promise<ElectronicWaybillDetail> {
  return fetchWaybill(org, dealId, documentId, id, "electronic-waybills", electronicWaybill);
}
export async function fetchRegisterDocument(org: string, dealId: string, id: number): Promise<DocumentRegisterItem> {
  if (!positive(id)) invalid();
  const result = item(await json(`${scope(org, dealId)}/document-register/${id}`), org, dealId);
  if (result.id !== id) invalid();
  return result;
}
export async function fetchRegisterOriginal(org: string, dealId: string, id: number): Promise<string> {
  if (!positive(id)) invalid();
  const result = await response(`${scope(org, dealId)}/documents/${id}/original`);
  if (!result.headers.get("Content-Type")?.includes("text/html")) invalid();
  return result.text();
}
