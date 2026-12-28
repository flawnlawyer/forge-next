"""Changed score components are noticed although reward and summary were left alone (audit finding F9, second half)."""
import copy
from dataclasses import replace

import pytest

from forge.contracts.types import CheckResult, SandboxResult
from forge.evaluation import GatedReward, WeightedReward, check_results, compare_experiments, load_results, run_suite
from forge.evaluation.benchmark import summarize_trials
from forge.models import ScriptedProvider
from forge.sandbox import FakeSandbox

from eval_fakes import MemStore
from test_manifest import HW, INFO, pipeline
from test_optimizer_isolation import suite


class CustomReward(WeightedReward):
    """Its formula is unknown to FORGE."""

    def __call__(self, task, components):
        return 0.5


def recorded(tmp_path, reward=None, weights=None):
    """Task t1 has a wrong drawing, t2 a timeout; the others are fine."""
    def behaviour(request):
        behaviour.n += 1
        if behaviour.n == 3:
            return SandboxResult(ok=False, timed_out=True, error={"code": "sandbox_timeout", "message": "x", "details": {}})
        return SandboxResult(ok=True, duration_s=2.0, checks=[CheckResult("1", behaviour.n != 2)])
    behaviour.n = 0
    s = suite("t", 4)
    if weights:
        s.tasks = [replace(t, reward_weights=weights) for t in s.tasks]
    exp = run_suite(pipeline(ScriptedProvider(), sandbox=FakeSandbox(behaviour=behaviour), reward=reward), s, hardware=HW, model_info=INFO,
                    store=MemStore(), results_dir=str(tmp_path))
    exp, rows = load_results(exp.summary["results_file"])
    assert check_results(exp, rows) == []
    return exp, rows


def codes(exp, rows):
    return {r["code"] for r in check_results(exp, rows)}


@pytest.mark.parametrize("change", [
    lambda c: c.update(checks=0.0), lambda c: c.update(efficiency=0.1), lambda c: c.clear(), lambda c: c.pop("safety"), lambda c: c.update(checks="1"),
    lambda c: c.update(executed=c["checks"] - 1.0, checks=c["executed"])], ids=["weighted", "weight 0", "all", "one missing", "no number", "swapped"])
@pytest.mark.parametrize("reward", [None, GatedReward(), CustomReward()], ids=["weighted", "gated", "custom"])
def test_changed_components_make_the_record_invalid(tmp_path, reward, change):
    exp, rows = recorded(tmp_path, reward)
    change(rows[0]["metrics"]["components"])
    assert codes(exp, rows) & {"components_contradict", "summary_contradicts_rows"}
    assert compare_experiments(exp, exp, rows, rows)["classification"] == "invalid"


@pytest.mark.parametrize("reward,weights", [(GatedReward(), None), (WeightedReward({"checks": 1.0}), None), (None, {"checks": 3.0, "visual": 0.0}),
                                            (GatedReward(), {"checks": 3.0})])
def test_honest_records_with_other_rewards_are_sound(tmp_path, reward, weights):
    exp, rows = recorded(tmp_path, reward, weights)
    assert set(exp.summary["mean_components"]) == {"executed", "checks", "visual", "safety", "efficiency"}
    assert exp.summary["mean_components"]["checks"] == 0.5                  # 1, 0, none because of the timeout, 1


def test_record_without_component_means_is_checked_against_the_reward(tmp_path):
    """0.1.0rc2 has the manifest, but not the means."""
    exp, rows = recorded(tmp_path)
    del exp.summary["mean_components"]
    assert check_results(exp, rows) == []
    rows[0]["metrics"]["components"]["checks"] = 0.0
    assert codes(exp, rows) == {"components_contradict"}


def test_component_means_are_per_task():
    rows = [{"task_id": t, "repetition": r, "metrics": {"reward": v, "passed": False, "components": {"x": v}}}
            for t, r, v in (("a", 0, 1.0), ("a", 1, 0.0), ("b", 0, 1.0))]
    assert summarize_trials(rows)["mean_components"] == {"x": 0.75}


@pytest.mark.parametrize("noted", [None, 5, {}, {"checks": "x"}])
def test_damaged_means_never_crash(tmp_path, noted):
    exp, rows = recorded(tmp_path)
    exp.summary = copy.deepcopy(dict(exp.summary, mean_components=noted))
    assert codes(exp, rows) == (set() if noted is None else {"summary_contradicts_rows"})
