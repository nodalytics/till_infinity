"""The live node.

One `TradingNode`: the MT5 venue for data and execution, `statespace` as an
Actor, strategies on top. What used to be `stack.py`'s supervision, the bus,
the cache, order and position management and the risk limits are all the
engine's now.

**A node is up when the venue says so.** `_connect` on the execution client
queries the account, and that answer - not a log line of ours - is what makes
the claim. Three deploys on 2026-10-09 were built, tagged, health-checked and
reported up while running none of the code they claimed, because every check
read our own side of the wire.
"""

from __future__ import annotations

import contextlib
import logging
import os
import sys
import threading
import time
from decimal import Decimal
from typing import Any

from nautilus_trader.common.actor import Actor
from nautilus_trader.common.config import DatabaseConfig
from nautilus_trader.config import (
    CacheConfig,
    LiveDataEngineConfig,
    LiveExecEngineConfig,
    LiveRiskEngineConfig,
    LoggingConfig,
    TradingNodeConfig,
)
from nautilus_trader.live.node import TradingNode
from nautilus_trader.model.enums import TradingState
from nautilus_trader.model.identifiers import StrategyId

from till_infinity import venues
from till_infinity.node import (
    accounts,
    desks,
    isolation,
    ladder,
    phantoms,
    retired_venues,
    universe,
)
from till_infinity.node.evaluate import statistics
from till_infinity.utils import env
from till_infinity.utils.env import flag, symbol_names
from till_infinity.utils.topics import LADDER

log = logging.getLogger(__name__)


def settings() -> TradingNodeConfig:
    """Build the node config from the environment.

    Deliberately the same variables the desk already uses, so a deploy does
    not have to learn a new vocabulary at the same time as a new engine.
    """
    return TradingNodeConfig(
        trader_id=os.environ.get("TRADER_ID", "TILL-001"),
        logging=LoggingConfig(log_level=os.environ.get("LOG_LEVEL", "INFO")),
        # **The risk limits live here, not in our code.** Nautilus's risk
        # engine owns order rate and notional caps and the HALTED/REDUCING
        # states; what stays ours is the sizing rule, because that is an input
        # to an order rather than a limit on one.
        # **`LiveRiskEngineConfig`, not `RiskEngineConfig`.** The plain one
        # raises `Cannot use RiskEngineConfig in a 'live' environment` from the
        # kernel's constructor, so this node could never be built - and nothing
        # caught it, because nothing constructed one. The same shape as the
        # three deploys that were built, tagged, health-checked and ran none of
        # the code they claimed: every check read our own side of the wire.
        risk_engine=LiveRiskEngineConfig(
            bypass=False,
            max_order_submit_rate=os.environ.get("RISK_ORDER_RATE", "10/00:00:01"),
        ),
        cache=_cache(),
        data_engine=LiveDataEngineConfig(time_bars_timestamp_on_close=True),
        # **Reconcile on start, against the broker.** The desk's own record is
        # not evidence about the account: `judge-the-desk-on-the-broker-not-
        # the-journal`, where a magic off by one relabelled every strategy.
        exec_engine=LiveExecEngineConfig(
            reconciliation=True,
            inflight_check_interval_ms=2_000,
            # **Without this the desk does not notice that the broker closed a
            # position.** `reconciliation=True` reconciles at startup and
            # `inflight_check_interval_ms` watches orders this process is still
            # waiting on; neither re-reads the book afterwards, and the engine
            # said so on every boot: `continuous reconciliation with intervals:
            # inflight=2000ms, consistency=Nones, position=Nones`.
            #
            # Measured on 2026-11-09, the first day this desk ever filled. It
            # opened BTCUSD long at 19:00:26; the broker's own stop closed it at
            # **19:01:55** for +3.18; the desk went on trailing that stop at
            # 19:06, logging an error per attempt because the ticket was
            # "neither a resting order nor an open position"; and it did not
            # emit `PositionClosed` until **19:20:27** - eighteen and a half
            # minutes believing it held a position it did not, which is also
            # eighteen minutes in which a new signal would have been refused as
            # a duplicate.
            #
            # 60s, the conservative end of Nautilus's recommended 30-60: every
            # check is a `/positions/` read against a single Wine-hosted
            # terminal that the same box serves quotes from, and the thing this
            # catches resolves in minutes, not seconds.
            # **It depends on `generate_fill_reports` naming the position.**
            # The check spots a position the cache holds and the venue does
            # not, then queries for the fills that were lost - and a fill
            # report with no `venue_position_id` cannot be attributed on a
            # hedging account, where one symbol carries several. This was on
            # for two days doing exactly nothing for that reason: on
            # 2026-11-11 ETHUSD, US Oil, XAUUSD and UK Brent Oil all closed on
            # their own stops before 11:00 UTC and the desk was still refusing
            # entries on them as "already held by EXTERNAL" at 19:30 - five
            # instruments out of the book for a session. A check whose
            # producer is malformed reads exactly like one that is switched
            # off, which is why the dependency is written down here.
            position_check_interval_secs=60.0,
            purge_account_events_interval_mins=15,
            purge_account_events_lookback_mins=ACCOUNT_EVENTS_KEPT_MINUTES,
            # **`open_check_interval_secs` is deliberately left unset.** It
            # polls the venue for orders the cache thinks are open, and this
            # venue has none of the kind: MT5 carries a stop and a target as
            # *fields on the position*, so the venue reports a bracket's legs
            # against the entry's ticket with an `-SL`/`-TP` suffix. Asking the
            # venue about those would be asking after orders that by design do
            # not exist, and the check resolves what it cannot find - so it
            # would cancel this desk's protective legs for being absent.
        ),
        # **One client pair per venue, in one kernel.** Nautilus keys its
        # clients by name and runs them side by side with one cache and one
        # portfolio, which is what makes exposure across venues answerable at
        # all - a node per venue would put each one's positions out of the
        # other's sight. Only MT5 has a client of ours, so several venues today
        # means several MT5 accounts: a demo beside a live one, or two brokers
        # both on MT5.
        # **Two kinds per venue, because the halves can differ.** The feed is
        # `kind(venue)` and the fill is `exec_kind(venue)`, which is the same
        # kind unless something says otherwise: `TRADING_VENUE_EXEC_X=sandbox`
        # puts paper execution behind a venue's own real data.
        data_clients={venue: desks.data_client(venue) for venue in (*_wanted(), *_data_only())},
        exec_clients={venue: desks.exec_client(venue) for venue in _wanted()},
        # Lets the universe controller add and remove desks on the running trader.
        controller=universe.controller_config(_wanted()),
        # **240, because 60 let the node come up with nothing running.**
        #
        # On a connect timeout Nautilus's kernel does not carry on degraded -
        # `if not await self._await_engines_connected(): return`, three steps
        # above `self._trader.start()`. So the node logs RUNNING, holds a
        # connected execution client, and has started **no strategy and no
        # actor at all**, including the heartbeat the container healthcheck
        # reads. It is the failure `node/probe.py` exists to name: "0
        # strategies: the node is up and trading nothing".
        #
        # Measured twice on 2026-11-14, on consecutive deploys: this venue
        # takes **78 and 85 seconds** to load its 728 instruments, against a
        # 60-second wait. Both nodes came up empty and stayed that way, and
        # both deploys failed their own verification. The ceiling is a wait,
        # not a cost: a node that connects in 20 seconds waits 20 seconds.
        timeout_connection=_connect_timeout(),
        timeout_reconciliation=float(os.environ.get("NODE_RECONCILE_TIMEOUT", "30")),
        timeout_portfolio=float(os.environ.get("NODE_PORTFOLIO_TIMEOUT", "30")),
        timeout_disconnection=float(os.environ.get("NODE_DISCONNECT_TIMEOUT", "30")),
        # **The node flattens nothing of its own on a clean stop.** What it must
        # not do is promise the book survives one: a strategy owns its own
        # positions, 18 of them close every one in `on_stop`, and a restart for a
        # code change does flatten those. That is the rule's call to make and not
        # this layer's to override - the same ownership that keeps an exit out of
        # `risk/`. This timeout is only how long a rule is given to act on it.
        timeout_post_stop=float(os.environ.get("NODE_POST_STOP_TIMEOUT", "10")),
    )


def _connect_timeout() -> float:
    return float(os.environ.get("NODE_CONNECT_TIMEOUT", "240"))


def _wanted() -> tuple[str, ...]:
    """The venues this node runs, from the one place that decides.

    `settings()` registers the clients and `build()` registers the factories,
    and the two must name the same venues or a client is configured with no
    factory to build it - which fails at `node.build()` with a message about
    a missing factory rather than about a mismatched list. A venue its own
    settings refuse is left out of both; `build` says so.
    """
    named = desks.venues()
    refused = isolation.refusals(named)
    return tuple(venue for venue in named if venue not in refused)


def _data_only() -> tuple[str, ...]:
    """`TRADING_DATA_VENUES`: venues whose market data this node reads and never trades -
    a data client and no execution client, and no desk. One also traded is left out."""
    traded = set(_wanted())
    named = symbol_names(os.environ.get("TRADING_DATA_VENUES"))
    return tuple(v for v in named if v not in traded)


#: In memory an account keeps every event too; past this many minutes they go, the
#: latest always stays.
ACCOUNT_EVENTS_KEPT_MINUTES = 60

#: Quotes, trades, mark and index prices kept per instrument. Every reader takes the
#: latest; Nautilus's default of 10,000 is ~2 MB of quotes an instrument.
TICKS_KEPT = 100


def _cache() -> CacheConfig:
    """The cache, in memory unless `TRADING_CACHE_REDIS` names a Redis.

    **Why persistence is worth anything here.** The engine's cache holds the
    orders and positions this process knows about, and it is in memory - so a
    restart forgets them while the broker does not. Measured on 2026-11-21: a
    ZonesEdge ETHUSD position opened 10:35, the container restarted 11:24, and
    at 11:25 the engine logged *"Missing hedge position for ETHUSD.MT5... venue
    reports -3.32, generating reconciliation order"* and attached the position
    to a synthetic order with a random id. When its stop fired at 11:32 the
    closing fill arrived correctly as `5843090622-SL` and matched nothing,
    because the real bracket had been erased. That is the phantom, and no
    amount of correctness in the venue can fix it from below.

    Nautilus ships the backend compiled in - `RedisCacheDatabase` is in the
    Rust extension - so this adds no Python dependency.

    **Two settings are what make it work**: `flush_on_start` is `False`, so a
    restart reads what is there, and `use_instance_id` is `False`, so every run
    shares one namespace rather than each getting its own.

    **Off by default, and off is the behaviour this desk has always had.** The
    variable names a host and port - `172.17.0.1:6379` is the docker bridge
    gateway, the same address the MT5 tunnel binds, so a Redis on the host is
    reachable from the container without touching the network.

    ## The hazard persistence introduces

    A cache that survives a restart can be **stale**: if the broker closes a
    position while this process is down, Redis still holds it when the process
    returns. The protection is that `reconciliation=True` runs at startup and
    the venue wins, which is this desk's standing rule -
    `judge-the-desk-on-the-broker-not-the-journal`, where a magic off by one
    relabelled every strategy. `test_the_broker_outranks_a_persisted_cache`
    pins that order, because a persistent cache that overrode reconciliation
    would be strictly worse than no cache at all.
    """
    where = os.environ.get("TRADING_CACHE_REDIS", "").strip()
    if not where:
        return CacheConfig(timestamps_as_iso8601=True, tick_capacity=TICKS_KEPT)
    host, _, port = where.partition(":")
    # **A password, where one is set.** `DatabaseConfig` redacts it in its own
    # `repr`, which is why it is passed as a field rather than folded into a
    # URL - a URL with a password in it ends up in a log line eventually.
    #
    # Empty is no password and that is a supported deployment: the cache runs
    # on a private docker network with no published port, so reachability is
    # the first control and this is the second. A review refused the first cut
    # of this for publishing 6379 on the bridge gateway unauthenticated, and it
    # was right - the keyspace is the desk's own view of its open orders and
    # positions, so an unauthenticated writer could make the desk carry a
    # position that does not exist or forget one that does.
    secret = os.environ.get("TRADING_CACHE_REDIS_PASSWORD", "").strip()
    return CacheConfig(
        timestamps_as_iso8601=True,
        tick_capacity=TICKS_KEPT,
        database=DatabaseConfig(
            type="redis",
            host=host or "127.0.0.1",
            port=int(port) if port.isdigit() else 6379,
            password=secret or None,
        ),
        # **Named rather than left to the default**, because the whole point of
        # the setting is that these two do not drift: flushing on start would
        # make persistence a no-op, and an instance id would give each run its
        # own keyspace so nothing would ever be read back.
        flush_on_start=False,
        use_instance_id=False,
        # Off unless asked: every venue sends its balances on connect, before
        # reconciliation, and nothing reads an account's past events - while Redis
        # kept each one, ~21,000 Bybit states a day, which Nautilus cannot delete there.
        persist_account_events=os.environ.get("TRADING_CACHE_ACCOUNT_EVENTS", "").strip() == "1",
    )


def build() -> TradingNode:
    """A node with the venue registered and the desks on it, not yet running.

    **Strategies are added before `node.build()`**, because that is when
    Nautilus wires each one to the cache, the clock and the message bus. Added
    after, they exist and are never registered - which is a node that reports
    up and trades nothing, the failure three deploys on 2026-10-09 already
    produced by a different route.
    """
    guard = isolation.Isolation(desks.venues(), _connect_timeout())
    config = settings()
    node = TradingNode(config=config)
    guard.bind(node)
    for venue, reason in isolation.refusals(guard.venues).items():
        guard.refuse(venue, reason)
    if not guard.up():
        raise ValueError(f"no venue to run: every one named is refused - {guard.down}")
    _arm(node)
    for venue in guard.up():
        data, orders = venues.factories_for(venue)
        node.add_data_client_factory(venue, guard.guard(venue, data, "data"))
        node.add_exec_client_factory(venue, guard.guard(venue, orders, "execution"))
    for venue in _data_only():
        node.add_data_client_factory(venue, venues.factories_for(venue)[0])

    strategies, clipped = desks.build_all(guard.up(), qualify=len(guard.venues) > 1)
    # **Refused here, where registration happens, and not in `desks.build`.**
    #
    # Three rules carry a hard scope - `statespace-surprise` an allowlist,
    # `vol-impulse` a frozen HAR per feed, `identity-arb` a currency triangle -
    # and each said so from its own `on_start` while being registered anyway:
    # **106 of 192 desks on 2026-11-15**, every one unable to produce a trade.
    # A desk that cannot fire and a desk with no setups write the same report
    # line, so the silence read as a quiet market either way.
    #
    # `desks.build` keeps naming them, deliberately: `_wanted` is shared with
    # `importable` so that "the live node and a backtest cannot name different
    # desks", and a backtest that runs an inert desk gets an honest zero.
    # Registration is this node's decision and this is where it is made.
    strategies, refused = _registrable(strategies)
    if refused:
        node.kernel.logger.warning(
            f"{len(refused)} desk(s) not registered - the rule cannot trade that "
            f"feed: {', '.join(refused)}"
        )
    if clipped:
        # **Said out loud, never silent.** A set smaller than the one asked for
        # is the shape of bug this desk has paid for repeatedly: a min-events
        # guard once dropped 141 of 146 feeds and made 0.9 sigma look like 4.8.
        node.kernel.logger.warning(
            f"{len(clipped)} desk(s) clipped against the machine's ceiling of "
            f"{desks.ceiling()} or a venue's stream capacity, whichever bound first - "
            f"a capacity clip names its venue in its own line: {', '.join(clipped)}"
        )
    if not strategies and not any(desks.scan_sets(venue) for venue in guard.up()):
        # Refused rather than started empty. A live node with no strategies
        # connects, reconciles, reports healthy and trades nothing, and every
        # check that would notice reads our own side of the wire.
        # **Which emptied it decides where an operator looks**: a budget that
        # clipped the whole book makes TRADING_SYMBOLS the wrong variable.
        why = (
            f"all {len(clipped)} desk(s) were clipped - the deployed book outran the "
            "machine's ceiling or a venue's stream capacity, named in the warning above"
            if clipped
            else "TRADING_SYMBOLS names no instrument"
        )
        raise ValueError(
            f"no desks to run: {why}, so this node would connect, reconcile, "
            "report healthy and trade nothing."
        )
    # **The metrics, attached here because nothing attached them.** Every
    # statistic in `node/statistics.py` existed, was wrapped as a Nautilus
    # `PortfolioStatistic` and was registered inside `statistics.register` -
    # and `register` was called from the test suite and from nowhere else, so
    # PSR, the minimum track record, expectancy, the profit factor, the win
    # rate, the payoff, `P_WinRate` and both information ratios reported on no
    # run, live or backtest, for as long as the module has existed. The
    # module's own docstring said "called by the backtest and live nodes".
    #
    # The deflated Sharpe and the information ratios stay absent here on
    # purpose: a DSR needs the trial Sharpes of whatever searched, and an IR
    # needs a benchmark. This node has one portfolio, so the only honest
    # benchmark - the rest of the book - is not a thing the portfolio analyzer
    # can see. `statistics.book_relative` computes it where the per-desk
    # series exist, which is `discovery.read`.
    statistics.register(node.portfolio.analyzer)
    for strategy in strategies:
        node.trader.add_strategy(strategy)
    node.trader.add_strategy(_sweeper(strategies))
    for actor in _actors(len(strategies), guard):
        node.trader.add_actor(actor)

    node.build()
    accounts.drop_stale(node, config.cache, node.kernel.logger.warning)
    # Every venue named, refused ones too: a refusal is one deploy's, and dropping its
    # positions would cost their owners when it returns.
    named = {*desks.venues(), *_data_only()}
    # A desk clipped or refused, or one on a refused venue, would read as a retired strategy.
    partial = bool(clipped or refused or guard.down)
    running = None if partial else {str(s.id) for s in node.trader.strategies()}
    if partial:
        node.kernel.logger.warning(
            "records of strategies this node does not run are kept: the build clipped or "
            "refused desks or venues, whose records would read as retired"
        )
    retired_venues.drop(
        node.cache,
        node.trader_id.value,
        config.cache,
        named,
        node.kernel.logger.warning,
        running=running,
    )
    phantoms.install(node, node.kernel.logger.warning)

    # **The day guard cannot reach the engine on its own.** An `Actor` has no
    # handle on the `RiskEngine` and `TradingStateChanged` is an event the
    # engine emits rather than a command it takes, so the one component that
    # knows the day is spent cannot stop opening without being handed the
    # thing that can. After `build()`, because the kernel is what holds both.
    for actor in node.trader.actors():
        if hasattr(actor, "bind"):
            actor.bind(node.kernel.risk_engine, _day_store())
    _account_gate(node, _cap_positions(node))
    _warn_unenforced(node.kernel.logger.warning)
    _supervise(node)
    return node


def _registrable(built: list[Any]) -> tuple[list[Any], list[str]]:
    """Split the desks that can trade from the ones that never could.

    `Desk.inert_reason` is the rule's own answer, computed from config alone,
    and this is the first place it can be acted on rather than logged. The
    reasons are returned rather than printed here for the reason `desks.build`
    gives about its clip list: a set silently smaller than the one asked for is
    the shape of bug this desk has paid for repeatedly.
    """
    alive: list[Any] = []
    refused: list[str] = []
    for desk in built:
        # A rule ported to a plain `Strategy` (ADR 0006) declares no predicate, so it has
        # nothing to refuse; asking it raised AttributeError and warned on every rule.
        ask = getattr(desk, "inert_reason", None)
        if ask is None:
            alive.append(desk)
            continue
        try:
            why = ask()
        except Exception as exc:  # a predicate must never stop a node starting
            log.warning("could not ask %s whether it can trade: %s", desk.id, exc)
            why = ""
        if why:
            refused.append(f"{desk.id} ({why})")
            continue
        alive.append(desk)
    return alive, refused


def _supervise(node: TradingNode) -> None:
    """Let the promotion ladder reach the trader and the risk engine.

    **The one thing `LadderActor` cannot do itself.** Nautilus gives an actor
    the bus, the cache, the clock and the portfolio; changing a notional cap is
    `RiskEngine.set_max_notional_per_order` and stopping one strategy is
    `Trader.stop_strategy`, and an actor has neither object. So the actor
    publishes its decisions and this subscribes a handler closed over both -
    which also puts the conversion from a share to a notional where the account
    is, rather than in a second copy of the arithmetic beside the loop.

    Subscribed after `node.build()`, because the kernel's risk engine and
    trader are what the closure captures and they are built with it.

    Does nothing when the ladder is not running, which is the default: an
    unsubscribed topic with no publisher is the quiet state, not a broken one.
    """
    from . import ladder as rungs

    if not rungs.wanted():
        return

    def apply(message: object) -> None:
        """One ladder decision, applied to the engine.

        Every failure is caught. This runs on the publishing actor's stack -
        Nautilus's bus calls handlers inline - so a cap that cannot be applied
        must not take down the pass that decided it, and the allocation already
        in force stays in force, which is the safe direction.
        """
        if not isinstance(message, dict):
            return
        name = str(message.get("candidate") or "")
        action = str(message.get("action") or "")
        try:
            if action in ("REDUCING", "HALTED"):
                # **Stopping the one strategy, not the node.** `retire`'s
                # docstring describes `TradingState.REDUCING` followed by
                # `stop_strategy`, and that is right for a node-level
                # wind-down and wrong for one leg: the trading state is global,
                # so putting the engine in `REDUCING` to retire one candidate
                # would stop every other strategy opening a position. A
                # breached limit is the exception and keeps the global halt,
                # because that is what a breach means.
                if action == "HALTED":
                    node.kernel.risk_engine.set_trading_state(TradingState.HALTED)
                    node.kernel.logger.error(
                        f"ladder halted the node over {name}: a risk limit was breached"
                    )
                node.trader.stop_strategy(StrategyId(name))
                node.kernel.logger.warning(f"ladder stopped {name}")
                return

            share = float(message.get("share") or 0.0)
            if share <= 0.0:
                return
            # The cap is per instrument and the ladder decides per strategy, so
            # it is applied to the instruments that strategy trades. One
            # position per instrument is already the desk's rule - see
            # `Desk._already_held` - so the two keyings do not collide in
            # practice, and where they would the tighter cap is the one that
            # should win.
            for config in (s.config for s in node.trader.strategies() if str(s.id) == name):
                instrument_id = getattr(config, "instrument_id", None)
                if instrument_id is None:
                    continue
                account = node.portfolio.account(instrument_id.venue)
                balance = account.balance_total() if account is not None else None
                if balance is None:
                    node.kernel.logger.warning(
                        f"ladder cannot cap {name}: {instrument_id.venue} reports no balance"
                    )
                    continue
                instrument = node.cache.instrument(instrument_id)
                # **The engine denominates the cap in the instrument's quote
                # currency** - `risk/engine.pyx` builds
                # `Money(float(setting), instrument.quote_currency)` - and the
                # share is of an account balance. Where those two currencies
                # differ the number needs the same conversion `Desk._rate`
                # does, and a cap applied without it is wrong by the rate. Not
                # applied rather than guessed: an unguarded instrument is
                # visible in this log, and a cap 150 times the wrong size is
                # not visible anywhere.
                if instrument is None or instrument.quote_currency != balance.currency:
                    node.kernel.logger.warning(
                        f"ladder cannot cap {name} on {instrument_id}: the account is in "
                        f"{balance.currency} and the instrument is quoted in "
                        f"{getattr(instrument, 'quote_currency', 'an unknown currency')}"
                    )
                    continue
                # A `Decimal`, not a `Money`. The setter documents "integer,
                # float, string, or Decimal" and the config path calls
                # `Decimal(value)` on what it is given, so a currency in the
                # value is an `InvalidOperation` rather than a unit.
                cap = Decimal(f"{float(balance.as_double()) * share:.2f}")
                node.kernel.risk_engine.set_max_notional_per_order(instrument_id, cap)
                node.kernel.logger.info(
                    f"ladder capped {name} on {instrument_id} at {cap} "
                    f"{balance.currency} ({share:.0%} of the account)"
                )
        except Exception as exc:  # a cap that cannot be applied is not a halt
            node.kernel.logger.error(f"ladder could not apply {action} to {name}: {exc}")

    node.kernel.msgbus.subscribe(LADDER, apply)


def _arm(node: TradingNode) -> bool:
    """`TRADING_LIVE=1` or no orders. Returns whether the node is armed.

    **The one gate on this path that can lose money, and it fails closed.**
    `TRADING_LIVE` has always been the desk's arming switch - the retired
    `service.py` chose a paper book without it - and when that path retired on
    2026-11-01 the switch went with it: this node registered the MT5 execution
    client unconditionally, so a host with `TRADING_SYMBOLS` set and
    `TRADING_LIVE` unset sent **real orders** where the same environment used
    to paper-trade. A control regression, found by review rather than by a
    test, which is why there is now a test per state.

    The mechanism is Nautilus's own and not a flag of ours: `HALTED` denies
    every trading command except cancels inside `RiskEngine`, below the
    strategies and above the execution client, so nothing a strategy, an exit
    or a managed stop does can route around it. Set here rather than after
    `node.build()` because the engine exists from the kernel's constructor and
    this leaves no window in which an order could be accepted.

    An unarmed node still connects, reconciles, subscribes and computes. That
    is deliberate: those are reads, they are how the desk is observed, and
    refusing to build at all would make a dry run impossible on a path that
    has no paper venue wired. What it cannot do is open or change a position.
    """
    # `utils.env.flag` and not `Settings.from_env().live`: the same variable
    # read through the same primitive `Settings` uses, without the broker
    # instrument registration that `from_env` performs as a side effect.
    armed = flag("TRADING_LIVE")
    if armed:
        return True
    node.kernel.risk_engine.set_trading_state(TradingState.HALTED)
    # Said at `error`, not `info`. A node that is up, connected, reconciled
    # and refusing every order looks healthy from our own side of the wire,
    # which is exactly how three deploys on 2026-10-09 reported up while
    # running none of the code they claimed.
    node.kernel.logger.error(
        "TRADING_LIVE is not set: the risk engine is HALTED and every order "
        "will be denied. Data, reconciliation and the strategies all run; "
        "nothing reaches the venue. Set TRADING_LIVE=1 to arm."
    )
    return False


#: Read only by `Guard.allows`, which nothing on the live path calls: set, they change nothing.
UNENFORCED: tuple[str, ...] = (
    "TRADING_QUIET_HOURS",
    "TRADING_FX_QUIET_NY",
    "TRADING_FX_SUNDAY_OPEN_MIN",
    "TRADING_NEWS_BEFORE_S",
    "TRADING_NEWS_AFTER_S",
    "TRADING_RELEASE_IN_HOLD",
    "TRADING_RELEASE_HOLD_CAP_S",
    "TRADING_DRIFT_PAUSE_S",
    "TRADING_MAX_DISLOCATION_BPS",
    "TRADING_MAX_SPREAD_RATIO",
    "TRADING_LOSS_COOLDOWN_S",
    "TRADING_MIN_RR",
    "TRADING_MAX_SPREAD_FRACTION",
    "TRADING_MAX_SPREAD_RISK_FRACTION",
    "TRADING_MAX_SWAP_FRACTION",
    "TRADING_MAX_CURRENCY_EXPOSURE",
)


def market_makers() -> frozenset[str]:
    """The class names of every strategy in `strategies.mm`, as their ids begin."""
    from till_infinity.strategies import mm

    return _classes_in(mm)


def arbitrageurs() -> frozenset[str]:
    """The class names in `strategies.arb`: hedged cycles, capped by `risk/arb` instead."""
    from till_infinity.strategies import arb

    return _classes_in(arb)


def _classes_in(package: Any) -> frozenset[str]:
    import importlib
    import pkgutil

    from nautilus_trader.trading.strategy import Strategy

    names = set()
    for info in pkgutil.iter_modules(package.__path__, package.__name__ + "."):
        module = importlib.import_module(info.name)
        for value in vars(module).values():
            if (
                isinstance(value, type)
                and issubclass(value, Strategy)
                and value.__module__ == module.__name__
            ):
                names.add(value.__name__)
    return frozenset(names)


def hedged() -> frozenset[str]:
    """The class names of every rule declaring `HEDGED`: legs that net to no directional bet."""
    from till_infinity.strategies import _leaves

    return frozenset(
        leaf.strategy.__name__ for leaf in _leaves.LEAVES if getattr(leaf.strategy, "HEDGED", False)
    )


def _cap_positions(node: TradingNode) -> Any:
    """Enforce `TRADING_MAX_POSITIONS` and `TRADING_MAX_PER_SYMBOL` per venue, where set.

    Unset is off rather than `Settings`' defaults of 4 and 1, which no deployment chose.
    """
    from till_infinity.risk.caps import Caps, PositionCaps, hedging_venues

    def _cap(name: str) -> int:
        try:
            return max(0, int(os.environ.get(name) or 0))
        except ValueError:
            node.kernel.logger.error(f"{name}={os.environ.get(name)!r} is not a count; cap off")
            return 0

    caps = Caps(_cap("TRADING_MAX_POSITIONS"), _cap("TRADING_MAX_PER_SYMBOL"))
    if not caps.on:
        node.kernel.logger.warning("no position cap: TRADING_MAX_POSITIONS/_PER_SYMBOL unset")
        return None
    gate = PositionCaps(
        node.cache,
        caps,
        hedging_venues(node.kernel.exec_engine),
        exempt=market_makers() | hedged() | arbitrageurs(),
    )
    gate.install(node.kernel.msgbus, node.kernel.risk_engine)
    node.kernel.logger.info(
        f"position caps per venue: {caps.max_positions or 'off'} open, "
        f"{caps.max_per_symbol or 'off'} per instrument; hedging venues {sorted(gate.hedging)}"
    )
    return gate


def _account_gate(node: TradingNode, inner: Any = None) -> Any:
    """Put the account switch's gate on the engine's endpoint, in front of `inner`."""
    from till_infinity.risk.account import AccountGate, AccountGuard
    from till_infinity.risk.caps import hedging_venues

    found = [a for a in node.trader.actors() if isinstance(a, AccountGuard)]
    if not found:
        return None
    if not found[0].persisted:
        raise ValueError("the account switch is set and JOURNAL_DB is not: a restart would lift it")
    gate = AccountGate(found[0], node.cache, hedging_venues(node.kernel.exec_engine))
    gate.install(node.kernel.msgbus, node.kernel.risk_engine, inner)
    return gate


def _warn_unenforced(warn: Any, environ: Any = None) -> list[str]:
    """Say, once at start, every setting in `UNENFORCED` that is set. Returns their names."""
    env = os.environ if environ is None else environ
    found = [name for name in UNENFORCED if (env.get(name) or "").strip()]
    for name in found:
        warn(f"{name}={env[name]} is set and NOT enforced: only Guard.allows reads it")
    return found


def _day_store() -> Any:
    """The store the day's running total is kept in, or `None`.

    **Built here because `risk/` may not import `node/`.** The day guard needs
    somewhere its halt survives a deploy, and the obvious version - where it
    opens its own - is what `test_risk_imports_no_layer_above_it` refused. This
    is the same file `CachePersister` writes, so the day sits beside the orders
    that spent it. `None` when no journal is configured: a halt that cannot be
    persisted is still a halt for today, and refusing to start over it is worse.
    """
    try:
        from till_infinity.node.persistence import SqlCacheStore

        path = os.environ.get("JOURNAL_DB") or ""
        return SqlCacheStore(path) if path else None
    except Exception:
        return None


def _sweeper(strategies):
    """The desk that acts on book-level closes; `TRADING_SWEEP_ORPHANS=0` keeps stale ones."""
    from till_infinity.strategies._sweep import Sweeper, SweeperConfig

    return Sweeper(
        SweeperConfig(
            order_id_tag="BOOK",
            owners=tuple(str(s.id) for s in strategies),
            orphans=os.environ.get("TRADING_SWEEP_ORPHANS", "1") != "0",
            venues=_wanted(),
        )
    )


def _actors(registered: int = 0, guard: isolation.Isolation | None = None) -> list[Actor]:
    """The actors: the basket watchers, the record, the alerts, and statespace.

    `registered` is how many strategies the caller built, passed through to the
    heartbeat because an `Actor` can reach `trader_id` and nothing else. The
    heartbeat used to count `cache.strategy_ids()`, which is empty until a
    strategy has an order, so the healthcheck called every fresh desk "up and
    trading nothing".

    `STATESPACE_BARS` names the bar types statespace folds. **Absent, it is
    derived from the desks when a configured rule needs it, and omitted only
    when none does.**

    It used to be omitted whenever the variable was empty, on the argument
    that "an actor subscribed to nothing is a fold that never runs pretending
    to be a model that does". That is true and it was the wrong default,
    because it does not ask what the desks consume. Measured on the live
    instance on 2026-11-04: `TRADING_STRATEGIES=smc-bos-causal,statespace-surprise`
    with `STATESPACE_BARS` unset, so **seven of fourteen desks subscribed to
    `statespace.proposals` and nothing published it**. They could not trade,
    nothing raised, and both sides looked healthy - the desks logged
    `proposals on statespace.proposals` and the actor simply did not exist.

    `desks.importable_actors` already defaults the bar types this way for the
    backtest path, and its docstring says why: a sweep over those rules
    "completed, reported no orders and raised nothing: a consumer with no
    producer, where both sides look healthy. That exact shape has now hidden
    this topic three times." This is the fourth, and the asymmetry between the
    two paths was the cause - the thing that measures and the thing that trades
    were not the same thing, which is the failure the whole port argues
    against.

    So: if any configured rule consumes proposals, the actor is built on the
    bars the desks already subscribe to. If none does, it is still omitted.

    **The record and the notifier are added by default and switched off by
    name**, which is the opposite of statespace and deliberately so. A node
    that trades without a record is a node whose every refusal went to a debug
    log and whose every alert went nowhere, and the failure is silent either
    way. An opt-in record is a record nobody turns on.
    """
    found: list[Actor] = list(desks.actors_all(guard.up() if guard is not None else None))
    from till_infinity.utils.shutdown import Shutdown

    found.append(Shutdown())
    from till_infinity.risk.account import AccountConfig, AccountGuard, limits

    account = limits()
    if account.on:
        venues_up = guard.up() if guard is not None else desks.venues()
        found.append(
            AccountGuard(
                AccountConfig(venues=tuple(venues_up), limits=account, component_id="AccountGuard")
            )
        )
    if not flag("CACHE_STORE_OFF"):
        # **The orders and positions the cache holds, in SQL.** On by default
        # on by default, and it closes a real hole: `CachePersister` was written,
        # tested and never registered, so the only durable record of a trade was
        # whatever a strategy chose to write about it - and one retiring module
        # was its only writer, so retiring it would have taken the record too.
        #
        # **This is the better source anyway.** `positions.realized_pnl` is the
        # venue's own accounting rather than a number a rule computed, which is
        # `judge-the-desk-on-the-broker-not-the-journal` by construction instead
        # of by discipline.
        #
        # It records and does not restore - an actor starts after the cache is
        # built - so this is not a replacement for `TRADING_CACHE_REDIS`. The
        # two answer different questions: Redis survives a restart, this one
        # can be queried.
        from till_infinity.node.persistence import CachePersister, PersisterConfig

        found.append(
            CachePersister(
                PersisterConfig(path=os.environ.get("JOURNAL_DB") or PersisterConfig().path)
            )
        )
    if not flag("CACHE_RETENTION_OFF"):
        from till_infinity.node.retention import Retention

        found.append(Retention())
    if not flag("STATUS_OFF"):
        # **What the container's `HEALTHCHECK` reads.** Without it the probe
        # has no source and can only prove a process is alive, which Docker
        # already knew - and the three deploys on 2026-10-09 were health
        # checked exactly that way while running none of the code they
        # claimed. On by default for the same reason as the journal: a check
        # nobody turns on is a check nobody has.
        from till_infinity.node.status import Heartbeat, HeartbeatConfig

        # **The kwarg is omitted when the variable is unset**, not passed as
        # `None`. `HeartbeatConfig.path` is a `str` with a default, so `None`
        # reached `Path(None)` and raised `TypeError` - which meant the node
        # could not build at all unless `TILL_STATUS_PATH` was set, and unset
        # is the default case.
        #
        # My own smoke test set the variable, so it exercised the configured
        # path and never the default. `status.DEFAULT_PATH` already reads the
        # environment itself, so there is nothing for this to pass on.
        found.append(Heartbeat(HeartbeatConfig(registered=registered), isolation=guard))
    if not flag("ALERTS_OFF"):
        from till_infinity.notifications.announcer import Announcer, AnnouncerConfig

        found.append(
            Announcer(
                AnnouncerConfig(
                    minimum_level=os.environ.get("ALERTS_MINIMUM_LEVEL")
                    or AnnouncerConfig().minimum_level,
                )
            )
        )
    # **The three flags that nothing read.** `Settings` has carried `notify`,
    # `notify_fills` and `notify_closes` with the note that a fill is always
    # worth seeing, and no component consumed any of them: `alerts` had one
    # publisher, the heartbeat, so a desk that filled 28 orders sent one
    # notification in five hours. This is the other half of the Announcer.
    from till_infinity.node.config import Settings

    _tell = Settings.from_env()
    # **`ALERTS_OFF` gates the publisher too, not just the delivery.**
    # `test_the_alerts_can_be_switched_off_without_the_record` refused the first
    # cut of this: with alerts off there is no subscriber, so a publisher left
    # running is a component doing work into a topic nobody reads.
    if not flag("ALERTS_OFF") and _tell.notify and (_tell.notify_fills or _tell.notify_closes):
        from till_infinity.node.trade_alerts import TradeAlerts, TradeAlertsConfig, makers

        found.append(
            TradeAlerts(
                TradeAlertsConfig(
                    fills=_tell.notify_fills,
                    closes=_tell.notify_closes,
                    quiet_fills=makers(),
                    component_id="TradeAlerts",
                )
            )
        )
    if not flag("DIAGNOSTICS_OFF"):
        # **On by default, for the reason the journal and the heartbeat are.**
        # The defect it was built for - the desk moving its own stops into
        # profit and taking them there for twenty-one days, net -2,552 - was
        # silent in every internal signal, and a check nobody turns on is a
        # check nobody has.
        #
        # It is still only a reader: it asks the execution client for the
        # broker's deal reasons over the bus, joins them to the journal on a
        # slow timer and says one line per rule. It never refuses, closes,
        # sizes or pauses anything, so switching it on cannot change what the
        # desk trades - see `strategies/diagnostics.py`.
        from till_infinity.node.diagnostics import Diagnostics, DiagnosticsConfig

        found.append(
            Diagnostics(
                DiagnosticsConfig(
                    path=os.environ.get("JOURNAL_DB") or DiagnosticsConfig().path,
                    every_seconds=int(
                        os.environ.get("DIAGNOSTICS_EVERY_SECONDS")
                        or DiagnosticsConfig().every_seconds
                    ),
                )
            )
        )
    if env.flag("TRADING_ETF_FLOWS"):
        from till_infinity.risk.etf.actor import EtfConfig, EtfFlows

        d = EtfConfig()
        found.append(
            EtfFlows(
                EtfConfig(
                    component_id="EtfFlows",
                    every_minutes=env.number("TRADING_ETF_EVERY_MINUTES", d.every_minutes),
                    history=os.environ.get("TILL_ETF_HISTORY") or d.history,
                    snapshot=os.environ.get("TILL_ETF_SNAPSHOT") or d.snapshot,
                )
            )
        )
    if ladder.wanted():
        # **Opt-in, unlike the journal and the notifier beside it.** Those two
        # are on by default because a node that trades without a record is the
        # worse failure. This one changes how much of the account a strategy
        # may use, so it is off until asked - the same argument as
        # `TRADING_LIVE`, and the reason `_supervise` is what finally lets it
        # reach the engine.
        found.append(ladder.LadderActor(ladder.configured()))
    return found


def check() -> int:
    """Build the node and exit, without connecting or trading.

    **A preflight for a deploy, and the thing that would have prevented an
    outage.** On 2026-11-03 a deploy met an environment still naming sixteen
    retired rules, `desks.rules` raised as designed, and the container
    restart-looped **27 times** - having already replaced a working desk. The
    pipeline detected it afterwards and failed the job, which left production
    down rather than untouched.

    Everything that reads configuration happens in `build`: the rule names,
    the entry and exit names, the symbols, the venues, the bar types. So
    running `build` against the host's own environment, in the image about to
    be deployed, catches a stale variable **before** anything is switched
    over. It opens no socket and places no order.

    What it cannot catch is a name the broker does not carry: a symbol is only
    wrong once the bridge answers 404, and the node stays up and healthy while
    every quote poll fails. That is a separate check against a live bridge and
    is deliberately not done here, because a preflight that needs the venue
    cannot run before the venue is reachable.
    """
    try:
        node = build()
    except Exception as exc:
        print(f"preflight FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    try:
        count = len(getattr(node.trader, "strategies", lambda: ())())
    except Exception:
        count = -1
    print(f"preflight ok: node built, {count} strategies")
    # Disposing a node that never ran is not a failure.
    with contextlib.suppress(Exception):
        node.dispose()
    return 0


#: How long the node may take to start its trader before this gives up on it.
#:
#: Generous against `NODE_CONNECT_TIMEOUT` plus reconciliation and portfolio
#: initialisation, because the only mistake this must never make is killing a
#: node that was going to come up.
START_DEADLINE = float(os.environ.get("NODE_START_DEADLINE", "420"))


def started(node: Any) -> bool:
    """Has the trader started? False where it cannot be asked."""
    try:
        return bool(node.trader.is_running)
    except Exception:
        return False


def abandon_unstarted(node: Any, deadline: float, quit_: Any = None, why: str = "") -> bool:
    """Leave the process if the trader never started. Returns whether it did.

    **A node that comes up empty must not stay up.** Nautilus returns from its
    start sequence before `trader.start()` when the engines miss their connect
    timeout, so the process keeps running, answers the venue, and trades
    nothing - and nothing in it notices, because the actor that would report
    the state is one of the things that never started. The healthcheck does
    notice, and Docker does not act on an unhealthy container, so the desk sat
    empty for thirteen minutes on 2026-11-14 across two deploys.

    `os._exit`, not `stop()` or an exception: the asyncio loop belongs to the
    node and the thread this runs on does not own it, so the one reliable
    action is to leave and let `--restart unless-stopped` build a new one.
    """
    if started(node):
        return False
    logging.getLogger(__name__).error(
        "the node has not started its trader %s - leaving so the "
        "restart policy replaces it rather than leaving a node that answers "
        "the venue and trades nothing",
        why or f"after {deadline:.0f}s",
    )
    (quit_ or os._exit)(70)
    return True


def leave_unless_started(node: Any, quit_: Any = None) -> None:
    """Leave as soon as Nautilus's start sequence returns without the trader.

    It returns, logs nothing more and keeps the process up when connection,
    reconciliation or the portfolio fails, so this checks at that moment
    rather than waiting out `START_DEADLINE`.
    """
    kernel = node.kernel
    start = kernel.start_async

    async def checked() -> None:
        await start()
        why = "when its start sequence returned: connection, reconciliation or portfolio failed"
        abandon_unstarted(node, 0.0, quit_, why=why)

    kernel.start_async = checked


def _watch_start(node: Any, deadline: float = START_DEADLINE) -> threading.Thread | None:
    """Arm `abandon_unstarted` on a daemon thread. Off when the deadline is 0."""
    if deadline <= 0:
        return None

    def watch() -> None:
        time.sleep(deadline)
        abandon_unstarted(node, deadline)

    thread = threading.Thread(target=watch, name="till-start-watchdog", daemon=True)
    thread.start()
    return thread


#: Seconds without a heartbeat, once the trader runs, before the node leaves. `0` disables.
#: Far above the 30 s beat so a long synchronous warm-up is not mistaken for a wedged loop.
STALL_EXIT = float(os.environ.get("NODE_STALL_EXIT", "900"))


def stalled(node: Any, beat_at: float, since: float, after: float, now: float) -> bool:
    """Has a started node's heartbeat stopped for `after` seconds? `since` is when the
    watchdog first saw it started, which stands in for a beat not yet written."""
    return started(node) and now - max(beat_at, since) > after


def leave_if_stalled(
    node: Any, beat_at: float, since: float, after: float, quit_: Any = None
) -> bool:
    """Leave a node whose loop stopped beating. Docker marks it unhealthy and restarts nothing."""
    now = time.time()
    if not stalled(node, beat_at, since, after, now):
        return False
    logging.getLogger(__name__).error(
        "no heartbeat for %.0fs on a running node - its event loop is stuck; leaving so "
        "the restart policy replaces it",
        now - max(beat_at, since),
    )
    (quit_ or os._exit)(70)
    return True


def _heartbeat(node: Any) -> Any:
    from till_infinity.node.status import Heartbeat

    try:
        return next((a for a in node.trader.actors() if isinstance(a, Heartbeat)), None)
    except Exception:
        return None


def _watch_beat(
    node: Any, after: float = STALL_EXIT, every: float = 30.0
) -> threading.Thread | None:
    """Arm `leave_if_stalled` on a daemon thread. Off at 0 or with no heartbeat."""
    beat = _heartbeat(node)
    if after <= 0 or beat is None:
        return None

    def watch() -> None:
        since = 0.0
        while True:
            time.sleep(every)
            if not started(node):
                since = 0.0
                continue
            since = since or time.time()
            if leave_if_stalled(node, beat.beat_at, since, after):
                return

    thread = threading.Thread(target=watch, name="till-stall-watchdog", daemon=True)
    thread.start()
    return thread


def main() -> None:
    if "--check" in sys.argv[1:]:
        raise SystemExit(check())
    node = build()
    leave_unless_started(node)
    _watch_start(node)
    _watch_beat(node)
    try:
        node.run()
    finally:
        node.dispose()


if __name__ == "__main__":
    main()
