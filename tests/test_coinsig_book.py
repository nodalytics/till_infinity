"""`coinsig`'s book accounting: every position marked at its own price, pending entries counted
as exposure, and closed losses kept by the halt rather than read back from the cache."""

from __future__ import annotations

from types import SimpleNamespace

from _coinsig_kit import broken, ranged, run
from nautilus_trader.model.data import BarType
from nautilus_trader.model.identifiers import InstrumentId

from till_infinity.risk.coinsig.halt import BookHalt, Limits
from till_infinity.strategies.coinsig.coinsig import HALT_KEY, book_marks, working_notional

SPEC = BarType.from_str("BTCUSDT.BINANCE-1-HOUR-LAST-EXTERNAL")
ETH = InstrumentId.from_str("ETHUSDT.BINANCE")
SOL = InstrumentId.from_str("SOLUSDT.BINANCE")


class Instrument:
    def __init__(self, name: str) -> None:
        self.name, self.priced = name, []

    def make_price(self, px: float) -> float:
        self.priced.append(px)
        return px


class Cache:
    def __init__(self, positions=(), orders=(), quotes=None) -> None:
        self.positions, self.orders, self.quotes = list(positions), list(orders), quotes or {}
        self.instruments: dict[str, Instrument] = {}

    def positions_open(self):
        return self.positions

    def orders_open(self):
        return self.orders

    def quote_tick(self, iid):
        q = self.quotes.get(str(iid))
        return None if q is None else SimpleNamespace(bid_price=q - 1, ask_price=q + 1)

    def trade_tick(self, iid):
        return None

    def bar(self, bar_type):
        return None

    def instrument(self, iid):
        return self.instruments.setdefault(str(iid), Instrument(str(iid)))


def held(iid: str, qty: float, avg: float, owner: str = "Coinsig-001"):
    return SimpleNamespace(
        instrument_id=iid, strategy_id=owner, quantity=qty, avg_px_open=avg,
        unrealized_pnl=lambda px: qty * (px - avg),
    )  # fmt: skip


def test_a_position_on_another_coin_is_marked_at_that_coins_price():
    """Marked at its own entry it reads a floating loss of 0 however far it has fallen, and the
    book's day-loss and drawdown trips never see it. Control: another book's position is not
    counted, and the price is made by the position's own instrument."""
    cache = Cache(
        [held(ETH, 1.0, 2000.0), held(ETH, 5.0, 2000.0, owner="Room-001")],
        quotes={str(ETH): 1800.0},
    )
    floating, notional, unmarked = book_marks(cache, "Coinsig-", SPEC)
    assert floating == -200.0
    assert notional == 1800.0
    assert unmarked == []
    assert cache.instruments[str(ETH)].priced == [1800.0]


def test_a_position_with_no_price_is_reported_not_read_as_flat():
    cache = Cache([held(ETH, 1.0, 2000.0)])
    floating, _, unmarked = book_marks(cache, "Coinsig-", SPEC)
    assert unmarked == [str(ETH)]
    assert floating == 0.0


def test_an_unfilled_entry_counts_toward_exposure_and_a_stop_does_not():
    """A limit at its own price, a market order at its coin's quote. Control: the reduce-only
    stop protecting a held position adds nothing, and a market order with no price is named."""

    def order(owner, iid, price, qty, reduce=False):
        return SimpleNamespace(
            is_reduce_only=reduce, strategy_id=owner, instrument_id=iid, price=price, leaves_qty=qty
        )

    orders = [
        order("Coinsig-002", ETH, 1500.0, 2.0),
        order("Coinsig-003", ETH, None, 1.0),
        order("Coinsig-001", ETH, 1000.0, 9.0, reduce=True),
        order("Coinsig-004", SOL, None, 1.0),
    ]
    total, unmarked = working_notional(
        Cache(orders=orders, quotes={str(ETH): 1800.0}), "Coinsig-", SPEC
    )
    assert total == 3000.0 + 1800.0
    assert unmarked == [str(SOL)]


def test_an_entry_that_would_carry_the_book_past_its_exposure_cap_is_refused():
    """The cap was checked only on the next bar's open positions, after the fill. 0.01 BTC at
    103 is 1.03 of notional; control: the same entry under a cap of 500 goes."""
    _, rule = run(broken(1), capital=1.0, exposure=1.0, day_loss=0, drawdown=0)
    assert rule.counts["exposure"] == 1
    assert rule.counts["entries"] == 0
    _, ok = run(broken(1), capital=500.0, exposure=1.0)
    assert ok.counts["exposure"] == 0
    assert ok.counts["entries"] == 1


def loser_then_reopen() -> list[tuple[float, ...]]:
    """A break to 103 stopped at 7% below, a 72-hour range at 95, then a break to 98 that stays."""
    rows = ranged(100)
    rows.append((100.0, 103.1, 99.9, 103.0, 10.0))
    rows.append((103.0, 103.2, 94.0, 95.0, 10.0))
    rows += ranged(80, mid=95.0)
    rows.append((95.0, 98.1, 94.9, 98.0, 10.0))
    rows += [(98.0, 98.2, 97.8, 98.0, 10.0)] * 5
    return rows


def test_a_closed_loser_stays_in_the_book_after_the_coin_reopens():
    """The halt keeps realised P&L itself. Control: a single entry that is never stopped leaves
    realised at 0, so the loss read here is the stop and not a fee or a mark."""
    e, rule = run(loser_then_reopen())
    assert rule.counts["entries"] == 2
    assert len(e.cache.positions_open()) == 1
    h = BookHalt(Limits())
    h.restore(e.cache.get(HALT_KEY))
    assert h.realised < -0.07
    assert h.run == 1
    e2, _ = run(broken(1))
    quiet = BookHalt(Limits())
    quiet.restore(e2.cache.get(HALT_KEY))
    assert quiet.realised == 0.0
