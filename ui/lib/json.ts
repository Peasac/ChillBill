/** JSON parsing that keeps numbers as they were written: `1.0` and 20-digit values survive. */

/** A number whose text differs from what JavaScript would print for it. */
class ExactNumber {
  readonly text: string;
  constructor(text: string) {
    this.text = text;
  }
}

/**
 * Browsers without `context.source` get plain numbers. That only affects the moment after a
 * decision, until the page is rendered again on the server.
 */
function revive(_key: string, value: unknown, context?: { source?: string }): unknown {
  const text = context?.source;
  return typeof value === "number" && text !== undefined && String(value) !== text
    ? new ExactNumber(text)
    : value;
}

/** Parsed values can hold `ExactNumber`. Pass them through `exactText` or `toNumbers`. */
export function parseJson(text: string): unknown {
  return JSON.parse(text, revive);
}

function replaceExact(value: unknown, convert: (text: string) => unknown): unknown {
  if (value instanceof ExactNumber) return convert(value.text);
  if (Array.isArray(value)) return value.map((item) => replaceExact(item, convert));
  if (typeof value !== "object" || value === null) return value;
  return Object.fromEntries(
    Object.entries(value).map(([key, item]) => [key, replaceExact(item, convert)]),
  );
}

/** For display: numbers JavaScript would change become their original text. */
export const exactText = (value: unknown): unknown => replaceExact(value, (text) => text);

/** For arithmetic. */
export const toNumbers = (value: unknown): unknown => replaceExact(value, Number);
