"""A5 suite references through the REAL harness (PlaywrightSandbox) + DefaultEvaluator."""
import pytest

from forge.contracts.config import ForgeConfig
from forge.contracts.types import Candidate, SandboxRequest

pytestmark = pytest.mark.browser

evaluation = pytest.importorskip("forge.evaluation")


@pytest.fixture(scope="module")
def suite():
    return evaluation.load_suite("canvas-basic")


def _candidate(task, code, result):
    return Candidate(id="cand-ref-" + task.id, task_id=task.id, prompt=task.prompt, code=code, sandbox=result)


def test_all_references_pass_on_real_harness(browser_sandbox, session_artifacts, suite):
    ev = evaluation.DefaultEvaluator(artifacts=session_artifacts)
    failures = {}
    for task in suite.tasks:
        code = suite.references[task.id]
        res = browser_sandbox.execute(SandboxRequest(code=code, width=task.width, height=task.height,
                                                     timeout_s=task.timeout_s, checks=list(task.checks), seed=0))
        out = ev.evaluate(task, _candidate(task, code, res))
        if not out.passed:
            failures[task.id] = {"ok": res.ok, "errors": res.page_errors[:2],
                                 "checks": [(c.expression[:60], c.passed, c.error) for c in res.checks if not c.passed][:3],
                                 "components": out.components}
    assert not failures, failures


def test_blank_canvas_fails_reference_checks(browser_sandbox, session_artifacts, suite):
    ev = evaluation.DefaultEvaluator(artifacts=session_artifacts)
    task = next(t for t in suite.tasks if t.id == "red-square")
    res = browser_sandbox.execute(SandboxRequest(code="// nothing", width=task.width, height=task.height,
                                                 checks=list(task.checks)))
    assert not ev.evaluate(task, _candidate(task, "// nothing", res)).passed


def test_pipeline_end_to_end_real_browser(browser_sandbox, session_artifacts, suite):
    from forge.models import ScriptedProvider
    from forge.pipeline import GenerationPipeline

    task = next(t for t in suite.tasks if t.id == "quadrants")
    reply = "Sure!\n```javascript\n%s\n```\n" % suite.references[task.id]
    p = GenerationPipeline(provider=ScriptedProvider([reply]), sandbox=browser_sandbox,
                           evaluator=evaluation.DefaultEvaluator(artifacts=session_artifacts),
                           reward=evaluation.WeightedReward(), config=ForgeConfig(), model="scripted-demo")
    c = p.generate_candidate(task, seed=1)
    assert [s.status.value for s in c.stages] == ["ok"] * 6, [(s.name, s.error) for s in c.stages]
    assert c.evaluation.passed and c.reward > 0.8
    assert c.sandbox.screenshot is not None
