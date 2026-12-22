import type { ApprovalStatus, EffectClass, GateResult, Verdict } from "@/lib/contracts";

type Tone = "good" | "warning" | "critical" | "neutral";
type Label =
  | EffectClass
  | ApprovalStatus
  | GateResult["status"]
  | Verdict["decision"];

const LABELS: Record<Label, [Tone, string]> = {
  READ: ["neutral", "Read"],
  REVERSIBLE: ["neutral", "Reversible"],
  COMPENSATABLE: ["neutral", "Can be compensated"],
  IRREVERSIBLE: ["critical", "Irreversible"],
  PENDING: ["warning", "Pending"],
  APPROVED: ["good", "Approved"],
  REJECTED: ["critical", "Rejected"],
  ALLOWED: ["good", "Allowed"],
  EXECUTED: ["good", "Executed"],
  BLOCKED: ["critical", "Blocked"],
  PENDING_APPROVAL: ["warning", "Waiting for approval"],
  FAILED: ["critical", "Failed"],
  ALLOW: ["good", "Allow"],
  BLOCK: ["critical", "Block"],
  ESCALATE: ["warning", "Escalate"],
};

const ICONS: Record<Tone, string> = { good: "✓", warning: "!", critical: "✕", neutral: "" };

export function Badge({ value }: { value: Label }) {
  const [tone, text] = LABELS[value];
  return (
    <span className={`badge ${tone}`}>
      {ICONS[tone] && <span aria-hidden="true">{ICONS[tone]}</span>}
      {text}
    </span>
  );
}
