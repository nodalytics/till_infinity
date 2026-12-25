"use client";

import { Empty } from "@/components/bits";
import { ago, percent, stamp } from "@/lib/format";
import type { Activity as ActivityData } from "@/lib/types";

const WINDOWS = [1, 6, 24, 72, 720, 8760];

/**
 * What each strategy is taking and being refused, from the journal.
 *
 * The broker knows what filled. Only this knows what was wanted and declined,
 * and by which gate, which is what "why did nothing trade" is actually asking.
 *
 * **Freshness is stated, not implied.** `age` is seconds since the newest
 * trading entry and it is printed next to the heading in alarm colour once it
 * is old: a panel that looks live while the file underneath it stopped moving
 * is the failure this desk has already paid for, where four health signals
 * read green over a component that could not trade.
 */
export default function Activity({
  activity,
  hours,
  onHours,
  refreshed,
  needle,
}: {
  activity: ActivityData;
  hours: number;
  onHours: (hours: number) => void;
  refreshed: number | null;
  needle: string;
}) {
  const stale = activity.age == null || activity.age > 3600;
  const text = needle.trim().toLowerCase();
  const strategies = text
    ? activity.strategies.filter((pulse) =>
        `${pulse.strategy} ${pulse.feeds.join(" ")}`.toLowerCase().includes(text),
      )
    : activity.strategies;
  const recent = text
    ? activity.recent.filter((event) =>
        `${event.strategy} ${event.feed} ${event.gate} ${event.title} ${event.why}`
          .toLowerCase()
          .includes(text),
      )
    : activity.recent;

  return (
    <>
      <div className="stats" style={{ alignItems: "center", gap: 16 }}>
        <div className="stat">
          <b className={stale ? "alarm" : "up"}>{activity.age == null ? "never" : ago(activity.age)}</b>
          <span>since the desk last wrote anything</span>
        </div>
        <div className="stat">
          <b>{activity.taken}</b>
          <span>taken in this window</span>
        </div>
        <div className="stat">
          <b className="warn">{activity.refused}</b>
          <span>refused in this window</span>
        </div>
        <span className="group">
          {WINDOWS.map((option) => (
            <button
              key={option}
              type="button"
              className="btn"
              aria-pressed={hours === option}
              onClick={() => onHours(option)}
            >
              {option < 24 ? `${option}h` : option < 8760 ? `${option / 24}d` : "1y"}
            </button>
          ))}
        </span>
        <span className="note" style={{ margin: 0 }}>
          {refreshed == null ? "not refreshed yet" : `read ${ago((Date.now() - refreshed) / 1000)}`}
        </span>
      </div>

      {stale && (
        <p className="verdict verdict-thin">
          {activity.age == null
            ? "This journal has no trading entries at all, so there is nothing to be current about."
            : `The newest trading entry in this journal is from ${ago(activity.age)}. Nothing here is live; it is the last thing the desk recorded.`}
        </p>
      )}

      <div className="section">
        <h3 className="heading">
          Per strategy
          <span>what it wanted, and what stopped it</span>
        </h3>
        {strategies.length === 0 ? (
          <Empty>
            {activity.strategies.length === 0
              ? "Nothing recorded in this window."
              : "No strategy matches that search."}
          </Empty>
        ) : (
          <div className="scroll-x">
            <table className="grid stack journal">
              <thead>
                <tr>
                  <th>Strategy</th>
                  <th className="r">Took</th>
                  <th className="r">Refused</th>
                  <th>Top gates</th>
                  <th>Feeds</th>
                  <th className="r">Last seen</th>
                </tr>
              </thead>
              <tbody>
                {strategies.map((pulse) => {
                  const gates =
                    pulse.gates
                      .slice(0, 2)
                      .map((gate) => `${gate.gate} ${percent(gate.share)}`)
                      .join(", ") || "—";
                  const feeds = pulse.feeds.join(" ") || "—";
                  return (
                    <tr key={pulse.strategy}>
                      <td data-label="Strategy">
                        <span className="clip clip-name" title={pulse.strategy}>
                          {pulse.strategy}
                        </span>
                      </td>
                      <td data-label="Took" className="r num">{pulse.taken}</td>
                      <td data-label="Refused" className="r num warn">{pulse.refused}</td>
                      <td data-label="Top gates" className="dim">
                        <span className="clip" title={gates}>
                          {gates}
                        </span>
                      </td>
                      <td data-label="Feeds" className="dim">
                        <span className="clip" title={feeds}>
                          {feeds}
                        </span>
                      </td>
                      <td data-label="Last seen" className="r num dim">
                        {pulse.last_seen == null ? "—" : stamp(pulse.last_seen)}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <div className="section">
        <h3 className="heading">
          Latest entries
          <span>positions taken and refusals, newest first</span>
        </h3>
        {recent.length === 0 ? (
          <Empty>
            {activity.recent.length === 0
              ? "Nothing recorded in this window."
              : "No entry matches that search."}
          </Empty>
        ) : (
          <div className="scroll-x">
            <table className="grid stack journal">
              <thead>
                <tr>
                  <th>When</th>
                  <th>Strategy</th>
                  <th>Feed</th>
                  <th>Gate</th>
                  <th>Why</th>
                </tr>
              </thead>
              <tbody>
                {recent.slice(0, 60).map((event, index) => (
                  <tr key={`${event.time}-${event.strategy}-${index}`}>
                    <td data-label="When" className="num dim">{stamp(event.time)}</td>
                    <td data-label="Strategy">
                      <span className="clip clip-name" title={event.strategy || event.title}>
                        {event.strategy || event.title}
                      </span>
                    </td>
                    <td data-label="Feed" className="dim">
                      <span className="clip" title={event.feed}>
                        {event.feed || "—"}
                      </span>
                    </td>
                    <td data-label="Gate" className={event.gate ? "warn" : "up"}>
                      <span className="clip" title={event.gate || event.kind}>
                        {event.gate || event.kind}
                      </span>
                    </td>
                    <td data-label="Why" className="why">
                      <span className="clamp" title={event.why}>
                        {event.why || "—"}
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </>
  );
}
