"use client";

import { useMemo } from "react";
import { Empty } from "@/components/bits";
import { NoSeries, Series as SeriesMark } from "@/components/icons";
import { percent, signedR, tone } from "@/lib/format";
import type { Group, Series } from "@/lib/types";

interface Row {
  feed: string;
  group: Group | null;
  chartable: boolean;
}

/**
 * One row per feed the desk traded, and whether there are candles for it.
 *
 * A feed it traded that no catalogue on this machine carries keeps its row,
 * with the struck-through mark and no click - the gap between what was traded
 * and what can be charted is worth seeing, and on the journal this was built
 * against it is seven of eleven traded feeds.
 *
 * **A feed with candles and no trades is a line of text, not a row.** Ten of
 * the fourteen catalogued feeds had no closed trade in that journal, so
 * listing them all turned a summary card into a screen of dashes. They are
 * named under the table instead, and a search still finds them.
 */
export default function Watchlist({
  feeds,
  series,
  picked,
  onPick,
  pooled,
  needle,
}: {
  feeds: Group[];
  series: Series[];
  picked: string;
  onPick: (feed: string) => void;
  pooled: number;
  needle: string;
}) {
  const { rows, idle } = useMemo<{ rows: Row[]; idle: string[] }>(() => {
    const chartable = new Set(series.map((row) => row.feed));
    const traded = new Map(feeds.map((group) => [group.name, group]));
    const names = new Set([...traded.keys(), ...chartable]);
    const text = needle.trim().toLowerCase();
    const all = [...names]
      .filter((feed) => !text || feed.toLowerCase().includes(text))
      .map((feed) => ({
        feed,
        group: traded.get(feed) ?? null,
        chartable: chartable.has(feed),
      }))
      .sort((a, b) => (b.group?.count ?? 0) - (a.group?.count ?? 0) || a.feed.localeCompare(b.feed));
    // A search is asking for a named feed, so it gets every match; otherwise
    // only the ones with a closed trade behind them.
    if (text) return { rows: all, idle: [] };
    const scored = all.filter((row) => row.group);
    return {
      rows: scored.length > 0 ? scored : all,
      idle: scored.length > 0 ? all.filter((row) => !row.group).map((row) => row.feed) : [],
    };
  }, [feeds, series, needle]);

  if (rows.length === 0) {
    return <Empty>No feed matches that search.</Empty>;
  }

  return (
    <>
    <div className="scroll-x">
    <table className="grid">
      <thead>
        <tr>
          <th>Feed</th>
          <th className="r">Closed</th>
          <th className="r">Won</th>
          <th className="r">Mean R</th>
          <th className="r">Total R</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((row) => (
          <tr
            key={row.feed}
            aria-selected={row.feed === picked}
            onClick={row.chartable ? () => onPick(row.feed) : undefined}
            style={row.chartable ? { cursor: "pointer" } : undefined}
            title={
              row.chartable
                ? row.group?.verdict || "No closed trade on this feed in this window"
                : "No candles for this feed on this machine"
            }
          >
            <td>
              <span className="lead">
                {row.chartable ? <SeriesMark /> : <NoSeries />}
                {row.feed}
              </span>
            </td>
            <td className="r num">{row.group?.count ?? "—"}</td>
            <td
              className={
                row.group ? `r num ${row.group.win_rate >= pooled ? "up" : "down"}` : "r num dim"
              }
            >
              {row.group ? percent(row.group.win_rate) : "—"}
            </td>
            <td className={row.group ? `r num ${tone(row.group.mean_r)}` : "r num dim"}>
              {row.group ? signedR(row.group.mean_r) : "—"}
            </td>
            <td className={row.group ? `r num ${tone(row.group.total_r)}` : "r num dim"}>
              {row.group ? (
                <>
                  {signedR(row.group.total_r, 1)} {row.group.total_r >= 0 ? "↑" : "↓"}
                </>
              ) : (
                "—"
              )}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
    </div>
    {idle.length > 0 && (
      <p className="note">
        {idle.length} more {idle.length === 1 ? "feed has" : "feeds have"} candles on this machine
        and no closed trade in this window: {idle.join(", ")}. The search box finds them.
      </p>
    )}
    </>
  );
}
