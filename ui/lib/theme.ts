/**
 * Light, dark, or whatever the operator's machine already asks for.
 *
 * **Three states, and "system" is the default because it is the honest one.**
 * A viewer who has set their machine to dark at 22:00 has already answered
 * this question; a dashboard that opens light anyway is overruling them.
 * "System" is therefore not a third convenience bolted onto a toggle - it is
 * where this starts, and the two explicit states are overrides of it.
 *
 * **System is the absence of an attribute, not a resolved one written down.**
 * `globals.css` declares dark twice: once under
 * `@media (prefers-color-scheme: dark) :root:not([data-theme="light"])` and
 * once under `:root[data-theme="dark"]`. So "follow the system" is spelled by
 * writing no `data-theme` at all and letting the media query answer. Nothing
 * here has to listen for the system flipping to keep the page right - the
 * stylesheet does that on its own, including while the tab is in the
 * background. The one listener in the app is for the chart canvas, which is
 * pixels rather than CSS and cannot follow a media query.
 *
 * Every `localStorage` call is wrapped: in a private window, with site data
 * blocked, or inside a screenshot runner, the accessor throws rather than
 * returning null. The page has to render correctly when that happens, so a
 * failed read is "no choice recorded" and a failed write is "not remembered" -
 * neither is an error worth showing anybody.
 */

/** What the viewer is actually looking at. */
export type Theme = "light" | "dark";

/** What the viewer chose. `system` means "ask the machine, every time". */
export type Choice = Theme | "system";

export const KEY = "till-infinity.theme";

/**
 * The inline script that runs before first paint.
 *
 * It exists because resolving the choice in an effect paints the wrong theme
 * and then corrects it, which is a visible flash on every load - white to
 * near-black, a whole page of it. Keep it in step with the functions below;
 * the two say the same thing, one before React exists and one after.
 *
 * It is built from a literal key, with nothing from a request, a URL or
 * storage interpolated into it, so there is nothing here for a caller to
 * inject. It writes an attribute and nothing else, and a throw anywhere in it
 * leaves the document as the server sent it - which is the light theme, or the
 * dark one if that is what the machine asks for.
 */
export const BOOT =
  `(function(){try{var r=document.documentElement;` +
  `var t=localStorage.getItem(${JSON.stringify(KEY)});` +
  `if(t==="light"||t==="dark"){r.setAttribute("data-theme",t);}` +
  `else{r.removeAttribute("data-theme");}}catch(e){}})();`;

/** The recorded choice, or `system` where nothing valid is recorded. */
export function stored(): Choice {
  try {
    const found = localStorage.getItem(KEY);
    return found === "light" || found === "dark" ? found : "system";
  } catch {
    return "system";
  }
}

/** Remember a choice. `system` forgets, rather than recording the word. */
export function remember(choice: Choice): void {
  try {
    if (choice === "system") localStorage.removeItem(KEY);
    else localStorage.setItem(KEY, choice);
  } catch {
    // Not remembered. The choice still holds for this tab; the next load
    // asks the machine again.
  }
}

/** What the machine asks for. */
export function system(): Theme {
  try {
    return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  } catch {
    // No `matchMedia`: the stylesheet's media query cannot be matching either,
    // so what is on screen is the light half.
    return "light";
  }
}

/** Which of the two halves a choice lands on, right now. */
export function resolve(choice: Choice): Theme {
  return choice === "system" ? system() : choice;
}

/** Put a choice on the document. `system` removes the attribute. */
export function apply(choice: Choice): void {
  if (typeof document === "undefined") return;
  const root = document.documentElement;
  if (choice === "system") root.removeAttribute("data-theme");
  else root.setAttribute("data-theme", choice);
}

/** How long `.theming` stays on. Matches `--t-mid` in `globals.css`. */
const CROSSFADE = 200;

let settle: number | null = null;

/**
 * Apply a choice, with the surfaces crossfading rather than cutting.
 *
 * `.theming` turns a colour transition on for every element for the length of
 * the flip and takes it off again. It is deliberately not permanent: a
 * standing `* { transition: color }` makes every hover in the app lag by the
 * same amount.
 *
 * **Respects the viewer's motion setting without asking the stylesheet to.**
 * The reduced-motion query in `globals.css` already collapses the duration,
 * but adding and removing a class on `<html>` 200ms apart is a DOM write
 * either way, so it is skipped outright here.
 */
export function crossfade(choice: Choice): void {
  if (typeof document === "undefined") return;
  const root = document.documentElement;
  let still = false;
  try {
    still = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  } catch {
    still = false;
  }
  if (still) {
    apply(choice);
    return;
  }
  root.classList.add("theming");
  apply(choice);
  if (settle != null) window.clearTimeout(settle);
  settle = window.setTimeout(() => {
    root.classList.remove("theming");
    settle = null;
  }, CROSSFADE);
}
