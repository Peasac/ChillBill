import type { Metadata } from "next";
import { AutoRefresh } from "@/components/AutoRefresh";
import { GateProblem } from "@/components/GateProblem";
import { BudgetView } from "@/components/BudgetView";
import { MetricsView } from "@/components/MetricsView";
import { parseMetrics } from "@/lib/metrics";
import { Budget } from "@/lib/public";
import { load } from "@/lib/page";

export const metadata: Metadata = { title: "Metrics" };

export default async function MetricsPage() {
  // A gate without a daily budget has no such page, and then there is nothing to show.
  const [metrics, budget] = await Promise.all([load("/metrics", parseMetrics), load("/budget", Budget)]);
  return (
    <>
      <div className="title">
        <div>
          <h1>Metrics</h1>
          <p className="muted">What the gate decided in this session.</p>
        </div>
        {metrics.ok && <AutoRefresh />}
      </div>
      {budget.ok && <BudgetView budget={budget.data} />}
      {metrics.ok ? <MetricsView metrics={metrics.data} /> : <GateProblem error={metrics.error} />}
    </>
  );
}
