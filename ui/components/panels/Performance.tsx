"use client";

import Equity from "@/components/Equity";
import { Empty, Groups, Stat, Ticker, Verdict } from "@/components/bits";
import { duration, money, percent, signedR, span, tone } from "@/lib/format";
import type { Measured, Overview } from "@/lib/types";

/**
 * The summary numbers, the curve, and who is winning or losing.
 *
 * One breakdown, by rule. The exit mix, the exit source and the cost table
 * went with the server fields behind them: only entry orders carry tags, and
 * nothing has ever mirrored a spread at entry.
 */
export default function Performance({
  overview,
  unit,
  onUnit,
}: {
  overview: Overview;
  unit: "r" | "money";
  onUnit: (unit: "r" | "money") => void;
}) {
  const { overall, window } = overview;

  return (
    <>
      {/*
        The six figures travel to their new values rather than jumping, which
        is only safe because `Ticker` reserves the destination's width first:
        counting 0 to 1,486 across a row of six would otherwise push the five
        beside it along as the digits arrived. An em dash is a string and
        stays one - there is nothing to count to.
      */}
      <div className="stats">
        <Stat
          value={<Ticker value={overall.count} format={(n) => String(Math.round(n))} />}
          label={`closed, ${span(window.first, window.last)}`}
        />
        <Stat
          value={
            overall.count ? <Ticker value={overall.win_rate} format={(n) => percent(n)} /> : "—"
          }
          label={`won, ${overall.wins} of ${overall.count}`}
        />
        <Stat
          value={
            overall.count ? <Ticker value={overall.mean_r} format={(n) => signedR(n)} /> : "—"
          }
          label={overall.se_r == null ? "mean R a trade" : `mean R a trade, ± ${overall.se_r.toFixed(2)}`}
          colour={tone(overall.mean_r)}
        />
        <Stat
          value={
            overall.count ? <Ticker value={overall.total_r} format={(n) => signedR(n, 1)} /> : "—"
          }
          label="realised, in units of risk"
          colour={tone(overall.total_r)}
        />
        <Stat
          value={overall.count ? <Ticker value={overall.profit} format={(n) => money(n)} /> : "—"}
          label="realised, account currency"
          colour={tone(overall.profit)}
        />
        <Stat value={duration(overall.median_seconds)} label="median hold" />
      </div>

      <Verdict
        group={overall}
        extra={
          overall.enough
            ? "Pooled over every strategy and feed in this window."
            : "The figures above are the sample, not an estimate of one."
        }
      />

      <div className="section">
        <h3 className="heading">
          Realised, cumulative
          <span className="group">
            <button
              type="button"
              className="btn"
              aria-pressed={unit === "r"}
              onClick={() => onUnit("r")}
            >
              R
            </button>
            <button
              type="button"
              className="btn"
              aria-pressed={unit === "money"}
              onClick={() => onUnit("money")}
            >
              money
            </button>
          </span>
        </h3>
        {overview.equity.length > 0 ? (
          <>
            <Equity points={overview.equity} unit={unit} />
            <p className="note">
              Ordered by close, because a trade contributes nothing until it closes.
            </p>
          </>
        ) : (
          <Empty>No closed trades in this window.</Empty>
        )}
      </div>

      <div className="section panel-cols">
        <div>
          <h3 className="heading">Entry rule</h3>
          <Groups
            rows={overview.by_rule}
            label="Rule"
            pooled={overall.win_rate}
            enough={overview.enough}
          />
          <p className="note">
            `context[&quot;rule&quot;]` is not written by the desk yet, so these are the strategy
            names. When a profile starts labelling its trades this splits away from the strategy
            breakdown on its own.
          </p>
        </div>
      </div>

      <div className="section">
        <h3 className="heading">Live against measured</h3>
        <Compare overview={overview} />
      </div>

    </>
  );
}

/**
 * Live figures beside research ones, per strategy.
 *
 * A blank where no research figure exists, never a zero: a zero reads as "the
 * backtest said this does not work", which is a different claim from "nobody
 * has measured it". Both sides carry their count and their standard error,
 * because two means without them cannot be compared at all.
 */
function Compare({ overview }: { overview: Overview }) {
  const measured = new Map<string, Measured>(
    overview.measured.map((row) => [row.strategy, row] as const),
  );
  const source = overview.measured.find((row) => row.source)?.source;
  const rows = [...overview.by_strategy].sort((a, b) => b.count - a.count);

  return (
    <>
      <div className="scroll-x">
      <table className="grid">
        <thead>
          <tr>
            <th>Strategy</th>
            <th className="r">Live n</th>
            <th className="r">Live won</th>
            <th className="r">Live mean R</th>
            <th className="r">Live hold</th>
            <th className="r">Measured n</th>
            <th className="r">Measured won</th>
            <th className="r">Measured mean R</th>
            <th className="r">Gap</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((live) => {
            const found = measured.get(live.name);
            const gap = found?.mean_r == null ? null : live.mean_r - found.mean_r;
            return (
              <tr key={live.name} title={live.verdict}>
                <td>{live.name || "unrecorded"}</td>
                <td className="r num">
                  {live.count}
                  {!live.enough && <span className="warn">&#8224;</span>}
                </td>
                <td className="r num">{percent(live.win_rate)}</td>
                <td className={`r num ${tone(live.mean_r)}`}>
                  {signedR(live.mean_r)}
                  {live.se_r != null && <span className="dim"> ±{live.se_r.toFixed(2)}</span>}
                </td>
                <td className="r num dim">{duration(live.median_seconds)}</td>
                <td className="r num dim">{found?.trades ?? "—"}</td>
                <td className="r num dim">
                  {found?.win_rate == null ? "—" : percent(found.win_rate)}
                </td>
                <td className="r num dim">
                  {found?.mean_r == null ? "—" : signedR(found.mean_r)}
                  {found?.se_r != null && <span className="dim"> ±{found.se_r.toFixed(2)}</span>}
                </td>
                <td className={`r num ${gap == null ? "dim" : tone(gap)}`}>
                  {gap == null ? "—" : signedR(gap)}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
      </div>
      <p className="note">
        {source ? (
          <>
            Measured figures from <code>{source}</code>, via <code>TILL_MEASURED_JSON</code>.
          </>
        ) : (
          <>
            No research figures on this machine. Point <code>TILL_MEASURED_JSON</code> at a file
            mapping each strategy to <code>{"{trades, win_rate, mean_r, se_r, hold_seconds}"}</code>{" "}
            and this column fills. Nothing in the repository writes one yet, so the blanks are
            honest.
          </>
        )}
      </p>
    </>
  );
}
