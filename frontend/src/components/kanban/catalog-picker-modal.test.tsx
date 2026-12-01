import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useEffect, useRef, useState } from "react";
import userEvent from "@testing-library/user-event";
import { PICKER_COLUMNS_KEY } from "@/lib/catalog-picker-table";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CatalogPickerModal, catalogRepeatSettledRows } from "./catalog-picker-modal";
import { prepareCatalogRepeatRows, useProductPicker, type CallPickerBinding, type CatalogPickerOriginDraft, type ProductPickerState } from "./product-picker";
import * as api from "@/lib/api";
import * as originApi from "@/lib/catalog-origin-api";
import * as catalogItemApi from "@/lib/deal-item-catalog-api";
import * as priceApi from "@/lib/catalog-price-api";
import * as callCreationApi from "@/lib/call-deal-creation-api";
import type { CatalogOriginFacts, DealItemOriginSelectionInput, OriginChoice } from "@/lib/catalog-origin-api";
import type { FrozenCatalogCombinedAddCommand, FrozenCatalogOriginAddCommand } from "@/lib/deal-item-catalog-api";
import { fetchInstanceOrganization } from "@/lib/instance-organization";

vi.mock("@/lib/api", () => ({
  fetchSkuCatalog: vi.fn(),
  fetchStock: vi.fn(), addDealItem: vi.fn(), createPriceQuote: vi.fn(),
  fetchLastOrder: vi.fn(), issueDocument: vi.fn(), updateDeal: vi.fn(), requestApproval: vi.fn(),
}));
vi.mock("@/lib/catalog-origin-api", async (importOriginal) => {
  const read = vi.fn();
  const readV2 = vi.fn((...args: unknown[]) => read(...args));
  return { ...(await importOriginal<typeof import("@/lib/catalog-origin-api")>()),
    fetchCatalogOriginChoices: read, fetchCatalogOriginChoicesV2: readV2 };
});
vi.mock("@/lib/deal-item-catalog-api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/deal-item-catalog-api")>()),
  addOriginDealItem: vi.fn(), fetchDealItemsStrict: vi.fn(), getCatalogDealItemReceipt: vi.fn(),
  addCombinedCatalogOriginDealItem: vi.fn(), reconcileCombinedCatalogOriginReceipt: vi.fn(),
  fetchCatalogRepeatContext: vi.fn(),
}));
vi.mock("@/lib/catalog-price-api", async importOriginal => ({
  ...(await importOriginal<typeof import("@/lib/catalog-price-api")>()),
  fetchDealCatalogPriceContext: vi.fn(), prepareCatalogAddFromCurrentPrice: vi.fn(), updateDealCatalogPriceCurrency: vi.fn(),
}));
vi.mock("@/lib/instance-organization", () => ({ fetchInstanceOrganization: vi.fn() }));
vi.mock("./currency-context", () => ({
  useCurrency: () => ({ fmt: (price: number) => `${price.toFixed(2)} BYN` }),
}));

const sku = { id: 1, code: "A1", title: "Товар А", unit: "шт" };
const stock = { sku_code: "A1", warehouse: "Основной", qty_available: 10, qty_reserved: 0, qty_forecast: 0, price: 150 };
const warehouse = { id: 1, name: "Основной", title: "Основной", is_active: true };
const secondWarehouse = { id: 2, name: "Дополнительный", title: "Дополнительный", is_active: true };
const nativeOrg = { id: 1, name: "Учебная организация", unp: "999000301", revision: 1 };

function mockCatalog(items: typeof sku[], options: { unavailable?: boolean; unknown?: boolean; basis?: string; warehouses?: typeof warehouse[]; outOfStockIds?: number[] } = {}) {
  const validItems = items.filter((item) => item.unit.trim().length > 0);
  vi.mocked(api.fetchSkuCatalog).mockResolvedValue({
    items: validItems,
    unitlessCount: items.length - validItems.length,
  });
  vi.stubGlobal("fetch", vi.fn((input: string, init?: RequestInit) => {
    if (!input.includes("/catalog-availability")) return Promise.resolve({ ok: true, status: 200, json: async () => items });
    const request = JSON.parse(String(init?.body));
    if (options.unavailable) return Promise.resolve({ ok: false, status: 503, json: async () => ({}) });
    const selected = request.warehouse;
    const rows = selected && !options.unknown ? request.sku_ids.filter((id: number) => items.some((item) => item.id === id)).map((id: number) => {
      const item = items.find((entry) => entry.id === id)!;
      if (options.outOfStockIds?.includes(id)) return { sku_id: id, sku_code: item.code, warehouse: selected.name,
        physical: "0.00", reserved: "0.00", free: "0.00" };
      return { sku_id: id, sku_code: item.code, warehouse: selected.name,
        physical: "10.00", reserved: "2.00", free: "8.00" };
    }) : [];
    return Promise.resolve({ ok: true, status: 200, json: async () => ({
      organization: { id: 1, name: "Учебная организация", unp: "999000301", revision: 1 },
      warehouses: { items: options.warehouses ?? [warehouse], truncated: false }, selected_warehouse: selected,
      availability: selected ? { organization_id: 1, source: "wms_physical", rows,
        basis_by_warehouse: { [selected.name]: { version: options.basis ?? "v1", cutoff: null } } } : null,
    }) });
  }));
}

function Harness({ catalogV2, dealId = "1", draftOnly = false, draftOwner = "lead:1", modalOpen = true, initialQty, initialQuantities, onClose = vi.fn(), onCommitted = vi.fn(), onItemsCommitted = vi.fn(), onState }: {
  catalogV2?: import("./product-picker").CatalogV2PickerBinding; dealId?: string; draftOnly?: boolean; draftOwner?: string; modalOpen?: boolean; initialQty?: number; initialQuantities?: number[]; onClose?: () => void; onCommitted?: () => void; onItemsCommitted?: (dealId: string) => void;
  onState?: (picker: ProductPickerState) => void;
}) {
  const picker = useProductPicker(true, draftOnly ? draftOwner : dealId, undefined, catalogV2);
  const seeded = useRef(false);
  useEffect(() => {
    if (!seeded.current && (initialQty !== undefined || initialQuantities?.length)) {
      seeded.current = true;
      for (const qty of initialQuantities ?? [initialQty!]) picker.addSkuWithQty(sku, qty);
    }
  }, [initialQty, initialQuantities, picker.addSkuWithQty]);
  useEffect(() => { onState?.(picker); }, [picker, onState]);
  return modalOpen ? <CatalogPickerModal state={picker} dealId={draftOnly ? undefined : dealId} counterparty="Клиент" onClose={onClose}
    onCommitted={onCommitted} onItemsCommitted={onItemsCommitted} /> : null;
}

async function chooseWarehouse() {
  const selector = await screen.findByRole("combobox", { name: "Склад для подбора" });
  await waitFor(() => expect(within(selector).getByRole("option", { name: "Основной" })).toBeInTheDocument());
  fireEvent.change(selector, { target: { value: "1" } });
  await waitFor(() => expect(screen.queryByText("Проверяем склад…")).toBeNull());
  return selector;
}

function choice(source_movement_id: number, receipt_line_id: number, free: string): OriginChoice {
  return {
    source_movement_id, receipt_line_id, free,
    receipt_id: source_movement_id + 1000,
    receipt_number: `RC-${source_movement_id}`,
    batch_ref: null,
    qc_decided_at: null,
  };
}

function originFacts(choices: OriginChoice[], selected = warehouse): CatalogOriginFacts {
  return {
    organizationId: 1,
    installationRevision: 1,
    skuId: sku.id,
    skuCode: sku.code,
    warehouse: { id: selected.id, name: selected.name, title: selected.title },
    policy: "receipt_bound_v1",
    certified: true,
    digest: "e".repeat(64),
    choices,
  };
}

function savedOriginAck(command: FrozenCatalogOriginAddCommand) {
  const body = JSON.parse(command.bodyJson) as { origin_selection: DealItemOriginSelectionInput };
  const group = body.origin_selection.warehouses[0];
  const selectedPairs = new Set(group.origin_slices.map((slice: { source_movement_id: number; receipt_line_id: number }) =>
    `${slice.source_movement_id}:${slice.receipt_line_id}`));
  const metadata_rows = command.proof.source.choices.filter(choice =>
    selectedPairs.has(`${choice.source_movement_id}:${choice.receipt_line_id}`)).map(choice => ({
    source_movement_id: choice.source_movement_id, receipt_line_id: choice.receipt_line_id,
    receipt_id: choice.receipt_id, receipt_number: choice.receipt_number,
    batch_ref: choice.batch_ref, qc_decided_at: choice.qc_decided_at,
  }));
  const snapshot = {
    schema_version: 1,
    organization_id: command.proof.organization_id,
    installation_revision: command.proof.installation_revision,
    sku_id: command.proof.sku_id,
    sku_code: command.proof.sku_code,
    qty: command.proof.qty,
    warehouses: [{ ...group, metadata_rows }],
  };
  const selection = { state: "selected" as const, selection_digest: "f".repeat(64), snapshot };
  const original_result = {
    id: 77, sku_id: command.proof.sku_id, code: command.proof.sku_code,
    title: sku.title, unit: sku.unit, qty: Number(command.proof.qty),
    unit_price: command.proof.unit_price, last_price: null, min_price: null,
    original_edit_token: "a".repeat(64), origin_selection: selection,
  };
  const { original_edit_token, ...item } = original_result;
  return {
    acknowledgement: { result_kind: "original_write_acknowledgement" as const, original_result },
    currentItem: { ...item, edit_token: original_edit_token },
  };
}

function savedOriginReceipt(command: FrozenCatalogOriginAddCommand) {
  const saved = savedOriginAck(command);
  const original = { ...saved.acknowledgement.original_result } as Record<string, unknown>;
  delete original.original_edit_token;
  return { deal_id: command.dealId, request_key: command.requestKey, status: "recorded",
    result_kind: "historical_original", original_result: original };
}

async function addFiveUnitRow() {
  await chooseWarehouse();
  fireEvent.click(await screen.findByText(sku.title));
  fireEvent.change(screen.getByLabelText("Количество товара"), { target: { value: "5" } });
  fireEvent.click(screen.getByRole("button", { name: "Добавить в подбор" }));
  await screen.findByRole("button", { name: "Партии" });
}

const contextFixture = (dealId = 1): priceApi.DealCatalogPriceContext => ({
  deal_id: dealId, organization_id: 1, installation_revision: 1,
  catalog_price_currency: null, organization_default_currency: "EUR", organization_default_revision: 1,
  currency: "EUR", currency_source: "organization", currency_active: true,
  available_currencies: [{ code: "EUR", title: "Euro" }, { code: "USD", title: "US dollar" }],
  as_of: "2026-11-07", edit_token: "a".repeat(64),
});

function preparedPrice(input: priceApi.CatalogPriceAddInput): Extract<priceApi.CatalogPriceAddPreparation, { status: "ready" }> {
  const capture: priceApi.CatalogPriceAddCapture = { organization_id: input.organizationId, sku_id: input.skuId,
    currency: input.currency, as_of: input.asOf, expected_installation_revision: input.expectedInstallationRevision,
    selection: { version_id: 9, content_digest: "b".repeat(64), selected_on: input.asOf, currency: input.currency },
    version: { id: 9, organization_id: input.organizationId, sku_id: input.skuId, currency: input.currency,
      revision: 1, effective_from: "2026-11-01", state: "active", gross_unit: "120.00", vat_rate: "20.00",
      vat_basis: "included", source_evidence: "Synthetic price", actor: "fixture", content_digest: "b".repeat(64) } };
  return { status: "ready", capture, command: catalogItemApi.freezeCatalogAddCommand(input.dealId, {
    sku_id: input.skuId, qty: input.qty, request_key: input.requestKey,
    catalog_context: { organization_id: input.organizationId, installation_revision: input.expectedInstallationRevision },
    catalog_price_selection: capture.selection,
  }) };
}

interface SavedCombinedFixture {
  acknowledgement: catalogItemApi.DealItemCatalogMutationAcknowledgement;
  current: api.DealItemFull;
  currentItem: api.DealItemFull;
  receipt: catalogItemApi.HistoricalDealItemReceipt;
}
function savedCombined(command: FrozenCatalogCombinedAddCommand): SavedCombinedFixture {
  const body = JSON.parse(command.bodyJson);
  const source = command.proof.origin.source;
  const originCommand = catalogItemApi.freezeCatalogOriginAddCommand(command.dealId, {
    sku_id: body.sku_id, qty: body.qty, request_key: command.requestKey,
    catalog_context: body.catalog_context, origin_selection: body.origin_selection,
  }, source);
  const origin = savedOriginAck(originCommand);
  const version = command.proof.priceCapture.version;
  const catalog_price: api.DealItemCatalogPrice = {
    version_id: version.id, content_digest: version.content_digest, revision: version.revision,
    organization_id: version.organization_id, sku_id: version.sku_id, currency: version.currency,
    effective_from: version.effective_from, selected_on: command.proof.priceCapture.as_of, state: "active",
    gross_unit: "120.00", vat_rate: "20.00", vat_basis: "included", source_evidence: version.source_evidence,
    algorithm: "gross_net_first_half_up_v1", net: (Number(body.qty) * 100).toFixed(2),
    tax: (Number(body.qty) * 20).toFixed(2), total: (Number(body.qty) * 120).toFixed(2),
  };
  const original = { ...origin.acknowledgement.original_result, id: 1000 + savedCommands.size, catalog_price };
  const { original_edit_token, ...historical } = original;
  const saved: SavedCombinedFixture = { acknowledgement: { result_kind: "original_write_acknowledgement" as const, original_result: original },
    current: { ...historical, edit_token: original_edit_token },
    currentItem: { ...historical, edit_token: original_edit_token },
    receipt: { deal_id: command.dealId, request_key: command.requestKey, status: "recorded" as const,
      result_kind: "historical_original" as const, original_result: historical } };
  savedCommands.set(command.requestKey, saved);
  return saved;
}
const savedCommands = new Map<string, SavedCombinedFixture>();

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}

async function confirmPricesAndOrigins() {
  await waitFor(() => expect(screen.queryByText("Проверяем условия сделки…")).toBeNull());
  const prices = screen.getAllByRole("button", { name: "Проверить и подтвердить цену" });
  for (const button of prices) {
    await waitFor(() => expect(button).toBeEnabled());
    await act(async () => { fireEvent.click(button); });
  }
  for (const button of screen.getAllByRole("button", { name: "Партии" })) {
    fireEvent.click(button);
    const confirm = await screen.findByRole("button", { name: "Подтвердить распределение" });
    await waitFor(() => expect(confirm).toBeEnabled());
    fireEvent.click(confirm);
    await within(button.parentElement!).findByText(/^Распределение проверено для /);
    fireEvent.click(screen.getByRole("button", { name: "Скрыть партии" }));
  }
}

async function confirmPrices() {
  await waitFor(() => expect(screen.queryByText("Проверяем условия сделки…")).toBeNull());
  for (const button of screen.getAllByRole("button", { name: "Проверить и подтвердить цену" }))
    await act(async () => { fireEvent.click(button); });
}

async function renderConfirmed(initialQty = 1, props: { onClose?: () => void; onCommitted?: () => void } = {}) {
  const view = render(<Harness dealId="1" initialQty={initialQty} {...props} />);
  await chooseWarehouse();
  await confirmPricesAndOrigins();
  return view;
}

async function renderTwoRowsWithManualLots() {
  vi.mocked(originApi.fetchCatalogOriginChoices).mockResolvedValue(originFacts([
    choice(101, 201, "6.00"), choice(102, 202, "6.00"),
  ]));
  let latest!: ProductPickerState;
  render(<Harness initialQuantities={[2, 3]} onState={picker => { latest = picker; }} />);
  await chooseWarehouse();
  await confirmPrices();
  for (const [index, lot, qty] of [[0, 101, "2.00"], [1, 102, "3.00"]] as const) {
    fireEvent.click(screen.getAllByRole("button", { name: "Партии" })[index]);
    const input = await screen.findByLabelText(`Количество из поступления RC-${lot}`);
    fireEvent.change(input, { target: { value: qty } });
    fireEvent.click(screen.getByRole("button", { name: "Подтвердить распределение" }));
    fireEvent.click(screen.getByRole("button", { name: "Скрыть партии" }));
  }
  await waitFor(() => expect(latest.rows.map(row => latest.catalogDraft!.rows[row.rowKey!]!.originsConfirmed))
    .toEqual([true, true]));
  const table = screen.getByRole("table", { name: "Товары по складам" });
  const priceCell = within(within(table).getByTitle(sku.title).closest("tr")!).getAllByRole("cell")[5];
  await waitFor(() => expect(priceCell).toHaveTextContent("120.00 EUR"));
  return { getLatest: () => latest, priceCell };
}

function expectTwoManualOrigins(latest: ProductPickerState) {
  const drafts = latest.rows.map(row => latest.catalogDraft!.rows[row.rowKey!]!);
  expect(drafts.map(draft => draft.allocations)).toEqual([{ "101": "2.00" }, { "102": "3.00" }]);
  expect(drafts.map(draft => draft.originsConfirmed)).toEqual([true, true]);
  expect(drafts.map(draft => draft.originDraft?.manualEdited)).toEqual([true, true]);
  expect(drafts.every(draft => Boolean(draft.originDraft?.confirmed && draft.originSelection))).toBe(true);
}

function expectNoPickerWrites() {
  expect(api.addDealItem).not.toHaveBeenCalled();
  expect(api.createPriceQuote).not.toHaveBeenCalled();
  expect(api.issueDocument).not.toHaveBeenCalled();
  expect(api.updateDeal).not.toHaveBeenCalled();
  expect(api.requestApproval).not.toHaveBeenCalled();
  expect(catalogItemApi.addOriginDealItem).not.toHaveBeenCalled();
  expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
  expect(priceApi.updateDealCatalogPriceCurrency).not.toHaveBeenCalled();
}

function seedLegacyPending(rowKey: string | null = null, unitPrice?: number, dealId = 1) {
  const facts = originFacts([choice(102, 202, "6.00")]);
  const command = catalogItemApi.freezeCatalogOriginAddCommand(dealId, { sku_id: 1, qty: "5.00",
    request_key: "123e4567-e89b-42d3-a456-426614174000",
    catalog_context: { organization_id: 1, installation_revision: 1 },
    origin_selection: originApi.buildOriginSelectionInput(facts, "5.00", { "102": "5.00" }),
    ...(unitPrice === undefined ? {} : { unit_price: unitPrice }),
  }, facts);
  const key = `crm.catalog-origin-add-v1:${dealId}:1`;
  const raw = JSON.stringify(rowKey === null ? command : { row_key: rowKey, command });
  sessionStorage.setItem(key, raw);
  const saved = savedOriginAck(command);
  vi.mocked(catalogItemApi.getCatalogDealItemReceipt).mockResolvedValue(savedOriginReceipt(command) as never);
  vi.mocked(catalogItemApi.fetchDealItemsStrict).mockResolvedValue([saved.currentItem as never]);
  return { command, key, raw, saved };
}

beforeEach(() => {
  vi.resetAllMocks();
  for (const key of Object.keys(sessionStorage)) if (/^crm\.catalog-(origin-add-v1|combined-add-v2|currency-cas-v1|settled-v1):/.test(key)) sessionStorage.removeItem(key);
  savedCommands.clear();
  const layout = new Map<string, string>();
  vi.stubGlobal("localStorage", { getItem: vi.fn((key: string) => layout.get(key) ?? null), setItem: vi.fn((key: string, value: string) => layout.set(key, value)) });
  vi.mocked(fetchInstanceOrganization).mockResolvedValue({ id: 1, name: "Учебная организация", unp: "999000301", revision: 1 });
  mockCatalog([sku]);
  vi.mocked(api.fetchStock).mockResolvedValue([]);
  vi.mocked(api.addDealItem).mockResolvedValue(true);
  vi.mocked(api.createPriceQuote).mockResolvedValue(true);
  vi.mocked(api.requestApproval).mockResolvedValue(true);
  vi.mocked(priceApi.fetchDealCatalogPriceContext).mockImplementation(async input => contextFixture(input.dealId));
  vi.mocked(priceApi.prepareCatalogAddFromCurrentPrice).mockImplementation(async input => preparedPrice(input));
  vi.mocked(originApi.fetchCatalogOriginChoices).mockImplementation(async input => ({ ...originFacts([{ ...choice(101, 201, "100.00"), arrival_date: "2026-11-01" }]), ...input }));
  vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mockImplementation(async command => {
    const saved = savedCombined(command); savedCommands.set(command.requestKey, saved); return saved.acknowledgement;
  });
  vi.mocked(catalogItemApi.reconcileCombinedCatalogOriginReceipt).mockImplementation(async command => {
    const saved = savedCommands.get(command.requestKey);
    if (!saved) throw new catalogItemApi.DealItemCatalogApiError("receipt_not_found", 404);
    return saved.receipt;
  });
  vi.mocked(catalogItemApi.fetchDealItemsStrict).mockImplementation(async () => [...savedCommands.values()].map(saved => saved.current));
});
afterEach(() => vi.unstubAllGlobals());


describe("CatalogPickerModal — saved-call strict row handoff", () => {
  const original = { id: 42, call_id: "SYNTHETIC-42", phone_e164: null, owner_id: 7, counterparty_id: null, contact_id: null, deal_id: null };
  const creation: callCreationApi.FrozenCallCreation = { scope: { callId: 42, organizationId: 1, installationRevision: 1 },
    expectedPrincipal: "app_user:7", requestKey: "00000000-0000-0000-0000-000000000002", requestHash: "d".repeat(64),
    bodyJson: "synthetic creation evidence", originalCall: original };
  const created: callCreationApi.CallCreationContext = { version: 2, current_principal: "app_user:7", organization_id: 1,
    installation_revision: 1, state: "created", call: { ...original, deal_id: 1 }, call_token: "c".repeat(64),
    receipt: { version: 2, call_id: 42, organization_id: 1, installation_revision: 1, request_key: creation.requestKey,
      request_hash: creation.requestHash, actor: "app_user:7", created_at: "2026-11-08T10:00:00Z", original_call: original,
      original_result: { id: 1, number: "CRM-CALL-42", title: "Synthetic", counterparty: "Synthetic", counterparty_id: null,
        branch_id: null, crm_client_id: null, crm_contact_id: null, owner_id: 7, owner: "Synthetic", amount: "0.00", stage: "new", funnel: "new_clients" } } };
  const scope = { callId: 42, organizationId: 1, installationRevision: 1, principal: "app_user:7", callToken: "a".repeat(64) };
  const binding: CallPickerBinding = { status: "verified", scope, verification: 1, isCurrent: () => true };
  let latest!: ProductPickerState;
  let restore: Array<() => void>;
  function SavedHarness({ open = true }: { open?: boolean }) {
    const picker = useProductPicker(true, "call:42", binding), seeded = useRef(false);
    useEffect(() => { latest = picker; }, [picker]);
    useEffect(() => {
      if (seeded.current) return; seeded.current = true;
      picker.addSkuWithQty(sku, 2.25); picker.addSkuWithQty(sku, .5);
      const { handle } = picker.beginSavedCallCreation();
      picker.setSavedCallCreation(handle, { command: creation, phase: "dispatched" });
      picker.observeSavedCallCreation(created);
      picker.handoffSavedCallCreation(handle, created, contextFixture(), [], created.receipt!.original_result);
      picker.finishSavedCallCreation(handle);
    }, [picker]);
    return open && picker.callDraft?.targetScope ? <CatalogPickerModal state={picker} dealId="1" counterparty="Synthetic" onClose={vi.fn()} /> : null;
  }
  beforeEach(() => {
    const read = vi.spyOn(callCreationApi, "fetchCallCreationContext").mockResolvedValue(created);
    const identity = vi.spyOn(callCreationApi, "fetchCallCreatedDealIdentity").mockResolvedValue({ id: 1,
      crm_client_id: null, crm_contact_id: null, counterparty_id: null, branch_id: null, owner_id: 7 });
    restore = [() => read.mockRestore(), () => identity.mockRestore()];
  });
  afterEach(() => { for (const undo of restore) undo(); });
  async function openConfirmed() {
    const view = render(<SavedHarness />); await chooseWarehouse(); await confirmPricesAndOrigins(); return view;
  }
  async function readyRecoveryButton() {
    await waitFor(() => {
      expect(screen.queryByText("Проверяем условия сделки…")).toBeNull();
      expect(screen.queryByText("Проверяем склад…")).toBeNull();
      for (const button of screen.getAllByRole("button", { name: "Сверить исходные запросы" })) expect(button).toBeEnabled();
    });
    return screen.getAllByRole("button", { name: "Сверить исходные запросы" })[0];
  }
  async function unknownWithAvailableReceipt() {
    const view = await openConfirmed(), rows = latest.rows;
    vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mockImplementationOnce(async command => {
      throw new catalogItemApi.SavedCallItemWriteError(false, 503, command.requestKey);
    });
    await act(async () => fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]));
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).toHaveBeenCalledTimes(1);
    const command = vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mock.calls[0][0];
    const entry = catalogItemApi.readCatalogRecords("1").pending[0], saved = savedCombined(command);
    saved.receipt = { ...saved.receipt, version: 1, request_hash: await catalogItemApi.savedCallCommandRequestHash(command) };
    return { view, rows, command, entry };
  }
  it("writes two same-SKU fractions with independent exact call-bound pending and strict receipts", async () => {
    await openConfirmed(); const keys = latest.rows.map(row => row.rowKey);
    vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mockImplementation(async command => {
      expect(command.endpoint).toBe("/api/sales/deals/1/items/from-saved-call");
      expect(catalogItemApi.savedCallContextForCommand(command)).toMatchObject({ call_id: 42, call_token: created.call_token,
        creation_request_key: creation.requestKey, creation_request_hash: creation.requestHash, expected_principal: "app_user:7" });
      expect(command.requestKey).not.toBe(creation.requestKey);
      const entry = catalogItemApi.readCatalogRecords("1").pending.find(row => row.command.requestKey === command.requestKey)!;
      expect(entry.command.bodyJson).toBe(command.bodyJson); expect(keys).toContain(entry.rowKey);
      return savedCombined(command).acknowledgement;
    });
    await act(async () => fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]));
    const commands = vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mock.calls.map(([command]) => command);
    expect(commands).toHaveLength(2); expect(new Set(commands.map(command => command.requestKey)).size).toBe(2);
    expect(commands.map(command => JSON.parse(command.bodyJson).qty)).toEqual(["2.25", "0.50"]);
    expect(latest.rows).toEqual([]); expect(catalogItemApi.readCatalogRecords("1").settlements).toHaveLength(2);
    expect(api.addDealItem).not.toHaveBeenCalled(); expect(catalogItemApi.addOriginDealItem).not.toHaveBeenCalled();
    expect(api.issueDocument).not.toHaveBeenCalled();
  });
  it.each([408, 503])("keeps a partial same-SKU %s outcome and offers working GET-only recovery", async status => {
    const view = await openConfirmed(), keys = latest.rows.map(row => row.rowKey);
    vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mockImplementationOnce(async command => savedCombined(command).acknowledgement)
      .mockImplementationOnce(async command => { throw new catalogItemApi.SavedCallItemWriteError(false, status, command.requestKey); });
    await act(async () => fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]));
    expect(latest.rows.map(row => [row.rowKey, row.qty])).toEqual([[keys[1], .5]]);
    const entry = catalogItemApi.readCatalogRecords("1").pending[0], raw = sessionStorage.getItem(entry.key);
    view.rerender(<SavedHarness open={false} />); view.rerender(<SavedHarness />);
    await screen.findByText(/Сохранено исходных запросов: 1/);
    expect(screen.queryByRole("button", { name: "Повторить сохранённые запросы" })).toBeNull();
    const recover = await readyRecoveryButton();
    const reads = vi.mocked(catalogItemApi.reconcileCombinedCatalogOriginReceipt).mock.calls.length;
    await act(async () => fireEvent.click(recover));
    expect(catalogItemApi.reconcileCombinedCatalogOriginReceipt).toHaveBeenCalledTimes(reads + 1);
    expect(catalogItemApi.reconcileCombinedCatalogOriginReceipt).toHaveBeenLastCalledWith(entry.command);
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).toHaveBeenCalledTimes(2);
    expect(sessionStorage.getItem(entry.key)).toBe(raw); expect(latest.rows[0].rowKey).toBe(keys[1]);
  });
  it("settles a newly available exact receipt after unknown POST and reopen using GET only while preserving the same-SKU sibling", async () => {
    const view = await openConfirmed(), rows = latest.rows;
    vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mockImplementationOnce(async command => {
      throw new catalogItemApi.SavedCallItemWriteError(false, 503, command.requestKey);
    });
    await act(async () => fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]));
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).toHaveBeenCalledTimes(1);
    const command = vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mock.calls[0][0];
    const entry = catalogItemApi.readCatalogRecords("1").pending[0];
    expect(entry.rowKey).toBe(rows[0].rowKey); expect(entry.command).toEqual(command);
    expect(JSON.parse(command.bodyJson).qty).toBe("2.25"); expect(latest.rows).toEqual(rows);
    const uuid = vi.spyOn(crypto, "randomUUID"); restore.push(() => uuid.mockRestore());
    view.rerender(<SavedHarness open={false} />); view.rerender(<SavedHarness />);
    await screen.findByText(/Сохранено исходных запросов: 1/);
    await waitFor(() => expect(screen.queryByText("Проверяем условия сделки…")).toBeNull());
    await waitFor(() => expect(screen.queryByText("Проверяем склад…")).toBeNull());
    expect(sessionStorage.getItem(entry.key)).toBe(entry.raw);
    expect(catalogItemApi.readCatalogRecords("1").pending[0].command.bodyJson).toBe(command.bodyJson);
    expect(screen.queryByRole("button", { name: "Повторить сохранённые запросы" })).toBeNull();
    expect(catalogItemApi.reconcileCombinedCatalogOriginReceipt).not.toHaveBeenCalled();
    // The original request becomes visible on the server; this is not another write.
    const saved = savedCombined(command);
    saved.receipt = { ...saved.receipt, version: 1, request_hash: await catalogItemApi.savedCallCommandRequestHash(command) };
    await act(async () => fireEvent.click(screen.getAllByRole("button", { name: "Сверить исходные запросы" })[0]));
    expect(catalogItemApi.reconcileCombinedCatalogOriginReceipt).toHaveBeenCalledExactlyOnceWith(command);
    expect(catalogItemApi.fetchDealItemsStrict).toHaveBeenCalledWith(1);
    expect(vi.mocked(catalogItemApi.reconcileCombinedCatalogOriginReceipt).mock.invocationCallOrder[0])
      .toBeLessThan(vi.mocked(catalogItemApi.fetchDealItemsStrict).mock.invocationCallOrder.at(-1)!);
    const records = catalogItemApi.readCatalogRecords("1");
    expect(records.pending).toEqual([]); expect(sessionStorage.getItem(entry.key)).toBeNull();
    expect(records.settlements).toHaveLength(1);
    expect(records.settlements[0]).toMatchObject({ rowKey: rows[0].rowKey, raw: entry.raw, command,
      settlementEvidence: { receipt: saved.receipt } });
    expect(latest.rows.map(row => [row.rowKey, row.skuId, row.qty, row.qtyText, row.picked]))
      .toEqual([[rows[1].rowKey, rows[1].skuId, .5, rows[1].qtyText, rows[1].picked]]);
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).toHaveBeenCalledExactlyOnceWith(command);
    expect(catalogItemApi.addOriginDealItem).not.toHaveBeenCalled(); expect(api.addDealItem).not.toHaveBeenCalled();
    expect(api.issueDocument).not.toHaveBeenCalled(); expect(uuid).not.toHaveBeenCalled();
  });
  it.each(["context", "warehouse"] as const)("disables early GET-only recovery during transient %s loading and reads once after readiness", async loading => {
    const { view, rows, command, entry } = await unknownWithAvailableReceipt();
    view.rerender(<SavedHarness open={false} />);
    const release = deferred<void>(); let held = false;
    if (loading === "context") {
      vi.mocked(priceApi.fetchDealCatalogPriceContext).mockImplementationOnce(async input => {
        held = true; await release.promise; return contextFixture(input.dealId);
      });
    } else {
      const originalFetch = vi.mocked(fetch).getMockImplementation()!;
      vi.mocked(fetch).mockImplementation(async (input, init) => {
        const response = await originalFetch(input, init);
        if (!held && String(input).includes("/catalog-availability") && JSON.parse(String(init?.body)).warehouse?.id === warehouse.id) {
          held = true; await release.promise;
        }
        return response;
      });
    }
    const uuid = vi.spyOn(crypto, "randomUUID"); restore.push(() => uuid.mockRestore());
    view.rerender(<SavedHarness />); await waitFor(() => expect(held).toBe(true));
    expect(screen.getByText(loading === "context" ? "Проверяем условия сделки…" : "Проверяем склад…")).toBeInTheDocument();
    for (const button of screen.getAllByRole("button", { name: "Сверить исходные запросы" })) {
      expect(button).toBeDisabled(); fireEvent.click(button);
    }
    expect(catalogItemApi.reconcileCombinedCatalogOriginReceipt).not.toHaveBeenCalled();
    expect(catalogItemApi.fetchDealItemsStrict).not.toHaveBeenCalled();
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).toHaveBeenCalledTimes(1);
    expect(sessionStorage.getItem(entry.key)).toBe(entry.raw); expect(latest.rows).toEqual(rows);
    await act(async () => release.resolve());
    const recover = await readyRecoveryButton();
    await act(async () => fireEvent.click(recover));
    expect(catalogItemApi.reconcileCombinedCatalogOriginReceipt).toHaveBeenCalledExactlyOnceWith(command);
    expect(catalogItemApi.fetchDealItemsStrict).toHaveBeenCalledExactlyOnceWith(1);
    expect(sessionStorage.getItem(entry.key)).toBeNull(); expect(latest.rows.map(row => row.rowKey)).toEqual([rows[1].rowKey]);
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).toHaveBeenCalledExactlyOnceWith(command);
    expect(catalogItemApi.addOriginDealItem).not.toHaveBeenCalled(); expect(api.addDealItem).not.toHaveBeenCalled();
    expect(uuid).not.toHaveBeenCalled();
  });
  it.each(["context", "warehouse"] as const)("permits historical GET-only recovery after a terminal %s error without current price or warehouse admission", async unavailable => {
    const { view, rows, command, entry } = await unknownWithAvailableReceipt();
    view.rerender(<SavedHarness open={false} />);
    if (unavailable === "context") vi.mocked(priceApi.fetchDealCatalogPriceContext).mockRejectedValueOnce(new Error("Synthetic context unavailable"));
    else {
      const originalFetch = vi.mocked(fetch).getMockImplementation()!;
      vi.mocked(fetch).mockImplementation(async (input, init) => {
        if (String(input).includes("/catalog-availability") && JSON.parse(String(init?.body)).warehouse?.id === warehouse.id)
          return new Response("{}", { status: 503 });
        return originalFetch(input, init);
      });
    }
    const uuid = vi.spyOn(crypto, "randomUUID"); restore.push(() => uuid.mockRestore());
    view.rerender(<SavedHarness />);
    await screen.findByText(unavailable === "context" ? "Synthetic context unavailable" : /Не удалось получить доступность/);
    const recover = await readyRecoveryButton();
    expect(screen.queryByRole("button", { name: "Повторить сохранённые запросы" })).toBeNull();
    expect(sessionStorage.getItem(entry.key)).toBe(entry.raw);
    await act(async () => fireEvent.click(recover));
    expect(catalogItemApi.reconcileCombinedCatalogOriginReceipt).toHaveBeenCalledExactlyOnceWith(command);
    expect(catalogItemApi.fetchDealItemsStrict).toHaveBeenCalledExactlyOnceWith(1);
    expect(sessionStorage.getItem(entry.key)).toBeNull(); expect(latest.rows.map(row => row.rowKey)).toEqual([rows[1].rowKey]);
    expect(catalogItemApi.readCatalogRecords("1").settlements).toHaveLength(1);
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).toHaveBeenCalledExactlyOnceWith(command);
    expect(catalogItemApi.addOriginDealItem).not.toHaveBeenCalled(); expect(api.addDealItem).not.toHaveBeenCalled();
    expect(uuid).not.toHaveBeenCalled();
  });
  it("reads but never retries or adopts an unbound legacy pending in the saved-call basket", async () => {
    const view = await openConfirmed(), rows = latest.rows;
    view.rerender(<SavedHarness open={false} />);
    const legacy = seedLegacyPending(rows[0].rowKey!);
    view.rerender(<SavedHarness />); await screen.findByText(/Сохранено исходных запросов: 1/);
    expect(screen.queryByRole("button", { name: "Повторить сохранённые запросы" })).toBeNull();
    const recover = await readyRecoveryButton();
    await act(async () => fireEvent.click(recover));
    expect(catalogItemApi.getCatalogDealItemReceipt).toHaveBeenCalledWith(1, legacy.command.requestKey);
    expect(latest.rows.map(row => row.rowKey)).toEqual(rows.map(row => row.rowKey));
    expect(sessionStorage.getItem(legacy.key)).toBe(legacy.raw);
    expect(catalogItemApi.addOriginDealItem).not.toHaveBeenCalled(); expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
    expect(screen.getByText(/принадлежность подбору звонка не подтверждена/)).toBeInTheDocument();
  });
  it.each(["crm_client_id", "crm_contact_id", "counterparty_id", "branch_id", "owner_id"] as const)(
    "reads a historical saved-call command with foreign %s without adopting, clearing or retrying it", async field => {
      const view = await openConfirmed(), rows = latest.rows;
      view.rerender(<SavedHarness open={false} />);
      const price = preparedPrice({ dealId: 1, organizationId: 1, expectedInstallationRevision: 1,
        skuId: sku.id, qty: "2.25", asOf: contextFixture().as_of, currency: "EUR", requestKey: "123e4567-e89b-42d3-a456-426614174000" });
      const facts = originFacts([choice(101, 201, "6.00")]);
      const command = catalogItemApi.freezeSavedCallCombinedAddCommand(1, price.capture, price.command, facts,
        originApi.buildOriginSelectionInput(facts, "2.25", { "101": "2.25" }), {
          version: 1, call_id: 42, call_token: created.call_token, creation_request_key: creation.requestKey,
          creation_request_hash: creation.requestHash, expected_principal: scope.principal,
          target: { id: 1, crm_client_id: null, crm_contact_id: null, counterparty_id: null, branch_id: null, owner_id: 7, [field]: 999 },
        });
      const saved = savedCombined(command);
      saved.receipt = { ...saved.receipt, version: 1, request_hash: await catalogItemApi.savedCallCommandRequestHash(command) };
      const key = `${catalogItemApi.COMBINED_PENDING_PREFIX}1:${rows[0].rowKey}`;
      const raw = JSON.stringify({ schema: 2, row_key: rows[0].rowKey, command }); sessionStorage.setItem(key, raw);
      expect(latest.savedCallCommandBelongs(command, "1")).toBe(false);
      view.rerender(<SavedHarness />); await screen.findByText(/Сохранено исходных запросов: 1/);
      expect(screen.queryByRole("button", { name: "Повторить сохранённые запросы" })).toBeNull();
      const recover = await readyRecoveryButton();
      const uuid = vi.spyOn(crypto, "randomUUID"); restore.push(() => uuid.mockRestore());
      await act(async () => fireEvent.click(recover));
      expect(catalogItemApi.reconcileCombinedCatalogOriginReceipt).toHaveBeenCalledWith(command);
      expect(catalogItemApi.fetchDealItemsStrict).toHaveBeenCalledWith(1);
      expect(screen.getByText(/принадлежность подбору звонка не подтверждена/)).toBeInTheDocument();
      expect(latest.rows.map(row => [row.rowKey, row.qty, row.picked])).toEqual(rows.map(row => [row.rowKey, row.qty, row.picked]));
      expect(sessionStorage.getItem(key)).toBe(raw); expect(catalogItemApi.readCatalogRecords("1").settlements).toHaveLength(1);
      expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled(); expect(catalogItemApi.addOriginDealItem).not.toHaveBeenCalled();
      expect(uuid).not.toHaveBeenCalled(); expect(api.issueDocument).not.toHaveBeenCalled();
    },
  );
});

describe("CatalogPickerModal — drawer repeat evidence", () => {
  const scope = { dealId: 5, organizationId: 1, installationRevision: 1 };
  const sources = [2, 3].map((qty, index) => ({ id: 301 + index, sku_id: sku.id, code: sku.code,
    title: sku.title, unit: sku.unit, qty, unit_price: 8, last_price: 9, min_price: 7 }));
  const envelope = { version: 1 as const, catalog_context: { organization_id: 1, installation_revision: 1 },
    target: { id: 5, crm_client_id: null, crm_contact_id: null, counterparty_id: 1, branch_id: null, owner_id: 1 },
    source: { id: 4, crm_client_id: null, crm_contact_id: null, counterparty_id: 1, branch_id: null, owner_id: 1 },
    items: sources.map(row => ({ id: row.id, deal_id: 4, sku_id: row.sku_id, code: row.code, unit: row.unit, qty: row.qty.toFixed(2) })), empty: false };
  const prepared = () => prepareCatalogRepeatRows(scope, sources, [sku], envelope);
  function seedRepeatSettlement() {
    const price = preparedPrice({ dealId: 5, organizationId: 1, expectedInstallationRevision: 1,
      skuId: 1, qty: "2.00", asOf: contextFixture(5).as_of, currency: "EUR", requestKey: "123e4567-e89b-42d3-a456-426614174000" });
    const facts = originFacts([choice(101, 201, "6.00")]);
    const command = catalogItemApi.freezeCombinedCatalogOriginAddCommand(5, price.capture, price.command, facts,
      originApi.buildOriginSelectionInput(facts, "2.00", { "101": "2.00" }), prepared()[0].repeatContext);
    const saved = savedCombined(command), original = saved.receipt.original_result;
    const rowKey = prepared()[0].rowKey!, key = `crm.catalog-settled-v1:5:1:1:${command.requestKey}`;
    const record = { schema: 1, pending_key: `crm.catalog-combined-add-v2:5:${rowKey}`,
      pending_raw: JSON.stringify({ schema: 2, row_key: rowKey, command }), receipt: saved.receipt,
      current_facts: [original.id, original.sku_id, original.code, originApi.quantityText(originApi.quantityCents(String(original.qty))),
        original.unit_price ?? null, original.catalog_price ?? null, original.origin_selection ?? null] };
    sessionStorage.setItem(key, JSON.stringify(record));
    return { key, command, saved, record, rowKey };
  }
  function RepeatHarness({ onState }: { onState: (state: ProductPickerState) => void }) {
    const picker = useProductPicker(true, "5");
    const [open, setOpen] = useState(false);
    useEffect(() => { onState(picker); }, [picker, onState]);
    return <><button onClick={async () => {
      const valid = picker.captureCatalogRepeatGuard("5");
      const settled = await catalogRepeatSettledRows(scope, prepared(), valid);
      picker.importCatalogRepeat(scope, contextFixture(5), sources, [sku], settled, valid, envelope);
      setOpen(true);
    }}>Load repeat draft</button>{open && <CatalogPickerModal state={picker} dealId="5" onClose={() => setOpen(false)} />}</>;
  }

  it("uses the same bound import from the modal repeat button with exact fractional quantities", async () => {
    vi.mocked(catalogItemApi.fetchCatalogRepeatContext).mockResolvedValue({ ...envelope,
      items: envelope.items.map((item, index) => ({ ...item, qty: index ? "0.50" : "2.25" })) });
    let latest!: ProductPickerState;
    render(<Harness dealId="5" onState={picker => { latest = picker; }} />);
    await screen.findByRole("combobox", { name: "Склад для подбора" });
    await waitFor(() => expect(latest.catalogDraft?.context?.deal_id).toBe(5));
    await waitFor(() => expect(screen.queryByText("Проверяем условия сделки…")).toBeNull());
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Прошлый заказ" })));
    await waitFor(() => expect(latest.rows).toHaveLength(2));
    expect(latest.rows.map(row => [row.qty, row.repeatContext?.source_item.id])).toEqual([[2.25, 301], [0.5, 302]]);
    expect(catalogItemApi.fetchCatalogRepeatContext).toHaveBeenCalledTimes(2);
    expect(api.fetchLastOrder).not.toHaveBeenCalled(); expect(api.addDealItem).not.toHaveBeenCalled();
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
  });

  it("rejects a stored repeat rowKey that names a different source than its frozen body", async () => {
    const { key, record } = seedRepeatSettlement();
    const pending = JSON.parse(record.pending_raw);
    pending.row_key = prepared()[1].rowKey;
    record.pending_raw = JSON.stringify(pending); record.pending_key = `crm.catalog-combined-add-v2:5:${pending.row_key}`;
    sessionStorage.setItem(key, JSON.stringify(record)); const raw = sessionStorage.getItem(key);
    await expect(catalogRepeatSettledRows(scope, prepared(), () => true)).rejects.toThrow();
    expect(sessionStorage.getItem(key)).toBe(raw);
    expect(catalogItemApi.reconcileCombinedCatalogOriginReceipt).not.toHaveBeenCalled();
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
  });

  it.each(["legacy pending", "unknown CAS", "corrupt pending"])("blocks repeat on %s and preserves the original evidence", async (kind) => {
    if (kind === "legacy pending") seedLegacyPending(null, undefined, 5);
    else if (kind === "unknown CAS") sessionStorage.setItem("crm.catalog-currency-cas-v1:5", JSON.stringify({
      dealId: 5, scope, currency: "USD", expectedEditToken: "a".repeat(64),
    }));
    else sessionStorage.setItem("crm.catalog-combined-add-v2:5:broken", "{");
    const before = Object.fromEntries(Object.keys(sessionStorage).map(key => [key, sessionStorage.getItem(key)]));
    await expect(catalogRepeatSettledRows(scope, prepared(), () => true)).rejects.toThrow();
    expect(Object.fromEntries(Object.keys(sessionStorage).map(key => [key, sessionStorage.getItem(key)]))).toEqual(before);
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
  });

  it("fails closed on an actual session storage read exception", async () => {
    const prototype = Object.getPrototypeOf(sessionStorage) as Storage;
    const get = vi.spyOn(prototype, "getItem").mockImplementation(() => { throw new Error("read denied"); });
    try {
      await expect(catalogRepeatSettledRows(scope, prepared(), () => true)).rejects.toThrow();
      expect(get.mock.results.some(result => result.type === "throw")).toBe(true);
    } finally { get.mockRestore(); }
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
  });

  it("excludes an accepted source only after fresh strict receipt and current item reads", async () => {
    const { key, command, rowKey } = seedRepeatSettlement(), raw = sessionStorage.getItem(key);
    await expect(catalogRepeatSettledRows(scope, prepared(), () => true)).resolves.toEqual([rowKey]);
    expect(catalogItemApi.reconcileCombinedCatalogOriginReceipt).toHaveBeenCalledWith(command);
    expect(catalogItemApi.fetchDealItemsStrict).toHaveBeenCalledWith(5);
    expect(vi.mocked(catalogItemApi.reconcileCombinedCatalogOriginReceipt).mock.invocationCallOrder[0])
      .toBeLessThan(vi.mocked(catalogItemApi.fetchDealItemsStrict).mock.invocationCallOrder[0]);
    expect(sessionStorage.getItem(key)).toBe(raw);
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
  });

  it.each(["changed current item", "deleted current item", "receipt error", "current read error", "self-consistent wrong receipt"])(
    "rejects repeat settlement on %s without changing basket or evidence", async kind => {
      const { key, saved, record } = seedRepeatSettlement(), rows = prepared();
      if (kind === "changed current item") vi.mocked(catalogItemApi.fetchDealItemsStrict).mockResolvedValue([{ ...saved.current, qty: 4 }]);
      else if (kind === "deleted current item") vi.mocked(catalogItemApi.fetchDealItemsStrict).mockResolvedValue([]);
      else if (kind === "receipt error") vi.mocked(catalogItemApi.reconcileCombinedCatalogOriginReceipt).mockRejectedValue(new Error("receipt unavailable"));
      else if (kind === "current read error") vi.mocked(catalogItemApi.fetchDealItemsStrict).mockRejectedValue(new Error("items unavailable"));
      else {
        const wrong = structuredClone(record);
        wrong.receipt.original_result.id += 100;
        wrong.current_facts[0] = wrong.receipt.original_result.id;
        sessionStorage.setItem(key, JSON.stringify(wrong));
      }
      const raw = sessionStorage.getItem(key), beforeRows = structuredClone(rows);
      await expect(catalogRepeatSettledRows(scope, rows, () => true)).rejects.toThrow();
      expect(rows).toEqual(beforeRows); expect(sessionStorage.getItem(key)).toBe(raw);
      expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled(); expect(api.addDealItem).not.toHaveBeenCalled();
    },
  );

  it("rejects a stale repeat owner after the receipt await before reading or excluding current rows", async () => {
    const { key, saved } = seedRepeatSettlement(), raw = sessionStorage.getItem(key);
    const pending = deferred<catalogItemApi.HistoricalDealItemReceipt>();
    vi.mocked(catalogItemApi.reconcileCombinedCatalogOriginReceipt).mockReturnValueOnce(pending.promise);
    let valid = true;
    const result = catalogRepeatSettledRows(scope, prepared(), () => valid);
    const rejection = expect(result).rejects.toThrow("Контекст повтора заказа изменился.");
    valid = false; pending.resolve(saved.receipt); await rejection;
    expect(catalogItemApi.fetchDealItemsStrict).not.toHaveBeenCalled(); expect(sessionStorage.getItem(key)).toBe(raw);
  });

  it("keeps partial same-SKU success settled across reload and imports only the remaining source", async () => {
    let latest!: ProductPickerState;
    const add = vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem)
      .mockImplementationOnce(async command => savedCombined(command).acknowledgement)
      .mockRejectedValueOnce(new catalogItemApi.DealItemCatalogApiError("validation", 422));
    const view = render(<RepeatHarness onState={picker => { latest = picker; }} />);
    fireEvent.click(screen.getByRole("button", { name: "Load repeat draft" }));
    await chooseWarehouse(); await confirmPricesAndOrigins();
    const [first, sibling] = latest.rows;
    await act(async () => fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]));
    expect(add).toHaveBeenCalledTimes(2); expect(latest.rows).toEqual([sibling]);
    await expect(catalogRepeatSettledRows(scope, prepared(), () => true)).resolves.toEqual([first.rowKey]);
    const receiptKey = `crm.catalog-settled-v1:5:1:1:${add.mock.calls[0][0].requestKey}`;
    const evidence = sessionStorage.getItem(receiptKey);
    expect(evidence).not.toBeNull();
    await expect(catalogRepeatSettledRows(scope, [{ ...first, code: "OTHER" }], () => true)).rejects.toThrow();
    const changedInstallation = { ...scope, installationRevision: 2 };
    await expect(catalogRepeatSettledRows(changedInstallation, prepareCatalogRepeatRows(changedInstallation, sources, [sku]), () => true)).rejects.toThrow();
    view.unmount();
    render(<RepeatHarness onState={picker => { latest = picker; }} />);
    fireEvent.click(screen.getByRole("button", { name: "Load repeat draft" }));
    await chooseWarehouse();
    expect(latest.rows).toHaveLength(1);
    expect(latest.rows[0]).toMatchObject({ rowKey: sibling.rowKey, repeatSourceItemId: 302, qty: 3 });
    expect(add).toHaveBeenCalledTimes(2); expect(sessionStorage.getItem(receiptKey)).toBe(evidence);
    await confirmPricesAndOrigins();
    await act(async () => fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]));
    expect(add).toHaveBeenCalledTimes(3); expect(latest.rows).toEqual([]);
    expect(add.mock.calls.filter(([command]) => command.requestKey === add.mock.calls[0][0].requestKey)).toHaveLength(1);
    expect(api.addDealItem).not.toHaveBeenCalled(); expect(api.createPriceQuote).not.toHaveBeenCalled();
  });

  it("reconciles a repeated source edited from 2 to 5 after partial same-SKU success and reload", async () => {
    let latest!: ProductPickerState;
    const add = vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem)
      .mockImplementationOnce(async command => savedCombined(command).acknowledgement)
      .mockRejectedValueOnce(new catalogItemApi.DealItemCatalogApiError("validation", 422));
    const view = render(<RepeatHarness onState={picker => { latest = picker; }} />);
    fireEvent.click(screen.getByRole("button", { name: "Load repeat draft" }));
    await chooseWarehouse();
    const sourceKey = latest.rows[0].rowKey;
    expect(latest.rows.map(row => row.qty)).toEqual([2, 3]);
    fireEvent.click(screen.getAllByTitle("Изменить количество/цену")[0]);
    fireEvent.change(screen.getByLabelText("Количество товара"), { target: { value: "5" } });
    fireEvent.click(screen.getByRole("button", { name: "Сохранить в подборе" }));
    await waitFor(() => expect(latest.rows[0]).toMatchObject({ rowKey: sourceKey, repeatSourceItemId: 301, qty: 5 }));
    expect(sources[0].qty).toBe(2);
    await confirmPricesAndOrigins();
    const sibling = latest.rows[1];
    await act(async () => fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]));
    expect(add).toHaveBeenCalledTimes(2); expect(latest.rows).toEqual([sibling]);
    const accepted = add.mock.calls[0][0];
    expect(JSON.parse(accepted.bodyJson).qty).toBe("5.00");
    expect(accepted.proof.origin.qty).toBe("5.00");
    expect(JSON.parse(accepted.bodyJson).repeat_context.source_item.qty).toBe("2.00");
    expect(JSON.parse(accepted.bodyJson).repeat_context.source_item.id).toBe(301);
    const receiptKey = `crm.catalog-settled-v1:5:1:1:${accepted.requestKey}`;
    const evidence = sessionStorage.getItem(receiptKey);
    expect(JSON.parse(evidence!).receipt.original_result.qty).toBe(5);
    view.unmount();
    render(<RepeatHarness onState={picker => { latest = picker; }} />);
    fireEvent.click(screen.getByRole("button", { name: "Load repeat draft" }));
    await chooseWarehouse();
    expect(catalogItemApi.reconcileCombinedCatalogOriginReceipt).toHaveBeenLastCalledWith(accepted);
    expect(catalogItemApi.fetchDealItemsStrict).toHaveBeenLastCalledWith(5);
    expect(latest.rows).toHaveLength(1);
    expect(latest.rows[0]).toMatchObject({ rowKey: sibling.rowKey, repeatSourceItemId: 302, qty: 3 });
    expect(sessionStorage.getItem(receiptKey)).toBe(evidence); expect(add).toHaveBeenCalledTimes(2);
    await confirmPricesAndOrigins();
    await act(async () => fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]));
    expect(add).toHaveBeenCalledTimes(3); expect(latest.rows).toEqual([]);
    expect(add.mock.calls[2][0].proof.origin.qty).toBe("3.00");
    expect(add.mock.calls.filter(([command]) => command.requestKey === accepted.requestKey)).toHaveLength(1);
    expect(api.addDealItem).not.toHaveBeenCalled(); expect(api.createPriceQuote).not.toHaveBeenCalled();
  });

  it.each(["receipt", "current item"])("still rejects a mismatching %s quantity while preserving repeat evidence", async kind => {
    const { key, saved } = seedRepeatSettlement(), evidence = sessionStorage.getItem(key), rows = prepared();
    if (kind === "receipt") vi.mocked(catalogItemApi.reconcileCombinedCatalogOriginReceipt).mockResolvedValueOnce({
      ...saved.receipt, original_result: { ...saved.receipt.original_result, qty: 5 },
    });
    else vi.mocked(catalogItemApi.fetchDealItemsStrict).mockResolvedValueOnce([{ ...saved.current, qty: 5 }]);
    await expect(catalogRepeatSettledRows(scope, rows, () => true)).rejects.toThrow();
    expect(sessionStorage.getItem(key)).toBe(evidence); expect(rows.map(row => row.qty)).toEqual([2, 3]);
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled(); expect(api.addDealItem).not.toHaveBeenCalled();
  });
});

describe("CatalogPickerModal — warehouse readiness for price", () => {
  it("blocks price while the chosen warehouse is pending and confirms on the first ready click", async () => {
    const pendingWarehouse = deferred<void>();
    const nativeFetch = fetch;
    const delayed = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).includes("/catalog-availability") && JSON.parse(String(init?.body)).warehouse?.id === warehouse.id)
        return pendingWarehouse.promise.then(() => nativeFetch(input, init));
      return nativeFetch(input, init);
    });
    vi.stubGlobal("fetch", delayed);
    let latest!: ProductPickerState;
    render(<Harness initialQuantities={[2.25, 0.5]} onState={picker => { latest = picker; }} />);
    const selector = await screen.findByRole("combobox", { name: "Склад для подбора" });
    await waitFor(() => expect(within(selector).getByRole("option", { name: "Основной" })).toBeInTheDocument());
    await waitFor(() => expect(screen.getAllByRole("button", { name: "Проверить и подтвердить цену" })[0]).toBeEnabled());
    const context = vi.mocked(priceApi.fetchDealCatalogPriceContext).mockClear();
    fireEvent.change(selector, { target: { value: "1" } });
    await waitFor(() => expect(delayed.mock.calls.some(([input, init]) => String(input).includes("/catalog-availability")
      && JSON.parse(String(init?.body)).warehouse?.id === warehouse.id)).toBe(true));
    expect(screen.getByText("Проверяем склад…")).toBeInTheDocument();
    const buttons = screen.getAllByRole("button", { name: "Проверить и подтвердить цену" });
    buttons.forEach(button => expect(button).toBeDisabled());
    fireEvent.click(buttons[0]);
    expect(context).not.toHaveBeenCalled();
    expect(priceApi.prepareCatalogAddFromCurrentPrice).not.toHaveBeenCalled();
    await act(async () => { pendingWarehouse.resolve(); });
    await waitFor(() => expect(screen.queryByText("Проверяем склад…")).toBeNull());
    await waitFor(() => expect(buttons[0]).toBeEnabled());
    expect(context).not.toHaveBeenCalled(); // No automatic price retry after warehouse readiness.
    await act(async () => { fireEvent.click(buttons[0]); });
    expect(context).toHaveBeenCalledTimes(1);
    expect(priceApi.prepareCatalogAddFromCurrentPrice).toHaveBeenCalledTimes(1);
    expect(priceApi.prepareCatalogAddFromCurrentPrice).toHaveBeenCalledWith(expect.objectContaining({ qty: "2.25", currency: "EUR" }));
    expect(screen.getAllByTitle("Изменить количество/цену")[0]).toHaveTextContent("120.00 EUR");
    expect(screen.getAllByTitle("Изменить количество/цену")[1]).toHaveTextContent("Цена не подтверждена");
    expect(latest.rows.map(row => row.qty)).toEqual([2.25, 0.5]);
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
  });

  it("still confirms catalog price without choosing a warehouse", async () => {
    render(<Harness initialQty={2.25} />);
    const button = await screen.findByRole("button", { name: "Проверить и подтвердить цену" });
    await waitFor(() => expect(button).toBeEnabled());
    expect(screen.getByRole("combobox", { name: "Склад для подбора" })).toHaveValue("");
    await act(async () => { fireEvent.click(button); });
    expect(priceApi.prepareCatalogAddFromCurrentPrice).toHaveBeenCalledTimes(1);
    expect(screen.getByTitle("Изменить количество/цену")).toHaveTextContent("120.00 EUR");
    expect(screen.getAllByRole("button", { name: "Перенести в документ" })[0]).toBeDisabled();
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
  });

  it("discards a pending price context after the warehouse scope changes", async () => {
    const pendingContext = deferred<priceApi.DealCatalogPriceContext>();
    render(<Harness initialQty={2.25} />);
    const button = await screen.findByRole("button", { name: "Проверить и подтвердить цену" });
    await waitFor(() => expect(button).toBeEnabled());
    const context = vi.mocked(priceApi.fetchDealCatalogPriceContext).mockClear().mockReturnValueOnce(pendingContext.promise);
    fireEvent.click(button);
    expect(context).toHaveBeenCalledTimes(1);
    // Deliberately deliver an external scope transition while the read is in flight.
    const selector = screen.getByRole("combobox", { name: "Склад для подбора" });
    await waitFor(() => expect(within(selector).getByRole("option", { name: "Основной" })).toBeInTheDocument());
    fireEvent.change(selector, { target: { value: "1" } });
    await waitFor(() => expect(screen.queryByText("Проверяем склад…")).toBeNull());
    await act(async () => { pendingContext.resolve(contextFixture()); });
    expect(priceApi.prepareCatalogAddFromCurrentPrice).not.toHaveBeenCalled();
    expect(screen.queryByText(/Цена подтверждена:/)).toBeNull();
    expect(screen.getByTitle("Изменить количество/цену")).toHaveTextContent("Цена не подтверждена");
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
  });
});

describe("CatalogPickerModal — deal catalog protocol", () => {
  it.each(["recorded", "missing"])("preserves an old unbound repeat command after %s receipt without any legacy POST", async mode => {
    const stored = seedLegacyPending("repeat:1:1:1:301");
    if (mode === "missing") vi.mocked(catalogItemApi.getCatalogDealItemReceipt)
      .mockRejectedValue(new catalogItemApi.DealItemCatalogApiError("receipt_not_found", 404));
    render(<Harness />); await chooseWarehouse();
    await act(async () => fireEvent.click(screen.getByRole("button", {
      name: mode === "recorded" ? "Сверить исходные запросы" : "Повторить сохранённые запросы",
    })));
    expect(catalogItemApi.getCatalogDealItemReceipt).toHaveBeenCalledWith(1, stored.command.requestKey);
    if (mode === "recorded") expect(catalogItemApi.fetchDealItemsStrict).toHaveBeenCalledWith(1);
    expect(sessionStorage.getItem(stored.key)).toBe(stored.raw);
    expect(catalogItemApi.addOriginDealItem).not.toHaveBeenCalled(); expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
    expect(priceApi.prepareCatalogAddFromCurrentPrice).not.toHaveBeenCalled(); expect(api.addDealItem).not.toHaveBeenCalled();
    expect(screen.getByText(/Сохранённая команда не подтверждает связь исходной строки/)).toBeInTheDocument();
  });
  it("persists exact UUID/body and verifies storage before POST, then receipt and strict readback", async () => {
    await renderConfirmed(2);
    vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mockImplementationOnce(async command => {
      const keys = Object.keys(sessionStorage).filter(key => key.startsWith("crm.catalog-combined-add-v2:1:"));
      expect(keys).toHaveLength(1);
      const stored = JSON.parse(sessionStorage.getItem(keys[0])!);
      expect(stored.command.bodyJson).toBe(command.bodyJson);
      expect(stored.command.requestKey).toBe(command.requestKey);
      expect(stored.row_key).toBeTruthy();
      expect(JSON.parse(command.bodyJson)).not.toHaveProperty("unit_price");
      expect(command.proof.priceCapture.currency).toBe("EUR");
      return savedCombined(command).acknowledgement;
    });
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).toHaveBeenCalledTimes(1);
    expect(catalogItemApi.reconcileCombinedCatalogOriginReceipt).toHaveBeenCalledTimes(1);
    expect(catalogItemApi.fetchDealItemsStrict).toHaveBeenCalledWith(1);
    expect(vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mock.invocationCallOrder[0])
      .toBeLessThan(vi.mocked(catalogItemApi.reconcileCombinedCatalogOriginReceipt).mock.invocationCallOrder[0]);
    expect(vi.mocked(catalogItemApi.reconcileCombinedCatalogOriginReceipt).mock.invocationCallOrder[0])
      .toBeLessThan(vi.mocked(catalogItemApi.fetchDealItemsStrict).mock.invocationCallOrder[0]);
    expect(Object.keys(sessionStorage).filter(key => key.startsWith("crm.catalog-combined-add-v2:1:"))).toEqual([]);
    expect(screen.queryByTitle("Изменить количество/цену")).toBeNull();
    expect(api.addDealItem).not.toHaveBeenCalled(); expect(api.createPriceQuote).not.toHaveBeenCalled();
  });

  it("unknown CAS survives reload and an equal GET without another PATCH or erased evidence", async () => {
    const onPatch = vi.mocked(priceApi.updateDealCatalogPriceCurrency).mockImplementationOnce(async input => {
      expect(JSON.parse(sessionStorage.getItem("crm.catalog-currency-cas-v1:1")!)).toMatchObject({
        dealId: 1, currency: "USD", expectedEditToken: input.expectedEditToken,
      });
      throw new catalogItemApi.DealItemCatalogApiError("unconfirmed");
    });
    const first = render(<Harness initialQty={5} />); await chooseWarehouse();
    await waitFor(() => expect(screen.getByRole("button", { name: "Изменить условия" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Изменить условия" }));
    fireEvent.change(screen.getByRole("combobox", { name: "Валюта цены сделки" }), { target: { value: "USD" } });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Применить условия" })); });
    const evidence = sessionStorage.getItem("crm.catalog-currency-cas-v1:1");
    expect(evidence).not.toBeNull(); first.unmount();
    vi.mocked(priceApi.fetchDealCatalogPriceContext).mockResolvedValue({ ...contextFixture(), catalog_price_currency: "USD", currency: "USD", currency_source: "deal" });
    render(<Harness initialQty={5} />); await chooseWarehouse();
    await screen.findByText(/Чтение текущих условий не подтверждает прежнюю запись/);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Обновить условия" })); });
    expect(sessionStorage.getItem("crm.catalog-currency-cas-v1:1")).toBe(evidence);
    expect(onPatch).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "Изменить условия" })).toBeDisabled();
    expect(screen.getAllByRole("button", { name: "Перенести в документ" })[0]).toBeDisabled();
  });

  it("changing date keeps quantity and manual lots while exposing prior price separately", async () => {
    await renderConfirmed(5);
    fireEvent.click(screen.getByRole("button", { name: "Изменить условия" }));
    fireEvent.change(screen.getByLabelText("Дата цены"), { target: { value: "2026-11-08" } });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Применить условия" })); });
    expect(priceApi.updateDealCatalogPriceCurrency).not.toHaveBeenCalled();
    expect(screen.getByTitle("Изменить количество/цену")).toHaveTextContent("Цена не подтверждена");
    expect(screen.getByText(/Прежний снимок: 120.00 EUR/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Партии" }));
    await screen.findByLabelText("Количество из поступления RC-101");
    expect(screen.getByLabelText("Количество из поступления RC-101")).toHaveValue("5.00");
    expect(screen.queryByText("Распределение проверено для 5.00")).toBeNull();
    fireEvent.click(screen.getByTitle("Изменить количество/цену"));
    expect(screen.getByLabelText("Количество товара")).toHaveValue("5");
    expect(screen.queryByLabelText("Цена за единицу")).toBeNull();
  });

  it.each(["null", "inactive"])("does not fetch a replacement price for %s context", async mode => {
    vi.mocked(priceApi.fetchDealCatalogPriceContext).mockResolvedValue(mode === "null"
      ? { ...contextFixture(), organization_default_currency: null, organization_default_revision: 0, currency: null, currency_source: "none", currency_active: null }
      : { ...contextFixture(), currency_active: false, available_currencies: [{ code: "USD", title: "US dollar" }] });
    render(<Harness initialQty={1} />); await chooseWarehouse();
    await waitFor(() => expect(screen.queryByText("Проверяем условия сделки…")).toBeNull());
    expect(screen.getByRole("button", { name: "Проверить и подтвердить цену" })).toBeDisabled();
    expect(priceApi.prepareCatalogAddFromCurrentPrice).not.toHaveBeenCalled();
    expect(screen.queryByText(/120.00 BYN/)).toBeNull();
  });

  it.each(["read", "write", "corrupt"])("blocks POST when session storage has %s failure", async fault => {
    if (fault === "corrupt") sessionStorage.setItem("crm.catalog-combined-add-v2:1:bad", "{");
    if (fault === "corrupt") { render(<Harness initialQty={1} />); await chooseWarehouse(); }
    else await renderConfirmed();
    const storagePrototype = Object.getPrototypeOf(sessionStorage) as Storage;
    const originalGet = storagePrototype.getItem, originalSet = storagePrototype.setItem;
    const getSpy = vi.spyOn(storagePrototype, "getItem").mockImplementation(function (this: Storage, key) {
      if (fault === "read" && key.startsWith("crm.catalog-")) throw new Error("storage read unavailable");
      return originalGet.call(this, key);
    });
    const setSpy = vi.spyOn(storagePrototype, "setItem").mockImplementation(function (this: Storage, key, value) {
      if (fault === "write" && key.startsWith("crm.catalog-combined-add-v2:")) throw new Error("storage write unavailable");
      return originalSet.call(this, key, value);
    });
    try {
      await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
      expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
      expect(api.addDealItem).not.toHaveBeenCalled();
      if (fault === "read") {
        expect(getSpy).toHaveBeenCalledWith("crm.catalog-currency-cas-v1:1");
        expect(getSpy.mock.results.some(result => result.type === "throw")).toBe(true);
      }
      if (fault === "write") {
        expect(setSpy).toHaveBeenCalledWith(expect.stringMatching(/^crm\.catalog-combined-add-v2:1:/), expect.any(String));
        expect(setSpy.mock.results.some(result => result.type === "throw")).toBe(true);
      }
      expect(screen.getAllByRole("alert").length).toBeGreaterThan(0);
    } finally { getSpy.mockRestore(); setSpy.mockRestore(); }
  });

  it.each(["wrapped", "unwrapped"])("reconciles legacy %s pending with an empty basket before any new price", async shape => {
    const stored = seedLegacyPending(shape === "wrapped" ? "original-row" : null);
    render(<Harness />); await chooseWarehouse();
    expect(screen.queryByTitle("Изменить количество/цену")).toBeNull();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Сверить исходные запросы" })); });
    expect(sessionStorage.getItem(stored.key)).toBeNull();
    expect(catalogItemApi.getCatalogDealItemReceipt).toHaveBeenCalledWith(1, stored.command.requestKey);
    expect(priceApi.prepareCatalogAddFromCurrentPrice).not.toHaveBeenCalled();
    expect(catalogItemApi.addOriginDealItem).not.toHaveBeenCalled(); expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
  });

  it("reloads an uncertain v2 command into an empty basket and retries its exact original body", async () => {
    const add = vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mockRejectedValueOnce(new catalogItemApi.DealItemCatalogApiError("unconfirmed"));
    const first = await renderConfirmed(2);
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    const command = add.mock.calls[0][0];
    const key = Object.keys(sessionStorage).find(key => key.startsWith("crm.catalog-combined-add-v2:1:"))!;
    const raw = sessionStorage.getItem(key); first.unmount();
    vi.mocked(priceApi.prepareCatalogAddFromCurrentPrice).mockClear();
    render(<Harness />); await chooseWarehouse();
    expect(sessionStorage.getItem(key)).toBe(raw);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Повторить сохранённые запросы" })); });
    expect(add).toHaveBeenCalledTimes(2);
    expect(add.mock.calls[1][0].requestKey).toBe(command.requestKey);
    expect(add.mock.calls[1][0].bodyJson).toBe(command.bodyJson);
    expect(priceApi.prepareCatalogAddFromCurrentPrice).not.toHaveBeenCalled();
    expect(sessionStorage.getItem(key)).toBeNull();
    expect(screen.queryByTitle("Изменить количество/цену")).toBeNull();
  });

  it("does not apply a late price response to a different deal owner", async () => {
    let finish!: (value: priceApi.CatalogPriceAddPreparation) => void;
    vi.mocked(priceApi.prepareCatalogAddFromCurrentPrice).mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
    let latest!: ProductPickerState;
    const view = render(<Harness dealId="1" initialQty={1} onState={picker => { latest = picker; }} />);
    await chooseWarehouse();
    fireEvent.click(screen.getByRole("button", { name: "Проверить и подтвердить цену" }));
    await waitFor(() => expect(priceApi.prepareCatalogAddFromCurrentPrice).toHaveBeenCalledTimes(1));
    const input = vi.mocked(priceApi.prepareCatalogAddFromCurrentPrice).mock.calls[0][0];
    view.rerender(<Harness dealId="2" onState={picker => { latest = picker; }} />);
    await act(async () => { finish(preparedPrice(input)); });
    expect(latest.rows).toEqual([]);
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
    expect(screen.queryByText(/Цена подтверждена:/)).toBeNull();
  });
});

describe("CatalogPickerModal — reviewed recovery boundaries", () => {
  it("keeps a durable scoped settlement across remove-success/read-failure and reload without a second POST", async () => {
    // Reconstruct the original draft's stable row key on a new hook instance.
    const random = vi.spyOn(crypto, "getRandomValues").mockImplementation(array => {
      if (array) new Uint8Array(array.buffer, array.byteOffset, array.byteLength).fill(0x42);
      return array;
    });
    let latest!: ProductPickerState;
    const first = render(<Harness initialQty={2} onState={picker => { latest = picker; }} />);
    const prototype = Object.getPrototypeOf(sessionStorage) as Storage;
    const originalGet = prototype.getItem, originalRemove = prototype.removeItem;
    let removedKey: string | null = null, savedRaw: string | null = null, markerKey: string | null = null;
    try {
      await chooseWarehouse(); await confirmPricesAndOrigins();
      const originalRow = latest.rows[0];
      const originalDraft = structuredClone(latest.catalogDraft!.rows[originalRow.rowKey!]);
      const remove = vi.spyOn(prototype, "removeItem").mockImplementation(function (this: Storage, key) {
        if (key.startsWith("crm.catalog-combined-add-v2:1:")) {
          savedRaw = originalGet.call(this, key);
          const stored = JSON.parse(savedRaw!);
          markerKey = `crm.catalog-settled-v1:1:1:1:${stored.command.requestKey}`;
          expect(JSON.parse(originalGet.call(this, markerKey)!)).toMatchObject({ schema: 1,
            pending_key: key, pending_raw: savedRaw, receipt: { deal_id: 1, request_key: stored.command.requestKey } });
          expect(catalogItemApi.fetchDealItemsStrict).toHaveBeenCalledWith(1);
          originalRemove.call(this, key); removedKey = key; return;
        }
        originalRemove.call(this, key);
      });
      const get = vi.spyOn(prototype, "getItem").mockImplementation(function (this: Storage, key) {
        if (key === removedKey) throw new Error("readback failed after successful removal");
        return originalGet.call(this, key);
      });
      try {
        await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
        expect(remove).toHaveBeenCalledWith(expect.stringMatching(/^crm\.catalog-combined-add-v2:1:/));
        expect(get.mock.results.some(result => result.type === "throw")).toBe(true);
        expect(latest.rows).toEqual([]);
        expect(originalGet.call(sessionStorage, removedKey!)).toBeNull();
        expect(originalGet.call(sessionStorage, markerKey!)).not.toBeNull();
        expect(catalogItemApi.addCombinedCatalogOriginDealItem).toHaveBeenCalledTimes(1);
        first.unmount();
      } finally { get.mockRestore(); remove.mockRestore(); }

      const command = JSON.parse(savedRaw!).command as FrozenCatalogCombinedAddCommand;
      vi.mocked(priceApi.prepareCatalogAddFromCurrentPrice).mockClear();
      render(<Harness initialQty={2} onState={picker => { latest = picker; }} />);
      await chooseWarehouse();
      await waitFor(() => expect(latest.catalogDraft?.context).toBeDefined());
      expect(latest.rows[0].rowKey).toBe(originalRow.rowKey);
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Повторить сохранённые запросы" })); });
      expect(latest.rows).toHaveLength(1);
      expect(catalogItemApi.reconcileCombinedCatalogOriginReceipt).toHaveBeenCalledTimes(1);
      expect(catalogItemApi.addCombinedCatalogOriginDealItem).toHaveBeenCalledTimes(1);
      expect(screen.getByRole("alert")).toHaveTextContent("черновик неполон или неоднозначен");
      act(() => latest.setCatalogRowDraft({ dealId: 1, organizationId: 1, installationRevision: 1 }, latest.rows[0], originalDraft));
      // A marker alone blocks a fresh UUID/price; it never fabricates a receipt.
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Проверить и подтвердить цену" })); });
      expect(priceApi.prepareCatalogAddFromCurrentPrice).not.toHaveBeenCalled();
      vi.mocked(catalogItemApi.reconcileCombinedCatalogOriginReceipt).mockRejectedValueOnce(new catalogItemApi.DealItemCatalogApiError("receipt_not_found", 404));
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Повторить сохранённые запросы" })); });
      expect(latest.rows).toHaveLength(1);
      expect(catalogItemApi.addCombinedCatalogOriginDealItem).toHaveBeenCalledTimes(1);
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Сверить исходные запросы" })); });
      expect(catalogItemApi.reconcileCombinedCatalogOriginReceipt).toHaveBeenLastCalledWith(command);
      expect(catalogItemApi.fetchDealItemsStrict).toHaveBeenCalledTimes(2);
      expect(latest.rows).toEqual([]);
      expect(sessionStorage.getItem(markerKey!)).not.toBeNull();
      expect(catalogItemApi.addCombinedCatalogOriginDealItem).toHaveBeenCalledTimes(1);
    } finally { random.mockRestore(); }
  });

  it("keeps conditions open for Tab and typing and closes only that dialog on Escape", async () => {
    const onClose = vi.fn();
    render(<Harness initialQty={1} onClose={onClose} />); await chooseWarehouse();
    await waitFor(() => expect(screen.getByRole("button", { name: "Изменить условия" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Изменить условия" }));
    const input = screen.getByLabelText("Дата цены");
    fireEvent.keyDown(input, { key: "Tab" }); fireEvent.keyDown(input, { key: "2" });
    fireEvent.change(input, { target: { value: "2026-11-08" } });
    expect(screen.getByRole("dialog", { name: "Условия цены из сделки" })).toBeInTheDocument();
    expect(input).toHaveValue("2026-11-08"); expect(onClose).not.toHaveBeenCalled();
    fireEvent.keyDown(input, { key: "Escape" });
    expect(screen.queryByRole("dialog", { name: "Условия цены из сделки" })).toBeNull();
    expect(screen.getByRole("dialog", { name: "Подбор товара" })).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
    fireEvent.keyDown(window, { key: "Escape" }); expect(onClose).toHaveBeenCalledTimes(1);
    expect(priceApi.updateDealCatalogPriceCurrency).not.toHaveBeenCalled();
  });

  it("allows a deliberately changed quantity with a restored rowKey without reconciling the old settlement forever", async () => {
    const random = vi.spyOn(crypto, "getRandomValues").mockImplementation(array => {
      if (array) new Uint8Array(array.buffer, array.byteOffset, array.byteLength).fill(0x43);
      return array;
    });
    let latest!: ProductPickerState;
    try {
      const first = render(<Harness initialQty={2} onState={picker => { latest = picker; }} />);
      await chooseWarehouse(); await confirmPricesAndOrigins();
      const oldRow = latest.rows[0], oldDraft = structuredClone(latest.catalogDraft!.rows[oldRow.rowKey!]);
      await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
      expect(latest.rows).toEqual([]);
      const markers = Object.keys(sessionStorage).filter(key => key.startsWith("crm.catalog-settled-v1:1:1:1:"));
      expect(markers).toHaveLength(1);
      const marker = sessionStorage.getItem(markers[0]);
      first.unmount();
      const restored = render(<Harness initialQty={2} onState={picker => { latest = picker; }} />); await chooseWarehouse();
      await waitFor(() => expect(latest.catalogDraft?.context).toBeDefined());
      expect(latest.rows[0].rowKey).toBe(oldRow.rowKey);
      act(() => latest.setCatalogRowDraft({ dealId: 1, organizationId: 1, installationRevision: 1 }, latest.rows[0], oldDraft));
      // Explicit edit of the reconstructed draft, not a fresh command inferred from its UUID.
      fireEvent.click(screen.getByTitle("Изменить количество/цену"));
      fireEvent.change(screen.getByLabelText("Количество товара"), { target: { value: "3" } });
      fireEvent.click(screen.getByRole("button", { name: "Сохранить в подборе" }));
      expect(latest.rows[0].qty).toBe(3);
      const allocations = structuredClone(latest.catalogDraft!.rows[oldRow.rowKey!].allocations);
      restored.rerender(<Harness initialQty={2} modalOpen={false} onState={picker => { latest = picker; }} />);
      restored.rerender(<Harness initialQty={2} onState={picker => { latest = picker; }} />);
      await chooseWarehouse();
      await waitFor(() => expect(screen.getByRole("button", { name: "Проверить и подтвердить цену" })).toBeEnabled());
      expect(latest.rows[0]).toMatchObject({ rowKey: oldRow.rowKey, qty: 3 });
      expect(latest.catalogDraft!.rows[oldRow.rowKey!].allocations).toEqual(allocations);
      vi.mocked(priceApi.prepareCatalogAddFromCurrentPrice).mockClear();
      vi.mocked(catalogItemApi.reconcileCombinedCatalogOriginReceipt).mockClear();
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Проверить и подтвердить цену" })); });
      expect(priceApi.prepareCatalogAddFromCurrentPrice).toHaveBeenCalledTimes(1);
      expect(priceApi.prepareCatalogAddFromCurrentPrice).toHaveBeenLastCalledWith(expect.objectContaining({ qty: "3.00" }));
      expect(catalogItemApi.reconcileCombinedCatalogOriginReceipt).not.toHaveBeenCalled();
      expect(latest.rows).toHaveLength(1); expect(latest.rows[0].qty).toBe(3);
      expect(sessionStorage.getItem(markers[0])).toBe(marker);
      expect(catalogItemApi.addCombinedCatalogOriginDealItem).toHaveBeenCalledTimes(1);
    } finally { random.mockRestore(); }
  });

  it("ignores the initial context GET when a later reload GET resolves first", async () => {
    const initial = deferred<priceApi.DealCatalogPriceContext>(), reload = deferred<priceApi.DealCatalogPriceContext>();
    vi.mocked(priceApi.fetchDealCatalogPriceContext).mockReturnValueOnce(initial.promise).mockReturnValueOnce(reload.promise);
    let latest!: ProductPickerState;
    render(<Harness initialQty={1} onState={picker => { latest = picker; }} />); await chooseWarehouse();
    await waitFor(() => expect(priceApi.fetchDealCatalogPriceContext).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole("button", { name: "Обновить условия" }));
    await waitFor(() => expect(priceApi.fetchDealCatalogPriceContext).toHaveBeenCalledTimes(2));
    const newer = { ...contextFixture(), catalog_price_currency: "USD", currency: "USD", currency_source: "deal" as const, edit_token: "b".repeat(64) };
    await act(async () => { reload.resolve(newer); });
    expect(latest.catalogDraft?.context).toEqual(newer);
    await act(async () => { initial.resolve(contextFixture()); });
    expect(latest.catalogDraft?.context).toEqual(newer);
    expect(latest.catalogDraft?.conditions.currency).toBe("USD");
    expect(priceApi.updateDealCatalogPriceCurrency).not.toHaveBeenCalled();
  });

  it.each(["read-only", "explicit-edit", "date-undo", "currency-edit"] as const)("requires an explicit new intent after EUR unknown POST and organization USD GET (%s)", async mode => {
    const add = vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mockImplementationOnce(async command => {
      savedCombined(command);
      throw new catalogItemApi.DealItemCatalogApiError("unconfirmed");
    });
    let latest!: ProductPickerState;
    const view = render(<Harness initialQty={2} onState={picker => { latest = picker; }} />);
    await chooseWarehouse(); await confirmPricesAndOrigins();
    const rowKey = latest.rows[0].rowKey!;
    const allocations = structuredClone(latest.catalogDraft!.rows[rowKey].allocations);
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    expect(add).toHaveBeenCalledTimes(1);
    const original = add.mock.calls[0][0];
    expect(original.proof.priceCapture.currency).toBe("EUR");
    const pendingKey = `crm.catalog-combined-add-v2:1:${rowKey}`;
    const pending = sessionStorage.getItem(pendingKey);
    expect(JSON.parse(pending!).command.bodyJson).toBe(original.bodyJson);

    vi.mocked(priceApi.fetchDealCatalogPriceContext).mockResolvedValue({ ...contextFixture(),
      organization_default_currency: "USD", organization_default_revision: 2, currency: "USD" });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Обновить условия" })); });
    expect(latest.catalogDraft?.conditions.currency).toBe("USD");
    expect(sessionStorage.getItem(pendingKey)).toBe(pending);
    expect(latest.catalogDraft!.rows[rowKey].explicitIntents).toBeUndefined();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Сверить исходные запросы" })); });
    expect(catalogItemApi.reconcileCombinedCatalogOriginReceipt).toHaveBeenCalledExactlyOnceWith(original);
    expect(catalogItemApi.fetchDealItemsStrict).toHaveBeenCalledWith(1);
    expect(sessionStorage.getItem(pendingKey)).toBeNull();
    const markerKey = `crm.catalog-settled-v1:1:1:1:${original.requestKey}`;
    const marker = sessionStorage.getItem(markerKey);
    expect(marker).not.toBeNull();
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    expect(add).toHaveBeenCalledTimes(1);
    expect(latest.rows[0]).toMatchObject({ rowKey, qty: 2 });
    expect(latest.catalogDraft!.rows[rowKey].allocations).toEqual(allocations);
    expect(latest.catalogDraft!.rows[rowKey].explicitIntents).toBeUndefined();
    expect(screen.getByRole("button", { name: "Проверить и подтвердить цену" })).toBeDisabled();
    expect(sessionStorage.getItem(markerKey)).toBe(marker);

    if (mode === "explicit-edit" || mode === "date-undo") {
      fireEvent.click(screen.getByRole("button", { name: "Изменить условия" }));
      fireEvent.change(screen.getByLabelText("Дата цены"), { target: { value: "2026-11-08" } });
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Применить условия" })); });
      expect(latest.catalogDraft!.rows[rowKey].explicitIntents?.[original.requestKey]).toMatchObject({
        scope: { dealId: 1, organizationId: 1, installationRevision: 1 }, bodyJson: original.bodyJson,
        changes: { asOf: "2026-11-08" },
      });
      expect(latest.catalogDraft!.rows[rowKey].explicitIntents![original.requestKey].changes).not.toHaveProperty("currency");
    }
    if (mode === "date-undo") {
      fireEvent.click(screen.getByRole("button", { name: "Изменить условия" }));
      fireEvent.change(screen.getByLabelText("Дата цены"), { target: { value: "2026-11-07" } });
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Применить условия" })); });
      expect(latest.catalogDraft!.rows[rowKey].explicitIntents![original.requestKey].changes).toMatchObject({ asOf: "2026-11-07" });
      expect(latest.catalogDraft!.rows[rowKey].explicitIntents![original.requestKey].changes).not.toHaveProperty("currency");
      view.rerender(<Harness initialQty={2} modalOpen={false} onState={picker => { latest = picker; }} />);
      view.rerender(<Harness initialQty={2} onState={picker => { latest = picker; }} />);
      await chooseWarehouse();
      await waitFor(() => expect(screen.queryByText("Проверяем условия сделки…")).toBeNull());
      expect(latest.catalogDraft?.conditions).toEqual({ asOf: "2026-11-07", currency: "USD" });
      expect(latest.rows[0]).toMatchObject({ rowKey, qty: 2 });
      expect(latest.catalogDraft!.rows[rowKey].allocations).toEqual(allocations);
      expect(screen.getByRole("button", { name: "Проверить и подтвердить цену" })).toBeDisabled();
      await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
      expect(add).toHaveBeenCalledTimes(1);
      expect(latest.rows).toHaveLength(1);
    }
    if (mode === "currency-edit") {
      fireEvent.click(screen.getByRole("button", { name: "Изменить условия" }));
      fireEvent.change(screen.getByRole("combobox", { name: "Валюта цены сделки" }), { target: { value: "USD" } });
      vi.mocked(priceApi.updateDealCatalogPriceCurrency).mockResolvedValueOnce({ status: "saved", currency: "USD", editToken: "b".repeat(64) });
      vi.mocked(priceApi.fetchDealCatalogPriceContext).mockResolvedValue({ ...contextFixture(),
        organization_default_currency: "USD", organization_default_revision: 2, currency: "USD",
        catalog_price_currency: "USD", currency_source: "deal", edit_token: "b".repeat(64) });
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Применить условия" })); });
      expect(latest.catalogDraft!.rows[rowKey].explicitIntents?.[original.requestKey]).toMatchObject({
        scope: { dealId: 1, organizationId: 1, installationRevision: 1 }, bodyJson: original.bodyJson,
        changes: { currency: { before: null, selected: "USD", effective: "USD" } },
      });
      expect(latest.catalogDraft!.rows[rowKey].explicitIntents![original.requestKey].changes).not.toHaveProperty("asOf");
    }
    if (mode === "explicit-edit" || mode === "currency-edit") {
      view.rerender(<Harness initialQty={2} modalOpen={false} onState={picker => { latest = picker; }} />);
      view.rerender(<Harness initialQty={2} onState={picker => { latest = picker; }} />);
      await chooseWarehouse();
      expect(latest.rows[0]).toMatchObject({ rowKey, qty: 2 });
      expect(latest.catalogDraft!.rows[rowKey].allocations).toEqual(allocations);
      await confirmPricesAndOrigins();
      await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
      expect(add).toHaveBeenCalledTimes(2);
      const next = add.mock.calls[1][0];
      expect(next.requestKey).not.toBe(original.requestKey);
      expect(next.proof.priceCapture).toMatchObject({ currency: "USD", as_of: mode === "explicit-edit" ? "2026-11-08" : "2026-11-07" });
      expect(next.proof.origin.qty).toBe("2.00");
      expect(JSON.parse(next.bodyJson).origin_selection).toEqual(JSON.parse(original.bodyJson).origin_selection);
      expect(latest.rows).toEqual([]);
    }
    expect(add.mock.calls.filter(([command]) => command.requestKey === original.requestKey)).toHaveLength(1);
    expect(sessionStorage.getItem(markerKey)).toBe(marker);
    if (mode === "currency-edit") expect(priceApi.updateDealCatalogPriceCurrency).toHaveBeenCalledExactlyOnceWith({ dealId: 1, currency: "USD", expectedEditToken: "a".repeat(64) });
    else expect(priceApi.updateDealCatalogPriceCurrency).not.toHaveBeenCalled();
  });

  it("does not apply an older ready price after the newer request reports no price", async () => {
    const older = deferred<priceApi.DealCatalogPriceContext>(), newer = deferred<priceApi.DealCatalogPriceContext>();
    let latest!: ProductPickerState;
    render(<Harness initialQty={1} onState={picker => { latest = picker; }} />); await chooseWarehouse();
    await waitFor(() => expect(screen.getByRole("button", { name: "Проверить и подтвердить цену" })).toBeEnabled());
    const get = vi.mocked(priceApi.fetchDealCatalogPriceContext).mockClear()
      .mockReturnValueOnce(older.promise).mockReturnValueOnce(newer.promise);
    vi.mocked(priceApi.prepareCatalogAddFromCurrentPrice).mockResolvedValueOnce({ status: "no-current-price" });
    // Both callbacks enter before React commits the busy state. Once committed,
    // clicking a disabled button would not be a real second invocation.
    act(() => {
      const button = screen.getByRole("button", { name: "Проверить и подтвердить цену" });
      fireEvent.click(button); fireEvent.click(button);
    });
    expect(get).toHaveBeenCalledTimes(2);
    await act(async () => { newer.resolve(contextFixture()); });
    expect(priceApi.prepareCatalogAddFromCurrentPrice).toHaveBeenCalledTimes(1);
    // The default helper would return a ready price for the stale request.
    await act(async () => { older.resolve(contextFixture()); });
    expect(priceApi.prepareCatalogAddFromCurrentPrice).toHaveBeenCalledTimes(1);
    const draft = latest.catalogDraft!.rows[latest.rows[0].rowKey!];
    expect(draft.priceConfirmed).toBe(false); expect(draft.priceSnapshot).toBeUndefined();
    expect(screen.queryByText(/Цена подтверждена:/)).toBeNull();
    expect(screen.getByRole("alert")).toHaveTextContent("Цена не найдена");
  });

  it.each(["external-default", "full-reload", "selector-undo"] as const)("blocks a new POST after currency intent is invalidated by %s", async mode => {
    const random = vi.spyOn(crypto, "getRandomValues").mockImplementation(array => {
      if (array) new Uint8Array(array.buffer, array.byteOffset, array.byteLength).fill(0x45);
      return array;
    });
    const originalContext: priceApi.DealCatalogPriceContext = { ...contextFixture(),
      catalog_price_currency: "EUR", organization_default_currency: "USD", currency_source: "deal",
      available_currencies: [...contextFixture().available_currencies, { code: "GBP", title: "Pound" }] };
    vi.mocked(priceApi.fetchDealCatalogPriceContext).mockResolvedValue(originalContext);
    let latest!: ProductPickerState;
    try {
      const first = render(<Harness initialQty={2} onState={picker => { latest = picker; }} />);
      await chooseWarehouse(); await confirmPricesAndOrigins();
      const rowKey = latest.rows[0].rowKey!, originalDraft = structuredClone(latest.catalogDraft!.rows[rowKey]);
      const allocations = structuredClone(originalDraft.allocations);
      await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
      expect(catalogItemApi.addCombinedCatalogOriginDealItem).toHaveBeenCalledTimes(1);
      const original = vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mock.calls[0][0];
      const markerKey = `crm.catalog-settled-v1:1:1:1:${original.requestKey}`;
      const marker = sessionStorage.getItem(markerKey)!;
      const savedMarker = JSON.parse(marker);
      expect(JSON.parse(savedMarker.pending_raw)).toMatchObject({ row_key: rowKey,
        command: { requestKey: original.requestKey, bodyJson: original.bodyJson } });
      expect(savedMarker.receipt).toEqual(savedCommands.get(original.requestKey)!.receipt);
      expect(latest.rows).toEqual([]); first.unmount();

      // Recreate the original row/draft, retaining its stable rowKey and lot choices.
      const restored = render(<Harness initialQty={2} onState={picker => { latest = picker; }} />);
      await chooseWarehouse();
      await waitFor(() => expect(latest.catalogDraft?.context?.edit_token).toBe(originalContext.edit_token));
      expect(latest.rows[0].rowKey).toBe(rowKey);
      act(() => latest.setCatalogRowDraft({ dealId: 1, organizationId: 1, installationRevision: 1 }, latest.rows[0], originalDraft));
      fireEvent.click(screen.getByRole("button", { name: "Изменить условия" }));
      fireEvent.change(screen.getByRole("combobox", { name: "Валюта цены сделки" }), { target: { value: "" } });
      const inherited: priceApi.DealCatalogPriceContext = { ...originalContext,
        catalog_price_currency: null, currency: "USD", currency_source: "organization", edit_token: "b".repeat(64) };
      vi.mocked(priceApi.updateDealCatalogPriceCurrency).mockResolvedValueOnce({ status: "saved", currency: null, editToken: inherited.edit_token });
      vi.mocked(priceApi.fetchDealCatalogPriceContext).mockResolvedValue(inherited);
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Применить условия" })); });
      const proof = latest.catalogDraft!.rows[rowKey].explicitIntents![original.requestKey];
      expect(proof).toMatchObject({ bodyJson: original.bodyJson,
        changes: { currency: { before: "EUR", selected: null, effective: "USD" } } });
      expect(proof.changes).not.toHaveProperty("asOf");
      expect(screen.getByRole("button", { name: "Проверить и подтвердить цену" })).toBeEnabled();

      if (mode === "external-default") {
        vi.mocked(priceApi.fetchDealCatalogPriceContext).mockResolvedValue({ ...inherited,
          organization_default_currency: "GBP", organization_default_revision: 2, currency: "GBP" });
        await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Обновить условия" })); });
        expect(latest.catalogDraft?.conditions.currency).toBe("GBP");
        expect(latest.catalogDraft!.rows[rowKey].explicitIntents![original.requestKey]).toEqual(proof);
      } else if (mode === "full-reload") {
        const restoredDraft = structuredClone(latest.catalogDraft!.rows[rowKey]);
        delete restoredDraft.explicitIntents;
        restored.unmount();
        render(<Harness initialQty={2} onState={picker => { latest = picker; }} />);
        await chooseWarehouse();
        await waitFor(() => expect(latest.catalogDraft?.context?.edit_token).toBe(inherited.edit_token));
        expect(latest.rows[0].rowKey).toBe(rowKey);
        // Fixture rehydrates the quantity/lots, never the lost in-memory currency proof.
        act(() => latest.setCatalogRowDraft({ dealId: 1, organizationId: 1, installationRevision: 1 }, latest.rows[0], restoredDraft));
        expect(latest.catalogDraft!.rows[rowKey].explicitIntents?.[original.requestKey]?.changes.currency).toBeUndefined();
        expect(latest.catalogDraft?.conditions.currency).toBe("USD");
      } else {
        fireEvent.click(screen.getByRole("button", { name: "Изменить условия" }));
        fireEvent.change(screen.getByRole("combobox", { name: "Валюта цены сделки" }), { target: { value: "EUR" } });
        const reverted = { ...originalContext, edit_token: "c".repeat(64) };
        vi.mocked(priceApi.updateDealCatalogPriceCurrency).mockResolvedValueOnce({ status: "saved", currency: "EUR", editToken: reverted.edit_token });
        vi.mocked(priceApi.fetchDealCatalogPriceContext).mockResolvedValue(reverted);
        await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Применить условия" })); });
        expect(latest.catalogDraft!.rows[rowKey].explicitIntents![original.requestKey].changes.currency)
          .toEqual({ before: "EUR", selected: "EUR", effective: "EUR" });
      }
      expect(latest.rows[0]).toMatchObject({ rowKey, qty: 2 });
      expect(latest.catalogDraft!.rows[rowKey].allocations).toEqual(allocations);
      expect(screen.getByRole("button", { name: "Проверить и подтвердить цену" })).toBeDisabled();
      const preparations = vi.mocked(priceApi.prepareCatalogAddFromCurrentPrice).mock.calls.length;
      fireEvent.click(screen.getByRole("button", { name: "Проверить и подтвердить цену" }));
      await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
      expect(catalogItemApi.addCombinedCatalogOriginDealItem).toHaveBeenCalledTimes(1);
      expect(priceApi.prepareCatalogAddFromCurrentPrice).toHaveBeenCalledTimes(preparations);
      expect(sessionStorage.getItem(markerKey)).toBe(marker);
      expect(sessionStorage.getItem(`crm.catalog-combined-add-v2:1:${rowKey}`)).toBeNull();
      expect(JSON.parse(JSON.parse(sessionStorage.getItem(markerKey)!).pending_raw).command.bodyJson).toBe(original.bodyJson);
      if (mode === "selector-undo") {
        expect(catalogItemApi.reconcileCombinedCatalogOriginReceipt).toHaveBeenCalledTimes(2);
        expect(latest.rows).toEqual([]); // The original receipt acknowledges this exact restored snapshot.
      } else {
        expect(catalogItemApi.reconcileCombinedCatalogOriginReceipt).toHaveBeenCalledTimes(1);
        expect(latest.rows[0]).toMatchObject({ rowKey, qty: 2 });
        expect(latest.catalogDraft!.rows[rowKey].allocations).toEqual(allocations);
      }
      expect(priceApi.updateDealCatalogPriceCurrency).toHaveBeenCalledTimes(mode === "selector-undo" ? 2 : 1);
    } finally { random.mockRestore(); }
  });

  it.each(["not-sent", "422", "409", "401", "403", "404", "408", "500", "malformed", "unknown"] as const)("preserves the %s currency outcome across reload without an automatic PATCH", async outcome => {
    const update = vi.mocked(priceApi.updateDealCatalogPriceCurrency);
    const definite = ["401", "403", "404", "409", "422"].includes(outcome);
    const ambiguous = !definite && outcome !== "not-sent";
    const codes = { "401": "auth", "403": "forbidden", "404": "not_found", "408": "request_rejected", "422": "validation" } as const;
    if (outcome === "409") update.mockResolvedValueOnce({ status: "conflict" });
    else update.mockRejectedValueOnce(new catalogItemApi.DealItemCatalogApiError(
      outcome in codes ? codes[outcome as keyof typeof codes] : "unconfirmed", outcome === "malformed" ? 200 : /^\d+$/.test(outcome) ? Number(outcome) : undefined));
    let latest!: ProductPickerState;
    const first = render(<Harness initialQty={1} onState={picker => { latest = picker; }} />); await chooseWarehouse();
    await waitFor(() => expect(screen.getByRole("button", { name: "Изменить условия" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Изменить условия" }));
    fireEvent.change(screen.getByRole("combobox", { name: "Валюта цены сделки" }), { target: { value: "USD" } });
    const prototype = Object.getPrototypeOf(sessionStorage) as Storage, originalSet = prototype.setItem;
    const set = vi.spyOn(prototype, "setItem").mockImplementation(function (this: Storage, key, value) {
      if (outcome === "not-sent" && key === "crm.catalog-currency-cas-v1:1") throw new Error("storage denied before PATCH");
      originalSet.call(this, key, value);
    });
    try {
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Применить условия" })); });
      expect(update).toHaveBeenCalledTimes(outcome === "not-sent" ? 0 : 1);
      expect(latest.catalogDraft?.currencySave.status).toBe(outcome === "409" ? "conflict" : definite ? "rejected" : ambiguous ? "unknown" : "not-sent");
      if (outcome === "not-sent") expect(set.mock.results.some(result => result.type === "throw")).toBe(true);
    } finally { set.mockRestore(); }
    const raw = sessionStorage.getItem("crm.catalog-currency-cas-v1:1");
    if (outcome === "not-sent") expect(raw).toBeNull();
    else if (ambiguous) expect(JSON.parse(raw!)).toMatchObject({ dealId: 1, currency: "USD", expectedEditToken: "a".repeat(64) });
    else expect(JSON.parse(raw!)).toMatchObject({ schema: 2, attempt: { dealId: 1, currency: "USD", expectedEditToken: "a".repeat(64) }, outcome: { status: "rejected", httpStatus: Number(outcome) } });
    first.unmount();
    render(<Harness initialQty={1} />); await chooseWarehouse();
    await waitFor(() => expect(screen.queryByText("Проверяем условия сделки…")).toBeNull());
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Обновить условия" })); });
    expect(sessionStorage.getItem("crm.catalog-currency-cas-v1:1")).toBe(raw);
    expect(update).toHaveBeenCalledTimes(outcome === "not-sent" ? 0 : 1);
    const edit = screen.getByRole("button", { name: "Изменить условия" });
    if (ambiguous) expect(edit).toBeDisabled(); else expect(edit).toBeEnabled();
  });

  it("retains the original CAS witness when recording a definite rejection fails", async () => {
    vi.mocked(priceApi.updateDealCatalogPriceCurrency).mockRejectedValueOnce(new catalogItemApi.DealItemCatalogApiError("validation", 422));
    const first = render(<Harness initialQty={1} />); await chooseWarehouse();
    await waitFor(() => expect(screen.getByRole("button", { name: "Изменить условия" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Изменить условия" }));
    fireEvent.change(screen.getByRole("combobox", { name: "Валюта цены сделки" }), { target: { value: "USD" } });
    const prototype = Object.getPrototypeOf(sessionStorage) as Storage, originalSet = prototype.setItem;
    const set = vi.spyOn(prototype, "setItem").mockImplementation(function (this: Storage, key, value) {
      if (key === "crm.catalog-currency-cas-v1:1" && JSON.parse(value).schema === 2) throw new Error("terminal outcome storage denied");
      originalSet.call(this, key, value);
    });
    try {
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Применить условия" })); });
      expect(set.mock.results.some(result => result.type === "throw")).toBe(true);
      expect(screen.getAllByRole("alert").some(alert => alert.textContent?.includes("Исход попытки известен"))).toBe(true);
    } finally { set.mockRestore(); }
    const raw = sessionStorage.getItem("crm.catalog-currency-cas-v1:1");
    expect(JSON.parse(raw!)).toEqual({ dealId: 1, scope: { dealId: 1, organizationId: 1, installationRevision: 1 }, currency: "USD", expectedEditToken: "a".repeat(64) });
    first.unmount(); render(<Harness initialQty={1} />); await chooseWarehouse();
    await screen.findByText(/Чтение текущих условий не подтверждает прежнюю запись/);
    expect(sessionStorage.getItem("crm.catalog-currency-cas-v1:1")).toBe(raw);
    expect(priceApi.updateDealCatalogPriceCurrency).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "Изменить условия" })).toBeDisabled();
  });

  it("transfers two same-SKU rows with different manual lots and retries only the rejected row", async () => {
    vi.mocked(originApi.fetchCatalogOriginChoices).mockResolvedValue(originFacts([choice(101, 201, "6.00"), choice(102, 202, "6.00")]));
    const add = vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem)
      .mockImplementationOnce(async command => savedCombined(command).acknowledgement)
      .mockRejectedValueOnce(new catalogItemApi.DealItemCatalogApiError("validation", 422));
    let latest!: ProductPickerState;
    const onItemsCommitted = vi.fn();
    render(<Harness initialQuantities={[2, 3]} onState={picker => { latest = picker; }} onItemsCommitted={onItemsCommitted} />);
    await chooseWarehouse(); await confirmPrices();
    for (const [index, lot, qty] of [[0, 101, "2.00"], [1, 102, "3.00"]] as const) {
      fireEvent.click(screen.getAllByRole("button", { name: "Партии" })[index]);
      const input = await screen.findByLabelText(`Количество из поступления RC-${lot}`);
      fireEvent.change(input, { target: { value: qty } });
      fireEvent.click(screen.getByRole("button", { name: "Подтвердить распределение" }));
      fireEvent.click(screen.getByRole("button", { name: "Скрыть партии" }));
    }
    const [first, sibling] = latest.rows;
    expect(first.rowKey).not.toBe(sibling.rowKey);
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    expect(add).toHaveBeenCalledTimes(2);
    const [accepted, rejected] = add.mock.calls.map(([command]) => command);
    expect(accepted.requestKey).not.toBe(rejected.requestKey);
    expect(JSON.parse(sessionStorage.getItem(`crm.catalog-settled-v1:1:1:1:${accepted.requestKey}`)!).pending_key)
      .toBe(`crm.catalog-combined-add-v2:1:${first.rowKey}`);
    const slices = (command: FrozenCatalogCombinedAddCommand) => JSON.parse(command.bodyJson).origin_selection.warehouses[0].origin_slices;
    expect(slices(accepted)).toEqual([{ source_movement_id: 101, receipt_line_id: 201, qty: "2.00" }]);
    expect(slices(rejected)).toEqual([{ source_movement_id: 102, receipt_line_id: 202, qty: "3.00" }]);
    expect(latest.rows).toEqual([sibling]); expect(latest.rows[0]).toBe(sibling);
    expect(latest.catalogDraft?.rows[sibling.rowKey!].allocations).toEqual({ "102": "3.00" });
    expect(screen.getByRole("alert")).toHaveTextContent("Перенесено позиций: 1/2");
    expect(onItemsCommitted).toHaveBeenCalledTimes(1);
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    expect(add).toHaveBeenCalledTimes(3);
    const retry = add.mock.calls[2][0];
    expect(slices(retry)).toEqual(slices(rejected)); expect(retry.proof.origin.qty).toBe("3.00");
    expect(retry.requestKey).not.toBe(accepted.requestKey);
    expect(JSON.parse(sessionStorage.getItem(`crm.catalog-settled-v1:1:1:1:${retry.requestKey}`)!).pending_key)
      .toBe(`crm.catalog-combined-add-v2:1:${sibling.rowKey}`);
    expect(add.mock.calls.filter(([command]) => command.requestKey === accepted.requestKey)).toHaveLength(1);
    expect(latest.rows).toEqual([]); expect(onItemsCommitted).toHaveBeenCalledTimes(2);
  });
});

describe("CatalogPickerModal — selection stays open", () => {
  it("shows the unitless-SKU diagnostic without hiding valid catalog rows", async () => {
    const unitless = { id: 2, code: "NO-UNIT", title: "Товар без единицы", unit: "  " };
    mockCatalog([sku, unitless]);
    render(<Harness />);
    expect(await screen.findByText(/Не показано товаров без единицы: 1/)).toBeInTheDocument();
    expect(screen.getByText(sku.title)).toBeInTheDocument();
    expect(screen.queryByText(unitless.title)).toBeNull();
  });

  it("serializes double transfer clicks while organization verification is pending", async () => {

    await renderConfirmed();
    let finish!: (value: typeof nativeOrg) => void;
    vi.mocked(fetchInstanceOrganization).mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
    const button = screen.getAllByRole("button", { name: "Перенести в документ" })[0];
    fireEvent.click(button); fireEvent.click(button);
    await waitFor(() => expect(button).toBeDisabled());
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
    await act(async () => { finish(nativeOrg); });
    await waitFor(() => expect(catalogItemApi.addCombinedCatalogOriginDealItem).toHaveBeenCalledTimes(1));
    const command = vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mock.calls[0][0];
    expect(JSON.parse(command.bodyJson)).toMatchObject({ sku_id: 1, qty: "1.00", catalog_price_selection: { currency: "EUR" } });
    expect(JSON.parse(command.bodyJson)).not.toHaveProperty("unit_price");
    expect(api.addDealItem).not.toHaveBeenCalled();

  });

  it.each(["edit", "remove"])("cancels pending transfer when basket rows %s during verification", async (change) => {

    await renderConfirmed();
    let finish!: (value: typeof nativeOrg) => void;
    vi.mocked(fetchInstanceOrganization).mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
    fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]);
    await waitFor(() => expect(screen.getAllByRole("button", { name: "Перенести в документ" })[0]).toBeDisabled());
    if (change === "edit") {
      fireEvent.click(screen.getByTitle("Изменить количество/цену"));
      fireEvent.change(screen.getByLabelText("Количество товара"), { target: { value: "2" } });
      fireEvent.click(screen.getByRole("button", { name: "Сохранить в подборе" }));
    } else fireEvent.click(screen.getByRole("button", { name: "Убрать из корзины" }));
    await act(async () => { finish(nativeOrg); });
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
    expect(api.addDealItem).not.toHaveBeenCalled();
    expect(screen.queryByText(/✅ Перенесено/)).toBeNull();

  });

  it("cancels pending transfer when an actual quantity edit is undone before saving", async () => {

    await renderConfirmed();
    let finish!: (value: typeof nativeOrg) => void;
    vi.mocked(fetchInstanceOrganization).mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
    fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]);
    fireEvent.click(screen.getByTitle("Изменить количество/цену"));
    expect(screen.getByLabelText("Количество товара")).toHaveValue("1");
    fireEvent.change(screen.getByLabelText("Количество товара"), { target: { value: "2" } });
    fireEvent.change(screen.getByLabelText("Количество товара"), { target: { value: "1" } });
    fireEvent.click(screen.getByRole("button", { name: "Сохранить в подборе" }));
    await act(async () => { finish(nativeOrg); });
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
    expect(screen.getByTitle("Изменить количество/цену")).toHaveTextContent("Цена не подтверждена");

  });

  it.each(["warehouse", "context", "close"])("cancels pending transfer after %s changes", async (change) => {

    const onClose = vi.fn();
    await renderConfirmed(1, { onClose });
    let finish!: (value: typeof nativeOrg) => void;
    vi.mocked(fetchInstanceOrganization).mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
    fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]);
    if (change === "warehouse") fireEvent.change(screen.getByRole("combobox", { name: "Склад для подбора" }), { target: { value: "" } });
    if (change === "close") fireEvent.click(screen.getByRole("button", { name: "Закрыть" }));
    await act(async () => { finish(change === "context" ? { ...nativeOrg, revision: 2 } : nativeOrg); });
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
    expect(api.addDealItem).not.toHaveBeenCalled();
    if (change === "close") expect(onClose).toHaveBeenCalledTimes(1);

  });

  it("requires a verified warehouse and exact catalog price before deal transfer", async () => {

    mockCatalog([sku], { unknown: true });
    vi.mocked(api.fetchStock).mockResolvedValue([stock]);
    render(<Harness initialQty={1} />);
    await screen.findByTitle("Изменить количество/цену");
    expect(screen.getAllByRole("button", { name: "Перенести в документ" })[0]).toBeDisabled();
    await chooseWarehouse();
    await confirmPricesAndOrigins();
    expect(screen.getByTitle("Изменить количество/цену")).toHaveTextContent("120.00 EUR");
    expect(screen.queryByText("150.00 BYN")).toBeNull();
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).toHaveBeenCalledTimes(1);
    expect(api.addDealItem).not.toHaveBeenCalled();

  });

  it("activates native filter buttons with Enter and Space while keeping search row keyboard selection", async () => {
    const user = userEvent.setup();
    const battery = { ...sku, voltage_v: 12, capacity_ah: 5 };
    mockCatalog([battery]);
    render(<Harness />);
    await screen.findByText(sku.title);
    const voltage = screen.getByRole("group", { name: "Напряжение" });
    const capacity = screen.getByRole("group", { name: "Ёмкость" });
    const twelve = within(voltage).getByRole("button", { name: "12 В" });
    twelve.focus();
    await user.keyboard("{Enter}");
    expect(twelve).toHaveAttribute("aria-pressed", "true");
    const range = within(capacity).getByRole("button", { name: "5–45 Ач" });
    range.focus();
    await user.keyboard(" ");
    expect(range).toHaveAttribute("aria-pressed", "true");
    const allVoltage = within(voltage).getByRole("button", { name: "Все" });
    allVoltage.focus();
    await user.keyboard(" ");
    expect(allVoltage).toHaveAttribute("aria-pressed", "true");
    const search = screen.getByPlaceholderText(/Название \/ артикул/);
    search.focus();
    await user.keyboard("{ArrowDown}{Enter}");
    expect(screen.getByRole("dialog", { name: `Количество и цена: ${sku.title}` })).toBeInTheDocument();
  });

  it("keeps mobile table and basket in one scroll region with a full-width footer action", async () => {
    render(<Harness />);
    await screen.findByText(sku.title);
    const dialog = screen.getByRole("dialog", { name: "Подбор товара" });
    const header = dialog.querySelector("header")!;
    expect(within(header).getByRole("button", { name: "Перенести в документ" })).toHaveClass("hidden", "sm:inline-flex");
    const basket = dialog.querySelector("aside")!;
    expect(basket.parentElement).toHaveClass("flex-col", "overflow-y-auto", "sm:flex-row", "sm:overflow-hidden");
    expect(basket).toHaveClass("w-full", "border-t", "sm:w-[220px]", "sm:border-l");
    const footer = dialog.querySelector("footer")!;
    expect(within(footer).getByRole("button", { name: "Перенести в документ" })).toHaveClass("w-full", "sm:w-auto");
  });

  it("filters real category, voltage and inclusive capacity without hiding empty presets", async () => {
    const catalog = [
      { ...sku, category_id: 1, category_name: "Батареи", voltage_v: 3.2, capacity_ah: 2 },
      { ...sku, id: 2, code: "B2", title: "Товар Б", category_id: 1, category_name: "Батареи", voltage_v: 3.2, capacity_ah: 45 },
      { ...sku, id: 3, code: "C3", title: "Товар В", category_id: 2, category_name: "Зарядные", voltage_v: 12, capacity_ah: null },
      { ...sku, id: 4, code: "D4", title: "Товар Г", category_id: null, category_name: null, voltage_v: null, capacity_ah: null },
    ];
    mockCatalog(catalog);
    render(<Harness />);
    await screen.findByText("Товар Г");
    const category = screen.getByRole("group", { name: "Категория" });
    const volts = screen.getByRole("group", { name: "Напряжение" });
    const capacity = screen.getByRole("group", { name: "Ёмкость" });
    expect(within(volts).getByRole("button", { name: "3.2 В" })).toBeInTheDocument();
    expect(within(volts).getByRole("button", { name: "48 В" })).toBeDisabled();
    expect(within(capacity).getByRole("button", { name: "5–45 Ач" })).toHaveAttribute(
      "title", "Ёмкость от 5 до 45 Ач, обе границы включены",
    );
    expect(within(capacity).getByRole("button", { name: "45–60 Ач" })).toHaveAttribute(
      "title", "Ёмкость от 45 до 60 Ач, обе границы включены",
    );
    fireEvent.click(within(category).getByRole("button", { name: "Батареи" }));
    fireEvent.click(within(volts).getByRole("button", { name: "3.2 В" }));
    fireEvent.click(within(capacity).getByRole("button", { name: "2–3 Ач" }));
    expect(screen.getByText("Товар А")).toBeInTheDocument();
    expect(screen.queryByText("Товар Б")).toBeNull();
    fireEvent.click(within(capacity).getByRole("button", { name: "45–60 Ач" }));
    expect(screen.getByText("Товар Б")).toBeInTheDocument();
    expect(screen.queryByText("Товар А")).toBeNull();
    expect(within(volts).getByRole("button", { name: "48 В" })).toBeDisabled();
    fireEvent.click(within(volts).getByRole("button", { name: "Все" }));
    expect(screen.getByText("Товар Б")).toBeInTheDocument();
    expect(within(capacity).getByRole("button", { name: "45–60 Ач" })).toBeInTheDocument();
  });

  it("filters a parent across subgroups and intersects stock and measurements", async () => {
    const parent = { id: 10, name: "Батареи" };
    const cell = { id: 11, name: "Ячейки" };
    const pack = { id: 12, name: "Сборки" };
    const catalog = [
      { ...sku, category_id: cell.id, category_name: cell.name, category_path: [parent, cell], voltage_v: 3.2, capacity_ah: 2 },
      { ...sku, id: 2, code: "B2", title: "Товар Б", category_id: pack.id, category_name: pack.name,
        category_path: [parent, pack], voltage_v: 3.2, capacity_ah: 3 },
      // Invalid path ending in another leaf must not include the old parent.
      { ...sku, id: 3, code: "C3", title: "Товар В", category_id: 13, category_name: "Зарядные",
        category_path: [parent, cell], voltage_v: 3.2, capacity_ah: 2 },
    ];
    mockCatalog(catalog, { outOfStockIds: [2] });
    render(<Harness />);
    await screen.findByText("Товар В");
    const categories = within(screen.getByRole("group", { name: "Категория" }));
    const batteries = categories.getByRole("button", { name: "Батареи" });
    fireEvent.click(batteries);
    expect(batteries).toHaveAttribute("aria-pressed", "true");
    expect(batteries).toHaveTextContent("2");
    expect(screen.getByText("Товар А")).toBeInTheDocument();
    expect(screen.getByText("Товар Б")).toBeInTheDocument();
    expect(screen.queryByText("Товар В")).toBeNull();
    fireEvent.click(categories.getByRole("button", { name: "Сборки" }));
    expect(screen.queryByText("Товар А")).toBeNull();
    expect(screen.getByText("Товар Б")).toBeInTheDocument();
    fireEvent.click(batteries);
    fireEvent.click(within(screen.getByRole("group", { name: "Напряжение" })).getByRole("button", { name: "3.2 В" }));
    fireEvent.click(within(screen.getByRole("group", { name: "Ёмкость" })).getByRole("button", { name: "2–3 Ач" }));
    await screen.findByText("Товар Б");
    await chooseWarehouse();
    fireEvent.click(screen.getByRole("checkbox", { name: /в наличии/i }));
    await waitFor(() => expect(screen.queryByText("Товар Б")).toBeNull());
    expect(screen.getByText("Товар А")).toBeInTheDocument();
    expect(batteries).toHaveTextContent("1");
  });

  it("includes both capacity boundaries, counts overlaps, and combines search/category/voltage", async () => {
    const capacitySku = (
      id: number,
      code: string,
      title: string,
      capacity_ah: number | null,
      voltage_v = 3.2,
      category_id = 1,
      category_name = "Батареи",
    ) => ({ ...sku, id, code, title, capacity_ah, voltage_v, category_id, category_name });
    const catalog = [
      capacitySku(101, "CAP-1", "Граница 1", 1),
      capacitySku(102, "CAP-15", "Дробь 1.5", 1.5),
      capacitySku(103, "CAP-2", "Граница 2", 2),
      capacitySku(104, "CAP-25", "Дробь 2.5", 2.5),
      capacitySku(105, "CAP-3", "Граница 3", 3),
      capacitySku(106, "CAP-5", "Граница 5", 5),
      capacitySku(107, "CAP-45", "Граница 45", 45),
      capacitySku(108, "CAP-60", "Граница 60", 60),
      capacitySku(109, "CAP-1000", "Высокая ёмкость", 1000.5),
      capacitySku(110, "CAP-0", "Нулевая ёмкость", 0),
      capacitySku(111, "CAP-NULL", "Неизвестная ёмкость", null),
      capacitySku(112, "CAP-NAN", "Не число", Number.NaN),
      capacitySku(113, "CAP-INF", "Бесконечность", Number.POSITIVE_INFINITY),
      capacitySku(114, "CAP-NEG-INF", "Минус бесконечность", Number.NEGATIVE_INFINITY),
      capacitySku(115, "CAP-NEG", "Отрицательная ёмкость", -1),
      capacitySku(116, "CAP-25-12V", "Другой вольтаж", 2.5, 12),
      capacitySku(117, "CAP-OTHER", "Зарядное 2.5", 2.5, 3.2, 2, "Зарядные"),
    ];
    mockCatalog(catalog);
    render(<Harness />);
    await screen.findByText("Граница 60");
    const categories = screen.getByRole("group", { name: "Категория" });
    const voltages = screen.getByRole("group", { name: "Напряжение" });
    const capacities = screen.getByRole("group", { name: "Ёмкость" });
    fireEvent.click(within(categories).getByRole("button", { name: "Батареи" }));

    const rangeButton = (label: string) => within(capacities).getByRole("button", { name: label });
    expect(within(rangeButton("до 1 Ач")).getByText("1")).toBeInTheDocument();
    expect(within(rangeButton("1–2 Ач")).getByText("3")).toBeInTheDocument();
    expect(within(rangeButton("2–3 Ач")).getByText("4")).toBeInTheDocument();
    expect(within(rangeButton("3–5 Ач")).getByText("2")).toBeInTheDocument();
    expect(within(rangeButton("5–45 Ач")).getByText("2")).toBeInTheDocument();
    expect(within(rangeButton("45–60 Ач")).getByText("2")).toBeInTheDocument();
    expect(within(rangeButton("от 1000 Ач")).getByText("1")).toBeInTheDocument();
    expect(rangeButton("до 1 Ач")).toHaveAttribute("title", expect.stringContaining("ноль и неизвестное значение не учитываются"));
    expect(rangeButton("от 1000 Ач")).toHaveAttribute("title", expect.stringContaining("без верхней границы"));

    fireEvent.click(rangeButton("5–45 Ач"));
    expect(screen.getAllByText("Граница 45")).toHaveLength(1);
    expect(screen.getByText("Граница 5")).toBeInTheDocument();
    expect(screen.queryByText("Граница 60")).toBeNull();
    fireEvent.click(rangeButton("45–60 Ач"));
    expect(screen.getAllByText("Граница 45")).toHaveLength(1);
    expect(screen.getByText("Граница 60")).toBeInTheDocument();
    expect(screen.queryByText("Граница 5")).toBeNull();

    fireEvent.click(rangeButton("Все"));
    fireEvent.change(screen.getByPlaceholderText(/Название \/ артикул/), { target: { value: "Граница" } });
    fireEvent.click(within(voltages).getByRole("button", { name: "3.2 В" }));
    fireEvent.click(rangeButton("2–3 Ач"));
    const rowsWithProductTitle = (title: string) => screen.getAllByRole("row").filter(row =>
      Array.from(row.querySelectorAll<HTMLElement>("[title]")).some(cell => cell.title === title));
    expect(rowsWithProductTitle("Граница 2")).toHaveLength(1);
    expect(rowsWithProductTitle("Граница 3")).toHaveLength(1);
    expect(rowsWithProductTitle("Дробь 2.5")).toHaveLength(0);
    expect(rowsWithProductTitle("Граница 1")).toHaveLength(0);
  });

  it("shows every voltage preset, actual DTO values, base counts and disabled zero choices", async () => {
    const catalog = [
      { ...sku, category_id: 1, category_name: "Батареи", voltage_v: 12, capacity_ah: 45 },
      { ...sku, id: 2, code: "B2", title: "Товар Б", category_id: 1, category_name: "Батареи", voltage_v: 12, capacity_ah: null },
      { ...sku, id: 3, code: "C3", title: "Товар В", category_id: 2, category_name: "Зарядные", voltage_v: 13.5, capacity_ah: 60 },
    ];
    mockCatalog(catalog);
    render(<Harness />);
    await screen.findByText("Товар В");
    const category = screen.getByRole("group", { name: "Категория" });
    const volts = screen.getByRole("group", { name: "Напряжение" });
    const capacity = screen.getByRole("group", { name: "Ёмкость" });
    for (const value of [1.2, 1.5, 2, 3, 3.2, 3.6, 3.7, 6, 7.2, 12, 24, 36, 48, 72, 80, 96, 13.5]) {
      expect(within(volts).getByRole("button", { name: `${value} В` })).toBeInTheDocument();
    }
    const empty = within(volts).getByRole("button", { name: "2 В" });
    expect(empty).toBeDisabled();
    expect(within(empty).getByText("0")).toBeInTheDocument();
    const twelve = within(volts).getByRole("button", { name: "12 В" });
    expect(within(twelve).getByText("2")).toBeInTheDocument();
    expect(twelve).toHaveClass("h-[30px]", "max-sm:h-9");
    fireEvent.click(twelve);
    expect(twelve).toHaveAttribute("aria-pressed", "true");
    expect(twelve).toHaveClass("bg-[#245cf5]", "text-white");
    expect(within(twelve).getByText("✓")).toBeInTheDocument();
    const fortyFive = within(capacity).getByRole("button", { name: "45–60 Ач" });
    expect(within(fortyFive).getByText("2")).toBeInTheDocument();
    fireEvent.click(fortyFive);
    expect(fortyFive).toHaveClass("bg-[#245cf5]", "text-white", "h-[30px]", "max-sm:h-9");
    expect(within(fortyFive).getByText("✓")).toBeInTheDocument();
    expect(screen.getByText("Товар А")).toBeInTheDocument();
    expect(screen.queryByText("Товар Б")).toBeNull();
    fireEvent.click(within(category).getByRole("button", { name: "Зарядные" }));
    expect(twelve).toBeEnabled(); // selected choice remains resettable despite zero base matches
    expect(within(twelve).getByText("0")).toBeInTheDocument();
    expect(screen.queryByText("Товар В")).toBeNull();
    fireEvent.click(within(volts).getByRole("button", { name: "Все" }));
    fireEvent.click(within(capacity).getByRole("button", { name: "Все" }));
    expect(screen.getByText("Товар В")).toBeInTheDocument();
    expect(within(volts).getByRole("button", { name: "13.5 В" })).toBeEnabled();
    expect(within(capacity).getByRole("button", { name: "60–80 Ач" })).toBeEnabled();
  });

  it.each(["with matches", "without matches"] as const)("keeps 1.2 V and 1.5 V presets visible and truthful %s", async mode => {
    const base = { ...sku, voltage_v: 12 };
    const lowVoltage = [
      { ...sku, id: 2, code: "V12", title: "Элемент 1.2 В", voltage_v: 1.2 },
      { ...sku, id: 3, code: "V15", title: "Элемент 1.5 В", voltage_v: 1.5 },
    ];
    mockCatalog(mode === "with matches" ? [base, ...lowVoltage] : [base]);
    render(<Harness />);
    await screen.findByText(base.title);
    const volts = screen.getByRole("group", { name: "Напряжение" });
    for (const item of lowVoltage) {
      const button = within(volts).getByRole("button", { name: `${item.voltage_v} В` });
      expect(button).toBeVisible();
      expect(within(button).getByText(mode === "with matches" ? "1" : "0")).toBeInTheDocument();
      if (mode === "with matches") {
        expect(button).toBeEnabled();
        fireEvent.click(button);
        expect(button).toHaveAttribute("aria-pressed", "true");
        expect(screen.getByText(item.title)).toBeInTheDocument();
        expect(screen.queryByText(base.title)).toBeNull();
        expect(screen.queryByText(lowVoltage.find(other => other.id !== item.id)!.title)).toBeNull();
      } else {
        expect(button).toBeDisabled();
        fireEvent.click(button);
        expect(button).toHaveAttribute("aria-pressed", "false");
        expect(within(volts).getByRole("button", { name: "Все" })).toHaveAttribute("aria-pressed", "true");
        expect(screen.getByText(base.title)).toBeInTheDocument();
      }
    }
    const twelve = within(volts).getByRole("button", { name: "12 В" });
    expect(twelve).toBeEnabled();
    fireEvent.click(twelve);
    expect(screen.getByText(base.title)).toBeInTheDocument();
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
  });

  it("keeps picked item while composing search and quick filters", async () => {
    const second = { ...sku, id: 2, code: "B2", title: "Товар Б", category_id: 1, category_name: "Батареи", voltage_v: 12, capacity_ah: 5 };
    mockCatalog([sku, second]);
    render(<Harness draftOnly />);
    await chooseWarehouse();
    fireEvent.click(await screen.findByText(sku.title));
    fireEvent.change(screen.getByLabelText("Цена за единицу"), { target: { value: "100" } });
    fireEvent.click(screen.getByRole("button", { name: /Добавить в подбор|Сохранить в подборе/ }));
    fireEvent.change(screen.getByPlaceholderText(/Название \/ артикул/), { target: { value: "Б" } });
    fireEvent.click(within(screen.getByRole("group", { name: "Напряжение" })).getByRole("button", { name: "12 В" }));
    expect(screen.getByTitle("Товар Б")).toBeInTheDocument();
    expect(screen.getByTitle("Изменить количество/цену")).toBeInTheDocument();
    fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]);
    await waitFor(() => expect(api.addDealItem).not.toHaveBeenCalled());
  });
  it("requires every ordinary search token, including one character, while preserving exact mode and picked rows", async () => {
    const first = { ...sku, code: "A-01", title: "A Orbit", voltage_v: 12, capacity_ah: 5 };
    const second = { ...sku, id: 2, code: "B-02", title: "Zenith", voltage_v: 24, capacity_ah: 5 };
    mockCatalog([first, second]);
    render(<Harness draftOnly />);
    await chooseWarehouse();
    expect(await screen.findByTitle(first.title)).toBeInTheDocument();
    expect(screen.getByTitle(second.title)).toBeInTheDocument();

    fireEvent.click(screen.getByText(first.title));
    fireEvent.change(screen.getByLabelText("Цена за единицу"), { target: { value: "100" } });
    fireEvent.click(screen.getByRole("button", { name: /Добавить в подбор|Сохранить в подборе/ }));

    const search = screen.getByPlaceholderText(/Название \/ артикул/);
    fireEvent.change(search, { target: { value: "A" } });
    expect(screen.getByText("A", { selector: "mark" })).toBeInTheDocument();
    expect(screen.queryByTitle(second.title)).toBeNull();
    fireEvent.change(search, { target: { value: "A Orbit" } });
    expect(screen.getByTitle(first.title)).toBeInTheDocument();
    expect(screen.queryByTitle(second.title)).toBeNull();
    fireEvent.click(within(screen.getByRole("group", { name: "Напряжение" })).getByRole("button", { name: "12 В" }));
    expect(screen.getByTitle(first.title)).toBeInTheDocument();
    expect(screen.queryByTitle(second.title)).toBeNull();
    expect(screen.getByTitle("Изменить количество/цену")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("checkbox", { name: /по точному соответствию/i }));
    fireEvent.change(search, { target: { value: "A-01" } });
    expect(screen.getByTitle(first.title)).toBeInTheDocument();
    expect(screen.queryByTitle(second.title)).toBeNull();
    fireEvent.change(search, { target: { value: "" } });
    expect(screen.getByTitle(first.title)).toBeInTheDocument();
    expect(screen.queryByTitle(second.title)).toBeNull();
    fireEvent.click(within(screen.getByRole("group", { name: "Напряжение" })).getByRole("button", { name: "Все", exact: true }));
    expect(screen.getByTitle(first.title)).toBeInTheDocument();
    expect(screen.getByTitle(second.title)).toBeInTheDocument();
    expect(screen.getByTitle("Изменить количество/цену")).toBeInTheDocument();
  });
  it("does not start feedback after an in-flight transfer outlives the picker", async () => {

    let finish!: (value: catalogItemApi.DealItemCatalogMutationAcknowledgement) => void;
    vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
    const picker = await renderConfirmed();
    fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]);
    await waitFor(() => expect(catalogItemApi.addCombinedCatalogOriginDealItem).toHaveBeenCalledTimes(1));
    const command = vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mock.calls[0][0];
    vi.useFakeTimers();
    try {
      picker.unmount();
      await act(async () => { finish(savedCombined(command).acknowledgement); });
      expect(vi.getTimerCount()).toBe(0);
      expect(catalogItemApi.reconcileCombinedCatalogOriginReceipt).not.toHaveBeenCalled();
    } finally { vi.clearAllTimers(); vi.useRealTimers(); }

  });

  it("cancels feedback timers when the picker unmounts", async () => {
    const picker = render(<Harness />);
    await screen.findByText(sku.title);
    vi.useFakeTimers();
    try {
      fireEvent.click(screen.getByText(sku.title));
      fireEvent.click(screen.getByRole("button", { name: "Добавить в подбор", exact: true }));
      expect(screen.getByText(`✓ Подобрано: ${sku.title}`)).toBeInTheDocument();
      picker.unmount();
      expect(vi.getTimerCount()).toBe(0);
    } finally {
      picker.unmount();
      vi.clearAllTimers();
      vi.useRealTimers();
    }
  });

  it("keeps newer feedback visible for its full lifetime", async () => {
    const picker = render(<Harness />);
    await screen.findByText(sku.title);
    vi.useFakeTimers();
    const add = () => {
      const table = screen.getByRole("table", { name: "Товары по складам" });
      fireEvent.click(within(table).getByTitle(sku.title));
      fireEvent.click(screen.getByRole("button", { name: /Добавить в подбор|Сохранить в подборе/ }));
    };
    try {
      add();
      act(() => vi.advanceTimersByTime(1000));
      add();
      act(() => vi.advanceTimersByTime(900));
      expect(screen.getByText(`✓ Подобрано: ${sku.title}`)).toBeInTheDocument();
      act(() => vi.advanceTimersByTime(1000));
      expect(screen.queryByText(`✓ Подобрано: ${sku.title}`)).not.toBeInTheDocument();
      expect(api.addDealItem).not.toHaveBeenCalled();
    } finally {
      picker.unmount();
      vi.clearAllTimers();
      vi.useRealTimers();
    }
  });

  it("ignores the second click on the quantity backdrop without closing either dialog", async () => {
    const onClose = vi.fn();
    render(<Harness onClose={onClose} />);
    fireEvent.click(await screen.findByText(sku.title));
    const quantityDialog = screen.getByRole("dialog", { name: `Количество и цена: ${sku.title}` });
    fireEvent.click(quantityDialog.parentElement!);
    expect(quantityDialog).toBeInTheDocument();
    expect(screen.getByRole("dialog", { name: "Подбор товара", exact: true })).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
    expect(api.addDealItem).not.toHaveBeenCalled();
  });

  it("cancels quantity entry without closing the picker or writing a document", async () => {
    const onClose = vi.fn();
    render(<Harness onClose={onClose} />);
    fireEvent.click(await screen.findByText(sku.title));
    const quantityDialog = screen.getByRole("dialog", { name: `Количество и цена: ${sku.title}` });
    fireEvent.click(within(quantityDialog).getByRole("button", { name: "Отмена" }));
    expect(quantityDialog).not.toBeInTheDocument();
    expect(screen.getByRole("dialog", { name: "Подбор товара", exact: true })).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
    expect(api.addDealItem).not.toHaveBeenCalled();
  });

  it("keeps two products with quantities/prices in the basket until explicit transfer", async () => {

    const second = { ...sku, id: 2, code: "B2", title: "Товар Б" };
    mockCatalog([sku, second]);
    const onClose = vi.fn(), onCommitted = vi.fn();
    render(<Harness onClose={onClose} onCommitted={onCommitted} />);
    await chooseWarehouse();
    for (const [item, qty] of [[sku, 3], [second, 2]] as const) {
      fireEvent.click(await screen.findByText(item.title));
      fireEvent.change(screen.getByLabelText("Количество товара"), { target: { value: String(qty) } });
      fireEvent.click(screen.getByRole("button", { name: "Добавить в подбор", exact: true }));
      expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
      expect(onClose).not.toHaveBeenCalled();
    }
    await confirmPricesAndOrigins();
    expect(screen.getAllByText("600.00 EUR").length).toBeGreaterThan(0);
    expect(onCommitted).not.toHaveBeenCalled();
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    const commands = vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mock.calls.map(([command]) => JSON.parse(command.bodyJson));
    expect(commands.map(body => [body.sku_id, body.qty])).toEqual([[1, "3.00"], [2, "2.00"]]);
    expect(commands.every(body => !Object.hasOwn(body, "unit_price"))).toBe(true);
    expect(api.addDealItem).not.toHaveBeenCalled();
    expect(onCommitted).toHaveBeenCalledTimes(1);

  });
});

describe("CatalogPickerModal — compact warehouse table", () => {
  it.each([
    [401, "auth", "Нет доступа к номенклатуре — выйдите и войдите через Keycloak (нужен JWT).", true],
    [403, "forbidden", "Нет доступа к каталогу. Обратитесь к администратору.", false],
  ] as const)("keeps HTTP %i catalog access guidance distinct", async (_httpStatus, code, message, showsLogin) => {
    const error = Object.assign(new Error("catalog access denied"), { name: "SkuCatalogError", code });
    vi.mocked(api.fetchSkuCatalog).mockRejectedValueOnce(error);
    render(<Harness />);
    await waitFor(() => expect(screen.getByText(message)).toBeInTheDocument());
    const login = screen.queryByRole("link", { name: "Войти через Keycloak" });
    if (showsLogin) expect(login).toHaveAttribute("href", "/login");
    else expect(login).not.toBeInTheDocument();
  });

  it("reorders prices and quantity with their actual cells and keeps quantity actions working", async () => {
    vi.mocked(api.fetchStock).mockResolvedValue([
      { ...stock, qty_available: 12, qty_reserved: 5, price: 150 },
      { ...stock, warehouse: "Дополнительный", qty_available: 4, qty_reserved: 1, price: 165 },
    ]);
    render(<Harness />);
    await screen.findByText(sku.title);
    await chooseWarehouse();
    fireEvent.click(screen.getByText("Столбцы"));
    for (let i = 0; i < 6; i++) fireEvent.click(screen.getByRole("button", { name: "Выше: Цены" }));
    for (let i = 0; i < 7; i++) fireEvent.click(screen.getByRole("button", { name: "Выше: В подбор" }));
    const table = screen.getByRole("table", { name: "Товары по складам" });
    expect(within(table).getAllByRole("columnheader").map(th => th.textContent)).toEqual(["В подбор", "Цены", "Наименование", "Склад", "Остаток", "Резерв", "Свободно"]);
    const cells = within(within(table).getByTitle(sku.title).closest("tr")!).getAllByRole("cell");
    expect(cells[1]).toHaveTextContent("—");
    expect(cells[3]).toHaveTextContent("Основной");
    expect(cells[4]).toHaveTextContent("10.00"); expect(cells[5]).toHaveTextContent("2.00"); expect(cells[6]).toHaveTextContent("8.00");
    fireEvent.click(within(cells[0]).getByRole("button", { name: "Подобрать" }));
    fireEvent.change(screen.getByLabelText("Количество товара"), { target: { value: "2" } });
    fireEvent.click(screen.getByRole("button", { name: "Добавить в подбор", exact: true }));
    const qtyCell = within(within(table).getByTitle(sku.title).closest("tr")!).getAllByRole("cell")[0];
    fireEvent.click(within(qtyCell).getByRole("button", { name: "+", exact: true }));
    expect(qtyCell).toHaveTextContent("3");
    expect(api.addDealItem).not.toHaveBeenCalled(); expect(api.createPriceQuote).not.toHaveBeenCalled();
  });

  it("accepts a typed pixel width after reorder and restores metadata-only layout on reopen", async () => {
    const first = render(<Harness />);
    await screen.findByText(sku.title);
    fireEvent.click(screen.getByText("Столбцы"));
    fireEvent.click(screen.getByRole("button", { name: "Выше: Цены" }));
    const input = screen.getByLabelText("Ширина в пикселях: Цены");
    fireEvent.change(input, { target: { value: "2" } });
    expect(input).toHaveValue(2);
    fireEvent.change(input, { target: { value: "205" } });
    fireEvent.blur(input);
    expect(screen.getByRole("separator", { name: "Ширина: Цены" })).toHaveAttribute("aria-valuenow", "205");
    const saved = JSON.parse(localStorage.getItem(PICKER_COLUMNS_KEY)!);
    expect(Object.keys(saved)).toEqual(["title", "code", "warehouse", "on", "reserved", "free", "price", "quantity"]);
    for (const entry of Object.values(saved)) expect(Object.keys(entry as object).sort()).toEqual(["order", "visible", "width"]);
    first.unmount(); render(<Harness />);
    const headers = within(screen.getByRole("table")).getAllByRole("columnheader");
    expect(headers.map(th => th.textContent)).toEqual(["Наименование", "Склад", "Остаток", "Резерв", "Цены", "Свободно", "В подбор"]);
    expect(screen.getByRole("separator", { name: "Ширина: Цены" })).toHaveAttribute("aria-valuenow", "205");
  });

  it("hides and reveals optional stock/price columns without changing their chosen order", async () => {
    render(<Harness />); await screen.findByText(sku.title);
    fireEvent.click(screen.getByText("Столбцы"));
    fireEvent.click(screen.getByRole("button", { name: "Выше: Цены" }));
    for (const name of ["Цены", "Остаток"]) fireEvent.click(screen.getByRole("checkbox", { name, exact: true }));
    expect(within(screen.getByRole("table")).queryByRole("columnheader", { name: "Цены" })).not.toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "Наименование", exact: true })).toBeDisabled();
    expect(screen.getByRole("checkbox", { name: "В подбор", exact: true })).toBeDisabled();
    for (const name of ["Цены", "Остаток"]) fireEvent.click(screen.getByRole("checkbox", { name, exact: true }));
    expect(within(screen.getByRole("table")).getAllByRole("columnheader").map(th => th.textContent)).toEqual(["Наименование", "Склад", "Остаток", "Резерв", "Цены", "Свободно", "В подбор"]);
  });

  it("resets custom order, width and visibility together", async () => {
    render(<Harness />); await screen.findByText(sku.title);
    fireEvent.click(screen.getByText("Столбцы"));
    fireEvent.click(screen.getByRole("button", { name: "Выше: Цены" }));
    fireEvent.change(screen.getByLabelText("Ширина: Цены", { selector: "input" }), { target: { value: "220" } });
    fireEvent.click(screen.getByLabelText("Код", { exact: true }));
    fireEvent.click(screen.getByRole("button", { name: "Сбросить столбцы" }));
    expect(within(screen.getByRole("table")).getAllByRole("columnheader").map(th => th.textContent)).toEqual(["Наименование", "Склад", "Остаток", "Резерв", "Свободно", "Цены", "В подбор"]);
    expect(screen.getByRole("separator", { name: "Ширина: Цены" })).toHaveAttribute("aria-valuenow", "135");
    expect(screen.getByLabelText("Код", { exact: true })).not.toBeChecked();
  });

  it("keeps manual agreed price outside warehouse price stacks", async () => {
    vi.mocked(api.fetchStock).mockResolvedValue([
      { ...stock, warehouse: "Склад 1", price: 150 }, { ...stock, warehouse: "Склад 1", price: 160 },
      { ...stock, warehouse: "Склад 2", qty_available: 5, price: 170 },
    ]);
    render(<Harness draftOnly />);
    await chooseWarehouse();
    fireEvent.click(await screen.findByText(sku.title));
    fireEvent.change(screen.getByLabelText("Цена за единицу"), { target: { value: "180" } });
    fireEvent.click(screen.getByRole("button", { name: /Добавить в подбор|Сохранить в подборе/ }));
    const table = screen.getByRole("table", { name: "Товары по складам" });
    const cells = within(within(table).getByTitle(sku.title).closest("tr")!).getAllByRole("cell");
    expect(cells[0]).toHaveTextContent("Цена в подборе: 180.00 BYN");
    expect(cells[5]).not.toHaveTextContent("180");
    expect(cells[5]).toHaveTextContent("—");
    expect(cells[5]).not.toHaveTextContent("150.00 BYN");
  });
  it("shows the current confirmed EUR capture in the table and hides it after the date changes", async () => {
    render(<Harness initialQty={1} />);
    await chooseWarehouse();
    await confirmPrices();
    const table = screen.getByRole("table", { name: "Товары по складам" });
    const priceCell = within(within(table).getByTitle(sku.title).closest("tr")!).getAllByRole("cell")[5];
    await waitFor(() => expect(priceCell).toHaveTextContent("120.00 EUR"));
    expect(priceCell).not.toHaveTextContent("120.00 BYN");
    expect(priceCell).not.toHaveTextContent("150.00 BYN");

    fireEvent.click(screen.getByRole("button", { name: "Изменить условия" }));
    fireEvent.change(screen.getByLabelText("Дата цены"), { target: { value: "2026-11-08" } });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Применить условия" })); });
    await waitFor(() => expect(priceCell).toHaveTextContent("—"));
    expect(priceCell).not.toHaveTextContent("120.00 EUR");
  });

  it("invalidates the prior price when a fresh context changes before reconfirmation", async () => {
    const { getLatest, priceCell } = await renderTwoRowsWithManualLots();
    expectTwoManualOrigins(getLatest());

    vi.mocked(priceApi.prepareCatalogAddFromCurrentPrice).mockClear();
    vi.mocked(priceApi.fetchDealCatalogPriceContext).mockResolvedValueOnce({ ...contextFixture(),
      catalog_price_currency: "USD", organization_default_currency: "USD", organization_default_revision: 2,
      currency: "USD", currency_source: "deal", edit_token: "b".repeat(64) });
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Проверить и подтвердить цену" })[0]); });

    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Условия сделки изменились"));
    await waitFor(() => expect(priceCell).toHaveTextContent("—"));
    expect(priceCell).not.toHaveTextContent("120.00 EUR");
    const latest = getLatest();
    for (const row of latest.rows) expect(latest.catalogDraft!.rows[row.rowKey!]).toMatchObject({
      priceConfirmed: false, priceSnapshot: undefined,
      priorPriceSnapshot: { currency: "EUR", as_of: "2026-11-07", version: { gross_unit: "120.00" } },
    });
    expect(screen.getAllByText(/Прежний снимок:/)).toHaveLength(2);
    expectTwoManualOrigins(getLatest());
    expect(priceApi.prepareCatalogAddFromCurrentPrice).not.toHaveBeenCalled();
    expectNoPickerWrites();
  });

  it("invalidates only the requested price after a fresh context read fails", async () => {
    const { getLatest, priceCell } = await renderTwoRowsWithManualLots();
    expectTwoManualOrigins(getLatest());
    const [first, second] = getLatest().rows;
    const firstKey = first.rowKey!, secondKey = second.rowKey!;

    vi.mocked(priceApi.prepareCatalogAddFromCurrentPrice).mockClear();
    vi.mocked(priceApi.fetchDealCatalogPriceContext).mockRejectedValueOnce(new Error("Свежие условия недоступны"));
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Проверить и подтвердить цену" })[0]); });

    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Свежие условия недоступны"));
    await waitFor(() => expect(priceCell).toHaveTextContent("—"));
    const latest = getLatest();
    expect(latest.catalogDraft!.rows[firstKey]).toMatchObject({ priceConfirmed: false, priceSnapshot: undefined,
      priorPriceSnapshot: { currency: "EUR", version: { gross_unit: "120.00" } } });
    expect(screen.getByText(/Прежний снимок:/)).toHaveTextContent("120.00 EUR");
    expect(latest.catalogDraft!.rows[secondKey]).toMatchObject({ priceConfirmed: true,
      priceSnapshot: { currency: "EUR", version: { gross_unit: "120.00" } } });
    expectTwoManualOrigins(getLatest());
    expect(priceApi.prepareCatalogAddFromCurrentPrice).not.toHaveBeenCalled();
    expectNoPickerWrites();
  });

  it("invalidates only the requested price after catalog price preparation fails", async () => {
    const { getLatest, priceCell } = await renderTwoRowsWithManualLots();
    expectTwoManualOrigins(getLatest());
    const [first, second] = getLatest().rows;
    const firstKey = first.rowKey!, secondKey = second.rowKey!;

    vi.mocked(priceApi.prepareCatalogAddFromCurrentPrice).mockClear().mockRejectedValueOnce(new Error("Снимок цены недоступен"));
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Проверить и подтвердить цену" })[0]); });

    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Снимок цены недоступен"));
    await waitFor(() => expect(priceCell).toHaveTextContent("—"));
    const latest = getLatest();
    expect(latest.catalogDraft!.rows[firstKey]).toMatchObject({ priceConfirmed: false, priceSnapshot: undefined,
      priorPriceSnapshot: { currency: "EUR", version: { gross_unit: "120.00" } } });
    expect(screen.getByText(/Прежний снимок:/)).toHaveTextContent("120.00 EUR");
    expect(latest.catalogDraft!.rows[secondKey]).toMatchObject({ priceConfirmed: true,
      priceSnapshot: { currency: "EUR", version: { gross_unit: "120.00" } } });
    expectTwoManualOrigins(getLatest());
    expect(priceApi.prepareCatalogAddFromCurrentPrice).toHaveBeenCalledTimes(1);
    expectNoPickerWrites();
  });

  it.each(["SKU", "date", "currency", "version/hash"] as const)("keeps the table price blank for a mismatched confirmed %s capture", async mismatch => {
    let latest!: ProductPickerState;
    render(<Harness initialQty={1} onState={picker => { latest = picker; }} />);
    await chooseWarehouse();
    await confirmPrices();
    const table = screen.getByRole("table", { name: "Товары по складам" });
    const priceCell = within(within(table).getByTitle(sku.title).closest("tr")!).getAllByRole("cell")[5];
    await waitFor(() => expect(priceCell).toHaveTextContent("120.00 EUR"));
    const row = latest.rows[0];
    const draft = latest.catalogDraft!;
    const capture = draft.rows[row.rowKey!]!.priceSnapshot!;
    const mismatched: priceApi.CatalogPriceAddCapture = mismatch === "SKU"
      ? { ...capture, sku_id: sku.id + 1, version: { ...capture.version, sku_id: sku.id + 1 } }
      : mismatch === "date"
        ? { ...capture, as_of: "2026-11-06", selection: { ...capture.selection, selected_on: "2026-11-06" } }
        : mismatch === "currency"
          ? { ...capture, currency: "USD", selection: { ...capture.selection, currency: "USD" }, version: { ...capture.version, currency: "USD" } }
          : { ...capture, selection: { ...capture.selection, content_digest: "c".repeat(64) } };
    act(() => latest.setCatalogRowDraft(draft.scope, row, { priceSnapshot: mismatched }));
    await waitFor(() => expect(priceCell).toHaveTextContent("—"));
    expect(priceCell).not.toHaveTextContent("120.00 EUR");
  });

  it("hides the table price when duplicate SKU rows have conflicting current versions", async () => {
    let latest!: ProductPickerState;
    render(<Harness initialQuantities={[1, 2]} onState={picker => { latest = picker; }} />);
    await chooseWarehouse();
    await confirmPrices();
    const table = screen.getByRole("table", { name: "Товары по складам" });
    const priceCell = within(within(table).getByTitle(sku.title).closest("tr")!).getAllByRole("cell")[5];
    await waitFor(() => expect(priceCell).toHaveTextContent("120.00 EUR"));
    await waitFor(() => expect(latest.rows).toHaveLength(2));
    const second = latest.rows[1];
    const draft = latest.catalogDraft!;
    const secondCapture = draft.rows[second.rowKey!]!.priceSnapshot!;
    const conflicting: priceApi.CatalogPriceAddCapture = {
      ...secondCapture,
      selection: { ...secondCapture.selection, version_id: 10, content_digest: "c".repeat(64) },
      version: { ...secondCapture.version, id: 10, revision: 2, gross_unit: "125.00", content_digest: "c".repeat(64) },
    };
    act(() => latest.setCatalogRowDraft(draft.scope, second, { priceSnapshot: conflicting }));
    await waitFor(() => expect(priceCell).toHaveTextContent("—"));
    expect(priceCell).not.toHaveTextContent("120.00 EUR");
    expect(priceCell).not.toHaveTextContent("125.00 EUR");
  });

  it("shows only native selected-warehouse stock and no 1C price fallback", async () => {
    vi.mocked(api.fetchStock).mockResolvedValue([
      { ...stock, qty_available: 12, qty_reserved: 5, price: 150 },
      { ...stock, warehouse: "Дополнительный", qty_available: 4, qty_reserved: 1, price: 165 },
    ]);
    render(<Harness />);
    const table = await screen.findByRole("table", { name: "Товары по складам" });
    await chooseWarehouse();
    const cells = within(within(table).getByText(sku.title).closest("tr")!).getAllByRole("cell");
    expect(cells[1]).toHaveTextContent("Основной");
    expect(cells[2]).toHaveTextContent("10.00");
    expect(cells[3]).toHaveTextContent("2.00");
    expect(cells[4]).toHaveTextContent("8.00");
    expect(cells[5]).toHaveTextContent("—");
  });

  it("shows unknown rather than zero when stock is unavailable", async () => {
    render(<Harness />);
    const table = screen.getByRole("table", { name: "Товары по складам" });
    await within(table).findByText(sku.title);
    const cells = within(within(table).getByText(sku.title).closest("tr")!).getAllByRole("cell");
    for (const cell of cells.slice(1, 6)) expect(cell).toHaveTextContent("—");
  });

  it("keeps long internal code hidden by default, abbreviates display and retains full hover text", async () => {
    const code = `SRC-${"1234567890".repeat(6)}`;
    mockCatalog([{ ...sku, code }]);
    render(<Harness />);
    await screen.findByText(sku.title);
    expect(screen.queryByTitle(code)).not.toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Код"));
    expect(screen.getByTitle(code)).toHaveTextContent("SRC-123…567890");
    expect(screen.getByRole("table")).toHaveClass("table-fixed");
  });

  it("resizes by keyboard, persists only layout and restores after reopening", async () => {
    const first = render(<Harness />);
    await screen.findByText(sku.title);
    const expectColumnNames = () => {
      const table = screen.getByRole("table", { name: "Товары по складам" });
      for (const name of ["Наименование", "Склад", "Остаток", "Резерв", "Свободно", "Цены", "В подбор"]) {
        expect(within(table).getByRole("columnheader", { name, exact: true })).toBeInTheDocument();
      }
    };
    expectColumnNames();
    fireEvent.keyDown(screen.getByRole("separator", { name: "Ширина: Наименование" }), { key: "ArrowRight" });
    expect(screen.getByRole("separator", { name: "Ширина: Наименование" })).toHaveAttribute("aria-valuenow", "290");
    expectColumnNames();
    expect(localStorage.setItem).toHaveBeenCalledWith(PICKER_COLUMNS_KEY, expect.not.stringContaining(sku.title));
    first.unmount(); render(<Harness />);
    expect(screen.getByRole("separator", { name: "Ширина: Наименование" })).toHaveAttribute("aria-valuenow", "290");
    expectColumnNames();
    fireEvent.click(screen.getByText("Столбцы"));
    fireEvent.click(screen.getByRole("button", { name: "Сбросить столбцы" }));
    expect(screen.getByRole("separator", { name: "Ширина: Наименование" })).toHaveAttribute("aria-valuenow", "280");
    expectColumnNames();
  });

  it("changes width by drag and stops listening after pointer release", async () => {
    vi.stubGlobal("PointerEvent", MouseEvent);
    render(<Harness />);
    await screen.findByText(sku.title);
    fireEvent.pointerDown(screen.getByRole("separator", { name: "Ширина: Наименование" }), { clientX: 200 });
    fireEvent.pointerMove(window, { clientX: 250 });
    fireEvent.pointerUp(window);
    fireEvent.pointerMove(window, { clientX: 500 });
    expect(screen.getByRole("separator", { name: "Ширина: Наименование" })).toHaveAttribute("aria-valuenow", "330");
  });

  it("paginates a large catalog and resets the page when searching", async () => {
    const skus = Array.from({ length: 101 }, (_, index) => ({ ...sku, id: index + 1, code: `C${index}`, title: `Позиция ${index}` }));
    mockCatalog(skus);
    render(<Harness />);
    await screen.findByText("Позиция 0");
    expect(screen.queryByText("Позиция 100")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Следующие товары" }));
    expect(screen.getByText("Позиция 100")).toBeInTheDocument();
    fireEvent.change(screen.getByPlaceholderText(/Название \/ артикул/), { target: { value: "Позиция 0" } });
    expect(screen.getByTitle("Позиция 0")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Предыдущие товары" })).toBeDisabled();
  });
});

describe("CatalogPickerModal — цена подбора", () => {
  it("lead: независимо редактирует цену и количество двух строк одного SKU", async () => {
    let latest!: ProductPickerState;
    render(<Harness draftOnly initialQuantities={[1, 2]} onState={picker => { latest = picker; }} />);
    await chooseWarehouse();
    await waitFor(() => expect(latest.rows).toHaveLength(2));
    act(() => { latest.setRowQty(latest.rows[0], 1, 100); latest.setRowQty(latest.rows[1], 2, 200); });
    fireEvent.click(screen.getAllByTitle("Изменить количество/цену")[0]);
    expect(screen.getByLabelText("Цена за единицу")).toHaveValue("100");
    fireEvent.change(screen.getByLabelText("Цена за единицу"), { target: { value: "125.50" } });
    fireEvent.change(screen.getByLabelText("Количество товара"), { target: { value: "3" } });
    fireEvent.click(screen.getByRole("button", { name: /Добавить в подбор|Сохранить в подборе/ }));
    fireEvent.click(screen.getAllByTitle("Изменить количество/цену")[1]);
    expect(screen.getByLabelText("Цена за единицу")).toHaveValue("200");
    expect(screen.getByLabelText("Количество товара")).toHaveValue("2");
    fireEvent.change(screen.getByLabelText("Цена за единицу"), { target: { value: "0" } });
    fireEvent.change(screen.getByLabelText("Количество товара"), { target: { value: "4" } });
    fireEvent.click(screen.getByRole("button", { name: /Добавить в подбор|Сохранить в подборе/ }));
    fireEvent.click(screen.getAllByTitle("Изменить количество/цену")[0]);
    expect(screen.getByLabelText("Цена за единицу")).toHaveValue("125.5");
    expect(screen.getByLabelText("Количество товара")).toHaveValue("3");
    fireEvent.click(screen.getByRole("button", { name: /Добавить в подбор|Сохранить в подборе/ }));
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    expect(latest.rows.map(row => [row.qty, row.priceOverride])).toEqual([[3, 125.5], [4, 0]]);
    expect(api.addDealItem).not.toHaveBeenCalled();
  });

  it.each(["125.50", "0"])("сохраняет ручную цену %s без складской базы", async (price) => {
    render(<Harness draftOnly />);
    await chooseWarehouse();
    fireEvent.click(await screen.findByText(sku.title));
    expect(screen.getByLabelText("Цена за единицу")).toHaveValue("");
    expect(screen.getByLabelText("Скидка, %")).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Цена за единицу"), { target: { value: price } });
    fireEvent.click(screen.getByRole("button", { name: /Добавить в подбор|Сохранить в подборе/ }));
    fireEvent.click(screen.getByTitle("Изменить количество/цену"));
    expect(screen.getByLabelText("Цена за единицу")).toHaveValue(String(Number(price)));
    fireEvent.click(screen.getByRole("button", { name: /Добавить в подбор|Сохранить в подборе/ }));
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    expect(api.addDealItem).not.toHaveBeenCalled();
  });

  it("пустая ручная цена остаётся null при повторном открытии и переносе", async () => {
    vi.mocked(api.fetchStock).mockResolvedValue([stock]);
    render(<Harness draftOnly />);
    await chooseWarehouse();
    fireEvent.click(await screen.findByText(sku.title));
    expect(screen.getByLabelText("Цена за единицу")).toHaveValue("");
    fireEvent.change(screen.getByLabelText("Цена за единицу"), { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: /Добавить в подбор|Сохранить в подборе/ }));
    expect(screen.getAllByText(/Цена не подтверждена/).length).toBeGreaterThan(0);
    fireEvent.click(screen.getByTitle("Изменить количество/цену"));
    expect(screen.getByLabelText("Цена за единицу")).toHaveValue("");
    fireEvent.click(screen.getByRole("button", { name: /Добавить в подбор|Сохранить в подборе/ }));
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    expect(api.addDealItem).not.toHaveBeenCalled();
    expect(api.createPriceQuote).not.toHaveBeenCalled();
  });

  it.each(["-1", "ошибка"])("не подтверждает некорректную цену %s", async (price) => {
    render(<Harness draftOnly />);
    fireEvent.click(await screen.findByText(sku.title));
    fireEvent.change(screen.getByLabelText("Цена за единицу"), { target: { value: price } });
    expect(screen.getByRole("alert")).toHaveTextContent("Укажите цену не меньше нуля");
    expect(screen.getByRole("button", { name: /Добавить в подбор|Сохранить в подборе/ })).toBeDisabled();
    expect(api.addDealItem).not.toHaveBeenCalled();
  });

  // G03b: native price/cost absent; retain this regression for the verified pricing slice.
  it.skip("скидка рассчитывает net-цену один раз, перенос сохраняет её", async () => {
    vi.mocked(api.fetchStock).mockResolvedValue([stock]);
    render(<Harness />);
    fireEvent.click(await screen.findByText(sku.title));
    fireEvent.change(screen.getByLabelText("Скидка, %"), { target: { value: "20" } });
    expect(screen.getByLabelText("Цена за единицу")).toHaveValue("120");
    fireEvent.click(screen.getByRole("button", { name: /Добавить в подбор|Сохранить в подборе/ }));
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    expect(api.addDealItem).toHaveBeenCalledWith("d1", 1, 1, 120);
  });

  it.skip.each([
    [100.50, "5", 95.48],
    [100.50, "0", 100.50],
    [1.005, "0", 1.01],
    [10.075, "0", 10.08],
    [1.0049, "0", 1],
  ])("округляет скидку HALF_UP до копеек: %s минус %s%% → %s", async (base, discount, price) => {
    vi.mocked(api.fetchStock).mockResolvedValue([{ ...stock, price: base }]);
    render(<Harness />);
    fireEvent.click(await screen.findByText(sku.title));
    if (discount === "0") fireEvent.change(screen.getByLabelText("Скидка, %"), { target: { value: "1" } });
    fireEvent.change(screen.getByLabelText("Скидка, %"), { target: { value: discount } });
    expect(screen.getByLabelText("Цена за единицу")).toHaveValue(String(price));
    fireEvent.click(screen.getByRole("button", { name: /Добавить в подбор|Сохранить в подборе/ }));
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    expect(api.addDealItem).toHaveBeenCalledWith("d1", 1, 1, price);
  });

  it("при частичном переносе оставляет false/rejected строки и повторяет только их", async () => {

    const skus = [sku, { ...sku, id: 2, code: "B2", title: "Товар Б" }, { ...sku, id: 3, code: "C3", title: "Товар В" }];
    mockCatalog(skus);
    const add = vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem);
    add.mockImplementationOnce(async command => savedCombined(command).acknowledgement)
      .mockRejectedValueOnce(new catalogItemApi.DealItemCatalogApiError("validation", 422));
    const onCommitted = vi.fn();
    render(<Harness onCommitted={onCommitted} />); await chooseWarehouse();
    for (const selected of skus) {
      fireEvent.click(await screen.findByText(selected.title));
      fireEvent.click(screen.getByRole("button", { name: "Добавить в подбор" }));
    }
    await confirmPricesAndOrigins();
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    expect(screen.getByRole("alert")).toHaveTextContent("Перенесено позиций: 1/3");
    expect(screen.getAllByTitle("Изменить количество/цену")).toHaveLength(2);
    expect(screen.queryByText(/✅ Перенесено/)).toBeNull(); expect(onCommitted).not.toHaveBeenCalled();
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    expect(add.mock.calls.map(([command]) => JSON.parse(command.bodyJson).sku_id)).toEqual([1, 2, 2, 3]);
    expect(screen.queryByRole("alert")).toBeNull(); expect(onCommitted).toHaveBeenCalledTimes(1);
    expect(api.addDealItem).not.toHaveBeenCalled();

  });

  it("rejection снимает busy, сохраняет ввод и разрешает успешный повтор", async () => {

    let reject!: (error: Error) => void;
    const add = vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem);
    add.mockReturnValueOnce(new Promise((_, fail) => { reject = fail; }));
    const onClose = vi.fn(), onCommitted = vi.fn();
    await renderConfirmed(1, { onClose, onCommitted });
    const transfer = screen.getAllByRole("button", { name: "Перенести в документ" })[0];
    fireEvent.click(transfer);
    await waitFor(() => expect(add).toHaveBeenCalledTimes(1));
    fireEvent.keyDown(window, { key: "Escape" }); expect(onClose).not.toHaveBeenCalled();
    const first = add.mock.calls[0][0];
    await act(async () => { reject(new catalogItemApi.DealItemCatalogApiError("unconfirmed")); });
    expect(screen.getByRole("alert")).toHaveTextContent("Перенесено позиций: 0/1");
    expect(transfer).toBeEnabled(); expect(onCommitted).not.toHaveBeenCalled();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Повторить сохранённые запросы" })); });
    expect(add).toHaveBeenCalledTimes(2);
    expect(add.mock.calls[1][0].requestKey).toBe(first.requestKey);
    expect(add.mock.calls[1][0].bodyJson).toBe(first.bodyJson);
    expect(screen.queryByTitle("Изменить количество/цену")).toBeNull();
    expect(api.addDealItem).not.toHaveBeenCalled();

  });

  it("повтор заказа с двумя строками одного SKU переносит повторно только отклонённую строку", async () => {

    vi.mocked(catalogItemApi.fetchCatalogRepeatContext).mockResolvedValue({
      version: 1, catalog_context: { organization_id: 1, installation_revision: 1 },
      target: { id: 5, crm_client_id: null, crm_contact_id: null, counterparty_id: 1, branch_id: null, owner_id: 1 },
      source: { id: 4, crm_client_id: null, crm_contact_id: null, counterparty_id: 1, branch_id: null, owner_id: 1 },
      items: [9, 10].map(id => ({ id, deal_id: 4, sku_id: sku.id, code: sku.code, unit: sku.unit, qty: "1.00" })),
      empty: false,
    });
    const add = vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem);
    add.mockImplementationOnce(async command => savedCombined(command).acknowledgement)
      .mockRejectedValueOnce(new catalogItemApi.DealItemCatalogApiError("validation", 422));
    const onCommitted = vi.fn(); render(<Harness dealId="5" onCommitted={onCommitted} />); await chooseWarehouse();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Прошлый заказ" })); });
    expect(screen.getAllByTitle("Изменить количество/цену")).toHaveLength(2);
    await confirmPricesAndOrigins();
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    expect(screen.getByRole("alert")).toHaveTextContent("Перенесено позиций: 1/2");
    expect(screen.getAllByTitle("Изменить количество/цену")).toHaveLength(1);
    expect(onCommitted).not.toHaveBeenCalled();
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    expect(add).toHaveBeenCalledTimes(3);
    expect(add.mock.calls.map(([command]) => JSON.parse(command.bodyJson).repeat_context.source_item.id)).toEqual([9, 10, 10]);
    expect(add.mock.calls.every(([command]) => !Object.hasOwn(JSON.parse(command.bodyJson), "unit_price"))).toBe(true);
    expect(onCommitted).toHaveBeenCalledTimes(1);

  });

  it.skip("после частичного переноса сохраняет необходимость согласования уже перенесённых строк", async () => {
    const second = { ...sku, id: 2, code: "B2", title: "Товар Б" };
    mockCatalog([sku, second]);
    vi.mocked(api.fetchStock).mockResolvedValue([
      { ...stock, price: 100, cost: 100 },
      { ...stock, sku_code: second.code, price: 100, cost: 0 },
    ]);
    vi.mocked(api.addDealItem).mockResolvedValueOnce(true).mockResolvedValueOnce(false);
    const onCommitted = vi.fn();
    render(<Harness onCommitted={onCommitted} />);
    fireEvent.click(await screen.findByText(sku.title));
    fireEvent.change(screen.getByLabelText("Количество товара"), { target: { value: "10" } });
    fireEvent.click(screen.getByRole("button", { name: /Добавить в подбор|Сохранить в подборе/ }));
    fireEvent.click(screen.getByText(second.title));
    fireEvent.click(screen.getByRole("button", { name: /Добавить в подбор|Сохранить в подборе/ }));
    fireEvent.click(screen.getAllByRole("button", { name: /Перенести → согласовать скидку/ })[0]);
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Да, перенести (на согласование)" })[0]); });
    expect(screen.getByRole("alert")).toHaveTextContent("Перенесено позиций: 1/2");
    expect(api.requestApproval).not.toHaveBeenCalled();
    expect(onCommitted).not.toHaveBeenCalled();
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: /Перенести → согласовать скидку/ })[0]); });
    expect(vi.mocked(api.addDealItem).mock.calls.map((args) => args[1])).toEqual([1, 2, 2]);
    expect(api.requestApproval).toHaveBeenCalledExactlyOnceWith("d1", "deal.discount");
    expect(onCommitted).toHaveBeenCalledTimes(1);
  });

  it.skip.each(["false", "rejection"])("повторяет только согласование после %s без повторного POST товара", async (failure) => {
    vi.mocked(api.fetchStock).mockResolvedValue([{ ...stock, cost: 145 }]);
    const approval = vi.mocked(api.requestApproval);
    if (failure === "false") approval.mockResolvedValueOnce(false);
    else approval.mockRejectedValueOnce(new Error("network"));
    const onCommitted = vi.fn();
    render(<Harness onCommitted={onCommitted} />);
    fireEvent.click(await screen.findByText(sku.title));
    fireEvent.click(screen.getByRole("button", { name: /Добавить в подбор|Сохранить в подборе/ }));
    fireEvent.click(screen.getAllByRole("button", { name: /Перенести → согласовать скидку/ })[0]);
    expect(api.addDealItem).not.toHaveBeenCalled();
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Да, перенести (на согласование)" })[0]); });
    expect(screen.getByRole("alert")).toHaveTextContent("не удалось отправить скидку на согласование");
    expect(screen.queryByText(/✅/)).toBeNull();
    expect(onCommitted).not.toHaveBeenCalled();
    expect(screen.getAllByRole("button", { name: "Повторить согласование" })[0]).toBeEnabled();
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Повторить согласование" })[0]); });
    expect(api.addDealItem).toHaveBeenCalledTimes(1);
    expect(approval).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(onCommitted).toHaveBeenCalledTimes(1);
    expect(screen.getByText(/✅ Позиции сохранены · скидка отправлена/)).toBeInTheDocument();
  });

  it("Escape вызывает актуальное сохранение родителя", async () => {
    const first = vi.fn();
    const next = vi.fn();
    const { rerender } = render(<Harness onClose={first} />);
    await screen.findByText(sku.title);
    rerender(<Harness onClose={next} />);
    fireEvent.keyDown(window, { key: "Escape" });
    await waitFor(() => expect(next).toHaveBeenCalledTimes(1));
    expect(first).not.toHaveBeenCalled();
  });

  it("keeps multi-source choices unconfirmed through warehouse round-trip, then binds exact origins to the saved item", async () => {
    mockCatalog([sku], { warehouses: [warehouse, secondWarehouse] });
    const facts = originFacts([choice(101, 201, "1.00"), choice(102, 202, "6.00")]);
    vi.mocked(originApi.fetchCatalogOriginChoices).mockResolvedValue(facts);
    vi.stubGlobal("crypto", { randomUUID: vi.fn(() => "123e4567-e89b-42d3-a456-426614174000") });
    vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mockImplementation(async command => {
      const saved = savedCombined(command);
      vi.mocked(catalogItemApi.fetchDealItemsStrict).mockResolvedValue([saved.currentItem as never]);
      return saved.acknowledgement as never;
    });
    const onItemsCommitted = vi.fn();
    render(<Harness dealId="1" onItemsCommitted={onItemsCommitted} />);
    await addFiveUnitRow();
    fireEvent.click(screen.getByRole("button", { name: "Партии" }));
    await screen.findByLabelText("Количество из поступления RC-101");
    const first = screen.getByLabelText("Количество из поступления RC-101");
    const second = screen.getByLabelText("Количество из поступления RC-102");
    expect(first).toHaveValue("");
    expect(second).toHaveValue("");
    fireEvent.change(second, { target: { value: "5" } });
    if (screen.queryByRole("button", { name: "Обновить источники" })) { await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Обновить источники" })); }); }
    fireEvent.click(screen.getByRole("button", { name: "Подтвердить распределение" }));
    expect(screen.getByText("Распределение проверено для 5.00")).toBeInTheDocument();

    fireEvent.click(screen.getByTitle("Изменить количество/цену"));
    fireEvent.change(screen.getByLabelText("Количество товара"), { target: { value: "6" } });
    fireEvent.click(screen.getByRole("button", { name: "Сохранить в подборе" }));
    expect(screen.queryByText("Распределение проверено для 5.00")).toBeNull();
    fireEvent.click(screen.getByTitle("Изменить количество/цену"));
    fireEvent.change(screen.getByLabelText("Количество товара"), { target: { value: "5" } });
    fireEvent.click(screen.getByRole("button", { name: "Сохранить в подборе" }));
    expect(screen.queryByText("Распределение проверено для 5.00")).toBeNull();
    if (screen.queryByRole("button", { name: "Обновить источники" })) { await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Обновить источники" })); }); }
    fireEvent.click(screen.getByRole("button", { name: "Подтвердить распределение" }));
    expect(screen.getByText("Распределение проверено для 5.00")).toBeInTheDocument();

    const warehouseSelect = screen.getByRole("combobox", { name: "Склад для подбора" });
    fireEvent.change(warehouseSelect, { target: { value: "2" } });
    await waitFor(() => expect(warehouseSelect).toHaveValue("2"));
    await waitFor(() => expect(screen.queryByText("Проверяем склад…")).toBeNull());
    fireEvent.change(warehouseSelect, { target: { value: "1" } });
    await waitFor(() => expect(warehouseSelect).toHaveValue("1"));
    await waitFor(() => expect(screen.queryByText("Проверяем склад…")).toBeNull());
    expect(screen.queryByText("Распределение проверено для 5.00")).toBeNull();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Обновить источники" })); });
    expect(screen.getByLabelText("Количество из поступления RC-102")).toHaveValue("5");
    fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]);
    expect(await screen.findByRole("alert")).toHaveTextContent("подтвердите точную цену");
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();

    if (screen.queryByRole("button", { name: "Обновить источники" })) { await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Обновить источники" })); }); }
    fireEvent.click(screen.getByRole("button", { name: "Подтвердить распределение" }));
    expect(screen.getByText("Распределение проверено для 5.00")).toBeInTheDocument();
    await confirmPrices();
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    await screen.findByText(/✅ Перенесено в документ позиций: 1\/1/);
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).toHaveBeenCalledTimes(1);
    expect(catalogItemApi.fetchDealItemsStrict).toHaveBeenCalledWith(1);
    expect(onItemsCommitted).toHaveBeenCalledExactlyOnceWith("1");
    expect(api.addDealItem).not.toHaveBeenCalled();
    expect(api.createPriceQuote).not.toHaveBeenCalled();
    const command = vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mock.calls[0][0];
    const body = JSON.parse(command.bodyJson) as Record<string, unknown>;
    expect(Object.keys(body).sort()).toEqual(["catalog_context", "catalog_price_selection", "origin_selection", "qty", "request_key", "sku_id"]);
    expect(body).toMatchObject({
      sku_id: 1,
      qty: "5.00",
      request_key: command.requestKey,
      catalog_context: { organization_id: 1, installation_revision: 1 },
      origin_selection: { warehouses: [{
        warehouse_id: 1, warehouse: "Основной", warehouse_title: "Основной", qty: "5.00",
        origin_choices_digest: facts.digest,
        origin_slices: [{ source_movement_id: 102, receipt_line_id: 202, qty: "5.00" }],
      }] },
    });
    expect(command.bodyJson).not.toContain("receipt_id");
    expect(command.bodyJson).not.toContain("receipt_number");
  });

  it("keeps a manual edit made while refreshing source data", async () => {
    mockCatalog([sku]);
    const facts = originFacts([choice(101, 201, "3.00"), choice(102, 202, "6.00")]);
    const refresh = deferred<originApi.CatalogOriginFacts>();
    vi.mocked(originApi.fetchCatalogOriginChoices).mockResolvedValueOnce(facts).mockReturnValueOnce(refresh.promise);
    render(<Harness dealId="1" />);
    await addFiveUnitRow();
    fireEvent.click(screen.getByRole("button", { name: "Партии" }));
    const input = await screen.findByLabelText("Количество из поступления RC-101");
    fireEvent.click(screen.getByRole("button", { name: "Обновить источники" }));
    await screen.findByText("Проверяем выбранный склад и поступления…");
    fireEvent.change(input, { target: { value: "2" } });
    await act(async () => { refresh.resolve(facts); await refresh.promise; });
    await waitFor(() => expect(screen.queryByText("Проверяем выбранный склад и поступления…")).toBeNull());
    expect(screen.getByLabelText("Количество из поступления RC-101")).toHaveValue("2");
    expect(screen.queryByText("Распределение проверено для 5.00")).toBeNull();
  });

  it("does not confirm old sources during or after a failed refresh", async () => {
    mockCatalog([sku]);
    const facts = originFacts([{ ...choice(101, 201, "6.00"), arrival_date: "2026-11-01" }]);
    let rejectRefresh!: (reason: Error) => void;
    const pending = new Promise<originApi.CatalogOriginFacts>((_resolve, reject) => { rejectRefresh = reject; });
    vi.mocked(originApi.fetchCatalogOriginChoices).mockResolvedValueOnce(facts).mockReturnValueOnce(pending);
    render(<Harness dealId="1" />);
    await addFiveUnitRow();
    fireEvent.click(screen.getByRole("button", { name: "Партии" }));
    await screen.findByLabelText("Количество из поступления RC-101");
    fireEvent.click(screen.getByRole("button", { name: "Подтвердить распределение" }));
    expect(screen.getByText("Распределение проверено для 5.00")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Обновить источники" }));
    await screen.findByText("Проверяем выбранный склад и поступления…");
    expect(screen.getByRole("button", { name: "Подтвердить распределение" })).toBeDisabled();
    expect(screen.queryByText("Распределение проверено для 5.00")).toBeNull();
    await act(async () => { rejectRefresh(new Error("Учебная ошибка чтения")); });
    expect(await screen.findByText("Учебная ошибка чтения")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Подтвердить распределение" })).toBeDisabled();
    expect(screen.queryByText("Распределение проверено для 5.00")).toBeNull();
  });

  it("proposes oldest dated lots but leaves confirmation to the seller", async () => {
    mockCatalog([sku]);
    vi.mocked(originApi.fetchCatalogOriginChoices).mockResolvedValue(originFacts([
      { ...choice(101, 201, "6.00"), arrival_date: "2026-11-02" },
      { ...choice(102, 202, "4.00"), arrival_date: "2026-11-01" },
    ]));
    vi.stubGlobal("crypto", { randomUUID: vi.fn(() => "123e4567-e89b-42d3-a456-426614174000") });
    vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mockImplementation(async command => {
      const saved = savedCombined(command);
      vi.mocked(catalogItemApi.fetchDealItemsStrict).mockResolvedValue([saved.currentItem as never]);
      return saved.acknowledgement as never;
    });
    render(<Harness dealId="1" />);
    await addFiveUnitRow();
    fireEvent.click(screen.getByRole("button", { name: "Партии" }));
    const old = await screen.findByLabelText("Количество из поступления RC-102");
    expect(old).toHaveValue("4.00");
    expect(screen.getByLabelText("Количество из поступления RC-101")).toHaveValue("1.00");
    expect(screen.queryByText("Распределение проверено для 5.00")).toBeNull();
    fireEvent.change(old, { target: { value: "" } });
    fireEvent.change(screen.getByLabelText("Количество из поступления RC-101"), { target: { value: "5" } });
    fireEvent.click(screen.getByRole("button", { name: "Подтвердить распределение" }));
    expect(screen.getByText("Распределение проверено для 5.00")).toBeInTheDocument();
    await confirmPrices();
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    await screen.findByText(/✅ Перенесено в документ позиций: 1\/1/);
    const command = vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mock.calls[0][0];
    expect(JSON.parse(command.bodyJson).origin_selection.warehouses[0].origin_slices)
      .toEqual([{ source_movement_id: 101, receipt_line_id: 201, qty: "5.00" }]);
    expect(originApi.fetchCatalogOriginChoicesV2).toHaveBeenCalledTimes(2);
  });

  it("recalculates an automatic allocation after the quantity changes and sources are reloaded", async () => {
    mockCatalog([sku]);
    vi.mocked(originApi.fetchCatalogOriginChoices).mockResolvedValue(originFacts([
      { ...choice(101, 201, "6.00"), arrival_date: "2026-11-02" },
      { ...choice(102, 202, "4.00"), arrival_date: "2026-11-01" },
    ]));
    render(<Harness dealId="1" />);
    await addFiveUnitRow();
    fireEvent.click(screen.getByRole("button", { name: "Партии" }));
    expect(await screen.findByLabelText("Количество из поступления RC-101")).toHaveValue("1.00");
    fireEvent.click(screen.getByRole("button", { name: "Подтвердить распределение" }));
    fireEvent.click(screen.getByTitle("Изменить количество/цену"));
    fireEvent.change(screen.getByLabelText("Количество товара"), { target: { value: "6" } });
    fireEvent.click(screen.getByRole("button", { name: "Сохранить в подборе" }));
    expect(screen.queryByText("Распределение проверено для 5.00")).toBeNull();
    await waitFor(() => expect(screen.getByLabelText("Количество из поступления RC-101")).toHaveValue("2.00"));
    expect(screen.getByLabelText("Количество из поступления RC-102")).toHaveValue("4.00");
    expect(screen.queryByText("Распределение проверено для 6.00")).toBeNull();
    fireEvent.change(screen.getByLabelText("Количество из поступления RC-101"), { target: { value: "3" } });
    fireEvent.click(screen.getByTitle("Изменить количество/цену"));
    fireEvent.change(screen.getByLabelText("Количество товара"), { target: { value: "7" } });
    fireEvent.click(screen.getByRole("button", { name: "Сохранить в подборе" }));
    await waitFor(() => expect(originApi.fetchCatalogOriginChoicesV2).toHaveBeenCalledTimes(3));
    await waitFor(() => expect(screen.queryByText("Проверяем выбранный склад и поступления…")).toBeNull());
    await waitFor(() => expect(screen.getByLabelText("Количество из поступления RC-101")).toHaveValue("3"));
    expect(screen.getByLabelText("Количество из поступления RC-102")).toHaveValue("4.00");
    expect(screen.queryByText("Распределение проверено для 7.00")).toBeNull();

    fireEvent.change(screen.getByLabelText("Количество из поступления RC-101"), { target: { value: "4" } });
    fireEvent.change(screen.getByLabelText("Количество из поступления RC-102"), { target: { value: "3" } });
    fireEvent.click(screen.getByRole("button", { name: "Подтвердить распределение" }));
    expect(screen.getByText("Распределение проверено для 7.00")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Распределить автоматически" }));
    expect(screen.getByLabelText("Количество из поступления RC-101")).toHaveValue("3.00");
    expect(screen.getByLabelText("Количество из поступления RC-102")).toHaveValue("4.00");
    expect(screen.queryByText("Распределение проверено для 7.00")).toBeNull();
    fireEvent.click(within(screen.getByRole("complementary")).getByRole("button", { name: "+" }));
    await waitFor(() => expect(screen.getByLabelText("Количество из поступления RC-101")).toHaveValue("4.00"));
    expect(screen.getByLabelText("Количество из поступления RC-102")).toHaveValue("4.00");
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
  });

  it("refreshes FIFO when basket plus or minus changes quantity", async () => {
    mockCatalog([sku]);
    vi.mocked(originApi.fetchCatalogOriginChoices).mockResolvedValue(originFacts([
      { ...choice(101, 201, "6.00"), arrival_date: "2026-11-02" },
      { ...choice(102, 202, "4.00"), arrival_date: "2026-11-01" },
    ]));
    render(<Harness dealId="1" />);
    await addFiveUnitRow();
    fireEvent.click(screen.getByRole("button", { name: "Партии" }));
    expect(await screen.findByLabelText("Количество из поступления RC-101")).toHaveValue("1.00");
    fireEvent.click(within(screen.getByRole("complementary")).getByRole("button", { name: "+" }));
    await waitFor(() => expect(screen.getByLabelText("Количество из поступления RC-101")).toHaveValue("2.00"));
    fireEvent.click(within(screen.getByRole("complementary")).getByRole("button", { name: "−" }));
    await waitFor(() => expect(screen.getByLabelText("Количество из поступления RC-101")).toHaveValue("1.00"));
    expect(originApi.fetchCatalogOriginChoicesV2).toHaveBeenCalledTimes(3);
  });

  it("ignores an older source response after two quick quantity changes", async () => {
    mockCatalog([sku]);
    const facts = originFacts([
      { ...choice(101, 201, "6.00"), arrival_date: "2026-11-02" },
      { ...choice(102, 202, "4.00"), arrival_date: "2026-11-01" },
    ]);
    const first = deferred<originApi.CatalogOriginFacts>();
    const second = deferred<originApi.CatalogOriginFacts>();
    vi.mocked(originApi.fetchCatalogOriginChoices).mockResolvedValueOnce(facts)
      .mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise);
    render(<Harness dealId="1" />);
    await addFiveUnitRow();
    fireEvent.click(screen.getByRole("button", { name: "Партии" }));
    await screen.findByLabelText("Количество из поступления RC-101");
    const plus = () => within(screen.getByRole("complementary")).getByRole("button", { name: "+" });
    fireEvent.click(plus());
    await waitFor(() => expect(originApi.fetchCatalogOriginChoicesV2).toHaveBeenCalledTimes(2));
    fireEvent.click(plus());
    await waitFor(() => expect(originApi.fetchCatalogOriginChoicesV2).toHaveBeenCalledTimes(3));
    await act(async () => { second.resolve(facts); await second.promise; });
    await waitFor(() => expect(screen.getByLabelText("Количество из поступления RC-101")).toHaveValue("3.00"));
    await act(async () => { first.resolve(facts); await first.promise; });
    expect(screen.getByLabelText("Количество из поступления RC-101")).toHaveValue("3.00");
    expect(screen.getByLabelText("Количество из поступления RC-102")).toHaveValue("4.00");
    expect(screen.queryByText("Распределение проверено для 7.00")).toBeNull();
  });

  it("does not apply an older read delayed during its final context verification", async () => {
    mockCatalog([sku]);
    const older = originFacts([
      { ...choice(101, 201, "8.00"), arrival_date: "2026-11-01" },
      { ...choice(102, 202, "8.00"), arrival_date: "2026-11-02" },
    ]);
    const newer = originFacts([
      { ...choice(101, 201, "8.00"), arrival_date: "2026-11-02" },
      { ...choice(102, 202, "8.00"), arrival_date: "2026-11-01" },
    ]);
    vi.mocked(originApi.fetchCatalogOriginChoices).mockResolvedValueOnce(older).mockResolvedValueOnce(older).mockResolvedValueOnce(newer);
    render(<Harness dealId="1" />);
    await addFiveUnitRow();
    fireEvent.click(screen.getByRole("button", { name: "Партии" }));
    expect(await screen.findByLabelText("Количество из поступления RC-101")).toHaveValue("5.00");
    const delayed = deferred<typeof nativeOrg>();
    vi.mocked(fetchInstanceOrganization).mockResolvedValueOnce(nativeOrg).mockReturnValueOnce(delayed.promise);
    fireEvent.click(within(screen.getByRole("complementary")).getByRole("button", { name: "+" }));
    await waitFor(() => expect(originApi.fetchCatalogOriginChoicesV2).toHaveBeenCalledTimes(2));
    fireEvent.click(screen.getByTitle("Изменить количество/цену"));
    fireEvent.click(screen.getByRole("button", { name: "Сохранить в подборе" }));
    await waitFor(() => expect(screen.getByLabelText("Количество из поступления RC-102")).toHaveValue("6.00"));
    await act(async () => { delayed.resolve(nativeOrg); await delayed.promise; });
    expect(screen.getByLabelText("Количество из поступления RC-102")).toHaveValue("6.00");
    expect(screen.getByLabelText("Количество из поступления RC-101")).toHaveValue("");
  });

  it("unlocks another row when its source read is cancelled by a quantity change", async () => {
    mockCatalog([sku]);
    const facts = originFacts([{ ...choice(101, 201, "8.00"), arrival_date: "2026-11-01" }]);
    const pending = deferred<originApi.CatalogOriginFacts>();
    vi.mocked(originApi.fetchCatalogOriginChoices).mockResolvedValueOnce(facts).mockReturnValueOnce(pending.promise);
    render(<Harness dealId="1" initialQuantities={[2, 3]} />);
    await chooseWarehouse();
    fireEvent.click((await screen.findAllByRole("button", { name: "Партии" }))[0]);
    await screen.findByLabelText("Количество из поступления RC-101");
    fireEvent.click(screen.getByRole("button", { name: "Обновить источники" }));
    await screen.findByText("Проверяем выбранный склад и поступления…");
    const plus = within(screen.getByRole("complementary")).getAllByRole("button", { name: "+" });
    fireEvent.click(plus[1]);
    await waitFor(() => expect(screen.getByRole("button", { name: "Обновить источники" })).toBeEnabled());
    await act(async () => { pending.resolve(facts); await pending.promise; });
    expect(screen.getByRole("button", { name: "Обновить источники" })).toBeEnabled();
    expect(screen.queryByText("Проверяем выбранный склад и поступления…")).toBeNull();
  });

  it("unlocks a source read when another basket row is removed", async () => {
    mockCatalog([sku]);
    const facts = originFacts([{ ...choice(101, 201, "8.00"), arrival_date: "2026-11-01" }]);
    const pending = deferred<originApi.CatalogOriginFacts>();
    vi.mocked(originApi.fetchCatalogOriginChoices).mockResolvedValueOnce(facts).mockReturnValueOnce(pending.promise);
    render(<Harness dealId="1" initialQuantities={[2, 1]} />);
    await chooseWarehouse();
    fireEvent.click((await screen.findAllByRole("button", { name: "Партии" }))[0]);
    await screen.findByLabelText("Количество из поступления RC-101");
    fireEvent.click(screen.getByRole("button", { name: "Обновить источники" }));
    await screen.findByText("Проверяем выбранный склад и поступления…");
    fireEvent.click(within(screen.getByRole("complementary")).getAllByRole("button", { name: "−" })[1]);
    await act(async () => { pending.resolve(facts); await pending.promise; });
    expect(screen.getByRole("button", { name: "Обновить источники" })).toBeEnabled();
    expect(screen.queryByText("Проверяем выбранный склад и поступления…")).toBeNull();
  });

  it("unlocks a source read when a new basket row is added", async () => {
    const secondSku = { ...sku, id: 2, code: "B", title: "Товар Б" };
    mockCatalog([sku, secondSku]);
    const facts = originFacts([{ ...choice(101, 201, "8.00"), arrival_date: "2026-11-01" }]);
    const pending = deferred<originApi.CatalogOriginFacts>();
    vi.mocked(originApi.fetchCatalogOriginChoices).mockResolvedValueOnce(facts).mockReturnValueOnce(pending.promise);
    render(<Harness dealId="1" initialQty={2} />);
    await chooseWarehouse();
    fireEvent.click(await screen.findByRole("button", { name: "Партии" }));
    await screen.findByLabelText("Количество из поступления RC-101");
    fireEvent.click(screen.getByRole("button", { name: "Обновить источники" }));
    await screen.findByText("Проверяем выбранный склад и поступления…");
    fireEvent.click(screen.getByTitle(secondSku.title));
    fireEvent.click(screen.getByRole("button", { name: "Добавить в подбор" }));
    await act(async () => { pending.resolve(facts); await pending.promise; });
    expect(screen.getByRole("button", { name: "Обновить источники" })).toBeEnabled();
    expect(screen.queryByText("Проверяем выбранный склад и поступления…")).toBeNull();
  });

  it("unlocks a pending source read after an equivalent quantity format edit", async () => {
    mockCatalog([sku]);
    const facts = originFacts([{ ...choice(101, 201, "8.00"), arrival_date: "2026-11-01" }]);
    const pending = deferred<originApi.CatalogOriginFacts>();
    vi.mocked(originApi.fetchCatalogOriginChoices).mockResolvedValueOnce(facts).mockReturnValueOnce(pending.promise);
    render(<Harness dealId="1" />);
    await addFiveUnitRow();
    fireEvent.click(screen.getByRole("button", { name: "Партии" }));
    await screen.findByLabelText("Количество из поступления RC-101");
    fireEvent.click(screen.getByRole("button", { name: "Обновить источники" }));
    await screen.findByText("Проверяем выбранный склад и поступления…");
    fireEvent.click(screen.getByTitle("Изменить количество/цену"));
    fireEvent.change(screen.getByLabelText("Количество товара"), { target: { value: "5.0" } });
    await act(async () => { pending.resolve(facts); await pending.promise; });
    expect(screen.getByRole("button", { name: "Обновить источники" })).toBeEnabled();
    expect(screen.queryByText("Проверяем выбранный склад и поступления…")).toBeNull();
  });

  it("blocks source confirmation when automatic quantity refresh fails", async () => {
    mockCatalog([sku]);
    const facts = originFacts([{ ...choice(101, 201, "8.00"), arrival_date: "2026-11-01" }]);
    vi.mocked(originApi.fetchCatalogOriginChoices).mockResolvedValueOnce(facts)
      .mockRejectedValueOnce(new Error("Не удалось обновить остатки")).mockResolvedValueOnce(facts);
    render(<Harness dealId="1" />);
    await addFiveUnitRow();
    fireEvent.click(screen.getByRole("button", { name: "Партии" }));
    await screen.findByLabelText("Количество из поступления RC-101");
    fireEvent.click(screen.getByRole("button", { name: "Подтвердить распределение" }));
    fireEvent.click(within(screen.getByRole("complementary")).getByRole("button", { name: "+" }));
    expect(await screen.findByText("Не удалось обновить остатки")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Подтвердить распределение" })).toBeDisabled();
    expect(screen.queryByText("Распределение проверено для 5.00")).toBeNull();
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Обновить источники" })); });
    expect(await screen.findByLabelText("Количество из поступления RC-101")).toHaveValue("6.00");
    expect(screen.queryByText("Распределение проверено для 6.00")).toBeNull();
  });

  it.each(["insufficient", "unknown-date"])("does not invent FIFO when refreshed sources are %s", async scenario => {
    mockCatalog([sku]);
    const initial = originFacts([{ ...choice(101, 201, "8.00"), arrival_date: "2026-11-01" }]);
    const changed = originFacts([{ ...choice(101, 201, scenario === "insufficient" ? "5.00" : "8.00"),
      arrival_date: scenario === "unknown-date" ? null : "2026-11-01" }]);
    vi.mocked(originApi.fetchCatalogOriginChoices).mockResolvedValueOnce(initial).mockResolvedValueOnce(changed);
    render(<Harness dealId="1" />);
    await addFiveUnitRow();
    fireEvent.click(screen.getByRole("button", { name: "Партии" }));
    expect(await screen.findByLabelText("Количество из поступления RC-101")).toHaveValue("5.00");
    fireEvent.click(within(screen.getByRole("complementary")).getByRole("button", { name: "+" }));
    await waitFor(() => expect(originApi.fetchCatalogOriginChoicesV2).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.getByLabelText("Количество из поступления RC-101")).toHaveValue(""));
    fireEvent.click(screen.getByRole("button", { name: "Подтвердить распределение" }));
    expect(screen.queryByText("Распределение проверено для 6.00")).toBeNull();
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
  });

  it("requires manual choice when a sole available lot has no arrival date", async () => {
    mockCatalog([sku]);
    vi.mocked(originApi.fetchCatalogOriginChoices).mockResolvedValue(originFacts([choice(101, 201, "6.00")]));
    render(<Harness dealId="1" />);
    await addFiveUnitRow();
    fireEvent.click(screen.getByRole("button", { name: "Партии" }));
    expect(await screen.findByLabelText("Количество из поступления RC-101")).toHaveValue("");
    expect(screen.getByText(/дата поступления неизвестна/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Количество из поступления RC-101"), { target: { value: "5" } });
    fireEvent.click(screen.getByRole("button", { name: "Распределить автоматически" }));
    expect(screen.getByLabelText("Количество из поступления RC-101")).toHaveValue("5");
    expect(screen.getByText(/Автоматическое распределение недоступно/)).toBeInTheDocument();
  });

  it("does not repopulate a deliberately cleared allocation on refresh", async () => {
    mockCatalog([sku]);
    const facts = originFacts([{ ...choice(101, 201, "6.00"), arrival_date: "2026-11-01" }]);
    vi.mocked(originApi.fetchCatalogOriginChoices).mockResolvedValue(facts);
    render(<Harness dealId="1" />);
    await addFiveUnitRow();
    fireEvent.click(screen.getByRole("button", { name: "Партии" }));
    const input = await screen.findByLabelText("Количество из поступления RC-101");
    expect(input).toHaveValue("5.00");
    fireEvent.change(input, { target: { value: "" } });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Обновить источники" })); });
    expect(screen.getByLabelText("Количество из поступления RC-101")).toHaveValue("");
  });

  it("preserves a deliberate empty allocation through close and reopen", async () => {
    mockCatalog([sku]);
    const facts = originFacts([{ ...choice(101, 201, "6.00"), arrival_date: "2026-11-01" }]);
    vi.mocked(originApi.fetchCatalogOriginChoices).mockResolvedValue(facts);
    const view = render(<Harness dealId="1" modalOpen />);
    await addFiveUnitRow();
    fireEvent.click(screen.getByRole("button", { name: "Партии" }));
    const input = await screen.findByLabelText("Количество из поступления RC-101");
    expect(input).toHaveValue("5.00");
    fireEvent.change(input, { target: { value: "" } });
    view.rerender(<Harness dealId="1" modalOpen={false} />);
    view.rerender(<Harness dealId="1" modalOpen />);
    await chooseWarehouse();
    fireEvent.click(await screen.findByRole("button", { name: "Партии" }));
    await waitFor(() => expect(originApi.fetchCatalogOriginChoicesV2).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByText("Проверяем выбранный склад и поступления…")).toBeNull());
    expect(await screen.findByLabelText("Количество из поступления RC-101")).toHaveValue("");
  });

  it("prefills only the sole positive source and still requires explicit confirmation", async () => {
    mockCatalog([sku]);
    vi.mocked(originApi.fetchCatalogOriginChoices).mockResolvedValue(
      originFacts([choice(101, 201, "0.00"), { ...choice(102, 202, "6.00"), arrival_date: "2026-11-01" }]),
    );
    render(<Harness dealId="1" />);
    await addFiveUnitRow();
    fireEvent.click(screen.getByRole("button", { name: "Партии" }));
    const selected = await screen.findByLabelText("Количество из поступления RC-102");
    expect(screen.getByLabelText("Количество из поступления RC-101")).toHaveValue("");
    expect(selected).toHaveValue("5.00");
    expect(screen.queryByText("Распределение проверено для 5.00")).toBeNull();
    expect(catalogItemApi.addOriginDealItem).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Подтвердить распределение" }));
    expect(screen.getByText("Распределение проверено для 5.00")).toBeInTheDocument();
    expect(catalogItemApi.addOriginDealItem).not.toHaveBeenCalled();
  });

  it.each([1.2, 1.5])("keeps fractional picker quantity %s exact in the origin command", async qty => {
    mockCatalog([sku]);
    const facts = originFacts([{ ...choice(101, 201, "2.00"), arrival_date: "2026-11-01" }]);
    vi.mocked(originApi.fetchCatalogOriginChoices).mockResolvedValue(facts);
    vi.stubGlobal("crypto", { randomUUID: vi.fn(() => "123e4567-e89b-42d3-a456-426614174000") });
    vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mockImplementation(async command => {
      const saved = savedCombined(command);
      vi.mocked(catalogItemApi.fetchDealItemsStrict).mockResolvedValue([saved.currentItem as never]);
      return saved.acknowledgement as never;
    });
    render(<Harness dealId="1" initialQty={qty} />);
    await chooseWarehouse();
    fireEvent.click(await screen.findByRole("button", { name: "Партии" }));
    const amount = await screen.findByLabelText("Количество из поступления RC-101");
    expect(amount).toHaveValue(qty.toFixed(2));
    fireEvent.click(screen.getByRole("button", { name: "Подтвердить распределение" }));
    await confirmPrices();
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    await screen.findByText(/✅ Перенесено в документ позиций: 1\/1/);
    const command = vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mock.calls[0][0];
    expect(JSON.parse(command.bodyJson).qty).toBe(qty.toFixed(2));
  });

  it.each([["1.2", "1.20"], ["1,5", "1.50"]] as const)(
    "accepts exact fractional input %s in the existing quantity editor", async (typed, expected) => {
      mockCatalog([sku]);
      const facts = originFacts([{ ...choice(101, 201, "2.00"), arrival_date: "2026-11-01" }]);
      vi.mocked(originApi.fetchCatalogOriginChoices).mockResolvedValue(facts);
      vi.stubGlobal("crypto", { randomUUID: vi.fn(() => "123e4567-e89b-42d3-a456-426614174000") });
      vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mockImplementation(async command => {
        const saved = savedCombined(command);
        vi.mocked(catalogItemApi.fetchDealItemsStrict).mockResolvedValue([saved.currentItem as never]);
        return saved.acknowledgement as never;
      });
      render(<Harness dealId="1" />);
      await chooseWarehouse();
      fireEvent.click(await screen.findByText(sku.title));
      fireEvent.change(screen.getByLabelText("Количество товара"), { target: { value: typed } });
      expect(screen.getByLabelText("Количество товара")).toHaveValue(typed);
      expect(screen.queryByText(/положительное количество максимум/)).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Добавить в подбор" }));
      fireEvent.click(screen.getByRole("button", { name: "Партии" }));
      const source = await screen.findByLabelText("Количество из поступления RC-101");
      expect(source).toHaveValue(expected);
      fireEvent.click(screen.getByRole("button", { name: "Подтвердить распределение" }));
      expect(screen.getByText(`Распределение проверено для ${expected}`)).toBeInTheDocument();
      await confirmPrices();
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
      await screen.findByText(/✅ Перенесено в документ позиций: 1\/1/);
      const command = vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mock.calls[0][0];
      expect(JSON.parse(command.bodyJson).qty).toBe(expected);
    },
  );

  it("does not round an over-precision quantity in the existing editor", async () => {
    mockCatalog([sku]);
    render(<Harness dealId="1" />);
    await chooseWarehouse();
    fireEvent.click(await screen.findByText(sku.title));
    fireEvent.change(screen.getByLabelText("Количество товара"), { target: { value: "1.234" } });
    expect(screen.getByLabelText("Количество товара")).toHaveValue("1.234");
    expect(screen.getByRole("alert")).toHaveTextContent("максимум с двумя знаками");
    expect(screen.getByRole("button", { name: "Добавить в подбор" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Партии" })).toBeNull();
    expect(catalogItemApi.addOriginDealItem).not.toHaveBeenCalled();
  });

  it("retains the original UUID and body after an uncertain add until receipt reconciliation", async () => {

    const stored = seedLegacyPending("old-row");
    const add = vi.mocked(catalogItemApi.addOriginDealItem)
      .mockRejectedValueOnce(new catalogItemApi.DealItemCatalogApiError("unconfirmed"))
      .mockResolvedValueOnce(stored.saved.acknowledgement as never);
    vi.mocked(catalogItemApi.getCatalogDealItemReceipt).mockRejectedValueOnce(new catalogItemApi.DealItemCatalogApiError("receipt_not_found", 404));
    render(<Harness dealId="1" />); await chooseWarehouse();
    await waitFor(() => expect(screen.queryByText("Проверяем условия сделки…")).toBeNull());
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Повторить сохранённые запросы" })); });
    expect(sessionStorage.getItem(stored.key)).toBe(stored.raw);
    vi.mocked(catalogItemApi.getCatalogDealItemReceipt).mockRejectedValueOnce(new catalogItemApi.DealItemCatalogApiError("receipt_not_found", 404));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Повторить сохранённые запросы" })); });
    expect(add).toHaveBeenCalledTimes(2);
    expect(add.mock.calls[0][0].requestKey).toBe(stored.command.requestKey);
    expect(add.mock.calls[0][0].requestKey).toBe(add.mock.calls[1][0].requestKey);
    expect(add.mock.calls[0][0].bodyJson).toBe(add.mock.calls[1][0].bodyJson);
    expect(sessionStorage.getItem(stored.key)).toBeNull();
    expect(api.addDealItem).not.toHaveBeenCalled(); expect(api.createPriceQuote).not.toHaveBeenCalled();
    expect(priceApi.prepareCatalogAddFromCurrentPrice).not.toHaveBeenCalled();

  });

  it("does not clear a pending origin key when a receipt404 retry gets a definite409", async () => {

    const stored = seedLegacyPending("old-row");
    vi.mocked(catalogItemApi.getCatalogDealItemReceipt).mockRejectedValueOnce(new catalogItemApi.DealItemCatalogApiError("receipt_not_found", 404));
    const add = vi.mocked(catalogItemApi.addOriginDealItem).mockRejectedValueOnce(new catalogItemApi.DealItemCatalogApiError("conflict", 409));
    render(<Harness dealId="1" />); await chooseWarehouse();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Повторить сохранённые запросы" })); });
    expect(catalogItemApi.getCatalogDealItemReceipt).toHaveBeenCalledExactlyOnceWith(1, stored.command.requestKey);
    expect(add).toHaveBeenCalledTimes(1); expect(add.mock.calls[0][0].bodyJson).toBe(stored.command.bodyJson);
    expect(sessionStorage.getItem(stored.key)).toBe(stored.raw);
    expect(priceApi.prepareCatalogAddFromCurrentPrice).not.toHaveBeenCalled();

  });

  it("reconciles the same frozen command after reload without consuming a different local row", async () => {

    const stored = seedLegacyPending("old-row");
    const first = render(<Harness dealId="1" />); first.unmount();
    const onItemsCommitted = vi.fn();
    render(<Harness dealId="1" initialQty={5} onItemsCommitted={onItemsCommitted} />);
    await chooseWarehouse();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Сверить исходные запросы" })); });
    expect(catalogItemApi.getCatalogDealItemReceipt).toHaveBeenCalledExactlyOnceWith(1, stored.command.requestKey);
    expect(catalogItemApi.addOriginDealItem).not.toHaveBeenCalled();
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
    expect(sessionStorage.getItem(stored.key)).toBeNull();
    expect(onItemsCommitted).toHaveBeenCalledExactlyOnceWith("1");
    expect(screen.getAllByRole("button", { name: /Партии|Скрыть партии/ })).toHaveLength(1);
    expect(stored.raw).toContain('"row_key":"old-row"');

  });

  it("reconciles a stored receipt before probing unavailable refreshed sources and keeps the new row", async () => {

    const stored = seedLegacyPending(null);
    vi.mocked(originApi.fetchCatalogOriginChoices).mockRejectedValue(new originApi.CatalogOriginError("unavailable", 503));
    vi.mocked(priceApi.prepareCatalogAddFromCurrentPrice).mockRejectedValue(new catalogItemApi.DealItemCatalogApiError("unavailable", 503));
    render(<Harness dealId="1" initialQty={5} />); await chooseWarehouse();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Сверить исходные запросы" })); });
    expect(catalogItemApi.getCatalogDealItemReceipt).toHaveBeenCalledExactlyOnceWith(1, stored.command.requestKey);
    expect(originApi.fetchCatalogOriginChoices).not.toHaveBeenCalled(); expect(priceApi.prepareCatalogAddFromCurrentPrice).not.toHaveBeenCalled();
    expect(sessionStorage.getItem(stored.key)).toBeNull();
    expect(screen.getAllByRole("button", { name: /Партии|Скрыть партии/ })).toHaveLength(1);

  });

  it("keeps the origin command pending when the current readback has a different NET price", async () => {

    const stored = seedLegacyPending("old-row", 125);
    vi.mocked(catalogItemApi.fetchDealItemsStrict).mockResolvedValue([{ ...stored.saved.currentItem, unit_price: 126 } as never]);
    render(<Harness dealId="1" initialQty={5} />); await chooseWarehouse();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Сверить исходные запросы" })); });
    expect(screen.getByRole("alert")).toHaveTextContent("текущая позиция отличается");
    expect(sessionStorage.getItem(stored.key)).toBe(stored.raw);
    expect(catalogItemApi.addOriginDealItem).not.toHaveBeenCalled(); expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
    expect(screen.getAllByRole("button", { name: /Партии|Скрыть партии/ })).toHaveLength(1);

  });

  it("keeps duplicate SKU source state per basket row and removes only the row owned by a receipt", async () => {

    let latest!: ProductPickerState;
    const onItemsCommitted = vi.fn();
    render(<Harness dealId="1" initialQuantities={[5, 5]} onState={picker => { latest = picker; }} onItemsCommitted={onItemsCommitted} />);
    await chooseWarehouse();
    await waitFor(() => expect(latest.rows).toHaveLength(2));
    const [first, sibling] = latest.rows;
    const stored = seedLegacyPending(first.rowKey!);
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    expect(sessionStorage.getItem(stored.key)).toBeNull();
    expect(latest.rows).toEqual([sibling]); expect(latest.rows[0]).toBe(sibling);
    expect(onItemsCommitted).toHaveBeenCalledExactlyOnceWith("1");
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();

  });

  it.each(["receipt", "current readback"] as const)("ignores a late %s result after the deal scope changes", async stage => {

    const stored = seedLegacyPending("old-row");
    let release!: (value: never) => void;
    if (stage === "receipt") vi.mocked(catalogItemApi.getCatalogDealItemReceipt).mockReturnValueOnce(new Promise(resolve => { release = resolve; }));
    else vi.mocked(catalogItemApi.fetchDealItemsStrict).mockReturnValueOnce(new Promise(resolve => { release = resolve; }));
    const onItemsCommitted = vi.fn();
    const { rerender } = render(<Harness dealId="1" initialQty={5} onItemsCommitted={onItemsCommitted} />); await chooseWarehouse();
    fireEvent.click(screen.getByRole("button", { name: "Сверить исходные запросы" }));
    await waitFor(() => expect(stage === "receipt" ? catalogItemApi.getCatalogDealItemReceipt : catalogItemApi.fetchDealItemsStrict).toHaveBeenCalledTimes(1));
    rerender(<Harness dealId="2" onItemsCommitted={onItemsCommitted} />);
    await act(async () => { release((stage === "receipt" ? savedOriginReceipt(stored.command) : [stored.saved.currentItem]) as never); });
    expect(sessionStorage.getItem(stored.key)).toBe(stored.raw); expect(onItemsCommitted).not.toHaveBeenCalled();
    expect(catalogItemApi.addOriginDealItem).not.toHaveBeenCalled();

  });

});


describe("CatalogPickerModal — owned raw quantity guards", () => {
  it.each(["", "0", "1,", "1.234", "abc"])("keeps invalid %j across close and reopen without price, origin or ADD", async raw => {
    let latest!: ProductPickerState;
    const view = render(<Harness initialQuantities={[2.25, 0.5]} onState={picker => { latest = picker; }} />);
    await chooseWarehouse();
    const keys = latest.rows.map(row => row.rowKey);
    fireEvent.click(screen.getAllByTitle("Изменить количество/цену")[0]);
    fireEvent.change(screen.getByLabelText("Количество товара"), { target: { value: raw } });
    expect(screen.getByLabelText("Количество товара")).toHaveValue(raw);
    expect(screen.getByLabelText("Количество товара")).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByRole("button", { name: "Сохранить в подборе" })).toBeDisabled();
    fireEvent.click(within(screen.getByRole("dialog", { name: `Количество и цена: ${sku.title}`, exact: true })).getByRole("button", { name: "Отмена", exact: true }));
    view.rerender(<Harness initialQuantities={[2.25, 0.5]} modalOpen={false} onState={picker => { latest = picker; }} />);
    view.rerender(<Harness initialQuantities={[2.25, 0.5]} onState={picker => { latest = picker; }} />);
    await chooseWarehouse();
    expect(latest.rows.map(row => row.rowKey)).toEqual(keys);
    expect(latest.rows[0].qtyText).toBe(raw); expect(latest.rows[1].qty).toBe(0.5);
    expect(screen.getAllByRole("button", { name: "Проверить и подтвердить цену" }).every(button => button.hasAttribute("disabled"))).toBe(true);
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    fireEvent.click(screen.getAllByTitle("Изменить количество/цену")[0]);
    expect(screen.getByLabelText("Количество товара")).toHaveValue(raw);
    expect(priceApi.prepareCatalogAddFromCurrentPrice).not.toHaveBeenCalled();
    expect(originApi.fetchCatalogOriginChoices).not.toHaveBeenCalled();
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled(); expect(api.addDealItem).not.toHaveBeenCalled();
  });

  it("invalidates a confirmed quantity but preserves its manual lots and prior price", async () => {
    let latest!: ProductPickerState;
    render(<Harness initialQty={2.25} onState={picker => { latest = picker; }} />);
    await chooseWarehouse(); await confirmPricesAndOrigins();
    const key = latest.rows[0].rowKey!, before = latest.catalogDraft!.rows[key];
    expect(before.priceConfirmed).toBe(true); expect(before.originsConfirmed).toBe(true);
    fireEvent.click(screen.getByTitle("Изменить количество/цену"));
    fireEvent.change(screen.getByLabelText("Количество товара"), { target: { value: "2," } });
    const after = latest.catalogDraft!.rows[key];
    expect(after.allocations).toEqual(before.allocations); expect(after.priorPriceSnapshot).toEqual(before.priceSnapshot);
    expect(after.priceConfirmed).toBe(false); expect(after.originsConfirmed).toBe(false);
    expect(screen.queryByText(/^Цена подтверждена:/)).toBeNull();
  });

  it("ignores a delayed price reply after the row raw quantity becomes invalid", async () => {
    let latest!: ProductPickerState;
    const price = deferred<priceApi.CatalogPriceAddPreparation>();
    vi.mocked(priceApi.prepareCatalogAddFromCurrentPrice).mockReturnValueOnce(price.promise);
    render(<Harness initialQty={2.25} onState={picker => { latest = picker; }} />); await chooseWarehouse();
    fireEvent.click(screen.getByRole("button", { name: "Проверить и подтвердить цену" }));
    await waitFor(() => expect(priceApi.prepareCatalogAddFromCurrentPrice).toHaveBeenCalledTimes(1));
    const input = vi.mocked(priceApi.prepareCatalogAddFromCurrentPrice).mock.calls[0][0];
    act(() => latest.setRowQtyText(latest.rows[0], ""));
    await act(async () => price.resolve(preparedPrice(input)));
    expect(latest.rows[0].qtyText).toBe(""); expect(screen.queryByText(/^Цена подтверждена:/)).toBeNull();
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
  });

  it("reads receipt for invalid raw without clearing the row or the immutable pending command", async () => {
    let latest!: ProductPickerState;
    const view = render(<Harness initialQty={5} onState={picker => { latest = picker; }} />); await chooseWarehouse();
    const key = latest.rows[0].rowKey!, stored = seedLegacyPending(key);
    act(() => latest.setRowQtyText(latest.rows[0], "5,"));
    await screen.findByRole("button", { name: "Сверить исходные запросы" });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Сверить исходные запросы" })); });
    expect(catalogItemApi.getCatalogDealItemReceipt).toHaveBeenCalledWith(1, stored.command.requestKey);
    expect(catalogItemApi.fetchDealItemsStrict).toHaveBeenCalledWith(1);
    expect(sessionStorage.getItem(stored.key)).toBe(stored.raw);
    expect(latest.rows).toHaveLength(1); expect(latest.rows[0]).toMatchObject({ rowKey: key, qtyText: "5," });
    const records = catalogItemApi.readCatalogRecords("1");
    expect(records.settlements).toHaveLength(1); expect(records.settlements[0].command.bodyJson).toBe(stored.command.bodyJson);
    view.rerender(<Harness initialQty={5} modalOpen={false} onState={picker => { latest = picker; }} />);
    view.rerender(<Harness initialQty={5} onState={picker => { latest = picker; }} />);
    expect(latest.rows[0].qtyText).toBe("5,"); expect(sessionStorage.getItem(stored.key)).toBe(stored.raw);
    expect(catalogItemApi.addOriginDealItem).not.toHaveBeenCalled(); expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
  });

  it("blocks a receipt404 retry while raw is invalid and keeps quantity proof tied to the original body", async () => {
    let latest!: ProductPickerState;
    render(<Harness initialQty={5} onState={picker => { latest = picker; }} />); await chooseWarehouse();
    const key = latest.rows[0].rowKey!, stored = seedLegacyPending(key);
    act(() => latest.setRowQtyText(latest.rows[0], "6"));
    expect(latest.catalogDraft!.rows[key].explicitIntents![stored.command.requestKey]).toMatchObject({
      bodyJson: stored.command.bodyJson, changes: { qty: "6.00" },
    });
    act(() => latest.setRowQtyText(latest.rows[0], "6,"));
    expect(latest.catalogDraft!.rows[key].explicitIntents![stored.command.requestKey].changes.qty).toBeUndefined();
    vi.mocked(catalogItemApi.getCatalogDealItemReceipt).mockRejectedValue(new catalogItemApi.DealItemCatalogApiError("receipt_not_found", 404));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Повторить сохранённые запросы" })); });
    expect(catalogItemApi.getCatalogDealItemReceipt).toHaveBeenCalledWith(1, stored.command.requestKey);
    expect(catalogItemApi.addOriginDealItem).not.toHaveBeenCalled(); expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled();
    expect(sessionStorage.getItem(stored.key)).toBe(stored.raw);
    act(() => latest.setRowQtyText(latest.rows[0], "5,00"));
    expect(latest.catalogDraft!.rows[key].explicitIntents![stored.command.requestKey].changes.qty).toBe("5.00");
    expect(sessionStorage.getItem(stored.key)).toBe(stored.raw);
  });
});


describe("CatalogPickerModal — raw quantity audit flights", () => {
  it("blocks same-event raw edit then currency PATCH before storing or sending an attempt", async () => {
    let latest!: ProductPickerState;
    render(<Harness initialQty={2.25} onState={picker => { latest = picker; }} />); await chooseWarehouse();
    fireEvent.click(screen.getByRole("button", { name: "Изменить условия" }));
    fireEvent.change(screen.getByLabelText("Валюта цены сделки"), { target: { value: "USD" } });
    const before = latest, row = before.rows[0], apply = screen.getByRole("button", { name: "Применить условия" });
    act(() => { before.setRowQtyText(row, "2,"); apply.click(); });
    expect(priceApi.updateDealCatalogPriceCurrency).not.toHaveBeenCalled();
    expect(sessionStorage.getItem("crm.catalog-currency-cas-v1:1")).toBeNull();
    expect(latest.rows[0].qtyText).toBe("2,");
    expect(screen.getAllByRole("alert").some(alert => alert.textContent?.includes("Введите положительное количество"))).toBe(true);
  });

  it.each(["combined POST", "v2 receipt"] as const)("releases its flight after raw edit during %s and reconciles without deletion or another ADD", async stage => {
    let latest!: ProductPickerState;
    render(<Harness initialQty={2.25} onState={picker => { latest = picker; }} />); await chooseWarehouse(); await confirmPricesAndOrigins();
    const addWait = deferred<Awaited<ReturnType<typeof catalogItemApi.addCombinedCatalogOriginDealItem>>>();
    const receiptWait = deferred<Awaited<ReturnType<typeof catalogItemApi.reconcileCombinedCatalogOriginReceipt>>>();
    let saved!: SavedCombinedFixture;
    vi.mocked(catalogItemApi.addCombinedCatalogOriginDealItem).mockImplementationOnce(command => {
      saved = savedCombined(command);
      return stage === "combined POST" ? addWait.promise : Promise.resolve(saved.acknowledgement);
    });
    if (stage === "v2 receipt") vi.mocked(catalogItemApi.reconcileCombinedCatalogOriginReceipt).mockReturnValueOnce(receiptWait.promise);
    fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]);
    await waitFor(() => expect(catalogItemApi.addCombinedCatalogOriginDealItem).toHaveBeenCalledTimes(1));
    if (stage === "v2 receipt") await waitFor(() => expect(catalogItemApi.reconcileCombinedCatalogOriginReceipt).toHaveBeenCalledTimes(1));
    const original = catalogItemApi.readCatalogRecords("1").pending[0], rowKey = latest.rows[0].rowKey!;
    fireEvent.click(screen.getByTitle("Изменить количество/цену"));
    fireEvent.change(screen.getByLabelText("Количество товара"), { target: { value: "2," } });
    fireEvent.click(within(screen.getByRole("dialog", { name: `Количество и цена: ${sku.title}`, exact: true })).getByRole("button", { name: "Отмена", exact: true }));
    await act(async () => { if (stage === "combined POST") addWait.resolve(saved.acknowledgement); else receiptWait.resolve(saved.receipt); });
    expect(latest.rows[0]).toMatchObject({ rowKey, qtyText: "2," });
    expect(sessionStorage.getItem(original.key)).toBe(original.raw);
    const reconcile = screen.getByRole("button", { name: "Сверить исходные запросы" });
    expect(reconcile).toBeEnabled();
    await act(async () => { fireEvent.click(reconcile); });
    expect(catalogItemApi.fetchDealItemsStrict).toHaveBeenCalledWith(1);
    expect(latest.rows[0]).toMatchObject({ rowKey, qtyText: "2," });
    expect(sessionStorage.getItem(original.key)).toBe(original.raw);
    expect(catalogItemApi.readCatalogRecords("1").settlements[0].command.bodyJson).toBe(original.command.bodyJson);
    expect(screen.getByRole("button", { name: "Сверить исходные запросы" })).toBeEnabled();
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).toHaveBeenCalledTimes(1); expect(catalogItemApi.addOriginDealItem).not.toHaveBeenCalled();
  });

  it("clears lead verification after raw edit and permits a corrected retry", async () => {
    let latest!: ProductPickerState;
    const onClose = vi.fn(); render(<Harness draftOnly initialQty={2.25} onClose={onClose} onState={picker => { latest = picker; }} />);
    await chooseWarehouse();
    const wait = deferred<Awaited<ReturnType<typeof fetchInstanceOrganization>>>();
    vi.mocked(fetchInstanceOrganization).mockReturnValueOnce(wait.promise);
    fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]);
    fireEvent.click(screen.getByTitle("Изменить количество/цену"));
    fireEvent.change(screen.getByLabelText("Количество товара"), { target: { value: "2," } });
    fireEvent.click(within(screen.getByRole("dialog", { name: `Количество и цена: ${sku.title}`, exact: true })).getByRole("button", { name: "Отмена", exact: true }));
    await act(async () => wait.resolve({ id: 1, name: "Учебная организация", unp: "999000301", revision: 1 }));
    expect(onClose).not.toHaveBeenCalled(); expect(latest.rows[0].qtyText).toBe("2,");
    expect(screen.getAllByRole("button", { name: "Перенести в документ" })[0]).toBeEnabled();
    act(() => latest.setRowQtyText(latest.rows[0], "2.25"));
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    expect(onClose).toHaveBeenCalledTimes(1); expect(api.addDealItem).not.toHaveBeenCalled();
  });

  it("does not let a late lead flight clear the new owner verification lock", async () => {
    let latest!: ProductPickerState;
    const onClose = vi.fn(), view = render(<Harness draftOnly initialQty={2.25} onClose={onClose} onState={picker => { latest = picker; }} />);
    await chooseWarehouse();
    const first = deferred<Awaited<ReturnType<typeof fetchInstanceOrganization>>>(), second = deferred<Awaited<ReturnType<typeof fetchInstanceOrganization>>>();
    vi.mocked(fetchInstanceOrganization).mockReturnValueOnce(first.promise);
    fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]);
    view.rerender(<Harness draftOnly draftOwner="lead:2" onClose={onClose} onState={picker => { latest = picker; }} />);
    act(() => latest.addSkuWithQty(sku, 0.5));
    await chooseWarehouse();
    vi.mocked(fetchInstanceOrganization).mockReturnValueOnce(second.promise);
    fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]);
    await act(async () => first.resolve({ id: 1, name: "Учебная организация", unp: "999000301", revision: 1 }));
    expect(screen.getAllByRole("button", { name: "Перенести в документ" })[0]).toBeDisabled(); expect(onClose).not.toHaveBeenCalled();
    await act(async () => second.resolve({ id: 1, name: "Учебная организация", unp: "999000301", revision: 1 }));
    expect(onClose).toHaveBeenCalledTimes(1); expect(latest.rows[0].qty).toBe(0.5);
  });
});

describe("CatalogPickerModal — saved call owned retention", () => {
  const binding: CallPickerBinding = { status: "verified", verification: 1, isCurrent: () => true,
    scope: { callId: 401, principal: "app_user:7", organizationId: 1, installationRevision: 1, callToken: "c".repeat(64) } };
  function SavedCallHarness({ onState, scopeBinding = binding }: { onState: (picker: ProductPickerState) => void; scopeBinding?: CallPickerBinding }) {
    const picker = useProductPicker(true, "call:401", scopeBinding), [open, setOpen] = useState(true);
    useEffect(() => { onState(picker); }, [picker, onState]);
    return open ? <CatalogPickerModal state={picker} onClose={() => setOpen(false)} />
      : <button onClick={() => setOpen(true)}>Reopen saved call picker</button>;
  }
  function expectNoBusinessCalls() {
    expect(api.addDealItem).not.toHaveBeenCalled(); expect(api.issueDocument).not.toHaveBeenCalled();
    expect(api.createPriceQuote).not.toHaveBeenCalled(); expect(priceApi.fetchDealCatalogPriceContext).not.toHaveBeenCalled();
    expect(priceApi.prepareCatalogAddFromCurrentPrice).not.toHaveBeenCalled(); expect(priceApi.updateDealCatalogPriceCurrency).not.toHaveBeenCalled();
    expect(originApi.fetchCatalogOriginChoices).not.toHaveBeenCalled(); expect(catalogItemApi.addOriginDealItem).not.toHaveBeenCalled();
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled(); expect(catalogItemApi.getCatalogDealItemReceipt).not.toHaveBeenCalled();
    expect(vi.mocked(fetch).mock.calls.every(([url]) => url === "/api/sales/catalog-availability")).toBe(true);
  }

  it("retains two exact same-SKU rows manual allocation intents and unchecked state on modal reopen without retaining confirmations", async () => {
    let latest!: ProductPickerState;
    const key = "crm.catalog-origin-add-v1:401:call-retention-sentinel", raw = "immutable-call-retention-fixture";
    sessionStorage.setItem(key, raw);
    const view = render(<SavedCallHarness onState={picker => { latest = picker; }} />);
    try {
      await chooseWarehouse();
      act(() => { latest.addSkuWithQty(sku, 2.25, 100); latest.addSkuWithQty(sku, .5, 80); });
      act(() => { latest.setRowQtyText(latest.rows[0], "2,25"); latest.setRowQtyText(latest.rows[1], "0.50"); });
      act(() => latest.toggleRow(latest.rows[1]));
      expect(latest.rows.map(row => row.picked)).toEqual([true, false]);
      const rows = latest.rows, keys = rows.map(row => row.rowKey!);
      // Retention adapter only: no callId-as-dealId origin requests or new manual-origin UI.
      act(() => latest.setCallOriginDrafts((): Record<string, CatalogPickerOriginDraft> => ({
        [keys[0]]: { allocations: { "31": "2.25" }, contextKey: "old-1", status: "ready", legacyConfirmed: true },
        [keys[1]]: { allocations: { "32": "0.50" }, contextKey: "old-2", status: "ready", legacyConfirmed: true },
      })));
      const reads = vi.mocked(fetch).mock.calls.length;
      fireEvent.click(within(screen.getByRole("dialog", { name: "Подбор товара" })).getByRole("button", { name: "Закрыть" }));
      expect(latest.rows).toEqual(rows);
      expect(latest.callDraft?.origins[keys[0]]).toMatchObject({ allocations: { "31": "2.25" }, status: "idle", legacyConfirmed: false });
      expect(latest.callDraft?.origins[keys[0]].contextKey).toBeUndefined();
      fireEvent.click(screen.getByRole("button", { name: "Reopen saved call picker" }));
      await waitFor(() => expect(screen.getByRole("combobox", { name: "Склад для подбора" })).toHaveValue("1"));
      await waitFor(() => expect(screen.queryByText("Проверяем склад…")).toBeNull());
      expect(vi.mocked(fetch).mock.calls.length).toBeGreaterThan(reads);
      expect(latest.rows.map(row => [row.rowKey, row.qtyText, row.picked])).toEqual([[keys[0], "2,25", true], [keys[1], "0.50", false]]);
      expect(latest.callDraft?.origins[keys[1]].allocations).toEqual({ "32": "0.50" });
      expect(latest.callDraft?.warehouse).toMatchObject({ id: 1, name: "Основной", title: "Основной" });
      const basket = within(screen.getByRole("complementary"));
      expect(basket.getAllByTitle("Изменить количество/цену")).toHaveLength(2);
      expect(basket.getByText("2,25", { exact: true })).toBeInTheDocument(); expect(basket.getByText("0.50", { exact: true })).toBeInTheDocument();
      expect(basket.getAllByRole("button", { name: "Партии" }).every(button => button.hasAttribute("disabled"))).toBe(true);
      expect(latest.orderTotal).toBeNull(); expect(sessionStorage.getItem(key)).toBe(raw);
      expectNoBusinessCalls();
    } finally { view.unmount(); sessionStorage.removeItem(key); }
  });

  it("shows prior entered price as unconfirmed and preserves invalid raw text through the real quantity popover and reopen", async () => {
    let latest!: ProductPickerState;
    render(<SavedCallHarness onState={picker => { latest = picker; }} />);
    await chooseWarehouse();
    act(() => latest.addSkuWithQty(sku, 2.25, 100));
    const key = latest.rows[0].rowKey;
    expect(screen.getByText(/Ранее введённая цена:/)).toHaveTextContent("100.00");
    const basket = within(screen.getByRole("complementary"));
    expect(basket.queryByText("225.00 BYN", { exact: true })).toBeNull();
    fireEvent.click(basket.getByTitle("Изменить количество/цену"));
    const quantity = screen.getByRole("dialog", { name: `Количество и цена: ${sku.title}` });
    expect(within(quantity).getByLabelText("Цена за единицу")).toHaveValue("100");
    expect(within(quantity).getByText("Цена не подтверждена", { exact: true })).toBeInTheDocument();
    fireEvent.change(within(quantity).getByLabelText("Количество товара"), { target: { value: "1," } });
    fireEvent.click(within(quantity).getByRole("button", { name: "Отмена" }));
    fireEvent.click(within(screen.getByRole("dialog", { name: "Подбор товара" })).getByRole("button", { name: "Закрыть" }));
    fireEvent.click(screen.getByRole("button", { name: "Reopen saved call picker" }));
    expect(latest.rows[0]).toMatchObject({ rowKey: key, qty: 2.25, qtyText: "1,", priceOverride: 100 });
    expect(latest.agreedPriceOf(latest.rows[0])).toBeNull(); expect(latest.orderTotal).toBeNull();
    expect(latest.quantityWriteBlockReason()).toContain("Введите положительное количество");
    expectNoBusinessCalls();
  });

  it("refuses a native organization mismatch without replacing the retained call scope or manufacturing a deal id", async () => {
    let latest!: ProductPickerState;
    const mismatched: CallPickerBinding = { ...binding, status: "verified", scope: { ...binding.scope, organizationId: 2 } };
    render(<SavedCallHarness scopeBinding={mismatched} onState={picker => { latest = picker; }} />);
    await chooseWarehouse();
    act(() => latest.addSkuWithQty(sku, 2.25));
    const row = latest.rows[0];
    fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]);
    expect(screen.getByRole("alert")).toHaveTextContent("Контекст звонка и организация склада не совпадают");
    expect(latest.rows).toEqual([row]); expect(latest.callDraft?.scope.organizationId).toBe(2);
    expect(latest.callDraft?.warehouse).toBeNull(); expect(latest.catalogDraft).toBeNull();
    expectNoBusinessCalls();
  });
});


describe("G03 full360 v2 modal", () => {
  const identity = { id: 1, crm_client_id: null, crm_contact_id: null, counterparty_id: 9, branch_id: null, owner_id: 8 };
  const scope = { dealId: 1, organizationId: 1, installationRevision: 1, principal: "app_user:7" };
  let active: boolean;
  const binding = () => ({ scope, identity, isCurrent: () => active, invalidate: () => { active = false; } });
  beforeEach(() => {
    active = true;
    for (const key of Object.keys(sessionStorage)) if (key.startsWith("crm.catalog-v2-pending:")) sessionStorage.removeItem(key);
    vi.spyOn(priceApi, "fetchDealCatalogPriceContextV2").mockResolvedValue({ ...contextFixture(), version: 2,
      current_principal: scope.principal, deal_identity: identity });
  });
  afterEach(() => {
    vi.restoreAllMocks();
    for (const key of Object.keys(sessionStorage)) if (key.startsWith("crm.catalog-v2-pending:")) sessionStorage.removeItem(key);
  });
  function responseFor(command: catalogItemApi.FrozenCatalogV2AddCommand) {
    const cached = savedCommands.get(command.requestKey); if (cached) return cached;
    const body = JSON.parse(command.bodyJson), capture = command.proof.priceCapture;
    const legacyPrice = catalogItemApi.freezeCatalogAddCommand(1, { sku_id: body.sku_id, qty: body.qty,
      request_key: body.request_key, catalog_price_selection: body.catalog_price_selection,
      catalog_context: { organization_id: 1, installation_revision: 1 } });
    const legacy = catalogItemApi.freezeCombinedCatalogOriginAddCommand(1, capture, legacyPrice,
      command.proof.origin!.source, body.origin_selection);
    return savedCombined(legacy);
  }
  async function prepare(onState?: (value: ProductPickerState) => void) {
    const props = { catalogV2: binding(), initialQty: 2.25, onState };
    const view = render(<Harness {...props} />); await chooseWarehouse(); await confirmPricesAndOrigins();
    return { view, props };
  }
  it("uses only strict v2 combined ADD and receipt/readback before removing its row", async () => {
    let latest!: ProductPickerState;
    const add = vi.spyOn(catalogItemApi, "addCatalogV2DealItem").mockImplementation(async command => responseFor(command).acknowledgement);
    vi.spyOn(catalogItemApi, "reconcileCatalogV2Receipt").mockImplementation(async command => responseFor(command).receipt);
    vi.mocked(catalogItemApi.fetchDealItemsStrict).mockImplementation(async () => [...savedCommands.values()].map(value => value.current));
    await prepare(value => { latest = value; });
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    await waitFor(() => expect(latest.rows).toHaveLength(0));
    expect(add).toHaveBeenCalledTimes(1);
    expect(add.mock.calls[0][0].endpoint).toBe("/api/sales/deals/1/items/catalog-v2");
    expect(JSON.parse(add.mock.calls[0][0].bodyJson)).toMatchObject({ qty: "2.25", catalog_context: { version: 2, expected_principal: "app_user:7" } });
    expect(catalogItemApi.readCatalogV2Pending(scope)[0].phase).toBe("settled");
    expect(catalogItemApi.addCombinedCatalogOriginDealItem).not.toHaveBeenCalled(); expect(api.addDealItem).not.toHaveBeenCalled();
    expect(priceApi.fetchDealCatalogPriceContext).not.toHaveBeenCalled();
  });
  it("keeps unknown original across reopen and resolves by GET only without another UUID or ADD", async () => {
    let latest!: ProductPickerState;
    const add = vi.spyOn(catalogItemApi, "addCatalogV2DealItem").mockRejectedValue(new catalogItemApi.CatalogV2WriteError("unknown"));
    const receipt = vi.spyOn(catalogItemApi, "reconcileCatalogV2Receipt");
    const { view, props } = await prepare(value => { latest = value; });
    await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
    expect(add).toHaveBeenCalledTimes(1); const record = catalogItemApi.readCatalogV2Pending(scope)[0];
    const saved = responseFor(record.command);
    receipt.mockResolvedValue(saved.receipt); vi.mocked(catalogItemApi.fetchDealItemsStrict).mockResolvedValue([saved.current]);
    view.rerender(<Harness {...props} modalOpen={false} />); view.rerender(<Harness {...props} />);
    const restored = await screen.findByRole("combobox", { name: "Склад для подбора" });
    await waitFor(() => expect(restored).toHaveValue("1"));
    expect(latest.catalogDraft?.warehouse).toEqual({ id: warehouse.id, name: warehouse.name, title: warehouse.title });
    const recover = await within(screen.getByLabelText("Условия цены каталога")).findByRole("button", { name: "Сверить исходные запросы" });
    await waitFor(() => expect(recover).toBeEnabled());
    const uuid = vi.spyOn(crypto, "randomUUID");
    await act(async () => { fireEvent.click(recover); });
    await waitFor(() => expect(latest.rows).toHaveLength(0));
    expect(add).toHaveBeenCalledTimes(1); expect(uuid).not.toHaveBeenCalled();
    expect(catalogItemApi.readCatalogV2Pending(scope)[0].command).toEqual(record.command);
  });
  it("keeps confirmed intentions when reselecting the same warehouse option with is_active metadata", async () => {
    let latest!: ProductPickerState;
    await prepare(value => { latest = value; });
    const row = latest.rows[0], before = latest.catalogDraft!, rowDraft = before.rows[row.rowKey!];
    expect(warehouse).toHaveProperty("is_active", true);
    expect(before.warehouse).toEqual({ id: warehouse.id, name: warehouse.name, title: warehouse.title });
    expect(rowDraft.priceConfirmed).toBe(true); expect(rowDraft.originDraft?.confirmed).toBeDefined();
    await chooseWarehouse();
    expect(latest.catalogDraft).toBe(before);
    expect(latest.catalogDraft!.rows[row.rowKey!]).toBe(rowDraft);
    expect(latest.rows[0]).toBe(row);
    expect(catalogItemApi.readCatalogV2Pending(scope)).toEqual([]);
  });
  it.each(["quantity", "warehouse", "legacy-metadata"] as const)(
    "retains the original command and changed draft on %s during unknown recovery", async change => {
      let latest!: ProductPickerState;
      mockCatalog([sku], { warehouses: [warehouse, secondWarehouse] });
      const add = vi.spyOn(catalogItemApi, "addCatalogV2DealItem").mockRejectedValue(new catalogItemApi.CatalogV2WriteError("unknown"));
      const receipt = vi.spyOn(catalogItemApi, "reconcileCatalogV2Receipt");
      const { view, props } = await prepare(value => { latest = value; });
      await act(async () => { fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]); });
      expect(add).toHaveBeenCalledTimes(1);
      let record = catalogItemApi.readCatalogV2Pending(scope)[0];
      const frozenBody = record.command.bodyJson, frozenKey = record.command.requestKey;
      if (change === "quantity") act(() => latest.setRowQtyText(latest.rows[0], "3,25"));
      if (change === "warehouse") {
        fireEvent.change(screen.getByRole("combobox", { name: "Склад для подбора" }), { target: { value: "2" } });
        await waitFor(() => expect(latest.catalogDraft?.warehouse?.id).toBe(2));
      }
      if (change === "legacy-metadata") {
        // Arrange a persisted pre-normalization record, retaining its frozen command.
        const historicalSnapshot = JSON.parse(record.rowSnapshot);
        historicalSnapshot.warehouse.is_active = true;
        record = { ...record, rowSnapshot: JSON.stringify(historicalSnapshot) };
        sessionStorage.setItem(`crm.catalog-v2-pending:1:1:app_user:7:1:${frozenKey}`, JSON.stringify(record));
      }
      const expectedRow = structuredClone(latest.rows[0]), expectedWarehouse = structuredClone(latest.catalogDraft?.warehouse);
      const expectedAllocations = structuredClone(latest.catalogDraft?.rows[expectedRow.rowKey!]?.originDraft?.allocations);
      const saved = responseFor(record.command);
      receipt.mockResolvedValue(saved.receipt); vi.mocked(catalogItemApi.fetchDealItemsStrict).mockResolvedValue([saved.current]);
      view.rerender(<Harness {...props} modalOpen={false} />); view.rerender(<Harness {...props} />);
      const restored = await screen.findByRole("combobox", { name: "Склад для подбора" });
      await waitFor(() => expect(restored).toHaveValue(change === "warehouse" ? "2" : "1"));
      const recover = await within(screen.getByLabelText("Условия цены каталога")).findByRole("button", { name: "Сверить исходные запросы" });
      await waitFor(() => expect(recover).toBeEnabled());
      const uuid = vi.spyOn(crypto, "randomUUID");
      await act(async () => { fireEvent.click(recover); });
      expect(await screen.findByText(/Квитанция сохранена; количество исходной строки изменилось/)).toBeInTheDocument();
      expect(latest.rows).toEqual([expectedRow]); expect(latest.catalogDraft?.warehouse).toEqual(expectedWarehouse);
      expect(latest.catalogDraft?.rows[expectedRow.rowKey!]?.originDraft?.allocations).toEqual(expectedAllocations);
      const retained = catalogItemApi.readCatalogV2Pending(scope)[0];
      expect(retained.phase).toBe("settled"); expect(retained.receipt).toEqual(saved.receipt);
      expect(retained.rowSnapshot).toBe(record.rowSnapshot);
      expect(retained.command.bodyJson).toBe(frozenBody); expect(retained.command.requestKey).toBe(frozenKey);
      expect(add).toHaveBeenCalledTimes(1); expect(uuid).not.toHaveBeenCalled();
      expect(receipt).toHaveBeenCalledTimes(1); expect(catalogItemApi.fetchDealItemsStrict).toHaveBeenCalledTimes(1);
    },
  );
  it("stops a delayed prePOST price read after opening invalidation", async () => {
    const add = vi.spyOn(catalogItemApi, "addCatalogV2DealItem"); await prepare();
    const wait = deferred<priceApi.CatalogPriceAddPreparation>();
    vi.mocked(priceApi.prepareCatalogAddFromCurrentPrice).mockReturnValueOnce(wait.promise);
    fireEvent.click(screen.getAllByRole("button", { name: "Перенести в документ" })[0]);
    await waitFor(() => expect(priceApi.prepareCatalogAddFromCurrentPrice).toHaveBeenCalledTimes(2));
    const input = vi.mocked(priceApi.prepareCatalogAddFromCurrentPrice).mock.calls[1][0];
    active = false; await act(async () => { wait.resolve(preparedPrice(input)); });
    expect(add).not.toHaveBeenCalled(); expect(catalogItemApi.readCatalogV2Pending(scope)).toEqual([]);
  });
});
