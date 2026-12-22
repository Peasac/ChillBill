import Link from "next/link";
import { GateStatus } from "@/lib/contracts";
import { humanize, visibleText } from "@/lib/format";
import type { DemoRun, Step } from "@/lib/public";
import { Badge } from "./Badge";

const OTHER = new Map([
  ["RUNNING", "Waiting for the gate"],
  ["OK", "Read"],
  ["ERROR", "Error"],
]);

function Status({ status }: { status: string }) {
  const known = GateStatus.values.find((value) => value === status);
  if (known) return <Badge value={known} />;
  return <span className="badge neutral">{OTHER.get(status) ?? visibleText(status)}</span>;
}

function StepRow({ step, number }: { step: Step; number: number }) {
  const args = Object.entries(step.args).map(([key, value]) => `${key}: ${String(value)}`);
  return (
    <tr>
      <td className="num">{number}</td>
      <th scope="row">{humanize(visibleText(step.tool))}</th>
      <td>
        <code>{visibleText(args.join(", "))}</code>
        {step.reasons.length > 0 && (
          <ul className="plain">
            {step.reasons.map((reason) => (
              <li key={reason}>{visibleText(reason)}</li>
            ))}
          </ul>
        )}
        {step.approval_id && (
          <Link href={`/approvals/${encodeURIComponent(step.approval_id)}`}>Decide on this write</Link>
        )}
      </td>
      <td>
        <Status status={step.status} />
      </td>
    </tr>
  );
}

const STATES = new Map([
  ["running", "The clerk is working"],
  ["done", "The clerk has finished"],
  ["failed", "The run did not finish"],
]);

export function DemoSteps({ run, title }: { run: DemoRun; title: string }) {
  return (
    <section>
      <h2>
        {title}: {STATES.get(run.state) ?? visibleText(run.state)}
      </h2>
      <p>
        <output className="muted">
          {run.steps.length} tool calls, {run.model_calls} answers from the clerk&apos;s language model
        </output>
      </p>
      {run.problem && <p className="notice critical">{visibleText(run.problem)}</p>}
      {run.steps.length > 0 && (
        <div className="scroll">
          <table>
            <thead>
              <tr>
                <th scope="col">Step</th>
                <th scope="col">Tool</th>
                <th scope="col">Arguments and reasons</th>
                <th scope="col">Result</th>
              </tr>
            </thead>
            <tbody>
              {run.steps.map((step, index) => (
                // Steps are only ever appended.
                <StepRow key={index} step={step} number={index + 1} />
              ))}
            </tbody>
          </table>
        </div>
      )}
      {run.message && (
        <details>
          <summary>The clerk&apos;s report</summary>
          <pre>{visibleText(run.message)}</pre>
        </details>
      )}
    </section>
  );
}
