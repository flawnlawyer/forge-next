import json
import threading

import pytest

from forge.artifacts import FileArtifactStore
from forge.contracts.config import ForgeConfig
from forge.contracts.errors import JobCancelled, ModelTimeout, SandboxTimeout, ValidationError
from forge.contracts.protocols import Generator
from forge.contracts.types import (AdmissionDecision, EvalResult, GenerationResult, GenerativeTask, ResourceBudget,
                                   SandboxResult, StageStatus)
from forge.pipeline import STAGES, GenerationPipeline
from forge.sandbox import FakeSandbox

GOOD = ("```javascript\nconst ctx = document.getElementById('forge-canvas').getContext('2d');\n"
        "ctx.fillRect(0,0,10,10);\n```")
TASK = GenerativeTask(id="t1", prompt="Draw a square", checks=["true"], width=64, height=64, timeout_s=5.0)


class FakeProvider:
    name = "fakeprov"

    def __init__(self, text=GOOD, exc=None):
        self.text, self.exc, self.requests = text, exc, []

    def health(self):
        return {"ok": True}

    def list_models(self):
        return []

    def describe(self, model):
        raise NotImplementedError

    def generate(self, request, on_token=None):
        self.requests.append(request)
        if self.exc:
            raise self.exc
        return GenerationResult(text=self.text, model=request.model, provider=self.name, completion_tokens=12,
                                total_s=0.01)

    def load(self, model):
        pass

    def unload(self, model):
        pass

    def loaded_models(self):
        return []


class FakeEvaluator:
    name = "fake-eval"

    def __init__(self, exc=None):
        self.exc = exc

    def evaluate(self, task, candidate):
        if self.exc:
            raise self.exc
        sb = candidate.sandbox
        checks = sum(c.passed for c in sb.checks) / max(1, len(sb.checks))
        return EvalResult(score=0.5, passed=sb.ok, components={"executed": 1.0 if sb.ok else 0.0, "checks": checks},
                          evaluator=self.name)


class MeanReward:
    name = "mean"

    def __call__(self, task, components):
        return sum(components.values()) / max(1, len(components))


class FakeAdmission:
    def __init__(self, deny_tag=None, threads=3):
        self.budget = ResourceBudget()
        self.deny_tag, self.threads = deny_tag, threads
        self.admitted, self.released = [], []
        self.thread_calls = 0
        self._lock = threading.Lock()

    def admit(self, request):
        if request.tag == self.deny_tag:
            return AdmissionDecision(admitted=False, reason="memory pressure", retry_after_s=2.0)
        with self._lock:
            t = "tk-%d" % len(self.admitted)
            self.admitted.append((request.tag, t))
        return AdmissionDecision(admitted=True, ticket=t, degraded=True, adjustments={"num_threads": 1})

    def release(self, ticket):
        self.released.append(ticket)

    def recommended_threads(self):
        self.thread_calls += 1
        return self.threads + self.thread_calls  # fluctuates on purpose


class ListSink:
    def __init__(self):
        self.events = []

    def emit(self, e):
        self.events.append(e)


@pytest.fixture
def arts(tmp_path):
    return FileArtifactStore(str(tmp_path / "art"))


def make(arts, **kw):
    kw.setdefault("provider", FakeProvider())
    kw.setdefault("sandbox", FakeSandbox(artifacts=arts))
    kw.setdefault("evaluator", FakeEvaluator())
    kw.setdefault("reward", MeanReward())
    kw.setdefault("config", ForgeConfig())
    return GenerationPipeline(**kw)


def test_happy_path(arts):
    sink = ListSink()
    p = make(arts, sink=sink, model="m1")
    assert isinstance(p, Generator)
    c = p.generate_candidate(TASK, seed=5, temperature=0.7, parent_id="cand-parent")
    assert c.id.startswith("cand-") and c.task_id == "t1" and c.parent_id == "cand-parent"
    assert c.prompt_variant == "default"
    assert [s.name for s in c.stages] == list(STAGES)
    assert all(s.status == StageStatus.OK for s in c.stages)
    assert "fillRect" in c.code and c.raw_output == GOOD
    assert c.evaluation.score == pytest.approx(1.0) and c.reward == pytest.approx(1.0)
    req = p.provider.requests[0]
    assert req.model == "m1" and req.seed == 5 and req.temperature == 0.7 and "forge-canvas" in req.system
    sb_req = p.sandbox.requests[0]
    assert sb_req.seed == 5 and sb_req.checks == ["true"] and sb_req.width == 64 and sb_req.timeout_s == 5.0
    assert c.stages[3].artifacts == [c.sandbox.screenshot.id]
    assert all(s.duration_s >= 0 for s in c.stages)
    json.dumps(c.to_dict())  # JSON-safe
    kinds = [(e.kind, e.stage) for e in sink.events]
    assert kinds == [(k, s) for s in STAGES for k in ("stage.start", "stage.end")]
    assert all(e.data["candidate_id"] == c.id for e in sink.events)
    assert all(e.data["status"] == "ok" for e in sink.events if e.kind == "stage.end")


def test_variants_and_unknown_variant(arts):
    p = make(arts)
    for v in ("default", "concise", "stepwise"):
        assert p.generate_candidate(TASK, prompt_variant=v).prompt_variant == v
    with pytest.raises(ValidationError):
        p.generate_candidate(TASK, prompt_variant="bogus")


def test_feedback_reaches_prompt(arts):
    p = make(arts)
    c = p.generate_candidate(TASK, feedback="ReferenceError: foo")
    assert "ReferenceError: foo" in c.prompt and "ReferenceError: foo" in p.provider.requests[0].prompt


def _assert_failed(c, stage, code):
    idx = STAGES.index(stage)
    assert c.stages[idx].status == StageStatus.FAILED
    assert c.stages[idx].error["code"] == code
    assert all(s.status == StageStatus.SKIPPED for s in c.stages[idx + 1:])
    assert all(s.status == StageStatus.OK for s in c.stages[:idx])
    assert c.evaluation.score == 0 and c.evaluation.passed is False
    assert c.evaluation.details["failed_stage"] == stage
    json.dumps(c.to_dict())


def test_model_error(arts):
    sink = ListSink()
    c = make(arts, provider=FakeProvider(exc=ModelTimeout("slow")), sink=sink).generate_candidate(TASK)
    _assert_failed(c, "generate", "model_timeout")
    end = [e for e in sink.events if e.kind == "stage.end"][-1]
    assert end.stage == "generate" and end.data["status"] == "failed" and end.data["error_code"] == "model_timeout"


def test_provider_bug_is_contained(arts):
    c = make(arts, provider=FakeProvider(exc=RuntimeError("boom"))).generate_candidate(TASK)
    _assert_failed(c, "generate", "pipeline_error")


def test_extraction_failure(arts):
    c = make(arts, provider=FakeProvider(text="Sorry, I can't do that.")).generate_candidate(TASK)
    _assert_failed(c, "extract", "code_extraction_error")


def test_sandbox_timeout(arts):
    sb = FakeSandbox(artifacts=arts, behaviour=lambda r: SandboxResult(
        ok=False, timed_out=True, error=SandboxTimeout("too slow").to_dict()))
    c = make(arts, sandbox=sb).generate_candidate(TASK)
    _assert_failed(c, "sandbox", "sandbox_timeout")
    assert c.sandbox.timed_out and c.stages[3].output["timed_out"] is True


def test_sandbox_page_error_still_evaluated(arts):
    sb = FakeSandbox(artifacts=arts, behaviour=lambda r: SandboxResult(ok=False, page_errors=["TypeError: x"]))
    c = make(arts, sandbox=sb).generate_candidate(TASK)
    assert all(s.status == StageStatus.OK for s in c.stages)
    assert c.evaluation.components["executed"] == 0.0


def test_evaluator_failure(arts):
    c = make(arts, evaluator=FakeEvaluator(exc=ValueError("bad"))).generate_candidate(TASK)
    _assert_failed(c, "evaluate", "pipeline_error")


def test_reward_clamped(arts):
    class Big:
        name = "big"

        def __call__(self, task, comps):
            return 7.0

    assert make(arts, reward=Big()).generate_candidate(TASK).evaluation.score == 1.0


def test_cancellation_between_stages(arts):
    calls = {"n": 0}

    def cancel():
        calls["n"] += 1
        return calls["n"] > 3

    p = make(arts, cancel=cancel)
    with pytest.raises(JobCancelled):
        p.generate_candidate(TASK)
    assert not p.sandbox.requests  # never reached the sandbox
    with pytest.raises(JobCancelled):
        make(arts, cancel=lambda: True).generate_candidate(TASK)


def test_admission_threads_and_release(arts):
    adm = FakeAdmission()
    p = make(arts, admission=adm)
    c1 = p.generate_candidate(TASK)
    c2 = p.generate_candidate(TASK)
    assert c1.reward > 0 and c2.reward > 0
    assert [t for t, _ in adm.admitted] == ["model", "browser", "model", "browser"]
    assert sorted(adm.released) == sorted(t for _, t in adm.admitted)
    assert [r.num_threads for r in p.provider.requests] == [4, 4]  # decided once per (provider, model)
    assert adm.thread_calls == 1
    assert c1.stages[1].output["admission"]["adjustments"] == {"num_threads": 1}  # recorded, not applied


def test_config_threads_take_precedence(arts):
    cfg = ForgeConfig()
    cfg.models.num_threads = 2
    p = make(arts, admission=FakeAdmission(), config=cfg)
    p.generate_candidate(TASK)
    assert p.provider.requests[0].num_threads == 2


def test_no_admission_leaves_threads_none(arts):
    p = make(arts)
    p.generate_candidate(TASK)
    assert p.provider.requests[0].num_threads is None


def _no_wait_config():
    cfg = ForgeConfig()
    cfg.extra["admission_wait_s"] = 0
    return cfg


def test_admission_denied(arts):
    for tag, stage in (("model", "generate"), ("browser", "sandbox")):
        adm = FakeAdmission(deny_tag=tag)
        c = make(arts, admission=adm, config=_no_wait_config()).generate_candidate(TASK)
        _assert_failed(c, stage, "admission_denied")
        assert c.evaluation.details["error"]["retryable"] is True
        assert sorted(adm.released) == sorted(t for _, t in adm.admitted)  # nothing leaked


def test_admission_released_on_provider_error(arts):
    adm = FakeAdmission()
    make(arts, admission=adm, provider=FakeProvider(exc=ModelTimeout("x"))).generate_candidate(TASK)
    assert adm.admitted and sorted(adm.released) == sorted(t for _, t in adm.admitted)


def test_sink_errors_ignored(arts):
    class Bad:
        def emit(self, e):
            raise RuntimeError("sink down")

    assert make(arts, sink=Bad()).generate_candidate(TASK).reward > 0


def test_parallel_candidates(arts):
    p = make(arts)
    out, errs = [], []

    def go():
        try:
            out.append(p.generate_candidate(TASK))
        except Exception as e:  # pragma: no cover
            errs.append(e)

    ts = [threading.Thread(target=go) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    assert not errs and len({c.id for c in out}) == 4
    assert all(c.reward > 0 and "fillRect" in c.code for c in out)


class FlakyAdmission(FakeAdmission):
    """Denies the first ``n`` requests (retryable), then admits."""

    def __init__(self, n, retry_after_s=0.05):
        super().__init__()
        self.remaining, self.retry_after_s, self.denials = n, retry_after_s, 0

    def admit(self, request):
        if self.remaining > 0:
            self.remaining -= 1
            self.denials += 1
            return AdmissionDecision(admitted=False, reason="memory pressure", retry_after_s=self.retry_after_s)
        return super().admit(request)


def test_retryable_denial_is_waited_out_regression(arts):
    """Regression: transient memory pressure must delay a stage, not score the candidate 0."""
    adm = FlakyAdmission(3)
    sink_events = []

    class Sink:
        def emit(self, e):
            sink_events.append(e.kind)

    c = make(arts, admission=adm, sink=Sink()).generate_candidate(TASK)
    assert adm.denials == 3
    assert c.evaluation.details.get("failed_stage") is None
    assert "admission.wait" in sink_events and "admission.granted" in sink_events
    assert sorted(adm.released) == sorted(t for _, t in adm.admitted)


def test_admission_wait_is_bounded(arts):
    cfg = ForgeConfig()
    cfg.extra["admission_wait_s"] = 0.3
    adm = FlakyAdmission(10 ** 6, retry_after_s=0.1)
    c = make(arts, admission=adm, config=cfg).generate_candidate(TASK)
    _assert_failed(c, "generate", "admission_denied")
    assert c.evaluation.details["error"]["details"]["waited_s"] >= 0.2


def test_cancel_during_admission_wait(arts):
    flag = {"n": 0}

    def cancel():
        flag["n"] += 1
        return flag["n"] > 3

    adm = FlakyAdmission(10 ** 6, retry_after_s=0.2)
    with pytest.raises(JobCancelled):
        make(arts, admission=adm, cancel=cancel).generate_candidate(TASK)


def test_stage_output_does_not_count_page_checks_as_passed(arts):
    task = GenerativeTask(id="t", prompt="Draw", checks=["true", "page:window.done"], width=64, height=64)
    cand = make(arts).generate_candidate(task, seed=1)
    out = next(s for s in cand.stages if s.name == "sandbox").output
    assert (out["checks_passed"], out["checks_total"], out["checks_not_authoritative"]) == (1, 2, 1)


@pytest.mark.parametrize("reason,said", [("critical memory pressure: 0.6 GiB of memory is available", True), ("browser limit 1 reached", False)])
def test_waiting_for_memory_is_said_at_once_and_only_once(arts, caplog, monkeypatch, reason, said):
    from forge.pipeline import _pipeline
    clock = {"t": 0.0}
    monkeypatch.setattr(_pipeline.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(_pipeline.time, "sleep", lambda s: clock.__setitem__("t", clock["t"] + s))

    class Low(FlakyAdmission):
        def admit(self, request):
            d = super().admit(request)
            return d if d.admitted else AdmissionDecision(admitted=False, reason=reason, retry_after_s=5.0)
    p = make(arts, admission=Low(3))
    p._admit(_pipeline.ResourceRequest(memory_bytes=1, cpu_cores=1.0, tag="browser"))
    lines = [r.getMessage() for r in caplog.records if "waiting up to" in r.getMessage()]
    assert len(lines) == int(said) and all("120 s" in x and "0.6 GiB" in x for x in lines)
