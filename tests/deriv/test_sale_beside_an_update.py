"""A rule's exit survives a stop update landing on the same contract at the same moment.

Deriv refuses `sell` with "Sell failed because contract was updated" when a
`contract_update` reaches the contract beside it. A trailing rule moves its stop on the
bar it exits on, so the exit was rejected and the position held until a later stop.
"""

from __future__ import annotations

import asyncio

from nautilus_trader.model.enums import OrderSide, OrderStatus
from nautilus_trader.model.events import OrderFilled, OrderRejected, PositionClosed, PositionOpened
from nautilus_trader.model.objects import Price

from .fake_server import until
from .test_multiplier_node import _protected_buy, _ready, multipliers
from .test_node_e2e import Recorder, _drive, _timed

UPDATED = {"error": {"code": "SellFailed", "message": "Sell failed because contract was updated."}}
CLOSED = {"error": {"code": "MarketIsClosed", "message": "This market is presently closed."}}
SOLD = {"sell": {"contract_id": 555, "sold_for": 5.5}}


def _exit_with(sell_replies: list[dict], *, trail_first: bool = False) -> dict:
    """Open a protected R_75 buy, answer its exit's sales from `sell_replies` in turn, and
    report what the strategy and the venue saw. `trail_first` moves the stop just before."""
    seen: dict = {}

    async def body(node, probe, server, issued) -> None:
        sells: list[float] = []
        await _ready(probe)
        _, protect = _protected_buy(probe, stop=19_920.0, target=20_100.0)
        await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
        stop = probe.cache.order(protect.client_order_id)
        await until(lambda: stop.status == OrderStatus.ACCEPTED, timeout=5.0)
        _timed(server, "sell", sell_replies, sells)
        (held,) = probe.cache.positions_open()
        exit_ = probe.order_factory.market(
            held.instrument_id, OrderSide.SELL, held.quantity, reduce_only=True
        )
        if trail_first:
            probe.modify_order(stop, trigger_price=Price(19_940.0, 4))
        probe.submit_order(exit_, position_id=held.id)
        await until(
            lambda: bool(probe.seen(PositionClosed) or probe.seen(OrderRejected)), timeout=15.0
        )
        await asyncio.sleep(1.0)
        seen["sells"] = len(sells)
        kinds = ("contract_update", "sell")
        seen["order"] = [k for r in server.received for k in kinds if next(iter(r)) == k]
        seen["rejected"] = [e.reason for e in probe.seen(OrderRejected)]
        seen["closed"] = probe.seen(PositionClosed)
        seen["exit_fills"] = [
            e for e in probe.seen(OrderFilled) if e.client_order_id == exit_.client_order_id
        ]

    _drive(body, strategy=Recorder(buy=False), setup=multipliers)
    return seen


def test_a_sale_refused_because_the_contract_was_updated_is_sent_again_and_closes() -> None:
    """The production failure: the first sale is refused as updated, the contract is
    still open, and the second is accepted. The exit fills once and the position closes,
    where before the order was rejected and the position held until a later stop."""
    seen = _exit_with([UPDATED, SOLD])
    assert seen["sells"] == 2
    assert seen["rejected"] == []
    assert len(seen["closed"]) == 1
    assert len(seen["exit_fills"]) == 1, "the exit filled more than once"


def test_a_sale_refused_for_another_reason_is_sent_once_and_rejected() -> None:
    """The control: a closed market will not open by asking again, and every sale spends
    the bucket `buy` shares. One sale, the refusal back to the strategy, position open."""
    seen = _exit_with([CLOSED, SOLD])
    assert seen["sells"] == 1
    assert seen["rejected"] == ["sale refused: 555: This market is presently closed."]
    assert seen["closed"] == []


def test_a_sale_refused_as_updated_every_time_is_rejected_after_three() -> None:
    """The retry is bounded: three refusals and the strategy hears Deriv's words, with
    the position left open for its next exit or its stop."""
    seen = _exit_with([UPDATED])
    assert seen["sells"] == 3
    assert seen["rejected"] == ["sale refused: 555: Sell failed because contract was updated."]
    assert seen["closed"] == []


def test_a_sale_waits_for_a_stop_update_already_on_its_way() -> None:
    """The stop moves just before the exit. The update waits out Deriv's second between
    changes, and the sale is sent after it rather than racing it to the contract."""
    seen = _exit_with([SOLD], trail_first=True)
    assert seen["order"] == ["contract_update", "sell"]
    assert len(seen["exit_fills"]) == 1
