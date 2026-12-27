"""Small protocol fakes for A1 core tests (api, cli, dashboard). No browser, no model, no network."""
from __future__ import annotations

import hashlib
import threading
import time
from pathlib import Path

from forge.contracts.config import ForgeConfig
from forge.contracts.errors import NotFound
from forge.contracts.registry import Registry
from forge.contracts.types import (AdmissionDecision, ArtifactRef, Candidate, EvalResult, Event,
                                   GenerationResult, HardwareProfile, ModelInfo, PipelineRun,
                                   ResourceBudget, ResourceSnapshot, SandboxRequest, SandboxResult,
                                   StageRecord)

# 1x1 PNG
PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                    "1f15c4890000000d49444154789c6360f8cfc0f01f0005000201a5f6e1"
                    "a40000000049454e44ae426082")


class FakeArtifacts:
    def __init__(self, root):
        self.root = str(root)
        Path(self.root).mkdir(parents=True, exist_ok=True)
        self._refs = {}

    def put_bytes(self, data, kind, mime="application/octet-stream", meta=None):
        aid = hashlib.sha256(data).hexdigest()
        p = Path(self.root) / aid
        p.write_bytes(data)
        ref = ArtifactRef(id=aid, kind=kind, mime=mime, size=len(data), path=str(p), meta=dict(meta or {}))
        self._refs[aid] = ref
        return ref

    def put_file(self, path, kind, mime="application/octet-stream", meta=None):
        return self.put_bytes(Path(path).read_bytes(), kind, mime, meta)

    def get(self, artifact_id):
        try:
            return self._refs[artifact_id]
        except KeyError:
            raise NotFound("artifact %s" % artifact_id) from None

    def read_bytes(self, artifact_id):
        return Path(self.get(artifact_id).path).read_bytes()

    def path(self, artifact_id):
        return self.get(artifact_id).path


class FakeProvider:
    name = "fake"

    def __init__(self, healthy=True):
        self.healthy = healthy
        self.loaded = []
        self.calls = 0

    def health(self):
        return {"ok": self.healthy, "version": "0-fake", "error": None if self.healthy else "down"}

    def list_models(self):
        return [ModelInfo(name="fake-coder", provider="fake", parameter_size="1B", loaded="fake-coder" in self.loaded)]

    def describe(self, model):
        if model != "fake-coder":
            raise NotFound("model %s" % model)
        return self.list_models()[0]

    def generate(self, request, on_token=None):
        self.calls += 1
        return GenerationResult(text="```js\nctx.fillRect(0,0,10,10)\n```", model=request.model, provider="fake")

    def load(self, model):
        self.loaded.append(model)

    def unload(self, model):
        if model in self.loaded:
            self.loaded.remove(model)

    def loaded_models(self):
        return list(self.loaded)


class FakeSandbox:
    name = "fake"

    def __init__(self, artifacts):
        self.artifacts = artifacts
        self.closed = False

    def available(self):
        return True

    def execute(self, request: SandboxRequest):
        ref = self.artifacts.put_bytes(PNG, "screenshot", "image/png")
        return SandboxResult(ok=True, duration_s=0.01, screenshot=ref)

    def close(self):
        self.closed = True


class FakeEvaluator:
    name = "fake-eval"

    def evaluate(self, task, candidate):
        ok = bool(candidate.sandbox and candidate.sandbox.ok)
        return EvalResult(score=0.75 if ok else 0.0, passed=ok, components={"executed": 1.0 if ok else 0.0},
                          evaluator=self.name)


class FakeReward:
    name = "fake-reward"

    def __call__(self, task, components):
        return float(components.get("executed", 0.0))


class FakePipeline:
    """Generator built by Forge's pipeline_factory with GenerationPipeline's kwargs."""

    instances = []

    def __init__(self, *, provider, sandbox, evaluator, reward, config, model=None, admission=None,
                 sink=None, cancel=None):
        self.provider, self.sandbox, self.evaluator, self.sink, self.cancel = provider, sandbox, evaluator, sink, cancel
        self.model = model
        FakePipeline.instances.append(self)

    def generate_candidate(self, task, *, seed=None, temperature=None, feedback=None, prompt_variant=None,
                           parent_id=None):
        from forge.contracts.types import GenerationRequest
        if self.sink:
            self.sink.emit(Event(kind="stage.start", stage="generate"))
        gen = self.provider.generate(GenerationRequest(model=self.model, prompt=task.prompt))
        code = gen.text.split("```js\n", 1)[-1].split("```", 1)[0]
        sb = self.sandbox.execute(SandboxRequest(code=code))
        cand = Candidate(id="cand-%d-%s" % (seed or 0, task.id), task_id=task.id, prompt=task.prompt,
                         model=self.model, seed=seed, raw_output=gen.text, code=code, sandbox=sb,
                         generation=gen, stages=[StageRecord(name="generate")], parent_id=parent_id)
        cand.evaluation = self.evaluator.evaluate(task, cand)
        if self.sink:
            self.sink.emit(Event(kind="stage.end", stage="evaluate", data={"reward": cand.reward}))
        return cand


class FakeOptimizer:
    def __init__(self, name="single", delay_s=0.0, started=None):
        self.name = name
        self.delay_s = delay_s
        self.started = started
        self.calls = 0

    def fresh(self):
        return FakeOptimizer(self.name, self.delay_s, self.started)

    def optimize(self, task, generator, *, budget, run_id, sink=None, cancel=None):
        self.calls += 1
        run = PipelineRun(id=run_id, task=task, strategy=self.name)
        for i in range(budget or 1):
            if self.started is not None:
                self.started.set()
            deadline = time.monotonic() + self.delay_s
            while time.monotonic() < deadline:
                if cancel and cancel():
                    break
                time.sleep(0.01)
            if cancel and cancel():
                run.config["cancelled"] = True
                run.config["stopped_reason"] = "cancelled"
                break
            run.candidates.append(generator.generate_candidate(task, seed=i))
        if run.candidates:
            run.best_id = max(run.candidates, key=lambda c: c.reward).id
        return run


class FakeMonitor:
    def snapshot(self):
        return ResourceSnapshot(cpu_logical=8, cpu_busy_pct=5.0, mem_total=16 * 2**30, mem_available=12 * 2**30,
                                mem_load_pct=25.0, source="fake")

    def hardware(self):
        return HardwareProfile(os="FakeOS", cpu_logical=8, mem_total=16 * 2**30, tier="standard", python="3")


class OpenAdmission:
    budget = ResourceBudget()

    def __init__(self):
        self.lock = threading.Lock()
        self.n = 0

    def admit(self, request):
        with self.lock:
            self.n += 1
            return AdmissionDecision(admitted=True, ticket="t%d" % self.n)

    def release(self, ticket):
        pass

    def recommended_threads(self):
        return 1


def fake_config(home):
    cfg = ForgeConfig()
    cfg.storage.home = str(home)
    cfg.models.provider = "fake"
    cfg.models.default_model = "fake-coder"
    cfg.sandbox.backend = "fake"
    cfg.runtime.workers = 2
    cfg.runtime.poll_interval_s = 0.02
    return cfg


def make_forge(home, *, start_runtime=True, optimizers=None, **kw):
    from forge.api import Forge
    config = kw.pop("config", None) or fake_config(home)
    artifacts = kw.pop("artifacts", None) or FakeArtifacts(Path(home) / "artifacts")
    opts = optimizers or {"single": FakeOptimizer("single"), "best_of_n": FakeOptimizer("best_of_n")}
    defaults = dict(provider=FakeProvider(), sandbox=FakeSandbox(artifacts), monitor=FakeMonitor(),
                    admission=OpenAdmission(), artifacts=artifacts, evaluator=FakeEvaluator(),
                    reward=FakeReward(), optimizers=opts, pipeline_factory=FakePipeline,
                    registry=Registry(), telemetry=False)
    defaults.update(kw)
    return Forge(config, start_runtime=start_runtime, **defaults)
