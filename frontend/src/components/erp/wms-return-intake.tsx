"use client";

import { useEffect, useRef, useState, type FormEvent } from "react";

import { Button } from "@/components/ui/button";
import type { WmsTask } from "@/lib/wms-warehouse";

type Lot = {
  line_source: string; lot: string; receipt_line_id: number; warehouse_id: number; warehouse: string;
  sku_code: string; shipped_quantity: string; maximum_receivable_quantity: string | null;
  previous_native_received_quantity: string | null; documentary_legacy_return_quantity: string | null;
  eligible_to_receive?: boolean;
};
type Basis = {
  organization_id: number; source_key: string; act_id: number; act_digest: string; post_eligible: boolean;
  latest_intake_id: number | null; lots: Lot[];
  baseline: { record_id: number | null; record_digest: string | null; status: string };
};
type Receipt = {
  receipt_id: number; source_key: string; request_key: string; act_id: number; warehouse: string;
  custody_reference: string; lines: { sku_code: string; lot: string; receipt_line_id: number; accepted_quantity: string }[];
};

const lotKey = (lot: Lot) => JSON.stringify([lot.line_source, lot.lot, lot.receipt_line_id]);
const qty = (value: string | null) => value === null ? "Неизвестно" : value.replace(/(\.\d*?)0+$/, "$1").replace(/\.$/, "").replace(".", ",");
const fieldClass = "min-h-9 w-full rounded-md border border-line bg-surface px-2 py-1.5 text-ink";

async function readJson(response: Response, fallback: string) {
  const result = await response.json().catch(() => null);
  if (!response.ok || result === null) {
    throw new Error(typeof result?.detail === "string" ? result.detail : fallback);
  }
  return result;
}

export function WmsReturnIntake({ task, onReceived }: { task: WmsTask; onReceived: () => void }) {
  const path = `/api/wms/organizations/${task.organization_id}/shipments/${task.doc_ref}`;
  const doneKey = task.status === "done" ? task.note.split("/")[1] : undefined;
  const [basis, setBasis] = useState<Basis>();
  const [receipt, setReceipt] = useState<Receipt>();
  const [amounts, setAmounts] = useState<Record<string, string>>({});
  const [document, setDocument] = useState("");
  const [custody, setCustody] = useState("");
  const [pending, setPending] = useState<{ key: string; body: string }>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const lock = useRef(false);

  function validateReceipt(record: Receipt | undefined, key: string) {
    if (!record || record.source_key !== task.doc_ref || record.request_key !== key
      || record.warehouse !== task.warehouse || !Array.isArray(record.lines)) {
      throw new Error("Не удалось подтвердить результат по исходному акту.");
    }
    return record;
  }

  useEffect(() => {
    const controller = new AbortController();
    const endpoint = doneKey ? `return-intakes/${doneKey}` : "return-intake-basis";
    if (!task.organization_id || !task.doc_ref || (task.status === "done" && !doneKey)) return;
    void fetch(`${path}/${endpoint}`, { cache: "no-store", signal: controller.signal })
      .then(response => readJson(response, "Не удалось загрузить данные по исходному акту."))
      .then(result => {
        if (controller.signal.aborted) return;
        if (doneKey) {
          if (result.receipt?.source_key !== task.doc_ref || result.receipt?.request_key !== doneKey
            || result.receipt?.warehouse !== task.warehouse || !Array.isArray(result.receipt?.lines)) throw new Error();
          setReceipt(result.receipt);
          return;
        }
        if (result.organization_id !== task.organization_id || result.source_key !== task.doc_ref
          || !Array.isArray(result.lots)) throw new Error();
        setBasis(result);
      }).catch(cause => {
        if (!controller.signal.aborted) setError(cause.message || "Исходный акт недоступен.");
      });
    return () => controller.abort();
  }, [path, task.organization_id, task.doc_ref, task.status, task.warehouse, doneKey, revision]);

  const lots = basis?.lots.filter(lot => lot.warehouse === task.warehouse) ?? [];
  const rows = lots.flatMap(lot => {
    const value = (amounts[lotKey(lot)] ?? "").trim().replace(",", ".");
    return value ? [{ lot, value }] : [];
  });
  const valid = rows.length > 0 && rows.every(({ lot, value }) =>
    lot.eligible_to_receive && /^\d+(\.\d{1,2})?$/.test(value)
      && Number(value) > 0 && Number(value) <= Number(lot.maximum_receivable_quantity));
  const mayReceive = task.status === "open" && Boolean(basis?.post_eligible && lots.some(lot => lot.eligible_to_receive));

  async function send(command: { key: string; body: string }, checkFirst: boolean) {
    if (lock.current) return;
    lock.current = true;
    setBusy(true);
    setError("");
    try {
      let result: { receipt: Receipt } | undefined;
      if (checkFirst) {
        const previous = await fetch(`${path}/return-intakes/${command.key}`, { cache: "no-store" });
        if (previous.status !== 404) result = await readJson(previous, "Не удалось проверить итог приёмки.");
      }
      if (!result) {
        const response = await fetch(`${path}/return-intakes?task_id=${task.id}`, {
          method: "POST", headers: { "Content-Type": "application/json" }, body: command.body,
        });
        if (response.status >= 400 && response.status < 500) {
          setPending(undefined);
          setBasis(undefined);
          setRevision(current => current + 1);
        }
        result = await readJson(response, "Не удалось подтвердить приёмку. Проверьте результат.");
      }
      setReceipt(validateReceipt(result?.receipt, command.key));
      setPending(undefined);
      onReceived();
    } catch (cause) {
      setError(cause instanceof Error && !(cause instanceof TypeError) ? cause.message
        : "Ответ от склада не получен. Проверьте, сохранилась ли приёмка.");
    } finally {
      lock.current = false;
      setBusy(false);
    }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!basis?.baseline.record_id || !basis.baseline.record_digest || !mayReceive
      || !valid || !document.trim() || !custody.trim() || pending || lock.current) return;
    const key = crypto.randomUUID();
    const body = JSON.stringify({
      request_key: key, expected_previous_intake_id: basis.latest_intake_id,
      warehouse_id: rows[0].lot.warehouse_id, act_digest: basis.act_digest,
      custody_reference: custody.trim(), evidence_refs: [document.trim()],
      baseline_record_id: basis.baseline.record_id, baseline_record_digest: basis.baseline.record_digest,
      lots: rows.map(({ lot, value }) => ({
        line_source: lot.line_source, lot: lot.lot, receipt_line_id: lot.receipt_line_id, accepted_quantity: value,
      })),
    });
    const command = { key, body };
    setPending(command);
    void send(command, false);
  }

  return <section aria-label="Приёмка возврата" className="space-y-3 border-t border-line p-3 text-sm sm:p-4">
    {(basis || receipt) && <h3 className="font-semibold">Исходный акт WMS № {receipt?.act_id ?? basis?.act_id} · {task.warehouse}</h3>}
    {error && <p role="alert" className="break-words text-danger">{error}</p>}
    {receipt ? <div role="status" className="space-y-1 rounded-md border border-line bg-sunken p-3">
      <p className="font-semibold">Принято на проверку · запись № {receipt.receipt_id}</p>
      <ul>{receipt.lines.map(line => <li key={JSON.stringify(line)} className="break-words">
        {line.sku_code} · партия {line.lot} · {qty(line.accepted_quantity)} шт.
      </li>)}</ul>
      <p className="break-words">Место хранения до проверки · {receipt.custody_reference}</p>
    </div> : !basis ? <div>
      {error ? <Button variant="secondary" onClick={() => { setError(""); setRevision(current => current + 1); }}>Повторить загрузку</Button>
        : <p role="status">Загружаем исходный акт…</p>}
    </div> : <form onSubmit={submit} className="space-y-3">
      {lots.length === 0 && <p role="status">Партии этого склада недоступны.</p>}
      {lots.length > 0 && !mayReceive && <p role="status">
        {lots.every(lot => lot.maximum_receivable_quantity === null)
          ? "Приёмка недоступна до сверки истории возвратов по этому акту."
          : "Приёмка недоступна. Проверьте доступ к складу и остаток по партиям."}
      </p>}
      <ul className="space-y-2">{lots.map(lot => {
        const key = lotKey(lot);
        return <li key={key} className="grid gap-2 rounded-md border border-line p-2 sm:grid-cols-[1fr_8rem]">
          <div className="min-w-0">
            <p className="break-words font-medium">{lot.sku_code} · партия {lot.lot} · строка № {lot.receipt_line_id}</p>
            <p className="text-muted">Выдано {qty(lot.shipped_quantity)} · ранее принято в ERP {qty(lot.previous_native_received_quantity)}</p>
            {Number(lot.documentary_legacy_return_quantity) > 0 && <p className="text-muted">
              Подтверждено при сверке прежних возвратов · {qty(lot.documentary_legacy_return_quantity)}
            </p>}
            <p>Можно принять · <strong>{qty(lot.maximum_receivable_quantity)}</strong></p>
          </div>
          {mayReceive && lot.eligible_to_receive && <label className="space-y-1">
            <span>Сколько приняли</span>
            <input inputMode="decimal" maxLength={16} placeholder="Например, 1"
              className={fieldClass} value={amounts[key] ?? ""} disabled={Boolean(pending)}
              onChange={event => setAmounts(current => ({ ...current, [key]: event.target.value }))} />
          </label>}
        </li>;
      })}</ul>
      {mayReceive && <div className="grid gap-2 sm:grid-cols-2">
        <label className="space-y-1"><span>Документ от покупателя</span>
          <input value={document} maxLength={500} placeholder="Например, ТН № 45"
            disabled={Boolean(pending)} onChange={event => setDocument(event.target.value)} className={fieldClass} /></label>
        <label className="space-y-1"><span>Ярлык места хранения до проверки</span>
          <input value={custody} maxLength={255} placeholder="Например, зона возвратов Р‑01"
            disabled={Boolean(pending)} onChange={event => setCustody(event.target.value)} className={fieldClass} /></label>
      </div>}
      {rows.length > 0 && !valid && <p role="status">Укажите положительное количество в пределах партии, до двух знаков после запятой.</p>}
      {pending ? <Button type="button" variant="secondary" disabled={busy} onClick={() => void send(pending, true)}>
        {busy ? "Сохраняем приёмку…" : "Проверить и завершить приёмку"}
      </Button> : mayReceive && <Button type="submit" disabled={!valid || !document.trim() || !custody.trim()}
        className="disabled:border-line disabled:bg-sunken disabled:text-muted disabled:opacity-100">
        Принять на проверку
      </Button>}
    </form>}
  </section>;
}
