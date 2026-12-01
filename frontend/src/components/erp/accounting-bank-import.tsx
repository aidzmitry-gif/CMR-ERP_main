"use client";

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Input, Select } from "@/components/ui/input";
import { AccountingBankMapping } from "./accounting-bank-mapping";
import { AccountingBankStatementSource } from "./accounting-bank-statement-source";
import { AccountingBankStatementCsv } from "./accounting-bank-statement-csv";
import { AccountingBynReceipts, type BynReceiptRow } from "./accounting-byn-receipts";

type Account = { id: number; code: string; title: string; cash: boolean; category: string; valid_from?: string; required_dimensions: string[] };
type Snapshot = {
  transaction_id: number;
  ext_id: string;
  occurred_on: string | null;
  amount: string | null;
  currency: string;
  payer_unp: string | null;
  payer_name: string | null;
  purpose: string | null;
  account_code: string | null;
  match_status: string;
  direction?: "receipt" | "payment";
  source_provider?: string;
  source_external_id?: string;
};
type Candidate = {
  source_snapshot: Snapshot;
  source_digest: string | null;
  binding_status: "unbound" | "own" | "other";
  imported: boolean;
  entry_id: number | null;
  byn_allocation?: BynReceiptRow["byn_allocation"];
};
type Preview = {
  organization_id: number;
  basis_digest: string;
  digest: string;
  source_snapshot: Snapshot;
  lines: { account: string; title: string; side: string; amount: string; dimensions?: Record<string, string> }[];
  confirmation_available: boolean;
  normative_verified: boolean;
  rule_key?: string;
  resolved_command?: Record<string, unknown>;
};
type Rule = { key: string; title: string; direction: string; settlement_account: string; cash_activity: string; required_dimensions: string[] };
type Prepared = { org: string; automatic: boolean; ruleKey: string; command: Record<string, unknown>; preview: Preview };

function message(body: unknown, fallback: string) {
  return typeof body === "object" && body !== null && typeof (body as { detail?: unknown }).detail === "string"
    ? String((body as { detail: string }).detail)
    : fallback;
}

export function AccountingBankImport({ org, accounts, policyId, date, onDate, onPosted, onEntry }: {
  org: string;
  accounts: Account[];
  policyId?: number;
  date: string;
  onDate: (date: string) => void;
  onPosted: () => void;
  onEntry?: (id: number) => void;
}) {
  const alive = useRef(true);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  const [candidates, setCandidates] = useState<Candidate[]>([]);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [bankAccount, setBankAccount] = useState("");
  const [settlementAccount, setSettlementAccount] = useState("");
  const [bankDimensions, setBankDimensions] = useState<Record<string, string>>({});
  const [settlementDimensions, setSettlementDimensions] = useState<Record<string, string>>({});
  const [cashActivity, setCashActivity] = useState("operating");
  const [explanation, setExplanation] = useState("");
  const [requestKey, setRequestKey] = useState("");
  const [preview, setPreview] = useState<Preview | null>(null);
  const [prepared, setPrepared] = useState<Prepared | null>(null);
  const [manual, setManual] = useState(false);
  const [ruleKey, setRuleKey] = useState("");
  const [ruleOptions, setRuleOptions] = useState<{ scope: string; rules: Rule[]; policyId: number | null; error: string } | null>(null);
  const rulesScope = `${org}:${date}:${policyId}`;
  const rules = ruleOptions?.scope === rulesScope ? ruleOptions.rules : [];
  const ruleError = ruleOptions?.scope === rulesScope ? ruleOptions.error : "";
  const rulesPolicy = ruleOptions?.scope === rulesScope ? ruleOptions.policyId : null;
  const scope = useRef({ org, date, policyId });
  useLayoutEffect(() => { scope.current = { org, date, policyId }; }, [org, date, policyId]);
  const postedCallback = useRef(onPosted);
  useLayoutEffect(() => { postedCallback.current = onPosted; }, [onPosted]);
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const mappingRequest = useRef(0);
  const [mappingLoading, setMappingLoading] = useState(false);
  const [mappingLocked, setMappingLocked] = useState(false);
  const [mappingError, setMappingError] = useState("");

  const selected = prepared ? { source_snapshot: prepared.preview.source_snapshot, source_digest: String(prepared.command.source_digest),
    binding_status: "own" as const, imported: false, entry_id: null }
    : candidates.find((candidate) => candidate.source_snapshot.transaction_id === selectedId) ?? null;
  const isBynReceipt = ({ source_snapshot: row, binding_status, source_digest }: Candidate) =>
    binding_status === "own" && Boolean(source_digest) && row.direction === "receipt" && row.currency === "BYN"
    && Boolean(row.source_provider) && Boolean(row.occurred_on) && Number(row.amount) > 0;
  const bynReceipts = candidates.filter(isBynReceipt);
  const otherCandidates = candidates.filter(candidate => !isBynReceipt(candidate));
  const rule = rules.find(r => r.key === ruleKey && r.direction === selected?.source_snapshot.direction);
  const effectiveSettlement = manual ? settlementAccount : rule?.settlement_account ?? "";
  const effectiveActivity = manual ? cashActivity : rule?.cash_activity ?? "";
  const cashAccounts = useMemo(() => accounts.filter((account) => account.cash), [accounts]);
  const settlementAccounts = useMemo(
    () => accounts.filter((account) => !account.cash && ["asset", "liability"].includes(account.category)),
    [accounts],
  );

  const load = useCallback(async () => {
    if (!org || scope.current.org !== org) return;
    setLoading(true);
    setError("");
    try {
      const response = await fetch(`/api/accounting/organizations/${org}/bank-import/candidates`, { cache: "no-store" });
      const body = await response.json();
      if (!alive.current || scope.current.org !== org) return;
      if (!response.ok) throw new Error(message(body, "Не удалось загрузить очередь банковских строк."));
      setCandidates(body as Candidate[]);
    } catch (e) {
      if (alive.current && scope.current.org === org) setError(e instanceof Error ? e.message : "Не удалось загрузить очередь банковских строк.");
    } finally {
      if (alive.current && scope.current.org === org) setLoading(false);
    }
  }, [org]);

  // The effect owns the remote queue refresh; the async callback updates the
  // view only after the response, so the state change is intentionally tied to
  // the external source rather than to render.
  // eslint-disable-next-line react-hooks/set-state-in-effect
  useEffect(() => { void load(); }, [load]);

  // A changed organisation invalidates the selected source and any in-flight
  // mapping lookup; a late response must not configure the new organisation.
  useEffect(() => {
    mappingRequest.current += 1;
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setSelectedId(null); setMappingLocked(false); setMappingError("");
  }, [org]);

  useEffect(() => {
    if (manual || !org || prepared) return;
    const controller = new AbortController();
    void (async () => {
      try {
        const response = await fetch(`/api/accounting/organizations/${org}/bank-import/auto-rules?on=${date}`, { cache: "no-store", signal: controller.signal });
        const body = await response.json();
        if (!response.ok) throw new Error(message(body, "Настройте правила банковских проводок в учётной политике."));
        if (String(body.organization_id) !== org || body.policy_id !== policyId || !Array.isArray(body.rules)) throw new Error("Правила не соответствуют выбранному юрлицу и политике.");
        if (!controller.signal.aborted) setRuleOptions({ scope: rulesScope, rules: body.rules, policyId: body.policy_id, error: "" });
      } catch (cause) { if (!controller.signal.aborted) setRuleOptions({ scope: rulesScope, rules: [], policyId: null,
        error: cause instanceof Error ? cause.message : "Не удалось загрузить правила." }); }
    })();
    return () => controller.abort();
  }, [org, date, policyId, rulesScope, manual, prepared]);

  async function resolveMapping(candidate: Candidate) {
    const source = candidate.source_snapshot;
    const request = ++mappingRequest.current;
    setMappingLoading(true); setMappingLocked(false); setMappingError(""); setBankAccount(""); setBankDimensions({});
    if (!source.source_provider || !source.account_code || !source.currency || !source.occurred_on) {
      setMappingLoading(false);
      setMappingError("Для этой строки не указаны источник выписки, внешний счёт или дата для привязки.");
      return;
    }
    const query = new URLSearchParams({ provider: source.source_provider, external_account: source.account_code,
      currency: source.currency, at: source.occurred_on });
    try {
      const response = await fetch(`/api/accounting/organizations/${org}/bank-account-mappings?${query}`, { cache: "no-store" });
      const body = await response.json();
      if (request !== mappingRequest.current) return;
      if (!response.ok) throw new Error(message(body, "Не удалось определить привязку банковского счёта."));
      const mappings = body as { ledger_account_id: number; dimensions: Record<string, string> }[];
      if (mappings.length !== 1) throw new Error("Для строки нужна ровно одна действующая привязка банковского счёта.");
      const accountsResponse = await fetch(`/api/accounting/organizations/${org}/accounts?on=${encodeURIComponent(source.occurred_on)}`, { cache: "no-store" });
      const accountsBody = await accountsResponse.json();
      if (request !== mappingRequest.current) return;
      if (!accountsResponse.ok) throw new Error(message(accountsBody, "Не удалось получить план счетов на дату банковской строки."));
      const account = (accountsBody as Account[]).find((item) => item.id === mappings[0].ledger_account_id);
      if (!account) throw new Error("Счёт из привязки отсутствует в плане счетов на дату банковской строки.");
      setBankAccount(account.code); setBankDimensions(mappings[0].dimensions); setMappingLocked(true);
    } catch (cause) {
      if (request === mappingRequest.current) setMappingError(cause instanceof Error ? cause.message : "Не удалось определить привязку банковского счёта.");
    } finally {
      if (request === mappingRequest.current) setMappingLoading(false);
    }
  }

  function select(candidate: Candidate) {
    setSelectedId(candidate.source_snapshot.transaction_id);
    setBankDimensions({}); setSettlementDimensions({});
    setBankAccount("");
    setSettlementAccount(settlementAccounts[0]?.code ?? ""); setRuleKey("");
    setExplanation(candidate.source_snapshot.purpose || `Банковская строка ${candidate.source_snapshot.ext_id}`);
    setRequestKey(globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${candidate.source_snapshot.transaction_id}`);
    setPreview(null);
    setPrepared(null);
    setNotice(""); setMappingError(""); setMappingLocked(false);
    void resolveMapping(candidate);
  }

  async function bind(candidate: Candidate) {
    setBusy(true); setError(""); setNotice("");
    try {
      const response = await fetch(`/api/accounting/organizations/${org}/source-bindings`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          source_type: "finance_bank_transaction",
          source_id: candidate.source_snapshot.transaction_id,
          ownership: "own",
          evidence: `Банковская строка ${candidate.source_snapshot.ext_id} сопоставлена с выбранным юрлицом бухгалтером.`,
        }),
      });
      const body = await response.json();
      if (!alive.current) return;
      if (!response.ok) throw new Error(message(body, "Не удалось закрепить банковскую строку за юрлицом."));
      setNotice(`Строка ${candidate.source_snapshot.ext_id} привязана к выбранному юрлицу.`);
      await load();
    } catch (e) { setError(e instanceof Error ? e.message : "Не удалось закрепить банковскую строку за юрлицом."); }
    finally { setBusy(false); }
  }

  async function execute(confirm: boolean) {
    if (!selected) return;
    if (!confirm && !policyId) { setError("Сначала утвердите учётную политику на дату отражения."); return; }
    if (confirm && !prepared) return;
    const start = { ...scope.current };
    const automatic = confirm ? prepared!.automatic : !manual;
    const targetOrg = confirm ? prepared!.org : org;
    const base = {
      request_key: requestKey,
      source_transaction_id: selected.source_snapshot.transaction_id,
      source_digest: selected.source_digest,
      policy_id: policyId,
      settlement_dimensions: settlementDimensions,
      posting_date: date,
      explanation,
    };
    const previewCommand = automatic ? { ...base, rule_key: ruleKey } : { ...base,
      bank_account: bankAccount, settlement_account: settlementAccount, bank_dimensions: bankDimensions, cash_activity: cashActivity };
    const frozen = prepared && { ...prepared.command, basis_digest: prepared.preview.basis_digest, digest: prepared.preview.digest };
    const body = confirm ? automatic ? { rule_key: prepared!.ruleKey, command: frozen } : frozen : previewCommand;
    setBusy(true); setError(""); setNotice("");
    try {
      const response = await fetch(`/api/accounting/organizations/${targetOrg}/bank-import/${automatic ? "auto-" : ""}${confirm ? "confirm" : "preview"}`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      });
      const result = await response.json();
      if (!alive.current) return;
      if (!response.ok) throw new Error(message(result, "Проверьте источник, политику и счета."));
      if (confirm) {
        if (!Number.isSafeInteger(result.entry_id) || result.entry_id <= 0 || String(result.organization_id) !== targetOrg
          || result.source_transaction_id !== prepared!.command.source_transaction_id) throw new Error("Ответ не подтверждает проведение исходной строки. Повторите то же подтверждение.");
        setSelectedId(null); setPreview(null); setPrepared(null);
        setNotice(`Строка ${selected.source_snapshot.ext_id} проведена в бухгалтерскую книгу.`);
        await load();
        if (alive.current) postedCallback.current();
      } else {
        if (scope.current.org !== start.org || scope.current.date !== start.date || scope.current.policyId !== start.policyId) return;
        const command = automatic ? result.resolved_command : previewCommand;
        if (String(result.organization_id) !== org || result.source_snapshot?.transaction_id !== base.source_transaction_id
          || !/^[0-9a-f]{64}$/.test(result.basis_digest) || !/^[0-9a-f]{64}$/.test(result.digest)
          || !command || command.request_key !== base.request_key || command.source_transaction_id !== base.source_transaction_id
          || command.source_digest !== base.source_digest || command.policy_id !== base.policy_id || command.posting_date !== base.posting_date
          || JSON.stringify(command.settlement_dimensions) !== JSON.stringify(base.settlement_dimensions) || command.explanation !== base.explanation
          || (automatic && (result.rule_key !== ruleKey || command.settlement_account !== rule?.settlement_account || command.cash_activity !== rule?.cash_activity))) throw new Error("Расчёт не соответствует выбранной строке. Повторите расчёт.");
        setPrepared({ org, automatic, ruleKey, command, preview: result as Preview });
        setPreview(result as Preview);
      }
    } catch (e) { setError(e instanceof Error ? e.message : "Операция импорта не выполнена."); }
    finally { setBusy(false); }
  }

  return <section aria-label="Импорт банковских строк" className="space-y-4 rounded-xl border border-line bg-surface p-4">
    <div>
      <h2 className="font-semibold">Импорт выписки в бухгалтерскую книгу</h2>
      <p className="mt-1 text-sm text-muted">Закрепите строку за юрлицом, проверьте направление, счета и суммы, затем подтвердите проводки.</p>
    </div>
    {error && <p role="alert" className="text-red-700">{error}</p>}
    {notice && <p role="status" className="text-money">{notice}</p>}
    <AccountingBankStatementSource key={`source-${org}`} org={org} disabled={busy || !!prepared} onImported={load} />
    <AccountingBankStatementCsv key={`csv-${org}`} org={org} disabled={busy || !!prepared} onImported={load} />
    <AccountingBynReceipts key={`receipt-${org}`} org={org} rows={bynReceipts} disabled={busy || !!prepared}
      onOther={id => {
        const row = bynReceipts.find(candidate => candidate.source_snapshot.transaction_id === id);
        if (row) select(row);
      }}
      onPosted={() => { void load(); postedCallback.current(); }} onEntry={onEntry} />
    {!prepared && <AccountingBankMapping key={org} org={org} accounts={accounts} onChanged={() => { mappingRequest.current += 1; setSelectedId(null); setPreview(null); setPrepared(null); setMappingLocked(false); setMappingError(""); void load(); }} />}
    <div className="flex items-end gap-3">
      <label className="text-sm">Дата отражения<Input aria-label="Дата отражения импорта" type="date" value={String(prepared?.command.posting_date ?? date)} disabled={busy || !!prepared} onChange={(event) => { setPreview(null); setPrepared(null); onDate(event.target.value); }} /></label>
      <Button variant="secondary" disabled={busy || loading || !org} onClick={() => void load()}>Обновить очередь</Button>
    </div>
    <label><input type="checkbox" checked={manual} disabled={busy || !!prepared} onChange={event => { setManual(event.target.checked); setRuleKey(""); setSettlementDimensions({}); }} /> Выбрать счета вручную</label>
    {prepared && <p role="status">Расчёт зафиксирован в этом окне для юрлица № {prepared.org}. При обрыве связи повторите подтверждение.</p>}
    {!manual && !prepared && ruleError && <p role="alert">{ruleError}</p>}
    {loading && <p role="status">Загрузка очереди…</p>}
    {!loading && !candidates.length && <p className="rounded border border-line p-3 text-sm text-muted">Банковских строк пока нет.</p>}
    {!!otherCandidates.length && <div className="overflow-x-auto rounded border border-line"><table className="w-full text-left text-sm"><thead><tr className="border-b border-line text-muted"><th className="p-2">Дата / источник</th><th className="p-2">Контрагент и назначение</th><th className="p-2">Сумма</th><th className="p-2">Состояние</th><th className="p-2" /></tr></thead><tbody>{otherCandidates.map((candidate) => {
      const source = candidate.source_snapshot;
      const eligible = source.currency === "BYN" && !!source.occurred_on && Number(source.amount) > 0;
      const state = candidate.imported ? `Проведено · № ${candidate.entry_id}` : candidate.binding_status === "own" ? "Привязано к юрлицу" : candidate.binding_status === "other" ? "Привязано к другому юрлицу" : "Нужна привязка";
      return <tr key={source.transaction_id} className="border-b border-line last:border-0"><td className="p-2 align-top"><strong>{source.occurred_on || "Без даты"}</strong><br /><span className="text-xs text-muted">{source.source_external_id || source.ext_id}</span></td><td className="p-2 align-top">{source.payer_name || source.payer_unp || "Контрагент не указан"}<br /><span className="text-xs text-muted">{source.purpose || "Назначение не указано"}</span></td><td className="p-2 align-top whitespace-nowrap">{source.direction === "payment" ? "Списание" : "Поступление"}<br />{source.amount ?? "Некорректная сумма"} {source.currency}</td><td className="p-2 align-top"><span className={candidate.imported ? "text-money" : candidate.binding_status === "own" ? "text-accent-ink" : "text-muted"}>{state}</span>{!eligible && <><br /><span className="text-xs text-red-700">Нужны положительная сумма, дата и BYN.</span></>}</td><td className="p-2 align-top text-right"><div className="flex flex-wrap justify-end gap-2">{candidate.imported && Number.isSafeInteger(candidate.entry_id) && candidate.entry_id! > 0 && onEntry && <Button variant="secondary" disabled={busy} onClick={() => onEntry(candidate.entry_id!)}>Открыть проводку</Button>}{candidate.binding_status === "unbound" && <Button variant="secondary" disabled={busy || !!prepared} onClick={() => void bind(candidate)}>Привязать</Button>}{candidate.binding_status === "own" && !candidate.imported && eligible && <Button disabled={busy || !!prepared || accounts.length === 0} onClick={() => select(candidate)}>Выбрать</Button>}</div></td></tr>;
    })}</tbody></table></div>}
    {selected && !selected.imported && <div className="space-y-3 rounded-xl border border-accent p-3"><h3 className="font-semibold">Проведение строки {selected.source_snapshot.ext_id}</h3><p className="text-sm text-muted">Источник: {selected.source_snapshot.amount} {selected.source_snapshot.currency} · {selected.source_snapshot.purpose || "назначение не указано"}</p>{mappingLoading && <p role="status" className="text-sm text-muted">Проверка registry mapping…</p>}{mappingError && <p role="alert" className="text-red-700">{mappingError}</p>}{!manual && !prepared && <label>Банковская операция<Select aria-label="Банковская операция" value={ruleKey} disabled={busy} onChange={e => { setRuleKey(e.target.value); setSettlementDimensions({}); }}><option value="">Выберите операцию</option>{rules.filter(r => r.direction === selected.source_snapshot.direction).map(r => <option key={r.key} value={r.key}>{r.title}</option>)}</Select>{!selected.source_snapshot.direction && <p>Направление в источнике не задано. Автоматические проводки недоступны.</p>}</label>}<div className="grid gap-3 md:grid-cols-4"><label>Денежный счёт<Select aria-label="Счёт банка импорта" value={bankAccount} disabled={busy || !!preview || mappingLocked} onChange={(event) => { setBankAccount(event.target.value); setBankDimensions({}); setPreview(null); setPrepared(null); }}><option value="">Выберите счёт</option>{cashAccounts.map((account) => <option key={account.code} value={account.code}>{account.code} · {account.title}</option>)}</Select></label><label>Счёт расчётов<Select aria-label="Счёт расчётов импорта" value={String(prepared?.command.settlement_account ?? effectiveSettlement)} disabled={!manual || busy || !!preview} onChange={(event) => { setSettlementAccount(event.target.value); setSettlementDimensions({}); setPreview(null); setPrepared(null); }}><option value="">Выберите счёт</option>{settlementAccounts.map((account) => <option key={account.code} value={account.code}>{account.code} · {account.title}</option>)}</Select></label><label>Вид денежного потока<Select aria-label="Поток импорта" value={String(prepared?.command.cash_activity ?? effectiveActivity)} disabled={!manual || busy || !!preview} onChange={(event) => { setCashActivity(event.target.value); setPreview(null); setPrepared(null); }}><option value="operating">Текущая деятельность</option><option value="investing">Инвестиционная</option><option value="financing">Финансовая</option></Select></label><label className="md:col-span-1">Основание<Input aria-label="Основание импорта" value={explanation} disabled={busy || !!preview} onChange={(event) => { setExplanation(event.target.value); setPreview(null); setPrepared(null); }} /></label></div>{([{ code: bankAccount, title: "Банк", values: bankDimensions, update: setBankDimensions, locked: mappingLocked }, { code: effectiveSettlement, title: "Расчёты", values: settlementDimensions, update: setSettlementDimensions, locked: false }]).map(({ code, title, values, update, locked }) => <div key={title} className="grid gap-3 md:grid-cols-3">{(title === "Расчёты" && !manual ? rule?.required_dimensions : accounts.find((account) => account.code === code)?.required_dimensions)?.filter((key) => title !== "Банк" || !["bank_statement", "bank_transaction_id"].includes(key)).map((key) => <label key={key}>{title}: {({ counterparty: "Контрагент", contract: "Договор", settlement_document: "Документ расчётов", department: "Подразделение" } as Record<string, string>)[key] || key}<Input aria-label={`${title}: ${key}`} value={values[key] || ""} disabled={busy || !!preview || locked} onChange={(event) => { update({ ...values, [key]: event.target.value }); setPreview(null); setPrepared(null); }} /></label>)}</div>)}<Button disabled={busy || !!prepared || mappingLoading || !!mappingError || !mappingLocked || !policyId || !bankAccount || !effectiveSettlement || !explanation || (!manual && (!rule || rulesPolicy !== policyId || !!ruleError))} onClick={() => void execute(false)}>Рассчитать проводки</Button>{preview && <div className="space-y-2 rounded-xl border border-accent p-3"><p className="text-sm">Источник подтверждён: {preview.source_snapshot.ext_id} · {preview.source_snapshot.amount} BYN</p>{preview.lines.map((line, index) => <p key={index}>{line.side === "debit" ? "Дт" : "Кт"} {line.account} · {line.title} — {line.amount} BYN{Object.entries(line.dimensions ?? {}).map(([key, value]) => <span key={key} className="ml-3 text-muted">{key}: {value}</span>)}</p>)}{!preview.normative_verified && <p className="text-red-700">Политика не подтверждена нормативно: подтверждение заблокировано.</p>}<Button disabled={busy || preview.confirmation_available !== true || preview.normative_verified !== true} onClick={() => void execute(true)}>Подтвердить импорт</Button></div>}</div>}
  </section>;
}
