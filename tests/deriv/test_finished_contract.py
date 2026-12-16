"""A contract Deriv has finished closes the node's position at Deriv's exit.

Found on tis: a MULTDOWN on gold stopped out at Deriv and stayed open in the node across
restarts. Deriv still listed it in `portfolio` - expired, its exit known, not yet sold -
and refused the sweeper's sale as expired. Its stale profit made the basket read the book
as up and close every real position within seconds, 34 times in 3.5 hours.
"""

from __future__ import annotations

import asyncio
import shutil

import pytest
from nautilus_trader.model.enums import OrderSide, OrderStatus
from nautilus_trader.model.events import OrderRejected, PositionClosed, PositionOpened
from nautilus_trader.model.identifiers import PositionId
from nautilus_trader.model.objects import Quantity

from till_infinity.venues.deriv.execution import finished, settled_for

from .fake_server import until
from .test_multiplier_node import ENTRY, UNITS, _protected_buy, _ready, multipliers
from .test_node_e2e import UNDERLYING, Recorder, _drive
from .test_restart_keeps_a_position import (  # noqa: F401 - `redis` is a fixture
    _SOLD_FIELDS,
    _open_and_restart,
    _run,
    _Venue,
    redis,
)

#: The restart tests run the production Redis cache, as `test_restart_keeps_a_position` does.
needs_redis = pytest.mark.skipif(shutil.which("redis-server") is None, reason="needs redis-server")

_SHORT = {"contract_id": 555, "contract_type": "MULTDOWN", "multiplier": 500,
          "buy_price": "2.00", "entry_spot": str(ENTRY), "commission": "0.45"}  # fmt: skip
#: Expired at its stop, the $1.60 loss fixed, and not yet sold: what Deriv listed.
_EXPIRED = {"is_sold": 0, "is_expired": 1, "is_settleable": 1, "profit": "-1.60",
            "bid_price": "0.40", "exit_tick": "20090.0"}  # fmt: skip
_OPEN = {"is_sold": 0, "is_expired": 0, "is_settleable": 0, "profit": "0.30", "bid_price": "2.30"}


def _close_refused(refusal: dict, state: dict) -> dict:
    """Open a short, let Deriv refuse its sale with `refusal` while reporting `state`."""
    seen: dict = {}

    async def body(node, probe, server, issued) -> None:
        await _ready(probe)
        qty = Quantity(UNITS, 6)
        probe.submit_order(
            probe.order_factory.market(UNDERLYING, OrderSide.SELL, qty),
            position_id=PositionId("P-2"),
        )
        await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
        server.on("sell", {"error": refusal})
        server.on("proposal_open_contract", {"proposal_open_contract": {**_SHORT, **state}})
        exit_ = probe.order_factory.market(UNDERLYING, OrderSide.BUY, qty, reduce_only=True)
        probe.submit_order(exit_, position_id=PositionId("P-2"))
        await until(lambda: bool(probe.seen(OrderRejected)), timeout=10.0)
        await asyncio.sleep(0.5)
        seen["rejected"] = [e.reason for e in probe.seen(OrderRejected)]
        seen["closed"] = probe.seen(PositionClosed)
        seen["open"] = probe.cache.positions_open()

    _drive(body, strategy=Recorder(buy=False), setup=multipliers)
    return seen


def test_a_sale_refused_because_the_contract_expired_closes_at_derivs_exit() -> None:
    """Deriv refuses the sale and reports the contract expired at a $1.60 loss on the $2
    stake. The position closes at that loss - Deriv's, not a price the node made up - and
    the closing order is still rejected with Deriv's words, as any refusal is."""
    seen = _close_refused(
        {"code": "InvalidtoSell", "message": "The contract has expired."}, _EXPIRED
    )
    (closed,) = seen["closed"]
    assert float(closed.realized_pnl) == pytest.approx(-1.60, abs=0.01)
    assert seen["open"] == []
    assert seen["rejected"] == ["sale refused: 555: The contract has expired."]


def test_a_sale_refused_on_a_contract_still_open_leaves_the_position_open() -> None:
    """The control: the market is closed and Deriv still holds the contract. Nothing is
    settled; the position stays open and the refusal comes back as before."""
    seen = _close_refused(
        {"code": "MarketIsClosed", "message": "This market is presently closed."}, _OPEN
    )
    assert seen["closed"] == []
    assert len(seen["open"]) == 1
    assert seen["rejected"] == ["sale refused: 555: This market is presently closed."]


def test_a_contract_streamed_as_expired_closes_while_the_node_runs() -> None:
    """Deriv streams the contract expired at its stop before selling it. The position
    closes then, at the fixed $1.60 loss, rather than waiting on a sale that may not come.
    The open frame before it (the control) leaves the position alone."""

    async def body(node, probe, server, issued) -> None:
        await _ready(probe)
        probe.submit_order(
            probe.order_factory.market(UNDERLYING, OrderSide.SELL, Quantity(UNITS, 6)),
            position_id=PositionId("P-2"),
        )
        await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
        for state in (_OPEN, _EXPIRED):
            frame = {"msg_type": "proposal_open_contract", "subscription": {"id": "poc"}}
            await server.push({**frame, "proposal_open_contract": {**_SHORT, **state}})
            await asyncio.sleep(0.5)
            if state is _OPEN:
                assert probe.seen(PositionClosed) == []
        await until(lambda: bool(probe.seen(PositionClosed)), timeout=10.0)
        assert float(probe.seen(PositionClosed)[0].realized_pnl) == pytest.approx(-1.60, abs=0.01)

    _drive(body, strategy=Recorder(buy=False), setup=multipliers)


def _restart_with(state: dict):
    """Open a protected R_75 buy, restart with Deriv still listing it in `state`."""
    held: dict = {}

    def listed(server) -> None:
        contract = {"contract_id": 555, "underlying_symbol": "R_75", **_SOLD_FIELDS}
        server.on("portfolio", {"portfolio": {"contracts": [contract]}})
        # No stream: a finished contract is not followed, so only the lookup at start sees it.
        server.on("proposal_open_contract", {"proposal_open_contract": {**contract, **state}})

    async def after(probe, server, first) -> None:
        await asyncio.sleep(3.0)
        held["open"] = probe.cache.positions_open()
        held["closed"] = probe.cache.positions_closed()
        held["stop"] = probe.cache.order(first["stop"]).status

    _open_and_restart(listed, after)
    return held


@needs_redis
def test_a_contract_that_expired_while_the_node_was_down_is_closed_at_start(redis) -> None:  # noqa: F811
    """Deriv still lists the contract, expired at a $4.40 loss on its $5 stake and unsold.
    The restarted node closes the position at that loss on its stop leg; left open, it is
    the phantom that carried a stale profit into the basket."""
    held = _restart_with({"is_sold": 0, "is_expired": 1, "is_settleable": 1, "profit": "-4.40"})
    assert held["open"] == []
    (closed,) = held["closed"]
    assert float(closed.realized_pnl) == pytest.approx(-4.40, abs=0.01)
    assert held["stop"] == OrderStatus.FILLED


@needs_redis
def test_a_contract_deriv_still_reports_open_stays_open_at_start(redis) -> None:  # noqa: F811
    """The control: the same listing, the contract not expired. The position stays open
    with its stop resting."""
    held = _restart_with({"is_sold": 0, "is_expired": 0, "is_settleable": 0, "profit": "0.30"})
    assert len(held["open"]) == 1
    assert held["closed"] == []
    assert held["stop"] == OrderStatus.ACCEPTED


def test_an_expired_contract_is_finished_only_once_its_exit_is_known() -> None:
    """A fixed-payout contract is expired the moment its time passes but its value is not
    fixed until the exit tick; settling then would book a stale bid. Sold always counts."""
    assert not finished({"is_expired": 1, "is_settleable": 0, "bid_price": "0.51"})
    assert finished({"is_expired": 1, "is_settleable": 1, "buy_price": "2", "profit": "-1.6"})
    assert finished({"is_sold": 1, "sell_price": "6.20"})
    assert not finished({"is_sold": 0, "is_expired": 0})
    assert settled_for({"is_sold": 1, "sell_price": "6.20", "bid_price": "1"}) == 6.20
    assert settled_for({"is_expired": 1, "buy_price": "2.00", "profit": "-1.60"}) == pytest.approx(
        0.40
    )


@needs_redis
def test_a_settled_contract_deriv_still_lists_stays_closed_on_the_next_restart(redis) -> None:  # noqa: F811
    """Deriv kept the phantom listed across several restarts. Once closed here, a later
    start must neither report it to reconciliation, which refuses a closed position it
    already holds, nor follow it and fill the close a second time."""
    venue = _Venue()
    runs: list = []
    expired = {"is_sold": 0, "is_expired": 1, "is_settleable": 1, "profit": "-4.40"}
    try:

        async def open_one(node, probe) -> None:
            await _ready(probe)
            _protected_buy(probe, stop=19_920.0, target=20_100.0)
            await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)

        async def look(node, probe) -> None:
            await _ready(probe)
            await asyncio.sleep(3.0)
            fills = [o.client_order_id.value for o in probe.cache.orders() if o.is_closed]
            runs.append((probe.cache.positions_open(), probe.cache.positions_closed(), fills))

        _run(venue, open_one)
        contract = {"contract_id": 555, "underlying_symbol": "R_75", **_SOLD_FIELDS}
        venue.server.on("portfolio", {"portfolio": {"contracts": [contract]}})
        venue.server.on(
            "proposal_open_contract",
            {"proposal_open_contract": {**contract, **expired}, "subscription": {"id": "poc"}},
        )
        _run(venue, look)
        _run(venue, look)
    finally:
        venue.close()
    for held, closed, fills in runs:
        assert held == []
        assert "DERIV-SETTLE-555" not in fills, "the close was filled a second time"
        assert [float(c.realized_pnl) for c in closed] == [pytest.approx(-4.40, abs=0.01)]
