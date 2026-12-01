import type { DealDoc } from "@/lib/api";
import { configureCompany,render,resetCompany,waitForCompany } from "@/test/installation-company";
import { act,fireEvent,screen,waitFor } from "@testing-library/react";
import { beforeEach,beforeEach as configureBeforeEach,expect,it,vi } from "vitest";
import { InvoiceLateReservation } from "./invoice-late-reservation";
import { sameDocumentBasis } from "./deal-document-card";
import type { DocumentReadiness } from "./deal-documents";
import { loadReservation, saveReservation } from "@/lib/invoice-late-reservation-api";
import { InvoiceError } from "@/lib/invoice-issuance-api";
import { INSTALLATION_CHANGED } from "@/lib/installation-events";
const auth = vi.hoisted(() => ({ generation: "123e4567-e89b-42d3-a456-426614174000" }));
const serverInstallation = vi.hoisted(() => ({
  current: null as { id: number; name: string; unp: string; revision?: number } | null,
}));
vi.mock("@/lib/auth-generation", () => ({ captureAuthGeneration: () => auth.generation }));
vi.mock("@/lib/instance-organization", async () => {
 const fixture = await import("@/test/installation-company");
 return { fetchInstanceOrganization: async () => serverInstallation.current ?? fixture.fetchTestInstanceOrganization() };
});
vi.mock("@/lib/document-register-api", () => ({ fetchRegisterOrganizations: async () => [{ id: 7, name: "Компания", unp: "123" }] }));
const doc: DealDoc = { id: 3, kind: "invoice", number: "1", amount: 200, status: "issued", version: 1, content_sha256: "a".repeat(64), reserve_mode: "on_order", reserve_status: "unreserved", valid_until: "2026-09-15", onec_ref: null };
beforeEach(() => {
  sessionStorage.clear(); vi.restoreAllMocks(); auth.generation = "123e4567-e89b-42d3-a456-426614174000";
  serverInstallation.current = null;
});
it("reserves from original lines and restores the same request after remount", async () => {
  const requestKey = "123e4567-e89b-42d3-a456-426614174001", control = readyReservation();
  const uuid = vi.spyOn(crypto, "randomUUID").mockReturnValue(requestKey);
  const found = { version: 1, state: "found", request_key: requestKey, request_hash: "b".repeat(64), retry_allowed: false,
    reservation: { document_id: 3, document_version: 1, content_sha256: doc.content_sha256, status_at_reservation: "issued",
      reservation_digest: "c".repeat(64), created_at: "2026-11-17T10:15:00Z" },
    current_document: { ...doc, status: "cancelled", reserve_status: "released" } };
  const fetcher = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json({ organization_id: 7, deal_id: 1, document_id: 3, document_version: 1, content_sha256: doc.content_sha256,
    lines: [{ line_no: 1, item_id: 10, sku_id: 44, name: "Товар", sku_code: "SKU", unit: "шт", qty: "2.00" }],
    availability: { organization_id: 7, source: "wms_physical", rows: [{ sku_code: "SKU", warehouse: "W", physical: "2.00", reserved: "0.00", free: "2.00" }] } }))
    .mockResolvedValueOnce(Response.json(legacyOriginPreview()))
    .mockResolvedValueOnce(Response.json(legacyOriginPreview()))
    .mockRejectedValueOnce(new Error("lost"))
    .mockResolvedValueOnce(Response.json(found));
  const refresh = vi.fn(async () => {});
  const view = render(<InvoiceLateReservation dealId="1" doc={doc} refresh={refresh} readiness={control.gate} />);
  await waitForCompany();
  await waitForCompany();
  await configureCompany("7");
  await waitFor(() => expect(screen.getByText("Проверить доступность")).toBeEnabled());
  fireEvent.click(screen.getByText("Проверить доступность"));
  await screen.findByText("1. Товар · SKU · 2.00 шт");
  fireEvent.change(screen.getByLabelText("Склад распределения 1"), { target: { value: "W" } });
  fireEvent.click(screen.getByText("Проверить партии"));
  await screen.findByText("Для этого склада партии не привязаны; сервер проверит текущую политику при резерве.");
  fireEvent.click(screen.getByLabelText("Подтвердить распределение строки 1"));
  fireEvent.change(screen.getByLabelText("Основание проверки склада"), { target: { value: "Поступление проверено" } });
  fireEvent.click(screen.getByLabelText("Подтверждаю полноту журнала склада"));
  fireEvent.click(screen.getByText("Подтвердить резерв"));
  await screen.findByRole("alert");
  view.unmount();
  render(<InvoiceLateReservation dealId="1" doc={{ ...doc, status: "cancelled", reserve_status: "released" }} refresh={refresh} readiness={control.gate} />);
  await waitForCompany();
  const reconcile = await screen.findByText("Сверить документы");
  await waitFor(() => expect(reconcile).toBeEnabled());
  fireEvent.click(reconcile);
  await screen.findByText(/Исторический результат: резерв найден/);
  expect(screen.getByText(/Текущее состояние при сверке: счёт отменён, товар освобождён/)).toBeInTheDocument();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(fetcher.mock.calls[3][1]?.body).toBe(fetcher.mock.calls[4][1]?.body);
  expect(String(fetcher.mock.calls[4][0])).toMatch(/\/reservation\/reconcile$/);
  expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation"))).toHaveLength(1);
  expect(loadReservation("1", 3)?.command.request_key).toBe(requestKey);
  expect(control.gate.recordOutcome).toHaveBeenCalledWith(expect.objectContaining({ id: 3 }), "reservation", "confirmed", true);
  expect(refresh).not.toHaveBeenCalled();
  uuid.mockRestore();
});

configureBeforeEach(() => resetCompany(7));

it("keeps an earlier uncertain reservation visible if storage is unavailable during retry", async () => {
  const command = { organization_id: 7, expected_document_version: 1, expected_content_sha256: "a".repeat(64),
    request_key: "123e4567-e89b-42d3-a456-426614174000", allocations: [{ line_no: 1, warehouse: "W", qty: "2.00" }],
    evidence: "Проверен журнал", journal_complete: true as const };
  const pending = { dealId: "1", documentId: 3, command, body: JSON.stringify(command) };
  saveReservation(pending);
  const fetcher = vi.spyOn(globalThis, "fetch"), control = readyReservation();
  render(<InvoiceLateReservation dealId="1" doc={doc} refresh={vi.fn(async () => {})} readiness={control.gate} />);
  await waitForCompany();
  const retry = await screen.findByText("Сверить документы");
  await waitFor(() => expect(retry).toBeEnabled());
  const storage = Object.getPrototypeOf(sessionStorage) as Storage;
  const read = vi.spyOn(storage, "getItem").mockImplementation(() => { throw new Error("storage unavailable"); });
  try {
    fireEvent.click(retry);
    await screen.findByRole("alert");
    expect(screen.getByText("Сверить документы")).toBeInTheDocument();
    expect(fetcher).not.toHaveBeenCalled();
  } finally { read.mockRestore(); }
  expect(loadReservation("1", 3)).toEqual(pending);
});

it("shows a confirmed reservation and blocks resending if journal cleanup fails", async () => {
  const requestKey = "123e4567-e89b-42d3-a456-426614174000", control = readyReservation();
  const uuid = vi.spyOn(crypto, "randomUUID").mockReturnValue(requestKey);
  const reserved = { ...doc, reserve_status: "reserved" };
  const pending = uncertainReservation(requestKey);
  const found = lateReconcileResponse(pending, "found");
  const fetcher = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(originalPreview()))
    .mockResolvedValueOnce(Response.json(legacyOriginPreview())).mockResolvedValueOnce(Response.json(legacyOriginPreview()))
    .mockResolvedValueOnce(Response.json({ document: reserved, reservation_digest: "b".repeat(64), replayed: false }))
    .mockResolvedValueOnce(Response.json([reserved])).mockResolvedValueOnce(Response.json(found));
  const refresh = vi.fn(async () => {});
  render(<InvoiceLateReservation dealId="1" doc={doc} refresh={refresh} readiness={control.gate} />);
  await chooseReservation();
  const storage = Object.getPrototypeOf(sessionStorage) as Storage;
  const remove = vi.spyOn(storage, "removeItem").mockImplementation(() => { throw new Error("cleanup unavailable"); });
  try {
    fireEvent.click(screen.getByText("Подтвердить резерв"));
    await screen.findByText(/Резерв подтверждён. Локальный журнал требует проверки/);
    const retry = await screen.findByText("Сверить документы");
    await waitFor(() => expect(retry).toBeEnabled()); fireEvent.click(retry);
    await screen.findByText(/Исторический результат: резерв найден/);
    expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation"))).toHaveLength(1);
    expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation\/reconcile"))).toHaveLength(1);
    expect(refresh).toHaveBeenCalledOnce();
    const post = fetcher.mock.calls.find(([url]) => String(url).endsWith("/reservation"));
    const reconcile = fetcher.mock.calls.find(([url]) => String(url).endsWith("/reservation/reconcile"));
    expect(post?.[1]?.body).toBe(reconcile?.[1]?.body);
    expect(loadReservation("1", 3)?.command.request_key).toBe(requestKey);
    expect(control.gate.recordOutcome).toHaveBeenCalledWith(expect.objectContaining({ id: 3 }), "reservation", "confirmed", true);
  } finally { remove.mockRestore(); uuid.mockRestore(); fetcher.mockRestore(); }
});

function readyReservation() {
  let ready = true, epoch = 1;
  const gate: DocumentReadiness = { ready, canUse: () => ready, ownerCurrent: () => true, retain: vi.fn(), recordOutcome: vi.fn(), capture: () => {
    const captured = epoch; return ready ? () => ready && epoch === captured : null;
  } };
  return { gate, change(value: boolean) { ready = value; gate.ready = value; epoch++; } };
}
function basisAwareReservation(initial: DealDoc) {
  let current = initial, epoch = 1;
  const gate: DocumentReadiness = {
    ready: true,
    canUse: candidate => !candidate || sameDocumentBasis(candidate, current),
    ownerCurrent: () => true,
    retain: vi.fn(),
    recordOutcome: vi.fn(),
    capture: candidate => {
      if (candidate && !sameDocumentBasis(candidate, current)) return null;
      const captured = epoch, capturedBasis = candidate;
      return () => epoch === captured && (!capturedBasis || sameDocumentBasis(capturedBasis, current));
    },
  };
  return { gate, update(next: DealDoc) { current = next; epoch++; } };
}
function originalPreview() {
  return { organization_id: 7, deal_id: 1, document_id: 3, document_version: 1, content_sha256: doc.content_sha256,
    lines: [{ line_no: 1, item_id: 10, sku_id: 44, name: "Товар", sku_code: "SKU", unit: "шт", qty: "2.00" }],
    availability: { organization_id: 7, source: "wms_physical", rows: [{ sku_code: "SKU", warehouse: "W", physical: "2.00", reserved: "0.00", free: "2.00" }] } };
}
function legacyOriginPreview() {
  const base = originalPreview(), digest = "c".repeat(64);
  return { ...base, origin_previews: [{ line_no: 1, warehouse: "W", sku_id: 44, sku_code: "SKU",
    origin_choices: { schema_version: 1, organization_id: 7, warehouse_id: 11, warehouse: "W", sku_id: 44, sku_code: "SKU",
      policy: "legacy", certified: false, choices: [], digest },
    origin_metadata: { schema_version: 2, origin_choices_digest: digest, rows: [] } }] };
}
function strictOriginPreview() {
  const base = originalPreview(), digest = "d".repeat(64);
  return { ...base, origin_previews: [{ line_no: 1, warehouse: "W", sku_id: 44, sku_code: "SKU",
    origin_choices: { schema_version: 1, organization_id: 7, warehouse_id: 11, warehouse: "W", sku_id: 44, sku_code: "SKU",
      policy: "receipt_bound_v1", certified: true, digest,
      choices: [{ source_movement_id: 101, receipt_line_id: 201, free: "2.00" }, { source_movement_id: 102, receipt_line_id: 202, free: "0.00" }] },
    origin_metadata: { schema_version: 2, origin_choices_digest: digest, rows: [
      { source_movement_id: 101, receipt_line_id: 201, receipt_id: 301, receipt_number: "R-301", batch_ref: "LOT-1", qc_decided_at: null, arrival_date: "2026-11-01" },
      { source_movement_id: 102, receipt_line_id: 202, receipt_id: 302, receipt_number: "R-302", batch_ref: "LOT-2", qc_decided_at: null, arrival_date: null },
    ] } }] };
}
function strictKnownOriginPreview() {
  const preview = strictOriginPreview();
  preview.origin_previews[0].origin_choices.choices[1].free = "2.00";
  preview.origin_previews[0].origin_metadata.rows[1].arrival_date = "2026-11-02";
  return preview;
}
function strictUnknownPositiveOriginPreview() {
  const preview = strictOriginPreview();
  preview.origin_previews[0].origin_choices.choices[1].free = "2.00";
  return preview;
}
function twoLinePreview() {
  const preview = originalPreview();
  return { ...preview,
    lines: [preview.lines[0], { ...preview.lines[0], line_no: 2, item_id: 11, qty: "1.00" }],
    availability: { ...preview.availability,
      rows: [{ ...preview.availability.rows[0], physical: "3.00", free: "3.00" }] },
  };
}
function twoLineOriginPreview() {
  const fact = strictKnownOriginPreview().origin_previews[0];
  return { ...twoLinePreview(), origin_previews: [fact, { ...fact, line_no: 2 }] };
}
async function chooseReservation() {
  await waitForCompany();
  await waitFor(() => expect(screen.getByText("Проверить доступность")).toBeEnabled());
  fireEvent.click(screen.getByText("Проверить доступность")); await screen.findByText("1. Товар · SKU · 2.00 шт");
  fireEvent.change(screen.getByLabelText("Склад распределения 1"), { target: { value: "W" } });
  fireEvent.click(screen.getByText("Проверить партии"));
  await screen.findByText("Для этого склада партии не привязаны; сервер проверит текущую политику при резерве.");
  fireEvent.click(screen.getByLabelText("Подтвердить распределение строки 1"));
  fireEvent.change(screen.getByLabelText("Основание проверки склада"), { target: { value: "retained evidence" } });
  fireEvent.click(screen.getByLabelText("Подтверждаю полноту журнала склада"));
}

it("records a late confirmed response without updating the previous owner or marking it unknown", async () => {
  const ready = readyReservation(), outcome = vi.fn();
  let current = true; ready.gate.ownerCurrent = () => current; ready.gate.recordOutcome = outcome;
  const reserved = { ...doc, reserve_status: "reserved" };
  let deliver!: (response: Response) => void;
  const delayed = new Promise<Response>(resolve => { deliver = resolve; });
  const fetcher = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(originalPreview()))
    .mockResolvedValueOnce(Response.json(legacyOriginPreview())).mockResolvedValueOnce(Response.json(legacyOriginPreview()))
    .mockReturnValueOnce(delayed).mockResolvedValueOnce(Response.json([reserved]));
  const refresh = vi.fn(async () => {});
  render(<InvoiceLateReservation dealId="1" doc={doc} refresh={refresh} readiness={ready.gate} />);
  await chooseReservation();
  const storage = Object.getPrototypeOf(sessionStorage) as Storage;
  const remove = vi.spyOn(storage, "removeItem").mockImplementation(() => { throw new Error("cleanup unavailable"); });
  try {
    fireEvent.click(screen.getByText("Подтвердить резерв"));
    await waitFor(() => expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation"))).toHaveLength(1));
    current = false;
    await act(async () => deliver(Response.json({ document: reserved, reservation_digest: "b".repeat(64), replayed: false })));
    await waitFor(() => expect(outcome).toHaveBeenCalledWith(doc, "reservation", "confirmed", false));
    expect(outcome.mock.calls.some(call => call[2] === "unknown")).toBe(false);
    expect(screen.queryByText(/Резерв подтверждён. Локальный журнал требует проверки/)).not.toBeInTheDocument();
    expect(refresh).not.toHaveBeenCalled();
    expect(loadReservation("1", 3)).not.toBeNull();
  } finally { remove.mockRestore(); }
});

it("keeps a new candidate if storage fails after writing it but before send", async () => {
  const control = readyReservation(), reserved = { ...doc, reserve_status: "reserved" };
  const fetcher = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(originalPreview()))
    .mockResolvedValueOnce(Response.json(legacyOriginPreview())).mockResolvedValueOnce(Response.json(legacyOriginPreview()))
    .mockResolvedValueOnce(Response.json(legacyOriginPreview()))
    .mockResolvedValueOnce(Response.json({ document: reserved, reservation_digest: "b".repeat(64), replayed: false }))
    .mockResolvedValueOnce(Response.json([reserved]));
  render(<InvoiceLateReservation dealId="1" doc={doc} refresh={vi.fn(async () => {})} readiness={control.gate} />);
  await chooseReservation();
  const storage = Object.getPrototypeOf(sessionStorage) as Storage;
  const originalRead = storage.getItem;
  let reads = 0;
  const read = vi.spyOn(storage, "getItem").mockImplementation(function (this: Storage, key: string) {
    if (key.startsWith("erp-late-reservation-v1:") && ++reads > 1) throw new Error("readback unavailable");
    return originalRead.call(this, key);
  });
  try {
    fireEvent.click(screen.getByText("Подтвердить резерв"));
    await screen.findByRole("alert");
    expect(screen.getByText("Проверить и отправить резерв")).toBeInTheDocument();
    expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation"))).toHaveLength(0);
  } finally { read.mockRestore(); }
  const original = loadReservation("1", 3);
  expect(original).not.toBeNull();
  fireEvent.click(screen.getByText("Проверить и отправить резерв"));
  await screen.findByText("Резерв подтверждён. Оригинал счёта сохранён.");
  const posts = fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation"));
  expect(posts).toHaveLength(1);
  expect(posts[0][1]?.body).toBe(original!.body);
});

it("invalidates distribution and journal confirmation on failed source refresh without losing fields", async () => {
  const refresh = vi.fn().mockResolvedValue(undefined);
  const fetcher = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(originalPreview()))
    .mockResolvedValueOnce(Response.json(legacyOriginPreview())).mockRejectedValueOnce(new Error("offline"));
  render(<InvoiceLateReservation dealId="1" doc={doc} refresh={refresh} />);
  await chooseReservation();
  fireEvent.click(screen.getByText("Проверить партии"));
  await screen.findByText("offline");
  expect(screen.getByLabelText("Склад распределения 1")).toHaveValue("W");
  expect(screen.getByLabelText("Количество распределения 1")).toHaveValue("2.00");
  expect(screen.getByLabelText("Основание проверки склада")).toHaveValue("retained evidence");
  expect(screen.getByLabelText("Подтверждаю полноту журнала склада")).not.toBeChecked();
  expect(screen.getByText("Складские данные устарели. Повторите проверку доступности и партий.")).toBeInTheDocument();
  expect(screen.getByText("Подтвердить резерв")).toBeDisabled();
  expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation"))).toEqual([]);
});

it("writes the exact FIFO source slices only after a fresh preview", async () => {
  const reserved = { ...doc, reserve_status: "reserved" };
  const fetcher = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(originalPreview()))
    .mockResolvedValueOnce(Response.json(strictOriginPreview()))
    .mockResolvedValueOnce(Response.json(strictOriginPreview()))
    .mockResolvedValueOnce(Response.json({ document: reserved, reservation_digest: "b".repeat(64), replayed: false }))
    .mockResolvedValueOnce(Response.json([reserved]));
  const refresh = vi.fn().mockResolvedValue(undefined);
  render(<InvoiceLateReservation dealId="1" doc={doc} refresh={refresh} />);
  await waitForCompany();
  await waitFor(() => expect(screen.getByText("Проверить доступность")).toBeEnabled());
  fireEvent.click(screen.getByText("Проверить доступность"));
  await screen.findByText("1. Товар · SKU · 2.00 шт");
  fireEvent.change(screen.getByLabelText("Склад распределения 1"), { target: { value: "W" } });
  fireEvent.click(screen.getByText("Проверить партии"));
  await screen.findByText(/Поступление R-301/);
  expect(screen.getByText(/В оригинале · не резерв: исторический выбор не сохранён/)).toBeInTheDocument();
  expect(screen.getByText(/Покрытие: 0 из 1 строк подтверждено/)).toBeInTheDocument();
  fireEvent.click(screen.getByText("Изменить партии"));
  expect(screen.getByLabelText("Количество партии 1 W 101")).toHaveValue("2.00");
  expect(screen.getByLabelText("Количество партии 1 W 102")).toHaveValue("");
  fireEvent.click(screen.getByText("Скрыть партии"));
  fireEvent.click(screen.getByText("Подтвердить предложение"));
  await waitFor(() => expect(screen.getByText(/Покрытие: 1 из 1 строк подтверждено/)).toBeInTheDocument());
  fireEvent.change(screen.getByLabelText("Основание проверки склада"), { target: { value: "Проверен журнал склада" } });
  fireEvent.click(screen.getByLabelText("Подтверждаю полноту журнала склада"));
  fireEvent.click(screen.getByText("Подтвердить резерв"));
  await screen.findByText("Резерв подтверждён. Оригинал счёта сохранён.");
  const postIndex = fetcher.mock.calls.findIndex(([url]) => String(url).endsWith("/reservation"));
  const command = JSON.parse(String(fetcher.mock.calls[postIndex][1]?.body));
  expect(command.allocations).toEqual([{ line_no: 1, warehouse: "W", qty: "2.00",
    origin_slices: [{ source_movement_id: 101, receipt_line_id: 201, qty: "2.00" }] }]);
  expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation-preview"))).toHaveLength(3);
  expect(JSON.parse(String(fetcher.mock.calls[2][1]?.body)).origin_requests).toEqual([{ line_no: 1, warehouse: "W" }]);
  expect(refresh).toHaveBeenCalledOnce();
});

it("clears an old untouched FIFO draft after repeated refresh confirms a positive unknown-date source", async () => {
  const refresh = vi.fn().mockResolvedValue(undefined), unknown = strictUnknownPositiveOriginPreview();
  const fetcher = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(originalPreview()))
    .mockResolvedValueOnce(Response.json(strictKnownOriginPreview()))
    .mockResolvedValueOnce(Response.json(unknown)).mockResolvedValueOnce(Response.json(unknown));
  render(<InvoiceLateReservation dealId="1" doc={doc} refresh={refresh} />);
  await waitForCompany();
  await waitFor(() => expect(screen.getByText("Проверить доступность")).toBeEnabled());
  fireEvent.click(screen.getByText("Проверить доступность"));
  await screen.findByText("1. Товар · SKU · 2.00 шт");
  fireEvent.change(screen.getByLabelText("Склад распределения 1"), { target: { value: "W" } });
  fireEvent.click(screen.getByText("Проверить партии"));
  await screen.findByText(/Поступление R-301/);
  fireEvent.click(screen.getByText("Изменить партии"));
  expect(screen.getByLabelText("Количество партии 1 W 101")).toHaveValue("2.00");
  fireEvent.click(screen.getByText("Скрыть партии"));

  fireEvent.click(screen.getByText("Проверить партии"));
  await screen.findByText("Складские данные устарели. Повторите проверку доступности и партий.");
  const recheck = screen.getByRole("button", { name: "Проверить партии", exact: true });
  await waitFor(() => expect(recheck).toBeEnabled());
  fireEvent.click(recheck);
  await waitFor(() => expect(screen.queryByText("Складские данные устарели. Повторите проверку доступности и партий.")).toBeNull());
  fireEvent.click(screen.getByText("Изменить партии"));
  expect(screen.getByLabelText("Количество партии 1 W 101")).toHaveValue("");
  fireEvent.change(screen.getByLabelText("Основание проверки склада"), { target: { value: "Проверен журнал склада" } });
  fireEvent.click(screen.getByLabelText("Подтверждаю полноту журнала склада"));
  expect(screen.getByText("Подтвердить резерв")).toBeDisabled();
  expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation"))).toEqual([]);
});

it("returns one manual allocation to auto without creating a reservation", async () => {
  const refresh = vi.fn().mockResolvedValue(undefined);
  const fetcher = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(originalPreview()))
    .mockResolvedValueOnce(Response.json(strictKnownOriginPreview()));
  render(<InvoiceLateReservation dealId="1" doc={doc} refresh={refresh} />);
  await waitForCompany();
  await waitFor(() => expect(screen.getByText("Проверить доступность")).toBeEnabled());
  fireEvent.click(screen.getByText("Проверить доступность"));
  await screen.findByText("1. Товар · SKU · 2.00 шт");
  fireEvent.change(screen.getByLabelText("Склад распределения 1"), { target: { value: "W" } });
  fireEvent.click(screen.getByText("Проверить партии"));
  await screen.findByText(/Поступление R-301/);
  fireEvent.click(screen.getByText("Изменить партии"));
  fireEvent.change(screen.getByLabelText("Количество партии 1 W 101"), { target: { value: "1.00" } });
  fireEvent.change(screen.getByLabelText("Количество партии 1 W 102"), { target: { value: "1.00" } });
  fireEvent.click(screen.getByText("Вернуть авто"));
  expect(screen.getByLabelText("Количество партии 1 W 101")).toHaveValue("2.00");
  expect(screen.getByLabelText("Количество партии 1 W 102")).toHaveValue("");
  fireEvent.click(screen.getByText("Скрыть партии"));
  expect(screen.getByText("Подтвердить предложение")).toBeEnabled();
  expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation"))).toEqual([]);
});

it("confirms a valid allocation while a sibling is incomplete and keeps invoice reserve disabled", async () => {
  const refresh = vi.fn().mockResolvedValue(undefined);
  const fetcher = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(twoLinePreview()))
    .mockResolvedValueOnce(Response.json(twoLineOriginPreview()));
  render(<InvoiceLateReservation dealId="1" doc={doc} refresh={refresh} />);
  await waitForCompany();
  await waitFor(() => expect(screen.getByText("Проверить доступность")).toBeEnabled());
  fireEvent.click(screen.getByText("Проверить доступность"));
  await screen.findByText("2. Товар · SKU · 1.00 шт");
  fireEvent.change(screen.getByLabelText("Склад распределения 1"), { target: { value: "W" } });
  fireEvent.change(screen.getByLabelText("Склад распределения 2"), { target: { value: "W" } });
  fireEvent.click(screen.getByText("Проверить партии"));
  expect(await screen.findAllByText(/Поступление R-301/)).toHaveLength(2);
  fireEvent.click(screen.getAllByText("Изменить партии")[1]);
  fireEvent.change(screen.getByLabelText("Количество партии 2 W 102"), { target: { value: "0.00" } });
  expect(screen.getByLabelText("Количество партии 2 W 102")).toHaveValue("");
  fireEvent.click(screen.getAllByText("Подтвердить предложение")[0]);
  await waitFor(() => expect(screen.getByText(/Покрытие: 1 из 2 строк подтверждено/)).toBeInTheDocument());
  expect(screen.getByText("Подтвердить резерв")).toBeDisabled();
  expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation"))).toEqual([]);
});

it("keeps a user's complete manual origin selection through refreshed unknown-date facts", async () => {
  const refresh = vi.fn().mockResolvedValue(undefined), unknown = strictUnknownPositiveOriginPreview();
  const fetcher = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(originalPreview()))
    .mockResolvedValueOnce(Response.json(strictKnownOriginPreview()))
    .mockResolvedValueOnce(Response.json(unknown)).mockResolvedValueOnce(Response.json(unknown));
  render(<InvoiceLateReservation dealId="1" doc={doc} refresh={refresh} />);
  await waitForCompany();
  await waitFor(() => expect(screen.getByText("Проверить доступность")).toBeEnabled());
  fireEvent.click(screen.getByText("Проверить доступность"));
  await screen.findByText("1. Товар · SKU · 2.00 шт");
  fireEvent.change(screen.getByLabelText("Склад распределения 1"), { target: { value: "W" } });
  fireEvent.click(screen.getByText("Проверить партии"));
  await screen.findByText(/Поступление R-301/);
  fireEvent.click(screen.getByText("Изменить партии"));
  fireEvent.change(screen.getByLabelText("Количество партии 1 W 101"), { target: { value: "1.00" } });
  fireEvent.change(screen.getByLabelText("Количество партии 1 W 102"), { target: { value: "0.00" } });
  expect(screen.getByLabelText("Количество партии 1 W 102")).toHaveValue("");
  fireEvent.change(screen.getByLabelText("Количество партии 1 W 102"), { target: { value: "1.00" } });

  fireEvent.click(screen.getByText("Проверить партии"));
  await screen.findByText("Складские данные устарели. Повторите проверку доступности и партий.");
  const recheck = screen.getByRole("button", { name: "Проверить партии", exact: true });
  await waitFor(() => expect(recheck).toBeEnabled());
  fireEvent.click(recheck);
  await waitFor(() => expect(screen.queryByText("Складские данные устарели. Повторите проверку доступности и партий.")).toBeNull());
  expect(screen.getByLabelText("Количество партии 1 W 101")).toHaveValue("1.00");
  expect(screen.getByLabelText("Количество партии 1 W 102")).toHaveValue("1.00");
  fireEvent.click(screen.getByLabelText("Подтвердить распределение строки 1"));
  fireEvent.change(screen.getByLabelText("Основание проверки склада"), { target: { value: "Проверен журнал склада" } });
  fireEvent.click(screen.getByLabelText("Подтверждаю полноту журнала склада"));
  expect(screen.getByText("Подтвердить резерв")).toBeEnabled();
  expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation"))).toEqual([]);
});

it("G03 readiness preserves manual allocation and ignores a preview returned after invalidation", async () => {
  const control = readyReservation(), refresh = vi.fn().mockResolvedValue(undefined);
  let finish!: (response: Response) => void;
  const fetcher = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(originalPreview()))
    .mockResolvedValueOnce(Response.json(legacyOriginPreview()))
    .mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
  const view = render(<InvoiceLateReservation dealId="1" doc={doc} refresh={refresh} readiness={control.gate} />);
  await chooseReservation();
  fireEvent.change(screen.getByLabelText("Количество распределения 1"), { target: { value: "1.50" } });
  fireEvent.click(screen.getByText("Проверить партии"));
  control.change(false); view.rerender(<InvoiceLateReservation dealId="1" doc={doc} refresh={refresh} readiness={{ ...control.gate }} />);
  const stale = legacyOriginPreview();
  await act(async () => { finish(Response.json({ ...stale, lines: [{ ...stale.lines[0], name: "STALE" }] })); });
  expect(screen.getByLabelText("Количество распределения 1")).toHaveValue("1.50");
  expect(screen.getByLabelText("Склад распределения 1")).toHaveValue("W");
  expect(screen.getByLabelText("Основание проверки склада")).toHaveValue("retained evidence");
  expect(screen.queryByText(/STALE/)).toBeNull(); expect(screen.getByText("Подтвердить резерв")).toBeDisabled();
  expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation"))).toEqual([]);
});

it.each(["success", "unknown"])("G03 readiness keeps dispatched reservation %s without repeating its POST", async outcome => {
  const control = readyReservation(), refresh = vi.fn().mockResolvedValue(undefined);
  const requestKey = "123e4567-e89b-42d3-a456-426614174003", uuid = vi.spyOn(crypto, "randomUUID").mockReturnValue(requestKey);
  let finish!: (response: Response) => void, fail!: (error: Error) => void;
  const reserved = { ...doc, reserve_status: "reserved" };
  const fetcher = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(originalPreview()))
    .mockResolvedValueOnce(Response.json(legacyOriginPreview()))
    .mockResolvedValueOnce(Response.json(legacyOriginPreview()))
    .mockImplementationOnce(() => new Promise((resolve, reject) => { finish = resolve; fail = reject; }))
    .mockResolvedValueOnce(Response.json(outcome === "success" ? [reserved]
      : lateReconcileResponse(uncertainReservation(requestKey), "found")));
  const view = render(<InvoiceLateReservation dealId="1" doc={doc} refresh={refresh} readiness={control.gate} />);
  await chooseReservation(); fireEvent.click(screen.getByText("Подтвердить резерв"));
  await waitFor(() => expect(loadReservation("1", 3)).not.toBeNull());
  const frozen = loadReservation("1", 3); expect(frozen).not.toBeNull();
  control.change(false); view.rerender(<InvoiceLateReservation dealId="1" doc={doc} refresh={refresh} readiness={{ ...control.gate }} />);
  await act(async () => {
    if (outcome === "success") finish(Response.json({ document: reserved, reservation_digest: "b".repeat(64), replayed: false }));
    else fail(new Error("lost receipt"));
  });
  if (outcome === "success") {
    expect(screen.getByText("Резерв подтверждён. Оригинал счёта сохранён.")).toBeInTheDocument(); expect(refresh).toHaveBeenCalledOnce();
    expect(loadReservation("1", 3)).toBeNull();
  } else {
    expect(loadReservation("1", 3)).toEqual(frozen);
    control.change(true); view.rerender(<InvoiceLateReservation dealId="1" doc={doc} refresh={refresh} readiness={{ ...control.gate }} />);
    fireEvent.click(screen.getByText("Сверить документы"));
    await screen.findByText(/Исторический результат: резерв найден/);
    expect(refresh).not.toHaveBeenCalled(); expect(loadReservation("1", 3)).toEqual(frozen);
    expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation\/reconcile"))).toHaveLength(1);
  }
  expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation"))).toHaveLength(1);
  const post = fetcher.mock.calls.find(([url]) => String(url).endsWith("/reservation"));
  expect(post?.[1]?.body).toBe(frozen!.body);
  expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation-preview"))).toHaveLength(3);
  uuid.mockRestore();
});

it("G03 readiness keeps a proven unsent storage failure recoverable without losing allocation", async () => {
  const control = readyReservation(), refresh = vi.fn().mockResolvedValue(undefined);
  const reserved = { ...doc, reserve_status: "reserved" };
  const requestKey = "123e4567-e89b-42d3-a456-426614174000";
  const uuid = vi.spyOn(crypto, "randomUUID").mockReturnValue(requestKey);
  const fetcher = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(originalPreview()))
    .mockResolvedValueOnce(Response.json(legacyOriginPreview()))
    .mockResolvedValueOnce(Response.json(legacyOriginPreview()))
    .mockResolvedValueOnce(Response.json(legacyOriginPreview()))
    .mockResolvedValueOnce(Response.json({ document: reserved, reservation_digest: "b".repeat(64), replayed: false }))
    .mockResolvedValueOnce(Response.json([reserved]));
  render(<InvoiceLateReservation dealId="1" doc={doc} refresh={refresh} readiness={control.gate} />); await chooseReservation();
  const store = vi.spyOn(Object.getPrototypeOf(sessionStorage), "setItem").mockImplementation(() => { throw new Error("storage unavailable"); });
  try {
    fireEvent.click(screen.getByText("Подтвердить резерв"));
    await screen.findByText(/Резерв не отправлен/);
    expect(screen.getByText("Проверить и отправить резерв")).toBeEnabled();
    expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation"))).toEqual([]);
    expect(loadReservation("1", 3)).toBeNull();
  } finally { store.mockRestore(); }
  fireEvent.click(screen.getByText("Проверить и отправить резерв"));
  await screen.findByText("Резерв подтверждён. Оригинал счёта сохранён.");
  const posts = fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation"));
  expect(posts).toHaveLength(1);
  expect(JSON.parse(String(posts[0][1]?.body))).toMatchObject({ request_key: requestKey,
    allocations: [{ line_no: 1, warehouse: "W", qty: "2.00" }], evidence: "retained evidence" });
  expect(uuid).toHaveBeenCalledTimes(1);
});

it("does not replace a different saved reservation while recovering a known unsent request", async () => {
  const control = readyReservation();
  const fetcher = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(originalPreview()))
    .mockResolvedValueOnce(Response.json(legacyOriginPreview())).mockResolvedValueOnce(Response.json(legacyOriginPreview()));
  render(<InvoiceLateReservation dealId="1" doc={doc} refresh={vi.fn(async () => {})} readiness={control.gate} />);
  await chooseReservation();
  const storage = Object.getPrototypeOf(sessionStorage) as Storage;
  const write = vi.spyOn(storage, "setItem").mockImplementation(() => { throw new Error("unavailable"); });
  try {
    fireEvent.click(screen.getByText("Подтвердить резерв"));
    await screen.findByText(/Резерв не отправлен/);
  } finally { write.mockRestore(); }
  const command = { organization_id: 7, expected_document_version: 1, expected_content_sha256: "a".repeat(64),
    request_key: "123e4567-e89b-42d3-a456-426614174001", allocations: [{ line_no: 1, warehouse: "W", qty: "1.00" }],
    evidence: "Другая операция", journal_complete: true as const };
  const other = { dealId: "1", documentId: 3, command, body: JSON.stringify(command) };
  saveReservation(other);
  fireEvent.click(screen.getByText("Проверить и отправить резерв"));
  await screen.findByText(/Сохранён другой запрос резерва/);
  expect(loadReservation("1", 3)).toEqual(other);
  expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation"))).toHaveLength(0);
  expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation-preview"))).toHaveLength(3);
});

it.each(["foreign", "owner"])("blocks known-unsent submission when %s changes during the fresh preview", async scenario => {
  const control = readyReservation();
  let owner = true; control.gate.ownerCurrent = () => owner;
  let deliver!: (value: Response) => void;
  const delayed = new Promise<Response>(resolve => { deliver = resolve; });
  const fetcher = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(originalPreview()))
    .mockResolvedValueOnce(Response.json(legacyOriginPreview())).mockResolvedValueOnce(Response.json(legacyOriginPreview()))
    .mockReturnValueOnce(delayed);
  render(<InvoiceLateReservation dealId="1" doc={doc} refresh={vi.fn(async () => {})} readiness={control.gate} />);
  await chooseReservation();
  const storage = Object.getPrototypeOf(sessionStorage) as Storage;
  const write = vi.spyOn(storage, "setItem").mockImplementation(() => { throw new Error("unavailable"); });
  try {
    fireEvent.click(screen.getByText("Подтвердить резерв"));
    await screen.findByText(/Резерв не отправлен/);
  } finally { write.mockRestore(); }
  const command = { organization_id: 7, expected_document_version: 1, expected_content_sha256: "a".repeat(64),
    request_key: "123e4567-e89b-42d3-a456-426614174001", allocations: [{ line_no: 1, warehouse: "W", qty: "1.00" }],
    evidence: "Другая операция", journal_complete: true as const };
  const other = { dealId: "1", documentId: 3, command, body: JSON.stringify(command) };
  try {
    fireEvent.click(screen.getByText("Проверить и отправить резерв"));
    await waitFor(() => expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation-preview"))).toHaveLength(4));
    if (scenario === "foreign") saveReservation(other); else owner = false;
    await act(async () => deliver(Response.json(legacyOriginPreview())));
    if (scenario === "foreign") await screen.findByText(/другой запрос резерва/);
    await waitFor(() => scenario === "owner"
      ? expect(screen.getByText("Проверить и отправить резерв")).toBeDisabled()
      : expect(screen.getByText("Проверить и отправить резерв")).toBeEnabled());
    expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation"))).toHaveLength(0);
    expect(loadReservation("1", 3)).toEqual(scenario === "foreign" ? other : null);
  } finally { await act(async () => { deliver(Response.json(legacyOriginPreview())); await delayed; }); }
});

it.each(["same", "foreign", "storage", "owner"])("returns to editing after changed stock only when safe (%s)", async scenario => {
  const control = readyReservation(), changed = legacyOriginPreview();
  let currentOwner = true; control.gate.ownerCurrent = () => currentOwner;
  changed.availability.rows[0].physical = "3.00"; changed.availability.rows[0].free = "3.00";
  const fetcher = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(originalPreview()))
    .mockResolvedValueOnce(Response.json(legacyOriginPreview())).mockResolvedValueOnce(Response.json(legacyOriginPreview()))
    .mockResolvedValueOnce(Response.json(changed)).mockResolvedValueOnce(Response.json(changed))
    .mockResolvedValueOnce(Response.json(changed))
    .mockResolvedValueOnce(Response.json({ document: { ...doc, reserve_status: "reserved" }, reservation_digest: "b".repeat(64), replayed: false }))
    .mockResolvedValueOnce(Response.json([{ ...doc, reserve_status: "reserved" }]));
  render(<InvoiceLateReservation dealId="1" doc={doc} refresh={vi.fn(async () => {})} readiness={control.gate} />);
  await chooseReservation();
  const storage = Object.getPrototypeOf(sessionStorage) as Storage, originalRead = storage.getItem;
  let reads = 0;
  const read = vi.spyOn(storage, "getItem").mockImplementation(function (this: Storage, key: string) {
    if (key.startsWith("erp-late-reservation-v1:") && ++reads > 1) throw new Error("readback unavailable");
    return originalRead.call(this, key);
  });
  try {
    fireEvent.click(screen.getByText("Подтвердить резерв"));
    await screen.findByText(/Резерв не отправлен/);
  } finally { read.mockRestore(); }
  const original = loadReservation("1", 3)!;
  fireEvent.click(screen.getByText("Проверить и отправить резерв"));
  await screen.findByText(/Складские данные изменились/);
  const replacement = { ...original, command: { ...original.command, request_key: "123e4567-e89b-42d3-a456-426614174001" } };
  replacement.body = JSON.stringify(replacement.command);
  if (scenario === "foreign") sessionStorage.setItem("erp-late-reservation-v1:1:3", JSON.stringify(replacement));
  const failedRemove = scenario === "storage" ? vi.spyOn(storage, "removeItem").mockImplementation(() => { throw new Error("storage unavailable"); }) : null;
  if (scenario === "owner") currentOwner = false;
  try { fireEvent.click(screen.getByText("Вернуться к распределению")); } finally { failedRemove?.mockRestore(); }
  if (scenario === "foreign") {
    expect(await screen.findByText(/Сохранён другой запрос резерва/)).toBeInTheDocument();
    expect(loadReservation("1", 3)).toEqual(replacement);
    expect(screen.queryByLabelText("Склад распределения 1")).not.toBeInTheDocument();
  } else if (scenario === "storage" || scenario === "owner") {
    expect(loadReservation("1", 3)).toEqual(original);
    expect(screen.getByText("Вернуться к распределению")).toBeInTheDocument();
    expect(screen.queryByLabelText("Склад распределения 1")).not.toBeInTheDocument();
  } else {
    expect(loadReservation("1", 3)).toBeNull();
    expect(screen.getByLabelText("Склад распределения 1")).toHaveValue("W");
    expect(screen.getByLabelText("Количество распределения 1")).toHaveValue("2.00");
    expect(screen.getByLabelText("Основание проверки склада")).toHaveValue("retained evidence");
    expect(screen.getByLabelText("Подтверждаю полноту журнала склада")).not.toBeChecked();
    fireEvent.click(screen.getByText("Проверить партии"));
    await waitFor(() => expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation-preview"))).toHaveLength(5));
    expect(screen.getByText("Подтвердить резерв")).toBeDisabled();
    await waitFor(() => expect(screen.getByLabelText("Подтвердить распределение строки 1")).toBeEnabled());
    fireEvent.click(screen.getByLabelText("Подтвердить распределение строки 1"));
    fireEvent.click(screen.getByLabelText("Подтверждаю полноту журнала склада"));
    fireEvent.click(screen.getByText("Подтвердить резерв"));
    await screen.findByText("Резерв подтверждён. Оригинал счёта сохранён.");
    const post = fetcher.mock.calls.find(([url]) => String(url).endsWith("/reservation"));
    expect(JSON.parse(String(post?.[1]?.body)).request_key).not.toBe(original.command.request_key);
  }
  expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation"))).toHaveLength(scenario === "same" ? 1 : 0);
});

it("shows refresh failure without withdrawing a confirmed reservation", async () => {
  const reserved = { ...doc, reserve_status: "reserved" };
  vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(originalPreview()))
    .mockResolvedValueOnce(Response.json(legacyOriginPreview())).mockResolvedValueOnce(Response.json(legacyOriginPreview()))
    .mockResolvedValueOnce(Response.json({ document: reserved, reservation_digest: "b".repeat(64), replayed: false }))
    .mockResolvedValueOnce(Response.json([reserved]));
  render(<InvoiceLateReservation dealId="1" doc={doc} refresh={vi.fn(async () => { throw new InvoiceError("offline"); })} />);
  await chooseReservation();
  fireEvent.click(screen.getByText("Подтвердить резерв"));
  await screen.findByText("Резерв подтверждён. Оригинал счёта сохранён.");
  expect(await screen.findByRole("alert")).toHaveTextContent("Резерв подтверждён; обновление списка не завершено.");
  expect(screen.queryByText("Проверить и отправить резерв")).not.toBeInTheDocument();
});

function uncertainReservation(requestKey = "123e4567-e89b-42d3-a456-426614174012") {
  const command = { organization_id: 7, expected_document_version: 1, expected_content_sha256: doc.content_sha256,
    request_key: requestKey, allocations: [{ line_no: 1, warehouse: "W", qty: "2.00" }],
    evidence: "Проверен журнал", journal_complete: true as const };
  return { dealId: "1", documentId: 3, command, body: JSON.stringify(command) };
}

function lateReconcileResponse(request: ReturnType<typeof uncertainReservation>, state: "found" | "not_observed") {
  return { version: 1, state, request_key: request.command.request_key, request_hash: "b".repeat(64), retry_allowed: false,
    reservation: state === "found" ? { document_id: 3, document_version: 1, content_sha256: doc.content_sha256,
      status_at_reservation: "issued", reservation_digest: "c".repeat(64), created_at: "2026-11-17T10:15:00Z" } : null,
    current_document: state === "found" ? { ...doc, status: "cancelled", reserve_status: "released" } : null };
}

it("keeps not_observed unknown, preserves the journal, and offers only read-only reconciliation", async () => {
  const request = uncertainReservation(); saveReservation(request);
  const control = readyReservation(), fetcher = vi.spyOn(globalThis, "fetch")
    .mockResolvedValueOnce(Response.json(lateReconcileResponse(request, "not_observed")));
  try {
    render(<InvoiceLateReservation dealId="1" doc={{ ...doc, status: "cancelled", reserve_status: "released" }}
      refresh={vi.fn(async () => {})} readiness={control.gate} />);
    await waitForCompany();
    const button = await screen.findByText("Сверить документы");
    await waitFor(() => expect(button).toBeEnabled()); fireEvent.click(button);
    await screen.findByText(/Это не доказывает, что запись не произошла/);
    expect(loadReservation("1", 3)).toEqual(request);
    expect(screen.getByText("Сверить документы")).toBeEnabled();
    expect(fetcher).toHaveBeenCalledWith("/api/sales/deals/1/documents/3/reservation/reconcile", expect.objectContaining({
      method: "POST", cache: "no-store", body: request.body,
    }));
    expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation"))).toHaveLength(0);
  } finally { fetcher.mockRestore(); }
});

it.each(["before admission", "during deferred reconciliation"] as const)(
  "rejects a server-side organization/revision change %s without an installation event", async phase => {
    const request = uncertainReservation(); saveReservation(request);
    serverInstallation.current = { id: 7, name: "Юрлицо установки 7", unp: "987654321", revision: 1 };
    const control = readyReservation();
    let finish: ((response: Response) => void) | undefined, settled = false;
    const fetcher = vi.spyOn(globalThis, "fetch");
    if (phase === "during deferred reconciliation") {
      fetcher.mockReturnValueOnce(new Promise<Response>(resolve => { finish = resolve; }));
    }
    let view: ReturnType<typeof render> | undefined;
    try {
      view = render(<InvoiceLateReservation dealId="1" doc={doc} refresh={vi.fn(async () => {})} readiness={control.gate} />);
      await waitForCompany();
      const reconcile = await screen.findByText("Сверить документы");
      await waitFor(() => expect(reconcile).toBeEnabled());

      if (phase === "before admission") {
        serverInstallation.current = { id: 8, name: "Юрлицо установки 8", unp: "987654322", revision: 2 };
        fireEvent.click(reconcile);
        await screen.findByText("Юрлицо или его настройки изменились. Обновите страницу перед сверкой.");
        expect(fetcher).not.toHaveBeenCalled();
      } else {
        fireEvent.click(reconcile);
        await waitFor(() => expect(fetcher).toHaveBeenCalledOnce());
        expect(String(fetcher.mock.calls[0][0])).toBe("/api/sales/deals/1/documents/3/reservation/reconcile");
        serverInstallation.current = { id: 8, name: "Юрлицо установки 8", unp: "987654322", revision: 2 };
        if (!finish) throw new Error("Reconcile response gate was not installed.");
        await act(async () => {
          finish!(Response.json(lateReconcileResponse(request, "found")));
          await new Promise(resolve => setTimeout(resolve, 0));
        });
        settled = true;
        await screen.findByText("Юрлицо или его настройки изменились. Результат сверки не применён; обновите страницу.");
        expect(screen.queryByText(/Исторический результат: резерв найден/)).toBeNull();
        expect(fetcher).toHaveBeenCalledOnce();
      }

      expect(loadReservation("1", 3)).toEqual(request);
      expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation"))).toHaveLength(0);
    } finally {
      if (!settled && finish) await act(async () => {
        finish!(Response.json(lateReconcileResponse(request, "not_observed")));
        await new Promise(resolve => setTimeout(resolve, 0));
      });
      view?.unmount();
      fetcher.mockRestore();
    }
  },
);

it("reconciles a mounted pending request after its same-version invoice becomes reserved", async () => {
  const request = uncertainReservation(); saveReservation(request);
  const control = basisAwareReservation(doc), reserved = { ...doc, reserve_status: "reserved" };
  serverInstallation.current = { id: 7, name: "Юрлицо установки 7", unp: "987654321", revision: 1 };
  const fetcher = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(lateReconcileResponse(request, "found")));
  const refresh = vi.fn(async () => {});
  const view = render(<InvoiceLateReservation dealId="1" doc={doc} refresh={refresh} readiness={control.gate} />);
  try {
    await waitForCompany();
    const reconcile = await screen.findByText("Сверить документы");
    await waitFor(() => expect(reconcile).toBeEnabled());
    expect(control.gate.capture(doc)).not.toBeNull();

    control.update(reserved);
    expect(reserved.id).toBe(doc.id);
    expect(reserved.version).toBe(doc.version);
    expect(reserved.content_sha256).toBe(doc.content_sha256);
    expect(control.gate.capture(doc)).toBeNull();
    expect(control.gate.capture()).not.toBeNull();
    view.rerender(<InvoiceLateReservation dealId="1" doc={reserved} refresh={refresh} readiness={control.gate} />);
    fireEvent.click(screen.getByText("Сверить документы"));

    await screen.findByText(/Исторический результат: резерв найден/);
    expect(screen.getByText(/Текущее состояние при сверке: счёт отменён, товар освобождён/)).toBeInTheDocument();
    expect(loadReservation("1", 3)).toEqual(request);
    expect(fetcher).toHaveBeenCalledOnce();
    expect(String(fetcher.mock.calls[0][0])).toBe("/api/sales/deals/1/documents/3/reservation/reconcile");
    expect(fetcher.mock.calls[0][1]).toMatchObject({ method: "POST", cache: "no-store", body: request.body });
    expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation"))).toHaveLength(0);
    expect(refresh).not.toHaveBeenCalled();
  } finally { view.unmount(); fetcher.mockRestore(); }
});

it.each(["auth", "owner", "installation", "storage", "unmount"] as const)("suppresses a late found result after %s changes", async change => {
  const request = uncertainReservation(); saveReservation(request);
  const control = readyReservation(); let owner = true;
  control.gate.ownerCurrent = () => owner;
  let finish: ((response: Response) => void) | undefined, settled = false;
  const fetcher = vi.spyOn(globalThis, "fetch").mockReturnValueOnce(new Promise<Response>(resolve => { finish = resolve; }));
  let view: ReturnType<typeof render> | undefined;
  try {
    view = render(<InvoiceLateReservation dealId="1" doc={doc} refresh={vi.fn(async () => {})} readiness={control.gate} />);
    await waitForCompany();
    const button = await screen.findByText("Сверить документы");
    fireEvent.click(button);
    await waitFor(() => expect(fetcher).toHaveBeenCalledOnce());
    if (change === "auth") auth.generation = "223e4567-e89b-42d3-a456-426614174001";
    if (change === "owner") owner = false;
    if (change === "installation") window.dispatchEvent(new Event(INSTALLATION_CHANGED));
    let replacement: typeof request | null = null;
    if (change === "storage") {
      replacement = uncertainReservation("323e4567-e89b-42d3-a456-426614174002");
      sessionStorage.setItem("erp-late-reservation-v1:1:3", JSON.stringify(replacement));
    }
    if (change === "unmount") view.unmount();
    if (!finish) throw new Error("Reconcile fetch did not expose its response gate.");
    await act(async () => {
      finish!(Response.json(lateReconcileResponse(request, "found")));
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    settled = true;
    expect(screen.queryByText(/Исторический результат: резерв найден/)).toBeNull();
    if (replacement) {
      expect(screen.getByRole("alert")).toHaveTextContent("Результат сверки не применён; журнал не изменён.");
      expect(sessionStorage.getItem("erp-late-reservation-v1:1:3")).toBe(JSON.stringify(replacement));
    }
    expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/reservation"))).toHaveLength(0);
    expect(fetcher).toHaveBeenCalledOnce();
  } finally {
    if (!settled && finish) await act(async () => {
      finish!(Response.json(lateReconcileResponse(request, "not_observed")));
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    view?.unmount();
    fetcher.mockRestore();
  }
});
