"use client";

import { useMemo, useState } from "react";
import { Empty } from "@/components/bits";
import { duration, money, signedR, stamp, tone } from "@/lib/format";
import type { Trade } from "@/lib/types";

type Key = "opened" | "feed" | "rule" | "side" | "r" | "profit" | "seconds";
type Order = "asc" | "desc";

const COLUMNS: { key: Key; label: string; num?: boolean }[] = [
  { key: "opened", label: "opened, UTC" },
  { key: "feed", label: "feed" },
  { key: "rule", label: "took it" },
  { key: "side", label: "side" },
  { key: "seconds", label: "held", num: true },
  { key: "profit", label: "money", num: true },
  { key: "r", label: "R", num: true },
];

/**
 * **There is no exit record, so there are no "ended" and "closed by" columns.**
 * Only entry orders carry tags and `positions` has no reason column, so the
 * two were dropped rather than shown as `unrecorded` on every row: a column
 * that is always unrecorded teaches a reader the desk has no exits.
 *
 * The venue's own deal reason code is the one real source. It reaches
 * `node/diagnostics.py`, which this service may not import.
 */
function value(trade: Trade, key: Key): string | number {
  switch (key) {
    case "opened":
      return trade.opened;
    case "r":
      return trade.r;
    case "profit":
      return trade.profit;
    case "seconds":
      return trade.seconds;
    case "rule":
      return trade.rule || trade.strategy;
    default:
      return trade[key];
  }
}

/** Every closed trade in the window, sortable and filterable. */
export default function Trades({ trades }: { trades: Trade[] }) {
  const [key, setKey] = useState<Key>("opened");
  const [order, setOrder] = useState<Order>("desc");
  const [outcome, setOutcome] = useState<"all" | "won" | "lost">("all");
  const [needle, setNeedle] = useState("");

  const rows = useMemo(() => {
    const text = needle.trim().toLowerCase();
    const kept = trades.filter((trade) => {
      if (outcome === "won" && !trade.won) return false;
      if (outcome === "lost" && trade.won) return false;
      if (!text) return true;
      return `${trade.feed} ${trade.strategy} ${trade.rule} ${trade.side} ${trade.symbol} ${trade.why}`
        .toLowerCase()
        .includes(text);
    });
    const sign = order === "asc" ? 1 : -1;
    return [...kept].sort((a, b) => {
      const left = value(a, key);
      const right = value(b, key);
      if (typeof left === "number" && typeof right === "number") return (left - right) * sign;
      return String(left).localeCompare(String(right)) * sign;
    });
  }, [trades, key, order, outcome, needle]);

  function sortBy(next: Key) {
    if (next === key) {
      setOrder(order === "asc" ? "desc" : "asc");
    } else {
      setKey(next);
      setOrder(typeof value(trades[0] ?? ({} as Trade), next) === "number" ? "desc" : "asc");
    }
  }

  return (
    <>
      <div className="stats" style={{ gap: 8, alignItems: "center", marginBottom: 10 }}>
        <span className="group">
          {(["all", "won", "lost"] as const).map((option) => (
            <button
              key={option}
              type="button"
              className="btn"
              aria-pressed={outcome === option}
              onClick={() => setOutcome(option)}
            >
              {option}
            </button>
          ))}
        </span>
        <input
          className="field"
          type="search"
          value={needle}
          placeholder="feed, rule, reason"
          aria-label="Filter trades"
          onChange={(event) => setNeedle(event.target.value)}
        />
        <span className="note" style={{ margin: 0 }}>
          {rows.length === trades.length
            ? `${trades.length} closed`
            : `${rows.length} of ${trades.length} closed`}
        </span>
      </div>

      {rows.length === 0 ? (
        <Empty>
          {trades.length === 0 ? "No closed trades in this window." : "Nothing matches that filter."}
        </Empty>
      ) : (
        <table className="grid sticky">
          <thead>
            <tr>
              {COLUMNS.map((column) => (
                <th
                  key={column.key}
                  className={column.num ? "r sortable" : "sortable"}
                  onClick={() => sortBy(column.key)}
                  aria-sort={
                    key === column.key
                      ? order === "asc"
                        ? "ascending"
                        : "descending"
                      : "none"
                  }
                >
                  {column.label}
                </th>
              ))}
              <th>why</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((trade) => (
              <tr key={trade.key}>
                <td className="num dim">{stamp(trade.opened)}</td>
                <td>{trade.feed || "—"}</td>
                <td>{trade.rule || trade.strategy}</td>
                <td className={trade.side === "sell" ? "down" : "up"}>{trade.side || "—"}</td>
                <td className="r num">{duration(trade.seconds)}</td>
                <td className={`r num ${tone(trade.profit)}`}>{money(trade.profit)}</td>
                <td className={`r num ${tone(trade.r)}`}>{signedR(trade.r)}</td>
                <td className="wrap">{trade.why}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </>
  );
}
