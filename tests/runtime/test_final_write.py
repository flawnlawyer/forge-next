"""A finished job must reach the store, once, even if the database refuses the write for a while (audit F4)."""
import json
import random
import sqlite3
import threading
import time

import pytest

from forge.contracts import errors as e
from forge.contracts.config import RuntimeConfig
from forge.contracts.registry import Registry
from forge.contracts.types import JobRecord, JobSpec, JobState
from forge.runtime import Runtime
from forge.runtime import _runtime
from forge.storage import SQLiteStore

ENDED = {JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED}


class FlakyStore(SQLiteStore):
    """Refuses ``update_job`` calls for which ``refuse(job_id, fields)`` is true."""

    def __init__(self, path=":memory:", refuse=None, **kw):
        super().__init__(path, **kw)
        self.refuse = refuse
        self.refused = 0

    def update_job(self, job_id, **fields):
        if self.refuse is not None and self.refuse(job_id, fields):
            self.refused += 1
            raise e.StorageError("sqlite error: database is locked")
        return super().update_job(job_id, **fields)


def refuse_first(n, *states):
    left = [n]

    def refuse(job_id, fields):
        if fields.get("state") in states and left[0] > 0:
            left[0] -= 1
            return True
        return False
    return refuse


def make(store, workers=1, **kw):
    return Runtime(store, config=RuntimeConfig(workers=workers, poll_interval_s=0.02, **kw), registry=Registry())


@pytest.fixture
def runtime():
    made = []

    def f(store, **kw):
        rt = make(store, **kw)
        made.append((rt, store))
        return rt
    yield f
    for rt, store in made:
        store.refuse = None
        rt.stop(timeout=5)
        store.close()


def counting(calls, fn=lambda ctx, spec: {"answer": 42}):
    def handler(ctx, spec):
        calls.append(ctx.job_id)
        return fn(ctx, spec)
    return handler


def test_one_failed_final_write_neither_strands_nor_repeats_the_job(runtime):
    store, calls = FlakyStore(refuse=refuse_first(1, JobState.SUCCEEDED)), []
    rt = runtime(store)
    rt.register_handler("k", counting(calls))
    rt.start()
    rec = rt.wait(rt.submit(JobSpec(kind="k")).id, timeout=5)
    assert store.refused == 1
    assert rec.state is JobState.SUCCEEDED and rec.result == {"answer": 42} and rec.attempts == 1
    assert len(calls) == 1
    rt.run_until_idle(timeout=5)


def test_real_lock_by_another_connection(runtime, tmp_path):
    path = str(tmp_path / "f.db")
    store, calls = FlakyStore(path, timeout_s=0.05), []
    rt = runtime(store)
    other = sqlite3.connect(path, isolation_level=None, check_same_thread=False)

    def handler(ctx, spec):
        calls.append(1)
        other.execute("BEGIN IMMEDIATE")          # from here on the store cannot write
        threading.Timer(0.5, other.execute, ("ROLLBACK",)).start()
        return {"v": 1}
    rt.register_handler("k", handler)
    rt.start()
    try:
        rec = rt.wait(rt.submit(JobSpec(kind="k")).id, timeout=10)
        assert rec.state is JobState.SUCCEEDED and rec.result == {"v": 1} and len(calls) == 1
        assert not list(tmp_path.glob("unsaved-jobs/*"))
    finally:
        rt.stop(timeout=5)
        other.close()


def _fail(ctx, spec):
    raise e.ValidationError("no")


def _retry(ctx, spec):
    if ctx.attempt == 1:
        raise e.AdmissionDenied("try again")
    return {"attempt": ctx.attempt}


def _until_cancelled(ctx, spec):
    while not ctx.cancelled():
        time.sleep(0.005)
    ctx.raise_if_cancelled()


@pytest.mark.parametrize("fn, spec, refused, final, code, runs", [
    (_fail, {}, JobState.FAILED, JobState.FAILED, "validation_error", 1),
    (_until_cancelled, {"timeout_s": 0.05}, JobState.FAILED, JobState.FAILED, "job_timeout", 1),
    (_until_cancelled, {"name": "cancel me"}, JobState.CANCELLED, JobState.CANCELLED, "job_cancelled", 1),
    (_retry, {"max_attempts": 2}, JobState.QUEUED, JobState.SUCCEEDED, None, 2),
])
def test_every_kind_of_ending_survives_failed_writes(runtime, fn, spec, refused, final, code, runs):
    store, calls = FlakyStore(refuse=refuse_first(2, refused)), []
    rt = runtime(store)
    rt.register_handler("k", counting(calls, fn))
    rt.start()
    jid = rt.submit(JobSpec(kind="k", **spec)).id
    if spec.get("name"):
        while not calls:
            time.sleep(0.005)
        rt.cancel(jid)
    rec = rt.wait(jid, timeout=5)
    assert rec.state is final and len(calls) == runs and store.refused == 2
    if code:
        assert rec.error["code"] == code


@pytest.mark.parametrize("ok", [True, False])
def test_dependents_follow_when_their_own_write_fails(runtime, ok):
    """The parent is stored; the write that releases (or fails) one of its children is refused once."""
    store, calls = FlakyStore(), []
    rt = runtime(store)
    rt.register_handler("parent", (lambda c, s: None) if ok else _fail)
    rt.register_handler("child", counting(calls))
    got = rt.submit_many({"p": JobSpec(kind="parent"), "a": JobSpec(kind="child", depends_on=["p"]),
                          "b": JobSpec(kind="child", depends_on=["p"]), "c": JobSpec(kind="child", depends_on=["b"])})
    assert len(got) == 4
    left = [1]

    def refuse(job_id, fields):
        if job_id == "a" and fields.get("state") in (JobState.QUEUED, JobState.FAILED) and left[0]:
            left[0] = 0
            return True
        return False
    store.refuse = refuse
    rt.start()
    want = JobState.SUCCEEDED if ok else JobState.FAILED
    for jid in "abc":
        assert rt.wait(jid, timeout=5).state is want, jid
    assert store.refused == 1
    assert sorted(calls) == (["a", "b", "c"] if ok else [])


def test_cancel_after_the_work_is_done_does_not_lose_the_result(runtime):
    store, calls = FlakyStore(refuse=lambda j, f: f.get("state") is JobState.SUCCEEDED), []
    rt = runtime(store)
    rt.register_handler("k", counting(calls))
    rt.start()
    jid = rt.submit(JobSpec(kind="k")).id
    while not store.refused:
        time.sleep(0.005)
    assert rt.cancel(jid).state is JobState.RUNNING
    assert rt.stats()["running"] == [jid]          # still owned
    store.refuse = None
    rec = rt.wait(jid, timeout=5)
    assert rec.state is JobState.SUCCEEDED and rec.result == {"answer": 42} and len(calls) == 1


def test_wait_reports_a_result_that_cannot_be_stored(runtime, monkeypatch):
    monkeypatch.setattr(_runtime, "_SAVE_PATIENCE_S", 0.2)
    store = FlakyStore(refuse=lambda j, f: f.get("state") in ENDED)
    rt = runtime(store)
    rt.register_handler("k", lambda c, s: {"answer": 42})
    rt.start()
    jid = rt.submit(JobSpec(kind="k")).id
    with pytest.raises(e.StorageError) as err:
        rt.wait(jid)                               # no timeout: used to block for ever
    assert err.value.details["job_id"] == jid and err.value.details["outcome"] == "succeeded"
    store.refuse = None
    deadline = time.monotonic() + 10               # it was still being retried
    while store.get_job(jid).state is JobState.RUNNING and time.monotonic() < deadline:
        time.sleep(0.02)
    assert rt.wait(jid, timeout=5).state is JobState.SUCCEEDED


def test_shutdown_is_bounded_and_the_next_start_stores_the_result(tmp_path):
    path, calls = str(tmp_path / "f.db"), []
    store = FlakyStore(path, refuse=lambda j, f: f.get("state") in ENDED)
    rt = make(store)
    rt.register_handler("k", counting(calls))
    rt.start()
    jid = rt.submit(JobSpec(kind="k", max_attempts=3)).id
    while not store.refused:
        time.sleep(0.005)
    t0 = time.monotonic()
    rt.stop(timeout=0.3)
    assert time.monotonic() - t0 < 5
    with pytest.raises(e.StorageError):
        rt.wait(jid)
    assert store.get_job(jid).state is JobState.RUNNING
    store.close()

    s2 = SQLiteStore(path)                         # like a new process: nothing but the files
    rt2 = make(s2)
    rt2.register_handler("k", counting(calls))
    rt2.start()
    try:
        rec = rt2.wait(jid, timeout=5)
        assert rec.state is JobState.SUCCEEDED and rec.result == {"answer": 42} and rec.attempts == 1
        assert len(calls) == 1
        assert not list((tmp_path / "unsaved-jobs").glob("*"))
    finally:
        rt2.stop()
        s2.close()


def test_restart_of_the_same_runtime_without_files(runtime):
    store, calls = FlakyStore(refuse=lambda j, f: f.get("state") in ENDED), []
    rt = runtime(store)
    rt.register_handler("k", counting(calls))
    rt.start()
    jid = rt.submit(JobSpec(kind="k")).id
    while not store.refused:
        time.sleep(0.005)
    rt.stop(timeout=0.1)
    with pytest.raises(e.StorageError):            # still refused: say so, and do not run the job again
        rt.start()
    store.refuse = None
    rt.start()
    assert rt.wait(jid, timeout=5).state is JobState.SUCCEEDED and len(calls) == 1


@pytest.mark.parametrize("content", [
    None, "{not json", "[]", json.dumps({"job_id": "j"}),
    json.dumps({"job_id": "j", "attempt": 1, "action": "finish", "state": "succeeded", "result": {"old": 1}, "error": None}),
])
def test_outdated_or_damaged_unsaved_file_does_not_end_a_newer_attempt(tmp_path, content):
    path, calls = str(tmp_path / "f.db"), []
    store = SQLiteStore(path)
    store.put_job(JobRecord(id="j", spec=JobSpec(kind="k"), state=JobState.RUNNING, attempts=2))
    rt = make(store)
    if content is not None:
        folder = tmp_path / "unsaved-jobs"
        folder.mkdir()
        (folder / "x.json").write_text(content, encoding="utf-8")
    rt.register_handler("k", counting(calls))
    rt.start()
    try:
        rec = rt.wait("j", timeout=5)
        assert rec.state is JobState.SUCCEEDED and rec.result == {"answer": 42} and rec.attempts == 3 and len(calls) == 1
    finally:
        rt.stop()
        store.close()


def test_a_result_the_store_can_never_accept_fails_the_job(runtime):
    class Picky(FlakyStore):
        def update_job(self, job_id, **fields):
            if fields.get("result"):
                raise e.ValidationError("value cannot be stored: too big")
            return super().update_job(job_id, **fields)
    rt = runtime(Picky())
    rt.register_handler("k", lambda c, s: {"answer": 42})
    rt.start()
    rec = rt.wait(rt.submit(JobSpec(kind="k")).id, timeout=5)
    assert rec.state is JobState.FAILED and "too big" in rec.error["message"]


def test_handler_that_exits_its_thread_ends_the_job_and_not_the_worker(runtime):
    def leave(ctx, spec):
        raise SystemExit(3)
    rt = runtime(FlakyStore())
    rt.register_handler("leave", leave)
    rt.register_handler("k", lambda c, s: None)
    rt.start()
    assert rt.wait(rt.submit(JobSpec(kind="leave")).id, timeout=5).state is JobState.FAILED
    assert rt.wait(rt.submit(JobSpec(kind="k")).id, timeout=5).state is JobState.SUCCEEDED


def test_failed_recovery_is_repeated_on_the_next_start(runtime):
    store, calls = FlakyStore(refuse=refuse_first(1, JobState.INTERRUPTED)), []
    store.put_job(JobRecord(id="j", spec=JobSpec(kind="k"), state=JobState.RUNNING, attempts=1))
    rt = runtime(store)
    rt.register_handler("k", counting(calls))
    with pytest.raises(e.StorageError):
        rt.start()
    rt.start()
    assert rt.wait("j", timeout=5).state is JobState.SUCCEEDED and len(calls) == 1


def test_many_jobs_and_workers_with_random_refusals(runtime):
    rng, lock = random.Random(7), threading.Lock()

    def refuse(job_id, fields):
        with lock:
            return "state" in fields and rng.random() < 0.3
    store, calls = FlakyStore(), []
    rt = runtime(store, workers=4)
    rt.register_handler("k", counting(calls))
    ids = ["j%02d" % i for i in range(24)]
    rt.submit_many({j: JobSpec(kind="k", depends_on=[ids[i - 3]] if i >= 3 else []) for i, j in enumerate(ids)})
    store.refuse = refuse
    rt.start()
    for j in ids:
        assert rt.wait(j, timeout=30).state is JobState.SUCCEEDED, j
    assert sorted(calls) == ids and store.refused > 0
