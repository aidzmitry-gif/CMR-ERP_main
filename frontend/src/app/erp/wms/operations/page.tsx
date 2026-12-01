import { AppShell } from "@/components/app-shell";
import { WmsOperationHistory } from "@/components/erp/wms-operation-history";
import { WmsWaybillIssueForInstallation } from "@/components/erp/wms-waybill-issue";
import { WmsCargoPreparationForInstallation } from "@/components/erp/wms-cargo-preparation";

export default async function WmsOperationsPage({ searchParams }: {
  searchParams: Promise<{ invoice?: string | string[]; cargo?: string | string[]; prepare?: string | string[] }>;
}) {
  const { invoice, cargo, prepare } = await searchParams;
  const documentId = typeof invoice === "string" && /^[1-9]\d*$/.test(invoice) ? Number(invoice) : 0;
  if (Number.isSafeInteger(documentId) && documentId > 0 && typeof cargo === "string"
      && /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(cargo)) {
    return <AppShell crumbs={["ERP", "Склад", "Выдача по накладной"]}>
      <main className="space-y-4 p-6"><WmsWaybillIssueForInstallation documentId={documentId} sourceKey={cargo} /></main>
    </AppShell>;
  }
  if (Number.isSafeInteger(documentId) && documentId > 0 && prepare === "1" && cargo === undefined) {
    return <AppShell crumbs={["ERP", "Склад", "Подготовка груза"]}>
      <main className="space-y-4 p-6"><WmsCargoPreparationForInstallation documentId={documentId} /></main>
    </AppShell>;
  }
  return <AppShell crumbs={["ERP", "Склад", "История операций"]}><WmsOperationHistory /></AppShell>;
}
