"""The k-nearest-neighbours direction vote: its definition, causality, and that it reads."""

from __future__ import annotations

import functools
import itertools
import math
import random
from collections import Counter

import pytest

from till_infinity.indicators.knn import NearestNeighbours, classify, source_price

#: Two classes on a plane, small enough to check every distance by hand.
POINTS = [(0, 0), (-5, 0), (-5, 5), (-5, -5), (0, 5), (0, -5), (8, 3), (8, -3)]
CLASSES = [1, 1, 1, 1, 2, 2, 2, 2]


@pytest.mark.parametrize(
    ("k", "query", "expected"),
    [
        (1, (5, 0), 1),
        (1, (1, 1), 1),
        (1, (-2, 1), 1),
        (5, (5, 0), 2),
        (5, (1, 1), 2),
        (5, (-2, 1), 1),
    ],
)
def test_the_vote_matches_hand_counted_manhattan_neighbours(k, query, expected) -> None:
    """Six queries whose neighbours can be counted on paper.

    (1, 1) at k=5 is the case to check first if this fails: its neighbours are
    at 2, 5, 7, 7 and 9, the two at 7 tie and the earlier row (label 1) is taken,
    which leaves labels 1, 2, 1, 2, 2 and a vote of 2.
    """
    assert classify(POINTS, CLASSES, query, k, "manhattan") == expected


def test_a_tied_count_goes_to_the_lowest_label() -> None:
    """Two up and two down among four neighbours reads down, not up or flat.

    A rule reading this must know a tie is a down vote; if this fails the
    indicator's bias on ties has changed sign.
    """
    rows = [(0.0,), (1.0,), (2.0,), (3.0,)]
    assert classify(rows, [1, -1, 1, -1], (1.5,), 4) == -1
    assert classify(rows, [1, 1, -1, -1], (0.0,), 3) == 1


def _walk(n: int, seed: int, price: float = 20_000.0, phi: float = 0.0) -> list[float]:
    """Closes at index scale whose log returns are AR(1) with coefficient `phi`."""
    rng = random.Random(seed)
    out, last = [], 0.0
    for _ in range(n):
        last = phi * last + rng.gauss(0.0, 0.002)
        price *= math.exp(last)
        out.append(price)
    return out


def _bars(closes: list[float], seed: int) -> list[tuple[float, float, float, float]]:
    """OHLC bars on those closes: open at the last close, half-normal wicks of sd 0.1%."""
    rng = random.Random(seed)
    out, previous = [], closes[0]
    for close in closes:
        top, bottom = max(previous, close), min(previous, close)
        high = top * (1 + abs(rng.gauss(0.0, 0.001)))
        out.append((previous, high, bottom * (1 - abs(rng.gauss(0.0, 0.001))), close))
        previous = close
    return out


def _hlc3(bar) -> float:
    return (bar[1] + bar[2] + bar[3]) / 3


def _brute(bars, k: int, window: int, lags: int) -> list[float]:
    """The hlc3 definition recomputed from scratch at every bar, with no incremental state."""
    features = [math.log(_hlc3(b) / _hlc3(a)) for a, b in itertools.pairwise(bars)]
    moves = [math.log(b[3] / a[3]) for a, b in itertools.pairwise(bars)]
    out = [math.nan]
    for t in range(len(features)):
        # A vector ending at return i is labelled by the close move i + 1, so i + 1 <= t.
        labelled = [
            (features[i - lags + 1 : i + 1], (moves[i + 1] > 0) - (moves[i + 1] < 0))
            for i in range(lags - 1, t)
        ]
        if len(labelled) < k or t < lags - 1:
            out.append(math.nan)
            continue
        columns = list(zip(*(row for row, _ in labelled), strict=True))
        means = [sum(c) / len(c) for c in columns]
        sds = [
            math.sqrt(sum((x - m) ** 2 for x in c) / len(c))
            for c, m in zip(columns, means, strict=True)
        ]

        def z(row, means=means, sds=sds):
            return [(x - m) / s for x, m, s in zip(row, means, sds, strict=True)]

        kept = labelled[-window:]
        # Ring slot of each kept vector, which is what breaks a distance tie.
        slots = [(len(labelled) - len(kept) + j) % window for j in range(len(kept))]
        query = z(features[t - lags + 1 : t + 1])
        scored = sorted(
            (math.dist(query, z(row)), slot, label)
            for (row, label), slot in zip(kept, slots, strict=True)
        )
        votes = Counter(label for _, _, label in scored[:k])
        top = max(votes.values())
        out.append(float(min(lab for lab, n in votes.items() if n == top)))
    return out


def _same(a: list[float], b: list[float]) -> bool:
    """Equal element by element, counting two `nan`s as equal."""
    return len(a) == len(b) and all(
        (math.isnan(x) and math.isnan(y)) or x == y for x, y in zip(a, b, strict=True)
    )


def _run(bars, **kwargs) -> list[float]:
    knn = NearestNeighbours(**kwargs)
    out = []
    for bar in bars:
        knn.update_raw(*bar)
        out.append(knn.value if knn.initialized else math.nan)
    return out


def test_the_incremental_vote_equals_the_definition_recomputed_bar_by_bar() -> None:
    """Every bar's vote against a from-scratch recomputation, through a full window wrap.

    The window (7) is far shorter than the series so the ring overwrites
    itself many times. A failure here means the indicator no longer computes
    its stated definition: scaling, labelling, ring order or the tie rule.
    """
    bars = _bars(_walk(400, seed=3), seed=3)
    got = _run(bars, k=3, window=7, lags=2)
    want = _brute(bars, k=3, window=7, lags=2)
    assert sum(not math.isnan(v) for v in want) > 390
    for t, (a, b) in enumerate(zip(got, want, strict=True)):
        assert (math.isnan(a) and math.isnan(b)) or a == b, f"bar {t}: {a} against {b}"


def test_hlc3_is_the_mean_of_high_low_and_close_at_index_scale() -> None:
    """The default source is (h + l + c) / 3, and its log change is the first feature.

    At 20,000 a source swapped for the close or for ohlc4 moves this by points.
    """
    bar = (20_010.0, 20_060.0, 19_940.0, 20_030.0)
    assert source_price("hlc3", *bar) == pytest.approx(20_010.0, abs=1e-9)
    assert source_price("ohlc4", *bar) == pytest.approx(20_010.0, abs=1e-9)
    assert source_price("close", *bar) == 20_030.0
    knn = NearestNeighbours(lags=1)
    knn.update_raw(19_990.0, 20_000.0, 19_970.0, 19_985.0)
    knn.update_raw(*bar)
    assert knn.features == pytest.approx((math.log(20_010.0 / (59_955.0 / 3)),), abs=1e-15)


def test_the_source_option_changes_the_vote_on_bars_with_wicks() -> None:
    """`close` and `hlc3` read different features, so on wicked bars their votes differ.

    The control that `source` is wired: if every vote matched, the option would
    be decoration. Both still read both directions.
    """
    bars = _bars(_walk(1_500, seed=21), seed=21)
    close, hlc3 = _run(bars, window=300, source="close"), _run(bars, window=300)
    differ = sum(a != b for a, b in zip(close, hlc3, strict=True) if not math.isnan(a))
    assert differ > 100, f"close and hlc3 differed on only {differ} bars"
    assert {-1.0, 1.0} <= set(hlc3) - {math.nan}


def test_the_candle_source_carries_body_and_wicks_per_bar() -> None:
    """`candle` gives four numbers per bar: source return, log body, log upper and lower wick."""
    knn = NearestNeighbours(lags=1, source="candle")
    knn.update_raw(100.0, 101.0, 99.0, 100.0)
    knn.update_raw(100.0, 103.0, 98.0, 102.0)
    want = (math.log(1.02), math.log(1.02), math.log(103 / 102), math.log(100 / 98))
    assert knn.features == pytest.approx(want, abs=1e-15)


def test_changing_a_later_bar_never_changes_an_earlier_vote() -> None:
    """The vote at bar t depends on bars up to t only.

    A label is the sign of the next close move, so an off-by-one that labels a
    vector with its own bar's future shows here as earlier votes moving. The
    last assertion is the control: the edit does reach the votes after it.
    """
    bars = _bars(_walk(400, seed=8), seed=8)
    edited = list(bars)
    edited[250:] = [
        tuple(x * (1.03 if i % 2 else 1 / 1.03) for x in b) for i, b in enumerate(bars[250:])
    ]
    before, after = _run(bars), _run(edited)
    assert _same(before[:250], after[:250])
    assert not _same(before[250:], after[250:])


def _hit_rate(bars, **kwargs) -> float:
    votes = _run(bars, **kwargs)
    hits = total = 0
    for t in range(1, len(bars) - 1):
        if math.isnan(votes[t]):
            continue
        move = math.log(bars[t + 1][3] / bars[t][3])
        total += 1
        hits += votes[t] == ((move > 0) - (move < 0))
    return hits / total


def test_it_votes_a_planted_reversal_and_not_the_same_returns_shuffled() -> None:
    """On close returns with lag-one correlation -0.6 the vote calls the next sign.

    The sign flips about 70% of the time on that process, and the vote should
    find most of it. The same returns in shuffled order carry no order to find,
    and the hit rate falls to a coin's - so a high first number is the
    pattern, not a vote that is always right on any series.
    """
    planted = _walk(3_000, seed=1, phi=-0.6)
    returns = [math.log(b / a) for a, b in itertools.pairwise(planted)]
    random.Random(2).shuffle(returns)
    shuffled = [planted[0]]
    for r in returns:
        shuffled.append(shuffled[-1] * math.exp(r))

    reads = _hit_rate(_bars(planted, seed=1), window=300)
    coin = _hit_rate(_bars(shuffled, seed=1), window=300)
    assert reads > 0.62, f"planted reversal read at {reads:.3f}"
    assert abs(coin - 0.5) < 0.04, f"shuffled returns read at {coin:.3f}"


def test_the_constructor_refuses_a_vote_wider_than_its_window() -> None:
    """k neighbours cannot be drawn from fewer than k rows."""
    with pytest.raises(ValueError, match="k <= window"):
        NearestNeighbours(k=10, window=5)
    NearestNeighbours(k=5, window=5)


def test_reset_forgets_every_neighbour() -> None:
    """After `reset()` the indicator warms up again and then reads as if new."""
    bars = _bars(_walk(200, seed=4), seed=4)
    knn = NearestNeighbours(window=50)
    for bar in bars:
        knn.update_raw(*bar)
    knn.reset()
    assert not knn.initialized
    assert math.isnan(knn.value)
    again = []
    for bar in bars:
        knn.update_raw(*bar)
        again.append(knn.value if knn.initialized else math.nan)
    assert _same(again, _run(bars, window=50))


#: The library comparisons: the source's defaults, at index scale, on hlc3.
K, WINDOW, LAGS = 5, 1000, 3


@functools.cache
def _compared() -> tuple[list, list[float]]:
    """Bars and our vote per bar, shared by both library comparisons."""
    bars = _bars(_walk(2_000, seed=12), seed=12)
    return bars, _run(bars, k=K, window=WINDOW, lags=LAGS)


def _labelled(bars):
    """Per bar t: the query ending at t, and every (vector, label) pair labelled by t."""
    features = [math.log(_hlc3(b) / _hlc3(a)) for a, b in itertools.pairwise(bars)]
    moves = [math.log(b[3] / a[3]) for a, b in itertools.pairwise(bars)]
    rows = [tuple(features[i - LAGS + 1 : i + 1]) for i in range(LAGS - 1, len(features))]
    labels = [(r > 0) - (r < 0) for r in moves[LAGS:]]
    # rows[j] ends at move j + LAGS - 1 and is labelled by close move j + LAGS, so
    # at bar t the query is rows[t - LAGS] and only rows[: t - LAGS] carry a label.
    for t in range(LAGS, len(bars)):
        yield t, rows[t - LAGS], rows[: t - LAGS], labels[: t - LAGS]


def _ambiguous(np, query, rows) -> bool:
    """The k-th and (k+1)-th nearest are within 1e-9, so which is chosen is rounding."""
    distances = np.sort(np.linalg.norm(rows - query, axis=1))
    return len(distances) > K and distances[K] - distances[K - 1] <= 1e-9 * distances[K]


def _report(agree: int, compared: int, ambiguous: int) -> str:
    rate = agree / compared if compared else math.nan
    return f"agreed on {agree} of {compared} bars ({rate:.2%}); {ambiguous} near-tied, excluded"


def test_the_vote_agrees_with_a_brute_force_library_classifier_bar_for_bar() -> None:
    """scikit-learn's uniform-weight k-NN, refitted every bar on the same causal window.

    Matched: hlc3 features, close labels, k=5, the 1,000-row window, Euclidean, and a
    scaler fitted on every labelled row so far (population sd, as ours). Not
    matched: its Euclidean rounds differently, so bars whose k-th and (k+1)-th
    neighbours are within 1e-9 are counted and excluded. No count ties: two classes, odd k.
    """
    np = pytest.importorskip("numpy")
    preprocessing = pytest.importorskip("sklearn.preprocessing")
    neighbors = pytest.importorskip("sklearn.neighbors")
    bars, ours = _compared()
    agree = compared = ambiguous = 0
    for t, query, rows, labels in _labelled(bars):
        if len(rows) < K:
            assert math.isnan(ours[t])
            continue
        scaler = preprocessing.StandardScaler().fit(np.asarray(rows))
        kept = scaler.transform(np.asarray(rows[-WINDOW:]))
        q = scaler.transform(np.asarray([query]))
        if _ambiguous(np, q[0], kept):
            ambiguous += 1
            continue
        model = neighbors.KNeighborsClassifier(K, algorithm="brute", metric="euclidean")
        compared += 1
        agree += float(model.fit(kept, labels[-WINDOW:]).predict(q)[0]) == ours[t]
    assert compared > 1_900, _report(agree, compared, ambiguous)
    assert agree == compared, _report(agree, compared, ambiguous)


def test_the_vote_agrees_with_an_online_library_classifier_bar_for_bar() -> None:
    """river's k-NN on an exact lazy search, fed each pair once its label is known.

    Matched: hlc3 features, close labels, k=5, a 1,000-row FIFO window (our ring),
    unweighted votes, and a distance scaled by every labelled row so far. Not
    matched: river breaks count ties by set order and returns an exact match
    outright (neither arises: two classes, odd k), and breaks distance ties by
    age where ours uses ring slot, so near-tied bars are counted and excluded.
    """
    np = pytest.importorskip("numpy")
    river_neighbors = pytest.importorskip("river.neighbors")
    bars, ours = _compared()
    scale = {"centre": [0.0] * LAGS, "width": [1.0] * LAGS}

    def scaled(x: dict) -> list[float]:
        return [(x[j] - scale["centre"][j]) / scale["width"][j] for j in range(LAGS)]

    model = river_neighbors.KNNClassifier(
        n_neighbors=K,
        engine=river_neighbors.LazySearch(
            window_size=WINDOW, dist_func=lambda a, b: math.dist(scaled(a), scaled(b))
        ),
        weighted=False,
    )
    agree = compared = ambiguous = fed = 0
    for t, query, rows, labels in _labelled(bars):
        for row, label in zip(rows[fed:], labels[fed:], strict=True):
            model.learn_one(dict(enumerate(row)), label)
        fed = len(rows)
        if len(rows) < K:
            continue
        matrix = np.asarray(rows)
        centre, width = matrix.mean(axis=0), matrix.std(axis=0)
        scale["centre"], scale["width"] = list(centre), list(width)
        if _ambiguous(
            np, (np.asarray(query) - centre) / width, (matrix[-WINDOW:] - centre) / width
        ):
            ambiguous += 1
            continue
        compared += 1
        agree += float(model.predict_one(dict(enumerate(query)))) == ours[t]
    assert compared > 1_900, _report(agree, compared, ambiguous)
    assert agree == compared, _report(agree, compared, ambiguous)
