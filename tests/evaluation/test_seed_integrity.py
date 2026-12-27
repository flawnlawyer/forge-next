"""``seed_schedule.applied`` is true only if planned, delivered and recorded seeds were compared and agree."""
import functools
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from forge.contracts.errors import JobCancelled, ModelTimeout
from forge.contracts.types import Candidate, PipelineRun
from forge.evaluation import _seeds, run_suite, trial_seed
from forge.evaluation import benchmark as bm
from forge.models import ScriptedProvider, observe_deliveries, report_delivery

from eval_fakes import FakeGenerator, MemStore
from test_manifest import CODE, pipeline
from test_optimizer_isolation import HW, STRATEGIES, WAIT_S, Generator, suite, together

ROOT = Path(__file__).parents[2]
BUDGET = 3


def bench(generator=None, *, n=2, **kw):
    st = MemStore()
    kw.setdefault("budget", BUDGET)
    return run_suite(generator or FakeGenerator(lambda t, s: (0.5, False)), suite("t", n), store=st, hardware=HW, **kw), st


def plan(exp):
    return exp.config["seed_schedule"]


def entries(store):
    return [c for t in store.trials for c in t.metrics["seed_audit"]["candidates"]]


class Strategy:
    """Runs ``body(self, task, generator, budget) -> candidates`` with a seed attribute the runner can set."""
    name = "custom"

    def __init__(self, body):
        self.body, self.base_seed = body, 0

    def fresh(self):
        return Strategy(self.body)

    def optimize(self, task, generator, *, budget, run_id, sink=None):
        cands = self.body(self, task, generator, budget)
        return PipelineRun(id=run_id, task=task, candidates=cands, best_id=cands[0].id if cands else None, strategy=self.name)


# ------------------------------------------------------------------ the three facts agree
@pytest.mark.parametrize("name", ["none"] + sorted(STRATEGIES))
def test_every_built_in_optimizer_through_the_real_pipeline(name):
    reply = "no code" if name == "refine" else CODE            # refine asks again only if there is something to fix
    p = pipeline(ScriptedProvider(lambda r: reply))
    exp, st = bench(p, repetitions=2, optimizer=STRATEGIES[name]() if name != "none" else None)
    width = 1 if name in ("none", "single") else BUDGET
    want = [trial_seed(t, r) + i for r in range(2) for t in ("t0", "t1") for i in range(width)]
    assert [r.seed for r in p.provider.calls] == want                                # received
    for fact in ("planned", "requested", "recorded"):
        assert [e[fact] for e in entries(st)] == want
    assert [d for e in entries(st) for d in e["delivered"]] == [{"seed": s, "state": "received"} for s in want]
    assert [s for t in st.trials for s in t.metrics["candidate_seeds"]] == want
    assert [e["sandbox"]["given"] for e in entries(st)] == ([None] * len(want) if name == "refine" else want)
    assert plan(exp)["applied"] is True and plan(exp)["verification"]["status"] == "verified"
    assert not any("not verified" in x for x in exp.limitations)


def test_one_shared_provider_never_reports_to_the_wrong_benchmark():
    """Both benchmarks use the same generator object, so only the context can keep their reports apart."""
    meet = threading.Barrier(2, timeout=WAIT_S)
    gen = Generator(lambda n: meet.wait())
    stores = [MemStore(), MemStore()]
    exps = together(*[functools.partial(run_suite, gen, suite(w), optimizer=STRATEGIES["best_of_n"](), budget=BUDGET,
                                        hardware=HW, store=st) for w, st in zip("ab", stores)])
    for who, exp, st in zip("ab", exps, stores):
        assert [d["seed"] for e in entries(st) for d in e["delivered"]] == [s for t, s in gen.calls if t.startswith(who)]
        assert plan(exp)["applied"] is True


# ------------------------------------------------------------------ anything else is not applied
def _calls(*seeds):
    return lambda self, task, gen, budget: [gen.generate_candidate(task, seed=s(self.base_seed)) for s in seeds]


def _relabels(self, task, gen, budget):
    c = gen.generate_candidate(task, seed=self.base_seed)
    c.seed = self.base_seed + 1
    return [c]


def _drops_record(self, task, gen, budget):
    c = gen.generate_candidate(task, seed=self.base_seed)
    c.seed = None
    return [c]


def _invents(self, task, gen, budget):
    c = gen.generate_candidate(task, seed=self.base_seed)
    return [c, Candidate(id="made-up", task_id=task.id, prompt="", seed=self.base_seed + 1)]


def _bypasses(self, task, gen, budget):
    report_delivery(999)                       # what a provider does when it is called around the benchmark's generator
    return [gen.generate_candidate(task, seed=self.base_seed)]


@pytest.mark.parametrize("body,status,reason", [
    (_calls(lambda b: 0), "mismatch", "requested 0"),                          # has the attribute, ignores it
    (_calls(lambda b: b, lambda b: b), "mismatch", "planned"),                 # same seed twice
    (_calls(lambda b: b + 1, lambda b: b), "mismatch", "planned"),             # right seeds, wrong candidates
    (_calls(lambda b: b, lambda b: b + 1, lambda b: b + 2, lambda b: b + 3), "mismatch",
     "more calls than its budget"),
    (_calls(lambda b: None), "missing", "requested"),
    (_calls(lambda b: float(b)), "mismatch", "planned"),
    (_relabels, "mismatch", "recorded"),
    (_drops_record, "missing", "recorded"),
    (_invents, "mismatch", "belongs to no model call"),
    (_bypasses, "mismatch", "outside the benchmark"),
    (lambda self, task, gen, budget: [], "missing", "no model call"),
], ids=["ignored", "repeated", "swapped", "beyond-plan", "none", "float", "relabelled", "unrecorded", "invented", "bypassed", "no-call"])
def test_strategy_that_breaks_the_plan(body, status, reason, caplog):
    exp, st = bench(optimizer=Strategy(body))
    v = plan(exp)["verification"]
    assert plan(exp)["applied"] is False and v["status"] == "not_verified"
    assert {t.metrics["seed_audit"]["status"] for t in st.trials} == {status}
    assert any(reason in p["reason"] for p in v["problems"]), v["problems"]
    assert {(p["task_id"], p["repetition"]) for p in v["problems"]} == {("t0", 0), ("t1", 0)}
    assert any("Seeds are not verified" in x for x in exp.limitations) and "not verified" in caplog.text


def test_provider_that_does_not_report_is_unverifiable():
    class Silent(FakeGenerator):
        def generate_candidate(self, task, **kw):
            with observe_deliveries(lambda d: None):
                return super().generate_candidate(task, **kw)
    exp, st = bench(Silent(lambda t, s: (1.0, True)), optimizer=STRATEGIES["best_of_n"]())
    assert {e["status"] for e in entries(st)} == {"unverifiable"} and plan(exp)["applied"] is False
    assert all(e["planned"] == e["recorded"] and e["delivered"] == [] for e in entries(st))      # the gap is delivery alone


def test_one_bad_candidate_among_many_is_enough_and_is_located():
    exp, st = bench(FakeGenerator(lambda t, s: (0.5, False)), n=4, repetitions=3, optimizer=Strategy(
        lambda self, task, gen, budget: [gen.generate_candidate(task, seed=self.base_seed + i + (
            task.id == "t2" and self.base_seed == trial_seed("t2", 1) and i == 1)) for i in range(2)]))
    v = plan(exp)["verification"]
    assert plan(exp)["applied"] is False and v["candidates"] == {"verified": 23, "unverifiable": 0, "missing": 0, "mismatch": 1}
    assert [(p["task_id"], p["repetition"], p["index"]) for p in v["problems"]] == [("t2", 1, 1)]


def test_long_problem_lists_are_cut_but_counted():
    exp, _ = bench(n=30, optimizer=Strategy(_calls(lambda b: 0)))
    assert plan(exp)["verification"]["problem_count"] == 30 and len(plan(exp)["verification"]["problems"]) == _seeds.MAX_PROBLEMS


def test_result_is_the_same_whatever_verification_says():
    """Verification reports; it changes neither rewards nor what is run."""
    def outcome(t, s):
        return ((s % 7) / 10, s % 2 == 0)
    good, sg = bench(FakeGenerator(outcome), optimizer=STRATEGIES["best_of_n"]())

    class Silent(FakeGenerator):
        def generate_candidate(self, task, **kw):
            with observe_deliveries(lambda d: None):
                return super().generate_candidate(task, **kw)
    bad, sb = bench(Silent(outcome), optimizer=STRATEGIES["best_of_n"]())
    for e in (good, bad):
        del e.summary["trial_wall_s"]                          # measured time, differs in every run
    assert good.summary == bad.summary and plan(good)["applied"] != plan(bad)["applied"]
    assert [t.metrics["reward"] for t in sg.trials] == [t.metrics["reward"] for t in sb.trials]


# ------------------------------------------------------------------ crashes, timeouts, cancellation
def test_crashed_trial_keeps_all_three_facts():
    def crash(self, task, gen, budget):
        gen.generate_candidate(task, seed=self.base_seed)
        gen.generate_candidate(task, seed=self.base_seed + 1)
        raise RuntimeError("late")
    exp, st = bench(optimizer=Strategy(crash))
    for t in st.trials:
        base, m = trial_seed(t.task_id, 0), t.metrics
        assert m["reward"] == 0 and m["candidates"] == 0 and m["candidate_seeds"] == [base, base + 1]
        assert [(e["planned"], e["delivered"][0]["seed"], e["recorded"]) for e in m["seed_audit"]["candidates"]] == [
            (base + i,) * 3 for i in range(2)]
        assert m["seed_audit"]["candidates"][0]["recorded_from"] == "returned candidate, not in the result"
    assert plan(exp)["applied"] is True


def test_generator_and_model_failures_keep_all_three_facts():
    def flaky(task, seed):
        if seed % 2:
            raise ModelTimeout("slow")
        return 0.5, False
    exp, st = bench(FakeGenerator(flaky), optimizer=STRATEGIES["best_of_n"]())
    assert [e["status"] for e in entries(st)] == ["verified"] * 6 and plan(exp)["applied"] is True
    assert {e["recorded_from"] for e in entries(st)} == {"result"}
    exp, st = bench(FakeGenerator(flaky), n=6)                 # without an optimizer the row itself is the failed call
    assert any(t.metrics["error"] for t in st.trials) and all(len(t.metrics["candidate_seeds"]) == 1 for t in st.trials)
    assert plan(exp)["applied"] is True


def test_failed_call_does_not_claim_the_candidate_of_another_call():
    def body(self, task, gen, budget):
        try:
            gen.generate_candidate(task, seed=self.base_seed)
        except ModelTimeout:
            pass
        c = gen.generate_candidate(task, seed=self.base_seed + 1)
        c.generation = None                                    # the second one failed in its generate stage
        return [c]
    calls = []

    def first_fails(task, seed):
        calls.append(seed)
        if len(calls) % 2:
            raise ModelTimeout("slow")
        return 0.5, False
    exp, st = bench(FakeGenerator(first_fails), optimizer=Strategy(body))
    assert [e["recorded_from"] for e in entries(st)] == ["request, noted before the call", "result"] * 2
    assert plan(exp)["applied"] is True


def test_call_that_fails_before_the_provider_is_not_verified():
    class Refused(FakeGenerator):
        def generate_candidate(self, task, **kw):
            raise RuntimeError("no memory for the model")
    exp, st = bench(Refused(None), optimizer=STRATEGIES["single"](), budget=1)
    assert {e["status"] for e in entries(st)} == {"unverifiable"} and plan(exp)["applied"] is False


@pytest.mark.parametrize("name", ["none", "best_of_n"])
def test_cancelled_run_is_never_applied(name):
    def stop(task, seed):
        if task.id == "t1":
            raise JobCancelled("stop")
        return 0.5, False
    cancelled = []
    gen = FakeGenerator(lambda t, s: (cancelled.append(1) if t.id == "t1" else None) or stop(t, s))
    exp, st = bench(gen, n=3, optimizer=STRATEGIES[name]() if name != "none" else None, cancel=lambda: bool(cancelled))
    assert exp.status == "cancelled" and plan(exp)["applied"] is False and plan(exp)["verification"]["status"] == "incomplete"
    last = (exp.summary.get("interrupted_trial") or st.trials[-1].metrics)["seed_audit"]["candidates"]
    assert [(e["planned"], e["delivered"][0]["seed"]) for e in last] == [(trial_seed("t1", 0),) * 2]
    exp, _ = bench(optimizer=STRATEGIES["single"](), cancel=lambda: True)
    assert plan(exp)["applied"] is False and plan(exp)["verification"]["trials_completed"] == 0


@pytest.mark.parametrize("by", ["generator", "strategy"])
def test_last_trial_cut_short_by_a_cancellation_is_not_applied(by):
    """The strategy returns what it has, so every trial has a row and nothing else shows that one is partial."""
    seen = []

    def stop(task, seed):
        seen.append(task.id)
        if by == "generator" and seen.count("t1") == 2:
            raise JobCancelled("stop")
        return 0.5, False
    opt = STRATEGIES["best_of_n"]()
    if by == "strategy":
        opt.cancel = lambda: seen.count("t1") == 1
    exp, st = bench(FakeGenerator(stop), optimizer=opt)
    assert len(st.trials) == 2 and all(e["status"] == "verified" for e in entries(st))
    assert plan(exp)["applied"] is False and plan(exp)["verification"]["status"] == "incomplete"
    assert [t.metrics["seed_audit"]["cut_short"] for t in st.trials] == [False, True]


def journal(tmp_path):
    found = list(Path(tmp_path).glob("*.journal.jsonl"))
    return [json.loads(x) for x in found[0].read_text(encoding="utf-8").splitlines()] if found else None


def test_interrupted_run_is_audited_and_not_applied(tmp_path):
    def reply(request):
        if len(p.provider.calls) == 5:
            raise KeyboardInterrupt
        return CODE
    p = pipeline(ScriptedProvider(reply))
    st = MemStore()
    with pytest.raises(KeyboardInterrupt):
        run_suite(p, suite("t"), store=st, optimizer=STRATEGIES["best_of_n"](), budget=BUDGET, hardware=HW, results_dir=str(tmp_path))
    saved = json.loads(next(Path(tmp_path).glob("*.json")).read_text(encoding="utf-8"))
    base = trial_seed("t1", 0)
    trial = saved["summary"]["interrupted_trial"]
    assert [(e["planned"], e["delivered"][0]["seed"], e["recorded"]) for e in trial["seed_audit"]["candidates"]] == [
        (base,) * 3, (base + 1,) * 3]
    assert saved["config"]["seed_schedule"]["applied"] is False
    assert next(iter(st.experiments.values())).config["seed_schedule"]["applied"] is False
    assert journal(tmp_path) is None                           # everything is in the results file


def test_killed_process_leaves_rows_and_the_seed_of_the_call_in_progress(tmp_path):
    script = ("import os, sys; sys.path[:0] = %r\nimport test_seed_integrity as t\n"
              "def reply(r):\n    if len(p.provider.calls) == 5: os._exit(9)\n    return t.CODE\n"
              "p = t.pipeline(t.ScriptedProvider(reply))\n"
              "t.run_suite(p, t.suite('t'), optimizer=t.STRATEGIES['best_of_n'](), budget=3, hardware=t.HW, results_dir=%r)"
              % ([str(Path(bm.__file__).parents[2]), str(Path(__file__).parent)], str(tmp_path)))
    r = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60, cwd=str(ROOT))
    assert r.returncode == 9, r.stderr
    saved = json.loads(next(Path(tmp_path).glob("*.json")).read_text(encoding="utf-8"))
    assert saved["status"] == "running" and saved["rows"] == []
    assert saved["config"]["seed_schedule"]["applied"] is False
    lines, base = journal(tmp_path), trial_seed("t1", 0)
    assert lines[0]["experiment_id"] == saved["experiment_id"]
    rows = [x for x in lines if x["event"] == "row"]
    assert [x["task_id"] for x in rows] == ["t0"] and rows[0]["metrics"]["seed_audit"]["status"] == "verified"
    assert [(x["event"], x.get("planned") or x["seed"]) for x in lines if x.get("task_id") == "t1"] == [
        ("trial", [base, base + 1, base + 2]), ("call", base), ("delivery", base), ("call", base + 1), ("delivery", base + 1)]


def test_journal_is_removed_after_a_complete_run_and_kept_if_the_results_cannot_be_saved(tmp_path, monkeypatch):
    done = tmp_path / "done"
    bench(results_dir=str(done))
    assert sorted(p.suffix for p in done.iterdir()) == [".json", ".md"]
    real, calls = bm._write_json_atomic, []

    def full(path, payload):
        calls.append(path)
        if len(calls) > 1:
            raise OSError(28, "No space left on device")
        real(path, payload)
    monkeypatch.setattr(bm, "_write_json_atomic", full)
    with pytest.raises(OSError):
        bench(results_dir=str(tmp_path / "full"))
    assert [x["task_id"] for x in journal(tmp_path / "full") if x["event"] == "row"] == ["t0", "t1"]


def test_unwritable_journal_is_disclosed_and_does_not_stop_the_run(tmp_path, monkeypatch):
    def broken(self, path, header):
        real(self, os.path.join(str(tmp_path), "no such folder", "x"), header)
    real = _seeds.Journal.__init__
    monkeypatch.setattr(_seeds.Journal, "__init__", broken)
    exp, _ = bench(results_dir=str(tmp_path))
    assert exp.status == "completed" and any("journal could not be written" in x for x in exp.limitations)


def test_broken_observer_does_not_break_generation():
    def bad(delivery):
        raise RuntimeError("observer")
    with observe_deliveries(bad):
        assert report_delivery(3).seed == 3
    assert report_delivery(4).state == "received"              # no observer at all
