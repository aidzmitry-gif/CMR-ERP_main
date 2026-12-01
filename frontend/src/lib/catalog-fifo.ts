import { quantityCents, quantityText } from "./catalog-origin-api";

export interface FifoOrigin {
  source_movement_id: number;
  receipt_line_id: number;
  free: string;
  arrival_date: string | null;
}

function validCalendarDate(value: string | null): value is string {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(value) || value.startsWith("0000-")) return false;
  const parsed = new Date(`${value}T00:00:00Z`);
  return Number.isFinite(parsed.getTime()) && parsed.toISOString().slice(0, 10) === value;
}

/** A proposal only. Caller must verify the current warehouse and confirm the allocation. */
export function proposeFifoOrigins(origins: readonly FifoOrigin[], requested: string): Record<string, string> | null {
  let remaining: bigint;
  try { remaining = quantityCents(requested); } catch { return null; }
  const seenMovements = new Set<number>();
  const seenLines = new Set<number>();
  const eligible: { origin: FifoOrigin; free: bigint }[] = [];
  for (const origin of origins) {
    if (!Number.isSafeInteger(origin.source_movement_id) || origin.source_movement_id < 1
        || origin.source_movement_id > 2147483647 || !Number.isSafeInteger(origin.receipt_line_id)
        || origin.receipt_line_id < 1 || origin.receipt_line_id > 2147483647
        || seenMovements.has(origin.source_movement_id) || seenLines.has(origin.receipt_line_id)
        || !/^(0|[1-9]\d{0,11})\.\d{2}$/.test(origin.free)) return null;
    seenMovements.add(origin.source_movement_id);
    seenLines.add(origin.receipt_line_id);
    const [whole, fraction] = origin.free.split(".");
    const free = BigInt(whole) * 100n + BigInt(fraction);
    if (free === 0n) continue;
    if (!validCalendarDate(origin.arrival_date)) return null;
    eligible.push({ origin, free });
  }
  eligible.sort((a, b) => a.origin.arrival_date!.localeCompare(b.origin.arrival_date!)
    || a.origin.source_movement_id - b.origin.source_movement_id);
  const result: Record<string, string> = {};
  for (const { origin, free } of eligible) {
    if (remaining === 0n) break;
    const amount = remaining < free ? remaining : free;
    result[String(origin.source_movement_id)] = quantityText(amount);
    if (Object.keys(result).length > 100) return null;
    remaining -= amount;
  }
  return remaining === 0n ? result : null;
}
