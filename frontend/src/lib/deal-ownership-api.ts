import { registerId } from "./document-register-api";
import { assertInvoiceOwner, frozenInvoiceV2Request, invoiceV2Request, loadInvoiceV2Journal,
  beginLegacyOwnershipAdmission, checkLegacyOwnershipAdmission, endLegacyOwnershipAdmission,
  saveInvoiceV2Journal, sendInvoiceV2Journal, verifyInvoiceV2Envelope,
  type InvoiceOwnerLease, type InvoiceV2Journal, type LegacyOwnershipAdmission,
  type LegacyOwnershipAdmissionAction } from "./invoice-issuance-api";

export type OwnershipSnapshot = {
  deal_id: number; number: string; counterparty: string; owner_id: number | null;
  documents: { id: number; version: number; number: string; kind: string; amount: string; content_sha256: string | null; superseded_by_id: number | null }[];
};
export type OwnershipPreview = { assigned: boolean; snapshot: OwnershipSnapshot };
export type OwnershipCommand = { org: string; dealId: string; endpoint: string; body: string };
export class OwnershipError extends Error {
  constructor(message: string, readonly status?: number, readonly uncertain = false) { super(message); }
}
const object = (v: unknown): v is Record<string, unknown> => !!v && typeof v === "object" && !Array.isArray(v);
const positive = (v: unknown) => typeof v === "number" && Number.isSafeInteger(v) && v > 0;
const nullableId = (v: unknown) => v === null || positive(v);
function base(org: string, deal: string) {
  if (!registerId(org) || !registerId(deal)) throw new OwnershipError("Выберите организацию и точную сделку.");
  return `/api/sales/organizations/${org}/deals/${deal}`;
}
function snapshot(v: unknown, deal: string): v is OwnershipSnapshot {
  return object(v) && v.deal_id === Number(deal) && typeof v.number === "string" && typeof v.counterparty === "string" && nullableId(v.owner_id)
    && Array.isArray(v.documents) && v.documents.every(d => object(d) && positive(d.id) && positive(d.version)
      && typeof d.number === "string" && typeof d.kind === "string" && typeof d.amount === "string" && /^-?\d+(\.\d+)?$/.test(d.amount)
      && (d.content_sha256 === null || typeof d.content_sha256 === "string") && nullableId(d.superseded_by_id));
}
const canonical = (v: unknown): string => JSON.stringify(v, (_key, value) => object(value) ? Object.fromEntries(Object.keys(value).sort().map(k => [k, value[k]])) : value);
async function request(endpoint: string, body?: string): Promise<unknown> {
  const controller = new AbortController(); let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([(async () => {
      const res = await fetch(endpoint, { method: body ? "POST" : "GET", cache: "no-store",
        credentials: "same-origin", redirect: "error", headers: body ? { "Content-Type": "application/json" } : undefined,
        body, signal: controller.signal });
      if (!res.ok) {
        const labels: Record<number, string> = { 401: "Войдите в систему.", 403: "Подтверждение организации доступно главному бухгалтеру с доступом к этой сделке и организации.", 404: "Сделка недоступна в выбранной организации.", 409: "Факты изменились или принадлежность уже подтверждена. Проверьте заново.", 422: "Проверьте основание и данные сделки.", 503: "Сервис организаций недоступен." };
        const uncertain = Boolean(body) && (res.status >= 500 || res.status === 408 || res.status === 429);
        throw new OwnershipError(`${res.status}: ${labels[res.status] || "Ошибка проверки принадлежности."}`, res.status, uncertain);
      }
      try { return await res.json(); } catch { throw new OwnershipError("Некорректный ответ о принадлежности сделки.", undefined, Boolean(body)); }
    })(), new Promise<never>((_resolve, reject) => {
      timer = setTimeout(() => {
        controller.abort();
        reject(new OwnershipError(body ? "Время ожидания истекло. Исходное подтверждение сохранено для сверки."
          : "Время ожидания истекло. Повторите загрузку.", 408, Boolean(body)));
      }, 15_000);
    })]);
  } catch (error) {
    if (error instanceof OwnershipError) throw error;
    throw new OwnershipError(body ? "Результат подтверждения организации неизвестен. Повторите исходный запрос." : "Не удалось проверить принадлежность сделки.", undefined, Boolean(body));
  } finally { if (timer) clearTimeout(timer); }
}
export async function previewOwnership(org: string, deal: string): Promise<OwnershipPreview> {
  const v = await request(`${base(org, deal)}/ownership-preview`);
  if (!object(v) || typeof v.assigned !== "boolean" || !snapshot(v.snapshot, deal)) throw new OwnershipError("Ответ относится к другой сделке или содержит некорректные данные.");
  return v as OwnershipPreview;
}
export function ownershipCommand(org: string, dealId: string, expected: OwnershipSnapshot, evidence: string): OwnershipCommand {
  const endpoint = `${base(org, dealId)}/ownership`;
  if (!snapshot(expected, dealId) || !evidence.trim() || evidence.trim().length > 1000) throw new OwnershipError("Проверьте просмотренные факты и основание.");
  return { org, dealId, endpoint, body: JSON.stringify({ expected_snapshot: expected, evidence: evidence.trim() }) };
}
function validate(v: unknown, deal: string): OwnershipCommand {
  if (!object(v) || typeof v.org !== "string" || v.dealId !== deal || typeof v.endpoint !== "string" || typeof v.body !== "string") throw new OwnershipError("Сохранённое подтверждение требует сверки.");
  const b = JSON.parse(v.body) as unknown;
  if (!object(b) || Object.keys(b).sort().join() !== "evidence,expected_snapshot" || typeof b.evidence !== "string"
    || !snapshot(b.expected_snapshot, deal) || v.endpoint !== ownershipCommand(v.org, deal, b.expected_snapshot, b.evidence).endpoint) throw new OwnershipError("Сохранённое подтверждение требует сверки.");
  return v as OwnershipCommand;
}
export async function claimOwnership(command: OwnershipCommand): Promise<void> {
  validate(command, command.dealId);
  const key = storageKey(command.dealId), raw = JSON.stringify(command);
  const admission = beginLegacyGate(command.dealId, "dispatch", raw);
  const expected = JSON.parse(command.body);
  try {
    if (sessionStorage.getItem(key) !== raw) throw new OwnershipError("Сначала сохраните точный исходный запрос организации. Отправка заблокирована.", undefined, true);
    checkLegacyGate(admission, "dispatch", raw);
    const v = await request(command.endpoint, command.body);
    if (sessionStorage.getItem(key) !== raw) throw new OwnershipError("Исходная запись изменилась во время подтверждения. Требуется сверка.", undefined, true);
    checkLegacyGate(admission, "dispatch", raw);
    if (!object(v) || v.organization_id !== Number(command.org) || v.deal_id !== Number(command.dealId)
      || !snapshot(v.snapshot, command.dealId) || canonical(v.snapshot) !== canonical(expected.expected_snapshot)
      || v.evidence !== expected.evidence || typeof v.actor !== "string" || !v.actor.trim()) throw new OwnershipError("Подтверждение не соответствует исходной сделке и фактам. Требуется повтор исходного запроса.", undefined, true);
  } catch (error) {
    if (error instanceof OwnershipError) throw error;
    throw new OwnershipError("Сохранённое подтверждение изменилось или недоступно. Требуется сверка.", undefined, true);
  } finally { endLegacyOwnershipAdmission(admission); }
}
const storageKey = (deal: string) => `erp-deal-ownership-pending-v1:${deal}`;
function beginLegacyGate(deal: string, action: LegacyOwnershipAdmissionAction, raw?: string): LegacyOwnershipAdmission {
  try { return beginLegacyOwnershipAdmission(deal, action, raw); }
  catch { throw new OwnershipError("Сохранённый запрос организации изменился или требует сверки. Новая отправка остановлена.", undefined, true); }
}
function checkLegacyGate(admission: LegacyOwnershipAdmission, action: LegacyOwnershipAdmissionAction, raw?: string): void {
  try { checkLegacyOwnershipAdmission(admission, action, raw); }
  catch { throw new OwnershipError("Сохранённый запрос организации изменился или требует сверки. Новая отправка остановлена.", undefined, true); }
}
export function loadOwnership(deal: string): OwnershipCommand | null {
  const key = storageKey(deal), admission = beginLegacyGate(deal, "read");
  try {
    const raw = sessionStorage.getItem(key);
    checkLegacyGate(admission, "read", raw ?? undefined);
    return raw === null ? null : validate(JSON.parse(raw), deal);
  } catch (error) {
    if (error instanceof OwnershipError) throw error;
    throw new OwnershipError("Не удалось прочитать сохранённое подтверждение организации. Требуется сверка; новый запрос остановлен.");
  } finally { endLegacyOwnershipAdmission(admission); }
}
export function saveOwnership(command: OwnershipCommand): void {
  validate(command, command.dealId);
  const key = storageKey(command.dealId), raw = JSON.stringify(command), admission = beginLegacyGate(command.dealId, "prepare");
  try {
    if (sessionStorage.getItem(key) !== null) throw new OwnershipError("Сначала подтвердите результат исходного запроса организации.");
    checkLegacyGate(admission, "prepare");
    sessionStorage.setItem(key, raw);
    if (sessionStorage.getItem(key) !== raw) throw new OwnershipError("Не удалось сохранить точный исходный запрос. Подтверждение не отправлено.");
  } catch (error) {
    if (error instanceof OwnershipError) throw error;
    throw new OwnershipError("Не удалось сохранить исходный запрос. Подтверждение не отправлено.");
  } finally { endLegacyOwnershipAdmission(admission); }
}
export function clearOwnership(deal: string, expected?: OwnershipCommand): boolean {
  if (!expected || expected.dealId !== deal) return false;
  try { validate(expected, deal); } catch { return false; }
  const key = storageKey(deal), raw = JSON.stringify(expected);
  let admission: LegacyOwnershipAdmission;
  try { admission = beginLegacyGate(deal, "clear", raw); } catch { return false; }
  try {
    if (sessionStorage.getItem(key) !== raw) return false;
    checkLegacyGate(admission, "clear", raw);
    sessionStorage.removeItem(key);
    return sessionStorage.getItem(key) === null;
  } catch { return false; }
  finally { endLegacyOwnershipAdmission(admission); }
}

function ownedBody(entry: InvoiceV2Journal): { expected_snapshot: OwnershipSnapshot; evidence: string } {
  const value = JSON.parse(entry.request.body) as unknown;
  if (entry.request.operation !== "ownership" || !object(value)
    || Object.keys(value).sort().join() !== "context,evidence,expected_snapshot"
    || !snapshot(value.expected_snapshot, entry.request.dealId)
    || typeof value.evidence !== "string" || !value.evidence.trim() || value.evidence.length > 1000) throw new OwnershipError("Исходное подтверждение требует сверки.");
  return value as { expected_snapshot: OwnershipSnapshot; evidence: string };
}
export function loadOwnedOwnership(lease: InvoiceOwnerLease): InvoiceV2Journal | null {
  const entry = loadInvoiceV2Journal(lease, "ownership");
  if (entry) ownedBody(entry);
  return entry;
}
export async function previewOwnedOwnership(lease: InvoiceOwnerLease): Promise<OwnershipPreview> {
  const { organization_id: org, expected_deal_identity: deal } = lease.context;
  const envelope = verifyInvoiceV2Envelope(await invoiceV2Request(lease,
    `/api/sales/organizations/${org}/deals/${deal.id}/ownership-preview-v2`, JSON.stringify({ context: lease.context })), lease.context);
  assertInvoiceOwner(lease);
  const value = envelope.result;
  if (Object.keys(envelope).sort().join() !== "context,result,version" || !object(value)
    || Object.keys(value).sort().join() !== "assigned,snapshot" || typeof value.assigned !== "boolean"
    || !snapshot(value.snapshot, String(deal.id))) throw new OwnershipError("Ответ просмотра не совпадает с исходной сделкой.");
  return value as OwnershipPreview;
}
export function prepareOwnedOwnership(lease: InvoiceOwnerLease, expected: OwnershipSnapshot, evidence: string): InvoiceV2Journal {
  assertInvoiceOwner(lease);
  ownershipCommand(String(lease.context.organization_id), String(lease.context.expected_deal_identity.id), expected, evidence);
  return saveInvoiceV2Journal(lease, frozenInvoiceV2Request(lease, "ownership", {
    expected_snapshot: expected, evidence: evidence.trim(),
  }));
}
export async function claimOwnedOwnership(lease: InvoiceOwnerLease, entry: InvoiceV2Journal): Promise<void> {
  const expected = ownedBody(entry);
  await sendInvoiceV2Journal(lease, entry, response => {
    const envelope = verifyInvoiceV2Envelope(response, entry.request.context), value = envelope.result;
    if (Object.keys(envelope).sort().join() !== "context,result,version" || !object(value)
      || Object.keys(value).sort().join() !== "actor,deal_id,evidence,organization_id,snapshot"
      || value.organization_id !== entry.request.context.organization_id || value.deal_id !== Number(entry.request.dealId)
      || !snapshot(value.snapshot, entry.request.dealId) || canonical(value.snapshot) !== canonical(expected.expected_snapshot)
      || value.evidence !== expected.evidence || typeof value.actor !== "string" || !value.actor.trim())
      throw new OwnershipError("Подтверждение не совпадает с неизменным исходным запросом.", undefined, true);
    return value;
  });
}
