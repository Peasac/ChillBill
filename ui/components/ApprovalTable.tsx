import Link from "next/link";
import type { ApprovalRequest } from "@/lib/contracts";
import { callAmount, callTitle, formatTime, visibleText } from "@/lib/format";
import { Badge } from "./Badge";

const at = (value: string | null) => Date.parse(value ?? "") || 0;

/** Longest-waiting first while pending, most recently resolved first afterwards. */
export function sortApprovals(approvals: ApprovalRequest[]): ApprovalRequest[] {
  return approvals.toSorted((a, b) =>
    a.status === "PENDING" && b.status === "PENDING"
      ? at(a.created_at) - at(b.created_at)
      : at(b.resolved_at) - at(a.resolved_at),
  );
}

export function ApprovalTable({ approvals }: { approvals: ApprovalRequest[] }) {
  return (
    <div className="scroll">
      <table>
        <thead>
          <tr>
            <th scope="col">Proposed action</th>
            <th scope="col" className="right">
              Amount
            </th>
            <th scope="col">Why it is held</th>
            <th scope="col">Effect</th>
            <th scope="col">Agent</th>
            <th scope="col">Requested</th>
          </tr>
        </thead>
        <tbody>
          {sortApprovals(approvals).map((approval) => {
            const { reasons } = approval.verdict;
            const failed = approval.outcome !== null && approval.outcome.status !== "EXECUTED";
            return (
              <tr key={approval.approval_id}>
                <th scope="row">
                  <Link href={`/approvals/${encodeURIComponent(approval.approval_id)}`}>
                    {callTitle(approval.call)}
                  </Link>
                  {failed && approval.outcome && <Badge value={approval.outcome.status} />}
                </th>
                <td className="right">{callAmount(approval) ?? ""}</td>
                <td>
                  {visibleText(reasons[0] ?? "No reason given")}
                  {reasons.length > 1 && (
                    <span className="muted"> and {reasons.length - 1} more</span>
                  )}
                </td>
                <td>
                  <Badge value={approval.effect_class} />
                </td>
                <td>{visibleText(approval.call.agent_id)}</td>
                <td className="nowrap">{formatTime(approval.created_at)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
