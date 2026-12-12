"""An online conformal quantile: a band that calibrates itself.

**Why not a fixed quantile of history.** Split conformal prediction gives
finite-sample coverage without assuming a distribution, which is the
assumption-free version of the fix `no-gaussian-band-is-calibrated` found by
hand: the one-bar Gaussian band is miscalibrated and a Student-t with 3 to 5
degrees of freedom repaired it on 64 of 64 series. Rather than choosing the
degrees of freedom, this reads the quantile off realised scores.

**But conformal needs exchangeability, and markets are not exchangeable.**
Volatility clusters - the single most robust thing in
`how-markets-differ-from-every-simple-process` - so a quantile fitted on a
calm stretch under-covers in a violent one, which is exactly when a stop
matters. A plain empirical quantile has the same defect and no guarantee to
lose.

So this is **adaptive conformal inference** (Gibbs and Candes): carry the
working miscoverage rate as state and move it against realised misses,

    alpha <- alpha + gamma * (target - missed)

which gives long-run coverage *under* distribution shift rather than under
exchangeability. One float of state, and the guarantee is on the realised
rate over time instead of on any one prediction.

**What it does not give.** Marginal coverage, not conditional: the band
covers the target fraction overall and may still be systematically loose in
quiet regimes and tight in violent ones. It says nothing about whether a
covered move is a profitable one - a calibrated band is not an edge, and
`auc-is-free-on-volatility-targets` is the standing reminder that a
volatility-shaped target scores well for free.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field

from ..utils.state import Restorable


@dataclass(slots=True)
class Calibration(Restorable):
    """What a restart must not lose.

    **The score window is not in here**, for the reason `Swings` gives: it is
    bounded by a constructor argument and `utils/state.restore_deque` reads a
    bound from a `default_factory`, which cannot know a parameter. A restored
    deque with a parameterised bound comes back unbounded and grows, which is
    `restore-drops-deque-maxlen`. Losing the window costs a warm-up; losing
    `alpha` loses the adaptation, and that is worth persisting.
    """

    #: The working miscoverage rate. Starts at the target and moves from it.
    alpha: float = 0.1
    #: Scores seen and scores missed, so realised coverage is reportable
    #: rather than assumed. A band nobody checked is a band nobody has.
    seen: int = 0
    missed: int = 0


@dataclass(slots=True)
class OnlineConformal:
    """A one-sided upper band on a non-negative score, calibrated online.

    Parameters
    ----------
    target : float
        The miscoverage to aim for. 0.1 asks the band to cover 90%.
    window : int
        How many recent scores the quantile is read from.
    gamma : float
        Step size for the adaptation. Larger reacts faster to a regime and
        is noisier; 0.01 to 0.05 is the range the method's own paper uses.
    """

    target: float = 0.1
    window: int = 250
    gamma: float = 0.02
    state: Calibration = field(default_factory=Calibration)
    _scores: deque[float] = field(default_factory=lambda: deque(maxlen=250), repr=False)
    #: Negative scores refused since construction. **Not in `Calibration`**, so
    #: a restart forgets it: it counts a caller's sign error, which is a
    #: property of the code and not of the market.
    refused: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        if not 0.0 < self.target < 1.0:
            raise ValueError(f"target={self.target}: a miscoverage rate is strictly inside (0, 1)")
        if self.window < 2:
            raise ValueError(f"window={self.window}: a quantile needs at least two scores")
        if self.gamma <= 0.0:
            # **A zero step is not a conservative choice, it is a different
            # method.** It freezes `alpha` at its start and throws away the
            # only thing that survives non-exchangeability, leaving a plain
            # rolling quantile wearing conformal's name.
            raise ValueError(f"gamma={self.gamma}: zero makes this a fixed quantile, not adaptive")
        self._scores = deque(maxlen=self.window)
        self.state.alpha = self.target

    @property
    def ready(self) -> bool:
        """Enough scores for the quantile to mean anything. Below this the
        band is `nan` rather than a number read off three observations."""
        return len(self._scores) >= max(10, self.window // 10)

    @property
    def band(self) -> float:
        """The current upper band, or `nan` before it is ready.

        Read at `1 - alpha` of the recent scores with the conformal
        correction `ceil((n + 1)(1 - alpha)) / n`, which is what makes the
        guarantee finite-sample rather than asymptotic. An `alpha` the
        adaptation has driven below the smallest resolvable quantile returns
        the largest score seen, not infinity: a stop must be a number.
        """
        if not self.ready:
            return math.nan
        ordered = sorted(self._scores)
        n = len(ordered)
        rank = math.ceil((n + 1) * (1.0 - self.state.alpha))
        if rank > n:
            return ordered[-1]
        return ordered[max(rank, 1) - 1]

    @property
    def coverage(self) -> float:
        """Realised coverage so far, or `nan` before anything was scored."""
        if self.state.seen == 0:
            return math.nan
        return 1.0 - self.state.missed / self.state.seen

    def observe(self, score: float) -> None:
        """Take one realised score: update the rate, then keep the score.

        **The order matters and is the no-lookahead rule.** The miss is judged
        against the band that was live *before* this score joined the window,
        which is the band a caller actually used. Appending first would score
        the band against a window containing the outcome, the same defect as
        `a-centred-smoother-is-worth-a-third-of-an-atr` - worth t=56.6 with
        the future and t=0.0 without.

        **The score must be non-negative**, because this calibrates a magnitude.
        A negative one is refused rather than folded - folding would move the
        quantile with a number that cannot occur - and counted in `refused`,
        because the refusal is otherwise undetectable: `ready` simply stays
        False and every caller falls back without a word. That cost an
        afternoon once. `strategies/_oscillator.AdaptiveLevels` reflects its low
        tail as `bound - reading` for this reason; negating it fed this nothing.

        `nan` is routine during warm-up and is not counted.
        """
        if math.isnan(score):
            return
        if score < 0.0:
            self.refused += 1
            return
        live = self.band
        if not math.isnan(live):
            missed = score > live
            self.state.seen += 1
            self.state.missed += int(missed)
            self.state.alpha = min(
                0.999,
                max(0.001, self.state.alpha + self.gamma * (self.target - float(missed))),
            )
        self._scores.append(score)


@dataclass(slots=True)
class ConformalClasses:
    """A prediction *set* over named outcomes, instead of one guessed label.

    The point is that **"I do not know" becomes expressible**. A classifier
    that must answer `flip` answers `flip` on the bars where the structure
    says nothing, and a rule reading it cannot tell those apart from the ones
    where it is sure. A set can: a singleton is an unambiguous reading, and
    the full set is the honest statement that nothing has been established.

    This is adaptive prediction sets reduced to its smallest honest form. The
    nonconformity score of the realised class is `1 - p(class)` from a
    running tally; a band is the conformal quantile of those scores; and the
    set is every class its band admits. The quantile adapts exactly as
    `OnlineConformal` does, so the coverage guarantee survives a regime change
    rather than requiring exchangeability.

    **The tally is conditional on a context string**, because an unconditional
    one is a base rate. `pooled-medians-invert-subgroups` is the standing case
    - a pooled median agreed with a claim its own subgroups refuted - and
    conditioning is how a set says something about *this* reading rather than
    about the instrument's average bar.

    ## One band per class, and why it is not one band

    A single quantile over the pooled scores was what this held first, and it
    **cannot cover a minority class at all**. A class is admitted iff
    `1 - p(c) <= band`, and the band is the (1 - target) quantile of the
    realised scores - so when one class holds most of the outcomes, most of
    the scores are its small one and the band lands just past the majority's
    cumulative share. Everything rarer is excluded by arithmetic.

    Measured on i.i.d. draws at the shares `TurningPoints` actually produces
    (holding 0.842, trap 0.096, flip 0.062) - no prices, no detector, nothing
    but the draws:

        calibration   holding    trap    flip  marginal  mean size
        shared         100.0%   57.3%    6.0%     90.0%      1.638
        per class       89.3%   91.7%   92.2%     89.7%      2.732

    The shared row hits its 90% marginal target while being wrong about a
    `flip` 94% of the time, and the marginal figure is bought entirely by the
    majority class. Sweeping the majority's share shows it is the imbalance
    and not the data: shared `flip` coverage goes 24.2%, 11.9%, 5.8%, 0.5%,
    0.4% as holding runs 0.70 to 0.95, while per-class stays near 90%.

    Driven through `TurningPoints` on five feeds of real 1h bars, the same
    change reads:

        calibration   holding    trap    flip  mean size
        shared          99.0%   53.9%   17.8%      1.44
        per class       90.1%   86.7%   84.4%      2.51

    **The cost is set size and it is the honest number.** Covering a 6% class
    nine times in ten means admitting nearly everything: 2.5 classes of 3.
    That width is the measurement, not a defect of it - a set that says "could
    be any of these" is what this data supports. A narrow set here was a
    narrow set about the majority class wearing a coverage guarantee, so
    `width` is reported beside `coverage` and `coverage_of`.

    The per-class failure was nulled before it was fixed, and it is not a
    market property: i.i.d. draws at the real shares, with no prices and no
    detector, reproduce it, and a within-feed shuffle of the real outcomes
    reproduces holding and trap coverage exactly. A class's realised rate is
    also too low for the context string to inform it - every real `reading`
    carries a flip rate of 0.048 to 0.071, against a planted-signal power
    floor of about 0.07 - so this fixes the guarantee and not the
    informativeness. See research/docs/turns-review.md.
    """

    classes: tuple[str, ...]
    target: float = 0.1
    window: int = 250
    gamma: float = 0.02
    #: One calibration per class, keyed by the class it scores. A score joins
    #: the band of the class that was *realised*, which is what makes each
    #: band a statement about that class rather than about the average bar.
    _bands: dict[str, OnlineConformal] = field(default_factory=dict, repr=False)
    #: The pooled band, for a class with no calibration of its own yet. A
    #: class that has never been realised cannot be given its own guarantee,
    #: and admitting it unconditionally makes the set vacuous for the one
    #: reason that is not evidence - so it is tested against the pooled
    #: quantile until it has a band, which is strictly the old behaviour.
    _pooled: OnlineConformal = field(init=False, repr=False)
    _counts: dict[str, dict[str, int]] = field(default_factory=dict, repr=False)
    #: Offers scored and offers that contained the outcome, per class and in
    #: total. Held here because the per-class figure is the one that was
    #: invisible while a single band carried the marginal guarantee.
    _seen: dict[str, int] = field(default_factory=dict, repr=False)
    _hits: dict[str, int] = field(default_factory=dict, repr=False)
    #: Bounded, because width is a running mean and not a history.
    _widths: deque[int] = field(default_factory=lambda: deque(maxlen=2_000), repr=False)

    def __post_init__(self) -> None:
        if len(self.classes) < 2:
            raise ValueError(f"classes={self.classes}: a set over one class says nothing")
        self._bands = {
            name: OnlineConformal(target=self.target, window=self.window, gamma=self.gamma)
            for name in self.classes
        }
        self._pooled = OnlineConformal(target=self.target, window=self.window, gamma=self.gamma)

    @property
    def ready(self) -> bool:
        """True once any class can be excluded.

        Not every class: a rare one calibrates slowly, and waiting for it
        would withhold the statement that the common ones are established.
        An uncalibrated class is admitted rather than excluded, so a set is
        only ever too wide while this is warming.
        """
        return self._pooled.ready or any(band.ready for band in self._bands.values())

    @property
    def coverage(self) -> float:
        """Marginal realised coverage: the share of outcomes the live set held.

        **Read `coverage_of` beside it, always.** This number was 90.0% while
        the rarest class was covered 6.0% of the time, because a marginal
        figure over an imbalanced set of classes is the majority's figure.
        """
        total = sum(self._seen.values())
        if total == 0:
            return math.nan
        return sum(self._hits.values()) / total

    def coverage_of(self, name: str) -> float:
        """Realised coverage for one class: of the times it happened, how
        often the set offered beforehand contained it. `nan` before it has
        happened at all."""
        seen = self._seen.get(name, 0)
        if seen == 0:
            return math.nan
        return self._hits.get(name, 0) / seen

    @property
    def width(self) -> float:
        """Mean size of the sets offered. A guarantee with no width is a
        guarantee with no content, so this is reported with the coverage."""
        if not self._widths:
            return math.nan
        return sum(self._widths) / len(self._widths)

    def probabilities(self, context: str) -> dict[str, float]:
        """The tally for one context as shares. Uniform when unseen, which is
        the only honest prior: it makes the first sets the full set rather
        than a confident guess from no data."""
        counts = self._counts.get(context, {})
        total = sum(counts.values())
        if total == 0:
            return dict.fromkeys(self.classes, 1.0 / len(self.classes))
        return {c: counts.get(c, 0) / total for c in self.classes}

    def predict(self, context: str) -> frozenset[str]:
        """The classes their own bands admit. Empty only before any is ready,
        which a caller must read as "no statement", never as "no outcome"."""
        if not self.ready:
            return frozenset()
        share = self.probabilities(context)
        admitted = set()
        for name in self.classes:
            band = self._bands[name].band
            if math.isnan(band):
                # No calibration of its own: fall back to the pooled quantile
                # rather than admitting it outright, which would widen the set
                # for the one reason that is not evidence.
                band = self._pooled.band
            if math.isnan(band) or 1.0 - share[name] <= band:
                admitted.add(name)
        # **Never empty once ready.** A quantile the adaptation has tightened
        # can admit nothing, and an empty set would read as "no outcome is
        # possible" when it means "the bands are too tight to name one". The
        # most likely class is the floor.
        return frozenset(admitted) or frozenset({max(share, key=lambda c: share[c])})

    def observe(self, context: str, realised: str) -> None:
        """Score the live set against the outcome, then learn from it.

        Scoring first is the same no-lookahead rule `OnlineConformal.observe`
        states: the set judged is the one a caller could have acted on.
        """
        if realised not in self.classes:
            return
        share = self.probabilities(context)
        offered = self.predict(context)
        if offered:
            self._seen[realised] = self._seen.get(realised, 0) + 1
            self._hits[realised] = self._hits.get(realised, 0) + int(realised in offered)
            self._widths.append(len(offered))
        # The score joins the realised class's own band, which is the whole
        # difference from a single pooled quantile.
        self._bands[realised].observe(1.0 - share[realised])
        self._pooled.observe(1.0 - share[realised])
        self._counts.setdefault(context, {})
        self._counts[context][realised] = self._counts[context].get(realised, 0) + 1
