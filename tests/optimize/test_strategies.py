import threading

import pytest

from forge.contracts.config import ForgeConfig
from forge.contracts.errors import ConfigError, JobCancelled, ModelTimeout, ValidationError
from forge.contracts.protocols import Optimizer
from forge.contracts.registry import REGISTRY
from forge.contracts.types import (CheckResult, PipelineRun, SandboxResult, StageRecord,
                                   StageStatus)
from forge.optimize import (BestOfN, IterativeRefinement, PromptBandit, SingleShot,
                            create_optimizer)
from optimize_fakes import FakeGenerator, make_candidate


# ----------------------------------------------------------------- single
def test_single_shot(task, sink):
    gen = FakeGenerator([0.4])
    run = SingleShot().optimize(task, gen, budget=5, run_id="r1", sink=sink)
    assert isinstance(run, PipelineRun)
    assert len(run.candidates) == 1 and run.best_id == "c0"
    assert gen.calls[0]["seed"] == 0
    assert run.strategy == "single" and run.finished_at is not None
    assert run.config["stopped_reason"] == "done"
    assert sink.kinds() == ["optimize.candidate", "optimize.done"]
    assert all(e.run_id == "r1" for e in sink.events)


@pytest.mark.parametrize("bad", [0, -1, 1.5, True])
def test_invalid_budget(task, bad):
    with pytest.raises(ValidationError):
        SingleShot().optimize(task, FakeGenerator([0.1]), budget=bad, run_id="r")


def test_none_budget_means_default_regression_e15(task):
    """Regression (QA E15): contract v1.1 says budget=None = optimizer default; Forge.run_task passes None."""
    run = SingleShot().optimize(task, FakeGenerator([0.4]), budget=None, run_id="r")
    assert len(run.candidates) == 1 and run.best.reward == 0.4


def test_protocol_conformance():
    for opt in (SingleShot(), BestOfN(), IterativeRefinement(), PromptBandit()):
        assert isinstance(opt, Optimizer)


# -------------------------------------------------------------- best-of-n
def test_best_of_n_picks_max_and_respects_budget(task, sink):
    gen = FakeGenerator([0.2, 0.7, 0.5, 0.1, 0.9])
    run = BestOfN().optimize(task, gen, budget=4, run_id="r", sink=sink)
    assert len(gen.calls) == 4 and len(run.candidates) == 4
    assert run.best_id == "c1" and run.best.reward == 0.7
    assert run.config["stopped_reason"] == "budget"
    assert sink.kinds().count("optimize.candidate") == 4 and sink.kinds()[-1] == "optimize.done"
    done = sink.events[-1].data
    assert done["best_id"] == "c1" and done["n_candidates"] == 4


def test_best_of_n_distinct_seeds_and_temperature_schedule(task):
    gen = FakeGenerator([0.1])
    BestOfN(temperatures=(0.2, 0.6, 0.8), base_seed=10).optimize(task, gen, budget=5, run_id="r")
    assert [c["seed"] for c in gen.calls] == [10, 11, 12, 13, 14]
    assert [c["temperature"] for c in gen.calls] == [0.2, 0.6, 0.8, 0.8, 0.8]


def test_best_of_n_early_stop(task):
    gen = FakeGenerator([0.3, 0.995, 0.1])
    run = BestOfN(threshold=0.99).optimize(task, gen, budget=8, run_id="r")
    assert len(gen.calls) == 2 and run.best_id == "c1"
    assert run.config["stopped_reason"] == "threshold"


def test_best_of_n_tie_break_earlier_wins(task):
    run = BestOfN().optimize(task, FakeGenerator([0.5, 0.8, 0.8, 0.8]), budget=4, run_id="r")
    assert run.best_id == "c1"


def test_best_of_n_default_budget(task):
    gen = FakeGenerator([0.1])
    BestOfN(n_default=3).optimize(task, gen, budget=None, run_id="r")
    assert len(gen.calls) == 3


def test_best_of_n_deterministic(task):
    a = BestOfN().optimize(task, FakeGenerator([0.3, 0.6, 0.6]), budget=3, run_id="r")
    b = BestOfN().optimize(task, FakeGenerator([0.3, 0.6, 0.6]), budget=3, run_id="r")
    assert a.best_id == b.best_id and [c.id for c in a.candidates] == [c.id for c in b.candidates]


def test_nan_reward_ranks_as_zero(task):
    run = BestOfN().optimize(task, FakeGenerator([float("nan"), 0.1]), budget=2, run_id="r")
    assert run.best_id == "c1"


# ------------------------------------------------------- generator errors
def test_generator_exception_becomes_zero_candidate(task, sink):
    gen = FakeGenerator([RuntimeError("boom"), ModelTimeout("slow"), 0.4])
    run = BestOfN().optimize(task, gen, budget=3, run_id="r", sink=sink)
    assert len(run.candidates) == 3
    bad, timeout, good = run.candidates
    assert bad.reward == 0.0 and bad.evaluation.details["error"]["code"] == "generator_exception"
    assert "RuntimeError: boom" in bad.evaluation.details["error"]["message"]
    assert bad.stages[0].name == "generate" and bad.stages[0].status == StageStatus.FAILED
    assert timeout.evaluation.details["error"]["code"] == "model_timeout"
    assert run.best_id == good.id
    assert bad.seed == 0 and bad.task_id == task.id


def test_all_generator_calls_fail_still_returns_run(task):
    run = BestOfN().optimize(task, FakeGenerator([ValueError("x")]), budget=2, run_id="r")
    assert len(run.candidates) == 2 and run.best_id == run.candidates[0].id
    assert run.best.reward == 0.0


def test_generator_returning_garbage_is_handled(task):
    gen = FakeGenerator(reward_fn=lambda call: None)
    gen.generate_candidate = lambda task, **kw: "not a candidate"  # type: ignore[assignment]
    run = SingleShot().optimize(task, gen, budget=1, run_id="r")
    assert run.candidates[0].reward == 0.0
    assert "expected Candidate" in run.candidates[0].evaluation.details["error"]["message"]


def test_broken_sink_does_not_break_run(task):
    class Bad:
        def emit(self, e):
            raise OSError("disk full")
    run = BestOfN().optimize(task, FakeGenerator([0.2, 0.3]), budget=2, run_id="r", sink=Bad())
    assert len(run.candidates) == 2


# ------------------------------------------------------------- cancellation
def test_cancel_kwarg_stops_between_candidates(task, sink):
    flag = threading.Event()
    gen = FakeGenerator([0.1], on_call=lambda i: flag.set() if i == 1 else None)
    run = BestOfN().optimize(task, gen, budget=10, run_id="r", sink=sink, cancel=flag.is_set)
    assert len(gen.calls) == 2 and len(run.candidates) == 2
    assert run.config["stopped_reason"] == "cancelled" and run.config["cancelled"] is True
    assert sink.events[-1].kind == "optimize.done"
    assert sink.events[-1].data["stopped_reason"] == "cancelled"


def test_cancel_attribute(task):
    opt = IterativeRefinement(max_rounds=5)
    opt.cancel = lambda: True
    gen = FakeGenerator([0.1])
    run = opt.optimize(task, gen, budget=6, run_id="r")
    assert gen.calls == [] and run.candidates == [] and run.best_id is None
    assert run.config["stopped_reason"] == "cancelled"


def test_generator_job_cancelled_stops(task):
    gen = FakeGenerator([0.2, JobCancelled("stop"), 0.9])
    run = BestOfN().optimize(task, gen, budget=3, run_id="r")
    assert len(gen.calls) == 2 and len(run.candidates) == 1
    assert run.config["stopped_reason"] == "cancelled"


def test_cancel_callback_raising_is_ignored(task):
    def boom():
        raise RuntimeError
    run = BestOfN().optimize(task, FakeGenerator([0.2]), budget=2, run_id="r", cancel=boom)
    assert len(run.candidates) == 2


# --------------------------------------------------------------- refinement
def _failing_candidate(i, task, parent_id, reward):
    sb = SandboxResult(ok=False, page_errors=["TypeError: x is undefined"],
                       checks=[CheckResult(expression="window.__forge.colorFraction('#ff0000') > 0.1",
                                           passed=False, value=0.0)])
    return make_candidate(task.id, reward, cid="c%d" % i, sandbox=sb, parent_id=parent_id)


def test_refine_passes_feedback_and_lineage(task, sink):
    rewards = [0.2, 0.5, 0.8]
    gen = FakeGenerator(reward_fn=lambda call: _failing_candidate(
        len(gen.calls) - 1, task, call["parent_id"], rewards[len(gen.calls) - 1]))
    run = IterativeRefinement(max_rounds=2, patience=1).optimize(task, gen, budget=10, run_id="r",
                                                                 sink=sink)
    assert len(gen.calls) == 3
    assert gen.calls[0]["feedback"] is None and gen.calls[0]["parent_id"] is None
    assert gen.calls[1]["parent_id"] == "c0" and gen.calls[2]["parent_id"] == "c1"
    for call in gen.calls[1:]:
        assert "TypeError: x is undefined" in call["feedback"]
        assert "colorFraction" in call["feedback"]
    assert [c["seed"] for c in gen.calls] == [0, 1, 2]
    assert run.best_id == "c2" and run.candidates[2].parent_id == "c1"
    assert run.config["stopped_reason"] == "max_rounds"


def test_refine_feeds_back_from_best_not_latest(task):
    rewards = [0.6, 0.3, 0.4]
    gen = FakeGenerator(reward_fn=lambda call: _failing_candidate(
        len(gen.calls) - 1, task, call["parent_id"], rewards[len(gen.calls) - 1]))
    run = IterativeRefinement(max_rounds=2, patience=2).optimize(task, gen, budget=10, run_id="r")
    assert gen.calls[1]["parent_id"] == "c0" and gen.calls[2]["parent_id"] == "c0"
    assert run.best_id == "c0" and run.config["stopped_reason"] == "plateau"


def test_refine_stops_on_plateau(task):
    gen = FakeGenerator(reward_fn=lambda call: _failing_candidate(len(gen.calls) - 1, task,
                                                                  call["parent_id"], 0.4))
    run = IterativeRefinement(max_rounds=5, patience=1).optimize(task, gen, budget=10, run_id="r")
    assert len(gen.calls) == 2 and run.config["stopped_reason"] == "plateau"
    assert run.best_id == "c0"  # tie: earlier wins


def test_refine_stops_on_threshold(task):
    rewards = [0.3, 1.0, 0.2]
    gen = FakeGenerator(reward_fn=lambda call: _failing_candidate(
        len(gen.calls) - 1, task, call["parent_id"], rewards[len(gen.calls) - 1]))
    run = IterativeRefinement(max_rounds=5).optimize(task, gen, budget=10, run_id="r")
    assert len(gen.calls) == 2 and run.config["stopped_reason"] == "threshold"


def test_refine_respects_budget(task):
    rewards = [0.1, 0.2, 0.3, 0.4, 0.5]
    gen = FakeGenerator(reward_fn=lambda call: _failing_candidate(
        len(gen.calls) - 1, task, call["parent_id"], rewards[len(gen.calls) - 1]))
    run = IterativeRefinement(max_rounds=10).optimize(task, gen, budget=3, run_id="r")
    assert len(run.candidates) == 3 and run.config["stopped_reason"] == "budget"


def test_refine_after_generator_exception_uses_error_feedback(task):
    gen = FakeGenerator([ModelTimeout("model took too long"), 0.5])
    run = IterativeRefinement(max_rounds=1).optimize(task, gen, budget=2, run_id="r")
    assert len(run.candidates) == 2
    assert "model_timeout" in gen.calls[1]["feedback"]
    assert gen.calls[1]["parent_id"] == run.candidates[0].id


def test_refine_stops_when_no_feedback(task):
    # imperfect reward but all components perfect and nothing failed -> nothing actionable
    gen = FakeGenerator(reward_fn=lambda call: make_candidate(
        task.id, 0.9, cid="c%d" % (len(gen.calls) - 1), components={"executed": 1.0}))
    run = IterativeRefinement(max_rounds=3).optimize(task, gen, budget=4, run_id="r")
    assert len(gen.calls) == 1 and run.config["stopped_reason"] == "no_feedback"


# ----------------------------------------------------------------- registry
def test_registry_factories():
    cfg = ForgeConfig()
    for name, cls in (("single", SingleShot), ("best_of_n", BestOfN),
                      ("refine", IterativeRefinement), ("bandit", PromptBandit)):
        assert name in REGISTRY.names("optimizer")
        opt = REGISTRY.create("optimizer", name, cfg)
        assert isinstance(opt, cls) and opt.name == name


def test_registry_reads_pipeline_budget_and_overrides():
    cfg = ForgeConfig()
    cfg.pipeline.budget = 6
    assert create_optimizer("best_of_n", cfg).n_default == 6
    assert create_optimizer("refine", cfg).max_rounds == 5
    cfg.pipeline.budget = 1
    assert create_optimizer("best_of_n", cfg).n_default == 4
    cfg.extra = {"optimize": {"bandit": {"algorithm": "thompson", "seed": 3}}}
    b = create_optimizer("bandit", cfg)
    assert b.algorithm == "thompson" and b.seed == 3
    cfg.extra = {"optimize": {"single": {"bogus": 1}}}
    with pytest.raises(ConfigError):
        create_optimizer("single", cfg)


# ------------------------------------------------------------ serialisation
def test_run_and_events_are_json_round_trippable(task, sink):
    import json as _json
    gen = FakeGenerator([RuntimeError("x"), 0.3, 0.6])
    run = PromptBandit(threshold=2.0).optimize(task, gen, budget=3, run_id="r", sink=sink)
    data = _json.loads(_json.dumps(run.to_dict()))
    back = PipelineRun.from_dict(data)
    assert back.best_id == run.best_id and back.best.reward == 0.6
    assert back.candidates[0].stages[0].status == StageStatus.FAILED
    assert back.config["stopped_reason"] == "budget" and len(back.config["trace"]) == 3
    for e in sink.events:
        _json.dumps(e.to_dict())
