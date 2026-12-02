"use client";

import { MessageSquareText, Plus, X } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { type MouseEvent, useEffect, useId, useRef, useState } from "react";
import { ConnectedChatsPanel } from "@/components/connected-chats-panel";
import { type ChatItem, fetchChats } from "@/lib/api";
import { captureAuthGeneration } from "@/lib/auth-generation";
import { hasDealBoardReturn } from "@/lib/deal-board-return";
import { INSTALLATION_CHANGED, INSTALLATION_STORAGE_KEY, readInstallationMarker } from "@/lib/installation-events";
import { fetchInstanceOrganization, type InstanceOrganization } from "@/lib/instance-organization";
import { workReturnPath } from "@/lib/sales-work-return";

function feedScope() {
  return JSON.stringify([captureAuthGeneration(), readInstallationMarker()]);
}

function initials(name: string): string {
  return name
    .replace(/[«»"]/g, "")
    .split(/\s+/)
    .slice(0, 2)
    .map((w) => w[0])
    .join("")
    .toUpperCase();
}

type Props = { compact?: boolean; titleId: string };

export function ChatsPanel({ compact = false, titleId }: { compact?: boolean; titleId?: string }) {
  const generatedTitleId = useId();
  const labelId = titleId ?? generatedTitleId;
  const [organization, setOrganization] = useState<InstanceOrganization | Error | null>();
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    const auth = captureAuthGeneration();
    void fetchInstanceOrganization(controller.signal).then(value => {
      if (!controller.signal.aborted && captureAuthGeneration() === auth) setOrganization(value.revision ? value : null);
    }).catch((error: unknown) => {
      if (!controller.signal.aborted && captureAuthGeneration() === auth) {
        setOrganization(error instanceof Error ? error : new Error("Не удалось загрузить панель чатов."));
      }
    });
    return () => controller.abort();
  }, [attempt]);
  if (organization === undefined) {
    const loading = <span role="status" aria-label="Загрузка панели чатов" className="flex h-9 w-9 items-center justify-center text-muted">
      <MessageSquareText size={19} />
    </span>;
    return compact ? loading : <aside className="hidden w-[68px] shrink-0 md:block">{loading}</aside>;
  }
  if (organization instanceof Error) {
    return <div className={`max-w-52 space-y-1 p-2 text-sm ${compact ? "md:hidden" : "hidden md:block"}`}>
      <p role="alert">{organization.message}</p>
      <button type="button" className="rounded-lg border border-line px-2 py-1" onClick={() => {
        setOrganization(undefined);
        setAttempt(current => current + 1);
      }}>Повторить загрузку чатов</button>
    </div>;
  }
  if (organization) return <ConnectedChatsPanel compact={compact} titleId={labelId} organization={organization} />;
  return <LegacyChatsPanel compact={compact} titleId={labelId} />;
}

export function LegacyChatsPanel({ compact = false, titleId }: Props) {
  const router = useRouter();
  const dialog = useRef<HTMLDialogElement>(null);
  const [open, setOpen] = useState(false);
  const [followingConversation, setFollowingConversation] = useState(false);
  const [chats, setChats] = useState<ChatItem[] | null>(null);
  const [loadError, setLoadError] = useState(false);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    if (compact && !open) return;
    let active = true;
    let version = 0;
    let pending = false;
    let recheck = false;
    let scope = feedScope();

    function refresh(clear = false) {
      const nextScope = feedScope();
      if (clear || nextScope !== scope) {
        setChats(null);
        setLoadError(false);
      } else if (pending) {
        recheck = true;
        return;
      }
      scope = nextScope;
      pending = true;
      recheck = false;
      const request = ++version;
      void fetchChats().then(complete, () => complete(null));

      function complete(items: ChatItem[] | null) {
        if (!active || version !== request) return;
        pending = false;
        if (feedScope() !== nextScope) {
          refresh(true);
          return;
        }
        if (!recheck || items === null) {
          setChats(items);
          setLoadError(items === null);
        }
        if (recheck) refresh();
      }
    }

    const onReturn = () => { if (!document.hidden) refresh(); };
    const onInstallationChange = () => refresh(true);
    const onStorage = (event: StorageEvent) => {
      if (event.key === INSTALLATION_STORAGE_KEY || event.key === null) onInstallationChange();
    };
    refresh();
    window.addEventListener("focus", onReturn);
    document.addEventListener("visibilitychange", onReturn);
    window.addEventListener(INSTALLATION_CHANGED, onInstallationChange);
    window.addEventListener("storage", onStorage);
    return () => {
      active = false;
      window.removeEventListener("focus", onReturn);
      document.removeEventListener("visibilitychange", onReturn);
      window.removeEventListener(INSTALLATION_CHANGED, onInstallationChange);
      window.removeEventListener("storage", onStorage);
    };
  }, [compact, open, attempt]);

  function retry() {
    setChats(null);
    setLoadError(false);
    setAttempt((value) => value + 1);
  }

  function closeOnNavigation(event: MouseEvent<HTMLAnchorElement>) {
    if (compact && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey && event.button === 0) dialog.current?.close();
  }

  function openConversation(event: MouseEvent<HTMLAnchorElement>) {
    closeOnNavigation(event);
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) return;
    const destination = new URL(event.currentTarget.href);
    const { hash, pathname } = destination;
    if (!compact && event.detail > 0) setFollowingConversation(true);
    if (pathname !== window.location.pathname) {
      const current = new URL(window.location.href);
      const currentDeal = /^\/crm\/deals\/([1-9][0-9]*)$/.exec(current.pathname)?.[1];
      if (!currentDeal) return;
      const sourceDeal = current.searchParams.get("returnDeal") ?? currentDeal;
      const workToken = current.searchParams.get("workReturn");
      const boardToken = current.searchParams.get("boardReturn");
      if (workToken && workReturnPath(sourceDeal, workToken)) {
        destination.searchParams.set("workReturn", workToken);
      } else if (boardToken && hasDealBoardReturn(sourceDeal, boardToken)) {
        destination.searchParams.set("boardReturn", boardToken);
      } else {
        return;
      }
      destination.searchParams.set("returnDeal", sourceDeal);
      event.preventDefault();
      router.push(destination.pathname + destination.search + hash);
      return;
    }
    event.preventDefault();
    if (!hash) return;
    if (hash !== window.location.hash) {
      window.location.hash = hash;
      return;
    }
    window.dispatchEvent(new HashChangeEvent("hashchange"));
  }

  const panel = (
      <div data-following={followingConversation ? "" : undefined} onPointerLeave={() => setFollowingConversation(false)}
        className={compact ? "flex max-h-[80dvh] flex-col bg-surface" : "chat-rail absolute inset-y-0 right-0 z-30 flex flex-col overflow-hidden border-l border-line bg-surface shadow-sm transition-[width] duration-300 ease-out"}>
        <div className="flex items-center justify-between gap-2 border-b border-line px-4 py-3.5">
          <h3 id={titleId} className={`truncate font-semibold text-ink ${compact ? "" : "chat-rail-detail transition-opacity duration-200"}`}>
            Лента
          </h3>
          {compact && <button type="button" aria-label="Закрыть чаты" onClick={() => dialog.current?.close()} className="ml-auto flex h-9 w-9 shrink-0 items-center justify-center rounded-lg hover:bg-sunken"><X size={18} /></button>}
          <Link
            onClick={closeOnNavigation}
            href="/crm/deals"
            title="К сделкам"
            className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg text-muted hover:bg-sunken"
          >
            <Plus size={16} />
          </Link>
        </div>

        <div className="flex-1 overflow-y-auto overflow-x-hidden thin-scroll">
          {chats === null && !loadError && (
            <p role="status" className={`px-4 py-6 text-sm text-muted ${compact ? "" : "chat-rail-detail"}`}>
              Загрузка диалогов…
            </p>
          )}
          {loadError && (
            <div role="alert" className={`space-y-2 px-4 py-6 text-sm ${compact ? "" : "chat-rail-detail"}`}>
              <p className="text-muted">Не удалось загрузить диалоги.</p>
              <button type="button" aria-label="Повторить загрузку диалогов" onClick={retry}
                className="rounded-lg border border-line px-3 py-1.5 text-accent-ink hover:bg-sunken">
                Повторить
              </button>
            </div>
          )}
          {chats?.length === 0 && (
            <p className={`px-4 py-6 text-sm text-muted ${compact ? "" : "chat-rail-detail"}`}>
              Диалогов пока нет
            </p>
          )}
          {chats?.map((c) => {
            const unread = c.unread ?? 0;
            const messageFragment = c.message_id ? `#crm-message-${c.message_id}` : "";
            return (
              <Link
                onClick={openConversation}
                key={c.deal_id}
                href={`/crm/deals/${c.deal_id}${messageFragment}`}
                className="flex items-center gap-3 px-4 py-2.5 hover:bg-sunken"
              >
                <span className="relative flex h-9 w-9 shrink-0 items-center justify-center rounded-full bg-gradient-to-br from-blue-500 to-indigo-500 text-xs font-semibold text-white">
                  {initials(c.company)}
                  {unread > 0 && (
                    <span
                      title={`Непрочитанных: ${unread}`}
                      className="absolute -right-1 -top-1 flex h-[18px] min-w-[18px] items-center justify-center rounded-full bg-red-500 px-1 text-[10px] font-semibold leading-none text-white ring-2 ring-white"
                    >
                      {unread > 99 ? "99+" : unread}
                    </span>
                  )}
                </span>
                <div className={`min-w-0 flex-1 ${compact ? "" : "chat-rail-detail transition-opacity duration-200"}`}>
                  <div className="flex items-center justify-between">
                    <span className="truncate text-sm font-medium text-ink">{c.company}</span>
                    <span className="ml-2 shrink-0 text-xs text-muted">{c.number}</span>
                  </div>
                  <p className="mt-0.5 truncate text-xs text-muted">
                    {c.direction === "in" ? "↓ " : "↑ "}
                    {c.last_text}
                  </p>
                </div>
              </Link>
            );
          })}
        </div>

        {/* Скрытый футер не перехватывает мышь; доступен при раскрытии и с клавиатуры. */}
        <div className={`border-t border-line px-4 py-3 text-right ${compact ? "" : "chat-rail-detail chat-rail-actions transition-opacity duration-200"}`}>
          <Link onClick={closeOnNavigation} href="/crm/deals" className="text-sm font-medium text-accent-ink">
            Все сделки →
          </Link>
        </div>
      </div>
  );
  if (!compact) return <aside className="relative hidden w-[68px] shrink-0 md:block">{panel}</aside>;
  return <>
    <button type="button" title="Чаты и сделки" aria-label="Открыть чаты" aria-haspopup="dialog" aria-expanded={open}
      className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg text-muted hover:bg-sunken"
      onClick={() => { setChats(null); setLoadError(false); dialog.current?.showModal(); setOpen(true); }}><MessageSquareText size={19} /></button>
    <dialog ref={dialog} aria-labelledby={titleId} onClose={() => setOpen(false)}
      className="m-auto max-h-[85dvh] w-[min(360px,calc(100vw-24px))] max-w-none rounded-xl border border-line bg-surface p-0 text-ink shadow-pop backdrop:bg-black/30">
      {panel}
    </dialog>
  </>;
}
