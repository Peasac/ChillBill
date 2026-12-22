/** Drives the built app over HTTP against the stub gate. `npm run test:roundtrip` builds first. */
import { spawn, type ChildProcess } from "node:child_process";
import { createServer, type AddressInfo } from "node:net";
import { join } from "node:path";
import { afterAll, beforeAll, expect, test, vi } from "vitest";
import { startStubGate, type StubGate } from "./stub-gate";

let gate: StubGate;
let app: ChildProcess;
let base: string;
let output = "";

async function freePort(): Promise<number> {
  const probe = createServer();
  await new Promise<void>((resolve) => {
    probe.listen(0, "127.0.0.1", resolve);
  });
  const { port } = probe.address() as AddressInfo;
  await new Promise((resolve) => {
    probe.close(resolve);
  });
  return port;
}

beforeAll(async () => {
  gate = await startStubGate(0, 117);
  const port = await freePort();
  base = `http://127.0.0.1:${port}`;
  app = spawn(process.execPath, [join(import.meta.dirname, "..", ".next", "standalone", "server.js")], {
    env: { ...process.env, NODE_ENV: "production", PORT: String(port), HOSTNAME: "127.0.0.1", GATE_URL: gate.url },
  });
  app.stdout?.on("data", (chunk) => (output += chunk));
  app.stderr?.on("data", (chunk) => (output += chunk));
  await vi.waitFor(
    async () => {
      const response = await fetch(`${base}/health`).catch(() => null);
      if (!response?.ok) throw new Error(`The app is not up. Its output: ${output}`);
    },
    { timeout: 60_000, interval: 200 },
  );
}, 70_000);

afterAll(async () => {
  app?.kill();
  await gate?.close();
});

/** The page as visible text: tags, comments and inline scripts removed. */
async function page(path: string, session: string): Promise<string> {
  const response = await fetch(base + path, { headers: { Cookie: `chillbill_session=${session}` } });
  const html = await response.text();
  return html
    .replace(/<script\b[\s\S]*?<\/script>/g, "")
    .replace(/<!--[\s\S]*?-->/g, "")
    .replace(/<[^>]+>/g, " ")
    .replace(/\s+/g, " ");
}

function decide(id: string, verb: string, session: string, name: string) {
  return fetch(`${base}/api/approvals/${id}/${verb}`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Session-Id": session },
    body: JSON.stringify({ resolved_by: name, comment: "Checked by phone" }),
  });
}

test("approve and reject round-trip through the app to the gate", async () => {
  const session = "trip-1";
  expect(await page("/", session)).toContain("Pending (3)");
  const detail = await page("/approvals/apr-post", session);
  expect(detail).toContain("Missing evidence (1)");
  expect(detail).toContain("Vendor text, untrusted");
  expect(detail).toContain("&lt;script&gt;alert");
  expect(detail).toContain("INV-00139");
  expect(detail).toContain("Approve and run");

  expect((await decide("apr-pay", "approve", session, "Kim")).status).toBe(200);
  expect((await decide("apr-post", "reject", session, "Lee")).status).toBe(200);
  const failed = await decide("apr-bank", "approve", session, "Kim");
  expect(await failed.json()).toMatchObject({ status: "APPROVED", outcome: { status: "FAILED" } });
  expect((await decide("apr-pay", "approve", session, "Lee")).status).toBe(409);

  const state = gate.session(session);
  expect(state.executions).toBe(2);
  expect(state.approvals.map((a) => [a.status, a.resolved_by])).toEqual([
    ["APPROVED", "Kim"],
    ["REJECTED", "Lee"],
    ["APPROVED", "Kim"],
  ]);

  expect(await page("/", session)).toContain("Nothing is waiting for a decision.");
  expect(await page("/approvals/apr-pay", session)).toContain("Approved and executed");
  expect(await page("/approvals/apr-post", session)).toContain("Checked by phone");
  expect(await page("/approvals/apr-bank", session)).toContain("Approved, but execution failed");
  expect(await page("/", "trip-2")).toContain("Pending (3)");
});

test("audit pages, chain status and exports", async () => {
  const session = "audit-1";
  const latest = await page("/audit", session);
  expect(latest).toContain("Chain verified");
  expect(latest).toContain("Records 101 to 120 of 120");
  expect(await page("/audit?after_seq=0", session)).toContain("Records 1 to 50 of 120");

  gate.session(session).audit[59]!.actor = "someone else";
  const broken = await page("/audit?after_seq=50", session);
  expect(broken).toContain("Chain broken");
  expect(broken).toContain("Chain breaks here");

  gate.session(session).unreadable = true;
  const unreadable = await page("/audit", session);
  expect(unreadable).toContain("Chain broken");
  expect(unreadable).toContain("unreadable record");

  const pdf = await fetch(`${base}/api/audit/export?format=pdf`);
  expect(pdf.headers.get("Content-Type")).toBe("application/pdf");
});

test("missing records are marked where the chain notice links to", async () => {
  const deleted = gate.session("gap-1").audit;
  deleted.splice(59, 1);
  const html = await (await fetch(`${base}/audit`, { headers: { "X-Session-Id": "gap-1" } })).text();
  const link = /href="(\/audit\?after_seq=\d+)#(seq-\d+)"/.exec(html)!;
  expect(link[2]).toBe("seq-60");
  const target = await (await fetch(base + link[1], { headers: { "X-Session-Id": "gap-1" } })).text();
  expect(target).toContain('id="seq-60"');
  expect(target).toContain("This record is missing from the log.");

  gate.session("gap-2").audit.splice(100);
  expect(await page("/audit", "gap-2")).toMatch(/101 The log stops before this position.*Chain breaks here/);
  gate.session("gap-3").audit.splice(0);
  expect(await page("/audit", "gap-3")).toMatch(/1 The log stops before this position/);
});

test("malformed input gets a clear answer, not a bare 500", async () => {
  for (const [method, path] of [
    ["GET", "/api/approvals/%"],
    ["POST", "/api/approvals/%/approve"],
    ["POST", "/api/approvals/%E0%A4%A/reject"],
  ]) {
    const response = await fetch(base + path, { method });
    expect(response.status).toBe(404);
    expect(await response.json()).toMatchObject({ error: { code: "not_found" } });
  }
  // Behind a TLS-terminating proxy such as Railway this used to be a bare 500.
  const proxied = await fetch(`${base}/approvals/%`, { headers: { "X-Forwarded-Proto": "https" } });
  expect(proxied.status).toBe(404);
  const missing = await fetch(`${base}/approvals/%`);
  expect(missing.status).toBe(404);
  expect(await missing.text()).toContain("Not found");
  const json = await fetch(`${base}/api/session`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });
  expect(json.status).toBe(415);

  gate.session("odd-1").approvals[0]!.verdict.source = "constructor";
  expect(await page("/approvals/apr-pay", "odd-1")).toContain("Decided by constructor");
});

test("a write from another origin is refused by the running app", async () => {
  const send = (origin: string) =>
    fetch(`${base}/api/approvals/apr-pay/approve`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Session-Id": "origin-1", Origin: origin },
      body: JSON.stringify({ resolved_by: "Kim" }),
    });
  expect((await send("http://evil.test")).status).toBe(403);
  expect(gate.session("origin-1").executions).toBe(0);
  expect((await send(base)).status).toBe(200);
});

test("empty sessions, unknown requests, metrics, assets and security headers", async () => {
  expect(await page("/", "empty-1")).toContain("Nothing is waiting for a decision.");
  expect(await page("/audit", "empty-1")).toContain("The audit log is empty.");
  expect(await page("/metrics", "empty-1")).toContain("The gate has made no decisions");
  expect(await page("/metrics", "m-1")).toContain("three_way_match");

  const missing = await fetch(`${base}/approvals/nope`);
  expect(missing.status).toBe(404);
  expect(missing.headers.get("Content-Security-Policy")).toContain("connect-src 'self'");
  const html = await (await fetch(base)).text();
  expect(html).not.toContain(gate.url);
  const css = /href="([^"]+\.css[^"]*)"/.exec(html)?.[1];
  expect((await fetch(base + css)).status).toBe(200);
});

// Last, because it stops the gate.
test("every page explains that the gate is down", async () => {
  await gate.close();
  for (const path of ["/", "/audit", "/metrics", "/approvals/apr-pay"]) {
    expect(await page(path, "down-1")).toContain("The gate is down");
  }
  expect((await decide("apr-pay", "approve", "down-1", "Kim")).status).toBe(502);
  expect((await fetch(`${base}/health`)).status).toBe(200);
});
