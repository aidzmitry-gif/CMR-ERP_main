"use client";

import { useInstanceOrganization,withInstanceOrganization } from "@/components/instance-organization-gate";

import type { DealItemFull } from "@/lib/api";
import { createDealDemand,DealDemandError,fetchDealDemands,type DealDemand } from "@/lib/procurement-deal-demand";
import { ShoppingCart } from "lucide-react";
import Link from "next/link";
import { useCallback,useEffect,useRef,useState } from "react";

type Props = { dealId: string; items: DealItemFull[]; canOpenProcurement?: boolean };

function quantity(value: string): string | null {
  const match = /^(0|[1-9]\d*)(?:\.(\d{1,2}))?$/.exec(value.trim());
  if (!match || Number(value) <= 0) return null;
  return `${match[1]}.${(match[2] ?? "").padEnd(2, "0")}`;
}

function message(error: unknown) {
  return error instanceof Error ? error.message : "Не удалось создать потребность закупки.";
}

const units = (value: number | string) => Math.round(Number(value) * 100);
const decimal = (value: number) => (value / 100).toFixed(2);

function DealProcurementDemandsWorkspace({ dealId, items, canOpenProcurement }: Props) {

  const org = String(useInstanceOrganization().id);
  const [demands, setDemands] = useState<DealDemand[]>([]);
  const [drafts, setDrafts] = useState<Record<number, string>>({});
  const [loaded, setLoaded] = useState(false);
  const [busy, setBusy] = useState<number | null>(null);
  const [readError, setReadError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const keys = useRef(new Map<string, string>());
  const writing = useRef(false);
  const readAfterWrite = useRef<(() => void) | null>(null);
  const readVersion = useRef(0);
  const numericDealId = Number(dealId);

  const clearIfAccessDenied = useCallback((reason: unknown) => {
    if (!(reason instanceof DealDemandError) || ![401, 403, 404].includes(reason.status ?? 0)) return false;
    setDemands([]);
    setDrafts({});
    keys.current.clear();
    setLoaded(false);
    setError(null);
    setReadError("Потребности по этой сделке недоступны. Доступ проверится при возврате во вкладку.");
    return true;
  }, []);

  useEffect(() => {
    if (!Number.isInteger(numericDealId) || numericDealId <= 0) return;
    let reading = false;
    let repeat = false;
    let active = true;
    const read = () => {
      if (!active || document.hidden) return;
      if (writing.current) {
        readAfterWrite.current = read;
        return;
      }
      if (reading) {
        repeat = true;
        return;
      }
      reading = true;
      repeat = false;
      const version = ++readVersion.current;
      void fetchDealDemands(Number(org), numericDealId).then((rows) => {
        if (version !== readVersion.current) return;
        setDemands(rows);
        setLoaded(true);
        setReadError(null);
      }).catch((reason: unknown) => {
        if (version !== readVersion.current) return;
        if (clearIfAccessDenied(reason)) return;
        setLoaded(false);
        setReadError(`${message(reason)}. Повторная проверка при возврате во вкладку.`);
      }).finally(() => {
        reading = false;
        if (repeat) read();
      });
    };
    read();
    window.addEventListener("focus", read);
    document.addEventListener("visibilitychange", read);
    return () => {
      active = false;
      readAfterWrite.current = null;
      readVersion.current += 1;
      window.removeEventListener("focus", read);
      document.removeEventListener("visibilitychange", read);
    };
  }, [clearIfAccessDenied, numericDealId, org]);

  async function create(item: DealItemFull, remaining: number) {
    if (!loaded || writing.current) return;
    const requested = quantity(drafts[item.id] ?? decimal(remaining));
    if (!requested || units(requested) > remaining) {
      setError(`Укажите положительное количество не больше ${decimal(remaining)} для «${item.title}».`);
      return;
    }
    if (!org || !Number.isInteger(numericDealId) || numericDealId <= 0) {
      setError("Сначала выберите юрлицо закупки.");
      return;
    }
    const keyId = `${org}:${numericDealId}:${item.id}:${requested}`;
    const key = keys.current.get(keyId) ?? crypto.randomUUID();
    keys.current.set(keyId, key);
    writing.current = true;
    setBusy(item.id);
    setError(null);
    const version = ++readVersion.current;
    try {
      const saved = await createDealDemand(Number(org), numericDealId, item.id, requested, key);
      if (version !== readVersion.current) return;
      keys.current.delete(keyId);
      setDemands((previous) => [...previous.filter((row) => row.id !== saved.id), saved]);
      setDrafts((previous) => {
        const next = { ...previous };
        delete next[item.id];
        return next;
      });
      try {
        const rows = await fetchDealDemands(Number(org), numericDealId);
        if (version === readVersion.current && rows.some((row) => row.id === saved.id)) setDemands(rows);
      } catch (reason) {
        if (version === readVersion.current) clearIfAccessDenied(reason);
      }
    } catch (reason) {
      if (version === readVersion.current && !clearIfAccessDenied(reason)) setError(message(reason));
    } finally {
      writing.current = false;
      if (version === readVersion.current) {
        setBusy(null);
        const read = readAfterWrite.current;
        readAfterWrite.current = null;
        read?.();
      }
    }
  }

  return (
    <section className="mt-4 rounded-xl border border-line p-4" aria-label="Потребности закупки">
      <div className="flex items-center gap-2 font-semibold text-ink"><ShoppingCart size={18} className="text-accent-ink" /> Потребности закупки</div>
      <p className="mt-1 text-sm text-muted">Передайте дефицитную позицию в закупки. Это не создаёт резерв на складе или бухгалтерскую проводку.</p>
      <span className="text-sm text-muted">Юрлицо задано в настройках.</span>
      {readError && <p role="alert" className="mt-3 text-sm text-red-600">{readError}</p>}
      {error && <p role="alert" className="mt-3 text-sm text-red-600">{error}</p>}
      {org && <ul className="mt-3 space-y-2">
        {items.map((item) => {
          const related = demands.filter((row) => row.deal_item_id === item.id);
          const requested = related.reduce((sum, row) => sum + units(row.qty), 0);
          const ordered = related.reduce((sum, row) => sum + units(row.ordered_qty), 0);
          const uncovered = related.reduce((sum, row) => sum + units(row.free_qty), 0);
          const remaining = Math.max(0, units(item.qty) - requested);
          const allocations = related.flatMap((row) => row.allocations);
          return <li key={item.id} className="flex flex-wrap items-center gap-2 rounded-lg bg-sunken px-3 py-2 text-sm">
            <span className="min-w-0 flex-[1_1_12rem] break-words">{item.code} · {item.title}</span>
            {related.length > 0 && <div className="flex min-w-0 flex-[2_1_13rem] flex-wrap items-center gap-x-2 gap-y-1 text-muted"><span>Потребность {decimal(requested)}; закреплено за заказом {decimal(ordered)}; осталось обеспечить {decimal(uncovered)}</span>
              {allocations.map((allocation) => {
                const label = `Заказ поставщику #${allocation.order_id}, строка #${allocation.order_line_id}`;
                return canOpenProcurement
                  ? <Link key={allocation.id} className="text-accent underline" href={`/erp/procurement/orders/${allocation.order_id}?org=${org}`}>{label}</Link>
                  : <span key={allocation.id}>{label}</span>;
              })}
              {allocations.length === 0 && canOpenProcurement && <Link className="text-accent underline" href={`/erp/procurement/planning?org=${org}`}>Открыть план закупок юрлица #{org}</Link>}
            </div>}
            {remaining > 0 && <>
              <input aria-label={`Количество в потребность ${item.title}`} type="number" min="0.01" max={decimal(remaining)} step="0.01" value={drafts[item.id] ?? decimal(remaining)} onChange={(event) => setDrafts((previous) => ({ ...previous, [item.id]: event.target.value }))} disabled={!loaded || busy !== null} className="w-24 rounded-lg border border-line bg-surface px-2 py-1" />
              <span className="text-muted">{item.unit}</span>
              <button type="button" onClick={() => void create(item, remaining)} disabled={!loaded || busy !== null} className="rounded-lg bg-accent px-3 py-1 font-medium text-white disabled:opacity-60">В закупки</button>
            </>}
          </li>;
        })}
        {items.length === 0 && <li className="text-sm text-muted">Добавьте позицию сделки, чтобы передать её в закупки.</li>}
      </ul>}
    </section>
  );
}

const ScopedDealProcurementDemands = withInstanceOrganization(DealProcurementDemandsWorkspace);

export function DealProcurementDemands(props: Props) {
  return <ScopedDealProcurementDemands key={props.dealId} {...props} />;
}
