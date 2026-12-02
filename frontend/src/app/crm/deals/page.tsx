import { Image as ImageIcon, SlidersHorizontal } from "lucide-react";
import Link from "next/link";
import { AppShell } from "@/components/app-shell";
import { CompanySwitcher } from "@/components/kanban/company-switcher";
import { DealsWorkspace } from "@/components/kanban/deals-workspace";
import { FiltersMenu } from "@/components/kanban/filters-menu";
import { FunnelTabs } from "@/components/kanban/funnel-tabs";
import { fetchBoardResult, fetchFunnelsServer, fetchKpisResult } from "@/lib/api";
import { currentAccessToken, currentDevUsername, currentRole } from "@/lib/role-server";

/** Переключатель ЮЛ + «Фильтры» + «Стадии»/«Лого» (иконки) — правее хлебных крошек
 *  «CRM / Сделки», в одну строку (решение оператора: раньше жили в тулбаре доски). */
function DealsHeaderActions({ funnel, organizationColumns }: { funnel: string; organizationColumns: boolean }) {
  const boardQuery = new URLSearchParams({ funnel });
  if (!organizationColumns) boardQuery.set("organization_columns", "1");
  return (
    <div className="flex flex-wrap items-center gap-2">
      <CompanySwitcher />
      <FiltersMenu />
      <Link href={`/crm/deals?${boardQuery}`} className="text-sm font-medium text-accent-ink underline">
        {organizationColumns ? "Общая доска" : "Доска юрлица"}
      </Link>
      <Link href="/crm/tasks" className="text-sm font-medium text-accent-ink underline">Задачи</Link>
      <Link
        href="/crm/deals/stages"
        title="Стадии"
        className="flex h-9 w-9 items-center justify-center rounded-lg border border-line text-muted hover:bg-sunken hover:text-ink"
      >
        <SlidersHorizontal size={16} />
      </Link>
      <Link
        href="/crm/deals/branding"
        title="Лого компании (для счетов)"
        className="flex h-9 w-9 items-center justify-center rounded-lg border border-line text-muted hover:bg-sunken hover:text-ink"
      >
        <ImageIcon size={16} />
      </Link>
    </div>
  );
}

export default async function DealsPage({
  searchParams,
}: {
  searchParams: Promise<{ funnel?: string; owner_id?: string; organization_columns?: string }>;
}) {
  const { funnel, owner_id, organization_columns } = await searchParams;
  const organizationColumns = organization_columns === "1";
  const activeFunnel = funnel ?? "new_clients";
  const role = await currentRole();
  // Только визуальный gate: сам CRM-реестр и PATCH owner_id дополнительно проверяются API.
  const canAssignOwner = ["admin", "director", "commercial"].includes(role);
  const token = (await currentAccessToken()) ?? undefined;
  const username = await currentDevUsername();
  const readBoard = (code: string) => organizationColumns
    ? fetchBoardResult(role, code, token, username, true)
    : fetchBoardResult(role, code, token, username);
  // Владелец плана (dev/демо через ?owner_id=) — «План» скорборда из согласованного PlanTarget.
  // Нет параметра → undefined → доска без изменений (как раньше). ponytail: связать с логином.
  const ownerId = owner_id ? Number.parseInt(owner_id, 10) || undefined : undefined;

  // key на FunnelTabs обязателен: элемент создаётся в server-компоненте DealsPage и уезжает
  // пропом в client-компонент DealsWorkspace через RSC-границу. При клиентском рендере React
  // (dev) заново валидирует десериализованный элемент и без key ложно ругается «child in a
  // list should have a unique key» (флаг validated с сервера не сериализуется). Fires только
  // на клиенте — на SSR элемент уже помечен валидным. Одна константа на обе ветки заодно.
  const funnelTabs = <FunnelTabs key="funnel-tabs" active={activeFunnel} />;

  if (activeFunnel === "all") {
    // «Все вместе» (мокап sales-board-mockup.html, COMBINED): доска каждой воронки —
    // одна под другой. Справочник воронок — /sales/funnels (не хардкодим список).
    const [funnels, kpisRes] = await Promise.all([
      fetchFunnelsServer(role, token, username),
      organizationColumns
        ? Promise.resolve({ kpis: [], demo: false, authError: false })
        : fetchKpisResult(role, token, username),
    ]);
    const sections = await Promise.all(
      funnels.map(async (f) => ({
        code: f.code,
        title: f.title,
        ...(await readBoard(f.code)),
      })),
    );
    const authError = sections.some((s) => s.authError);
    const scope = sections[0]?.organizationScopeKey;
    const coherent = !organizationColumns
      || Boolean(scope && sections.every((section) => section.organizationScopeKey === scope));
    const visibleSections = coherent ? sections : [];
    return (
      <AppShell crumbs={["CRM", "Сделки"]} headerActions={<DealsHeaderActions funnel={activeFunnel} organizationColumns={organizationColumns} />}>
        <DealsWorkspace
          key={organizationColumns ? `organization-all-${coherent ? scope : "unavailable"}` : "all"}
          initialStages={visibleSections[0]?.stages ?? []}
          initialKpis={kpisRes.kpis}
          combinedStages={visibleSections}
          demoData={visibleSections.some((r) => r.demo) || kpisRes.demo}
          authError={authError}
          organizationColumns={organizationColumns}
          organizationColumnsUnavailable={!coherent && !authError}
          directBoardCreationScope={visibleSections.length && visibleSections.every((section) => section.directBoardCreationScope)
            ? visibleSections[0].directBoardCreationScope : undefined}
          kpiAccessDenied={kpisRes.authError}
          funnelTabs={funnelTabs}
          ownerId={ownerId}
          canAssignOwner={canAssignOwner}
        />
      </AppShell>
    );
  }

  // SSR: стадии для выбранной воронки + KPI; key прокидывает funnel в DealsWorkspace,
  // чтобы клиентский стейт колонок сбрасывался при переключении воронки.
  const [board, kpisRes] = await Promise.all([
    readBoard(activeFunnel),
    organizationColumns
      ? Promise.resolve({ kpis: [], demo: false, authError: false })
      : fetchKpisResult(role, token, username),
  ]);
  return (
    <AppShell crumbs={["CRM", "Сделки"]} headerActions={<DealsHeaderActions funnel={activeFunnel} organizationColumns={organizationColumns} />}>
      {/* CurrencyProvider поднят в app/crm/layout.tsx — общий на весь CRM */}
      <DealsWorkspace
        key={organizationColumns ? `organization-${activeFunnel}-${board.organizationScopeKey ?? "unavailable"}` : activeFunnel}
        funnel={activeFunnel}
        boardDemo={board.demo}
        initialStages={board.stages}
        initialKpis={kpisRes.kpis}
        demoData={board.demo || kpisRes.demo}
        authError={board.authError}
        organizationColumns={organizationColumns}
        organizationColumnsUnavailable={board.organizationColumnsUnavailable}
        directBoardCreationScope={board.directBoardCreationScope}
        kpiAccessDenied={kpisRes.authError}
        funnelTabs={funnelTabs}
        ownerId={ownerId}
        canAssignOwner={canAssignOwner}
      />
    </AppShell>
  );
}
