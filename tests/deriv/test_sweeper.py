"""The sweeper is the only thing that carries out a book-level close: the basket and
the position monitor publish `basket.close` and nothing acted on it. Each test opens
a multiplier through a real node against the local Deriv and watches for the sell."""

from __future__ import annotations

import asyncio

from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import PositionOpened
from nautilus_trader.model.identifiers import PositionId
from nautilus_trader.model.objects import Quantity

from till_infinity.strategies._sweep import Sweeper, SweeperConfig
from till_infinity.utils import topics

from .fake_server import until
from .test_multiplier_node import UNITS, _ready, multipliers
from .test_node_e2e import UNDERLYING, Recorder, _drive


def _sold_after(config: SweeperConfig, act=None) -> list:
    sold: dict = {}

    async def body(node, probe, server, issued) -> None:
        await _ready(probe)
        server.on("sell", {"sell": {"contract_id": 555, "sold_for": 2.0}})
        probe.submit_order(
            probe.order_factory.market(UNDERLYING, OrderSide.SELL, Quantity(UNITS, 6)),
            position_id=PositionId("P-1"),
        )
        await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
        if act is not None:
            act(probe)
        await asyncio.sleep(2.5)
        sold["ids"] = [r["sell"] for r in server.requests("sell")]

    _drive(body, strategy=Recorder(buy=False), setup=multipliers, others=(Sweeper(config),))
    return sold["ids"]


def test_a_position_whose_desk_is_not_running_is_closed():
    """Found on tis: positions of desks taken off the book stayed open with nothing
    trailing them. The probe's desk is not among the owners, so it is stale."""
    assert _sold_after(SweeperConfig(order_id_tag="BOOK", owners=(), every_seconds=1)) == [555]


def test_with_the_sweep_off_a_stale_position_is_left_open():
    """The control: the same position, the orphan sweep off, nothing sold."""
    config = SweeperConfig(order_id_tag="BOOK", owners=(), orphans=False, every_seconds=1)
    assert _sold_after(config) == []


def test_a_basket_close_request_is_carried_out():
    def ask(probe) -> None:
        topics.publish(
            probe,
            topics.COMMANDS,
            {"shape": "basket.close", "position_id": "P-1", "gate": "basket"},
        )

    config = SweeperConfig(order_id_tag="BOOK", orphans=False, every_seconds=1)
    assert _sold_after(config, ask) == [555]


def test_the_close_all_flag_closes_the_book_and_is_removed(tmp_path):
    flag = tmp_path / "close-all"
    config = SweeperConfig(order_id_tag="BOOK", orphans=False, every_seconds=1, flag=str(flag))
    assert _sold_after(config, lambda probe: flag.touch()) == [555]
    assert not flag.exists()


def test_a_basket_close_is_sent_five_a_second_and_a_denied_one_is_retried():
    """Found on tis: 13 closes at once met the risk engine's 10-a-second cap and 3 were
    denied, leaving silver, EURUSD and R_75 open after the basket had decided to close."""
    from till_infinity.strategies._sweep import PER_SECOND, Pacer

    pacer = Pacer()
    for n in range(13):
        pacer.add(f"P-{n}", "asked by the basket")
    first = pacer.take(PER_SECOND)
    assert [p for p, _ in first] == [f"P-{n}" for n in range(5)]
    pacer.sent["O-3"] = ("P-3", "asked by the basket")
    assert pacer.denied("O-3")
    assert not pacer.denied("O-unknown"), "the control: a close it never sent is not requeued"
    rest = [p for p, _ in pacer.take(100)]
    assert rest == [f"P-{n}" for n in range(5, 13)] + ["P-3"]


def test_a_second_close_queues_while_the_first_is_in_flight():
    """Found on tis: the check against closes already sent compared a PositionId with the
    (position, reason) pairs, which Nautilus refuses with a TypeError - so every close after
    the first failed, a basket close included. With real ids: the second queues, and the
    one in flight is not queued twice (the control)."""
    from nautilus_trader.model.identifiers import ClientOrderId, PositionId

    from till_infinity.strategies._sweep import Pacer

    pacer = Pacer()
    first, second = PositionId("P-1"), PositionId("P-2")
    pacer.add(first, "asked by the basket")
    pacer.take(5)
    pacer.sent[ClientOrderId("O-1")] = (first, "asked by the basket")
    pacer.add(second, "asked by the basket")
    pacer.add(first, "asked by the basket")
    assert [p for p, _ in pacer.take(5)] == [second]
