"use client";

import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import {
  accountingCargo, accountingWaybillIdentity, cancelWaybill, checkWaybillReceipt, paperWaybillPreviewHref, registerWaybill,
  warehouseCargoHref, WaybillAccessError, WaybillConnectionError, WaybillInvoiceSourceError,
  type AccountingWaybillIdentity, type Cargo, type CargoPage, type PaperTransport, type Registration,
} from "@/lib/waybill-workflow-api";
import type { Identity, Scope } from "@/lib/invoice-physical-shipment-api";

const status: Record<Cargo["state"], string> = {
  needs_document: "Требуется оформление",
  awaiting_operator: "Ожидает квитанцию",
  document_confirmed: "Накладная подтверждена",
  issued: "Товар выдан",
  blocked: "Оформление заблокировано по состоянию счёта",
};
const field = "block w-full rounded-lg border border-line bg-surface p-2 text-ink";
const message = (error: unknown) => error instanceof Error ? error.message : "Не удалось проверить накладную.";
const formatDate = (date: string) => date.split("-").reverse().join(".");
const sameInvoiceVersion = (left: Identity, right: Identity) =>
  left.document_version === right.document_version && left.content_sha256 === right.content_sha256;
const transportFields = [
  ["vehicle", "Автомобиль и регистрационный знак", 80], ["driver", "Водитель", 80],
  ["carrier", "Перевозчик", 120], ["trip", "Путевой лист", 40],
  ["loading", "Пункт погрузки", 120], ["destination", "Пункт разгрузки", 120],
] as const satisfies readonly (readonly [keyof PaperTransport, string, number])[];

type WaybillScope = { scope: Scope; sourceKey?: string };

export function AccountingWaybill({ scope, sourceKey }: WaybillScope) {
  const key = `${scope.organization_id}:${scope.deal_id}:${scope.document_id}:${sourceKey ?? ""}`;
  return <ScopedAccountingWaybill key={key} scope={scope} sourceKey={sourceKey} />;
}

function ScopedAccountingWaybill({ scope, sourceKey }: WaybillScope) {
  const [identity, setIdentity] = useState<AccountingWaybillIdentity | null>(null);
  const [page, setPage] = useState<CargoPage | null>(null);
  const [cursor, setCursor] = useState<number | undefined>();
  const [selected, setSelected] = useState("");
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");
  const [loadError, setLoadError] = useState("");
  const connection = useRef<AbortController | null>(null);
  const locked = useRef(false);
  const { organization_id, deal_id, document_id } = scope;

  useEffect(() => {
    const controller = new AbortController();
    connection.current = controller;
    const loadScope = { organization_id, deal_id, document_id };
    async function load() {
      try {
        const verified = await accountingWaybillIdentity(loadScope, controller.signal);
        const cargo = await accountingCargo(loadScope, verified, controller.signal, undefined, sourceKey);
        if (!controller.signal.aborted) {
          setIdentity(verified);
          setPage(cargo);
        }
      } catch (cause) {
        if (!controller.signal.aborted) setLoadError(message(cause));
      } finally {
        if (!controller.signal.aborted) setBusy(false);
      }
    }
    void load();
    return () => controller.abort();
  }, [organization_id, deal_id, document_id, sourceKey]);

  async function update(action?: (identity: Identity, signal: AbortSignal) => Promise<void>, before = cursor) {
    const signal = connection.current?.signal;
    if (!signal || signal.aborted || locked.current || (action && loadError)) return;
    locked.current = true;
    if (action && row) setSelected(row.cargo.source_key);
    setBusy(true);
    setError("");
    setLoadError("");
    let invoiceNeedsReview = false;
    try {
      let verified = (!loadError && identity) || await accountingWaybillIdentity(scope, signal);
      invoiceNeedsReview = Boolean(identity && !sameInvoiceVersion(verified, identity));
      if (action) {
        try {
          await action(verified, signal);
        } catch (cause) {
          if (cause instanceof WaybillAccessError) throw cause;
          if (!signal.aborted) setError(message(cause));
        }
      }
      let pageCursor = invoiceNeedsReview ? undefined : before;
      let cargo: CargoPage;
      try {
        cargo = await accountingCargo(scope, verified, signal, pageCursor, sourceKey);
      } catch (cause) {
        if (!(cause instanceof WaybillInvoiceSourceError) || signal.aborted) throw cause;
        invoiceNeedsReview = true;
        const current = await accountingWaybillIdentity(scope, signal);
        if (sameInvoiceVersion(current, verified)) throw cause;
        verified = current;
        pageCursor = undefined;
        cargo = await accountingCargo(scope, verified, signal, pageCursor, sourceKey);
      }
      if (!signal.aborted) {
        setSelected(invoiceNeedsReview || before === cursor ? selected || row?.cargo.source_key || "" : "");
        setCursor(pageCursor);
        setIdentity(verified);
        setPage(cargo);
      }
    } catch (cause) {
      if (!signal.aborted) {
        if (cause instanceof WaybillConnectionError && page && !invoiceNeedsReview) {
          setLoadError("Не удалось обновить грузы. Введённые реквизиты сохранены в этой форме. Нажмите «Обновить грузы», чтобы проверить состояние накладной.");
        } else {
          setIdentity(null);
          setPage(null);
          setLoadError(message(cause));
        }
      }
    } finally {
      locked.current = false;
      if (!signal.aborted) setBusy(false);
    }
  }

  const row = selected ? page?.items.find(item => item.cargo.source_key === selected) : page?.items[0];
  const actionsDisabled = busy || Boolean(loadError);
  return <section aria-label="Оформление накладной" aria-busy={busy} className="min-w-0 space-y-3 rounded-xl border border-line bg-surface p-4">
    <h2 className="font-semibold">Оформление накладной</h2>
    {busy && !page && <p role="status">Загрузка подтверждённых грузов…</p>}
    {loadError && <p role="alert">{loadError}</p>}
    {!loadError && error && <p role="alert">{error}</p>}
    {page?.items.length === 0 && <p>По этому счёту ещё нет подтверждённого груза.</p>}
    {page && identity && page.items.length > 0 && (page.items.length > 1 || !row) && <>
      {!row && !loadError && <p role="alert">Выбранный груз больше не найден на этой странице. Выберите груз для оформления.</p>}
      <label className="block">Подтверждённый груз
        <select aria-label="Подтверждённый груз" className={field} disabled={actionsDisabled} value={row?.cargo.source_key ?? ""}
          onChange={event => { setSelected(event.target.value); setError(""); }}>
          {!row && <option value="" disabled>Выберите груз</option>}
          {page.items.map(item => <option key={item.cargo.source_key} value={item.cargo.source_key}>
            № {item.confirmation_id} · {formatDate(item.cargo.operation_date)} · {status[item.state]}
          </option>)}
        </select>
      </label>
    </>}
    {page && row && identity && <>
      {page.items.length === 1 && <p>Груз № {row.confirmation_id} · {formatDate(row.cargo.operation_date)}</p>}
      <CargoDetails row={row} identity={identity} documentId={scope.document_id} showHandoff={!actionsDisabled}
        refreshRequired={Boolean(loadError)} />
      {!actionsDisabled && (row.state === "document_confirmed" || row.state === "issued" ||
        row.cargo_block_reason || row.paper?.release_block_reason) &&
        row.paper?.state === "registered" &&
        <PaperPreviewLink scope={scope} row={row} kind={row.paper.kind} />}
      {row.state === "needs_document" && <RegistrationForm
        key={`${identity.document_version}:${identity.content_sha256}:${row.confirmation_id}:${row.digest}:${row.electronic?.submission_id ?? ""}:${row.paper?.registration_id ?? ""}`}
        row={row} scope={scope} busy={actionsDisabled}
        onRegister={(data, requestKey) => void update((i, signal) => registerWaybill(scope, i, row, data, requestKey, signal))} />}
      {row.state === "awaiting_operator" && <Button disabled={actionsDisabled}
        onClick={() => void update((i, signal) => checkWaybillReceipt(scope, i, row, signal))}>Проверить квитанцию</Button>}
      {row.paper?.state === "registered" &&
        (row.state === "document_confirmed" || row.paper.release_block_reason || row.cargo_block_reason) && <CancellationForm
        key={`${identity.document_version}:${identity.content_sha256}:${row.paper.registration_id}:${row.paper.digest}`}
        busy={actionsDisabled}
        onCancel={(reason, requestKey) => void update((i, signal) => cancelWaybill(scope, i, row, reason, requestKey, signal))} />}
    </>}
    <div className="flex flex-wrap gap-2">
      <Button variant="secondary" disabled={busy} onClick={() => void update()}>Обновить грузы</Button>
      {page?.next_before_id != null && <Button variant="secondary" disabled={actionsDisabled}
        onClick={() => void update(undefined, page.next_before_id ?? undefined)}>Предыдущие грузы</Button>}
      {Boolean(cursor) && <Button variant="secondary" disabled={actionsDisabled} onClick={() => void update(undefined, 0)}>К последним грузам</Button>}
    </div>
  </section>;
}

function CargoDetails({ row, identity, documentId, showHandoff, refreshRequired }: {
  row: Cargo; identity: AccountingWaybillIdentity; documentId: number; showHandoff: boolean; refreshRequired: boolean;
}) {
  return <div className="space-y-2 rounded-lg border border-line p-3 text-sm">
    <p className="font-semibold" role="status">{refreshRequired ? "Статус накладной нужно обновить"
      : row.cargo_block_reason ? "Груз нужно подготовить заново"
      : row.paper?.release_block_reason ? "Выдача по бланку заблокирована"
      : row.electronic?.release_block_reason ? "Выдача по ТТН‑1 заблокирована" : status[row.state]}</p>
    {row.cargo_block_reason && <p>{row.cargo_block_reason}</p>}
    <p>Версия счёта {identity.document_version} · редакция груза {row.revision}</p>
    <p>Мест {row.packaging.places} · масса брутто {row.packaging.gross_mass_kg.replace(".", ",")} кг</p>
    <details>
      <summary className="cursor-pointer text-accent">Состав груза</summary>
      <ul className="mt-2 space-y-1 break-words">
        {row.cargo.lines.map((line, index) => {
          const candidate = identity.productLabels.get(line.line_no);
          const product = candidate?.sku_code === line.sku_code ? candidate : undefined;
          const name = product?.name && product.name !== line.sku_code ? product.name + " · " : "";
          const unit = product?.unit ? " " + product.unit : "";
          return <li key={index}>
            {name}{line.sku_code} · {line.warehouse} · {line.qty.replace(".", ",")}{unit}
            {line.origin_slices && <ul className="ml-3 text-muted">
              {line.origin_slices.map(slice => <li key={slice.receipt_line_id}>
                Строка поступления № {slice.receipt_line_id} · {slice.qty.replace(".", ",")}{unit}
              </li>)}
            </ul>}
          </li>;
        })}
      </ul>
    </details>
    {row.paper && <p className="break-words">
      {row.paper.kind === "tn" ? "ТН‑2" : "ТТН‑1"} № {row.paper.series} {row.paper.number}
      {row.paper.state === "cancelled" && " · регистрация отменена"}
      {row.paper.release_block_reason && <> · {row.paper.release_block_reason}</>}
    </p>}
    {row.electronic && <p className="break-words">Электронная ТТН‑1 № {row.electronic.number}
      {row.electronic.state === "rejected" && " · оператор отклонил"}
      {row.electronic.state === "rejected" && row.electronic.reason && <> · {row.electronic.reason}</>}
      {row.electronic.release_block_reason && <> · {row.electronic.release_block_reason}</>}
    </p>}
    {row.act_id !== null && <p>Акт WMS № {row.act_id}</p>}
    {row.state === "document_confirmed" && <p>Фактическую выдачу подтверждает кладовщик.</p>}
    {showHandoff && row.state === "document_confirmed" && <a className="inline-block text-accent underline"
      href={warehouseCargoHref(documentId, row.cargo.source_key)}>Открыть выдачу на складе</a>}
  </div>;
}

function PaperPreviewLink({ scope, row, kind }: { scope: Scope; row: Cargo; kind: "tn" | "ttn" }) {
  return <a href={paperWaybillPreviewHref(scope, row, kind)} target="_blank" rel="noreferrer"
    className="inline-flex min-h-8 items-center text-sm text-accent underline">Печатный вид</a>;
}

function RegistrationForm({ row, scope, busy, onRegister }: {
  row: Cargo; scope: Scope; busy: boolean; onRegister: (data: Registration, requestKey: string) => void;
}) {
  const [kind, setKind] = useState<Registration["kind"] | "">(row.electronic?.state === "rejected" ? "electronic" : "");
  const [series, setSeries] = useState("");
  const [paperNumber, setPaperNumber] = useState("");
  const [electronicNumber, setElectronicNumber] = useState(row.electronic?.state === "rejected" ? row.electronic.number : "");
  const [reference, setReference] = useState("");
  const [verified, setVerified] = useState(false);
  const [transport, setTransport] = useState<PaperTransport>({
    vehicle: "", driver: "", carrier: "", trip: "", loading: "", destination: "",
  });
  const attempt = useRef<{ payload: string; key: string } | null>(null);
  const draftForm = useId();
  const draftFields = transportFields.map(([key]) => [key, transport[key].trim()] as const).filter(([, value]) => value);
  const draftPreview = kind === "ttn" && draftFields.length > 0;
  const paper = kind === "tn" || kind === "ttn";
  const ready = paper ? /^[A-ZА-ЯЁ0-9-]{1,32}$/.test(series.trim()) && /^\d{1,32}$/.test(paperNumber.trim()) && !!reference.trim() && verified
    && (kind === "tn" || draftFields.length === transportFields.length)
    : kind === "electronic" && !!electronicNumber.trim();
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!ready || busy) return;
    if (kind === "electronic") send({ kind, number: electronicNumber.trim() });
    const fields = { series: series.trim(), number: paperNumber.trim(), reference: reference.trim() };
    if (kind === "tn") send({ kind, ...fields });
    if (kind === "ttn") send({ kind, ...fields, transport: Object.fromEntries(draftFields) as PaperTransport });
  }
  function send(data: Registration) {
    const payload = JSON.stringify(data);
    if (attempt.current?.payload !== payload) {
      attempt.current = { payload, key: crypto.randomUUID() };
    }
    onRegister(data, attempt.current.key);
  }
  return <><form className="space-y-3" onSubmit={submit}>
    <fieldset className="space-y-3" disabled={busy}>
      <label className="block">Вид накладной
        <select className={field} value={kind} required onChange={event => {
          setKind(event.target.value as typeof kind);
          setPaperNumber(""); setSeries(""); setReference(""); setVerified(false);
        }}>
          <option value="">Выберите вид накладной</option>
          <option value="tn">ТН‑2 · бумажная</option>
          <option value="ttn">ТТН‑1 · бумажная</option>
          <option value="electronic">ТТН‑1 · электронная</option>
        </select>
      </label>
      {kind && <>
        <div className="grid gap-2 sm:grid-cols-2">
          {paper && <label className="block">Серия бланка
            <input className={field} value={series} maxLength={32} required onChange={event => {
              const next = event.target.value.toUpperCase();
              if (next.trim() !== series.trim()) setVerified(false);
              setSeries(next);
            }} />
          </label>}
          <label className="block">{paper ? "Номер бланка" : "Номер электронной накладной"}
            <input className={field} value={paper ? paperNumber : electronicNumber} maxLength={paper ? 32 : 80} required inputMode={paper ? "numeric" : "text"}
              onChange={event => {
                const next = event.target.value;
                if (paper) {
                  if (next.trim() !== paperNumber.trim()) setVerified(false);
                  setPaperNumber(next);
                } else {
                  setElectronicNumber(next);
                }
              }} />
          </label>
        </div>
        {kind === "ttn" && <fieldset className="grid min-w-0 gap-2 sm:grid-cols-2">
          <legend className="mb-2 font-medium">Фактические реквизиты перевозки</legend>
          {transportFields.map(([key, label, maxLength]) => <label key={key} className="block min-w-0">{label}
            <input className={field} value={transport[key]} maxLength={maxLength} required autoComplete="off"
              onChange={event => {
                const next = event.target.value;
                if (next.trim() !== transport[key].trim()) setVerified(false);
                setTransport({ ...transport, [key]: next });
              }} />
          </label>)}
        </fieldset>}
        {paper && <>
          <label className="block">Реквизиты подписанного оригинала
            <input className={field} value={reference} maxLength={1000} required onChange={event => {
              const next = event.target.value;
              if (next.trim() !== reference.trim()) setVerified(false);
              setReference(next);
            }} />
          </label>
          <label className="flex gap-2"><input type="checkbox" checked={verified}
            onChange={event => setVerified(event.target.checked)} />Подпись ответственного проверена на бланке</label>
        </>}
        <div className="flex flex-wrap items-center gap-3">
          <Button type="submit" disabled={!ready || busy}>{paper ? "Зарегистрировать накладную" : "Подготовить запрос квитанции"}</Button>
          {!busy && draftPreview && <button type="submit" form={draftForm} className="min-h-8 text-sm text-accent underline">Печатный вид</button>}
          {!busy && !draftPreview && (kind === "tn" || kind === "ttn") && <PaperPreviewLink scope={scope} row={row} kind={kind} />}
        </div>
      </>}
    </fieldset>
  </form>
  {draftPreview && <form id={draftForm} hidden method="post" target="_blank" rel="noopener noreferrer"
    action={paperWaybillPreviewHref(scope, row, "ttn")}>
    <input type="hidden" name="transport" value={JSON.stringify(Object.fromEntries(draftFields))} />
  </form>}
  </>;
}

function CancellationForm({ busy, onCancel }: { busy: boolean; onCancel: (reason: string, requestKey: string) => void }) {
  const [reason, setReason] = useState("");
  const attempt = useRef<{ reason: string; requestKey: string } | null>(null);
  return <details>
    <summary className="cursor-pointer text-accent">Отменить регистрацию</summary>
    <form className="mt-2 space-y-2" onSubmit={event => {
      event.preventDefault();
      const normalizedReason = reason.trim();
      if (busy || !normalizedReason) return;
      if (attempt.current?.reason !== normalizedReason) {
        attempt.current = { reason: normalizedReason, requestKey: crypto.randomUUID() };
      }
      onCancel(normalizedReason, attempt.current.requestKey);
    }}>
      <label className="block">Причина отмены
        <textarea className={field} value={reason} maxLength={1000} required disabled={busy} onChange={event => setReason(event.target.value)} />
      </label>
      <Button type="submit" variant="secondary" disabled={busy || !reason.trim()}>Подтвердить отмену регистрации</Button>
    </form>
  </details>;
}
