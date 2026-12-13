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
    DERIV_OAUTH_AUTH_URL,
    DERIV_OAUTH_TOKEN_URL,
    DERIV_REST_BASE,
    DERIV_VENUE,
    DERIV_WS_LEGACY,
)


class DerivInstrumentProviderConfig(InstrumentProviderConfig, frozen=True):
    """
    Configuration for ``DerivInstrumentProvider``.

    Parameters
    ----------
    symbol_filter : tuple[str, ...]
        If non-empty, only Deriv symbols in this tuple are emitted.
    product_type : str
        ``"basic"`` for options / multipliers, ``"multi_barrier"`` for
        turbos / accumulators.
    """

    symbol_filter: tuple[str, ...] = ()
    product_type: str = "basic"


class DerivDataClientConfig(LiveDataClientConfig, frozen=True):
    """
    Configuration for ``DerivDataClient``.

    Parameters
    ----------
    venue : Venue, default DERIV_VENUE
    app_id : str, optional
        Deriv application id. Falls back to ``$DERIV_APP_ID``.
    api_token : str, optional
        Legacy API token. Falls back to ``$DERIV_API_TOKEN``.
    oauth_token : str, optional
        OAuth access token — takes precedence over ``api_token``. Falls back
        to ``$DERIV_OAUTH_TOKEN``.
    base_url_ws / base_url_http : str, optional
        URL overrides for WebSocket / REST base.
    update_instruments_interval_mins : PositiveInt, default 60
        Periodically refresh the instrument set from ``active_symbols``.
    ws_heartbeat_secs : PositiveFloat, default 30
        Ping cadence for the WebSocket — Deriv idles out at 120s.
    http_timeout_secs : PositiveFloat, default 30
    demo : bool, default True
    """

    venue: Venue = DERIV_VENUE
    app_id: str | None = None
    api_token: str | None = None
    oauth_token: str | None = None
    base_url_ws: str = DERIV_WS_LEGACY
    base_url_http: str = DERIV_REST_BASE
    auth_url: str = DERIV_OAUTH_AUTH_URL
    token_url: str = DERIV_OAUTH_TOKEN_URL
    update_instruments_interval_mins: PositiveInt | None = 60
    ws_heartbeat_secs: PositiveFloat = DERIV_DEFAULT_HEARTBEAT_SECS
    http_timeout_secs: PositiveFloat = 30.0
    demo: bool = True
    instrument_provider: DerivInstrumentProviderConfig = DerivInstrumentProviderConfig()


class DerivExecClientConfig(LiveExecClientConfig, frozen=True):
    """
    Configuration for ``DerivExecutionClient``.

    Parameters
    ----------
    default_contract_category : str
        Default category (one of ``DerivContractCategory``). Individual
        strategies can override via order tags.
    default_multiplier : PositiveInt
        Default leverage for ``multiplier`` contracts.
    default_duration : PositiveInt
    default_duration_unit : str
        One of ``t``, ``s``, ``m``, ``h``, ``d``.
    dry_run : bool, default False
        Skip every network call and emit synthetic accept/fill events.
    reconcile_on_connect : bool, default True
    """

    venue: Venue = DERIV_VENUE
    app_id: str | None = None
    api_token: str | None = None
    oauth_token: str | None = None
    base_url_ws: str = DERIV_WS_LEGACY
    base_url_http: str = DERIV_REST_BASE
    ws_heartbeat_secs: PositiveFloat = DERIV_DEFAULT_HEARTBEAT_SECS
    http_timeout_secs: PositiveFloat = 30.0
    demo: bool = True
    currency: str = "USD"
    default_contract_category: str = "rise_fall"
    default_multiplier: PositiveInt = 100
    default_duration: PositiveInt = 5
    default_duration_unit: str = "m"
    reconcile_on_connect: bool = True
    dry_run: bool = False
    emit_per_contract_instruments: bool = False
    """When True, every binary contract bought through ``_submit_order``
    gets a synthesized ``BinaryOption`` instrument registered in the
    cache, and the resulting ``OrderFilled`` event references that
    instrument rather than the underlying. Required for strategies that
    hold multiple Deriv contracts simultaneously and want correct
    per-contract risk / position / PnL tracking. Continuous-PnL
    contracts (multipliers, turbos, vanillas, accumulators, lookbacks)
    are not affected by this flag — they always emit against the
    underlying."""
    instrument_provider: DerivInstrumentProviderConfig = DerivInstrumentProviderConfig()
