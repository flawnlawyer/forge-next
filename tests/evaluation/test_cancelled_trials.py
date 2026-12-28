"""Cancelled trials: marked, counted, kept, left out of the averages, and never allowed to disappear."""
import copy
import glob
import json
from pathlib import Path

import pytest

from forge.contracts.errors import CodeExtractionError, JobCancelled, ModelTimeout
from forge.evaluation import _outcomes, check_results, compare_experiments, load_results, render_markdown, run_suite
from forge.evaluation.benchmark import summarize_trials
from forge.optimize import BestOfN, SingleShot

from eval_fakes import FakeGenerator, ListSink, MemStore
from test_optimizer_isolation import HW, suite

ROOT = Path(__file__).resolve().parents[2]
PUBLISHED = sorted(glob.glob(str(ROOT / "benchmarks" / "results" / "*.json")))


def bench(outcome, *, n=3, optimizer=None, budget=1, tmp_path=None, **kw):
    st = MemStore()
    exp = run_suite(FakeGenerator(outcome), suite("t", n), optimizer=optimizer, budget=budget, hardware=HW, store=st,
                    results_dir=str(tmp_path) if tmp_path else None, **kw)
    return exp, st


def cut_after_first(target, rewards):
    """Rewards per task; the second candidate of ``target`` is stopped by a cancellation."""
    calls = []

    def outcome(task, seed):
        calls.append(task.id)
        if task.id == target and calls.count(target) == 2:
            raise JobCancelled("stop")
        return rewards[task.id], rewards[task.id] >= 0.99
    return outcome, lambda: calls.count(target) >= 2


def only_t1_stopped():
    """The strategy asks before each candidate whether to stop; only the fourth answer, inside t1, is yes."""
    asked = []
    return bench(lambda t, s: (0.5, False), optimizer=BestOfN(2, cancel=lambda: asked.append(1) or len(asked) == 4), budget=2)


def partial(tmp_path=None, sink=None):
    outcome, cancel = cut_after_first("t1", {"t0": 1.0, "t1": 0.4, "t2": 0.2})
    return bench(outcome, optimizer=BestOfN(2), budget=2, cancel=cancel, tmp_path=tmp_path, sink=sink)


def test_partial_trial_is_cancelled_not_failed_and_not_averaged(tmp_path):
    sink = ListSink()
    exp, st = partial(tmp_path, sink)
    assert [t.metrics["outcome"] for t in st.trials] == ["completed", "cancelled"] and exp.status == "cancelled"
    s = exp.summary
    assert s["trial_outcomes"] == {"completed": 1, "failed": 0, "timed_out": 0, "cancelled": 1, "infrastructure_failed": 0, "not_started": 1}
    assert s["mean_reward"] == 1.0 and s["pass_rate"] == 1.0 and s["n_trials"] == s["trials_completed"] == 1 and set(s["per_task"]) == {"t0"}
    assert s["denominators"]["mean_reward"] == s["denominators"]["pass_rate"] == {"tasks": 1, "trials": 1}
    assert s["denominators"]["trial_wall_s"] == {"trials": 1}
    # what was seen is kept: the row, its partial reward, its candidates and seeds, the stored run
    m = st.trials[1].metrics
    assert m["reward"] == 0.4 and m["candidates"] == 1 and len(m["candidate_requests"]) == 2 and m["seed_audit"]["cut_short"]
    assert len(st.runs) == 2
    missing, = s["missing_results"]["cancelled"]
    assert (missing["task_id"], missing["partial_reward"], missing["recorded_in"]) == ("t1", 0.4, "rows")
    assert [e.data["outcome"] for e in sink.events if e.kind == "benchmark.trial"] == ["completed", "cancelled"]
    saved, rows = load_results(s["results_file"])
    assert len(rows) == 2 and check_results(saved, rows) == [] and saved.summary["trial_outcomes"] == s["trial_outcomes"]


def test_report_shows_counts_denominators_and_the_possible_bias():
    exp, st = partial()
    s, text = exp.summary, render_markdown(exp, st.trials)
    # t0 passed, t1 cut short, t2 never started: 1/3 if both missing ones had failed, 3/3 if both had passed
    assert s["missing_results"]["pass_rate_if_all_missing_failed_or_passed"] == [pytest.approx(1 / 3), 1.0]
    assert s["missing_results"]["tasks_without_result"] == ["t1", "t2"]
    for part in ("Trials: 1 completed, 0 failed, 0 timed out, 1 cancelled, 0 infrastructure failed, 1 not started",
                 "Averages are over 1 finished trial(s) of 1 task(s)", "Cancellation may not be random", "0.333 if every missing trial had failed",
                 "absent from every average: t1, t2", "| t1 | 0 | 1 |"):
        assert part in text, part
    assert any("may not be random" in x for x in exp.limitations)


def test_trial_without_any_candidate_is_counted_and_kept():
    def outcome(task, seed):
        if task.id == "t1":
            raise JobCancelled("stop")
        return 0.5, False
    exp, st = bench(outcome)
    s = exp.summary
    assert len(st.trials) == 1 and s["trial_outcomes"]["cancelled"] == s["trial_outcomes"]["not_started"] == 1
    assert s["interrupted_trial"]["outcome"] == "cancelled" and s["interrupted_trial"]["candidate_requests"]
    kept, = s["missing_results"]["cancelled"]
    assert kept["recorded_in"] == "summary.interrupted_trial" and kept["partial_reward"] is None and kept["wall_s"] >= 0
    assert check_results(exp, st.trials) == [] and "| t1 | 0 | 0 |" in render_markdown(exp, st.trials)


@pytest.mark.parametrize("optimizer", [None, SingleShot])
def test_failures_and_timeouts_still_count(optimizer):
    def outcome(task, seed):
        if task.id == "t1":
            raise ModelTimeout("slow")
        if task.id == "t2":
            raise CodeExtractionError("no code in the answer")       # an outage has its own outcome
        return 1.0, True
    exp, st = bench(outcome, optimizer=optimizer() if optimizer else None)
    assert [t.metrics["outcome"] for t in st.trials] == ["completed", "timed_out", "failed"] and exp.status == "completed"
    assert exp.summary["mean_reward"] == pytest.approx(1 / 3) and exp.summary["denominators"]["pass_rate"] == {"tasks": 3, "trials": 3}
    assert "missing_results" not in exp.summary and "may not be random" not in render_markdown(exp, st.trials)


@pytest.mark.parametrize("metrics,want", [
    ({"sandbox_ok": True}, "completed"), ({"sandbox_ok": None}, "completed"), ({"sandbox_ok": False}, "failed"),
    ({"sandbox_ok": False, "sandbox_timed_out": True}, "timed_out"), ({"error": {"code": "sandbox_timeout"}}, "timed_out"),
    ({"error": {"code": "job_timeout"}}, "timed_out"), ({"error": {"code": "x"}}, "failed"), ({"error": "text"}, "failed")])
def test_outcome_rules(metrics, want):
    assert _outcomes.outcome_of(metrics, has_candidate=True, cut_short=False) == want
    assert _outcomes.outcome_of(metrics, has_candidate=True, cut_short=True) == "cancelled"
    assert _outcomes.outcome_of({}, has_candidate=False, cut_short=False) == "failed"


def test_strategy_that_stops_itself_does_not_leave_a_completed_run():
    exp, st = only_t1_stopped()
    assert [t.metrics["outcome"] for t in st.trials] == ["completed", "cancelled", "completed"]
    assert exp.status == "cancelled" and exp.summary["trial_outcomes"]["not_started"] == 0 and check_results(exp, st.trials) == []


def test_only_some_repetitions_missing():
    n = []

    def outcome(task, seed):
        n.append(1)
        if len(n) == 4:
            raise JobCancelled("stop")
        return 1.0, True
    exp, _ = bench(outcome, n=2, repetitions=2)
    assert exp.summary["denominators"]["mean_reward"] == {"tasks": 2, "trials": 3}
    assert exp.summary["per_task"]["t0"]["n"] == 2 and exp.summary["per_task"]["t1"]["n"] == 1
    assert exp.summary["missing_results"]["pass_rate_if_all_missing_failed_or_passed"] == [0.75, 1.0]
    assert exp.summary["missing_results"]["tasks_without_result"] == []


def test_everything_cancelled_gives_no_average():
    exp, st = bench(lambda t, s: (1.0, True), cancel=lambda: True)
    assert exp.summary["mean_reward"] is None and exp.summary["trial_outcomes"]["not_started"] == 3
    assert exp.summary["missing_results"]["pass_rate_if_all_missing_failed_or_passed"] == [0.0, 1.0]
    assert "over 0 finished trial(s) of 0 task(s)" in render_markdown(exp, st.trials)


def _hide_failure(exp, rows):
    rows[2]["metrics"]["outcome"] = "cancelled"


def _count_partial(exp, rows):
    rows[1]["metrics"]["outcome"] = "completed"


def _drop_label(exp, rows):
    del rows[1]["metrics"]["outcome"]


def _drop_row(exp, rows):
    del rows[1]


def _lower_count(exp, rows):
    exp.summary["trial_outcomes"]["cancelled"] = 0


@pytest.mark.parametrize("change", [_hide_failure, _count_partial, _drop_label, _drop_row, _lower_count])
def test_changed_cancellation_records_are_contradictions(change):
    exp, st = only_t1_stopped()
    rows = [t.to_dict() for t in st.trials]
    assert check_results(exp, rows) == []
    exp, rows = copy.deepcopy(exp), copy.deepcopy(rows)
    change(exp, rows)
    assert "outcomes_contradict" in {r["code"] for r in check_results(exp, rows)}


def test_comparison_leaves_partial_rewards_out_and_says_so():
    a, sa = bench(lambda t, s: (0.5, False), optimizer=BestOfN(2), budget=2)
    b, sb = partial()
    r = compare_experiments(a, b, sa.trials, sb.trials)
    assert r["classification"] == "unpaired" and set(r["per_task"]) == {"t0"} and r["mean_b"] == 1.0
    assert r["diff_ci95"] is r["sign_test_p"] is None
    assert any(x["code"] == "cancelled_trials" and x["experiment"] == "b" and "not be a random" in x["message"] for x in r["reasons"])


# ------------------------------------------------------------------ history
def test_older_rows_are_counted_as_before():
    rows = [{"task_id": "a", "repetition": 0, "metrics": {"reward": 1.0, "passed": True}},
            {"task_id": "b", "repetition": 0, "metrics": {"reward": 0.0, "passed": False, "seed_audit": {"cut_short": True}}}]
    assert summarize_trials(rows)["mean_reward"] == 0.5


@pytest.mark.parametrize("path", PUBLISHED, ids=lambda p: Path(p).stem[-9:])
def test_published_results_and_reports_do_not_change(path):
    exp, rows = load_results(path)
    assert check_results(exp, rows) == [] and "trial_outcomes" not in exp.summary
    again = json.loads(json.dumps(summarize_trials(rows)))
    for k, v in again.items():
        if k in exp.summary and k != "weighted_mean_reward":
            assert v == exp.summary[k], k
    text = render_markdown(exp, rows)
    assert "Trials without a full result" not in text and "finished trial(s)" not in text


def test_published_files_are_there():
    assert len(PUBLISHED) == 3
