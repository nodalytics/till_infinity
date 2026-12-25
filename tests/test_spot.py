"""Spot venues: a short is declined, the stop is held by the node, the size is what the cash buys.

A short sent to a spot venue sells a coin the account happens to hold - a demo account
holds several - so the refusal has to be ours and not the venue's. Binance spot refuses
`STOP_MARKET` outright, so a stop the venue is asked to hold leaves the long naked.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.config import LoggingConfig
from nautilus_trader.model.currencies import BTC, USD, USDT
from nautilus_trader.model.data import BarType, QuoteTick
from nautilus_trader.model.enums import AccountType, OmsType, OrderSide, OrderStatus, OrderType
from nautilus_trader.model.objects import Money, Quantity
from nautilus_trader.test_kit.providers import TestInstrumentProvider

from till_infinity.strategies import _record
from till_infinity.strategies._exit import advance
from till_infinity.strategies.bands import Bands, BandsConfig
from till_infinity.strategies.nfi.nfi_v2 import NfiV2, NfiV2Config

#: The tick the probe acts on; the ones before it give the cache a quote.
AT = 3


def _ticks(instrument, mids: list[float]) -> list[QuoteTick]:
    return [
        QuoteTick(
            instrument.id,
            instrument.make_price(mid),
            instrument.make_price(mid + 1.0),
            instrument.make_qty(100),
            instrument.make_qty(100),
            (i + 1) * 1_000_000_000,
            (i + 1) * 1_000_000_000,
        )
        for i, mid in enumerate(mids)
    ]


def _engine(instrument, account: AccountType, usdt: float) -> BacktestEngine:
    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
    )
    engine.add_venue(
        venue=instrument.id.venue,
        # Both spot clients are NETTING; MT5 and Binance's perps are HEDGING.
        oms_type=OmsType.NETTING if account == AccountType.CASH else OmsType.HEDGING,
        account_type=account,
        base_currency=None,
        # A spot account that already holds the coin, as a demo account does: a short
        # here is not refused for want of BTC. USD on margin, which off spot sizing reads.
        starting_balances=[Money(usdt, USDT), Money(10, BTC)]
        if account == AccountType.CASH
        else [Money(usdt, USDT), Money(usdt, USD)],
    )
    engine.add_instrument(instrument)
    return engine


class BandsProbe(Bands):
    """`bands` entering through its own `_enter` on a chosen tick, then trailing per tick."""

    def __init__(self, config: BandsConfig, side: int, atr: float, close_at: int = 0) -> None:
        super().__init__(config)
        self.probe_side, self.probe_atr, self.close_at = side, atr, close_at
        self.seen = 0
        self.stop_seen: list = []

    def on_start(self) -> None:
        super().on_start()
        self.subscribe_quote_ticks(self.config.instrument_id)

    def on_quote_tick(self, tick: QuoteTick) -> None:
        self.seen += 1
        mid = (float(tick.bid_price) + float(tick.ask_price)) / 2.0
        if self.seen == AT:
            self._enter(self.probe_side, mid, self.probe_atr)
            order = self.cache.order(self._trailing.order_id) if self._trailing.live else None
            self.stop_seen.append(order.is_emulated if order else None)
            return
        if self.seen == self.close_at:
            self.close_all_positions(self.config.instrument_id)
            return
        advance(self, self._trailing, mid)


def _bands(instrument, account, side, mids, *, usdt=1_000_000.0, atr=100.0, close_at=0):
    engine = _engine(instrument, account, usdt)
    engine.add_data(_ticks(instrument, mids))
    bar_type = BarType.from_str(f"{instrument.id}-1-MINUTE-LAST-EXTERNAL")
    probe = BandsProbe(
        BandsConfig(instrument_id=instrument.id, bar_type=bar_type, warm_bars=0, knn=False),
        side,
        atr,
        close_at,
    )
    engine.add_strategy(probe)
    engine.run()
    return engine, probe


def _filled(engine, side: OrderSide) -> list:
    return [o for o in engine.cache.orders() if o.side == side and o.status == OrderStatus.FILLED]


SPOT = TestInstrumentProvider.btcusdt_binance()
PERP = TestInstrumentProvider.btcusdt_perp_binance()
FLAT = [10_000.0] * 6


class TestSpotIsLongOnly:
    def test_a_short_on_spot_is_refused_recorded_and_never_submitted(self, monkeypatch) -> None:
        """Without the refusal the sell reaches the venue and sells the BTC the account holds."""
        noted: list[dict] = []
        monkeypatch.setattr(_record, "refusal", lambda strategy, **kw: noted.append(kw))
        engine, _ = _bands(SPOT, AccountType.CASH, -1, FLAT)
        assert engine.cache.orders() == []
        assert noted == [{"rule": "", "why": "spot_long_only", "side": -1}]

    def test_a_long_on_spot_is_submitted_and_filled(self) -> None:
        """The control: the gate passes a buy, so the refusal above is about the side."""
        engine, _ = _bands(SPOT, AccountType.CASH, 1, FLAT)
        assert len(_filled(engine, OrderSide.BUY)) == 1
        assert engine.cache.positions_open(instrument_id=SPOT.id)

    def test_a_short_on_a_perpetual_still_goes_through(self) -> None:
        """The control on the key: a perpetual on a margin account is shortable."""
        engine, _ = _bands(PERP, AccountType.MARGIN, -1, FLAT)
        sells = _filled(engine, OrderSide.SELL)
        assert len(sells) == 1, [str(o) for o in engine.cache.orders()]

    def test_a_pair_on_a_margin_account_is_not_spot(self) -> None:
        """MT5 and Deriv list FX as `CurrencyPair` on margin accounts; their shorts must pass."""
        engine, _ = _bands(SPOT, AccountType.MARGIN, -1, FLAT)
        sells = _filled(engine, OrderSide.SELL)
        assert len(sells) == 1


class TestTheNodeHoldsTheSpotStop:
    def test_the_stop_is_emulated_and_sells_at_market_when_the_bid_crosses(self) -> None:
        """Entry 10,000.5 with a 3 x 100 stop at 9,700.5; the bid reaches 9,650 on tick 5."""
        mids = [10_000.0, 10_000.0, 10_000.0, 9_900.0, 9_650.0, 9_600.0]
        engine, probe = _bands(SPOT, AccountType.CASH, 1, mids)
        assert probe.stop_seen == [True]
        exits = [o for o in engine.cache.orders() if o.side == OrderSide.SELL]
        assert len(exits) == 1
        (stop,) = exits
        assert stop.order_type == OrderType.MARKET, str(stop)
        assert stop.status == OrderStatus.FILLED, str(stop)
        assert float(stop.avg_px) == pytest.approx(9_650.0)
        assert engine.cache.positions_closed(instrument_id=SPOT.id)

    def test_a_perpetual_stop_is_left_to_the_venue(self) -> None:
        """The control: off spot nothing is emulated, so MT5 and the perps are unchanged."""
        _, probe = _bands(PERP, AccountType.MARGIN, 1, FLAT)
        assert probe.stop_seen == [False]

    def test_an_emulated_stop_trails(self) -> None:
        """`is_open` is False for an emulated order; read as gone, the trail never moves it."""
        mids = [10_000.0, 10_000.0, 10_000.0, 10_200.0, 10_400.0]
        engine, probe = _bands(SPOT, AccountType.CASH, 1, mids)
        stop = engine.cache.order(probe._trailing.order_id)
        assert stop is not None
        assert stop.is_emulated
        # 10,400.5 less the 300 trail distance.
        assert float(stop.trigger_price) == pytest.approx(10_100.5)

    def test_a_stop_left_after_the_close_is_cancelled(self) -> None:
        """A closed long's emulated stop would otherwise sell the next long under the same id."""
        mids = [10_000.0, 10_000.0, 10_000.0, 10_000.0, 10_000.0, 10_000.0]
        engine, _ = _bands(SPOT, AccountType.CASH, 1, mids, close_at=4)
        stops = [o for o in engine.cache.orders() if o.order_type == OrderType.STOP_MARKET]
        assert [o.is_canceled for o in stops] == [True]


class NfiProbe(NfiV2):
    """NFI V2 entering through its own `_enter` on a chosen tick."""

    def on_start(self) -> None:
        super().on_start()
        self.subscribe_quote_ticks(self.config.instrument_id)
        self.seen = 0

    def on_quote_tick(self, tick: QuoteTick) -> None:
        self.seen += 1
        if self.seen == AT:
            self._enter(float(tick.ask_price), {"e1": True})


def _nfi_entry(usdt: float, size: str | None) -> Quantity:
    """The first buy; `size` None leaves the rule on its default share of equity."""
    engine = _engine(SPOT, AccountType.CASH, usdt)
    engine.add_data(_ticks(SPOT, FLAT))
    bar_type = BarType.from_str(f"{SPOT.id}-5-MINUTE-LAST-EXTERNAL")
    flat = {} if size is None else {"trade_size": Decimal(size), "risk": 0.0}
    engine.add_strategy(NfiProbe(NfiV2Config(instrument_id=SPOT.id, bar_type=bar_type, **flat)))
    engine.run()
    # The first buy: `on_stop` sells the holding when the run ends.
    return next(o for o in engine.cache.orders() if o.side == OrderSide.BUY).quantity


class TestSpotSizeIsWhatTheCashBuys:
    def test_the_size_is_cut_to_a_tenth_of_the_free_quote_balance(self) -> None:
        """0.5 BTC at a 10,001 ask is 5,000 USDT against 1,000 free: 100 / (10,001 x 1.001)
        is 0.009989, floored to the 0.001 BTC whose 0.1% fee is a whole 0.000001 lot."""
        assert _nfi_entry(1_000.0, "0.5") == Quantity.from_str("0.009000")

    def test_the_share_is_configurable_and_one_spends_the_whole_balance(self, monkeypatch) -> None:
        """`TRADING_SPOT_MAX_ENTRY_SHARE=1` is the old ceiling: 1,000 / (10,001 x 1.001)."""
        monkeypatch.setenv("TRADING_SPOT_MAX_ENTRY_SHARE", "1")
        assert _nfi_entry(1_000.0, "0.5") == Quantity.from_str("0.099000")

    def test_an_ample_balance_leaves_the_size_alone(self) -> None:
        """The control: the cap is a ceiling, not a resize."""
        assert _nfi_entry(1_000_000.0, "0.5") == Quantity.from_str("0.500000")

    def test_nothing_is_sent_when_the_cash_buys_less_than_the_minimum(self) -> None:
        """A cut below the venue's minimum is a refusal, not an order the venue rejects."""
        engine = _engine(SPOT, AccountType.CASH, 0.001)
        engine.add_data(_ticks(SPOT, FLAT))
        bar_type = BarType.from_str(f"{SPOT.id}-5-MINUTE-LAST-EXTERNAL")
        probe = NfiProbe(
            NfiV2Config(
                instrument_id=SPOT.id, bar_type=bar_type, trade_size=Decimal("0.5"), risk=0.0
            )
        )
        engine.add_strategy(probe)
        engine.run()
        assert engine.cache.orders() == []
        assert probe.counts["unsized"] == 1


class TestAnNfiEntryIsATenthOfTheAccount:
    """A flat size of one coin on spot spent the whole free balance on the first entry."""

    def test_the_default_entry_buys_a_tenth_of_equity(self) -> None:
        """10,000 USDT at a 10,001 ask: about 1,000 USDT of coin, not the balance."""
        notional = _nfi_entry(10_000.0, None).as_double() * 10_001
        assert 990 <= notional <= 1_000

    def test_a_flat_size_is_still_honoured_when_asked_for(self) -> None:
        """The control: `risk` 0 keeps the flat `trade_size` path working."""
        assert _nfi_entry(1_000_000.0, "0.5") == Quantity.from_str("0.500000")


class TestTheSpotBookIsNameable:
    """`bands` and the NFI legs built by the node for a spot venue, from settings alone."""

    def _built(self, monkeypatch) -> list[tuple[str, str, str]]:
        from till_infinity.node import desks

        for name in list(__import__("os").environ):
            if name.startswith("TRADING_"):
                monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("TRADING_VENUES", "BINANCE_SPOT")
        monkeypatch.setenv("TRADING_VENUE_KIND_BINANCE_SPOT", "binance")
        monkeypatch.setenv("TRADING_SYMBOLS_BINANCE_SPOT", "BTCUSDT,ETHUSDT")
        monkeypatch.setenv("TRADING_STRATEGIES", "bands,nfi_v2,nfi_v3,nfi_v6")
        monkeypatch.setenv("TRADING_SYMBOLS_FOR_BANDS_BINANCE_SPOT", "BTCUSDT")
        built, dropped = desks.build("BINANCE_SPOT")
        assert dropped == []
        return [
            (type(s).__name__, str(s.config.instrument_id), str(s.config.bar_type.spec))
            for s in built
        ]

    def test_the_nfi_legs_are_built_on_the_five_minute_bars_they_require(self, monkeypatch) -> None:
        """On the 15m default every NFI desk refuses its bar in `on_start` and stops."""
        nfi = [row for row in self._built(monkeypatch) if row[0].startswith("Nfi")]
        assert len(nfi) == 6
        assert {spec for *_, spec in nfi} == {"5-MINUTE-LAST"}

    def test_bands_is_narrowed_per_venue_and_keeps_its_own_clocks(self, monkeypatch) -> None:
        bands = [row for row in self._built(monkeypatch) if row[0] == "Bands"]
        assert bands == [
            ("Bands", "BTCUSDT.BINANCE_SPOT", "3-MINUTE-LAST"),
            ("Bands", "BTCUSDT.BINANCE_SPOT", "5-MINUTE-LAST"),
        ]
