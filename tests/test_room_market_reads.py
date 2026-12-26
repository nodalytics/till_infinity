"""`room`'s market reads against what the venue actually lists.

Binance spot lists USDT coins whose symbols are Chinese, liquid enough to count
in the mood; a read that cannot carry one in its URL fails every tick.
"""

from __future__ import annotations

import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import ClassVar

import pytest

from till_infinity.risk.room import actors, market

CHINESE = "币安人生USDT"


class _Venue(BaseHTTPRequestHandler):
    """Answers the 7-day ticker with every asked coin up 1 -> 2, and records the raw path."""

    seen: ClassVar[list[str]] = []

    def do_GET(self) -> None:
        _Venue.seen.append(self.path)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        rows = [
            {"symbol": s, "openPrice": "1", "lastPrice": "2"}
            for s in json.loads(query["symbols"][0])
        ]
        body = json.dumps(rows).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args) -> None:
        pass


@pytest.fixture
def venue():
    server = HTTPServer(("127.0.0.1", 0), _Venue)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _Venue.seen = []
    yield actors.http_get(f"http://127.0.0.1:{server.server_port}")
    server.shutdown()
    server.server_close()


def liquid(*symbols: str) -> list[market.Pair]:
    return [market.Pair(s, s.removesuffix("USDT"), "USDT", True, 1e6) for s in symbols]


class TestHttpGet:
    def test_a_chinese_symbol_reaches_the_venue_and_is_counted(self, venue) -> None:
        """Without escaping, urllib raises 'ascii' codec can't encode and the mood is never read."""
        assert market.binance_mood(venue, liquid("ZKPUSDT", CHINESE)) == 1.0
        (path,) = _Venue.seen
        assert path.isascii()
        assert CHINESE in urllib.parse.unquote(path)

    def test_control_an_ascii_read_goes_out_byte_for_byte(self, venue) -> None:
        """The escaping must leave `[`, `"` and `,` alone: the venue has always read them raw."""
        assert market.binance_mood(venue, liquid("ZKPUSDT", "ARBUSDT")) == 1.0
        sent = '/api/v3/ticker?windowSize=7d&type=MINI&symbols=["ZKPUSDT","ARBUSDT"]'
        assert _Venue.seen == [sent]


def venue_refusing(bad: str):
    """Binance answers 400 for a whole batch naming one symbol it does not know."""
    calls: list[str] = []

    def get(path: str):
        calls.append(path)
        if f'"{bad}"' in path:
            raise OSError("HTTP Error 400: Invalid symbol.")
        asked = path.split("symbols=[", 1)[1].rstrip("]").split(",")
        return [{"openPrice": "1", "lastPrice": "2" if s == '"RISEUSDT"' else "0.5"} for s in asked]

    return get, calls


class TestOneBadSymbol:
    def test_a_refused_coin_is_left_out_and_the_rest_still_read(self) -> None:
        get, calls = venue_refusing("GONEUSDT")
        assert market.binance_mood(get, liquid("RISEUSDT", "GONEUSDT", "FALLUSDT")) == 0.5
        assert len(calls) == 4

    def test_control_without_the_bad_coin_it_is_one_request_and_the_same_mood(self) -> None:
        get, calls = venue_refusing("GONEUSDT")
        assert market.binance_mood(get, liquid("RISEUSDT", "FALLUSDT")) == 0.5
        assert len(calls) == 1

    def test_when_every_coin_is_refused_the_read_fails_rather_than_reading_none(self) -> None:
        """A None mood reads as an empty market; a venue refusing everything is a fault."""
        get, _ = venue_refusing("GONEUSDT")
        with pytest.raises(OSError, match="Invalid symbol"):
            market.binance_mood(get, liquid("GONEUSDT"))


def test_pegged_and_wrapped_tokens_are_out_of_the_pool_and_the_mood():
    """Room's own stable list missed FRAX, USDS, RWUSD and gold's XAUT, so a token that
    cannot move sat in its scanned pool and counted in the mood. A coin is the control."""
    from till_infinity.risk.room import market

    for base in ("FRAX", "USDS", "RWUSD", "XAUT", "WBTC", "STETH"):
        assert not market.tradable(base, "USDT", True), base
        assert not market.screened(f"{base}USDT", base, "USDT", True, 1e6), base
    assert market.tradable("TAO", "USDT", True)
    assert market.screened("TAOUSDT", "TAO", "USDT", True, 1e6)
