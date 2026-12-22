import type { Verdict } from "@/lib/contracts";
import { visibleText } from "@/lib/format";
import { Badge } from "./Badge";

const SOURCES = new Map([
  ["rules", "policy rules"],
  ["llm", "language model"],
  ["human", "a person"],
]);

export function VerdictView({ verdict }: { verdict: Verdict }) {
  return (
    <>
      {verdict.reasons.length > 0 ? (
        <ul className="reasons">
          {verdict.reasons.map((reason) => (
            <li key={reason}>{visibleText(reason)}</li>
          ))}
        </ul>
      ) : (
        <p className="muted">The gate gave no reason.</p>
      )}
      <dl className="fields">
        <div>
          <dt>Decision</dt>
          <dd>
            <Badge value={verdict.decision} />
          </dd>
        </div>
        <div>
          <dt>Confidence (0 to 1)</dt>
          <dd>{verdict.confidence}</dd>
        </div>
        <div>
          <dt>Decided by</dt>
          <dd>{SOURCES.get(verdict.source) ?? visibleText(verdict.source)}</dd>
        </div>
        <div>
          <dt>Rules that fired</dt>
          <dd>
            {verdict.rule_ids.length > 0 ? (
              <ul className="chips">
                {verdict.rule_ids.map((rule) => (
                  <li key={rule}>
                    <code>{visibleText(rule)}</code>
                  </li>
                ))}
              </ul>
            ) : (
              <span className="muted">none</span>
            )}
          </dd>
        </div>
      </dl>
    </>
  );
}
