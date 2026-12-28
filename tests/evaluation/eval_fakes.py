"""Test doubles for forge.evaluation tests (artifact store, store, generator, optimizer).

These are deliberately small, in-memory implementations of the contract protocols so the
evaluation module can be tested without A1/A3/A4 code.
"""
from __future__ import annotations

import hashlib
from typing import Any, Callable, Dict, List, Optional

from forge.contracts.errors import ArtifactError, NotFound
from forge.contracts.types import (ArtifactRef, Candidate, CheckResult, EvalResult,
                                   ExperimentRecord, GenerationResult, GenerativeTask,
                                   PipelineRun, SandboxResult, StageRecord, TrialRecord)
from forge.evaluation.image import encode_png
from forge.models import report_delivery


class MemArtifacts:
    root = "<memory>"

    def __init__(self):
        self.blobs: Dict[str, bytes] = {}
        self.refs: Dict[str, ArtifactRef] = {}

    def put_bytes(self, data, kind, mime="application/octet-stream", meta=None):
        aid = hashlib.sha256(data).hexdigest()
        self.blobs[aid] = bytes(data)
        ref = ArtifactRef(id=aid, kind=kind, mime=mime, size=len(data), meta=dict(meta or {}))
        self.refs[aid] = ref
        return ref

    def put_file(self, path, kind, mime="application/octet-stream", meta=None):
        with open(path, "rb") as fh:
            return self.put_bytes(fh.read(), kind, mime, meta)

    def get(self, artifact_id):
        if artifact_id not in self.refs:
            raise ArtifactError("missing %s" % artifact_id)
        return self.refs[artifact_id]

    def read_bytes(self, artifact_id):
        if artifact_id not in self.blobs:
            raise ArtifactError("missing %s" % artifact_id)
        return self.blobs[artifact_id]

    def path(self, artifact_id):
        return ""


class MemStore:
    """In-memory subset of the Store protocol used by forge.evaluation."""

    def __init__(self):
        self.experiments: Dict[str, ExperimentRecord] = {}
        self.trials: List[TrialRecord] = []
        self.runs: Dict[str, PipelineRun] = {}
        self.put_experiment_calls = 0

    def put_experiment(self, exp):
        self.put_experiment_calls += 1
        self.experiments[exp.id] = ExperimentRecord.from_dict(exp.to_dict())

    def get_experiment(self, exp_id):
        try:
            return self.experiments[exp_id]
        except KeyError:
            raise NotFound(exp_id) from None

    def list_experiments(self, limit=100):
        return list(self.experiments.values())[:limit]

    def add_trial(self, trial):
        t = TrialRecord.from_dict(trial.to_dict())
        t.id = len(self.trials) + 1
        self.trials.append(t)
        return t.id

    def list_trials(self, experiment_id):
        return [t for t in self.trials if t.experiment_id == experiment_id]

    def put_run(self, run):
        self.runs[run.id] = run


def solid_png(w, h, rgba=(255, 255, 255, 255)):
    return encode_png(bytes(rgba) * (w * h), w, h)


def make_sandbox(task: GenerativeTask, *, ok=True, check_pass: Optional[List[bool]] = None,
                 screenshot=None, page_errors=(), blocked=(), duration=1.0, error=None,
                 timed_out=False):
    if check_pass is None:
        check_pass = [True] * len(task.checks)
    checks = [CheckResult(expression=e, passed=p) for e, p in zip(task.checks, check_pass)]
    return SandboxResult(ok=ok, duration_s=duration, checks=checks, screenshot=screenshot,
                         page_errors=list(page_errors), blocked_requests=list(blocked),
                         error=error, timed_out=timed_out)


class FakeGenerator:
    """Generator whose outcome per (task, seed) is decided by ``outcome(task, seed)``.

    ``outcome`` returns (reward, passed) or raises; the candidate carries realistic stage
    records and a GenerationResult from provider ``provider``.
    """

    def __init__(self, outcome: Callable[[GenerativeTask, int], Any], *, provider="scripted",
                 model="fake-model"):
        self.outcome = outcome
        self.provider_name = provider
        self.model = model
        self.calls: List[tuple] = []

    def generate_candidate(self, task, *, seed=None, temperature=None, feedback=None,
                           prompt_variant=None, parent_id=None):
        self.calls.append((task.id, seed))
        report_delivery(seed)              # it stands in for the model provider too
        reward, passed = self.outcome(task, seed)
        cid = "c-%s-%s-%d" % (task.id, seed, len(self.calls))
        return Candidate(
            id=cid, task_id=task.id, prompt=task.prompt, model=self.model, seed=seed,
            code="/* fake */", parent_id=parent_id,
            generation=GenerationResult(text="x", model=self.model, provider=self.provider_name,
                                        completion_tokens=50, total_s=0.5, tokens_per_s=100.0),
            sandbox=SandboxResult(ok=True, duration_s=0.25),
            evaluation=EvalResult(score=reward, passed=passed,
                                  components={"executed": 1.0, "checks": reward}),
            stages=[StageRecord("generate", duration_s=0.5), StageRecord("sandbox", duration_s=0.25),
                    StageRecord("evaluate", duration_s=0.01)])


class FakeOptimizer:
    name = "fake_best_of"

    def __init__(self):
        self.calls = []
        self.seed = 0          # set per trial by run_suite

    def fresh(self):
        return FakeOptimizer()

    def optimize(self, task, generator, *, budget, run_id, sink=None):
        self.calls.append((task.id, budget, run_id))
        cands = [generator.generate_candidate(task, seed=self.seed + i) for i in range(budget)]
        best = max(cands, key=lambda c: c.reward)
        return PipelineRun(id=run_id, task=task, candidates=cands, best_id=best.id,
                           strategy=self.name)


class ListSink:
    def __init__(self):
        self.events = []

    def emit(self, event):
        self.events.append(event)
