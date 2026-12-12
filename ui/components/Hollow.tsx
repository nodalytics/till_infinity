import { Command } from "@/components/Fault";
import { day } from "@/lib/format";
import type { Health } from "@/lib/types";

/**
 * What to show when there is nothing to show.
 *
 * It names what the journal actually holds, because an empty dashboard over a
 * journal full of `structures` rows is a different problem from an empty
 * dashboard over a missing file, and a reader should not have to guess which.
 * Nothing here is a placeholder figure: a fabricated trading number is worse
 * than a blank panel.
 */
export default function Hollow({ health }: { health: Health }) {
  return (
    <div className="state">
      <div className="card card-wide">
        <h2>
          <span className="card-glyph" aria-hidden="true">
            <Nil />
          </span>
          No trades to score
        </h2>
        <p>{health.message || "The journal carries no trading entries."}</p>
        <p>
          Point <code>TILL_JOURNAL_DB</code> at the desk&apos;s journal and restart the API. A
          relative path resolves against the repository root.
        </p>
        <Command text="TILL_JOURNAL_DB=.data/journal/journal.db bash ui/dev.sh" />

        {health.counts.orders + health.counts.positions > 0 && (
          <table className="grid" style={{ marginTop: 12 }}>
            <caption>What the record does hold</caption>
            <tbody>
              <tr>
                <td>orders</td>
                <td className="r num">{health.counts.orders.toLocaleString("en-GB")}</td>
              </tr>
              <tr>
                <td>positions</td>
                <td className="r num">{health.counts.positions.toLocaleString("en-GB")}</td>
              </tr>
              <tr>
                <td>of those, closed</td>
                <td className="r num">{health.counts.closed.toLocaleString("en-GB")}</td>
              </tr>
              <tr>
                <td className="dim">newest close</td>
                <td className="r dim">
                  {health.counts.last_closed > 0 ? day(health.counts.last_closed) : "—"}
                </td>
              </tr>
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
}

const Nil = () => (
  <svg
    width="13"
    height="13"
    viewBox="0 0 16 16"
    fill="none"
    stroke="currentColor"
    strokeWidth="1.5"
    strokeLinecap="round"
  >
    <circle cx="8" cy="8" r="5.5" />
    <path d="M4.6 11.4l6.8-6.8" />
  </svg>
);
