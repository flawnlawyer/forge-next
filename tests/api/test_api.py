import json
import threading

import pytest
from core_fakes import (FakeMonitor, FakeOptimizer, FakeProvider, fake_config, make_forge)

import forge
from forge.api import COMPONENTS, Forge, open_forge
from forge.contracts import errors as e
from forge.contracts.registry import Registry
from forge.contracts.types import GenerativeTask, JobState, PipelineRun


@pytest.fixture
def fx(tmp_path):
    f = make_forge(tmp_path)
    yield f
    f.close()


def test_run_task_with_prompt_string(fx):
    run = fx.run_task("draw a red square", budget=2, strategy="best_of_n")
    assert isinstance(run, PipelineRun) and len(run.candidates) == 2
    assert run.task.id.startswith("task-") and run.best.reward == 0.75
    assert run.config["model"] == "fake-coder" and run.config["budget"] == 2
    assert fx.run(run.id).best_id == run.best_id
    assert [r.id for r in fx.runs()] == [run.id]
    kinds = [ev.kind for ev in fx.events(run_id=run.id)]
    assert kinds[0] == "run.start" and kinds[-1] == "run.end" and "stage.end" in kinds


def test_run_task_validation_and_unknown_strategy(fx):
    with pytest.raises(e.ValidationError):
        fx.run_task("   ")
    with pytest.raises(e.ValidationError):
        fx.run_task(42)
    with pytest.raises(e.ValidationError, match="strategy"):
        fx.run_task("x", strategy="no-such-strategy")
    with pytest.raises(e.ValidationError):
        fx.run_task("x", budget=0)


def test_submit_task_and_wait(fx):
    job = fx.submit_task(GenerativeTask(id="t1", prompt="circle"), budget=1)
    rec = fx.wait(job.id, timeout=10)
    assert rec.state is JobState.SUCCEEDED, rec.error
    assert rec.result["best_reward"] == 0.75
    run = fx.run(rec.result["run_id"])
    assert run.job_id == job.id and run.task.id == "t1"
    assert rec.checkpoint["run_id"] == run.id
    assert [j.id for j in fx.jobs(state="succeeded")] == [job.id]
    states = [ev.data["state"] for ev in fx.events(job_id=job.id, kinds=["job.state"])]
    assert states == ["queued", "running", "succeeded"]


def test_cancel_running_pipeline_job_stores_partial_run(tmp_path):
    started = threading.Event()
    slow = FakeOptimizer("single", delay_s=5.0, started=started)
    f = make_forge(tmp_path, optimizers={"single": slow})
    try:
        job = f.submit_task("slow one", budget=3)
        assert started.wait(5)
        f.cancel(job.id)
        rec = f.wait(job.id, timeout=10)
        assert rec.state is JobState.CANCELLED and rec.error["code"] == "job_cancelled"
        run = f.run(rec.error["details"]["run_id"])
        assert run.config["cancelled"] is True and run.job_id == job.id
        q = f.submit_task("never runs", priority=-1, depends_on=[job.id])
        assert q.state is JobState.FAILED
    finally:
        f.close()


def test_optimizer_instance_cached_per_strategy(fx):
    fx.run_task("a")
    fx.run_task("b")
    assert fx._optimizers["single"].calls == 2


def test_health_with_fakes_all_ok(fx):
    h = fx.health()
    assert set(COMPONENTS) <= set(h)
    for c in COMPONENTS:
        assert h[c]["ok"], (c, h[c])
        assert set(h[c]) == {"ok", "error", "details"}
    assert h["overall"]["ok"] and h["overall"]["details"]["version"] == forge.__version__
    json.dumps(h)


def test_health_with_missing_modules_never_raises(tmp_path):
    cfg = fake_config(tmp_path)
    cfg.models.provider = "ollama-missing"
    cfg.sandbox.backend = "nope"
    cfg.pipeline.evaluator = "nope"
    cfg.pipeline.strategy = "nope"
    f = Forge(cfg, registry=Registry(), monitor=FakeMonitor(), start_runtime=False, telemetry=False)
    try:
        h = f.health()
        for c in ("models", "sandbox", "evaluation", "optimize", "runtime"):
            assert h[c]["ok"] is False and h[c]["error"], c
        assert h["storage"]["ok"] is True and h["overall"]["ok"] is False
        with pytest.raises(e.ModelUnavailable):
            f.run_task("x")
        with pytest.raises(e.ModelUnavailable):
            f.models()
        json.dumps(h)
    finally:
        f.close()


def test_sandbox_missing_is_not_silently_faked(tmp_path):
    cfg = fake_config(tmp_path)
    cfg.sandbox.backend = "playwright-missing"
    f = Forge(cfg, registry=Registry(), provider=FakeProvider(), monitor=FakeMonitor(), start_runtime=False,
              telemetry=False)
    try:
        with pytest.raises(e.SandboxUnavailable):
            f.sandbox
    finally:
        f.close()


def test_unhealthy_provider(tmp_path):
    f = make_forge(tmp_path, provider=FakeProvider(healthy=False), start_runtime=False)
    try:
        h = f.health()
        assert h["models"]["ok"] is False and h["models"]["error"] == "down"
    finally:
        f.close()


def test_models_resources_hardware_artifacts(fx):
    assert [m.name for m in fx.models()] == ["fake-coder"]
    assert fx.store.list_models()[0].name == "fake-coder"
    fx.load_model("fake-coder")
    assert fx.loaded_models() == ["fake-coder"]
    assert fx.hardware().os == "FakeOS"
    assert fx.resources().cpu_logical == 8
    run = fx.run_task("x")
    shot = run.best.sandbox.screenshot
    assert fx.artifact_bytes(shot.id).startswith(b"\x89PNG")
    for bad in ("../etc/passwd", "A" * 64, "a" * 63):
        with pytest.raises(e.ValidationError):
            fx.artifact(bad)
    with pytest.raises(e.NotFound):
        fx.artifact("0" * 64)


def test_config_snapshot_dedup(tmp_path):
    f = make_forge(tmp_path, start_runtime=False)
    f.close()
    g = make_forge(tmp_path, start_runtime=False)
    try:
        assert len(g.store.list_config_snapshots()) == 1
    finally:
        g.close()


def test_subscribe_receives_events(fx):
    got = []
    fx.subscribe(got.append)
    fx.wait(fx.submit_task("x").id, timeout=10)
    fx.unsubscribe(got.append)
    assert {"job.state", "run.start", "run.end"} <= {ev.kind for ev in got}


def test_open_forge_and_context_manager(tmp_path, monkeypatch):
    monkeypatch.delenv("FORGE_CONFIG", raising=False)
    with open_forge(home=str(tmp_path), runtime__workers=1, start_runtime=False, telemetry=False,
                    registry=Registry(), monitor=FakeMonitor()) as f:
        assert f.config.runtime.workers == 1 and f.home == tmp_path
        assert (tmp_path / "forge.db").exists()
    assert forge.Forge is Forge


class _StatefulOpt(FakeOptimizer):
    def __init__(self):
        super().__init__("bandit")
        self.state = {"pulls": 0}

    def state_dict(self):
        return dict(self.state)

    def save(self, path):
        from pathlib import Path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(self.state))

    def load(self, path):
        from pathlib import Path
        self.state = json.loads(Path(path).read_text())


def test_bandit_state_persisted(tmp_path):
    reg = Registry()
    reg.register("optimizer", "bandit", lambda cfg: _StatefulOpt())
    f = make_forge(tmp_path, registry=reg, start_runtime=False)
    f.run_task("x", strategy="bandit")
    f._optimizers["bandit"].state["pulls"] = 5
    f.close()
    assert json.loads((tmp_path / "state" / "bandit.json").read_text()) == {"pulls": 5}
    g = make_forge(tmp_path, registry=reg, start_runtime=False)
    try:
        assert g._get_optimizer("bandit").state == {"pulls": 5}
    finally:
        g.close()


def test_close_idempotent(tmp_path):
    f = make_forge(tmp_path)
    f.close()
    f.close()


def test_real_optimize_module_integration(tmp_path):
    pytest.importorskip("forge.optimize")
    from forge.contracts.registry import REGISTRY
    f = make_forge(tmp_path, registry=REGISTRY, optimizers={}, start_runtime=True)
    try:
        run = f.run_task("draw", strategy="best_of_n", budget=2)
        assert len(run.candidates) >= 1 and run.best is not None
        assert f._get_optimizer("best_of_n") is f._get_optimizer("best_of_n")
        rec = f.wait(f.submit_task("bandit task", strategy="bandit", budget=1).id, timeout=20)
        assert rec.state is JobState.SUCCEEDED, rec.error
    finally:
        f.close()
    assert (tmp_path / "state" / "bandit.json").is_file()


def test_real_resources_and_scripted_provider_integration(tmp_path):
    res = pytest.importorskip("forge.resources")
    pytest.importorskip("forge.models")
    import time as _t
    from forge.config import load_config
    from forge.contracts.registry import REGISTRY
    cfg = load_config(env={"FORGE_HOME": str(tmp_path)},
                      overrides={"models.provider": "scripted", "resources.sample_interval_s": 0.05,
                                 "resources.budget.max_concurrency": 3, "runtime.poll_interval_s": 0.02})
    f = make_forge(tmp_path, config=cfg, registry=REGISTRY, provider=None, monitor=None, admission=None,
                   telemetry=True)
    try:
        assert isinstance(f.monitor, res.SystemMonitor) and isinstance(f.admission, res.Governor)
        assert f.admission.budget.max_concurrency == 3          # explicit user value kept by derive_budget
        assert getattr(f.provider, "name", "") == "scripted"
        run = f.run_task("draw a square")
        assert run.best is not None
        deadline = _t.monotonic() + 5
        while not f.resource_history() and _t.monotonic() < deadline:
            _t.sleep(0.05)
        assert f.resource_history(), "telemetry samples should be stored"
        h = f.health()
        assert h["resources"]["ok"] and h["models"]["ok"], (h["resources"], h["models"])
        assert f.hardware().tier != "unknown"
    finally:
        f.close()


class _DownProvider(FakeProvider):
    """Healthy at the health check, but every generate fails like a dead Ollama."""

    def generate(self, request, on_token=None):
        raise e.ModelUnavailable("cannot reach Ollama at http://u:pw123@127.0.0.1:9")


def test_e18_all_generate_failures_raise_model_unavailable(tmp_path):
    from core_fakes import FakePipeline
    from forge.contracts.types import Candidate, StageRecord, StageStatus

    class FailingPipeline(FakePipeline):
        def generate_candidate(self, task, **kw):
            try:
                self.provider.generate(None)
            except e.ModelUnavailable as exc:
                return Candidate(id="c-%s" % kw.get("seed"), task_id=task.id, prompt=task.prompt,
                                 stages=[StageRecord(name="generate", status=StageStatus.FAILED,
                                                     error=exc.to_dict())])

    f = make_forge(tmp_path, provider=_DownProvider(), pipeline_factory=FailingPipeline)
    try:
        with pytest.raises(e.ModelUnavailable) as ei:
            f.run_task("x", strategy="best_of_n", budget=2)
        assert "pw123" not in ei.value.message
        run = f.run(ei.value.details["run_id"])           # the failed run is still stored
        assert len(run.candidates) == 2
        rec = f.wait(f.submit_task("y").id, timeout=10)
        assert rec.state is JobState.FAILED and rec.error["code"] == "model_unavailable"
    finally:
        f.close()


def test_e18_unhealthy_provider_raises_before_running(tmp_path):
    f = make_forge(tmp_path, provider=FakeProvider(healthy=False), start_runtime=False)
    try:
        with pytest.raises(e.ModelUnavailable, match="down"):
            f.run_task("x")
        assert f.runs() == []
    finally:
        f.close()


def test_e15_budget_none_uses_config_budget(tmp_path):
    cfg = fake_config(tmp_path)
    cfg.pipeline.budget = 3
    f = make_forge(tmp_path, config=cfg, start_runtime=False)
    try:
        assert len(f.run_task("x", strategy="best_of_n").candidates) == 3
    finally:
        f.close()
