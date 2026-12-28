"""Small, dependency-free statistics for benchmark analysis.

Conventions:
  * Empty input raises :class:`ValidationError` (never silently returns 0).
  * ``stdev`` is the *sample* standard deviation (n - 1); it is 0.0 for a single value.
  * ``percentile`` uses linear interpolation between closest ranks (NumPy's default).
  * Two-sample functions compute **a - b** (``paired_bootstrap``, ``cohen_d``).
  * Reported intervals are ``mean_interval`` (Student's t). The bootstrap was used up to 0.1.0rc2 and stays available:
    with few tasks its intervals are too narrow (``evidence/f7/``).
  * Bootstrap is the percentile method with a seeded ``random.Random`` -> reproducible.
"""
from __future__ import annotations

import math
import random
from typing import Callable, List, NamedTuple, Optional, Sequence

from forge.contracts.errors import ValidationError

__all__ = ["mean", "stdev", "median", "percentile", "CI", "bootstrap_ci", "pass_at_k",
           "paired_bootstrap", "mean_interval", "t_quantile", "sign_test", "sign_test_counts", "cohen_d", "paired_effect_size"]


BOOTSTRAP_RESAMPLES = 2000          # reported intervals up to 0.1.0rc2
BOOTSTRAP_SEED = 0
INTERVAL_METHOD = "Student's t over tasks, cut at the possible range"
MIN_TASKS = 12                      # below this an interval needs a caution; chosen from evidence/f7/


def _values(xs: Sequence[float], what: str = "values") -> List[float]:
    vals = [float(x) for x in xs]
    if not vals:
        raise ValidationError("%s must not be empty" % what)
    for v in vals:
        if math.isnan(v):
            raise ValidationError("%s contain NaN" % what)
    return vals


def mean(xs: Sequence[float]) -> float:
    vals = _values(xs)
    return math.fsum(vals) / len(vals)


def stdev(xs: Sequence[float]) -> float:
    """Sample standard deviation (Bessel-corrected); 0.0 when n == 1."""
    vals = _values(xs)
    n = len(vals)
    if n < 2:
        return 0.0
    m = math.fsum(vals) / n
    return math.sqrt(math.fsum((v - m) ** 2 for v in vals) / (n - 1))


def percentile(xs: Sequence[float], q: float) -> float:
    """q-th percentile, q in [0, 100], linear interpolation between closest ranks."""
    if not 0.0 <= q <= 100.0:
        raise ValidationError("percentile q must be in [0, 100]", details={"q": q})
    vals = sorted(_values(xs))
    if len(vals) == 1:
        return vals[0]
    pos = (len(vals) - 1) * q / 100.0
    lo = math.floor(pos)
    hi = min(lo + 1, len(vals) - 1)
    frac = pos - lo
    return vals[lo] + (vals[hi] - vals[lo]) * frac


def median(xs: Sequence[float]) -> float:
    return percentile(xs, 50.0)


class CI(NamedTuple):
    """Point estimate and confidence interval."""
    estimate: float
    low: float
    high: float
    confidence: float


def bootstrap_ci(xs: Sequence[float], stat: Callable[[Sequence[float]], float] = mean, *,
                 confidence: float = 0.95, n_resamples: int = 2000, seed: int = 0) -> CI:
    """Percentile bootstrap CI of ``stat``. Deterministic for a given ``seed``."""
    vals = _values(xs)
    if not 0.0 < confidence < 1.0:
        raise ValidationError("confidence must be in (0, 1)")
    if n_resamples < 1:
        raise ValidationError("n_resamples must be >= 1")
    est = float(stat(vals))
    n = len(vals)
    if n == 1:
        return CI(est, est, est, confidence)
    rng = random.Random(seed)
    stats = []
    for _ in range(n_resamples):
        sample = [vals[rng.randrange(n)] for _ in range(n)]
        stats.append(float(stat(sample)))
    alpha = (1.0 - confidence) / 2.0
    return CI(est, percentile(stats, 100 * alpha), percentile(stats, 100 * (1 - alpha)),
              confidence)


def _t_tail(t: float, df: int) -> float:
    """P(T > t) for t >= 0 and Student's t with ``df`` degrees of freedom (Abramowitz & Stegun 26.7.3 and 26.7.4)."""
    theta = math.atan2(t, math.sqrt(df))
    c2, term, total = math.cos(theta) ** 2, 1.0, 0.0
    if df % 2:
        for k in range(1, (df - 1) // 2 + 1):
            total += term
            term *= c2 * (2 * k) / (2 * k + 1)
        inside = 2.0 / math.pi * (theta + math.sin(theta) * math.cos(theta) * total)
    else:
        for k in range(1, df // 2 + 1):
            total += term
            term *= c2 * (2 * k - 1) / (2 * k)
        inside = math.sin(theta) * total
    return (1.0 - inside) / 2.0


def t_quantile(p: float, df: int) -> float:
    """The ``p`` quantile (0.5 <= p < 1) of Student's t distribution."""
    if not 0.5 <= p < 1.0 or isinstance(df, bool) or not isinstance(df, int) or df < 1:
        raise ValidationError("t_quantile needs 0.5 <= p < 1 and an integer df >= 1", details={"p": p, "df": df})
    low, high = 0.0, 1.0
    while _t_tail(high, df) > 1.0 - p:
        low, high = high, high * 2.0
    for _ in range(100):
        mid = (low + high) / 2.0
        low, high = (mid, high) if _t_tail(mid, df) > 1.0 - p else (low, mid)
    return (low + high) / 2.0


def pass_at_k(n: int, c: int, k: int) -> float:
    """Unbiased pass@k estimator (Chen et al., 2021): 1 - C(n-c, k) / C(n, k).

    ``n`` samples drawn, ``c`` of them correct, ``k`` <= ``n``.
    Computed as a product for numerical stability.
    """
    if n < 1 or k < 1 or c < 0 or c > n or k > n:
        raise ValidationError("pass_at_k needs 1 <= k <= n and 0 <= c <= n",
                              details={"n": n, "c": c, "k": k})
    if n - c < k:
        return 1.0
    prod = 1.0
    for i in range(n - c + 1, n + 1):
        prod *= 1.0 - k / i
    return 1.0 - prod


def mean_interval(xs: Sequence[float], low: float, high: float, *, confidence: float = 0.95) -> Optional[CI]:
    """Student's t interval for the mean of ``xs``, cut at the range ``low`` to ``high`` that a mean can have.

    None if there are fewer than two values or all are equal: they then say nothing about the spread, and a width of
    zero would look like certainty."""
    vals = _values(xs)
    if not 0.0 < confidence < 1.0:
        raise ValidationError("confidence must be in (0, 1)")
    n = len(vals)
    if n < 2 or max(vals) - min(vals) < 1e-9:
        return None
    m, low, high = mean(vals), min(low, *vals), max(high, *vals)      # a custom score may leave the usual range
    half = t_quantile((1.0 + confidence) / 2.0, n - 1) * stdev(vals) / math.sqrt(n)
    return CI(m, max(low, m - half), min(high, m + half), confidence)


def interval_note(n: int, given: bool) -> Optional[str]:
    """What a reader must know about an interval over ``n`` tasks, or about its absence. None: nothing special."""
    if not given:
        return "no interval is given: %s, so the uncertainty cannot be estimated" % (
            "there is only one task" if n == 1 else "all %d tasks have the same value" % n)
    if n < MIN_TASKS:
        return ("the interval rests on %d tasks, fewer than %d: it can miss the true value more often than its 95%% says"
                % (n, MIN_TASKS))
    return None


def _paired(a: Sequence[float], b: Sequence[float]) -> List[float]:
    va, vb = _values(a, "a"), _values(b, "b")
    if len(va) != len(vb):
        raise ValidationError("paired samples must have equal length",
                              details={"len_a": len(va), "len_b": len(vb)})
    return [x - y for x, y in zip(va, vb)]


def paired_bootstrap(a: Sequence[float], b: Sequence[float], *, confidence: float = 0.95,
                     n_resamples: int = 2000, seed: int = 0) -> CI:
    """Bootstrap CI of the mean paired difference ``mean(a_i - b_i)`` (pairs resampled)."""
    return bootstrap_ci(_paired(a, b), mean, confidence=confidence, n_resamples=n_resamples,
                        seed=seed)


def sign_test_counts(n_pos: int, n_neg: int) -> float:
    """Exact two-sided binomial sign-test p-value for ``n_pos`` vs ``n_neg`` (ties dropped)."""
    if n_pos < 0 or n_neg < 0:
        raise ValidationError("counts must be non-negative")
    n = n_pos + n_neg
    if n == 0:
        return 1.0
    k = min(n_pos, n_neg)
    tail = math.fsum(math.comb(n, i) for i in range(k + 1)) / (2 ** n)
    return min(1.0, 2.0 * tail)


def sign_test(a: Sequence[float], b: Sequence[float], *, tol: float = 1e-12) -> float:
    """Exact two-sided sign test on paired samples; |a_i - b_i| <= tol counts as a tie."""
    d = _paired(a, b)
    return sign_test_counts(sum(1 for x in d if x > tol), sum(1 for x in d if x < -tol))


def cohen_d(a: Sequence[float], b: Sequence[float]) -> float:
    """Cohen's d for independent samples: (mean(a) - mean(b)) / pooled sample SD.

    Returns 0.0 when both the difference and the pooled SD are 0, and +/-inf when only the
    SD is 0.
    """
    va, vb = _values(a, "a"), _values(b, "b")
    na, nb = len(va), len(vb)
    if na + nb < 3:
        raise ValidationError("cohen_d needs at least 3 values in total")
    diff = mean(va) - mean(vb)
    pooled = math.sqrt(((na - 1) * stdev(va) ** 2 + (nb - 1) * stdev(vb) ** 2) / (na + nb - 2))
    if pooled == 0.0:
        return 0.0 if diff == 0.0 else math.copysign(math.inf, diff)
    return diff / pooled


def paired_effect_size(a: Sequence[float], b: Sequence[float]) -> Optional[float]:
    """Cohen's d_z for paired samples: mean(a - b) / sd(a - b). None if undefined."""
    d = _paired(a, b)
    if len(d) < 2:
        return None
    sd = stdev(d)
    m = mean(d)
    if sd == 0.0:
        return 0.0 if m == 0.0 else None
    return m / sd
