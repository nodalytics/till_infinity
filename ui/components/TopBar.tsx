"use client";

import { Pop } from "@/components/bits";
import { Bang, Chevron, Gear, Glass, Tick } from "@/components/icons";
import Theme from "@/components/Theme";
import { ago, span } from "@/lib/format";
import type { Choice, Theme as Skin } from "@/lib/theme";
import type { Activity, Book, Health, Overview, Venues } from "@/lib/types";

/**
 * Search, the desk's state, what this page is reading, and the session.
 *
 * **The badge is the alarm strip**, coloured by the worst reading in it: the
 * daily halt, a venue past its loss limit, a position with no working stop or
 * no strategy behind it, the journal's age, and the MT5 snapshot's readings
 * where MT5 is one of the venues.
 *
 * Four controls, in the order somebody reaches for them: what needs attention,
 * how this looks, what it is reading, who is reading it.
 */
export default function TopBar({
  needle,
  onNeedle,
  book,
  venues,
  activity,
  health,
  overview,
  choice,
  machine,
  onChoice,
  onSignedOut,
}: {
  needle: string;
  onNeedle: (needle: string) => void;
  book: Book | null;
  venues: Venues | null;
  activity: Activity | null;
  health: Health | null;
  overview: Overview | null;
  choice: Choice;
  machine: Skin;
  onChoice: (choice: Choice) => void;
  onSignedOut: () => void;
}) {
  const held = venues?.venues.flatMap((venue) => venue.positions) ?? [];
  const unprotected = held.filter((row) => !row.stop_held).length;
  const external = held.filter((row) => row.external).length;
  const past = venues?.venues.filter((venue) => venue.day.breached) ?? [];
  const halted = venues?.guard.halted ?? "";
  // The MT5 snapshot is only expected where MT5 is one of the venues.
  const mt5 = (book?.present ?? false) || (venues?.venues.some((v) => v.name === "MT5") ?? false);
  const snapshotNaked = book?.present ? book.unprotected.length : 0;
  const mismatches = book?.present ? book.mismatches.length : 0;
  const binding = book?.present ? book.caps.filter((cap) => cap.binding) : [];
  const journalStale = activity != null && (activity.age == null || activity.age > 3600);
  const journalFresh = activity != null && activity.age != null && activity.age <= 3600;

  const hot =
    unprotected > 0 ||
    external > 0 ||
    past.length > 0 ||
    halted !== "" ||
    snapshotNaked > 0 ||
    mismatches > 0 ||
    binding.length > 0;
  const warm =
    !hot &&
    (journalStale || venues == null || (mt5 && (!book?.present || (book?.stale ?? false))));
  const tone = hot ? "hot" : warm ? "warm" : "ok";
  const says = hot
    ? "Something needs attention"
    : warm
      ? "Reading, or something is going stale"
      : "Nothing is flagged";

  async function signOut() {
    try {
      await fetch("/session", { method: "DELETE" });
    } catch {
      // The cookie may already be gone, or the proxy may be down. Either way
      // the next read answers the question, so there is nothing to report.
    }
    onSignedOut();
  }

  return (
    <header className="topbar">
      <div className="search">
        <Glass />
        <input
          type="search"
          value={needle}
          placeholder="Search feeds, rules, gates"
          aria-label="Search this page"
          onChange={(event) => onNeedle(event.target.value)}
        />
      </div>

      <div className="topbar-tools">
        <Pop label={says} className={`badge ${tone}`} face={hot ? <Bang /> : <Tick />}>
          <h3>Desk state</h3>
          <div className={`alarm-cell ${halted ? "hot" : "ok"}`}>
            <span className="dot" />
            {halted ? (
              <>
                <b>Halted</b> by the daily guard
              </>
            ) : (
              <>Daily guard not halted</>
            )}
          </div>
          <div className={`alarm-cell ${past.length ? "hot" : "ok"}`}>
            <span className="dot" />
            <b>{past.length}</b> venues past the daily loss limit
          </div>
          <div className={`alarm-cell ${unprotected ? "hot" : venues ? "ok" : "warm"}`}>
            <span className="dot" />
            {venues ? (
              <>
                <b>
                  {unprotected} of {held.length}
                </b>{" "}
                positions with no working stop
              </>
            ) : (
              <>Reading the open positions</>
            )}
          </div>
          <div className={`alarm-cell ${external ? "hot" : "ok"}`}>
            <span className="dot" />
            <b>{external}</b> positions opened by no strategy
          </div>
          {mt5 && (
            <>
              <div className={`alarm-cell ${snapshotNaked || mismatches ? "hot" : "ok"}`}>
                <span className="dot" />
                MT5: <b>{snapshotNaked}</b> with no stop, <b>{mismatches}</b> disagreements
              </div>
              <div className={`alarm-cell ${!book?.present || book.stale ? "warm" : "ok"}`}>
                <span className="dot" />
                MT5 snapshot <b>{book?.age == null ? "absent" : ago(book.age)}</b>
              </div>
            </>
          )}
          <div className={`alarm-cell ${journalStale ? "warm" : "ok"}`}>
            {/* The halo is on this dot alone and only while the journal is
                current. It is the one thing on the page saying the file
                underneath is still moving. */}
            <span className={journalFresh ? "dot live-dot" : "dot"} />
            Journal <b>{activity?.age == null ? "silent" : ago(activity.age)}</b>
          </div>
          {binding.map((cap) => (
            <div className="alarm-cell hot" key={cap.name}>
              <span className="dot" />
              <b>{cap.name}</b> binding
            </div>
          ))}
        </Pop>

        <Theme choice={choice} machine={machine} onChoice={onChoice} />

        <Pop label="What this page is reading" className="icon-btn" face={<Gear />}>
          <h3>What this page is reading</h3>
          {health?.sources.map((source) => (
            <div className="pop-row" key={source.name}>
              <span className={source.present ? undefined : "dim"}>{source.name}</span>
              <span className="spacer" />
              <span className={source.present ? "up" : "dim"}>
                {source.present ? "present" : "absent"}
              </span>
            </div>
          ))}
          {overview && (
            <p>
              Trades from {span(overview.window.first, overview.window.last)}. Every figure comes
              from the desk&apos;s own report and journal, on this machine.
            </p>
          )}
          <p>Read-only: this dashboard has no route that places, changes or cancels an order.</p>
        </Pop>

        <Pop
          label="Session"
          className="who"
          face={
            <>
              <span className="avatar" aria-hidden="true">
                ti
              </span>
              <Chevron />
            </>
          }
        >
          <h3>Session</h3>
          <p>
            One shared secret, no accounts. The dashboard asks for it only where it is reachable
            from another machine; on loopback there is nothing to sign in to.
          </p>
          <div className="pop-action">
            <button type="button" className="btn" onClick={signOut}>
              Sign out
            </button>
          </div>
        </Pop>
      </div>
    </header>
  );
}
