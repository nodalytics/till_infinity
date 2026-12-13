from typing import Final

from nautilus_trader.model.identifiers import ClientId, Venue

DERIV: Final[str] = "DERIV"
DERIV_VENUE: Final[Venue] = Venue(DERIV)
DERIV_CLIENT_ID: Final[ClientId] = ClientId(DERIV)

DERIV_WS_LEGACY: Final[str] = "wss://ws.derivws.com/websockets/v3"
DERIV_WS_NEW_PUBLIC: Final[str] = "wss://api.derivws.com/trading/v1/options/ws/public"
DERIV_REST_BASE: Final[str] = "https://api.derivws.com"

DERIV_OAUTH_AUTH_URL: Final[str] = "https://auth.deriv.com/oauth2/auth"
DERIV_OAUTH_TOKEN_URL: Final[str] = "https://auth.deriv.com/oauth2/token"

DERIV_APP_ID_ENV: Final[str] = "DERIV_APP_ID"
DERIV_API_TOKEN_ENV: Final[str] = "DERIV_API_TOKEN"
DERIV_OAUTH_TOKEN_ENV: Final[str] = "DERIV_OAUTH_TOKEN"

# WS rate bucket: 100 req/s per connection (Deriv API spec).
DERIV_WS_RATE_PER_SEC: Final[int] = 100
# REST: 60 req/min per token.
DERIV_REST_RATE_PER_SEC: Final[int] = 1

# Keepalive — Deriv times connections out at 120s idle.
DERIV_DEFAULT_HEARTBEAT_SECS: Final[float] = 30.0

DERIV_MAX_SUBSCRIPTIONS_PER_WS: Final[int] = 100
