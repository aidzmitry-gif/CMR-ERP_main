"use client";

import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Input, Select } from "@/components/ui/input";
import { DocumentRegisterError, registerId } from "@/lib/document-register-api";
import { claimClientBinding, fetchClientOptions, previewClientBinding, claimOwnedClientBinding, loadOwnedClientBinding,
  ownedClientClaim, prepareOwnedClientBinding, previewOwnedClientBinding,
  type BindingClaim, type BindingPreview, type ClientBinding, type ClientOption } from "@/lib/client-document-register-api";
import { assertInvoiceOwner, invoiceOwnerRead, matchingInvoiceV2Journal, preflightInvoiceIssuanceV3,
  type InvoiceOwnerLease, type InvoiceV2Journal } from "@/lib/invoice-issuance-api";

type Props = { org: string; dealId: string; onBound?: () => void; ownerLease?: InvoiceOwnerLease };
export function DealClientBinding({ org, dealId, onBound, ownerLease }: Props) {
  return <BindingCard key={`${org}/${dealId}/${ownerLease?.nonce ?? "legacy"}`} org={org} dealId={dealId} onBound={onBound} ownerLease={ownerLease} />;
}

function BindingCard({ org, dealId, onBound, ownerLease }: Props) {
  const [client, setClient] = useState("");
  const [clientSearch, setClientSearch] = useState("");
  const [clientOptions, setClientOptions] = useState<ClientOption[]>([]);
  const [lookupError, setLookupError] = useState("");
  const [evidence, setEvidence] = useState("");
  const [preview, setPreview] = useState<BindingPreview | null>(null);
  const [prepared, setPrepared] = useState<BindingClaim | null>(null);
  const [confirmed, setConfirmed] = useState<ClientBinding | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [ownedEntry, setOwnedEntry] = useState<InvoiceV2Journal | null>(null);
  const [loaded, setLoaded] = useState(!ownerLease);
  const mounted = useRef(false), posting = useRef(false), previewBusy = useRef(false);
  const generation = useRef(0), callback = useRef(onBound);
  const current = useCallback(() => mounted.current && (!ownerLease || (ownerLease.isCurrent()
    && ownerLease.context.organization_id === Number(org)
    && ownerLease.context.expected_deal_identity.id === Number(dealId))), [dealId, org, ownerLease]);
  useLayoutEffect(() => { callback.current = onBound; }, [onBound]);
  useLayoutEffect(() => { mounted.current = true; return () => { mounted.current = false; generation.current += 1; }; }, []);
  useEffect(() => {
    if (!ownerLease) return;
    let active = true;
    void Promise.resolve().then(async () => {
      if (!active || !current()) return;
      try {
        assertInvoiceOwner(ownerLease);
        await preflightInvoiceIssuanceV3(ownerLease);
        if (!active || !current()) return;
        assertInvoiceOwner(ownerLease);
        const entry = loadOwnedClientBinding(ownerLease);
        if (entry) {
          if (entry.phase === "confirmed") { setError("Подтверждённый исходный запрос требует сверки с текущей привязкой сделки."); return; }
          const body = ownedClientClaim(entry);
          setOwnedEntry(entry); setPrepared(body); setClient(String(body.counterparty_id)); setEvidence(body.evidence);
          // Frozen reviewed facts, not a claim about the current server assignment.
          setPreview({ assigned: false, binding: null, snapshot: body.expected_snapshot });
        }
        setLoaded(true);
      } catch (cause) { if (active && current()) setError(cause instanceof Error ? cause.message : "Исходный запрос недоступен."); }
    });
    return () => { active = false; };
  }, [ownerLease, current]);
  useEffect(() => {
    const term = clientSearch.trim();
    if (!term || !loaded) return;
    let active = true;
    const timer = window.setTimeout(() => {
      if (!current()) return;
      void (ownerLease ? invoiceOwnerRead(ownerLease, () => fetchClientOptions(org, dealId, term)) : fetchClientOptions(org, dealId, term))
        .then((items) => { if (active && current()) { setClientOptions(items); setLookupError(""); } })
        .catch((cause: Error) => { if (active && current()) { setClientOptions([]); setLookupError(cause.message); } });
    }, 250);
    return () => { active = false; window.clearTimeout(timer); };
  }, [org, dealId, clientSearch, loaded, ownerLease, current]);
  function changeClient(value: string) {
    if (!current() || !loaded || ownedEntry) return;
    generation.current += 1; previewBusy.current = false;
    setClient(value); setPreview(null); setPrepared(null); setConfirmed(null); setError(""); setBusy(false);
  }
  async function inspect() {
    if (!current() || !loaded || ownedEntry || previewBusy.current || posting.current || !registerId(org) || !registerId(dealId) || !registerId(client)) return;
    const token = ++generation.current;
    previewBusy.current = true; setBusy(true); setError(""); setPreview(null); setPrepared(null); setConfirmed(null);
    try {
      const value = ownerLease ? await previewOwnedClientBinding(ownerLease, client) : await previewClientBinding(org, dealId, client);
      if (current() && token === generation.current) { setPreview(value); if (value.assigned) setConfirmed(value.binding); }
    } catch (e) { if (current() && token === generation.current) setError((e as Error).message); }
    finally { if (current() && token === generation.current) { previewBusy.current = false; setBusy(false); } }
  }
  async function confirm() {
    if (!current() || !loaded || posting.current || busy || !preview || preview.assigned || confirmed || !evidence.trim()) return;
    const body = prepared || { counterparty_id: Number(client), expected_snapshot: preview.snapshot, evidence: evidence.trim() };
    const token = generation.current;
    posting.current = true; setPrepared(body); setBusy(true); setError("");
    let sent = ownedEntry;
    try {
      let value: ClientBinding;
      if (ownerLease) {
        assertInvoiceOwner(ownerLease);
        const entry = ownedEntry ?? loadOwnedClientBinding(ownerLease) ?? prepareOwnedClientBinding(ownerLease, body);
        sent = entry;
        setOwnedEntry(entry);
        value = await claimOwnedClientBinding(ownerLease, entry);
      } else value = await claimClientBinding(org, dealId, body);
      if (current() && token === generation.current) { setConfirmed(value); callback.current?.(); }
    } catch (e) {
      if (current() && token === generation.current) {
        setError((e as Error).message);
        // Definitive rejection invalidates the reviewed facts. An ambiguous
        // network/invalid-response error keeps the identical payload for retry.
        if (ownerLease) {
          try {
            const saved = sent ? matchingInvoiceV2Journal(ownerLease, sent.request) : loadOwnedClientBinding(ownerLease);
            setOwnedEntry(saved?.phase === "rejected" ? null : saved);
            if (saved?.phase === "rejected") { setPreview(null); setPrepared(null); }
          } catch { /* Keep the original facts when storage cannot be reconciled. */ }
        } else if (e instanceof DocumentRegisterError && e.status && e.status >= 400 && e.status < 500) { setPreview(null); setPrepared(null); }
      }
    } finally { posting.current = false; if (current() && token === generation.current) setBusy(false); }
  }
  return <section aria-label="Подтверждение клиента сделки" className="space-y-3 rounded-xl border border-line bg-surface p-4">
    <h3 className="font-semibold">Подтвердить клиента сделки</h3>
    <p className="text-sm text-muted">Юрлицо ID {org || "не выбрано"} · сделка ID {dealId}. Подтверждает главный бухгалтер по первичным основаниям. Совпадение названий не связывает клиентов.</p>
    {error && <p role="alert" className="text-red-700">{error}</p>}
    <label className="block text-sm">Поиск покупателя<Input aria-label="Поиск покупателя в справочнике" maxLength={100} value={clientSearch} disabled={!loaded || !!prepared || !!confirmed || !registerId(org) || !registerId(dealId)} onChange={(e) => { if (!current()) return; setClientSearch(e.target.value); setClientOptions([]); setLookupError(""); changeClient(""); }} /></label>
    <label className="block text-sm">Покупатель из справочника<Select aria-label="Покупатель из справочника" value={client} disabled={!loaded || !!prepared || !!confirmed || !registerId(org) || !registerId(dealId)} onChange={(e) => changeClient(e.target.value)}><option value="">Выберите покупателя</option>{clientOptions.map((option) => <option key={option.id} value={option.id}>{option.name} · {option.unp || "без УНП"} · ID {option.id}</option>)}</Select></label>
    {lookupError && <p role="alert">Справочник покупателей недоступен: {lookupError}</p>}
    <Button variant="secondary" disabled={!loaded || busy || !!prepared || !!confirmed || !registerId(org) || !registerId(dealId) || !registerId(client)} onClick={() => void inspect()}>Просмотреть привязку клиента</Button>
    {busy && <p role="status">Проверка привязки…</p>}
    {preview && !confirmed && <div className="space-y-2 rounded-lg border border-accent p-3 text-sm">
      <p className="font-semibold">Проверяемый клиент ID {preview.snapshot.client.id} · {preview.snapshot.client.name} · УНП {preview.snapshot.client.unp || "не указан"}</p>
      <p>Версия MDM {preview.snapshot.client.revision} · {preview.snapshot.client.is_active ? "активен" : "неактивен"}</p>
      <p>Сделка {preview.snapshot.deal.number} · ID {preview.snapshot.deal.id} · текущее название покупателя: {preview.snapshot.deal.counterparty} · ответственный ID {preview.snapshot.deal.owner_id ?? "не указан"}</p>
      <p>Просмотренные версии документов: {preview.snapshot.documents.length}</p>
      {preview.snapshot.documents.map((doc) => <div key={doc.id} className="break-all">
        <p>{doc.kind} · {doc.number} · ID {doc.id} · версия {doc.version} · сумма {doc.amount} · статус {doc.status}</p>
        <p>Заменяет ID {doc.supersedes_id ?? "нет"} · заменён ID {doc.superseded_by_id ?? "нет"} · хеш сохранённого содержания: {doc.content_sha256 || "не сохранён"}</p>
      </div>)}
      <label className="block">Первичное основание<Input aria-label="Основание привязки клиента" maxLength={1000} value={evidence} disabled={busy || !!prepared} onChange={(e) => setEvidence(e.target.value)} /></label>
      <Button disabled={busy || !evidence.trim()} onClick={() => void confirm()}>{prepared ? "Повторить подтверждение с теми же фактами" : "Подтвердить клиента сделки"}</Button>
      {prepared && !busy && <p>Результат предыдущего запроса не подтверждён. Повтор использует тот же просмотренный состав и основание.</p>}
    </div>}
    {confirmed && <div role="status" className="space-y-1 rounded-lg border border-line p-3 text-sm">
      <p className="font-semibold">Клиент ID {confirmed.counterparty_id} подтверждён для сделки ID {confirmed.deal_id}.</p>
      <p>{confirmed.snapshot.client.name} · УНП {confirmed.snapshot.client.unp || "не указан"} — реквизиты на момент подтверждения.</p>
      <p>Основание: {confirmed.evidence}</p><p>Подтвердил: {confirmed.actor} · {confirmed.created_at}</p>
      <a className="text-accent underline" href={`/erp/spravochniki/counterparty/${confirmed.counterparty_id}`}>Открыть карточку подтверждённого клиента</a>
      <p>Изменение принадлежности и перенос при слиянии MDM требуют отдельного протокола.</p>
    </div>}
  </section>;
}
