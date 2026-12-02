"use client";

import { DealMessages, hasCustomerDraft } from "@/components/deal-messages";
import { captureAuthGeneration } from "@/lib/auth-generation";
import {
  chatAccessChanged, chatRequest, customerRows, staffRows, staffUrl,
  type ChatRow, type StaffHistory, type StaffMessage,
} from "@/lib/chat-panel-api";
import { INSTALLATION_CHANGED, INSTALLATION_STORAGE_KEY, readInstallationMarker } from "@/lib/installation-events";
import type { InstanceOrganization } from "@/lib/instance-organization";
import { MessageSquareText } from "lucide-react";
import Link from "next/link";
import { useCallback, useEffect, useRef, useState, type FormEvent, type KeyboardEvent, type ReactNode } from "react";

const keyOf = (row: ChatRow) => `${row.kind}-${row.id}`;
const sessionScope = () => JSON.stringify([captureAuthGeneration(), readInstallationMarker()]);
const button = "rounded-lg border border-line px-2.5 py-1.5 text-sm font-medium hover:bg-sunken disabled:opacity-50";
const field = "min-w-0 w-full rounded-lg border border-line bg-canvas px-2.5 py-2 text-sm";
const staffDraftKey = (scope: string, organization: InstanceOrganization, id?: number) =>
  `crm.staff-draft.v1:${scope}:${organization.id}:${organization.revision}:${id ?? ""}`;

type ChatPage = { rows: ChatRow[]; next_cursor: string | number | null };
type Employee = { id: number; name: string };

function Highlight({ source, query }: { source: string; query: string }) {
  const words = query.toLowerCase().replaceAll("ё", "е").split(/\s+/).filter(Boolean);
  if (!words.length) return source;
  const text = source.toLowerCase().replaceAll("ё", "е");
  const marked = Array.from({ length: source.length }, () => false);
  let any = false;
  for (const word of words) {
    for (let offset = text.indexOf(word); offset >= 0; offset = text.indexOf(word, offset + word.length)) {
      marked.fill(true, offset, offset + word.length);
      any = true;
    }
  }
  if (!any) return source;
  const fragments: ReactNode[] = [];
  for (let start = 0; start < source.length;) {
    let end = start + 1;
    while (end < source.length && marked[end] === marked[start]) end++;
    fragments.push(marked[start] ? <mark key={start}>{source.slice(start, end)}</mark> : source.slice(start, end));
    start = end;
  }
  return fragments;
}

type StaffDraft = { text: string; requestKey?: string };
type StaffMatches = { total: number; position: number; previous: number | null; following: number | null };

function StaffConversation({ row, organization, query, drafts, onDraftChange, onUpdated, onAccessLost }: {
  row: ChatRow; organization: InstanceOrganization; query: string; drafts: ReadonlyMap<string, StaffDraft>;
  onDraftChange: (key: string, draft: StaffDraft) => void; onUpdated: () => void; onAccessLost: () => void;
}) {
  const [scope] = useState(sessionScope);
  const storageKey = staffDraftKey(scope, organization, row.id);
  const [draft, setDraft] = useState<StaffDraft>(() => {
    const unsaved = drafts.get(storageKey);
    if (unsaved) return unsaved;
    try {
      if (!captureAuthGeneration()) return { text: "" };
      const found: StaffDraft | null = JSON.parse(sessionStorage.getItem(storageKey) || "null");
      return found && typeof found.text === "string" && found.text.length <= 4000 ? found : { text: "" };
    } catch { return { text: "" }; }
  });
  const [history, setHistory] = useState<StaffHistory | null>(null);
  const [error, setError] = useState("");
  const [draftStored, setDraftStored] = useState(true);
  const [busy, setBusy] = useState(false);
  const [reload, setReload] = useState(0);
  const [focused, setFocused] = useState<number | null>(null);
  const [matchChoice, setMatchChoice] = useState<{ query: string; original: number; id: number } | null>(null);
  const [matches, setMatches] = useState<StaffMatches | null>(null);
  const active = useRef<AbortController | null>(null);
  const latestRead = useRef(0);
  const articles = useRef<HTMLDivElement>(null);
  const base = staffUrl(organization.id, organization.revision!, `/${row.id}`);
  const matchedTarget = query && row.matches && row.messageId ? row.messageId : null;
  const target = matchedTarget && matchChoice?.query === query && matchChoice.original === matchedTarget
    ? matchChoice.id : matchedTarget;

  useEffect(() => {
    const controller = new AbortController();
    active.current = controller;
    const read = async () => {
      const sequence = ++latestRead.current;
      const current = () => !controller.signal.aborted && sessionScope() === scope;
      try {
        const [result, found] = await Promise.all([
          chatRequest<StaffHistory>(base + (target ? `&around=${target}` : ""), { signal: controller.signal }),
          target ? chatRequest<StaffMatches>(
            staffUrl(organization.id, organization.revision!, `/${row.id}/matches`) + `&anchor=${target}&q=${encodeURIComponent(query)}`,
            { signal: controller.signal },
          ) : Promise.resolve(null),
        ]);
        if (!current() || sequence !== latestRead.current) return;
        setHistory(result);
        setFocused(target);
        setMatches(found);
        setError("");
      } catch (failure) {
        if (!current()) return;
        if (chatAccessChanged(failure)) return onAccessLost();
        if (sequence !== latestRead.current) return;
        setError(failure instanceof Error ? failure.message : "Не удалось загрузить чат.");
      }
    };
    const refresh = () => { if (!document.hidden) void read(); };
    void read();
    window.addEventListener("focus", refresh);
    return () => {
      active.current = null;
      controller.abort();
      window.removeEventListener("focus", refresh);
    };
  }, [base, target, query, reload, onAccessLost, organization.id, organization.revision, row.id, scope]);

  useEffect(() => {
    if (focused) articles.current?.querySelector<HTMLElement>(`[data-staff-message="${focused}"]`)?.scrollIntoView({ block: "center" });
  }, [focused, history]);

  function saveDraft(next: StaffDraft) {
    if (sessionScope() !== scope) return;
    setDraft(next);
    onDraftChange(storageKey, next);
    try {
      if (!captureAuthGeneration()) throw new Error();
      if (next.text) sessionStorage.setItem(storageKey, JSON.stringify(next));
      else sessionStorage.removeItem(storageKey);
      setDraftStored(true);
    } catch { setDraftStored(false); }
  }

  async function send() {
    if (!history || !draft.text.trim() || busy || !active.current || sessionScope() !== scope) return;
    const controller = active.current;
    const requestKey = draft.requestKey ?? crypto.randomUUID();
    saveDraft({ text: draft.text, requestKey });
    setBusy(true);
    setError("");
    try {
      const saved = await chatRequest<StaffMessage>(
        staffUrl(organization.id, organization.revision!, `/${row.id}/messages`),
        { method: "POST", signal: controller.signal, data: { text: draft.text.trim(), request_key: requestKey } },
      );
      if (controller.signal.aborted || sessionScope() !== scope) return;
      saveDraft({ text: "" });
      if (!history.more_after) {
        setHistory(old => old && { ...old, messages: [...old.messages.filter(m => m.id !== saved.id), saved] });
        setFocused(saved.id);
      }
      onUpdated();
    } catch (failure) {
      if (!controller.signal.aborted && sessionScope() === scope) {
        if (chatAccessChanged(failure)) return onAccessLost();
        setError(failure instanceof Error ? failure.message : "Не удалось сохранить сообщение.");
      }
    } finally {
      setBusy(false);
    }
  }

  async function loadMore(older: boolean) {
    if (!history?.messages.length || !active.current || busy) return;
    const controller = active.current;
    const sequence = ++latestRead.current;
    const edge = older ? history.messages[0].id : history.messages.at(-1)!.id;
    setBusy(true);
    try {
      const result = await chatRequest<StaffHistory>(base + `&${older ? "before" : "after"}=${edge}`, { signal: controller.signal });
      if (controller.signal.aborted || sessionScope() !== scope) return;
      if (sequence !== latestRead.current) return;
      setHistory(older
        ? { ...history, more_before: result.more_before, messages: [...result.messages, ...history.messages] }
        : { ...history, more_after: result.more_after, messages: [...history.messages, ...result.messages] });
      setFocused(edge);
    } catch (failure) {
      if (!controller.signal.aborted && sessionScope() === scope) {
        if (chatAccessChanged(failure)) return onAccessLost();
        if (sequence !== latestRead.current) return;
        setError(failure instanceof Error ? failure.message : "Не удалось загрузить историю.");
      }
    } finally { setBusy(false); }
  }

  async function markRead() {
    const latest = history?.messages.at(-1);
    if (!latest || !active.current || sessionScope() !== scope) return;
    const controller = active.current;
    try {
      await chatRequest(staffUrl(organization.id, organization.revision!, `/${row.id}/read`), {
        method: "POST", signal: controller.signal, data: { message_id: latest.id },
      });
      if (!controller.signal.aborted && sessionScope() === scope) onUpdated();
    } catch (failure) {
      if (!controller.signal.aborted && sessionScope() === scope) {
        if (chatAccessChanged(failure)) return onAccessLost();
        setError(failure instanceof Error ? failure.message : "Не удалось подтвердить чтение.");
      }
    }
  }

  return <div className="space-y-3">
    {error && <p role="alert" className="text-sm text-red-700">{error}</p>}
    {!history && !error && <p role="status">Загрузка переписки…</p>}
    <button className={button} onClick={() => setReload(n => n + 1)} disabled={busy}>Обновить</button>
    {history && <>
      {matches && matchedTarget && <div className="flex flex-wrap items-center gap-2 text-sm">
        <button className={button} disabled={!matches.previous} onClick={() => {
          if (matches.previous) setMatchChoice({ query, original: matchedTarget, id: matches.previous });
        }}>Предыдущее совпадение</button>
        <span>{matches.position} из {matches.total}</span>
        <button className={button} disabled={!matches.following} onClick={() => {
          if (matches.following) setMatchChoice({ query, original: matchedTarget, id: matches.following });
        }}>Следующее совпадение</button>
      </div>}
      {history.more_before && <button className={button} disabled={busy} onClick={() => void loadMore(true)}>Ранние сообщения</button>}
      <div ref={articles} className="space-y-2" aria-label="История обсуждения">
        {!history.messages.length && <p className="text-sm text-muted">Сообщений пока нет.</p>}
        {history.messages.map(message => <article key={message.id} data-staff-message={message.id}
          className={`rounded-lg border border-line bg-canvas p-2 ${focused === message.id ? "ring-2 ring-accent" : ""}`}>
          <p className="flex flex-wrap justify-between gap-1 text-xs text-muted">
            <span>{message.sender_id === history.viewer_id ? "Вы" : history.name}</span>
            <time dateTime={message.created_at}>{new Date(message.created_at).toLocaleString("ru-RU", { timeZone: "Europe/Minsk" })}</time>
          </p>
          <p className="whitespace-pre-wrap break-words text-sm"><Highlight source={message.text} query={query} /></p>
        </article>)}
      </div>
      {history.more_after && <button className={button} disabled={busy} onClick={() => void loadMore(false)}>Следующие сообщения</button>}
      {row.unread > 0 && <button className={button} onClick={() => void markRead()}>Отметить прочитанными</button>}
      <form className="space-y-2" onSubmit={event => { event.preventDefault(); void send(); }}>
        <label className="block text-sm">Ваш ответ → {row.name}
          <textarea data-chat-reply className={field} value={draft.text} rows={3} maxLength={4000} disabled={busy}
            onChange={event => saveDraft({ text: event.target.value })}
            onKeyDown={event => {
              if (event.key === "Enter" && (event.ctrlKey || event.metaKey) && !event.nativeEvent.isComposing) {
                event.preventDefault();
                void send();
              }
            }} />
        </label>
        <div className="flex flex-wrap justify-between gap-1 text-xs text-muted">
          <span>{draft.text && (draftStored ? "Черновик этой вкладки" : "Черновик до перезагрузки")}</span>
          <span>{draft.text.length} / 4000</span>
        </div>
        <button className={button} disabled={busy || !draft.text.trim()}>Отправить сотруднику</button>
      </form>
    </>}
  </div>;
}

export function ConnectedChatsPanel({ compact, titleId, organization }: {
  compact: boolean; titleId: string; organization: InstanceOrganization;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const settings = useRef<HTMLDialogElement>(null);
  const conversation = useRef<HTMLElement>(null);
  const scroll = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement | null>(null);
  const [scope] = useState(sessionScope);
  const leave = useRef(false);
  const pinnedOpen = useRef(false);
  const selectionScroll = useRef(0);
  const staffReadGeneration = useRef(0);
  const listRequest = useRef<AbortController | null>(null);
  const employeeRequest = useRef<AbortController | null>(null);
  const [open, setOpen] = useState(false);
  const [full, setFull] = useState(false);
  const [selected, select] = useState<ChatRow | null>(null);
  const [query, setQuery] = useState("");
  const [split, setSplit] = useState(true);
  const [splitDraft, setSplitDraft] = useState(true);
  const [preferenceError, setPreferenceError] = useState("");
  const [state, setState] = useState<{ customers: ChatPage | null; staff: ChatPage | null; errors: string[] }>(
    { customers: null, staff: null, errors: [] },
  );
  const [pending, setPending] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [invalidated, setInvalidated] = useState(false);
  const [drafts, setDrafts] = useState(() => new Map<string, StaffDraft>());
  const [employees, setEmployees] = useState<Employee[] | null>(null);
  const [newError, setNewError] = useState("");
  const [newBusy, setNewBusy] = useState(false);
  const [currentDeal, setCurrentDeal] = useState<number | null>(null);
  const [, setDraftRevision] = useState(0);
  const draftChanged = () => setDraftRevision(version => version + 1);
  const reload = () => setAttempt(n => n + 1);

  function updateStaffDraft(key: string, draft: StaffDraft) {
    setDrafts(current => {
      const updated = new Map(current);
      if (draft.text) updated.set(key, draft);
      else updated.delete(key);
      return updated;
    });
  }
  const clean = query.trim();
  const endpoint = (suffix = "") => staffUrl(organization.id, organization.revision!, suffix);

  const clearDrafts = useCallback(() => {
    const prefix = `crm.staff-draft.v1:${scope}:${organization.id}:${organization.revision}:`;
    setDrafts(new Map());
    try {
      for (const key of Object.keys(sessionStorage)) if (key.startsWith(prefix)) sessionStorage.removeItem(key);
    } catch { /* Storage can be disabled. */ }
  }, [organization.id, organization.revision, scope]);

  const closeEmployeePicker = useCallback(() => {
    employeeRequest.current?.abort();
    employeeRequest.current = null;
    setEmployees(null);
    setNewBusy(false);
  }, []);

  const closePrivateChats = useCallback(() => {
    staffReadGeneration.current++;
    setState(old => ({ ...old, staff: null, errors: ["Чат сотрудников недоступен."] }));
    setFull(false);
    select(old => old?.kind === "staff" ? null : old);
    closeEmployeePicker();
    clearDrafts();
  }, [clearDrafts, closeEmployeePicker]);

  useEffect(() => {
    const invalidate = () => {
      if (scope === sessionScope()) return;
      setInvalidated(true);
      select(null);
      setState({ customers: null, staff: null, errors: [] });
      closeEmployeePicker();
      clearDrafts();
    };
    const onStorage = (event: StorageEvent) => {
      if (!event.key || event.key === INSTALLATION_STORAGE_KEY || scope !== sessionScope()) invalidate();
    };
    const onFocus = () => {
      invalidate();
      if (!document.hidden) setAttempt(n => n + 1);
    };
    window.addEventListener("focus", onFocus);
    window.addEventListener(INSTALLATION_CHANGED, invalidate);
    window.addEventListener("storage", onStorage);
    return () => {
      employeeRequest.current?.abort();
      window.removeEventListener("focus", onFocus);
      window.removeEventListener(INSTALLATION_CHANGED, invalidate);
      window.removeEventListener("storage", onStorage);
    };
  }, [clearDrafts, closeEmployeePicker, scope]);

  useEffect(() => {
    if (!open || invalidated) return;
    const controller = new AbortController();
    const url = staffUrl(organization.id, organization.revision!, "/preferences");
    void chatRequest<{ split_groups: boolean }>(url, { signal: controller.signal }).then(value => {
      if (!controller.signal.aborted && scope === sessionScope()) setSplit(value.split_groups);
    }).catch(() => {});
    return () => controller.abort();
  }, [open, invalidated, organization.id, organization.revision, scope]);

  useEffect(() => {
    if (!open || invalidated) return;
    const controller = new AbortController();
    const requestGeneration = staffReadGeneration.current;
    listRequest.current = controller;
    const timer = window.setTimeout(() => {
      setPending(true);
      void Promise.allSettled([
        customerRows(clean, null, controller.signal),
        staffRows(staffUrl(organization.id, organization.revision!), clean, null, controller.signal),
      ]).then(([customers, staff]) => {
        if (controller.signal.aborted || scope !== sessionScope()) return;
        const rejectedAccess = staff.status === "rejected" && chatAccessChanged(staff.reason);
        if (rejectedAccess) closePrivateChats();
        setState({
          customers: customers.status === "fulfilled" ? customers.value : null,
          staff: staff.status === "fulfilled" && requestGeneration === staffReadGeneration.current ? staff.value : null,
          errors: [customers.status === "rejected" ? "Чаты клиентов недоступны." : "",
            staff.status === "rejected" ? "Чаты сотрудников недоступны." : ""].filter(Boolean),
        });
        setPending(false);
      });
    }, clean ? 160 : 0);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [open, invalidated, clean, attempt, organization.id, organization.revision, closePrivateChats, scope]);

  function closeConversation() {
    setFull(false);
    select(null);
    requestAnimationFrame(() => trigger.current?.focus({ preventScroll: true }));
  }

  function toggleFull(expanded: boolean) {
    if (expanded) selectionScroll.current = scroll.current?.scrollTop ?? 0;
    setFull(expanded);
    if (!expanded) requestAnimationFrame(() => { if (scroll.current) scroll.current.scrollTop = selectionScroll.current; });
  }

  function handleConversationKey(event: KeyboardEvent<HTMLElement>) {
    if (event.key !== "Escape") return;
    event.preventDefault();
    event.stopPropagation();
    if (full) toggleFull(false);
    else closeConversation();
  }

  function collapse() {
    leave.current = true;
    pinnedOpen.current = false;
    closeConversation();
    closeEmployeePicker();
    setOpen(false);
  }

  async function more(kind: ChatRow["kind"]) {
    const key = kind === "staff" ? "staff" : "customers";
    const cursor = state[key]?.next_cursor;
    const controller = listRequest.current;
    if (!cursor || pending || !controller || controller.signal.aborted) return;
    const generation = staffReadGeneration.current;
    const current = () => !controller.signal.aborted && scope === sessionScope();
    setPending(true);
    try {
      const result = kind === "staff" ? await staffRows(endpoint(), clean, Number(cursor), controller.signal)
        : await customerRows(clean, String(cursor), controller.signal);
      if (!current() || (kind === "staff" && generation !== staffReadGeneration.current)) return;
      setState(old => ({ ...old, [key]: {
        rows: [...(old[key]?.rows ?? []), ...result.rows], next_cursor: result.next_cursor,
      } }));
    } catch (error) {
      if (!current() || (kind === "staff" && generation !== staffReadGeneration.current)) return;
      if (kind === "staff" && chatAccessChanged(error)) closePrivateChats();
      else setState(old => ({ ...old, errors: ["Не удалось загрузить следующую страницу."] }));
    } finally {
      if (current()) setPending(false);
    }
  }

  async function openEmployeePicker() {
    employeeRequest.current?.abort();
    const controller = new AbortController();
    employeeRequest.current = controller;
    setNewError("");
    setEmployees([]);
    const id = /^\/crm\/deals\/([1-9][0-9]*)$/.exec(window.location.pathname)?.[1];
    setCurrentDeal(id ? Number(id) : null);
    try {
      const result = await chatRequest<Employee[]>(endpoint("/employees"), { signal: controller.signal });
      if (controller.signal.aborted || scope !== sessionScope()) return;
      setEmployees(result);
      if (!result.length) setNewError("Нет доступных сотрудников.");
    } catch (error) {
      if (controller.signal.aborted || scope !== sessionScope()) return;
      if (chatAccessChanged(error)) closePrivateChats();
      else setNewError(error instanceof Error ? error.message : "Не удалось загрузить сотрудников.");
    }
  }

  async function createConversation(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const employee = Number(form.get("employee"));
    const controller = employeeRequest.current;
    if (!employee || newBusy || !controller || controller.signal.aborted || scope !== sessionScope()) return;
    const linked = form.get("linked") === "on";
    const current = () => !controller.signal.aborted && scope === sessionScope();
    setNewBusy(true);
    setNewError("");
    try {
      const result = await chatRequest<{ id: number; name: string; deal_id: number | null }>(endpoint(), {
        method: "POST", signal: controller.signal, data: { employee_id: employee, deal_id: linked ? currentDeal : null },
      });
      if (!current()) return;
      select({ kind: "staff", id: result.id, name: result.name, dealId: result.deal_id, channel: "Обсуждение",
        snippet: "", unread: 0, messageId: null });
      closeEmployeePicker();
      setQuery("");
      reload();
    } catch (error) {
      if (!current()) return;
      if (chatAccessChanged(error)) closePrivateChats();
      else setNewError(error instanceof Error ? error.message : "Не удалось открыть обсуждение.");
    } finally { if (current()) setNewBusy(false); }
  }

  async function savePreference(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (scope !== sessionScope()) return;
    try {
      const result = await chatRequest<{ split_groups: boolean }>(endpoint("/preferences"), {
        method: "PUT", data: { split_groups: splitDraft },
      });
      if (scope !== sessionScope()) return;
      setSplit(result.split_groups);
      settings.current?.close();
    } catch (error) { setPreferenceError(error instanceof Error ? error.message : "Не удалось сохранить настройку."); }
  }

  const customers = state.customers?.rows ?? [];
  const recentStaff = state.staff?.rows ?? [];
  // Keep the new discussion in the same list while its first refresh is in flight.
  const staff = selected?.kind === "staff" && !clean && !recentStaff.some(row => row.id === selected.id)
    ? [selected, ...recentStaff]
    : recentStaff;
  const all = [...customers, ...staff].sort((a, b) =>
    (b.createdAt ?? "").localeCompare(a.createdAt ?? "") || (b.messageId ?? 0) - (a.messageId ?? 0) || keyOf(a).localeCompare(keyOf(b)));
  const matching = selected && all.find(row => keyOf(row) === keyOf(selected));
  const displayed = matching ?? selected;
  const showListEmpty = !all.length && (!displayed || (clean && !full));
  const loadingList = !state.customers && !state.staff && !state.errors.length;

  function hasDraft(row: ChatRow) {
    if (row.kind === "customer") return hasCustomerDraft(String(row.dealId), `${organization.id}:${organization.revision}`);
    const key = staffDraftKey(scope, organization, row.id);
    if (drafts.has(key)) return true;
    try {
      return Boolean(captureAuthGeneration() && JSON.parse(sessionStorage.getItem(key) || "null")?.text);
    } catch { return false; }
  }

  const renderConversation = (row: ChatRow) => {
    const readOnly = row.kind === "customer" && ["phone", "bitrix24", "archive"].includes(row.channel);
    return <section ref={conversation} id={titleId + "-conversation"} aria-label={`Переписка с ${row.name}`}
      className={`space-y-3 bg-surface p-3 ${full ? "fixed inset-2 z-50 overflow-y-auto rounded-xl border border-line shadow-pop md:inset-5" : "border-b border-line"}`}
      onKeyDown={handleConversationKey}>
      <header className="flex flex-wrap items-center gap-2">
        <button className={button} onClick={closeConversation}>Свернуть</button>
        <button className={button} onClick={() => toggleFull(!full)}>{full ? "Вернуть в список" : "Развернуть"}</button>
        {!readOnly && <button className={button} onClick={() => {
          const reply = conversation.current?.querySelector<HTMLTextAreaElement>("[data-chat-reply]");
          reply?.focus({ preventScroll: true });
          reply?.scrollIntoView({ block: "nearest" });
        }}>К ответу ↓</button>}
      </header>
      <h4 className="break-words font-semibold">{row.name} · {row.number ?? (row.dealId ? `Сделка №${row.dealId}` : "Личное обсуждение")}</h4>
      {row.dealId && <Link className="text-sm text-accent underline" href={`/crm/deals/${row.dealId}${row.kind === "customer" && row.messageId ? `#crm-message-${row.messageId}` : ""}`}>Открыть сделку 360</Link>}
      {row.kind === "customer" && row.dealId
        ? <DealMessages dealId={String(row.dealId)} panel={{ messageId: clean && row.matches ? row.messageId : null,
            query: clean, recipient: row.name, channel: row.channel, onDraftChange: draftChanged,
            readOnly }} />
        : <StaffConversation key={row.id} row={row} organization={organization} query={clean} drafts={drafts}
            onDraftChange={updateStaffDraft} onUpdated={reload} onAccessLost={closePrivateChats} />}
    </section>;
  };

  function group(title: string, rows: ChatRow[], kind?: ChatRow["kind"]) {
    return <section key={title} aria-label={title} className={selected && !full ? "block" : "min-h-0 flex-1 overflow-auto"}>
      <h4 className="sticky top-0 z-[1] bg-sunken px-3 py-1 text-xs font-semibold">{title}</h4>
      {rows.map(row => {
        const isSelected = !!displayed && keyOf(displayed) === keyOf(row);
        return <div key={keyOf(row)}>
          <button type="button" aria-expanded={isSelected} aria-controls={isSelected ? titleId + "-conversation" : undefined}
            className={`block w-full border-b border-line px-3 py-2 text-left hover:bg-sunken ${isSelected ? "bg-sunken" : ""}`}
            onClick={event => { trigger.current = event.currentTarget; select(row); }}
            onDoubleClick={() => { select(row); toggleFull(true); }}>
            <span className="flex items-baseline justify-between gap-2 text-sm">
              <span className="break-words font-semibold">{row.name}</span>
              {!!row.unread && <span title="Непрочитанные" className="rounded-full bg-accent px-2 text-white">{row.unread}</span>}
            </span>
            <span className="block text-xs text-muted">{row.number ?? (row.dealId ? `Сделка №${row.dealId}` : row.channel)}
              {row.matches !== undefined ? row.matches ? ` · совпадений: ${row.matches}` : " · совпадение в названии" : ""}</span>
            {!isSelected && hasDraft(row) && <span className="text-xs font-medium text-accent">Черновик</span>}
            {!isSelected && row.snippet && <span className="block line-clamp-2 break-words text-xs mt-1"><Highlight source={row.snippet} query={clean} /></span>}
          </button>
          {isSelected && displayed && renderConversation(displayed)}
        </div>;
      })}
      {kind && state[kind === "staff" ? "staff" : "customers"]?.next_cursor && (
        <button className={`m-1 ${button}`} onClick={() => void more(kind)} disabled={pending}>Показать ещё</button>
      )}
    </section>;
  }

  const content = <div className="flex min-h-0 flex-1 flex-col">
    <div className="space-y-2 border-b border-line p-2">
      <div className="flex items-center gap-1">
        <input type="search" aria-label="Найти чат или слова в переписке"
          placeholder="Найти чат или слова" className={field} maxLength={240} value={query}
          onChange={event => {
            const value = event.target.value;
            setQuery(value);
            if (value.trim() !== clean) {
              listRequest.current?.abort();
              setState({ customers: null, staff: null, errors: [] });
            }
          }} />
        <button className={button} aria-label="Настройки чатов" onClick={() => {
          setSplitDraft(split); setPreferenceError(""); settings.current?.showModal();
        }}>⚙</button>
        <button className={button} aria-label="Свернуть панель чатов" onClick={() => compact ? dialog.current?.close() : collapse()}>×</button>
      </div>
      {invalidated ? <p role="alert">Сеанс изменился. Откройте переписку после обновления страницы.</p>
        : <button className={button} onClick={() => void openEmployeePicker()} disabled={employees !== null}>Написать сотруднику</button>}
    </div>
    {employees && <form onSubmit={createConversation} className="space-y-2 border-b border-line p-2">
      <label className="block text-sm">Сотрудник<select className={field} name="employee" defaultValue="" required>
        <option value="">Выберите…</option>{employees.map(person => <option key={person.id} value={person.id}>{person.name}</option>)}
      </select></label>
      {currentDeal && <label className="flex gap-2 text-sm"><input name="linked" type="checkbox" />Привязать обсуждение к этой сделке</label>}
      {newError && <p role="alert" className="text-sm text-red-700">{newError}</p>}
      {!newError && !employees.length && <p role="status" className="text-sm">Загрузка сотрудников…</p>}
      <button className={button} disabled={!employees.length || newBusy}>Открыть</button>{" "}
      <button type="button" className={button} onClick={closeEmployeePicker} disabled={newBusy}>Отмена</button>
    </form>}
    {!invalidated && loadingList && showListEmpty && <p role="status" className="p-2 text-sm">Загрузка списка чатов…</p>}
    {!!state.errors.length && <p role="alert" className="p-2 text-sm">{state.errors.join(" ")} <button onClick={reload} className="underline">Повторить</button></p>}
    {!invalidated && !loadingList && !state.errors.length && showListEmpty &&
      <p className="px-2 py-1 text-sm text-muted">{clean ? "Совпадений нет" : "Диалогов пока нет"}</p>}
    <div ref={scroll} className={`min-h-0 flex-1 ${selected && !full ? "overflow-auto" : "flex flex-col overflow-hidden"}`}>
      {!invalidated && (split ? <>
        {!!customers.length && group("Клиенты", customers, "customer")}
        {!!staff.length && group("Сотрудники", staff, "staff")}
      </> : group("Все диалоги", all))}
      {displayed && !matching && (full || !clean) && renderConversation(displayed)}
      {!split && state.customers?.next_cursor && <button className={button} disabled={pending} onClick={() => void more("customer")}>Ещё чаты клиентов</button>}
      {!split && state.staff?.next_cursor && <button className={button} disabled={pending} onClick={() => void more("staff")}>Ещё чаты сотрудников</button>}
    </div>
    <dialog ref={settings} aria-label="Личные настройки чатов" className="m-auto w-[min(420px,calc(100vw-24px))] rounded-xl bg-surface p-4 text-ink shadow-pop backdrop:bg-black/30">
      <form className="space-y-3" onSubmit={savePreference}>
        <h4 className="font-semibold">Личные настройки чатов</h4>
        <label className="flex gap-2"><input type="checkbox" checked={splitDraft} onChange={event => setSplitDraft(event.target.checked)} />Разделять чаты клиентов и сотрудников</label>
        {preferenceError && <p role="alert">{preferenceError}</p>}
        <button className={button}>Сохранить</button>{" "}
        <button type="button" className={button} onClick={() => settings.current?.close()}>Отмена</button>
      </form>
    </dialog>
  </div>;

  if (compact) return <>
    <button type="button" className={button} aria-label="Открыть чаты" aria-haspopup="dialog" aria-expanded={open}
      onClick={() => { dialog.current?.showModal(); setOpen(true); }}><MessageSquareText size={19} /></button>
    <dialog ref={dialog} aria-label="Переписка" onCancel={event => { if (full) { event.preventDefault(); toggleFull(false); } }}
      onClose={() => { setOpen(false); closeConversation(); closeEmployeePicker(); }}
      className="m-auto w-[min(380px,calc(100vw-16px))] max-w-none rounded-xl border border-line bg-surface p-0 text-ink shadow-pop backdrop:bg-black/30">
      {open && <div className="flex h-[82dvh] flex-col">{content}</div>}
    </dialog>
  </>;

  return <aside className="relative hidden w-[68px] shrink-0 md:block" aria-label="Переписка" onPointerLeave={() => { leave.current = false; }}>
    <div className={`absolute inset-y-0 right-0 z-30 flex flex-col border-l border-line bg-surface shadow-sm ${open ? "w-[380px]" : "w-[68px]"}`}
      onPointerEnter={() => { if (!leave.current) setOpen(true); }}
      onPointerLeave={() => {
        if (!pinnedOpen.current && !selected && !full && !employees && !settings.current?.open) setOpen(false);
      }}>
      {open ? content : <button className={`m-2 ${button}`} aria-label="Раскрыть панель чатов"
        onClick={() => {
          leave.current = false;
          pinnedOpen.current = true;
          setOpen(true);
        }}><MessageSquareText className="mx-auto" size={19} /></button>}
    </div>
  </aside>;
}
