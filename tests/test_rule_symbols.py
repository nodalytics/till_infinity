"""`TRADING_SYMBOLS_FOR_<RULE>` takes one rule off some instruments and leaves the rest."""

from __future__ import annotations

from till_infinity.node import desks


def test_one_rule_is_narrowed_and_the_others_keep_the_whole_book(monkeypatch):
    """The operator, 2026-12-15: `bands` and `zones` off Deriv FX and metals, where a 3m
    trade pays about 1R of commission, while `acceleration` keeps every instrument (the control)."""
    monkeypatch.setenv("TRADING_SYMBOLS", "frxEURUSD,frxXAUUSD,cryBTCUSD,R_75")
    monkeypatch.setenv("TRADING_SYMBOLS_FOR_BANDS", "cryBTCUSD, R_75")
    assert desks.symbols_of("bands") == ("cryBTCUSD", "R_75")
    assert desks.symbols_of("acceleration") == ("frxEURUSD", "frxXAUUSD", "cryBTCUSD", "R_75")


def test_a_name_the_book_does_not_carry_is_dropped_not_opened(monkeypatch):
    monkeypatch.setenv("TRADING_SYMBOLS", "frxEURUSD,R_75")
    monkeypatch.setenv("TRADING_SYMBOLS_FOR_BANDS", "R_75,BOOM1000")
    assert desks.symbols_of("bands") == ("R_75",)


def test_a_rule_can_be_narrowed_per_venue(monkeypatch):
    """Measured on the live desk, 2026-12-19: `TRADING_VENUES=DERIV,MT5` built 28
    strategies, every one of them `_DERIV`, because the narrowing key is shared while
    the book is per venue - so MT5's book met a list of Deriv names and kept nothing."""
    monkeypatch.setenv("TRADING_SYMBOLS_MT5", "EURUSD,Volatility 75 Index,Step Index")
    monkeypatch.setenv("TRADING_SYMBOLS_FOR_BANDS", "cryBTCUSD,R_75")
    monkeypatch.setenv("TRADING_SYMBOLS_FOR_BANDS_MT5", "Volatility 75 Index,Step Index")
    assert desks.symbols_of("bands", "MT5") == ("Volatility 75 Index", "Step Index")


def test_the_shared_list_still_applies_where_a_venue_names_none(monkeypatch):
    """The fallback, so an existing single-venue deploy is unchanged by the key existing."""
    monkeypatch.setenv("TRADING_SYMBOLS", "frxEURUSD,cryBTCUSD,R_75")
    monkeypatch.setenv("TRADING_SYMBOLS_FOR_BANDS", "cryBTCUSD,R_75")
    assert desks.symbols_of("bands", "DERIV") == ("cryBTCUSD", "R_75")


def test_a_rule_list_splits_the_way_every_other_list_does(monkeypatch):
    """`EURUSD GBPUSD` is how existing deploys write a list, and this key read it with a
    bare `split(",")` - one name `EURUSD GBPUSD`, matching nothing, so the rule ran on no
    instruments and nothing raised. `utils.env.symbol_names` is the one derivation."""
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD GBPUSD AUDUSD")
    monkeypatch.setenv("TRADING_SYMBOLS_FOR_BANDS", "EURUSD GBPUSD")
    assert desks.symbols_of("bands") == ("EURUSD", "GBPUSD")
