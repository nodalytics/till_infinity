"""The control route, and the forgery it must refuse.

The route can pause a rule that is trading, and the service answers a loopback
caller without a token so the dashboard works on the host with nothing
configured. That is safe for the read routes and not for this one: a page the
operator has open in another tab can POST to `127.0.0.1` with a plain form -
no preflight, no custom header - and it would arrive looking local.
"""

from __future__ import annotations

import inspect

import pytest
from fastapi.testclient import TestClient

from till_infinity.node.api.routers.control import GUARD
from till_infinity.utils.control import ACTIONS, ControlIntent


@pytest.fixture
def client():
    """A client the service sees as loopback.

    **The CSRF risk exists only on this path**, so the test has to take it.
    `_local` asks the socket - `request.client.host` - and a caller that does
    not look local is refused for the token before any route dependency runs,
    so a test client without this would assert against the wrong 403.
    """
    from till_infinity.node.api import main

    return TestClient(main.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))


def test_a_request_without_the_guard_header_is_refused(client):
    """**The forged request.** A cross-site form POST cannot set a custom
    header without a preflight, so the absence of one is the signature."""
    r = client.post("/api/control/pause/zones")
    assert r.status_code == 403
    assert GUARD in r.json()["detail"]


def test_a_cross_site_request_carrying_the_header_is_still_refused(client):
    """Belt and braces: a browser that sends the header anyway still declares
    where it came from, and `cross-site` is not somewhere we accept."""
    r = client.post(
        "/api/control/pause/zones",
        headers={GUARD: "1", "sec-fetch-site": "cross-site"},
    )
    assert r.status_code == 403
    assert "cross-site" in r.json()["detail"]


def test_a_script_on_the_host_is_not_blocked(client, monkeypatch):
    """**The control.** `Sec-Fetch-Site` is a browser header; curl sends none.
    Refusing a request for lacking it would break every operator script, so an
    absent value is allowed and only a stated cross-site one is refused.

    **The publish is replaced, and the first version of this test was wrong
    for not replacing it.** It asserted only `status != 403` and let the
    request reach a real Redis, so it passed here - where `redis` is not
    installed and the route answers 501 - and failed in a checkout where it
    was, because nothing listens on 6379. A test whose outcome depends on
    which optional packages happen to be present tests the machine.
    """
    from till_infinity.node.api.routers import control as route

    sent: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        route, "_publish", lambda topic, payload: sent.append((topic, payload)) or "1-0"
    )

    r = client.post("/api/control/pause/zones", headers={GUARD: "1"})
    assert r.status_code == 200, "a header-carrying local request must reach the handler"
    assert r.json()["asked"] == "pause"
    assert r.json()["applied"] is None, "the route reports what was asked, never what happened"
    assert len(sent) == 1, "exactly one intent published"
    assert sent[0][1]["rule"] == "zones"


def test_an_unknown_action_is_refused_before_anything_is_published(client):
    """The route validates what it can; the node validates the rest. An action
    the desk has no meaning for should never reach a stream."""
    r = client.post("/api/control/explode/zones", headers={GUARD: "1"})
    assert r.status_code == 400
    assert "action" in r.json()["detail"]


def test_the_intent_carries_only_what_the_node_will_act_on():
    """**Thin on purpose.** An intent that carried its own parameters would be
    a way to apply an unvalidated configuration live, which is what preflight
    exists to refuse."""
    intent = ControlIntent(action="pause", rule="zones", actor="dashboard", ts_event=0, ts_init=0)
    assert intent.action in ACTIONS
    assert intent.rule == "zones"
    fields = set(inspect.get_annotations(ControlIntent))
    assert fields <= {"action", "rule", "actor"}
