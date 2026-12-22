export const PAGE_SIZE = 50;

/** `after_seq` of the last page. Pages start at multiples of the page size. */
export function lastPageStart(records: number): number {
  return Math.max(0, Math.floor((records - 1) / PAGE_SIZE) * PAGE_SIZE);
}

export function parseAfterSeq(value: string | undefined): number | null {
  return value !== undefined && /^\d{1,15}$/.test(value) ? Number(value) : null;
}
