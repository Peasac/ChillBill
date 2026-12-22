import type { EvidenceBundle, EvidenceItem } from "@/lib/contracts";
import { humanize, visibleText } from "@/lib/format";
import { Fields } from "./Fields";

const OPEN_REFS = 24;
const KINDS = new Map([
  ["po", "Purchase order"],
  ["gr", "Goods receipt"],
  ["je", "Journal entry"],
]);

function Item({ item, cited }: { item: EvidenceItem; cited: boolean }) {
  return (
    <li className="card evidence">
      <header className="row">
        <h3>{KINDS.get(item.kind) ?? humanize(visibleText(item.kind))}</h3>
        <code>{visibleText(item.evidence_id)}</code>
        {cited && <span className="badge accent">Cited in the verdict</span>}
        {item.summarized && <span className="badge neutral">Summary</span>}
      </header>
      <Fields data={item.data} />
      {(item.summarized || item.full_refs.length > 0) && (
        <details open={item.full_refs.length <= OPEN_REFS}>
          <summary>
            {item.summarized ? "Records behind this summary" : "Full references"} (
            {item.full_refs.length})
          </summary>
          <ul className="chips">
            {item.full_refs.map((ref) => (
              <li key={ref}>
                <code>{visibleText(ref)}</code>
              </li>
            ))}
          </ul>
        </details>
      )}
    </li>
  );
}

export function Evidence({ bundle, cited }: { bundle: EvidenceBundle; cited: string[] }) {
  const { items, missing } = bundle;
  const present = new Set(items.map((item) => item.evidence_id));
  const absent = cited.filter((id) => !present.has(id));
  return (
    <section aria-labelledby="evidence">
      <h2 id="evidence">Evidence ({items.length})</h2>
      {missing.length > 0 ? (
        <div className="notice warning">
          <h3>Missing evidence ({missing.length})</h3>
          <p>The gate looked for these and found nothing.</p>
          <ul>
            {missing.map((name) => (
              <li key={name}>{visibleText(name)}</li>
            ))}
          </ul>
        </div>
      ) : (
        <p className="muted">Missing evidence: none reported.</p>
      )}
      {absent.length > 0 && (
        <p className="notice warning">
          The verdict cites records that are not in the evidence: {visibleText(absent.join(", "))}
        </p>
      )}
      {items.length === 0 ? (
        <p className="empty">The gate collected no evidence for this call.</p>
      ) : (
        <ul className="stack">
          {items.map((item) => (
            <Item key={item.evidence_id} item={item} cited={cited.includes(item.evidence_id)} />
          ))}
        </ul>
      )}
    </section>
  );
}
