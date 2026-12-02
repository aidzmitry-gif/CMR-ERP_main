/** One exact pending command per company/principal in this browser tab. */
export type ExpenseCommand = { path: string; method: "POST" | "PUT"; body: string; principal: string };
type Store = Pick<Storage, "getItem" | "setItem" | "removeItem">;
const key = (org: string, principal: string) => `additional-expense-command:${JSON.stringify([org, principal])}`;
const record = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === "object" && !Array.isArray(value);
const positiveId = (value: unknown) => typeof value === "number" && Number.isSafeInteger(value) && value > 0;
const editFields = ["registration", "late_recognition", "expense_scope", "expense_lines"];
const lineFields = ["line_number", "description", "evidence", "net_amount", "input_vat", "supplier_service_id", "inventory_allocation"];

function validExpenseLines(lines: unknown) {
  return Array.isArray(lines) && lines.length > 0 && lines.length <= 100
    && lines.every((line: unknown, index) => record(line) && line.line_number === index + 1
      && Object.keys(line).every(field => lineFields.includes(field))
      && ["description", "evidence", "net_amount", "input_vat"].every(field => typeof line[field] === "string")
      && (!Object.hasOwn(line, "supplier_service_id") || positiveId(line.supplier_service_id))
      && (!Object.hasOwn(line, "inventory_allocation") || record(line.inventory_allocation)));
}

function checked(value: unknown, org: string, principal: string): ExpenseCommand {
  if (!value || typeof value !== "object") throw new Error("Повреждён сохранённый запрос расхода.");
  const item = value as ExpenseCommand;
  const base = `/organizations/${org}/additional-expenses`;
  if (item.principal !== principal || typeof item.body !== "string"
    || !((item.method === "POST" && item.path === base)
      || (item.method === "PUT" && typeof item.path === "string" && item.path.startsWith(`${base}/`) && /^[1-9][0-9]*$/.test(item.path.slice(base.length + 1))))) {
    throw new Error("Сохранённый запрос относится к другому документу или пользователю.");
  }
  const body = JSON.parse(item.body);
  if (!body || typeof body !== "object" || !body.document || typeof body.document !== "object"
    || !Array.isArray(body.document.receipt_lines) || !body.document.receipt_lines.length
    || (item.method === "POST" && (typeof body.key !== "string" || !/^[0-9a-f-]{36}$/.test(body.key)))
    || (item.method === "PUT" && (!Number.isSafeInteger(body.expected_version) || body.expected_version < 1))) {
    throw new Error("Повреждено содержимое сохранённого запроса.");
  }
  const fields = ["invoice_reference", "supplier", "contract", "document_date", "operation_date", "currency", "amount", "explanation"];
  const document = body.document;
  const registeredItemizedCreate = item.method === "POST" && document.expense_scope === "itemized_inventory";
  const allowed = [...fields, "receipt_lines", ...(item.method === "PUT" ? editFields
    : registeredItemizedCreate ? ["registration", "expense_scope", "expense_lines"] : [])];
  const registration = record(document.registration) ? document.registration : null;
  const registrationFields = ["supplier_id", "supplier_unp", "contract_id", "input_vat", "expense_article_id", "expense_articles_by_line", "period_allocations_by_line"];
  const registrationInvalid = Object.hasOwn(document, "registration") && (!registration
    || Object.keys(registration).some(field => !registrationFields.includes(field))
    || (Object.hasOwn(registration, "supplier_id") && !positiveId(registration.supplier_id))
    || (Object.hasOwn(registration, "contract_id") && !positiveId(registration.contract_id))
    || (Object.hasOwn(registration, "supplier_unp") && (typeof registration.supplier_unp !== "string" || !registration.supplier_unp))
    || (Object.hasOwn(registration, "expense_articles_by_line") && !record(registration.expense_articles_by_line))
    || (Object.hasOwn(registration, "period_allocations_by_line") && !record(registration.period_allocations_by_line)));
  if (fields.some(field => typeof document[field] !== "string")
    || Object.keys(document).some(field => !allowed.includes(field))
    || document.receipt_lines.length > 300
    || document.receipt_lines.some((line: unknown) => !record(line) || Object.keys(line).length !== 3
      || ["receipt_id", "version", "line_number"].some(field => !positiveId(line[field])))
    || (Object.hasOwn(document, "registration") && !record(document.registration))
    || registrationInvalid
    || (registeredItemizedCreate && (!registration || !positiveId(registration.supplier_id)
      || !positiveId(registration.contract_id) || typeof registration.supplier_unp !== "string" || !registration.supplier_unp))
    || (Object.hasOwn(document, "late_recognition") && !record(document.late_recognition))
    || (Object.hasOwn(document, "expense_scope") && document.expense_scope !== "itemized_inventory")
    || ((document.expense_scope === "itemized_inventory" || Object.hasOwn(document, "expense_lines"))
      && (document.expense_scope !== "itemized_inventory" || !validExpenseLines(document.expense_lines)))) {
    throw new Error("Повреждены реквизиты или строки сохранённого запроса.");
  }
  return item;
}

export function pendingExpense(store: Store, org: string, principal: string): ExpenseCommand | null {
  const raw = store.getItem(key(org, principal));
  return raw === null ? null : checked(JSON.parse(raw), org, principal);
}
export function rememberExpense(store: Store, org: string, command: ExpenseCommand) {
  checked(command, org, command.principal);
  const current = pendingExpense(store, org, command.principal);
  if (current && JSON.stringify(current) !== JSON.stringify(command)) throw new Error("Сначала завершите предыдущий запрос расхода.");
  const value = JSON.stringify(command);
  store.setItem(key(org, command.principal), value);
  if (store.getItem(key(org, command.principal)) !== value) throw new Error("Не удалось сохранить запрос для восстановления. Отправка остановлена.");
}
export function forgetExpense(store: Store, org: string, command: ExpenseCommand) {
  const current = pendingExpense(store, org, command.principal);
  if (!current || JSON.stringify(current) !== JSON.stringify(command)) throw new Error("Сохранённый запрос изменился. Проверьте документ после обновления страницы.");
  store.removeItem(key(org, command.principal));
  if (store.getItem(key(org, command.principal)) !== null) throw new Error("Не удалось завершить сохранённый запрос.");
}
