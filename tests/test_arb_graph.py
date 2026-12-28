"""`strategies/arb/_graph` and `_execute`: the cycle search, its sizing and the unwind plan,
pure over book snapshots, so the backtest and the live desk run the same arithmetic.

Each finding is paired with a control that differs in one input: a planted mispricing
that pays after fees against one that pays only before them, a deep book against a thin
one, a leg that filled against one that did not.
"""

from __future__ import annotations

import math

import pytest

from till_infinity.strategies.arb import _execute as ex
from till_infinity.strategies.arb import _graph as gr

FEE = 0.001
BTC = gr.Market("BTCUSDT.X", "BTC@X", "USDT@X", FEE, step=0.00001, min_notional=5.0)
ETH = gr.Market("ETHUSDT.X", "ETH@X", "USDT@X", FEE, step=0.0001, min_notional=5.0)
ETHBTC = gr.Market("ETHBTC.X", "ETH@X", "BTC@X", FEE, step=0.0001, min_notional=0.0001)
TRIANGLE = gr.Graph((BTC, ETH, ETHBTC))


def book(bid, ask, size=10.0, levels=1, at=0):
    """`levels` of `size` each, a tenth of a percent apart."""
    bids = tuple((bid * (1 - 0.001 * i), size) for i in range(levels))
    asks = tuple((ask * (1 + 0.001 * i), size) for i in range(levels))
    return gr.Book(bids, asks, at)


def fair(ethbtc_ask=0.0500, **over):
    """BTC 60,000, ETH 3,000; ETHBTC's ask is the planted price."""
    books = {
        "BTCUSDT.X": book(59_999.0, 60_001.0, levels=3),
        "ETHUSDT.X": book(2_999.9, 3_000.1, levels=3),
        "ETHBTC.X": book(ethbtc_ask - 0.00001, ethbtc_ask, levels=3),
    }
    books.update(over)
    return books


def test_a_planted_triangle_is_found_and_its_edge_is_net_of_three_fees():
    """ETHBTC offered 0.4% under its cross pays about 0.1% after three 0.1% fees."""
    found = gr.cycles(TRIANGLE, fair(0.0498), ["USDT@X"], max_legs=3)
    assert found, "a 0.4% mispricing against 0.3% of fees was not found"
    best = found[0]
    assert best.legs == 3
    assert set(best.key()) == {"buy BTCUSDT.X", "buy ETHBTC.X", "sell ETHUSDT.X"}
    gross = math.log(2_999.9 / 60_001.0 / 0.0498)
    assert best.log_return == pytest.approx(gross + 3 * math.log1p(-FEE))


def test_a_mispricing_that_pays_only_before_fees_is_not_a_cycle():
    """Control: 0.2% under the cross is positive gross and negative after 0.3% of fees."""
    books = fair(0.0499)
    gross = math.log(2_999.9 / 60_001.0 / 0.0499)
    assert gross > 0
    assert gr.cycles(TRIANGLE, books, ["USDT@X"], max_legs=3) == []


def test_a_stale_book_is_absent_not_its_last_quote():
    """The books are 600 ms old against a 500 ms limit: no cycle; at 400 ms, found."""
    old = fair(0.0498, **{"ETHBTC.X": book(0.04979, 0.0498, levels=3, at=0)})
    assert gr.cycles(TRIANGLE, old, ["USDT@X"], now_ms=600, stale_ms=500) == []
    assert gr.cycles(TRIANGLE, old, ["USDT@X"], now_ms=400, stale_ms=500)


def test_two_venues_close_a_two_leg_cycle_through_inventory_links():
    """BTC 0.4% dearer on Y than X: buy on X, sell on Y, the coin and the dollars each
    held on both. Without the links (control) the same books hold no cycle."""
    x = gr.Market("BTCUSDT.X", "BTC@X", "USDT@X", FEE, step=0.00001)
    y = gr.Market("BTCUSDT.Y", "BTC@Y", "USDT@Y", FEE, step=0.00001)
    books = {"BTCUSDT.X": book(59_999.0, 60_000.0), "BTCUSDT.Y": book(60_240.0, 60_241.0)}
    nodes = ["BTC@X", "USDT@X", "BTC@Y", "USDT@Y"]
    linked = gr.Graph((x, y), gr.links_between(nodes))
    found = gr.cycles(linked, books, ["USDT@X"], max_legs=2)
    assert found
    assert found[0].legs == 2
    assert {"buy BTCUSDT.X", "sell BTCUSDT.Y"} <= set(found[0].key())
    assert gr.cycles(gr.Graph((x, y)), books, ["USDT@X"], max_legs=2) == []


def test_the_desk_default_keeps_every_cycle_on_one_venue():
    """Links are off unless asked for: the cross-venue BTC gap above yields nothing, while a
    triangle inside venue X still does (control). Turned on, the same gap is found again."""
    from till_infinity.strategies.arb.graph_arb import GraphArbConfig

    x = gr.Market("BTCUSDT.X", "BTC@X", "USDT@X", FEE, step=0.00001)
    y = gr.Market("BTCUSDT.Y", "BTC@Y", "USDT@Y", FEE, step=0.00001)
    books = {"BTCUSDT.X": book(59_999.0, 60_000.0), "BTCUSDT.Y": book(60_240.0, 60_241.0)}
    nodes = ["BTC@X", "USDT@X", "BTC@Y", "USDT@Y"]
    from nautilus_trader.model.identifiers import InstrumentId

    default = GraphArbConfig(instrument_id=InstrumentId.from_str("BTCUSDT.X")).link_venues
    assert default is False
    off = gr.Graph((x, y), gr.venue_links(nodes, default))
    assert gr.cycles(off, books, ["USDT@X"], max_legs=2) == []
    on = gr.Graph((x, y), gr.venue_links(nodes, True))
    assert gr.cycles(on, books, ["USDT@X"], max_legs=2)
    assert gr.venue_links(nodes, True, unlinked=("BTC",)) != gr.venue_links(nodes, True)
    one = gr.Graph(TRIANGLE.markets, gr.venue_links(TRIANGLE.nodes(), default))
    assert gr.cycles(one, fair(0.0498), ["USDT@X"], max_legs=3)


def _square():
    """USDT -> A -> B -> C -> USDT, four markets, mispriced only around the whole loop."""
    a = gr.Market("AUSDT.X", "A@X", "USDT@X", 0.0, step=0.0)
    ab = gr.Market("BA.X", "B@X", "A@X", 0.0, step=0.0)
    bc = gr.Market("CB.X", "C@X", "B@X", 0.0, step=0.0)
    c = gr.Market("CUSDT.X", "C@X", "USDT@X", 0.0, step=0.0)
    books = {
        "AUSDT.X": book(0.99, 1.0),
        "BA.X": book(0.99, 1.0),
        "CB.X": book(0.99, 1.0),
        "CUSDT.X": book(1.01, 1.02),
    }
    return gr.Graph((a, ab, bc, c)), books


def test_the_leg_cap_bounds_the_search_and_zero_lifts_it():
    """A loop that pays only as four legs is out of reach at three and found at four
    and with no cap."""
    graph, books = _square()
    assert gr.cycles(graph, books, ["USDT@X"], max_legs=3) == []
    four = gr.cycles(graph, books, ["USDT@X"], max_legs=4)
    unbounded = gr.cycles(graph, books, ["USDT@X"], max_legs=0)
    assert four
    assert four[0].legs == 4
    assert unbounded
    assert unbounded[0].key() == four[0].key()


def test_size_stops_where_the_depth_stops_paying():
    """One level of 0.05 ETH at the planted price, the next 0.5% dearer: the best profit
    is at the first level's size, well under the cap. Control: ten ETH at that price
    sizes to the cap."""
    thin = fair(
        0.0498,
        **{"ETHBTC.X": gr.Book(((0.04979, 10.0),), ((0.0498, 0.05), (0.05005, 10.0)), 0)},
    )
    cycle = gr.rotate_to(gr.cycles(TRIANGLE, thin, ["USDT@X"])[0], ["USDT@X"])
    small = gr.size(cycle, thin, cap=1_000.0, floor=6.0, points=60)
    assert small is not None
    assert small.amount < 200.0
    assert small.edge > 0
    deep = gr.size(cycle, fair(0.0498), cap=1_000.0, floor=6.0, points=60)
    assert deep is not None
    assert deep.amount == pytest.approx(1_000.0, rel=1e-3)


def test_a_leg_under_the_minimum_notional_is_not_sized():
    """At 3 USDT the BTC leg is under its 5 USDT minimum; at 30 it is not."""
    cycle = gr.rotate_to(gr.cycles(TRIANGLE, fair(0.0498), ["USDT@X"])[0], ["USDT@X"])
    assert gr.walk(cycle, fair(0.0498), 3.0) is None
    assert gr.walk(cycle, fair(0.0498), 30.0) is not None


def test_a_leg_that_did_not_fill_leaves_a_residual_traded_back_home():
    """ETHBTC refused: the BTC bought and the ETH not received are each traded back to
    USDT. Control: every leg filled leaves nothing to unwind."""
    books = fair(0.0498)
    cycle = gr.rotate_to(gr.cycles(TRIANGLE, books, ["USDT@X"])[0], ["USDT@X"])
    sized = gr.size(cycle, books, cap=100.0, floor=6.0)
    sent = ex.orders(sized)
    full = {o.leg: ex.Done(o.qty, o.limit) for o in sent}
    left = ex.residual(ex.planned(sized), ex.realised(sent, full))
    orders, stuck = ex.unwind(left, TRIANGLE.markets, ["USDT@X"], books)
    assert orders == []
    assert stuck == []

    failed = {o.leg: ex.Done(o.qty, o.limit) for o in sent if o.market.id != "ETHBTC.X"}
    left = ex.residual(ex.planned(sized), ex.realised(sent, failed))
    orders, stuck = ex.unwind(left, TRIANGLE.markets, ["USDT@X"], books)
    by = {o.market.id: o for o in orders}
    assert stuck == []
    assert set(by) == {"BTCUSDT.X", "ETHUSDT.X"}
    assert not by["BTCUSDT.X"].buy, "the BTC bought for the missing leg is sold"
    assert by["ETHUSDT.X"].buy, "the ETH the missing leg owed the sale is bought back"
    assert by["BTCUSDT.X"].qty == pytest.approx(left["BTC@X"], abs=BTC.step)


def test_a_node_with_no_market_home_makes_the_cycle_unwindable_false():
    """Without ETHUSDT an ETH residual has nowhere to go."""
    books = fair(0.0498)
    cycle = gr.rotate_to(gr.cycles(TRIANGLE, books, ["USDT@X"])[0], ["USDT@X"])
    sized = gr.size(cycle, books, cap=100.0, floor=6.0)
    assert ex.unwindable(sized, TRIANGLE.markets, ["USDT@X"])
    assert not ex.unwindable(sized, (BTC, ETHBTC), ["USDT@X"])


def test_each_side_refuses_a_leg_under_its_minimum_notional():
    """3 USDT of BTC is under the 5 USDT minimum whether bought or sold; 6 is over it."""
    btc = fair(0.0498)["BTCUSDT.X"]
    buy = gr.Step("USDT@X", "BTC@X", BTC, True)
    sell = gr.Step("BTC@X", "USDT@X", BTC, False)
    assert gr.fill_leg(buy, btc, 3.0) is None
    assert gr.fill_leg(buy, btc, 6.0) is not None
    assert gr.fill_leg(sell, btc, 0.00005) is None
    assert gr.fill_leg(sell, btc, 0.0001) is not None


def test_a_residual_is_marked_into_the_pnl_and_one_above_dust_is_reported():
    """0.001 BTC left after an unwind is worth ~60 USDT and is both counted and reported;
    0.000001 BTC (control) is counted and is dust. With no BTC book it cannot be priced."""
    books = fair(0.0498)
    out = ex.close_out({"USDT@X": 1.0, "BTC@X": 0.001}, TRIANGLE.markets, ["USDT@X"], books)
    assert out.pnl == pytest.approx(1.0 + 0.001 * 59_999.0 * (1 - FEE))
    assert len(out.left) == 1
    dust = ex.close_out({"USDT@X": 1.0, "BTC@X": 0.000001}, TRIANGLE.markets, ["USDT@X"], books)
    assert dust.left == ()
    assert dust.pnl == pytest.approx(1.0 + 0.000001 * 59_999.0 * (1 - FEE))
    short = ex.close_out({"BTC@X": -0.001}, TRIANGLE.markets, ["USDT@X"], books)
    assert short.pnl == pytest.approx(-0.001 * 60_001.0 * (1 + FEE))
    blind = ex.close_out({"BTC@X": 0.001}, (ETH, ETHBTC), ["USDT@X"], books)
    assert blind.unpriced
    assert blind.pnl == 0.0


def test_only_a_closed_order_may_be_dropped_from_a_cycle():
    """Sent and unacknowledged is in flight, not gone; a missing order is unknown."""

    class Leg:
        def __init__(self, closed, open_):
            self.is_closed, self.is_open = closed, open_

    assert ex.leg_state(Leg(True, False)) == "closed"
    assert ex.leg_state(Leg(False, True)) == "open"
    assert ex.leg_state(Leg(False, False)) == "inflight"
    assert ex.leg_state(None) == "unknown"


def test_the_latency_gate_admits_on_a_round_trip_and_probes_once_without_one():
    """A measured round trip admits at full size; before one, a non-negative feed lag
    admits one probe; a negative lag is clock skew and admits nothing."""
    assert ex.latency_gate(40.0, -5.0) == (40.0, False)
    assert ex.latency_gate(None, 12.0) == (12.0, True)
    assert ex.latency_gate(None, -0.5) == (None, False)
    assert ex.latency_gate(None, None) == (None, False)
