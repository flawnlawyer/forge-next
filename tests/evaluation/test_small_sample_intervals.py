"""Intervals over few tasks: a better method, a stated minimum, and never one of zero width (audit finding F7)."""
import json
import random
from pathlib import Path

import pytest

from forge.evaluation import check_results, compare_experiments, load_results, render_markdown, stats
from forge.optimize import BestOfN

from test_comparison import codes, compare, experiment

EVIDENCE = Path(__file__).resolve().parents[2] / "evidence" / "f7" / "interval_coverage.json"


def pair(differences, **kw):
    """Two runs whose tasks differ by exactly these amounts."""
    a = experiment([[0.25]] * len(differences), repetitions=1, **kw)
    return a, experiment([[0.25 + d] for d in differences], repetitions=1, optimizer=BestOfN(threshold=0.0), **kw)


def test_two_tasks_never_give_a_certain_looking_interval():
    r = compare(*pair([0.5, 0.5]))
    assert r["classification"] == "paired" and r["diff"] == 0.5
    assert r["diff_ci95"] is None and "few_tasks" in codes(r, "caution")


def test_an_interval_for_no_difference_misses_zero_as_often_as_it_says():
    """The audit measured 10.0% for 5 tasks. Student's t is exact here: 5%, with a simulation error of 0.4 points."""
    rng = random.Random(1)
    missed = 0
    for _ in range(3000):
        ci = stats.mean_interval([rng.gauss(0.0, 0.1) for _ in range(5)], -1.0, 1.0)
        missed += not ci.low <= 0.0 <= ci.high
    assert 0.035 < missed / 3000 < 0.065


def test_minimum_number_of_tasks():
    spread = [0.1, 0.4]
    few, enough = (compare(*pair((spread * 6)[:n])) for n in (stats.MIN_TASKS - 1, stats.MIN_TASKS))
    assert few["diff_ci95"] and "few_tasks" in codes(few, "caution") and "few_tasks" not in codes(enough)
    assert enough["interval_method"] == stats.INTERVAL_METHOD and enough["diff_ci95"][0] < 0.25 < enough["diff_ci95"][1]


def test_equal_differences_give_no_interval_at_any_size():
    r = compare(*pair([0.5] * 13))
    assert r["diff_ci95"] is r["interval_method"] is None and "no_interval" in codes(r, "caution") and r["sign_test_p"] < 0.001


def test_summary_and_report_carry_the_caution(tmp_path):
    exp, trials = experiment([[0.2], [0.6], [0.4]], repetitions=1, results_dir=tmp_path)
    s = exp.summary
    assert s["reward_ci95"][0] == 0.0 and s["reward_ci95"][1] == pytest.approx(0.4 + 4.302653 * 0.2 / 3 ** 0.5)      # t(0.975, 2), cut at 0
    assert s["pass_rate_ci95"] is None and set(s["intervals"]["cautions"]) == {"mean_reward", "pass_rate"}
    text = render_markdown(exp, trials)
    assert "**Caution:** the interval rests on 3 tasks" in text and "all 3 tasks have the same value" in text
    assert any("rests on 3 tasks" in x for x in exp.limitations)
    assert check_results(*load_results(s["results_file"])) == []


def test_mean_interval_arithmetic():
    ci = stats.mean_interval([1.0, 2.0, 3.0, 4.0], -100, 100)
    assert ci.estimate == 2.5 and ci.high - 2.5 == pytest.approx(3.182446 * (5 / 3) ** 0.5 / 2) == pytest.approx(2.5 - ci.low)
    assert stats.mean_interval([0.3], 0, 1) is None and stats.mean_interval([0.1 + 0.2, 0.3], 0, 1) is None
    assert stats.mean_interval([5.0, 7.0], 0, 1).high >= 7.0                    # outside the usual range: never upside down


@pytest.mark.parametrize("p,df,want", [(0.975, 1, 12.7062), (0.975, 2, 4.30265), (0.975, 4, 2.77645), (0.975, 23, 2.06866), (0.95, 10, 1.81246)])
def test_t_quantiles_from_tables(p, df, want):
    assert stats.t_quantile(p, df) == pytest.approx(want, rel=1e-5)


def test_the_evidence_supports_the_choice():
    data = json.loads(EVIDENCE.read_text(encoding="utf-8"))
    worst = {}
    for c in data["cells"]:
        for m in ("percentile", "student_t"):
            worst[m, c["tasks"]] = max(worst.get((m, c["tasks"]), 0), round(100 * c[m]["miss_with_spread"], 1))
    assert "SIMULATION" in data["kind"] and data["sims"] == 2000
    assert [worst["percentile", n] for n in (5, 10, 24)] == [18.7, 12.4, 7.7] and [worst["student_t", n] for n in (5, 10, 24)] == [8.8, 7.9, 6.6]
    assert max(v for (m, n), v in worst.items() if m == "student_t" and n >= stats.MIN_TASKS) == 7.4
