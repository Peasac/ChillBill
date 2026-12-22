/** Answers of the gate's public service (`gate/public/app.py`), and its refusals in words. */
import { boolean, dict, float, int, list, nullable, object, string, type Infer } from "./contracts";

export const Budget = object("Budget", {
  day: string,
  calls: int,
  call_cap: nullable(int),
  cost_usd: float,
  cost_cap_usd: nullable(float),
  exhausted: boolean,
});
export type Budget = Infer<typeof Budget>;

export const NewSandbox = object("NewSandbox", { session_id: string, expires_at: int });

const Step = object("Step", {
  tool: string,
  args: dict,
  status: string,
  reasons: list(string),
  approval_id: nullable(string),
});
export type Step = Infer<typeof Step>;

const DemoRun = object("DemoRun", {
  example: string,
  state: string,
  model_calls: int,
  steps: list(Step),
  message: nullable(string),
  problem: nullable(string),
  after_seq: int,
});
export type DemoRun = Infer<typeof DemoRun>;

export const DemoState = object("DemoState", {
  examples: list(object("Example", { id: string, title: string, description: string, prompt: string })),
  run: nullable(DemoRun),
  budget_exhausted: boolean,
});
export type DemoState = Infer<typeof DemoState>;

export const BUDGET_USED_UP =
  "Today's budget for the language model is used up. No calls are sent to it until 00:00 UTC, " +
  "and the gate holds every write that the model would have reviewed.";

const PROBLEMS = new Map([
  ["wrong_password", "The password is wrong."],
  ["login_limited", "Too many login attempts. Wait 15 minutes and try again."],
  ["login_required", "Log in, or start a sandbox."],
  ["sandbox_ended", "Your sandbox has ended and its data is deleted. You can start a new one."],
  ["sandbox_full", "Every sandbox is in use. Please try again in a few minutes."],
  ["sandbox_failed", "The sandbox could not be started. Please try again."],
  ["rate_limited", "Too many requests from your address. Please try again later."],
  ["running", "A demo is already running. Wait until it has finished."],
  ["demo_busy", "Other visitors are running the demo right now. Try again in a minute."],
  ["budget", BUDGET_USED_UP],
  ["unreachable", "The gate is not reachable. Please try again later."],
]);

/** Text for the code in `?problem=`, or null without one. */
export function problemText(code: string | undefined): string | null {
  if (!code) return null;
  return PROBLEMS.get(code) ?? "That did not work. Please try again.";
}
