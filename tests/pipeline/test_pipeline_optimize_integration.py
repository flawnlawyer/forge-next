"""Real forge.optimize strategies driving GenerationPipeline (fake provider + FakeSandbox)."""
import pytest

from forge.artifacts import FileArtifactStore
from forge.contracts.config import ForgeConfig
from forge.contracts.types import EvalResult, GenerativeTask
from forge.pipeline import GenerationPipeline
from forge.sandbox import FakeSandbox

optimize = pytest.importorskip("forge.optimize")
models = pytest.importorskip("forge.models")

GOOD = "```js\nconst g = document.getElementById('forge-canvas').getContext('2d'); g.fillRect(0,0,9,9);\n```"
TASK = GenerativeTask(id="sq", prompt="Draw a square", checks=["true"], width=32, height=32)


class LenEvaluator:
    """Score by code presence; deterministic."""
    name = "len"

    def evaluate(self, task, cand):
        good = "fillRect" in cand.code
        return EvalResult(score=0.0, passed=good, components={"checks": 1.0 if good else 0.2}, evaluator=self.name)


class Mean:
    name = "mean"

    def __call__(self, task, comps):
        return sum(comps.values()) / max(1, len(comps))


def make(tmp_path, responses):
    arts = FileArtifactStore(str(tmp_path / "a"))
    return GenerationPipeline(provider=models.ScriptedProvider(responses), sandbox=FakeSandbox(artifacts=arts),
                              evaluator=LenEvaluator(), reward=Mean(), config=ForgeConfig(), model="scripted-demo")


def test_best_of_n_over_pipeline(tmp_path):
    p = make(tmp_path, ["no code here, sorry", "```js\nconsole.log(1);\n```", GOOD])
    run = optimize.BestOfN(n_default=3, threshold=0.99).optimize(TASK, p, budget=3, run_id="run-1")
    assert len(run.candidates) == 3
    assert run.best is not None and run.best.reward == pytest.approx(1.0)
    assert "fillRect" in run.best.code
    assert run.candidates[0].evaluation.details["failed_stage"] == "extract"
    assert all(c.prompt_variant == "default" for c in run.candidates)
    assert [c.seed for c in run.candidates] == [0, 1, 2]


def test_bandit_variants_accepted(tmp_path):
    p = make(tmp_path, [GOOD])
    run = optimize.PromptBandit(variants=["default", "concise", "stepwise"], seed=0).optimize(
        TASK, p, budget=3, run_id="run-2")
    assert {c.prompt_variant for c in run.candidates} <= {"default", "concise", "stepwise"}
    assert all(c.reward == pytest.approx(1.0) for c in run.candidates)
