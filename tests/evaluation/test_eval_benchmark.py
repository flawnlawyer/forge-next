import json
import os

import pytest

from forge.contracts.errors import JobCancelled, ModelTimeout, ValidationError
from forge.contracts.types import ExperimentRecord, HardwareProfile, ModelInfo, TrialRecord
from forge.evaluation import (ExperimentTracker, capture_environment, compare_experiments,
                              load_suite, render_markdown, run_suite, trial_seed)
from forge.evaluation import benchmark as bm
from forge.evaluation import tracking
from forge.evaluation.tasks import parse_suite

from eval_fakes import FakeGenerator, FakeOptimizer, ListSink, MemStore

HW = HardwareProfile(os="Windows", os_version="10", machine="AMD64", cpu_model="Test CPU",
                     cpu_logical=12, cpu_physical=6, mem_total=16 * 2**30, python="3.13",
                     tier="standard")

REQUIRED_TOP = {"schema", "is_simulated", "hardware", "os", "software", "model", "dataset",
                "procedure", "repetitions", "rows", "summary", "limitations", "config",
                "experiment_id", "name", "status", "created_at_utc", "finished_at_utc"}


def tiny_suite(n=4):
    return parse_suite({"format": 1, "name": "tiny", "version": "1.2.3", "description": "t",
                        "tasks": [{"id": "t%d" % i, "prompt": "p%d" % i, "checks": ["1"],
                                   "category": "c%d" % (i % 2)} for i in range(n)],
                        "references": {}})


def seed_offset(task_id, seed):
    """repetition + sample index encoded in a runner seed (tests need a parity to alternate on)."""
    return next(r + seed - trial_seed(task_id, r) for r in range(8) if 0 <= seed - trial_seed(task_id, r) < 8)


def outcome_by_seed(task, seed):
    i = int(task.id[1:])
    seed = seed_offset(task.id, seed)
    passed = (i + seed) % 2 == 0
    return (1.0 if passed else 0.25), passed


def test_capture_environment_fields_and_provider():
    env = capture_environment()
    for k in ("python", "platform", "os", "machine", "forge", "forge_contract", "playwright",
              "pillow", "numpy", "psutil"):
        assert isinstance(env[k], str) and env[k]

    class P:
        name = "ollama"

        def health(self):
            return {"ok": True, "version": "0.5.7"}

    class Down:
        name = "ollama"

        def health(self):
            raise ConnectionError("no")

    assert capture_environment(P())["provider_version"] == "0.5.7"
    assert capture_environment(Down())["provider_version"].startswith("unavailable")


def test_capture_hardware_fallback(monkeypatch):
    import builtins
    real = builtins.__import__

    def fake_import(name, *a, **kw):
        if name == "forge.resources" or name.startswith("forge.resources."):
            raise ImportError("not built yet")
        return real(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    hw = tracking.capture_hardware()
    assert isinstance(hw, HardwareProfile)
    assert hw.cpu_logical >= 1
    assert any("fallback" in n for n in hw.notes)


def test_tracker_lifecycle():
    store = MemStore()
    tr = ExperimentTracker(store)
    with pytest.raises(ValidationError):
        tr.trial("x", 0, {})
    exp = tr.start("e", dataset="d", dataset_version="1")
    assert store.experiments[exp.id].status == "running"
    t = tr.trial("x", 0, {"reward": 1.0})
    assert t.id == 1 and store.trials[0].metrics["reward"] == 1.0
    tr.finish({"mean_reward": 1.0}, limitations=["L"])
    assert store.experiments[exp.id].status == "completed"
    assert store.experiments[exp.id].finished_at is not None
    assert "L" in store.experiments[exp.id].limitations
    with pytest.raises(ValidationError):
        tr.start("again")


def test_run_suite_writes_complete_results_file(tmp_path):
    suite = tiny_suite()
    store = MemStore()
    sink = ListSink()
    gen = FakeGenerator(outcome_by_seed)
    mi = ModelInfo(name="qwen2.5-coder:1.5b", provider="scripted", quantization="Q4_K_M",
                   digest="sha256:abc")
    exp = run_suite(gen, suite, store=store, repetitions=3, name="tiny run",
                    config={"provider": "scripted", "sandbox": "fake"}, hardware=HW,
                    model_info=mi, results_dir=str(tmp_path), sink=sink)
    assert exp.status == "completed"
    assert exp.is_simulated
    assert len(gen.calls) == 12
    assert len({s for _, s in gen.calls}) == 12                # no seed is shared by tasks or repetitions
    assert exp.config["seed_scheme"] == "per-task-v1"
    assert len(store.trials) == 12
    assert store.experiments[exp.id].status == "completed"
    s = exp.summary
    # per task mean: t0 (repetitions 0,1,2): pass,fail,pass -> (1+.25+1)/3=.75 ; t1: .5 ; t2: .75 ; t3: .5
    assert s["mean_reward"] == pytest.approx(0.625)
    assert s["pass_rate"] == pytest.approx((2 / 3 + 1 / 3 + 2 / 3 + 1 / 3) / 4)
    assert s["pass_at_k"]["1"] == pytest.approx(0.5)
    assert s["pass_at_k"]["3"] == pytest.approx(1.0)
    assert "5" not in s["pass_at_k"]
    assert s["reward_ci95"][0] <= s["mean_reward"] <= s["reward_ci95"][1]
    assert set(s["per_category"]) == {"c0", "c1"}

    path = s["results_file"]
    assert os.path.dirname(path) == str(tmp_path)
    assert os.path.basename(path).endswith("-tiny-run.json")
    data = json.loads(open(path, encoding="utf-8").read())
    assert REQUIRED_TOP <= set(data)
    assert data["is_simulated"] is True and "SIMULATED" in data
    assert data["hardware"]["cpu_model"] == "Test CPU"
    assert data["os"]["system"]
    assert data["software"]["python"]
    assert data["model"]["name"] == "qwen2.5-coder:1.5b"
    assert data["model"]["quantization"] == "Q4_K_M" and data["model"]["digest"] == "sha256:abc"
    assert data["dataset"] == {"name": "tiny", "version": "1.2.3", "sha256": suite.sha256,
                               "n_tasks": 4, "source": ""}
    assert "repetition" in data["procedure"] and data["repetitions"] == 3
    assert len(data["rows"]) == 12
    row = data["rows"][0]["metrics"]
    for k in ("reward", "components", "passed", "stage_durations_s", "generation_tokens_per_s",
              "sandbox_duration_s", "model", "provider", "wall_s"):
        assert k in row
    assert row["stage_durations_s"] == {"generate": 0.5, "sandbox": 0.25, "evaluate": 0.01}
    assert row["generation_tokens_per_s"] == 100.0
    assert any("SIMULATED" in l for l in data["limitations"])
    assert os.path.exists(path[:-5] + ".md")
    kinds = [e.kind for e in sink.events]
    assert kinds[0] == "benchmark.start" and kinds[-1] == "benchmark.end"
    assert kinds.count("benchmark.trial") == 12


def test_simulated_detected_from_observed_provider(tmp_path):
    exp = run_suite(FakeGenerator(outcome_by_seed, provider="scripted"), tiny_suite(2),
                    hardware=HW, results_dir=str(tmp_path))
    assert exp.is_simulated
    real = run_suite(FakeGenerator(outcome_by_seed, provider="ollama"), tiny_suite(2),
                     hardware=HW, config={"model": "m"})
    assert not real.is_simulated
    assert real.config["model_config"]["name"] == "m"
    assert real.config["model_config"]["digest"] == "unknown"


def test_failures_are_rows_not_crashes():
    def outcome(task, seed):
        if task.id == "t1":
            raise ModelTimeout("slow")
        if task.id == "t2":
            raise RuntimeError("bug")
        return 1.0, True

    exp = run_suite(FakeGenerator(outcome), tiny_suite(), hardware=HW, store=(st := MemStore()))
    assert exp.status == "completed"
    errs = {t.task_id: t.metrics["error"] for t in st.trials if t.metrics["error"]}
    assert errs["t1"]["code"] == "model_timeout"
    assert errs["t2"]["code"] == "internal_error"
    assert exp.summary["n_errors"] == 2
    assert exp.summary["mean_reward"] == pytest.approx(0.5)


def test_cancel_honoured():
    calls = {"n": 0}

    def cancel():
        calls["n"] += 1
        return calls["n"] > 3

    st = MemStore()
    exp = run_suite(FakeGenerator(outcome_by_seed), tiny_suite(), repetitions=2, hardware=HW,
                    store=st, cancel=cancel)
    assert exp.status == "cancelled"
    assert len(st.trials) == 3
    assert exp.summary["trials_completed"] == 3 and exp.summary["trials_planned"] == 8
    assert any("Cancelled" in l for l in exp.limitations)


def test_job_cancelled_from_generator_stops_run():
    def outcome(task, seed):
        if task.id == "t2":
            raise JobCancelled("stop")
        return 1.0, True

    exp = run_suite(FakeGenerator(outcome), tiny_suite(), hardware=HW)
    assert exp.status == "cancelled" and exp.summary["trials_completed"] == 2


def test_cancel_before_start_yields_empty_summary(tmp_path):
    exp = run_suite(FakeGenerator(outcome_by_seed), tiny_suite(), hardware=HW,
                    cancel=lambda: True, results_dir=str(tmp_path))
    assert exp.status == "cancelled" and exp.summary["mean_reward"] is None
    data = json.loads(open(exp.summary["results_file"], encoding="utf-8").read())
    assert data["rows"] == []


def test_run_with_optimizer_records_runs():
    built = []
    st = MemStore()
    exp = run_suite(FakeGenerator(outcome_by_seed), tiny_suite(), budget=2, hardware=HW, store=st,
                    optimizer_factory=lambda: built.append(FakeOptimizer()) or built[-1])
    opt = built[0]                                             # the one the benchmark worked on
    assert len(opt.calls) == 4 and all(b == 2 for _, b, _ in opt.calls)
    assert len(st.runs) == 4
    # best of two consecutive seeds always contains a pass
    assert exp.summary["mean_reward"] == 1.0
    assert all(t.metrics["candidates"] == 2 and t.run_id for t in st.trials)
    assert exp.config["optimizer"] == "fake_best_of"


def test_invalid_arguments():
    with pytest.raises(ValidationError):
        run_suite(FakeGenerator(outcome_by_seed), tiny_suite(), repetitions=0, hardware=HW)
    with pytest.raises(ValidationError):
        run_suite(FakeGenerator(outcome_by_seed), tiny_suite(), budget=0, hardware=HW)


def test_results_file_name_collision(tmp_path):
    a = bm._results_path(str(tmp_path), "x/y z", 0.0)
    open(a, "w").close()
    b = bm._results_path(str(tmp_path), "x/y z", 0.0)
    assert a != b and os.path.basename(a) == "19700101T000000Z-x-y-z.json"


def test_builtin_suite_with_fake_generator():
    suite = load_suite("smoke")
    exp = run_suite(FakeGenerator(lambda t, s: (1.0, True)), suite, hardware=HW)
    assert exp.dataset == "smoke" and exp.dataset_version == suite.version
    assert exp.config["suite_sha256"] == suite.sha256
    assert exp.summary["pass_rate"] == 1.0


# ------------------------------------------------------------ compare
def _exp_and_trials(rewards, name, **kw):
    exp = ExperimentRecord(id=name, name=name, dataset="tiny", dataset_version="1",
                           hardware=HW, repetitions=max(map(len, rewards)), **kw)
    trials = [TrialRecord(experiment_id=name, task_id="t%d" % i, repetition=r,
                          metrics={"reward": v, "passed": v >= 1.0})
              for i, vals in enumerate(rewards) for r, v in enumerate(vals)]
    return exp, trials


def test_compare_experiments_with_different_task_sets():
    """Described, not tested: the p-value, interval and effect size of these numbers are in test_comparison.py."""
    a, ta = _exp_and_trials([[0.2, 0.4], [0.5], [0.1], [0.9], [0.3]], "a")
    b, tb = _exp_and_trials([[0.8], [1.0], [0.1], [1.0], [0.6], [0.7]], "b")
    r = compare_experiments(a, b, ta, tb)
    assert r["n_pairs"] == 5 and r["excluded_tasks"] == ["t5"]
    # per-task a: .3,.5,.1,.9,.3 ; b: .8,1,.1,1,.6 ; diffs .5,.5,0,.1,.3
    assert r["diff"] == pytest.approx(0.28)
    assert r["mean_a"] == pytest.approx(0.42) and r["mean_b"] == pytest.approx(0.70)
    assert r["wins_b"] == 4 and r["wins_a"] == 0 and r["ties"] == 1
    assert r["classification"] == "unpaired"
    assert r["sign_test_p"] is r["diff_ci95"] is r["effect_size_dz"] is None
    assert any("excluded" in w for w in r["warnings"])
    json.dumps(r)


def test_compare_warnings_and_no_overlap():
    a, ta = _exp_and_trials([[1.0]], "a", is_simulated=True)
    b, tb = _exp_and_trials([[1.0]], "b")
    b.dataset_version = "2"
    r = compare_experiments(a, b, ta, [t.to_dict() for t in tb])
    assert any("SIMULATED" in w for w in r["warnings"])
    assert any("different datasets" in w for w in r["warnings"])
    assert r["effect_size_dz"] is None
    r2 = compare_experiments(a, b, ta, [])
    assert r2["n_pairs"] == 0 and r2["diff"] is None


def test_render_markdown(tmp_path):
    st = MemStore()
    exp = run_suite(FakeGenerator(outcome_by_seed), tiny_suite(), hardware=HW, store=st,
                    config={"provider": "scripted"}, repetitions=2)
    md = render_markdown(exp, st.trials)
    assert md.startswith("# Benchmark:")
    assert "SIMULATED RESULT" in md
    assert "| t0 |" in md and "Mean reward" in md and "## Limitations" in md
    assert "Test CPU" in md


def test_repetitions_with_optimizer_use_distinct_seeds_regression_m1(tmp_path):
    """Regression (paper review M1): repetitions through an optimizer must be independent samples.

    SingleShot used seed 0 for every repetition, so 'outcome-stable repetitions' held by construction
    and the recorded seed (0/1/2) misreported what was sent to the model.
    """
    from forge.optimize import SingleShot
    gen = FakeGenerator(lambda task, seed: (1.0, True))
    opt = SingleShot()
    exp = run_suite(gen, tiny_suite(2), optimizer=opt, repetitions=3, name="seeds",
                    results_dir=str(tmp_path))
    assert [s for _, s in gen.calls] == [trial_seed(t, r) for r in range(3) for t in ("t0", "t1")]
    assert len({s for _, s in gen.calls}) == 6
    assert opt.seed == 0, "optimizer seed must be restored after the run"
    import glob
    import json
    rows = json.load(open(glob.glob(str(tmp_path / "*.json"))[0], encoding="utf-8"))["rows"]
    assert all(r["metrics"]["seed"] == r["metrics"]["repetition_seed"] == trial_seed(r["task_id"], r["repetition"])
               for r in rows)


def test_trial_seeds_are_unique_and_stable():
    """Regression: one seed for all tasks made failures cluster by seed."""
    from forge.evaluation import load_suite
    ids = {t.id for n in ("canvas-basic", "smoke") for t in load_suite(n).tasks}
    used = [trial_seed(t, r) + i for t in ids for r in range(10) for i in range(16)]
    assert len(set(used)) == len(used) and 0 <= min(used) and max(used) < 2 ** 31
    assert trial_seed("bar-chart", 0) == 72411019               # stable across processes and versions


@pytest.mark.parametrize("task_id,rep", [("", 0), (None, 0), ("t", -1), ("t", True), ("t", 1.0), ("t", None)])
def test_trial_seed_rejects_invalid_input(task_id, rep):
    with pytest.raises(ValidationError):
        trial_seed(task_id, rep)


def test_colliding_seed_plan_is_refused(monkeypatch):
    monkeypatch.setattr(bm, "trial_seed", lambda t, r: 100 + 3 * int(t[1:]) + 50 * r)
    gen = FakeGenerator(lambda task, seed: (0.5, False))
    run_suite(gen, tiny_suite(2), hardware=HW)                                   # width 1: no overlap
    run_suite(gen, tiny_suite(2), optimizer=FakeOptimizer(), budget=3, hardware=HW)
    n = len(gen.calls)
    with pytest.raises(ValidationError):                                         # 100..103 and 103..106
        run_suite(gen, tiny_suite(2), optimizer=FakeOptimizer(), budget=4, hardware=HW)
    assert len(gen.calls) == n                                                   # refused before any work


def _first_seeds(optimizers, suite, reps=2, budget=3):
    out = {}
    for opt in optimizers:
        gen = FakeGenerator(lambda task, seed: (0.5, False))
        st = MemStore()
        run_suite(gen, suite, optimizer=opt, budget=budget if opt else 1, repetitions=reps, hardware=HW, store=st)
        out[getattr(opt, "name", "none")] = {(t.task_id, t.repetition): t.metrics["candidate_seeds"][0] for t in st.trials}
        for t in st.trials:
            base = t.metrics["repetition_seed"]
            assert t.metrics["candidate_seeds"] == [base + i for i in range(t.metrics["candidates"])]
            assert t.metrics["seed"] in t.metrics["candidate_seeds"]
        assert [s for t in st.trials for s in t.metrics["candidate_seeds"]] == [s for _, s in gen.calls]
    return out


def test_strategies_are_seed_paired_whatever_the_order():
    from dataclasses import replace
    from forge.optimize import BestOfN, IterativeRefinement, PromptBandit, SingleShot
    make = lambda: [None, SingleShot(), BestOfN(threshold=2.0), IterativeRefinement(threshold=2.0, patience=9),
                    PromptBandit(threshold=2.0)]
    suite = tiny_suite(3)
    a = _first_seeds(make(), suite)
    assert len(a) == 5 and all(v == a["none"] for v in a.values())               # paired
    assert len(set(a["none"].values())) == 6                                     # distinct per trial
    assert _first_seeds(make()[::-1], suite) == a                                # strategy order
    shared = make()
    _first_seeds(shared, suite)
    assert _first_seeds(shared, suite) == a                                      # reused optimizer objects
    assert _first_seeds(make(), replace(suite, tasks=suite.tasks[::-1])) == a    # task order
    assert _first_seeds([None], replace(suite, tasks=suite.tasks[1:]))["none"].items() <= a["none"].items()


def test_seed_metadata_is_complete_and_stable(tmp_path):
    def once():
        st = MemStore()
        e = run_suite(FakeGenerator(outcome_by_seed), tiny_suite(), repetitions=2, hardware=HW, store=st,
                      results_dir=str(tmp_path))
        return e, st
    (a, sa), (b, _) = once(), once()
    assert a.config == b.config
    plan = a.config["seed_schedule"]
    assert plan["applied"] is True and "bootstrap_seed" not in plan      # intervals use no random numbers
    assert all(t.metrics["repetition_seed"] == plan["base_seeds"][t.task_id][t.repetition] for t in sa.trials)
    saved = json.loads(open(a.summary["results_file"], encoding="utf-8").read())
    assert json.dumps(plan) in json.dumps(saved)                                 # on disk too


def test_unknown_and_unpaired_seeds_are_not_invented():
    class NoSeed:
        name = "noseed"

        def fresh(self):
            return NoSeed()

        def optimize(self, task, generator, *, budget, run_id, sink=None):
            from forge.contracts.types import PipelineRun
            c = generator.generate_candidate(task, seed=None)
            c.seed = None
            return PipelineRun(id=run_id, task=task, candidates=[c], best_id=c.id, strategy=self.name)

    st = MemStore()
    e = run_suite(FakeGenerator(lambda task, seed: (0.5, False)), tiny_suite(2), optimizer=NoSeed(), hardware=HW, store=st)
    assert e.config["seed_schedule"]["applied"] is False
    assert any("not seed-paired" in x for x in e.limitations)
    assert len(st.trials) == 2 and all(t.metrics["seed"] is None and t.metrics["candidate_seeds"] == [None] for t in st.trials)


def test_compare_warns_when_seed_schemes_differ():
    st = MemStore()
    a = run_suite(FakeGenerator(outcome_by_seed), tiny_suite(), hardware=HW, store=st)
    b = run_suite(FakeGenerator(outcome_by_seed), tiny_suite(), hardware=HW)
    rows = [t for t in st.trials if t.experiment_id == a.id]
    assert not any("seed scheme" in w for w in compare_experiments(a, b, rows, rows)["warnings"])
    del a.config["seed_scheme"]                                # as in files recorded before the fix
    assert any("seed scheme" in w for w in compare_experiments(a, b, rows, rows)["warnings"])
