import Link from "next/link";
import { AppShell } from "@/components/app-shell";
import { AccountingView } from "@/components/erp/accounting-view";

export default async function AccountingPage({ searchParams }: { searchParams?: Promise<{ org?: string | string[]; entry?: string | string[]; quarter?: string | string[] }> }) {
  const params = searchParams ? await searchParams : {};
  const suggestedOrg = typeof params.org === "string" ? params.org : undefined;
  const suggestedEntry = typeof params.entry === "string" ? params.entry : undefined;
  const suggestedQuarter = typeof params.quarter === "string" && /^\d{4}-Q[1-4]$/.test(params.quarter)
    ? params.quarter : undefined;
  return <AppShell crumbs={["ERP", "Бухгалтерия"]}>
    <div className="flex min-w-0 flex-1 flex-col md:flex-row">
      {!suggestedQuarter && <div className="flex flex-wrap gap-x-4 gap-y-2 px-4 pt-4 md:contents">
        <Link className="text-accent underline md:m-4" href="/erp/accounting/stock-issues">Списание по накладной</Link>
        <Link className="text-accent underline md:m-4" href="/erp/accounting/opening-stock">Ввод начальных остатков товаров</Link>
      </div>}
      <AccountingView suggestedOrg={suggestedOrg} suggestedEntry={suggestedEntry} suggestedQuarter={suggestedQuarter} />
    </div>
  </AppShell>;
}
