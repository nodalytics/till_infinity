"""Recording a decision that placed no order, from any layer.

**Here rather than in `node/persistence/`, where it lived until 2026-12-12.**
`note` is a bus publish and nothing else - it touches no store, and its own
docstring says it records "from anywhere with a message bus" and that a typed
payload here "would have to be importable by every publisher, which is how the
retired journal came to be a package that the dashboard, the node and the rules
all had to agree on". Sitting beside `CachePersister` made it unreachable from
`risk/`, which may import no layer, for no reason the function itself has.

`CachePersister` is still the only consumer. This is the publisher's half.
"""

from __future__ import annotations

from typing import Any

from .topics import NOTES


def note(
    actor: Any,
    *,
    kind: str,
    title: str = "",
    rationale: str = "",
    context: dict[str, Any] | None = None,
) -> None:
    """Record a decision that placed nothing, from anywhere with a message bus.

    **Swallowed on failure, deliberately.** A record that cannot be written
    must not stop a trading loop or a promotion loop; the caller has already
    logged whatever it is doing.

    A plain mapping rather than a typed payload, because the only consumer is
    `CachePersister` and a dataclass here would have to be importable by every
    publisher - which is how the retired journal came to be a package that the
    dashboard, the node and the rules all had to agree on.
    """
    try:
        bus = actor.msgbus
    except AttributeError:
        return
    if bus is None:
        return
    try:
        stamp = int(actor.clock.timestamp_ns())
    except Exception:
        stamp = 0
    try:
        bus.publish(
            topic=NOTES,
            msg={
                "ts": stamp,
                "actor": str(getattr(actor, "id", "") or ""),
                "kind": kind,
                "title": title,
                "rationale": rationale,
                "context": context or {},
            },
        )
    except Exception:
        return
