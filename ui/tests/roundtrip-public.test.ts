/** The built app with password and sandbox switched on, against the stub of the public gate. */
import { request } from "node:http";
import { afterAll, beforeAll, expect, test } from "vitest";
import { launch, startApp, type App } from "./app";
import { startStubGate, type StubGate } from "./stub-gate";

const TOKEN = "t".repeat(40);
const PASSWORD = "correct horse battery";
const ENV = {
  APP_ENV: "production",
  GATE_SERVICE_TOKEN: TOKEN,
  UI_PASSWORD: PASSWORD,
  SANDBOX_MODE: "1",
  CLIENT_IP_HEADER: "x-real-ip",
};
let gate: StubGate;
let app: App;

beforeAll(async () => {
  gate = await startStubGate(0, 0, TOKEN);
  app = await startApp({ ...ENV, GATE_URL: gate.url });
}, 70_000);
afterAll(async () => {
  app?.stop();
  await gate?.close();
});

/** Keeps cookies like a browser. */
class Visitor {
  readonly cookies = new Map<string, string>();
  readonly ip: string;
  setCookies: string[] = [];
  constructor(ip = "5.5.5.5") {
    this.ip = ip;
  }
  async send(path: string, init: RequestInit = {}, headers: Record<string, string> = {}) {
    const response = await fetch(app.base + path, {
      ...init,
      redirect: "manual",
      headers: {
        Cookie: [...this.cookies].map(([name, value]) => `${name}=${value}`).join("; "),
        "X-Real-Ip": this.ip,
        ...headers,
      },
    });
    this.setCookies = response.headers.getSetCookie();
    for (const line of this.setCookies) {
      const [, name = "", value = ""] = /^([^=]+)=([^;]*)/.exec(line) ?? [];
      if (/Max-Age=0/.test(line)) this.cookies.delete(name);
      else this.cookies.set(name, value);
    }
    return response;
  }
  form(path: string, fields: Record<string, string>, headers: Record<string, string> = {}) {
    return this.send(path, { method: "POST", body: new URLSearchParams(fields) }, headers);
  }
  async goesTo(path: string, fields: Record<string, string>) {
    const response = await this.form(path, fields);
    return response.status === 303 ? response.headers.get("Location") : `HTTP ${response.status}`;
  }
  async page(path: string) {
    const html = await (await this.send(path)).text();
    return html
      .replace(/<script\b[\s\S]*?<\/script>/g, "")
      .replace(/<!--[\s\S]*?-->/g, "")
      .replace(/<[^>]+>/g, " ")
      .replace(/\s+/g, " ");
  }
  approve(session: string, headers: Record<string, string> = {}) {
    const body = JSON.stringify({ resolved_by: "Kim" });
    const all = { "Content-Type": "application/json", "X-Session-Id": session, ...headers };
    return this.send("/api/approvals/apr-pay/approve", { method: "POST", body }, all);
  }
}

test("a stranger sees the entrance and nothing else", async () => {
  const stranger = new Visitor();
  for (const path of ["/", "/audit", "/metrics", "/approvals/apr-pay", "/demo"]) {
    const response = await stranger.send(path);
    expect([303, 307]).toContain(response.status);
    expect(response.headers.get("Location")).toBe("/welcome");
  }
  for (const path of ["approvals", "approvals/apr-pay", "audit", "audit/verify", "audit/export", "metrics"]) {
    expect((await stranger.send(`/api/${path}`)).status).toBe(401);
  }
  expect((await stranger.approve("default")).status).toBe(401);
  expect((await stranger.form("/api/session", { session: "default" })).status).toBe(401);
  expect(gate.session("default").executions).toBe(0);
  expect(await stranger.page("/welcome")).toContain("Start a sandbox");
  expect(await stranger.page("/welcome?problem=<b>Call me</b>")).not.toContain("Call me");
});

test("the password opens the inbox until logout, also for a copied cookie", async () => {
  const boss = new Visitor("7.7.7.7");
  boss.cookies.set("chillbill_login", "planted");
  expect(await boss.goesTo("/api/login", { password: "wrong password" })).toBe("/welcome?problem=wrong_password");
  expect(await boss.goesTo("/api/login", { password: PASSWORD })).toBe("/");
  expect(boss.cookies.get("chillbill_login")).not.toBe("planted");
  expect(boss.setCookies[0]).toMatch(/; Path=\/; HttpOnly; SameSite=Strict; Max-Age=28800$/);
  expect(gate.clients.slice(-2)).toEqual(["7.7.7.7", "7.7.7.7"]);
  expect(await boss.page("/")).toContain("Pending (3)");
  expect(await boss.page("/metrics")).toContain("12 of 500 allowed");
  expect((await boss.approve("default")).status).toBe(200);
  expect((await boss.approve("sbx-somebody")).status).toBe(403);

  const copy = new Visitor();
  copy.cookies.set("chillbill_login", boss.cookies.get("chillbill_login")!);
  expect(await boss.goesTo("/api/logout", {})).toBe("/welcome");
  expect((await boss.send("/api/approvals")).status).toBe(401);
  expect((await copy.send("/api/approvals")).status).toBe(401);
  expect(app.output()).toContain('"message":"login","ok":false');
  expect(app.output()).not.toContain(PASSWORD);
});

test("over TLS every cookie is Secure", async () => {
  const boss = new Visitor("7.7.7.8");
  await boss.form("/api/login", { password: PASSWORD }, { "X-Forwarded-Proto": "https" });
  expect(boss.setCookies.length).toBe(2);
  for (const line of boss.setCookies) expect(line).toMatch(/; Secure$/);
});

test("guessing is limited by the real address, not by what the client claims", async () => {
  const thief = new Visitor("6.6.6.6");
  for (let i = 0; i < 5; i++) {
    const forged = { "X-Forwarded-For": `9.9.9.${i}`, "X-Client-Ip": `9.9.8.${i}` };
    await thief.form("/api/login", { password: `guess ${i} guess` }, forged);
  }
  // Even the right password is refused now.
  expect(await thief.goesTo("/api/login", { password: PASSWORD })).toBe("/welcome?problem=login_limited");
  expect(await thief.page("/welcome?problem=login_limited")).toContain("Too many login attempts");
});

test("a visitor works and approves in a sandbox of their own only", async () => {
  const visitor = new Visitor("1.0.0.1");
  // Session fixation: a session chosen by somebody else is ignored.
  visitor.cookies.set("chillbill_session", "planted");
  visitor.cookies.set("chillbill_sandbox", "sbx-planted");
  expect(await visitor.goesTo("/api/sandbox", { action: "start" })).toBe("/demo");
  const session = visitor.cookies.get("chillbill_sandbox")!.split(".")[1]!;
  expect(session).toMatch(/^sbx-[\w-]{30,}$/);
  expect(visitor.setCookies[0]).toMatch(/HttpOnly; SameSite=Lax; Max-Age=1(800|799)$/);

  expect(await visitor.page("/demo")).toContain("Clean invoice");
  expect(await visitor.goesTo("/api/demo", { example: "clean" })).toBe("/demo");
  const demo = await visitor.page("/demo");
  expect(demo).toContain("The clerk has finished");
  expect(demo).toContain("Waiting for approval");
  expect(demo).toContain("Held for a person");
  expect(demo).toContain("Audit records of this run");

  expect((await visitor.approve("default")).status).toBe(403);
  expect((await visitor.approve("sbx-other")).status).toBe(403);
  expect((await visitor.form("/api/session", { session: "default" })).status).toBe(401);
  expect((await visitor.approve(session)).status).toBe(200);
  expect(gate.session(session).executions).toBe(1);

  // An agent that was given the session ID cannot approve through the UI.
  const agent = new Visitor();
  expect((await agent.approve(session)).status).toBe(401);
  agent.cookies.set("chillbill_sandbox", session);
  expect((await agent.approve(session)).status).toBe(401);

  expect(await visitor.goesTo("/api/sandbox", { action: "start" })).toBe("/demo");
  expect(visitor.cookies.get("chillbill_sandbox")).not.toContain(session);
  expect(await visitor.goesTo("/api/sandbox", { action: "leave" })).toBe("/welcome");
  expect((await visitor.send("/api/approvals")).status).toBe(401);
});

test("forms from another site are refused", async () => {
  const visitor = new Visitor("1.0.0.2");
  await visitor.form("/api/sandbox", { action: "start" });
  const before = new Map(visitor.cookies);
  const foreign: Record<string, string>[] = [{ Origin: "http://evil.test" }, { "Sec-Fetch-Site": "cross-site" }];
  const forms: [string, Record<string, string>][] = [
    ["/api/login", { password: PASSWORD }],
    ["/api/logout", {}],
    ["/api/sandbox", { action: "start" }],
    ["/api/demo", { example: "clean" }],
  ];
  for (const headers of foreign) {
    for (const [path, fields] of forms) {
      expect((await visitor.form(path, fields, headers)).status).toBe(403);
    }
  }
  expect(visitor.cookies).toEqual(before);
});

test("a sandbox that has ended, and a used-up budget, are explained", async () => {
  const visitor = new Visitor("1.0.0.3");
  await visitor.form("/api/sandbox", { action: "start" });
  gate.useUpBudget();
  expect(await visitor.page("/demo")).toContain("budget for the language model is used up");
  expect(await visitor.goesTo("/api/demo", { example: "clean" })).toBe("/demo?problem=budget");
  expect(await visitor.page("/metrics")).toContain("budget for the language model is used up");

  gate.endSandboxes();
  const ended = await visitor.send("/");
  expect(ended.headers.get("Location")).toBe("/welcome?problem=sandbox_ended");
  expect(await visitor.page("/welcome?problem=sandbox_ended")).toContain("Your sandbox has ended");
  expect((await visitor.send("/api/approvals")).status).toBe(410);
});

test("pages never contain the service token", async () => {
  const visitor = new Visitor("1.0.0.4");
  for (const path of ["/welcome", "/", "/demo"]) {
    expect(await (await visitor.send(path)).text()).not.toContain(TOKEN);
  }
});

test("in production the app does not start without its secrets", async () => {
  const process = launch(0, { APP_ENV: "production", UI_PASSWORD: PASSWORD });
  let output = "";
  process.stderr?.on("data", (chunk) => (output += chunk));
  const code = await new Promise((resolve) => {
    process.on("exit", resolve);
  });
  expect(code).toBe(1);
  expect(output).toContain("GATE_SERVICE_TOKEN");
}, 60_000);

test("an endless upload without a length is refused early", async () => {
  const form = { "Content-Type": "application/x-www-form-urlencoded", "Transfer-Encoding": "chunked" };
  const total = 100_000_000;
  const chunk = Buffer.alloc(64_000, "x");
  let sent = 0;
  const status = await new Promise<number | string>((resolve) => {
    const upload = request(`${app.base}/api/login`, { method: "POST", headers: form }, (reply) => {
      resolve(reply.statusCode ?? 0);
      upload.destroy();
    });
    upload.on("error", (error) => resolve(error.message));
    const more = () => {
      while (sent < total && !upload.destroyed) {
        sent += chunk.length;
        if (!upload.write(chunk)) return void upload.once("drain", more);
      }
      upload.end();
    };
    more();
  });
  expect(status).toBe(413);
  expect(sent).toBeLessThan(total / 2);
  expect((await fetch(`${app.base}/health`)).status).toBe(200);
});

const linux = process.platform === "linux";

test.runIf(linux)("parallel uploads to an approval path do not pile up in memory", async () => {
  const headers = { "Content-Type": "application/json", "Transfer-Encoding": "chunked" };
  const chunk = Buffer.alloc(64_000, "x");
  const before = app.memory();
  const uploads = Array.from({ length: 60 }, () => {
    const upload = request(`${app.base}/api/approvals/x/approve`, { method: "POST", headers });
    upload.on("error", () => {});
    // 9 MB each, left open. Measured on Linux: 614 MB with the default buffer, about 45 MB with
    // ours, plus up to 150 MB of garbage that is not collected yet.
    for (let i = 0; i < 140; i++) upload.write(chunk);
    return upload;
  });
  await new Promise((resolve) => setTimeout(resolve, 3000));
  const grown = app.memory() - before;
  for (const upload of uploads) upload.destroy();
  expect(grown).toBeLessThan(300_000_000);
  expect((await fetch(`${app.base}/health`)).status).toBe(200);
});
