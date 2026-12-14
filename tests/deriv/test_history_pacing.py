"""History requests are paced, and one lost to a dropped socket is asked again.

On the live node a start with 55 desks sent ~110 `ticks_history` requests at once; Deriv
dropped the socket, all of them were lost, and no desk warmed. Run on a real node against
the local Deriv.
"""

from __future__ import annotations

import asyncio
import datetime as dt

from till_infinity.venues.deriv import data as deriv_data

from .fake_server import until
from .test_node_e2e import BAR_TYPE, T0, Recorder, _drive

CANDLES = [
    {"epoch": T0 - 60 * i, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5}
    for i in range(60, 0, -1)
]


def _ask(probe, n: int) -> list:
    got: list = []
    start = dt.datetime.fromtimestamp(T0 - 3600, tz=dt.UTC)
    for _ in range(n):
        probe.request_bars(BAR_TYPE, start, limit=50, callback=got.append)
    return got


def _history(server) -> list:
    return [r for r in server.requests("ticks_history") if "start" in r]


def test_no_more_than_a_few_history_requests_are_in_flight(monkeypatch):
    """Ten asked at once with Deriv silent: four reach it, the rest wait their turn. The
    control is the limit itself - raised to ten, all ten go out."""
    monkeypatch.setattr(deriv_data, "HISTORY_TIMEOUT_SECS", 30.0)
    seen = {}

    for limit in (4, 10):
        monkeypatch.setattr(deriv_data, "HISTORY_IN_FLIGHT", limit)

        def setup(server):
            live = server._replies["ticks_history"]
            server.on(
                "ticks_history",
                lambda r: None if "start" in r else (live(r) if callable(live) else live),
            )

        async def body(node, probe, server, issued, limit=limit) -> None:
            await until(lambda: probe.is_running, timeout=15.0)
            _ask(probe, 10)
            await until(lambda: len(_history(server)) >= limit, timeout=10.0)
            await asyncio.sleep(1.0)
            seen[limit] = len(_history(server))

        _drive(body, strategy=Recorder(buy=False), setup=setup)

    assert seen == {4: 4, 10: 10}


def test_a_request_lost_to_the_socket_is_asked_again_and_answered(monkeypatch):
    """Deriv says nothing to the first ask, as when the socket drops under it; the client
    asks again and the bars arrive. With one attempt (the control) they never do."""
    monkeypatch.setattr(deriv_data, "HISTORY_TIMEOUT_SECS", 1.0)
    outcome = {}

    for attempts in (3, 1):
        monkeypatch.setattr(deriv_data, "HISTORY_ATTEMPTS", attempts)
        asked = []

        def setup(server, asked=asked):
            live = server._replies["ticks_history"]

            def reply(r):
                if "start" not in r:
                    return live(r) if callable(live) else live
                asked.append(r)
                return None if len(asked) == 1 else {"candles": CANDLES}

            server.on("ticks_history", reply)

        async def body(node, probe, server, issued, attempts=attempts) -> None:
            await until(lambda: probe.is_running, timeout=15.0)
            got = _ask(probe, 1)
            await asyncio.sleep(4.0)
            outcome[attempts] = (len(_history(server)), len(got))

        _drive(body, strategy=Recorder(buy=False), setup=setup)

    assert outcome[3] == (2, 1)
    assert outcome[1] == (1, 0)
