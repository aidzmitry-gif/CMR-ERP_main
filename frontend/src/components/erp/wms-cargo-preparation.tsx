"use client";

import { useEffect, useRef, useState } from "react";
import { useInstanceOrganization, withInstanceOrganization } from "@/components/instance-organization-gate";
import { Button } from "@/components/ui/button";
import { formatStockIssue, lineKey, prepare, selectableLimit, today } from "@/lib/invoice-physical-shipment-api";
import {
  cargoPreparation, confirmInitialCargo, officeWaybillHref, packingValues, prepareInitialCargo, warehouseCargo, warehouseCargoHref,
  type CargoPreparation, type InitialCargoCommand,
} from "@/lib/waybill-workflow-api";

const field = "block w-full min-w-0 rounded border border-line bg-surface p-2";
const message = (error: unknown) => error instanceof Error ? error.message : "Не удалось подготовить груз.";
const localized = (value: string) => value.replace(".", ",");

export function WmsCargoPreparation({ organizationId, documentId }: { organizationId: number; documentId: number }) {
  return <Preparation key={`${organizationId}:${documentId}`} organizationId={organizationId} documentId={documentId} />;
}

function Preparation({ organizationId, documentId }: { organizationId: number; documentId: number }) {
  const [data, setData] = useState<CargoPreparation | null>(null);
  const [warehouse, setWarehouse] = useState("");
  const [quantities, setQuantities] = useState<Record<string, string>>({});
  const [date, setDate] = useState(today);
  const [places, setPlaces] = useState("");
  const [mass, setMass] = useState("");
  const [command, setCommand] = useState<InitialCargoCommand | null>(null);
  const [saved, setSaved] = useState<string | null>(null);
  const [unsure, setUnsure] = useState(false);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");
  const connection = useRef<AbortController | null>(null);
  const locked = useRef(false);

  useEffect(() => {
    const controller = new AbortController();
    connection.current = controller;
    void cargoPreparation(organizationId, documentId, controller.signal)
      .then(value => { if (!controller.signal.aborted) setData(value); })
      .catch(cause => { if (!controller.signal.aborted) setError(message(cause)); })
      .finally(() => { if (!controller.signal.aborted) setBusy(false); });
    return () => controller.abort();
  }, [organizationId, documentId]);

  async function act(action: (signal: AbortSignal) => Promise<void>) {
    const signal = connection.current?.signal;
    if (!signal || signal.aborted || locked.current) return;
    locked.current = true;
    setBusy(true);
    setError("");
    try { await action(signal); }
    catch (cause) { if (!signal.aborted) setError(message(cause)); }
    finally {
      locked.current = false;
      if (!signal.aborted) setBusy(false);
    }
  }

  function update(before?: number) {
    void act(async signal => {
      const next = await cargoPreparation(organizationId, documentId, signal, before);
      if (signal.aborted) return;
      setData(next);
      if (!next.shipping_warehouses.includes(warehouse)) setWarehouse("");
    });
  }

  function check() {
    const packaging = packingValues(places, mass);
    if (!data || !data.shipping_warehouses.includes(warehouse) || !packaging) return;
    void act(async signal => {
      const shipment = prepare(data.scope, { ...data.preview, lines }, quantities, date, "Подготовка груза");
      const checked = await prepareInitialCargo(data.scope, shipment.body, packaging, signal);
      if (!signal.aborted) setCommand(checked);
    });
  }

  function confirm() {
    if (!data || !command) return;
    void act(async signal => {
      const sourceKey = command.shipment.source_key;
      try {
        await confirmInitialCargo(data.scope, command, signal);
      } catch (cause) {
        if (signal.aborted) return;
        setUnsure(true);
        try {
          const latest = await warehouseCargo({ organizationId, documentId, sourceKey }, signal);
          if (latest.request_key !== command.request_key || latest.revision !== 1) throw cause;
        } catch { throw cause; }
      }
      if (!signal.aborted) {
        setSaved(sourceKey);
        setCommand(null);
        setUnsure(false);
      }
    });
  }

  const lines = data?.preview.lines.filter(line => line.warehouse === warehouse && line.execution_mode === "wms") ?? [];
  const packaging = packingValues(places, mass);
  return <section aria-label="Подготовка груза" aria-busy={busy}
    className="min-w-0 space-y-4 rounded-xl border border-line bg-surface p-4">
    <header>
      <h1 className="text-xl font-semibold">Подготовка груза · <span className="whitespace-nowrap">счёт № {documentId}</span></h1>
      <a className="text-sm text-accent underline" href="/erp/wms/reservations">К резервам товаров</a>
    </header>
    {busy && !data && <p role="status">Загрузка резерва…</p>}
    {error && <p role="alert">{error}</p>}
    {saved && data && <div className="space-y-2">
      <p role="status">Груз подтверждён и доступен для оформления накладной.</p>
      <div className="flex flex-wrap gap-3">
        <a className="text-accent underline" href={warehouseCargoHref(documentId, saved)}>Открыть груз</a>
        <a className="text-accent underline" href={`/erp/accounting/stock-issues?invoice=${documentId}&deal=${data.scope.deal_id}&cargo=${saved}`}>Перейти к оформлению накладной</a>
        <a className="text-accent underline" href={officeWaybillHref(data.scope, saved)}>Оформление ТН‑2 и ТТН‑1 для офиса</a>
      </div>
    </div>}
    {!data && !busy && <Button variant="secondary" onClick={() => update()}>Обновить резерв</Button>}
    {data && !saved && !command && <>
      {data.open_cargo.length > 0 && <section aria-label="Подтверждённые грузы" className="space-y-2">
        <h2 className="font-semibold">Подтверждённые грузы</h2>
        <ul className="space-y-1">
          {data.open_cargo.map(cargo => <li key={cargo.source_key}><a className="text-accent underline"
            href={warehouseCargoHref(documentId, cargo.source_key)}>
            Груз № {cargo.confirmation_id} · редакция {cargo.revision}
          </a> · Мест {cargo.packaging.places} · {localized(cargo.packaging.gross_mass_kg)} кг ·{" "}
            <a className="text-accent underline" href={officeWaybillHref(data.scope, cargo.source_key)}>Оформление для офиса</a>
          </li>)}
        </ul>
        <div className="flex flex-wrap gap-2">
          {data.next_before_id !== null && <Button variant="secondary" disabled={busy}
            onClick={() => update(data.next_before_id ?? undefined)}>Предыдущие грузы</Button>}
          <Button variant="secondary" disabled={busy} onClick={() => update()}>Обновить резерв и грузы</Button>
        </div>
      </section>}
      {!data.shipping_warehouses.length ? <p>По этому счёту нет склада с WMS и действующим правом отгрузки.</p>
        : <form className="space-y-3" onSubmit={event => { event.preventDefault(); check(); }}>
          <fieldset disabled={busy} className="space-y-3">
            <legend className="font-semibold">Состав и упаковка</legend>
            <label className="block">Склад
              <select aria-label="Склад" className={field} value={warehouse} required onChange={event => {
                setWarehouse(event.target.value);
                setQuantities({});
              }}>
                <option value="">Выберите склад</option>
                {data.shipping_warehouses.map(name => <option key={name}>{name}</option>)}
              </select>
            </label>
            {lines.length > 0 && <ul className="divide-y divide-line rounded-lg border border-line">
              {lines.map(line => <li className="space-y-2 p-3" key={lineKey(line)}>
                <p className="break-words font-semibold">{line.sku_code} · строка {line.line_no}</p>
                <p>Осталось по резерву {localized(line.remaining_qty)} · в наличии {line.physical === null ? "—" : localized(line.physical)}</p>
                {selectableLimit(data.preview.lines, line) !== null && <label className="block">
                  Количество · строка {line.line_no}
                  <input className={`${field} max-w-36`} inputMode="decimal"
                    value={quantities[lineKey(line)] ?? ""}
                    onChange={event => setQuantities(current => ({ ...current, [lineKey(line)]: event.target.value }))} />
                </label>}
                {line.stock_issue && <div className="space-y-1">
                  <p className="font-medium">Сверка оставшегося резерва счёта</p>
                  <p>{formatStockIssue(line.stock_issue)}</p>
                </div>}
              </li>)}
            </ul>}
            {warehouse && <div className="grid gap-2 sm:grid-cols-3">
              <label>Дата отгрузки <input className={field} type="date" max={today()} required value={date}
                onChange={event => setDate(event.target.value)} /></label>
              <label>Число мест <input className={field} inputMode="numeric" required value={places}
                onChange={event => setPlaces(event.target.value)} /></label>
              <label>Масса брутто, кг <input className={field} inputMode="decimal" required value={mass}
                onChange={event => setMass(event.target.value)} /></label>
            </div>}
            <Button type="submit" disabled={!warehouse || !packaging || !Object.values(quantities).some(value => value.trim())}>
              Проверить груз
            </Button>
          </fieldset>
        </form>}
    </>}
    {command && <section aria-label="Сверка груза" className="space-y-3 rounded-lg border border-line p-3">
      <h2 className="font-semibold">Сверьте состав и партии</h2>
      <p>Мест {command.places} · {localized(command.gross_mass_kg)} кг</p>
      <ul className="space-y-2">
        {command.shipment.lines.map(line => <li key={lineKey(line)}>
          <p className="break-words">{lines.find(item => lineKey(item) === lineKey(line))?.sku_code} · {line.warehouse} · {localized(line.qty)}</p>
          {line.origin_slices && <ul className="text-sm text-muted">
            {line.origin_slices.map(slice => <li key={slice.source_movement_id}>
              Строка поступления № {slice.receipt_line_id} · {localized(slice.qty)}
            </li>)}
          </ul>}
        </li>)}
      </ul>
      {unsure && <p>Результат требует проверки. Повтор используется для той же команды.</p>}
      <div className="flex flex-wrap gap-2">
        <Button disabled={busy} onClick={confirm}>{unsure ? "Проверить результат и повторить" : "Подтвердить груз"}</Button>
        <Button variant="secondary" disabled={busy} onClick={() => { setCommand(null); setUnsure(false); update(); }}>
          {unsure ? "Обновить резерв и грузы" : "Вернуться к составу"}
        </Button>
      </div>
    </section>}
  </section>;
}

export const WmsCargoPreparationForInstallation = withInstanceOrganization(
  function WmsCargoPreparationForInstallation({ documentId }: { documentId: number }) {
    return <WmsCargoPreparation organizationId={useInstanceOrganization().id} documentId={documentId} />;
  },
);
