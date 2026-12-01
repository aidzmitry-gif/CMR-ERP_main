import { AppShell } from "@/components/app-shell";
import { OfficePaperWaybill } from "@/components/erp/office-paper-waybill";

const keyPattern = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;

function positiveId(value: unknown) {
  if (typeof value !== "string" || !/^[1-9]\d*$/.test(value)) return null;
  const id = Number(value);
  return Number.isSafeInteger(id) ? id : null;
}

export default async function OfficeWaybillPage({ searchParams }: {
  searchParams: Promise<{ org?: string | string[]; invoice?: string | string[]; deal?: string | string[]; cargo?: string | string[] }>;
}) {
  const { org, invoice, deal, cargo } = await searchParams;
  const organizationId = positiveId(org);
  const documentId = positiveId(invoice);
  const dealId = positiveId(deal);
  return <AppShell crumbs={["ERP", "Офис-менеджер", "Накладная"]}>
    {organizationId && documentId && dealId && typeof cargo === "string" && keyPattern.test(cargo)
      ? <OfficePaperWaybill scope={{ organization_id: organizationId, document_id: documentId, deal_id: dealId }} sourceKey={cargo} />
      : <p className="p-4">Откройте ссылку на оформление из подтверждённого складом груза.</p>}
  </AppShell>;
}
