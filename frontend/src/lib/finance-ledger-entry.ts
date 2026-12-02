type NativeStorno = { side: "debit" | "credit"; amount: string; native_line: number };

export type ReportMovement = {
  entry_id: number;
  line_id: number;
  source: string;
  date: string;
  account: string;
  side: string;
  amount: string;
  currency: string;
  ledger_currency?: string;
  storno?: NativeStorno;
};

type LedgerLine = {
  id: number;
  account_code: string;
  account_title: string;
  side: "debit" | "credit";
  amount: string;
  currency: string;
};

type LedgerEntry = {
  id: number;
  organization_id: number;
  source: string;
  operation: string;
  posting_date: string;
  explanation: string;
  lines: LedgerLine[];
};

export type ReportEntryDetail = LedgerEntry & { reportLineId: number };

export function focusReportLine(node: HTMLLIElement | null) {
  node?.focus();
}

export function checkedReportEntry(value: unknown, org: string, movement: ReportMovement): ReportEntryDetail {
  const entry = value as LedgerEntry | null;
  if (!entry || typeof entry.operation !== "string" || typeof entry.explanation !== "string"
    || !Array.isArray(entry.lines) || !entry.lines.every(line => line && Number.isSafeInteger(line.id)
      && typeof line.account_code === "string" && typeof line.account_title === "string"
      && typeof line.amount === "string" && typeof line.currency === "string"
      && (line.side === "debit" || line.side === "credit"))) {
    throw new Error("Неверный формат операции.");
  }
  const selected = entry.lines.find(line => line.id === movement.line_id);
  if (entry.organization_id !== Number(org) || entry.id !== movement.entry_id || entry.source !== movement.source
    || entry.posting_date !== movement.date || !selected || selected.account_code !== movement.account
    || selected.side !== movement.side || selected.amount !== movement.amount
    || selected.currency !== (movement.ledger_currency ?? movement.currency)) {
    throw new Error("Операция не подтверждает выбранную строку отчёта.");
  }
  return { ...entry, reportLineId: selected.id };
}
