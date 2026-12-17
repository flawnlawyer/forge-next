import math

import pytest

from forge.contracts.errors import ValidationError
from forge.evaluation import stats as s


def test_mean_stdev_median_hand_values():
    xs = [2, 4, 4, 4, 5, 5, 7, 9]
    assert s.mean(xs) == 5.0
    # sum of squared deviations = 32, n-1 = 7
    assert s.stdev(xs) == pytest.approx(math.sqrt(32 / 7))
    assert s.median(xs) == 4.5
    assert s.median([3, 1, 2]) == 2
    assert s.stdev([42]) == 0.0


def test_percentile_linear_interpolation():
    xs = [1, 2, 3, 4]
    assert s.percentile(xs, 0) == 1
    assert s.percentile(xs, 100) == 4
    assert s.percentile(xs, 25) == pytest.approx(1.75)   # pos = 3*0.25 = 0.75
    assert s.percentile(xs, 90) == pytest.approx(3.7)    # pos = 2.7
    assert s.percentile([5], 37) == 5
    with pytest.raises(ValidationError):
        s.percentile(xs, 101)


def test_empty_and_nan_rejected():
    for fn in (s.mean, s.stdev, s.median):
        with pytest.raises(ValidationError):
            fn([])
    with pytest.raises(ValidationError):
        s.mean([1, float("nan")])


def test_pass_at_k_known_values():
    # n=5, c=2, k=1 -> c/n
    assert s.pass_at_k(5, 2, 1) == pytest.approx(0.4)
    # n=5, c=2, k=2 -> 1 - C(3,2)/C(5,2) = 1 - 3/10
    assert s.pass_at_k(5, 2, 2) == pytest.approx(0.7)
    # n=10, c=3, k=5 -> 1 - C(7,5)/C(10,5) = 1 - 21/252
    assert s.pass_at_k(10, 3, 5) == pytest.approx(1 - 21 / 252)
    assert s.pass_at_k(4, 0, 2) == 0.0
    assert s.pass_at_k(4, 3, 2) == 1.0          # n - c < k
    assert s.pass_at_k(3, 3, 3) == 1.0
    for bad in ((0, 0, 1), (3, 4, 1), (3, 1, 4), (3, 1, 0)):
        with pytest.raises(ValidationError):
            s.pass_at_k(*bad)


def test_pass_at_k_matches_comb_formula():
    for n in range(1, 12):
        for c in range(n + 1):
            for k in range(1, n + 1):
                exact = 1.0 if n - c < k else 1 - math.comb(n - c, k) / math.comb(n, k)
                assert s.pass_at_k(n, c, k) == pytest.approx(exact, abs=1e-12)


def test_bootstrap_ci_deterministic_and_sane():
    xs = [0.1, 0.4, 0.35, 0.8, 0.5, 0.65, 0.2, 0.9]
    a = s.bootstrap_ci(xs, seed=1)
    b = s.bootstrap_ci(xs, seed=1)
    assert a == b
    assert a.estimate == pytest.approx(s.mean(xs))
    assert a.low < a.estimate < a.high
    assert 0.1 <= a.low and a.high <= 0.9
    assert s.bootstrap_ci([0.5, 0.5, 0.5]).low == 0.5
    one = s.bootstrap_ci([0.3])
    assert (one.low, one.high) == (0.3, 0.3)
    wide = s.bootstrap_ci(xs, confidence=0.99, seed=1)
    assert wide.low <= a.low and wide.high >= a.high
    with pytest.raises(ValidationError):
        s.bootstrap_ci(xs, confidence=1.0)


def test_bootstrap_ci_coverage_of_constant_shift():
    # mean of n uniform 0..1 ~ 0.5; CI should contain 0.5 for a large symmetric sample
    xs = [i / 99 for i in range(100)]
    ci = s.bootstrap_ci(xs, seed=3)
    assert ci.low < 0.5 < ci.high
    assert ci.high - ci.low == pytest.approx(2 * 1.96 * s.stdev(xs) / 10, rel=0.15)


def test_paired_bootstrap_direction_and_ci():
    a = [0.9, 0.8, 0.7, 0.95, 0.85]
    b = [0.5, 0.4, 0.6, 0.55, 0.45]
    ci = s.paired_bootstrap(a, b, seed=0)
    assert ci.estimate == pytest.approx(0.34)        # mean(a - b)
    assert 0 < ci.low <= ci.estimate <= ci.high
    with pytest.raises(ValidationError):
        s.paired_bootstrap([1, 2], [1])


def test_sign_test_exact_binomial():
    # 8 positive, 2 negative: P(X<=2 | n=10) = (1+10+45)/1024 = 56/1024; two-sided 112/1024
    assert s.sign_test_counts(8, 2) == pytest.approx(112 / 1024)
    assert s.sign_test_counts(5, 5) == 1.0
    assert s.sign_test_counts(0, 0) == 1.0
    # 6 of 6: 2 * (1/64)
    assert s.sign_test_counts(6, 0) == pytest.approx(2 / 64)
    a = [1, 2, 3, 4, 5, 6]
    b = [0, 1, 2, 3, 4, 6]   # 5 positive, 1 tie
    assert s.sign_test(a, b) == pytest.approx(2 / 32)


def test_cohen_d_hand_value():
    a = [2, 4, 6]       # mean 4, var 4
    b = [1, 3, 5]       # mean 3, var 4
    assert s.cohen_d(a, b) == pytest.approx(0.5)
    assert s.cohen_d(b, a) == pytest.approx(-0.5)
    assert s.cohen_d([1, 1], [1, 1]) == 0.0
    assert s.cohen_d([2, 2], [1, 1]) == math.inf
    with pytest.raises(ValidationError):
        s.cohen_d([1], [2])


def test_paired_effect_size():
    assert s.paired_effect_size([3, 5, 7], [1, 2, 3]) == pytest.approx(3 / 1.0)   # d = 2,3,4
    assert s.paired_effect_size([1], [0]) is None
    assert s.paired_effect_size([1, 1], [1, 1]) == 0.0
