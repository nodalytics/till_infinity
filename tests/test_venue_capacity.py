"""What a venue says it can serve, and why the number is not ours to invent."""

from till_infinity import venues


def test_deriv_declares_its_measured_capacity() -> None:
    assert venues.BY_KIND["deriv"].streams == 180


def test_capacity_matches_the_pool_that_enforces_it() -> None:
    """The registry states a product; this is what stops it drifting from the pool."""
    from till_infinity.venues.deriv.websocket.pool import MAX_SOCKETS, PER_SOCKET

    assert venues.BY_KIND["deriv"].streams == PER_SOCKET * MAX_SOCKETS


def test_every_other_venue_is_unmetered_until_measured() -> None:
    assert [v.kind for v in venues.VENUES if v.streams] == ["deriv"]
