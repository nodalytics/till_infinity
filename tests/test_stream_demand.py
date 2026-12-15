"""What a book costs in the unit a venue meters."""

from till_infinity.node import streams


def test_two_rules_on_one_clock_are_one_stream() -> None:
    """`_bar_handles` is keyed `(instrument_id, seconds)`, so the second subscriber is free."""
    assert len(streams.pairs([("bands", "frxEURUSD", "3m"), ("zones", "frxEURUSD", "3m")])) == 1


def test_two_clocks_on_one_symbol_are_two_streams() -> None:
    assert len(streams.pairs([("bands", "frxEURUSD", "3m"), ("bands", "frxEURUSD", "5m")])) == 2


def test_a_contract_rule_subscribes_no_candles() -> None:
    """`deriv_binary` prices quotes and has no `bar_type`, so it costs no candle stream."""
    assert streams.pairs([("deriv_binary", "frxEURUSD", "1h")]) == set()


def test_the_reserve_counts_a_deployed_symbol_with_no_desks() -> None:
    """The basket subscribes the deployed book, not the surviving desks."""
    assert streams.reserve(("frxEURUSD", "R_75")) == 2


def test_an_empty_book_demands_nothing() -> None:
    assert streams.pairs([]) == set()
    assert streams.reserve(()) == 0


def test_an_unmetered_venue_reports_zero_capacity() -> None:
    assert streams.capacity("MT5") == 0


def test_a_venue_capacity_follows_its_kind() -> None:
    """Two venues of one kind each hold their own connection, so each gets the row's number."""
    assert streams.capacity("DERIV") == 180


def test_a_fixed_payout_contract_is_polled_and_costs_no_slot(monkeypatch) -> None:
    monkeypatch.setenv("TRADING_DERIV_CONTRACTS", "R_75:CALL:5m")
    assert streams.proposals("DERIV") == 0


def test_a_multiplier_contract_is_subscribed_and_costs_a_slot(monkeypatch) -> None:
    """`_subscribe_proposals` subscribes anything that is not fixed-payout, and a
    multiplier is not. Counting every contract instead would over-reserve by the 54
    polled ones and clip a third of the candle book; counting none under-reserves the
    day a multiplier is deployed, which is the overrun this budget exists to prevent."""
    monkeypatch.setenv("TRADING_DERIV_CONTRACTS", "R_75:MULTUP:x100")
    assert streams.proposals("DERIV") == 1


def test_an_unmetered_venue_has_no_proposals(monkeypatch) -> None:
    monkeypatch.setenv("TRADING_DERIV_CONTRACTS", "R_75:MULTUP:x100")
    assert streams.proposals("MT5") == 0
