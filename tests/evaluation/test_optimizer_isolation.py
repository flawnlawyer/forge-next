"""Each benchmark works on its own optimizer: overlapping runs must not change each other's seeds or learning.

``Meeting`` forces the overlap. Both benchmarks wait for each other inside every model call, so the calls
alternate in every run of the test and nothing depends on thread timing.
"""
import functools
import json
import os
import random
import threading
import time
import types
from collections import deque

import pytest

from forge.contracts.errors import ValidationError
from forge.contracts.types import GenerationRequest, HardwareProfile, PipelineRun
from forge.evaluation import benchmark as bm
from forge.evaluation import run_suite, trial_seed
from forge.evaluation.tasks import parse_suite
from forge.optimize import BestOfN, IterativeRefinement, PromptBandit, SingleShot

from eval_fakes import FakeGenerator, FakeOptimizer, MemStore

HW = HardwareProfile(os="Windows", cpu_logical=2, mem_total=2**30, python="3", tier="standard")
WAIT_S = 20
STRATEGIES = {
    "single": SingleShot,
    "best_of_n": lambda: BestOfN(threshold=2.0),
    "refine": lambda: IterativeRefinement(threshold=2.0, patience=9),
    "ucb1": lambda: PromptBandit(threshold=2.0),
    "thompson": lambda: PromptBandit(algorithm="thompson", seed=5, threshold=2.0),
}


def suite(prefix, n=3):
    return parse_suite({"format": 1, "name": "suite-" + prefix, "version": "1.0.0", "description": "t", "references": {},
                        "tasks": [{"id": "%s%d" % (prefix, i), "prompt": "p", "checks": ["1"], "category": "c"}
                                  for i in range(n)]})


def seeds_of(s, reps, budget):
    """Model-call seeds a run must send, in order."""
    return [(t.id, trial_seed(t.id, r) + i) for r in range(reps) for t in s.tasks for i in range(budget)]


class Generator(FakeGenerator):
    """Records what each model call received; ``before_call`` runs inside the call, before it is answered."""

    def __init__(self, before_call=None):
        super().__init__(lambda task, seed: ((seed % 7) / 10, False))
        self.before_call = before_call
        self.variants = []

    def generate_candidate(self, task, *, seed=None, prompt_variant=None, **kw):
        self.variants.append(prompt_variant)
        cand = super().generate_candidate(task, seed=seed, prompt_variant=prompt_variant, **kw)
        if self.before_call is not None:
            self.before_call(len(self.calls))
        return cand


def together(*jobs):
    """Run callables at the same time; re-raise the first failure."""
    out, errors = [None] * len(jobs), []

    def call(i, job):
        try:
            out[i] = job()
        except BaseException as exc:
            errors.append(exc)
    threads = [threading.Thread(target=call, args=(i, j), daemon=True) for i, j in enumerate(jobs)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(WAIT_S * 2)
    assert not any(t.is_alive() for t in threads), "deadlock"
    if errors:
        raise errors[0]
    return out


def check_rows(exp, store, s, reps, budget):
    assert [(t.task_id, t.repetition) for t in store.trials] == [(t.id, r) for r in range(reps) for t in s.tasks]
    for t in store.trials:
        base = trial_seed(t.task_id, t.repetition)
        assert t.experiment_id == exp.id
        assert t.metrics["repetition_seed"] == base
        assert t.metrics["candidate_seeds"] == [base + i for i in range(budget)]
        assert store.runs[t.run_id].task.id == t.task_id
        assert t.candidate_id in [c.id for c in store.runs[t.run_id].candidates]


# ------------------------------------------------------------------ overlapping benchmarks
@pytest.mark.parametrize("n_runs", [2, 4])
@pytest.mark.parametrize("name", ["best_of_n", "refine", "ucb1", "thompson"])
def test_regression_shared_optimizer_mixed_seeds_of_interleaved_benchmarks(name, n_runs):
    """The original defect: run_suite wrote base_seed on the optimizer object that both runs were using."""
    shared = STRATEGIES[name]()
    meet = threading.Barrier(n_runs, timeout=WAIT_S)
    suites = [suite("abcd"[i]) for i in range(n_runs)]
    gens = [Generator(lambda n: meet.wait()) for _ in suites]
    stores = [MemStore() for _ in suites]
    exps = together(*[functools.partial(run_suite, g, s, optimizer=shared, budget=3, repetitions=2, hardware=HW, store=st)
                      for g, s, st in zip(gens, suites, stores)])
    for exp, gen, s, st in zip(exps, gens, suites, stores):
        assert gen.calls == seeds_of(s, 2, 3)                  # what the model was given, not what was planned
        check_rows(exp, st, s, 2, 3)


def test_different_strategies_interleave_without_effect():
    meet = threading.Barrier(2, timeout=WAIT_S)
    a, b, ga, gb = suite("a"), suite("b"), Generator(lambda n: meet.wait()), Generator(lambda n: meet.wait())
    together(lambda: run_suite(ga, a, optimizer=STRATEGIES["ucb1"](), budget=2, hardware=HW),
             lambda: run_suite(gb, b, optimizer=STRATEGIES["best_of_n"](), budget=2, hardware=HW))
    assert ga.calls == seeds_of(a, 1, 2) and gb.calls == seeds_of(b, 1, 2)


def test_results_stay_with_their_benchmark_when_the_first_finishes_last(tmp_path):
    """A starts first and stops in its first model call until B has completely finished."""
    shared, sa, sb = STRATEGIES["best_of_n"](), suite("a"), suite("b", 2)
    a_started, b_done = threading.Event(), threading.Event()
    order = []

    def hold(n):
        if n == 1:
            a_started.set()
            assert b_done.wait(WAIT_S)
    ga, gb, sta, stb = Generator(hold), Generator(), MemStore(), MemStore()
    kw = dict(hardware=HW, name="same name", results_dir=str(tmp_path), optimizer=shared)

    def run_a():
        exp = run_suite(ga, sa, store=sta, budget=3, repetitions=2, config={"who": "a"}, **kw)
        order.append("a")
        return exp

    def run_b():
        assert a_started.wait(WAIT_S)
        exp = run_suite(gb, sb, store=stb, budget=2, repetitions=1, config={"who": "b"}, **kw)
        order.append("b")
        b_done.set()
        return exp
    ea, eb = together(run_a, run_b)
    assert order == ["b", "a"]
    for who, exp, gen, st, s, reps, budget in (("a", ea, ga, sta, sa, 2, 3), ("b", eb, gb, stb, sb, 1, 2)):
        assert gen.calls == seeds_of(s, reps, budget)
        check_rows(exp, st, s, reps, budget)
        with open(exp.summary["results_file"], encoding="utf-8") as fh:
            saved = json.load(fh)
        assert saved["experiment_id"] == exp.id and saved["dataset"]["name"] == s.name
        assert saved["config"]["who"] == who and saved["config"]["budget"] == budget
        assert set(saved["config"]["seed_schedule"]["base_seeds"]) == {t.id for t in s.tasks}
        assert [r["metrics"]["candidate_seeds"] for r in saved["rows"]] == [t.metrics["candidate_seeds"] for t in st.trials]
        assert {r["experiment_id"] for r in saved["rows"]} == {exp.id}


def test_benchmarks_that_finish_in_the_same_second_keep_separate_files(tmp_path):
    """Regression: the file name was chosen with exists() and written later, so one run replaced the other's."""
    gate = threading.Barrier(8, timeout=WAIT_S)

    def claim():
        gate.wait()
        return [bm._results_path(str(tmp_path), "x", 1.0) for _ in range(5)]
    paths = [p for got in together(*[claim] * 8) for p in got]
    assert len(set(paths)) == 40 == len(os.listdir(tmp_path))


def test_failed_save_leaves_no_empty_results_file(tmp_path, monkeypatch):
    def broken(*a):
        raise OSError("disk full")
    monkeypatch.setattr(bm, "_write_json_atomic", broken)
    with pytest.raises(OSError, match="disk full"):
        run_suite(Generator(), suite("a"), hardware=HW, results_dir=str(tmp_path))
    assert os.listdir(tmp_path) == []


# ------------------------------------------------------------------ learning state
@pytest.mark.parametrize("name", ["ucb1", "thompson"])
def test_bandit_starts_every_benchmark_from_its_initial_state(name):
    def choices(opt, before_call=None):
        gen = Generator(before_call)
        run_suite(gen, suite("a", 5), optimizer=opt, budget=3, hardware=HW)
        return gen.variants
    alone = choices(STRATEGIES[name]())
    assert len(set(alone)) == 3 and len(alone) == 15
    shared = STRATEGIES[name]()
    assert choices(shared) == choices(shared) == alone                          # one after the other
    meet = threading.Barrier(2, timeout=WAIT_S)
    assert together(*[lambda: choices(shared, lambda n: meet.wait())] * 2) == [alone, alone]     # at once
    for _ in range(9):
        shared.update("stepwise", 1.0)                                          # learned elsewhere
    trained = shared.state_dict()
    assert choices(shared) == alone
    assert shared.state_dict() == trained                                       # and not trained by benchmarks


def test_fresh_bandit_ignores_loaded_and_learned_state():
    a = PromptBandit(["x", "y"], "thompson", 3, exploration=0.5, temperature=0.4, threshold=0.7, base_seed=8)
    initial = a.state_dict()
    other = PromptBandit(["y", "z"], "ucb1", 9)
    other.update("z", 1.0)
    a.load_state_dict(other.state_dict())
    a.update("new", 1.0)
    b = a.fresh()
    assert b.state_dict() == initial
    assert (b.temperature, b.threshold, b.base_seed) == (0.4, 0.7, 8)
    b.update("x", 1.0)
    assert a.fresh().state_dict() == initial and "x" not in {v for v, s in a.stats().items() if s["pulls"]}


def test_optimizer_handed_in_is_not_modified():
    for make in STRATEGIES.values():
        opt = make()
        before = {k: repr(v) for k, v in vars(opt).items() if k not in ("_lock", "_rng")}
        run_suite(Generator(), suite("a"), optimizer=opt, budget=2, hardware=HW)
        assert {k: repr(v) for k, v in vars(opt).items() if k not in ("_lock", "_rng")} == before


# ------------------------------------------------------------------ construction
def test_fresh_keeps_every_setting():
    stop = threading.Event()
    for opt in (SingleShot(seed=4, cancel=stop.is_set),
                BestOfN(2, 0.5, temperatures=[0.1, 0.9], base_seed=7, cancel=stop.is_set),
                IterativeRefinement(5, 0.6, 2, temperature=0.3, base_seed=7, feedback_chars=99, cancel=stop.is_set)):
        new = opt.fresh()
        assert new is not opt and type(new) is type(opt) and vars(new) == vars(opt)
        run_suite(Generator(), suite("a"), optimizer=opt, budget=2, hardware=HW)      # a shared stop signal is fine


def test_settings_that_cannot_be_carried_over_are_refused():
    class Sub(BestOfN):
        pass
    patched, bandit, reseeded = BestOfN(), PromptBandit(), PromptBandit()
    patched.optimize = lambda *a, **k: None
    bandit.algorithm, reseeded.seed = "thompson", 3
    for opt, text in ((Sub(), "own fresh"), (patched, "optimize would not carry over"),
                      (bandit, "assigned after construction"), (reseeded, "assigned after construction")):
        with pytest.raises(ValidationError, match=text):
            opt.fresh()
    tuned = BestOfN()
    tuned.threshold, tuned.n_default = 0.5, 9                # plain settings do carry over
    assert vars(tuned.fresh()) == vars(tuned)


class Custom:
    name = "custom"

    def __init__(self, **attrs):
        self.base_seed = 0
        self.__dict__.update(attrs)

    def optimize(self, task, generator, *, budget, run_id, sink=None):
        c = generator.generate_candidate(task, seed=self.base_seed)
        return PipelineRun(id=run_id, task=task, candidates=[c], best_id=c.id, strategy=self.name)


class Slotted(Custom):
    __slots__ = ("hidden",)


def slotted(value):
    s = Slotted()
    s.hidden = value
    return s


class Named:
    def __init__(self, data):
        self.data = data


class ClassState(Custom):
    history = []


def _closure(data):
    return lambda: data


def _default(x, data):
    def f(y=data):
        return y
    return f


SHARED = [1]
REFUSED = {
    "list": (lambda: Custom(log=SHARED), "share the mutable object at log"),
    "nested": (lambda: Custom(a={"b": (1, [SHARED])}), "share the mutable object at a"),
    "object": (lambda: Custom(model=Named(SHARED)), "at model.data"),
    "slot": (lambda: slotted(SHARED), "at hidden"),
    "closure": (lambda: Custom(f=_closure(SHARED)), "share the mutable"),
    "default": (lambda: Custom(f=_default(0, SHARED)), "share the mutable"),
    "bound method": (lambda: Custom(f=SHARED.append), "share the mutable"),
    "partial": (lambda: Custom(f=functools.partial(print, SHARED)), "share the mutable"),
    "mapping proxy": (lambda: Custom(f=types.MappingProxyType({"a": SHARED})), "share the mutable"),
    "deque": (lambda: Custom(f=deque([SHARED])), "share the mutable"),
    "class attribute": (lambda: ClassState(), "ClassState.history is a mutable class attribute"),
    "module random": (lambda: Custom(rng=random._inst), "share the mutable object at rng"),
    "unseeded": (lambda: Custom(rng=random.Random()), "differ at rng"),
    "clock": (lambda: Custom(t=time.perf_counter_ns()), "differ at t"),
    "system random": (lambda: Custom(rng=random.SystemRandom()), "operating system"),
    "None": (lambda: None, "not an optimizer"),
    "class": (lambda: Custom, "not an optimizer"),
}


@pytest.mark.parametrize("case", sorted(REFUSED))
def test_factory_that_shares_or_varies_state_is_refused_before_any_work(case):
    build, text = REFUSED[case]
    gen, st = Generator(), MemStore()
    with pytest.raises(ValidationError, match=text):
        run_suite(gen, suite("a"), optimizer_factory=build, hardware=HW, store=st)
    assert gen.calls == [] and st.experiments == {}


def test_optimizer_that_cannot_be_isolated_is_refused_before_any_work():
    class Self(Custom):
        def fresh(self):
            return self

    class Cached(Custom):
        def fresh(self):
            self.__dict__.setdefault("other", Custom())
            return self.other

    class SharesWithOriginal(Custom):
        def fresh(self):
            return SharesWithOriginal(log=self.log)

    class Other(Custom):
        def fresh(self):
            return Custom()
    one = Custom()
    for kw, text in ((dict(optimizer=Custom()), "no fresh"), (dict(optimizer=FakeOptimizer), "no fresh"),
                     (dict(optimizer=Self()), "existing optimizer"), (dict(optimizer=Cached()), "existing optimizer"),
                     (dict(optimizer=SharesWithOriginal(log=[])), "at log"), (dict(optimizer=Other()), "returned a Custom"),
                     (dict(optimizer_factory=lambda: one), "existing optimizer"),
                     (dict(optimizer=BestOfN(), optimizer_factory=BestOfN), "not both")):
        gen, st = Generator(), MemStore()
        with pytest.raises(ValidationError, match=text):
            run_suite(gen, suite("a"), hardware=HW, store=st, **kw)
        assert gen.calls == [] and st.experiments == {}


def test_factory_with_private_state_is_accepted():
    loop = []
    loop.append(loop)
    build = lambda: Custom(log=[], rng=random.Random(3), f=_closure({}), table=types.MappingProxyType({"a": (1, 2)}),
                           lock=threading.Lock(), request=GenerationRequest("m", "p"), s={"x", "y"}, fn=len)
    gen = Generator()
    run_suite(gen, suite("a"), optimizer_factory=build, hardware=HW)
    assert gen.calls == seeds_of(suite("a"), 1, 1)

    def cyclic():
        mine = []
        mine.append(mine)
        return Custom(loop=mine)
    run_suite(Generator(), suite("a"), optimizer_factory=cyclic, hardware=HW)
