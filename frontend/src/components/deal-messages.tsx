"use client";

import { Mail, MessageCircle, Phone, Save, Sparkles } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { FaTelegramPlane, FaViber, FaWhatsapp } from "react-icons/fa";
import { aiDraftReply, type DealMsg, fetchMessages, sendMessage } from "@/lib/api";
import { captureAuthGeneration, isCanonicalAuthGeneration } from "@/lib/auth-generation";
import { INSTALLATION_CHANGED, INSTALLATION_STORAGE_KEY, readInstallationMarker } from "@/lib/installation-events";

type IconCmp = React.ComponentType<{ size?: number }>;

const CHANNEL_META: Record<string, { label: string; color: string; Icon: IconCmp }> = {
  whatsapp: { label: "WhatsApp", color: "#25D366", Icon: FaWhatsapp },
  telegram: { label: "Telegram", color: "#229ED9", Icon: FaTelegramPlane },
  email: { label: "Email", color: "#3B82F6", Icon: Mail },
  phone: { label: "Звонок", color: "#22C55E", Icon: Phone },
  viber: { label: "Viber", color: "#7360F2", Icon: FaViber },
};

const CHANNELS = ["whatsapp", "telegram", "email", "phone", "viber"];
const DRAFT_STORAGE = "crm.deal-history-drafts.v1";
type MessageDraft = { text: string; channel: string; requestKey: string | null };

function storedDrafts(auth: string): Record<string, MessageDraft> {
  try {
    const saved = JSON.parse(sessionStorage.getItem(DRAFT_STORAGE) ?? "null");
    if (saved?.auth !== auth) {
      sessionStorage.removeItem(DRAFT_STORAGE);
      return {};
    }
    if (saved.drafts && typeof saved.drafts === "object" && !Array.isArray(saved.drafts)) return saved.drafts;
  } catch { /* The form still works when tab storage is unavailable. */ }
  return {};
}

function draftId(dealId: string, book: string): string {
  return book === "0:0" ? dealId : JSON.stringify([book, dealId]);
}

export function hasCustomerDraft(dealId: string, book: string) {
  const auth = captureAuthGeneration();
  return Boolean(auth && storedDrafts(auth)[draftId(dealId, book)]?.text);
}

function storeDraft(auth: string | null, book: string, dealId: string, draft: MessageDraft): boolean {
  if (!auth || captureAuthGeneration() !== auth || !/^[1-9][0-9]*$/.test(dealId)) return false;
  try {
    const drafts = storedDrafts(auth);
    const id = draftId(dealId, book);
    if (draft.text) drafts[id] = draft;
    else delete drafts[id];
    if (Object.keys(drafts).length) sessionStorage.setItem(DRAFT_STORAGE, JSON.stringify({ auth, drafts }));
    else sessionStorage.removeItem(DRAFT_STORAGE);
    return true;
  } catch { return false; }
}

function fmtTime(iso: string): string {
  const m = iso.match(/T(\d{2}:\d{2})/);
  return m ? m[1] : "";
}

type DealMessagesProps = {
  dealId: string;
  panel?: { messageId: number | null; readOnly: boolean; recipient: string; query?: string; channel?: string; onDraftChange?: () => void };
};

export function DealMessages(props: DealMessagesProps) {
  return <DealMessagesBody key={props.dealId} {...props} />;
}

function DealMessagesBody({ dealId, panel }: DealMessagesProps) {
  const [items, setItems] = useState<DealMsg[]>([]);
  const [text, setText] = useState("");
  const [channel, setChannel] = useState(() => panel?.channel && CHANNELS.includes(panel.channel) ? panel.channel : "whatsapp");
  const [busy, setBusy] = useState(false);
  const [aiBusy, setAiBusy] = useState(false);
  const [aiNote, setAiNote] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const saving = useRef(false);
  const requestKey = useRef<string | null>(null);
  const mounted = useRef(false);
  const openingSession = useRef<string | null>(null);
  const openingInstallation = useRef<string | null>(null);
  const openingBook = useRef<string | null>(null);
  const invalidated = useRef(false);
  const sessionIsCurrent = useCallback(() => !invalidated.current && captureAuthGeneration() === openingSession.current
    && readInstallationMarker() === openingInstallation.current, []);
  const generation = useRef(0);
  const history = useRef<HTMLDivElement>(null);
  const focusedMessage = useRef<string | null>(null);
  const retriedLink = useRef<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [historyVerified, setHistoryVerified] = useState(false);
  const [matchChoice, setMatchChoice] = useState<{ query: string; original: number; id: number } | null>(null);
  const normalize = (value: string) => value.toLowerCase().replaceAll("ё", "е");
  const terms = normalize(panel?.query ?? "").split(/\s+/).filter(Boolean);
  const matches = panel?.messageId && terms.length
    ? items.filter(item => terms.every(term => normalize(item.text).includes(term))) : [];
  const selectedMatch = panel?.messageId && matchChoice && matchChoice.query === panel.query && matchChoice.original === panel.messageId
    ? matchChoice.id : panel?.messageId;
  const position = matches.findIndex(item => item.id === selectedMatch);

  const invalidate = useCallback(() => {
    invalidated.current = true;
    generation.current += 1;
    setHistoryVerified(false);
    setLoading(false);
    setLoadError(null);
    setItems([]);
    setText("");
    requestKey.current = null;
    setError("Сеанс изменился. Откройте сделку заново.");
  }, []);

  const loadMessages = useCallback(() => {
    const version = ++generation.current;
    const isCurrent = () => mounted.current && version === generation.current && sessionIsCurrent();
    let book: string | null = null;
    return fetchMessages(dealId, (confirmedBook) => { book = confirmedBook; }).then((rows) => {
      if (!isCurrent()) return;
      if (!book || (openingBook.current && openingBook.current !== book)) {
        invalidate();
        return;
      }
      if (openingBook.current === null) {
        openingBook.current = book;
        const auth = openingSession.current;
        const draft = auth ? storedDrafts(auth)[draftId(dealId, book)] : undefined;
        if (draft && typeof draft.text === "string" && CHANNELS.includes(draft.channel)) {
          setText(draft.text);
          setChannel(draft.channel);
          requestKey.current = isCanonicalAuthGeneration(draft.requestKey) ? draft.requestKey : null;
        }
      }
      setHistoryVerified(true);
      setLoadError(null);
      setItems(rows);
    }).catch((error: unknown) => {
      if (!isCurrent()) return;
      if (error instanceof Error && ["401", "403", "404"].includes(error.message)) {
        invalidate();
        return;
      }
      setLoadError("Не удалось загрузить историю. Повторите попытку.");
    }).finally(() => {
      if (isCurrent()) setLoading(false);
    });
  }, [dealId, invalidate, sessionIsCurrent]);

  useEffect(() => {
    function focusLinkedMessage() {
      const fragment = panel ? selectedMatch ? `#panel-message-${selectedMatch}` : "" : window.location.hash;
      const pattern = panel ? /^#panel-message-[1-9][0-9]{0,9}$/ : /^#crm-message-[1-9][0-9]{0,9}$/;
      if (!pattern.test(fragment)) return;
      if (loading || loadError || !sessionIsCurrent() || focusedMessage.current === fragment) return;
      const target = history.current?.querySelector<HTMLElement>(fragment);
      if (!target) {
        if (retriedLink.current !== fragment) {
          retriedLink.current = fragment;
          void loadMessages();
        }
        return;
      }
      focusedMessage.current = fragment;
      target.focus({ preventScroll: true });
      target.scrollIntoView?.({ block: "center" });
    }

    function onLink() {
      focusedMessage.current = null;
      retriedLink.current = null;
      focusLinkedMessage();
    }
    focusLinkedMessage();
    if (!panel) window.addEventListener("hashchange", onLink);
    return () => window.removeEventListener("hashchange", onLink);
  }, [items, loading, loadError, loadMessages, sessionIsCurrent, panel, selectedMatch]);

  const checkSession = useCallback(() => {
    if (sessionIsCurrent()) return true;
    invalidate();
    return false;
  }, [invalidate, sessionIsCurrent]);

  function updateDraft(nextText: string, nextChannel: string) {
    if (!checkSession()) return;
    if (nextChannel !== channel || nextText.trim() !== text.trim()) requestKey.current = null;
    setText(nextText);
    setChannel(nextChannel);
    if (openingBook.current) {
      storeDraft(openingSession.current, openingBook.current, dealId,
        { text: nextText, channel: nextChannel, requestKey: requestKey.current });
    }
    if (Boolean(nextText) !== Boolean(text)) panel?.onDraftChange?.();
  }

  async function refresh() {
    if (!checkSession()) return;
    setLoading(true);
    setLoadError(null);
    await loadMessages();
  }

  useEffect(() => {
    mounted.current = true;
    const auth = captureAuthGeneration();
    openingSession.current = auth;
    openingInstallation.current = readInstallationMarker();
    openingBook.current = null;
    invalidated.current = false;
    void loadMessages();
    const checkVisibleSession = () => {
      if (!document.hidden && checkSession()) void loadMessages();
    };
    const checkStorage = (event: StorageEvent) => {
      if (event.key === INSTALLATION_STORAGE_KEY || event.key === null) invalidate();
    };
    window.addEventListener("storage", checkStorage);
    window.addEventListener(INSTALLATION_CHANGED, invalidate);
    window.addEventListener("focus", checkVisibleSession);
    window.addEventListener("pageshow", checkVisibleSession);
    document.addEventListener("visibilitychange", checkVisibleSession);
    return () => {
      mounted.current = false;
      generation.current += 1;
      window.removeEventListener("storage", checkStorage);
      window.removeEventListener(INSTALLATION_CHANGED, invalidate);
      window.removeEventListener("focus", checkVisibleSession);
      window.removeEventListener("pageshow", checkVisibleSession);
      document.removeEventListener("visibilitychange", checkVisibleSession);
    };
  }, [checkSession, invalidate, loadMessages]);

  async function onSend() {
    const book = openingBook.current;
    if (!book || !text.trim() || saving.current || aiBusy || !checkSession()) return;
    const auth = openingSession.current;
    const key = requestKey.current ??= crypto.randomUUID();
    if (auth && !storeDraft(auth, book, dealId, { text, channel, requestKey: key })) {
      setError("Не удалось сохранить черновик в этой вкладке. Повторите попытку.");
      return;
    }
    saving.current = true;
    setBusy(true);
    setError(null);
    try {
      const saved = await sendMessage(dealId, channel, text.trim(), key, book);
      if (saved && auth && sessionIsCurrent() && storedDrafts(auth)[draftId(dealId, book)]?.requestKey === key) {
        storeDraft(auth, book, dealId, { text: "", channel, requestKey: null });
      }
      if (!mounted.current || !checkSession()) return;
      if (!saved) {
        setError("Не удалось сохранить запись. Повторите попытку.");
        return;
      }
      setText("");
      requestKey.current = null;
      panel?.onDraftChange?.();
      await refresh();
    } catch {
      if (mounted.current && checkSession()) setError("Не удалось сохранить запись. Повторите попытку.");
    } finally {
      saving.current = false;
      if (mounted.current) setBusy(false);
    }
  }

  async function onAiDraft() {
    if (!openingBook.current || !checkSession()) return;
    setAiBusy(true);
    setAiNote(null);
    const draft = await aiDraftReply(dealId);
    if (!mounted.current) return;
    setAiBusy(false);
    if (!checkSession()) return;
    if (draft) updateDraft(draft, channel);
    else setAiNote("AI-слой выключен (feature-flag)");
  }

  const composeDisabled = loading || !historyVerified || busy || aiBusy || !!panel?.readOnly;
  return (
    <div className="mt-4 rounded-xl border border-line p-4">
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-2 font-semibold text-ink">
          <MessageCircle size={18} className="text-accent-ink" /> Сообщения
          <span className="text-sm font-medium text-muted">({loading || loadError || !historyVerified ? "—" : items.length})</span>
        </div>
        {!panel?.readOnly && <select
          value={channel}
          disabled={composeDisabled}
          onChange={(e) => updateDraft(text, e.target.value)}
          className="rounded-lg border border-line bg-surface px-2 py-1 text-xs text-muted outline-none focus:border-accent"
        >
          {CHANNELS.map((c) => (
            <option key={c} value={c}>
              {CHANNEL_META[c].label}
            </option>
          ))}
        </select>}
      </div>

      <p className="mt-3 text-xs text-muted">{panel?.readOnly
        ? "Архив или звонок доступен для чтения."
        : "Запись в историю общения. Клиенту сообщение не отправляется. Для отправки документов используйте «Email документов»."}</p>
      {error && <p role="alert" className="mt-2 text-sm text-red-600">{error}</p>}
      {loading && <p role="status" className="mt-2 text-sm text-muted">Загрузка истории…</p>}
      {loadError && <div role="alert" className="mt-2 text-sm text-red-600">{loadError} <button type="button" className="underline" onClick={() => void refresh()}>Повторить загрузку истории</button></div>}
      {panel?.query && panel.messageId && position >= 0 && <div className="mt-2 flex flex-wrap items-center gap-2 text-sm">
        <button type="button" className="rounded border border-line p-1 disabled:opacity-50" disabled={position === 0}
          onClick={() => setMatchChoice({ query: panel.query!, original: panel.messageId!, id: matches[position - 1].id })}>Предыдущее совпадение</button>
        <span>{position + 1} из {matches.length}</span>
        <button type="button" className="rounded border border-line p-1 disabled:opacity-50" disabled={position === matches.length - 1}
          onClick={() => setMatchChoice({ query: panel.query!, original: panel.messageId!, id: matches[position + 1].id })}>Следующее совпадение</button>
      </div>}
      <div ref={history} className="mt-3 space-y-3">
        {!loading && !loadError && historyVerified && items.length === 0 && <p className="text-sm text-muted">Переписки пока нет</p>}
        {!loading && !loadError && historyVerified && items.map((m) => {
          const meta = CHANNEL_META[m.channel] ?? CHANNEL_META.whatsapp;
          const Icon = meta.Icon;
          const out = m.direction === "out";
          return (
            <div key={m.id} id={`${panel ? "panel" : "crm"}-message-${m.id}`} tabIndex={-1}
              className={`rounded-xl p-3 ${out ? "bg-blue-50" : "bg-sunken"} ${panel && selectedMatch === m.id ? "ring-2 ring-accent" : ""}`}>
              <div className="flex items-center gap-2 text-sm">
                <span
                  className="flex h-5 w-5 items-center justify-center rounded-full"
                  style={{ backgroundColor: meta.color + "22", color: meta.color }}
                >
                  <Icon size={12} />
                </span>
                <span className="font-medium text-ink">
                  {m.author || (out ? "Менеджер" : "Клиент")}
                </span>
                <span className="text-muted">• {meta.label}</span>
                <span className="ml-auto text-xs text-muted">{fmtTime(m.created_at)}</span>
              </div>
              <p className="mt-1.5 whitespace-pre-wrap break-words text-sm text-muted">{m.text}</p>
            </div>
          );
        })}
      </div>

      {!panel && <div className="mt-3 flex items-center justify-between">
        <button
          onClick={onAiDraft}
          disabled={composeDisabled}
          className="inline-flex items-center gap-1.5 text-xs font-medium text-accent-ink hover:text-accent-ink disabled:opacity-60"
        >
          <Sparkles size={14} /> {aiBusy ? "Генерация…" : "AI-черновик ответа"}
        </button>
        {aiNote && <span className="text-xs text-amber-600">{aiNote}</span>}
      </div>}

      {!panel?.readOnly && <div className="mt-2 flex items-center gap-2">
        {panel ? <textarea data-chat-reply aria-label={`Запись для ${panel.recipient}`} value={text} rows={3} maxLength={4000}
          disabled={composeDisabled} onChange={e => updateDraft(e.target.value, channel)}
          onKeyDown={e => {
            if (e.key === "Enter" && (e.ctrlKey || e.metaKey) && !e.nativeEvent.isComposing) {
              e.preventDefault();
              void onSend();
            }
          }} className="min-w-0 flex-1 rounded-lg border border-line bg-surface px-3 py-2 text-sm" /> : <input
          value={text}
          disabled={composeDisabled}
          onChange={(e) => updateDraft(e.target.value, channel)}
          onKeyDown={(e) => {
            if (e.key === "Enter") void onSend();
          }}
          placeholder="Написать сообщение..."
          className="flex-1 rounded-lg border border-line bg-surface px-3 py-2 text-sm text-ink outline-none placeholder:text-faint focus:border-accent"
        />}
        <button
          onClick={onSend}
          disabled={composeDisabled || !text.trim()}
          aria-label="Сохранить запись в историю"
          className="flex h-9 w-9 items-center justify-center rounded-lg bg-accent text-white disabled:opacity-60"
        >
          <Save size={16} />
        </button>
      </div>}
    </div>
  );
}
