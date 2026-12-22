import type { Metadata } from "next";
import Link from "next/link";
import { AuditTable } from "@/components/AuditTable";
import { ChainNotice } from "@/components/ChainNotice";
import { ExportButtons } from "@/components/ExportButtons";
import { GateProblem } from "@/components/GateProblem";
import { AuditRecord, ChainStatus, DEFAULT_SESSION, list } from "@/lib/contracts";
import { findGaps } from "@/lib/gaps";
import { load, pageSession, param } from "@/lib/page";
import { lastPageStart, PAGE_SIZE, parseAfterSeq } from "@/lib/paging";

export const metadata: Metadata = { title: "Audit log" };

function PageLink({ to, children }: { to: number | null; children: string }) {
  return to === null ? (
    <span className="muted">{children}</span>
  ) : (
    <Link href={`/audit?after_seq=${to}`}>{children}</Link>
  );
}

export default async function AuditPage({ searchParams }: PageProps<"/audit">) {
  const chain = await load("/audit/verify", ChainStatus);
  const total = chain.ok ? chain.data.records : 0;
  const latest = lastPageStart(total);
  const after = parseAfterSeq(param((await searchParams).after_seq)) ?? latest;
  // One extra record tells whether there is a next page.
  const page = await load(`/audit?after_seq=${after}&limit=${PAGE_SIZE + 1}`, list(AuditRecord));
  const title = (
    <div>
      <h1>Audit log</h1>
      <p className="muted">Every decision and execution, chained by hash so changes show.</p>
    </div>
  );
  // A damaged record can make the list unreadable. Chain status and export matter most then.
  const exports = <ExportButtons session={await pageSession().catch(() => DEFAULT_SESSION)} />;
  if (!page.ok) {
    return (
      <>
        <div className="title">
          {title}
          {chain.ok && exports}
        </div>
        {chain.ok && <ChainNotice chain={chain} />}
        <GateProblem error={page.error} />
      </>
    );
  }
  const records = page.data.slice(0, PAGE_SIZE);
  const last = records.at(-1);
  const more = page.data.length > PAGE_SIZE;
  const part = { records, badSeq: chain.ok ? chain.data.first_bad_seq : null, after, more };
  return (
    <>
      <div className="title">
        {title}
        {exports}
      </div>
      <ChainNotice chain={chain} />
      {records.length === 0 && findGaps(part).length === 0 ? (
        <p className="empty">
          {after > 0 ? "There are no records on this page." : "The audit log is empty."}
        </p>
      ) : (
        <AuditTable {...part} />
      )}
      {(after > 0 || more) && (
        <nav className="pager" aria-label="Audit log pages">
          <PageLink to={after > 0 ? 0 : null}>First</PageLink>
          <PageLink to={after > 0 ? Math.max(0, after - PAGE_SIZE) : null}>Previous</PageLink>
          {last && (
            <span>
              Records {records[0]?.seq} to {last.seq}
              {chain.ok && ` of ${total}`}
            </span>
          )}
          <PageLink to={more && last ? last.seq : null}>Next</PageLink>
          <PageLink to={more && chain.ok ? latest : null}>Latest</PageLink>
        </nav>
      )}
    </>
  );
}
