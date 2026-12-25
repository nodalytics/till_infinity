"""The desks the universe controller added, and which of them are leaving.

Held in the node's cache, because three components that cannot import one another
read it: the controller writes it, a rule's entry path reads `leaving`, and the
orphan sweeper reads `running` so it never closes a position of a desk added at runtime.
"""

from __future__ import annotations

import json

RUNNING_KEY = "universe.running"
LEAVING_KEY = "universe.leaving"


def _read(cache, key: str) -> set[str]:
    raw = cache.get(key)
    return set(json.loads(raw)) if raw else set()


def _write(cache, key: str, ids: set[str]) -> None:
    cache.add(key, json.dumps(sorted(ids)).encode())


def running(cache) -> set[str]:
    return _read(cache, RUNNING_KEY)


def leaving(cache, strategy_id: object) -> bool:
    """Whether this desk's coin left the active set: it takes no new entry, and exits as usual."""
    return str(strategy_id) in _read(cache, LEAVING_KEY)


def join(cache, ids: list[str]) -> None:
    """Record desks as running and not leaving. Call before they start."""
    _write(cache, RUNNING_KEY, running(cache) | set(ids))
    _write(cache, LEAVING_KEY, _read(cache, LEAVING_KEY) - set(ids))


def mark_leaving(cache, ids: list[str]) -> None:
    _write(cache, LEAVING_KEY, _read(cache, LEAVING_KEY) | set(ids))


def drop(cache, ids: list[str]) -> None:
    """Forget desks. Call only after they are stopped and flat."""
    _write(cache, RUNNING_KEY, running(cache) - set(ids))
    _write(cache, LEAVING_KEY, _read(cache, LEAVING_KEY) - set(ids))
