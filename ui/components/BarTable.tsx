import { visibleText } from "@/lib/format";

export interface Bar {
  label: string;
  value: number;
}

/**
 * Horizontal bars inside a real table: the chart and its accessible table view are one thing,
 * and every value is printed, so no tooltip is needed to read it.
 */
export function BarTable(props: { title: string; unit: string; bars: Bar[]; share: boolean }) {
  const { title, unit, bars, share } = props;
  const max = Math.max(...bars.map((bar) => bar.value), 1);
  const total = bars.reduce((sum, bar) => sum + bar.value, 0);
  return (
    <table className="chart">
      <caption className="sr-only">{title}</caption>
      <thead>
        <tr>
          <th scope="col">{unit}</th>
          <th scope="col" className="plot">
            <span className="sr-only">Bar</span>
          </th>
          <th scope="col" className="right">
            Count
          </th>
          {share && (
            <th scope="col" className="right">
              Share
            </th>
          )}
        </tr>
      </thead>
      <tbody>
        {bars.map(({ label, value }) => (
          <tr key={label}>
            <th scope="row">{visibleText(label)}</th>
            <td className="plot">
              {value > 0 && (
                <span className="bar" aria-hidden="true" style={{ width: `${(value / max) * 100}%` }} />
              )}
            </td>
            <td className="right">{value.toLocaleString("en-US")}</td>
            {share && <td className="right">{((value / total) * 100).toFixed(1)}%</td>}
          </tr>
        ))}
      </tbody>
    </table>
  );
}
