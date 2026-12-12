"use client";

import { Pop } from "@/components/bits";
import { Bang, Chevron, Gear, Glass, Tick } from "@/components/icons";
import Theme from "@/components/Theme";
import { ago, span } from "@/lib/format";
import type { Choice, Theme as Skin } from "@/lib/theme";
import type { Activity, Book, Health, Overview } from "@/lib/types";

/**
 * Search, the desk's state, what this page is reading, and the session.
 *
 * **The badge is the alarm strip.** The previous layout carried a row of
 * alarm cells under the toolbar; they are the same five readings, folded into
 * one badge that takes the colour of the worst of them and opens onto all of
 * them. Nothing was dropped: a position with no stop, a broker-engine
 * disagreement, the snapshot's age, the journal's age and any binding cap.
 *
 * Four controls, in the order somebody reaches for them: what needs attention,
 * how this looks, what it is reading, who is reading it.
 */
export default function TopBar({
  needle,
  onNeedle,
  book,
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
  activity: Activity | null;
  health: Health | null;
  overview: Overview | null;
  choice: Choice;
  machine: Skin;
  onChoice: (choice: Choice) => void;
  onSignedOut: () => void;
}) {
  const unprotected = book?.unprotected.length ?? 0;
  const mismatches = book?.mismatches.length ?? 0;
  const binding = book?.caps.filter((cap) => cap.binding) ?? [];
  // Three states for the journal, not two. A read that has not come back yet
  // is neither stale nor current, and colouring it amber while the first read
  // is in flight is a false alarm on the one mark whose job is to be believed.
  const journalStale = activity != null && (activity.age == null || activity.age > 3600);
  const journalFresh = activity != null && activity.age != null && activity.age <= 3600;

  const hot = unprotected > 0 || mismatches > 0 || binding.length > 0;
  const warm = !hot && (journalStale || (book?.present ?? false) === false || (book?.stale ?? false));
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
          <div className={`alarm-cell ${unprotected ? "hot" : "ok"}`}>
            <span className="dot" />
            {book?.present ? (
              <>
                <b>
                  {unprotected} of {book.positions.length}
                </b>{" "}
                positions carry no stop
              </>
            ) : (
              <>No broker snapshot</>
            )}
          </div>
          <div className={`alarm-cell ${mismatches ? "hot" : "ok"}`}>
            <span className="dot" />
            <b>{mismatches}</b> broker-engine disagreements
          </div>
          <div className={`alarm-cell ${book?.present && book.stale ? "warm" : "ok"}`}>
            <span className="dot" />
            Snapshot <b>{book?.age == null ? "absent" : ago(book.age)}</b>
          </div>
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
