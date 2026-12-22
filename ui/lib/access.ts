/**
 * Who a visitor is and which session they may use. Server side only.
 *
 * Without `GATE_SERVICE_TOKEN` everything is open, as in development. With it, a visitor is
 * - logged in with the password, and may use every session that is not a sandbox, or
 * - in a sandbox, and may use that session only.
 *
 * Both are proven by signed cookies. The sandbox's session ID is not enough, because the
 * visitor may give it to an agent, and an agent must not be able to approve.
 */
import { createHash, createHmac, randomBytes, timingSafeEqual } from "node:crypto";
import { SESSION_HEADER } from "./contracts";
import { GateError } from "./errors";
import { resolveSession, SESSION_COOKIE } from "./session";

export const LOGIN_COOKIE = "chillbill_login";
export const SANDBOX_COOKIE = "chillbill_sandbox";
export const LOGIN_SECONDS = 8 * 60 * 60;
/** The gate reserves this prefix for sandbox sessions. */
const SANDBOX_PREFIX = "sbx-";
const MIN_TOKEN = 32;
const MIN_PASSWORD = 12;

type Env = Record<string, string | undefined>;
type Jar = (name: string) => string | undefined;

export interface Protection {
  token: string;
  password: string;
  sandbox: boolean;
}

export type Access =
  | { via: "open" | "password"; session: string }
  | { via: "sandbox"; session: string; until: string };

/** What is wrong with the settings. Names variables, never values. */
export function problems(env: Env): string[] {
  const found: string[] = [];
  const { GATE_SERVICE_TOKEN: token, UI_PASSWORD: password, APP_ENV: mode } = env;
  if (mode && mode !== "production" && mode !== "development") {
    found.push("APP_ENV must be production or development");
  }
  if (mode === "production" && !token) found.push("production needs GATE_SERVICE_TOKEN");
  if (mode === "production" && !password) found.push("production needs UI_PASSWORD");
  if (mode !== "production" && !token !== !password) {
    found.push("UI_PASSWORD and GATE_SERVICE_TOKEN must be set together");
  }
  if (env.SANDBOX_MODE === "1" && !token) found.push("SANDBOX_MODE needs GATE_SERVICE_TOKEN");
  if (token && token.length < MIN_TOKEN) {
    found.push(`GATE_SERVICE_TOKEN needs ${MIN_TOKEN} characters or more`);
  }
  if (password && password.length < MIN_PASSWORD) {
    found.push(`UI_PASSWORD needs ${MIN_PASSWORD} characters or more`);
  }
  return found;
}

/** The active protection, or null in open mode. Never falls back to open by mistake. */
export function protection(env: Env = process.env): Protection | null {
  const wrong = problems(env);
  if (wrong.length > 0) throw new Error(`The UI is misconfigured: ${wrong.join("; ")}`);
  const { GATE_SERVICE_TOKEN: token, UI_PASSWORD: password } = env;
  if (!token || !password) return null;
  return { token, password, sandbox: env.SANDBOX_MODE === "1" };
}

type Kind = "login" | "sandbox";

/**
 * The key depends on both secrets, so changing the password logs everybody out, and a cookie
 * does not help to guess the password. The kind is signed too, so a sandbox cookie can never
 * pass for a login.
 */
function sign({ token, password }: Protection, kind: Kind, payload: string): string {
  const key = createHmac("sha256", token).update(`cookie:${password}`).digest();
  return createHmac("sha256", key).update(`${kind}.${payload}`).digest("base64url");
}

export function seal(guard: Protection, kind: Kind, value: string, expires: number): string {
  const payload = `${expires}.${value}`;
  return `${payload}.${sign(guard, kind, payload)}`;
}

const digest = (text: string) => createHash("sha256").update(text).digest();

/** Compares hashes in constant time, so not even the length shows. */
function same(a: string, b: string): boolean {
  return timingSafeEqual(digest(a), digest(b));
}

function unseal(guard: Protection, kind: Kind, cookie: string | undefined) {
  const [expires = "", value = "", signature = "", ...rest] = cookie?.split(".") ?? [];
  if (!value || rest.length > 0) return null;
  if (!same(signature, sign(guard, kind, `${expires}.${value}`))) return null;
  return Number(expires) > Date.now() / 1000 ? { value, expires: Number(expires) } : null;
}

export function isPassword(guard: Protection, entered: string): boolean {
  return same(entered, guard.password);
}

/** Logins ended by logging out, until they would have expired. Shared by all bundles. */
const ended = ((globalThis as { chillbillEnded?: Map<string, number> }).chillbillEnded ??= new Map());

export function newLogin(guard: Protection): string {
  const expires = Math.floor(Date.now() / 1000) + LOGIN_SECONDS;
  return seal(guard, "login", randomBytes(16).toString("base64url"), expires);
}

export function endLogin(guard: Protection, cookie: string | undefined): void {
  const login = unseal(guard, "login", cookie);
  const now = Date.now() / 1000;
  for (const [id, expires] of ended) if (expires < now) ended.delete(id);
  if (login) ended.set(login.value, login.expires);
}

function isLoggedIn(guard: Protection, cookies: Jar): boolean {
  const login = unseal(guard, "login", cookies(LOGIN_COOKIE));
  return login !== null && !ended.has(login.value);
}

/** Refuses a session that a logged-in visitor may not switch to. */
export function mayUse(session: string, cookies: Jar): void {
  const guard = protection();
  if (!guard) return;
  if (!isLoggedIn(guard, cookies)) throw loginRequired();
  if (session.startsWith(SANDBOX_PREFIX)) throw notYours();
}

const loginRequired = () => new GateError("login_required", 401, "Log in, or start a sandbox.");
const notYours = () => new GateError("forbidden", 403, "This session is not yours to use.");

export function resolveAccess(headers: Headers, cookies: Jar): Access {
  const guard = protection();
  if (!guard) return { via: "open", session: resolveSession(headers, cookies(SESSION_COOKIE)) };
  const asked = headers.get(SESSION_HEADER);
  const sandbox = guard.sandbox ? unseal(guard, "sandbox", cookies(SANDBOX_COOKIE)) : null;
  if (sandbox && (asked === null || asked === sandbox.value)) {
    const until = new Date(sandbox.expires * 1000).toISOString();
    return { via: "sandbox", session: sandbox.value, until };
  }
  if (!isLoggedIn(guard, cookies)) throw sandbox ? notYours() : loginRequired();
  const session = resolveSession(headers, cookies(SESSION_COOKIE));
  if (session.startsWith(SANDBOX_PREFIX)) throw notYours();
  return { via: "password", session };
}

/**
 * The visitor's address, for limits. It is read only from the header that the hosting proxy is
 * known to overwrite. Without one, all visitors share a limit, since any other header can be
 * made up by the client.
 */
export function clientAddress(headers: Headers): string {
  const name = process.env.CLIENT_IP_HEADER?.trim();
  return (name && headers.get(name)?.trim()) || "unknown";
}
