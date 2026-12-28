"""Short a coin's USDT perp six hours after Upbit opens a KRW market for it, long beta x BTC.

quant-research `research/specs/2026-12-28-upbit-listing-short.md` is the frozen rule and
`research/ideas/refmine_events.py` the arithmetic it was measured with; the functions here
replicate that arithmetic. Off unless named in `TRADING_STRATEGIES`.
"""

from __future__ import annotations

import itertools
import json
import math
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
from nautilus_trader.common.component import LiveClock
from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.enums import OrderSide, PositionSide, TimeInForce
from nautilus_trader.model.identifiers import ClientOrderId, InstrumentId
from nautilus_trader.model.objects import Currency
from nautilus_trader.trading.strategy import Strategy

from ...risk.overlap import holder
from ...risk.upbit_listing import HALT_KEY, Switch, bound_hit, stale
from .._record import guarded, refusal
from ..room._calls import ceil_to, floor_to
from . import _upbit

RULE = _upbit.LISTING
STATE_KEY = "upbit_listing:state"
HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS
#: `refmine_events.STABLE`, the measurement's stablecoins.
STABLE = frozenset(
    {"USDT", "USDC", "USDE", "USD1", "FDUSD", "TUSD", "DAI", "USDS", "RLUSD", "PYUSD", "USD0",
     "BUSD"}
)  # fmt: skip
ENTRY_LAG_MS = 6 * HOUR_MS
RELIST_GAP_MS = 30 * DAY_MS
PERP_AGE_MS = DAY_MS
HOLD_MS = 168 * HOUR_MS
#: The assumed per-side cost on the coin, the unit the fill against the close is logged in.
SIDE_COST = 0.001
STOP = 0.5
SIZE_SHARE = 1 / 150
BETA_HOURS, BETA_GAP_HOURS, BETA_MIN = 60 * 24, 72, 20
#: A last settlement older than this at the entry close is no quote.
QUOTE_AGE_MS = 9 * HOUR_MS
#: A market noticed with no candle for this long is dropped.
CANDLE_WAIT_MS = 7 * DAY_MS
COUNTS = (
    "polls", "poll_failed", "seeded", "noticed", "listings", "relistings", "not_listing",
    "stable", "no_candle", "late", "already_open", "book_halt", "max_open", "stale_upbit",
    "stale_bars", "stale_funding", "no_perp", "no_instrument", "below_minimum",
    "hedge_below_minimum", "margin", "held_elsewhere", "entries", "entry_refused", "stopped",
    "held_out", "bound", "closed", "mark_failed",
)  # fmt: skip
USDT = Currency.from_str("USDT")


class UpbitListingConfig(StrategyConfig, frozen=True):
    """`instrument_id` is BTCUSDT's perp on the first of `venues`, where the desk runs."""

    instrument_id: InstrumentId
    #: USDT the book trades from; 0 refuses to start.
    sleeve: float = 0.0
    #: Binance USD-M and Bybit linear venues, in tie-break order.
    venues: tuple[str, ...] = _upbit.DEFAULT_VENUES
    poll_seconds: float = 60.0
    #: After the entry close, so the venue has published the closed bar and the settlement.
    entry_delay_seconds: float = 20.0
    #: Past the entry close by more than this, a listing is `late` and not traded.
    entry_grace_seconds: float = 600.0
    #: Isolated at 1x puts liquidation near +100%, past the +50% stop.
    leverage: int = 1
    margin: str = "isolated"


def invalid(cfg: UpbitListingConfig) -> str:
    """Why this config cannot run, or ""; checked at start."""
    if not cfg.sleeve > 0:
        return "sleeve is 0: set TRADING_UPBIT_SLEEVE"
    if not cfg.venues:
        return "no venues"
    iid = cfg.instrument_id
    if iid.venue.value != cfg.venues[0] or not iid.symbol.value.startswith("BTCUSDT-"):
        return f"the desk runs on BTCUSDT's perp on {cfg.venues[0]}, not {iid}"
    if cfg.leverage < 1:
        return f"leverage {cfg.leverage} is under 1"
    return ""


# ---- the measured arithmetic, pure ----


def listing_start(days: Sequence[int], complete: bool) -> tuple[int, bool] | None:
    """The day the current run of daily candles began and whether it is a relisting; None when
    the run reaches past what was read, which is an old market. `days` is sorted."""
    start, relist = days[0], False
    for a, b in itertools.pairwise(days):
        if b - a > RELIST_GAP_MS:
            start, relist = b, True
    if not relist and not complete:
        return None
    return start, relist


def t0_of(hours: Sequence[int], start: int) -> int | None:
    """The first 1h candle inside the run's first day; None while none has been read."""
    after = [h for h in hours if start <= h < start + DAY_MS]
    return min(after) if after else None


def symbol_for(base: str, symbols: set[str]) -> str | None:
    for prefix in _upbit.PREFIXES:
        if f"{prefix}{base}USDT" in symbols:
            return f"{prefix}{base}USDT"
    return None


def quoted(rows: Sequence[tuple[int, float]], at_ms: int) -> float:
    """The last settled rate at or before `at_ms`, scaled to a day by its own interval
    (the gap to the one before, clipped to 1-8h; 8 for the first); nan with none in 9h."""
    before = [(t, r) for t, r in rows if t <= at_ms]
    if not before or at_ms - before[-1][0] > QUOTE_AGE_MS:
        return math.nan
    hours = (
        8.0 if len(before) == 1 else min(8.0, max(1.0, (before[-1][0] - before[-2][0]) / HOUR_MS))
    )
    return before[-1][1] * 24.0 / hours


def choose(cands: Sequence[tuple[str, str, float]]) -> tuple[str, str, float] | None:
    """`(venue, kind, quote)`: the less negative quote, Binance on a tie; the first without one."""
    if not cands:
        return None
    priced = [c for c in cands if math.isfinite(c[2])]
    if not priced:
        return cands[0]
    return max(priced, key=lambda c: (c[2], c[1] == "binance"))


def beta(coin: dict[int, float], btc: dict[int, float], entry_open: int) -> float:
    """`refmine_events.beta_at`: daily returns from hourly closes 24 apart over the 60 days
    ending 72 hours before the entry bar, OLS on BTC's, clipped to [0, 3]; 1.0 when unknown."""
    lo = entry_open - (BETA_GAP_HOURS + BETA_HOURS) * HOUR_MS
    hi = entry_open - BETA_GAP_HOURS * HOUR_MS
    both = [t for t in range(lo, hi, HOUR_MS) if t in coin and t in btc]
    if len(both) < BETA_MIN + 1:
        return 1.0
    gaps = np.diff(np.array(both)) / HOUR_MS
    step = max(1, round(24 / max(1.0, float(np.median(gaps)))))
    pick = both[::step]
    ra = np.diff(np.log([coin[t] for t in pick]))
    rb = np.diff(np.log([btc[t] for t in pick]))
    if len(ra) < BETA_MIN or np.var(rb) == 0:
        return 1.0
    return float(np.clip(np.cov(ra, rb)[0, 1] / np.var(rb, ddof=1), 0.0, 3.0))


def funding_received(
    rows: Sequence[tuple[int, float]], closes: dict[int, float], qty: float, entry_px: float,
    after_ms: int,
) -> float:  # fmt: skip
    """A short's funding: each settlement after `after_ms` at the close of its hour."""
    return sum(
        rate * qty * closes.get(t // HOUR_MS * HOUR_MS, entry_px)
        for t, rate in rows
        if t > after_ms
    )


# ---- the record ----


@dataclass(slots=True)
class Pending:
    market: str
    base: str
    t0: int
    relist: bool

    @property
    def entry_ms(self) -> int:
        return self.t0 + ENTRY_LAG_MS


@dataclass(slots=True)
class Event:
    """One listing traded. Quantities in the venue's units; money in USDT."""

    base: str
    venue: str
    kind: str
    coin: str
    hedge: str
    t0: int
    entry_ms: int
    beta: float
    notional: float
    quote: float = math.nan
    close_px: float = 0.0
    status: str = "entering"
    reason: str = ""
    opened_ms: int = 0
    coin_sold: float = 0.0
    coin_spent: float = 0.0
    coin_bought: float = 0.0
    coin_paid: float = 0.0
    hedge_bought: float = 0.0
    hedge_cost: float = 0.0
    hedge_sold: float = 0.0
    hedge_got: float = 0.0
    fees: float = 0.0
    funding: float = 0.0
    mark: float = 0.0
    stop_px: float = 0.0
    orders: dict[str, str] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return f"{self.base}-{self.t0}"

    @property
    def coin_held(self) -> float:
        return max(0.0, self.coin_sold - self.coin_bought)

    @property
    def hedge_held(self) -> float:
        return max(0.0, self.hedge_bought - self.hedge_sold)

    @property
    def entry_px(self) -> float:
        return self.coin_spent / self.coin_sold if self.coin_sold else self.close_px

    def pnl(self, coin_px: float | None = None, btc_px: float | None = None) -> float:
        """Closed legs at their fills, held legs at the prices given, less fees, plus funding."""
        coin = self.coin_spent - self.coin_paid - self.coin_held * (coin_px or self.entry_px)
        held_btc = self.hedge_held * (btc_px or self.hedge_px)
        return coin + self.hedge_got - self.hedge_cost + held_btc - self.fees + self.funding

    @property
    def hedge_px(self) -> float:
        return self.hedge_cost / self.hedge_bought if self.hedge_bought else 0.0


# ---- the reads, off the event loop ----


class _Inline:
    """An executor that runs a read where it is asked, for a backtest's clock."""

    def submit(self, fn: Callable[..., Any], *args: Any) -> Future:
        done: Future = Future()
        try:
            done.set_result(fn(*args))
        except Exception as exc:
            done.set_exception(exc)
        return done

    def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:  # noqa: ARG002
        return None


def _read(fn: Callable[[], Any]) -> tuple[Any, str]:
    """`(result, "")`, or `(None, error)`: one feed's failure must not lose the others."""
    try:
        return fn(), ""
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def poll(reader: Any, present: set[str], candidates: set[str]) -> dict[str, Any]:
    """The KRW board, and the candles of every market not on the previous poll."""
    markets = reader.krw_markets()
    asked = (set(markets) - present) | candidates if present else set()
    candles = {}
    for m in sorted(asked):
        if m.split("-", 1)[1] in STABLE:
            candles[m] = None
            continue
        (got, why) = _read(lambda m=m: (*reader.days(m), reader.hours(m)))
        candles[m] = why or got
    return {"markets": markets, "candles": candles}


def entry_reads(
    reader: Any, base: str, t0: int, entry_ms: int, venues: Sequence[tuple[str, str]]
) -> dict:
    """Per venue: the coin's symbol, whether it traded a day before t0, the entry bar, BTC's
    last close and the funding history; then the beta on the venue the quotes choose."""
    out: dict[str, Any] = {"venues": [], "errors": {}}
    entry_open = entry_ms - HOUR_MS
    for venue, kind in venues:
        row: dict[str, Any] = {"venue": venue, "kind": kind}
        out["venues"].append(row)
        symbols, why = _read(lambda kind=kind: reader.perp_symbols(kind))
        if why:
            out["errors"].setdefault("bars", f"{venue} symbols: {why}")
            continue
        symbol = symbol_for(base, symbols)
        row["symbol"] = symbol
        if symbol is None or "BTCUSDT" not in symbols:
            continue
        aged, why = _read(lambda kind=kind, s=symbol: reader.traded_by(kind, s, t0 - PERP_AGE_MS))
        coin_bars, why_c = _read(
            lambda kind=kind, s=symbol: reader.bars(kind, s, entry_open - 3 * HOUR_MS, entry_open)
        )
        btc_bars, why_b = _read(
            lambda kind=kind: reader.bars(kind, "BTCUSDT", entry_open - 3 * HOUR_MS, entry_open)
        )
        rows, why_f = _read(
            lambda kind=kind, s=symbol: reader.funding(kind, s, entry_ms - 2 * DAY_MS, entry_ms)
        )
        for feed, err in (("bars", why or why_c or why_b), ("funding", why_f)):
            if err:
                out["errors"].setdefault(feed, f"{venue}: {err}")
        if why or why_c or why_b or why_f:
            continue
        row.update(
            aged=bool(aged),
            newest=max((int(b[0]) + HOUR_MS for b in coin_bars), default=None),
            close=next((b[3] for b in coin_bars if int(b[0]) == entry_open), None),
            btc=next((b[3] for b in reversed(btc_bars)), None),
            quote=quoted(rows, entry_ms),
        )
    cands = [
        (r["venue"], r["kind"], r["quote"])
        for r in out["venues"]
        if r.get("aged") and r.get("close") and r.get("btc")
    ]
    pick = choose(cands)
    out["pick"] = pick
    if pick is not None and not out["errors"]:
        row = next(r for r in out["venues"] if r["venue"] == pick[0])
        lo = entry_open - (BETA_GAP_HOURS + BETA_HOURS) * HOUR_MS
        hi = entry_open - BETA_GAP_HOURS * HOUR_MS - HOUR_MS
        got, why = _read(
            lambda: (
                {int(b[0]): b[3] for b in reader.bars(pick[1], row["symbol"], lo, hi)},
                {int(b[0]): b[3] for b in reader.bars(pick[1], "BTCUSDT", lo, hi)},
            )
        )
        if why:
            out["errors"]["bars"] = f"{pick[0]} beta: {why}"
        else:
            out["beta"] = beta(got[0], got[1], entry_open)
    return out


def mark_reads(reader: Any, events: Sequence[tuple[str, str, str, int]], now_ms: int) -> dict:
    """Per open event `(key, kind, symbol, since)`: hourly closes since entry, BTC's, funding."""
    end = now_ms // HOUR_MS * HOUR_MS - HOUR_MS
    out: dict[str, Any] = {}
    for key, kind, symbol, since in events:
        got, why = _read(
            lambda kind=kind, symbol=symbol, since=since: (
                {int(b[0]): b[3] for b in reader.bars(kind, symbol, since - HOUR_MS, end)},
                {int(b[0]): b[3] for b in reader.bars(kind, "BTCUSDT", since - HOUR_MS, end)},
                reader.funding(kind, symbol, since, now_ms),
            )
        )
        out[key] = why or got
    return out


# ---- the rule ----


class UpbitListing(Strategy):
    """Detects listings on its own clock and trades each as a pair on the chosen venue."""

    #: A short coin against a long BTC; outside `TRADING_MAX_POSITIONS` so a cap cannot refuse
    #: the hedge after the short has filled, and never closed by the basket one leg at a time.
    HEDGED = True

    def __init__(self, config: UpbitListingConfig, reader: Any = None) -> None:
        super().__init__(config)
        self.reader = reader
        self.counts = dict.fromkeys(COUNTS, 0)
        self.seeded = False
        self.present: set[str] = set()
        self.last_poll_ms = 0
        self.candidates: dict[str, int] = {}
        self.pending: dict[str, Pending] = {}
        self.events: dict[str, Event] = {}
        self.realised = 0.0
        self.switch = Switch()
        self.kinds: dict[str, str] = {}
        self._owner: dict[str, tuple[str, str]] = {}
        self._jobs: dict[str, tuple[Future, Callable[[Any], None]]] = {}
        self._pool: Any = None
        self._marked_hour = -1

    # ---- lifecycle ----

    def on_start(self) -> None:
        cfg = self.config
        problem = invalid(cfg)
        for venue in cfg.venues if not problem else ():
            for kind, suffix in _upbit.SUFFIX.items():
                if self.cache.instrument(InstrumentId.from_str(f"BTCUSDT{suffix}.{venue}")):
                    self.kinds[venue] = kind
            if venue not in self.kinds:
                self.log.warning(f"{RULE}: {venue} has no BTCUSDT perp loaded; not traded")
        if not problem and cfg.venues[0] not in self.kinds:
            problem = f"{cfg.venues[0]} has no BTCUSDT perp loaded"
        if problem:
            self.log.error(f"{RULE} refused to start: {problem}")
            refusal(self, rule=RULE, why="config", detail=problem)
            self.stop()
            return
        live = isinstance(self.clock, LiveClock)
        self.reader = self.reader or _upbit.Reader()
        self._pool = ThreadPoolExecutor(1, thread_name_prefix=RULE) if live else _Inline()
        self.restore(self.cache.get(STATE_KEY))
        self.switch = Switch.restore(self.cache.get(HALT_KEY), self.now_ms())
        self.cache.add(HALT_KEY, self.switch.state())
        for event in self.events.values():
            self._arm(f"hold-{event.key}", event.entry_ms + HOLD_MS)
        for p in self.pending.values():
            self._arm(f"entry-{p.base}", p.entry_ms + int(cfg.entry_delay_seconds * 1000))
        self.log.info(
            f"{RULE}: sleeve {cfg.sleeve:g} USDT, venues {list(self.kinds)}, "
            f"{len(self.present)} KRW markets known, {len(self.events)} open, "
            f"{len(self.pending)} waiting"
            + (f", halted: {self.switch.halted}" if self.switch.halted else "")
        )
        self.clock.set_timer(f"{RULE}-tick", _seconds(cfg.poll_seconds), callback=self._on_tick)
        self.tick()

    def on_stop(self) -> None:
        """A deploy is a stop: the venue keeps each stop, the record keeps the timers."""
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
        self.keep()

    def now_ms(self) -> int:
        return self.clock.timestamp_ns() // 1_000_000

    def _arm(self, name: str, at_ms: int) -> None:
        if at_ms > self.now_ms() and f"{RULE}-{name}" not in self.clock.timer_names:
            self.clock.set_time_alert_ns(f"{RULE}-{name}", at_ms * 1_000_000, self._on_tick)

    @guarded
    def _on_tick(self, _event: Any) -> None:
        self.tick()

    def tick(self) -> None:
        """Finish what was read, then ask for what is due: the board, entries, the hour's mark."""
        now = self.now_ms()
        self._collect()
        if (
            "poll" not in self._jobs
            and now - self.last_poll_ms >= self.config.poll_seconds * 1000 - 1
        ):
            present, cands = set(self.present) if self.seeded else set(), set(self.candidates)
            self._job("poll", poll, self._polled, self.reader, present, cands)
        for p in list(self.pending.values()):
            self._try_entry(p, now)
        hour = now // HOUR_MS
        opened = [e for e in self.events.values() if e.status == "open"]
        due = hour != self._marked_hour and now % HOUR_MS >= self.config.entry_delay_seconds * 1000
        if opened and due and "mark" not in self._jobs:
            self._marked_hour = hour
            asked = [(e.key, e.kind, _bare(e.coin), e.opened_ms or e.entry_ms) for e in opened]
            self._job("mark", mark_reads, self._marked, self.reader, asked, now)
        for event in list(self.events.values()):
            if event.status == "open" and now >= event.entry_ms + HOLD_MS:
                self.counts["held_out"] += 1
                self._close(event, "hold 168h")
            self._repair(event)

    def _job(
        self, name: str, fn: Callable[..., Any], then: Callable[[Any], None], *args: Any
    ) -> None:
        self._jobs[name] = (self._pool.submit(fn, *args), then)
        self._collect()

    def _collect(self) -> None:
        for name, (future, then) in list(self._jobs.items()):
            if not future.done():
                continue
            del self._jobs[name]
            try:
                result = future.result()
            except Exception as exc:
                self.log.warning(f"{RULE} {name} read failed: {exc!r}")
                result = exc
            then(result)

    # ---- detection ----

    def _polled(self, got: Any) -> None:
        now = self.now_ms()
        if isinstance(got, Exception):
            self.counts["poll_failed"] += 1
            return
        self.counts["polls"] += 1
        markets = set(got["markets"])
        if not self.seeded:
            self.seeded, self.present, self.last_poll_ms = True, markets, now
            self.counts["seeded"] = len(markets)
            self.log.info(f"{RULE}: first run, {len(markets)} KRW markets seeded, none traded")
            self.keep()
            return
        for m in sorted(markets - self.present):
            self.candidates.setdefault(m, now)
            self.counts["noticed"] += 1
            self.log.info(f"{RULE}: {m} is on the board and was not on the last poll")
        self.present, self.last_poll_ms = markets, now
        for m, read in got["candles"].items():
            if m in self.candidates:
                self._decide(m, read, now)
        self.keep()

    def _decide(self, m: str, read: Any, now: int) -> None:
        base = m.split("-", 1)[1]
        noticed = self.candidates[m]
        if read is None:
            self._drop(m, "stable", base)
            return
        if isinstance(read, str) or not read[0]:
            if now - noticed > CANDLE_WAIT_MS:
                self._drop(
                    m, "no_candle", read if isinstance(read, str) else "no daily candle in 7 days"
                )
            return
        day_opens, complete, hour_opens = read
        start = listing_start(day_opens, complete)
        if start is None:
            self._drop(m, "not_listing", f"daily candles run unbroken past {len(day_opens)} days")
            return
        t0 = t0_of(hour_opens, start[0])
        if t0 is None and now < start[0] + DAY_MS:
            return
        # The measurement's own fallback: with no hour candle read, t0 is the day's open.
        p = Pending(market=m, base=base, t0=start[0] if t0 is None else t0, relist=start[1])
        del self.candidates[m]
        late = now - p.entry_ms
        if late > self.config.entry_grace_seconds * 1000:
            self._rest("late", base, f"t0 {_stamp(p.t0)}, entry close {late / HOUR_MS:.2f}h ago")
            return
        self.counts["relistings" if p.relist else "listings"] += 1
        if base in self.pending or any(e.base == base for e in self.events.values()):
            self._rest("already_open", base, f"t0 {_stamp(p.t0)}")
            return
        self.pending[base] = p
        self._arm(f"entry-{base}", p.entry_ms + int(self.config.entry_delay_seconds * 1000))
        self.log.info(
            f"{RULE}: {m} {'relisted' if p.relist else 'listed'}, t0 {_stamp(p.t0)}, "
            f"entry at the close of {_stamp(p.entry_ms)}"
        )

    def _drop(self, m: str, why: str, detail: str) -> None:
        del self.candidates[m]
        self._rest(why, m.split("-", 1)[1], detail)

    # ---- entry ----

    def _try_entry(self, p: Pending, now: int) -> None:
        cfg = self.config
        if now < p.entry_ms + cfg.entry_delay_seconds * 1000 or f"entry-{p.base}" in self._jobs:
            return
        if now > p.entry_ms + cfg.entry_grace_seconds * 1000:
            self._skip(p, "late", f"{(now - p.entry_ms) / 60_000:.0f} min past the entry close")
            return
        self._halt_check()
        held = sum(1 for e in self.events.values() if e.status != "closed")
        why, reading = self.switch.blocks(held)
        if why:
            self._skip(p, why, reading)
            return
        venues = list(self.kinds.items())
        self._job(
            f"entry-{p.base}", entry_reads, lambda got: self._entered(p, got),
            self.reader, p.base, p.t0, p.entry_ms, venues,
        )  # fmt: skip

    def _entered(self, p: Pending, got: Any) -> None:
        now = self.now_ms()
        if p.base not in self.pending:
            return
        if isinstance(got, Exception):
            return
        last_try = (
            now + self.config.poll_seconds * 1000
            > p.entry_ms + self.config.entry_grace_seconds * 1000
        )
        ages: dict[str, float | None] = {"upbit": p.entry_ms - self.last_poll_ms}
        for feed in ("bars", "funding"):
            ages[feed] = None if feed in got["errors"] else 0.0
        for row in got["venues"]:
            if row.get("aged") and ages["bars"] is not None:
                newest = row.get("newest")
                ages["bars"] = None if newest is None else max(ages["bars"], p.entry_ms - newest)
        why, reading = stale(ages)
        if why:
            if why != "stale_upbit" and not last_try:
                return
            self._skip(p, why, reading + "; " + "; ".join(got["errors"].values()))
            return
        pick = got["pick"]
        if pick is None:
            seen = ", ".join(f"{r['venue']} {r.get('symbol') or 'none'}" for r in got["venues"])
            self._skip(p, "no_perp", f"no perp a day old with an entry bar: {seen}")
            return
        venue, kind, quote = pick
        row = next(r for r in got["venues"] if r["venue"] == venue)
        coin = InstrumentId.from_str(f"{row['symbol']}{_upbit.SUFFIX[kind]}.{venue}")
        hedge = InstrumentId.from_str(f"BTCUSDT{_upbit.SUFFIX[kind]}.{venue}")
        if self.cache.instrument(coin) is None:
            self.request_instrument(coin)
            if last_try:
                self._skip(p, "no_instrument", f"{coin} is not loaded")
            return
        self._open(p, coin, hedge, kind, quote, row, got["beta"])

    def _open(self, p: Pending, coin: InstrumentId, hedge: InstrumentId, kind: str, quote: float,
              row: dict, b: float) -> None:  # fmt: skip
        cfg = self.config
        ci, hi = self.cache.instrument(coin), self.cache.instrument(hedge)
        notional = self.equity() * SIZE_SHARE
        close, btc = float(row["close"]), float(row["btc"])
        qty = floor_to(notional / close, float(ci.size_increment))
        hqty = floor_to(b * notional / btc, float(hi.size_increment)) if b > 0 else 0.0
        if _too_small(ci, close, qty):
            self._skip(p, "below_minimum", f"{qty:g} {coin} at {close:g} for {notional:.2f}")
            return
        if b > 0 and _too_small(hi, btc, hqty):
            self._skip(
                p, "hedge_below_minimum", f"beta {b:.3f}: {hqty:g} BTC for {b * notional:.2f}"
            )
            return
        if held_by := holder(self.cache, coin, -1):
            self._skip(p, "held_elsewhere", f"{held_by} holds or is entering {coin} short")
            return
        need = (qty * close + hqty * btc) / cfg.leverage * 1.05
        account = self.portfolio.account(coin.venue)
        free = account.balance_free(USDT) if account is not None else None
        if free is None or free.as_double() < need:
            self._skip(p, "margin", f"free {free} for {need:.2f}")
            return
        event = Event(
            base=p.base, venue=coin.venue.value, kind=kind, coin=str(coin), hedge=str(hedge),
            t0=p.t0, entry_ms=p.entry_ms, beta=b, notional=qty * close, quote=quote,
            close_px=close,
        )  # fmt: skip
        tags = [
            f"rule={RULE}", "side=-1", f"stop_price={STOP * close:.6g}",
            f"risk_money={STOP * qty * close:.6g}", f"why={'relist' if p.relist else 'listing'}",
            f"event={event.key}", f"beta={b:.4f}", f"quote={quote:.6g}",
            f"leverage={cfg.leverage}", f"margin={cfg.margin}",
        ]  # fmt: skip
        del self.pending[p.base]
        self.events[event.key] = event
        self._submit(event, "coin_entry", self.order_factory.market(
            coin, OrderSide.SELL, ci.make_qty(qty), tags=[*tags, "leg=coin"]))  # fmt: skip
        if hqty > 0:
            self._submit(event, "hedge_entry", self.order_factory.market(
                hedge, OrderSide.BUY, hi.make_qty(hqty), tags=[*tags, "leg=hedge"]))  # fmt: skip
        self.counts["entries"] += 1
        self.keep()
        self.log.info(
            f"{RULE}: SHORT {qty:g} {coin} (close {close:g}, notional {qty * close:.2f}), LONG "
            f"{hqty:g} {hedge} at beta {b:.3f}; quote {quote:+.4%}/day; "
            f"hold to {_stamp(p.entry_ms + HOLD_MS)}"
        )
        self._arm(f"hold-{event.key}", event.entry_ms + HOLD_MS)

    def _submit(self, event: Event, role: str, order: Any) -> None:
        oid = str(order.client_order_id)
        event.orders[role] = oid
        self._owner[oid] = (event.key, role)
        self.submit_order(order)

    def _skip(self, p: Pending, why: str, detail: str) -> None:
        self.pending.pop(p.base, None)
        self._rest(why, p.base, detail)
        self.keep()

    def _rest(self, why: str, base: str, detail: str) -> None:
        self.counts[why] += 1
        self.log.info(f"{RULE} rest {why} {base}: {detail}")
        refusal(self, rule=RULE, why=why, side=-1, coin=base, detail=detail)

    # ---- fills and refusals ----

    @guarded
    def on_order_filled(self, fill: Any) -> None:
        key, role = self._owner.get(str(fill.client_order_id), ("", ""))
        event = self.events.get(key)
        if event is None:
            return
        qty, px = float(fill.last_qty), float(fill.last_px)
        event.fees += fill.commission.as_double() if fill.commission is not None else 0.0
        if role == "coin_entry":
            event.coin_sold += qty
            event.coin_spent += qty * px
        elif role == "hedge_entry":
            event.hedge_bought += qty
            event.hedge_cost += qty * px
        elif role in ("stop", "coin_exit"):
            event.coin_bought += qty
            event.coin_paid += qty * px
        elif role == "hedge_exit":
            event.hedge_sold += qty
            event.hedge_got += qty * px
        if role == "stop" and event.coin_held <= _lot(self, event.coin) / 2:
            self.counts["stopped"] += 1
            self._close(event, f"stop at {event.stop_px:g}")
        self._repair(event)
        self.keep()

    def _refused(self, event_: Any) -> None:
        key, role = self._owner.get(str(event_.client_order_id), ("", ""))
        event = self.events.get(key)
        if event is None:
            return
        reason = str(getattr(event_, "reason", "") or type(event_).__name__)
        if role in ("coin_entry", "hedge_entry"):
            self.counts["entry_refused"] += 1
            self.log.warning(f"{RULE}: {event.key} {role} refused ({reason}); closing the pair")
            refusal(
                self,
                rule=RULE,
                why="entry_refused",
                side=-1,
                coin=event.base,
                leg=role,
                detail=reason,
            )
            self._close(event, f"{role} refused: {reason}")
        elif role == "stop" and event.status == "closing":
            self._repair(event)
        else:
            self.log.warning(
                f"{RULE}: {event.key} {role} ended unfilled ({reason}); placed again next tick"
            )
        self.keep()

    @guarded
    def on_order_rejected(self, event: Any) -> None:
        self._refused(event)

    @guarded
    def on_order_denied(self, event: Any) -> None:
        self._refused(event)

    @guarded
    def on_order_canceled(self, event: Any) -> None:
        self._refused(event)

    @guarded
    def on_order_expired(self, event: Any) -> None:
        self._refused(event)

    # ---- management ----

    def _working(self, event: Event, *roles: str) -> bool:
        for role in roles:
            oid = event.orders.get(role)
            order = self.cache.order(ClientOrderId(oid)) if oid else None
            if order is not None and not order.is_closed:
                return True
        return False

    def _left(self, event: Event, leg: str) -> float:
        """What the record holds of a leg, never more than the venue's position."""
        iid = InstrumentId.from_str(event.coin if leg == "coin" else event.hedge)
        want = PositionSide.SHORT if leg == "coin" else PositionSide.LONG
        held = sum(
            float(p.quantity)
            for p in self.cache.positions_open(instrument_id=iid, strategy_id=self.id)
            if p.side == want
        )
        return min(held, event.coin_held if leg == "coin" else event.hedge_held)

    def _repair(self, event: Event) -> None:
        """Hold each leg where the record says it should be: a stop under an open short, an exit
        under a closing leg, and a pair whose short has gone closing its hedge."""
        coin, hedge = self._left(event, "coin"), self._left(event, "hedge")
        lot_c, lot_h = _lot(self, event.coin), _lot(self, event.hedge)
        if event.status == "entering":
            if coin >= lot_c / 2 and not self._working(event, "coin_entry", "stop"):
                self._protect(event, coin)
            if self._working(event, "coin_entry", "hedge_entry"):
                return
            if coin < lot_c / 2:
                self._close(event, "coin entry not filled")
                return
            event.status, event.opened_ms = "open", self.now_ms()
            slip = (event.entry_px / event.close_px - 1) / SIDE_COST
            self.log.info(
                f"{RULE}: {event.key} sold at {event.entry_px:g}, {slip:+.2f} sides from the close"
            )
            return
        if event.status == "open":
            if coin < lot_c / 2:
                self._away(event)
                self._close(event, event.reason or "short closed while away")
                return
            if not self._working(event, "stop"):
                self._protect(event, coin)
            return
        if self._working(event, "coin_entry", "hedge_entry"):
            return
        if coin >= lot_c / 2 and not self._working(event, "coin_exit", "stop"):
            self._exit(event, "coin_exit", event.coin, OrderSide.BUY, coin)
        if hedge >= lot_h / 2 and not self._working(event, "hedge_exit"):
            self._exit(event, "hedge_exit", event.hedge, OrderSide.SELL, hedge)
        if coin < lot_c / 2 and hedge < lot_h / 2:
            self._book(event)

    def _away(self, event: Event) -> None:
        """A short the venue closed while the node was down: booked at its closed position."""
        if event.coin_held <= 0:
            return
        iid = InstrumentId.from_str(event.coin)
        closed = [p for p in self.cache.positions_closed(instrument_id=iid, strategy_id=self.id)
                  if int(p.ts_closed) // 1_000_000 >= event.entry_ms - HOUR_MS]  # fmt: skip
        px = float(closed[-1].avg_px_close) if closed else event.stop_px or event.entry_px
        event.coin_paid += event.coin_held * px
        event.coin_bought = event.coin_sold
        self.log.warning(f"{RULE}: {event.key} short closed while away, booked at {px:g}")

    def _protect(self, event: Event, qty: float) -> None:
        inst = self.cache.instrument(InstrumentId.from_str(event.coin))
        event.stop_px = event.stop_px or ceil_to(
            event.entry_px * (1 + STOP), float(inst.price_increment)
        )
        self._submit(event, "stop", self.order_factory.stop_market(
            inst.id, OrderSide.BUY, inst.make_qty(qty),
            trigger_price=inst.make_price(event.stop_px), time_in_force=TimeInForce.GTC,
            reduce_only=True,
        ))  # fmt: skip
        self.log.info(f"{RULE}: {event.key} stop {event.stop_px:g} under {qty:g}")

    def _exit(self, event: Event, role: str, iid: str, side: OrderSide, qty: float) -> None:
        inst = self.cache.instrument(InstrumentId.from_str(iid))
        self._submit(event, role, self.order_factory.market(
            inst.id, side, inst.make_qty(qty), reduce_only=True,
            tags=[f"rule={RULE}", f"close={event.reason}"]))  # fmt: skip

    def _close(self, event: Event, why: str) -> None:
        """Both legs at market; the stop is cancelled first unless it is what closed the short."""
        if event.status in ("closing", "closed"):
            event.reason = event.reason or why
            return
        event.status, event.reason = "closing", why
        oid = event.orders.get("stop")
        order = self.cache.order(ClientOrderId(oid)) if oid else None
        if order is not None and order.is_open:
            self.cancel_order(order)
        self.log.info(f"{RULE}: {event.key} closing: {why}")
        self._repair(event)
        self.keep()

    def _book(self, event: Event) -> None:
        now = self.now_ms()
        event.status = "closed"
        pnl = event.pnl()
        self.events.pop(event.key, None)
        self.realised += pnl
        self.switch.closed(pnl, now)
        self.counts["closed"] += 1
        self.log.info(
            f"{RULE}: {event.key} CLOSED ({event.reason}) on {event.venue}: {pnl:+.2f} USDT, "
            f"{pnl / event.notional:+.2%} of {event.notional:.2f}, funding {event.funding:+.2f}"
        )
        refusal(self, rule=RULE, why="closed", side=-1, coin=event.base, venue=event.venue,
                reason=event.reason, pnl=pnl,
                ret=pnl / event.notional if event.notional else None)  # fmt: skip
        self._halt_check()
        self.keep()

    def _marked(self, got: Any) -> None:
        if isinstance(got, Exception):
            self.counts["mark_failed"] += 1
            return
        for key, read in got.items():
            event = self.events.get(key)
            if event is None or event.status != "open":
                continue
            if isinstance(read, str) or not read[0] or not read[1]:
                self.counts["mark_failed"] += 1
                self.log.warning(
                    f"{RULE}: {key} not marked: {read if isinstance(read, str) else 'no bars'}"
                )
                continue
            closes, btc, rows = read
            # The hedge's own funding is not counted, as the measurement did not count it.
            event.funding = funding_received(
                rows, closes, event.coin_held, event.entry_px, event.opened_ms
            )
            event.mark = event.pnl(closes[max(closes)], btc[max(btc)])
            if bound_hit(event.mark, event.notional):
                self.counts["bound"] += 1
                share = event.mark / event.notional
                detail = f"{event.mark:+.2f} is {share:+.1%} of {event.notional:.2f}"
                self.log.warning(f"{RULE}: {key} past the event bound: {detail}")
                refusal(self, rule=RULE, why="bound", side=-1, coin=event.base, detail=detail)
                self._close(event, "event bound -100%")
        self._halt_check()
        self.keep()

    def floating(self) -> float:
        return sum(e.mark for e in self.events.values() if e.status != "closed")

    def equity(self) -> float:
        return self.config.sleeve + self.realised + self.floating()

    def _halt_check(self) -> None:
        tripped = self.switch.check(self.floating(), self.equity(), self.now_ms())
        self.cache.add(HALT_KEY, self.switch.state())
        if tripped:
            self.counts["book_halt"] += 1
            self.log.error(
                f"{RULE} book halted: {tripped}; stop entries, reset by deleting {HALT_KEY}"
            )
            refusal(self, rule=RULE, why="book_halt", detail=tripped)

    # ---- the record ----

    def record(self) -> bytes:
        return json.dumps({
            "seeded": self.seeded, "present": sorted(self.present),
            "last_poll_ms": self.last_poll_ms,
            "candidates": self.candidates, "pending": [asdict(p) for p in self.pending.values()],
            "events": [asdict(e) for e in self.events.values()], "realised": self.realised,
        }).encode()  # fmt: skip

    def restore(self, raw: bytes | None) -> None:
        if not raw:
            return
        kept = json.loads(raw)
        self.seeded = bool(kept.get("seeded"))
        self.present = set(kept.get("present") or ())
        self.last_poll_ms = int(kept.get("last_poll_ms") or 0)
        self.candidates = {str(k): int(v) for k, v in (kept.get("candidates") or {}).items()}
        self.pending = {p["base"]: Pending(**p) for p in kept.get("pending") or ()}
        self.events = {}
        for row in kept.get("events") or ():
            event = Event(**row)
            self.events[event.key] = event
            for role, oid in event.orders.items():
                self._owner[oid] = (event.key, role)
        self.realised = float(kept.get("realised") or 0.0)

    def keep(self) -> None:
        try:
            self.cache.add(STATE_KEY, self.record())
        except Exception as exc:
            self.log.warning(f"{RULE}: could not keep the record: {exc!r}")

    def on_reset(self) -> None:
        self.counts = dict.fromkeys(COUNTS, 0)


def _seconds(s: float) -> timedelta:
    return timedelta(seconds=max(1.0, s))


def _bare(iid: str) -> str:
    symbol = iid.split(".", 1)[0]
    for suffix in _upbit.SUFFIX.values():
        symbol = symbol.removesuffix(suffix)
    return symbol


def _stamp(at_ms: int) -> str:
    return datetime.fromtimestamp(at_ms / 1000, UTC).strftime("%Y-%m-%d %H:%MZ")


def _lot(strategy: Any, iid: str) -> float:
    inst = strategy.cache.instrument(InstrumentId.from_str(iid))
    return float(inst.size_increment) if inst is not None else 0.0


def _too_small(inst: Any, price: float, qty: float) -> bool:
    least = float(inst.min_quantity) if inst.min_quantity is not None else 0.0
    floor = inst.min_notional.as_double() if inst.min_notional is not None else 0.0
    return qty <= 0 or qty < least or qty * price < floor
