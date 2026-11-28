import { describeSeries, describeThreshold, formatMeasure, measureAnchor, type Series } from "../measures";
import type { MeasureThreshold } from "../types";

const WIDTH = 240;
const HEIGHT = 56;
const PAD = 6;

/** The y of a value in a chart that spans `min` to `max`; a flat chart runs through the middle. */
export function chartY(value: number, min: number, max: number): number {
  const span = max - min;
  return span === 0 ? HEIGHT / 2 : HEIGHT - PAD - ((value - min) / span) * (HEIGHT - 2 * PAD);
}

/** Where each value of the series sits in the chart: evenly along x, scaled along y over the
 * values, or over `extent` when the chart shows more than the values (an expected range). */
export function chartPoints(values: number[], extent?: [number, number]): { x: number; y: number }[] {
  const min = extent ? extent[0] : Math.min(...values);
  const max = extent ? extent[1] : Math.max(...values);
  const step = values.length > 1 ? (WIDTH - 2 * PAD) / (values.length - 1) : 0;
  return values.map((v, i) => ({
    x: values.length > 1 ? PAD + i * step : WIDTH / 2,
    y: chartY(v, min, max),
  }));
}

/** One measure over the scans: its newest value, a small line with a mark per scan, and the
 * range. With thresholds (spec 025) the range the newest scan was expected in is a band behind
 * the line, and a sentence says whether the scan is in it. The chart is an image with a text
 * alternative; the numbers are in the table below. */
export function MeasureChart({ series, threshold }: { series: Series; threshold?: MeasureThreshold }) {
  const values = series.values.map((v) => v.value);
  const band = threshold?.newest ?? null;
  const extent: [number, number] = band
    ? [Math.min(...values, band.low), Math.max(...values, band.high)]
    : [Math.min(...values), Math.max(...values)];
  const points = chartPoints(values, extent);
  const text = (v: number) => formatMeasure(v, series.share);
  const verdict = describeThreshold(threshold, series.share);
  const unusual = band?.unusual === true;
  const top = band ? chartY(band.high, ...extent) : 0;
  const bottom = band ? chartY(band.low, ...extent) : 0;
  return (
    <li className={`card measure-card${unusual ? " measure-unusual" : ""}`} id={measureAnchor(series.key)}>
      <p className="eyebrow">{series.label}</p>
      <p className="measure-now num">{text(values[values.length - 1]!)}</p>
      <svg
        viewBox={`0 0 ${WIDTH} ${HEIGHT}`}
        role="img"
        aria-label={[describeSeries(series), verdict].filter(Boolean).join(" ")}
        className="measure-chart"
      >
        {band && <rect className="measure-band" x={0} y={top} width={WIDTH} height={Math.max(bottom - top, 1.5)} />}
        {points.length > 1 && <polyline points={points.map((p) => `${p.x},${p.y}`).join(" ")} />}
        {points.map((p, i) => (
          <circle key={i} cx={p.x} cy={p.y} r={i === points.length - 1 ? 3 : 1.75} />
        ))}
      </svg>
      <p className="muted text-sm num">
        {values.length === 1 ? "One scan so far" : `${text(Math.min(...values))} to ${text(Math.max(...values))} over ${values.length} scans`}
      </p>
      {verdict && <p className={`text-sm num${unusual ? " measure-verdict" : " muted"}`}>{verdict}</p>}
      {threshold?.next && (
        <p className="muted text-sm num">
          Next scan expected between {text(threshold.next.low)} and {text(threshold.next.high)}.
        </p>
      )}
    </li>
  );
}
