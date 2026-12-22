import { DEFAULT_SESSION, SESSION_HEADER } from "./contracts";
import { GateError } from "./errors";

export const SESSION_COOKIE = "chillbill_session";

export function isSessionId(value: string): boolean {
  return /^[\w.:-]{1,128}$/.test(value);
}

/** The `X-Session-Id` header wins, then the cookie set by the session switcher. */
export function resolveSession(headers: Headers, cookie: string | undefined): string {
  const session = headers.get(SESSION_HEADER) ?? cookie ?? DEFAULT_SESSION;
  if (!isSessionId(session)) {
    throw new GateError("invalid", 400, "The session ID is not valid.");
  }
  return session;
}
