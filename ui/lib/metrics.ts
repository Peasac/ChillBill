import { isDict, type Check, type Dict } from "./contracts";
import { exactText, toNumbers } from "./json";

/**
 * docs/interfaces.md names what `/metrics` reports but not its keys. These are the keys of
 * `gate/service.py`, plus close spellings. `other` keeps whatever was not recognised.
 * A null section was not reported, which is different from being empty.
 */
export interface Metrics {
  decisions: Dict | null;
  pending: number | null;
  blocksByRule: Dict | null;
  escalationsByRule: Dict | null;
  latency: { label: string; value: string }[] | null;
  other: Dict;
}

const UNITS: Record<string, string> = { ms: "ms", s: "s", seconds: "s" };
const number = new Intl.NumberFormat("en-US", { maximumFractionDigits: 1 });

function unitOf(key: string): string | undefined {
  const unit = key.slice(key.lastIndexOf("_") + 1);
  return Object.hasOwn(UNITS, unit) ? UNITS[unit] : undefined;
}

function isCounts(value: unknown): value is Dict {
  return isDict(value) && Object.values(value).every((v) => typeof v === "number");
}

function latencyRows(key: string, values: Dict): { label: string; value: string }[] {
  return Object.entries(values).map(([name, value]) => {
    if (typeof value !== "number") return { label: name, value: value === null ? "none yet" : String(value) };
    const own = unitOf(name);
    const unit = name === "count" ? undefined : (own ?? unitOf(key));
    const label = own ? name.slice(0, name.lastIndexOf("_")) : name;
    return { label, value: number.format(value) + (unit ? ` ${unit}` : "") };
  });
}

export const parseMetrics: Check<Metrics> = (body) => {
  const metrics: Metrics = {
    decisions: null,
    pending: null,
    blocksByRule: null,
    escalationsByRule: null,
    latency: null,
    other: {},
  };
  if (!isDict(body)) return metrics;
  for (const [key, sent] of Object.entries(body)) {
    const value = toNumbers(sent);
    if (/^decisions(_by_type)?$/.test(key) && isCounts(value)) metrics.decisions = value;
    else if (/^pending(_approvals)?$/.test(key) && typeof value === "number") metrics.pending = value;
    else if (/^blocks(_by_rule)?$/.test(key) && isCounts(value)) metrics.blocksByRule = value;
    else if (key === "escalations_by_rule" && isCounts(value)) metrics.escalationsByRule = value;
    else if (key.startsWith("latency") && isDict(value)) metrics.latency = value.count === 0 ? [] : latencyRows(key, value);
    else if (key !== "session_id") metrics.other[key] = exactText(sent);
  }
  return metrics;
};
