"use client";

import { useEffect, useRef, useState } from "react";
import type { DealDoc } from "@/lib/api";
import { contractDraftAmountLabel } from "@/lib/document-status-labels";
import type { DocumentReadiness } from "./deal-documents";
import { useUnsavedDocumentGuard } from "@/lib/use-unsaved-document-guard";

type Change = { before: string | null; after: string | null };
type HistoryRow = { id: number; actor: string; changed_at: string; changes: Record<string, Change> };

export function sameDocumentBasis(a: DealDoc, b: DealDoc) {
  return (["id", "kind", "number", "status", "version", "content_sha256", "draft_edit_token", "reserve_mode",
    "reserve_status", "supersedes_id", "superseded_by_id", "payment_terms", "delivery_terms", "valid_until", "amount"] as const)
    .every(key => (a[key] ?? null) === (b[key] ?? null));
}

export function DealDocumentCard({ doc, refresh, label, readiness, openingDisabled }: {
  doc: DealDoc; refresh: () => Promise<void>; label?: string;
  readiness?: DocumentReadiness; openingDisabled?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [payment, setPayment] = useState(doc.payment_terms ?? "");
  const [delivery, setDelivery] = useState(doc.delivery_terms ?? "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [history, setHistory] = useState<HistoryRow[]>([]);
  const [historyLoaded, setHistoryLoaded] = useState(false);
  const [nextBeforeId, setNextBeforeId] = useState<number | null>(null);
  const submitting = useRef(false);
  const [basis, setBasis] = useState(doc);
  const [uncertain, setUncertain] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  const [conflicted, setConflicted] = useState(false);
  const retentionOwner = useRef({});
  const operation = useRef<{ basis: DealDoc; body: string; state: "dispatched" | "unknown" | "confirmed" | "conflict"; result?: unknown } | null>(null);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const ownerCurrent = () => mounted.current && (!readiness || readiness.ownerCurrent());
  const currentBasis = sameDocumentBasis(doc, basis) && (!readiness || readiness.ready && readiness.canUse(basis));
  const changed = payment !== (basis.payment_terms ?? "") || delivery !== (basis.delivery_terms ?? "");
  const confirmClose = useUnsavedDocumentGuard(open && changed);
  const retain = readiness?.retain;
  useEffect(() => {
    const owner = retentionOwner.current;
    retain?.(basis, owner, open || busy || uncertain);
    return () => retain?.(basis, owner, false);
  }, [retain, basis, open, busy, uncertain]);

  const historyRequest = useRef(0);
  async function loadHistory(beforeId?: number) {
    if (readiness && !readiness.canUse(doc)) return;
    const request = ++historyRequest.current;
    // This history belongs to the exact document ID, independently of a registry refresh.
    const current = () => ownerCurrent() && historyRequest.current === request;
    try {
      const url = `/api/sales/documents/${doc.id}/field-history?limit=20${beforeId ? `&before_id=${beforeId}` : ""}`;
      const response = await fetch(url, { cache: "no-store" });
      if (!current()) return;
      if (!response.ok) throw new Error("История документа недоступна.");
      const body = await response.json();
      if (!current()) return;
      if (body.document_id !== doc.id || !Array.isArray(body.items)) throw new Error("История документа не подтверждена.");
      setHistory((current) => beforeId ? [...current, ...body.items] : body.items);
      setNextBeforeId(typeof body.next_before_id === "number" ? body.next_before_id : null);
      setHistoryLoaded(true);
    } catch (cause) {
      if (!current()) return;
      setError(cause instanceof Error ? cause.message : "Не удалось открыть историю документа.");
      setHistoryLoaded(true);
    }
  }

  function reveal() {
    if (uncertain || operation.current?.state === "unknown") { setOpen(true); return; }
    if (readiness && !readiness.canUse(doc)) return;
    retain?.(doc, retentionOwner.current, true);
    setBasis(doc);
    setConfirmed(false); setConflicted(false);
    operation.current = null;
    setPayment(doc.payment_terms ?? "");
    setDelivery(doc.delivery_terms ?? "");
    setError("");
    setHistoryLoaded(false);
    setHistory([]);
    setNextBeforeId(null);
    setOpen(true);
    void loadHistory();
  }

  function close() {
    if (!submitting.current && confirmClose()) {
      ++historyRequest.current;
      setOpen(false);
    }
  }

  async function save() {
    if (submitting.current || uncertain || readiness && operation.current !== null) return;
    const admitted = readiness?.capture(basis);
    if (readiness && !admitted || !sameDocumentBasis(doc, basis)) {
      setError("Документ изменился или ещё проверяется. Ввод и исходная версия сохранены; сверьте документ перед сохранением."); return;
    }
    if (!basis.draft_edit_token || !/^[0-9a-f]{64}$/.test(basis.draft_edit_token)) {
      setError("Актуальная версия черновика не получена. Обновите реестр документов.");
      return;
    }
    submitting.current = true;
    setBusy(true);
    setError("");
    const wanted = { payment_terms: payment.trim() || null, delivery_terms: delivery.trim() || null };
    let sent = false, acknowledged = false;
    try {
      if (admitted && !admitted()) return;
      const body = JSON.stringify({ ...wanted, expected_edit_token: basis.draft_edit_token });
      operation.current = { basis, body, state: "dispatched" };
      sent = true;
      const response = await fetch(`/api/sales/documents/${basis.id}/draft`, {
        method: "PATCH", headers: { "Content-Type": "application/json" },
        body,
      });
      if (response.status === 409) {
        operation.current.state = "conflict";
        if (readiness) setConflicted(true);
        if (ownerCurrent()) setError("Черновик изменился или уже выпущен. Ваши правки сохранены в форме; сверьте документ перед повтором.");
        return;
      }
      if (!response.ok) {
        operation.current.state = "unknown";
        readiness?.recordOutcome?.(basis, "edit", "unknown", ownerCurrent());
        if (readiness) setUncertain(true);
        if (ownerCurrent()) setError("Сервер не подтвердил сохранение черновика. Правки оставлены в форме.");
        return;
      }
      const result = await response.json();
      if (result.id !== basis.id || result.status !== "draft" || result.payment_terms !== wanted.payment_terms ||
          result.delivery_terms !== wanted.delivery_terms || typeof result.draft_edit_token !== "string") {
        operation.current.state = "unknown";
        readiness?.recordOutcome?.(basis, "edit", "unknown", ownerCurrent());
        if (readiness) setUncertain(true);
        if (ownerCurrent()) setError("Результат сохранения не подтверждён. Проверьте документ перед повтором.");
        return;
      }
      acknowledged = true; operation.current.result = result; operation.current.state = "confirmed";
      readiness?.recordOutcome?.(basis, "edit", "confirmed", ownerCurrent());
      if (!ownerCurrent()) return;
      setConfirmed(true); setUncertain(false);
      setOpen(false);
      await refresh();
    } catch {
      if (sent && !acknowledged && operation.current) operation.current.state = "unknown";
      if (sent && !acknowledged) readiness?.recordOutcome?.(basis, "edit", "unknown", ownerCurrent());
      if (readiness && sent && !acknowledged) setUncertain(true);
      if (ownerCurrent()) setError(acknowledged ? "Изменения подтверждены; обновление списка не завершено." : "Результат сохранения неизвестен. Проверьте документ перед повтором.");
    } finally {
      submitting.current = false;
      if (mounted.current) setBusy(false);
    }
  }

  const labels: Record<string, string> = { payment_terms: "Условия оплаты", delivery_terms: "Условия поставки" };
  const draftAmountLabel = doc.status !== "draft" ? null : doc.kind === "contract" ? contractDraftAmountLabel
    : doc.kind === "invoice" ? "Итог выпуска не подтверждён; проверьте предпросмотр." : null;
  return <div className="mt-1">
    <button type="button" disabled={!open && (openingDisabled || !!readiness && !readiness.ready)} className="min-w-0 max-w-full text-left text-accent-ink underline [overflow-wrap:anywhere]" aria-label={label ?? `Открыть документ № ${doc.number}`} onClick={open ? close : reveal}>
      {label ?? `Открыть документ № ${doc.number}`}
    </button>
    {open && <section className="mt-2 space-y-2 rounded border border-line bg-surface p-3" aria-label={`Карточка документа ${doc.number}`}>
      <div className="flex items-center justify-between gap-2"><strong className="min-w-0 flex-1 [overflow-wrap:anywhere]">{doc.number} · версия {doc.version ?? 1} · {doc.status}</strong><button type="button" className="shrink-0" onClick={close} disabled={busy}>Закрыть</button></div>
      <p>Сделка: документ ID {doc.id}; {draftAmountLabel
        ?? <>сумма {doc.amount.toFixed(2)} {doc.currency || "(валюта не подтверждена)"}.</>}</p>
      {basis.status === "draft" ? <>
        <label className="block">Условия оплаты<input className="mt-1 w-full rounded border border-line bg-surface p-2" value={payment} maxLength={255} disabled={busy} onChange={(event) => { if (!submitting.current) setPayment(event.target.value); }} /></label>
        <label className="block">Условия поставки<input className="mt-1 w-full rounded border border-line bg-surface p-2" value={delivery} maxLength={255} disabled={busy} onChange={(event) => { if (!submitting.current) setDelivery(event.target.value); }} /></label>
        <button type="button" className="rounded bg-accent px-3 py-2 text-white disabled:opacity-50" disabled={busy || !!readiness && !readiness.ready}
          onClick={() => uncertain || conflicted || !currentBasis ? void refresh() : void save()}>{busy ? "Сохранение…" : uncertain || conflicted || !currentBasis ? "Сверить документ" : "Сохранить и закрыть"}</button>
        {(!currentBasis || uncertain) && <p role="alert">{uncertain ? "Результат исходной записи неизвестен; сверка только читает документы и не повторяет запись." : "Исходная версия изменена или недоступна. Ввод сохранён; сверка не заменяет исходную версию автоматически."}</p>}
      </> : <><p>Условия оплаты: {doc.payment_terms || "Не указаны"}</p><p>Условия поставки: {doc.delivery_terms || "Не указаны"}</p></>}
      {error && <p role="alert" className="text-red-700">{error}</p>}
      <h4 className="font-semibold">История изменений черновика</h4>
      {!historyLoaded && <p>Загрузка истории…</p>}
      {historyLoaded && history.length === 0 && !error && <p>Зафиксированных изменений нет; более ранние правки могут быть неизвестны.</p>}
      {history.map((row) => <div key={row.id} className="border-t border-line pt-2">
        <p>{row.actor} · {row.changed_at}</p>
        {Object.entries(row.changes).map(([field, value]) => <p key={field}>{labels[field] ?? field}: {value.before ?? "Не указано"} → {value.after ?? "Не указано"}</p>)}
      </div>)}
      {nextBeforeId && <button type="button" className="underline" onClick={() => void loadHistory(nextBeforeId)}>Показать более ранние изменения</button>}
    </section>}
    {confirmed && <p role="status">Изменения документа подтверждены.</p>}
  </div>;
}
