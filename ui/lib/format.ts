import { isDict, type ApprovalRequest, type ToolCall } from "./contracts";

const MONEY_KEYS = new Set([
  "amount",
  "unit_price",
  "net_amount",
  "tax_amount",
  "gross_amount",
  "debit",
  "credit",
]);
const ACRONYMS = new Set(["id", "ids", "iban", "po", "gl", "gr", "je", "erp", "llm", "usd"]);

/** Groups thousands in a decimal string. Works on the text, so no digit is ever rounded. */
export function formatMoney(value: string): string {
  const match = /^(-?)(\d+)(\.\d+)?$/.exec(value);
  if (!match) return value;
  const [, sign = "", whole = "", fraction = ""] = match;
  return sign + whole.replace(/\B(?=(\d{3})+$)/g, ",") + fraction;
}

export function isMoneyKey(key: string): boolean {
  return MONEY_KEYS.has(key);
}

/** `gross_amount` becomes "Gross amount", `po_id` becomes "PO ID". */
export function humanize(key: string): string {
  const words = key
    .split("_")
    .filter(Boolean)
    .map((word) => (ACRONYMS.has(word) ? word.toUpperCase().replace(/S$/, "s") : word))
    .join(" ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** Always UTC, so server and browser render the same text. */
export function formatTime(iso: string): string {
  const time = new Date(iso);
  if (Number.isNaN(time.getTime())) return iso;
  return `${time.toISOString().slice(0, 19).replace("T", " ")} UTC`;
}

/**
 * Makes invisible and direction-changing characters visible, so untrusted text cannot hide
 * or reorder what a reviewer reads.
 */
export function visibleText(text: string): string {
  return text.replaceAll("\r\n", "\n").replace(
    /[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/gu,
    (char) =>
      char === "\n" || char === "\t"
        ? char
        : `[U+${char.codePointAt(0)!.toString(16).toUpperCase().padStart(4, "0")}]`,
  );
}

/** False for text a reader would see as blank, such as zero-width spaces or Hangul fillers. */
export function hasVisibleText(text: string): boolean {
  // U+2800 is the empty Braille pattern, which Unicode counts as a symbol.
  return /[^\p{C}\p{Z}\p{Default_Ignorable_Code_Point}\u2800]/u.test(text);
}

const TARGET_KEYS = ["invoice_id", "vendor_id", "entry_id", "reference"];

/** The record a call acts on, e.g. `INV-00001`. */
export function callTarget(call: ToolCall): string | null {
  for (const key of TARGET_KEYS) {
    const value = call.args[key];
    if (typeof value === "string" && value) return value;
  }
  return null;
}

export function callTitle(call: ToolCall): string {
  const target = callTarget(call);
  return humanize(call.tool) + (target ? `: ${visibleText(target)}` : "");
}

/** The amount in the call, or the gross amount of the invoice it acts on. */
export function callAmount({ call, evidence }: ApprovalRequest): string | null {
  const invoice = evidence.items
    .map((item) => item.data)
    .find((data) => data.invoice_id === call.args.invoice_id && "gross_amount" in data);
  const amount = call.args.amount ?? invoice?.gross_amount;
  if (typeof amount !== "string" && typeof amount !== "number") return null;
  const currency = isDict(invoice) && typeof invoice.currency === "string" ? invoice.currency : "";
  return visibleText(`${formatMoney(String(amount))} ${currency}`.trim());
}
