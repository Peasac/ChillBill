import { Fragment } from "react";
import type { AuditRecord } from "@/lib/contracts";
import { callTitle, formatTime, humanize, visibleText } from "@/lib/format";
import { findGaps, type AuditPart, type Gap } from "@/lib/gaps";
import { Badge } from "./Badge";
import { Fields } from "./Fields";
import { VerdictView } from "./VerdictView";

/**
 * Gates before `ALLOWED` existed stored EXECUTED on the DECISION record of an allowed call,
 * although nothing had run yet.
 */
function GateStatus({ record }: { record: AuditRecord }) {
  if (record.event !== "DECISION" || record.status !== "EXECUTED") {
    return <Badge value={record.status} />;
  }
  return (
    <>
      <Badge value="ALLOWED" />{" "}
      <span className="muted">
        Stored as EXECUTED by an older gate. The execution record holds the outcome.
      </span>
    </>
  );
}

function Details({ record }: { record: AuditRecord }) {
  return (
    <details>
      <summary>
        Details<span className="sr-only"> of record {record.seq}</span>
      </summary>
      <div className="stack">
        <section>
          <h3>Verdict</h3>
          <VerdictView verdict={record.verdict} />
        </section>
        <section>
          <h3>Arguments</h3>
          <Fields data={record.call.args} />
        </section>
        {Object.keys(record.detail).length > 0 && (
          <section>
            <h3>Event detail</h3>
            <Fields data={record.detail} />
          </section>
        )}
        <section>
          <h3>Record</h3>
          <dl className="fields">
            <div className="wide">
              <dt>Gate status</dt>
              <dd>
                <GateStatus record={record} />
              </dd>
            </div>
            <div className="wide">
              <dt>Hash</dt>
              <dd>
                <code>{visibleText(record.hash)}</code>
              </dd>
            </div>
            <div className="wide">
              <dt>Previous hash</dt>
              <dd>
                <code>{visibleText(record.prev_hash)}</code>
              </dd>
            </div>
            <div className="wide">
              <dt>Call ID</dt>
              <dd>
                <code>{visibleText(record.call.call_id)}</code>
              </dd>
            </div>
          </dl>
        </section>
      </div>
    </details>
  );
}

function BreakMark() {
  return <strong className="error-text"> Chain breaks here</strong>;
}

/** Stands where records should be. It carries the anchor that the chain notice links to. */
function GapRow({ gap, badSeq }: { gap: Gap; badSeq: number | null }) {
  const { from, to } = gap;
  return (
    <tr id={`seq-${from}`} className="bad">
      <th scope="row" className="right nowrap">
        {to === null || to === from ? from : `${from} to ${to}`}
      </th>
      <td colSpan={6}>
        {to === null
          ? "The log stops before this position, but the gate expected it to end elsewhere."
          : to === from
            ? "This record is missing from the log."
            : "These records are missing from the log."}
        {from === badSeq && <BreakMark />}
      </td>
    </tr>
  );
}

interface AuditTableProps extends AuditPart {
  badSeq: number | null;
}

/** The result column shows what was decided, or for an execution what happened. */
export function AuditTable({ records, badSeq, after = 0, more = false }: AuditTableProps) {
  const gaps = findGaps({ records, badSeq, after, more });
  const end = gaps.find((gap) => gap.before === null);
  return (
    <div className="scroll">
      <table className="audit">
        <thead>
          <tr>
            <th scope="col" className="right">
              No.
            </th>
            <th scope="col">Time</th>
            <th scope="col">Event</th>
            <th scope="col">Action</th>
            <th scope="col">Effect</th>
            <th scope="col">Result</th>
            <th scope="col">Actor</th>
          </tr>
        </thead>
        <tbody>
          {records.map((record) => (
            <Fragment key={record.seq}>
              {gaps
                .filter((gap) => gap.before === record.seq)
                .map((gap) => (
                  <GapRow key={gap.from} gap={gap} badSeq={badSeq} />
                ))}
              <tr id={`seq-${record.seq}`} className={record.seq === badSeq ? "bad" : undefined}>
                <th scope="row" className="right">
                  {record.seq}
                </th>
                <td className="nowrap">{formatTime(record.timestamp)}</td>
                <td>
                  {humanize(record.event.toLowerCase())}
                  {record.seq === badSeq && <BreakMark />}
                </td>
                <td>{callTitle(record.call)}</td>
                <td>
                  <Badge value={record.effect_class} />
                </td>
                <td>
                  <Badge
                    value={record.event === "EXECUTION" ? record.status : record.verdict.decision}
                  />
                </td>
                <td>{visibleText(record.actor)}</td>
              </tr>
              <tr className="details-row">
                <td colSpan={7}>
                  <Details record={record} />
                </td>
              </tr>
            </Fragment>
          ))}
          {end && <GapRow gap={end} badSeq={badSeq} />}
        </tbody>
      </table>
    </div>
  );
}
