"""An outage of the browser, model server or machine is not a result of the strategy (audit finding F2)."""
import copy
from dataclasses import replace

import pytest

from forge.contracts.errors import (AdmissionDenied, ModelError, ModelTimeout, ModelUnavailable, ResourceExhausted, SandboxError,
                                    SandboxTimeout, SandboxUnavailable)
from forge.contracts.types import CheckResult, GenerationResult, PipelineRun, SandboxResult, VisualExpectation
from forge.evaluation import (CompositeEvaluator, DefaultEvaluator, check_results, compare_experiments, load_results,
                              render_markdown, run_suite)
from forge.evaluation._manifest import fingerprint
from forge.evaluation.benchmark import summarize_trials
from forge.models import ScriptedProvider, report_delivery
from forge.optimize import BestOfN, SingleShot
from forge.sandbox import FakeSandbox

from eval_fakes import FakeGenerator, MemArtifacts, MemStore
from test_manifest import HW, INFO, pipeline
from test_optimizer_isolation import suite


def test_outage_in_one_arm_never_gives_inference():
    """The probe of the audit: two equivalent strategies, and the browser fails on 7 of 8 tasks in run B."""
    def bench(optimizer, broken=()):
        n = []

        def behaviour(request):
            n.append(1)
            if len(n) in broken:
                raise SandboxUnavailable("no browser")
            return FakeSandbox().execute(request)
        st = MemStore()
        exp = run_suite(pipeline(ScriptedProvider(), sandbox=FakeSandbox(behaviour=behaviour)), suite("t", 8), optimizer=optimizer,
                        budget=1, model_info=INFO, hardware=HW, store=st)
        return exp, st.trials
    a, b = bench(SingleShot()), bench(BestOfN(1), broken=range(2, 9))
    r = compare_experiments(a[0], b[0], a[1], b[1])
    assert r["classification"] != "paired" and r["sign_test_p"] is r["diff_ci95"] is r["effect_size_dz"] is None


def bench(outcome, *, n=3, optimizer=None, budget=1, **kw):
    st = MemStore()
    return run_suite(FakeGenerator(outcome), suite("t", n), optimizer=optimizer, budget=budget, hardware=HW, store=st, **kw), st


def down_on(task_id, at=(1,), error=ModelUnavailable, reward=0.5):
    """The model server is unreachable for the given calls of one task."""
    calls = []

    def outcome(task, seed):
        calls.append(task.id)
        if task.id == task_id and calls.count(task_id) in at:
            raise error("down")
        return reward, reward >= 1.0
    return outcome


@pytest.mark.parametrize("optimizer", [None, SingleShot])
def test_outage_is_counted_shown_kept_and_not_averaged(optimizer, tmp_path):
    exp, st = bench(down_on("t1"), optimizer=optimizer() if optimizer else None, results_dir=str(tmp_path))
    s, m = exp.summary, st.trials[1].metrics
    assert [t.metrics["outcome"] for t in st.trials] == ["completed", "infrastructure_failed", "completed"] and exp.status == "completed"
    assert m["infrastructure_failures"] == [{"candidate": 0, "stage": None, "code": "model_unavailable", "message": "down"}]
    assert s["trial_outcomes"] == {"completed": 2, "failed": 0, "timed_out": 0, "cancelled": 0, "infrastructure_failed": 1, "not_started": 0}
    assert s["mean_reward"] == 0.5 and s["denominators"]["mean_reward"] == {"tasks": 2, "trials": 2} and s["trials_completed"] == 2
    lost, = s["missing_results"]["infrastructure_failed"]
    assert lost["task_id"] == "t1" and lost["failures"] == m["infrastructure_failures"] and s["missing_results"]["cancelled"] == []
    assert s["missing_results"]["pass_rate_if_all_missing_failed_or_passed"] == [0.0, pytest.approx(1 / 3)]
    text = render_markdown(exp, st.trials)
    for part in ("0 cancelled, 1 infrastructure failed", "says nothing about the strategy", "| t1 | 0 |", "model_unavailable: down",
                 "absent from every average: t1", "Infrastructure failures: 1 of 3 trials"):
        assert part in text, part
    assert "Cancellation may not" not in text
    saved, rows = load_results(s["results_file"])
    assert check_results(saved, rows) == [] and len(rows) == 3
    assert "infrastructure_failures" in exp.config["manifest"]["effective"]["scoring"]


def test_every_trial_lost_gives_no_average():
    exp, st = bench(down_on("t0", at=range(9)), n=1)
    assert exp.summary["mean_reward"] is None and exp.summary["trial_outcomes"]["infrastructure_failed"] == 1
    assert "over 0 finished trial(s)" in render_markdown(exp, st.trials) and check_results(exp, st.trials) == []


@pytest.mark.parametrize("reward", [0.5, 1.0])
def test_one_lost_candidate_is_enough_whatever_the_others_scored(reward):
    """Otherwise only the trials that passed in spite of an outage would be kept, which selects by result."""
    exp, st = bench(down_on("t1", reward=reward), optimizer=BestOfN(3), budget=3)
    m = st.trials[1].metrics
    assert m["outcome"] == "infrastructure_failed" and m["reward"] == reward
    assert [f["candidate"] for f in m["infrastructure_failures"]] == [0]
    assert exp.summary["mean_reward"] == reward and exp.summary["denominators"]["mean_reward"]["tasks"] == 2


def test_strategy_that_hides_a_lost_candidate():
    class Quiet:
        name, seed = "quiet", 0

        def fresh(self):
            return Quiet()

        def optimize(self, task, generator, *, budget, run_id, sink=None):
            kept = []
            for i in range(budget):
                try:
                    kept.append(generator.generate_candidate(task, seed=self.seed + i))
                except ModelUnavailable:
                    pass
            return PipelineRun(id=run_id, task=task, candidates=kept, best_id=kept[0].id, strategy=self.name)
    _, st = bench(down_on("t1"), optimizer=Quiet(), budget=2)
    assert [t.metrics["outcome"] for t in st.trials] == ["completed", "infrastructure_failed", "completed"]


# ------------------------------------------------------------------ whose fault was it?
def _error(cls, **details):
    return cls("x", details=details).to_dict()


def _result(cls, **details):
    return SandboxResult(ok=False, error=_error(cls, **details), timed_out=cls is SandboxTimeout)


def _raise(exc):
    def behaviour(request):
        raise exc
    return behaviour


NETWORK = {"isolation": "failed", "escaped": False, "reason": "cannot inspect"}
SANDBOX = {
    # name: (what the sandbox does, outcome of the trial)
    "raises unavailable": (_raise(SandboxUnavailable("x")), "infrastructure_failed"),
    "returns unavailable": (lambda r: _result(SandboxUnavailable), "infrastructure_failed"),
    "crashes itself": (_raise(OSError("pipe")), "infrastructure_failed"),
    "never started": (lambda r: _result(SandboxError, program_started=False), "infrastructure_failed"),
    "too slow to start": (lambda r: _result(SandboxTimeout, program_started=False), "infrastructure_failed"),
    "isolation not confirmed": (lambda r: _result(SandboxError, program_started=True, program_failed=False, network=NETWORK), "infrastructure_failed"),
    # what a program can cause stays a result
    "worker killed at its memory limit": (lambda r: _result(SandboxError, exit_code=None, killed_by="memory"), "failed"),
    "worker died during the program": (lambda r: _result(SandboxError, exit_code=3), "failed"),
    "page out of memory": (lambda r: _result(SandboxError, program_started=True), "failed"),
    "page out of memory, isolation then unclear": (lambda r: _result(SandboxError, program_started=True, program_failed=True, network=NETWORK), "failed"),
    "program got out": (lambda r: _result(SandboxError, program_started=True, program_failed=False, network=dict(NETWORK, escaped=True)), "failed"),
    "resource limit": (lambda r: _result(ResourceExhausted), "failed"),
    "endless loop": (lambda r: _result(SandboxTimeout, program_started=True), "timed_out"),
    "killed by the host": (lambda r: _result(SandboxTimeout, timeout_s=1.0), "timed_out"),
    "uncaught error": (lambda r: SandboxResult(ok=False, page_errors=["boom"]), "failed"),
    "wrong drawing": (lambda r: SandboxResult(ok=True, checks=[CheckResult("1", False)]), "completed"),
}


@pytest.mark.parametrize("case", SANDBOX)
def test_only_what_the_program_cannot_cause_is_infrastructure(case):
    behaviour, want = SANDBOX[case]
    st = MemStore()
    exp = run_suite(pipeline(ScriptedProvider(), sandbox=FakeSandbox(behaviour=behaviour)), suite("t", 1), hardware=HW, model_info=INFO, store=st)
    m = st.trials[0].metrics
    assert m["outcome"] == want and bool(m["infrastructure_failures"]) == (want == "infrastructure_failed")
    assert (exp.summary["mean_reward"] is None) == (want == "infrastructure_failed") and check_results(exp, st.trials) == []


class _Provider(ScriptedProvider):
    def __init__(self, error, state=None):
        super().__init__()
        self.error, self.state = error, state

    def generate(self, request, on_token=None):
        if self.state:
            report_delivery(request.seed, self.state)
        if isinstance(self.error, Exception):
            raise self.error
        return GenerationResult(text=self.error, model="m", provider="scripted")


@pytest.mark.parametrize("error,state,want", [
    (ModelUnavailable("x"), None, "infrastructure_failed"), (ModelError("HTTP 500"), "received", "infrastructure_failed"),
    (ConnectionResetError("x"), None, "infrastructure_failed"), (AdmissionDenied("no memory"), None, "infrastructure_failed"),
    (ModelTimeout("cannot connect"), "failed", "infrastructure_failed"), (ModelTimeout("slow model"), "sent", "timed_out"),
    (ModelTimeout("unknown"), None, "timed_out"), ("", "received", "failed")])
def test_model_server_and_model(error, state, want):
    st = MemStore()
    run_suite(pipeline(_Provider(error, state)), suite("t", 1), hardware=HW, model_info=INFO, store=st)
    assert st.trials[0].metrics["outcome"] == want


@pytest.mark.parametrize("evaluator", [
    pytest.param(lambda bad: bad, id="raises"), pytest.param(lambda bad: CompositeEvaluator([DefaultEvaluator(), bad]), id="in a composite")])
def test_scoring_code_that_fails(evaluator):
    class Bad:
        name = "bad"

        def evaluate(self, task, candidate):
            raise KeyError("bug")
    st = MemStore()
    run_suite(pipeline(ScriptedProvider(), evaluator=evaluator(Bad())), suite("t", 1), hardware=HW, model_info=INFO, store=st)
    assert st.trials[0].metrics["outcome"] == "infrastructure_failed" and st.trials[0].metrics["infrastructure_failures"][0]["stage"] == "evaluate"


@pytest.mark.parametrize("broken", ["read", "stored"])
def test_screenshot_lost_by_forge_is_not_a_blank_drawing(broken):
    s = suite("t", 1)
    s.tasks[0] = replace(s.tasks[0], visual=VisualExpectation(non_blank=True))
    artifacts = MemArtifacts()

    def behaviour(request):
        r = FakeSandbox(artifacts=artifacts).execute(request)
        if broken == "read":
            artifacts.blobs.clear()
        else:
            r.screenshot, r.dom_stats["screenshot_error"] = None, "disk full"
        return r
    st = MemStore()
    run_suite(pipeline(ScriptedProvider(), sandbox=FakeSandbox(behaviour=behaviour), evaluator=DefaultEvaluator(artifacts=artifacts)),
              s, hardware=HW, model_info=INFO, store=st)
    assert st.trials[0].metrics["outcome"] == "infrastructure_failed"


# ------------------------------------------------------------------ records and comparisons
def test_comparison_says_which_run_and_why():
    a, sa = bench(down_on("none"))
    b, sb = bench(down_on("t1"))
    r = compare_experiments(a, b, sa.trials, sb.trials)
    reason, = [x for x in r["reasons"] if x["code"] == "infrastructure_failures"]
    assert reason["experiment"] == "b" and reason["severity"] == "unpaired" and reason["details"]["codes"] == {"model_unavailable": 1}
    assert "1 trial(s)" in reason["message"] and set(r["per_task"]) == {"t0", "t2"}


def test_wrong_answers_and_crashes_still_pair_and_count():
    def run(optimizer, behaviour):
        st = MemStore()
        return run_suite(pipeline(ScriptedProvider(), sandbox=FakeSandbox(behaviour=behaviour)), suite("t", 8), optimizer=optimizer, budget=1,
                         model_info=INFO, hardware=HW, store=st), st.trials
    a, b = run(SingleShot(), FakeSandbox().execute), run(BestOfN(1), lambda r: _result(SandboxError, program_started=True))
    r = compare_experiments(a[0], b[0], a[1], b[1])
    assert "infrastructure_failures" not in {x["code"] for x in r["reasons"]} and r["n_pairs"] == 8 and r["mean_b"] == 0.0


def test_older_records_with_an_outage_give_no_inference_and_are_not_recalculated():
    """0.1.0rc2 called these trials ``failed`` and averaged them."""
    exp, st = bench(down_on("t1"))
    rows = [t.to_dict() for t in st.trials]
    for r in rows:
        del r["metrics"]["infrastructure_failures"]
    rows[1]["metrics"]["outcome"] = "failed"
    exp = copy.deepcopy(exp)
    exp.summary = dict(summarize_trials(rows), trials_planned=3, trial_outcomes={"completed": 2, "failed": 1, "timed_out": 0, "cancelled": 0,
                                                                                  "not_started": 0})
    manifest = exp.config["manifest"]
    del manifest["effective"]["scoring"]["infrastructure_failures"]
    manifest["config_fingerprint"] = fingerprint(manifest["effective"])
    assert check_results(exp, rows) == [] and exp.summary["mean_reward"] == pytest.approx(1 / 3)
    r = compare_experiments(exp, exp, rows, rows)
    assert "infrastructure_failures" in {x["code"] for x in r["reasons"]} and r["mean_a"] == pytest.approx(1 / 3)


def _hide(rows, summary):
    rows[1]["metrics"].update(outcome="failed")


def _hide_both(rows, summary):
    rows[1]["metrics"].update(outcome="failed", infrastructure_failures=[])


def _excuse(rows, summary):
    rows[0]["metrics"].update(outcome="infrastructure_failed")


def _drop_note(rows, summary):
    del rows[0]["metrics"]["infrastructure_failures"]


def _drop_count(rows, summary):
    del summary["trial_outcomes"]["infrastructure_failed"]


@pytest.mark.parametrize("change", [_hide, _hide_both, _excuse, _drop_note, _drop_count])
def test_changed_outage_records_are_contradictions(change):
    exp, st = bench(down_on("t1"))
    exp, rows = copy.deepcopy(exp), [copy.deepcopy(t.to_dict()) for t in st.trials]
    assert check_results(exp, rows) == []
    change(rows, exp.summary)
    assert "outcomes_contradict" in {r["code"] for r in check_results(exp, rows)}
