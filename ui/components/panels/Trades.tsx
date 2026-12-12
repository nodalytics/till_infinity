"use client";

import { useMemo, useState } from "react";
import { Empty } from "@/components/bits";
import { duration, money, signedR, stamp, tone } from "@/lib/format";
import type { Trade } from "@/lib/types";

type Key = "opened" | "feed" | "rule" | "side" | "r" | "profit" | "seconds";
type Order = "asc" | "desc";

const COLUMNS: { key: Key; label: string; num?: boolean }[] = [
  { key: "opened", label: "Opened, UTC" },
  { key: "feed", label: "Feed" },
  { key: "rule", label: "Took it" },
  { key: "side", label: "Side" },
  { key: "seconds", label: "Held", num: true },
  { key: "profit", label: "Money", num: true },
  { key: "r", label: "R", num: true },
];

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

/**
 * Every closed trade in the window, sortable and filterable.
 *
 * `needle` is the page's own search box rather than a second one here: two
 * fields that both filter the table in front of you is two places to look
 * when a row you expected is missing.
 */
export default function Trades({ trades, needle }: { trades: Trade[]; needle: string }) {
  const [key, setKey] = useState<Key>("opened");
  const [order, setOrder] = useState<Order>("desc");
  const [outcome, setOutcome] = useState<"all" | "won" | "lost">("all");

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
        <div className="scroll-x">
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
              <th>Why</th>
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
                <td className="wrap">
                  {trade.why}
                </td>
              </tr>
            ))}
          </tbody>
          </table>
        </div>
      )}
    </>
  );
}
