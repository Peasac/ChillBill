import type { Metadata } from "next";
import { redirect } from "next/navigation";
import { AuditTable } from "@/components/AuditTable";
import { AutoRefresh } from "@/components/AutoRefresh";
import { DemoSteps } from "@/components/DemoSteps";
import { GateProblem } from "@/components/GateProblem";
import { AuditRecord, list } from "@/lib/contracts";
import { visibleText } from "@/lib/format";
import { load, pageAccess, pageSession, param } from "@/lib/page";
import { BUDGET_USED_UP, DemoState, problemText } from "@/lib/public";

export const metadata: Metadata = { title: "Demo" };

export default async function DemoPage({ searchParams }: PageProps<"/demo">) {
  await pageSession();
  if ((await pageAccess()).via !== "sandbox") redirect("/");
  const problem = problemText(param((await searchParams).problem));
  const demo = await load("/demo", DemoState);
  const title = (
    <div>
      <h1>Demo</h1>
      <p className="muted">An AI clerk handles a request. The gate checks everything it wants to write.</p>
    </div>
  );
  if (!demo.ok) {
    return (
      <>
        <div className="title">{title}</div>
        <GateProblem error={demo.error} />
      </>
    );
  }
  const { examples, run, budget_exhausted: exhausted } = demo.data;
  const running = run?.state === "running";
  const audit = run && (await load(`/audit?after_seq=${run.after_seq}&limit=100`, list(AuditRecord)));
  return (
    <>
      <div className="title">
        {title}
        {running && <AutoRefresh seconds={2} />}
      </div>
      {problem && (
        <p className="notice warning" role="alert">
          {problem}
        </p>
      )}
      {exhausted && <p className="notice critical">{BUDGET_USED_UP}</p>}
      <div className="tiles">
        {examples.map((example) => (
          <form key={example.id} method="post" action="/api/demo" className="card">
            <h2>{example.title}</h2>
            <p className="muted">{example.description}</p>
            <p>“{visibleText(example.prompt)}”</p>
            <button type="submit" name="example" value={example.id} disabled={running || exhausted}>
              Run demo task
            </button>
          </form>
        ))}
      </div>
      {run && (
        <DemoSteps run={run} title={examples.find(({ id }) => id === run.example)?.title ?? run.example} />
      )}
      {audit && (
        <section>
          <h2>Audit records of this run</h2>
          {!audit.ok ? (
            <GateProblem error={audit.error} />
          ) : audit.data.length === 0 ? (
            <p className="empty">The gate has not decided anything yet.</p>
          ) : (
            <AuditTable records={audit.data} badSeq={null} after={run.after_seq} />
          )}
        </section>
      )}
    </>
  );
}
