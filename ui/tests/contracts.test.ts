import { readFileSync } from "node:fs";
import { join } from "node:path";
import { expect, test } from "vitest";
import * as contracts from "@/lib/contracts";
import { fixtures } from "./stub-gate";

const source = readFileSync(
  join(import.meta.dirname, "..", "..", "shared", "contracts.py"),
  "utf8",
).replaceAll("\r\n", "\n");

function classBody(python: string, name: string): string {
  const body = new RegExp(`^class ${name}\\(.*?\\):\\n([\\s\\S]*?)(?=^\\S|$(?![\\s\\S]))`, "m").exec(python)?.[1];
  if (!body) throw new Error(`${name} is not in shared/contracts.py`);
  return body.replace(/"""[\s\S]*?"""/g, "");
}

/** `name: annotation` of every field, exactly as written in Python. */
function fields(python: string, name: string): string[] {
  const found = classBody(python, name).matchAll(/^ {4}(\w+) *: *(.+?)(?: = .*)?$/gm);
  return [...found].map((match) => `${match[1]}: ${match[2]}`);
}

/** Every enum value as a Python literal, so that no spelling is skipped. */
function values(python: string, name: string): string[] {
  return [...classBody(python, name).matchAll(/^ {4}\w+ = (.+)$/gm)].map((match) => match[1]!);
}

function constant(python: string, name: string): string[] {
  return [new RegExp(`^${name} = (.+)$`, "m").exec(python)?.[1] ?? "not defined"];
}

const OBJECTS = [
  "ToolCall",
  "EvidenceItem",
  "EvidenceBundle",
  "Verdict",
  "GateResult",
  "ApprovalRequest",
  "ApprovalAction",
  "AuditRecord",
  "ChainStatus",
] as const;
const ENUMS = ["EffectClass", "Decision", "GateStatus", "ApprovalStatus", "AuditEvent"] as const;
const CONSTANTS = ["SESSION_HEADER", "DEFAULT_SESSION"] as const;

/** [name, what the mirror says, what Python says] */
function compare(python: string): [string, string[], string[]][] {
  return [
    ...OBJECTS.map((name): [string, string[], string[]] => [
      name,
      Object.entries(contracts[name].shape).map(([key, check]) => `${key}: ${check.python}`),
      fields(python, name),
    ]),
    ...ENUMS.map((name): [string, string[], string[]] => [
      name,
      contracts[name].values.map((value) => JSON.stringify(value)),
      values(python, name),
    ]),
    ...CONSTANTS.map((name): [string, string[], string[]] => [
      name,
      [JSON.stringify(contracts[name])],
      constant(python, name),
    ]),
  ];
}

test.each(compare(source))("%s matches shared/contracts.py", (_name, mirror, python) => {
  expect(python.length).toBeGreaterThan(0);
  expect(mirror.toSorted()).toEqual(python.toSorted());
});

test("every mirrored object and enum is compared", () => {
  const mirrored = Object.entries(contracts)
    .filter(([, value]) => typeof value === "function" && ("shape" in value || "values" in value))
    .map(([name]) => name);
  expect(mirrored.toSorted()).toEqual([...OBJECTS, ...ENUMS].toSorted());
});

test.each([
  ["a type", "ChainStatus", "    records: int\n", "    records: str\n"],
  ["nullability", "AuditRecord", "    actor: str =", "    actor: str | None ="],
  ["an item type", "Verdict", "    rule_ids: list[str]", "    rule_ids: list[int]"],
  ["a new action field", "ApprovalAction", "    resolved_by: str", "    token: str\n    resolved_by: str"],
  ["a constrained field", "ToolCall", "    tool: str\n", "    tool: str\n    x: Annotated[str, Field(min_length=1)] = 'a'\n"],
  ["an unusual enum value", "Decision", '    BLOCK = "BLOCK"\n', '    BLOCK = "BLOCK"\n    ASK = "ASK-A HUMAN"\n'],
  ["the header", "SESSION_HEADER", 'SESSION_HEADER = "X-Session-Id"', 'SESSION_HEADER = "X-Session"'],
  ["the default session", "DEFAULT_SESSION", 'DEFAULT_SESSION = "default"', 'DEFAULT_SESSION = "main"'],
])("a change of %s is noticed", (_what, name, before, after) => {
  const start = Math.max(0, source.indexOf(`class ${name}(`));
  const changed = source.slice(0, start) + source.slice(start).replace(before, after);
  expect(changed).not.toBe(source);
  const drifted = compare(changed).filter(
    ([, mirror, python]) => mirror.toSorted().join("\n") !== python.toSorted().join("\n"),
  );
  expect(drifted.map(([drift]) => drift)).toEqual([name]);
});

test("valid responses parse unchanged, and errors name the bad field", () => {
  const all = fixtures("s");
  expect(contracts.list(contracts.ApprovalRequest)(all)).toEqual(all);
  const broken = { ...all[0], effect_class: "MAYBE" };
  expect(() => contracts.ApprovalRequest(broken)).toThrow(/^effect_class: expected READ/);
});
