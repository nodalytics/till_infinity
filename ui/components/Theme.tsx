"use client";

import { Pop } from "@/components/bits";
import { Display, Moon, Sun } from "@/components/icons";
import type { Choice, Theme as Skin } from "@/lib/theme";

const NAMES: Record<Choice, string> = {
  system: "Follow my system",
  light: "Light",
  dark: "Dark",
};

const ORDER: Choice[] = ["system", "light", "dark"];

/**
 * Light, dark, or the machine's own setting.
 *
 * **Three states rather than a toggle, and system is one of them.** A two-way
 * switch cannot say "follow my system", so a viewer who wants that back has to
 * clear site data to get it; and a switch reading `dark` while the page is dark
 * has never been clear about whether it names the state or the action. The
 * glyph here is the half you are looking at - a sun in light, a moon in dark -
 * and the panel is where the choice is made and named.
 *
 * **The glyph is switched by the stylesheet, not by this component's state.**
 * Reading `data-theme` during render would disagree with the server's markup
 * and React would discard the tree, and correcting it in an effect paints the
 * wrong glyph for a frame - which is the same bug as a flash of the wrong
 * theme, in miniature. So both are rendered and `globals.css` shows one, the
 * way the brand mark already works.
 *
 * It is a `Pop` with a radio group in it, which is what every other
 * three-or-more-way choice on this page already is: the window, the mode, the
 * cards. A segmented control would be the one expanded control in a toolbar
 * where everything else folds behind a glyph.
 */
export default function Theme({
  choice,
  machine,
  onChoice,
}: {
  choice: Choice;
  /**
   * What the *machine* asks for, which is not what is on screen whenever an
   * explicit choice is overriding it. The "follow my system" row has to name
   * the machine's setting, or picking Dark on a light laptop makes the row
   * read "follow my system (dark right now)" - which is false, and false in a
   * way that would send somebody to their system settings.
   */
  machine: Skin;
  onChoice: (choice: Choice) => void;
}) {
  return (
    <Pop
      label={
        choice === "system"
          ? `Appearance: following your system, ${machine} right now`
          : `Appearance: ${choice}`
      }
      className="icon-btn"
      face={
        <>
          <span className="when-light" aria-hidden="true">
            <Sun />
          </span>
          <span className="when-dark" aria-hidden="true">
            <Moon />
          </span>
        </>
      }
    >
      <h3>Appearance</h3>
      {ORDER.map((option) => (
        <label className="check" key={option}>
          <input
            type="radio"
            name="theme"
            checked={choice === option}
            onChange={() => onChoice(option)}
          />
          {option === "system" ? <Display /> : option === "dark" ? <Moon /> : <Sun />}
          {NAMES[option]}
          {option === "system" && <span className="dim">({machine} right now)</span>}
        </label>
      ))}
      <p>
        Kept in this browser, and nothing is kept while you are following your system. Nothing here
        changes what the desk reads or trades.
      </p>
    </Pop>
  );
}
