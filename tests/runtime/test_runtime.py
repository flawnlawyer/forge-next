import threading
import time

import pytest

from forge.contracts import errors as e
from forge.contracts.config import RuntimeConfig
from forge.contracts.registry import Registry
from forge.contracts.types import (AdmissionDecision, JobRecord, JobSpec, JobState, ResourceBudget,
                                   ResourceRequest)
from forge.runtime import Runtime
from forge.storage import SQLiteStore

FAST = dict(poll_interval_s=0.02)


class ListSink:
    def __init__(self):
        self.events = []

    def emit(self, ev):
        self.events.append(ev)


@pytest.fixture
def store():
    s = SQLiteStore(":memory:")
    yield s
    s.close()


def make_rt(store, workers=1, sink=None, admission=None, **kw):
    cfg = RuntimeConfig(workers=workers, **FAST, **kw)
    return Runtime(store, config=cfg, sink=sink, admission=admission, registry=Registry())


@pytest.fixture
def rt_factory(store):
    made = []

    def f(**kw):
        rt = make_rt(store, **kw)
        made.append(rt)
        return rt

    yield f
    for rt in made:
        rt.stop(timeout=5)


def test_priority_order(store, rt_factory):
    rt = rt_factory(workers=1)
    order = []
    rt.register_handler("rec", lambda ctx, spec: order.append(spec.name) or {"n": spec.name})
    for name, prio in [("low", 0), ("high", 10), ("mid", 5), ("high2", 10)]:
        rt.submit(JobSpec(kind="rec", name=name, priority=prio))
    rt.start()
    rt.run_until_idle(timeout=10)
    assert order == ["high", "high2", "mid", "low"]


def test_success_result_and_events(store, rt_factory):
    sink = ListSink()
    rt = rt_factory(sink=sink)
    rt.register_handler("ok", lambda ctx, spec: {"x": spec.params["x"] * 2})
    rt.start()
    job = rt.submit(JobSpec(kind="ok", params={"x": 21}))
    rec = rt.wait(job.id, timeout=10)
    assert rec.state is JobState.SUCCEEDED and rec.result == {"x": 42} and rec.attempts == 1
    states = [ev.data["state"] for ev in sink.events if ev.kind == "job.state"]
    assert states == ["queued", "running", "succeeded"]
    stored = [ev.data["state"] for ev in store.list_events(job_id=job.id, kinds=["job.state"])]
    assert stored == states


def test_dag_order_and_validation(store, rt_factory):
    rt = rt_factory(workers=2)
    order = []
    lock = threading.Lock()

    def h(ctx, spec):
        time.sleep(0.02)
        with lock:
            order.append(spec.name)

    rt.register_handler("h", h)
    a = rt.submit(JobSpec(kind="h", name="a"))
    b = rt.submit(JobSpec(kind="h", name="b", depends_on=[a.id], priority=100))
    c = rt.submit(JobSpec(kind="h", name="c", depends_on=[a.id, b.id], priority=100))
    assert b.state is JobState.PENDING and c.state is JobState.PENDING
    rt.start()
    rt.run_until_idle(timeout=10)
    assert order == ["a", "b", "c"]
    with pytest.raises(e.ValidationError, match="unknown job"):
        rt.submit(JobSpec(kind="h", depends_on=["missing"]))
    # dependency on an already-succeeded job queues immediately
    d = rt.submit(JobSpec(kind="h", name="d", depends_on=[c.id]))
    assert d.state is JobState.QUEUED


def test_cycle_rejection(store, rt_factory):
    rt = rt_factory()
    with pytest.raises(e.ValidationError, match="cycle"):
        rt.submit_many({"x": JobSpec(kind="h", depends_on=["y"]), "y": JobSpec(kind="h", depends_on=["z"]),
                        "z": JobSpec(kind="h", depends_on=["x"])})
    with pytest.raises(e.ValidationError, match="itself"):
        rt.submit(JobSpec(kind="h", depends_on=["self"]), job_id="self")
    assert store.list_jobs() == []  # nothing persisted on rejection
    recs = rt.submit_many({"p": JobSpec(kind="h"), "q": JobSpec(kind="h", depends_on=["p"])})
    assert [r.state for r in recs] == [JobState.QUEUED, JobState.PENDING]


def test_dependency_failure_propagates(store, rt_factory):
    rt = rt_factory()

    def boom(ctx, spec):
        raise ValueError("bad")

    rt.register_handler("boom", boom)
    rt.register_handler("ok", lambda ctx, spec: None)
    a = rt.submit(JobSpec(kind="boom"))
    b = rt.submit(JobSpec(kind="ok", depends_on=[a.id]))
    c = rt.submit(JobSpec(kind="ok", depends_on=[b.id]))
    rt.start()
    rt.run_until_idle(timeout=10)
    ra = store.get_job(a.id)
    assert ra.state is JobState.FAILED and ra.error["code"] == "runtime_error" and "bad" in ra.error["message"]
    for j in (b, c):
        r = store.get_job(j.id)
        assert r.state is JobState.FAILED and r.error["code"] == "dependency_failed"
    late = rt.submit(JobSpec(kind="ok", depends_on=[a.id]))
    assert late.state is JobState.FAILED and late.error["code"] == "dependency_failed"


def test_unknown_handler_fails_clearly(store, rt_factory):
    rt = rt_factory()
    rt.start()
    rec = rt.wait(rt.submit(JobSpec(kind="nope.kind")).id, timeout=10)
    assert rec.state is JobState.FAILED and rec.error["code"] == "not_found"
    assert "nope.kind" in rec.error["message"]


def test_registry_job_handler(store):
    reg = Registry()
    reg.register("job", "from.registry", lambda ctx, spec: {"ok": True})
    rt = Runtime(store, config=RuntimeConfig(workers=1, **FAST), registry=reg)
    rt.start()
    try:
        assert rt.wait(rt.submit(JobSpec(kind="from.registry")).id, 10).result == {"ok": True}
    finally:
        rt.stop()


def test_cancel_queued_and_running(store, rt_factory):
    rt = rt_factory(workers=1)
    started = threading.Event()

    def slow(ctx, spec):
        started.set()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            ctx.raise_if_cancelled()
            time.sleep(0.01)
        return {"finished": True}

    rt.register_handler("slow", slow)
    running = rt.submit(JobSpec(kind="slow", priority=1))
    queued = rt.submit(JobSpec(kind="slow"))
    dependent = rt.submit(JobSpec(kind="slow", depends_on=[queued.id]))
    rt.start()
    assert started.wait(5)
    q = rt.cancel(queued.id)
    assert q.state is JobState.CANCELLED
    assert store.get_job(dependent.id).state is JobState.FAILED
    r = rt.cancel(running.id)
    assert r.cancel_requested and r.state is JobState.RUNNING
    final = rt.wait(running.id, timeout=10)
    assert final.state is JobState.CANCELLED and final.error["code"] == "job_cancelled"
    assert rt.cancel(running.id).state is JobState.CANCELLED  # terminal: no-op
    with pytest.raises(e.NotFound):
        rt.cancel("missing")


def test_cross_process_cancel_via_store(store, rt_factory):
    rt = rt_factory(workers=1)
    started = threading.Event()

    def slow(ctx, spec):
        started.set()
        for _ in range(500):
            if ctx.cancelled():
                return {"partial": True}
            time.sleep(0.01)

    rt.register_handler("slow", slow)
    rt.start()
    job = rt.submit(JobSpec(kind="slow"))
    assert started.wait(5)
    store.update_job(job.id, cancel_requested=True)   # as another process would
    final = rt.wait(job.id, timeout=10)
    assert final.state is JobState.CANCELLED and final.result == {"partial": True}


def test_timeout_records_job_timeout(store, rt_factory):
    rt = rt_factory()

    def slow(ctx, spec):
        for _ in range(500):
            ctx.raise_if_cancelled()
            time.sleep(0.01)

    rt.register_handler("slow", slow)
    rt.start()
    rec = rt.wait(rt.submit(JobSpec(kind="slow", timeout_s=0.1)).id, timeout=10)
    assert rec.state is JobState.FAILED and rec.error["code"] == "job_timeout"
    assert any(ev.kind == "job.timeout" for ev in store.list_events(job_id=rec.id))


def test_retry_retryable_errors_with_checkpoint(store, rt_factory):
    rt = rt_factory()
    seen = []

    def flaky(ctx, spec):
        seen.append((ctx.attempt, ctx.last_checkpoint()))
        if ctx.attempt < 3:
            ctx.checkpoint({"step": ctx.attempt})
            raise e.ModelTimeout("slow model")
        return {"resumed_from": ctx.last_checkpoint()}

    rt.register_handler("flaky", flaky)
    rt.start()
    rec = rt.wait(rt.submit(JobSpec(kind="flaky", max_attempts=3)).id, timeout=10)
    assert rec.state is JobState.SUCCEEDED and rec.attempts == 3
    assert seen == [(1, None), (2, {"step": 1}), (3, {"step": 2})]
    assert rec.result == {"resumed_from": {"step": 2}} and rec.checkpoint == {"step": 2}
    assert [c["state"] for c in store.list_checkpoints(rec.id)] == [{"step": 2}, {"step": 1}]


def test_non_retryable_and_exhausted(store, rt_factory):
    rt = rt_factory()
    calls = {"v": 0, "m": 0}

    def val(ctx, spec):
        calls["v"] += 1
        raise e.ValidationError("bad input")

    def model(ctx, spec):
        calls["m"] += 1
        raise e.ModelUnavailable("down")

    rt.register_handler("val", val)
    rt.register_handler("model", model)
    rt.start()
    a = rt.wait(rt.submit(JobSpec(kind="val", max_attempts=3)).id, 10)
    b = rt.wait(rt.submit(JobSpec(kind="model", max_attempts=2)).id, 10)
    assert a.state is JobState.FAILED and calls["v"] == 1 and a.error["code"] == "validation_error"
    assert b.state is JobState.FAILED and calls["m"] == 2 and b.error["code"] == "model_unavailable"


class FlakyAdmission:
    budget = ResourceBudget()

    def __init__(self, deny=2):
        self.deny = deny
        self.calls = 0
        self.outstanding = set()
        self.released = []
        self.lock = threading.Lock()

    def admit(self, request):
        with self.lock:
            self.calls += 1
            if self.calls <= self.deny:
                return AdmissionDecision(admitted=False, reason="memory pressure", retry_after_s=0.02)
            t = "t%d" % self.calls
            self.outstanding.add(t)
            return AdmissionDecision(admitted=True, ticket=t)

    def release(self, ticket):
        with self.lock:
            self.outstanding.discard(ticket)
            self.released.append(ticket)

    def recommended_threads(self):
        return 1


def test_admission_denial_then_success(store, rt_factory):
    adm = FlakyAdmission(deny=2)
    rt = rt_factory(admission=adm)

    def h(ctx, spec):
        raise RuntimeError("released even on failure")

    rt.register_handler("ok", lambda ctx, spec: {"ok": True})
    rt.register_handler("bad", h)
    rt.start()
    rec = rt.wait(rt.submit(JobSpec(kind="ok", resources=ResourceRequest(memory_bytes=1))).id, timeout=10)
    assert rec.state is JobState.SUCCEEDED and adm.calls == 3
    bad = rt.wait(rt.submit(JobSpec(kind="bad")).id, timeout=10)
    assert bad.state is JobState.FAILED
    assert adm.outstanding == set() and len(adm.released) == 2
    deferred = store.list_events(job_id=rec.id, kinds=["job.deferred"])
    assert deferred and deferred[0].data["reason"] == "memory pressure"


def test_crash_recovery_requeues_running_with_checkpoint(tmp_path):
    path = str(tmp_path / "crash.db")
    s1 = SQLiteStore(path)
    crashed = JobRecord(id="job-crashed", spec=JobSpec(kind="resume"), state=JobState.RUNNING, attempts=1,
                        checkpoint={"done": 7})
    s1.put_job(crashed)
    s1.put_job(JobRecord(id="job-queued", spec=JobSpec(kind="resume"), state=JobState.QUEUED))
    s1.put_job(JobRecord(id="job-pending", spec=JobSpec(kind="resume", depends_on=["job-crashed"]),
                         state=JobState.PENDING))
    s1.close()  # "process died"

    s2 = SQLiteStore(path)
    rt = Runtime(s2, config=RuntimeConfig(workers=1, **FAST), registry=Registry())
    got = {}
    rt.register_handler("resume", lambda ctx, spec: got.setdefault(ctx.job_id, ctx.last_checkpoint()) and None)
    try:
        rt.start()  # recover_on_start
        rt.run_until_idle(timeout=10)
        for jid in ("job-crashed", "job-queued", "job-pending"):
            assert s2.get_job(jid).state is JobState.SUCCEEDED, jid
        assert got["job-crashed"] == {"done": 7}
        states = [ev.data["state"] for ev in s2.list_events(job_id="job-crashed", kinds=["job.state"])]
        assert states[:2] == ["interrupted", "queued"]
        assert s2.get_job("job-crashed").attempts == 2
    finally:
        rt.stop()
        s2.close()


def test_recovery_without_retry_fails_job(store):
    store.put_job(JobRecord(id="j", spec=JobSpec(kind="x"), state=JobState.RUNNING, attempts=1))
    rt = Runtime(store, config=RuntimeConfig(workers=1, retry_interrupted=False, **FAST), registry=Registry())
    assert rt.recover() == []
    rec = store.get_job("j")
    assert rec.state is JobState.FAILED and "interrupted" in rec.error["message"]


def test_progress_emit_and_bad_checkpoint(store, rt_factory):
    rt = rt_factory()

    def h(ctx, spec):
        ctx.progress(0.5, "half")
        ctx.emit("custom", {"a": 1}, stage="s")
        with pytest.raises(e.ValidationError):
            ctx.checkpoint({"bad": object()})
        return None

    rt.register_handler("h", h)
    rt.start()
    rec = rt.wait(rt.submit(JobSpec(kind="h")).id, 10)
    assert rec.state is JobState.SUCCEEDED and rec.progress == 1.0
    kinds = [ev.kind for ev in store.list_events(job_id=rec.id)]
    assert "job.progress" in kinds and "custom" in kinds


def test_spec_validation(store, rt_factory):
    rt = rt_factory()
    with pytest.raises(e.ValidationError):
        rt.submit(JobSpec(kind=""))
    with pytest.raises(e.ValidationError):
        rt.submit(JobSpec(kind="k", max_attempts=0))
    with pytest.raises(e.ValidationError):
        rt.submit(JobSpec(kind="k", timeout_s=0))
    with pytest.raises(e.ValidationError):
        rt.submit(JobSpec(kind="k", params={"x": object()}))


def test_wait_timeout_returns_current_and_idle_requires_start(store, rt_factory):
    rt = rt_factory()
    job = rt.submit(JobSpec(kind="k"))
    assert rt.wait(job.id, timeout=0.05).state is JobState.QUEUED
    with pytest.raises(e.RuntimeFailure):
        rt.run_until_idle(timeout=0.1)


def test_stop_then_restart_resumes_queue(store):
    rt = make_rt(store)
    rt.register_handler("ok", lambda ctx, spec: None)
    job = rt.submit(JobSpec(kind="ok"))
    rt.start()
    rt.stop()
    rt.start()
    try:
        assert rt.wait(job.id, 10).state is JobState.SUCCEEDED
    finally:
        rt.stop()
