import Link from "next/link";
import { ApprovalTable } from "@/components/ApprovalTable";
import { AutoRefresh } from "@/components/AutoRefresh";
import { GateProblem } from "@/components/GateProblem";
import { ApprovalRequest, ApprovalStatus, list } from "@/lib/contracts";
import { load, param } from "@/lib/page";

const TABS: Record<ApprovalStatus, { label: string; empty: string }> = {
  PENDING: { label: "Pending", empty: "Nothing is waiting for a decision." },
  APPROVED: { label: "Approved", empty: "Nothing has been approved in this session." },
  REJECTED: { label: "Rejected", empty: "Nothing has been rejected in this session." },
};

export default async function Inbox({ searchParams }: PageProps<"/">) {
  const asked = param((await searchParams).status);
  const status = ApprovalStatus.values.find((value) => value === asked) ?? "PENDING";
  const approvals = await load(`/approvals?status=${status}`, list(ApprovalRequest));
  return (
    <>
      <div className="title">
        <div>
          <h1>Escalation inbox</h1>
          <p className="muted">Actions the gate held back because a person has to decide.</p>
        </div>
        {approvals.ok && <AutoRefresh />}
      </div>
      <nav className="tabs" aria-label="Request status">
        {ApprovalStatus.values.map((value) => (
          <Link
            key={value}
            href={value === "PENDING" ? "/" : `/?status=${value}`}
            aria-current={value === status ? "page" : undefined}
          >
            {TABS[value].label}
            {value === status && approvals.ok && ` (${approvals.data.length})`}
          </Link>
        ))}
      </nav>
      {!approvals.ok ? (
        <GateProblem error={approvals.error} />
      ) : approvals.data.length === 0 ? (
        <p className="empty">{TABS[status].empty}</p>
      ) : (
        <ApprovalTable approvals={approvals.data} />
      )}
    </>
  );
}
