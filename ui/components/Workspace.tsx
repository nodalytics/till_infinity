"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import Chart, { type Toggles } from "@/components/Chart";
import Equity from "@/components/Equity";
import Fault from "@/components/Fault";
import Hollow from "@/components/Hollow";
import Sidebar, { type View } from "@/components/Sidebar";
import SignIn from "@/components/SignIn";
import { SkeletonChart, SkeletonPanel } from "@/components/Skeleton";
import Tiles from "@/components/Tiles";
import VenuesPanel from "@/components/Venues";
import TopBar from "@/components/TopBar";
import Watchlist from "@/components/Watchlist";
import { Empty, Picker, Pop } from "@/components/bits";
import {
  Ban,
  Bands as BandsMark,
  Flag,
  NoBars,
  Pen,
  Pulse,
  Rows,
  Sliders,
  Wave,
} from "@/components/icons";
import Activity from "@/components/panels/Activity";
import Performance from "@/components/panels/Performance";
import Positions from "@/components/panels/Positions";
import Refusals from "@/components/panels/Refusals";
import Trades from "@/components/panels/Trades";
import {
  fetchActivity,
  fetchBook,
  fetchChart,
  fetchHealth,
  fetchOverview,
  fetchSeries,
  fetchVenues,
  needsSignIn,
} from "@/lib/api";
import { span } from "@/lib/format";
import { hidden, remember } from "@/lib/prefs";
import {
  crossfade,
  remember as rememberTheme,
  stored,
  system,
  type Choice,
  type Theme as Skin,
} from "@/lib/theme";
import type {
  Activity as ActivityData,
  Book,
  Chart as ChartData,
  Filters,
  Health,
  Overview,
  Series,
  Venues,
} from "@/lib/types";

const WINDOWS: { label: string; days: number | null }[] = [
  { label: "Last 24 hours", days: 1 },
  { label: "Last 7 days", days: 7 },
  { label: "Last 30 days", days: 30 },
  { label: "Last 90 days", days: 90 },
  { label: "Every trade", days: null },
];

/** How often the activity panel re-reads. A local sqlite file, not a service. */
const PULSE = 15_000;

/** Interval names in seconds, so the buttons run short to long. */
const SECONDS: Record<string, number> = {
  "1m": 60,
  "3m": 180,
  "5m": 300,
  "15m": 900,
  "30m": 1800,
  "1h": 3600,
  "2h": 7200,
  "4h": 14400,
  "1d": 86400,
  "1w": 604800,
};
const STEP = (name: string) => SECONDS[name] ?? 0;

type Tab = "activity" | "performance" | "trades" | "refusals" | "positions";

const TITLES: Record<View, string> = {
  overview: "Overview",
  charts: "Charts",
  journal: "Journal",
};

export default function Workspace() {
  const [view, setView] = useState<View>("overview");
  const [needle, setNeedle] = useState("");
  const [off, setOff] = useState<string[]>([]);

  /**
   * The appearance choice, and what the machine itself asks for.
   *
   * Two facts rather than one, because they answer different questions and
   * disagreeing with each other is the normal case: `choice` is what the
   * viewer picked, `machine` is what their system says, and the control's
   * "follow my system" row has to report the second even while the first is
   * overriding it. The half actually on screen is derived from the pair.
   *
   * Both start at their server-rendered values and are corrected in an effect,
   * because `localStorage` and `matchMedia` do not exist while the page is
   * being rendered on the server. **Nothing visible waits on that.** The theme
   * itself is already right before first paint - the boot script in
   * `app/layout.tsx` has set `data-theme`, or left it off so the stylesheet's
   * media query answers - and the control's glyph follows the document in CSS.
   * `skin` is here for the chart canvas, which is pixels and cannot.
   */
  const [choice, setChoice] = useState<Choice>("system");
  const [machine, setMachine] = useState<Skin>("light");
  const skin: Skin = choice === "system" ? machine : choice;

  const [mode, setMode] = useState<string>("");
  const [strategy, setStrategy] = useState("");
  const [days, setDays] = useState<number | null>(null);
  const filters: Filters = useMemo(
    () => ({ days, mode, strategy, feed: "" }),
    [days, mode, strategy],
  );

  const [overview, setOverview] = useState<Overview | null>(null);
  const [health, setHealth] = useState<Health | null>(null);
  const [series, setSeries] = useState<Series[]>([]);
  const [book, setBook] = useState<Book | null>(null);
  const [venues, setVenues] = useState<Venues | null>(null);
  const [activity, setActivity] = useState<ActivityData | null>(null);
  const [activityHours, setActivityHours] = useState(6);
  const [refreshed, setRefreshed] = useState<number | null>(null);
  const [failed, setFailed] = useState("");
  const [locked, setLocked] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [unit, setUnit] = useState<"r" | "money">("r");
  /**
   * Has the catalogue listing come back yet?
   *
   * `series` starts empty and is also empty when this machine holds no bars,
   * so the two cannot be told apart from its length. Without this the chart
   * asserts "no bar catalogue on this machine" for the second or two before
   * the listing arrives - a settled answer, stated while the question is still
   * open, and `data.series()` groups a 300MB table to answer it.
   */
  const [sourced, setSourced] = useState(false);

  const [feed, setFeed] = useState("");
  const [interval, setInterval] = useState("");
  const [chart, setChart] = useState<ChartData | null>(null);

  const [tab, setTab] = useState<Tab>("activity");
  const [toggles, setToggles] = useState<Toggles>({
    markers: true,
    refusals: false,
    levels: false,
    ma: false,
    bands: false,
    vol: false,
    drawing: false,
  });

  // Read in an effect, never during render: the server renders with every
  // card shown, so reading storage while rendering would make the first
  // client pass disagree with it.
  useEffect(() => setOff(hidden()), []);

  // ---- appearance --------------------------------------------------------
  /**
   * What the machine asks for, now and whenever it changes.
   *
   * The listener runs whatever the viewer has chosen, because the control
   * names the machine's setting on its "follow my system" row even while that
   * row is not the selected one. The stylesheet already tracks
   * `prefers-color-scheme` on its own, so this is not what keeps the page
   * right; it is what keeps that sentence true and what tells the chart canvas
   * to read the palette again, since the canvas holds colours rather than
   * referring to tokens.
   */
  useEffect(() => {
    setChoice(stored());
    setMachine(system());
    let media: MediaQueryList | null = null;
    const follow = () => setMachine(system());
    try {
      media = window.matchMedia("(prefers-color-scheme: dark)");
      media.addEventListener("change", follow);
    } catch {
      media = null;
    }
    return () => media?.removeEventListener("change", follow);
  }, []);

  const pick = useCallback((next: Choice) => {
    // `crossfade` rather than `apply`: it turns a colour transition on for the
    // length of the flip and off again, so the surfaces travel between the two
    // palettes instead of cutting. The chart recolours in its own effect and
    // lands inside the same window.
    crossfade(next);
    rememberTheme(next);
    setChoice(next);
  }, []);

  function hide(next: string[]) {
    setOff(next);
    remember(next);
  }

  // ---- first load --------------------------------------------------------
  useEffect(() => {
    const abort = new AbortController();
    Promise.all([fetchHealth(abort.signal), fetchSeries(abort.signal)])
      .then(([state, rows]) => {
        setHealth(state);
        setSeries(rows);
        setSourced(true);
      })
      .catch((error: unknown) => {
        if (abort.signal.aborted) return;
        if (needsSignIn(error)) setLocked(true);
        else setFailed(describe(error));
      });
    return () => abort.abort();
  }, [attempt]);

  useEffect(() => {
    const abort = new AbortController();
    fetchOverview(filters, abort.signal)
      .then((found) => {
        setOverview(found);
        setLocked(false);
      })
      .catch((error: unknown) => {
        if (abort.signal.aborted) return;
        if (needsSignIn(error)) setLocked(true);
        else setFailed(describe(error));
      });
    return () => abort.abort();
  }, [filters, attempt]);

  // ---- the activity pulse ------------------------------------------------
  useEffect(() => {
    let alive = true;
    const read = () => {
      fetchActivity(activityHours)
        .then((found) => {
          if (!alive) return;
          setActivity(found);
          setRefreshed(Date.now());
        })
        .catch(() => {
          // A failed pulse leaves the last reading and its age on screen,
          // which keeps getting older. That is the honest render.
        });
    };
    read();
    const timer = window.setInterval(read, PULSE);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, [activityHours]);

  // ---- the book, every venue ---------------------------------------------
  // Re-read on the pulse: positions, today's P&L and the halt are the figures
  // read for being current. A failed read keeps the last one on screen.
  useEffect(() => {
    let alive = true;
    const read = () => {
      fetchVenues()
        .then((found) => alive && setVenues(found))
        .catch(() => {});
      fetchBook()
        .then((found) => alive && setBook(found))
        .catch(() => {});
    };
    read();
    const timer = window.setInterval(read, PULSE);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, [attempt]);

  // ---- which feed and interval ------------------------------------------
  const feeds = useMemo(() => [...new Set(series.map((row) => row.feed))], [series]);
  const traded = useMemo(() => {
    const counts = new Map<string, number>();
    for (const group of overview?.by_feed ?? []) counts.set(group.name, group.count);
    return counts;
  }, [overview]);

  const current =
    feed ||
    [...feeds].sort((a, b) => (traded.get(b) ?? 0) - (traded.get(a) ?? 0) || a.localeCompare(b))[0] ||
    "";
  // One button per interval. Three sources can hold the same feed at the same
  // interval - the sqlite store carries seven venues and both parquet
  // catalogues overlap it - and a row of duplicate labels is unreadable. The
  // source with the latest coverage wins, which is also the one whose candles
  // reach the trades.
  const options = useMemo(() => {
    const best = new Map<string, Series>();
    for (const row of series) {
      if (row.feed !== current) continue;
      const held = best.get(row.interval);
      if (!held || (row.last ?? 0) > (held.last ?? 0)) best.set(row.interval, row);
    }
    return [...best.values()].sort((a, b) => STEP(a.interval) - STEP(b.interval));
  }, [series, current]);
  // The default interval is the one whose best source reaches furthest
  // forward, because that is the one whose candles reach the trades: the
  // sqlite store stops in August and the 5-minute catalogue runs to today, so
  // defaulting to a "nice" interval like 15m lands on an empty chart.
  const picked =
    options.find((row) => row.interval === interval) ??
    [...options].sort((a, b) => (b.last ?? 0) - (a.last ?? 0))[0];

  useEffect(() => {
    if (!picked) {
      setChart(null);
      return;
    }
    const abort = new AbortController();
    fetchChart(current, picked.interval, picked.source, filters, abort.signal)
      .then(setChart)
      .catch((error: unknown) => {
        if (abort.signal.aborted) return;
        if (needsSignIn(error)) setLocked(true);
        else setFailed(describe(error));
      });
    return () => abort.abort();
  }, [current, picked, filters, attempt]);

  // ---- render ------------------------------------------------------------
  const hollow = health != null && health.trades === 0;
  const held = venues?.venues.flatMap((venue) => venue.positions) ?? [];
  const unprotected = held.filter((row) => !row.stop_held).length;
  const windowLabel = WINDOWS.find((option) => option.days === days)?.label ?? "Every trade";

  function retry() {
    setFailed("");
    setAttempt((n) => n + 1);
  }

  return (
    <div className="page">
      <div className="shell">
        <Sidebar view={view} onView={setView} off={off} onOff={hide} />

        <main className="main">
          <TopBar
            needle={needle}
            onNeedle={setNeedle}
            book={book}
            venues={venues}
            activity={activity}
            health={health}
            overview={overview}
            choice={choice}
            machine={machine}
            onChoice={pick}
            onSignedOut={() => {
              setLocked(true);
              setAttempt((n) => n + 1);
            }}
          />

          <div className="page-head enter">
            <h1>{TITLES[view]}</h1>
            <span className="spacer" />
            <Picker label={windowLabel}>
              <h3>Window</h3>
              {WINDOWS.map((option) => (
                <label className="check" key={option.label}>
                  <input
                    type="radio"
                    name="window"
                    checked={days === option.days}
                    onChange={() => setDays(option.days)}
                  />
                  {option.label}
                </label>
              ))}
              {overview && overview.modes.length > 1 && (
                <>
                  <h3>Mode</h3>
                  <label className="check">
                    <input
                      type="radio"
                      name="mode"
                      checked={!mode}
                      onChange={() => setMode("")}
                    />
                    Paper and live together
                  </label>
                  {overview.modes.map((name) => (
                    <label className="check" key={name}>
                      <input
                        type="radio"
                        name="mode"
                        checked={mode === name}
                        onChange={() => setMode(name)}
                      />
                      {name}
                    </label>
                  ))}
                </>
              )}
              {overview && overview.strategies.length > 0 && (
                <>
                  <h3>Strategy</h3>
                  <select
                    className="pick"
                    aria-label="Strategy"
                    value={strategy}
                    onChange={(event) => setStrategy(event.target.value)}
                  >
                    <option value="">Every strategy</option>
                    {overview.strategies.map((name) => (
                      <option key={name} value={name}>
                        {name}
                      </option>
                    ))}
                  </select>
                </>
              )}
            </Picker>
          </div>

          {locked ? (
            <div className="state">
              <SignIn
                onDone={() => {
                  setLocked(false);
                  setFailed("");
                  setAttempt((n) => n + 1);
                }}
              />
            </div>
          ) : failed ? (
            <div className="state">
              <Fault detail={failed} onRetry={retry} />
            </div>
          ) : hollow && health ? (
            <div className="state">
              <Hollow health={health} />
            </div>
          ) : view === "overview" ? (
            <>
              {!off.includes("account") && <Tiles venues={venues} overview={overview} />}

              {!off.includes("venues") && (
                <section className="card enter" style={{ "--i": 1 } as React.CSSProperties}>
                  <div className="card-head">
                    <h2>Venues</h2>
                    <span className="spacer" />
                    <span className="dim">{venues ? `${venues.date}, UTC` : ""}</span>
                  </div>
                  {venues ? (
                    <VenuesPanel data={venues} needle={needle} />
                  ) : (
                    <SkeletonPanel caption="Reading the venues" stats={0} rows={3} cells={6} />
                  )}
                </section>
              )}

              {!off.includes("feeds") && (
                <section className="card enter" style={{ "--i": 2 } as React.CSSProperties}>
                  <div className="card-head">
                    <h2>Feeds</h2>
                    <span className="spacer" />
                    <span className="dim">
                      {overview ? span(overview.window.first, overview.window.last) : ""}
                    </span>
                  </div>
                  {overview ? (
                    <Watchlist
                      feeds={overview.by_feed}
                      series={series}
                      picked={current}
                      pooled={overview.overall.win_rate}
                      needle={needle}
                      onPick={(name) => {
                        setFeed(name);
                        setInterval("");
                        setView("charts");
                      }}
                    />
                  ) : (
                    <SkeletonPanel caption="Reading the feeds" stats={0} rows={6} cells={5} />
                  )}
                </section>
              )}

              {!off.includes("equity") && (
                <section className="card enter" style={{ "--i": 3 } as React.CSSProperties}>
                  <div className="card-head">
                    <h2>Realised, cumulative</h2>
                    <span className="spacer" />
                    <Picker label={unit === "r" ? "In R" : "In money"}>
                      <h3>Unit</h3>
                      <label className="check">
                        <input
                          type="radio"
                          name="unit"
                          checked={unit === "r"}
                          onChange={() => setUnit("r")}
                        />
                        R, in units of risk
                      </label>
                      <label className="check">
                        <input
                          type="radio"
                          name="unit"
                          checked={unit === "money"}
                          onChange={() => setUnit("money")}
                        />
                        Money, every venue added
                      </label>
                    </Picker>
                  </div>
                  {!overview ? (
                    <SkeletonPanel caption="Reading the journal" stats={0} rows={5} cells={2} />
                  ) : overview.equity.length === 0 ? (
                    <Empty>No closed trades in this window.</Empty>
                  ) : (
                    <>
                      <Equity points={overview.equity} unit={unit} />
                      <p className="note">
                        Ordered by close, because a trade contributes nothing until it closes.
                      </p>
                    </>
                  )}
                </section>
              )}
            </>
          ) : view === "charts" ? (
            <section className="card enter">
              <div className="card-head">
                <select
                  className="pick"
                  aria-label="Feed"
                  value={current}
                  onChange={(event) => {
                    setFeed(event.target.value);
                    setInterval("");
                  }}
                >
                  {feeds.length === 0 && (
                    <option value="">
                      {sourced || failed ? "No catalogue" : "Reading catalogues"}
                    </option>
                  )}
                  {[...feeds]
                    .sort(
                      (a, b) => (traded.get(b) ?? 0) - (traded.get(a) ?? 0) || a.localeCompare(b),
                    )
                    .map((name) => (
                      <option key={name} value={name}>
                        {name}
                        {traded.get(name) ? ` · ${traded.get(name)} closed` : ""}
                      </option>
                    ))}
                </select>
                <span className="group">
                  {options.map((row) => (
                    <button
                      key={`${row.source}:${row.interval}`}
                      type="button"
                      className="btn"
                      aria-pressed={picked?.interval === row.interval}
                      onClick={() => setInterval(row.interval)}
                      title={`${row.venue.toLowerCase()}, ${row.source}`}
                    >
                      {row.interval}
                    </button>
                  ))}
                </span>
                <span className="spacer" />
                <Pop
                  label="Chart layers"
                  className="btn btn-icon"
                  where="pop-left"
                  face={<Sliders />}
                >
                  <h3>Layers</h3>
                  <Layer
                    on={toggles.markers}
                    label="Trade entries and exits"
                    onClick={() => setToggles((t) => ({ ...t, markers: !t.markers }))}
                  >
                    <Flag />
                  </Layer>
                  <Layer
                    on={toggles.refusals}
                    label="Where a gate refused a trade"
                    onClick={() => setToggles((t) => ({ ...t, refusals: !t.refusals }))}
                  >
                    <Ban />
                  </Layer>
                  <Layer
                    on={toggles.levels}
                    label="Levels the desk traded"
                    onClick={() => setToggles((t) => ({ ...t, levels: !t.levels }))}
                  >
                    <Rows />
                  </Layer>
                  <Layer
                    on={toggles.ma}
                    label="Means over 20 and 50 bars"
                    onClick={() => setToggles((t) => ({ ...t, ma: !t.ma }))}
                  >
                    <Wave />
                  </Layer>
                  <Layer
                    on={toggles.bands}
                    label="20-bar mean with a 2x ATR cushion"
                    onClick={() => setToggles((t) => ({ ...t, bands: !t.bands }))}
                  >
                    <BandsMark />
                  </Layer>
                  <Layer
                    on={toggles.vol}
                    label="Realised volatility, bps a bar"
                    onClick={() => setToggles((t) => ({ ...t, vol: !t.vol }))}
                  >
                    <Pulse />
                  </Layer>
                  <Layer
                    on={toggles.drawing}
                    label="Click the chart to place a horizontal line"
                    onClick={() => setToggles((t) => ({ ...t, drawing: !t.drawing }))}
                  >
                    <Pen />
                  </Layer>
                </Pop>
              </div>

              <div className="chartwrap">
                {chart && chart.bars.length > 0 ? (
                  <div className="chart-fade">
                    <Chart data={chart} theme={skin} toggles={toggles} />
                  </div>
                ) : chart?.message || (sourced && series.length === 0) ? (
                  // A named reason, not a skeleton: this is a settled state,
                  // and a placeholder that pulses for ever reads as a read
                  // that never finishes.
                  <div className="state">
                    <div className="notice">
                      <h2>
                        <span className="notice-glyph" aria-hidden="true">
                          <NoBars />
                        </span>
                        No candles to draw
                      </h2>
                      <p>{chart?.message || "No bar catalogue on this machine."}</p>
                    </div>
                  </div>
                ) : (
                  <SkeletonChart caption={`Reading candles for ${current || "this feed"}`} />
                )}
              </div>

              {picked && (
                <p className="note">
                  {current} {picked.interval}, from the {picked.source} catalogue on{" "}
                  {picked.venue.toLowerCase()}
                  {chart && chart.bars.length > 0
                    ? `. ${chart.bars.length.toLocaleString("en-GB")} candles`
                    : ""}
                  {chart && chart.markers.length > 0 ? `, ${chart.markers.length / 2} trades` : ""}
                                    . Shift-drag the chart to measure a move.
                </p>
              )}
            </section>
          ) : (
            <>
              <div className="tabs" role="tablist">
                <TabButton id="activity" tab={tab} set={setTab} label="Activity">
                  {activity && activity.refused > 0 && <span className="pip">{activity.refused}</span>}
                </TabButton>
                <TabButton id="trades" tab={tab} set={setTab} label="Trades">
                  {overview && <span className="pip">{overview.overall.count}</span>}
                </TabButton>
                <TabButton id="performance" tab={tab} set={setTab} label="Performance" />
                <TabButton id="refusals" tab={tab} set={setTab} label="Refusals" />
                <TabButton id="positions" tab={tab} set={setTab} label="Positions">
                  {unprotected > 0 ? (
                    <span className="pip pip-alarm">{unprotected}</span>
                  ) : venues ? (
                    <span className="pip">{held.length}</span>
                  ) : null}
                </TabButton>
              </div>

              {/* Keyed on the tab, so the content fades in rather than
                  cutting. React remounts the subtree on a new key, which is
                  what replays the animation. */}
              <section className="card" role="tabpanel" key={tab}>
                {!overview ? (
                  <SkeletonPanel caption="Reading the journal" />
                ) : (
                  <div className="panel-swap">
                    {tab === "performance" ? (
                      <Performance overview={overview} unit={unit} onUnit={setUnit} />
                    ) : tab === "trades" ? (
                      <Trades trades={overview.trades} needle={needle} />
                    ) : tab === "refusals" ? (
                      <Refusals
                        declines={overview.declines}
                        taken={overview.overall.count}
                        needle={needle}
                      />
                    ) : tab === "activity" ? (
                      activity ? (
                        <Activity
                          activity={activity}
                          hours={activityHours}
                          onHours={setActivityHours}
                          refreshed={refreshed}
                          needle={needle}
                        />
                      ) : (
                        <SkeletonPanel caption="Reading the journal" stats={3} rows={5} />
                      )
                    ) : tab === "positions" ? (
                      venues ? (
                        <Positions book={book} venues={venues} needle={needle} />
                      ) : (
                        <SkeletonPanel caption="Reading the open positions" stats={0} rows={4} />
                      )
                    ) : (
                      <SkeletonPanel caption="Reading the ledger" stats={0} rows={6} />
                    )}
                  </div>
                )}
              </section>
            </>
          )}

          <footer className="foot">
            {overview && <span>{span(overview.window.first, overview.window.last)}</span>}
            <span>
              Read-only. Every figure comes from the desk&apos;s own report and the journal, on this
              machine.
            </span>
          </footer>
        </main>
      </div>
    </div>
  );
}

function describe(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function TabButton({
  id,
  tab,
  set,
  label,
  children,
}: {
  id: Tab;
  tab: Tab;
  set: (tab: Tab) => void;
  label: string;
  children?: React.ReactNode;
}) {
  return (
    <button
      type="button"
      role="tab"
      className="tab"
      aria-selected={tab === id}
      onClick={() => set(id)}
    >
      {label}
      {children}
    </button>
  );
}

/** One chart layer, named rather than left as an icon to decode. */
function Layer({
  on,
  label,
  onClick,
  children,
}: {
  on: boolean;
  label: string;
  onClick: () => void;
  children: React.ReactNode;
}) {
  return (
    <label className="check">
      <input type="checkbox" checked={on} onChange={onClick} />
      {children}
      {label}
    </label>
  );
}
