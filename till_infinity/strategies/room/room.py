"""`room`: long spot on small-cap USDT pairs and, on a venue with perps, short them too.

**A**, a quiet base waking up: the week before the last four hours moved within 15% on
quiet volume, and the close breaks its high on a volume burst. **A2**, a coin back at the
floor of a recent pump. **A-short** is A on the mirrored chart, sold on a USDT or USDC perp;
`quant-research` `research/docs/room-futures.md` is its measurement.
"""

from __future__ import annotations

import json
import math
from array import array
from bisect import bisect_left
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from nautilus_trader.common.component import LiveClock
from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import Bar, BarType, OrderBookDeltas
from nautilus_trader.model.identifiers import ClientOrderId, InstrumentId
from nautilus_trader.trading.strategy import Strategy

from ...risk.overlap import coin_held
from ...risk.room import actors, market
from ...risk.room import gates as market_gates
from ...risk.room.halt import ShortLimits
from ...risk.room.market import Btc, Contract, btc_size, short_market_on
from ...risk.room.watch import MarketWatch, MarketWatchConfig
from ...utils import topics
from .. import _book
from .. import _signal as sig
from .._book import POST_WAIT
from .._record import closed_by, guarded, refusal
from .._sizing import quantity_for
from .._spot import price_of
from . import _book_exits, _history, _signal
from ._calls import Call, Calls, Rules, Trade
from ._perps import (
    LINEAR,
    ShortRules,
    Shorts,
    ShortTrade,
    bare,
    instrument_for,
    is_perp,
    leverage_for,
    short_zone,
    stop_of,
    worst_rise,
)
from ._settings import (
    btc_turn_breakeven,
    long_venue,
    one_bet_per_coin,
    short_settings,
    weekend_rest,
)
from ._venue import Choice, Quote, VenueRules, choose, long_stop_distance, worst_drop

HOUR_MS = 3_600_000
RULE = "room"
#: Seconds between the gauges' timer ticks: each hand-off of the hourly scan waits up to one.
SCAN_TICK_S = 5.0
#: The shortest clock the rule runs on, for its desk and for its exits.
SHORTEST = timedelta(minutes=15)
#: Hours between bar-blob writes outside `on_stop`, which only a crash reads. A sweep asks up
#: to 1,000 bars a coin per request, so a blob six hours stale costs a restart the same one
#: request a coin as an hour-stale one; each write is ~50 MB at 620 coins of 2,000 bars.
BARS_EVERY_H = 6


# ---- the signal, pure over hourly bars, oldest first, the last one closed ----


def _sum(a: Sequence[float], lo: int, hi: int) -> float:
    total = 0.0
    for k in range(max(0, lo), hi + 1):
        total += a[k]
    return total


def _argmax(a: Sequence[float], lo: int, hi: int) -> int:
    j = lo
    for k in range(lo, hi + 1):
        if a[k] > a[j]:
            j = k
    return j


def _argmin(a: Sequence[float], lo: int, hi: int) -> int:
    j = lo
    for k in range(lo, hi + 1):
        if a[k] < a[j]:
            j = k
    return j


def shapes(
    high: Sequence[float], low: Sequence[float], close: Sequence[float], qv: Sequence[float]
) -> list[str]:
    """Which of A and A2 the last closed hour shows. `qv` is quote volume.

    Sums run left to right, as the measured implementation's did, so an exact
    threshold compares the same float. Needs 721 bars.
    """
    i = len(close) - 1
    if i < 720:
        return []
    c = close[i]
    avg30 = _sum(qv, i - 719, i) / 30
    out = []
    bh = high[_argmax(high, i - 171, i - 4)]
    bl = low[_argmin(low, i - 171, i - 4)]
    bvol = _sum(qv, i - 171, i - 4) / 7
    if (
        bh / bl - 1 <= 0.15
        and bvol <= 0.8 * avg30
        and c > bh
        and _sum(qv, i - 3, i) >= 3 * bvol / 6
        and c / bh - 1 <= 0.08
    ):
        out.append("A")
    fi, pi = _argmin(low, i - 527, i - 48), _argmax(high, i - 335, i - 48)
    floor, peak = low[fi], high[pi]
    low24 = low[_argmin(low, i - 23, i)]
    if (
        pi > fi
        and peak / floor >= 1.35
        and floor * 0.97 <= c <= floor * 1.08
        and low24 >= floor * 0.97
        and _sum(qv, i - 23, i) <= 1.2 * avg30
    ):
        out.append("A2")
    return out


#: Hours after an A2 shape in which a close under its floor x A2_FAIL_BREAK is A2-fail.
A2_FAIL_HOURS, A2_FAIL_BREAK = 72, 0.97


def a2_floor(low: Sequence[float]) -> float:
    """The floor `shapes` reads for A2 on the last bar: the low of the hours 527..48 back."""
    i = len(low) - 1
    return low[_argmin(low, i - 527, i - 48)]


def a2_fails(armed: Sequence[tuple[int, float]], hour: int, prev: float, close: float) -> bool:
    """Whether the close of `hour` broke under an A2 floor armed in the last 72 hours, the
    previous close not yet under it. `armed` is `(hour A2 showed, its floor)`."""
    return any(
        h < hour <= h + A2_FAIL_HOURS and close < floor * A2_FAIL_BREAK <= prev
        for h, floor in armed
    )


def mirror(
    high: Sequence[float], low: Sequence[float], close: Sequence[float]
) -> tuple[list[float], list[float], list[float]]:
    """The chart upside down - price to 1/price, high and low swapped - so a short is `shapes`
    on it and the two sides share one signal function."""
    return [1 / x for x in low], [1 / x for x in high], [1 / x for x in close]


def short_shapes(
    high: Sequence[float], low: Sequence[float], close: Sequence[float], qv: Sequence[float]
) -> list[str]:
    """`shapes` on the mirrored chart, each named `<shape>-short`."""
    return [f"{rule}-short" for rule in shapes(*mirror(high, low, close), qv)]


@dataclass(frozen=True, slots=True)
class Taste:
    #: Last 24h quote volume over the average day of the last seven.
    volx: float
    #: Median daily quote volume over about 30 days.
    size: float
    #: Biggest rise of a day's high over the prior week's low, in the 60 days before last week.
    bigpump: float


def taste(high: Sequence[float], low: Sequence[float], qv: Sequence[float]) -> Taste | None:
    i = len(qv) - 1
    if i < 168:
        return None
    volx = _sum(qv, i - 23, i) / (_sum(qv, i - 167, i) / 7)
    days = sorted(_sum(qv, k - 23, k) for k in range(max(23, i - 720), i + 1, 24))
    m = len(days) // 2
    size = days[m] if len(days) % 2 else (days[m - 1] + days[m]) / 2
    bigpump = 0.0
    for k in range(max(i - 24 * 67, 168), i - 24 * 7, 24):
        top = max(high[max(0, k) : k + 24])
        bottom = min(low[max(0, k - 168) : k])
        bigpump = max(bigpump, top / bottom - 1)
    return Taste(volx=volx, size=size, bigpump=bigpump)


@dataclass(frozen=True, slots=True)
class Bounds:
    """The taste's thresholds: market mood, and the coin's size, quiet and past pump."""

    mood_min: float = 0.35
    #: Median daily quote volume over 30 days, USDT.
    size_cap: float = 3e6
    volx_cap: float = 1.2
    bigpump_cap: float = 1.0


def misses(
    mood: float | None,
    t: Taste | None,
    flush_on: bool | None,
    flush_rule: bool,
    bounds: Bounds = Bounds(),  # noqa: B008 - frozen
) -> list[str]:
    """The checks a signal fails; empty when it fits. `flush_on` None is unmeasured."""
    off = []
    if flush_rule and flush_on is not False:
        off.append("flush" if flush_on else "flush_unmeasured")
    if mood is None or not mood >= bounds.mood_min:
        off.append("mood")
    return off + taste_misses(t, bounds)


def taste_misses(t: Taste | None, bounds: Bounds) -> list[str]:
    """The coin's own checks, the same on both sides."""
    if t is None:
        return ["history"]
    off = []
    if not t.size < bounds.size_cap:
        off.append("size")
    if not t.volx < bounds.volx_cap:
        off.append("volx")
    if not t.bigpump < bounds.bigpump_cap:
        off.append("bigpump")
    return off


def short_misses(
    mood: float | None,
    t: Taste | None,
    funding8h: float,
    bounds: Bounds,
    mood_max: float,
    max_funding: float,
) -> list[str]:
    """The checks a short signal fails: mood mirrored, the coin's taste, and the funding a
    short would pay per 8 hours over `max_funding`."""
    off = []
    if mood is None or not mood <= mood_max:
        off.append("mood")
    off += taste_misses(t, bounds)
    if -funding8h > max_funding:
        off.append("funding")
    return off


def is_loud(rule: str, off: list[str], loud_size: float) -> bool:
    """Rule A failing only the volume check: rule A wakes on volume, so a quiet day is its usual
    miss. A2 is never loud."""
    return rule == "A" and loud_size > 0 and off == ["volx"]


@dataclass(slots=True)
class Throttle:
    """A rule fires on a coin at most once per `gap` hours and `most` times per `window`."""

    gap: int = 168
    window: int = 720
    most: int = 2
    seen: dict[str, list[int]] = field(default_factory=dict)

    def allow(self, key: str, hour: int) -> bool:
        kept = [h for h in self.seen.get(key, []) if hour - h < self.window]
        self.seen[key] = kept
        if (kept and hour - kept[-1] < self.gap) or len(kept) >= self.most:
            return False
        kept.append(hour)
        return True


def zone(price: float) -> tuple[float, float]:
    """`price / 1.036 .. price`, at five significant figures."""
    return float(f"{price / 1.036:.5g}"), float(f"{price:.5g}")


# ---- the strategy ----


class RoomConfig(StrategyConfig, frozen=True):
    #: The anchor: BTCUSDT on this venue. Its id names the venue and the symbol spelling.
    instrument_id: InstrumentId
    #: BTC's perp, naming where the perps trade and their spelling; the node sets it when
    #: they are on another venue (`BTCUSDT-PERP.BINANCEFUT`). None is `BTCUSDT-LINEAR` here.
    perp_instrument_id: InstrumentId | None = None
    #: The desk's clock, supplied by the node. The shapes read hourly bars whatever it is,
    #: and a clock under 15 minutes stops the desk.
    bar_type: BarType | None = None
    #: This rule's share of the account; the call's loss is capped inside it.
    allocation: float = 1.0
    #: At 500 a 10%-size call's 40% leg fell under Binance's $5 minimum and the zone
    #: collapsed to one buy at its top; at 2,000 that leg is ~$8 on a 3.5% zone.
    capital: float = 2_000.0
    #: A fixed loss per call in quote currency; 0 sizes by `risk_fraction` instead.
    loss: float = 0.0
    #: The call's loss as a share of the rule's own equity: `capital`, realised and open.
    risk_fraction: float = 0.0102
    max_notional: float = 0.10
    #: 0 is no limit, for both: only the free quote balance limits the calls.
    max_open: int = 0
    scanner_max_open: int = 0
    target_a: float = 0.15
    target_a2: float = 0.30
    stop_below: float = 0.07
    fill_hours: float = 24.0
    max_hold_days: float = 14.0
    trail_after: float = 0.15
    trail: float = 0.10
    partial: float = 0.5
    partial_at: float = 0.10
    drawdown: float = 0.25
    flush_rule: bool = True
    btc_filter: bool = True
    #: The size in a hard BTC bounce; such a call's source is marked `bounce` at any size.
    bounce_size: float = 1.0
    #: Rule A signals whose only miss is `volx` are taken at this share, marked `loud`; 0 skips.
    loud_size: float = 0.1
    #: Longs rest on a signal hour closing on a UTC Saturday or Sunday; on if this or
    #: `TRADING_ROOM_WEEKEND_REST` is. Off, such signals are bought and counted as
    #: `weekend_would_rest`, the forward control.
    weekend_rest: bool = False
    #: A long is passed over while another desk holds the coin on any venue; on if this or
    #: `TRADING_ROOM_ONE_BET_PER_COIN` is. Off, it is bought and counted `coin_would_rest`.
    one_bet_per_coin: bool = False
    #: When the BTC filter turns off, open longs in profit get a break-even stop; on if this
    #: or `TRADING_ROOM_BTC_TURN_BREAKEVEN` is. Off, the turn is logged and each long it
    #: would have moved is counted as `btc_turn_kept`.
    btc_turn_breakeven: bool = False
    #: Minutes between reads of the BTC filter, for the turn and the shorts' market.
    btc_check_min: float = 5.0
    #: The scanned pool, 24h quote volume in [pool_low, pool_high) USDT.
    pool_low: float = market.POOL_LOW
    pool_high: float = market.POOL_HIGH
    #: Mood counts coins over `liquid`; a flush counts those in [liquid, small_high).
    liquid: float = market.LIQUID
    small_high: float = market.SMALL_HIGH
    mood_min: float = 0.35
    size_cap: float = 3e6
    volx_cap: float = 1.2
    bigpump_cap: float = 1.0
    #: A ceiling on the screened pool, about twice the largest measured: 205 on Binance
    #: and 110 on Bybit.
    max_symbols: int = 400
    #: Hourly bars kept per coin: the taste reads 1,777 back.
    history: int = 2000
    #: Exits are managed on this clock's bars, 15 minutes or longer; `1-HOUR` manages
    #: on the scan bars. The stop and target are held by the venue either way.
    manage_step: str = "15-MINUTE"
    #: Minutes after the hour the scan runs, once every coin's bar has closed.
    scan_delay_min: int = 3
    #: Run the four gauge actors inside this strategy. A backtest publishes them itself.
    host_gauges: bool = True
    #: Sells are cut by this share for a fee taken in the coin.
    sell_haircut: float = 0.0015
    book_depth: int = 500
    #: The venue's public REST host for the universe and the bars, when not the default.
    rest_base: str = ""
    #: Coins watched from the start and never dropped. A backtest names them, since
    #: it cannot fetch the history a coin entering the screen needs.
    track: tuple[str, ...] = ()
    #: The short side, on a venue that lists linear perps; `TRADING_ROOM_SHORTS=0` turns it off.
    shorts: bool = True
    #: A short's risk as a share of a long's: room's risk per call x 0.5.
    short_size: float = 0.5
    #: Shorts rest unless BTC's 30-day change is inside (short_btc_min, short_btc_max).
    short_btc_min: float = -0.20
    short_btc_max: float = 0.0
    #: Shorts rest above this mood: the long side's floor mirrored.
    short_mood_max: float = 0.65
    #: Funding a short would pay per 8 hours above which it rests, as a fraction.
    short_max_funding: float = 0.001
    #: Hours a gauge or a contract's bars may age before the short side rests on them.
    short_stale_hours: float = 2.0
    short_capital: float = 1_000.0
    #: The live shorts' summed risk as a share of `short_capital` above which entries stop.
    short_max_risk: float = 0.15
    short_day_loss: float = 0.05
    short_drawdown: float = 0.25
    short_losers: int = 6
    short_squeeze_r: float = 4.0
    short_rejects: int = 3
    #: Leverage puts liquidation at least `leverage_k` stop distances past the entry.
    leverage_k: float = 3.0
    #: The maintenance margin rate assumed in the liquidation distance.
    maintenance: float = 0.005
    #: Hours read for the coin's worst one-hour rise, which liquidation must also clear.
    worst_hours: int = 720
    #: The margin mode the alert states; set it on the account, the venue holds it.
    perp_margin: str = "isolated"
    #: The long side's choice of market under `TRADING_ROOM_LONG_VENUE=auto`; see `_venue`.
    venue_k: float = 2.5
    venue_m: float = 1.0
    venue_leverage_max: int = 5
    venue_mmr: float = 0.025
    venue_funding_max_8h: float = 0.0005
    venue_hold_hours: float = 195.0
    venue_min_volume_x: float = 200.0
    venue_spread_max: float = 0.005
    #: A perp's taker fee, a share of notional: Bybit's linear rate.
    venue_taker: float = 0.00055
    #: What a perp long's stop triggers on.
    venue_stop_trigger: str = "MARK_PRICE"
    #: The live perp longs' summed risk as a share of `capital` above which entries stop.
    venue_max_risk: float = 0.15


@dataclass(slots=True)
class _Coin:
    """Hourly bars stamped at their close, in arrays: 2,000 of them are 80 KB a coin."""

    ts: array = field(default_factory=lambda: array("q"))
    high: array = field(default_factory=lambda: array("d"))
    low: array = field(default_factory=lambda: array("d"))
    close: array = field(default_factory=lambda: array("d"))
    qv: array = field(default_factory=lambda: array("d"))

    def add(self, bar: Bar, keep: int) -> bool:
        qv = getattr(bar, "quote_volume", None)
        close = float(bar.close)
        # Nautilus's Bybit bars carry no quote volume, so a bar feed estimates it there;
        # the live sweep reads the venue's own `turnover` instead.
        volume = float(qv) if qv is not None else float(bar.volume) * close
        return self.put(int(bar.ts_event), float(bar.high), float(bar.low), close, volume, keep)

    def put(self, ts: int, high: float, low: float, close: float, qv: float, keep: int) -> bool:
        if self.ts and ts <= self.ts[-1]:
            return False
        for series, value in (
            (self.ts, ts), (self.high, high), (self.low, low), (self.close, close), (self.qv, qv),
        ):  # fmt: skip
            series.append(value)
            if len(series) > keep:
                del series[0]
        return True


class _Cut:
    """A coin's bars up to and including index `k`: the hour a catch-up scan reads."""

    def __init__(self, coin: _Coin, k: int) -> None:
        whole = k == len(coin.ts) - 1
        self.high, self.low, self.close, self.qv = (
            series if whole else series[: k + 1]
            for series in (coin.high, coin.low, coin.close, coin.qv)
        )
        self.latest = coin.close[-1]


def _capped(contract: Contract, caps: dict[str, list[float]]) -> Contract:
    """A contract the screen read no leverage cap for, given the venue client's bracket one."""
    cap = caps.get(contract.symbol)
    return replace(contract, max_leverage=cap[0]) if cap and not contract.max_leverage else contract


def _stamp(close_ms: int) -> str:
    return datetime.fromtimestamp(close_ms / 1000, UTC).strftime("%Y-%m-%d %H:%MZ")


def _names(symbols: list[str], most: int = 20) -> str:
    more = f" and {len(symbols) - most} more" if len(symbols) > most else ""
    return ", ".join(symbols[:most]) + more


class _Sized:
    """One instrument of this many-instrument rule, as `quantity_for` reads a strategy.

    `risk` 1 against the quote balance, capped by `max_risk_money`, makes the
    budget the call's loss in money, so `lots` returns that loss over the stop.
    """

    def __init__(self, strategy: Strategy, instrument: Any, loss: float) -> None:
        self.cache, self.portfolio, self.log = strategy.cache, strategy.portfolio, strategy.log
        self.instrument = instrument
        self.config = _Budget(instrument.id, loss, float(strategy.config.allocation))


@dataclass(frozen=True, slots=True)
class _Budget:
    instrument_id: InstrumentId
    max_risk_money: float
    allocation: float
    risk: float = 1.0
    floor_to_min: float = 0.0
    #: Buys in the coin's step, as the original does; `Calls` refuses what the fee
    #: in the coin would leave unsellable.
    buy_lot: str = "step"


class Room(Strategy):
    #: Set at start: the room's id when it hosts its gauges, else empty for a replay's.
    _scope = ""
    market_watch: MarketWatch | None = None

    def __init__(self, config: RoomConfig) -> None:
        super().__init__(config)
        c = config
        self.calls = Calls(
            self,
            Rules(
                loss=c.loss, risk_fraction=c.risk_fraction, max_notional=c.max_notional,
                max_open=c.max_open,
                stop_below=c.stop_below, fill_hours=c.fill_hours, max_hold_days=c.max_hold_days,
                trail_after=c.trail_after, trail=c.trail, partial=c.partial,
                partial_at=c.partial_at, capital=c.capital, drawdown=c.drawdown,
            ),
            RULE,
            sell_haircut=c.sell_haircut,
        )  # fmt: skip
        self.calls.on_closed, self.calls.on_partial, self.calls.on_news = (
            self._closed,
            self._took_part,
            self._news,
        )
        found = short_settings()
        self.max_leverage = found.max_leverage
        #: The variants that may sell; a short already held is managed whatever these say.
        self.short_rules = found.rules if c.shorts else ()
        self.shorts_on = bool(self.short_rules)
        #: Per perp symbol, `[hour A2 showed, its floor]` for the 72 hours it arms A2-fail.
        self.a2_armed: dict[str, list[list[float]]] = {}
        self.shorts = Shorts(
            self,
            ShortRules(
                stop_past=c.stop_below, risk_fraction=c.risk_fraction,
                max_notional=c.max_notional, max_risk=c.short_max_risk, fill_hours=c.fill_hours,
                max_hold_days=c.max_hold_days, trail_after=c.trail_after, trail=c.trail,
                partial=c.partial, partial_at=c.partial_at, margin=c.perp_margin,
            ),
            ShortLimits(
                capital=c.short_capital, day_loss=c.short_day_loss, drawdown=c.short_drawdown,
                losers=c.short_losers, squeeze_r=c.short_squeeze_r, rejects=c.short_rejects,
            ),
            RULE,
        )  # fmt: skip
        self.shorts.on_closed, self.shorts.on_partial, self.shorts.on_news = (
            self._short_closed,
            self._short_took_part,
            self._perp_news(-1),
        )
        #: `spot`, or `auto` to let `_venue.choose` put a long on a perp.
        self.long_venue = long_venue()
        self.btc_turn_breakeven, self.weekend_rest, self.one_bet_per_coin = (
            c.btc_turn_breakeven or btc_turn_breakeven(),
            c.weekend_rest or weekend_rest(),
            c.one_bet_per_coin or one_bet_per_coin(),
        )
        self.venue_rules = VenueRules(
            k=c.venue_k, m=c.venue_m, leverage_max=c.venue_leverage_max, mmr=c.venue_mmr,
            funding_max_8h=c.venue_funding_max_8h, funding_hours=c.max_hold_days * 24,
            hold_hours=c.venue_hold_hours, min_volume_x=c.venue_min_volume_x,
            spread_max=c.venue_spread_max,
        )  # fmt: skip
        self.perp_longs = Shorts(
            self,
            ShortRules(
                stop_past=c.stop_below, risk_fraction=c.risk_fraction,
                max_notional=c.max_notional, max_risk=c.venue_max_risk, fill_hours=c.fill_hours,
                max_hold_days=c.max_hold_days, trail_after=c.trail_after, trail=c.trail,
                partial=c.partial, partial_at=c.partial_at, margin=c.perp_margin,
                stop_trigger=c.venue_stop_trigger,
            ),
            # The drawdown is the spot calls' `Halt`, shared through `elsewhere_pnl`: 1.0 is off.
            ShortLimits(
                capital=c.capital, day_loss=c.short_day_loss, drawdown=1.0,
                losers=c.short_losers, squeeze_r=c.short_squeeze_r, rejects=c.short_rejects,
            ),
            RULE,
            side=1,
            name="perp_long",
        )  # fmt: skip
        self.perp_longs.on_closed, self.perp_longs.on_partial, self.perp_longs.on_news = (
            self._perp_long_closed,
            self._perp_long_took_part,
            self._perp_news(1),
        )
        self.shorts.peers, self.perp_longs.peers = [self.perp_longs], [self.shorts]
        self.calls.elsewhere_live = self.perp_longs.live
        self.calls.elsewhere_pnl = self.perp_longs.pnl
        self.perp_longs.halted_elsewhere = lambda: self.calls.halt.halted
        #: Every trading USDT and USDC perp by base coin, for the long side's choice.
        self.listed: dict[str, list[Contract]] = {}
        self.perp_coins: dict[str, _Coin] = {}
        #: The screened perps by venue symbol, as the last `PERPS` read listed them.
        self.contracts: dict[str, Contract] = {}
        self.perp_sweep: actors.PerpSweep | None = None
        self.perp_scanned: int | None = None
        self._perp_swept_to = 0
        self.throttle = Throttle()
        self.bounds = Bounds(c.mood_min, c.size_cap, c.volx_cap, c.bigpump_cap)
        self.sweep: actors.BarSweep | None = None
        #: Keyed by coin, a list each: A and A2 can both fire on one coin in one hour.
        self._awaiting: dict[str, list[tuple[Call, float, str, float | None, str]]] = {}
        self.coins: dict[str, _Coin] = {}
        self.screened: list[str] = []
        self.gauges: dict[str, dict] = {}
        self.signals: list[dict] = []
        self._pending: dict[str, list[dict]] = {}
        #: The last book read per instrument, with its signal's hour, for that signal's post.
        self._books: dict[str, tuple[int, dict]] = {}
        self._posts: dict[str, list[tuple[int, Callable[[dict | None], dict]]]] = {}
        #: Calls waiting for their coin's book, which `book_guard` reads before any order.
        self._placing: dict[str, list[tuple]] = {}
        self.counts: dict[str, int] = {}
        self.snapshots = _book.Snapshots(self, RULE, c.book_depth)
        self.watches = [_book_exits.watch(self, name) for name in _book_exits.HELD]
        self._hosted: list[Any] = []
        #: The close (ms) of the last hour settled: scanned, or shut by a measured gate.
        self.scanned: int | None = None
        #: The last hour close (ms) whose bars the sweep, or the backtest's clock, has delivered.
        self._swept_to = 0
        self._waits: set[tuple[int, str]] = set()
        self.last_scan = ""
        self.instrument = None
        anchor = c.instrument_id
        self._venue = anchor.venue
        self._suffix = anchor.symbol.value.removeprefix("BTCUSDT")

    def quantity(self, instrument: Any, loss: float, distance: float, price: float):
        """Units that lose `loss` over `distance`, through the shared path, inside the cash."""
        return quantity_for(self._sized(instrument, loss), distance, price=price)

    def _sized(self, instrument: Any, loss: float) -> _Sized:
        return _Sized(self, instrument, loss)

    # ---- wiring ----

    def too_short(self) -> str:
        """Why this desk's clocks are too short for the rule, or empty."""
        clocks = [("manage_step", BarType.from_str(f"{self.config.instrument_id}-"
                   f"{self.config.manage_step}-LAST-EXTERNAL"))]  # fmt: skip
        if self.config.bar_type is not None:
            clocks.append(("bar_type", self.config.bar_type))
        for name, bar_type in clocks:
            if bar_type.spec.timedelta < SHORTEST:
                return f"{name} {bar_type.spec} is under 15 minutes"
        return ""

    def on_start(self) -> None:
        if why := self.too_short():
            self.log.error(f"room does not run under 15 minutes: {why}")
            refusal(self, rule=RULE, why="under_15m", detail=why)
            self.stop()
            return
        if not self.config.instrument_id.symbol.value.startswith("BTCUSDT"):
            # One scanner per venue, anchored on BTC: a desk on any other symbol would be a second.
            self.log.error(f"room runs on BTCUSDT only, not {self.config.instrument_id}")
            self.stop()
            return
        self.instrument = self.cache.instrument(self.config.instrument_id)
        hosts = self.config.host_gauges and isinstance(self.clock, LiveClock)
        self._scope = str(self.id) if hosts else ""
        self.calls.restore(self.cache.get(self._key("calls")))
        self._start_perps()
        raw = self.cache.get(self._key("throttle"))
        if raw:
            self.throttle.seen = {k: list(v) for k, v in json.loads(raw).items()}
        for topic, handler in (
            (actors.UNIVERSE, self._on_universe),
            (actors.MOOD, self._gauge(actors.MOOD)),
            (actors.BTC, self._gauge(actors.BTC)),
            (actors.FLUSH, self._gauge(actors.FLUSH)),
        ):
            self._subscribe(topic, handler)
        self._subscribe(actors.BARS, self._on_bars)
        if self.config.host_gauges:
            self._host()
        raw = self.cache.get(self._key("scanned"))
        if raw:
            self.scanned = int(raw)
        if self.sweep is not None:
            self.coins.update(_history.unpack(self.cache.get(self._key("bars")), _Coin))
        if self.perp_sweep is not None:
            self.perp_coins.update(_history.unpack(self.cache.get(self._key("perp_bars")), _Coin))
        if self.sweep is None:
            self.clock.set_timer(
                name=f"room-scan-{self.id}",
                interval=timedelta(hours=1),
                start_time=self._next_scan(),
                callback=self.scan,
            )
        if isinstance(self.clock, LiveClock):
            self._day_timer()
        if self.config.btc_filter:
            self.clock.set_timer(
                name=f"room-btc-{self.id}",
                interval=timedelta(minutes=self.config.btc_check_min),
                callback=self._btc_check,
            )
        for symbol in self.config.track:
            self._watch(self._id(symbol))
        self.calls.reconcile(theirs=is_perp)
        self.shorts.reconcile()
        self.perp_longs.reconcile()
        for trade in self.calls.trades.values():
            self._watch(InstrumentId.from_str(trade.instrument), manage=True)
        for short in [*self.shorts.trades.values(), *self.perp_longs.trades.values()]:
            self._watch_perp(InstrumentId.from_str(short.instrument))
        for watch in self.watches:
            watch.start()

    def _start_perps(self) -> None:
        """The perp records, and which perp side runs: neither on a venue with no perps."""
        self.shorts.restore(self.cache.get(self.shorts.key()))
        self.perp_longs.restore(self.cache.get(self.perp_longs.key()))
        if self.shorts_on and self.cache.instrument(self._perp_id("BTCUSDT")) is None:
            self.log.warning(f"room: {self._perp_venue} lists no perps; the short side rests")
            refusal(self, rule=RULE, why="short_no_perps", side=-1, venue=str(self._perp_venue))
            self.shorts_on, self.short_rules = False, ()
        if self.long_venue == "auto" and self.cache.instrument(self._perp_id("BTCUSDT")) is None:
            self.log.warning(f"room: {self._perp_venue} lists no perps; every long is spot")
            refusal(self, rule=RULE, why="venue_no_perps", side=1, venue=str(self._perp_venue))
            self.long_venue = "spot"
        if self.shorts_on or self.long_venue == "auto":
            self._subscribe(actors.PERPS, self._on_perps)
        if self.shorts_on:
            self._subscribe(actors.PUMP, self._gauge(actors.PUMP))
            self._subscribe(actors.PERP_BARS, self._on_perp_bars)
            raw = self.cache.get(self._key("perp_scanned"))
            self.perp_scanned = int(raw) if raw else None
            raw = self.cache.get(self._key("a2_armed"))
            self.a2_armed = json.loads(raw) if raw else {}

    def _key(self, what: str) -> str:
        return f"room.{what}.{self.id}"

    def _next_scan(self):
        import pandas as pd

        now = self.clock.utc_now()
        at = now.floor("h") + pd.Timedelta(minutes=self.config.scan_delay_min)
        return at if at > now else at + pd.Timedelta(hours=1)

    def _next_day(self):
        import pandas as pd

        return self.clock.utc_now().floor("D") + pd.Timedelta(days=1)

    def _day_timer(self) -> None:
        """The report at each UTC midnight. Without `fire_immediately` a Nautilus timer first
        fires one interval after its start: a day late, and never if the node restarts daily."""
        self.clock.set_timer(
            name=f"room-day-{self.id}",
            interval=timedelta(days=1),
            start_time=self._next_day(),
            callback=self._daily,
            fire_immediately=True,
        )

    @guarded
    def _daily(self, _event: Any) -> None:
        """The last 24 hours: trades opened and closed, the closed result, and each open trade
        against its stop and target at the price now."""
        anchor = self.cache.instrument(self.config.instrument_id)
        if anchor is None:
            return
        since = self.clock.timestamp_ns() // 1_000_000 - 24 * 3_600_000
        books = (self.calls, self.shorts, self.perp_longs)
        closed = [
            t for b in books for t in b.closed if t.status == "closed" and t.closed_ms >= since
        ]
        held = [t for b in books for t in b.trades.values() if t.status == "open"]
        opened = sum(t.opened_ms >= since for t in [*closed, *held])
        rows = []
        for t in held:
            px = price_of(self, InstrumentId.from_str(t.instrument))
            side = -1 if any(t is s for s in self.shorts.trades.values()) else 1
            if px is not None and t.entry:
                rows.append((t.instrument.split(".")[0], px, side, t))
        now = since + 24 * 3_600_000
        line = _signal.market_line(
            self.gauges, now, self.gates(now)[0], self.short_rest(now) if self.shorts_on else None
        )
        sig.publish(self, _signal.daily(anchor, opened, closed, rows, line))

    def _subscribe(self, topic: str, handler: Callable[[dict], None]) -> None:
        self.msgbus.subscribe(topic=actors.channel(topic, self._scope), handler=handler)

    def _host(self) -> None:
        """Run the gauges here, each on its own clock, when no node registers them."""
        if not isinstance(self.clock, LiveClock):
            self.log.warning("room: the gauges run live only; a backtest publishes its own")
            return
        # Nautilus spells a Bybit spot pair `BTCUSDT-SPOT`, a Binance one `BTCUSDT`.
        source = "bybit" if self._suffix == "-SPOT" else "binance"
        perps = "binance_futures" if self._perp_suffix == "-PERP" else "bybit"
        c = self.config
        bounds = {
            "pool_low": c.pool_low, "pool_high": c.pool_high,
            "liquid": c.liquid, "small_high": c.small_high,
        }  # fmt: skip
        kinds: list[type] = [*actors.GAUGES, actors.BarSweep]
        if self.shorts_on:
            kinds += [*actors.PERP_GAUGES, actors.PerpSweep]
        elif self.long_venue == "auto":
            kinds.append(actors.PerpScreen)
        for kind in kinds:
            own = kind in (actors.UniverseScreen, actors.BarSweep)
            perp = kind in (actors.PerpScreen, actors.PerpSweep)
            config = actors.GaugeConfig(
                component_id=f"{kind.__name__}-{self.id}",
                source=source if own else perps if perp else "binance",
                base=c.rest_base if own or (perp and perps == "bybit") else "",
                scope=self._scope,
                tick=SCAN_TICK_S,
                **bounds,
            )
            sweeps = (actors.BarSweep, actors.PerpSweep)
            gauge = kind(config, c.history) if kind in sweeps else kind(config)
            gauge.register_base(
                portfolio=self.portfolio, msgbus=self.msgbus, cache=self.cache, clock=LiveClock()
            )
            gauge.start()
            self._hosted.append(gauge)
            if kind is actors.BarSweep:
                self.sweep = gauge
            if kind is actors.PerpSweep:
                self.perp_sweep = gauge
        watcher = MarketWatch(
            MarketWatchConfig(
                component_id=f"MarketWatch-{self.id}",
                scope=self._scope,
                venue=source.title(),
                anchor=str(self.config.instrument_id),
                flush_rule=c.flush_rule, btc_filter=c.btc_filter,
                bounce_size=c.bounce_size, mood_min=c.mood_min,
                shorts=self.shorts_on,
                short_btc_min=c.short_btc_min, short_btc_max=c.short_btc_max,
                short_stale_hours=c.short_stale_hours, perp_margin=c.perp_margin,
                perp_venue=str(self._perp_venue),
            )
        )  # fmt: skip
        watcher.register_base(
            portfolio=self.portfolio, msgbus=self.msgbus, cache=self.cache, clock=LiveClock()
        )
        watcher.start()
        self.market_watch = watcher

    def _gauge(self, topic: str):
        def take(payload: dict) -> None:
            self.gauges[topic] = payload
            if self.sweep is not None:
                self._catch_up(None)
            if self.perp_sweep is not None:
                self._short_catch_up(None)

        return take

    def _id(self, symbol: str) -> InstrumentId:
        return InstrumentId.from_str(f"{symbol}{self._suffix}.{self._venue}")

    @property
    def _perp_anchor(self) -> InstrumentId:
        given, venue = self.config.perp_instrument_id, self.config.instrument_id.venue
        return given or InstrumentId.from_str(f"BTCUSDT{LINEAR}.{venue}")

    @property
    def _perp_venue(self) -> Any:
        return self._perp_anchor.venue

    @property
    def _perp_suffix(self) -> str:
        return self._perp_anchor.symbol.value.removeprefix("BTCUSDT")

    def _perp_id(self, symbol: str) -> InstrumentId:
        return InstrumentId.from_str(f"{symbol}{self._perp_suffix}.{self._perp_venue}")

    def _watch_perp(self, iid: InstrumentId) -> None:
        """A held short's managing bars, hourly where `manage_step` is `1-HOUR`."""
        if self.cache.instrument(iid) is None:
            self.request_instrument(iid)
        hourly = self.config.manage_step == "1-HOUR"
        self.subscribe_bars(self._hourly(iid) if hourly else self._manager(iid))

    def _hourly(self, iid: InstrumentId) -> BarType:
        return BarType.from_str(f"{iid}-1-HOUR-LAST-EXTERNAL")

    def _manager(self, iid: InstrumentId) -> BarType:
        return BarType.from_str(f"{iid}-{self.config.manage_step}-LAST-EXTERNAL")

    def _watch(self, iid: InstrumentId, *, manage: bool = False) -> None:
        if self.cache.instrument(iid) is None:
            self.request_instrument(iid)
        if manage and self.config.manage_step != "1-HOUR":
            self.subscribe_bars(self._manager(iid))
            return
        if str(iid) in self.coins:
            return
        self.coins[str(iid)] = _Coin()
        bar_type = self._hourly(iid)
        self.subscribe_bars(bar_type)
        if isinstance(self.clock, LiveClock):
            start = self.clock.utc_now() - timedelta(hours=self.config.history + 1)
            self.request_bars(bar_type, start=start)

    def _on_universe(self, payload: dict) -> None:
        symbols = list(payload.get("symbols") or ())
        if len(symbols) > self.config.max_symbols:
            # Only a binding cap reorders: coins with history first. Otherwise the venue's
            # order stands, which is the order a full hour's calls are taken in.
            keep = [s for s in symbols if str(self._id(s)) in self.coins]
            symbols = keep + [s for s in symbols if str(self._id(s)) not in self.coins]
        self.screened = symbols[: self.config.max_symbols]
        self.gauges[actors.UNIVERSE] = payload
        kept = self._spot_kept()
        for key in [k for k in self.coins if k not in kept]:
            if self.sweep is None:
                self.unsubscribe_bars(self._hourly(InstrumentId.from_str(key)))
            del self.coins[key]
        if self.sweep is None:
            for symbol in self.screened:
                self._watch(self._id(symbol))
            return
        self._want()

    def _spot_kept(self) -> set[str]:
        """The spot coins whose bars are held: screened, tracked, or bought."""
        wanted = {str(self._id(s)) for s in self.screened}
        return wanted | {str(self._id(s)) for s in self.config.track} | set(self.calls.trades)

    def _perp_kept(self) -> set[str]:
        """The perps whose bars are held: screened, or held short or long."""
        trades = [*self.shorts.trades.values(), *self.perp_longs.trades.values()]
        held = {bare(InstrumentId.from_str(t.instrument).symbol.value) for t in trades}
        return set(self.contracts) | held

    def _save_bars(self, perps: bool) -> None:
        """The blob a restart reloads, pruned to the held coins once a screen has been read."""
        coins, key = (self.perp_coins, "perp_bars") if perps else (self.coins, "bars")
        screen, kept = (
            (actors.PERPS, self._perp_kept) if perps else (actors.UNIVERSE, self._spot_kept)
        )
        if screen in self.gauges:
            held = kept()
            coins = {k: c for k, c in coins.items() if k in held}
        self.cache.add(self._key(key), _history.pack(coins, self.config.history))

    def _want(self) -> None:
        if self.sweep is None:
            return
        last = {}
        for symbol in self.screened:
            coin = self.coins.setdefault(str(self._id(symbol)), _Coin())
            # The sweep asks from the bar's open; a coin keeps its close.
            last[symbol] = coin.ts[-1] // 1_000_000 - HOUR_MS if coin.ts else 0
        self.sweep.want(last, self.clock.timestamp_ns() // 1_000_000)

    def _on_bars(self, payload: dict) -> None:
        """A sweep's bars, then every hour they complete. A sweep begun before the hour closed
        ends short of it, so a new one is asked for from where each coin now ends."""
        keep = self.config.history
        for symbol, rows in (payload.get("bars") or {}).items():
            coin = self.coins.get(str(self._id(symbol)))
            if coin is None:
                continue
            for t, high, low, close, qv in rows:
                coin.put((int(t) + HOUR_MS) * 1_000_000, high, low, close, qv, keep)
        if payload.get("failed"):
            failed = sorted(payload["failed"])
            self.log.warning(
                f"room: no bars after retries for {len(failed)} coins: {_names(failed)}"
            )
        if payload.get("hour") is not None:
            self._swept_to = max(self._swept_to, int(payload["hour"]) + HOUR_MS)
        self._catch_up(None)
        now = self.clock.timestamp_ns() // 1_000_000
        if self._swept_to < now // HOUR_MS * HOUR_MS:
            self._want()

    # ---- data ----

    def on_historical_data(self, data: Any) -> None:
        if isinstance(data, Bar):
            self.on_bar(data)
        elif isinstance(data, OrderBookDeltas):
            self._on_book(data)
            self.snapshots.take(data)

    @guarded
    def on_bar(self, bar: Bar) -> None:
        iid = bar.bar_type.instrument_id
        hourly = bar.bar_type.spec.timedelta == timedelta(hours=1)
        if hourly:
            coin = self.coins.get(str(iid))
            if coin is not None:
                coin.add(bar, self.config.history)
        if hourly == (self.config.manage_step == "1-HOUR"):
            self.calls.manage(iid, float(bar.high), float(bar.close))
            self.calls.check_halt()
            if self.calls.halt.halted:
                self.perp_longs.flatten("halt")
            self.shorts.manage(iid, float(bar.low), float(bar.close))
            self.shorts.check_switch()
            self.perp_longs.manage(iid, float(bar.high), float(bar.close))
            self.perp_longs.check_switch()

    def on_order_filled(self, event: Any) -> None:
        if self.calls.owns(event.client_order_id):
            self.calls.on_filled(event)
            self._unwatch_closed()
        elif self.shorts.owns(event.client_order_id):
            self.shorts.on_filled(event)
            self._unwatch_closed()
        elif self.perp_longs.owns(event.client_order_id):
            self.perp_longs.on_filled(event)
            self._unwatch_closed()

    def on_position_closed(self, event: Any) -> None:
        why = closed_by(self, event.closing_order_id)
        if why:
            key, pnl = str(event.instrument_id), float(event.realized_pnl)
            leg = next((m for m in (self.shorts, self.perp_longs) if key in m.trades), self.calls)
            leg.closed_elsewhere(key, pnl, why)
            self._unwatch_closed()

    def on_order_canceled(self, event: Any) -> None:
        self._done(event)

    def on_order_expired(self, event: Any) -> None:
        self._done(event)

    def on_order_rejected(self, event: Any) -> None:
        self._done(event)

    def on_order_denied(self, event: Any) -> None:
        self._done(event)

    def _done(self, event: Any) -> None:
        if self.calls.owns(event.client_order_id):
            self.calls.on_done(event)
            self._unwatch_closed()
        elif self.shorts.owns(event.client_order_id):
            self.shorts.on_done(event)
            self._unwatch_closed()
        elif self.perp_longs.owns(event.client_order_id):
            self.perp_longs.on_done(event)
            self._unwatch_closed()

    def _unwatch_closed(self) -> None:
        if self.config.manage_step == "1-HOUR":
            return
        books = (self.calls, self.shorts, self.perp_longs)
        held = {k for book in books for k in book.trades}
        for book in books:
            for trade in book.closed[-4:]:
                if trade.instrument not in held:
                    self.unsubscribe_bars(self._manager(InstrumentId.from_str(trade.instrument)))

    # ---- the scan ----

    def _fresh(self, topic: str, now_ms: int, hours: float) -> dict | None:
        return market_gates.fresh(self.gauges.get(topic), now_ms, hours)  # type: ignore[return-value]

    def long_bounds(self) -> market_gates.LongBounds:
        c = self.config
        return market_gates.LongBounds(c.flush_rule, c.btc_filter, c.bounce_size, c.mood_min)

    def short_bounds(self) -> market_gates.ShortBounds:
        c = self.config
        return market_gates.ShortBounds(
            c.short_btc_min, c.short_btc_max, c.short_stale_hours, c.perp_margin
        )

    def gates(self, now_ms: int) -> tuple[str, float, float | None, bool | None]:
        """Why the market is closed to new calls this hour, the size, the mood and the flush."""
        return market_gates.long_gate(self.gauges, now_ms, self.long_bounds())

    def market_on(self, now_ms: int) -> bool | None:
        """Whether the BTC filter lets the scan buy now; None when unread or stale."""
        b = self._fresh(actors.BTC, now_ms, 1)
        if b is None:
            return None
        return btc_size(Btc(float(b["d30"]), float(b["d7"])), self.config.bounce_size) > 0

    @guarded
    def _btc_check(self, _event: Any) -> None:
        now = self.clock.timestamp_ns() // 1_000_000
        on = self.market_on(now)
        if on is not None:
            protect = self.btc_turn_breakeven
            kept = self.calls.market_turn(on, protect) + self.perp_longs.market_turn(on, protect)
            if kept:
                self.counts["btc_turn_kept"] = self.counts.get("btc_turn_kept", 0) + len(kept)
                refusal(self, rule=RULE, why="btc_turn_kept", side=1, symbols=",".join(kept))
        b = self._fresh(actors.BTC, now, 1)
        if b is not None and (self.shorts.trades or self.shorts_on):
            self.shorts.market_turn(short_market_on(Btc(float(b["d30"]), float(b["d7"]))))

    def _bounce(self, now_ms: int) -> bool:
        b = self._fresh(actors.BTC, now_ms, 1)
        return self.config.btc_filter and b is not None and not float(b["d30"]) > 0

    @guarded
    def scan(self, _event: Any) -> None:
        """The backtest's clock: the hour that closed has every bar it will get."""
        now = self.clock.timestamp_ns() // 1_000_000
        self._swept_to = max(self._swept_to, now // HOUR_MS * HOUR_MS)
        self._catch_up(None)
        self._perp_swept_to = max(self._perp_swept_to, now // HOUR_MS * HOUR_MS)
        self._short_catch_up(None)

    @guarded
    def _catch_up(self, _event: Any) -> None:
        """Every closed hour not yet settled, oldest first, stopping at one that must wait."""
        now = self.clock.timestamp_ns() // 1_000_000
        last = now // HOUR_MS * HOUR_MS
        first = last if self.scanned is None else self.scanned + HOUR_MS
        # An hour older than the buys' own life would place a call its legs had outlived.
        oldest = last - (math.ceil(self.config.fill_hours) - 1) * HOUR_MS
        if first < oldest:
            self.log.warning(
                f"room: {(oldest - first) // HOUR_MS} hours from {_stamp(first)} "
                "are too old to act on; not scanned"
            )
            first = oldest
        for close in range(first, last + 1, HOUR_MS):
            if not self._scan_hour(close, now):
                return

    def _settle(self, close: int) -> None:
        self.scanned = close
        self.cache.add(self._key("scanned"), str(close).encode())
        self.cache.add(self._key("throttle"), json.dumps(self.throttle.seen).encode())
        if self.sweep is not None and close % (BARS_EVERY_H * HOUR_MS) == 0:
            self._save_bars(perps=False)

    def _wait(self, close: int, what: str) -> bool:
        if (close, what) not in self._waits:
            self._waits = {w for w in self._waits if w[0] >= close}
            self._waits.add((close, what))
            self.log.info(f"room: hour {_stamp(close)} waits for {what}")
        return False

    def _scan_hour(self, close: int, now: int) -> bool:
        """Scan the hour closing at `close` (ms) on bars up to it; False while it must wait."""
        shut, size, mood, flush_on = self.gates(now)
        if shut.endswith("_unmeasured"):
            return self._wait(close, shut.removesuffix("_unmeasured"))
        if self._fresh(actors.UNIVERSE, now, 2) is None:
            return self._wait(close, "the screened universe")
        close_ns = close * 1_000_000
        ready: list[tuple[str, _Coin, int]] = []
        missing: list[str] = []
        for symbol in self.screened:
            coin = self.coins.get(str(self._id(symbol)))
            k = bisect_left(coin.ts, close_ns) if coin is not None else -1
            if coin is None or k >= len(coin.ts) or coin.ts[k] != close_ns:
                missing.append(symbol)
            else:
                ready.append((symbol, coin, k))
        if missing and close > self._swept_to:
            return self._wait(close, f"bars of {len(missing)} coins")
        if shut:
            self.log.info(f"room: not looking at hour {_stamp(close)} ({shut})")
            self._settle(close)
            return True
        found = []
        for symbol, coin, k in ready:
            cut = _Cut(coin, k)
            found.extend(
                (symbol, rule, cut) for rule in shapes(cut.high, cut.low, cut.close, cut.qv)
            )
        taken = self._calls(found, close // HOUR_MS, size, mood, flush_on, now)
        self.last_scan = (
            f"room: {len(self.screened)} coins, {len(ready)} ready, {len(missing)} stale/missing, "
            f"{len(found)} shapes, {taken} taken (hour {_stamp(close)})"
        )
        self.log.info(self.last_scan)
        if missing:
            self.log.warning(f"room: hour {_stamp(close)} scanned without {_names(missing)}")
        self._settle(close)
        return True

    def _calls(self, found: list, hour: int, size: float, mood, flush_on, now: int) -> int:
        taken = 0
        bounce = self._bounce(now)
        cfg = self.config
        for symbol, rule, cut in found:
            if not self.throttle.allow(f"{rule}:{symbol}", hour):
                continue
            iid = self._id(symbol)
            t = taste(cut.high, cut.low, cut.qv)
            off = misses(mood, t, flush_on, cfg.flush_rule, self.bounds)
            loud = is_loud(rule, off, cfg.loud_size)
            live = self.calls.live("scanner") + taken
            full = cfg.scanner_max_open > 0 and live >= cfg.scanner_max_open
            graded = not off or loud
            rest, weekday = self._weekend(hour, symbol, rule) if graded else ("", "")
            take = graded and not full and not rest
            share = round(size * (cfg.loud_size if loud else 1.0), 4)
            price = cut.close[-1]
            source = f"scanner {rule}{' loud' if loud else ''}{' bounce' if bounce else ''}"
            record = {
                "hour": hour, "symbol": symbol, "shape": rule, "price": price, "size": share,
                "mood": mood, "taken": take, "full": full, "off": off, "loud": loud,
                "bounce": bounce, **({"rest": rest} if rest else {}),
                **({"weekend": weekday} if weekday else {}),
                **({} if t is None else {"volx": t.volx, "daily": t.size, "bigpump": t.bigpump}),
            }  # fmt: skip
            self.signals.append(record)
            self._ask_book(iid, record)
            if not graded or rest:
                continue
            taken += take
            lo, hi = zone(price)
            target = cfg.target_a if rule == "A" else cfg.target_a2
            call = Call(iid, lo, hi, target, source, share, hour)
            why = f"{cfg.scanner_max_open} scanner calls already live" if full else ""
            # The zone is the shape's hour; the price checked against it is the latest.
            pending = (call, cut.latest, rule, None if t is None else t.volx, why)
            if self.cache.instrument(iid) is None:
                # The venues load no instruments up front: fetch this one, buy on arrival.
                waiting = self._awaiting.setdefault(str(iid), [])
                waiting.append(pending)
                if len(waiting) == 1:
                    self.request_instrument(iid)
                if isinstance(self.clock, LiveClock):
                    self._alert(
                        f"room-instrument-{iid}-{hour}",
                        timedelta(seconds=60),
                        lambda _event, key=str(iid): self._never_came(key),
                    )
                continue
            self._when_read(str(iid), pending)
        return taken

    def _weekend(self, hour: int, symbol: str, rule: str) -> tuple[str, str]:
        """`(why, day)`: why this long rests, empty if it does not, and the UTC day if a weekend.

        `hour` is the signal bar's close; with the rest off a weekend signal is still counted.
        """
        day = datetime.fromtimestamp(hour * 3600, UTC)
        if day.weekday() < 5:
            return "", ""
        key = "weekend_rest" if self.weekend_rest else "weekend_would_rest"
        self.counts[key] = self.counts.get(key, 0) + 1
        said = "rests" if self.weekend_rest else "would rest, bought: TRADING_ROOM_WEEKEND_REST off"
        when = _stamp(hour * HOUR_MS)
        self.log.info(f"room: {symbol} {rule} {said}; signal hour {when} is a {day:%A} UTC")
        return ("weekend_rest" if self.weekend_rest else ""), f"{day:%A}"

    def _coin_elsewhere(self, iid: InstrumentId, symbol: str, rule: str) -> str:
        """Why this long is passed over for a desk holding the coin on another venue, or empty.
        With the switch off the long is bought, and counted and logged as `coin_would_rest`."""
        other = coin_held(self.cache, iid, 1, self.id)
        if other is None:
            return ""
        key = "coin_rest" if self.one_bet_per_coin else "coin_would_rest"
        self.counts[key] = self.counts.get(key, 0) + 1
        if not self.one_bet_per_coin:
            self.log.info(f"room: {symbol} {rule} would rest, bought: {other} holds the coin")
            return ""
        return f"{other} already holds this coin"

    def _when_read(self, key: str, pending: tuple) -> None:
        if key in self._pending:
            self._placing.setdefault(key, []).append(pending)
        else:
            self._place(*pending)

    def _place(
        self, call: Call, price: float, rule: str, volx: float | None = None, why: str = ""
    ) -> None:
        symbol = call.instrument_id.symbol.value.removesuffix(self._suffix)
        base = symbol.removesuffix("USDT")
        if not why and self.shorts.holds(base):
            why = "room is short this coin"
        if not why and self.perp_longs.holds(base):
            why = "room is long this coin on its perp"
        if not why:
            why = self._coin_elsewhere(call.instrument_id, symbol, rule)
        if not why and self.long_venue == "auto":
            why = self._long_capped()
        if not why and self.long_venue == "auto":
            choice = self._choose(call, base)
            if choice.perp:
                self._place_perp_long(call, price, rule, choice, base, volx)
                return
        book = self._book_for(str(call.instrument_id), call.hour)
        why = why or self.calls.place(call, price, guard=_book_exits.guard(self, call, book))
        if why:
            self.log.info(f"room: {symbol} {rule} not bought: {why}")
            refusal(self, rule=RULE, why=why, side=1, symbol=symbol, signal=rule)
            self._not_taken(call, why, volx)
            return
        self._watch(call.instrument_id, manage=True)
        trade = self.calls.trades.get(str(call.instrument_id))
        if trade is not None:
            self._signal(trade, volx)

    # ---- the long side's market ----

    def _long_capped(self) -> str:
        """The spot calls' halt and caps, read before a perp is chosen: they bind both books."""
        r = self.calls.rules
        if self.calls.halt.halted:
            return "halted"
        if r.max_open > 0 and self.calls.live() >= r.max_open:
            return f"{r.max_open} calls already live"
        return ""

    def _choose(self, call: Call, base: str) -> Choice:
        """Spot or a perp for this long, logged and counted under `venue_<reason>`."""
        c = self.config
        held = self._margin_held()
        now = self.clock.timestamp_ns() // 1_000_000
        if self._fresh(actors.PERPS, now, c.short_stale_hours) is None:
            choice = Choice("spot", 1, "stale")
        elif held != f"{c.perp_margin.upper()}_MARGIN":
            choice = Choice("spot", 1, "margin")
        else:
            r = self.calls.rules
            stop = long_stop_distance(call.lo, call.hi, r.split, r.stop_below)
            notional = min(
                r.risk_fraction * r.capital * call.size / (stop + r.cost),
                r.max_notional * r.capital,
            )
            coin = self.coins.get(str(call.instrument_id))
            # No bars to read the worst hour from reads as a 100% hour: 1x.
            worst = worst_drop(coin.low, coin.close, c.worst_hours) if coin is not None else 1.0
            quotes = [
                Quote(
                    k.symbol,
                    k.settle,
                    c.venue_taker,
                    k.volume,
                    k.spread,
                    k.funding8h,
                    k.max_leverage,
                )
                for k in self.listed.get(base, ())
            ]
            choice = self._funded(choose(stop, worst, notional, quotes, self.venue_rules),
                                  notional)  # fmt: skip
        passed = ",".join(f"{s}:{w}" for s, w in choice.rejected)
        self.log.info(
            f"room: {base} long on {choice.symbol} at {choice.leverage}x ({choice.reason})"
            + (f"; passed over {passed}" if passed else "")
        )
        refusal(self, rule=RULE, why=f"venue_{choice.reason}", side=1, symbol=base,
                chosen=choice.symbol, leverage=choice.leverage,
                rejected=passed or None)  # fmt: skip
        return choice

    def _funded(self, choice: Choice, notional: float) -> Choice:
        """Spot when the perp's wallet cannot post the margin: a perp venue's wallet is its
        own (Binance futures apart from spot), and an empty one refuses every perp long."""
        instrument = self.cache.instrument(self._perp_id(choice.symbol)) if choice.perp else None
        free = self.perp_longs._free(instrument) if instrument is not None else None
        if free is None or free >= notional / choice.leverage * 1.05:
            return choice
        passed = (*choice.rejected, (choice.symbol, f"unfunded:{free:.2f}"))
        return Choice("spot", 1, "unfunded", rejected=passed)

    def _place_perp_long(
        self, call: Call, price: float, rule: str, choice: Choice, base: str, volx: float | None
    ) -> None:
        """The long on the chosen perp, at the spot call's zone: one bet per coin and side."""
        contract = next(k for k in self.listed[base] if k.symbol == choice.symbol)
        iid = self._perp_id(contract.symbol)

        def again() -> str:
            if str(call.instrument_id) in self.calls.trades:
                return "room is long this coin on spot"
            return "room is short this coin" if self.shorts.holds(base) else ""

        missing = f"no instrument {iid}" if self.cache.instrument(iid) is None else ""
        if why := again() or missing:
            self._bought_perp(iid, contract.symbol, rule, volx, why)
            return
        perp = Call(iid, call.lo, call.hi, call.target, call.source, call.size, call.hour)
        self._on_perp_book(
            self.perp_longs, perp, price, contract, choice.leverage,
            lambda why: self._bought_perp(iid, contract.symbol, rule, volx, why), again,
        )  # fmt: skip

    def _bought_perp(
        self, iid: InstrumentId, symbol: str, rule: str, volx: float | None, why: str
    ) -> None:
        if why:
            self.log.info(f"room: {symbol} {rule} not bought on the perp: {why}")
            refusal(self, rule=RULE, why=why, side=1, symbol=symbol, signal=rule)
            return
        self._watch_perp(iid)
        trade = self.perp_longs.trades.get(str(iid))
        instrument = self.cache.instrument(iid)
        if trade is None or instrument is None:
            return
        orders = [self.cache.order(ClientOrderId(oid)) for oid in trade.legs]
        legs = [(float(o.price), float(o.quantity)) for o in orders if o is not None]
        btc = self._fresh(actors.BTC, self.clock.timestamp_ns() // 1_000_000, 1)
        rules = self.perp_longs.rules
        trade.carded = True
        self._card(iid, lambda book: _signal.entry(
            instrument, trade, legs, rules, btc=btc, volx=volx, margin=rules.margin, book=book,
        ))  # fmt: skip

    def _took_part(self, trade: Trade, px: float) -> None:
        instrument = self.cache.instrument(InstrumentId.from_str(trade.instrument))
        if instrument is not None and sig.spot(instrument):
            rules = self.calls.rules
            self._card(instrument.id, lambda book: _signal.took_part(
                instrument, trade, px, rules, book=book
            ))  # fmt: skip

    def _perp_long_took_part(self, trade: Trade, px: float) -> None:
        instrument = self.cache.instrument(InstrumentId.from_str(trade.instrument))
        if instrument is not None:
            rules = self.perp_longs.rules
            self._card(instrument.id, lambda book: _signal.took_part(
                instrument, trade, px, rules, rules.margin, book=book
            ))  # fmt: skip

    def _short_took_part(self, trade: ShortTrade, px: float) -> None:
        instrument = self.cache.instrument(InstrumentId.from_str(trade.instrument))
        if instrument is not None:
            rules = self.shorts.rules
            self._card(instrument.id, lambda book: _signal.took_part(
                instrument, trade, px, rules, rules.margin, side=-1, book=book
            ))  # fmt: skip

    def _perp_long_closed(self, trade: Trade) -> None:
        instrument = self.cache.instrument(InstrumentId.from_str(trade.instrument))
        if instrument is not None:
            margin = self.perp_longs.rules.margin
            self._card(instrument.id, lambda book: _signal.closed(
                instrument, trade, margin, book=book
            ))  # fmt: skip

    def _not_taken(self, call: Call, why: str, volx: float | None) -> None:
        """A graded call the rule did not buy, posted with its plan and why, never silently."""
        instrument = self.cache.instrument(call.instrument_id)
        if instrument is None or not sig.spot(instrument):
            return
        btc = self._fresh(actors.BTC, self.clock.timestamp_ns() // 1_000_000, 1)
        rules = self.calls.rules
        self._post(
            str(call.instrument_id),
            call.hour,
            lambda book: _signal.not_taken(
                instrument, call, rules, why, btc=btc, volx=volx, book=book
            ),
        )

    def _signal(self, trade: Trade, volx: float | None) -> None:
        """The call's buys as they were placed, for the signals channel; NOT TAKEN if every
        leg was refused before the card was built."""
        instrument = self.cache.instrument(InstrumentId.from_str(trade.instrument))
        orders = [self.cache.order(ClientOrderId(oid)) for oid in trade.legs]
        legs = [(float(o.price), float(o.quantity)) for o in orders if o is not None]
        if not legs or not sig.spot(instrument):
            return
        btc = self._fresh(actors.BTC, self.clock.timestamp_ns() // 1_000_000, 1)
        rules = self.calls.rules

        def card(book: dict | None) -> dict:
            refused = trade.reason if trade.status == "expired" else ""
            trade.carded = True
            return _signal.entry(
                instrument, trade, legs, rules, btc=btc, volx=volx, refused=refused, book=book
            )

        self._post(trade.instrument, trade.hour, card)

    def _perp_news(self, side: int) -> Callable[[Trade, str], None]:
        """The perp side's news: none for a call whose card never went out."""
        book = self.perp_longs if side > 0 else self.shorts

        def post(trade: Trade, kind: str) -> None:
            instrument = self.cache.instrument(InstrumentId.from_str(trade.instrument))
            if instrument is None or (kind in ("refused", "expired") and not trade.carded):
                return
            rules = book.rules
            self._card(instrument.id, lambda b: _signal.news(
                instrument, trade, kind, rules, rules.margin, side, book=b
            ))  # fmt: skip

        return post

    def _news(self, trade: Trade, kind: str) -> None:
        """A refusal after its BUY card went out, a later leg filled, or the stop raised."""
        instrument = self.cache.instrument(InstrumentId.from_str(trade.instrument))
        if instrument is None or not sig.spot(instrument):
            return
        if kind in ("refused", "expired") and not trade.carded:
            return
        if kind == "refused":
            if trade.carded:
                orders = [self.cache.order(ClientOrderId(oid)) for oid in trade.legs]
                legs = [(float(o.price), float(o.quantity)) for o in orders if o is not None]
                rules = self.calls.rules
                self._card(instrument.id, lambda book: _signal.entry(
                    instrument, trade, legs, rules, refused=trade.reason, book=book
                ))  # fmt: skip
            return
        rules = self.calls.rules
        self._card(instrument.id, lambda book: _signal.news(
            instrument, trade, kind, rules, book=book
        ))  # fmt: skip

    def _closed(self, trade: Trade) -> None:
        instrument = self.cache.instrument(InstrumentId.from_str(trade.instrument))
        if sig.spot(instrument):
            self._card(instrument.id, lambda book: _signal.closed(instrument, trade, book=book))

    def _alert(self, name: str, wait: timedelta, callback: Callable[[Any], None]) -> None:
        """One wait per coin and hour, however many shapes join it: a second replaces it."""
        at = self.clock.utc_now() + wait
        self.clock.set_time_alert(name=name, alert_time=at, callback=callback, override=True)

    def _never_came(self, key: str) -> None:
        for _call, _price, rule, *_ in self._awaiting.pop(key, []):
            self.log.warning(f"room: {key} {rule} not bought: the venue never sent its instrument")
            refusal(self, rule=RULE, why="no instrument", side=1, symbol=key, signal=rule)

    def on_instrument(self, instrument: Any) -> None:
        for waiting in self._awaiting.pop(str(instrument.id), []):
            self._when_read(str(instrument.id), waiting)

    # ---- the short side ----

    def _on_perps(self, payload: dict) -> None:
        caps = self._brackets()
        self.listed = {}
        for row in payload.get("listed") or ():
            contract = _capped(Contract(**row), caps)
            self.listed.setdefault(contract.base, []).append(contract)
        listed = [_capped(Contract(**c), caps) for c in payload.get("contracts") or ()]
        self.contracts = {c.symbol: c for c in listed[: self.config.max_symbols]}
        self.gauges[actors.PERPS] = payload
        kept = self._perp_kept()
        for key in [k for k in self.perp_coins if k not in kept]:
            del self.perp_coins[key]
        self._want_perps()

    def _want_perps(self) -> None:
        if self.perp_sweep is None:
            return
        last = {}
        for symbol in self.contracts:
            coin = self.perp_coins.setdefault(symbol, _Coin())
            last[symbol] = coin.ts[-1] // 1_000_000 - HOUR_MS if coin.ts else 0
        self.perp_sweep.want(last, self.clock.timestamp_ns() // 1_000_000)

    def _on_perp_bars(self, payload: dict) -> None:
        keep = self.config.history
        for symbol, rows in (payload.get("bars") or {}).items():
            coin = self.perp_coins.get(symbol)
            if coin is None:
                continue
            for t, high, low, close, qv in rows:
                coin.put((int(t) + HOUR_MS) * 1_000_000, high, low, close, qv, keep)
        if payload.get("hour") is not None:
            self._perp_swept_to = max(self._perp_swept_to, int(payload["hour"]) + HOUR_MS)
        self._short_catch_up(None)
        now = self.clock.timestamp_ns() // 1_000_000
        if self._perp_swept_to < now // HOUR_MS * HOUR_MS:
            self._want_perps()

    @guarded
    def _short_catch_up(self, _event: Any) -> None:
        """Every closed hour the short side has not settled, oldest first, as `_catch_up`."""
        if not self.shorts_on:
            return
        now = self.clock.timestamp_ns() // 1_000_000
        last = now // HOUR_MS * HOUR_MS
        first = last if self.perp_scanned is None else self.perp_scanned + HOUR_MS
        first = max(first, last - (math.ceil(self.config.fill_hours) - 1) * HOUR_MS)
        for close in range(first, last + 1, HOUR_MS):
            if not self._short_hour(close, now):
                return

    def _short_settle(self, close: int) -> None:
        self.perp_scanned = close
        self.cache.add(self._key("perp_scanned"), str(close).encode())
        self.cache.add(self._key("a2_armed"), json.dumps(self.a2_armed).encode())
        self.cache.add(self._key("throttle"), json.dumps(self.throttle.seen).encode())
        if self.perp_sweep is not None and close % (BARS_EVERY_H * HOUR_MS) == 0:
            self._save_bars(perps=True)

    def short_rest(self, now_ms: int) -> tuple[str, str]:
        """Why the short side rests this hour and the reading that bound; empty when it may sell.
        `stale` waits for the reading; `margin`, `btc` and `pump` settle the hour unscanned."""
        return market_gates.short_gate(
            self.gauges, now_ms, self.short_bounds(), self._margin_held()
        )

    def _margin_held(self) -> str:
        """The perp account's margin mode as its venue client last read it, or `unread`."""
        raw = self.cache.get(topics.margin_key(str(self._perp_venue)))
        return raw.decode() if raw else "unread"

    def _brackets(self) -> dict[str, list[float]]:
        """`{symbol: [max leverage, maintenance]}` as the perp venue's client published them."""
        raw = self.cache.get(topics.brackets_key(str(self._perp_venue)))
        return json.loads(raw) if raw else {}

    def _short_wait(self, close: int, what: str) -> bool:
        if (close, what) not in self._waits:
            self._waits.add((close, what))
            self.log.info(f"room: short hour {_stamp(close)} waits for {what}")
            refusal(self, rule=RULE, why="short_stale", side=-1, detail=what, hour=close // HOUR_MS)
        return False

    def _short_hour(self, close: int, now: int) -> bool:
        """Scan the perps for the hour closing at `close` (ms); False while it must wait."""
        rest, reading = self.short_rest(now)
        if rest == "stale":
            return self._short_wait(close, reading)
        close_ns = close * 1_000_000
        ready, missing = [], []
        for symbol, contract in self.contracts.items():
            coin = self.perp_coins.get(symbol)
            k = bisect_left(coin.ts, close_ns) if coin is not None else -1
            if coin is None or k >= len(coin.ts) or coin.ts[k] != close_ns:
                missing.append(symbol)
            else:
                ready.append((contract, _Cut(coin, k)))
        if missing and close > self._perp_swept_to:
            return self._short_wait(close, f"bars of {len(missing)} perps")
        if missing:
            refusal(self, rule=RULE, why="short_stale", side=-1, detail=f"{len(missing)} perps",
                    hour=close // HOUR_MS)  # fmt: skip
        hour = close // HOUR_MS
        signalled: dict[tuple[str, str], list[tuple[Contract, _Cut]]] = {}
        for contract, cut in ready:
            for rule in self._short_signals(contract.symbol, cut, hour):
                signalled.setdefault((rule, contract.base), []).append((contract, cut))
        if rest:
            self.log.info(f"room: no shorts at hour {_stamp(close)} ({reading})")
            refusal(self, rule=RULE, why=f"short_{rest}", side=-1, detail=reading, hour=hour)
            self._short_settle(close)
            return True
        taken = 0
        for (rule, base), found in signalled.items():
            chosen = instrument_for(-1, base, [c for c, _ in found])
            cut = next(cut for c, cut in found if c is chosen)
            taken += self._short_call(chosen, cut, hour, rule)  # type: ignore[arg-type]
        self.log.info(
            f"room: {len(self.contracts)} perps, {len(ready)} ready, {len(missing)} missing, "
            f"{len(signalled)} short signals, {taken} sent to their book (hour {_stamp(close)})"
        )
        self._short_settle(close)
        return True

    def _short_signals(self, symbol: str, cut: _Cut, hour: int) -> list[str]:
        """The enabled short variants this contract shows at `hour`, and A2 armed on it."""
        armed = self.a2_armed.get(symbol, [])
        out = []
        prev = cut.close[-2] if len(cut.close) > 1 else math.nan
        if "A2-fail" in self.short_rules and a2_fails(armed, hour, prev, cut.close[-1]):
            out.append("A2-fail")
        if "A-short" in self.short_rules and "A-short" in short_shapes(
            cut.high, cut.low, cut.close, cut.qv
        ):
            out.append("A-short")
        if "A2" in shapes(cut.high, cut.low, cut.close, cut.qv):
            armed.append([hour, a2_floor(cut.low)])
        kept = [a for a in armed if a[0] + A2_FAIL_HOURS > hour]
        if kept:
            self.a2_armed[symbol] = kept
        else:
            self.a2_armed.pop(symbol, None)
        return out

    def _short_call(self, contract: Contract, cut: _Cut, hour: int, rule: str) -> bool:
        cfg = self.config
        if not self.throttle.allow(f"{rule}:{contract.base}", hour):
            return False
        iid = self._perp_id(contract.symbol)
        mood = self.gauges[actors.MOOD].get("mood")
        t = taste(cut.high, cut.low, cut.qv)
        off = short_misses(
            None if mood is None else float(mood), t, contract.funding8h, self.bounds,
            cfg.short_mood_max, cfg.short_max_funding,
        )  # fmt: skip
        if contract.base in self._long_bases():
            off.append("long_held")
        detail = {"symbol": contract.symbol, "settle": contract.settle, "hour": hour,
                  "signal": rule, "mood": mood, "funding8h": contract.funding8h}  # fmt: skip
        if off:
            self.log.info(f"room: {contract.symbol} {rule} not sold: {','.join(off)}")
            why = ",".join(f"short_{o}" for o in off)
            refusal(self, rule=RULE, why=why, side=-1, **detail)
            return False
        instrument = self.cache.instrument(iid)
        if instrument is None:
            refusal(self, rule=RULE, why="no instrument", side=-1, **detail)
            return False
        lo, hi = short_zone(cut.close[-1])
        call = Call(iid, lo, hi, cfg.target_a, f"scanner {rule}", cfg.short_size, hour)
        stop = stop_of(call, self.shorts.rules, float(instrument.price_increment))
        lev = leverage_for(
            stop / lo - 1, worst_rise(cut.high, cut.close, cfg.worst_hours),
            contract.max_leverage, k=cfg.leverage_k, cap=self.max_leverage,
            maintenance=cfg.maintenance,
        )  # fmt: skip
        self._on_perp_book(
            self.shorts, call, cut.latest, contract, lev,
            lambda why: self._sold(call, rule, lev, detail, why),
            again=lambda: "room is long this coin" if contract.base in self._long_bases() else "",
        )  # fmt: skip
        return True

    def _on_perp_book(
        self, manager: Shorts, call: Call, price: float, contract: Contract, lev: int,
        done: Callable[[str], None], again: Callable[[], str] = lambda: "",
    ) -> None:  # fmt: skip
        """Place `call` on `manager` once its perp's own book is read; `done` gets why not, or ''.
        `again` repeats a check another entry could have changed while the book was read."""

        def read(book: dict | None) -> None:
            if why := again():
                done(why)
                return
            guard = _book_exits.guard(self, call, book, manager.side)
            done(manager.place(call, price, contract, lev, guard=guard))

        self.snapshots.ask(call.instrument_id, read)

    def _sold(self, call: Call, rule: str, lev: int, detail: dict, why: str) -> None:
        symbol = detail["symbol"]
        if why:
            self.log.info(f"room: {symbol} {rule} not sold: {why}")
            refusal(self, rule=RULE, why=why, side=-1, leverage=lev, **detail)
            return
        self._watch_perp(call.instrument_id)
        trade = self.shorts.trades.get(str(call.instrument_id))
        if trade is not None:
            self._short_signal(trade)

    def _long_bases(self) -> set[str]:
        """Coins room is long, on spot or on a perp."""
        return {
            InstrumentId.from_str(k).symbol.value.removesuffix(self._suffix).removesuffix("USDT")
            for k, t in self.calls.trades.items()
            if t.live
        } | {t.base for t in self.perp_longs.trades.values() if t.live}

    def _short_signal(self, trade: ShortTrade) -> None:
        instrument = self.cache.instrument(InstrumentId.from_str(trade.instrument))
        orders = [self.cache.order(ClientOrderId(oid)) for oid in trade.legs]
        legs = [(float(o.price), float(o.quantity)) for o in orders if o is not None]
        if not legs or instrument is None:
            return
        btc = self._fresh(actors.BTC, self.clock.timestamp_ns() // 1_000_000, 1)
        trade.carded = True
        rules = self.shorts.rules
        self._card(instrument.id, lambda book: _signal.short_entry(
            instrument, trade, legs, rules, btc=btc, book=book
        ))  # fmt: skip

    def _short_closed(self, trade: ShortTrade) -> None:
        instrument = self.cache.instrument(InstrumentId.from_str(trade.instrument))
        if instrument is not None:
            margin = self.shorts.rules.margin
            self._card(instrument.id, lambda book: _signal.short_closed(
                instrument, trade, margin, book=book
            ))  # fmt: skip

    # ---- the book beside a signal ----

    def _card(self, iid: Any, build: Callable[[dict | None], dict]) -> None:
        """Send a card with the coin's book as it stands now; without one if none answers."""
        self.snapshots.ask(iid, lambda book: sig.publish(self, build(book)))

    def _live(self) -> bool:
        """Whether a snapshot can be asked for: a backtest has no venue to answer."""
        return _book.live(self.clock)

    def _ask_book(self, iid: InstrumentId, record: dict) -> None:
        """One snapshot answers every shape the coin showed this hour."""
        pending = self._pending.setdefault(str(iid), [])
        pending.append(record)
        if self._live():
            if len(pending) == 1:
                depth = _book.snapshot_depth(iid, self.config.book_depth)
                self.request_order_book_snapshot(iid, limit=depth)
            self._alert(
                f"room-book-{iid}-{record['hour']}",
                timedelta(seconds=20),
                lambda _event: self._record(str(iid), None),
            )
        else:
            self._record(str(iid), None)

    def _on_book(self, deltas: OrderBookDeltas) -> None:
        key = str(deltas.instrument_id)
        pending = self._pending.get(key)
        if pending:
            # The shapes of one coin's hour share its close, so one view serves them all.
            self._record(key, _book.read(self, deltas, float(pending[0]["price"])) or None)
            self._release(key)

    def _record(self, key: str, book: dict | None) -> None:
        for record in self._pending.pop(key, []):
            self._note(key, record, book)
        for pending in self._placing.pop(key, []):
            self._place(*pending)

    def _note(self, key: str, record: dict, book: dict | None) -> None:
        if book:
            record.update(book)
            self._books[key] = (int(record["hour"]), book)
        detail = " ".join(f"{k}={v}" for k, v in record.items() if k not in ("hour",))
        self.log.info(f"room signal: {detail}")
        refusal(
            self,
            rule=RULE,
            why="signal"
            if record["taken"]
            else record.get("rest") or ",".join(record["off"]) or "full",
            side=1,
            **{k: v for k, v in record.items() if k not in ("off",)},
        )

    def _post(self, key: str, hour: int, build: Callable[[dict | None], dict]) -> None:
        """Publish the signal with its book, waiting up to `POST_WAIT` for one still on its way."""
        pending = self._pending.get(key, [])
        if not any(int(r["hour"]) == hour for r in pending) or not self._live():
            sig.publish(self, build(self._book_for(key, hour)))
            return
        self._posts.setdefault(key, []).append((hour, build))
        self._alert(f"room-post-{key}-{hour}", POST_WAIT, lambda _event: self._release(key))

    def _release(self, key: str) -> None:
        for hour, build in self._posts.pop(key, []):
            sig.publish(self, build(self._book_for(key, hour)))

    def _book_for(self, key: str, hour: int) -> dict | None:
        held = self._books.get(key)
        return held[1] if held is not None and held[0] == hour else None

    def on_stop(self) -> None:
        for key in list(self._posts):
            self._release(key)
        for gauge in self._hosted:
            gauge.stop()
        if self.market_watch is not None:
            self.market_watch.stop()
        for watch in self.watches:
            watch.flush()
        # Calls, their stops and targets stay; only the cache keeps the record.
        self.calls.save()
        self.shorts.save()
        self.perp_longs.save()
        if self.perp_sweep is not None:
            self._save_bars(perps=True)
        self.cache.add(self._key("throttle"), json.dumps(self.throttle.seen).encode())
        if self.sweep is not None:
            self._save_bars(perps=False)
