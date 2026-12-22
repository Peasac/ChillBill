/** Building blocks for the route handlers that stand between the browser and the gate. */
import type { NextRequest } from "next/server";
import { readBody } from "./body";
import { isDict, type ApprovalAction } from "./contracts";
import { GateError } from "./errors";
import { hasVisibleText } from "./format";
import { callGate, cleanId } from "./gate";
import { resolveAccess } from "./access";

const PASSED_ON = ["Content-Type", "Content-Disposition"];
const MAX_NAME = 200;
const MAX_COMMENT = 4000;
/** Room for the longest name and comment, with every character escaped. */
const MAX_DECISION = 64_000;

function sessionOf(request: NextRequest): string {
  return resolveAccess(request.headers, (name) => request.cookies.get(name)?.value).session;
}

async function forward(
  request: NextRequest,
  path: string,
  options: { body?: ApprovalAction; timeoutMs?: number } = {},
): Promise<Response> {
  const upstream = await callGate(path, { session: sessionOf(request), ...options });
  const headers = new Headers({ "Cache-Control": "no-store" });
  for (const name of PASSED_ON) {
    const value = upstream.headers.get(name);
    if (value) headers.set(name, value);
  }
  return new Response(upstream.body, { status: upstream.status, headers });
}

export async function answer(work: () => Promise<Response>): Promise<Response> {
  try {
    return await work();
  } catch (error) {
    if (!(error instanceof GateError)) throw error;
    return Response.json(error.toBody(), {
      status: error.status,
      headers: { "Cache-Control": "no-store" },
    });
  }
}

/** Forwards a GET, passing on only the listed query parameters. */
export function proxyGet(
  request: NextRequest,
  path: string,
  allowed: string[] = [],
  timeoutMs?: number,
) {
  return answer(() => {
    const query = new URLSearchParams();
    for (const name of allowed) {
      const value = request.nextUrl.searchParams.get(name);
      if (value !== null) query.set(name, value);
    }
    return forward(request, query.size ? `${path}?${query}` : path, { timeoutMs });
  });
}

export function approvalPath(rawId: string): string {
  const id = cleanId(rawId);
  if (!id) throw new GateError("not_found", 404, "There is no such approval request.");
  return `/approvals/${encodeURIComponent(id)}`;
}

export function proxyApproval(request: NextRequest, rawId: string) {
  return answer(() => forward(request, approvalPath(rawId)));
}

/**
 * True when `Origin` names the host the browser asked for. Only hosts are compared, because
 * behind a proxy that ends TLS the scheme differs. Such a proxy may also replace `Host`, so
 * `X-Forwarded-Host` counts too: a page on another site cannot set either header.
 */
function isOwnOrigin(origin: string, request: Request): boolean {
  if (!URL.canParse(origin)) return false; // Includes "null", sent by sandboxed pages.
  const { protocol, host } = new URL(origin);
  const own = ["Host", "X-Forwarded-Host"].flatMap(
    (name) => request.headers.get(name)?.split(",") ?? [],
  );
  // Parsing removes a default port, which a browser leaves out of `Origin`.
  return own
    .map((name) => `${protocol}//${name.trim()}`)
    .some((url) => URL.canParse(url) && new URL(url).host === host);
}

/**
 * Blocks forged writes: another site must not be able to approve through a visitor's browser.
 * Browsers send `Sec-Fetch-Site` only over HTTPS and to localhost, so `Origin` decides
 * otherwise. A request with neither header does not come from a current browser.
 */
export function assertSameOrigin(request: Request): void {
  const site = request.headers.get("Sec-Fetch-Site");
  const origin = request.headers.get("Origin");
  const allowed = site
    ? site === "same-origin" || site === "none"
    : origin === null || isOwnOrigin(origin, request);
  if (!allowed) throw new GateError("forbidden", 403, "Cross-site requests are not allowed.");
}

async function readJson(request: Request): Promise<unknown> {
  const body = await readBody(request, MAX_DECISION);
  try {
    return JSON.parse(new TextDecoder().decode(body));
  } catch {
    return null;
  }
}

function parseAction(body: unknown): ApprovalAction {
  const name = isDict(body) && typeof body.resolved_by === "string" ? body.resolved_by.trim() : "";
  const comment = isDict(body) && typeof body.comment === "string" ? body.comment.trim() : "";
  if (!hasVisibleText(name)) throw new GateError("invalid", 422, "Enter the reviewer's name.");
  if (name.length > MAX_NAME || comment.length > MAX_COMMENT) {
    throw new GateError("invalid", 422, "The name or comment is too long.");
  }
  return { resolved_by: name, comment: comment || null };
}

export function proxyDecision(request: NextRequest, rawId: string, verb: "approve" | "reject") {
  return answer(async () => {
    assertSameOrigin(request);
    if (!request.headers.get("Content-Type")?.startsWith("application/json")) {
      throw new GateError("invalid", 415, "Send the decision as JSON.");
    }
    const action = parseAction(await readJson(request));
    return forward(request, `${approvalPath(rawId)}/${verb}`, { body: action });
  });
}
