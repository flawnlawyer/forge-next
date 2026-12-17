"""Full pipeline through the public ``Forge`` facade: scripted provider + fake sandbox."""
from __future__ import annotations

import json
import time

import pytest

from qa_int_support import health_components, make_config, open_forge_or_skip, require

pytest.importorskip("forge.api")

from forge.contracts import errors as E  # noqa: E402
from forge.contracts import types as T  # noqa: E402

PROMPT = "draw a red square"


def _stage_names(c: T.Candidate):
    return [s.name for s in c.stages]


def test_run_task_returns_scored_pipeline_run(forge_fake):
    run = forge_fake.run_task(PROMPT)
    assert isinstance(run, T.PipelineRun)
    assert run.candidates, "no candidate produced"
    best = run.best
    assert best is not None and best.id == run.best_id
    assert best.code.strip(), "extracted code is empty"
    assert best.sandbox is not None and best.sandbox.ok, best.sandbox
    assert best.evaluation is not None
    assert 0.0 <= best.reward <= 1.0
    for k, v in best.evaluation.components.items():
        assert 0.0 <= v <= 1.0, (k, v)
    names = _stage_names(best)
    for stage in ("generate", "extract", "sandbox", "evaluate"):
        assert stage in names, names
    assert run.finished_at is not None and run.finished_at >= run.started_at
    json.dumps(run.to_dict(), allow_nan=False)   # dashboard/JS-safe


def test_run_is_persisted_and_listed(forge_fake):
    run = forge_fake.run_task(PROMPT)
    again = forge_fake.run(run.id)
    assert again.id == run.id and again.best_id == run.best_id
    assert [c.id for c in again.candidates] == [c.id for c in run.candidates]
    assert run.id in [r.id for r in forge_fake.runs()]
    with pytest.raises(E.NotFound):
        forge_fake.run("run-does-not-exist")


def test_events_recorded_for_run(forge_fake):
    run = forge_fake.run_task(PROMPT)
    events = forge_fake.events(run_id=run.id)
    assert events, "no events recorded for the run"
    kinds = [e.kind for e in events]
    assert "stage.start" in kinds and "stage.end" in kinds, kinds
    ends = [e for e in events if e.kind == "stage.end"]
    assert all(e.stage for e in ends), "stage.end without stage name"
    ids = [e.id for e in events]
    assert all(i is not None for i in ids) and ids == sorted(ids), "event ids missing or unordered"
    for e in events:
        json.dumps(e.to_dict(), allow_nan=False)


def test_submit_task_and_wait(forge_fake):
    job = forge_fake.submit_task(PROMPT)
    assert isinstance(job, T.JobRecord)
    assert job.state in (T.JobState.PENDING, T.JobState.QUEUED, T.JobState.RUNNING, T.JobState.SUCCEEDED)
    done = forge_fake.wait(job.id, timeout=60)
    assert done.state is T.JobState.SUCCEEDED, done.error
    assert done.finished_at is not None and done.attempts >= 1
    assert forge_fake.job(job.id).state is T.JobState.SUCCEEDED
    assert job.id in [j.id for j in forge_fake.jobs()]
    linked = [r for r in forge_fake.runs() if r.job_id == job.id]
    assert linked or (done.result and any(job.id in json.dumps(done.result) or "run" in k for k in done.result)), \
        "job result cannot be linked to its PipelineRun"
    states = [e.data.get("state") for e in forge_fake.events(job_id=job.id) if e.kind == "job.state"]
    assert states and states[-1] in ("succeeded", T.JobState.SUCCEEDED), states


def test_unknown_job_raises_not_found(forge_fake):
    with pytest.raises(E.NotFound):
        forge_fake.job("job-nope")
    with pytest.raises(E.NotFound):
        forge_fake.cancel("job-nope")


@pytest.mark.slow
def test_cancel_running_job(tmp_path):
    models = require("forge.models", "ScriptedProvider")
    f = open_forge_or_skip(make_config(tmp_path), provider=models.ScriptedProvider(latency_s=4.0))
    try:
        job = f.submit_task(PROMPT)
        deadline = time.monotonic() + 15
        while f.job(job.id).state is not T.JobState.RUNNING and time.monotonic() < deadline:
            if f.job(job.id).state.terminal:
                break
            time.sleep(0.05)
        t0 = time.monotonic()
        f.cancel(job.id)
        done = f.wait(job.id, timeout=30)
        assert done.state is T.JobState.CANCELLED, done
        assert time.monotonic() - t0 < 15, "cancellation took too long"
        # runtime keeps working after a cancel
        f2 = f.submit_task(PROMPT)
        assert f.wait(f2.id, timeout=60).state is T.JobState.SUCCEEDED
    finally:
        f.close()


def test_cancel_queued_job_never_runs(tmp_path):
    f = open_forge_or_skip(make_config(tmp_path), start_runtime=False)
    try:
        job = f.submit_task(PROMPT)
        rec = f.cancel(job.id)
        assert rec.state is T.JobState.CANCELLED or rec.cancel_requested
        assert f.job(job.id).state is T.JobState.CANCELLED
        assert not [r for r in f.runs() if r.job_id == job.id]
    finally:
        f.close()


def test_health_reports_components(forge_fake):
    h = forge_fake.health()
    json.dumps(h, allow_nan=False)
    comps = health_components(h)
    assert "models" in comps, h
    assert comps["models"].get("ok") is True, comps["models"]
    for name, c in comps.items():
        assert "ok" in c, (name, c)


def test_hardware_and_resources(forge_fake):
    hw = forge_fake.hardware()
    assert isinstance(hw, T.HardwareProfile) and hw.cpu_logical >= 1 and hw.mem_total > 0
    snap = forge_fake.resources()
    assert isinstance(snap, T.ResourceSnapshot)
    assert 0 < snap.mem_available <= snap.mem_total
    if snap.cpu_busy_pct is not None:
        assert 0.0 <= snap.cpu_busy_pct <= 100.0


def test_models_lists_scripted(forge_fake):
    ms = forge_fake.models()
    assert ms and all(isinstance(m, T.ModelInfo) for m in ms)
    assert any(m.provider == "scripted" for m in ms)


def test_empty_prompt_is_validation_error(forge_fake):
    with pytest.raises(E.ValidationError):
        forge_fake.run_task("")


def test_close_is_idempotent_and_context_manager(tmp_path):
    f = open_forge_or_skip(make_config(tmp_path))
    with f as ff:
        assert ff.run_task(PROMPT).best is not None
    f.close()  # second close must not raise


def test_best_of_n_budget_respected(forge_fake):
    require("forge.optimize", "BestOfN")
    run = forge_fake.run_task(PROMPT, strategy="best_of_n", budget=3)
    assert 1 <= len(run.candidates) <= 3
    assert run.best.reward == max(c.reward for c in run.candidates)
