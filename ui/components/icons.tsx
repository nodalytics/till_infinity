/**
 * Every glyph in the app, drawn here.
 *
 * No icon set is installed: the page carries nothing that belongs to anybody
 * else, and a 16px glyph with more than three strokes is a smudge anyway. One
 * stroke weight and one cap style throughout, so the nav, the toolbar and the
 * table rows read as one hand.
 */

const stroke = {
  width: 16,
  height: 16,
  viewBox: "0 0 16 16",
  fill: "none",
  stroke: "currentColor",
  strokeWidth: 1.4,
  strokeLinecap: "round" as const,
  strokeLinejoin: "round" as const,
};

export const Panels = () => (
  <svg {...stroke}>
    <rect x="2" y="2.5" width="5" height="5" rx="1" />
    <rect x="9" y="2.5" width="5" height="5" rx="1" />
    <rect x="2" y="9" width="5" height="4.5" rx="1" />
    <rect x="9" y="9" width="5" height="4.5" rx="1" />
  </svg>
);

export const Candles = () => (
  <svg {...stroke}>
    <path d="M4.5 2.5v11M11.5 2.5v11" />
    <rect x="2.5" y="5" width="4" height="5" rx="1" />
    <rect x="9.5" y="7" width="4" height="4.5" rx="1" />
  </svg>
);

export const Ledger = () => (
  <svg {...stroke}>
    <path d="M3 2.5h8.5a1.5 1.5 0 011.5 1.5v9.5H4.5A1.5 1.5 0 013 12V2.5z" />
    <path d="M5.5 6h5M5.5 9h3" />
  </svg>
);

export const Sliders = () => (
  <svg {...stroke}>
    <path d="M2.5 5h7M12 5h1.5M2.5 11h2M7 11h6.5" />
    <circle cx="10.75" cy="5" r="1.4" />
    <circle cx="5.75" cy="11" r="1.4" />
  </svg>
);

export const Burger = () => (
  <svg {...stroke}>
    <path d="M2.5 4.5h11M2.5 8h11M2.5 11.5h11" />
  </svg>
);

export const Glass = () => (
  <svg {...stroke} width="15" height="15">
    <circle cx="7" cy="7" r="4.5" />
    <path d="M10.4 10.4L14 14" />
  </svg>
);

export const Tick = () => (
  <svg {...stroke} width="14" height="14" strokeWidth={1.8}>
    <path d="M3.5 8.4l3 3 6-6.4" />
  </svg>
);

export const Bang = () => (
  <svg {...stroke} width="14" height="14" strokeWidth={1.8}>
    <path d="M8 4v4.4" />
    <path d="M8 11.4h0.01" />
  </svg>
);

/* Short thick teeth close to the ring. Long thin spokes read as a sun. */
export const Gear = () => (
  <svg {...stroke} width="15" height="15">
    <circle cx="8" cy="8" r="3.7" />
    <path
      strokeWidth={2.4}
      d="M8 2.2v1M8 12.8v1M13.8 8h-1M3.2 8h-1M11.9 4.1l-0.7 0.7M4.8 11.2l-0.7 0.7M11.9 11.9l-0.7-0.7M4.8 4.8l-0.7-0.7"
    />
  </svg>
);

/*
 * Light, dark, and "whatever this machine says".
 *
 * Long thin spokes on the sun, which is the distinction `Gear` above is drawn
 * away from - its teeth are short, thick and close to the ring for exactly
 * this reason, so the two do not read as each other at 15px.
 */
export const Sun = () => (
  <svg {...stroke} width="15" height="15">
    <circle cx="8" cy="8" r="3.1" />
    <path d="M8 1.4v1.6M8 13v1.6M14.6 8H13M3 8H1.4M12.67 3.33l-1.13 1.13M4.46 11.54l-1.13 1.13M12.67 12.67l-1.13-1.13M4.46 4.46L3.33 3.33" />
  </svg>
);

export const Moon = () => (
  <svg {...stroke} width="15" height="15">
    <path d="M13.2 10.1A5.9 5.9 0 015.9 2.8a5.6 5.6 0 107.3 7.3z" />
  </svg>
);

/** The machine's own setting: a screen, not a second sun or a half-moon. */
export const Display = () => (
  <svg {...stroke} width="15" height="15">
    <rect x="1.6" y="3" width="12.8" height="8.2" rx="1.2" />
    <path d="M5.8 13.6h4.4" />
  </svg>
);

export const Chevron = () => (
  <svg {...stroke} width="12" height="12">
    <path d="M4 6.5L8 10l4-3.5" />
  </svg>
);

/** A feed with candles on this machine. */
export const Series = () => (
  <svg {...stroke} width="14" height="14">
    <path d="M3 11.5V7M8 11.5V4M13 11.5V8.5" />
  </svg>
);

/** A feed the desk traded that no catalogue here carries. */
export const NoSeries = () => (
  <svg {...stroke} width="14" height="14">
    <path d="M3 11.5V8.5M8 11.5V6M13 11.5v-2" />
    <path d="M2.2 2.6l11.6 10.8" />
  </svg>
);

export const Flag = () => (
  <svg {...stroke} width="15" height="15">
    <path d="M4 14V3h8l-1.6 2.5L12 8H4" />
  </svg>
);

export const Ban = () => (
  <svg {...stroke} width="15" height="15">
    <circle cx="8" cy="8" r="5.5" />
    <path d="M4.2 4.2l7.6 7.6" />
  </svg>
);

export const Rows = () => (
  <svg {...stroke} width="15" height="15">
    <path d="M2 4.5h12M2 8h12M2 11.5h12" />
  </svg>
);

export const Wave = () => (
  <svg {...stroke} width="15" height="15">
    <path d="M2 10.5c2 0 2-5 4-5s2 5 4 5 2-5 4-5" />
  </svg>
);

export const Bands = () => (
  <svg {...stroke} width="15" height="15">
    <path d="M2 4h12M2 12h12" strokeDasharray="2 2" />
    <path d="M2 8h12" />
  </svg>
);

export const Pulse = () => (
  <svg {...stroke} width="15" height="15">
    <path d="M1.5 8h3l2-4 2.5 8 2-4h3.5" />
  </svg>
);

export const Pen = () => (
  <svg {...stroke} width="15" height="15">
    <path d="M11.5 2.5l2 2L6 12l-3 1 1-3z" />
  </svg>
);

export const NoBars = () => (
  <svg {...stroke} width="13" height="13">
    <path d="M3 13V8.5M7 13V6M11 13v-2.5" />
    <path d="M2 2.4l12 11.2" />
  </svg>
);
