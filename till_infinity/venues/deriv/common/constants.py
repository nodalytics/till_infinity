from typing import Final

from nautilus_trader.model.identifiers import ClientId, Venue

DERIV: Final[str] = "DERIV"
DERIV_VENUE: Final[Venue] = Venue(DERIV)
DERIV_CLIENT_ID: Final[ClientId] = ClientId(DERIV)

#: Market data needs no auth. Trading connects to a single-use URL that
#: `POST /trading/v1/options/accounts/{id}/otp` issues, valid for 120 s, so a
#: reconnect must fetch a fresh one. The `/websockets/v3` host answers 520.
DERIV_WS_PUBLIC: Final[str] = "wss://api.derivws.com/trading/v1/options/ws/public"
DERIV_REST_BASE: Final[str] = "https://api.derivws.com"

DERIV_OAUTH_AUTH_URL: Final[str] = "https://auth.deriv.com/oauth2/auth"
DERIV_OAUTH_TOKEN_URL: Final[str] = "https://auth.deriv.com/oauth2/token"

#: Deriv's documented per-minute budgets, per user. `ping`, `forget` and
#: `forget_all` are exempt; everything not listed shares the last bucket.
DERIV_RATE_TRADING: Final[tuple[frozenset[str], int]] = (
    frozenset({"proposal", "proposal_open_contract", "buy", "sell"}),
    80,
)
DERIV_RATE_ACCOUNT: Final[tuple[frozenset[str], int]] = (
    frozenset({"portfolio", "profit_table", "statement"}),
    30,
)
DERIV_RATE_OTHER_PER_MIN: Final[int] = 220
DERIV_RATE_EXEMPT: Final[frozenset[str]] = frozenset({"ping", "forget", "forget_all"})

#: REST: 80 a minute per user.
DERIV_REST_RATE_PER_MIN: Final[int] = 80

DERIV_DEFAULT_HEARTBEAT_SECS: Final[float] = 30.0
