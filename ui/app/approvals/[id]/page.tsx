import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { Badge } from "@/components/Badge";
import { DecisionPanel } from "@/components/DecisionPanel";
import { Evidence } from "@/components/Evidence";
import { Fields } from "@/components/Fields";
import { GateProblem } from "@/components/GateProblem";
import { VerdictView } from "@/components/VerdictView";
import { ApprovalRequest } from "@/lib/contracts";
import { callAmount, callTitle, formatTime, visibleText } from "@/lib/format";
import { cleanId } from "@/lib/gate";
import { load, pageSession } from "@/lib/page";

export const metadata: Metadata = { title: "Approval request" };

export default async function ApprovalPage({ params }: PageProps<"/approvals/[id]">) {
  const id = cleanId((await params).id);
  if (!id) notFound();
  const result = await load(`/approvals/${encodeURIComponent(id)}`, ApprovalRequest);
  const back = (
    <p>
      <Link href="/">Back to the inbox</Link>
    </p>
  );
  if (!result.ok) {
    if (result.error.code === "not_found") notFound();
    return (
      <>
        {back}
        <h1>Approval request</h1>
        <GateProblem error={result.error} />
      </>
    );
  }
  const approval = result.data;
  const { call, verdict, evidence } = approval;
  const session = await pageSession();
  const amount = callAmount(approval);
  return (
    <>
      {back}
      <div className="title">
        <div>
          <h1>{callTitle(call)}</h1>
          <div className="row">
            <Badge value={approval.status} />
            <Badge value={approval.effect_class} />
            {amount && <strong>{amount}</strong>}
          </div>
        </div>
      </div>
      <div className="detail">
        <div className="stack">
          <section className="card" aria-labelledby="why">
            <h2 id="why">Why the gate held this</h2>
            <VerdictView verdict={verdict} />
          </section>
          <section className="card" aria-labelledby="call">
            <h2 id="call">Proposed call</h2>
            <p className="muted">Arguments are written by the agent, not checked facts.</p>
            <p>
              <code>{visibleText(call.tool)}</code>
            </p>
            <Fields data={call.args} />
            <dl className="fields meta">
              <div>
                <dt>Agent</dt>
                <dd>{visibleText(call.agent_id)}</dd>
              </div>
              <div>
                <dt>Session</dt>
                <dd>{visibleText(call.session_id)}</dd>
              </div>
              <div>
                <dt>Requested</dt>
                <dd>{formatTime(approval.created_at)}</dd>
              </div>
              <div>
                <dt>Request ID</dt>
                <dd>{visibleText(approval.approval_id)}</dd>
              </div>
            </dl>
          </section>
          <Evidence bundle={evidence} cited={verdict.evidence_ids} />
        </div>
        <DecisionPanel
          key={`${session}/${approval.approval_id}`}
          approval={approval}
          session={session}
        />
      </div>
    </>
  );
}
