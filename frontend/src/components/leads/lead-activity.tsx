"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { Card, CardBody, CardHeader } from "@/components/ui/card";
import { serverStepInstant } from "@/lib/board";
import {
  type ActivityResult, type LeadActivityTask,
  readActivityMessages, readActivityTasks, readLeadActivityTasks, validActivityId,
} from "@/lib/lead-activity";

type Props = { leadId: number; dealId?: number; nextStepAt: string | null; nextStepNote: string };

function dateLabel(value: string | null) {
  if (!value) return "Срок не указан";
  const instant = serverStepInstant(value);
  return instant === null ? "Некорректная дата"
    : `${new Date(instant).toLocaleString("ru-RU", { timeZone: "Europe/Minsk" })} (Минск)`;
}

function useFeed<T>(id: number | undefined, read: (id: number, signal?: AbortSignal) => Promise<ActivityResult<T>>) {
  const [result, setResult] = useState<ActivityResult<T> | null>(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (!id) return;
    const controller = new AbortController();
    let active = true;
    void read(id, controller.signal).then((value) => { if (active) setResult(value); });
    return () => { active = false; controller.abort(); };
  }, [id, read, attempt]);
  return { result, retry: () => { setResult(null); setAttempt((value) => value + 1); } };
}

function FeedState({ result, retry, empty }: {
  result: ActivityResult<unknown> | null; retry: () => void; empty: string;
}) {
  if (!result) return <p role="status" className="text-sm text-muted">Загрузка…</p>;
  if (result.status === "error") return <div role="alert" className="text-sm text-muted">
    {result.reason === "access" ? "Недостаточно прав для просмотра данных сделки."
      : result.reason === "missing" ? "Связанная сделка недоступна."
        : "Не удалось загрузить данные."}{" "}
    <button type="button" onClick={retry} className="font-semibold text-accent-ink">Повторить</button>
  </div>;
  return result.rows.length === 0 ? <p className="text-sm text-muted">{empty}</p> : null;
}

function TaskFeedProblem({ result, retry, owner }: {
  result: ActivityResult<unknown> | null; retry: () => void; owner: "lead" | "deal";
}) {
  if (result?.status !== "error") return null;
  const source = owner === "lead" ? "заявки" : "сделки";
  const message = result.reason === "access" ? `Недостаточно прав для просмотра задач ${source}.`
    : result.reason === "missing" ? owner === "lead" ? "Заявка недоступна." : "Связанная сделка недоступна."
      : `Не удалось загрузить задачи ${source}.`;
  return <div role="alert" className="text-sm text-muted">{message}{" "}
    <button type="button" onClick={retry} aria-label={`Повторить загрузку задач ${source}`}
      className="font-semibold text-accent-ink">Повторить</button>
  </div>;
}

function taskStatusLabel(status: LeadActivityTask["status"]) {
  switch (status) {
    case "in_progress": return "В работе";
    case "awaiting_control": return "На контроле";
    case "postponed": return "Отложена";
    case "done": return "Выполнена";
    case "canceled": return "Отменена";
    default: return "Открыта";
  }
}

function taskOrder(a: LeadActivityTask, b: LeadActivityTask) {
  const closed = (task: LeadActivityTask) => Number(task.status === "done" || task.status === "canceled");
  const deadline = (task: LeadActivityTask) => serverStepInstant(task.due_at ?? "") ?? Number.MAX_SAFE_INTEGER;
  return closed(a) - closed(b) || deadline(a) - deadline(b) || a.id - b.id;
}

function LeadActivityTasks({ leadId, dealId }: { leadId: number; dealId?: number }) {
  const leadTasks = useFeed(leadId, readLeadActivityTasks);
  const linkedDealId = validActivityId(dealId) ? dealId : undefined;
  const dealTasks = useFeed(linkedDealId, readActivityTasks);
  const linkedDealTasks = linkedDealId ? dealTasks.result : null;
  const rows = new Map<number, LeadActivityTask>();
  if (leadTasks.result?.status === "ok") {
    leadTasks.result.rows.forEach((task) => rows.set(task.id, task));
  }
  if (linkedDealTasks?.status === "ok") {
    linkedDealTasks.rows.forEach((task) => {
      if (!rows.has(task.id)) rows.set(task.id, task);
    });
  }
  const visibleTasks = [...rows.values()].sort(taskOrder);
  const loading = !leadTasks.result || (linkedDealId && !linkedDealTasks);
  const allFeedsLoaded = leadTasks.result?.status === "ok"
    && (!linkedDealId || linkedDealTasks?.status === "ok");

  return <Card>
    <CardHeader>{linkedDealId ? "Задачи заявки и связанной сделки" : "Задачи заявки"}</CardHeader>
    <CardBody className="space-y-3">
      {loading && <p role="status" className="text-sm text-muted">Загрузка задач…</p>}
      <TaskFeedProblem {...leadTasks} owner="lead" />
      {linkedDealId && <TaskFeedProblem {...dealTasks} owner="deal" />}
      {allFeedsLoaded && visibleTasks.length === 0 && (
        <p className="text-sm text-muted">Задач пока нет.</p>
      )}
      {visibleTasks.length > 0 && <ul className="space-y-2">
        {visibleTasks.map((task) => <li key={task.id} className="rounded-lg bg-sunken p-3 text-sm">
          <div className="font-semibold text-ink">{task.title}</div>
          <div className="text-muted">{taskStatusLabel(task.status)} · {dateLabel(task.due_at)}
            {task.overdue ? " · просрочена" : ""}</div>
        </li>)}
      </ul>}
      {linkedDealId && <Link href={`/crm/deals/${linkedDealId}`} className="text-sm font-semibold text-accent-ink">
        Открыть сделку CRM-{linkedDealId} для работы с задачами
      </Link>}
    </CardBody>
  </Card>;
}

function LinkedActivity({ dealId }: { dealId: number }) {
  const messages = useFeed(dealId, readActivityMessages);
  return <>
    <Card>
      <CardHeader>История общения связанной сделки</CardHeader>
      <CardBody className="space-y-3">
        <p className="text-xs text-muted">Сохранённые записи истории. Наличие записи не подтверждает доставку сообщения клиенту.</p>
        <FeedState {...messages} empty="В связанной сделке записей общения пока нет." />
        {messages.result?.status === "ok" && <ul className="space-y-2">
          {messages.result.rows.map((message) => <li key={message.id} className="rounded-lg bg-sunken p-3 text-sm">
            <div className="text-xs text-muted">{message.channel} · {message.author} · {dateLabel(message.created_at)}</div>
            <p className="mt-1 whitespace-pre-wrap break-words text-ink">{message.text}</p>
          </li>)}
        </ul>}
      </CardBody>
    </Card>
  </>;
}

export function LeadActivity({ leadId, dealId, nextStepAt, nextStepNote }: Props) {
  const linkedDealId = validActivityId(dealId) ? dealId : undefined;
  return <>
    <Card>
      <CardHeader>Следующий шаг по лиду</CardHeader>
      <CardBody className="space-y-2 text-sm text-muted">
        {nextStepAt || nextStepNote ? <>
          <p className="whitespace-pre-wrap break-words text-ink">{nextStepNote || "Заметка не указана"}</p>
          <p>{dateLabel(nextStepAt)}</p>
        </> : <p>Следующий шаг по лиду не задан.</p>}
      </CardBody>
    </Card>
    <LeadActivityTasks key={`${leadId}:${linkedDealId ?? ""}`} leadId={leadId} dealId={linkedDealId} />
    {linkedDealId && <LinkedActivity key={linkedDealId} dealId={linkedDealId} />}
  </>;
}
