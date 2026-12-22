import type { AuditRecord } from "./contracts";

/** One page of the audit log. */
export interface AuditPart {
  records: AuditRecord[];
  /** Where the gate says the chain breaks. */
  badSeq: number | null;
  /** The page starts after this position. */
  after?: number;
  /** Whether records follow this page. */
  more?: boolean;
}

export interface Gap {
  from: number;
  /** Null when the log is cut off, because then the number of lost records is unknown. */
  to: number | null;
  /** The record that follows the gap, or null at the end of the log. */
  before: number | null;
}

/** Positions without a record. The gate numbers records from 1 without gaps. */
export function findGaps({ records, badSeq, after = 0, more = false }: AuditPart): Gap[] {
  const gaps: Gap[] = [];
  let next = after + 1;
  for (const { seq } of records) {
    if (seq > next) gaps.push({ from: next, to: seq - 1, before: seq });
    next = seq + 1;
  }
  // For a log that was cut off, the gate names the position after the last record.
  if (!more && badSeq === next) gaps.push({ from: next, to: null, before: null });
  return gaps;
}
