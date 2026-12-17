import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from forge.contracts.config import RuntimeConfig
from forge.contracts.registry import Registry
from forge.contracts.types import JobRecord, JobSpec, JobState
from forge.runtime import Runtime, RuntimeLocked, read_holder
from forge.storage import SQLiteStore

SRC = str(Path(__file__).resolve().parents[2] / "src")
FAST = RuntimeConfig(workers=1, poll_interval_s=0.02)


def _rt(store):
    rt = Runtime(store, config=FAST, registry=Registry())
    rt.register_handler("ok", lambda ctx, spec: {"ok": True})
    return rt


def test_second_runtime_refused_then_allowed_after_stop(tmp_path):
    db = str(tmp_path / "forge.db")
    s1, s2 = SQLiteStore(db), SQLiteStore(db)
    a, b = _rt(s1), _rt(s2)
    try:
        a.start()
        holder = read_holder(tmp_path / "runtime.lock")
        assert holder["pid"] == os.getpid() and holder["started_at"] > 0
        with pytest.raises(RuntimeLocked) as ei:
            b.start()
        assert ei.value.code == "runtime_error" and "another FORGE runtime" in ei.value.message
        assert str(os.getpid()) in ei.value.message
        with pytest.raises(RuntimeLocked):
            b.recover()
        assert not b.started
        a.stop()
        b.start()  # lock released on stop
        assert b.wait(b.submit(JobSpec(kind="ok")).id, 10).state is JobState.SUCCEEDED
    finally:
        a.stop()
        b.stop()
        s1.close()
        s2.close()


def test_memory_store_needs_no_lock():
    s1, s2 = SQLiteStore(":memory:"), SQLiteStore(":memory:")
    a, b = _rt(s1), _rt(s2)
    try:
        a.start()
        b.start()
        assert a.lock_path is None
    finally:
        a.stop()
        b.stop()


_HOLDER = r"""
import sys, time
sys.path.insert(0, sys.argv[1])
from forge.runtime import RuntimeLock
lock = RuntimeLock(sys.argv[2])
lock.acquire()
print("locked", flush=True)
sys.stdin.readline()          # hold until the parent closes stdin (or we are killed)
lock.release()
"""


def test_lock_held_by_other_process_blocks_recovery(tmp_path):
    db = str(tmp_path / "forge.db")
    s = SQLiteStore(db)
    s.put_job(JobRecord(id="j-running", spec=JobSpec(kind="ok"), state=JobState.RUNNING, attempts=1))
    proc = subprocess.Popen([sys.executable, "-c", _HOLDER, SRC, str(tmp_path / "runtime.lock")],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    rt = _rt(s)
    try:
        assert proc.stdout.readline().strip() == "locked"
        with pytest.raises(RuntimeLocked) as ei:
            rt.start()
        assert ei.value.details["holder"]["pid"] == proc.pid
        assert s.get_job("j-running").state is JobState.RUNNING   # NOT recovered/interrupted
        proc.kill()                                                # OS releases the lock on death
        proc.wait(10)
        rt.start()
        rt.run_until_idle(timeout=10)
        assert s.get_job("j-running").state is JobState.SUCCEEDED
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(10)
        proc.stdout.close()
        proc.stdin.close()
        rt.stop()
        s.close()


def test_forge_client_mode_and_cli_refusal(tmp_path, monkeypatch):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "api"))
    from core_fakes import make_forge
    from forge.cli import main
    monkeypatch.delenv("FORGE_CONFIG", raising=False)
    owner = make_forge(tmp_path, start_runtime=True)
    client = make_forge(tmp_path, start_runtime=True)
    try:
        assert not owner.client_mode and client.client_mode
        h = client.health()["runtime"]
        assert h["ok"] and h["details"]["mode"] == "client" and h["details"]["holder"]["pid"] == os.getpid()
        assert owner.health()["runtime"]["details"]["mode"] == "runtime"
        job = client.submit_task("from client")             # client submits, owner executes
        assert job.state is JobState.QUEUED
        assert client.wait(job.id, timeout=10).state is JobState.SUCCEEDED

        def factory(cfg, *, start_runtime=False, telemetry=False):
            return make_forge(tmp_path, start_runtime=start_runtime, config=cfg)

        err = io.StringIO()
        code = main(["--home", str(tmp_path), "worker", "--until-idle", "--timeout", "1"],
                    forge_factory=factory, stdout=io.StringIO(), stderr=err)
        assert code == 8 and "another FORGE runtime" in err.getvalue()
    finally:
        client.close()
        owner.close()


def test_client_run_task_executes_in_owner_process_regression_p2_1(tmp_path, monkeypatch):
    """Regression (QA P2-1): a client-mode Forge must not run tasks under its own governor.

    run_task in client mode is delegated to the lock holder as a pipeline.run job, so model and
    browser use stays under ONE machine-wide budget.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "api"))
    from core_fakes import make_forge
    monkeypatch.delenv("FORGE_CONFIG", raising=False)
    owner = make_forge(tmp_path, start_runtime=True)
    client = make_forge(tmp_path, start_runtime=True)
    try:
        assert client.client_mode
        calls = []
        client._execute = lambda *a, **k: calls.append(1)   # must never run locally
        run = client.run_task("delegated task")
        assert not calls
        assert run.best is not None
        jobs = [j for j in owner.jobs() if j.spec.kind == "pipeline.run"]
        assert jobs and jobs[0].state is JobState.SUCCEEDED and jobs[0].result["run_id"] == run.id
    finally:
        client.close()
        owner.close()
