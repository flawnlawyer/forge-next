"""Replication identifiers select another set of model seeds; without one nothing changes."""
import functools
import hashlib
import inspect
import json
import random
import threading
from pathlib import Path

import pytest

from forge.contracts.errors import ModelTimeout, ValidationError
from forge.contracts.types import ExperimentRecord
from forge.evaluation import benchmark as bm
from forge.evaluation import load_suite, render_markdown, run_suite, shared_seeds, trial_seed
from forge.models import ScriptedProvider, report_delivery

from eval_fakes import FakeGenerator, FakeOptimizer, ListSink, MemStore
from test_manifest import CODE, pipeline
from test_optimizer_isolation import HW, STRATEGIES, WAIT_S, Generator, suite, together
from test_seed_integrity import Strategy, entries, journal, plan

BUDGET = 3


def bench(replication=None, *, generator=None, store=None, s=None, **kw):
    st = store if store is not None else MemStore()
    kw.setdefault("budget", BUDGET)
    exp = run_suite(generator or FakeGenerator(lambda t, x: (0.5, False)), s or suite("t", 2), store=st, hardware=HW,
                    replication=replication, **kw)
    return exp, [t for t in st.trials if t.experiment_id == exp.id]


def used(rows):
    return [s for t in rows for s in t.metrics["candidate_seeds"]]


# ------------------------------------------------------------------ the default is what it was
def test_default_seeds_are_byte_for_byte_the_old_ones():
    def old(task_id, repetition):              # the algorithm as it was before replications, written out again
        h = hashlib.sha256(("forge-trial|%s|%d" % (task_id, repetition)).encode("utf-8")).hexdigest()
        return int(h[:16], 16) % (2 ** 31 - 2 ** 16)
    ids = load_suite("canvas-basic").task_ids + load_suite("smoke").task_ids + ["a|1", "\u00e9", '["r","t",0]', "x" * 500]
    assert all(trial_seed(t, r) == trial_seed(t, r, None) == old(t, r) for t in ids for r in range(50))
    assert trial_seed("bar-chart", 0) == 72411019
    exp, rows = bench(repetitions=2)
    assert exp.config["seed_scheme"] == "per-task-v1" and exp.config["replication"] is None
    assert plan(exp)["derivation"] == "int(sha256('forge-trial|<task id>|<repetition>').hex[:16], 16) % 2147418112"
    assert "Replication" not in exp.procedure and plan(exp)["compared_with"] is None
    assert {t.metrics["replication"] for t in rows} == {None}


def test_derivation_with_an_identifier_is_fixed_and_as_documented():
    exp, _ = bench("r2")
    text = 'forge-trial-replication|["r2","t0",0]'
    want = int(hashlib.sha256(text.encode()).hexdigest()[:16], 16) % 2147418112
    assert plan(exp)["base_seeds"]["t0"] == [want] == [trial_seed("t0", 0, "r2")] == [1380466299]
    rule = exp.config["manifest"]["effective"]["seeds"]
    assert rule["replication"] == "r2" and rule["scheme"] == exp.config["seed_scheme"] == "per-task-replication-v1"
    assert "forge-trial-replication|<compact JSON of [replication, task id, repetition]>" in rule["derivation"]


def test_different_inputs_never_hash_the_same_text(monkeypatch):
    """Separators inside ids cannot make two inputs look alike, nor a replicated one look like a default one."""
    texts = []
    real = hashlib.sha256
    monkeypatch.setattr(bm.hashlib, "sha256", lambda b: texts.append(b) or real(b))
    ids = ["a", "a|1", "a|1|0", '["r","a",0]', 'a",0]', "-replication|a", "r|a"]
    inputs = [(t, r, k) for t in ids for r in (0, 1, 10) for k in (None, "r", "r.1", "a", "0")]
    for i in inputs:
        trial_seed(*i)
    assert len(set(texts)) == len(inputs)


@pytest.mark.parametrize("bad", ["", " ", "a b", "r1 ", "r1\n", "R1", "-r", "x" * 65, "\u00e9", 1, True, ["r"], "default", "none", "null"])
def test_unclear_identifiers_are_refused_before_any_work(bad, tmp_path):
    gen, st = FakeGenerator(None), MemStore()
    with pytest.raises(ValidationError, match="replication must be"):
        bench(bad, generator=gen, store=st, results_dir=str(tmp_path))
    with pytest.raises(ValidationError, match="replication must be"):
        trial_seed("a", 0, bad)
    assert gen.calls == [] and st.experiments == {} and list(tmp_path.iterdir()) == []


# ------------------------------------------------------------------ every optimizer
@pytest.mark.parametrize("name", ["none"] + sorted(STRATEGIES))
def test_replications_reproduce_differ_and_stay_paired(name):
    def once(replication):
        p = pipeline(ScriptedProvider(lambda r: "no code" if name == "refine" else CODE))
        exp, rows = bench(replication, generator=p, repetitions=2, optimizer=STRATEGIES[name]() if name != "none" else None)
        width = 1 if name in ("none", "single") else BUDGET
        want = [trial_seed(t, r, *([replication] if replication else [])) + i
                for r in range(2) for t in ("t0", "t1") for i in range(width)]
        assert [r.seed for r in p.provider.calls] == used(rows) == want              # what the provider received
        assert plan(exp)["applied"] is True
        assert {t.metrics["replication"] for t in rows} == {replication}
        assert exp.config["replication"] == exp.config["manifest"]["requested"]["replication"] == replication
        return exp, want
    (d, sd), (a, sa), (a2, sa2), (b, sb) = once(None), once("r1"), once("r1"), once("r2")
    assert sa == sa2 and a.config == a2.config                                       # same identifier: a repeat
    assert not set(sa) & set(sb) and not set(sa) & set(sd) and not set(sb) & set(sd)
    prints = [e.config["manifest"]["config_fingerprint"] for e in (d, a, a2, b)]
    assert prints[1] == prints[2] and len(set(prints)) == 3
    assert shared_seeds(a, b) == shared_seeds(a, d) == [] and len(shared_seeds(a, a2)) == 4


def test_strategies_and_task_order_do_not_change_the_seeds_of_a_replication():
    first = {}
    for name in ["none"] + sorted(STRATEGIES):
        for order in (1, -1):
            s = suite("t", 3)
            s.tasks = s.tasks[::order]
            _, rows = bench("r1", s=s, optimizer=STRATEGIES[name]() if name != "none" else None)
            first[name, order] = {t.task_id: t.metrics["candidate_seeds"][0] for t in rows}
    assert len(first) == 12 and all(v == first["none", 1] for v in first.values())


def test_bandit_choice_seed_is_not_replicated_and_says_so():
    exp, _ = bench("r1", optimizer=STRATEGIES["thompson"]())
    assert any("has a seed of its own (seed = 5)" in x and "replications share it" in x for x in exp.limitations)
    for replication, name in ((None, "thompson"), ("r1", "best_of_n")):
        exp, _ = bench(replication, optimizer=STRATEGIES[name]())
        assert not any("seed of its own" in x for x in exp.limitations)


# ------------------------------------------------------------------ failures keep identifier and seeds
def test_model_failures_and_retries():
    class Retries(FakeGenerator):
        def generate_candidate(self, task, *, seed=None, **kw):
            report_delivery(seed)                  # a first attempt, before the one FakeGenerator reports
            return super().generate_candidate(task, seed=seed, **kw)

    def flaky(task, seed):
        if seed % 2:
            raise ModelTimeout("slow")
        return 0.5, False
    st = MemStore()
    exp, rows = bench("r1", generator=Retries(flaky), store=st, optimizer=STRATEGIES["best_of_n"]())
    assert [[d["seed"] for d in e["delivered"]] for e in entries(st)] == [[s, s] for s in used(rows)]
    assert used(rows) == [trial_seed(t, 0, "r1") + i for t in ("t0", "t1") for i in range(BUDGET)] and plan(exp)["applied"] is True


def test_crashed_optimizer():
    def crash(self, task, gen, budget):
        gen.generate_candidate(task, seed=self.base_seed)
        raise RuntimeError("late")
    exp, rows = bench("r1", optimizer=Strategy(crash))
    assert used(rows) == [trial_seed("t0", 0, "r1"), trial_seed("t1", 0, "r1")] and plan(exp)["applied"] is True
    assert all(t.metrics["error"] and t.metrics["replication"] == "r1" for t in rows)


def test_interrupted_run(tmp_path, monkeypatch):
    def stop(task, seed):
        if task.id == "t1":
            raise KeyboardInterrupt
        return 0.5, False
    with pytest.raises(KeyboardInterrupt):
        bench("r1", generator=FakeGenerator(stop), results_dir=str(tmp_path / "a"))
    saved = json.loads(next((tmp_path / "a").glob("*.json")).read_text(encoding="utf-8"))
    trial = saved["summary"]["interrupted_trial"]
    assert (trial["replication"], trial["repetition_seed"]) == ("r1", trial_seed("t1", 0, "r1"))
    assert saved["config"]["replication"] == "r1" and saved["config"]["seed_schedule"]["applied"] is False
    monkeypatch.setattr(bm, "_write_json_atomic", lambda path, data, real=bm._write_json_atomic:
                        real(path, data) if data["status"] == "running" else (_ for _ in ()).throw(OSError("full")))
    with pytest.raises(OSError):
        bench("r1", results_dir=str(tmp_path / "b"))
    lines = journal(tmp_path / "b")
    assert lines[0]["replication"] == "r1" and {x["metrics"]["replication"] for x in lines if x["event"] == "row"} == {"r1"}


def test_every_record_names_the_replication(tmp_path):
    sink = ListSink()
    exp, rows = bench("r1", sink=sink, results_dir=str(tmp_path))
    path = Path(exp.summary["results_file"])
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["config"]["replication"] == "r1" and [r["metrics"]["replication"] for r in data["rows"]] == ["r1", "r1"]
    assert "| Replication | r1 |" in path.with_suffix(".md").read_text(encoding="utf-8")
    assert "Replication 'r1'" in exp.procedure
    assert next(e for e in sink.events if e.kind == "benchmark.start").data["replication"] == "r1"
    assert "| Replication | none (default seeds) |" in render_markdown(*bench())


# ------------------------------------------------------------------ concurrency
@pytest.mark.parametrize("name", sorted(set(STRATEGIES) - {"single"}))
def test_replications_of_one_suite_running_together(name):
    """Same suite, same optimizer object, calls strictly alternating: only the identifier differs."""
    ids = [None, "r1", "r2"]
    meet, shared, s = threading.Barrier(3, timeout=WAIT_S), STRATEGIES[name](), suite("t", 2)
    gens = [Generator(lambda n: meet.wait()) for _ in ids]
    out = together(*[functools.partial(bench, k, generator=g, s=s, optimizer=shared, repetitions=2) for k, g in zip(ids, gens)])
    for k, g, (exp, rows) in zip(ids, gens, out):
        want = [(t, trial_seed(t, r, k) + i) for r in range(2) for t in ("t0", "t1") for i in range(BUDGET)]
        assert g.calls == want and used(rows) == [x for _, x in want]
        assert plan(exp)["applied"] is True and {t.metrics["replication"] for t in rows} == {k}


# ------------------------------------------------------------------ collisions
def brute(a, wa, b, wb):
    out = []
    for t, seeds in a.items():
        for r, s in enumerate(seeds):
            for t2, seeds2 in b.items():
                for r2, s2 in enumerate(seeds2):
                    both = set(range(s, s + wa)) & set(range(s2, s2 + wb))
                    if both:
                        out.append((t, r, t2, r2, min(both), len(both)))
    return sorted(out)


def test_overlap_search_agrees_with_comparing_every_seed():
    rng, hits = random.Random(1), 0
    for _ in range(300):
        a, b = ({"t%d" % i: [rng.randrange(120) for _ in range(rng.randint(1, 3))] for i in range(rng.randint(1, 4))} for _ in "ab")
        wa, wb = rng.randint(1, 12), rng.randint(1, 12)
        got = sorted((x["a"][0], x["a"][1], x["b"][0], x["b"][1], x["first_seed"], x["count"]) for x in bm._overlaps(a, wa, b, wb))
        assert got == brute(a, wa, b, wb)
        hits += len(got)
    assert hits > 300


def _seeds(monkeypatch, table):
    """Replace the hash so that identifiers collide on demand; ``table`` maps identifier -> offset."""
    monkeypatch.setattr(bm, "trial_seed", lambda t, r, k=None: 1000 + table[k] + 100 * int(t[1:]) + 10 * r)


def test_collision_with_the_default_plan_is_refused(monkeypatch, tmp_path):
    _seeds(monkeypatch, {None: 0, "far": 5000, "near": 2})
    gen, st = FakeGenerator(lambda t, s: (0.5, False)), MemStore()
    with pytest.raises(ValidationError, match="'near' would reuse 2 model seed.* of the default plan; choose another") as err:
        bench("near", generator=gen, store=st, optimizer=FakeOptimizer(), results_dir=str(tmp_path))      # 1000-1002, 1002-1004
    assert err.value.details["shared"][0] == {"a": ["t0", 0], "b": ["t0", 0], "first_seed": 1002, "count": 1}
    assert gen.calls == [] and st.experiments == {} and list(tmp_path.iterdir()) == []
    assert plan(bench("near", optimizer=FakeOptimizer(), budget=2)[0])["applied"] is True                   # 1002-1003 are free
    assert bench("far")[0].status == "completed"


def test_collision_with_a_stored_replication_is_refused(monkeypatch):
    _seeds(monkeypatch, {None: 0, "a": 5000, "b": 5001, "c": 9000})
    st, gen = MemStore(), FakeGenerator(lambda t, s: (0.5, False))
    first, _ = bench("a", store=st, optimizer=FakeOptimizer())
    with pytest.raises(ValidationError, match="'b' would reuse 4 model seed.*%s .replication 'a'" % first.id) as err:
        bench("b", generator=gen, store=st, optimizer=FakeOptimizer())
    assert err.value.details["experiment_id"] == first.id and gen.calls == [] and len(st.experiments) == 1
    again, _ = bench("a", store=st, optimizer=FakeOptimizer())                       # repeating "a" is allowed
    assert plan(again)["base_seeds"] == plan(first)["base_seeds"]
    other, _ = bench("c", store=st, optimizer=FakeOptimizer())
    assert plan(other)["compared_with"] == {"default_plan": True, "stored_experiments": 2, "stored_without_plan": 0}


def test_stored_default_run_with_more_repetitions_is_searched_too(monkeypatch):
    _seeds(monkeypatch, {None: 0, "a": 30})                                         # default repetition 3 = "a" repetition 0
    st = MemStore()
    bench(store=st, repetitions=4)
    with pytest.raises(ValidationError, match="default plan"):
        bench("a", store=st)
    bench("a")                                                                      # without that record nothing is shared


def test_records_without_a_plan_are_counted_not_assumed_free():
    st = MemStore()
    st.put_experiment(ExperimentRecord(id="old", name="old", dataset="suite-t", config={"budget": 1}))
    st.put_experiment(ExperimentRecord(id="else", name="else", dataset="another", config={}))
    exp, _ = bench("a", store=st)
    assert plan(exp)["compared_with"] == {"default_plan": True, "stored_experiments": 0, "stored_without_plan": 1}
    assert shared_seeds(exp, st.get_experiment("old")) is None


def test_overlap_inside_a_replication_is_still_refused(monkeypatch):
    monkeypatch.setattr(bm, "trial_seed", lambda t, r, k=None: 10 ** 6 * bool(k) + int(t[1:]) * (2 if k else 100))
    bench(optimizer=FakeOptimizer())
    with pytest.raises(ValidationError, match="trials would share sampling seeds"):
        bench("a", optimizer=FakeOptimizer())


def test_collisions_are_as_rare_as_for_random_seeds():
    """100 identifiers, 120 trials each, 512 seeds per trial, wide enough to see some. Deterministic, so never flaky."""
    ids, width = load_suite("canvas-basic").task_ids, 512
    marks = sorted((trial_seed(t, r, "r%d" % k), k) for k in range(100) for t in ids for r in range(5))
    found = 0
    for i, (s, k) in enumerate(marks):
        for s2, k2 in marks[i + 1:]:
            if s2 - s >= width:
                break
            found += k != k2
    expected = (100 * 99 / 2) * 120 * 120 * (2 * width - 1) / bm._SEED_SPAN
    assert abs(found - expected) < 4 * expected ** 0.5, (found, expected)
    # and no replication is another one shifted by a constant
    shifts = {trial_seed(t, 0, "r1") - trial_seed(t, 0, "r2") for t in ids}
    assert len(shifts) == len(ids)


def test_new_argument_comes_last_so_positional_calls_keep_their_meaning():
    from forge.api import Forge
    for f in (run_suite, Forge.benchmark, Forge.submit_benchmark, trial_seed):
        assert list(inspect.signature(f).parameters)[-1] == "replication"
