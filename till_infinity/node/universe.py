"""Desks for the coins the universe scan selects, added and retired while the node runs.

A Nautilus `Controller` is what lets `Trader.add_strategy` work after start. A coin
leaving the active set keeps its desks, barred from entries, until all are flat with no
working order; only then are they removed, so the sweeper never closes a live position.
A screened rule instead gets its desk when the screener reads its entry, until flat.
"""

from __future__ import annotations

import json
import os
from datetime import timedelta
from typing import Any

from nautilus_trader.config import ImportableControllerConfig
from nautilus_trader.live.config import ControllerConfig
from nautilus_trader.model.identifiers import InstrumentId, StrategyId, Venue
from nautilus_trader.trading.controller import Controller

from till_infinity.node import desks
from till_infinity.risk.overlap import holder
from till_infinity.risk.universe import roster
from till_infinity.risk.universe.owned import coin, owned
from till_infinity.risk.universe.scanner import ScanConfig
from till_infinity.utils import pairs, topics


def _float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


#: The market makers' scan where it differs from the main one; each `TRADING_SCAN_MM_<NAME>`.
#: A 10 bps spread is one 0.1% maker fee, so a quote at the fee floor sits at the touch; a
#: tick past 5 bps leaves two prices in it. Bybit spot on 2026-12-25, 88 coins past the shared
#: filters: 20 bps and 5 bps keep 0, 10 bps keeps 3. Wide books are thin, so the 15M turnover
#: ceiling is lifted and the thinner best level needs only 100 USDT.
MM_DEFAULTS: dict[str, float] = {
    "TOP_N": 2,
    "MIN_SPREAD_BPS": 10.0,
    "MAX_SPREAD_BPS": 100.0,
    "MAX_TICK_BPS": 5.0,
    "MIN_TOP_QUOTE": 100.0,
    "MAX_QUOTE_VOLUME": 1e12,
    "DWELL_HOURS": 24.0,
}


def market_maker_desk(strategy: Any) -> bool:
    return ".strategies.mm." in type(strategy).__module__


def makers() -> tuple[str, ...]:
    """The market makers' strategy classes: each of their desk ids is one, a dash, a tag."""
    from till_infinity.strategies import _leaves

    mm = {leaf.strategy for leaf in _leaves.LEAVES if ".strategies.mm." in leaf.strategy.__module__}
    return tuple(sorted(cls.__name__ for cls in mm))


def _dust(cache: Any, position: Any) -> bool:
    """A spot long under the venue's minimum: what fees taken in the coin leave unsellable."""
    from till_infinity.utils.dust import dust

    instrument = cache.instrument(position.instrument_id)
    price = position.avg_px_open
    return (
        instrument is not None
        and position.is_long
        and dust(instrument, position.quantity.as_decimal(), price)
    )


def _seats(venue: str) -> set[str]:
    """The coins the market makers' scan held when it last wrote its snapshot."""
    path = scan_config(venue, desks.MM).snapshot.format(venue=venue.lower())
    try:
        with open(path) as f:
            return {str(s) for s in json.load(f).get("instruments") or []}
    except (OSError, ValueError, AttributeError):
        return set()


def _product(venue: str) -> str:
    """`TRADING_SCAN_MM_PRODUCT_<VENUE>`, then `TRADING_SCAN_MM_PRODUCT`: `spot` or `linear`.
    It must match the venue's own product, or the desks name instruments it does not load."""
    said = os.environ.get(f"TRADING_SCAN_MM_PRODUCT_{venue.upper()}") or os.environ.get(
        "TRADING_SCAN_MM_PRODUCT"
    )
    return (said or "spot").strip().lower()


def quotes(kind: str = "") -> tuple[str, ...]:
    """`TRADING_SCAN_QUOTES` (`USDT,USDC,BTC`), else the older `TRADING_SCAN_QUOTE`; USDT when
    neither is set. The market makers read `TRADING_SCAN_MM_QUOTES` first."""
    said = os.environ.get("TRADING_SCAN_MM_QUOTES") if kind == desks.MM else None
    said = said or os.environ.get("TRADING_SCAN_QUOTES") or os.environ.get("TRADING_SCAN_QUOTE")
    return pairs.parse(said)


def scan_config(venue: str, kind: str = "") -> ScanConfig:
    """The scan for `venue`, from the environment; unset settings keep `ScanConfig`'s defaults.

    Scan set `kind` "mm" reads `TRADING_SCAN_MM_<NAME>` first for the names in `MM_DEFAULTS`.
    """
    from till_infinity import venues

    d = ScanConfig(venue=venue, kind="bybit")

    def mm(name: str, default: float) -> float:
        if kind != desks.MM:
            return default
        return _float(f"TRADING_SCAN_MM_{name}", MM_DEFAULTS.get(name, default))

    return ScanConfig(
        venue=venue,
        kind=venues.kind(venue),
        set=kind,
        component_id=f"UniverseScanner-{venue}" + (f"-{kind.upper()}" if kind else ""),
        base_url=(os.environ.get(f"TRADING_SCAN_URL_{venue.upper()}") or "").strip(),
        every_minutes=_float("TRADING_SCAN_EVERY_MINUTES", d.every_minutes),
        top_n=int(mm("TOP_N", _float("TRADING_SCAN_TOP_N", d.top_n))),
        exit_rank=int(_float("TRADING_SCAN_EXIT_RANK", d.exit_rank)),
        misses=int(_float("TRADING_SCAN_MISSES", d.misses)),
        dwell_hours=mm("DWELL_HOURS", _float("TRADING_SCAN_DWELL_HOURS", d.dwell_hours)),
        quotes=quotes(kind),
        min_turnover=_float("TRADING_SCAN_MIN_QUOTE_VOLUME", d.min_turnover),
        max_turnover=mm(
            "MAX_QUOTE_VOLUME", _float("TRADING_SCAN_MAX_QUOTE_VOLUME", d.max_turnover)
        ),
        min_median=_float("TRADING_SCAN_MIN_MEDIAN_VOLUME", d.min_median),
        max_median=_float("TRADING_SCAN_MAX_MEDIAN_VOLUME", d.max_median),
        days=int(_float("TRADING_SCAN_MIN_AGE_DAYS", d.days)),
        max_spread_bps=mm(
            "MAX_SPREAD_BPS", _float("TRADING_SCAN_MAX_SPREAD_BPS", d.max_spread_bps)
        ),
        min_spread_bps=mm("MIN_SPREAD_BPS", 0.0),
        max_tick_bps=mm("MAX_TICK_BPS", 0.0),
        min_top_quote=mm("MIN_TOP_QUOTE", 0.0),
        min_spread_vol=mm("MIN_SPREAD_VOL", 0.0),
        product=_product(venue) if kind == desks.MM else "spot",
        held=desks.deployed(venue) if kind == desks.MM else (),
        makers=makers() if kind == desks.MM else (),
        skip_flagged=(os.environ.get("TRADING_SCAN_SKIP_FLAGGED") or "1").strip() != "0",
        exclude=desks._names((os.environ.get("TRADING_SCAN_EXCLUDE") or "").upper()),
        claims=kind == desks.MM or bool(desks.seated(venue)),
        snapshot=(os.environ.get("TILL_UNIVERSE_SNAPSHOT") or d.snapshot)
        .strip()
        .replace("{venue}", "{venue}" + (f"-{kind}" if kind else "")),
    )


def controller_config(names: tuple[str, ...] | None = None) -> ImportableControllerConfig | None:
    """The controller, for every venue that scans; None when none does."""
    scanning = tuple(v for v in (names or desks.venues()) if desks.scan_sets(v))
    if not scanning:
        return None
    return ImportableControllerConfig(
        controller_path=f"{UniverseController.__module__}:{UniverseController.__name__}",
        config_path=f"{UniverseControllerConfig.__module__}:{UniverseControllerConfig.__name__}",
        config={"venues": list(scanning)},
    )


class UniverseControllerConfig(ControllerConfig, kw_only=True, frozen=True):
    venues: tuple[str, ...] = ()
    #: Seconds between checks on whether a leaving coin's desks are flat yet.
    every_seconds: int = 60
    #: A spawned desk is kept this long at least, so an entry still on its way to the venue
    #: is not read as flat: one 5m step.
    grace_seconds: int = 300


class UniverseController(Controller):
    def __init__(self, trader: Any, config: UniverseControllerConfig | None = None) -> None:
        super().__init__(trader, config or UniverseControllerConfig())
        self.venues = tuple(self.config.venues)
        #: (venue, symbol) -> the strategy ids of its desks.
        self.desks: dict[tuple[str, str], list[str]] = {}
        #: (venue, symbol) -> the scan set that opened its desks: one set a coin.
        self.sets: dict[tuple[str, str], str] = {}
        self.departing: set[tuple[str, str]] = set()
        #: Strategy id of each desk the screener spawned -> (venue, symbol, ns started).
        self.spawned: dict[str, tuple[str, str, int]] = {}
        #: How often a market maker stood aside from a coin another book took while it quoted.
        self.counts = {"stood_aside": 0}

    def on_start(self) -> None:
        roster.drop(self.cache, sorted(roster.running(self.cache)))
        self.adopt()
        topics.subscribe(self, topics.UNIVERSE, self.on_scan)
        topics.subscribe(self, topics.SCREENED, self.on_screened)
        every = timedelta(seconds=self.config.every_seconds)
        self.clock.set_timer(name="universe-tend", interval=every, callback=self.tend)

    def adopt(self) -> None:
        """Rebuild the desks that own an open position from before a restart, as leaving. A
        market maker whose coin still holds a seat in the last mm scan, and which `one_maker`
        still names, stays: it takes the coin it holds as its stock instead of selling it.
        One whose scan set or rule is off is rebuilt leaving too, to sell through its own exit;
        any other owner no scan set builds is the sweeper's."""
        running = {str(s) for s in self._trader.strategy_ids()}
        for venue in self.venues:
            seats = _seats(venue)
            for position in self.cache.positions_open(venue=Venue(venue)):
                owner = str(position.strategy_id)
                symbol = position.instrument_id.symbol.value
                if owner in running or (venue, symbol) in self.desks:
                    continue
                if not self._adopt_scanned(venue, symbol, owner, seats):
                    self._adopt_maker(venue, symbol, owner)
        self.stand_aside()

    def _adopt_scanned(self, venue: str, symbol: str, owner: str, seats: set[str]) -> bool:
        for kind in desks.scan_sets(venue):
            built = desks.for_symbol(venue, symbol, kind, every=True)
            if kind == desks.MM:
                # Only the owner: `one_maker` may name another rule since it opened.
                built = [s for s in built if str(s.id) == owner]
            if owner not in {str(s.id) for s in built}:
                continue
            if not self.open(venue, symbol, built, kind):
                continue
            named = {str(s.id) for s in desks.for_symbol(venue, symbol, kind)}
            if kind == desks.MM and symbol in seats and owner in named:
                self.log.info(f"universe: {owner} kept its stock across the restart")
            else:
                self.retire(venue, symbol)
            return True
        return False

    def _adopt_maker(self, venue: str, symbol: str, owner: str) -> None:
        built = desks.owned(venue, symbol, owner)
        if not built or not market_maker_desk(built[0]):
            return
        if self.open(venue, symbol, built, desks.MM):
            self.log.warning(f"universe: {owner} holds {symbol} with no scan set for it; selling")
            self.retire(venue, symbol)

    def on_scan(self, msg: object) -> None:
        if not isinstance(msg, dict) or msg.get("venue") not in self.venues:
            return
        venue, kind = str(msg["venue"]), str(msg.get("set") or "")
        want = [str(s) for s in msg.get("instruments") or []]
        seated = desks.seated(venue, kind)
        for symbol in want if seated else ():
            key = (venue, symbol)
            other = self.sets.get(key, kind)
            if other != kind:
                # One bet per instrument: the main set outranks the market makers'.
                if kind != desks.MM and key not in self.departing:
                    self.retire(venue, symbol)
                continue
            if key in self.departing:
                self.stay(venue, symbol)
            elif key not in self.desks and self.free(venue, symbol, kind):
                self.open(venue, symbol, desks.for_symbol(venue, symbol, kind, seated), kind)
        for v, symbol in list(self.desks):
            key = (v, symbol)
            mine = v == venue and self.sets.get(key, "") == kind
            if mine and symbol not in want and key not in self.departing:
                self.retire(v, symbol)
        if kind != desks.MM:
            here = [(i, sym in want) for i, (v, sym, _) in self.spawned.items() if v == venue]
            roster.join(self.cache, [i for i, kept in here if kept])
            gone = [i for i, kept in here if not kept]
            roster.mark_leaving(self.cache, gone)
            self._cancel_entries(gone)
        self.tend()

    def on_screened(self, msg: object) -> None:
        """Spawn the rule's desk on the coin, from a copy of the screener's frame, so it decides
        the bar the screener fired on. A desk of that rule already running decides it itself."""
        if not isinstance(msg, dict) or msg.get("venue") not in self.venues:
            return
        venue, symbol, rule = str(msg["venue"]), str(msg["instrument"]), str(msg["rule"])
        if self.clock.timestamp_ns() >= int(msg.get("until") or 0):
            self.log.warning(f"universe: {rule} on {symbol}.{venue} arrived stale; not spawned")
            return
        built = desks.for_symbol(venue, symbol, "", (rule,))
        if len(built) != 1 or self._strategy(built[0].id) is not None:
            return
        iid = InstrumentId.from_str(f"{symbol}.{venue}")
        if self.sets.get((venue, symbol)) == desks.MM or holder(self.cache, iid, 1):
            self.log.info(f"universe: {rule} on {symbol}.{venue} declined: the coin is held")
            return
        screener = next(
            (a for a in self._trader.actors() if str(a.id) == f"NfiScreener-{venue}"), None
        )
        frame = screener.seed(symbol) if screener is not None else None
        if frame is None:
            self.log.warning(f"universe: {rule} on {symbol}.{venue} has no warm frame to seed")
            return
        built[0].frame = frame
        ids = self._launch(venue, symbol, built)
        if ids:
            screener.note_spawned()
            self.spawned[ids[0]] = (venue, symbol, self.clock.timestamp_ns())
            self.log.info(f"universe: {rule} fired on {symbol}.{venue}; added {ids[0]}")

    def free(self, venue: str, symbol: str, kind: str) -> bool:
        """For the market makers: no other desk holds or trades the coin (one bet a coin).
        Its own market makers' leftovers, and fee dust, are not another desk's."""
        if kind != desks.MM:
            return True
        iid = InstrumentId.from_str(f"{symbol}.{venue}")
        ours = {str(s.id) for s in desks.for_symbol(venue, symbol, kind)}
        held = [
            p
            for p in self.cache.positions_open(instrument_id=iid)
            if str(p.strategy_id) not in ours and not _dust(self.cache, p)
        ]
        held += [
            o for o in self.cache.orders_open(instrument_id=iid) if str(o.strategy_id) not in ours
        ]
        if held or self.owner(venue, symbol):
            self.log.info(f"universe: {symbol}.{venue} is another desk's; no market maker")
            return False
        return True

    def owners(self, venue: str) -> dict[str, str]:
        """Coin -> why, for each coin on `venue` a book other than the market makers owns."""
        return owned(self.cache, venue, desks.deployed(venue), makers())

    def owner(self, venue: str, symbol: str) -> str:
        """Why another book owns `symbol`'s coin, spot or perp; "" when none does."""
        return self.owners(venue).get(coin(symbol), "")

    def stand_aside(self) -> None:
        """Retire each market maker whose coin another book has taken since it opened: its
        quotes are cancelled and it sells only its own stock, through the leaving path."""
        books = {venue: self.owners(venue) for venue in self.venues}
        for (venue, symbol), kind in list(self.sets.items()):
            if kind != desks.MM or (venue, symbol) in self.departing:
                continue
            why = books.get(venue, {}).get(coin(symbol), "")
            if why:
                self.counts["stood_aside"] += 1
                self.log.warning(
                    f"universe: {symbol}.{venue} is another book's ({why}); "
                    "the market maker stands aside"
                )
                self.retire(venue, symbol)

    def open(self, venue: str, symbol: str, built: list, kind: str = "") -> bool:
        """Add and start `built` as the coin's desks for scan set `kind`."""
        ids = self._launch(venue, symbol, built)
        if not ids:
            return False
        self.desks[(venue, symbol)] = ids
        self.sets[(venue, symbol)] = kind
        self.log.info(f"universe: added {', '.join(ids)}")
        return True

    def _launch(self, venue: str, symbol: str, built: list) -> list[str]:
        """Add and start `built`; [] when the instrument is not loaded or the box is full."""
        if not built:
            return []
        if self.cache.instrument(InstrumentId.from_str(f"{symbol}.{venue}")) is None:
            self.log.warning(f"universe: {symbol}.{venue} is not loaded; no desks this scan")
            return False
        alive = [s for s in self._trader.strategies() if getattr(s.config, "bar_type", None)]
        spent, cost, room = desks._spend(alive), desks._spend(built), desks.ceiling()
        if spent + cost > room:
            self.log.warning(
                f"universe: {symbol}.{venue} needs {cost:g} of the ceiling and "
                f"{room - spent:g} of {room} is left; not added"
            )
            return []
        ids = [str(s.id) for s in built]
        roster.join(self.cache, ids)
        added = []
        try:
            for strategy in built:
                self._trader.add_strategy(strategy)
                added.append(strategy)
                self._trader.start_strategy(strategy.id)
        except Exception as exc:
            self.log.error(f"universe: could not add {symbol}.{venue}: {exc}")
            for strategy in added:
                self._trader.remove_strategy(strategy.id)
            roster.drop(self.cache, ids)
            return []
        return ids

    def retire(self, venue: str, symbol: str) -> None:
        """Bar new entries and cancel resting ones; stops and positions stay with their desk."""
        ids = self.desks[(venue, symbol)]
        roster.mark_leaving(self.cache, ids)
        self.departing.add((venue, symbol))
        self._cancel_entries(ids)
        self.log.info(f"universe: {symbol}.{venue} left the active set; {', '.join(ids)} leaving")

    def stay(self, venue: str, symbol: str) -> None:
        roster.join(self.cache, self.desks[(venue, symbol)])
        self.departing.discard((venue, symbol))
        self.log.info(f"universe: {symbol}.{venue} is back in the active set")

    def tend(self, event: object = None) -> None:  # noqa: ARG002
        """Remove each leaving coin's desks once all of them are flat, and each spawned desk
        once it is flat and past its grace."""
        self.stand_aside()
        now = self.clock.timestamp_ns()
        grace = self.config.grace_seconds * 1_000_000_000
        for name, (_, _, at) in list(self.spawned.items()):
            if now - at < grace or not self.flat(StrategyId(name)):
                continue
            self._remove(StrategyId(name))
            roster.drop(self.cache, [name])
            del self.spawned[name]
            self.log.info(f"universe: removed {name}, flat")
        for key in sorted(self.departing):
            ids = self.desks[key]
            self._cancel_entries(ids)
            if not all(self.flat(StrategyId(i)) for i in ids):
                continue
            for name in ids:
                self._remove(StrategyId(name))
            roster.drop(self.cache, ids)
            del self.desks[key]
            self.sets.pop(key, None)
            self.departing.discard(key)
            self.log.info(f"universe: removed {', '.join(ids)}")

    def flat(self, strategy_id: StrategyId) -> bool:
        """No order working and no position, or on a market maker only fee dust left."""
        cache = self.cache
        held = cache.positions_open(strategy_id=strategy_id)
        strategy = self._strategy(strategy_id)
        if held and strategy is not None and market_maker_desk(strategy):
            held = [p for p in held if not _dust(cache, p)]
        return not (
            held
            or cache.orders_open(strategy_id=strategy_id)
            or cache.orders_inflight(strategy_id=strategy_id)
            or cache.orders_emulated(strategy_id=strategy_id)
        )

    def _strategy(self, strategy_id: StrategyId) -> Any:
        return next((s for s in self._trader.strategies() if s.id == strategy_id), None)

    def _cancel_entries(self, ids: list[str]) -> None:
        """Cancel orders that would open a position; a reduce-only order protects one."""
        for name in ids:
            strategy = self._strategy(StrategyId(name))
            if strategy is None:
                continue
            for order in self.cache.orders_open(strategy_id=strategy.id):
                if not order.is_reduce_only:
                    strategy.cancel_order(order)

    def _remove(self, strategy_id: StrategyId) -> None:
        strategy = self._strategy(strategy_id)
        if strategy is None:
            return
        bar_type = getattr(strategy.config, "bar_type", None)
        if bar_type is not None and strategy.is_running:
            strategy.unsubscribe_bars(bar_type)
        self._trader.remove_strategy(strategy_id)
        strategy.dispose()
