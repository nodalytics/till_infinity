"use client";

import { area, monotone, thin, type Point } from "@/lib/curve";
import { ago, signedR } from "@/lib/format";
import type { Book, Overview } from "@/lib/types";

/**
 * The three figures the desk is read for: what the broker says it holds, what
 * that is worth with the open trades marked, and what the closed ones came to.
 *
 * **Two sources, named on the tiles.** The first two are the broker snapshot
 * and the third is the journal, and they answer over different windows - the
 * snapshot is now, the journal is whatever window the page is filtered to. A
 * tile with no snapshot behind it says so instead of printing a zero, because
 * a fabricated balance is worse than a blank one.
 */
export default function Tiles({ book, overview }: { book: Book | null; overview: Overview | null }) {
  const account = book?.account;
  const held = book?.positions.length ?? 0;
  const unprotected = book?.unprotected.length ?? 0;
  const closed = overview?.overall.count ?? 0;
  const total = overview?.overall.total_r ?? 0;
  const curve = overview?.equity.map((point) => point.cumulative_r) ?? [];

  return (
    <div className="tiles">
      <Tile tint="tile-warm" lead="Balance" rest="at the broker">
        {account?.balance == null ? (
          <Absent book={book} />
        ) : (
          <>
            <div className="tile-value">
              {amount(account.balance)} <small>{account.currency}</small>
            </div>
            {/* A stale snapshot read as the book is the failure this desk
                has already paid for, so the age carries the warning rather
                than leaving it to the badge. */}
            <p className={book?.stale ? "tile-note warn" : "tile-note"}>
              Snapshot {book?.age == null ? "of unknown age" : ago(book.age)}
              {book?.stale ? ", not the book now" : ""}
            </p>
          </>
        )}
      </Tile>

      <Tile tint="tile-mint" lead="Equity" rest="with the open trades marked">
        {account?.equity == null ? (
          <Absent book={book} />
        ) : (
          <>
            <div className="tile-value">
              {amount(account.equity)} <small>{account.currency}</small>
            </div>
            <p className={unprotected ? "tile-note alarm" : "tile-note"}>
              {held === 0
                ? "Flat: no open positions"
                : unprotected
                  ? `${unprotected} of ${held} open with no stop at the broker`
                  : `${held} open, every one with a stop`}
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

/** What a tile says when the snapshot it reads is not there. */
function Absent({ book }: { book: Book | null }) {
  return (
    <>
      <div className="tile-value">
        <small>{book == null ? "Reading" : "No snapshot"}</small>
      </div>
      <p className="tile-note">
        {book == null ? "Asking the broker snapshot." : "Positions says how to start the writer."}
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

/** Two decimals and thousands separators, the way a statement prints money. */
function amount(value: number): string {
  return value.toLocaleString("en-GB", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}
