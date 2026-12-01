"use client";

import { useEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import type { ShipmentDocumentReference } from "@/lib/document-register-api";

type Order = { order_id: number; number: string; warehouse_eta?: string | null;
  items: { sku_code: string; quantity: string }[] };
type Progress = { organization_id: number; deal_id: number; document_id: number; document_version: number;
  status: "confirmed" | "unreserved" | "requires_review" | "unavailable";
  lines: { line_no: number; name: string; unit: string | null; ordered: string; issued: string;
    remaining: string; reserved: string; released: string }[];
  act_ids?: number[]; inbound_supply?: Order[] | null; byn_amounts?: BynAmounts;
  open_cargos?: Cargo[]; issued_act_details?: Record<number, IssuedActDetails> };
type IssuedActDetails = { issuer_name: string | null; warehouses: string[]; waybill?: string };
type Cargo = {
  id: number; state: "office" | "printing" | "print_revoked" | "review" | "ready";
  printer?: string; waybill?: string;
  lines?: { line_no: number; name: string; unit: string | null; warehouse: string; qty: string }[];
};
type ReturnTask = { id: number; warehouse: string; status: string };
type BynAmounts = { amount: string; received: string | null; payment_refunded: string | null;
  remaining: string | null; issued_debt: string | null;
  returns: { status: "confirmed"; due: string; paid: string; sources: { entry_id: number; act_id: number }[] }
    | { status: "reconciliation_required" } | null };

const quantity = (value: string) => value.replace(/\.00$/, "").replace(".", ",");
const numberFormat = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 });
const byn = (value: string) => `${numberFormat.format(Number(value))} BYN`;
const cargoLabels = {
  office: "На оформлении", printing: "Передано на печать", print_revoked: "Назначение на печать отозвано",
  review: "Требуется сверка груза", ready: "Готово к выдаче",
};

export function DealInvoiceFulfillment({ org, deal, invoice, version, acts, revision }: {
  org: string; deal: string; invoice: number; version: number; acts: ShipmentDocumentReference[]; revision: string;
}) {
  const root = `/api/sales/organizations/${org}/deals/${deal}/document-register/${invoice}`;
  const [retry, setRetry] = useState(0);
  const [state, setState] = useState<{ key: string; progress?: Progress }>();
  const key = `${root}:${version}:${revision}:${retry}`;
  useEffect(() => {
    const controller = new AbortController();
    void fetch(`${root}/shipment-progress`, { cache: "no-store", signal: controller.signal })
      .then(async (response) => {
        if (!response.ok) throw new Error();
        const data: Progress = await response.json();
        if (data.organization_id !== Number(org) || data.deal_id !== Number(deal) || data.document_id !== invoice
          || data.document_version !== version || !Array.isArray(data.lines)) throw new Error();
        return data;
      }).then(progress => setState({ key, progress }))
      .catch(() => { if (!controller.signal.aborted) setState({ key }); });
    return () => controller.abort();
  }, [key, root, org, deal, invoice, version]);
  const current = state?.key === key ? state : undefined;
  const data = current?.progress;
  const confirmed = data?.status === "confirmed" || data?.status === "unreserved";
  const matchedActs = acts.filter(act => act.document_id === invoice && act.document_version === version
    && (!confirmed || data.act_ids?.includes(act.act_id)));

  return <section aria-label="Исполнение счёта" className="space-y-2 rounded-lg border border-line p-2 text-sm sm:p-3">
    <h3 className="font-semibold">Исполнение счёта</h3>
    {!current && <p role="status">Сверяем выдачу и резерв…</p>}
    {current && !data && <><p role="alert">Не удалось загрузить выдачу по этой версии счёта.</p>
      <Button variant="secondary" onClick={() => setRetry(value => value + 1)}>Повторить сверку</Button></>}
    {data && !confirmed && <p role="status">{data.status === "requires_review" ? "Требуется сверка выдачи и резерва." : "Данные о выдаче недоступны."}</p>}
    {confirmed && <>
      <p className="font-medium">{data.lines.every(line => Number(line.remaining) === 0) ? "Выдано полностью"
        : data.lines.some(line => Number(line.issued) > 0) ? "Выдано частично" : data.status === "unreserved" ? "Под заказ"
        : data.lines.some(line => Number(line.reserved) > 0) ? "Товар в резерве" : "Без резерва"}</p>
      {data.lines.map(line => <div key={line.line_no} className="space-y-1 border-t border-line pt-2">
        <p className="break-words font-semibold">{line.name}{line.unit ? ` · ${line.unit}` : ""}</p>
        <dl className="grid grid-cols-2 gap-1 sm:grid-cols-3">
          {[["По счёту", line.ordered], ["Выдано", line.issued], ["Не выдано", line.remaining],
            ["В резерве", line.reserved], ["Резерв снят", line.released]].map(([label, value]) =>
            <div key={label} className="rounded-md bg-sunken px-2 py-1"><dt className="text-muted">{label}</dt>
              <dd className="font-semibold tabular-nums">{quantity(value)}</dd></div>)}
        </dl>
      </div>)}
      <div className="border-t border-line pt-2"><p className="font-medium">Закупки по счёту</p>
        {data.inbound_supply == null ? <p className="text-muted">Нет данных о закупке.</p>
          : data.inbound_supply.length === 0 ? <p className="text-muted">Открытых назначений нет.</p>
          : <ul>{data.inbound_supply.map(order => <li key={order.order_id} className="break-words">
            {order.number || `Заказ №${order.order_id}`}{order.warehouse_eta ? ` · ожидается ${order.warehouse_eta}` : ""}
            {order.items.map(item => <p key={item.sku_code}>{item.sku_code} · {quantity(item.quantity)}</p>)}
          </li>)}</ul>}
      </div>
    </>}
    {confirmed && data.open_cargos?.map(cargo => <OpenCargo key={cargo.id} cargo={cargo} />)}
    {matchedActs.map(act => <InvoiceAct key={act.act_id} act={act}
      issued={data?.issued_act_details?.[act.act_id]} url={`${root}/shipment-acts/${act.source_key}/return-tasks`} />)}
    {confirmed && data.byn_amounts && <InvoiceAmounts amounts={data.byn_amounts} />}
  </section>;
}

function OpenCargo({ cargo }: { cargo: Cargo }) {
  const responsible = cargo.state === "printing" ? cargo.printer && `Кто печатает · ${cargo.printer}`
    : cargo.state === "office" || cargo.state === "print_revoked" ? "Кто оформляет · Офис-менеджер"
    : cargo.state === "ready" ? "Кто выдаёт · Кладовщик" : null;
  return <section aria-label="Груз по счёту" className="space-y-1 rounded-md border border-line bg-sunken p-2">
    <div className="flex flex-wrap items-baseline justify-between gap-x-3">
      <h4 className="font-semibold">{cargoLabels[cargo.state]}</h4>
      {cargo.waybill && <p className="break-words text-muted">{cargo.waybill}</p>}
    </div>
    {responsible && <p className="break-words">{responsible}</p>}
    {cargo.lines?.length ? <ul className="text-xs text-muted">{cargo.lines.map(line => <li
      key={`${line.line_no}:${line.warehouse}`} className="break-words">
      {line.name} · {quantity(line.qty)}{line.unit ? ` ${line.unit}` : ""} · склад {line.warehouse}
    </li>)}</ul> : null}
  </section>;
}

function InvoiceAmounts({ amounts }: { amounts: BynAmounts }) {
  const returned = amounts.returns;
  const original: [string, string | null][] = [["Сумма с НДС", amounts.amount], ["Получено по счёту", amounts.received]];
  if (amounts.payment_refunded) original.push(["Возвращено из оплаты счёта", amounts.payment_refunded]);
  original.push(["Остаток по счёту", amounts.remaining]);
  return <section aria-label="Расчёты по счёту" className="space-y-2 border-t border-line pt-2 [container-type:inline-size]">
    <h4 className="font-semibold">Расчёты по счёту</h4>
    <div className="grid gap-2 [@container(min-width:480px)]:grid-cols-2 [@container(min-width:740px)]:grid-cols-[1.35fr_1fr_1.2fr]">
      <div className="rounded-md border border-line p-2">
        <h5 className="font-semibold">По исходному счёту</h5>
        <AmountRows rows={original} />
      </div>
      <div className="rounded-md border border-line p-2">
        <h5 className="font-semibold">По выданному товару</h5>
        <AmountRows rows={[["Долг за выданное", amounts.issued_debt]]} />
      </div>
      <div className="col-span-full rounded-md border border-line bg-sunken p-2 [@container(min-width:740px)]:col-span-1">
        <h5 className="font-semibold">По товарному возврату</h5>
        {returned?.status === "reconciliation_required"
          ? <p role="status" className="mt-1 text-muted">Бухгалтерия сверяет расчёты по возврату.</p> : <>
          <AmountRows rows={[["Осталось вернуть клиенту", returned?.due ?? null], ["Выплачено клиенту", returned?.paid ?? null]]}
            missing="—" />
          {returned?.sources.map(source => <p key={source.entry_id} className="mt-1 break-words text-xs text-muted">
            По выписке · проводка № {source.entry_id} · возврат по акту WMS № {source.act_id}
          </p>)}
        </>}
      </div>
    </div>
  </section>;
}

function AmountRows({ rows, missing = "Нет данных" }: { rows: [string, string | null][]; missing?: string }) {
  return <dl className="mt-1 space-y-1">{rows.map(([label, value]) => <div key={label}
    className="grid grid-cols-[minmax(0,1fr)_auto] items-baseline gap-x-2">
    <dt className="text-muted">{label}</dt><dd className="whitespace-nowrap font-semibold tabular-nums">{value === null ? missing : byn(value)}</dd>
  </div>)}</dl>;
}

function InvoiceAct({ act, url, issued }: { act: ShipmentDocumentReference; url: string; issued?: IssuedActDetails }) {
  const [open, setOpen] = useState(false);
  const date = act.operation_date.replace(/^(\d{4})-(\d{2})-(\d{2})$/, "$3.$2.$1");
  return <details onToggle={event => setOpen(event.currentTarget.open)} className="rounded-md border border-line p-2">
    <summary className="cursor-pointer font-medium">Акт WMS № {act.act_id} · <time
      className="whitespace-nowrap" dateTime={act.operation_date}>{date}</time>
      {issued?.waybill && <span className="block break-words text-xs font-normal text-muted">{issued.waybill}</span>}
      {issued && <span className="block break-words text-xs font-normal">
        Кто выдал · {issued?.issuer_name || "Имя недоступно"}
      </span>}
      {issued?.warehouses.length ? <span className="block break-words text-xs font-normal text-muted">
        Склад {issued.warehouses.join(", ")}
      </span> : null}
    </summary>
    <p className="break-words text-xs text-muted">Учётная запись · <span>{act.actor}</span></p>
    {act.can_open_wms_original !== false && <a href={act.document_url} className="text-accent underline">Открыть исходный акт</a>}
    <ReturnHandoff url={url} open={open} />
  </details>;
}

function ReturnHandoff({ url, open }: { url: string; open: boolean }) {
  const [tasks, setTasks] = useState<ReturnTask[]>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const lock = useRef(false);
  const requestKey = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    void fetch(url, { cache: "no-store", signal: controller.signal })
      .then(async response => {
        if (!response.ok) throw new Error();
        const data = await response.json();
        if (!Array.isArray(data.tasks)) throw new Error();
        if (!lock.current) setTasks(data.tasks);
      })
      .catch(() => { if (!controller.signal.aborted) setError("Не удалось проверить задачу склада."); });
    return () => controller.abort();
  }, [open, url]);
  async function load(method: "GET" | "POST") {
    if (lock.current) return;
    lock.current = true;
    setBusy(true); setError("");
    try {
      if (method === "POST") requestKey.current ??= crypto.randomUUID();
      const response = await fetch(url, { method, cache: "no-store", ...(method === "POST" ? {
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ request_key: requestKey.current }),
      } : {}) });
      const data = await response.json();
      if (!response.ok || !Array.isArray(data.tasks)) throw new Error(typeof data.detail === "string"
        ? data.detail : "Не удалось проверить задачу склада.");
      setTasks(data.tasks);
      if (method === "POST") requestKey.current = undefined;
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Не удалось проверить задачу склада.");
    } finally { lock.current = false; setBusy(false); }
  }
  return <div className="mt-2 space-y-2">
    {tasks && tasks.length > 0 && <ul aria-label="Задачи возврата">{tasks.map(task => <li key={task.id}>
      Задача № {task.id} · {task.warehouse} · {task.status === "done" ? "Приёмка на проверку записана" : "Передано на склад"}
    </li>)}</ul>}
    <div className="flex flex-wrap gap-2">
      {tasks?.some(task => task.status === "open")
        ? <Button variant="ghost" disabled={busy} onClick={() => void load("GET")}>Обновить статус</Button>
        : <Button variant="secondary" disabled={busy || (!tasks && !error)} onClick={() => void load("POST")}>
          {tasks?.length ? "Передать ещё один возврат" : "Передать возврат на склад"}
        </Button>}
    </div>
    {error && <p role="alert">{error}</p>}
    {tasks?.length === 0 && <p role="status">Задач по этому акту пока нет.</p>}
  </div>;
}
