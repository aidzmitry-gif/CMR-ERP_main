import { AppShell } from "@/components/app-shell";
import { AccountingStockIssues } from "@/components/erp/accounting-stock-issues";
export default async function StockIssuesPage({ searchParams }: {
  searchParams: Promise<{ invoice?: string | string[]; deal?: string | string[]; cargo?: string | string[] }>;
}) {
  const { invoice, deal, cargo } = await searchParams;
  const documentId = typeof invoice === "string" && /^[1-9]\d*$/.test(invoice) ? Number(invoice) : 0;
  const dealId = typeof deal === "string" && /^[1-9]\d*$/.test(deal) ? Number(deal) : 0;
  const initial = Number.isSafeInteger(documentId) && documentId > 0 && Number.isSafeInteger(dealId) && dealId > 0
    && typeof cargo === "string" && /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(cargo)
    ? { documentId, dealId, sourceKey: cargo } : undefined;
  return <AppShell crumbs={["ERP", "Бухгалтерия", "Списание по накладной"]}><AccountingStockIssues initial={initial} /></AppShell>;
}
