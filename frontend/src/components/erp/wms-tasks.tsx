"use client";

import clsx from "clsx";
import { useMemo, useState } from "react";

import { WmsReturnIntake } from "@/components/erp/wms-return-intake";
import { Button } from "@/components/ui/button";
import { formatNumber } from "@/lib/format";
import {
  fetchTasks,
  patchTask,
  taskKindLabel,
  taskStatusLabel,
  type WmsTask,
} from "@/lib/wms-warehouse";

const KIND_TABS = [
  { id: "", label: "Все" },
  { id: "putaway", label: "Размещение" },
  { id: "pick", label: "Подбор" },
  { id: "return-intake", label: "Возвраты" },
];
const STATUS_STYLES: Record<string, string> = {
  open: "bg-amber-50 text-amber-600",
  in_progress: "bg-blue-50 text-blue-600",
  done: "bg-green-50 text-green-600",
  canceled: "bg-sunken text-muted",
};

export function WmsTasks({ initial }: { initial: WmsTask[] }) {
  const [tasks, setTasks] = useState<WmsTask[]>(initial);
  const [kind, setKind] = useState("");
  const [toLoc, setToLoc] = useState<Record<number, string>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [activeReturn, setActiveReturn] = useState<number>();

  async function refresh() {
    setTasks(await fetchTasks());
  }
  async function reload() {
    if (busy) return;
    setBusy(true); setError("");
    try { await refresh(); }
    catch (e) { setError(e instanceof Error ? e.message : "Не удалось обновить задания."); }
    finally { setBusy(false); }
  }
  async function act(t: WmsTask, patch: Record<string, unknown>) {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      if (!await patchTask(t.id, patch)) throw new Error("Не удалось изменить задание. Проверьте доступ и состояние документа.");
      await refresh();
    } catch (e) { setError(e instanceof Error ? e.message : "Не удалось обновить складские задания."); }
    finally { setBusy(false); }
  }

  const rows = useMemo(
    () => tasks.filter((t) => t.kind !== "return-intake" && (!kind || t.kind === kind)),
    [tasks, kind],
  );
  const returns = tasks.filter(task => task.kind === "return-intake");

  return (
    <div className="min-w-0 w-0 flex-1 overflow-auto p-3 sm:p-6 lg:pr-24">
      {error && <p role="alert" className="mb-4 text-sm text-red-700">{error}</p>}
      <button onClick={() => void reload()} disabled={busy} className="mb-3 rounded-lg border border-line px-3 py-2 text-sm">Обновить задания</button>
      {kind !== "return-intake" && <p className="text-sm text-muted">
        Задачи кладовщику. Завершение размещения перемещает товар в постоянную ячейку,
        завершение подбора списывает со склада (движение расхода).
      </p>}

      <div className="mt-4 inline-flex flex-wrap rounded-lg border border-line bg-sunken p-1">
        {KIND_TABS.map((k) => (
          <button key={k.id} onClick={() => setKind(k.id)} aria-pressed={kind === k.id}
            className={clsx("rounded-md px-3 py-1.5 text-sm font-medium",
              kind === k.id ? "bg-surface text-accent-ink shadow-sm" : "text-muted")}>
            {k.label}
          </button>
        ))}
      </div>

      {(!kind || kind === "return-intake") && <div className="mt-3 space-y-2">
        {kind === "return-intake" && !returns.length && <p className="text-sm text-muted">Задач по возвратам нет.</p>}
        {returns.map(task => <article key={task.id} aria-label={`Задача возврата № ${task.id}`}
          className="rounded-xl border border-line bg-surface">
          <div className="flex flex-wrap items-center justify-between gap-2 p-3 sm:px-4">
            <div>
              <p className="text-sm font-semibold">Возврат клиента · задача № {task.id}</p>
              <p className="text-sm text-muted">{task.warehouse} · Юрлицо № {task.organization_id} · {taskStatusLabel(task.status)}</p>
            </div>
            <Button variant="secondary" aria-expanded={activeReturn === task.id}
              onClick={() => setActiveReturn(current => current === task.id ? undefined : task.id)}>
              {activeReturn === task.id ? "Свернуть" : task.status === "done" ? "Открыть результат" : "Открыть приёмку возврата"}
            </Button>
          </div>
          {activeReturn === task.id && <WmsReturnIntake task={task} onReceived={() => void reload()} />}
        </article>)}
      </div>}
      {kind !== "return-intake" && (kind || rows.length > 0 || returns.length === 0) && <div className="mt-3 overflow-x-auto rounded-xl border border-line bg-surface">
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b border-line text-left text-xs uppercase tracking-wide text-muted">
              <th className="px-4 py-2 font-medium">Юрлицо</th>
              <th className="px-4 py-2 font-medium">Склад</th>
              <th className="px-4 py-2 font-medium">Тип</th>
              <th className="px-4 py-2 font-medium">Код</th>
              <th className="px-4 py-2 text-right font-medium">Кол-во</th>
              <th className="px-4 py-2 font-medium">Документ</th>
              <th className="px-4 py-2 font-medium">Статус</th>
              <th className="px-4 py-2 text-right font-medium">Действия</th>
            </tr>
          </thead>
          <tbody>
            {rows.length === 0 && (
              <tr><td colSpan={8} className="px-4 py-6 text-center text-muted">Задач нет</td></tr>
            )}
            {rows.map((t) => {
              const openish = t.status === "open" || t.status === "in_progress";
              return (
                <tr key={t.id} className="border-b border-line last:border-0">
                  <td className="px-4 py-2.5 text-muted">{t.organization_id ? `Юрлицо №${t.organization_id}` : "Не определено"}</td>
                  <td className="px-4 py-2.5 text-muted">{t.warehouse}</td>
                  <td className="px-4 py-2.5 text-ink">{taskKindLabel(t.kind)}</td>
                  <td className="px-4 py-2.5 font-mono text-xs text-muted">{t.sku_code}</td>
                  <td className="px-4 py-2.5 text-right tabular-nums text-ink">{formatNumber(t.qty)}</td>
                  <td className="px-4 py-2.5 font-mono text-xs text-faint">{t.doc_ref || "—"}</td>
                  <td className="px-4 py-2.5">
                    <span className={clsx("inline-flex rounded-md px-2 py-0.5 text-xs font-medium", STATUS_STYLES[t.status])}>
                      {taskStatusLabel(t.status)}
                    </span>
                  </td>
                  <td className="px-4 py-2.5">
                    <div className="flex items-center justify-end gap-1.5">
                      {openish && t.status === "open" && (
                        <button onClick={() => act(t, { status: "in_progress" })} disabled={busy}
                          className="rounded-lg border border-line px-2 py-1 text-xs text-muted hover:bg-sunken disabled:opacity-60">
                          В работу
                        </button>
                      )}
                      {openish && t.kind === "putaway" && (
                        <input value={toLoc[t.id] ?? ""} onChange={(e) => setToLoc((s) => ({ ...s, [t.id]: e.target.value }))}
                          placeholder="ячейка id" inputMode="numeric"
                          className="w-20 rounded-lg border border-line bg-surface px-2 py-1 text-xs outline-none focus:border-accent" />
                      )}
                      {openish && (
                        <button
                          onClick={() => act(t, t.kind === "putaway"
                            ? { status: "done", to_location_id: Number(toLoc[t.id]) || null }
                            : { status: "done" })}
                          disabled={busy}
                          className="rounded-lg bg-accent px-2 py-1 text-xs font-medium text-white hover:bg-accent-ink disabled:opacity-60">
                          Завершить
                        </button>
                      )}
                    </div>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>}
    </div>
  );
}
