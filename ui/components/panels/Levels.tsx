import { Empty } from "@/components/bits";
import { money, percent } from "@/lib/format";
import type { Levels as LevelsData } from "@/lib/types";

/**
 * What each level made or lost, from `journal/ledger.py`.
 *
 * **A level's price is not its name** - the filter moves it whenever it learns
 * something - so the ledger groups by `Intent.level_id`. Nothing in the ported
 * desk sets that yet, so every trade currently groups under one unnamed
 * record. The panel says so rather than presenting one row as a finding, and
 * does not regroup by price, which is exactly the mistake the ledger exists to
 * avoid.
 */
export default function Levels({ levels, needle }: { levels: LevelsData; needle: string }) {
  const text = needle.trim().toLowerCase();
  const carry = levels.records.filter((row) => row.named);
  // Two different emptinesses: no record carries a level id at all, which is
  // the state this panel exists to explain, and none matches what was typed.
  const named = carry.filter(
    (row) => !text || `${row.level_id} ${row.feed} ${row.interval}`.toLowerCase().includes(text),
  );
  const totals = levels.totals;

  if (levels.message || levels.records.length === 0) {
    return <Empty>{levels.message || "No closed trades recorded."}</Empty>;
  }

  return (
    <>
      <div className="stats">
        <div className="stat">
          <b>{(totals.trades ?? 0).toLocaleString("en-GB")}</b>
          <span>closed trades</span>
        </div>
        <div className="stat">
          <b>{(totals.levels ?? 0).toLocaleString("en-GB")}</b>
          <span>grouped records</span>
        </div>
        <div className="stat">
          <b>{(totals.named_levels ?? 0).toLocaleString("en-GB")}</b>
          <span>carry a level id</span>
        </div>
        <div className="stat">
          <b className={(totals.net ?? 0) >= 0 ? "up" : "down"}>{money(totals.net ?? 0)}</b>
          <span>net, account currency</span>
        </div>
        <div className="stat">
          <b>{percent(totals.hit_rate ?? 0)}</b>
          <span>hit rate</span>
        </div>
      </div>

      {carry.length === 0 ? (
        <p className="note">
          No trade carries a level id yet, so all of them group under one unnamed record. Grouping
          by price instead would invent levels: the Kalman filter moves a level whenever it learns
          something, so one level traded twice is journalled at two prices, and grouped by price its
          two trades become two levels with one trade each.
        </p>
      ) : named.length === 0 ? (
        <Empty>No level matches that search.</Empty>
      ) : (
        <div className="scroll-x">
        <table className="grid">
          <thead>
            <tr>
              <th>Level</th>
              <th>Feed</th>
              <th className="r">Trades</th>
              <th className="r">Won</th>
              <th className="r">Net</th>
              <th>Endings</th>
            </tr>
          </thead>
          <tbody>
            {named.slice(0, 40).map((row) => (
              <tr key={row.level_id}>
                <td className="num">{row.level_id}</td>
                <td>
                  {row.feed} {row.interval}
                </td>
                <td className="r num">{row.trades}</td>
                <td className="r num">{percent(row.hit_rate)}</td>
                <td className={`r num ${row.net >= 0 ? "up" : "down"}`}>{money(row.net)}</td>
                <td className="dim">
                  {Object.entries(row.endings)
                    .map(([name, count]) => `${name} ${count}`)
                    .join(", ")}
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
