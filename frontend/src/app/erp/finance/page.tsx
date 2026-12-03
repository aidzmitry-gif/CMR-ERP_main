import { AppShell } from "@/components/app-shell";
import { FinanceView } from "@/components/erp/finance-view";

export default async function FinancePage({
  searchParams,
}: {
  searchParams?: Promise<Record<string, string | string[] | undefined>>;
}) {
  const params = searchParams ? await searchParams : {};
  const initialTab = typeof params.tab === "string" ? params.tab : undefined;
  const query = new URLSearchParams();
  for (const key of ["side", "as_of", "basis", "month", "quarter"]) {
    const value = params[key];
    if (typeof value === "string") query.set(key, value);
  }
  return (
    <AppShell crumbs={["ERP", "Финансы"]}>
      <FinanceView key={`${initialTab}:${query}`} initialTab={initialTab} treasuryQuery={query.toString()} />
    </AppShell>
  );
}
