"use client";

import { useEffect, useState } from "react";
import { Field, Input, Select } from "@/components/ui/input";

type Source = { receipt_id: number; version: number; line_number: number };
type SupplierOption = { id: number; name: string; unp: string };
type ContractOption = { id: number; supplier_id: number; number: string; title: string; signed_on: string; expires_on: string | null };
type ContractOptions = {
  organization_id: number; supplier_id: number; document_date: string;
  status: string; truncated: boolean; next_after_number: string | null;
  items: (ContractOption & { organization_id: number; is_active: boolean })[];
};
type ServiceOption = { id: number; code: string; title: string; version: number; unit_code: string; unit_title: string };
type ArticleOption = { id: number; code: string; title: string; group_id: number; group_title: string };
type ReceiptOption = Source & { invoice_reference: string; document_date: string; warehouse: string; warehouse_title: string; sku: string; sku_title: string; lot: string; quantity: string; unit: string };
type OrderOption = { id: number; kind: "order" | "invoice"; number: string; deal_number: string; issued_at: string };
type LotShare = { source: Source; amount: string };
type OrderShare = { query: string; order: OrderOption | null; article_id: string; amount: string };
type MixedLine = {
  description: string; descriptionFromService: boolean; evidence: string; net_amount: string; input_vat: string;
  supplier_service_id: string; service_title: string; lots: LotShare[]; orders: OrderShare[]; article_id: string;
};
export type MixedDocument = {
  invoice_reference: string; supplier: string; contract: string; document_date: string; operation_date: string;
  currency: string; amount: string; explanation: string; receipt_lines: Source[]; expense_scope?: "period" | "itemized_inventory";
  expense_lines?: Record<string, unknown>[]; registration?: Record<string, unknown>;
};

const endpoint = (org: string, path: string) => `/organizations/${org}/${path}`;
const sourceKey = (source: Source) => `${source.receipt_id}:${source.version}:${source.line_number}`;
const positiveId = (value: unknown): value is number => typeof value === "number" && Number.isSafeInteger(value) && value > 0;

function cents(value: unknown): number | null {
  if (typeof value !== "string") return null;
  const match = /^(\d+)(?:\.(\d{1,2}))?$/.exec(value.trim());
  if (!match) return null;
  const result = Number(match[1]) * 100 + Number((match[2] ?? "").padEnd(2, "0"));
  return Number.isSafeInteger(result) ? result : null;
}

function money(value: number): string { return (value / 100).toFixed(2); }

function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

export function mixedExpenseReady(document: MixedDocument): boolean {
  if (document.expense_scope !== "itemized_inventory" || !document.invoice_reference.trim()
      || !document.document_date || !document.operation_date || !document.explanation.trim()
      || !document.supplier.trim() || !document.contract.trim() || document.currency !== "BYN"
      || !Array.isArray(document.expense_lines) || !document.expense_lines.length || !document.receipt_lines.length
      || !record(document.registration)) return false;
  const registration = document.registration;
  if (!positiveId(registration.supplier_id) || !positiveId(registration.contract_id)
      || typeof registration.supplier_unp !== "string" || !registration.supplier_unp) return false;
  const plainArticles = record(registration.expense_articles_by_line) ? registration.expense_articles_by_line : {};
  const allocations = record(registration.period_allocations_by_line) ? registration.period_allocations_by_line : {};
  const links = new Set(document.receipt_lines.map(sourceKey));
  const accounted = new Set<string>();
  let gross = 0;
  let hasService = false;
  for (const [index, value] of document.expense_lines.entries()) {
    if (!record(value) || value.line_number !== index + 1 || typeof value.description !== "string" || !value.description.trim()
        || typeof value.evidence !== "string" || !value.evidence.trim()) return false;
    const net = cents(value.net_amount), vat = cents(value.input_vat);
    if (net === null || net <= 0 || vat === null) return false;
    gross += net + vat;
    hasService ||= positiveId(value.supplier_service_id);
    const allocation = record(value.inventory_allocation) ? value.inventory_allocation : null;
    const targets = allocation && allocation.basis === "manual" && Array.isArray(allocation.targets) ? allocation.targets : [];
    let inventory = 0;
    const lineTargets = new Set<string>();
    for (const target of targets) {
      if (!record(target) || !positiveId(target.receipt_id) || !positiveId(target.version)
          || !positiveId(target.line_number) || sourceKey(target as unknown as Source) !== `${target.receipt_id}:${target.version}:${target.line_number}`) return false;
      const amount = cents(target.amount);
      if (amount === null || amount <= 0) return false;
      const key = sourceKey(target as unknown as Source);
      if (!links.has(key) || lineTargets.has(key)) return false;
      lineTargets.add(key); accounted.add(key); inventory += amount;
    }
    const shares = Array.isArray(allocations[String(index + 1)]) ? allocations[String(index + 1)] as unknown[] : [];
    let ordered = 0;
    for (const share of shares) {
      if (!record(share) || !positiveId(share.article_id) || !positiveId(share.sales_document_id)) return false;
      const amount = cents(share.amount);
      if (amount === null || amount <= 0) return false;
      ordered += amount;
    }
    if (targets.length || shares.length) {
      if (inventory + ordered !== net) return false;
    } else if (!positiveId(plainArticles[String(index + 1)])) return false;
  }
  return hasService && gross === cents(document.amount) && accounted.size === links.size;
}

function savedLines(document: MixedDocument, suggestedDescriptions: readonly boolean[]): MixedLine[] {
  const rows = document.expense_lines ?? [];
  const registration = document.registration ?? {};
  const shares = record(registration.period_allocations_by_line) ? registration.period_allocations_by_line : {};
  const articles = record(registration.expense_articles_by_line) ? registration.expense_articles_by_line : {};
  return rows.map((raw, index) => {
    const line = record(raw) ? raw : {};
    const allocation = record(line.inventory_allocation) ? line.inventory_allocation : {};
    const targets = Array.isArray(allocation.targets) ? allocation.targets : [];
    const rawShares = Array.isArray(shares[String(index + 1)]) ? shares[String(index + 1)] as unknown[] : [];
    const service = record(line.supplier_service) ? line.supplier_service : {};
    return {
      description: typeof line.description === "string" ? line.description : "",
      descriptionFromService: suggestedDescriptions[index] ?? false,
      evidence: typeof line.evidence === "string" ? line.evidence : "",
      net_amount: typeof line.net_amount === "string" ? line.net_amount : "",
      input_vat: typeof line.input_vat === "string" ? line.input_vat : "",
      supplier_service_id: positiveId(line.supplier_service_id) ? String(line.supplier_service_id) : "",
      service_title: typeof service.title === "string" ? service.title : "",
      lots: targets.flatMap(target => record(target) && positiveId(target.receipt_id) && positiveId(target.version) && positiveId(target.line_number)
        ? [{ source: { receipt_id: target.receipt_id, version: target.version, line_number: target.line_number }, amount: typeof target.amount === "string" ? target.amount : "" }]
        : []),
      orders: rawShares.flatMap(share => record(share) && positiveId(share.sales_document_id) && positiveId(share.article_id)
        ? [{ query: "", order: { id: share.sales_document_id, kind: "order", number: `№ ${share.sales_document_id}`, deal_number: "", issued_at: "" }, article_id: String(share.article_id), amount: typeof share.amount === "string" ? share.amount : "" }]
        : []),
      article_id: positiveId(articles[String(index + 1)]) ? String(articles[String(index + 1)]) : "",
    };
  });
}

function blankLine(): MixedLine {
  return { description: "", descriptionFromService: false, evidence: "", net_amount: "", input_vat: "0.00",
    supplier_service_id: "", service_title: "", lots: [], orders: [], article_id: "" };
}

function selectService(line: MixedLine, service: ServiceOption | null): MixedLine {
  const useServiceTitle = line.descriptionFromService || !line.description.trim();
  return {
    ...line,
    supplier_service_id: service ? String(service.id) : "",
    service_title: service?.title ?? "",
    description: useServiceTitle ? (service?.title ?? "") : line.description,
    descriptionFromService: useServiceTitle && service !== null,
  };
}

function completedOrderAmount(line: MixedLine, index: number): string {
  if (index < line.orders.length - 1) return line.orders[index].amount;
  const net = cents(line.net_amount);
  if (net === null) return "";
  const inventory = line.lots.reduce((sum, lot) => sum + (cents(lot.amount) ?? 0), 0);
  const assignedOrders = line.orders.slice(0, -1).reduce((sum, share) => sum + (cents(share.amount) ?? 0), 0);
  const remainder = net - inventory - assignedOrders;
  return remainder > 0 ? money(remainder) : "0.00";
}

function makeDocument(document: MixedDocument, lines: MixedLine[], supplier: SupplierOption | null,
                      contract: ContractOption | null): MixedDocument {
  const receiptLines: Source[] = [];
  const expenseArticles: Record<string, number> = {};
  const orderAllocations: Record<string, { article_id: number; sales_document_id: number; amount: string }[]> = {};
  let gross = 0;
  const expenseLines = lines.map((line, index) => {
    const number = index + 1;
    const net = cents(line.net_amount), vat = cents(line.input_vat);
    if (net !== null) gross += net;
    if (vat !== null) gross += vat;
    const targets = line.lots.flatMap(lot => {
      if (!receiptLines.some(source => sourceKey(source) === sourceKey(lot.source))) receiptLines.push(lot.source);
      const amount = cents(lot.amount);
      return amount !== null && amount > 0 ? [{ ...lot.source, amount: money(amount) }] : [];
    });
    if (targets.length) {
      for (const lot of line.lots) if (!receiptLines.some(source => sourceKey(source) === sourceKey(lot.source))) receiptLines.push(lot.source);
    }
    const shares = line.orders.flatMap((share, shareIndex) => {
      const orderAmount = cents(completedOrderAmount(line, shareIndex));
      if (!share.order || !positiveId(Number(share.article_id)) || orderAmount === null || orderAmount <= 0) return [];
      return [{ article_id: Number(share.article_id), sales_document_id: share.order.id, amount: money(orderAmount) }];
    });
    if (shares.length) orderAllocations[String(number)] = shares;
    else if (!targets.length && positiveId(Number(line.article_id))) expenseArticles[String(number)] = Number(line.article_id);
    return {
      line_number: number, description: line.description, evidence: line.evidence,
      net_amount: net === null ? line.net_amount : money(net), input_vat: vat === null ? line.input_vat : money(vat),
      ...(positiveId(Number(line.supplier_service_id)) ? { supplier_service_id: Number(line.supplier_service_id) } : {}),
      ...(targets.length ? { inventory_allocation: { basis: "manual", targets } } : {}),
    };
  });
  const currentContract = supplier && contract?.supplier_id === supplier.id ? contract : null;
  const registration = {
    ...(supplier ? { supplier_id: supplier.id, supplier_unp: supplier.unp } : {}),
    ...(currentContract ? { contract_id: currentContract.id } : {}),
    ...(Object.keys(expenseArticles).length ? { expense_articles_by_line: expenseArticles } : {}),
    ...(Object.keys(orderAllocations).length ? { period_allocations_by_line: orderAllocations } : {}),
  };
  return {
    ...document, supplier: supplier?.name ?? "", contract: currentContract?.number ?? "",
    currency: "BYN", amount: money(gross), expense_scope: "itemized_inventory", expense_lines: expenseLines,
    receipt_lines: receiptLines, registration,
  };
}

async function request<T>(path: string, signal?: AbortSignal): Promise<T> {
  const result = await fetch(`/api/procurement${path}`, { cache: "no-store", signal });
  const data = await result.json();
  if (!result.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Не удалось загрузить справочник.");
  return data as T;
}

function SupplierPicker({ org, value, initialQuery, disabled, onChange }:
  { org: string; value: number; initialQuery: string; disabled: boolean; onChange: (item: SupplierOption | null) => void }) {
  const [query, setQuery] = useState(initialQuery);
  const [items, setItems] = useState<SupplierOption[]>([]);
  const [itemsQuery, setItemsQuery] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    const timer = setTimeout(() => void request<{ items: SupplierOption[] }>(endpoint(org, `supplier-options?q=${encodeURIComponent(query)}`), controller.signal)
      .then(data => { if (!controller.signal.aborted) { setItems(data.items); setItemsQuery(query); } }).catch(() => {}), 180);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [org, query]);
  return <div className="grid gap-3 md:grid-cols-2">
    <Field label="Поставщик из справочника" required>
      <Input data-testid="mixed-supplier-search" value={query} disabled={disabled} placeholder="Название или УНП"
        onChange={event => setQuery(event.target.value)} />
    </Field>
    <Field label="Выберите поставщика" required>
      <Select data-testid="mixed-supplier-select" value={itemsQuery === query && items.some(item => item.id === value) ? String(value) : ""} disabled={disabled}
        onChange={event => onChange(items.find(item => item.id === Number(event.target.value)) ?? null)}>
        <option value="">{itemsQuery === query && items.length ? "Выберите поставщика" : "Введите название или УНП"}</option>
        {itemsQuery === query && items.map(item => <option key={item.id} value={item.id} data-testid={`mixed-supplier-option-${item.id}`}>{item.name} · УНП {item.unp}</option>)}
      </Select>
    </Field>
  </div>;
}

function ContractPicker({ org, supplierId, documentDate, value, disabled, onChange }:
  { org: string; supplierId: number; documentDate: string; value: number; disabled: boolean; onChange: (item: ContractOption | null) => void }) {
  const scope = `${org}:${supplierId}:${documentDate}`;
  const [lookup, setLookup] = useState<{ scope: string; data: ContractOptions | null }>();
  useEffect(() => {
    if (!supplierId || !documentDate) return;
    const controller = new AbortController();
    void request<ContractOptions>(endpoint(org, `supplier-contracts?supplier_id=${supplierId}&document_date=${encodeURIComponent(documentDate)}`), controller.signal)
      .then(data => {
        if (controller.signal.aborted) return;
        const organizationId = Number(org);
        const matches = data.organization_id === organizationId && data.supplier_id === supplierId
          && data.document_date === documentDate && data.status === "active" && Array.isArray(data.items)
          && data.items.every(item => item.organization_id === organizationId && item.supplier_id === supplierId
            && item.is_active === true && positiveId(item.id) && item.signed_on <= documentDate
            && (item.expires_on === null || item.expires_on >= documentDate));
        setLookup({ scope, data: matches ? data : null });
      }).catch(() => { if (!controller.signal.aborted) setLookup({ scope, data: null }); });
    return () => controller.abort();
  }, [scope, org, supplierId, documentDate]);

  const current = lookup?.scope === scope ? lookup : undefined;
  const activeItems = current?.data?.items ?? [];
  const automaticContract = current?.data?.truncated === false && current.data.next_after_number === null
    && activeItems.length === 1 ? activeItems[0] : undefined;
  useEffect(() => {
    if (automaticContract && !disabled && value === 0) onChange(automaticContract);
  }, [automaticContract, disabled, value, onChange]);

  return <Field label="Действующий договор на дату акта" required>
    <Select data-testid="mixed-contract-select" value={activeItems.some(item => item.id === value) ? String(value) : ""} disabled={disabled || !supplierId || !documentDate}
      onChange={event => onChange(activeItems.find(item => item.id === Number(event.target.value)) ?? null)}>
      <option value="">{!supplierId ? "Сначала выберите поставщика" : !documentDate ? "Сначала укажите дату акта"
        : !current ? "Проверяем договоры…" : !current.data ? "Не удалось загрузить договоры"
        : !activeItems.length ? "На эту дату нет действующих договоров" : "Выберите договор"}</option>
      {activeItems.map(item => <option key={item.id} value={item.id}>{item.number} · {item.title}</option>)}
    </Select>
  </Field>;
}

function ServicePicker({ org, supplierId, value, initialTitle, testId, disabled, onChange }:
  { org: string; supplierId: number; value: number; initialTitle: string; testId: string; disabled: boolean; onChange: (item: ServiceOption | null) => void }) {
  const [query, setQuery] = useState("");
  const [items, setItems] = useState<ServiceOption[]>([]);
  const [itemsQuery, setItemsQuery] = useState("");
  useEffect(() => {
    if (!supplierId) return;
    const controller = new AbortController();
    const timer = setTimeout(() => void request<{ items: ServiceOption[] }>(endpoint(org, `supplier-services?supplier_id=${supplierId}&q=${encodeURIComponent(query)}`), controller.signal)
      .then(data => { if (!controller.signal.aborted) { setItems(data.items); setItemsQuery(query); } }).catch(() => {}), 180);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [org, supplierId, query]);
  const activeItems = itemsQuery === query ? items : [];
  const found = activeItems.some(item => item.id === value);
  return <div className="grid gap-2 sm:grid-cols-[minmax(0,1fr)_minmax(180px,1fr)]">
    <Field label="Найти услугу поставщика">
      <Input data-testid={`${testId}-search`} value={query} disabled={disabled || !supplierId} placeholder="Например, доставка"
        onChange={event => setQuery(event.target.value)} />
    </Field>
    <Field label="Услуга из справочника">
      <Select data-testid={testId} value={found ? String(value) : ""} disabled={disabled || !supplierId}
        onChange={event => onChange(items.find(item => item.id === Number(event.target.value)) ?? null)}>
        <option value="">{initialTitle || "Выберите услугу, если она есть в справочнике"}</option>
        {activeItems.map(item => <option key={item.id} value={item.id}>{item.code} · {item.title} ({item.unit_code})</option>)}
      </Select>
    </Field>
  </div>;
}

function ArticlePicker({ org, value, testId, label, disabled, onChange }:
  { org: string; value: string; testId: string; label: string; disabled: boolean; onChange: (id: string) => void }) {
  const [query, setQuery] = useState("");
  const [items, setItems] = useState<ArticleOption[]>([]);
  const [itemsQuery, setItemsQuery] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    const timer = setTimeout(() => void request<{ items: ArticleOption[] }>(endpoint(org, `additional-expense-article-options?q=${encodeURIComponent(query)}`), controller.signal)
      .then(data => { if (!controller.signal.aborted) { setItems(data.items); setItemsQuery(query); } }).catch(() => {}), 180);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [org, query]);
  const activeItems = itemsQuery === query ? items : [];
  const found = activeItems.some(item => String(item.id) === value);
  return <div className="space-y-2">
    <Field label="Найти статью расхода">
      <Input data-testid={`${testId}-search`} value={query} disabled={disabled} placeholder="Код, статья или группа"
        onChange={event => setQuery(event.target.value)} />
    </Field>
    <Field label={label} required>
      <Select data-testid={testId} value={value} disabled={disabled} onChange={event => onChange(event.target.value)}>
        <option value="">{value && !found ? `Сохранена статья № ${value}` : "Выберите статью расходов"}</option>
        {activeItems.map(item => <option key={item.id} value={item.id}>{item.code} · {item.title} · {item.group_title}</option>)}
      </Select>
    </Field>
  </div>;
}

function OrderPicker({ org, operationDate, value, testId, disabled, onChange }:
  { org: string; operationDate: string; value: OrderOption | null; testId: string; disabled: boolean; onChange: (item: OrderOption | null) => void }) {
  const [query, setQuery] = useState("");
  const [items, setItems] = useState<OrderOption[]>([]);
  const [itemsQuery, setItemsQuery] = useState("");
  const [error, setError] = useState("");
  const [errorQuery, setErrorQuery] = useState("");
  useEffect(() => {
    if (query.trim().length < 2 || !operationDate) return;
    const controller = new AbortController();
    const timer = setTimeout(() => void request<{ items: OrderOption[] }>(endpoint(org,
      `additional-expense-order-options?operation_date=${encodeURIComponent(operationDate)}&q=${encodeURIComponent(query)}`), controller.signal)
      .then(data => { if (!controller.signal.aborted) { setItems(data.items.filter(item => item.kind === "order")); setItemsQuery(`${operationDate}:${query}`); setError(""); setErrorQuery(""); } })
      .catch(reason => { if (!controller.signal.aborted) { setItems([]); setItemsQuery(`${operationDate}:${query}`); setError(reason instanceof Error ? reason.message : "Не удалось загрузить заказы."); setErrorQuery(`${operationDate}:${query}`); } }), 180);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [org, operationDate, query]);
  const resultScope = `${operationDate}:${query}`;
  const activeItems = itemsQuery === resultScope ? items : [];
  const found = activeItems.some(item => item.id === value?.id);
  return <div className="space-y-2">
    <Field label="Номер заказа или сделки клиента" required>
      <Input data-testid={`${testId}-search`} value={query} disabled={disabled} placeholder="Введите не менее 2 символов"
        onChange={event => setQuery(event.target.value)} />
    </Field>
    <Field label="Заказ клиента" required>
      <Select data-testid={testId} value={found ? String(value?.id) : ""} disabled={disabled || !operationDate}
        onChange={event => onChange(items.find(item => item.id === Number(event.target.value)) ?? null)}>
        <option value="">{value && !found ? `Сохранён заказ № ${value.number}` : "Выберите выпущенный заказ"}</option>
        {activeItems.map(item => <option key={item.id} value={item.id}>{item.number} · сделка {item.deal_number}</option>)}
      </Select>
    </Field>
    {error && errorQuery === resultScope && <p role="alert" className="text-xs text-red-700">{error}</p>}
  </div>;
}

type MixedEditorProps = {
  org: string; document: MixedDocument; disabled: boolean; readOnly?: boolean; onChange: (document: MixedDocument) => void;
};

export function ProcurementAdditionalExpenseMixedEditor(props: MixedEditorProps) {
  // Date changes reset date-dependent selections, but the current draft still owns its suggestions.
  const [suggestedDescriptions, setSuggestedDescriptions] = useState<boolean[]>([]);
  return <MixedEditor {...props} key={`${props.document.document_date}:${props.document.operation_date}`}
    suggestedDescriptions={suggestedDescriptions} onChange={(next, lines) => {
      setSuggestedDescriptions(lines.map(line => line.descriptionFromService));
      props.onChange(next);
    }} />;
}

function MixedEditor({ org, document, disabled, readOnly = false, suggestedDescriptions, onChange }:
  Omit<MixedEditorProps, "onChange"> & {
    suggestedDescriptions: readonly boolean[]; onChange: (document: MixedDocument, lines: MixedLine[]) => void;
  }) {
  const registration = document.registration ?? {};
  const [supplier, setSupplier] = useState<SupplierOption | null>(() => positiveId(registration.supplier_id)
    ? { id: Number(registration.supplier_id), name: document.supplier, unp: String(registration.supplier_unp ?? "") } : null);
  const [contract, setContract] = useState<ContractOption | null>(() => positiveId(registration.contract_id)
    ? { id: Number(registration.contract_id), supplier_id: Number(registration.supplier_id), number: document.contract, title: "", signed_on: document.document_date, expires_on: null } : null);
  const [lines, setLines] = useState<MixedLine[]>(() => {
    const saved = savedLines(document, suggestedDescriptions);
    return saved.length ? saved : [blankLine()];
  });
  const [receiptQuery, setReceiptQuery] = useState("");
  const [receiptOptions, setReceiptOptions] = useState<ReceiptOption[]>([]);
  const [receiptItemsQuery, setReceiptItemsQuery] = useState("");
  const [receiptError, setReceiptError] = useState("");
  const [receiptErrorQuery, setReceiptErrorQuery] = useState("");
  const [ready, setReady] = useState(false);

  function publish(nextLines: MixedLine[], nextSupplier = supplier, nextContract = contract) {
    setLines(nextLines);
    const next = makeDocument(document, nextLines, nextSupplier, nextContract);
    setReady(mixedExpenseReady(next));
    onChange(next, nextLines);
  }
  function changeLine(index: number, update: (line: MixedLine) => MixedLine) {
    const next = lines.map((line, lineIndex) => lineIndex === index ? update(line) : line);
    publish(next);
  }
  function chooseSupplier(next: SupplierOption | null) {
    setSupplier(next); setContract(null);
    const cleared = lines.map(line => selectService(line, null));
    publish(cleared, next, null);
  }

  useEffect(() => {
    const controller = new AbortController();
    const timer = setTimeout(() => void request<{ items: ReceiptOption[] }>(endpoint(org,
      `additional-expense-receipt-options?q=${encodeURIComponent(receiptQuery)}`), controller.signal)
      .then(data => { if (!controller.signal.aborted) { setReceiptOptions(data.items); setReceiptItemsQuery(receiptQuery); setReceiptError(""); } })
      .catch(reason => { if (!controller.signal.aborted) { setReceiptError(reason instanceof Error ? reason.message : "Не удалось загрузить поступления."); setReceiptErrorQuery(receiptQuery); } }), 180);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [org, receiptQuery]);

  function addOrder(index: number) {
    changeLine(index, line => ({ ...line, orders: [...line.orders, { query: "", order: null, article_id: "", amount: "" }] }));
  }

  return <section data-testid="mixed-expense-editor" className="space-y-4 rounded-xl border border-accent/40 bg-surface p-2 sm:p-4">
    <header className="space-y-1">
      <h3 className="font-semibold">{readOnly ? "Распределение строк акта" : "Распределить строки акта"}</h3>
      {!readOnly && <p className="text-sm text-muted">Выберите поставщика, договор и услугу. Для каждой строки укажите партии и заказы; последняя сумма заказа считается автоматически.</p>}
    </header>
    <div className="grid gap-3 md:grid-cols-2">
      <SupplierPicker org={org} value={supplier?.id ?? 0} initialQuery={supplier?.name ?? ""} disabled={disabled} onChange={chooseSupplier} />
      <ContractPicker key={`${org}:${supplier?.id ?? 0}:${document.document_date}`}
        org={org} supplierId={supplier?.id ?? 0} documentDate={document.document_date}
        value={contract?.id ?? 0} disabled={disabled || readOnly} onChange={value => {
          setContract(value);
          publish(lines, supplier, value);
        }} />
    </div>
    <div className="space-y-4">
      {lines.map((line, index) => {
        const lineNumber = index + 1;
        const net = cents(line.net_amount);
        const lotTotal = line.lots.reduce((sum, lot) => sum + (cents(lot.amount) ?? 0), 0);
        const orderTotal = line.orders.reduce((sum, _, orderIndex) => sum + (cents(completedOrderAmount(line, orderIndex)) ?? 0), 0);
        const parts = line.lots.length + line.orders.length;
        return <article key={lineNumber} data-testid={`mixed-line-${lineNumber}`} className="space-y-4 rounded-lg border border-line p-2 sm:p-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h4 className="font-medium">Строка {lineNumber}</h4>
            {parts > 0 && <span className="text-sm text-muted">{line.lots.length} партий · {line.orders.length} заказов</span>}
          </div>
          <div className="grid gap-3 md:grid-cols-2">
            <Field label="Наименование услуги или расхода" required>
              <Input data-testid={`mixed-line-${lineNumber}-description`} value={line.description} disabled={disabled} maxLength={300}
                placeholder="Например, доставка до склада" onChange={event => changeLine(index, current => ({
                  ...current, description: event.target.value, descriptionFromService: false,
                }))} />
            </Field>
            <Field label="Подтверждение строки" required>
              <Input data-testid={`mixed-line-${lineNumber}-evidence`} value={line.evidence} disabled={disabled} maxLength={500}
                placeholder="Номер акта или пояснение" onChange={event => changeLine(index, current => ({ ...current, evidence: event.target.value }))} />
            </Field>
            <Field label="Сумма без НДС, BYN" required>
              <Input data-testid={`mixed-line-${lineNumber}-net`} inputMode="decimal" pattern={"[0-9]+(\\.[0-9]{1,2})?"} value={line.net_amount} disabled={disabled}
                placeholder="0.00" onChange={event => changeLine(index, current => ({ ...current, net_amount: event.target.value }))} />
            </Field>
            <Field label="Входной НДС, BYN" required>
              <Input data-testid={`mixed-line-${lineNumber}-vat`} inputMode="decimal" pattern={"[0-9]+(\\.[0-9]{1,2})?"} value={line.input_vat} disabled={disabled}
                placeholder="0.00" onChange={event => changeLine(index, current => ({ ...current, input_vat: event.target.value }))} />
            </Field>
          </div>
          {supplier && <ServicePicker org={org} supplierId={supplier.id} value={Number(line.supplier_service_id)} initialTitle={line.service_title}
            key={`${supplier.id}:${lineNumber}`} testId={`mixed-line-${lineNumber}-service`} disabled={disabled}
            onChange={service => changeLine(index, current => selectService(current, service))} />}
          <details data-testid={`mixed-line-${lineNumber}-distribution`} className="rounded-lg border border-line bg-surface px-2 py-2 sm:px-3">
            <summary className="cursor-pointer list-none py-1 font-medium marker:hidden">
              <span>{parts ? `Распределение (${parts})` : line.article_id ? "Статья расходов" : "Добавить распределение"}</span>
              {parts > 0 && <span className="ml-2 text-sm font-normal text-muted">· партии {money(lotTotal)} BYN · заказы {money(orderTotal)} BYN</span>}
            </summary>
            <div className="space-y-3 pt-3">
              {!line.lots.length && !line.orders.length && <ArticlePicker org={org} value={line.article_id} testId={`mixed-line-${lineNumber}-article`}
                label="Статья расходов" disabled={disabled} onChange={id => changeLine(index, current => ({ ...current, article_id: id }))} />}
              <div className="space-y-3 rounded-md bg-sunken/50 p-2 sm:p-3">
                <div className="grid gap-3 md:grid-cols-[minmax(0,1fr)_minmax(220px,0.7fr)]">
                  <Field label={`Найти поступление или партию для строки ${lineNumber}`}>
                    <Input data-testid="mixed-receipt-search" value={receiptQuery} disabled={disabled} placeholder="Номер документа, товар или партия"
                      onChange={event => setReceiptQuery(event.target.value)} />
                  </Field>
                  <p className="self-end text-sm text-muted">Партии: {money(lotTotal)} BYN · заказы: {money(orderTotal)} BYN
                    {net !== null ? ` · строка: ${money(net)} BYN` : ""}</p>
                </div>
                {receiptError && receiptErrorQuery === receiptQuery && <p role="alert" className="text-sm text-red-700">{receiptError}</p>}
                {(receiptItemsQuery === receiptQuery ? receiptOptions : []).map(option => {
                  const key = sourceKey(option);
                  const selected = line.lots.find(lot => sourceKey(lot.source) === key);
                  return <div key={key} className="grid gap-2 rounded border border-line bg-surface p-2 sm:grid-cols-[minmax(0,1fr)_140px] sm:items-center">
                    <label className="flex items-start gap-2 text-sm">
                      <input data-testid={`mixed-receipt-${option.receipt_id}-${option.version}-${option.line_number}`} type="checkbox" className="mt-1"
                        checked={Boolean(selected)} disabled={disabled} onChange={event => changeLine(index, current => ({
                          ...current, lots: event.target.checked ? [...current.lots, { source: { receipt_id: option.receipt_id, version: option.version, line_number: option.line_number }, amount: "" }]
                            : current.lots.filter(lot => sourceKey(lot.source) !== key),
                        }))} />
                      <span>{option.invoice_reference} · {option.sku_title || option.sku} · партия {option.lot} · {option.quantity} {option.unit} · склад {option.warehouse_title || option.warehouse}</span>
                    </label>
                    {selected && <Field label="Сумма партии, BYN" required>
                      <Input data-testid={`mixed-line-${lineNumber}-lot-${option.receipt_id}-${option.line_number}-amount`} inputMode="decimal" value={selected.amount}
                        disabled={disabled} placeholder="0.00" onChange={event => changeLine(index, current => ({
                          ...current, lots: current.lots.map(lot => sourceKey(lot.source) === key ? { ...lot, amount: event.target.value } : lot),
                        }))} />
                    </Field>}
                  </div>;
                })}
                {receiptItemsQuery === receiptQuery && !receiptOptions.length && !receiptError && <p className="text-sm text-muted">Проведённые поступления не найдены по текущему запросу.</p>}
              </div>
              {line.orders.map((share, orderIndex) => {
                const isRemainder = orderIndex === line.orders.length - 1;
                const shareTestId = `mixed-line-${lineNumber}-order-${orderIndex + 1}`;
                return <div key={orderIndex} data-testid={`${shareTestId}-share`} className="grid gap-3 rounded-md border border-line p-3 md:grid-cols-2">
                  <OrderPicker org={org} operationDate={document.operation_date} value={share.order} testId={`${shareTestId}-select`} disabled={disabled}
                    onChange={order => changeLine(index, current => ({ ...current, orders: current.orders.map((item, itemIndex) => itemIndex === orderIndex ? { ...item, order } : item) }))} />
                  <ArticlePicker org={org} value={share.article_id} testId={`${shareTestId}-article`} label={`Статья заказа ${orderIndex + 1}`}
                    disabled={disabled} onChange={article_id => changeLine(index, current => ({ ...current, orders: current.orders.map((item, itemIndex) => itemIndex === orderIndex ? { ...item, article_id } : item) }))} />
                  <Field label={`Сумма для заказа ${orderIndex + 1}, BYN`} hint={isRemainder ? "Остаток строки после партий и предыдущих заказов" : undefined} required>
                    <Input data-testid={`${shareTestId}-amount`} value={isRemainder ? completedOrderAmount(line, orderIndex) : share.amount} disabled={disabled || isRemainder}
                      placeholder="0.00" onChange={event => changeLine(index, current => ({ ...current,
                        orders: current.orders.map((item, itemIndex) => itemIndex === orderIndex ? { ...item, amount: event.target.value } : item),
                      }))} />
                  </Field>
                  {!readOnly && line.orders.length > 1 && <button type="button" className="justify-self-start text-sm text-accent underline" disabled={disabled}
                    onClick={() => changeLine(index, current => ({ ...current, orders: current.orders.filter((_, itemIndex) => itemIndex !== orderIndex) }))}>Убрать это распределение</button>}
                </div>;
              })}
              {!readOnly && <button type="button" data-testid={`mixed-line-${lineNumber}-order-add`} className="text-sm font-medium text-accent underline" disabled={disabled}
                onClick={() => addOrder(index)}>+ Распределить на заказ клиента</button>
              }
            </div>
          </details>
        </article>;
      })}
      {!readOnly && <button type="button" data-testid="mixed-line-add" className="text-sm font-medium text-accent underline" disabled={disabled}
        onClick={() => publish([...lines, blankLine()])}>+ Добавить строку акта</button>}
    </div>
    {!readOnly && <div className="flex flex-wrap items-center justify-between gap-3 border-t border-line pt-3">
      <p role="status" className="text-sm text-muted">Итого по строкам с НДС: {document.amount} BYN · {ready ? "назначения заполнены" : "заполните назначения и суммы"}</p>
      {!ready && <p className="text-sm text-muted">Сохранение станет доступно, когда суммы партий, заказов и статей сойдутся с первичным документом.</p>}
    </div>}
  </section>;
}
