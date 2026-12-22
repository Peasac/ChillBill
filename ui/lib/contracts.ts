/**
 * TypeScript mirror of the gate-facing types in `shared/contracts.py`, which stays the source
 * of truth. `tests/contracts.test.ts` fails when field names, annotations (so also types and
 * nullability), enum values or the session constants differ. Each type is derived from a
 * runtime check, because gate responses are parsed rather than trusted.
 */
import { exactText, toNumbers } from "./json";

export interface Check<T> {
  (value: unknown, path?: string): T;
  /** The annotation this check stands for in `shared/contracts.py`. */
  python?: string;
}
export type Infer<C> = C extends Check<infer T> ? T : never;
export type Dict = Record<string, unknown>;

export class ContractError extends Error {}

function fail(path: string, expected: string): never {
  throw new ContractError(`${path || "response"}: expected ${expected}`);
}

export function isDict(value: unknown): value is Dict {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function named<T>(python: string, check: (value: unknown, path: string) => T): Check<T> {
  return Object.assign((v: unknown, p = "") => check(v, p), { python });
}

const text = (v: unknown, p: string) => (typeof v === "string" ? v : fail(p, "a string"));
export const string = named("str", text);
export const datetime = named("datetime", text);
export const float = named("float", (v, p) => {
  const value = toNumbers(v);
  return typeof value === "number" ? value : fail(p, "a number");
});
export const int = named("int", (v, p) => {
  const value = toNumbers(v);
  return Number.isInteger(value) ? (value as number) : fail(p, "a whole number");
});
export const boolean = named("bool", (v, p) => (typeof v === "boolean" ? v : fail(p, "a boolean")));
/** Free-form data, only ever displayed, so its numbers keep every digit. */
export const dict = named("dict[str, Any]", (v, p) => {
  const value = exactText(v);
  return isDict(value) ? value : fail(p, "an object");
});

export const nullable = <T>(check: Check<T>): Check<T | null> =>
  named(`${check.python} | None`, (v, p) => (v === null || v === undefined ? null : check(v, p)));

export const list = <T>(check: Check<T>): Check<T[]> =>
  named(`list[${check.python}]`, (v, p) =>
    Array.isArray(v) ? v.map((item, i) => check(item, `${p}[${i}]`)) : fail(p, "a list"),
  );

function oneOf<const T extends readonly string[]>(python: string, ...values: T) {
  const check = named<T[number]>(python, (v, p) =>
    values.includes(v as string) ? (v as T[number]) : fail(p, values.join(" | ")),
  );
  return Object.assign(check, { values });
}

export function object<S extends Record<string, Check<unknown>>>(python: string, shape: S) {
  type Out = { [K in keyof S]: Infer<S[K]> };
  const check = named(python, (v, p) => {
    const source = isDict(v) ? v : fail(p, "an object");
    return Object.fromEntries(
      Object.entries(shape).map(([key, inner]) => [key, inner(source[key], p ? `${p}.${key}` : key)]),
    ) as Out;
  });
  return Object.assign(check, { shape });
}

export const EffectClass = oneOf("EffectClass", "READ", "REVERSIBLE", "COMPENSATABLE", "IRREVERSIBLE");
export const Decision = oneOf("Decision", "ALLOW", "BLOCK", "ESCALATE");
export const GateStatus = oneOf("GateStatus", "ALLOWED", "EXECUTED", "BLOCKED", "PENDING_APPROVAL", "FAILED");
export const ApprovalStatus = oneOf("ApprovalStatus", "PENDING", "APPROVED", "REJECTED");
export const AuditEvent = oneOf("AuditEvent", "DECISION", "EXECUTION", "APPROVAL", "REJECTION");

export const ToolCall = object("ToolCall", {
  call_id: string,
  session_id: string,
  agent_id: string,
  tool: string,
  args: dict,
});

export const EvidenceItem = object("EvidenceItem", {
  evidence_id: string,
  kind: string,
  data: dict,
  summarized: boolean,
  full_refs: list(string),
});

export const EvidenceBundle = object("EvidenceBundle", { items: list(EvidenceItem), missing: list(string) });

export const Verdict = object("Verdict", {
  decision: Decision,
  reasons: list(string),
  evidence_ids: list(string),
  confidence: float,
  rule_ids: list(string),
  source: string,
});

export const GateResult = object("GateResult", {
  status: GateStatus,
  effect_class: EffectClass,
  verdict: Verdict,
  result: nullable(dict),
  error: nullable(string),
  approval_id: nullable(string),
});

export const ApprovalRequest = object("ApprovalRequest", {
  approval_id: string,
  call: ToolCall,
  effect_class: EffectClass,
  verdict: Verdict,
  evidence: EvidenceBundle,
  status: ApprovalStatus,
  created_at: datetime,
  resolved_at: nullable(datetime),
  resolved_by: nullable(string),
  comment: nullable(string),
  outcome: nullable(GateResult),
});

export const AuditRecord = object("AuditRecord", {
  seq: int,
  timestamp: datetime,
  event: AuditEvent,
  call: ToolCall,
  effect_class: EffectClass,
  verdict: Verdict,
  status: GateStatus,
  actor: string,
  detail: dict,
  prev_hash: string,
  hash: string,
});

export const ChainStatus = object("ChainStatus", {
  valid: boolean,
  records: int,
  first_bad_seq: nullable(int),
  error: nullable(string),
});

/** Body of the approve and reject endpoints. */
export const ApprovalAction = object("ApprovalAction", {
  resolved_by: string,
  comment: nullable(string),
});

export type EffectClass = Infer<typeof EffectClass>;
export type ApprovalStatus = Infer<typeof ApprovalStatus>;
export type ToolCall = Infer<typeof ToolCall>;
export type EvidenceItem = Infer<typeof EvidenceItem>;
export type EvidenceBundle = Infer<typeof EvidenceBundle>;
export type Verdict = Infer<typeof Verdict>;
export type GateResult = Infer<typeof GateResult>;
export type ApprovalRequest = Infer<typeof ApprovalRequest>;
export type AuditRecord = Infer<typeof AuditRecord>;
export type ChainStatus = Infer<typeof ChainStatus>;
export type ApprovalAction = Infer<typeof ApprovalAction>;

export const SESSION_HEADER = "X-Session-Id";
export const DEFAULT_SESSION = "default";
