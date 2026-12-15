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
