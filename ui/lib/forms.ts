/** Plain HTML forms: they work without scripts and answer with a redirect. */
import type { NextRequest } from "next/server";
import { protection, type Protection } from "./access";
import { readBody } from "./body";
import { GateError } from "./errors";
import { answer, assertSameOrigin } from "./proxy";

const FORM = /^(application\/x-www-form-urlencoded|multipart\/form-data)\b/i;
const MAX_FORM = 10_000;

export async function readField(request: NextRequest, name: string): Promise<string> {
  const type = request.headers.get("Content-Type") ?? "";
  if (!FORM.test(type)) {
    throw new GateError("invalid", 415, "Send this as a form.");
  }
  const body = await readBody(request, MAX_FORM);
  try {
    const form = await new Response(body, { headers: { "Content-Type": type } }).formData();
    const value = form.get(name);
    return typeof value === "string" ? value : "";
  } catch {
    throw new GateError("invalid", 400, "The form could not be read.");
  }
}

interface CookieOptions {
  /** Seconds. 0 deletes the cookie; without it the cookie ends with the browser. */
  maxAge?: number;
  sameSite?: "Lax" | "Strict";
}

export function cookie(request: Request, name: string, value: string, options: CookieOptions = {}): string {
  const { maxAge, sameSite = "Lax" } = options;
  const secure = request.headers.get("X-Forwarded-Proto") === "https" ? "; Secure" : "";
  const age = maxAge === undefined ? "" : `; Max-Age=${maxAge}`;
  return `${name}=${value}; Path=/; HttpOnly; SameSite=${sameSite}${age}${secure}`;
}

export function seeOther(location: string, ...cookies: string[]): Response {
  const headers = new Headers({ Location: location, "Cache-Control": "no-store" });
  for (const value of cookies) headers.append("Set-Cookie", value);
  return new Response(null, { status: 303, headers });
}

/**
 * Runs a form that exists only in protected mode. A refusal goes back to `page` with its
 * reason as a code, never as text, so a link cannot put words on the page.
 */
export function publicForm(
  request: NextRequest,
  page: string,
  work: (guard: Protection) => Promise<Response>,
): Promise<Response> {
  return answer(async () => {
    const guard = protection();
    if (!guard) throw new GateError("not_found", 404, "This is not switched on.");
    assertSameOrigin(request);
    try {
      return await work(guard);
    } catch (error) {
      if (!(error instanceof GateError)) throw error;
      const reason = error.reason ?? error.code;
      if (["invalid", "forbidden", "not_found"].includes(reason)) throw error;
      const back = reason === "login_required" || reason === "sandbox_ended" ? "/welcome" : page;
      return seeOther(`${back}?problem=${encodeURIComponent(reason)}`);
    }
  });
}

/** One line of JSON for the server log. Pass no secrets and no session IDs. */
export function logEvent(event: string, fields: Record<string, string | boolean> = {}): void {
  console.log(JSON.stringify({ time: new Date().toISOString(), level: "info", logger: "ui", message: event, ...fields }));
}
