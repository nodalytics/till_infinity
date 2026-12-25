import { Empty } from "@/components/bits";
import { ago, money, percent } from "@/lib/format";
import type { Day, VenueView, Venues as VenuesData } from "@/lib/types";

/**
 * Every venue the node trades: cash, today against the loss limit, what is
 * open, and which desks acted. Read from the record, so each venue's figures
 * are in its own currency and never summed across venues.
 */
export default function Venues({ data, needle }: { data: VenuesData; needle: string }) {
  const text = needle.trim().toLowerCase();
  const desks = data.venues.flatMap((venue) =>
    venue.desks.map((desk) => ({ venue: venue.name, ...desk })),
  );
  const shown = text
    ? desks.filter((row) => `${row.venue} ${row.strategy}`.toLowerCase().includes(text))
    : desks;

  if (data.venues.length === 0) {
    return <Empty>{data.message || "The record names no venue yet."}</Empty>;
  }

  return (
    <>
      <div className="section">
        <div className="scroll-x">
          <table className="grid stack">
            <thead>
              <tr>
                <th>Venue</th>
                <th className="r">Cash</th>
                <th className="r">Realised today</th>
                <th>Daily loss limit</th>
                <th className="r">Open</th>
                <th className="r">Desks</th>
              </tr>
            </thead>
            <tbody>
              {data.venues.map((venue) => (
                <tr key={venue.name}>
                  <td data-label="Venue">
                    <b>{venue.name}</b>
                    {venue.as_of != null && (
                      <div className="dim small">account {ago(data.now - venue.as_of)}</div>
                    )}
                  </td>
                  <td data-label="Cash" className="r num">
                    {cash(venue) ?? <span className="dim">no account row</span>}
                  </td>
                  <td
                    data-label="Realised today"
                    className={`r num ${venue.day.realised > 0 ? "up" : venue.day.realised < 0 ? "down" : "dim"}`}
                  >
                    {money(venue.day.realised)} {venue.day.currency}
                    <div className="dim small">
                      {venue.day.closed} closed, {venue.day.won} won
                    </div>
                  </td>
                  <td data-label="Daily loss limit">
                    <Limit day={venue.day} />
                  </td>
                  <td data-label="Open" className={`r num ${unprotected(venue) ? "alarm" : ""}`}>
                    {venue.positions.length}
                    {unprotected(venue) > 0 && (
                      <div className="small">{unprotected(venue)} with no stop</div>
                    )}
                    {venue.stale.length > 0 && (
                      <div className="dim small">{venue.stale.length} stale in the record</div>
                    )}
                  </td>
                  <td data-label="Desks" className="r num">
                    {venue.desks.length}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <GuardNote data={data} />
      </div>

      <div className="section">
        <h3 className="heading">
          Desks by venue
          <span>acted or held in the last {data.active_hours}h</span>
        </h3>
        {desks.length === 0 ? (
          <Empty>No desk took, was refused or held anything in the window.</Empty>
        ) : shown.length === 0 ? (
          <Empty>No desk matches that search.</Empty>
        ) : (
          <div className="scroll-x">
            <table className="grid stack">
              <thead>
                <tr>
                  <th>Venue</th>
                  <th>Strategy</th>
                  <th className="r">Taken</th>
                  <th className="r">Refused</th>
                  <th className="r">Open</th>
                  <th className="r">Last acted</th>
                </tr>
              </thead>
              <tbody>
                {shown.map((row) => (
                  <tr key={`${row.venue}:${row.strategy}`}>
                    <td data-label="Venue" className="dim">
                      {row.venue || "unknown"}
                    </td>
                    <td
                      data-label="Strategy"
                      className={row.strategy === "EXTERNAL" ? "alarm" : undefined}
                    >
                      {row.strategy}
                    </td>
                    <td data-label="Taken" className="r num">
                      {row.taken}
                    </td>
                    <td data-label="Refused" className="r num dim">
                      {row.refused}
                    </td>
                    <td data-label="Open" className="r num">
                      {row.open || "—"}
                    </td>
                    <td data-label="Last acted" className="r num dim">
                      {row.last_seen == null ? "—" : ago(data.now - row.last_seen)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        <p className="note">
          A desk that is configured but took, refused and held nothing in the window leaves no row
          in the record, so it is not listed here.
        </p>
      </div>
    </>
  );
}

/** Today's realised loss against the limit, as a bar and a sentence. */
export function Limit({ day }: { day: Day }) {
  if (day.limit == null) {
    return (
      <span className="dim small">
        {day.fraction == null ? "no daily loss limit set" : "no opening cash in the record"}
      </span>
    );
  }
  const used = Math.min(1, day.used ?? 0);
  return (
    <div className="limit">
      <span className={`rail-bar ${day.breached ? "alarm-bar" : used >= 0.5 ? "signal" : ""}`}>
        <span style={{ width: `${Math.max(used * 100, used > 0 ? 3 : 0)}%` }} />
      </span>
      <span className={`small ${day.breached ? "alarm" : "dim"}`}>
        {day.breached ? "past the limit · " : ""}
        {percent(day.used ?? 0)} of {amount(day.limit)} {day.currency} (
        {percent(day.fraction ?? 0, 1)} of {amount(day.opening)} at 00:00 UTC)
      </span>
    </div>
  );
}

function GuardNote({ data }: { data: VenuesData }) {
  const guard = data.guard;
  if (!guard.present) {
    return (
      <p className="note">
        The daily guard has written no state. It writes only once a close reaches it, so this is
        also what a guard that never received a close looks like.
      </p>
    );
  }
  if (guard.halted) {
    return (
      <p className="verdict verdict-thin alarm">
        The daily guard halted opening on {guard.date}: {guard.halted}. The halt is the risk
        engine&apos;s, so it stops opening on every venue of the node.
      </p>
    );
  }
  return (
    <p className="note">
      Daily guard: not halted{guard.current ? "" : `; its last state is from ${guard.date}`}. It
      keeps one state for the node, written by whichever venue&apos;s guard saved last.
    </p>
  );
}

/** The venue's quote cash, then any coin it holds, each in its own currency. */
function cash(venue: VenueView): React.ReactNode | null {
  const lead = venue.balances.find((b) => b.currency === venue.day.currency) ?? venue.balances[0];
  if (!lead) return null;
  const rest = venue.balances.filter((b) => b !== lead && (b.total ?? 0) !== 0);
  return (
    <>
      {amount(lead.total)} {lead.currency}
      {rest.length > 0 && (
        <div className="dim small">
          {rest.map((b) => `${b.total ?? "—"} ${b.currency}`).join(", ")}
        </div>
      )}
    </>
  );
}

export function unprotected(venue: VenueView): number {
  return venue.positions.filter((p) => !p.stop_held).length;
}

export function amount(value: number | null): string {
  if (value == null) return "—";
  return value.toLocaleString("en-GB", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}
