import pytest

from forge.contracts.config import ForgeConfig
from forge.contracts.errors import ValidationError
from forge.contracts.protocols import Evaluator, RewardFunction
from forge.contracts.registry import REGISTRY
from forge.contracts.types import (ArtifactRef, Candidate, CheckResult, EvalResult, GenerativeTask,
                                   SandboxResult, VisualExpectation)
from forge.evaluation import (CompositeEvaluator, DefaultEvaluator, GatedReward, WeightedReward,
                              encode_png)
from forge.evaluation.rewards import DEFAULT_WEIGHTS

from eval_fakes import MemArtifacts, make_sandbox, solid_png

ALL_ONE = {k: 1.0 for k in DEFAULT_WEIGHTS}


def task(**kw):
    base = dict(id="t", prompt="p", checks=["a", "b", "c", "d"], timeout_s=10.0,
                visual=VisualExpectation(non_blank=True, min_distinct_colors=2,
                                         dominant_colors=["#ff0000"], min_color_coverage=0.25))
    base.update(kw)
    return GenerativeTask(**base)


def red_half_png(w=16, h=16):
    row = b"".join(bytes((255, 0, 0, 255)) if x < w // 2 else bytes((255, 255, 255, 255))
                   for x in range(w))
    return encode_png(row * h, w, h)


# ------------------------------------------------------------- rewards
def test_weighted_reward_defaults_and_protocol():
    r = WeightedReward()
    assert isinstance(r, RewardFunction)
    t = task()
    assert r(t, ALL_ONE) == pytest.approx(1.0)
    assert r(t, {}) == 0.0
    assert r(t, {"checks": 1.0}) == pytest.approx(0.45)
    assert r(t, {"executed": 1.0, "safety": 1.0}) == pytest.approx(0.35)


def test_weighted_reward_normalises_and_clamps():
    r = WeightedReward({"a": 2.0, "b": 6.0})
    t = task()
    assert r(t, {"a": 1.0}) == pytest.approx(0.25)
    assert r(t, {"a": 5.0, "b": -3.0}) == pytest.approx(0.25)   # components clamped
    assert r(t, {"a": float("nan"), "b": 1.0}) == pytest.approx(0.75)
    assert WeightedReward({"a": 0.0})(t, {"a": 1.0}) == 0.0
    with pytest.raises(ValidationError):
        WeightedReward({"a": -1.0})
    with pytest.raises(ValidationError):
        WeightedReward({"a": float("inf")})


def test_task_reward_weight_overrides():
    r = WeightedReward()
    t = task(reward_weights={"visual": 0.0, "checks": 0.65})
    w = r.effective_weights(t)
    assert w["visual"] == 0.0
    assert sum(w.values()) == pytest.approx(1.0)
    assert r(t, {"checks": 1.0}) == pytest.approx(0.65)
    # invalid override ignored, not raised
    bad = task(reward_weights={"checks": -5, "executed": "x"})
    assert r(bad, ALL_ONE) == pytest.approx(1.0)
    only = task(reward_weights={"custom": 1.0, "executed": 0, "checks": 0, "visual": 0,
                                "safety": 0})
    assert r(only, {"custom": 0.3}) == pytest.approx(0.3)


def test_gated_reward():
    g = GatedReward()
    t = task()
    assert g(t, ALL_ONE) == pytest.approx(1.0)
    assert g(t, dict(ALL_ONE, executed=0.0)) == 0.0
    assert g(t, dict(ALL_ONE, executed=1e-12)) == 0.0
    half = dict(ALL_ONE, executed=0.5)
    assert g(t, half) == pytest.approx(WeightedReward()(t, half))
    g2 = GatedReward("checks", inner=WeightedReward({"visual": 1.0}))
    assert g2(t, {"checks": 0.0, "visual": 1.0}) == 0.0
    assert g2(t, {"checks": 0.1, "visual": 0.7}) == pytest.approx(0.7)
    with pytest.raises(ValidationError):
        GatedReward("")


def test_registry_factories():
    cfg = ForgeConfig()
    assert set(REGISTRY.names("reward")) >= {"weighted", "gated"}
    w = REGISTRY.create("reward", "weighted", cfg)
    assert isinstance(w, WeightedReward) and w.weights == DEFAULT_WEIGHTS
    cfg.extra["reward_weights"] = {"checks": 1.0}
    assert REGISTRY.create("reward", "weighted", cfg)(task(), {"checks": 0.5}) == 0.5
    cfg.extra["reward_gate"] = "visual"
    gr = REGISTRY.create("reward", "gated", cfg)
    assert isinstance(gr, GatedReward) and gr.gate == "visual"
    arts = MemArtifacts()
    ev = REGISTRY.create("evaluator", "default", ForgeConfig(), artifacts=arts)
    assert isinstance(ev, DefaultEvaluator) and ev.artifacts is arts
    assert isinstance(ev, Evaluator)
    cfg2 = ForgeConfig()
    cfg2.pipeline.reward = "gated"
    assert isinstance(REGISTRY.create("evaluator", "default", cfg2, artifacts=arts).reward,
                      GatedReward)


# ----------------------------------------------------------- evaluator
def cand(t, sb):
    return Candidate(id="c", task_id=t.id, prompt=t.prompt, sandbox=sb)


@pytest.fixture
def arts():
    return MemArtifacts()


def shot(arts, png):
    return arts.put_bytes(png, "screenshot", "image/png")


def test_full_pass(arts):
    t = task()
    sb = make_sandbox(t, screenshot=shot(arts, red_half_png()), duration=1.0)
    r = DefaultEvaluator(artifacts=arts).evaluate(t, cand(t, sb))
    assert r.passed
    assert r.components == {"executed": 1.0, "checks": 1.0, "visual": 1.0, "safety": 1.0,
                            "efficiency": pytest.approx(0.9)}
    assert r.score == pytest.approx(1.0)
    assert r.evaluator == "default"
    assert r.details["visual"]["color_coverage"]["#ff0000"] == pytest.approx(0.5)


def test_partial_checks_and_page_errors(arts):
    t = task()
    sb = make_sandbox(t, check_pass=[True, False, True, False], page_errors=["boom"],
                      screenshot=shot(arts, red_half_png()))
    r = DefaultEvaluator(artifacts=arts).evaluate(t, cand(t, sb))
    assert not r.passed
    assert r.components["executed"] == 0.5
    assert r.components["checks"] == 0.5
    assert r.score == pytest.approx(0.25 * 0.5 + 0.45 * 0.5 + 0.2 + 0.1)
    assert r.details["checks"]["passed"] == 2 and len(r.details["checks"]["failed"]) == 2


def test_missing_check_results_count_as_failed(arts):
    t = task()
    sb = make_sandbox(t, check_pass=[True, True], screenshot=shot(arts, red_half_png()))
    r = DefaultEvaluator(artifacts=arts).evaluate(t, cand(t, sb))
    assert r.components["checks"] == 0.5 and not r.passed
    assert r.details["checks"]["missing"] == 2


def test_failed_execution(arts):
    t = task()
    sb = make_sandbox(t, ok=False, check_pass=[], error={"code": "sandbox_error", "message": "x"})
    r = DefaultEvaluator(artifacts=arts).evaluate(t, cand(t, sb))
    assert not r.passed
    assert r.components["executed"] == 0.0 and r.components["checks"] == 0.0
    assert r.components["visual"] == 0.0 and r.components["efficiency"] == 0.0
    assert r.score == pytest.approx(0.1)   # only safety
    assert GatedReward()(t, r.components) == 0.0
    timed = make_sandbox(t, timed_out=True)
    assert DefaultEvaluator().evaluate(t, cand(t, timed)).components["executed"] == 0.0


def test_no_sandbox_result():
    t = task()
    r = DefaultEvaluator().evaluate(t, cand(t, None))
    assert r.score == pytest.approx(0.1) and not r.passed


def test_missing_screenshot_scores_visual_zero(arts):
    t = task()
    r = DefaultEvaluator(artifacts=arts).evaluate(t, cand(t, make_sandbox(t, screenshot=None)))
    assert r.components["visual"] == 0.0 and not r.passed
    dangling = ArtifactRef(id="0" * 64, kind="screenshot")
    r2 = DefaultEvaluator(artifacts=arts).evaluate(t, cand(t, make_sandbox(t, screenshot=dangling)))
    assert r2.components["visual"] == 0.0 and "screenshot_error" in r2.details
    garbage = shot(arts, b"not a png")
    r3 = DefaultEvaluator(artifacts=arts).evaluate(t, cand(t, make_sandbox(t, screenshot=garbage)))
    assert r3.components["visual"] == 0.0


def test_screenshot_read_from_path_without_store(tmp_path):
    t = task()
    p = tmp_path / "s.png"
    p.write_bytes(red_half_png())
    ref = ArtifactRef(id="x", kind="screenshot", path=str(p))
    r = DefaultEvaluator().evaluate(t, cand(t, make_sandbox(t, screenshot=ref)))
    assert r.passed


def test_visual_partial_credit(arts):
    t = task()
    blank = shot(arts, solid_png(16, 16))
    r = DefaultEvaluator(artifacts=arts).evaluate(t, cand(t, make_sandbox(t, screenshot=blank)))
    subs = r.details["visual"]["subscores"]
    assert subs["non_blank"] == 0.0 and subs["distinct_colors"] == 0.5
    assert subs["color:#ff0000"] == 0.0
    assert r.components["visual"] == pytest.approx(0.5 / 3)
    assert not r.passed
    # coverage below the target gives proportional credit
    t2 = task(visual=VisualExpectation(dominant_colors=["#ff0000"], min_color_coverage=1.0,
                                       min_distinct_colors=0, non_blank=False))
    r2 = DefaultEvaluator(artifacts=arts).evaluate(
        t2, cand(t2, make_sandbox(t2, screenshot=shot(arts, red_half_png()))))
    assert r2.components["visual"] == pytest.approx(0.5)


def test_reference_image_distance(arts):
    ref_png = red_half_png()
    ref = arts.put_bytes(ref_png, "reference", "image/png")
    t = task(visual=VisualExpectation(non_blank=False, min_distinct_colors=0,
                                      reference_artifact=ref.id, max_reference_distance=0.05))
    same = DefaultEvaluator(artifacts=arts).evaluate(
        t, cand(t, make_sandbox(t, screenshot=shot(arts, red_half_png(32, 32)))))
    assert same.components["visual"] == 1.0 and same.passed
    white = DefaultEvaluator(artifacts=arts).evaluate(
        t, cand(t, make_sandbox(t, screenshot=shot(arts, solid_png(16, 16)))))
    # half the pixels differ in G and B by 255 -> mean abs diff = 1/3
    assert white.details["visual"]["reference_distance"] == pytest.approx(1 / 3, abs=1e-6)
    assert 0.0 < white.components["visual"] < 1.0 and not white.passed
    missing = DefaultEvaluator().evaluate(t, cand(t, make_sandbox(t, screenshot=None)))
    assert missing.components["visual"] == 0.0


def test_no_checks_no_visual_vacuous():
    t = GenerativeTask(id="t", prompt="p")
    r = DefaultEvaluator().evaluate(t, cand(t, make_sandbox(t)))
    assert r.components["checks"] == 1.0 and r.components["visual"] == 1.0 and r.passed
    assert "vacuously" in r.details["checks"]


def test_safety_penalties(arts):
    t = task()
    png = red_half_png()
    r = DefaultEvaluator(artifacts=arts).evaluate(
        t, cand(t, make_sandbox(t, blocked=["http://x", "http://y"], screenshot=shot(arts, png))))
    assert r.components["safety"] == 0.5
    assert r.passed   # blocked requests are penalised, not failing
    r2 = DefaultEvaluator(artifacts=arts).evaluate(
        t, cand(t, make_sandbox(t, blocked=["a"] * 9, screenshot=shot(arts, png))))
    assert r2.components["safety"] == 0.0
    viol = make_sandbox(t, ok=False, error={"code": "sandbox_violation", "message": "net"})
    assert DefaultEvaluator().evaluate(t, cand(t, viol)).components["safety"] == 0.0


def test_efficiency(arts):
    t = task(timeout_s=4.0)
    sb = make_sandbox(t, duration=3.0, screenshot=shot(arts, red_half_png()))
    assert DefaultEvaluator(artifacts=arts).evaluate(t, cand(t, sb)).components["efficiency"] == pytest.approx(0.25)
    sb2 = make_sandbox(t, duration=99.0)
    assert DefaultEvaluator().evaluate(t, cand(t, sb2)).components["efficiency"] == 0.0


def test_never_raises():
    class Boom:
        name = "boom"

        def __call__(self, task, comps):
            raise RuntimeError("reward broke")

    t = task()
    r = DefaultEvaluator(reward=Boom()).evaluate(t, cand(t, make_sandbox(t)))
    assert r.score == 0.0 and "reward_error" in r.details

    class Weird:  # not a Candidate at all
        sandbox = property(lambda self: (_ for _ in ()).throw(ValueError("bad")))

    r2 = DefaultEvaluator().evaluate(t, Weird())
    assert r2.score == 0.0 and not r2.passed and r2.details["error"]["code"] == "internal_error"


# ----------------------------------------------------------- composite
class Fixed:
    def __init__(self, name, score, passed, comps):
        self.name, self._r = name, EvalResult(score=score, passed=passed, components=comps,
                                              evaluator=name)

    def evaluate(self, task, candidate):
        return self._r


class Raising:
    name = "raising"

    def evaluate(self, task, candidate):
        raise RuntimeError("x")


def test_composite_evaluator():
    t = task()
    c = cand(t, None)
    comp = CompositeEvaluator([(Fixed("a", 1.0, True, {"checks": 1.0}), 3.0),
                               Fixed("b", 0.0, True, {"checks": 0.0, "visual": 1.0})])
    r = comp.evaluate(t, c)
    assert r.score == pytest.approx(0.75)
    assert r.components["checks"] == pytest.approx(0.75)
    assert r.components["visual"] == 1.0
    assert r.passed and r.evaluator == "composite"
    r2 = CompositeEvaluator([Fixed("a", 1.0, True, {}), Raising()]).evaluate(t, c)
    assert r2.score == pytest.approx(0.5) and not r2.passed
    r3 = CompositeEvaluator([Fixed("a", 0.2, True, {"checks": 1.0})],
                            reward=WeightedReward({"checks": 1.0})).evaluate(t, c)
    assert r3.score == 1.0
    with pytest.raises(Exception):
        CompositeEvaluator([])


def test_page_checks_never_count_as_passed():
    """``page:`` answers come from the code under test: they must not buy reward or a pass."""
    t = GenerativeTask(id="t", prompt="p", checks=["a", "page:window.ok"])
    sb = SandboxResult(ok=True, checks=[CheckResult("a", True, True), CheckResult("page:window.ok", True, True)])
    r = DefaultEvaluator().evaluate(t, Candidate(id="c", task_id="t", prompt="", sandbox=sb))
    assert not r.passed and r.components["checks"] == 0.5
    assert r.details["checks"]["not_authoritative"] == r.details["checks"]["failed"] == ["page:window.ok"]
