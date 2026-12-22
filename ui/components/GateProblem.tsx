import type { GateError } from "@/lib/errors";
import { visibleText } from "@/lib/format";
import { AutoRefresh } from "./AutoRefresh";

export function GateProblem({ error }: { error: GateError }) {
  const down = error.code === "unreachable" || error.code === "no_answer";
  return (
    <div className="notice critical" role="alert">
      <h2>{down ? "The gate is down" : "This could not be loaded"}</h2>
      <p>
        {visibleText(error.message)}
        {down && " This page retries by itself."}
      </p>
      <AutoRefresh />
    </div>
  );
}
