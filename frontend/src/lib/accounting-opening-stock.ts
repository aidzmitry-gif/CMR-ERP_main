export type OpeningRow = { sku: string; warehouse: string; lot: string; quantity: string; amount_byn: string };
export type OpeningDocument = { request_key: string; opening_date: string; policy_id: number;
  inventory_account: string; counter_account: string; evidence: string; rows: OpeningRow[] };
export type OpeningContext = { organization_id: number; opening_date: string; policy_id: number | null;
  inventory_accounts: { code: string; title: string }[]; counter_accounts: { code: string; title: string }[];
  warehouses: { name: string; title: string }[]; existing_opening_entries: number; physical_stock_updated: false };
export type OpeningResult = { organization_id: number; request_key: string; opening_date: string;
  preview_digest: string; rows: (OpeningRow & { unit: string; sku_title?: string; warehouse_title?: string })[];
  row_count: number; total_byn: string; confirmed: boolean; entry_ids: number[];
  physical_stock_updated: false; cutover_finalized: false };

export class OpeningRequestError extends Error {
  constructor(message: string, public readonly rejected: boolean) { super(message); }
}

export const openingColumns = ["Код товара", "Склад", "Партия / слой", "Количество", "Себестоимость BYN"];
const openingKeys = ["sku", "warehouse", "lot", "quantity", "amount_byn"];
export const openingRowLimit = 5000;

function hasOpeningHeader(cells: string[]) {
  const normalized = cells.map(cell => cell.trim().toLowerCase());
  return normalized.length === openingColumns.length && (
    openingColumns.every((column, index) => column.toLowerCase() === normalized[index])
    || openingKeys.every((key, index) => key === normalized[index])
  );
}

function openingLines(text: string) {
  const lines = text.replace(/^\uFEFF/, "").split(/\r\n|\n|\r/);
  while (lines.length && !lines[lines.length - 1].trim()) lines.pop();
  const first = lines.findIndex(line => Boolean(line.trim()));
  return first < 0 ? [""] : lines.slice(first);
}

function openingRow(cells: string[], row: number): OpeningRow {
  const values = cells.map(value => value.trim());
  if (values.length !== openingColumns.length || values.some(value => !value))
    throw new Error(`Строка ${row}: нужны пять заполненных столбцов.`);
  const [sku, warehouse, lot, quantity, amount] = values;
  function decimal(value: string, scale: number) {
    const spaced = value.replace(/[\u00a0\u202f]/g, " ").replace(",", ".");
    const normalized = spaced.replace(/ /g, "");
    const format = scale === 6 ? /^\d+(?:\.\d{1,6})?$/ : /^\d+(?:\.\d{1,2})?$/;
    const grouped = !spaced.includes(" ") || /^\d{1,3}(?: \d{3})+(?:\.\d+)?$/.test(spaced);
    if (!grouped || !format.test(normalized) || !/[1-9]/.test(normalized))
      throw new Error(`Строка ${row}: неверное положительное число.`);
    return normalized;
  }
  return { sku, warehouse, lot, quantity: decimal(quantity, 6), amount_byn: decimal(amount, 2) };
}

function openingRows(lines: string[], start: number, split: (line: string, row: number) => string[]) {
  const count = lines.length - start;
  if (count < 1) throw new Error("Добавьте хотя бы одну строку товара.");
  if (count > openingRowLimit) throw new Error("В одном документе допускается до 5000 строк.");
  return lines.slice(start).map((line, index) => {
    const row = start + index + 1;
    return openingRow(split(line, row), row);
  });
}

/** Five tab-separated columns, exactly as copied from Excel. Never parse money as float. */
export function pasteOpeningRows(text: string): OpeningRow[] {
  const lines = openingLines(text);
  return openingRows(lines, hasOpeningHeader(lines[0].split("\t")) ? 1 : 0,
    line => line.split("\t"));
}

function splitOpeningCsv(line: string, separator: ";" | ",", row: number): string[] {
  const field = separator === ";" ? /(?:"((?:[^"]|"")*)"|([^";]*))(;|$)/gy
    : /(?:"((?:[^"]|"")*)"|([^",]*))(,|$)/gy;
  const cells: string[] = [];
  while (true) {
    const match = field.exec(line);
    if (!match) throw new Error(`Строка ${row}: проверьте кавычки и разделитель CSV. В поле не должно быть переноса строки.`);
    cells.push(match[1] === undefined ? match[2] : match[1].replace(/""/g, '"'));
    if (!match[3]) return cells;
  }
}

function openingCsvLayout(text: string) {
  if (text.includes("\0")) throw new Error("Сохраните CSV в кодировке UTF-8 или Windows-1251.");
  const lines = openingLines(text);
  for (const separator of [";", ","] as const) {
    let header: string[];
    try {
      header = splitOpeningCsv(lines[0], separator, 1);
    } catch {
      continue;
    }
    if (hasOpeningHeader(header)) return { lines, separator };
  }
  return undefined;
}

export function readOpeningCsv(bytes: ArrayBuffer): OpeningRow[] {
  const octets = new Uint8Array(bytes);
  const hasUtf8Bom = octets[0] === 0xef && octets[1] === 0xbb && octets[2] === 0xbf;
  const candidates = new Set<string>();
  try {
    candidates.add(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
  } catch {
    if (hasUtf8Bom) throw new Error("Файл повреждён. Сохраните его заново как CSV UTF-8.");
  }
  if (!hasUtf8Bom) candidates.add(new TextDecoder("windows-1251").decode(bytes));

  const layouts = [...candidates].map(openingCsvLayout).filter(layout => layout !== undefined);
  if (layouts.length > 1)
    throw new Error("Кодировка CSV неоднозначна. Сохраните файл как CSV UTF-8 с отметкой BOM или вставьте строки из Excel.");
  const layout = layouts[0];
  if (layout) return openingRows(layout.lines, 1,
    (line, row) => splitOpeningCsv(line, layout.separator, row));
  throw new Error("Для CSV нужны колонки в таком порядке: " + openingColumns.join(", ")
    + ". Для ОСВ сначала подготовьте таблицу по товарам, складам и партиям без итогов.");
}

export function readOpeningDraft(text: string, org: number): OpeningDocument {
  const data = JSON.parse(text);
  const doc = data?.document;
  if (data?.format !== "opening-stock-draft-v1" || data.organization_id !== org || !doc
    || typeof doc.request_key !== "string" || !/^[0-9a-f-]{36}$/i.test(doc.request_key)
    || typeof doc.opening_date !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(doc.opening_date)
    || !Number.isSafeInteger(doc.policy_id) || doc.policy_id < 0
    || [doc.inventory_account, doc.counter_account, doc.evidence].some(v => typeof v !== "string")
    || !Array.isArray(doc.rows) || doc.rows.length < 1 || doc.rows.length > 5000
    || doc.rows.some((r: OpeningRow) => !r || [r.sku, r.warehouse, r.lot, r.quantity, r.amount_byn]
      .some(v => typeof v !== "string"))) throw new Error("Файл черновика повреждён или относится к другой организации");
  return doc;
}

export async function openingRequest<T>(org: number, path: string, body?: unknown): Promise<T> {
  const response = await fetch(`/api/accounting/organizations/${org}/opening-stock/${path}`, {
    method: body === undefined ? "GET" : "POST", cache: "no-store",
    ...(body === undefined ? {} : { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
  });
  const data = await response.json().catch(() => null);
  if (!response.ok) throw new OpeningRequestError(typeof data?.detail === "string" ? data.detail : `Не удалось выполнить запрос (${response.status})`, [400, 401, 403, 404, 409, 422].includes(response.status));
  if (data?.organization_id !== org || data.physical_stock_updated !== false)
    throw new Error("Ответ не соответствует организации или режиму ввода остатков");
  if (path.startsWith("context")) {
    if (!(data.policy_id === null || Number.isSafeInteger(data.policy_id) && data.policy_id > 0)
      || !Number.isSafeInteger(data.existing_opening_entries) || data.existing_opening_entries < 0
      || ![data.inventory_accounts, data.counter_accounts].every(items => Array.isArray(items)
        && items.every(a => a && typeof a.code === "string" && typeof a.title === "string"))
      || !Array.isArray(data.warehouses) || data.warehouses.some((w: { name?: unknown; title?: unknown }) => !w || typeof w.name !== "string" || typeof w.title !== "string"))
      throw new Error("Ответ настройки начальных остатков повреждён");
  } else if (!Number.isSafeInteger(data.row_count) || data.row_count < 1 || data.row_count > 5000
    || !Array.isArray(data.rows) || data.rows.length !== data.row_count || data.cutover_finalized !== false
    || typeof data.confirmed !== "boolean" || typeof data.total_byn !== "string" || !/^\d+\.\d{2}$/.test(data.total_byn)
    || !Array.isArray(data.entry_ids) || data.entry_ids.some((id: unknown) => !Number.isSafeInteger(id) || Number(id) <= 0)
    || data.rows.some((r: OpeningRow & { unit?: unknown }) => !r || [r.sku, r.warehouse, r.lot, r.quantity, r.amount_byn, r.unit].some(v => typeof v !== "string" || !v)))
    throw new Error("Ответ проверки начальных остатков повреждён");
  return data as T;
}
