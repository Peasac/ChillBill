import { isDict, type Dict } from "@/lib/contracts";
import { formatMoney, humanize, isMoneyKey, visibleText } from "@/lib/format";

/** Written by the vendor, so it may be wrong or try to steer the reader. */
const VENDOR_KEYS: Record<string, string> = {
  notes: "Vendor text, untrusted",
  vendor_ref: "from vendor",
  remit_iban: "from vendor",
};
const MAX_DEPTH = 6;

function VendorTag({ name }: { name: string }) {
  const label = Object.hasOwn(VENDOR_KEYS, name) ? VENDOR_KEYS[name] : undefined;
  return label ? <span className="vendor-tag">{label}</span> : null;
}

function Scalar({ name, value }: { name: string; value: unknown }) {
  if (value === null || value === undefined) return <span className="muted">none</span>;
  if (typeof value === "boolean") return value ? "yes" : "no";
  if (value === "") return <span className="muted">empty</span>;
  if (isMoneyKey(name)) return <span className="num">{formatMoney(visibleText(String(value)))}</span>;
  if (typeof value !== "string") return String(value);
  const text = <bdi>{visibleText(value)}</bdi>;
  return name === "notes" ? <blockquote className="vendor-text">{text}</blockquote> : text;
}

function isRow(value: unknown): value is Dict {
  return isDict(value) && Object.values(value).every((v) => typeof v !== "object" || v === null);
}

function Rows({ rows }: { rows: Dict[] }) {
  const columns = [...new Set(rows.flatMap((row) => Object.keys(row)))];
  const align = (name: string) =>
    isMoneyKey(name) || rows.every((row) => typeof row[name] === "number") ? "right" : undefined;
  return (
    <div className="scroll">
      <table className="compact">
        <thead>
          <tr>
            {columns.map((name) => (
              <th key={name} scope="col" className={align(name)}>
                {humanize(visibleText(name))} <VendorTag name={name} />
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, i) => (
            // Rows are static and may lack a unique ID.
            // oxlint-disable-next-line react/no-array-index-key
            <tr key={i}>
              {columns.map((name) => (
                <td key={name} className={align(name)}>
                  {Object.hasOwn(row, name) ? <Scalar name={name} value={row[name]} /> : null}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Value({ name, value, depth }: { name: string; value: unknown; depth: number }) {
  if (typeof value !== "object" || value === null) return <Scalar name={name} value={value} />;
  if (depth >= MAX_DEPTH) return <pre>{visibleText(JSON.stringify(value, null, 2))}</pre>;
  if (!Array.isArray(value)) return <Fields data={value as Dict} depth={depth + 1} />;
  if (value.length === 0) return <span className="muted">none</span>;
  if (value.every(isRow)) return <Rows rows={value} />;
  return (
    <ul className="plain">
      {value.map((item, i) => (
        // oxlint-disable-next-line react/no-array-index-key
        <li key={i}>
          <Value name={name} value={item} depth={depth + 1} />
        </li>
      ))}
    </ul>
  );
}

/** Renders any JSON object as text. Nothing is dropped, shortened or interpreted as markup. */
export function Fields({ data, depth = 0 }: { data: Dict; depth?: number }) {
  const entries = Object.entries(data);
  if (entries.length === 0) return <p className="muted">No fields.</p>;
  return (
    <dl className="fields">
      {entries.map(([name, value]) => (
        <div key={name} className={typeof value === "object" && value !== null ? "wide" : undefined}>
          <dt>
            {humanize(visibleText(name))} <VendorTag name={name} />
          </dt>
          <dd>
            <Value name={name} value={value} depth={depth} />
          </dd>
        </div>
      ))}
    </dl>
  );
}
