"use client";

import { useInstanceOrganization,withInstanceOrganization } from "@/components/instance-organization-gate";

import { contractDraftAmountLabel,reservationStatusLabels as reserves,documentStatusLabels as statuses } from "@/lib/document-status-labels";
import { useCallback,useEffect,useRef,useState } from "react";

import { DealClientBinding } from "@/components/deal-client-binding";
import { DealDocumentCard } from "@/components/deal-document-card";
import { DealInvoiceFulfillment } from "@/components/deal-invoice-fulfillment";
import { InvoiceCancellation } from "@/components/erp/invoice-cancellation";
import { readJournal } from "@/lib/invoice-cancellation-api";
import { InvoicePhysicalShipment } from "@/components/erp/invoice-physical-shipment";
import { revealIssuedWaybill, ShipmentDocumentsRegister } from "@/components/erp/shipment-documents-register";
import { InvoiceNotificationRegister } from "@/components/invoice-notification-register";

import { Button } from "@/components/ui/button";
import { Select } from "@/components/ui/input";
import {
DocumentRegisterError,DocumentRegisterOrganizationPending,fetchDocumentRegister,fetchElectronicWaybill,fetchPaperWaybill,fetchRegisterDocument,
fetchRegisterOriginal,registerId,
type DocumentRegisterItem,type DocumentRegisterPage,type ElectronicWaybill,type ElectronicWaybillDetail,
type PaperWaybill,type PaperWaybillDetail,type ShipmentDocumentReference,type WaybillTransport
} from "@/lib/document-register-api";

const kinds: Record<string, string> = { invoice: "Счёт", contract: "Договор", order: "Заказ" };
const message = (e: unknown) => e instanceof Error ? e.message : "Не удалось загрузить документы.";
const registerUnavailable = (error: unknown) =>
  error instanceof DocumentRegisterError && [401, 403, 404].includes(error.status ?? 0);
const shipmentFragment = "#shipment-acts";
const reopenShipments = "deal-reopen-shipment-acts";
const waybillFragmentPrefix = (org: string, dealId: string) => `waybill-${org}-${dealId}-`;

function waybillFromLocation(org: string, dealId: string) {
  const prefix = `#${waybillFragmentPrefix(org, dealId)}`;
  const hash = window.location.hash;
  if (!hash.startsWith(prefix)) return null;
  const match = /^(paper|electronic)-([1-9]\d*)$/.exec(hash.slice(prefix.length));
  return match && registerId(match[2]) ? { hash, channel: match[1], id: Number(match[2]) } : null;
}

export function DealShipmentRegisterLink() {
  return <a className="text-sm font-medium text-accent underline" href={shipmentFragment}
    onClick={(event) => {
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || window.location.hash !== shipmentFragment) return;
      event.preventDefault();
      document.getElementById(shipmentFragment.slice(1))?.focus();
      window.dispatchEvent(new Event(reopenShipments));
    }}>
    Посмотреть акты отгрузки
  </a>;
}

type RegisterWorkspaceProps = { dealId: string; org?: string; initialDocumentId?: number; contractRevision?: number; preparationRevision?: number };

function DealDocumentRegisterWorkspace({ dealId, org, initialDocumentId, contractRevision = 0, preparationRevision = 0 }: RegisterWorkspaceProps) {
  const configured = String(useInstanceOrganization().id);
  if (org && org !== configured) return <p role="alert">Юрлицо ссылки не совпадает с настройкой установки.</p>;
  return <RegisterSelection key={`${dealId}/${org || ""}/${initialDocumentId ?? ""}`} dealId={dealId}
    contractRevision={contractRevision} preparationRevision={preparationRevision}
    initialDocumentId={Number.isSafeInteger(initialDocumentId) && initialDocumentId! > 0 ? initialDocumentId : undefined} />;
}

function RegisterSelection({ dealId, initialDocumentId, contractRevision, preparationRevision }: RegisterWorkspaceProps) {
  const org = String(useInstanceOrganization().id);
  return <section aria-label="Реестр документов сделки" className="space-y-3 rounded-xl border border-line bg-surface p-2 sm:p-4">
    <h2 className="font-semibold">Реестр документов сделки</h2>
    {!registerId(dealId) ? <p role="alert">Некорректный ID сделки.</p> : <>
      <p className="text-sm text-muted">Сделка ID {dealId}. Юрлицо задано в настройках установки.</p>
      <span className="text-sm text-muted">Юрлицо задано в настройках.</span>
      {org && !registerId(org) && <p role="alert">Некорректный ID юрлица.</p>}
      {registerId(org) && <RegisterBody key={`${org}/${dealId}`} org={org} dealId={dealId}
        initialDocumentId={initialDocumentId} contractRevision={contractRevision} preparationRevision={preparationRevision} />}
    </>}
  </section>;
}

function RegisterBody({ org, dealId, initialDocumentId, contractRevision = 0, preparationRevision = 0 }: RegisterWorkspaceProps & { org: string }) {
  // The installation gate mounts the register after the browser has loaded its scope.
  const [kind, setKind] = useState(() =>
    window.location.hash === shipmentFragment || waybillFromLocation(org, dealId) ? "invoice" : "");
  const [selected, setSelected] = useState<number | null>(kind === "invoice" ? null : initialDocumentId ?? null);
  useEffect(() => {
    function selectInvoices() {
      if (window.location.hash !== shipmentFragment && !waybillFromLocation(org, dealId)) return;
      setKind("invoice");
      setSelected(null);
    }
    window.addEventListener("hashchange", selectInvoices);
    window.addEventListener(reopenShipments, selectInvoices);
    return () => {
      window.removeEventListener("hashchange", selectInvoices);
      window.removeEventListener(reopenShipments, selectInvoices);
    };
  }, [org, dealId]);
  return <div className="space-y-3">
    <p className="text-xs text-muted">Здесь показаны документы выбранной сделки. Принадлежность клиенту определяется подтверждённой связью.</p>
    <label className="block text-sm">Вид документа<Select aria-label="Вид документа реестра" value={kind} onChange={(e) => {
      setKind(e.target.value);
      setSelected(null);
    }}><option value="">Все виды</option>{Object.entries(kinds).map(([key, label]) => <option key={key} value={key}>{label}</option>)}</Select></label>
    <RegisterPage key={kind} org={org} dealId={dealId} kind={kind} selected={selected} onSelect={setSelected}
      registerRevision={preparationRevision + (kind === "" || kind === "contract" ? contractRevision : 0)} />
    <p className="text-xs text-muted">Подтверждённые оплаты и возвраты доступны в отдельном регистре главного бухгалтера. Статус «оплачен» не заменяет первичные основания.</p>
    <p className="text-xs text-muted">Внутренние акты WMS отражают фактическую выдачу.</p>
  </div>;
}

function RegisterPage({ org, dealId, kind, selected, onSelect, registerRevision }: {
  org: string; dealId: string; kind: string; selected: number | null; onSelect: (id: number | null) => void; registerRevision: number;
}) {
  const [page, setPage] = useState<DocumentRegisterPage | null>(null);
  const [cursor, setCursor] = useState(0);
  const [revision, setRevision] = useState(0);
  const [error, setError] = useState("");
  const [organizationPending, setOrganizationPending] = useState("");
  const [loading, setLoading] = useState(true);
  const [missingWaybill, setMissingWaybill] = useState(false);
  const pageClick = useRef(false);
  const shipmentSection = useRef<HTMLDivElement>(null);
  const missingWaybillNotice = useRef<HTMLParagraphElement>(null);
  useEffect(() => {
    let active = true;
    const target = cursor === 0 && kind === "invoice" ? waybillFromLocation(org, dealId) : null;
    function containsTarget(data: DocumentRegisterPage) {
      if (!target) return false;
      const waybills = target.channel === "paper" ? data.paper_waybills : data.electronic_waybills;
      return waybills?.some(row => row.id === target.id) === true;
    }
    async function loadPage() {
      let data = await fetchDocumentRegister(org, dealId, kind, cursor);
      while (active && target && target.hash === window.location.hash && data.next_after_id !== null && !containsTarget(data)) {
        try {
          const next = await fetchDocumentRegister(org, dealId, kind, data.next_after_id);
          data = appendRegisterPage(data, next);
        } catch (cause) {
          if (target.hash === window.location.hash || registerUnavailable(cause)) throw cause;
          break;
        }
      }
      if (active) {
        setPage(previous => cursor && previous ? appendRegisterPage(previous, data) : data);
        if (target?.hash === window.location.hash) setMissingWaybill(!containsTarget(data));
      }
    }
    void loadPage().catch((e: unknown) => {
      if (!active) return;
      const unavailable = registerUnavailable(e);
      if (cursor === 0 || unavailable) setPage(null);
      if (unavailable) onSelect(null);
      if (e instanceof DocumentRegisterOrganizationPending) setOrganizationPending(e.message);
      else setError(message(e));
    })
      .finally(() => { if (active) { setLoading(false); pageClick.current = false; } });
    return () => { active = false; };
  }, [org, dealId, kind, cursor, revision, onSelect]);
  function more() {
    if (pageClick.current || loading || !page?.next_after_id) return;
    pageClick.current = true; setLoading(true); setError(""); onSelect(null); setCursor(page.next_after_id);
  }
  const refresh = useCallback(() => {
    setPage(null);
    setCursor(0);
    setLoading(true);
    setError("");
    setOrganizationPending("");
    setMissingWaybill(false);
    setRevision((current) => current + 1);
  }, []);
  const lastRegisterRevision = useRef(registerRevision);
  useEffect(() => {
    if (lastRegisterRevision.current === registerRevision) return;
    lastRegisterRevision.current = registerRevision;
    refresh();
  }, [registerRevision, refresh]);
  useEffect(() => {
    if (kind !== "invoice") return;
    function reloadShipments() {
      setMissingWaybill(false);
      if (window.location.hash === shipmentFragment) {
        refresh();
        return;
      }
      const waybill = waybillFromLocation(org, dealId);
      if (waybill && !shipmentSection.current?.contains(document.getElementById(waybill.hash.slice(1)))) {
        refresh();
      }
    }
    window.addEventListener("hashchange", reloadShipments);
    window.addEventListener(reopenShipments, reloadShipments);
    return () => {
      window.removeEventListener("hashchange", reloadShipments);
      window.removeEventListener(reopenShipments, reloadShipments);
    };
  }, [kind, org, dealId, refresh]);
  useEffect(() => {
    if (missingWaybill && !loading && !error) missingWaybillNotice.current?.focus();
  }, [missingWaybill, loading, error]);
  const showShipments = Boolean(page) && !error && !(loading && cursor === 0);
  useEffect(() => {
    if (!showShipments || kind !== "invoice") return;
    function focusShipments() {
      if (window.location.hash === shipmentFragment) shipmentSection.current?.focus();
    }
    window.addEventListener("hashchange", focusShipments);
    window.addEventListener(reopenShipments, focusShipments);
    focusShipments();
    return () => {
      window.removeEventListener("hashchange", focusShipments);
      window.removeEventListener(reopenShipments, focusShipments);
    };
  }, [showShipments, kind]);
  useEffect(() => {
    if (!showShipments) return;
    function restoreWaybill() {
      const waybill = waybillFromLocation(org, dealId);
      if (!waybill) return;
      const target = document.getElementById(waybill.hash.slice(1));
      if (shipmentSection.current?.contains(target)) revealIssuedWaybill(target);
    }
    window.addEventListener("hashchange", restoreWaybill);
    restoreWaybill();
    return () => window.removeEventListener("hashchange", restoreWaybill);
  }, [showShipments, org, dealId]);
  return <div className="space-y-3">
    {loading && <p role="status">Загрузка реестра…</p>}
    {organizationPending && <p role="status" className="text-sm text-muted">{organizationPending}</p>}
    {missingWaybill && !loading && !error && <p ref={missingWaybillNotice} tabIndex={-1} role="status" className="text-sm text-ink">
      Накладная по ссылке недоступна в этой сделке.
    </p>}
    {error && <><p role="alert" className="text-red-700">{error}</p><Button variant="secondary" disabled={loading} onClick={() => {
      if (!page) { refresh(); return; }
      setLoading(true);
      setError("");
      setRevision((n) => n + 1);
    }}>Повторить загрузку реестра</Button></>}
    {page?.client_identity.status === "unresolved" && !loading && !error && <DealClientBinding org={org} dealId={dealId} onBound={() => { setPage(null); setCursor(0); setLoading(true); setRevision(n => n + 1); }} />}
    {page?.client_identity.status === "confirmed" && <p className="text-sm">Подтверждённый клиент ID {page.client_identity.counterparty_id} · {page.client_identity.snapshot.name} · УНП {page.client_identity.snapshot.unp || "не указан"}. Реквизиты на момент подтверждения.</p>}
    {page?.client_identity.status === "unresolved" && <p className="text-sm text-muted">Клиент сделки ещё не подтверждён. В общий реестр клиента она не включается.</p>}
    {page && showShipments && <div ref={shipmentSection} tabIndex={-1} className="space-y-2">
      <ShipmentDocuments page={page} />
      {Boolean(page.paper_waybills?.length || page.electronic_waybills?.length) && <section
        aria-label={page.electronic_waybills?.length ? "Накладные" : "Бумажные накладные"}
        className="rounded-lg border border-line p-3 text-sm">
        <h3 className="font-semibold">{page.electronic_waybills?.length ? "Накладные" : "Бумажные накладные"}</h3>
        <ul className="space-y-2">
          {page.paper_waybills?.map((row) => <li key={row.id} className="border-b border-line pb-2 last:border-0">
            <WaybillRow row={row} org={org} dealId={dealId} />
          </li>)}
          {page.electronic_waybills?.map((row) => <li key={`electronic:${row.id}`} className="border-b border-line pb-2 last:border-0">
            <WaybillRow row={row} org={org} dealId={dealId} />
          </li>)}
        </ul>
      </section>}
    </div>}
    {page?.items.length === 0 && !error && !loading && <p>В этом реестре документы по фильтру не найдены.</p>}
    {page?.items.map((row) => <DocumentRow key={row.id} row={row} onSelect={onSelect} />)}
    {page?.next_after_id !== null && page && !error && <Button variant="secondary" disabled={loading} onClick={more}>Ещё документы</Button>}
    {selected !== null && <SelectedDocument key={selected} org={org} dealId={dealId} id={selected}
      acts={page?.shipment_documents ?? []}
      contractRevision={registerRevision} onSelect={onSelect} onClose={() => onSelect(null)} onChanged={refresh} />}
  </div>;
}

function appendRegisterPage(previous: DocumentRegisterPage, next: DocumentRegisterPage): DocumentRegisterPage {
  const actIds = new Set(previous.shipment_documents.map(row => row.act_id));
  return {
    ...next,
    items: [...previous.items, ...next.items],
    shipment_documents: [...previous.shipment_documents, ...next.shipment_documents.filter(row => !actIds.has(row.act_id))],
    paper_waybills: [...(previous.paper_waybills ?? []), ...(next.paper_waybills ?? [])],
    electronic_waybills: [...(previous.electronic_waybills ?? []), ...(next.electronic_waybills ?? [])],
  };
}

const waybillStatus: Record<PaperWaybill["status"] | ElectronicWaybill["status"], string> = {
  registered: "Зарегистрирована", issued: "Товар выдан", cancelled: "Отменена", superseded: "Груз изменён",
  pending: "Ожидает квитанцию", accepted: "Получена квитанция", rejected: "Оператор отклонил",
};

function waybillLabel(row: PaperWaybill | ElectronicWaybill) {
  return "kind" in row ? `${row.kind === "tn" ? "ТН‑2" : "ТТН‑1"} № ${row.series} ${row.number}`
    : `Электронная ТТН‑1 № ${row.number}`;
}

function waybillFragment(org: string, dealId: string, row: PaperWaybill | ElectronicWaybill) {
  return `${waybillFragmentPrefix(org, dealId)}${"kind" in row ? "paper" : "electronic"}-${row.id}`;
}

function WaybillRow({ row, org, dealId }: { row: PaperWaybill | ElectronicWaybill; org: string; dealId: string }) {
  const [open, setOpen] = useState(false);
  const channel = "kind" in row ? "paper" : "electronic";
  return <details id={waybillFragment(org, dealId, row)} onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary className="cursor-pointer break-words">
      <span className="font-medium text-accent">{waybillLabel(row)}</span>
      {" · "}{waybillStatus[row.status]}{" · "}<time className="whitespace-nowrap" dateTime={row.date}>{row.date}</time>
    </summary>
    {open && <WaybillData key={row.status} documentId={row.document_id} id={row.id} channel={channel} org={org} dealId={dealId} />}
  </details>;
}

function WaybillData({ documentId, id, channel, org, dealId }: {
  documentId: number; id: number; channel: "paper" | "electronic"; org: string; dealId: string;
}) {
  const [detail, setDetail] = useState<PaperWaybillDetail | ElectronicWaybillDetail | null>(null);
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let active = true;
    const fetchWaybill = channel === "paper" ? fetchPaperWaybill : fetchElectronicWaybill;
    void fetchWaybill(org, dealId, documentId, id)
      .then((value) => { if (active) setDetail(value); })
      .catch((cause: unknown) => { if (active) setError(message(cause)); });
    return () => { active = false; };
  }, [org, dealId, documentId, id, channel, attempt]);
  if (error) return <div>
    <p role="alert" className="text-red-700">{error}</p>
    <Button variant="secondary" onClick={() => { setError(""); setAttempt((current) => current + 1); }}>Повторить</Button>
  </div>;
  if (!detail) return <p role="status">Загрузка накладной…</p>;
  const transport = detail.document_transport;
  const update = detail.transport_update;
  const invoice = detail.invoice_number ? `№ ${detail.invoice_number}` : `ID ${detail.document_id}`;
  return <div className="mt-1 space-y-1">
    <p className="break-words">{waybillStatus[detail.status]} · счёт {invoice}, версия {detail.document_version} · груз, редакция {detail.cargo_revision}</p>
    <p>Мест {detail.packaging.places} · масса брутто {detail.packaging.gross_mass_kg.replace(".", ",")} кг
      {detail.act_id !== null && <> · акт WMS № {detail.act_id}</>}</p>
    {update && <div className="space-y-1">
      <p className="font-medium">Уточнено в пути</p>
      <WaybillTransportFields label="Уточнённые реквизиты перевозки" transport={{ ...transport, ...update }} />
    </div>}
    {transport && update && <p className="font-medium">При оформлении ТТН‑1</p>}
    {transport && <WaybillTransportFields label="Перевозка по оформленной ТТН‑1" transport={transport} />}
    <ul className="break-words">
      {detail.lines.map((line, index) => <li key={index}>Строка {line.line_no} · {line.product_name ?? line.sku_code} · {line.qty}</li>)}
    </ul>
  </div>;
}

function WaybillTransportFields({ label, transport }: { label: string; transport: WaybillTransport }) {
  return <dl aria-label={label} className="break-words text-sm">
    {transport.vehicle && <div><dt className="inline font-medium">Автомобиль</dt>{" · "}<dd className="inline">{transport.vehicle}</dd></div>}
    {transport.driver && <div><dt className="inline font-medium">Водитель</dt>{" · "}<dd className="inline">{transport.driver}</dd></div>}
    {transport.destination && <div><dt className="inline font-medium">Пункт разгрузки</dt>{" · "}<dd className="inline">{transport.destination}</dd></div>}
  </dl>;
}

function ShipmentDocuments({ page }: { page: DocumentRegisterPage }) {
  if (page.coverage.shipments === "unavailable") return <p className="text-xs text-muted">Реестр внутренних актов отгрузки недоступен. Это не означает отсутствия отгрузок.</p>;
  if (page.shipment_documents.length === 0) return <section aria-label="Внутренние акты отгрузки" className="rounded-lg border border-line p-3 text-sm">
    <h3 className="font-semibold">Внутренние акты отгрузки</h3>
    <p>Подтверждённых внутренних актов по документам этой страницы нет.</p>
  </section>;
  const issuedWaybills = new Map<number, { fragment: string; label: string }>();
  for (const row of [...(page.paper_waybills ?? []), ...(page.electronic_waybills ?? [])]) {
    if (row.status === "issued" && row.act_id !== null) {
      issuedWaybills.set(row.act_id, {
        fragment: waybillFragment(String(page.organization_id), String(page.deal_id), row), label: waybillLabel(row),
      });
    }
  }
  return <ShipmentDocumentsRegister
    organizationId={page.organization_id}
    items={page.shipment_documents}
    issuedWaybills={issuedWaybills}
    title="Внутренние акты отгрузки"
    description="Акт WMS подтверждает выдачу. Если под актом есть номер накладной, по нему можно открыть её детали."
  />;
}

function DocumentRow({ row, onSelect, detail = false }: { row: DocumentRegisterItem; onSelect: (id: number) => void; detail?: boolean }) {
  return <article aria-label={`Версия документа ${row.id}`} className="space-y-1 rounded-lg border border-line p-3 text-sm">
    <h3 className="font-semibold">{kinds[row.kind] || row.kind} · {detail ? row.number : <button type="button" className="text-accent underline" onClick={() => onSelect(row.id)} aria-label={`Открыть документ № ${row.number}`}>{row.number}</button>} · версия {row.version} · ID {row.id}</h3>
    <p className="tabular-nums">{row.kind === "contract" && row.status === "draft" ? contractDraftAmountLabel
      : <>{row.amount} {row.currency || "Валюта неизвестна"}</>}</p>
    <p>{statuses[row.status] || row.status} · {reserves[row.reserve_status] || row.reserve_status}</p>
    <p>Выпущен: {row.issued_at || "не указан"} · Срок действия по оригиналу: {row.valid_until || "не указан"}</p>
    {row.kind === "invoice" && row.expiry_reminder_at && ["issued", "posted"].includes(row.status)
      && row.reserve_status === "reserved" && row.superseded_by_id === null && <p role="alert" className="rounded border border-amber-400 p-2">
        Требуется проверка срока действия счёта: {row.valid_until || "дата не указана"}.
        Перед аннулированием проверьте оплаты, возвраты и отгрузки. Резерв сохранён.
      </p>}
    {row.replacement_reason && <p>Причина замены: {row.replacement_reason}</p>}
    {row.status === "posted" && row.onec_ref && <p>Указана ссылка 1С: {row.onec_ref}; проверка исходящего сопоставления не завершена.</p>}
    {row.original_state === "legacy_unavailable" && <p className="text-muted">Оригинал не сохранён. Историческое содержание неизвестно.</p>}
    {row.original_state === "draft" && <p className="text-muted">Черновик — не исторический оригинал.</p>}
    {row.original_state === "approval_copy" && <p className="text-muted">Сохранённая копия на согласовании — ещё не выпущена.</p>}
    {row.content_sha256 && <details><summary className="cursor-pointer text-accent">Хеш оригинала</summary><p className="break-all">{row.content_sha256}</p></details>}
    <div className="flex flex-wrap gap-2">
      {!detail && <Button variant="secondary" onClick={() => onSelect(row.id)}>Открыть версию ID {row.id}</Button>}
      {row.supersedes_id !== null && <Button variant="ghost" onClick={() => onSelect(row.supersedes_id!)}>Заменяет ID {row.supersedes_id}</Button>}
      {row.superseded_by_id !== null && <Button variant="ghost" onClick={() => onSelect(row.superseded_by_id!)}>Заменён ID {row.superseded_by_id}</Button>}
    </div>
  </article>;
}

function SelectedDocument({ org, dealId, id, onSelect, onClose, onChanged, contractRevision, acts }: {
  org: string; dealId: string; id: number; onSelect: (id: number) => void; onClose: () => void; onChanged: () => void; contractRevision: number;
  acts: ShipmentDocumentReference[];
}) {
  const [cancellation, setCancellation] = useState(false);
  const [canRecoverCancellation, setCanRecoverCancellation] = useState(false);
  const [shipment, setShipment] = useState(false);
  const [notifications, setNotifications] = useState(false);
  const [awaitingCancellationNotification, setAwaitingCancellationNotification] = useState(false);
  const [loaded, setLoaded] = useState<{ row: DocumentRegisterItem; revision: number; contractRevision: number } | null>(null);
  const row = loaded?.row;
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const [original, setOriginal] = useState(false);
  useEffect(() => {
    let active = true;
    void fetchRegisterDocument(org, dealId, id).then((data) => {
      if (!active) return;
      let pendingCancellation = false;
      if (data.cancellation_allowed === true && data.status === "cancelled") {
        try {
          pendingCancellation = readJournal({ org: Number(org), deal: Number(dealId), document: id }).pending?.phase === "cancel";
        } catch {
          // The stored document remains readable even if the local journal is unavailable.
        }
      }
      setCanRecoverCancellation(pendingCancellation);
      setError("");
      setLoaded({ row: data, revision, contractRevision });
    })
      .catch((e: unknown) => {
        if (!active) return;
        if (registerUnavailable(e)) {
          setLoaded(null);
          setOriginal(false);
        }
        setError(message(e));
      });
    return () => { active = false; };
  }, [org, dealId, id, revision, contractRevision]);
  const activeInvoice = row?.kind === "invoice" && row.superseded_by_id === null
    && ["issued", "posted", "paid"].includes(row.status);
  return <section aria-label="Выбранная версия" className="space-y-3 rounded-xl border border-accent p-2 sm:p-3">
    <Button variant="ghost" onClick={onClose}>Закрыть версию</Button>
    {!row && !error && <p role="status">Загрузка версии ID {id}…</p>}
    {error && <><p role="alert" className="text-red-700">{error}</p><Button variant="secondary" onClick={() => { setError(""); setRevision((n) => n + 1); }}>Повторить загрузку версии</Button></>}
    {row && <><DocumentRow row={row} onSelect={onSelect} detail />
      {row.kind === "invoice" && row.status !== "draft" && <DealInvoiceFulfillment org={org} deal={dealId}
        invoice={id} version={row.version} acts={acts} revision={`${revision}:${contractRevision}`} />}
      <DealDocumentCard doc={{ ...row, amount: Number(row.amount), draft_edit_token: row.draft_edit_token ?? undefined }}
        label={`Условия и история документа № ${row.number}`}
        openingDisabled={loaded?.revision !== revision || loaded.contractRevision !== contractRevision || Boolean(error)}
        refresh={async () => { setRevision(n => n + 1); onChanged(); }} />
      {row.kind === "invoice" && row.cancellation_allowed === true && <>
        {activeInvoice && <Button variant="secondary" onClick={() => setCancellation(true)}>Аннулирование счёта</Button>}
        {canRecoverCancellation && !cancellation && <Button variant="secondary" onClick={() => setCancellation(true)}>Проверить сохранённое аннулирование</Button>}
        {cancellation && <InvoiceCancellation scope={{ org: Number(org), deal: Number(dealId), document: id }} onCancelled={() => { setRevision(n => n + 1); onChanged(); setAwaitingCancellationNotification(true); setNotifications(true); }} />}
      </>}
      {activeInvoice && row.cancellation_allowed !== true &&
        <p className="text-sm text-muted">Аннулирование счёта подтверждает главный бухгалтер.</p>}
      {row.kind === "invoice" && <Button variant="secondary" onClick={() => setShipment(true)}>Фактическая отгрузка и акты</Button>}
      {row.kind === "invoice" && <Button variant="secondary" onClick={() => setNotifications(true)}>Уведомления клиенту</Button>}
      {notifications && row.kind === "invoice" && <InvoiceNotificationRegister organizationId={Number(org)} dealId={dealId} documentId={id} awaitingCancellationEvent={awaitingCancellationNotification} />}
      {shipment && row.kind === "invoice" && <InvoicePhysicalShipment
        scope={{ organization_id: Number(org), deal_id: Number(dealId), document_id: id }}
        onShipmentConfirmed={() => { setRevision((current) => current + 1); onChanged(); }}
      />}
      {row.original_available && <Button variant="secondary" onClick={() => setOriginal(true)}>{row.original_state === "approval_copy" ? "Открыть сохранённую копию" : "Открыть оригинал"} ID {id}</Button>}
      {original && row.original_available && <Original org={org} dealId={dealId} id={id}
        approvalCopy={row.original_state === "approval_copy"} onClose={() => setOriginal(false)} />}
    </>}
  </section>;
}

function Original({ org, dealId, id, onClose, approvalCopy }: {
  org: string; dealId: string; id: number; onClose: () => void; approvalCopy: boolean;
}) {
  const [html, setHtml] = useState<string | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    void fetchRegisterOriginal(org, dealId, id).then((value) => { if (active) setHtml(value); })
      .catch((e: unknown) => { if (active) setError(message(e)); });
    return () => { active = false; };
  }, [org, dealId, id]);
  return <div className="space-y-2">
    <Button variant="ghost" onClick={onClose}>{approvalCopy ? "Закрыть копию" : "Закрыть оригинал"}</Button>
    {!html && !error && <p role="status">{approvalCopy ? "Загрузка копии…" : "Проверка оригинала…"}</p>}
    {error && <p role="alert" className="text-red-700">{error} Не удалось открыть сохранённый документ.</p>}
    {html !== null && <iframe title={`${approvalCopy ? "Копия на согласовании" : "Сохранённый оригинал"} ID ${id}`}
      sandbox="" referrerPolicy="no-referrer" srcDoc={html} className="h-[32rem] w-full rounded-lg border border-line bg-white" />}
  </div>;
}

export const DealDocumentRegister = withInstanceOrganization(DealDocumentRegisterWorkspace);
