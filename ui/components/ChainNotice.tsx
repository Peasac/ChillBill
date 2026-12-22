import Link from "next/link";
import type { ChainStatus } from "@/lib/contracts";
import { visibleText } from "@/lib/format";
import type { Result } from "@/lib/page";

export function ChainNotice({ chain }: { chain: Result<ChainStatus> }) {
  if (!chain.ok) {
    return (
      <div className="notice warning" role="alert">
        <h2>Chain not verified</h2>
        <p>{visibleText(chain.error.message)}</p>
      </div>
    );
  }
  const { valid, records, first_bad_seq: bad, error } = chain.data;
  if (valid) {
    return (
      <div className="notice good">
        <h2>Chain verified</h2>
        <p>
          {records === 0
            ? "The log has no records yet."
            : `${records} ${records === 1 ? "record" : "records"} checked. Every hash matches.`}
        </p>
      </div>
    );
  }
  return (
    <div className="notice critical" role="alert">
      <h2>Chain broken</h2>
      <p>
        The log was changed after it was written
        {bad !== null && (
          <>
            , first seen at{" "}
            <Link href={`/audit?after_seq=${Math.max(0, bad - 5)}#seq-${bad}`}>position {bad}</Link>
          </>
        )}
        . Do not rely on records from that point on.
      </p>
      {error && <p className="error-text">{visibleText(error)}</p>}
    </div>
  );
}
