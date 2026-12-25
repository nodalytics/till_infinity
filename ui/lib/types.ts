/**
 * The shapes `till_infinity/node/api/data.py` returns.
 *
 * Hand-mirrored from the dataclasses rather than generated, and that is the
 * one thing to keep in mind when changing either side: the service publishes
 * an OpenAPI document at `/api/openapi.json`, so a field renamed in Python and
 * not here shows up as `undefined` in a cell rather than as a build error.
 * `npm run typecheck` cannot catch it; reading the dataclass can.
 */

export interface Window {
  since: number | null;
  until: number | null;
  days: number | null;
  first: number | null;
  last: number | null;
}

/** One `report.Group`. Every field is a property of that class. */
export interface Group {
  name: string;
  count: number;
  wins: number;
  win_rate: number;
  mean_r: number;
  total_r: number;
  profit: number;
  median_seconds: number;
  enough: boolean;
  verdict: string;
  /** Standard error of `mean_r`; `null` under two trades. */
  se_r: number | null;
}

/**
 * One closed trade. `r`, `won`, `profit` and `risk_money` come from
 * `report.Trade`; the prices are read off the journal afterwards and are
 * `null` when the record does not carry them.
 */
export interface Trade {
  /** The position id. One row of `positions`, so decision and outcome are one. */
  key: string;
  strategy: string;
  /** From the entry order's `rule=` tag, so this splits from `strategy`. */
  rule: string;
  feed: string;
  symbol: string;
  side: string;
  mode: string;
  profit: number;
  risk_money: number;
  r: number;
  won: boolean;
  /** 0 while the position is open: `ts_closed` is unset there. */
  seconds: number;
  /** The rule's own reason, from the entry order's tags. */
  why: string;
  opened: number;
  closed: number;
  entry_price: number | null;
  exit_price: number | null;
  level_price: number | null;
  stop_vol: number | null;
}

export interface EquityPoint {
  index: number;
  time: number;
  r: number;
  profit: number;
  cumulative_r: number;
  cumulative_profit: number;
}

export interface Decline {
  gate: string;
  count: number;
  share: number;
}

export interface Overview {
  window: Window;
  overall: Group;
  by_strategy: Group[];
  by_feed: Group[];
  by_rule: Group[];
  declines: Decline[];
  equity: EquityPoint[];
  trades: Trade[];
  modes: string[];
  strategies: string[];
  feeds: string[];
  /** The count below which no rate is characterised. */
  enough: number;
  measured: Measured[];
}

/** A research figure beside a live one. Every field is `null` when none exists. */
export interface Measured {
  strategy: string;
  trades: number | null;
  win_rate: number | null;
  mean_r: number | null;
  se_r: number | null;
  hold_seconds: number | null;
  source: string;
}

/** A price the desk actually traded at. Refusals carry no price, so no count. */
export interface LevelLine {
  price: number;
  label: string;
  traded: number;
}

export interface Event {
  time: number;
  kind: string;
  strategy: string;
  feed: string;
  gate: string;
  title: string;
  why: string;
}

export interface Pulse {
  strategy: string;
  taken: number;
  refused: number;
  last_seen: number | null;
  feeds: string[];
  gates: Decline[];
}

export interface Activity {
  hours: number;
  now: number;
  /** Seconds since the newest trading entry. `null` when there are none. */
  age: number | null;
  taken: number;
  refused: number;
  strategies: Pulse[];
  gates: Decline[];
  recent: Event[];
}

export interface Position {
  ticket: string;
  symbol: string;
  feed: string;
  side: string;
  volume: number;
  entry: number | null;
  price: number | null;
  stop: number | null;
  target: number | null;
  profit: number | null;
  opened: number | null;
  magic: number | null;
  protected: boolean;
}

export interface AccountView {
  currency: string;
  balance: number | null;
  equity: number | null;
  margin: number | null;
  free_margin: number | null;
  leverage: number | null;
}

export interface Cap {
  name: string;
  used: number;
  ceiling: number | null;
  unit: string;
  binding: boolean;
  note: string;
}

export interface Mismatch {
  where: string;
  symbol: string;
  side: string;
  ticket: string;
  detail: string;
}

export interface Book {
  present: boolean;
  taken_at: number | null;
  age: number | null;
  stale: boolean;
  account: AccountView;
  positions: Position[];
  unprotected: Position[];
  engine_open: number;
  mismatches: Mismatch[];
  caps: Cap[];
  currencies: Record<string, number>;
  message: string;
}

export interface Series {
  feed: string;
  interval: string;
  source: string;
  venue: string;
  bars: number | null;
  first: number | null;
  last: number | null;
}

export interface Bar {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
}

export interface Marker {
  time: number;
  price: number;
  kind: "entry" | "exit";
  side: string;
  strategy: string;
  r: number;
  label: string;
}

export interface Chart {
  feed: string;
  interval: string;
  source: string;
  venue: string;
  bars: Bar[];
  markers: Marker[];
  levels: LevelLine[];
  message: string;
}

export interface SourceState {
  name: string;
  kind: string;
  path: string;
  present: boolean;
  detail: string;
}

/** Four indexed counts. Cheap enough that the healthcheck reads them always. */
export interface Counts {
  orders: number;
  positions: number;
  closed: number;
  /** Unix seconds of the newest closed position; 0 when none. */
  last_closed: number;
}

export interface Health {
  sources: SourceState[];
  counts: Counts;
  trades: number;
  message: string;
}

/** What the controls at the top of the page are set to. */
export interface Filters {
  days: number | null;
  mode: string;
  strategy: string;
  feed: string;
}

/** `desk.Balance`: one currency of one venue's account, latest row. */
export interface Balance {
  currency: string;
  total: number | null;
  free: number | null;
  locked: number | null;
}

/** `desk.Day`: today, UTC, against the daily loss limit. */
export interface Day {
  date: string;
  realised: number;
  closed: number;
  won: number;
  currency: string;
  opening: number | null;
  /** `null` when the API was not given `TRADING_DAILY_LOSS_FRACTION`. */
  fraction: number | null;
  limit: number | null;
  used: number | null;
  breached: boolean;
}

/** `desk.Held`: one open position from the record, with its working stop. */
export interface Held {
  position_id: string;
  venue: string;
  instrument: string;
  strategy: string;
  rule: string;
  side: string;
  quantity: number | null;
  entry: number | null;
  stop: number | null;
  /** "venue", "emulated" (held by the node) or "" when no stop is working. */
  stop_held: string;
  opened: number;
  external: boolean;
}

export interface Desk {
  strategy: string;
  taken: number;
  refused: number;
  last_seen: number | null;
  open: number;
}

export interface VenueView {
  name: string;
  balances: Balance[];
  as_of: number | null;
  day: Day;
  positions: Held[];
  desks: Desk[];
  /** `is_open` rows the node neither held at its last start nor touched since. */
  stale: Held[];
}

/** `desk.Guard`: the daily guard's persisted state, one key for the whole node. */
export interface Guard {
  present: boolean;
  date: string;
  current: boolean;
  realised: number | null;
  opening: number | null;
  halted: string;
}

export interface Venues {
  now: number;
  date: string;
  venues: VenueView[];
  guard: Guard;
  active_hours: number;
  message: string;
  configured: string[];
  /** The node's last start; `null` before the persister has recorded one. */
  started: number | null;
}
