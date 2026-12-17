import json
import random

import pytest

from forge.contracts.errors import ValidationError
from forge.contracts.types import GenerativeTask
from forge.optimize import PromptBandit
from optimize_fakes import FakeGenerator

MEANS = {"default": 0.45, "concise": 0.30, "stepwise": 0.75}


def noisy_generator(seed=123):
    rng = random.Random(seed)

    def fn(call):
        m = MEANS[call["prompt_variant"]]
        return min(1.0, max(0.0, rng.gauss(m, 0.15)))
    return FakeGenerator(reward_fn=fn)


def run_many(bandit, gen, n_tasks=80, budget=3):
    for i in range(n_tasks):
        bandit.optimize(GenerativeTask(id="t%d" % i, prompt="p"), gen, budget=budget, run_id="r%d" % i)


@pytest.mark.parametrize("algorithm", ["ucb1", "thompson"])
def test_bandit_converges_to_best_arm(algorithm):
    b = PromptBandit(algorithm=algorithm, seed=7, threshold=2.0)  # never early-stop
    gen = noisy_generator()
    run_many(b, gen)
    stats = b.stats()
    assert sum(s["pulls"] for s in stats.values()) == 240
    assert b.best_arm() == "stepwise"
    assert stats["stepwise"]["pulls"] > 0.6 * 240, stats
    # last 60 pulls concentrate on the best arm
    tail = [c["prompt_variant"] for c in gen.calls[-60:]]
    assert tail.count("stepwise") >= 45, tail.count("stepwise")


def test_ucb1_plays_every_arm_first(task):
    gen = FakeGenerator([0.1])
    run = PromptBandit(threshold=2.0).optimize(task, gen, budget=3, run_id="r")
    assert [c["prompt_variant"] for c in gen.calls] == ["default", "concise", "stepwise"]
    assert run.config["prompt_variants"] == {"c0": "default", "c1": "concise", "c2": "stepwise"}
    assert run.strategy == "bandit" and run.best_id == "c0"


def test_bandit_seeds_distinct_across_tasks():
    b = PromptBandit(threshold=2.0)
    gen = FakeGenerator([0.2])
    run_many(b, gen, n_tasks=3, budget=2)
    seeds = [c["seed"] for c in gen.calls]
    assert seeds == list(range(6))


def test_bandit_early_stop_and_best(task):
    gen = FakeGenerator([0.3, 1.0, 0.2])
    run = PromptBandit().optimize(task, gen, budget=5, run_id="r")
    assert len(gen.calls) == 2 and run.best_id == "c1"
    assert run.config["stopped_reason"] == "threshold"


def test_bandit_deterministic_with_seed():
    def trace(alg):
        b = PromptBandit(algorithm=alg, seed=11, threshold=2.0)
        gen = noisy_generator(5)
        run_many(b, gen, n_tasks=10)
        return [c["prompt_variant"] for c in gen.calls]
    assert trace("thompson") == trace("thompson")
    assert trace("ucb1") == trace("ucb1")


@pytest.mark.parametrize("algorithm", ["ucb1", "thompson"])
def test_state_round_trip_continues_identically(algorithm, tmp_path):
    a = PromptBandit(algorithm=algorithm, seed=3, threshold=2.0)
    run_many(a, noisy_generator(1), n_tasks=10)
    path = tmp_path / "bandit.json"
    a.save(str(path))
    state = json.loads(path.read_text(encoding="utf-8"))
    assert state["version"] == 1 and state["total_pulls"] == 30

    b = PromptBandit(algorithm="ucb1", seed=999, threshold=2.0)  # threshold is config, not state
    b.load(str(path))
    assert b.state_dict() == a.state_dict()
    ga, gb = noisy_generator(2), noisy_generator(2)
    run_many(a, ga, n_tasks=5)
    run_many(b, gb, n_tasks=5)
    assert [c["prompt_variant"] for c in ga.calls] == [c["prompt_variant"] for c in gb.calls]
    assert [c["seed"] for c in ga.calls] == [c["seed"] for c in gb.calls]


def test_load_keeps_new_variants_fresh():
    a = PromptBandit(variants=["default", "concise"])
    a.update("default", 0.5)
    b = PromptBandit(variants=["default", "stepwise"])
    b.load_state_dict(a.state_dict())
    assert b.variants == ["default", "concise", "stepwise"]
    assert b.stats()["stepwise"]["pulls"] == 0 and b.stats()["default"]["pulls"] == 1


@pytest.mark.parametrize("state", [{}, {"version": 2}, {"version": 1, "algorithm": "x"},
                                   {"version": 1, "algorithm": "ucb1", "variants": ["a"], "arms": {}},
                                   {"version": 1, "algorithm": "ucb1", "variants": ["a"],
                                    "arms": {"a": {"pulls": 1, "reward_sum": 0, "alpha": 0, "beta": 1}}}])
def test_load_rejects_bad_state(state):
    with pytest.raises(ValidationError):
        PromptBandit().load_state_dict(state)


def test_load_bad_file(tmp_path):
    p = tmp_path / "x.json"
    p.write_text("not json", encoding="utf-8")
    with pytest.raises(ValidationError):
        PromptBandit().load(str(p))


def test_constructor_validation():
    with pytest.raises(ValidationError):
        PromptBandit(algorithm="eps-greedy")
    with pytest.raises(ValidationError):
        PromptBandit(variants=["a", "a"])


def test_update_clamps_rewards():
    b = PromptBandit()
    b.update("default", 5.0)
    b.update("default", float("nan"))
    s = b.stats()["default"]
    assert s["pulls"] == 2 and s["mean"] == 0.5
