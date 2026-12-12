"""The one route that asks the desk to do something, and still cannot.

ADR 0007. This publishes a `ControlIntent` onto a Redis stream and returns.
It holds no reference to a node, a venue or an order, and the desk's data
volume stays mounted read-only - the dashboard container could not write to it
if this code tried.

**Everything that decides lives on the node.** `node/control.py` validates the
intent against the rules it was configured to allow and refuses by name. A
route that returned "paused" would be lying: all this knows is that a message
was written.
"""

from __future__ import annotations

import json
import os
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from ....utils.control import ACTIONS, STREAM

#: A header a browser cannot set on a cross-origin request without first
#: making a CORS preflight, which this service answers only for its configured
#: origins.
GUARD = "x-till-control"


def _not_forged(request: Request) -> None:
    """Refuse a request the operator's browser was tricked into sending.

    **The read routes do not need this and this route does.** Everything else
    here is a GET that reveals what the operator can already see, and the
    service answers a loopback caller without a token so the dashboard works
    on the host with nothing configured. That combination is safe for reading
    and not for writing: a page the operator visits in another tab can POST to
    `127.0.0.1` with a plain form, which needs no preflight, carries no custom
    header, and would arrive here looking local and therefore trusted - and
    pause a rule that is trading.

    Two checks, because either alone has a gap. The custom header cannot be
    set cross-origin without a preflight this service will refuse. The
    `Sec-Fetch-Site` check catches a browser that sends one anyway, and is
    skipped when absent so a curl or a script on the host still works.
    """
    if request.headers.get(GUARD) != "1":
        raise HTTPException(
            status_code=403,
            detail=f"a control request must carry {GUARD}: 1",
        )
    site = request.headers.get("sec-fetch-site")
    if site is not None and site not in ("same-origin", "none"):
        raise HTTPException(status_code=403, detail=f"cross-site control request ({site})")


router = APIRouter(prefix="/api", tags=["control"], dependencies=[Depends(_not_forged)])

#: Where the node reads its external stream from. Same Redis the message bus
#: is backed by; `DatabaseConfig.type` accepts only redis, so there is one.
REDIS_URL = os.environ.get("TILL_REDIS_URL", "redis://127.0.0.1:6379")


def _publish(topic: str, payload: dict[str, Any]) -> str:
    """Write one stream entry in the shape Nautilus reads.

    The fields are `topic`, `type`, `payload`, `encoding`, taken from what the
    node itself writes rather than from documentation. `type` is the class
    name; `payload` carries it again because that is how the serializer finds
    the class on the way back in.
    """
    try:
        import redis  # imported here so the dashboard runs without it
    except ImportError as exc:  # pragma: no cover - depends on the extra
        raise HTTPException(
            status_code=501,
            detail="control needs the redis client; install the dashboard extra",
        ) from exc

    client = redis.Redis.from_url(REDIS_URL)
    return client.xadd(
        STREAM,
        {
            "topic": topic,
            "type": "ControlIntent",
            "payload": json.dumps(payload),
            "encoding": "Json",
        },
    ).decode()


@router.post("/control/{action}/{rule}")
def control(action: str, rule: str, actor: str = "dashboard") -> dict[str, Any]:
    """Ask the desk to pause or resume a rule.

    **Returns what was asked, never what happened.** The node may refuse -
    an unknown rule, a rule not configured as controllable - and it refuses on
    its own side where the configuration it checks against lives. A caller
    that needs to know the outcome reads the desk's state, which is a
    different route and a different question.
    """
    if action not in ACTIONS:
        raise HTTPException(status_code=400, detail=f"action must be one of {ACTIONS}")
    if not rule:
        raise HTTPException(status_code=400, detail="a rule must be named")
    entry = _publish(
        "data.ControlIntent",
        {
            "action": action,
            "rule": rule,
            "actor": actor,
            "type": "ControlIntent",
            "ts_event": "0",
            "ts_init": "0",
        },
    )
    return {"asked": action, "rule": rule, "entry": entry, "applied": None}
