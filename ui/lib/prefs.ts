/**
 * Which cards the viewer has turned off, kept between visits.
 *
 * Every `localStorage` call is wrapped: in a private window, with site data
 * blocked, or inside a screenshot runner, the accessor throws rather than
 * returning null. A failed read is "nothing turned off" and a failed write is
 * "not remembered" - neither is an error worth showing anybody, and the page
 * renders correctly in both cases.
 *
 * Read in an effect rather than during render. The server renders with
 * everything shown, so reading storage while rendering would make the first
 * client pass disagree with it and React would discard the whole tree.
 */

const KEY = "till-infinity.panels";

export function hidden(): string[] {
  try {
    const raw = localStorage.getItem(KEY);
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter((value): value is string => typeof value === "string");
  } catch {
    return [];
  }
}

export function remember(ids: string[]): void {
  try {
    localStorage.setItem(KEY, JSON.stringify(ids));
  } catch {
    // Not remembered. The choice still holds for this session.
  }
}
