"use client";
import {
claimOwnership,clearOwnership,loadOwnership,ownershipCommand,OwnershipError,previewOwnership,saveOwnership,
claimOwnedOwnership,loadOwnedOwnership,prepareOwnedOwnership,previewOwnedOwnership,
type OwnershipCommand,type OwnershipPreview
} from "@/lib/deal-ownership-api";
import { fetchDocumentRegister,type DocumentRegisterPage } from "@/lib/document-register-api";
import { useCallback,useEffect,useLayoutEffect,useRef,useState } from "react";
import { DealClientBinding } from "./deal-client-binding";
import { assertInvoiceOwner, invoiceOwnerRead, matchingInvoiceV2Journal, preflightInvoiceIssuanceV3,
  type InvoiceOwnerLease, type InvoiceV2Journal } from "@/lib/invoice-issuance-api";
import { loadOwnedClientBinding } from "@/lib/client-document-register-api";

type Props = { org: string; dealId: string; onReady: (ready: boolean) => void; onSelectOrg?: (org: string) => void;
  ownerLease?: InvoiceOwnerLease; allowInvoice?: boolean; onScopeConfirmed?: () => void };
type BuyerReadout = { identity: DocumentRegisterPage["client_identity"]; clientNeedsReconcile: boolean };
const pendingView = (entry: InvoiceV2Journal): OwnershipCommand => ({ org: String(entry.request.context.organization_id),
  dealId: entry.request.dealId, endpoint: entry.request.endpoint, body: entry.request.body });
export function InvoiceDealPreparation(props: Props) {
  return <Preparation key={`${props.dealId}/${props.org}/${props.ownerLease?.nonce ?? "legacy"}`} {...props} />;
}
function Preparation({ org, dealId, onReady, ownerLease, allowInvoice = true, onScopeConfirmed }: Props) {
  const [loaded, setLoaded] = useState(false), [busy, setBusy] = useState(false), [owned, setOwned] = useState(false);
  const [preview, setPreview] = useState<OwnershipPreview | null>(null);
  const [readAttempted, setReadAttempted] = useState(false);
  const [pending, setPending] = useState<OwnershipCommand | null>(null);
  const [clientNeedsReconcile, setClientNeedsReconcile] = useState(false);
  const [identity, setIdentity] = useState<DocumentRegisterPage["client_identity"] | null>(null);
  const [evidence, setEvidence] = useState(""), [error, setError] = useState("");
  const live = useRef(false), running = useRef(false), ready = useRef(onReady);
  const current = useCallback(() => live.current && (!ownerLease || (ownerLease.isCurrent()
    && ownerLease.context.organization_id === Number(org)
    && ownerLease.context.expected_deal_identity.id === Number(dealId))), [dealId, org, ownerLease]);
  const savedOwnership = useCallback(() => {
    if (!ownerLease) return loadOwnership(dealId);
    const entry = loadOwnedOwnership(ownerLease);
    return entry && entry.phase !== "confirmed" ? pendingView(entry) : null;
  }, [ownerLease, dealId]);
  useLayoutEffect(() => { ready.current = onReady; }, [onReady]);
  useLayoutEffect(() => { live.current = true; return () => { live.current = false; }; }, []);
  useEffect(() => {
    let active = true;
    void Promise.resolve().then(async () => {
      if (!active) return;
      if (!current()) return;
      try {
        if (ownerLease) {
          ready.current(false);
          assertInvoiceOwner(ownerLease);
          await preflightInvoiceIssuanceV3(ownerLease);
          if (!active || !current()) return;
          assertInvoiceOwner(ownerLease);
        }
        if (!active || !current()) return;
        setPending(savedOwnership()); setLoaded(true);
      } catch (e) { if (active && current()) { setError((e as Error).message); if (ownerLease) setLoaded(true); } }
    });
    return () => { active = false; };
  }, [current, dealId, ownerLease, savedOwnership]);
  async function buyer(): Promise<BuyerReadout | null> {
    let clientPending: InvoiceV2Journal | null = null;
    if (ownerLease) {
      setIdentity(null); setOwned(false); setClientNeedsReconcile(false); setPreview(null); setPending(null);
      assertInvoiceOwner(ownerLease);
      await preflightInvoiceIssuanceV3(ownerLease);
      if (!current()) return null;
      assertInvoiceOwner(ownerLease);
    }
    const saved = savedOwnership();
    if (saved) { setPending(saved); setIdentity(null); if (ownerLease) setOwned(false); return null; }
    if (!ownerLease) setIdentity(null);
    clientPending = ownerLease ? loadOwnedClientBinding(ownerLease) : null;
    const page = ownerLease ? await invoiceOwnerRead(ownerLease, () => fetchDocumentRegister(org, dealId)) : await fetchDocumentRegister(org, dealId);
    if (!current()) return null;
    if (ownerLease) {
      await preflightInvoiceIssuanceV3(ownerLease);
      if (!current()) return null;
      assertInvoiceOwner(ownerLease);
      const latestSaved = savedOwnership();
      if (latestSaved) { setPending(latestSaved); setIdentity(null); setOwned(false); return null; }
      clientPending = loadOwnedClientBinding(ownerLease);
    }
    if (!current()) return null;
    const result = { identity: page.client_identity,
      clientNeedsReconcile: Boolean(clientPending && clientPending.phase !== "confirmed") };
    setOwned(true); setIdentity(result.identity); setClientNeedsReconcile(result.clientNeedsReconcile);
    return result;
  }
  async function continueToInvoice() {
    if (!ownerLease) { if (current()) ready.current(true); return; }
    const checked = await buyer();
    if (!current() || !checked || checked.clientNeedsReconcile || checked.identity.status !== "confirmed") return;
    try {
      assertInvoiceOwner(ownerLease);
      const ownership = loadOwnedOwnership(ownerLease);
      if (ownership && ownership.phase !== "confirmed") {
        setPending(pendingView(ownership)); setIdentity(null); setOwned(false); return;
      }
      const clientBinding = loadOwnedClientBinding(ownerLease);
      if (clientBinding && clientBinding.phase !== "confirmed") {
        setIdentity(null); setClientNeedsReconcile(true); return;
      }
      assertInvoiceOwner(ownerLease);
      if (current()) ready.current(true);
    } catch (cause) {
      if (current()) { setIdentity(null); setOwned(false); setClientNeedsReconcile(false); setPreview(null); }
      throw cause;
    }
  }
  async function inspectExisting() {
    setReadAttempted(true); setPreview(null); setOwned(false);
    await buyer();
  }
  async function run(action: () => Promise<void>) {
    if (running.current || !current()) return;
    running.current = true; setBusy(true); setError(""); ready.current(false);
    try { await action(); }
    catch (e) { if (current()) setError(e instanceof Error ? e.message : "Не удалось подготовить сделку."); }
    finally { running.current = false; if (current()) setBusy(false); }
  }
  async function inspect() {
    setReadAttempted(true);
    if (!loaded) return;
    if (ownerLease) {
      setPreview(null); setIdentity(null); setOwned(false); setClientNeedsReconcile(false);
      assertInvoiceOwner(ownerLease);
      await preflightInvoiceIssuanceV3(ownerLease);
      if (!current()) return;
      assertInvoiceOwner(ownerLease);
    }
    const saved = savedOwnership();
    if (saved) { setPending(saved); return; }
    if (!ownerLease) { setPreview(null); setIdentity(null); setOwned(false); }
    const value = ownerLease ? await previewOwnedOwnership(ownerLease) : await previewOwnership(org, dealId);
    if (!current()) return;
    setPreview(value); setOwned(value.assigned);
    if (value.assigned) await buyer();
  }
  async function confirm() {
    if (ownerLease) {
      assertInvoiceOwner(ownerLease);
      await preflightInvoiceIssuanceV3(ownerLease);
      if (!current()) return;
      assertInvoiceOwner(ownerLease);
      const stored = loadOwnedOwnership(ownerLease);
      if (!stored && (!preview || preview.assigned)) throw new OwnershipError("Сначала проверьте принадлежность сделки.");
      const entry = stored ?? prepareOwnedOwnership(ownerLease, preview!.snapshot, evidence);
      setPending(pendingView(entry));
      try { await claimOwnedOwnership(ownerLease, entry); }
      catch (cause) {
        if (current()) {
          try {
            const saved = matchingInvoiceV2Journal(ownerLease, entry.request);
            setPending(saved.phase === "rejected" ? null : pendingView(saved));
          } catch { /* Retain original evidence if storage fails. */ }
          setPreview(null);
        }
        throw cause;
      }
      if (!current()) return;
      setPending(null); setOwned(true); setPreview(null);
      onScopeConfirmed?.();
      await buyer(); return;
    }
    const stored = loadOwnership(dealId);
    if (stored && stored.org !== org) throw new OwnershipError("Вернитесь к организации исходного подтверждения.");
    const replaying = Boolean(stored);
    if (!stored && (!preview || preview.assigned)) throw new OwnershipError("Сначала проверьте принадлежность сделки.");
    const command = stored ?? ownershipCommand(org, dealId, preview!.snapshot, evidence);
    if (!stored) saveOwnership(command);
    setPending(command);
    try { await claimOwnership(command); }
    catch (e) {
      if (!replaying && e instanceof OwnershipError && e.status && e.status < 500 && !e.uncertain) {
        if (clearOwnership(dealId, command)) {
          if (live.current) { setPending(null); setPreview(null); }
        } else {
          if (live.current) setPreview(null);
          throw new OwnershipError("Исходная запись изменилась; запрос сохранён и требует сверки. Повтор заблокирован.", undefined, true);
        }
      }
      throw e;
    }
    if (!clearOwnership(dealId, command)) {
      if (live.current) setPreview(null);
      throw new OwnershipError("Подтверждение получено, но исходную запись не удалось безопасно очистить. Новое подтверждение заблокировано.", undefined, true);
    }
    if (!live.current) return;
    setPending(null); setOwned(true); setPreview(null);
    onScopeConfirmed?.();
    await buyer();
  }
  const foreign = pending && pending.org !== org;
  const pendingFacts = pending ? JSON.parse(pending.body) as { evidence: string; expected_snapshot: OwnershipPreview["snapshot"] } : null;
  return <section aria-label="Подготовка сделки к выпуску" className="my-3 space-y-3 rounded border border-line p-3">
    <h3 className="font-semibold">Подготовить сделку к выпуску</h3>
    <p>Проверьте подтверждённую организацию и покупателя сделки #{dealId}. Новую принадлежность подтверждает главный бухгалтер с доступом к сделке.</p>
    <a className="block underline" href={`/crm/deals/${dealId}`} target="_blank" rel="noreferrer">Открыть созданную сделку #{dealId}</a>
    {error && <p role="alert">{error}</p>}
    {!loaded && !error && <p role="status">Проверяем сохранённый запрос…</p>}
    {pending && <div className="space-y-2">
      <p>Результат подтверждения организации #{pending.org} требует проверки. Новые факты не отправляются.</p>
      <p>Основание: {pendingFacts?.evidence}</p>
      <p>Сделка: {pendingFacts?.expected_snapshot.number} · {pendingFacts?.expected_snapshot.counterparty}.</p>
      {pendingFacts?.expected_snapshot.documents.map(d => <p key={d.id}>{d.kind} {d.number} · #{d.id} · версия {d.version} · сумма {d.amount}</p>)}
      {foreign ? <p role="alert">Незавершённая команда относится к другому юрлицу. Проверьте настройки установки; команда сохранена без изменений.</p>
        : <button disabled={busy} onClick={() => void run(confirm)}>Повторить исходное подтверждение организации</button>}
    </div>}
    {loaded && !pending && !owned && <>
      <button disabled={busy} onClick={() => void run(inspectExisting)}>Проверить принадлежность</button>
      {readAttempted && <div>
        <p>Если требуется новая привязка, главный бухгалтер может проверить её отдельно. Ошибка чтения не означает отсутствия принадлежности.</p>
        <button disabled={busy} onClick={() => void run(inspect)}>Подтвердить новую принадлежность</button>
      </div>}
    </>}
    {preview && !preview.assigned && !pending && <div className="space-y-2">
      <p>Организация #{org} · сделка {preview.snapshot.number} · #{preview.snapshot.deal_id} · {preview.snapshot.counterparty}</p>
      <p>Документы: {preview.snapshot.documents.length}. Подтверждённую организацию нельзя изменить этим действием.</p>
      {preview.snapshot.documents.map(d => <p key={d.id}>{d.kind} {d.number} · #{d.id} · версия {d.version} · сумма {d.amount}</p>)}
      <label className="block">Основание принадлежности организации<input aria-label="Основание принадлежности организации" className="block w-full rounded border p-2" value={evidence} maxLength={1000} disabled={busy} onChange={e => setEvidence(e.target.value)} /></label>
      <button disabled={busy || !evidence.trim()} onClick={() => void run(confirm)}>Подтвердить организацию сделки</button>
    </div>}
    {owned && !pending && <div className="space-y-2">
      <p>Организация #{org} подтверждена для сделки #{dealId}.</p>
      <button disabled={busy} onClick={() => void run(async () => { await buyer(); })}>Проверить подтверждённого покупателя</button>
      {(identity?.status === "unresolved" || clientNeedsReconcile) && <DealClientBinding org={org} dealId={dealId} ownerLease={ownerLease} onBound={() => {
        if (!current()) return;
        onScopeConfirmed?.();
        void run(async () => { await buyer(); });
      }} />}
      {identity?.status === "confirmed" && !clientNeedsReconcile && <>
        <p>Покупатель: {identity.snapshot.name} · УНП {identity.snapshot.unp ?? "не указан"} · #{identity.counterparty_id}.</p>
        {allowInvoice && <button disabled={busy} onClick={() => {
          if (ownerLease) void run(continueToInvoice);
          else if (current()) ready.current(true);
        }}>Продолжить к счёту</button>}
      </>}
    </div>}
  </section>;
}
