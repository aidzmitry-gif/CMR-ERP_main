import { AppShell } from "@/components/app-shell";
import { SalesWork } from "@/components/sales/sales-work";
import { workQueryFromParams } from "@/lib/sales-work-return";

export default async function WorkPage({
  searchParams,
}: { searchParams: Promise<Record<string, string | string[] | undefined>> }) {
  const params = new URLSearchParams();
  const values = await searchParams;
  for (const key of ["view", "page", "search", "selected", "mobile", "historyPage"]) {
    const value = values[key];
    if (typeof value === "string") params.set(key, value);
  }
  return <AppShell crumbs={["CRM", "Моя работа"]}>
    <SalesWork initial={workQueryFromParams(params)} />
  </AppShell>;
}
