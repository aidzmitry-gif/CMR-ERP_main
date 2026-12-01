/** Strict saved-CallLog protocol. No storage, automatic retries or UI ownership. */
export interface CallCreationScope {
  readonly callId: number;
  readonly organizationId: number;
  readonly installationRevision: number;
}
export interface CallCreationSnapshot {
  readonly id: number;
  readonly call_id: string;
  readonly phone_e164: string | null;
  readonly owner_id: number | null;
  readonly counterparty_id: number | null;
  readonly contact_id: number | null;
  readonly deal_id: number | null;
}
export interface CallCreationCommand {
  readonly version: 2;
  readonly request_key: string;
  readonly organization_id: number;
  readonly installation_revision: number;
  readonly call_token: string;
  readonly expected_principal: string;
}
/** Read-only historical hash shape; never accepted by the command sender. */
type HistoricalCallCreationCommand = Omit<CallCreationCommand, "version" | "expected_principal"> & { readonly version: 1 };
export interface CallCreatedDeal {
  readonly id: number;
  readonly number: string;
  readonly title: string;
  readonly counterparty: string;
  readonly counterparty_id: number | null;
  readonly branch_id: number | null;
  readonly crm_client_id: number | null;
  readonly crm_contact_id: number | null;
  readonly owner_id: number;
  readonly owner: string;
  readonly amount: "0.00";
  readonly stage: "new";
  readonly funnel: "new_clients";
}
export interface CallCreationReceipt {
  readonly version: 1 | 2;
  readonly call_id: number;
  readonly organization_id: number;
  /** Historical creation revision; may differ from the current GET envelope. */
  readonly installation_revision: number;
  readonly request_key: string;
  readonly request_hash: string;
  /** Historical author, NEVER the current authenticated principal. */
  readonly actor: string;
  readonly created_at: string;
  readonly original_call: CallCreationSnapshot;
  readonly original_result: CallCreatedDeal;
}
export interface CallCreationContext {
  readonly version: 2;
  readonly current_principal: string;
  readonly organization_id: number;
  readonly installation_revision: number;
  readonly call: CallCreationSnapshot;
  readonly call_token: string;
  readonly state: "not_created" | "created" | "link_changed";
  readonly receipt: CallCreationReceipt | null;
}
export interface FrozenCallCreation {
  readonly scope: CallCreationScope;
  readonly expectedPrincipal: string;
  readonly requestKey: string;
  readonly bodyJson: string;
  readonly requestHash: string;
  readonly originalCall: CallCreationSnapshot;
}
export type CallCreatedDealIdentity = Pick<CallCreatedDeal,
  "id" | "counterparty_id" | "branch_id" | "crm_client_id" | "crm_contact_id"> & { readonly owner_id: number | null };
type Phase = "prepare" | "read" | "write";
type Outcome = "not_sent" | "rejected" | "unknown";
export class CallCreationApiError extends Error {
  constructor(message: string, readonly phase: Phase, readonly outcome: Outcome, readonly status?: number) {
    super(message);
    this.name = "CallCreationApiError";
  }
}

const INT32_MAX = 2_147_483_647;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const DIGEST = /^[0-9a-f]{64}$/;
const SNAPSHOT_KEYS = ["id", "call_id", "phone_e164", "owner_id", "counterparty_id", "contact_id", "deal_id"];
const COMMAND_KEYS = ["version", "request_key", "organization_id", "installation_revision", "call_token", "expected_principal"];
const RESULT_KEYS = ["id", "number", "title", "counterparty", "counterparty_id", "branch_id", "crm_client_id",
  "crm_contact_id", "owner_id", "owner", "amount", "stage", "funnel"];
const RECEIPT_KEYS = ["version", "call_id", "organization_id", "installation_revision", "request_key", "request_hash",
  "actor", "created_at", "original_call", "original_result"];
const CONTEXT_KEYS = ["version", "current_principal", "organization_id", "installation_revision", "call", "call_token", "state", "receipt"];
const object = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const exact = (v: unknown, keys: readonly string[]): v is Record<string, unknown> => object(v)
  && Object.keys(v).length === keys.length && keys.every(key => Object.hasOwn(v, key));
const integer = (v: unknown): v is number => typeof v === "number" && Number.isSafeInteger(v);
const positive = (v: unknown): v is number => integer(v) && v > 0;
const int32 = (v: unknown): v is number => positive(v) && v <= INT32_MAX;
// These nullable fields are StrictInt | None in the server DTO, without gt=0.
const nullableInteger = (v: unknown): v is number | null => v === null || integer(v);
const nullableString = (v: unknown): v is string | null => v === null || typeof v === "string";
// Compare the entire match: JavaScript's $ alone also accepts a final newline.
const matches = (pattern: RegExp, value: string) => pattern.exec(value)?.[0] === value;
const principal = (v: unknown): v is string => typeof v === "string" && matches(/^app_user:[1-9][0-9]*$/, v);
function invalid(): never { throw new Error("Ответ или команда не соответствуют сохранённому звонку. Требуется сверка."); }
function scopeOf(value: unknown): CallCreationScope {
  if (!exact(value, ["callId", "organizationId", "installationRevision"]) || !positive(value.callId)
    || !int32(value.organizationId) || !int32(value.installationRevision)) invalid();
  return Object.freeze({ callId: value.callId, organizationId: value.organizationId, installationRevision: value.installationRevision });
}
function snapshotOf(value: unknown): CallCreationSnapshot {
  if (!exact(value, SNAPSHOT_KEYS) || !positive(value.id) || typeof value.call_id !== "string"
    || !nullableString(value.phone_e164) || !nullableInteger(value.owner_id) || !nullableInteger(value.counterparty_id)
    || !nullableInteger(value.contact_id) || !nullableInteger(value.deal_id)) invalid();
  return Object.freeze({ ...value }) as unknown as CallCreationSnapshot;
}
function commandOf(value: unknown): CallCreationCommand {
  if (!exact(value, COMMAND_KEYS) || value.version !== 2 || typeof value.request_key !== "string" || !matches(UUID, value.request_key)
    || !int32(value.organization_id) || !int32(value.installation_revision)
    || typeof value.call_token !== "string" || !matches(DIGEST, value.call_token) || !principal(value.expected_principal)) invalid();
  return Object.freeze({ version: 2, request_key: value.request_key, organization_id: value.organization_id,
    installation_revision: value.installation_revision, call_token: value.call_token, expected_principal: value.expected_principal });
}
function resultOf(value: unknown): CallCreatedDeal {
  if (!exact(value, RESULT_KEYS) || !positive(value.id) || !positive(value.owner_id)
    || !["number", "title", "counterparty", "owner"].every(key => typeof value[key] === "string")
    || !["counterparty_id", "branch_id", "crm_client_id", "crm_contact_id"].every(key => nullableInteger(value[key]))
    || value.amount !== "0.00" || value.stage !== "new" || value.funnel !== "new_clients") invalid();
  return Object.freeze({ ...value }) as unknown as CallCreatedDeal;
}
function timestamp(value: unknown): value is string {
  if (typeof value !== "string") return false;
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})?$/.exec(value);
  if (!m) return false;
  const [year, month, day, hour, minute, second] = m.slice(1).map(Number);
  const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
  const days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
  return year > 0 && month >= 1 && month <= 12 && day >= 1 && day <= days[month - 1]
    && hour <= 23 && minute <= 59 && second <= 59 && Number.isFinite(Date.parse(value));
}
function canonical(value: unknown): string {
  if (object(value)) return `{${Object.keys(value).sort().map(key => `${JSON.stringify(key)}:${canonical(value[key])}`).join(",")}}`;
  return JSON.stringify(value);
}
async function hash(value: unknown): Promise<string> {
  if (!globalThis.crypto?.subtle) throw new Error("Для проверки команды требуется защищённое соединение.");
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(canonical(value)));
  return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("");
}
const tokenOf = (call: CallCreationSnapshot) => hash({ version: 1, call });
const hashOf = (callId: number, command: CallCreationCommand | HistoricalCallCreationCommand) => hash({ call_id: callId, create: true, creation_command: command });

async function receiptOf(value: unknown, scope: CallCreationScope): Promise<CallCreationReceipt> {
  if (!exact(value, RECEIPT_KEYS) || (value.version !== 1 && value.version !== 2) || value.call_id !== scope.callId
    || value.organization_id !== scope.organizationId || !int32(value.installation_revision)
    || typeof value.request_key !== "string" || !matches(UUID, value.request_key)
    || typeof value.request_hash !== "string" || !matches(DIGEST, value.request_hash)
    || !principal(value.actor) || !timestamp(value.created_at)) invalid();
  // Snapshot every field before the first await; never retain the caller's mutable DTO.
  const receipt = { ...value, original_call: snapshotOf(value.original_call), original_result: resultOf(value.original_result) } as unknown as CallCreationReceipt;
  if (receipt.original_call.id !== scope.callId || receipt.original_call.deal_id !== null
    || receipt.original_result.owner_id !== receipt.original_call.owner_id
    || receipt.original_result.number !== `CRM-CALL-${scope.callId}`) invalid();
  const fields = { request_key: receipt.request_key, organization_id: receipt.organization_id,
    installation_revision: receipt.installation_revision, call_token: await tokenOf(receipt.original_call) };
  // V1 hashes must not acquire even an optional principal. In v2 actor is the
  // historical expected principal, independently of the currently authenticated reader.
  const command: HistoricalCallCreationCommand | CallCreationCommand = receipt.version === 1
    ? { version: 1, ...fields } : { version: 2, ...fields, expected_principal: receipt.actor };
  if (await hashOf(scope.callId, command) !== receipt.request_hash) invalid();
  return Object.freeze(receipt);
}
async function contextOf(value: unknown, scope: CallCreationScope): Promise<CallCreationContext> {
  if (!exact(value, CONTEXT_KEYS) || value.version !== 2 || !principal(value.current_principal) || value.organization_id !== scope.organizationId
    || value.installation_revision !== scope.installationRevision || typeof value.call_token !== "string"
    || !matches(DIGEST, value.call_token) || !["not_created", "created", "link_changed"].includes(String(value.state))) invalid();
  const current: Record<string, unknown> & { call: CallCreationSnapshot } = { ...value, call: snapshotOf(value.call) };
  // Start decoding the receipt before yielding, so its input is also captured synchronously.
  const receipt = current.receipt === null ? null : await receiptOf(current.receipt, scope);
  if (current.call.id !== scope.callId || await tokenOf(current.call) !== current.call_token) invalid();
  const state = receipt && current.call.deal_id === receipt.original_result.id ? "created"
    : receipt || current.call.deal_id !== null ? "link_changed" : "not_created";
  if (state !== current.state) invalid();
  return Object.freeze({ version: 2, current_principal: current.current_principal as string,
    organization_id: scope.organizationId, installation_revision: scope.installationRevision,
    call: current.call, call_token: current.call_token as string, state, receipt });
}
function failure(phase: Phase, outcome: Outcome, status?: number): CallCreationApiError {
  const message = outcome === "unknown" ? "Исход создания сделки неизвестен. Требуется сверка исходной команды."
    : outcome === "rejected" ? "Сервер отклонил создание сделки. Проверьте текущий доступ и контекст звонка."
      : "Не удалось проверить контекст или подготовить команду звонка. Запрос создания не отправлен.";
  return new CallCreationApiError(message, phase, outcome, status);
}

/** Pure decoder: current context plus immutable history, not permission to hand off a draft. */
export async function decodeCallCreationContext(value: unknown, expected: CallCreationScope): Promise<CallCreationContext> {
  try { return await contextOf(value, scopeOf(expected)); }
  catch { throw failure("read", "not_sent"); }
}
export async function prepareCallCreation(scope: CallCreationScope, context: unknown, requestKey: string): Promise<FrozenCallCreation> {
  try {
    const capturedScope = scopeOf(scope);
    // Validate the supplied key before hashing/awaiting; never generate a substitute.
    if (typeof requestKey !== "string" || !matches(UUID, requestKey)) invalid();
    const checked = await contextOf(context, capturedScope);
    if (checked.state !== "not_created") invalid();
    const command = commandOf({ version: 2, request_key: requestKey, organization_id: capturedScope.organizationId,
      installation_revision: capturedScope.installationRevision, call_token: checked.call_token, expected_principal: checked.current_principal });
    return Object.freeze({ scope: capturedScope, expectedPrincipal: checked.current_principal, requestKey,
      bodyJson: JSON.stringify({ create: true, creation_command: command }),
      requestHash: await hashOf(capturedScope.callId, command), originalCall: checked.call });
  } catch { throw failure("prepare", "not_sent"); }
}
async function frozenOf(value: unknown): Promise<FrozenCallCreation> {
  if (!exact(value, ["scope", "expectedPrincipal", "requestKey", "bodyJson", "requestHash", "originalCall"]) || typeof value.bodyJson !== "string"
    || typeof value.requestHash !== "string" || !matches(DIGEST, value.requestHash)
    || typeof value.requestKey !== "string" || !matches(UUID, value.requestKey) || !principal(value.expectedPrincipal)) invalid();
  const captured = { scope: scopeOf(value.scope), expectedPrincipal: value.expectedPrincipal, requestKey: value.requestKey, bodyJson: value.bodyJson,
    requestHash: value.requestHash, originalCall: snapshotOf(value.originalCall) };
  const body: unknown = JSON.parse(captured.bodyJson);
  if (!exact(body, ["create", "creation_command"]) || body.create !== true) invalid();
  const command = commandOf(body.creation_command);
  if (JSON.stringify({ create: true, creation_command: command }) !== captured.bodyJson
    || command.expected_principal !== captured.expectedPrincipal
    || command.request_key !== captured.requestKey || command.organization_id !== captured.scope.organizationId
    || command.installation_revision !== captured.scope.installationRevision || captured.originalCall.id !== captured.scope.callId
    || captured.originalCall.deal_id !== null || await tokenOf(captured.originalCall) !== command.call_token
    || await hashOf(captured.scope.callId, command) !== captured.requestHash) invalid();
  return Object.freeze(captured);
}
function rejectionBody(value: unknown): boolean {
  return object(value) && (typeof value.detail === "string" && value.detail.length > 0
    || Array.isArray(value.detail) && value.detail.length > 0 && value.detail.every(item => object(item)
      && typeof item.msg === "string" && typeof item.type === "string" && Array.isArray(item.loc)
      && item.loc.every(part => typeof part === "string" || integer(part))));
}
async function request(path: string, phase: "read" | "write", body?: string): Promise<unknown> {
  let response: Response;
  try {
    response = await fetch(path, { method: phase === "write" ? "POST" : "GET", cache: "no-store",
      mode: "same-origin", credentials: "same-origin", redirect: "error",
      ...(body === undefined ? {} : { headers: { "Content-Type": "application/json" }, body }) });
  } catch { throw failure(phase, phase === "write" ? "unknown" : "not_sent"); }
  let value: unknown;
  try { value = await response.json(); }
  catch { throw failure(phase, phase === "write" ? "unknown" : "not_sent", response.status); }
  if (response.redirected || response.type === "opaqueredirect")
    throw failure(phase, phase === "write" ? "unknown" : "not_sent", response.status);
  if (response.status !== (phase === "write" ? 201 : 200)) {
    const rejected = [401, 403, 404, 409, 422].includes(response.status) && rejectionBody(value);
    throw failure(phase, phase === "write" ? rejected ? "rejected" : "unknown" : "not_sent", response.status);
  }
  return value;
}
export async function fetchCallCreationContext(scope: CallCreationScope): Promise<CallCreationContext> {
  let captured: CallCreationScope;
  try { captured = scopeOf(scope); } catch { throw failure("read", "not_sent"); }
  const path = `/api/sales/calls/${captured.callId}/deal-creation-context?expected_organization_id=${captured.organizationId}`
    + `&expected_installation_revision=${captured.installationRevision}&version=2`;
  const value = await request(path, "read");
  return decodeCallCreationContext(value, captured);
}
/** Existing Deal GET, with mandatory identity fields and no display-name/default fallback. */
export async function fetchCallCreatedDealIdentity(dealId: number): Promise<CallCreatedDealIdentity> {
  if (!integer(dealId) || dealId <= 0 || dealId > INT32_MAX) throw failure("read", "not_sent");
  const value = await request(`/api/sales/deals/${dealId}`, "read");
  const fields = ["counterparty_id", "branch_id", "crm_client_id", "crm_contact_id", "owner_id"] as const;
  if (!object(value) || value.id !== dealId || fields.some(key => !Object.hasOwn(value, key)
    || (value[key] !== null && (!integer(value[key]) || (value[key] as number) <= 0 || (value[key] as number) > INT32_MAX))))
    throw failure("read", "not_sent");
  return Object.freeze({ id: dealId, counterparty_id: value.counterparty_id as number | null, branch_id: value.branch_id as number | null,
    crm_client_id: value.crm_client_id as number | null, crm_contact_id: value.crm_contact_id as number | null, owner_id: value.owner_id as number | null });
}
export function matchesCallCreatedDealIdentity(current: CallCreatedDealIdentity, original: CallCreatedDeal): boolean {
  return ["id", "counterparty_id", "branch_id", "crm_client_id", "crm_contact_id", "owner_id"].every(
    key => current[key as keyof CallCreatedDealIdentity] === original[key as keyof CallCreatedDealIdentity]);
}
/** Caller must separately arrange durable storage; this helper promises none. */
export async function postCallCreation(input: FrozenCallCreation, beforeSend?: () => boolean): Promise<CallCreationContext> {
  let captured: FrozenCallCreation;
  try { captured = await frozenOf(input); } catch { throw failure("prepare", "not_sent"); }
  if (beforeSend) {
    try { if (!beforeSend()) throw failure("prepare", "not_sent"); }
    catch { throw failure("prepare", "not_sent"); }
  }
  const value = await request(`/api/sales/calls/${captured.scope.callId}/link-deal`, "write", captured.bodyJson);
  try {
    const context = await contextOf(value, captured.scope);
    if (!matchesCallCreationReceipt(context, captured)) invalid();
    // A replay after manual relink is still an exact receipt; state remains link_changed.
    return context;
  } catch { throw failure("write", "unknown", 201); }
}

/** Compare an already decoded GET/POST with the live immutable command, never a storage witness. */
export function matchesCallCreationReceipt(context: CallCreationContext, command: FrozenCallCreation): boolean {
  const receipt = context.receipt;
  return Boolean(receipt && receipt.version === 2 && context.current_principal === command.expectedPrincipal
    && context.call.id === command.scope.callId && context.organization_id === command.scope.organizationId
    && context.installation_revision === command.scope.installationRevision
    && receipt.call_id === command.scope.callId && receipt.organization_id === command.scope.organizationId
    && receipt.actor === command.expectedPrincipal && receipt.request_key === command.requestKey
    && receipt.request_hash === command.requestHash && receipt.installation_revision === command.scope.installationRevision
    && canonical(receipt.original_call) === canonical(command.originalCall));
}
