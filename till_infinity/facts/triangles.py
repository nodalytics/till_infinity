"""Which majors form a triangle, and how the venue names each USD leg.

Convention rather than arithmetic, and read by both the retiring
`strategies_old/identity.py` and its replacement in `strategies/`. Here
because a table two packages share cannot live in either of them without
making one depend on the other.
"""

from __future__ import annotations

TRIANGLES: tuple[tuple[str, str], ...] = (
    ("EUR", "GBP"),
    ("EUR", "JPY"),
    ("EUR", "CHF"),
    ("EUR", "AUD"),
    ("EUR", "CAD"),
    ("EUR", "NZD"),
    ("GBP", "JPY"),
    ("GBP", "CHF"),
    ("GBP", "AUD"),
    ("GBP", "CAD"),
    ("GBP", "NZD"),
    ("JPY", "CHF"),
    ("JPY", "AUD"),
    ("JPY", "CAD"),
    ("JPY", "NZD"),
    ("CHF", "AUD"),
    ("CHF", "CAD"),
    ("CHF", "NZD"),
    ("AUD", "CAD"),
    ("AUD", "NZD"),
    ("CAD", "NZD"),
)

USD_LEG: dict[str, str] = {
    "EUR": "EURUSD",
    "GBP": "GBPUSD",
    "AUD": "AUDUSD",
    "NZD": "NZDUSD",
    "JPY": "USDJPY",
    "CHF": "USDCHF",
    "CAD": "USDCAD",
}
