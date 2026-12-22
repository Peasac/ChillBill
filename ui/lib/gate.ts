/** Server-side client for the gate. Never import this from a client component. */
import { ContractError, isDict, SESSION_HEADER, type Check } from "./contracts";
import { protection } from "./access";
import { GateError } from "./errors";
import { parseJson } from "./json";

const READ_TIMEOUT_MS = 10_000;
const WRITE_TIMEOUT_MS = 60_000;
/** Building and streaming a large export. Below the 5 minutes after which Node's fetch gives up. */
export const EXPORT_TIMEOUT_MS = 240_000;
const NEVER_SENT = new Set([
  "ECONNREFUSED",
  "ENOTFOUND",
  "EAI_AGAIN",
  "EHOSTUNREACH",
  "ENETUNREACH",
  "UND_ERR_CONNECT_TIMEOUT",
]);

interface GateRequest {
  session: string;
  body?: unknown;
  /** Limit for the whole exchange, including reading the response body. */
  timeoutMs?: number;
  /** Defaults to POST with a body and to GET without one. */
  method?: "GET" | "POST" | "DELETE";
  /** Address of the visitor, for limits. The gate believes it because of the service token. */
  client?: string;
}

function gateUrl(): string {
  return (process.env.GATE_URL || "http://localhost:8000").replace(/\/+$/, "");
}

function errorCode(error: unknown): string {
  const cause = error instanceof Error ? error.cause : undefined;
  return isDict(cause) && typeof cause.code === "string" ? cause.code : "";
}

async function toGateError(response: Response): Promise<GateError> {
  const body: unknown = await response.json().catch(() => null);
  const detail = isDict(body) && typeof body.detail === "string" ? body.detail : null;
  const reason = isDict(body) && typeof body.code === "string" ? body.code : null;
  // Only the public service sends a code, and only when it has not done anything.
  if (reason === "sandbox_ended") return new GateError(reason, 410, detail ?? "The sandbox has ended.");
  if (reason && [403, 409, 429, 503].includes(response.status)) {
    return new GateError("refused", response.status, detail ?? "The gate refused this.", reason);
  }
  switch (response.status) {
    case 404:
      return new GateError("not_found", 404, detail ?? "The gate has no such record.");
    case 409:
      return new GateError("conflict", 409, detail ?? "This request was already resolved.");
    case 400:
    case 422:
      return new GateError("invalid", 422, detail ?? "The gate did not accept the input.");
    default:
      return new GateError(
        "gate_error",
        502,
        `The gate answered with an error (HTTP ${response.status})${detail ? `: ${detail}` : "."}`,
      );
  }
}

/** Calls the gate and returns its successful response. Everything else throws `GateError`. */
export async function callGate(path: string, options: GateRequest): Promise<Response> {
  const { session, body } = options;
  const method = options.method ?? (body === undefined ? "GET" : "POST");
  const write = method !== "GET";
  const token = protection()?.token;
  const timeoutMs = options.timeoutMs ?? (write ? WRITE_TIMEOUT_MS : READ_TIMEOUT_MS);
  let response: Response;
  try {
    response = await fetch(gateUrl() + path, {
      method,
      headers: {
        [SESSION_HEADER]: session,
        ...(body !== undefined && { "Content-Type": "application/json" }),
        ...(token && { "X-Service-Token": token }),
        ...(token && options.client && { "X-Client-Ip": options.client }),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(timeoutMs),
    });
  } catch (error) {
    if (NEVER_SENT.has(errorCode(error))) {
      throw new GateError("unreachable", 502, "The gate is not reachable.");
    }
    throw new GateError("no_answer", 504, "The gate did not answer.");
  }
  if (!response.ok) throw await toGateError(response);
  return response;
}

export async function readGate<T>(path: string, session: string, check: Check<T>): Promise<T> {
  const response = await callGate(path, { session });
  try {
    return check(parseJson(await response.text()));
  } catch (error) {
    const why = error instanceof ContractError ? error.message : "not readable JSON";
    throw new GateError("bad_response", 502, `The gate sent an unexpected answer (${why}).`);
  }
}

/** Decodes an ID from the URL. Returns null for anything that could change the gate path. */
export function cleanId(raw: string): string | null {
  try {
    const id = decodeURIComponent(raw);
    return /^[\w:-][\w.:-]{0,127}$/.test(id) ? id : null;
  } catch {
    return null;
  }
}
