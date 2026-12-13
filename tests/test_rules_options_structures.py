"""The four option structures beside `delta_neutral`: gamma scalp, iron condor,
wheel and calendar, each a different exposure.

Each one has a gate that keeps its risk the shape it claims - a premium, a wing,
collateral, a far leg - and a gate that refuses raises nothing; it just does not
trade. So each refusal is asserted with a control that goes through.
"""

from __future__ import annotations

import math
from decimal import Decimal
from statistics import NormalDist

import pytest
from nautilus_trader.model.enums import OptionKind, OrderSide
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from till_infinity.strategies.options._legs import Contract, Leg, breakeven_move, max_loss
from till_infinity.strategies.options.calendar import Calendar, CalendarConfig
from till_infinity.strategies.options.gamma_scalp import GammaScalp, GammaScalpConfig
from till_infinity.strategies.options.iron_condor import IronCondor, IronCondorConfig
from till_infinity.strategies.options.wheel import Wheel, WheelConfig, assignment, plan

NS = 1_000_000_000
DAY = 86_400 * NS
T0 = 1_700_000_000 * NS
SPOT = 37_000.0
VOL = 0.5
STRIKES = range(30_000, 45_000, 1_000)
NEAR = T0 + 30 * DAY
FAR = T0 + 60 * DAY
PERP = InstrumentId.from_str("BTCUSDT-LINEAR.BYBIT")
PAIR = InstrumentId.from_str("BTCUSDT.BYBIT")
N = NormalDist()


def _id(kind, strike, expiry):
    month = "30NOV23" if expiry == NEAR else "30DEC23"
    letter = "C" if kind == OptionKind.CALL else "P"
    return InstrumentId.from_str(f"BTC-{month}-{strike}-{letter}-USDT-OPTION.BYBIT")


def _bs(kind, strike, expiry, now):
    """Price, delta, gamma, vega (per point), theta (per day) - fixture numbers only."""
    t = (expiry - now) / (365 * DAY)
    d1 = (math.log(SPOT / strike) + VOL * VOL / 2 * t) / (VOL * math.sqrt(t))
    d2 = d1 - VOL * math.sqrt(t)
    call = SPOT * N.cdf(d1) - strike * N.cdf(d2)
    price = call if kind == OptionKind.CALL else call - SPOT + strike
    delta = N.cdf(d1) - (0.0 if kind == OptionKind.CALL else 1.0)
    pdf = N.pdf(d1)
    gamma = pdf / (SPOT * VOL * math.sqrt(t))
    return (
        price,
        delta,
        gamma,
        SPOT * pdf * math.sqrt(t) / 100,
        -SPOT * pdf * VOL / (2 * math.sqrt(t)) / 365,
    )


# ------------------------------------------------------------------ arithmetic


def test_breakeven_move_is_where_gamma_pays_theta():
    """Bybit's live 48,000 call (2026-12-13): theta -149.12 a day, gamma 0.00011271,
    so a hedged long breaks even on a daily move of ~1,627, 3.4% of 47,800. No
    gamma is the control: there is no move that pays."""
    assert breakeven_move(-149.12, 0.00011271) == pytest.approx(1626.6, abs=1.0)
    assert breakeven_move(-149.12, 0.0) == math.inf


def _c(kind, strike):
    return Contract(f"{kind.name}{strike}", kind, float(strike), NEAR, "BTC")


def test_condor_loss_is_the_wider_wing_less_the_credit_and_a_missing_wing_is_unbounded():
    """Short 34,000/40,000, long 32,000/42,000 for a 300 credit: the worst
    expiry is past either wing, 2,000 - 300 = 1,700, 5.67x the premium. Drop the
    call wing and the loss has no bound."""
    shorts = [Leg(_c(OptionKind.PUT, 34_000), -1.0), Leg(_c(OptionKind.CALL, 40_000), -1.0)]
    wings = [Leg(_c(OptionKind.PUT, 32_000), 1.0), Leg(_c(OptionKind.CALL, 42_000), 1.0)]
    assert max_loss(shorts + wings, 300.0) == pytest.approx(1_700.0)
    assert max_loss(shorts + wings, 300.0) / 300.0 == pytest.approx(5.667, abs=1e-3)
    assert max_loss(shorts + wings[:1], 300.0) == math.inf


@pytest.mark.parametrize(
    ("coin", "cash", "want"),
    [
        (0.0, 40_000.0, (OptionKind.PUT, 1.0, "secured")),
        (0.0, 30_000.0, (None, 0.0, "uncollateralised")),
        (1.0, 0.0, (OptionKind.CALL, 1.0, "covered")),
        (0.4, 0.0, (OptionKind.CALL, 0.4, "covered")),
    ],
)
def test_the_wheel_sells_a_put_only_against_cash_and_a_call_only_against_coin(coin, cash, want):
    """A 33,000 put needs 33,000 free; 30,000 is refused and 40,000 is the
    control. A call is never larger than the coin held - 0.4 coin sells 0.4 -
    so no row here sells a naked call."""
    assert plan(coin, 0.0, 0.0, cash, 33_000.0, 1.0) == want


def test_the_wheel_holds_one_short_at_a_time():
    assert plan(1.0, 1.0, 0.0, 1e9, 33_000.0, 1.0)[0] is None
    assert plan(0.0, 0.0, 1.0, 1e9, 33_000.0, 1.0)[0] is None


def test_assignment_emulates_delivery_only_in_the_money():
    put, call = _c(OptionKind.PUT, 33_000), _c(OptionKind.CALL, 41_000)
    assert assignment(put, 1.0, 32_000.0) == 1.0
    assert assignment(put, 1.0, 34_000.0) == 0.0
    assert assignment(call, 1.0, 42_000.0) == -1.0
    assert assignment(call, 1.0, 40_000.0) == 0.0


# ------------------------------------------------------------------ the engine


def _instruments():
    from nautilus_trader.model.currencies import BTC, USDT
    from nautilus_trader.model.identifiers import Symbol
    from nautilus_trader.model.instruments import CryptoOption, CryptoPerpetual, CurrencyPair
    from nautilus_trader.model.objects import Price, Quantity

    common = {
        "margin_init": Decimal("0.1"),
        "margin_maint": Decimal("0.05"),
        "maker_fee": Decimal("0.0002"),
    }
    tick, lot = Price.from_str("0.1"), Quantity.from_str("0.001")
    perp = CryptoPerpetual(
        PERP, Symbol("BTCUSDT"), BTC, USDT, USDT, False, 1, 3, tick, lot, T0, T0,
        min_quantity=lot, taker_fee=Decimal("0.00055"), **common,
    )  # fmt: skip
    pair = CurrencyPair(
        PAIR, Symbol("BTCUSDT"), BTC, USDT, 1, 3, tick, lot, T0, T0,
        min_quantity=lot, taker_fee=Decimal("0.001"), **common,
    )  # fmt: skip
    out = [perp, pair]
    for expiry in (NEAR, FAR):
        for strike in STRIKES:
            for kind in (OptionKind.CALL, OptionKind.PUT):
                iid = _id(kind, strike, expiry)
                option = CryptoOption(
                    iid, iid.symbol, BTC, USDT, USDT, False, kind, Price.from_int(strike),
                    T0, expiry, 1, 2, tick, Quantity.from_str("0.01"), T0, T0,
                    min_quantity=Quantity.from_str("0.01"), taker_fee=Decimal("0.0003"), **common,
                )  # fmt: skip
                out.append(option)
    return out


def _quote(iid, bid, ask, size, places, ts):
    from nautilus_trader.model.data import QuoteTick
    from nautilus_trader.model.objects import Price, Quantity

    qty = Quantity(size, places)
    return QuoteTick(iid, Price(bid, 1), Price(ask, 1), qty, qty, ts, ts)


def _data(seconds, shift=lambda s: 0.0, expiries=(NEAR, FAR)):
    """Quotes and Black-Scholes greeks a second; `shift(s)` is added to every delta."""
    from nautilus_trader.model.data import OptionGreeks

    out = []
    for s in range(seconds):
        ts = T0 + s * NS
        out.append(_quote(PERP, SPOT, SPOT + 0.1, 50, 3, ts))
        out.append(_quote(PAIR, SPOT, SPOT + 0.1, 50, 3, ts))
        for expiry in expiries:
            for strike in STRIKES:
                for kind in (OptionKind.CALL, OptionKind.PUT):
                    iid = _id(kind, strike, expiry)
                    price, delta, gamma, vega, theta = _bs(kind, strike, expiry, ts)
                    bid = max(0.1, round(price * 0.98, 1))
                    out.append(_quote(iid, bid, round(bid + max(0.2, price * 0.04), 1), 10, 2, ts))
                    reading = OptionGreeks(
                        iid, delta + shift(s), gamma, vega, theta, 0.0,
                        VOL, VOL, VOL, SPOT, None, ts + 1, ts + 1,
                    )  # fmt: skip
                    out.append(reading)
    return out


class _BuysCoin(Strategy):
    """Holds one coin of spot before the wheel looks, as an assigned put would leave it."""

    def on_start(self):
        self.subscribe_quote_ticks(PAIR)
        self.done = False

    def on_quote_tick(self, tick):
        if not self.done:
            self.done = True
            instrument = self.cache.instrument(PAIR)
            self.submit_order(
                self.order_factory.market(PAIR, OrderSide.BUY, instrument.make_qty(1))
            )


def _run(strategy, data, balance=10_000_000, helper=None):
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig, StrategyConfig
    from nautilus_trader.model.currencies import USDT
    from nautilus_trader.model.enums import AccountType, OmsType
    from nautilus_trader.model.identifiers import Venue
    from nautilus_trader.model.objects import Money

    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(log_level="ERROR"))
    )
    engine.add_venue(
        venue=Venue("BYBIT"),
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        base_currency=None,
        starting_balances=[Money(balance, USDT)],
    )
    for instrument in _instruments():
        engine.add_instrument(instrument)
    engine.add_data(data)
    if helper:
        engine.add_strategy(_BuysCoin(StrategyConfig(strategy_id="BUYS-COIN")))
    engine.add_strategy(strategy)
    engine.run()
    held = {
        i.id: float(strategy.portfolio.net_position(i.id))
        for i in _instruments()
        if strategy.portfolio.net_position(i.id)
    }
    orders = list(engine.cache.orders(strategy_id=strategy.id))
    engine.dispose()
    return held, orders


def _scalp(**kw):
    base = {"instrument_id": PERP, "option_family": "BTC", "enter_straddle": True}
    return GammaScalp(GammaScalpConfig(**{**base, "rehedge_delta_band": 0.2, **kw}))


def test_gamma_scalp_buys_the_atm_straddle_and_sells_the_rally():
    """Long gamma: as every delta rises 0.3, the straddle's delta goes +0.6 and
    the hedge must SELL - the opposite sign to `delta_neutral`, which is the
    point of carrying both. Control: no move, no hedge."""
    held, orders = _run(_scalp(), _data(12, shift=lambda s: 0.0 if s < 4 else 0.3))
    atm = (_id(OptionKind.CALL, 37_000, NEAR), _id(OptionKind.PUT, 37_000, NEAR))
    assert held[atm[0]] == 1.0
    assert held[atm[1]] == 1.0
    hedges = [o for o in orders if o.instrument_id == PERP]
    assert hedges
    assert all(o.side == OrderSide.SELL for o in hedges)
    _, still = _run(_scalp(), _data(12))
    assert not [o for o in still if o.instrument_id == PERP]


def _condor(**kw):
    base = {"instrument_id": PERP, "option_family": "BTC", "enter_condor": True}
    return IronCondor(IronCondorConfig(**{**base, **kw}))


def test_a_condor_with_no_wing_beyond_its_short_call_is_refused():
    """A 0.001-delta short call is the chain's top strike, with nothing two
    strikes beyond it to buy. Selling it would be a naked call, so nothing is
    sent at all. The control is the default condor below."""
    strategy = _condor(short_call_delta=0.001)
    held, orders = _run(strategy, _data(4))
    assert orders == []
    assert held == {}
    assert strategy.counts["undefined_risk"] == 1


def test_a_complete_condor_buys_its_wings_before_it_sells():
    """Four legs, wings +1 and shorts -1, and the shorts were sent only after
    both wings were held: every wing order precedes every short order."""
    strategy = _condor()
    held, orders = _run(strategy, _data(4, expiries=(NEAR,)))
    longs = {k for k, v in held.items() if v == 1.0}
    shorts = {k for k, v in held.items() if v == -1.0}
    assert len(longs) == 2
    assert len(shorts) == 2
    first_short = min(i for i, o in enumerate(orders) if o.side == OrderSide.SELL)
    assert all(o.side == OrderSide.BUY for o in orders[:first_short])
    assert strategy.counts["undefined_risk"] == 0


def _wheel(**kw):
    base = {"instrument_id": PAIR, "option_family": "BTC", "enter_wheel": True}
    return Wheel(WheelConfig(**{**base, **kw}))


def test_the_wheel_refuses_a_put_its_cash_cannot_secure():
    """10,000 USDT cannot secure a put struck near 35,000; 10,000,000 can,
    and that control sells exactly one put."""
    strategy = _wheel()
    _, orders = _run(strategy, _data(3), balance=10_000)
    assert orders == []
    assert strategy.counts["uncollateralised"] > 0
    control = _wheel()
    held, sold = _run(control, _data(3))
    assert len(sold) == 1
    assert sold[0].side == OrderSide.SELL
    assert held[sold[0].instrument_id] == -1.0
    assert "P-USDT" in str(sold[0].instrument_id)


def test_the_wheel_sells_a_call_only_once_it_holds_the_coin():
    """With one coin held the wheel sells one call and no put; without it
    (the control above) it sells a put."""
    strategy = _wheel()
    held, sold = _run(strategy, _data(3), helper=True)
    assert held[PAIR] == 1.0
    assert len(sold) == 1
    assert "C-USDT" in str(sold[0].instrument_id)
    assert float(sold[0].quantity) <= held[PAIR]


def _calendar(**kw):
    base = {"instrument_id": PERP, "option_family": "BTC", "enter_calendar": True}
    return Calendar(CalendarConfig(**{**base, **kw}))


def test_a_calendar_buys_the_far_leg_then_sells_the_near_at_the_same_strike():
    strategy = _calendar()
    held, orders = _run(strategy, _data(4))
    assert held == {
        _id(OptionKind.CALL, 37_000, FAR): 1.0,
        _id(OptionKind.CALL, 37_000, NEAR): -1.0,
    }
    assert orders[0].side == OrderSide.BUY
    assert strategy.counts["near_sent"] == 1


def test_a_calendar_with_no_far_expiry_is_refused():
    """No expiry 100 days past the near one: nothing is traded. The control
    is the run above, where a 21-day gap finds the 60-day expiry."""
    strategy = _calendar(min_days_between=100.0)
    held, orders = _run(strategy, _data(4))
    assert orders == []
    assert held == {}
    assert strategy.counts["no_far_expiry"] == 1


@pytest.mark.parametrize(
    ("build", "key"),
    [(_scalp, "capped"), (_condor, "capped"), (_calendar, "capped")],
    ids=["gamma_scalp", "iron_condor", "calendar"],
)
def test_the_position_cap_refuses_a_structure_that_would_pass_it(build, key):
    """One contract a leg against a 0.5 cap: nothing trades. The tests above
    are the controls, at the default cap of 1."""
    strategy = build(max_contracts=Decimal("0.5"))
    held, orders = _run(strategy, _data(4))
    assert orders == []
    assert held == {}
    assert strategy.counts[key] == 1
