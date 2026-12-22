import Link from "next/link";
import type { Dict } from "@/lib/contracts";
import { humanize, visibleText } from "@/lib/format";
import type { Metrics } from "@/lib/metrics";
import { BarTable, type Bar } from "./BarTable";
import { Fields } from "./Fields";

const DECISIONS: [key: string, label: string][] = [
  ["ALLOW", "Allowed"],
  ["ESCALATE", "Escalated"],
  ["BLOCK", "Blocked"],
];

/** Fixed order for the known decisions, then anything else the gate counts. */
function decisionBars(counts: Dict): Bar[] {
  const known = DECISIONS.map(([key, label]) => ({ label, value: Number(counts[key] ?? 0) }));
  const extra = Object.entries(counts)
    .filter(([key]) => !DECISIONS.some(([name]) => name === key))
    .map(([label, value]) => ({ label, value: Number(value) }));
  return [...known, ...extra];
}

function ruleBars(counts: Dict): Bar[] {
  return Object.entries(counts)
    .map(([label, value]) => ({ label, value: Number(value) }))
    .toSorted((a, b) => b.value - a.value || a.label.localeCompare(b.label));
}

interface ChartProps {
  title: string;
  unit: string;
  bars: Bar[] | null;
  empty: string;
  /** Only for parts of a whole. Several rules can fire on one call, so rules have no share. */
  share?: boolean;
}

function Chart({ title, unit, bars, empty, share = false }: ChartProps) {
  return (
    <section className="card">
      <h2>{title}</h2>
      {bars === null ? (
        <p className="muted">The gate did not report this.</p>
      ) : bars.some((bar) => bar.value > 0) ? (
        <BarTable title={title} unit={unit} bars={bars} share={share} />
      ) : (
        <p className="muted">{empty}</p>
      )}
    </section>
  );
}

export function MetricsView({ metrics }: { metrics: Metrics }) {
  const { decisions, pending, blocksByRule, escalationsByRule, latency, other } = metrics;
  const bars = decisions && decisionBars(decisions);
  return (
    <>
      <div className="tiles">
        <div className="card tile">
          <div className="muted">Pending approvals</div>
          <div className="value">{pending === null ? "Not reported" : pending.toLocaleString("en-US")}</div>
          <Link href="/">Open the inbox</Link>
        </div>
        <div className="card tile">
          <div className="muted">Decisions in total</div>
          <div className="value">
            {bars === null
              ? "Not reported"
              : bars.reduce((sum, bar) => sum + bar.value, 0).toLocaleString("en-US")}
          </div>
        </div>
      </div>
      <div className="charts">
        <Chart
          title="Decisions by type"
          unit="Decision"
          bars={bars}
          share
          empty="The gate has made no decisions in this session."
        />
        <Chart
          title="Blocks by rule"
          unit="Rule"
          bars={blocksByRule && ruleBars(blocksByRule)}
          empty="No rule has blocked a call in this session."
        />
        <Chart
          title="Escalations by rule"
          unit="Rule"
          bars={escalationsByRule && ruleBars(escalationsByRule)}
          empty="No rule has escalated a call in this session."
        />
        <section className="card">
          <h2>Gate latency</h2>
          {latency === null ? (
            <p className="muted">The gate did not report this.</p>
          ) : latency.length === 0 ? (
            <p className="muted">No calls have been timed in this session.</p>
          ) : (
            <dl className="fields">
              {latency.map(({ label, value }) => (
                <div key={label}>
                  <dt>{humanize(visibleText(label))}</dt>
                  <dd className="num">{visibleText(value)}</dd>
                </div>
              ))}
            </dl>
          )}
        </section>
        {Object.keys(other).length > 0 && (
          <section className="card full">
            <h2>Other values</h2>
            <Fields data={other} />
          </section>
        )}
      </div>
    </>
  );
}
