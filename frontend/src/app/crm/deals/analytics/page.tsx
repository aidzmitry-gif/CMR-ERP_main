import Link from "next/link";
import { ArrowLeft } from "lucide-react";
import { AppShell } from "@/components/app-shell";
import { PipelineAnalytics } from "@/components/pipeline-analytics";
import { PipelineObservations } from "@/components/pipeline-observations";
import { dealBoardHref } from "@/lib/deal-board-return";

const DETAIL_PATTERN = /^(?:overdue|today|missing|unknown_due_date|attention:[A-Za-z0-9._-]{1,48}|stage:[A-Za-z0-9._-]{1,48}|(?:completed|observing|excluded|speed|prior):\d{1,4})$/;

function normalizedQuery(searchParams: Record<string, string | string[] | undefined>): URLSearchParams {
  const query = new URLSearchParams();
  const first = (value: string | string[] | undefined) => Array.isArray(value) ? value[0] : value;
  const funnel = first(searchParams.funnel);
  if (funnel && /^[A-Za-z0-9_-]{1,64}$/.test(funnel)) query.set("funnel", funnel);

  const asOf = first(searchParams.as_of);
  if (asOf && /^\d{4}-\d{2}-\d{2}$/.test(asOf)) {
    const parsedDate = new Date(`${asOf}T00:00:00Z`);
    if (!Number.isNaN(parsedDate.getTime()) && parsedDate.toISOString().slice(0, 10) === asOf) {
      query.set("as_of", asOf);
    }
  }

  const windowDays = first(searchParams.window_days);
  if (windowDays && ["7", "14", "30"].includes(windowDays)) query.set("window_days", windowDays);

  const ownerId = first(searchParams.owner_id);
  if (ownerId && /^[1-9]\d{0,8}$/.test(ownerId) && Number.isSafeInteger(Number(ownerId))) {
    query.set("owner_id", ownerId);
  }

  const detail = first(searchParams.detail);
  if (detail && DETAIL_PATTERN.test(detail)) query.set("detail", detail);

  const view = first(searchParams.view);
  if (view === "forecast") query.set("view", view);
  return query;
}

/** Аналитика R9.4 и прежний прогноз по той же воронке. */
export default async function DealsAnalyticsPage({
  searchParams,
}: {
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const query = normalizedQuery(await searchParams);
  const funnel = query.get("funnel") || "new_clients";
  const forecast = query.get("view") === "forecast";
  const forecastQuery = new URLSearchParams({ funnel });
  return (
    <AppShell crumbs={["CRM", "Сделки", "Аналитика"]}>
      <main className="flex-1 overflow-y-auto bg-canvas text-ink">
        <div className="mx-auto max-w-[1440px] px-3 pb-10 pt-[18px] md:pl-[22px] md:pr-24">
          <Link
            href={dealBoardHref(query)}
            className="mb-3 inline-flex items-center gap-1 text-[12.5px] font-semibold text-muted hover:text-ink"
          >
            <ArrowLeft size={14} /> К доске
          </Link>
          <h1 className="mb-1 text-[19px] font-extrabold text-ink">Аналитика воронки</h1>
          {forecast ? <>
            <Link href="/crm/deals/analytics" className="mb-3 inline-block text-sm font-semibold text-accent underline">
              К наблюдению за воронкой R9.4
            </Link>
            <PipelineAnalytics initialFunnel={funnel} />
          </> : <>
            <PipelineObservations
              initial={query.toString()}
              today={new Intl.DateTimeFormat("sv-SE", {
                timeZone: "Europe/Minsk", dateStyle: "short",
              }).format(new Date())}
            />
            <Link
              href={`/crm/deals/analytics?view=forecast&${forecastQuery}`}
              className="mt-4 inline-block text-sm font-semibold text-accent underline"
            >
              Прогноз выручки и маржи →
            </Link>
          </>}
        </div>
      </main>
    </AppShell>
  );
}
