/**
 * The smooth curve both charts draw, in one place.
 *
 * **Monotone cubic, not a plain Catmull-Rom or Bezier smoothing.** An
 * unconstrained spline overshoots: between two closed trades at +1.2R and
 * +1.3R it will draw a hump above +1.4R, which on an equity curve invents a
 * peak the account never reached. Fritsch-Carlson limits each tangent to three
 * times the smaller neighbouring secant, so the drawn curve never leaves the
 * interval its own points define.
 */

export interface Point {
  x: number;
  y: number;
}

/**
 * One point per pixel column, keeping the last of each.
 *
 * A cumulative curve's value in a column is where that column *ends*, so the
 * last sample is the honest one to keep; nothing is averaged or invented. The
 * first and last points are always kept so the span is unchanged.
 */
export function thin<T>(rows: readonly T[], columns: number): T[] {
  if (rows.length <= columns || columns < 2) return [...rows];
  const kept: T[] = [];
  let column = -1;
  for (const [index, row] of rows.entries()) {
    const at = Math.floor((index / (rows.length - 1)) * (columns - 1));
    if (at !== column) {
      column = at;
      kept.push(row);
    } else {
      kept[kept.length - 1] = row;
    }
  }
  const last = rows[rows.length - 1];
  if (last !== undefined && kept[kept.length - 1] !== last) kept.push(last);
  return kept;
}

/** The slopes a monotone cubic uses, clamped so no segment overshoots. */
function slopes(points: readonly Point[]): number[] {
  const n = points.length;
  const secant: number[] = [];
  for (let i = 0; i < n - 1; i += 1) {
    const here = points[i];
    const next = points[i + 1];
    if (!here || !next) continue;
    const run = next.x - here.x;
    secant.push(run === 0 ? 0 : (next.y - here.y) / run);
  }
  const m: number[] = new Array(n).fill(0);
  m[0] = secant[0] ?? 0;
  m[n - 1] = secant[n - 2] ?? 0;
  for (let i = 1; i < n - 1; i += 1) {
    const before = secant[i - 1] ?? 0;
    const after = secant[i] ?? 0;
    if (before * after <= 0) {
      m[i] = 0;
      continue;
    }
    const mid = (before + after) / 2;
    const limit = 3 * Math.min(Math.abs(before), Math.abs(after));
    m[i] = Math.sign(mid) * Math.min(Math.abs(mid), limit);
  }
  return m;
}

/** The curve through every point, as an SVG path starting with `M`. */
export function monotone(points: readonly Point[]): string {
  if (points.length === 0) return "";
  const first = points[0];
  if (!first) return "";
  if (points.length === 1) return `M${first.x},${first.y}`;
  const m = slopes(points);
  let path = `M${first.x},${first.y}`;
  for (let i = 0; i < points.length - 1; i += 1) {
    const here = points[i];
    const next = points[i + 1];
    if (!here || !next) continue;
    const run = (next.x - here.x) / 3;
    path +=
      `C${here.x + run},${here.y + (m[i] ?? 0) * run}` +
      ` ${next.x - run},${next.y - (m[i + 1] ?? 0) * run}` +
      ` ${next.x},${next.y}`;
  }
  return path;
}

/** The same curve, closed down to a baseline so it can be filled. */
export function area(points: readonly Point[], baseline: number): string {
  const path = monotone(points);
  const first = points[0];
  const last = points[points.length - 1];
  if (!path || !first || !last) return "";
  return `${path}L${last.x},${baseline}L${first.x},${baseline}Z`;
}
