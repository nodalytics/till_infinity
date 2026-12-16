from __future__ import annotations

from nautilus_trader.config import (
    InstrumentProviderConfig,
    LiveDataClientConfig,
    LiveExecClientConfig,
    PositiveFloat,
    PositiveInt,
)
from nautilus_trader.model.identifiers import Venue

from till_infinity.venues.deriv.common.constants import (
    DERIV_DEFAULT_HEARTBEAT_SECS,
    DERIV_REST_BASE,
    DERIV_VENUE,
    DERIV_WS_PUBLIC,
)


class DerivInstrumentProviderConfig(InstrumentProviderConfig, frozen=True):
    """`symbol_filter`, if non-empty, limits loading to these symbols (`R_75`, `frxEURUSD`).

    Loads everything by default. Nautilus's default loads nothing, which leaves a
    node built from the environment with no instrument for any desk.
    """

    load_all: bool = True
    symbol_filter: tuple[str, ...] = ()


class DerivDataClientConfig(LiveDataClientConfig, frozen=True):
    """Market data, from the public socket: no credentials are read or needed.

    `contracts` are specs such as `R_75:CALL:5m` (see `contracts.ContractSpec`).
    Each becomes an instrument quoted at `ask_price / payout` from a proposal at
    `proposal_stake`. Fixed-payout contracts are polled every `proposal_poll_secs`,
    since Deriv sends their stream once; each poll counts against 80 a minute.
    """

    venue: Venue = DERIV_VENUE
    base_url_ws: str = DERIV_WS_PUBLIC
    contracts: tuple[str, ...] = ()
    currency: str = "USD"
    proposal_stake: PositiveFloat = 10.0
    proposal_poll_secs: PositiveFloat = 5.0
    #: Price one multiplier per quoted underlying for its commission rate; the node sets
    #: it only when some rule reads the cost state, so otherwise nothing extra is sent.
    commission_probe: bool = False
    update_instruments_interval_mins: PositiveInt | None = 60
    ws_heartbeat_secs: PositiveFloat = DERIV_DEFAULT_HEARTBEAT_SECS
    instrument_provider: DerivInstrumentProviderConfig = DerivInstrumentProviderConfig()


class DerivExecClientConfig(LiveExecClientConfig, frozen=True):
    """Trading, over a socket opened with a one-time URL issued for `account_id`.

    `oauth_token` or `api_token` (a personal access token, which also needs
    `app_id`) authorises the REST call that issues it. Without `account_id` the
    single account of the `demo` kind is used, and more than one is an error.
    `quantity` on an order is the stake, in `currency`.
    """

    venue: Venue = DERIV_VENUE
    app_id: str | None = None
    api_token: str | None = None
    oauth_token: str | None = None
    account_id: str | None = None
    demo: bool = True
    base_url_http: str = DERIV_REST_BASE
    ws_heartbeat_secs: PositiveFloat = DERIV_DEFAULT_HEARTBEAT_SECS
    http_timeout_secs: PositiveFloat = 30.0
    request_timeout_secs: PositiveFloat = 10.0
    currency: str = "USD"
    default_contract_category: str = "rise_fall"
    default_multiplier: PositiveInt = 100
    default_duration: PositiveInt = 5
    default_duration_unit: str = "m"
    reconcile_on_connect: bool = True
    #: Refuse a buy while `trading_times` says the underlying is closed.
    check_trading_times: bool = True
    #: An order on an underlying becomes a multiplier whose stop-out lies this share
    #: beyond the rule's stop. Small is safer: the largest multiplier that fits needs
    #: the smallest stake, which is the most a gap past the stop can take.
    multiplier_buffer: float = 0.02
    #: When the rule's stop lies past every multiplier's stop-out, buy the smallest
    #: multiplier and move the stop inside its stop-out, rather than refuse the order.
    fit_stop: bool = True
    dry_run: bool = False
    instrument_provider: DerivInstrumentProviderConfig = DerivInstrumentProviderConfig()
