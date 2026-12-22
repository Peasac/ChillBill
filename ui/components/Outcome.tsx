import type { ApprovalRequest } from "@/lib/contracts";
import { formatTime, visibleText } from "@/lib/format";
import { Fields } from "./Fields";

function headline({ status, outcome }: ApprovalRequest): [tone: string, title: string, note: string] {
  if (status === "REJECTED") return ["", "Rejected", "The call was not executed."];
  switch (outcome?.status) {
    case "EXECUTED":
      return ["good", "Approved and executed", "The ERP accepted the call."];
    case "FAILED":
      return [
        "critical",
        "Approved, but execution failed",
        "The request is closed. Check the ERP before anyone repeats this action.",
      ];
    case "BLOCKED":
      return ["critical", "Approved, but not executed", "The gate refused to run the call."];
    default:
      return [
        "warning",
        "Approved, result unknown",
        "The gate has no execution result yet. The call may still be running or may have been " +
          "interrupted, so check the audit log and the ERP.",
      ];
  }
}

/** How a resolved request ended. */
export function Outcome({ approval }: { approval: ApprovalRequest }) {
  const [tone, title, note] = headline(approval);
  const { outcome } = approval;
  return (
    <>
      <div className={`notice ${tone}`}>
        <h2 tabIndex={-1}>{title}</h2>
        <p>{note}</p>
        {outcome?.status === "BLOCKED" && outcome.verdict.reasons.length > 0 && (
          <ul>
            {outcome.verdict.reasons.map((reason) => (
              <li key={reason}>{visibleText(reason)}</li>
            ))}
          </ul>
        )}
        {outcome?.error && <p className="error-text">{visibleText(outcome.error)}</p>}
      </div>
      <dl className="fields">
        <div>
          <dt>Reviewer</dt>
          <dd>{approval.resolved_by ? visibleText(approval.resolved_by) : "not recorded"}</dd>
        </div>
        <div>
          <dt>Time</dt>
          <dd>{approval.resolved_at ? formatTime(approval.resolved_at) : "not recorded"}</dd>
        </div>
        <div className="wide">
          <dt>Comment</dt>
          <dd>
            {approval.comment ? visibleText(approval.comment) : <span className="muted">none</span>}
          </dd>
        </div>
      </dl>
      {outcome?.result && (
        <details>
          <summary>ERP response</summary>
          <Fields data={outcome.result} />
        </details>
      )}
    </>
  );
}
