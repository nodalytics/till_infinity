"use client";

import { area, monotone, thin, type Point } from "@/lib/curve";
import { amount, unprotected } from "@/components/Venues";
import { money, signedR } from "@/lib/format";
import type { Overview, Venues } from "@/lib/types";

/**
 * The three figures the desk is read for: each venue's cash, what each venue
 * realised today against its loss limit, and what the closed trades came to.
 *
 * **Per venue, never summed.** Deriv states USD and the spot venues USDT, and
 * a total across them would be a number no account holds. The first two tiles
 * read the record the node writes; the third is the page's window.
 */
export default function Tiles({
  venues,
  overview,
}: {
  venues: Venues | null;
  overview: Overview | null;
}) {
  const closed = overview?.overall.count ?? 0;
  const total = overview?.overall.total_r ?? 0;
  const curve = overview?.equity.map((point) => point.cumulative_r) ?? [];
  const rows = venues?.venues ?? [];
  const held = rows.reduce((n, v) => n + v.positions.length, 0);
  const naked = rows.reduce((n, v) => n + unprotected(v), 0);
  const past = rows.filter((v) => v.day.breached);

  return (
    <div className="tiles">
      <Tile tint="tile-warm" lead="Cash" rest="per venue">
        {rows.length === 0 ? (
          <Absent venues={venues} />
        ) : (
          <>
            <div className="tile-rows">
              {rows.map((venue) => {
                const lead = venue.balances.find((b) => b.currency === venue.day.currency);
                return (
                  <div key={venue.name}>
                    <span>{venue.name}</span>
                    <b className="num">
                      {lead ? amount(lead.total) : "—"} <small>{venue.day.currency}</small>
                    </b>
                  </div>
                );
              })}
            </div>
            <p className={naked ? "tile-note alarm" : "tile-note"}>
              {held === 0
                ? "Flat: no open positions"
                : naked
                  ? `${naked} of ${held} open with no working stop`
                  : `${held} open, every one with a stop`}
            </p>
          </>
        )}
      </Tile>

      <Tile tint="tile-mint" lead="Today" rest="realised, UTC day">
        {rows.length === 0 ? (
          <Absent venues={venues} />
        ) : (
          <>
            <div className="tile-rows">
              {rows.map((venue) => (
                <div key={venue.name}>
                  <span>{venue.name}</span>
                  <b className={`num ${venue.day.realised > 0 ? "up" : venue.day.realised < 0 ? "down" : ""}`}>
                    {money(venue.day.realised)} <small>{venue.day.currency}</small>
                  </b>
                </div>
              ))}
            </div>
            <p className={past.length || venues?.guard.halted ? "tile-note alarm" : "tile-note"}>
              {venues?.guard.halted
                ? "Halted: the daily guard stopped opening"
                : past.length
                  ? `${past.map((v) => v.name).join(", ")} past the daily loss limit`
                  : rows.some((v) => v.day.limit != null)
                    ? "Every venue inside its daily loss limit"
                    : "No daily loss limit set"}
            </p>
          </>
        )}
      </Tile>

      <Tile
        tint="tile-lilac"
        lead="Realised"
        rest={closed ? `over ${closed.toLocaleString("en-GB")} closed trades` : "in this window"}
      >
        {closed === 0 ? (
          <>
            <div className="tile-value">—</div>
            <p className="tile-note">No trade closed in this window.</p>
          </>
        ) : (
          <>
            <div className={`tile-value ${total >= 0 ? "up" : "down"}`}>
              {signedR(total, 1)} <span className="arrow">{total >= 0 ? "↑" : "↓"}</span>
            </div>
            <Spark values={curve} rising={total >= 0} />
          </>
        )}
      </Tile>
    </div>
  );
}

function Tile({
  tint,
  lead,
  rest,
  children,
}: {
  tint: string;
  lead: string;
  rest: string;
  children: React.ReactNode;
}) {
  return (
    <section className={`tile ${tint}`}>
      <p className="tile-label">
        <b>{lead}</b> {rest}
      </p>
      {children}
    </section>
  );
}

/** What a tile says when the record names no venue. */
function Absent({ venues }: { venues: Venues | null }) {
  return (
    <>
      <div className="tile-value">
        <small>{venues == null ? "Reading" : "No venue"}</small>
      </div>
      <p className="tile-note">
        {venues == null ? "Reading the record." : venues.message || "The record names no account."}
      </p>
    </>
  );
}

/**
 * The curve behind the figure, bleeding into the tile's bottom corners.
 *
 * `preserveAspectRatio="none"` so it fills whatever width the tile has, with
 * `vector-effect` holding the stroke at its drawn weight through the stretch.
 * It is `aria-hidden` because it restates the Realised card below it, which
 * carries the same series with axes, a hover readout and its own label.
 */
function Spark({ values, rising }: { values: number[]; rising: boolean }) {
  const rows = thin(values, 60);
  if (rows.length < 2) return null;
  const high = Math.max(...rows);
  const low = Math.min(...rows);
  const span = high - low || 1;
  const marks: Point[] = rows.map((value, index) => ({
    x: (index / (rows.length - 1)) * 100,
    y: 37 - ((value - low) / span) * 19,
  }));
  const tone = rising ? "var(--up)" : "var(--down)";

  return (
    <div className="tile-spark" aria-hidden="true">
      <svg viewBox="0 0 100 40" preserveAspectRatio="none">
        <defs>
          <linearGradient id={rising ? "spark-up" : "spark-down"} x1="0" x2="0" y1="0" y2="1">
            <stop offset="0%" stopColor={tone} stopOpacity="0.32" />
            <stop offset="100%" stopColor={tone} stopOpacity="0.04" />
          </linearGradient>
        </defs>
        <path d={area(marks, 40)} fill={`url(#${rising ? "spark-up" : "spark-down"})`} />
        <path
          d={monotone(marks)}
          fill="none"
          stroke={tone}
          strokeWidth="1.5"
          strokeLinecap="round"
          strokeLinejoin="round"
          vectorEffect="non-scaling-stroke"
        />
      </svg>
    </div>
  );
}
