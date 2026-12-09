import { formatCount, formatNumber, formatPercent } from "../format";
import type { Explanation } from "../types";

/** How many times as often the segment's rows fail: one decimal below ten, none above. */
export function formatLift(lift: number): string {
  return `${formatNumber(lift < 10 ? Math.round(lift * 10) / 10 : Math.round(lift))}×`;
}

/** Where a finding's failing rows cluster (spec 031): the segment, its share of the failing
 * rows (support) and how much more often its rows fail than the table's (lift). The value comes
 * from a column that is not personal data and is rendered as text, never as HTML. */
export function ExplanationNote({ explanation }: { explanation: Explanation | null | undefined }) {
  if (!explanation) return null;
  const e = explanation;
  return (
    <div className="explanation">
      <p className="eyebrow">Where the failing rows are</p>
      <p>
        <strong className="num">{formatPercent(e.support)}</strong> of the failing rows have{" "}
        <code className="value">
          {e.column} = {e.value === null ? "no value" : e.value}
        </code>
        .
      </p>
      <dl className="facts">
        <div>
          <dt>Support</dt>
          <dd className="num">
            {formatPercent(e.support)} · {formatCount(e.failed_in_segment)} of {formatCount(e.failed)} failing rows
          </dd>
        </div>
        <div>
          <dt>Lift</dt>
          <dd className="num">
            {formatLift(e.lift)} · {formatPercent(e.failed_in_segment / e.rows_in_segment)} of these rows fail,{" "}
            {formatPercent(e.failed / e.rows)} of all
          </dd>
        </div>
      </dl>
    </div>
  );
}
