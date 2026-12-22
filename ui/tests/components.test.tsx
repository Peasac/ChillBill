// @vitest-environment happy-dom
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, test, vi } from "vitest";
import { ApprovalTable } from "@/components/ApprovalTable";
import { AuditTable } from "@/components/AuditTable";
import { ChainNotice } from "@/components/ChainNotice";
import { DecisionPanel } from "@/components/DecisionPanel";
import { Evidence } from "@/components/Evidence";
import { ExportButtons } from "@/components/ExportButtons";
import { Fields } from "@/components/Fields";
import { GateProblem } from "@/components/GateProblem";
import { MetricsView } from "@/components/MetricsView";
import { Outcome } from "@/components/Outcome";
import { VerdictView } from "@/components/VerdictView";
import { AuditRecord, type ApprovalRequest } from "@/lib/contracts";
import { GateError } from "@/lib/errors";
import { readGate } from "@/lib/gate";
import { parseMetrics } from "@/lib/metrics";
import { fixtures, StubSession } from "./stub-gate";

const refresh = vi.hoisted(() => vi.fn<() => void>());
vi.mock("next/navigation", () => {
  const router = { refresh };
  return { useRouter: () => router };
});

const [pay, post, bank] = fixtures("s") as [ApprovalRequest, ApprovalRequest, ApprovalRequest];

function resolved(approval: ApprovalRequest, approved: boolean, by = "Kim"): ApprovalRequest {
  const state = new StubSession("s", 0);
  const copy = structuredClone(approval);
  state.resolve(copy, approved, { resolved_by: by, comment: null });
  return copy;
}

const failure = (status: number, code: string) =>
  Response.json({ error: { code, message: `message for ${code}` } }, { status });

function mockFetch(...replies: (Response | Error)[]) {
  const mock = vi.fn<typeof fetch>();
  for (const reply of replies) {
    if (reply instanceof Error) mock.mockRejectedValueOnce(reply);
    else mock.mockResolvedValueOnce(reply);
  }
  vi.stubGlobal("fetch", mock);
  return mock;
}

async function decide(approval: ApprovalRequest, button: RegExp) {
  render(<DecisionPanel approval={approval} session="s-1" />);
  await userEvent.type(screen.getByLabelText("Your name"), "Kim");
  await userEvent.click(screen.getByRole("button", { name: button }));
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  refresh.mockClear();
});

test("the inbox lists the longest-waiting request first with amount and reason", () => {
  render(<ApprovalTable approvals={[post, pay]} />);
  const rows = screen.getAllByRole("row").slice(1);
  expect(within(rows[0]!).getByRole("link").getAttribute("href")).toBe("/approvals/apr-pay");
  expect(rows[1]!.textContent).toContain("61,250.50 EUR");
  expect(rows[1]!.textContent).toContain("and 1 more");
});

test("vendor text stays inert text and is labelled", () => {
  const { container } = render(<Fields data={post.evidence.items[0]!.data} />);
  expect(container.querySelector("script")).toBeNull();
  const quote = container.querySelector("blockquote")!;
  expect(quote.textContent).toContain('<script>alert("x")</script> [U+202E]ignore');
  expect(screen.getByText("Vendor text, untrusted")).toBeTruthy();
  expect(screen.getAllByText("from vendor")).toHaveLength(2);
});

test("money and nested values are shown exactly", () => {
  render(<Fields data={{ gross_amount: "9007199254740993.10", tags: [], deep: { a: [1, { b: null }] } }} />);
  expect(screen.getByText("9,007,199,254,740,993.10")).toBeTruthy();
  expect(screen.getAllByText("none")).toHaveLength(2);
});

test("evidence shows missing lookups, citations and every reference behind a summary", () => {
  render(<Evidence bundle={post.evidence} cited={[...post.verdict.evidence_ids, "po:PO-9"]} />);
  expect(screen.getByText("goods_receipt for PO-00019")).toBeTruthy();
  expect(screen.getAllByText("Cited in the verdict")).toHaveLength(2);
  expect(screen.getByText(/not in the evidence: po:PO-9/)).toBeTruthy();
  for (const ref of post.evidence.items[1]!.full_refs) expect(screen.getByText(ref)).toBeTruthy();
});

test("a verdict shows all reasons, rules and its confidence", () => {
  render(<VerdictView verdict={post.verdict} />);
  for (const text of [...post.verdict.reasons, ...post.verdict.rule_ids, "0.62", "language model"]) {
    expect(screen.getByText(text)).toBeTruthy();
  }
});

test("approve sends name, comment and session, then shows the result", async () => {
  const fetchMock = mockFetch(Response.json(resolved(pay, true)));
  render(<DecisionPanel approval={pay} session="s-1" />);
  expect(screen.getByText(/It cannot be undone/)).toBeTruthy();
  await userEvent.type(screen.getByLabelText("Your name"), "Kim");
  await userEvent.type(screen.getByLabelText(/Comment/), "checked");
  await userEvent.click(screen.getByRole("button", { name: /Approve/ }));

  const heading = await screen.findByRole("heading", { name: "Approved and executed" });
  await waitFor(() => expect(document.activeElement).toBe(heading));
  const [url, init] = fetchMock.mock.calls[0]!;
  expect(url).toBe("/api/approvals/apr-pay/approve");
  expect(new Headers(init!.headers).get("X-Session-Id")).toBe("s-1");
  expect(JSON.parse(String(init!.body))).toEqual({ resolved_by: "Kim", comment: "checked" });
  expect(refresh).toHaveBeenCalledOnce();
  expect(localStorage.getItem("chillbill.reviewer")).toBe("Kim");
});

test("a name is required, and Enter does not approve", async () => {
  const fetchMock = mockFetch();
  render(<DecisionPanel approval={pay} session="s-1" />);
  await userEvent.click(screen.getByRole("button", { name: "Reject" }));
  const input = screen.getByLabelText("Your name");
  expect(document.activeElement).toBe(input);
  expect(input.getAttribute("aria-invalid")).toBe("true");
  await userEvent.type(input, "Kim{Enter}");
  expect(fetchMock).not.toHaveBeenCalled();
});

test("a double click sends one decision", async () => {
  const fetchMock = mockFetch();
  fetchMock.mockReturnValue(new Promise(() => {}));
  render(<DecisionPanel approval={pay} session="s-1" />);
  await userEvent.type(screen.getByLabelText("Your name"), "Kim");
  await userEvent.dblClick(screen.getByRole("button", { name: /Approve/ }));
  expect(fetchMock).toHaveBeenCalledOnce();
});

test("reject shows that nothing ran", async () => {
  const fetchMock = mockFetch(Response.json(resolved(pay, false)));
  await decide(pay, /Reject/);
  await screen.findByRole("heading", { name: "Rejected" });
  expect(fetchMock.mock.calls[0]![0]).toBe("/api/approvals/apr-pay/reject");
});

test("a failed execution after approval is not shown as success", async () => {
  mockFetch(Response.json(resolved(bank, true)));
  await decide(bank, /Approve/);
  await screen.findByRole("heading", { name: "Approved, but execution failed" });
  expect(screen.getByText(/vendor V-0003 is inactive/)).toBeTruthy();
});

test("a call refused at execution shows the reasons, and a lost result is not success", () => {
  const refused = resolved(pay, true);
  refused.outcome!.status = "BLOCKED";
  refused.outcome!.verdict.reasons = ["The vendor's IBAN changed."];
  const { rerender } = render(<DecisionPanel approval={refused} session="s-1" />);
  expect(screen.getByRole("heading", { name: "Approved, but not executed" })).toBeTruthy();
  expect(screen.getByText("The vendor's IBAN changed.")).toBeTruthy();
  rerender(<DecisionPanel approval={{ ...refused, outcome: null }} session="s-1" />);
  expect(screen.getByRole("heading", { name: "Approved, result unknown" })).toBeTruthy();
});

test("a conflict shows who resolved the request", async () => {
  mockFetch(failure(409, "conflict"), Response.json(resolved(pay, false, "Lee")));
  await decide(pay, /Approve/);
  await screen.findByRole("heading", { name: "Rejected" });
  expect(screen.getByRole("alert").textContent).toContain("your decision was not applied");
  expect(screen.getByText("Lee")).toBeTruthy();
});

test("a gate that is down keeps the form and says nothing was sent", async () => {
  mockFetch(failure(502, "unreachable"));
  await decide(pay, /Approve/);
  await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("Nothing was sent"));
  expect(screen.getByLabelText<HTMLInputElement>("Your name").value).toBe("Kim");
  expect(screen.getByRole<HTMLButtonElement>("button", { name: /Approve/ }).disabled).toBe(false);
});

test("an unconfirmed decision is reported as unknown, then settled from the gate", async () => {
  mockFetch(failure(504, "no_answer"), Response.json(pay));
  await decide(pay, /Approve/);
  await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("may or may not"));

  mockFetch(new TypeError("network"), Response.json(resolved(pay, true)));
  await userEvent.click(screen.getByRole("button", { name: /Approve/ }));
  await screen.findByRole("heading", { name: "Approved and executed" });
});

const alertText = () => screen.getByRole("alert").textContent ?? "";
const click = (button: RegExp) => userEvent.click(screen.getByRole("button", { name: button }));

test("a first decision that arrives late is not called 'not applied' after a retry", async () => {
  mockFetch(failure(504, "no_answer"), Response.json(pay));
  await decide(pay, /Approve/);
  await waitFor(() => expect(alertText()).toContain("may or may not"));

  // The first attempt has reached the gate by now, so the retry conflicts with it.
  mockFetch(failure(409, "conflict"), Response.json(resolved(pay, true)));
  await click(/Approve/);
  await screen.findByRole("heading", { name: "Approved and executed" });
  expect(alertText()).toContain("already resolved, possibly by your earlier attempt");
  expect(alertText()).not.toContain("not applied");
});

test("when the state cannot be read after a retry, the outcome is unknown and can be checked", async () => {
  mockFetch(failure(504, "no_answer"), failure(504, "no_answer"));
  await decide(pay, /Approve/);
  await waitFor(() => expect(alertText()).toContain("outcome of your decision is unknown"));

  mockFetch(failure(409, "conflict"), failure(502, "unreachable"));
  await click(/Approve/);
  await waitFor(() => expect(alertText()).toContain("possibly by your earlier attempt"));
  expect(alertText()).toContain("outcome of your decision is unknown");
  expect(alertText()).not.toContain("not applied");

  mockFetch(new TypeError("network"));
  await click(/Check again/);
  await waitFor(() => expect(alertText()).toMatch(/^The current state could not be read/));

  const fetchMock = mockFetch(Response.json(resolved(pay, true)));
  await click(/Check again/);
  await screen.findByRole("heading", { name: "Approved and executed" });
  expect(fetchMock.mock.calls[0]![0]).toBe("/api/approvals/apr-pay");
  expect(alertText()).toContain("possibly by your earlier attempt");
  expect(screen.queryByRole("button", { name: /Check again/ })).toBeNull();
});

test("an unreachable gate does not make an earlier unconfirmed decision certain", async () => {
  mockFetch(failure(504, "no_answer"), Response.json(pay));
  await decide(pay, /Approve/);
  await waitFor(() => expect(alertText()).toContain("may or may not"));
  mockFetch(failure(502, "unreachable"));
  await click(/Reject/);
  await waitFor(() => expect(alertText()).toContain("Nothing was sent this time"));
  expect(alertText()).toContain("earlier attempt is still unconfirmed");
  expect(alertText()).not.toContain("still pending");
});

test("an unconfirmed decision is remembered across a page reload", async () => {
  // Never answered: the page is reloaded while the decision is on its way.
  mockFetch().mockReturnValue(new Promise(() => {}));
  await decide(pay, /Approve/);
  cleanup();

  const { unmount } = render(<DecisionPanel approval={pay} session="s-1" />);
  expect(alertText()).toContain("not confirmed, so it may still arrive");
  mockFetch(failure(409, "conflict"), failure(504, "no_answer"));
  await userEvent.type(screen.getByLabelText("Your name"), "{Control>}a{/Control}Kim");
  await click(/Approve/);
  await waitFor(() => expect(alertText()).toContain("possibly by your earlier attempt"));
  unmount();

  const done = resolved(pay, true);
  const reloaded = render(<DecisionPanel approval={done} session="s-1" />);
  expect(alertText()).toContain("possibly by your earlier attempt");
  reloaded.unmount();
  // Settled, so it is not repeated. Other requests never showed it.
  render(<DecisionPanel approval={done} session="s-1" />);
  expect(alertText()).toBe("");
});

test("a confirmed decision leaves nothing behind, and other sessions are not affected", async () => {
  mockFetch(failure(504, "no_answer"), Response.json(pay));
  await decide(pay, /Approve/);
  await waitFor(() => expect(alertText()).toContain("may or may not"));
  cleanup();
  render(<DecisionPanel approval={pay} session="s-2" />);
  expect(alertText()).toBe("");
  cleanup();

  mockFetch(Response.json(resolved(pay, true)));
  render(<DecisionPanel approval={pay} session="s-1" />);
  await click(/Approve/);
  await screen.findByRole("heading", { name: "Approved and executed" });
  expect(sessionStorage).toHaveLength(0);
});

test("a plain conflict whose result cannot be read keeps its wording and can be checked", async () => {
  mockFetch(failure(409, "conflict"), failure(504, "no_answer"));
  await decide(pay, /Approve/);
  await waitFor(() => expect(alertText()).toContain("your decision was not applied"));
  expect(alertText()).toContain("Reload the page to see the result.");
  mockFetch(Response.json(resolved(pay, false, "Lee")));
  await click(/Check again/);
  await screen.findByRole("heading", { name: "Rejected" });
  expect(alertText()).toMatch(/your decision was not applied\.$/);
});

test("a name of invisible characters counts as missing", async () => {
  const fetchMock = mockFetch();
  render(<DecisionPanel approval={pay} session="s-1" />);
  await userEvent.type(screen.getByLabelText("Your name"), "\u200B\u3164");
  await click(/Approve/);
  expect(screen.getByLabelText("Your name").getAttribute("aria-invalid")).toBe("true");
  expect(fetchMock).not.toHaveBeenCalled();
});

test("numbers in free-form data are shown exactly as sent", async () => {
  const [record] = new StubSession("s", 0).audit;
  const json = JSON.stringify({
    ...record,
    call: { ...record!.call, args: { amount: "MONEY", factor: "FACTOR", lines: [{ quantity: "BIG" }] } },
    detail: { tiny: "TINY", count: 3 },
  })
    .replace('"MONEY"', "12345678901234567.80")
    .replace('"FACTOR"', "1.0")
    .replace('"BIG"', "12345678901234567891")
    .replace('"TINY"', "1e-7")
    .replace('"confidence":0.9', '"confidence":0.90');
  mockFetch(new Response(json));
  const parsed = await readGate("/audit", "s", AuditRecord);
  expect(parsed.verdict.confidence).toBe(0.9);
  render(<AuditTable records={[parsed]} badSeq={null} />);
  for (const text of ["12,345,678,901,234,567.80", "1.0", "12345678901234567891", "1e-7", "3"]) {
    expect(screen.getByText(text)).toBeTruthy();
  }
});

test("the result of a decision keeps its digits in the browser too", async () => {
  const done = JSON.stringify(resolved(pay, true)).replace('"PAY-00001"', "12345678901234567.10");
  mockFetch(new Response(done));
  await decide(pay, /Approve/);
  await screen.findByRole("heading", { name: "Approved and executed" });
  expect(screen.getByText("12345678901234567.10")).toBeTruthy();
});

test("names that exist on every JavaScript object are plain text", () => {
  render(<VerdictView verdict={{ ...pay.verdict, source: "constructor" }} />);
  expect(screen.getByText("constructor")).toBeTruthy();
  const { container } = render(<Fields data={{ rows: [{ constructor: "x" }, { a: 1 }] }} />);
  expect(container.textContent).not.toContain("function");
});

test("the audit table marks missing records", () => {
  const { audit } = new StubSession("s", 5);
  const lacking = audit.filter((record) => ![1, 4, 5].includes(record.seq));
  const { container, rerender } = render(<AuditTable records={lacking} badSeq={1} />);
  const text = (id: string) => container.querySelector(`#${id}`)?.textContent;
  expect(text("seq-1")).toContain("This record is missing from the log. Chain breaks here");
  expect(text("seq-4")).toBe("4 to 5These records are missing from the log.");
  expect(screen.getAllByText("Chain breaks here")).toHaveLength(1);

  // A log that was cut off: the gate names the position after the last record.
  rerender(<AuditTable records={audit} badSeq={9} />);
  expect(text("seq-9")).toMatch(/^9The log stops before this position.*Chain breaks here$/);
  // On an earlier page that position is simply on a later one.
  rerender(<AuditTable records={audit} badSeq={9} more />);
  expect(text("seq-9")).toBeUndefined();
  // A later page does not report the records before it.
  rerender(<AuditTable records={audit.slice(3)} badSeq={null} after={3} />);
  expect(container.textContent).not.toContain("missing");
});

test("a decision to allow is not shown as an execution, also in older logs", () => {
  const [record] = new StubSession("s", 0).audit;
  const allow: AuditRecord = { ...record!, verdict: { ...record!.verdict, decision: "ALLOW" } };
  const { container, rerender } = render(
    <AuditTable records={[{ ...allow, status: "ALLOWED" }]} badSeq={null} />,
  );
  const badges = () => [...container.querySelectorAll(".badge")].map((badge) => badge.textContent);
  expect(badges()).toContain("✓Allowed");
  expect(badges()).not.toContain("✓Executed");
  expect(container.textContent).not.toContain("older gate");
  rerender(<AuditTable records={[{ ...allow, status: "EXECUTED" }]} badSeq={null} />);
  expect(badges()).toContain("✓Allowed");
  expect(badges()).not.toContain("✓Executed");
  expect(container.textContent).toContain("Stored as EXECUTED by an older gate");
  rerender(<AuditTable records={[{ ...allow, event: "EXECUTION", status: "EXECUTED" }]} badSeq={null} />);
  expect(badges()).toContain("✓Executed");
});

test("an outcome without an execution result is unknown, not refused", () => {
  const odd = resolved(pay, true);
  odd.outcome!.status = "ALLOWED";
  render(<Outcome approval={odd} />);
  expect(screen.getByRole("heading", { name: "Approved, result unknown" })).toBeTruthy();
});

test("the audit table marks the broken record", () => {
  const state = new StubSession("s", 0);
  render(<AuditTable records={state.audit} badSeq={2} />);
  const marked = screen.getByText("Chain breaks here").closest("tr")!;
  expect(marked.id).toBe("seq-2");
  expect(screen.getByText(state.audit[2]!.hash)).toBeTruthy();
});

test("chain status covers verified, broken and unknown", () => {
  const ok = { valid: true, records: 3, first_bad_seq: null, error: null };
  const { rerender } = render(<ChainNotice chain={{ ok: true, data: ok }} />);
  expect(screen.getByText("Chain verified")).toBeTruthy();
  rerender(
    <ChainNotice chain={{ ok: true, data: { ...ok, valid: false, first_bad_seq: 9, error: "hash" } }} />,
  );
  expect(screen.getByRole("link").getAttribute("href")).toBe("/audit?after_seq=4#seq-9");
  rerender(<ChainNotice chain={{ ok: false, error: new GateError("gate_error", 502, "boom") }} />);
  expect(screen.getByText("Chain not verified")).toBeTruthy();
});

test("a failed export is reported", async () => {
  mockFetch(failure(502, "unreachable"));
  render(<ExportButtons session="s-1" />);
  await userEvent.click(screen.getByRole("button", { name: "Export PDF" }));
  await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("Export failed"));
});

test("metrics show counts, shares and honest gaps", () => {
  const metrics = parseMetrics({ decisions: { ALLOW: 3, BLOCK: 1 }, blocks_by_rule: {}, escalations_by_rule: {} });
  render(<MetricsView metrics={metrics} />);
  const table = screen.getByRole("table", { name: "Decisions by type" });
  expect(within(table).getByRole("row", { name: /Allowed 3 75.0%/ })).toBeTruthy();
  expect(screen.getByText("No rule has blocked a call in this session.")).toBeTruthy();
  expect(screen.getByText("Not reported")).toBeTruthy();
});

test("a gate outage is announced and can be retried", async () => {
  render(<GateProblem error={new GateError("unreachable", 502, "The gate is not reachable.")} />);
  expect(screen.getByRole("alert").textContent).toContain("The gate is down");
  await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
  expect(refresh).toHaveBeenCalledOnce();
});
