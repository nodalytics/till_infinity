"""Backfilling the catalogue from a venue, without touching a venue.

Every test here is offline. The fetch itself was verified by hand against
Bybit's public endpoint - 6 daily bars of `BTCUSDT-LINEAR`, read back through
`ParquetDataCatalog` as a `CryptoPerpetual` with the exchange's own precisions
and a non-zero volume - and that is not repeated in the suite: a test that
needs the internet fails on a train and tells you nothing about this code.

What is testable without a venue is everything that decides *whether* and
*what* to fetch, which is where the mistakes live: a client resolved to the
wrong market, a timestamp in the wrong unit, a span that reads backwards, and a
catalogue written twice.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from till_infinity.node.data import history


class TestResolvingAHistoryClient:
    def test_every_client_is_read_off_the_installed_package(self):
        """Not a written list: a version bump that adds a venue needs no edit,
        and one that removes a venue cannot leave a stale name behind."""
        found = history.clients()

        assert "bybit" in found
        assert "binance" in found, "its client is not in pyo3, so it is named separately"
        assert "httpclient" not in found, "the base class is not a venue"
        assert not any("raw" in name for name in found), "raw clients return undecoded payloads"

    @pytest.mark.parametrize(
        ("kind", "expected"),
        [
            ("bybit", "BybitHttpClient"),
            ("okx", "OKXHttpClient"),
            ("bitmex", "BitmexHttpClient"),
            ("deribit", "DeribitHttpClient"),
            ("hyperliquid", "HyperliquidHttpClient"),
            ("dydx", "DydxHttpClient"),
            ("kraken_spot", "KrakenSpotHttpClient"),
            ("kraken_futures", "KrakenFuturesHttpClient"),
        ],
    )
    def test_a_kind_resolves_to_its_client(self, kind, expected):
        """`okx` is `OKX` and `kraken_spot` is `KrakenSpot`, so a plain prefix
        match is not enough and the two spellings are pinned here."""
        assert history.client(kind).__name__ == expected

    def test_an_ambiguous_kind_is_refused_rather_than_picked(self):
        """Kraken serves a spot and a futures market under different symbols.
        Picking one would quietly fetch the wrong book."""
        with pytest.raises(ValueError, match="more than one history client"):
            history.client("kraken")

    def test_a_kind_with_no_client_says_so_and_lists_what_there_is(self):
        """MT5 has a client of ours and no history client, which is a
        different state from having no client at all - the message
        distinguishes them."""
        with pytest.raises(ValueError, match="no history client"):
            history.client("mt5")

        with pytest.raises(ValueError, match=r"venues/_resolve\.py"):
            history.client("mt5")


class TestReadingATimestamp:
    """Three units name one instant here and getting them crossed is silent.

    The pyo3 clients take a `datetime`, Binance's client takes milliseconds,
    and the bars come back in nanoseconds. Nanoseconds is what is held
    internally because it is the only one of the three that cannot truncate.
    """

    def test_an_iso_date_is_read_as_utc(self):
        assert (
            history._stamp("2026-11-01")
            == int(dt.datetime(2026, 11, 1, tzinfo=dt.UTC).timestamp()) * history.NANOS
        )

    def test_a_naive_datetime_is_utc_rather_than_local(self):
        """A local reading would move every bar by the operator's offset, and
        the desk's other timestamps are all UTC."""
        naive = history._stamp(dt.datetime(2026, 11, 1))
        aware = history._stamp(dt.datetime(2026, 11, 1, tzinfo=dt.UTC))

        assert naive == aware

    def test_seconds_are_scaled_and_nanoseconds_are_left_alone(self):
        """Every other timestamp on this desk is in seconds - the price store's
        `ts`, the journal's - so a caller passing one would otherwise ask for
        1970 and get an empty answer with no error."""
        assert history._stamp(1_762_000_000) == 1_762_000_000 * history.NANOS
        assert history._stamp(1_762_000_000_000_000_000) == 1_762_000_000_000_000_000

    def test_the_pyo3_clients_get_an_aware_datetime(self):
        when = history._when(1_762_000_000 * history.NANOS)

        assert when.tzinfo is not None
        assert when.year == 2025


class TestRefusingBeforeItAsksAVenueForAnything:
    def test_an_interval_it_cannot_write_is_named_with_the_ones_it_can(self):
        with pytest.raises(ValueError, match="1m, 5m, 15m, 1h, 4h, 1d"):
            history.write(
                ("BTCUSDT",), venue="BYBIT", start="2026-11-01", end="2026-12-01", interval="3m"
            )

    def test_a_backwards_span_is_refused(self):
        """An empty span would write an empty catalogue that looks filled."""
        with pytest.raises(ValueError, match="is not before end"):
            history.write(("BTCUSDT",), venue="BYBIT", start="2026-12-01", end="2026-11-01")

    def test_an_equal_span_is_refused_too(self):
        with pytest.raises(ValueError, match="is not before end"):
            history.write(("BTCUSDT",), venue="BYBIT", start="2026-11-01", end="2026-11-01")

    def test_a_catalogue_that_already_holds_the_bar_type_is_refused_early(self, tmp_path: Path):
        """**Before the fetch**, so a refusal costs no request.

        This is not what stops bars being doubled - the catalogue is safe by
        construction, and an overlapping write is refused by Nautilus itself.
        It is here so the refusal is readable and arrives before a download,
        rather than being two nanosecond integers after one.
        """
        from nautilus_trader.model.data import Bar, BarType
        from nautilus_trader.model.objects import Price, Quantity
        from nautilus_trader.persistence.catalog import ParquetDataCatalog
        from nautilus_trader.test_kit.providers import TestInstrumentProvider

        instrument = TestInstrumentProvider.btcusdt_binance()
        bar_type = BarType.from_str(f"{instrument.id}-1-DAY-LAST-EXTERNAL")
        book = ParquetDataCatalog(str(tmp_path))
        book.write_data([instrument])
        book.write_data(
            [
                Bar(
                    bar_type=bar_type,
                    open=Price.from_str("100.00"),
                    high=Price.from_str("101.00"),
                    low=Price.from_str("99.00"),
                    close=Price.from_str("100.50"),
                    volume=Quantity.from_str("1.000000"),
                    ts_event=1_762_000_000 * history.NANOS,
                    ts_init=1_762_000_000 * history.NANOS,
                )
            ]
        )

        with pytest.raises(FileExistsError, match="extend=True"):
            history.write(
                ("BTCUSDT",),
                venue="BINANCE",
                start="2026-11-01",
                end="2026-12-01",
                interval="1d",
                path=tmp_path,
            )


def test_the_intervals_match_the_other_writer():
    """Two modules fill this catalogue and a feed written by either must read
    the same, so a bar type cannot depend on which one wrote it."""
    from till_infinity.node.data import corpus

    shared = set(history.SPECS) & set(corpus.SPECS)
    assert shared, "the two writers share no interval at all"
    for name in sorted(shared):
        assert history.SPECS[name] == corpus.SPECS[name], name


def test_every_interval_has_a_binance_spelling():
    """Binance's client takes its own interval enum, so a spec with no
    spelling would raise a `KeyError` deep in a fetch rather than here."""
    for spec in history.SPECS.values():
        assert spec in history._KLINES, spec
