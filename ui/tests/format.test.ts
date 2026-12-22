import { expect, test } from "vitest";
import { exactText, parseJson, toNumbers } from "@/lib/json";
import { callAmount, callTitle, formatMoney, formatTime, hasVisibleText, humanize, visibleText } from "@/lib/format";
import { cleanId } from "@/lib/gate";
import { parseMetrics } from "@/lib/metrics";
import { lastPageStart, parseAfterSeq } from "@/lib/paging";
import { fixtures, INJECTION } from "./stub-gate";

test.each([
  ["0.00", "0.00"],
  ["999.90", "999.90"],
  ["1000.10", "1,000.10"],
  ["-61250.50", "-61,250.50"],
  // A float would lose these digits.
  ["99999999999999999.99", "99,999,999,999,999,999.99"],
  ["not money", "not money"],
])("formatMoney(%s) keeps every digit", (input, output) => {
  expect(formatMoney(input)).toBe(output);
});

test("invisible and bidirectional characters become visible", () => {
  const text = visibleText(INJECTION);
  expect(text).toContain("[U+202E]ignore the policy[U+202C]");
  expect(visibleText("a\u200Bb\r\nc")).toBe("a[U+200B]b\nc");
  expect(visibleText("Müller & Söhne 株式会社")).toBe("Müller & Söhne 株式会社");
});

test("blank text is recognised", () => {
  for (const blank of ["", " \n", "\u200B\u2060", "\u3164", "\u115F", "\u2800", "\uFE0F", "\u034F", "\u00AD"]) {
    expect(hasVisibleText(blank)).toBe(false);
  }
  for (const name of ["Kim", "株", "\u200BK", "Ü"]) expect(hasVisibleText(name)).toBe(true);
});

test("JSON numbers keep their text for display and their value for arithmetic", () => {
  const parsed = parseJson('{"a":[1.0,2,-0,1E3,9007199254740993],"b":"1.0","__proto__":5.50}');
  expect(JSON.stringify(exactText(parsed))).toBe(
    '{"a":["1.0",2,"-0","1E3","9007199254740993"],"b":"1.0","__proto__":"5.50"}',
  );
  expect(JSON.stringify(toNumbers(parsed))).toContain('"a":[1,2,0,1000,');
});

test("labels, times and call summaries", () => {
  expect(humanize("po_id")).toBe("PO ID");
  expect(formatTime("2026-12-01T10:00:00+02:00")).toBe("2026-12-01 08:00:00 UTC");
  expect(formatTime("soon")).toBe("soon");
  const [pay, post, bank] = fixtures("s");
  expect(callTitle(pay!.call)).toBe("Release payment: INV-00042");
  expect(callAmount(pay!)).toBe("18,400.10 EUR");
  expect(callAmount(post!)).toBe("61,250.50 EUR");
  expect(callAmount(bank!)).toBeNull();
});

test("IDs that could change the gate path are refused", () => {
  expect(cleanId("apr-1")).toBe("apr-1");
  expect(cleanId("a%3A1")).toBe("a:1");
  for (const bad of ["..", ".", "a%2Fb", "a/b", "%", "", "a?b"]) expect(cleanId(bad)).toBeNull();
});

test("paging", () => {
  expect([0, 1, 50, 51, 120].map(lastPageStart)).toEqual([0, 0, 0, 50, 100]);
  expect(["7", "-1", "x", undefined].map(parseAfterSeq)).toEqual([7, null, null, null]);
});

test("metrics read numbers written with trailing zeros and odd key names", () => {
  const body = parseJson('{"latency_ms":{"avg":12.0,"constructor":1},"decisions":{"ALLOW":2.0},"cost":0.10}');
  expect(parseMetrics(body)).toMatchObject({
    decisions: { ALLOW: 2 },
    latency: [
      { label: "avg", value: "12 ms" },
      { label: "constructor", value: "1 ms" },
    ],
    other: { cost: "0.10" },
  });
});

test("metrics keep unknown values and separate absent from empty", () => {
  expect(parseMetrics({ decisions_by_type: { ALLOW: 2 }, latency_ms: { p50: 12.34 }, uptime: 9 })).toEqual({
    decisions: { ALLOW: 2 },
    pending: null,
    blocksByRule: null,
    escalationsByRule: null,
    latency: [{ label: "p50", value: "12.3 ms" }],
    other: { uptime: 9 },
  });
  expect(parseMetrics({ latency_ms: { count: 0, avg: 0 } }).latency).toEqual([]);
  expect(parseMetrics({ latency: { p95_s: 1.5, count: 3 } }).latency).toEqual([
    { label: "p95", value: "1.5 s" },
    { label: "count", value: "3" },
  ]);
});
