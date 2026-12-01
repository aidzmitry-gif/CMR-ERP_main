"use client";

import { useEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { Select } from "@/components/ui/input";
import { captureAuthGeneration } from "@/lib/auth-generation";

type Source = {
  transaction_id: number;
  occurred_on: string | null;
  amount: string | null;
  payer_name: string | null;
  payer_unp: string | null;
  purpose: string | null;
  ext_id?: string;
  source_external_id?: string;
};
export type BynReceiptRow = {
  source_snapshot: Source;
  imported: boolean;
  entry_id?: number | null;
  byn_allocation?: "automatic" | "allocated";
};
type Quote = {
  organization_id: number; source_transaction_id: number; invoice_id: number; invoice_number: string;
  invoice_date: string; entry_id: number | null; basis_digest: string; source_digest: string;
  debt_before: string; amount: string; debt_after: string; bank_account: string; settlement_account: string;
};
type Allocation = Omit<Quote, "basis_digest" | "debt_before" | "debt_after"> & {
  status: "allocated"; settlement_id: number; automatic: boolean;
  basis_digest: string | null; debt_before: string | null; debt_after: string | null;
};
type Result = {
  organization_id: number; source: Source; source_digest: string; next_after_id: number | null; options: Quote[];
  status: "choose_invoice" | "posted" | "review" | "allocated"; reason?: string; allocation?: Allocation;
};

const numberFormat = new Intl.NumberFormat("ru-BY");
const dateText = (value: string | null) => value?.split("-").reverse().join(".") || "Дата неизвестна";
function money(value: string | null) {
  if (!value || !/^\d+\.\d{2}$/.test(value)) return "Нет данных";
  const [whole, cents] = value.split(".");
  return `${numberFormat.format(BigInt(whole))},${cents} BYN`;
}

async function readJson(response: Response, fallback: string) {
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) throw new Error(typeof data?.detail === "string" ? data.detail : fallback);
  return data;
}

type Shared = {
  org: string; disabled: boolean;
  onOther: (id: number) => void;
  onEntry?: (id: number, trigger: HTMLButtonElement) => void;
  onPosted: () => void;
};

export function AccountingBynReceipts({ rows, ...shared }: Shared & { rows: BynReceiptRow[] }) {
  const [selection, setSelection] = useState<number | null>(null);
  const [saving, setSaving] = useState(false);
  const row = rows.find(item => item.source_snapshot.transaction_id === selection) ?? rows[0];
  if (!row) return null;
  const id = row.source_snapshot.transaction_id;
  return <section aria-label="Поступления BYN" className="space-y-3 rounded-xl border border-line p-3 sm:p-4 [container-type:inline-size]">
    <h3 className="font-semibold">Поступления BYN</h3>
    <div className="grid min-w-0 gap-3 [@container(min-width:600px)]:grid-cols-[minmax(200px,1fr)_minmax(0,1.75fr)]">
      <label className="grid gap-1 text-sm [@container(min-width:600px)]:hidden">
        Выбрать поступление
        <Select value={id} disabled={shared.disabled || saving} onChange={event => setSelection(Number(event.target.value))}>
          {rows.map(({ source_snapshot: source }) => <option key={source.transaction_id} value={source.transaction_id}>
            {money(source.amount)} · {dateText(source.occurred_on)} · {source.payer_name || "Без плательщика"}
            {(source.source_external_id || source.ext_id) && ` · ${source.source_external_id || source.ext_id}`}
          </option>)}
        </Select>
      </label>
      <ul aria-label="Строки выписки BYN" className="hidden max-h-96 space-y-1 overflow-y-auto [@container(min-width:600px)]:block">
        {rows.map(item => {
          const source = item.source_snapshot, active = source.transaction_id === id;
          return <li key={source.transaction_id}><button type="button" aria-pressed={active} data-statement-source={source.transaction_id}
            className={`w-full rounded-lg border px-3 py-2 text-left text-sm ${active ? "border-accent bg-accent/5" : "border-line"}`}
            disabled={shared.disabled || saving} onClick={() => setSelection(source.transaction_id)}>
            <b>{money(source.amount)}</b>
            <span className="block break-words">{source.payer_name || "Плательщик не указан"}</span>
            <span className="block text-xs text-muted">{dateText(source.occurred_on)} · {item.byn_allocation
              ? "Распределено" : item.imported ? "Проводка записана" : "К проверке"}</span>
            {(source.source_external_id || source.ext_id) &&
              <span className="block break-words text-xs text-muted">{source.source_external_id || source.ext_id}</span>}
          </button></li>;
        })}
      </ul>
      <ReceiptDetails key={`${shared.org}:${id}`} {...shared} row={row} onSaving={setSaving} />
    </div>
  </section>;
}

function ReceiptDetails({ org, row, disabled, onOther, onEntry, onPosted, onSaving }: Shared & {
  row: BynReceiptRow; onSaving: (value: boolean) => void;
}) {
  const source = row.source_snapshot;
  const url = `/api/accounting/organizations/${org}/bank-import/byn-invoice/${source.transaction_id}`;
  const [loaded, setLoaded] = useState<{ data?: Result; error?: string; limitedAccess?: true; generation: string | null }>();
  const [retry, setRetry] = useState(0);
  const [selected, setSelected] = useState("");
  const [pending, setPending] = useState(false);
  const [actionError, setActionError] = useState("");
  const alive = useRef(false);
  const locked = useRef(false);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);

  useEffect(() => {
    const controller = new AbortController();
    const generation = captureAuthGeneration();
    const current = () => !controller.signal.aborted && generation === captureAuthGeneration();
    void (async () => {
      try {
        const response = await fetch(url, { cache: "no-store", signal: controller.signal });
        if (response.status === 403) {
          if (current()) setLoaded({ limitedAccess: true, generation });
          return;
        }
        const data: Result = await readJson(response, "Не удалось проверить поступление.");
        if (String(data.organization_id) !== org || data.source?.transaction_id !== source.transaction_id || !Array.isArray(data.options)) {
          throw new Error("Ответ не соответствует выбранному поступлению.");
        }
        if (current()) setLoaded({ data, generation });
      } catch (reason) {
        if (current()) setLoaded({ error: (reason as Error).message, generation });
      }
    })();
    return () => controller.abort();
  }, [url, org, source.transaction_id, row.imported, row.byn_allocation, retry]);

  const result = loaded?.data;
  const saved = result?.allocation;
  const choice = result?.status === "posted" ? result.options[0] : result?.options.find(item => String(item.invoice_id) === selected);
  const quote = saved ?? choice;
  const recordedEntry = row.imported && row.entry_id && row.entry_id > 0 ? row.entry_id : null;

  function reload() {
    setLoaded(undefined); setSelected(""); setActionError(""); setRetry(value => value + 1);
  }

  async function loadMore() {
    if (!result?.next_after_id || locked.current) return;
    const generation = loaded?.generation;
    if (generation !== captureAuthGeneration()) return;
    locked.current = true; setPending(true);
    setActionError("");
    try {
      const next: Result = await readJson(await fetch(`${url}?after_id=${result.next_after_id}`, { cache: "no-store" }),
        "Не удалось загрузить следующие счета.");
      if (alive.current && generation === captureAuthGeneration()
        && String(next.organization_id) === org && next.source.transaction_id === source.transaction_id
        && next.source_digest === result.source_digest) {
        const options = [...result.options, ...next.options];
        setLoaded({ data: options.length && next.status === "review" ? { ...result, options, next_after_id: null }
          : { ...next, options }, generation });
      }
    } catch (cause) {
      if (alive.current && generation === captureAuthGeneration()) setActionError((cause as Error).message);
    } finally {
      locked.current = false; if (alive.current) setPending(false);
    }
  }

  async function confirm() {
    const generation = loaded?.generation;
    if (!result || !choice || saved || locked.current || generation !== captureAuthGeneration()) return;
    if (String(choice.organization_id) !== org || choice.source_transaction_id !== source.transaction_id) return;
    locked.current = true; setPending(true); onSaving(true); setActionError("");
    try {
      const response = await fetch(url, { method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ source_digest: choice.source_digest, invoice_id: choice.invoice_id, basis_digest: choice.basis_digest }) });
      const allocation: Allocation = await readJson(response, "Не получен результат. Повторите то же действие.");
      if (String(allocation.organization_id) !== org || allocation.source_transaction_id !== source.transaction_id
          || allocation.invoice_id !== choice.invoice_id || allocation.basis_digest !== choice.basis_digest
          || allocation.status !== "allocated" || !allocation.entry_id) throw new Error("Не получен результат. Повторите то же действие.");
      if (alive.current && generation === captureAuthGeneration()) {
        setLoaded({ data: { ...result, allocation, status: "allocated" }, generation });
        onPosted();
      }
    } catch (cause) {
      if (alive.current && generation === captureAuthGeneration()) setActionError((cause as Error).message);
    } finally {
      locked.current = false;
      onSaving(false);
      if (alive.current) setPending(false);
    }
  }

  const settled = result?.status === "allocated" && saved;
  return <div aria-label="Распределение поступления" className="min-w-0 space-y-3 rounded-lg border border-line bg-surface p-3 break-words" role="region">
    <div className="flex flex-wrap items-start justify-between gap-x-4 gap-y-1">
      <div><h4 className="font-semibold">{source.payer_name || "Плательщик не указан"}</h4>
        <p className="text-sm text-muted">{dateText(source.occurred_on)}{source.payer_unp ? ` · УНП ${source.payer_unp}` : ""}</p>
      </div>
      <div className="font-semibold tabular-nums">{money(source.amount)}</div>
    </div>
    {source.purpose && <p className="text-sm">{source.purpose}</p>}
    {!loaded && <p role="status">Проверяем выписку и долг по отгрузке…</p>}
    {loaded?.error && <p role="alert">{loaded.error}</p>}
    {loaded?.limitedAccess && <p className="text-sm text-muted">Разнести оплату по счёту может главный бухгалтер.</p>}
    {result?.status === "review" && <div className="rounded-md border border-line bg-sunken p-2 text-sm">
      <strong>Нужна сверка</strong><p>{result.reason}</p>
    </div>}
    {(result?.status === "review" || loaded?.limitedAccess) && recordedEntry && onEntry &&
      <Button variant="ghost" onClick={event => onEntry(recordedEntry, event.currentTarget)}>Открыть проводку № {recordedEntry}</Button>}
    {settled && <p role="status" className="font-medium text-money">{saved.automatic ? "Распределено автоматически" : "Оплата распределена"}</p>}
    {result?.status === "posted" && choice && <p className="text-sm">Проводка записана. Распределите оплату по исходному счёту.</p>}
    {result?.status === "choose_invoice" && <label className="grid gap-1 text-sm">
      Счёт покупателя
      <Select className="w-full" value={selected} disabled={disabled || pending} onChange={event => {
        setSelected(event.target.value); setActionError("");
      }}>
        <option value="">Выберите счёт</option>
        {result.options.map(option => <option key={option.invoice_id} value={option.invoice_id}>
          {option.invoice_number} от {dateText(option.invoice_date)} · долг {money(option.debt_before)}
        </option>)}
      </Select>
    </label>}
    {result?.status === "choose_invoice" && result.next_after_id !== null && <Button variant="ghost" disabled={disabled || pending}
      onClick={() => void loadMore()}>Показать ещё счета</Button>}
    {quote && <>
      <p className="text-sm font-medium [overflow-wrap:anywhere]">Счёт {quote.invoice_number} от {dateText(quote.invoice_date)}</p>
      <dl className="grid gap-1 [@container(min-width:600px)]:grid-cols-3">
        {(quote.debt_before === null ? [["Распределено на счёт", quote.amount]] :
          [["Долг до оплаты", quote.debt_before], ["В счёт долга", quote.amount], ["Остаток долга", quote.debt_after]]).map(([label, value]) =>
          <div key={label} className="flex flex-wrap gap-x-3 justify-between rounded-md bg-sunken px-2 py-1.5 text-sm [@container(min-width:600px)]:block">
            <dt className="text-muted">{label}</dt><dd className="font-semibold tabular-nums">{money(value)}</dd>
          </div>)}
      </dl>
      {quote.entry_id !== null && <details className="rounded-md border border-line p-2 text-sm [overflow-wrap:anywhere]">
        <summary className="cursor-pointer">Реквизиты проводки № {quote.entry_id}</summary>
        <p>Дт {quote.bank_account} / Кт {quote.settlement_account} · {money(quote.amount)}</p>
        <p>Строка выписки № {source.transaction_id} от {dateText(source.occurred_on)}</p>
        {source.source_external_id && <p className="text-muted">Идентификатор банка {source.source_external_id}</p>}
        {onEntry && <Button variant="ghost" onClick={event => onEntry(quote.entry_id!, event.currentTarget)}>Открыть проводку</Button>}
      </details>}
    </>}
    {(result?.status === "choose_invoice" || result?.status === "posted") && <Button disabled={disabled || pending || !choice}
      onClick={() => void confirm()}>{pending ? "Сохраняем…" : result.status === "posted" ? "Распределить оплату" : "Провести и распределить"}</Button>}
    {actionError && <p role="alert" className="text-red-700">{actionError}</p>}
    {(loaded?.error || actionError) && <Button variant="secondary" disabled={pending} onClick={reload}>Обновить расчёт</Button>}
    {(result || loaded?.limitedAccess) && !row.imported && !saved && <details className="text-sm text-muted">
      <summary className="cursor-pointer">Другая банковская операция</summary>
      <Button variant="ghost" disabled={disabled || pending} onClick={() => onOther(source.transaction_id)}>Открыть ручную проводку</Button>
    </details>}
  </div>;
}
