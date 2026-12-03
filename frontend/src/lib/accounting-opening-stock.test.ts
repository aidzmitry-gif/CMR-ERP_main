import { afterEach, describe, expect, it, vi } from "vitest";
import { openingColumns, openingRequest, openingRowLimit, pasteOpeningRows, readOpeningCsv, readOpeningDraft } from "./accounting-opening-stock";

afterEach(() => vi.unstubAllGlobals());
describe("opening stock input", () => {
  it("preserves Excel decimal precision and separate stock layers", () => {
    expect(pasteOpeningRows("SKU\twarehouse\topening\t1 234,123456\t9 876,54"))
      .toEqual([{ sku: "SKU", warehouse: "warehouse", lot: "opening", quantity: "1234.123456", amount_byn: "9876.54" }]);
  });
  it("rejects missing columns and unknown or zero cost", () => {
    for (const text of ["SKU\tw\tl\t1", "SKU\tw\tl\t1\t0", "SKU\tw\tl\t1\tunknown", "SKU\tw\tl\t1\t1.001", "SKU\tw\tl\t1 2\t10.00"])
      expect(() => pasteOpeningRows(text)).toThrow();
  });
  it("accepts the exact header when pasting from Excel and skips blank boundary rows", () => {
    expect(pasteOpeningRows("\r\n\t\r\n" + openingColumns.join("\t") + "\r\n0012\twarehouse\tLOT\t1,123456\t2,30\r\n"))
      .toEqual([{ sku: "0012", warehouse: "warehouse", lot: "LOT", quantity: "1.123456", amount_byn: "2.30" }]);
    expect(() => pasteOpeningRows("0012\twarehouse\tlot\t1\t2,30\t")).toThrow(/пять/);
  });
  it.each([
    ["semicolon", "\ufeff" + openingColumns.join(";") + '\r\n0012;"Склад; секция";"лот ""Б""";1,123456;2,30'],
    ["comma", '\ufeffsku,warehouse,lot,quantity,amount_byn\r\n0012,"Склад; секция","лот ""Б""","1,123456","2,30"'],
  ])("parses %s CSV without reinterpreting identifiers or decimal precision", (_, text) => {
    expect(readOpeningCsv(new TextEncoder().encode(text).buffer))
      .toEqual([{ sku: "0012", warehouse: "Склад; секция", lot: 'лот "Б"', quantity: "1.123456", amount_byn: "2.30" }]);
  });
  it("decodes a Windows-1251 export", () => {
    const ascii = (text: string) => [...text].map(char => char.charCodeAt(0));
    const bytes = Uint8Array.from([
      ...ascii("sku;warehouse;lot;quantity;amount_byn\r\n0012;"),
      0xd1, 0xea, 0xeb, 0xe0, 0xe4,
      ...ascii(";lot;1;2,30"),
    ]);
    expect(readOpeningCsv(bytes.buffer)[0]).toMatchObject({ warehouse: "Склад", amount_byn: "2.30" });
  });
  it("rejects ambiguous CSV decoding and raw OSV instead of importing its totals", () => {
    const prefix = new TextEncoder().encode("sku;warehouse;lot;quantity;amount_byn\r\n0012;wh;");
    const tail = new TextEncoder().encode("1;1;2,30");
    const ambiguous = Uint8Array.from([...prefix, 0xd0, 0xb9, ...tail]);
    expect(() => readOpeningCsv(ambiguous.buffer)).toThrow(/Кодировка CSV неоднозначна/);
    const rawOsv = new TextEncoder().encode("Оборотно-сальдовая ведомость\r\n" + openingColumns.join(";") + "\r\nSKU;w;lot;1;2,00");
    expect(() => readOpeningCsv(rawOsv.buffer)).toThrow(/Для ОСВ/);
  });
  it("rejects empty CSV, malformed rows, zero cost and imports over the shared row limit", () => {
    const bytes = (text: string) => new TextEncoder().encode(text).buffer;
    const header = openingColumns.join(";");
    expect(() => readOpeningCsv(bytes(""))).toThrow();
    expect(() => readOpeningCsv(bytes(header))).toThrow(/хотя бы одну строку/);
    expect(() => readOpeningCsv(bytes(header + "\r\nSKU;w;lot;1;0"))).toThrow(/Строка 2/);
    expect(() => readOpeningCsv(bytes(header + '\r\nSKU;w;"lot;1;2,00'))).toThrow(/Строка 2/);
    const tooManyRows = Array.from({ length: openingRowLimit + 1 }, () => "SKU\tw\tl\t1\t2").join("\n");
    expect(() => pasteOpeningRows(tooManyRows)).toThrow(/до 5000/);
  });
  it("loads only a matching organization draft", () => {
    const document = { request_key: "00000000-0000-4000-8000-000000000001", opening_date: "2026-07-01", policy_id: 1,
      inventory_account: "41", counter_account: "80", evidence: "Synthetic report", rows: pasteOpeningRows("SKU\tw\tl\t1\t2") };
    const text = JSON.stringify({ format: "opening-stock-draft-v1", organization_id: 1, document });
    expect(readOpeningDraft(text, 1)).toEqual(document);
    expect(() => readOpeningDraft(text, 2)).toThrow();
  });
  it("restores an unfinished draft without inventing accounts or costs", () => {
    const document = { request_key: "00000000-0000-4000-8000-000000000001", opening_date: "2026-07-01", policy_id: 0,
      inventory_account: "", counter_account: "", evidence: "", rows: [{ sku: "", warehouse: "", lot: "", quantity: "", amount_byn: "" }] };
    expect(readOpeningDraft(JSON.stringify({ format: "opening-stock-draft-v1", organization_id: 1, document }), 1)).toEqual(document);
  });
  it("rejects foreign organization or malformed result", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: true, json: async () => ({ organization_id: 2, physical_stock_updated: false }) }));
    await expect(openingRequest(1, "preview", {})).rejects.toThrow("организации");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: true, json: async () => ({ organization_id: 1, physical_stock_updated: false, rows: [] }) }));
    await expect(openingRequest(1, "preview", {})).rejects.toThrow("повреждён");
  });
  it("distinguishes a rolled-back rejection from uncertain network failure", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: false, status: 422, json: async () => ({ detail: "stale" }) }));
    await expect(openingRequest(1, "confirm", {})).rejects.toMatchObject({ rejected: true });
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("network")));
    await expect(openingRequest(1, "confirm", {})).rejects.toThrow("network");
  });
});
