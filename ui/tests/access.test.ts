import { beforeEach, expect, test, vi } from "vitest";
import {
  clientAddress,
  endLogin,
  LOGIN_COOKIE,
  newLogin,
  problems,
  protection,
  resolveAccess,
  SANDBOX_COOKIE,
  seal,
} from "@/lib/access";

const TOKEN = "t".repeat(40);
const PASSWORD = "correct horse battery";
const SAFE = { APP_ENV: "production", GATE_SERVICE_TOKEN: TOKEN, UI_PASSWORD: PASSWORD };
const OWN = "sbx-own";

beforeEach(() => {
  for (const [name, value] of Object.entries({ ...SAFE, SANDBOX_MODE: "1" })) vi.stubEnv(name, value);
});

const soon = () => Math.floor(Date.now() / 1000) + 60;
const guard = () => protection()!;
const jar = (cookies: Record<string, string>) => (name: string) => cookies[name];
const login = () => ({ [LOGIN_COOKIE]: newLogin(guard()) });
const sandbox = (id = OWN, expires = soon()) => ({ [SANDBOX_COOKIE]: seal(guard(), "sandbox", id, expires) });

function access(cookies: Record<string, string>, session?: string) {
  const headers = new Headers(session === undefined ? {} : { "X-Session-Id": session });
  return resolveAccess(headers, jar(cookies));
}
const code = (name: string) => expect.objectContaining({ code: name });

test("production needs both secrets, and secrets must be long enough", () => {
  expect(problems({})).toEqual([]);
  expect(problems(SAFE)).toEqual([]);
  for (const change of [
    { GATE_SERVICE_TOKEN: "" },
    { UI_PASSWORD: "" },
    { GATE_SERVICE_TOKEN: "short" },
    { UI_PASSWORD: "short" },
    { APP_ENV: "prod" },
    { APP_ENV: "", UI_PASSWORD: "" },
    { APP_ENV: "", GATE_SERVICE_TOKEN: "" },
    { APP_ENV: "", GATE_SERVICE_TOKEN: "", UI_PASSWORD: "", SANDBOX_MODE: "1" },
  ]) {
    const found = problems({ ...SAFE, ...change });
    expect(found.length).toBeGreaterThan(0);
    expect(found.join()).not.toContain(PASSWORD);
  }
  vi.stubEnv("UI_PASSWORD", "");
  expect(() => access({})).toThrow(/misconfigured/);
});

test("without a cookie there is no session, whatever the request names", () => {
  expect(() => access({})).toThrow(code("login_required"));
  expect(() => access({}, "default")).toThrow(code("login_required"));
  expect(() => access({}, OWN)).toThrow(code("login_required"));
  expect(() => access({ chillbill_session: "default" })).toThrow(code("login_required"));
});

test("a sandbox visitor reaches that sandbox only", () => {
  expect(access(sandbox())).toMatchObject({ via: "sandbox", session: OWN });
  expect(access(sandbox(), OWN)).toMatchObject({ session: OWN });
  expect(() => access(sandbox(), "default")).toThrow(code("forbidden"));
  expect(() => access(sandbox(), "sbx-other")).toThrow(code("forbidden"));
  expect(access({ ...sandbox(), chillbill_session: "default" })).toMatchObject({ session: OWN });
});

test("a login reaches every session except sandboxes", () => {
  expect(access(login())).toEqual({ via: "password", session: "default" });
  expect(access(login(), "eval-1")).toMatchObject({ session: "eval-1" });
  expect(() => access(login(), "sbx-other")).toThrow(code("forbidden"));
  expect(() => access({ ...login(), chillbill_session: "sbx-other" })).toThrow(code("forbidden"));
});

test("cookies cannot be made up, changed, swapped or used after they expire", () => {
  // Knowing the session ID, as an agent does, is not enough.
  expect(() => access({ [SANDBOX_COOKIE]: OWN })).toThrow(code("login_required"));
  const [expires, value, signature] = sandbox()[SANDBOX_COOKIE]!.split(".");
  for (const forged of [
    `${expires}.sbx-other.${signature}`,
    `${Number(expires) + 9999}.${value}.${signature}`,
    `${expires}.${value}.`,
    `${expires}.${value}`,
    `${expires}.${value}.${signature}.x`,
    `${expires}.${value}.${signature?.slice(0, -2)}`,
    "..",
    "",
  ]) {
    expect(() => access({ [SANDBOX_COOKIE]: forged })).toThrow(code("login_required"));
  }
  expect(() => access({ [LOGIN_COOKIE]: sandbox()[SANDBOX_COOKIE]! })).toThrow(code("login_required"));
  expect(() => access(sandbox(OWN, soon() - 61))).toThrow(code("login_required"));
});

test("a new password or logging out ends a login", () => {
  const first = login();
  const second = login();
  expect(first).not.toEqual(second);
  endLogin(guard(), first[LOGIN_COOKIE]);
  expect(() => access(first)).toThrow(code("login_required"));
  expect(access(second)).toMatchObject({ via: "password" });
  vi.stubEnv("UI_PASSWORD", "another long password");
  expect(() => access(second)).toThrow(code("login_required"));
});

test("without the sandbox its cookies count for nothing", () => {
  const cookies = sandbox();
  vi.stubEnv("SANDBOX_MODE", "");
  expect(() => access(cookies)).toThrow(code("login_required"));
});

test("only the configured header names the visitor's address", () => {
  const headers = new Headers({ "X-Forwarded-For": "6.6.6.6", "X-Real-Ip": "5.5.5.5" });
  expect(clientAddress(headers)).toBe("unknown");
  vi.stubEnv("CLIENT_IP_HEADER", "x-real-ip");
  expect(clientAddress(headers)).toBe("5.5.5.5");
  expect(clientAddress(new Headers({ "X-Forwarded-For": "6.6.6.6" }))).toBe("unknown");
});
