"""Which majors form a triangle, and how the venue names each USD leg.

Convention rather than arithmetic. Here rather than in the rule that reads it,
because a table shared with `risk/` cannot live in `strategies/` without making
one layer depend on the other.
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
