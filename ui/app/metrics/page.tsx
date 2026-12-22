import type { Metadata } from "next";
import { AutoRefresh } from "@/components/AutoRefresh";
import { GateProblem } from "@/components/GateProblem";
import { MetricsView } from "@/components/MetricsView";
import { parseMetrics } from "@/lib/metrics";
import { load } from "@/lib/page";

export const metadata: Metadata = { title: "Metrics" };

export default async function MetricsPage() {
  const metrics = await load("/metrics", parseMetrics);
  return (
    <>
      <div className="title">
        <div>
          <h1>Metrics</h1>
          <p className="muted">What the gate decided in this session.</p>
        </div>
        {metrics.ok && <AutoRefresh />}
      </div>
      {metrics.ok ? <MetricsView metrics={metrics.data} /> : <GateProblem error={metrics.error} />}
    </>
  );
}
