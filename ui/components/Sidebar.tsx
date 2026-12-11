"use client";

import { Pop } from "@/components/bits";
import { Candles, Ledger, Panels, Sliders } from "@/components/icons";

export type View = "overview" | "charts" | "journal";

/** The cards Customize panels can turn off, and where each one lives. */
export const CARDS: { id: string; label: string; view: View }[] = [
  { id: "account", label: "Account tiles", view: "overview" },
  { id: "feeds", label: "Feeds", view: "overview" },
  { id: "equity", label: "Realised curve", view: "overview" },
];

const NAV: { id: View; label: string; icon: React.ReactNode }[] = [
  { id: "overview", label: "Overview", icon: <Panels /> },
  { id: "charts", label: "Charts", icon: <Candles /> },
  { id: "journal", label: "Journal", icon: <Ledger /> },
];

/**
 * Three places to be, and the switch for what each one shows.
 *
 * Three rather than one page per panel: the desk has six panels and a nav of
 * six would be a list of tables. Overview is the question somebody opens this
 * to ask, Charts is the one view that needs the whole width, and Journal is
 * the record, with its own tabs.
 */
export default function Sidebar({
  view,
  onView,
  off,
  onOff,
}: {
  view: View;
  onView: (view: View) => void;
  off: string[];
  onOff: (off: string[]) => void;
}) {
  const here = CARDS.filter((card) => card.view === view);

  return (
    <nav className="sidebar" aria-label="Sections">
      <h1 className="brand">
        {/* The mark is a CSS background, so the build can see the reference
            and `public/` reaches the standalone output. `aria-label` carries
            the name an `<svg>`'s own title would. */}
        <span className="mark" role="img" aria-label="Till Infinity" />
        Till Infinity
      </h1>

      <div className="nav">
        {NAV.map((item) => (
          <button
            key={item.id}
            type="button"
            className="nav-item"
            aria-current={view === item.id ? "page" : undefined}
            onClick={() => onView(item.id)}
          >
            {item.icon}
            {item.label}
          </button>
        ))}
      </div>

      <div className="nav-foot">
        <Pop
          label="Customize panels"
          className="nav-item"
          where="pop-up pop-left"
          face={
            <>
              <Sliders />
              Customize panels
            </>
          }
        >
          <h3>Cards on this page</h3>
          {here.length === 0 ? (
            <p>
              The Journal shows one panel at a time. Pick it with the tabs at the top of the page.
            </p>
          ) : (
            here.map((card) => (
              <label className="check" key={card.id}>
                <input
                  type="checkbox"
                  checked={!off.includes(card.id)}
                  onChange={() =>
                    onOff(
                      off.includes(card.id)
                        ? off.filter((id) => id !== card.id)
                        : [...off, card.id],
                    )
                  }
                />
                {card.label}
              </label>
            ))
          )}
          <p>Kept in this browser. Nothing here changes what the desk reads or trades.</p>
        </Pop>
      </div>
    </nav>
  );
}
