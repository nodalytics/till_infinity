"""A node whose start failed, or whose loop stopped, leaves so the restart policy replaces it.

The incident: one Bybit order row failed the mass status, so reconciliation failed and
Nautilus's start sequence returned without starting the trader. `run_async` then logged
RUNNING and awaited its engine queues: no exception, no exit, no trading on any venue, and
the start watchdog was still minutes from firing. Docker marked it unhealthy and left it.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from decimal import Decimal

from nautilus_trader.common.providers import InstrumentProvider
from nautilus_trader.config import (
    InstrumentProviderConfig,
    LiveExecClientConfig,
    LiveExecEngineConfig,
    LoggingConfig,
    TradingNodeConfig,
)
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.reports import OrderStatusReport
from nautilus_trader.live.execution_client import LiveExecutionClient
from nautilus_trader.live.factories import LiveExecClientFactory
from nautilus_trader.live.node import TradingNode
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.enums import (
    AccountType,
    OmsType,
    OrderSide,
    OrderStatus,
    OrderType,
    TimeInForce,
)
from nautilus_trader.model.identifiers import AccountId, ClientId, InstrumentId, Venue, VenueOrderId
from nautilus_trader.model.objects import AccountBalance, Money, Price, Quantity

from till_infinity.node import live

#: Whether the fake venue's order history holds a stop it reports without a trigger type.
BAD_ROW: list[bool] = [False]


class _Orders(LiveExecutionClient):
    async def _connect(self) -> None:
        self._set_account_id(AccountId("VENUE-001"))
        balance = AccountBalance(Money(1_000, USD), Money(0, USD), Money(1_000, USD))
        self.generate_account_state([balance], [], True, self._clock.timestamp_ns())

    async def _disconnect(self) -> None:
        return None

    async def generate_order_status_reports(self, command) -> list[OrderStatusReport]:
        if not BAD_ROW[0]:
            return []
        # What `order_report` built for a linear stop: a trigger price, no trigger type.
        return [
            OrderStatusReport(
                account_id=self.account_id,
                instrument_id=InstrumentId.from_str("BTCUSDT-LINEAR.VENUE"),
                venue_order_id=VenueOrderId("1"),
                order_side=OrderSide.SELL,
                order_type=OrderType.MARKET,
                time_in_force=TimeInForce.GTC,
                order_status=OrderStatus.ACCEPTED,
                quantity=Quantity.from_str("1"),
                filled_qty=Quantity.from_str("0"),
                trigger_price=Price(Decimal("85000"), 0),
                report_id=UUID4(),
                ts_accepted=0,
                ts_last=0,
                ts_init=0,
            )
        ]

    async def generate_fill_reports(self, command) -> list:
        return []

    async def generate_position_status_reports(self, command) -> list:
        return []


class _OrdersFactory(LiveExecClientFactory):
    @staticmethod
    def create(loop, name, config, msgbus, cache, clock):
        return _Orders(
            loop=loop,
            client_id=ClientId(name),
            venue=Venue(name),
            oms_type=OmsType.NETTING,
            account_type=AccountType.CASH,
            base_currency=USD,
            instrument_provider=InstrumentProvider(InstrumentProviderConfig()),
            msgbus=msgbus,
            cache=cache,
            clock=clock,
        )


def _start(bad: bool, guarded: bool, wait: float = 6.0) -> tuple[bool, bool, list[int]]:
    """Run a one-venue node with reconciliation on until its start sequence is over.
    Returns `(trader started, run_async still running, exit codes asked for)`."""
    BAD_ROW[0] = bad
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    node = TradingNode(
        config=TradingNodeConfig(
            trader_id="TESTER-001",
            logging=LoggingConfig(log_level="ERROR"),
            exec_engine=LiveExecEngineConfig(reconciliation=True),
            exec_clients={"VENUE": LiveExecClientConfig()},
            timeout_connection=5.0,
            timeout_reconciliation=5.0,
            timeout_portfolio=5.0,
            timeout_disconnection=1.0,
            timeout_post_stop=0.1,
        ),
        loop=loop,
    )
    node.add_exec_client_factory("VENUE", _OrdersFactory)
    node.build()
    left: list[int] = []
    if guarded:
        live.leave_unless_started(node, quit_=left.append)

    async def scenario():
        task = loop.create_task(node.run_async())
        try:
            ends = time.monotonic() + wait
            while time.monotonic() < ends and not (left or node.trader.is_running):  # noqa: ASYNC110
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.5)
            return node.trader.is_running, not task.done()
        finally:
            await node.stop_async()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    try:
        started, waiting = loop.run_until_complete(scenario())
    finally:
        node.dispose()
        if not loop.is_closed():
            loop.close()
        asyncio.set_event_loop(None)
    return started, waiting, left


def test_a_failed_reconciliation_leaves_nautilus_running_without_a_trader():
    """The hang, reproduced on a real node: nothing raised, `run_async` is still awaiting
    its queues, and the trader never started. This pins the Nautilus behaviour the guard
    exists for; if it starts raising instead, the guard is redundant, not wrong."""
    started, waiting, _ = _start(bad=True, guarded=False)
    assert not started
    assert waiting


def test_a_failed_reconciliation_leaves_the_process_at_once():
    started, _, left = _start(bad=True, guarded=True)
    assert not started
    assert left == [70], "the node stayed up after its start sequence gave up"


def test_a_reconciled_node_starts_and_stays():
    """The control: the guard asks for no exit on a node whose trader started."""
    started, waiting, left = _start(bad=False, guarded=True)
    assert started
    assert waiting
    assert left == []


class _Trader:
    is_running = True


class _Node:
    trader = _Trader()


def test_a_running_node_with_no_beat_for_the_limit_leaves():
    left: list[int] = []
    old = time.time() - 1_000
    assert live.leave_if_stalled(_Node(), old, old, 900.0, quit_=left.append) is True
    assert left == [70]


def test_a_beating_node_is_left_alone():
    """The control: a beat inside the limit is a live loop, however old the start."""
    left: list[int] = []
    long_ago = time.time() - 100_000
    assert live.leave_if_stalled(_Node(), time.time() - 30, long_ago, 900.0, left.append) is False
    assert left == []


def test_a_beat_not_yet_written_counts_from_when_the_trader_was_seen():
    """A heartbeat that never wrote is judged from the watchdog's first sight of a running
    trader, so a slow first write is not read as a stall measured from the epoch."""
    now = time.time()
    assert not live.stalled(_Node(), 0.0, now - 60, 900.0, now)
    assert live.stalled(_Node(), 0.0, now - 1_000, 900.0, now)


def test_a_stopped_node_is_never_judged_stalled():
    """A clean stop stops the beat; leaving then would turn a shutdown into exit 70."""
    stopped = _Node()
    stopped.trader = type("T", (), {"is_running": False})()
    now = time.time()
    assert not live.stalled(stopped, now - 10_000, now - 10_000, 900.0, now)


def test_the_heartbeat_marks_a_beat_even_when_it_cannot_write(tmp_path):
    """The watchdog reads the loop, not the disk: a full volume makes the probe unhealthy
    and must not also make the node leave."""
    from nautilus_trader.test_kit.stubs.component import TestComponentStubs

    from till_infinity.node.status import Heartbeat, HeartbeatConfig

    blocked = tmp_path / "file"
    blocked.write_text("")
    actor = Heartbeat(HeartbeatConfig(path=str(blocked / "status.json")))
    actor.register_base(
        portfolio=TestComponentStubs.portfolio(),
        msgbus=TestComponentStubs.msgbus(),
        cache=TestComponentStubs.cache(),
        clock=TestComponentStubs.clock(),
    )
    before = time.time()
    actor._write()
    assert actor._failed == 1
    assert actor.beat_at >= before
