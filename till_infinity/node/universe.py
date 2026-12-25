"""Desks for the coins the universe scan selects, added and retired while the node runs.

A Nautilus `Controller` is what lets `Trader.add_strategy` work after start. A coin
leaving the active set keeps its desks, barred from entries, until all are flat with no
working order; only then are they removed, so the sweeper never closes a live position.
"""

from __future__ import annotations

import os
from datetime import timedelta
from typing import Any

from nautilus_trader.config import ImportableControllerConfig
from nautilus_trader.live.config import ControllerConfig
from nautilus_trader.model.identifiers import InstrumentId, StrategyId, Venue
from nautilus_trader.trading.controller import Controller

from till_infinity.node import desks
from till_infinity.risk.universe import roster
from till_infinity.risk.universe.scanner import ScanConfig
from till_infinity.utils import topics


def _float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def scan_config(venue: str) -> ScanConfig:
    """The scan for `venue`, from the environment; unset settings keep `ScanConfig`'s defaults."""
    from till_infinity import venues

    d = ScanConfig(venue=venue, kind="bybit")
    return ScanConfig(
        venue=venue,
        kind=venues.kind(venue),
        component_id=f"UniverseScanner-{venue}",
        base_url=(os.environ.get(f"TRADING_SCAN_URL_{venue.upper()}") or "").strip(),
        every_minutes=_float("TRADING_SCAN_EVERY_MINUTES", d.every_minutes),
        top_n=int(_float("TRADING_SCAN_TOP_N", d.top_n)),
        exit_rank=int(_float("TRADING_SCAN_EXIT_RANK", d.exit_rank)),
        misses=int(_float("TRADING_SCAN_MISSES", d.misses)),
        dwell_hours=_float("TRADING_SCAN_DWELL_HOURS", d.dwell_hours),
        quote=(os.environ.get("TRADING_SCAN_QUOTE") or d.quote).strip().upper(),
        min_turnover=_float("TRADING_SCAN_MIN_QUOTE_VOLUME", d.min_turnover),
        max_turnover=_float("TRADING_SCAN_MAX_QUOTE_VOLUME", d.max_turnover),
        min_median=_float("TRADING_SCAN_MIN_MEDIAN_VOLUME", d.min_median),
        max_median=_float("TRADING_SCAN_MAX_MEDIAN_VOLUME", d.max_median),
        days=int(_float("TRADING_SCAN_MIN_AGE_DAYS", d.days)),
        max_spread_bps=_float("TRADING_SCAN_MAX_SPREAD_BPS", d.max_spread_bps),
        skip_flagged=(os.environ.get("TRADING_SCAN_SKIP_FLAGGED") or "1").strip() != "0",
        exclude=desks._names((os.environ.get("TRADING_SCAN_EXCLUDE") or "").upper()),
        snapshot=(os.environ.get("TILL_UNIVERSE_SNAPSHOT") or d.snapshot).strip(),
    )


def controller_config(names: tuple[str, ...] | None = None) -> ImportableControllerConfig | None:
    """The controller, for every venue that scans; None when none does."""
    scanning = tuple(v for v in (names or desks.venues()) if desks.scanned(v))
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


class UniverseController(Controller):
    def __init__(self, trader: Any, config: UniverseControllerConfig | None = None) -> None:
        super().__init__(trader, config or UniverseControllerConfig())
        self.venues = tuple(self.config.venues)
        #: (venue, symbol) -> the strategy ids of its desks.
        self.desks: dict[tuple[str, str], list[str]] = {}
        self.departing: set[tuple[str, str]] = set()

    def on_start(self) -> None:
        roster.drop(self.cache, sorted(roster.running(self.cache)))
        self.adopt()
        topics.subscribe(self, topics.UNIVERSE, self.on_scan)
        every = timedelta(seconds=self.config.every_seconds)
        self.clock.set_timer(name="universe-tend", interval=every, callback=self.tend)

    def adopt(self) -> None:
        """Rebuild, as leaving, the desks that own an open position from before a restart."""
        running = {str(s) for s in self._trader.strategy_ids()}
        for venue in self.venues:
            for position in self.cache.positions_open(venue=Venue(venue)):
                owner = str(position.strategy_id)
                symbol = position.instrument_id.symbol.value
                if owner in running or (venue, symbol) in self.desks:
                    continue
                built = desks.for_symbol(venue, symbol)
                if owner in {str(s.id) for s in built} and self.open(venue, symbol, built):
                    self.retire(venue, symbol)

    def on_scan(self, msg: object) -> None:
        if not isinstance(msg, dict) or msg.get("venue") not in self.venues:
            return
        venue = str(msg["venue"])
        want = [str(s) for s in msg.get("instruments") or []]
        for symbol in want:
            if (venue, symbol) in self.departing:
                self.stay(venue, symbol)
            elif (venue, symbol) not in self.desks:
                self.open(venue, symbol, desks.for_symbol(venue, symbol))
        for v, symbol in list(self.desks):
            if v == venue and symbol not in want and (v, symbol) not in self.departing:
                self.retire(v, symbol)
        self.tend()

    def open(self, venue: str, symbol: str, built: list) -> bool:
        """Add and start `built`. Refused when the instrument is not loaded or the box is full."""
        if not built:
            return False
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
            return False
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
            return False
        self.desks[(venue, symbol)] = ids
        self.log.info(f"universe: added {', '.join(ids)}")
        return True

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
        """Remove each leaving coin's desks once all of them are flat."""
        for key in sorted(self.departing):
            ids = self.desks[key]
            self._cancel_entries(ids)
            if not all(self.flat(StrategyId(i)) for i in ids):
                continue
            for name in ids:
                self._remove(StrategyId(name))
            roster.drop(self.cache, ids)
            del self.desks[key]
            self.departing.discard(key)
            self.log.info(f"universe: removed {', '.join(ids)}")

    def flat(self, strategy_id: StrategyId) -> bool:
        cache = self.cache
        return not (
            cache.positions_open(strategy_id=strategy_id)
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
