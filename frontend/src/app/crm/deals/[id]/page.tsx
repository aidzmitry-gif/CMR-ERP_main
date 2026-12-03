import Link from "next/link";
import { DealLossControl } from "@/components/kanban/lose-deal-modal";
import { DealDocumentWorkspace } from "@/components/deal-document-workspace";
import { DealShipmentRegisterLink } from "@/components/deal-document-register";
import { InvoiceCancellation } from "@/components/erp/invoice-cancellation";
import { notFound } from "next/navigation";
import { DealBoardBackLink } from "@/components/kanban/deal-board-back-link";
import { AppShell } from "@/components/app-shell";
import { ChannelButtons } from "@/components/channels";
import { DealActions } from "@/components/deal-actions";
import { DealAiAssistant } from "@/components/deal-ai-assistant";
import { DealApprovals } from "@/components/deal-approvals";
import { DealCalls } from "@/components/deal-calls";
import { DealClient360 } from "@/components/deal-client-360";
import { DealContacts } from "@/components/deal-contacts";
import { DealLinkedDeals } from "@/components/deal-linked-deals";
import { DealEditButton } from "@/components/deal-edit-button";
import { DealConfiguredEditButton } from "@/components/deal-configured-edit-button";
import { DealFieldHistory } from "@/components/deal-field-history";
import { DocumentEmailPanel } from "@/components/kanban/document-email-panel";
import { DealHandoffBlock } from "@/components/deal-handoff";
import { DealMetrics } from "@/components/deal-metrics";
import { DealItems } from "@/components/deal-items";
import { DealTasks } from "@/components/deal-tasks";
import { DealTender } from "@/components/deal-tender";
import { DealMessages } from "@/components/deal-messages";
import { DealTimelineComments } from "@/components/deal-timeline-comments";
import { PriorityBadge } from "@/components/priority-badge";
import { SourceTag } from "@/components/source-tag";
import { Card, CardBody, CardHeader } from "@/components/ui/card";
import { LOSS_REASONS } from "@/lib/board";
import { fetchDealDetail } from "@/lib/api";
import { backendAuthHeaders } from "@/lib/auth-headers-server";
import { formatNextStep } from "@/lib/format";
import { fetchInstanceOrganizationServer } from "@/lib/instance-organization-server";
import { cancellationContext } from "@/lib/invoice-cancellation-api";
import { currentAccessToken, currentDevUsername, currentRole } from "@/lib/role-server";
import { PROGRESSION_STAGES, STAGE_BY_ID, type SalesStage } from "@/lib/sales-stages";
import type { DealDetail } from "@/lib/types";

const ANALYTICS_FILTERS = ["funnel", "as_of", "window_days", "owner_id", "detail"] as const;
const ANALYTICS_DETAIL_PATTERN = /^(?:overdue|today|missing|unknown_due_date|attention:[A-Za-z0-9._-]{1,48}|stage:[A-Za-z0-9._-]{1,48}|(?:completed|observing|excluded|speed|prior):\d{1,4})$/;

function analyticsReturnHref(value: unknown): string | null {
  if (typeof value !== "string" || value.length > 512) return null;
  const query = new URLSearchParams(value);
  const keys = Array.from(query.keys());
  if (!keys.length || keys.some(key => !ANALYTICS_FILTERS.includes(key as typeof ANALYTICS_FILTERS[number])
    || query.getAll(key).length !== 1)) return null;

  const funnel = query.get("funnel");
  const asOf = query.get("as_of");
  const windowDays = query.get("window_days");
  const ownerId = query.get("owner_id");
  const detail = query.get("detail");
  if ((funnel !== null && !/^[A-Za-z0-9_-]{1,64}$/.test(funnel))
    || (asOf !== null && !/^\d{4}-\d{2}-\d{2}$/.test(asOf))
    || (windowDays !== null && !["7", "14", "30"].includes(windowDays))
    || (ownerId !== null && (!/^[1-9]\d{0,8}$/.test(ownerId) || !Number.isSafeInteger(Number(ownerId))))
    || (detail !== null && !ANALYTICS_DETAIL_PATTERN.test(detail))) return null;
  if (asOf !== null) {
    const parsedDate = new Date(`${asOf}T00:00:00Z`);
    if (Number.isNaN(parsedDate.getTime()) || parsedDate.toISOString().slice(0, 10) !== asOf) return null;
  }

  const normalized = new URLSearchParams();
  for (const key of ANALYTICS_FILTERS) {
    const filter = query.get(key);
    if (filter !== null) normalized.set(key, filter);
  }
  return `/crm/deals/analytics?${normalized.toString()}`;
}

export default async function DealDetailPage({ params, searchParams }: { params: Promise<{ id: string }>; searchParams?: Promise<{ org?: string; invoice?: string; boardReturn?: string; workReturn?: string; analyticsReturn?: string | string[] }> }) {
  const { id } = await params;
  const query = await searchParams ?? {};
  const positive = (v: unknown): v is string => typeof v === "string" && /^[1-9]\d*$/.test(v) && Number.isSafeInteger(Number(v));
  const analyticsHref = analyticsReturnHref(query.analyticsReturn);
  const documentOrg = positive(query.org) ? query.org : undefined;
  const documentId = documentOrg && positive(query.invoice) ? Number(query.invoice) : undefined;
  const roles = await currentRole();
  const token = (await currentAccessToken()) ?? undefined;
  const username = await currentDevUsername();
  const d = await fetchDealDetail(id, roles, token, username);
  if (!d) {
    if (!positive(id) || !documentOrg || !documentId) notFound();
    const scope = { org: Number(documentOrg), deal: Number(id), document: documentId };
    const headers = await backendAuthHeaders(roles);
    const organization = await fetchInstanceOrganizationServer(headers).catch(() => null);
    if (organization?.id !== scope.org) notFound();

    const backend = process.env.BACKEND_URL ?? "http://127.0.0.1:8000";
    const context = await fetch(
      `${backend}/sales/organizations/${scope.org}/deals/${scope.deal}/invoices/${scope.document}/cancellation-context`,
      { cache: "no-store", headers },
    ).then(response => response.ok ? response.json() : null).catch(() => null);
    const invoice = cancellationContext(scope, context);
    if (!invoice) notFound();

    return (
      <AppShell crumbs={["ERP", "Бухгалтерия", "Аннулирование счёта"]}>
        <div className="flex-1 overflow-y-auto p-3 sm:p-5" id="document-register">
          <InvoiceCancellation scope={scope} identity={invoice.identity} alreadyCancelled={invoice.cancelled} />
        </div>
      </AppShell>
    );
  }
  // Активная стадия — из бэка (DealDetail.stage.idx); fallback 0 при отсутствии стадии.
  const stages = d.tenderStages ?? PROGRESSION_STAGES;
  const stageIdx = d.stage?.idx ?? (d.funnelCode === "tenders" ? -1 : 0);
  const editor = {
    dealId: id, title: d.description, amount: d.amount, nextStep: d.nextStep, dealDate: d.dealDate,
    shipDeadline: d.shipDeadline ?? "", penaltyRatePct: d.penaltyRatePct ?? null,
    penaltyCapPct: d.penaltyCapPct ?? null, penaltyTerms: d.penaltyTerms ?? "",
  };
  const transferSource = d.funnelCode && d.stage?.kind === "normal"
    ? { number: d.number, funnel: d.funnelCode, stage: d.stage.id, stageTitle: d.stage.title }
    : undefined;

  return (
    <AppShell crumbs={["CRM", "Сделки", d.number || "сделка"]}>
      <div className="flex-1 overflow-y-auto bg-canvas text-ink">
        <div className="mx-auto max-w-[1280px] px-[22px] pb-10 pt-[18px]">
        {analyticsHref
          ? <Link href={analyticsHref} className="mb-3 inline-block text-sm font-semibold text-accent underline">← К списку в аналитике</Link>
          : <DealBoardBackLink dealId={id} token={query.boardReturn} workToken={query.workReturn} />}

        {/* ── ШАПКА ── */}
        <Card className="mb-3.5 px-[18px] py-[13px]">
          <div className="flex flex-wrap items-start gap-3.5">
            <div className="min-w-0 flex-1">
              <div className="text-[12.5px] text-muted">№ {d.number}</div>
              <h1 className="mt-px text-[19px] font-extrabold leading-tight text-ink">
                {d.company || "Контрагент не указан"}
              </h1>
              <div className="mt-0.5 text-[12.5px] text-muted">
                {d.description || "Описание не задано"}
              </div>
              {/* Контрагент — из MDM-витрины (источник истины — 1С). Провенанс вынесен в
                  переиспользуемый <SourceTag> (канон mdm-1c-data-provenance-ui). УНП и источники
                  резолвятся бэком по имени (DealDetail.counterparty); нет в витрине → honest-empty. */}
              <div className="mt-1">
                {d.counterparty ? (
                  <SourceTag
                    entity="контрагент"
                    source={d.counterparty.sourceSystem ?? "mdm/1c"}
                    unp={d.counterparty.unp}
                  />
                ) : (
                  <span className="inline-flex items-center rounded-md bg-sunken px-1.5 py-0.5 text-[11px] font-semibold text-faint">
                    Данные контрагента не получены
                  </span>
                )}
              </div>
              <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                <PriorityBadge priority={d.priority} withIcon />
                {d.stage && <StageBadge stage={d.stage} />}
                {/* Причина отказа (SALES-40) — как на карточке доски/в списке/drawer */}
                {d.lostReasonCode &&
                  (d.stage?.id === "lost" || d.stage?.id === "cond_lost") && (
                    <span className="inline-flex items-center rounded-md bg-red-100 px-2 py-0.5 text-[11.5px] font-semibold text-red-700">
                      Причина: {LOSS_REASONS.find((r) => r.code === d.lostReasonCode)?.title ?? d.lostReasonCode}
                    </span>
                  )}
                {/* TODO(SALES): regular / temperature бейджи — ждут полей бэкенда */}
              </div>
              {d.lostComment && (d.stage?.id === "lost" || d.stage?.id === "cond_lost") && (
                <div className="mt-1 text-[12.5px] text-muted">Комментарий: {d.lostComment}</div>
              )}
              {/* Крайняя дата отгрузки + штраф за опоздание (дата уходит сигналом в закупки). */}
              {(d.shipDeadline ||
                d.penaltyTerms ||
                d.penaltyRatePct != null ||
                d.penaltyCapPct != null) && (
                <div className="mt-1.5 flex flex-wrap items-center gap-1.5 text-[12px]">
                  {d.shipDeadline && (
                    <span className="inline-flex items-center rounded-md bg-amber-100 px-2 py-0.5 font-semibold text-amber-800">
                      Крайняя отгрузка: {d.shipDeadline} → в закупки
                    </span>
                  )}
                  {(d.penaltyRatePct != null || d.penaltyCapPct != null || d.penaltyTerms) && (
                    <span className="inline-flex items-center rounded-md bg-sunken px-2 py-0.5 font-semibold text-muted">
                      Штраф за опоздание
                      {d.penaltyRatePct != null ? `: ${d.penaltyRatePct}%/день` : ""}
                      {d.penaltyCapPct != null ? ` · макс ${d.penaltyCapPct}%` : ""}
                      {d.penaltyTerms ? ` · ${d.penaltyTerms}` : ""}
                    </span>
                  )}
                </div>
              )}
            </div>
            <div className="flex flex-wrap gap-2">
              {d.cardRules ? (
                <DealConfiguredEditButton {...editor}
                  editToken={d.cardEditToken}
                  company={d.company}
                  rules={d.cardRules}
                  nextStepAt={d.nextStepAt}
                  nextStepTaskId={d.nextStepTask?.id}
                  nextStepTaskFingerprint={d.nextStepTask?.fingerprint ?? undefined}
                  expectedCloseDate={d.expectedCloseDate}
                  probability={d.probability}
                  priority={d.cardRules.problems.some(problem => problem.field_id === "priority") ? "" : d.priority}
                  transferSource={transferSource}
                />
              ) : <DealEditButton {...editor} editToken={d.editToken} transferSource={transferSource} />}
              <DealFieldHistory dealId={id} />
            </div>
          </div>

          <DealMetrics
            dealId={id}
            amount={d.amount}
            closeDate={d.expectedCloseDate || d.dealDate}
            stageId={d.stage?.id}
            probability={d.probability}
          />
          {stages.length > 0 && <Stages stages={stages} currentIdx={stageIdx} />}
        </Card>

        {d.funnelCode === "tenders" && <DealTender key={id} dealId={id} rules={d.cardRules}
          canEdit={d.cardRules?.can_edit} canOpenEditor={Boolean(d.cardEditToken && d.cardRules?.can_edit)} />}

        {/* ── ОСНОВНАЯ СЕТКА: 1.5fr / 1fr; порядок блоков как в render() прототипа. ── */}
        {/* TODO(Step B): вынести stub-карточки в frontend/src/components/deal/ —
            drawer-preview и hover-card на доске собираются из тех же блоков. */}
        <div className="grid grid-cols-1 items-start gap-4 lg:grid-cols-[1.5fr_1fr]">
          {/* LEFT — «мозг» сверху (AI), затем операционка по порядку прототипа */}
          <div className="min-w-0 space-y-4">
            <DealHandoffBlock dealId={id} />
            <DealAiAssistant dealId={id} />
            <NextStepStub nextStep={d.nextStep} datetime={d.datetime} contact={d.contact} />
            <ShipStub />
            <DealCalls dealId={id} roles={roles} accessToken={token} />
            <DeliveryStub />
            <DealItems dealId={id} counterparty={d.company} />
            <DealTasks dealId={id} />
            <DealDocumentWorkspace key={id} dealId={id} org={documentOrg} initialDocumentId={documentId} />
            <DocumentEmailPanel dealId={id} />
          </div>

          {/* RIGHT — клиент / постоянный / переписка / связанные / действия */}
          <div className="min-w-0 space-y-4">
            <DealClient360 counterpartyId={d.counterparty?.id} roles={roles} />
            <DealContacts dealId={id} />
            <DealMessages dealId={id} />
            <DealLossControl dealId={id} dealLabel={`№ ${d.number} · ${d.company}`} />
            <DealTimelineComments dealId={id} />
            <DealLinkedDeals key={`related-deals:${d.counterparty?.id ?? "none"}:${id}`}
              counterpartyId={d.counterparty?.id} currentId={id} />
            <DealApprovals dealId={id} />
            <DealActions dealId={id} starred={d.starred} priority={d.priority} />
            <Card className="px-[18px] py-[14px]">
              <div className="mb-2 text-[13.5px] font-bold text-ink">Связь с клиентом</div>
              <ChannelButtons dealId={id} />
            </Card>
          </div>
        </div>
        </div>
      </div>
    </AppShell>
  );
}

// ── вспомогательные подкомпоненты страницы (server, без хуков) ───────────────────

function Stages({ stages, currentIdx }: { stages: SalesStage[]; currentIdx: number }) {
  // <ol>/<li> вместо role="list" — настоящая семантика упорядоченного списка.
  // Цвет текущего узла — токен stage.prop (из tailwind config), не raw amber.
  return (
    <ol aria-label="Стадии воронки продаж" className="relative mt-3 flex list-none items-start">
      {stages.map((stage, i) => {
        const done = i < currentIdx;
        const cur = i === currentIdx;
        const nodeBg = done
          ? "bg-accent"
          : cur
            ? "bg-stage-prop ring-4 ring-stage-prop/20"
            : "bg-line-strong";
        const lineBg = done ? "bg-accent" : "bg-line";
        const txt = done || cur ? "text-ink font-semibold" : "text-faint";
        return (
          <li
            key={stage.id}
            aria-current={cur ? "step" : undefined}
            className="relative min-w-0 flex-1 text-center"
          >
            {i < stages.length - 1 && (
              <div className={`absolute left-1/2 top-2 h-0.5 w-full ${lineBg}`} aria-hidden />
            )}
            <div
              className={`relative z-10 mx-auto flex h-[17px] w-[17px] items-center justify-center rounded-full text-[9px] font-bold text-white ${nodeBg}`}
              aria-hidden
            >
              {done ? "✓" : i + 1}
            </div>
            <div
              className={`mt-1 truncate px-0.5 text-[10px] leading-tight ${txt}`}
              title={stage.title}
            >
              {stage.title}
            </div>
          </li>
        );
      })}
    </ol>
  );
}

/** Бейдж активной стадии в шапке: канон-цвет + дней в стадии + «протухает» (SALES-43). */
function StageBadge({ stage }: { stage: NonNullable<DealDetail["stage"]> }) {
  const color = stage.color ?? STAGE_BY_ID[stage.id]?.color ?? "#64748B";
  return (
    <span
      className="inline-flex items-center gap-1.5 rounded-md px-2 py-0.5 text-[11.5px] font-semibold"
      style={{ background: `${color}1A`, color }}
    >
      <span className="h-1.5 w-1.5 rounded-full" style={{ background: color }} aria-hidden />
      {stage.title}
      {stage.daysInStage != null && (
        <span className="font-normal opacity-80">· {stage.daysInStage} дн</span>
      )}
      {stage.isStale && (
        <span className="rounded bg-amber-500/20 px-1 text-[10px] font-bold text-amber-700 dark:text-amber-300">
          протухает
        </span>
      )}
    </span>
  );
}

/**
 * Тонкая обёртка над CardHeader из ui/card.tsx — даёт удобный (icon + title) API
 * для stub-карточек, при этом стиль шапки приходит из дизайн-системы (одна точка правки).
 */
function PanelHeader({ icon, title }: { icon: string; title: string }) {
  return (
    <CardHeader>
      <span aria-hidden>{icon}</span>
      <span>{title}</span>
    </CardHeader>
  );
}

function StubNote({ children }: { children: React.ReactNode }) {
  return (
    <div className="rounded-lg bg-sunken px-3 py-2 text-[12px] text-muted">
      <span className="font-semibold text-faint">нет данных · </span>
      {children}
    </div>
  );
}

function NextStepStub({
  nextStep,
  datetime,
  contact,
}: {
  nextStep: string;
  datetime: string;
  contact: string;
}) {
  // datetime — точное время следующего шага (DealDetail.datetime), НЕ dealDate (дата закрытия).
  return (
    <Card>
      <PanelHeader icon="⏭" title="Следующий шаг" />
      <CardBody className="space-y-2">
        <div className="text-[13.5px] font-semibold text-ink">{formatNextStep(nextStep)}</div>
        <div className="flex flex-wrap gap-x-4 gap-y-1 text-[12px] text-muted">
          <span>
            <span aria-hidden>🕒</span> {datetime || "когда — не задано"}
          </span>
          <span>
            <span aria-hidden>👤</span> {contact || "ответственный не назначен"}
          </span>
        </div>
      </CardBody>
    </Card>
  );
}

function ShipStub() {
  return (
    <Card>
      <PanelHeader icon="🚚" title="Сквозная машина / отгрузка" />
      <CardBody className="space-y-2">
        <StubNote>Сведения о рейсе пока недоступны.</StubNote>
        <DealShipmentRegisterLink />
      </CardBody>
    </Card>
  );
}

function DeliveryStub() {
  return (
    <Card>
      <PanelHeader icon="📦" title="Доставка" />
      <CardBody className="space-y-2">
        <StubNote>Способ, адрес и дата доставки пока не получены.</StubNote>
      </CardBody>
    </Card>
  );
}
