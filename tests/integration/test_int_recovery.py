"""Runtime crash recovery across two Forge instances sharing one home directory.

A real crash is simulated by marking a job RUNNING in the store and abandoning the first
instance without a clean shutdown of that job; the second instance must recover it.
"""
from __future__ import annotations

import time

import pytest

from qa_int_support import make_config, open_forge_or_skip, require

pytest.importorskip("forge.api")
pytest.importorskip("forge.storage")
pytest.importorskip("forge.runtime")

from forge.contracts import types as T  # noqa: E402


def _open_store(cfg):
    storage = require("forge.storage", "open_store")
    return storage.open_store(cfg)


def test_queued_job_survives_restart(tmp_path):
    cfg = make_config(tmp_path)
    f1 = open_forge_or_skip(cfg, start_runtime=False)
    job = f1.submit_task("draw a red square")
    assert not f1.job(job.id).state.terminal
    f1.close()

    f2 = open_forge_or_skip(make_config(tmp_path))
    try:
        done = f2.wait(job.id, timeout=60)
        assert done.state is T.JobState.SUCCEEDED, done.error
    finally:
        f2.close()


def test_running_job_is_recovered_after_crash(tmp_path):
    cfg = make_config(tmp_path)
    assert cfg.runtime.recover_on_start and cfg.runtime.retry_interrupted
    f1 = open_forge_or_skip(cfg, start_runtime=False)
    job = f1.submit_task("draw a red square")
    f1.close()

    # Simulate the process dying mid-job: RUNNING with one attempt consumed, no finish.
    store = _open_store(cfg)
    try:
        store.update_job(job.id, state=T.JobState.RUNNING, attempts=1, started_at=time.time())
        assert store.get_job(job.id).state is T.JobState.RUNNING
    finally:
        store.close()

    f2 = open_forge_or_skip(make_config(tmp_path))
    try:
        done = f2.wait(job.id, timeout=60)
        # retry_interrupted=True: the interrupted job must be retried to completion, even though
        # spec.max_attempts defaults to 1 (see docs/reviews/contracts-review.md, CR on attempts).
        assert done.state is T.JobState.SUCCEEDED, (done.state, done.error, done.attempts)
        assert done.attempts >= 2
        kinds = [e.kind for e in f2.events(job_id=job.id)]
        assert kinds, "no events recorded for recovered job"
    finally:
        f2.close()


def test_runtime_recover_reports_ids(tmp_path):
    runtime = require("forge.runtime", "Runtime")
    cfg = make_config(tmp_path)
    store = _open_store(cfg)
    try:
        rec = T.JobRecord(id=T.new_id("job-"), spec=T.JobSpec(kind="qa.noop"), state=T.JobState.RUNNING,
                          attempts=1, started_at=time.time())
        store.put_job(rec)
        rt = runtime.Runtime(store, config=cfg.runtime)
        rt.register_handler("qa.noop", lambda ctx, spec: {"ok": True})
        ids = rt.recover()
        assert rec.id in ids
        state = store.get_job(rec.id).state
        assert state in (T.JobState.QUEUED, T.JobState.INTERRUPTED, T.JobState.PENDING), state
        rt.start()
        try:
            assert rt.wait(rec.id, timeout=30).state is T.JobState.SUCCEEDED
        finally:
            rt.stop(wait=True, timeout=30)
    finally:
        store.close()


def test_retry_disabled_marks_interrupted_job_failed_or_interrupted(tmp_path):
    runtime = require("forge.runtime", "Runtime")
    cfg = make_config(tmp_path)
    cfg.runtime.retry_interrupted = False
    store = _open_store(cfg)
    try:
        rec = T.JobRecord(id=T.new_id("job-"), spec=T.JobSpec(kind="qa.noop"), state=T.JobState.RUNNING,
                          attempts=1, started_at=time.time())
        store.put_job(rec)
        rt = runtime.Runtime(store, config=cfg.runtime)
        rt.register_handler("qa.noop", lambda ctx, spec: {"ok": True})
        rt.recover()
        state = store.get_job(rec.id).state
        assert state in (T.JobState.FAILED, T.JobState.INTERRUPTED), state
        assert state is not T.JobState.RUNNING
    finally:
        store.close()
