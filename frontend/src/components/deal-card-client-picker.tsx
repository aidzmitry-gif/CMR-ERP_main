"use client";

import { useEffect, useState } from "react";
import { loadDirectory, type ClientRow } from "@/lib/crm-directory";

export function DealCardClientPicker({ initialName, selected, disabled, onSelect }: {
  initialName: string;
  selected: ClientRow | null;
  disabled: boolean;
  onSelect: (value: ClientRow | null) => void;
}) {
  const [query, setQuery] = useState(initialName);
  const [search, setSearch] = useState<{ term: string; offset: number } | null>(() =>
    initialName.trim() ? { term: initialName.trim().slice(0, 120), offset: 0 } : null);
  const [rows, setRows] = useState<ClientRow[]>([]);
  const [nextOffset, setNextOffset] = useState<number | null>(null);
  const [status, setStatus] = useState<"idle" | "loading" | "ok" | "error">(search ? "loading" : "idle");
  useEffect(() => {
    if (!search) return;
    const abort = new AbortController();
    void loadDirectory("clients", search.term, search.offset, abort.signal).then(result => {
      if (abort.signal.aborted) return;
      if (result.status !== "ok") {
        setStatus("error");
        return;
      }
      const available = result.rows.filter((row): row is ClientRow =>
        "name" in row && row.source !== "crm" && row.is_active);
      setRows(prior => search.offset === 0 ? available : [...prior, ...available]);
      const end = search.offset + result.rows.length;
      setNextOffset(result.rows.length > 0 && end < result.total ? end : null);
      setStatus("ok");
    });
    return () => abort.abort();
  }, [search]);

  function find(offset: number) {
    setStatus("loading");
    setSearch({ term: query.trim(), offset });
  }

  return (
    <fieldset className="min-w-0 space-y-2" disabled={disabled}>
      <legend className="text-xs font-medium text-muted">Клиент <span className="text-accent-ink">* обязательно</span></legend>
      <div className="flex flex-wrap gap-2">
        <input data-edit-field="counterparty_id" aria-label="Название или УНП клиента" value={query} maxLength={120}
          onChange={event => {
            setQuery(event.target.value);
            setSearch(null);
            setNextOffset(null);
            setRows([]);
            setStatus("idle");
            onSelect(null);
          }}
          onKeyDown={event => {
            if (event.key === "Enter") { event.preventDefault(); find(0); }
          }}
          className="min-w-0 flex-1 rounded-lg border border-line bg-surface px-3 py-2 text-sm text-ink" />
        <button type="button" onClick={() => find(0)} className="rounded-lg border border-line px-3 py-2 text-sm">Найти</button>
      </div>
      {status === "loading" && <p role="status" className="text-xs text-muted">Загрузка справочника…</p>}
      {status === "error" && <p role="alert" className="text-xs text-red-700">Справочник недоступен. Повторите поиск.</p>}
      {rows.length > 0 && <ul aria-label="Доступные контрагенты" className="max-h-36 overflow-y-auto rounded-lg border border-line">
        {rows.map(row => <li key={row.id}>
          <button type="button" aria-pressed={row.id === selected?.id} onClick={() => onSelect(row)}
            className="w-full break-words border-b border-line px-3 py-2 text-left text-sm aria-pressed:bg-accent-soft">
            {row.name} <span className="text-xs text-muted">{row.unp ?? "УНП не указан"} · № {row.id}</span>
          </button>
        </li>)}
      </ul>}
      {status === "ok" && rows.length === 0 && <p className="text-xs text-muted">Подходящих контрагентов на этой странице нет.</p>}
      {search && nextOffset !== null && status !== "loading" &&
        <button type="button" onClick={() => find(nextOffset)} className="text-xs font-medium text-accent-ink underline">Показать ещё</button>}
      {selected && <p className="break-words text-xs text-muted">Выбран {selected.name}</p>}
    </fieldset>
  );
}
