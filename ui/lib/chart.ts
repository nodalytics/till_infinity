/**
 * One chart theme, read from the stylesheet rather than repeated here.
 *
 * `globals.css` owns both palettes and this asks the document for whichever is
 * in force, so the canvas and the chrome around it cannot drift apart - and a
 * theme flip is one re-read rather than a second table of colours kept in
 * step by hand. The fallbacks are the light values and only matter in a
 * renderer with no stylesheet attached.
 */

import { ColorType, CrosshairMode, type ChartOptions, type DeepPartial } from "lightweight-charts";

// Literal keys, so a token missing from the stylesheet is a type error here
// rather than an undefined colour that paints as black on black.
const FALLBACK = {
  "--chart-bg": "#ffffff",
  "--panel": "#ffffff",
  "--rule": "#ededed",
  "--grid": "#f0f0f0",
  "--ink": "#090909",
  "--ink-2": "#5c5c5c",
  "--ink-3": "#767676",
  "--up": "#0f9f7a",
  "--down": "#e8453c",
  "--up-ink": "#0b7a5e",
  "--down-ink": "#c0392b",
  "--wick": "#767676",
  "--accent": "#2962ff",
  "--signal": "#8a5c00",
  "--signal-fill": "#e3a008",
  "--alarm": "#c0392b",
  "--crosshair": "#b4b4b4",
} satisfies Record<string, string>;

export type Palette = { [K in keyof typeof FALLBACK]: string };

export function palette(): Palette {
  if (typeof window === "undefined") return { ...FALLBACK } as Palette;
  const computed = getComputedStyle(document.documentElement);
  const out: Record<string, string> = {};
  for (const [name, fallback] of Object.entries(FALLBACK)) {
    out[name] = computed.getPropertyValue(name).trim() || fallback;
  }
  return out as Palette;
}

/**
 * Chart chrome. The grid, scale border and crosshair follow the theme.
 *
 * Horizontal grid lines only: the time axis is already ruled by the panel
 * edges, and the library's own default draws both, which at this density
 * reads as graph paper behind the candles.
 */
export function chrome(
  tones: Palette,
  opts: { rightOffset?: number } = {},
): DeepPartial<ChartOptions> {
  return {
    layout: {
      background: { type: ColorType.Solid, color: tones["--chart-bg"] },
      textColor: tones["--ink-3"],
      fontSize: 11,
      attributionLogo: false,
    },
    grid: {
      vertLines: { visible: false },
      horzLines: { color: tones["--grid"] },
    },
    rightPriceScale: {
      borderColor: tones["--rule"],
      scaleMargins: { top: 0.1, bottom: 0.1 },
    },
    timeScale: {
      borderColor: tones["--rule"],
      timeVisible: true,
      secondsVisible: false,
      rightOffset: opts.rightOffset ?? 6,
    },
    crosshair: {
      mode: CrosshairMode.Normal,
      vertLine: {
        color: tones["--crosshair"],
        width: 1,
        style: 3,
        labelBackgroundColor: tones["--panel"],
      },
      horzLine: {
        color: tones["--crosshair"],
        width: 1,
        style: 3,
        labelBackgroundColor: tones["--panel"],
      },
    },
    handleScale: { axisPressedMouseMove: { price: false } },
    autoSize: false,
  };
}

/**
 * Just the colours, for following a theme flip.
 *
 * Deliberately not `chrome()`: that one also carries `rightOffset`,
 * `timeVisible` and the scale margins, and re-applying those would shunt the
 * view back to its starting offset. Somebody who has panned to March and
 * switches to dark should still be looking at March.
 */
export function recolour(tones: Palette): DeepPartial<ChartOptions> {
  return {
    layout: {
      background: { type: ColorType.Solid, color: tones["--chart-bg"] },
      textColor: tones["--ink-3"],
    },
    grid: { horzLines: { color: tones["--grid"] } },
    rightPriceScale: { borderColor: tones["--rule"] },
    timeScale: { borderColor: tones["--rule"] },
    crosshair: {
      vertLine: { color: tones["--crosshair"], labelBackgroundColor: tones["--panel"] },
      horzLine: { color: tones["--crosshair"], labelBackgroundColor: tones["--panel"] },
    },
  };
}

/** Candle colours, as the site draws them. */
export function candles(tones: Palette) {
  return {
    upColor: tones["--up"],
    downColor: tones["--down"],
    borderUpColor: tones["--up"],
    borderDownColor: tones["--down"],
    wickUpColor: tones["--wick"],
    wickDownColor: tones["--wick"],
    priceLineVisible: false,
    lastValueVisible: false,
  };
}
