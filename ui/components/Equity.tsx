"use client";

import { useEffect, useId, useMemo, useRef, useState } from "react";
import { area, monotone, thin, type Point } from "@/lib/curve";
import { money, signedR, stamp } from "@/lib/format";
import type { EquityPoint } from "@/lib/types";

const PAD = { top: 14, right: 64, bottom: 26, left: 46 };
const HEIGHT = 260;

/**
 * Cumulative realised R, or money, after each closed trade.
 *
 * **The fill changes colour at zero, and nowhere else.** Zero is the only
 * interesting level on a cumulative curve: above it the account is up on its
 * own risk, below it the desk has paid to be in the market. The stroke stays
 * one near-black line across the whole span, so the shape reads as one series
 * and the colour says only which side of zero it is on.
 *
 * Drawn here rather than by the charting library: the library interpolates
 * linearly and this curve is specified as a smooth one, and a cumulative
 * series needs the overshoot guard in `lib/curve.ts` - a spline that bulges
 * past its own points draws a peak the account never reached.
 */
export default function Equity({ points, unit }: { points: EquityPoint[]; unit: "r" | "money" }) {
  const host = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(720);
  const [at, setAt] = useState<number | null>(null);
  // SVG ids are document-wide: two of these on one page with the same ids
  // would both paint through whichever gradient was defined last. The
  // punctuation `useId` wraps its value in is not valid inside `url(#...)`,
  // so it is stripped rather than escaped at four call sites.
  const id = useId().replace(/[^A-Za-z0-9]/g, "");

  useEffect(() => {
    const element = host.current;
    if (!element) return;
    const observer = new ResizeObserver(() => setWidth(element.clientWidth || 720));
    observer.observe(element);
    setWidth(element.clientWidth || 720);
    return () => observer.disconnect();
  }, []);

  const plotWidth = Math.max(80, width - PAD.left - PAD.right);
  const plotHeight = HEIGHT - PAD.top - PAD.bottom;

  const view = useMemo(() => {
    const rows = thin(points, Math.max(2, Math.round(plotWidth)));
    const values = rows.map((row) => (unit === "r" ? row.cumulative_r : row.cumulative_profit));
    const top = Math.max(0, ...values);
    const bottom = Math.min(0, ...values);
    // A flat line at zero has no range of its own, so give it one rather than
    // dividing by zero and drawing every point at the same pixel.
    const pad = (top - bottom || 1) * 0.08;
    const high = top + pad;
    const low = bottom - pad;
    const y = (value: number) => PAD.top + ((high - value) / (high - low)) * plotHeight;
    const x = (index: number) =>
      PAD.left + (rows.length < 2 ? plotWidth : (index / (rows.length - 1)) * plotWidth);
    const marks: Point[] = values.map((value, index) => ({ x: x(index), y: y(value) }));
    return { rows, values, marks, y, zero: y(0), high, low };
  }, [points, unit, plotWidth, plotHeight]);

  if (points.length === 0) return null;

  const { rows, values, marks, zero } = view;
  const last = values[values.length - 1] ?? 0;
  const print = (value: number) => (unit === "r" ? signedR(value, 1) : money(value, 0));
  const ticks = axisTicks(view.low, view.high);
  const hovered = at == null ? null : rows[at];
  const spot = at == null ? null : marks[at];

  return (
    <div className="curve" ref={host}>
      <svg
        width={width}
        height={HEIGHT}
        role="img"
        aria-label={`Cumulative realised ${unit === "r" ? "R" : "profit"} over ${points.length} closed trades, ending at ${print(last)}`}
        onPointerMove={(event) => {
          const box = event.currentTarget.getBoundingClientRect();
          const into = event.clientX - box.left - PAD.left;
          const step = marks.length < 2 ? 1 : plotWidth / (marks.length - 1);
          setAt(Math.max(0, Math.min(marks.length - 1, Math.round(into / step))));
        }}
        onPointerLeave={() => setAt(null)}
      >
        <defs>
          {/* Mint above the baseline, blush below it, each fading out as it
              reaches zero so the baseline is where the ink runs out. */}
          <linearGradient id={`${id}-up`} x1="0" x2="0" y1={PAD.top} y2={zero} gradientUnits="userSpaceOnUse">
            <stop offset="0%" stopColor="var(--up)" stopOpacity="0.22" />
            <stop offset="100%" stopColor="var(--up)" stopOpacity="0.02" />
          </linearGradient>
          <linearGradient
            id={`${id}-down`}
            x1="0"
            x2="0"
            y1={HEIGHT - PAD.bottom}
            y2={zero}
            gradientUnits="userSpaceOnUse"
          >
            <stop offset="0%" stopColor="var(--down)" stopOpacity="0.2" />
            <stop offset="100%" stopColor="var(--down)" stopOpacity="0.02" />
          </linearGradient>
          <clipPath id={`${id}-above`}>
            <rect x={PAD.left} y={PAD.top} width={plotWidth} height={Math.max(0, zero - PAD.top)} />
          </clipPath>
          <clipPath id={`${id}-below`}>
            <rect
              x={PAD.left}
              y={zero}
              width={plotWidth}
              height={Math.max(0, HEIGHT - PAD.bottom - zero)}
            />
          </clipPath>
        </defs>

        {ticks.map((tick) => (
          <g key={tick}>
            <line
              x1={PAD.left}
              x2={PAD.left + plotWidth}
              y1={view.y(tick)}
              y2={view.y(tick)}
              stroke={tick === 0 ? "var(--rule-strong)" : "var(--grid)"}
              strokeWidth="1"
            />
            <text
              x={PAD.left - 10}
              y={view.y(tick) + 3}
              textAnchor="end"
              fontSize="11"
              fill="var(--ink-3)"
              style={{ fontVariantNumeric: "tabular-nums" }}
            >
              {unit === "r" ? tick.toFixed(1) : compact(tick)}
            </text>
          </g>
        ))}

        <path d={area(marks, zero)} fill={`url(#${id}-up)`} clipPath={`url(#${id}-above)`} />
        <path d={area(marks, zero)} fill={`url(#${id}-down)`} clipPath={`url(#${id}-below)`} />
        <path
          d={monotone(marks)}
          fill="none"
          stroke="var(--ink)"
          strokeWidth="2"
          strokeLinecap="round"
          strokeLinejoin="round"
        />

        {dateTicks(rows).map(({ index, label }) => (
          <text
            key={index}
            x={marks[index]?.x ?? PAD.left}
            y={HEIGHT - 8}
            textAnchor="middle"
            fontSize="11"
            fill="var(--ink-3)"
          >
            {label}
          </text>
        ))}

        {/* The one direct label: where the curve ends. */}
        <circle
          cx={marks[marks.length - 1]?.x ?? PAD.left}
          cy={marks[marks.length - 1]?.y ?? zero}
          r="4"
          fill={last >= 0 ? "var(--up)" : "var(--down)"}
          stroke="var(--panel)"
          strokeWidth="2"
        />
        <text
          x={(marks[marks.length - 1]?.x ?? PAD.left) + 10}
          y={(marks[marks.length - 1]?.y ?? zero) + 4}
          fontSize="12"
          fontWeight="600"
          fill="var(--ink)"
          style={{ fontVariantNumeric: "tabular-nums" }}
        >
          {print(last)}
        </text>

        {spot && (
          <g>
            <line
              x1={spot.x}
              x2={spot.x}
              y1={PAD.top}
              y2={HEIGHT - PAD.bottom}
              stroke="var(--crosshair)"
              strokeWidth="1"
            />
            <circle cx={spot.x} cy={spot.y} r="4" fill="var(--ink)" stroke="var(--panel)" strokeWidth="2" />
          </g>
        )}
      </svg>

      {hovered && spot && (
        <div className="curve-tip" style={{ left: spot.x, top: spot.y - 12 }}>
          <b>{print(unit === "r" ? hovered.cumulative_r : hovered.cumulative_profit)}</b> after trade{" "}
          {hovered.index + 1}
          <br />
          {stamp(hovered.time)}
        </div>
      )}
    </div>
  );
}

/** Four or five round numbers spanning the range, always including zero. */
function axisTicks(low: number, high: number): number[] {
  const span = high - low;
  if (!Number.isFinite(span) || span <= 0) return [0];
  const rough = span / 4;
  const power = 10 ** Math.floor(Math.log10(rough));
  const step = [1, 2, 2.5, 5, 10].map((n) => n * power).find((n) => n >= rough) ?? power * 10;
  const out: number[] = [];
  for (let value = Math.ceil(low / step) * step; value <= high; value += step) {
    out.push(Math.abs(value) < step / 1000 ? 0 : value);
  }
  if (!out.includes(0) && low <= 0 && high >= 0) out.push(0);
  return out;
}

/** Up to five dates along the bottom, in the order the trades closed. */
function dateTicks(rows: EquityPoint[]): { index: number; label: string }[] {
  if (rows.length === 0) return [];
  const wanted = Math.min(5, rows.length);
  const seen = new Set<string>();
  const out: { index: number; label: string }[] = [];
  for (let n = 0; n < wanted; n += 1) {
    const index = Math.round((n / Math.max(1, wanted - 1)) * (rows.length - 1));
    const row = rows[index];
    if (!row) continue;
    const label = new Date(row.time * 1000).toLocaleDateString("en-GB", {
      timeZone: "UTC",
      day: "2-digit",
      month: "short",
    });
    if (seen.has(label)) continue;
    seen.add(label);
    out.push({ index, label });
  }
  return out;
}

/** Axis money, short enough for a 40px gutter: 1,200 becomes 1.2k. */
function compact(value: number): string {
  const size = Math.abs(value);
  if (size >= 1000) return `${(value / 1000).toFixed(1)}k`;
  return value.toFixed(0);
}
