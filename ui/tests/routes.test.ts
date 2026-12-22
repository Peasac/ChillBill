import { createServer, type RequestListener } from "node:http";
import type { AddressInfo } from "node:net";
import { NextRequest } from "next/server";
import { afterAll, beforeAll, beforeEach, expect, test, vi } from "vitest";
import { POST as approve } from "@/app/api/approvals/[id]/approve/route";
import { POST as reject } from "@/app/api/approvals/[id]/reject/route";
import { GET as getApproval } from "@/app/api/approvals/[id]/route";
import { GET as listApprovals } from "@/app/api/approvals/route";
import { GET as exportAudit } from "@/app/api/audit/export/route";
import { GET as getAudit } from "@/app/api/audit/route";
import { GET as verifyAudit } from "@/app/api/audit/verify/route";
import { GET as getMetrics } from "@/app/api/metrics/route";
import { POST as setSession } from "@/app/api/session/route";
import { GET as health } from "@/app/health/route";
import { startStubGate, type StubGate } from "./stub-gate";

let gate: StubGate;
let session: string;
let counter = 0;

beforeAll(async () => {
  gate = await startStubGate();
});
afterAll(() => gate.close());
beforeEach(() => {
  vi.stubEnv("GATE_URL", `${gate.url}/`);
  session = `routes-${++counter}`;
});

function request(path: string, init: { method?: string; headers?: HeadersInit; body?: BodyInit } = {}) {
  const headers = new Headers(init.headers);
  if (!headers.has("X-Session-Id") && !headers.has("Cookie")) headers.set("X-Session-Id", session);
  return new NextRequest(`http://ui.test${path}`, { ...init, headers });
}

function decision(body: unknown, headers: HeadersInit = {}) {
  return request("/api/approvals/x/approve", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...headers },
    body: JSON.stringify(body),
  });
}

const id = (value: string) => ({ params: Promise.resolve({ id: value }) });
const code = async (response: Response) => (await response.json()).error.code;

test("health does not need the gate", async () => {
  vi.stubEnv("GATE_URL", "http://127.0.0.1:1");
  expect(await health().json()).toEqual({ status: "ok" });
});

test("reads pass the session and the allowed query parameters", async () => {
  const pending = await listApprovals(request("/api/approvals?status=PENDING&evil=1"));
  expect(pending.headers.get("Cache-Control")).toBe("no-store");
  const body = await pending.json();
  expect(body).toHaveLength(3);
  expect(body[0].call.session_id).toBe(session);
  expect(await (await listApprovals(request("/api/approvals?status=APPROVED"))).json()).toEqual([]);

  const audit = await (await getAudit(request("/api/audit?after_seq=1&limit=1"))).json();
  expect(audit.map((record: { seq: number }) => record.seq)).toEqual([2]);
  expect(await (await verifyAudit(request("/api/audit/verify"))).json()).toMatchObject({ valid: true });
  expect(await (await getMetrics(request("/api/metrics"))).json()).toMatchObject({ pending_approvals: 3 });
});

test("the session comes from the header, then the cookie", async () => {
  const cookie = { Cookie: "chillbill_session=empty-cookie" };
  expect(await (await listApprovals(request("/api/approvals", { headers: cookie }))).json()).toEqual([]);
  const both = { ...cookie, "X-Session-Id": session };
  expect(await (await listApprovals(request("/api/approvals", { headers: both }))).json()).toHaveLength(3);
  const bad = await listApprovals(request("/api/approvals", { headers: { "X-Session-Id": "a b" } }));
  expect(bad.status).toBe(400);
});

test("exports keep their type and file name", async () => {
  const jsonl = await exportAudit(request("/api/audit/export?format=jsonl"));
  expect(jsonl.headers.get("Content-Disposition")).toContain("audit.jsonl");
  expect((await jsonl.text()).trim().split("\n")).toHaveLength(3);
  const pdf = await exportAudit(request("/api/audit/export?format=pdf"));
  expect(pdf.headers.get("Content-Type")).toBe("application/pdf");
  expect(await pdf.text()).toMatch(/^%PDF/);
});

test("approve and reject reach the gate, and a second decision is a conflict", async () => {
  const approved = await approve(decision({ resolved_by: " Kim ", comment: "ok" }), id("apr-pay"));
  expect(await approved.json()).toMatchObject({
    status: "APPROVED",
    resolved_by: "Kim",
    comment: "ok",
    outcome: { status: "EXECUTED" },
  });
  const again = await reject(decision({ resolved_by: "Lee" }), id("apr-pay"));
  expect(again.status).toBe(409);
  expect(await code(again)).toBe("conflict");
  expect(gate.session(session).executions).toBe(1);

  const rejected = await reject(decision({ resolved_by: "Lee" }), id("apr-post"));
  expect(await rejected.json()).toMatchObject({ status: "REJECTED", comment: null });
});

test("bad decisions never reach the gate", async () => {
  const upstream = vi.spyOn(globalThis, "fetch");
  expect((await approve(decision({ resolved_by: "  " }), id("apr-pay"))).status).toBe(422);
  expect((await approve(decision(null), id("apr-pay"))).status).toBe(422);
  expect((await approve(decision({ resolved_by: "x".repeat(201) }), id("apr-pay"))).status).toBe(422);
  expect((await approve(decision({ resolved_by: "Kim" }), id("..%2F..%2Faudit"))).status).toBe(404);
  const forged = decision({ resolved_by: "Kim" }, { "Sec-Fetch-Site": "cross-site" });
  expect((await approve(forged, id("apr-pay"))).status).toBe(403);
  const form = decision({ resolved_by: "Kim" }, { "Content-Type": "text/plain" });
  expect((await approve(form, id("apr-pay"))).status).toBe(415);
  expect(upstream).not.toHaveBeenCalled();
});

test("a reviewer name must be readable", async () => {
  const upstream = vi.spyOn(globalThis, "fetch");
  for (const name of ["\u200B", "\u2060\u200D", "\u3164", "\u2800", "\uFEFF \u00AD"]) {
    expect((await approve(decision({ resolved_by: name }), id("apr-pay"))).status).toBe(422);
  }
  expect(upstream).not.toHaveBeenCalled();
});

const HOST = { Host: "ui.test:3000" };
test.each<[string, number, Record<string, string>]>([
  ["the same host", 200, { ...HOST, Origin: "http://ui.test:3000" }],
  ["another host", 403, { ...HOST, Origin: "http://evil.test" }],
  ["another port", 403, { ...HOST, Origin: "http://ui.test:4000" }],
  ["an opaque origin", 403, { ...HOST, Origin: "null" }],
  ["no browser headers", 200, HOST],
  ["TLS ended by a proxy", 200, { Host: "ui.up.railway.app", Origin: "https://ui.up.railway.app" }],
  ["a default port in Host", 200, { Host: "ui.test:443", Origin: "https://ui.test" }],
  ["a rewritten Host", 200, { Host: "10.0.0.7:3000", "X-Forwarded-Host": "ui.test", Origin: "https://ui.test" }],
  ["another host behind a proxy", 403, { Host: "10.0.0.7", "X-Forwarded-Host": "ui.test", Origin: "https://evil.test" }],
  ["a browser that vouches for it", 200, { ...HOST, "Sec-Fetch-Site": "same-origin", Origin: "http://ui.test:3000" }],
  ["a sibling site", 403, { ...HOST, "Sec-Fetch-Site": "same-site", Origin: "http://ui.test:3000" }],
])("every write checks where it comes from: %s", async (_name, status, headers) => {
  expect((await approve(decision({ resolved_by: "Kim" }, headers), id("apr-pay"))).status).toBe(status);
  expect((await reject(decision({ resolved_by: "Kim" }, headers), id("apr-post"))).status).toBe(status);
  expect((await post("x", headers)).status).toBe(status === 200 ? 303 : status);
});

test("an unknown approval is a 404", async () => {
  const response = await getApproval(request("/api/approvals/nope"), id("nope"));
  expect(response.status).toBe(404);
  expect(await code(response)).toBe("not_found");
});

test("a gate that is down differs from one that did not answer", async () => {
  // A port that was just closed.
  const closed = await startStubGate();
  await closed.close();
  vi.stubEnv("GATE_URL", closed.url);
  const down = await approve(decision({ resolved_by: "Kim" }), id("apr-pay"));
  expect(down.status).toBe(502);
  expect(await code(down)).toBe("unreachable");

  vi.spyOn(globalThis, "fetch").mockRejectedValue(new DOMException("timed out", "TimeoutError"));
  const silent = await approve(decision({ resolved_by: "Kim" }), id("apr-pay"));
  expect(silent.status).toBe(504);
  expect(await code(silent)).toBe("no_answer");
});

test("gate failures and validation errors are translated", async () => {
  const reply = vi.spyOn(globalThis, "fetch");
  reply.mockResolvedValueOnce(new Response("<html>oops</html>", { status: 500 }));
  const failed = await getMetrics(request("/api/metrics"));
  expect(failed.status).toBe(502);
  expect(await code(failed)).toBe("gate_error");
  reply.mockResolvedValueOnce(Response.json({ detail: [{ msg: "x" }] }, { status: 422 }));
  expect(await code(await exportAudit(request("/api/audit/export?format=xml")))).toBe("invalid");
});

const post = (value: string, headers: HeadersInit = {}) =>
  setSession(request("/api/session", { method: "POST", body: new URLSearchParams({ session: value }), headers }));

test("the session switcher sets a cookie and refuses bad values", async () => {
  const ok = await post("eval-7");
  expect(ok.status).toBe(303);
  expect(ok.headers.get("Location")).toBe("/");
  expect(ok.headers.get("Set-Cookie")).toMatch(/^chillbill_session=eval-7; Path=\/; HttpOnly/);
  expect((await post("")).headers.get("Set-Cookie")).toContain("chillbill_session=default;");
  expect((await post("a; Path=/x")).status).toBe(400);
  expect((await post("x", { "Sec-Fetch-Site": "cross-site" })).status).toBe(403);
});

test("a session request that is not a readable form is refused, not a server error", async () => {
  for (const [type, status] of [
    ["application/json", 415],
    ["text/plain", 415],
    ["multipart/form-data; boundary=x", 400],
  ] as const) {
    const response = await setSession(
      request("/api/session", { method: "POST", body: "{}", headers: { "Content-Type": type } }),
    );
    expect(response.status).toBe(status);
    expect(await code(response)).toBe("invalid");
  }
});

const timeout = AbortSignal.timeout.bind(AbortSignal);

/** Runs `work` against a server of its own, with every time limit 100 times shorter. */
async function withSlowGate(listener: RequestListener, work: () => Promise<void>) {
  vi.spyOn(AbortSignal, "timeout").mockImplementation((ms) => timeout(ms / 100));
  const server = createServer(listener);
  await new Promise<void>((resolve) => {
    server.listen(0, "127.0.0.1", resolve);
  });
  vi.stubEnv("GATE_URL", `http://127.0.0.1:${(server.address() as AddressInfo).port}`);
  try {
    await work();
  } finally {
    server.closeAllConnections();
    server.close();
  }
}

test("a large export may take longer than a page read, to build and to stream", async () => {
  await withSlowGate(
    (_request, response) => {
      setTimeout(() => response.writeHead(200).write("%PDF"), 300);
      setTimeout(() => response.end("%%EOF"), 600);
    },
    async () => {
      const pdf = await exportAudit(request("/api/audit/export?format=pdf"));
      expect(pdf.status).toBe(200);
      expect(await pdf.text()).toBe("%PDF%%EOF");
      expect((await getAudit(request("/api/audit"))).status).toBe(504);
    },
  );
});

test("an export that never finishes fails instead of hanging or looking complete", async () => {
  await withSlowGate(
    () => {},
    async () => {
      const silent = await exportAudit(request("/api/audit/export?format=pdf"));
      expect(silent.status).toBe(504);
      expect(await code(silent)).toBe("no_answer");
    },
  );
  await withSlowGate(
    (_request, response) => response.writeHead(200).write("%PDF"),
    async () => {
      const stalled = await exportAudit(request("/api/audit/export?format=pdf"));
      await expect(stalled.text()).rejects.toThrow(/terminated|aborted|timeout/i);
    },
  );
});
