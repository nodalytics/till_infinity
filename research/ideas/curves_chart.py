"""EURUSD 4h candlesticks with the curves drawn on, causal beside centred.

The point of the picture is the *difference between the two panels*, not the
curves. Both panels draw the same three smoothers over the same bars. The top
one reads each smoother at the right edge of a window that ends on the bar, so
every point was available when that bar closed. The bottom one reads the same
smoothers at the centre of a window that straddles the bar, which is what a
library does when you hand it a whole series and ask for a smooth.

The bottom panel is the one that appears in every demonstration of curves on a
chart. `research/ideas/curves.py` measures what it is worth: following the
centred spline earns +0.327 R a bar at a 0.703 win rate, t=56.6, and following
the causal spline earns -0.002 R at t=0.0. The curves look similar because they
are the same estimator; the difference is which bars each point is allowed to
see.

Writes a PNG. Nothing here is a finding - the findings are in `curves.py`.
"""

from __future__ import annotations

import sys
import warnings

import numpy as np

warnings.filterwarnings("ignore")

import matplotlib  # noqa: E402

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from nautilus_trader.persistence.catalog import ParquetDataCatalog  # noqa: E402

from curves import SPAN, gauss_at, poly_at, spline_at  # noqa: E402

CATALOGUE = "/home/ose/till-data/ema-eurusd"
BARS = 180
OUT = sys.argv[1] if len(sys.argv) > 1 else "/tmp/eurusd-4h-curves.png"

INK = "#1b1f23"
UP = "#2b8a5a"
DOWN = "#c0392b"
GRID = "#e6e8ea"
CURVES = (("cubic polynomial", "#2f6fd0"), ("smoothing spline", "#d4820a"), ("gaussian kernel", "#8e44ad"))


def smooth(close: np.ndarray, *, centred: bool) -> dict[str, np.ndarray]:
    n = len(close)
    half = SPAN // 2
    out = {name: np.full(n, np.nan) for name, _ in CURVES}
    stop = n - (half + 1) if centred else n
    for i in range(SPAN, stop):
        lo = i - half if centred else i - SPAN + 1
        hi = i + half + 1 if centred else i + 1
        window = close[lo:hi]
        at = i - lo
        out["cubic polynomial"][i] = poly_at(window, 0.0 if centred else 1.0)[0]
        out["smoothing spline"][i] = spline_at(window, float(at))[0]
        out["gaussian kernel"][i] = gauss_at(window, at)[0]
    return out


def candles(ax, open_, high, low, close) -> None:
    x = np.arange(len(close))
    rising = close >= open_
    ax.vlines(x[rising], low[rising], high[rising], color=UP, linewidth=0.7)
    ax.vlines(x[~rising], low[~rising], high[~rising], color=DOWN, linewidth=0.7)
    for mask, colour in ((rising, UP), (~rising, DOWN)):
        bottom = np.minimum(open_[mask], close[mask])
        height = np.abs(close[mask] - open_[mask])
        # A doji has no body, and a zero-height bar draws nothing - so it gets
        # the thinnest line the axis can show rather than disappearing.
        height = np.maximum(height, 1e-5)
        ax.bar(x[mask], height, bottom=bottom, width=0.62, color=colour, linewidth=0)


def panel(ax, open_, high, low, close, curves, title: str, note: str) -> None:
    candles(ax, open_, high, low, close)
    x = np.arange(len(close))
    for name, colour in CURVES:
        ax.plot(x, curves[name], color=colour, linewidth=1.6, label=name, solid_capstyle="round")
    ax.set_title(title, loc="left", fontsize=11, color=INK, pad=22)
    ax.text(
        0.0, 1.012, note, transform=ax.transAxes, va="bottom", ha="left",
        fontsize=8.5, color="#6b7177",
    )
    ax.grid(True, color=GRID, linewidth=0.6)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(GRID)
    ax.tick_params(colors="#6b7177", labelsize=8.5, length=3)
    ax.set_ylabel("EURUSD", fontsize=9, color="#6b7177")


def main() -> None:
    cat = ParquetDataCatalog(CATALOGUE)
    bars = cat.bars(bar_types=["EURUSD.MT5-4-HOUR-LAST-EXTERNAL"])
    take = bars[-(BARS + SPAN + SPAN // 2 + 2) :]
    open_ = np.array([float(b.open) for b in take])
    high = np.array([float(b.high) for b in take])
    low = np.array([float(b.low) for b in take])
    close = np.array([float(b.close) for b in take])

    causal = smooth(close, centred=False)
    centred = smooth(close, centred=True)
    # Show only the window where both arms have a value, so neither panel gets
    # a head start the other does not.
    first = SPAN
    last = len(close) - (SPAN // 2 + 1)
    cut = slice(max(first, last - BARS), last)

    fig, axes = plt.subplots(2, 1, figsize=(13.5, 9.6), sharex=True)
    fig.patch.set_facecolor("white")
    panel(
        axes[0], open_[cut], high[cut], low[cut], close[cut],
        {k: v[cut] for k, v in causal.items()},
        "Causal - each point uses only bars up to and including its own",
        f"window {SPAN} bars, read at the right edge. This is what a live desk can have.",
    )
    panel(
        axes[1], open_[cut], high[cut], low[cut], close[cut],
        {k: v[cut] for k, v in centred.items()},
        "Centred - each point also uses the next 20 bars",
        "the same three estimators, read at the middle of a straddling window. "
        "Following the centred spline scores +0.327 R a bar, t=56.6; the causal one -0.002, t=0.0.",
    )
    axes[1].set_xlabel("4-hour bars", fontsize=9, color="#6b7177")
    handles, labels = axes[0].get_legend_handles_labels()
    fig.legend(
        handles, labels, frameon=False, fontsize=9.5, loc="upper right",
        bbox_to_anchor=(0.995, 0.995), ncol=3, handlelength=1.8, columnspacing=2.2,
    )
    fig.suptitle(
        "Curves on EURUSD 4h: the same estimators, with and without the future",
        x=0.0045, ha="left", fontsize=13.5, color=INK,
    )
    fig.tight_layout(rect=(0, 0, 1, 0.955), h_pad=3.2)
    fig.savefig(OUT, dpi=150)
    print(f"wrote {OUT}  ({cut.stop - cut.start} bars)")


if __name__ == "__main__":
    main()
