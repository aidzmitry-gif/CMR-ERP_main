"use client";

import { useInstanceOrganization,withInstanceOrganization } from "@/components/instance-organization-gate";
import { documentStatusLabels } from "@/lib/document-status-labels";

import type { Scope } from "@/lib/invoice-physical-shipment-api";
import { useEffect,useMemo,useState } from "react";
import { AccountingWaybill } from "./accounting-waybill";
import { InvoicePhysicalShipment } from "./invoice-physical-shipment";

type Invoice = { document_id: number; deal_id: number; number: string; status: string };
 function AccountingStockIssuesWorkspace({ initial }: {
  initial?: { documentId: number; dealId: number; sourceKey: string };
}) {

  const org = String(useInstanceOrganization().id);
  const linkedScope = useMemo(() => initial ? {
    organization_id: Number(org), deal_id: initial.dealId, document_id: initial.documentId,
  } : null, [initial, org]);
  const [rows, setRows] = useState<Invoice[] | null>(null);
  const [cursor, setCursor] = useState(0);
  const [next, setNext] = useState<number | null>(null);
  const [scope, setScope] = useState<Scope | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!org) return;
    const abort = new AbortController();
    void fetch(`/api/accounting/organizations/${org}/stock-issue-invoices?after_id=${cursor}`, { cache: "no-store", signal: abort.signal })
      .then(async response => { if (!response.ok) throw new Error("Нет доступа к документам или сервис недоступен."); return response.json(); })
      .then(data => {
        if (String(data.organization_id) !== org || !Array.isArray(data.items)
          || data.items.some((r: Invoice) => !Number.isSafeInteger(r.document_id) || r.document_id <= cursor || !Number.isSafeInteger(r.deal_id) || r.deal_id <= 0 || typeof r.number !== "string" || typeof r.status !== "string")
          || !(data.next_after_id === null || Number.isSafeInteger(data.next_after_id) && data.next_after_id > cursor)) throw new Error("Документы не соответствуют выбранной организации.");
        if (!abort.signal.aborted) { setRows(data.items); setNext(data.next_after_id); }
      }).catch(e => { if (!abort.signal.aborted) setError(String(e.message)); });
    return () => abort.abort();
  }, [org, cursor]);
  return <main className="space-y-4 p-6">
    <h1 className="text-xl font-semibold">Списание по накладной</h1>
    {linkedScope && !scope ? <p>Открыт груз по ссылке со склада.</p>
      : <p>Выберите исходный счёт. Для склада с WMS откройте «Оформление накладной». Для склада без WMS проверьте фактическое количество и подтвердите списание по оформленной накладной.</p>}
    <span className="text-sm text-muted">Юрлицо задано в настройках.</span>
    {error && <p role="alert">{error}</p>}
    {org && rows === null && !error && <p role="status">Загрузка счетов…</p>}
    {rows?.length === 0 && !error && <p>Счета с зарегистрированным складским резервом не найдены.</p>}
    {!error && rows && <ul className="space-y-2">{rows.map(row => <li key={row.document_id}><button className="text-accent underline" onClick={() => setScope({ organization_id: Number(org), deal_id: row.deal_id, document_id: row.document_id })}>Счёт {row.number || `№ ${row.document_id}`}</button> · {documentStatusLabels[row.status] ?? "Статус требует проверки"}</li>)}</ul>}
    {next !== null && !error && <button onClick={() => { setCursor(next); setRows(null); setNext(null); setError(""); }}>Следующие счета</button>}
    {initial && linkedScope && !scope && <AccountingWaybill scope={linkedScope} sourceKey={initial.sourceKey} />}
    {scope && <>
      <AccountingWaybill key={`${scope.organization_id}:${scope.deal_id}:${scope.document_id}`} scope={scope} />
      <InvoicePhysicalShipment scope={scope} remainderReadOnly />
    </>}
  </main>;
}

export const AccountingStockIssues = withInstanceOrganization(AccountingStockIssuesWorkspace);
