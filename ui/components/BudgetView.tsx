import { BUDGET_USED_UP, type Budget } from "@/lib/public";

const usd = (value: number, digits: number) => `$${value.toFixed(digits)}`;

/** Use of the daily LLM budget. It covers all sessions, unlike the rest of the page. */
export function BudgetView({ budget }: { budget: Budget }) {
  const { calls, call_cap: callCap, cost_usd: cost, cost_cap_usd: costCap } = budget;
  return (
    <>
      {budget.exhausted && <p className="notice critical">{BUDGET_USED_UP}</p>}
      <div className="tiles">
        <div className="card tile">
          <div className="muted">LLM calls today, all sessions</div>
          <div className="value">{calls.toLocaleString("en-US")}</div>
          <div className="muted">
            {callCap === null ? "No cap on calls" : `of ${callCap.toLocaleString("en-US")} allowed`}
          </div>
        </div>
        <div className="card tile">
          <div className="muted">LLM cost today, all sessions</div>
          <div className="value">{usd(cost, 4)}</div>
          <div className="muted">{costCap === null ? "No cap on cost" : `of ${usd(costCap, 2)} allowed`}</div>
        </div>
      </div>
    </>
  );
}
