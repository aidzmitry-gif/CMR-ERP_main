"use client";

import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { usePathname } from "next/navigation";
import { fetchInstanceOrganization } from "@/lib/instance-organization";
import { captureAuthGeneration } from "@/lib/auth-generation";
import { INSTALLATION_CHANGED, INSTALLATION_STORAGE_KEY } from "@/lib/installation-events";
import { fetchDealCatalogPriceContextV2, readCatalogCurrencyV2Evidence, type DealCatalogPriceContextV2 } from "@/lib/catalog-price-api";
import { readCatalogV2Pending, reconcileCatalogV2Receipt, fetchDealItemsStrict, catalogItemMatchesReceipt, type CatalogV2Scope } from "@/lib/deal-item-catalog-api";
import { useProductPicker, type ProductPickerState } from "./kanban/product-picker";
import { createInvoiceOwnerLease, createInvoiceOwnerWitnessStore, invalidateInvoiceOwnerLease, type InvoiceOwnerLease } from "@/lib/invoice-issuance-api";

export function catalogWorkflowScope(context: DealCatalogPriceContextV2): CatalogV2Scope {
  return { dealId: context.deal_id, organizationId: context.organization_id,
    installationRevision: context.installation_revision, principal: context.current_principal };
}
export function catalogWorkflowKey(context: DealCatalogPriceContextV2): string {
  return JSON.stringify([catalogWorkflowScope(context), context.deal_identity]);
}
type Opening = { dealId: string; epoch: number; context: DealCatalogPriceContextV2 };
type Workflow = {
  picker: ProductPickerState; opening: Opening | null; error: string | null; loading: boolean;
  open: (dealId: string) => Promise<void>; close: () => void; isCurrent: (opening: Opening) => boolean;
  admitInvoice: (dealId: string) => Promise<() => boolean>;
  admitOwnedInvoice: (dealId: string) => Promise<InvoiceOwnerLease>;
};
export class InvoiceCatalogAdmissionError extends Error {
  constructor(message: string, readonly isCurrent: () => boolean) { super(message); }
}
const Context = createContext<Workflow | null>(null);
export const useDealCatalogWorkflow = () => useContext(Context);

/** Mounted route-layout retention only. Auth events are invalidation hints, never identity proof. */
export function DealCatalogWorkflow({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const route = /\/crm\/deals\/([1-9][0-9]*)(?:\/|$)/.exec(pathname ?? "")?.[1] ?? null;
  const routeRef = useRef(route), epoch = useRef(0), live = useRef(true);
  const openingRef = useRef<Opening | null>(null);
  const invoiceLease = useRef<InvoiceOwnerLease | null>(null);
  const invoiceBoundary = useRef(0);
  const [invoiceWitness] = useState(createInvoiceOwnerWitnessStore);
  const [opening, setOpening] = useState<Opening | null>(null);
  const [selected, setSelected] = useState<DealCatalogPriceContextV2 | null>(null);
  const [attempt, setAttempt] = useState<{ dealId: string; error: string | null } | null>(null);
  const [renderRoute, setRenderRoute] = useState(route);
  if (renderRoute !== route) {
    setRenderRoute(route);
    setOpening(null);
    setAttempt(null);
  }
  const retireInvoice = useCallback(() => {
    invoiceBoundary.current += 1;
    invalidateInvoiceOwnerLease(invoiceLease.current);
    invoiceLease.current = null;
  }, []);
  useLayoutEffect(() => {
    if (routeRef.current === route) return;
    retireInvoice();
    routeRef.current = route;
    epoch.current += 1;
    openingRef.current = null;
  }, [route, retireInvoice]);
  const current = (value: Opening) => live.current && openingRef.current === value
    && value.epoch === epoch.current && routeRef.current === value.dealId;
  const activeOpening = opening?.dealId === route ? opening : null;
  const scope = selected ? catalogWorkflowScope(selected) : undefined;
  const picker = useProductPicker(Boolean(activeOpening), selected ? catalogWorkflowKey(selected) : undefined,
    undefined, scope ? { scope, identity: selected!.deal_identity, invalidate: close, isCurrent: () => Boolean(activeOpening && current(activeOpening)) } : undefined);
  const pickerRef = useRef(picker);
  const selectedRef = useRef(selected);
  useLayoutEffect(() => {
    pickerRef.current = picker;
    selectedRef.current = selected;
  }, [picker, selected]);

  function close() { retireInvoice(); epoch.current += 1; openingRef.current = null; setOpening(null); setAttempt(null); }
  async function verify(dealId: string, ticket: number, authCurrent: () => boolean = () => true) {
    const valid = () => authCurrent() && live.current && epoch.current === ticket && routeRef.current === dealId;
    if (!valid()) throw new Error("Открыта другая сделка.");
    const organization = await fetchInstanceOrganization();
    if (!valid()) throw new Error("Контекст изменился.");
    if (!organization.revision) throw new Error("Редакция установки не подтверждена.");
    const context = await fetchDealCatalogPriceContextV2({ dealId: Number(dealId), organizationId: organization.id,
      expectedInstallationRevision: organization.revision });
    if (!valid()) throw new Error("Контекст изменился.");
    return context;
  }
  async function open(dealId: string) {
    if (!live.current || routeRef.current !== dealId) return;
    retireInvoice();
    const ticket = ++epoch.current;
    openingRef.current = null; setOpening(null); setAttempt({ dealId, error: null });
    try {
      const context = await verify(dealId, ticket);
      if (!live.current || epoch.current !== ticket || routeRef.current !== dealId) return;
      const value = { dealId, epoch: ticket, context };
      setSelected(context); openingRef.current = value; setOpening(value); setAttempt(null);
    } catch (cause) {
      if (live.current && epoch.current === ticket) {
        setAttempt({ dealId, error: cause instanceof Error ? cause.message : "Контекст недоступен." });
      }
    }
  }
  async function invoiceAdmission(dealId: string, authCurrent: () => boolean = () => true) {
    // Invalidate the catalog opening before the first asynchronous read.
    retireInvoice();
    const boundary = invoiceBoundary.current;
    const ticket = ++epoch.current; openingRef.current = null; setOpening(null); setAttempt(null);
    const context = await verify(dealId, ticket, authCurrent), targetScope = catalogWorkflowScope(context);
    const valid = () => authCurrent() && live.current && ticket === epoch.current && routeRef.current === dealId && boundary === invoiceBoundary.current;
    if (!valid()) throw new Error("Контекст изменился.");
    const prior = selectedRef.current;
    if (prior && prior.deal_id === Number(dealId) && catalogWorkflowKey(prior) !== catalogWorkflowKey(context))
      throw new Error("Пользователь или контекст сделки изменился. Откройте подбор заново.");
    if (pickerRef.current.catalogRowsForOwner(catalogWorkflowKey(context)).length)
      throw new InvoiceCatalogAdmissionError("Цена и партии требуют подтверждения. Откройте подбор товара со склада.", valid);
    const records = readCatalogV2Pending(targetScope);
    const currency = readCatalogCurrencyV2Evidence(targetScope);
    if (currency.legacyConflict || currency.evidence && currency.evidence.phase !== "finished"
      || records.some(value => value.phase !== "settled"))
      throw new InvoiceCatalogAdmissionError("Есть сохранённый запрос. Сначала выполните сверку в подборе.", valid);
    for (const record of records) {
      if (JSON.stringify(record.identity) !== JSON.stringify(context.deal_identity)) throw new Error("Контекст исходной записи изменился.");
      const receipt = await reconcileCatalogV2Receipt(record.command, valid);
      if (!valid()) throw new Error("Контекст изменился.");
      const items = await fetchDealItemsStrict(Number(dealId));
      if (!valid()) throw new Error("Контекст изменился.");
      const item = items.find(value => value.id === receipt.original_result.id);
      if (!item || !catalogItemMatchesReceipt(item, receipt)) throw new Error("Сохранённая позиция изменилась. Проверьте состав сделки.");
    }
    if (!valid()) throw new Error("Контекст изменился.");
    return { valid, context };
  }
  async function admitInvoice(dealId: string) { return (await invoiceAdmission(dealId)).valid; }
  async function admitOwnedInvoice(dealId: string) {
    // Bind the owner session synchronously, before any organization/context reads.
    const capturedGeneration = captureAuthGeneration();
    if (!capturedGeneration) {
      retireInvoice();
      throw new Error("Сохранение счёта заблокировано: поколение сессии не подтверждено.");
    }
    let generationMatches = true;
    let lease: InvoiceOwnerLease | null = null;
    const authCurrent = () => {
      if (!generationMatches) return false;
      if (captureAuthGeneration() !== capturedGeneration) {
        generationMatches = false;
        if (lease) invalidateInvoiceOwnerLease(lease);
        return false;
      }
      return true;
    };
    const admission = await invoiceAdmission(dealId, authCurrent);
    if (!admission.valid() || !authCurrent()) throw new Error("Контекст или сессия изменились.");
    lease = createInvoiceOwnerLease(admission.context, admission.valid, invoiceWitness);
    invoiceLease.current = lease; return lease;
  }
  useEffect(() => {
    live.current = true;
    const invalidate = () => {
      retireInvoice();
      const dealId = openingRef.current?.dealId;
      if (dealId) void open(dealId);
      else { epoch.current += 1; openingRef.current = null; setAttempt(null); }
    };
    const storage = (event: StorageEvent) => { if (event.key === INSTALLATION_STORAGE_KEY) invalidate(); };
    const visible = () => { if (document.visibilityState === "visible") invalidate(); else retireInvoice(); };
    window.addEventListener("focus", invalidate); window.addEventListener(INSTALLATION_CHANGED, invalidate);
    window.addEventListener("blur", retireInvoice); window.addEventListener("pagehide", retireInvoice);
    window.addEventListener("storage", storage); document.addEventListener("visibilitychange", visible);
    return () => {
      retireInvoice(); live.current = false; epoch.current += 1; openingRef.current = null;
      window.removeEventListener("focus", invalidate); window.removeEventListener(INSTALLATION_CHANGED, invalidate);
      window.removeEventListener("blur", retireInvoice); window.removeEventListener("pagehide", retireInvoice);
      window.removeEventListener("storage", storage); document.removeEventListener("visibilitychange", visible);
    };
    // The callbacks read live refs and do not capture a particular deal.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  const currentAttempt = attempt?.dealId === route ? attempt : null;
  return <Context.Provider value={{ picker, opening: activeOpening,
    loading: currentAttempt?.error === null, error: currentAttempt?.error ?? null,
    open, close, isCurrent: current, admitInvoice, admitOwnedInvoice }}>{children}</Context.Provider>;
}
