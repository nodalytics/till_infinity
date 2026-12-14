"""How often fixed-payout contracts are quoted, against Deriv's 80-a-minute trading bucket.

Buys, sales and limit updates share that bucket, so quotes keep to half of it; 17 indices
quoted every 5 s would be 408 a minute and queue every buy behind them."""

from __future__ import annotations

import pytest

from till_infinity.venues.deriv.data import POLL_SHARE, PROPOSALS_PER_MINUTE, poll_interval


@pytest.mark.parametrize("polled", [1, 2, 8, 34, 60])
def test_polling_stays_inside_its_share_of_the_trading_bucket(polled):
    per_minute = polled * 60 / poll_interval(polled, 5.0)
    assert per_minute <= PROPOSALS_PER_MINUTE * POLL_SHARE + 1e-9


def test_a_few_contracts_keep_the_configured_pace():
    """The control: with room to spare the configured 5 s stands, so a small desk is not
    slowed for nothing."""
    assert poll_interval(2, 5.0) == 5.0
    assert poll_interval(34, 5.0) == pytest.approx(51.0)
