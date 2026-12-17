"""Job runtime: priority queue, dependency DAG, admission, worker pool, cancellation,
timeouts, retries, checkpoints and crash recovery.

State lives in the ``Store``; the in-memory structures below only index jobs that this
process is responsible for (queued, pending on dependencies, running). Every state change
is written to the store first and then emitted as a ``job.state`` event.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Set

from ..contracts.config import RuntimeConfig
from ..contracts.errors import (DependencyFailed, ForgeError, JobCancelled, JobTimeout, NotFound,
                                RuntimeFailure, ValidationError)
from ..contracts.protocols import AdmissionController, EventSink, JobHandler, Store
from ..contracts.registry import REGISTRY, Registry
from ..contracts.types import Event, JobRecord, JobSpec, JobState, new_id, now
from ._lock import RuntimeLock, RuntimeLocked, lock_path_for  # noqa: F401  (RuntimeLocked re-exported)

log = logging.getLogger("forge.runtime")

_FAILED_DEP_STATES = (JobState.FAILED, JobState.CANCELLED)
_MAX_BACKOFF_S = 5.0
_INTERRUPT_GRACE = 2   # extra attempts granted to jobs interrupted by a crash


class JobContextImpl:
    """``JobContext`` handed to handlers. Thread-safe; cancellation is cooperative."""

    def __init__(self, runtime: "Runtime", record: JobRecord) -> None:
        self._rt = runtime
        self.job_id = record.id
        self.attempt = record.attempts
        self._checkpoint = dict(record.checkpoint) if record.checkpoint else None
        self._cancel = threading.Event()
        self.timed_out = False
        self.cancel_reason = ""
        self._last_poll = time.monotonic()

    # cancellation ---------------------------------------------------------
    def _request_cancel(self, reason: str) -> None:
        if not self._cancel.is_set():
            self.cancel_reason = reason
        self._cancel.set()

    def _on_timeout(self) -> None:
        self.timed_out = True
        self._request_cancel("timeout")
        self._rt._emit(Event(kind="job.timeout", job_id=self.job_id, level="warning",
                             data={"attempt": self.attempt}))

    def cancelled(self) -> bool:
        if self._cancel.is_set():
            return True
        # cross-process cancel: another process may have set cancel_requested in the store
        t = time.monotonic()
        if t - self._last_poll >= self._rt._config.poll_interval_s:
            self._last_poll = t
            try:
                if self._rt._store.get_job(self.job_id).cancel_requested:
                    self._request_cancel("cancel")
            except ForgeError:
                pass
        return self._cancel.is_set()

    def raise_if_cancelled(self) -> None:
        if self.cancelled():
            if self.timed_out:
                raise JobTimeout("job %s exceeded its timeout" % self.job_id)
            raise JobCancelled("job %s was cancelled" % self.job_id)

    # progress / checkpoints -------------------------------------------------
    def checkpoint(self, state: Mapping[str, Any]) -> None:
        data = dict(state)
        try:
            json.dumps(data, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValidationError("checkpoint must be JSON-serialisable: %s" % exc) from exc
        self._rt._store.update_job(self.job_id, checkpoint=data)
        self._checkpoint = data
        self._rt._emit(Event(kind="job.checkpoint", job_id=self.job_id,
                             data={"attempt": self.attempt, "keys": sorted(data)[:20]}))

    def last_checkpoint(self) -> Optional[Dict[str, Any]]:
        return dict(self._checkpoint) if self._checkpoint is not None else None

    def progress(self, fraction: float, message: str = "") -> None:
        f = max(0.0, min(1.0, float(fraction)))
        self._rt._store.update_job(self.job_id, progress=f)
        self._rt._emit(Event(kind="job.progress", job_id=self.job_id,
                             data={"progress": f, "message": message}))

    def emit(self, kind: str, data: Optional[Mapping[str, Any]] = None, *, level: str = "info",
             stage: Optional[str] = None) -> None:
        self._rt._emit(Event(kind=kind, job_id=self.job_id, data=dict(data or {}), level=level, stage=stage))


@dataclass
class _Queued:
    priority: int
    seq: int
    not_before: float = 0.0
    denials: int = 0


@dataclass
class _Running:
    ctx: JobContextImpl
    thread: str = ""
    started: float = field(default_factory=time.monotonic)


class Runtime:
    """Executes ``JobSpec``s on a bounded worker pool under admission control."""

    def __init__(self, store: Store, *, admission: Optional[AdmissionController] = None,
                 config: Optional[RuntimeConfig] = None, sink: Optional[EventSink] = None,
                 registry: Optional[Registry] = None, lock_path: Optional[str] = None,
                 use_lock: bool = True) -> None:
        self._store = store
        path = lock_path if lock_path is not None else (lock_path_for(store) if use_lock else None)
        self._lock_file = RuntimeLock(path) if path else None
        self._admission = admission
        self._config = config or RuntimeConfig()
        self._sink = sink
        self._registry = registry if registry is not None else REGISTRY
        self._handlers: Dict[str, JobHandler] = {}
        self._cond = threading.Condition(threading.RLock())
        self._queued: Dict[str, _Queued] = {}
        self._pending: Dict[str, Set[str]] = {}
        self._dependents: Dict[str, Set[str]] = {}
        self._running: Dict[str, _Running] = {}
        self._claimed: Set[str] = set()          # picked by a worker, admission in progress
        self._seq = 0
        self._threads: List[threading.Thread] = []
        self._started = False
        self._stopping = False
        self._recovered = False
        self._last_scan = 0.0

    # =========================================================== public API
    @property
    def started(self) -> bool:
        return self._started

    def register_handler(self, kind: str, handler: JobHandler) -> None:
        if not kind or not callable(handler):
            raise ValidationError("register_handler needs a kind and a callable")
        with self._cond:
            self._handlers[kind] = handler

    def handler_kinds(self) -> List[str]:
        with self._cond:
            local = set(self._handlers)
        return sorted(local | set(self._registry.names("job")))

    @property
    def lock_path(self) -> Optional[str]:
        return str(self._lock_file.path) if self._lock_file is not None else None

    def _acquire_lock(self) -> None:
        """Take ``<home>/runtime.lock`` (file stores only); raises ``RuntimeLocked`` if another
        live runtime holds it, so two processes never recover each other's RUNNING jobs."""
        if self._lock_file is not None:
            self._lock_file.acquire()

    def start(self) -> None:
        with self._cond:
            if self._started:
                return
            self._stopping = False
        self._acquire_lock()
        try:
            if self._config.recover_on_start and not self._recovered:
                self.recover()
        except BaseException:
            if self._lock_file is not None:
                self._lock_file.release()
            raise
        with self._cond:
            self._started = True
            self._threads = []
            for i in range(max(1, int(self._config.workers))):
                th = threading.Thread(target=self._worker, name="forge-worker-%d" % i, daemon=True)
                self._threads.append(th)
                th.start()
            self._cond.notify_all()

    def stop(self, *, wait: bool = True, timeout: float = 30.0) -> None:
        """Stop dispatching. Running jobs finish (``wait``) or are asked to cancel after
        ``timeout``; still-unfinished jobs stay RUNNING in the store and are recovered as
        INTERRUPTED next start. Queued jobs stay QUEUED in the store."""
        with self._cond:
            if not self._started:
                if self._lock_file is not None:
                    self._lock_file.release()   # e.g. taken by a manual recover()
                return
            self._stopping = True
            self._cond.notify_all()
            threads = list(self._threads)
        deadline = time.monotonic() + (timeout if wait else 0.0)
        for th in threads:
            th.join(max(0.0, deadline - time.monotonic()))
        alive = [th for th in threads if th.is_alive()]
        if alive:
            with self._cond:
                for r in self._running.values():
                    r.ctx._request_cancel("shutdown")
            grace = time.monotonic() + (min(2.0, timeout) if wait else 0.0)
            for th in alive:
                th.join(max(0.0, grace - time.monotonic()))
        with self._cond:
            self._threads = [th for th in threads if th.is_alive()]
            self._started = False
            # forget queue/pending indexes: they persist in the store and are reloaded by recover()
            self._queued.clear()
            self._pending.clear()
            self._dependents.clear()
            self._recovered = False
        if self._lock_file is not None:
            self._lock_file.release()

    def submit(self, spec: JobSpec, *, job_id: Optional[str] = None) -> JobRecord:
        return self.submit_many({job_id or new_id("job-"): spec})[0]

    def submit_many(self, specs: Mapping[str, JobSpec]) -> List[JobRecord]:
        """Submit several jobs atomically. ``depends_on`` may name jobs in this batch (by key)
        or existing jobs. Unknown dependencies and cycles raise ``ValidationError``."""
        if not specs:
            return []
        for jid, spec in specs.items():
            self._validate_spec(jid, spec)
        with self._cond:
            states: Dict[str, JobState] = {}
            for jid, spec in specs.items():
                try:
                    self._store.get_job(jid)
                    raise ValidationError("job id %r already exists" % jid)
                except NotFound:
                    pass
                for dep in spec.depends_on:
                    if dep in specs or dep in states:
                        continue
                    try:
                        states[dep] = self._store.get_job(dep).state
                    except NotFound:
                        raise ValidationError("job %r depends on unknown job %r" % (jid, dep),
                                              details={"dependency": dep}) from None
            order = _topo_order(specs)
            records: Dict[str, JobRecord] = {}
            for jid in order:
                spec = specs[jid]
                rec = JobRecord(id=jid, spec=spec, state=JobState.PENDING)
                failed = [d for d in spec.depends_on
                          if (records[d].state if d in records else states[d]) in _FAILED_DEP_STATES]
                unmet = {d for d in spec.depends_on
                         if (records[d].state if d in records else states[d]) is not JobState.SUCCEEDED}
                if failed:
                    rec.state = JobState.FAILED
                    rec.finished_at = now()
                    rec.error = DependencyFailed("dependency %s did not succeed" % failed[0],
                                                 details={"dependency": failed[0]}).to_dict()
                elif not unmet:
                    rec.state = JobState.QUEUED
                self._store.put_job(rec)
                records[jid] = rec
                self._emit_state(rec, None)
                if rec.state is JobState.QUEUED:
                    self._enqueue(jid, spec.priority)
                elif rec.state is JobState.PENDING:
                    self._pending[jid] = set(unmet)
                    for d in unmet:
                        self._dependents.setdefault(d, set()).add(jid)
                else:
                    self._fail_dependents(jid)
            self._cond.notify_all()
            return [records[jid] for jid in specs]

    def cancel(self, job_id: str) -> JobRecord:
        with self._cond:
            rec = self._store.get_job(job_id)
            if rec.state.terminal:
                return rec
            if rec.state is JobState.RUNNING:
                rec = self._store.update_job(job_id, cancel_requested=True)
                running = self._running.get(job_id)
                if running is not None:
                    running.ctx._request_cancel("cancel")
                self._emit(Event(kind="job.cancel_requested", job_id=job_id))
                return rec
            # PENDING / QUEUED / INTERRUPTED (claimed jobs are cancelled when admission returns)
            self._queued.pop(job_id, None)
            self._drop_pending(job_id)
            rec = self._finish(job_id, JobState.CANCELLED,
                               error=JobCancelled("job %s was cancelled" % job_id).to_dict(),
                               cancel_requested=True)
            return rec

    def wait(self, job_id: str, timeout: Optional[float] = None) -> JobRecord:
        """Block until the job is terminal; on timeout return the current (non-terminal) record."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while True:
                rec = self._store.get_job(job_id)
                if rec.state.terminal:
                    return rec
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return rec
                step = self._config.poll_interval_s * 5
                self._cond.wait(step if remaining is None else min(step, remaining))

    def run_until_idle(self, timeout: float = 60.0) -> None:
        if not self._started:
            raise RuntimeFailure("runtime is not started")
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._queued or self._pending or self._running or self._claimed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeFailure("runtime not idle after %.1fs" % timeout,
                                         details=self.stats())
                self._cond.wait(min(remaining, 0.25))

    def stats(self) -> Dict[str, Any]:
        with self._cond:
            return {"started": self._started, "workers": len(self._threads),
                    "queued": len(self._queued), "pending": len(self._pending),
                    "running": sorted(self._running), "claimed": len(self._claimed)}

    def recover(self) -> List[str]:
        """Re-index persisted work after a restart.

        RUNNING jobs (owner process died) → INTERRUPTED → QUEUED (if ``retry_interrupted``)
        keeping their checkpoint, else FAILED. QUEUED/PENDING/INTERRUPTED jobs are re-indexed.
        Returns ids of interrupted jobs that were re-queued.
        """
        requeued: List[str] = []
        self._acquire_lock()
        with self._cond:
            self._recovered = True
            active = self._store.list_jobs(states=[JobState.RUNNING, JobState.INTERRUPTED,
                                                   JobState.QUEUED, JobState.PENDING], limit=100000)
            for rec in sorted(active, key=lambda r: r.created_at):
                jid = rec.id
                if jid in self._running or jid in self._queued or jid in self._pending or jid in self._claimed:
                    continue
                if rec.state in (JobState.RUNNING, JobState.INTERRUPTED):
                    if rec.state is JobState.RUNNING:
                        rec = self._store.update_job(jid, state=JobState.INTERRUPTED)
                        self._emit_state(rec, JobState.RUNNING)
                    if (self._config.retry_interrupted and not rec.cancel_requested
                            and rec.attempts < rec.spec.max_attempts + _INTERRUPT_GRACE):
                        rec = self._store.update_job(jid, state=JobState.QUEUED)
                        self._emit_state(rec, JobState.INTERRUPTED, reason="recovered")
                        self._enqueue(jid, rec.spec.priority)
                        requeued.append(jid)
                    elif rec.cancel_requested:
                        self._finish(jid, JobState.CANCELLED,
                                     error=JobCancelled("cancelled before interruption").to_dict())
                    else:
                        self._finish(jid, JobState.FAILED, error=RuntimeFailure(
                            "job was interrupted (process exited while running) and was not retried",
                            details={"attempts": rec.attempts}).to_dict())
                elif rec.state is JobState.QUEUED:
                    self._enqueue(jid, rec.spec.priority)
                else:  # PENDING
                    self._index_pending(rec)
            self._cond.notify_all()
        if requeued:
            log.info("recovered %d interrupted job(s)", len(requeued))
        return requeued

    # ============================================================ internals
    def _validate_spec(self, jid: str, spec: JobSpec) -> None:
        if not isinstance(spec, JobSpec):
            raise ValidationError("expected JobSpec, got %r" % type(spec).__name__)
        if not jid or not isinstance(jid, str):
            raise ValidationError("job id must be a non-empty string")
        if not spec.kind or not isinstance(spec.kind, str):
            raise ValidationError("JobSpec.kind must be a non-empty string")
        if not isinstance(spec.priority, int):
            raise ValidationError("JobSpec.priority must be an int")
        if spec.max_attempts < 1:
            raise ValidationError("JobSpec.max_attempts must be >= 1")
        if spec.timeout_s is not None and spec.timeout_s <= 0:
            raise ValidationError("JobSpec.timeout_s must be > 0")
        if jid in spec.depends_on:
            raise ValidationError("dependency cycle: job %r depends on itself" % jid)
        try:
            json.dumps(spec.to_dict(), allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValidationError("JobSpec.params must be JSON-serialisable: %s" % exc) from exc

    def _index_pending(self, rec: JobRecord) -> None:
        unmet: Set[str] = set()
        for dep in rec.spec.depends_on:
            try:
                st = self._store.get_job(dep).state
            except NotFound:
                st = JobState.FAILED
            if st in _FAILED_DEP_STATES:
                self._finish(rec.id, JobState.FAILED, error=DependencyFailed(
                    "dependency %s did not succeed" % dep, details={"dependency": dep}).to_dict())
                return
            if st is not JobState.SUCCEEDED:
                unmet.add(dep)
        if not unmet:
            rec = self._store.update_job(rec.id, state=JobState.QUEUED)
            self._emit_state(rec, JobState.PENDING)
            self._enqueue(rec.id, rec.spec.priority)
            return
        self._pending[rec.id] = unmet
        for d in unmet:
            self._dependents.setdefault(d, set()).add(rec.id)

    def _enqueue(self, jid: str, priority: int, delay: float = 0.0, denials: int = 0) -> None:
        self._seq += 1
        self._queued[jid] = _Queued(priority=int(priority), seq=self._seq,
                                    not_before=time.monotonic() + delay, denials=denials)
        self._cond.notify_all()

    def _drop_pending(self, jid: str) -> None:
        deps = self._pending.pop(jid, None) or set()
        for d in deps:
            s = self._dependents.get(d)
            if s:
                s.discard(jid)

    def _pick(self) -> Optional[str]:
        t = time.monotonic()
        best_id, best_key = None, None
        for jid, q in self._queued.items():
            if q.not_before > t:
                continue
            key = (-q.priority, q.seq)
            if best_key is None or key < best_key:
                best_id, best_key = jid, key
        return best_id

    def _next_wake(self) -> float:
        t = time.monotonic()
        waits = [q.not_before - t for q in self._queued.values() if q.not_before > t]
        base = self._config.poll_interval_s * 5
        return max(0.01, min([base] + waits))

    def _scan_external(self) -> None:
        """Index QUEUED/PENDING jobs written to the store by other processes (CLI ``submit``
        while this process owns the runtime). Called with the lock held, throttled."""
        t = time.monotonic()
        if t - self._last_scan < max(0.1, self._config.poll_interval_s * 10):
            return
        self._last_scan = t
        try:
            recs = self._store.list_jobs(states=[JobState.QUEUED, JobState.PENDING], limit=1000)
        except ForgeError:
            return
        for rec in sorted(recs, key=lambda r: r.created_at):
            jid = rec.id
            if jid in self._queued or jid in self._pending or jid in self._running or jid in self._claimed:
                continue
            if rec.state is JobState.QUEUED:
                self._enqueue(jid, rec.spec.priority)
            else:
                self._index_pending(rec)

    def _worker(self) -> None:
        while True:
            with self._cond:
                jid = None
                while not self._stopping:
                    self._scan_external()
                    jid = self._pick()
                    if jid is not None:
                        break
                    self._cond.wait(self._next_wake())
                if self._stopping or jid is None:
                    return
                q = self._queued.pop(jid)
                self._claimed.add(jid)
            try:
                self._dispatch(jid, q)
            except Exception:  # pragma: no cover - defensive: never kill a worker
                log.exception("runtime: unexpected error dispatching %s", jid)
            finally:
                with self._cond:
                    self._claimed.discard(jid)
                    self._cond.notify_all()

    def _dispatch(self, jid: str, q: _Queued) -> None:
        try:
            rec = self._store.get_job(jid)
        except NotFound:
            return
        if rec.state is not JobState.QUEUED:
            return  # cancelled meanwhile
        handler = self._resolve_handler(rec.spec.kind)
        if handler is None:
            with self._cond:
                self._finish(jid, JobState.FAILED, error=NotFound(
                    "no job handler registered for kind %r" % rec.spec.kind,
                    details={"kind": rec.spec.kind, "available": self.handler_kinds()}).to_dict())
            return
        ticket = None
        if self._admission is not None and _needs_admission(rec.spec.resources):
            try:
                decision = self._admission.admit(rec.spec.resources)
            except Exception as exc:
                decision = None
                reason = "admission controller error: %r" % exc
            else:
                reason = decision.reason
            if decision is None or not decision.admitted:
                retry = (decision.retry_after_s if decision is not None else None) or 0.0
                backoff = min(_MAX_BACKOFF_S, max(retry, self._config.poll_interval_s * (2 ** min(q.denials, 5))))
                with self._cond:
                    if self._store.get_job(jid).state is JobState.QUEUED and not self._stopping:
                        self._enqueue(jid, q.priority, delay=backoff, denials=q.denials + 1)
                        if q.denials == 0 or q.denials % 10 == 0:
                            self._emit(Event(kind="job.deferred", job_id=jid, level="info",
                                             data={"reason": reason, "retry_after_s": backoff,
                                                   "denials": q.denials + 1}))
                return
            ticket = decision.ticket
        try:
            self._run(jid, handler, q)
        finally:
            if ticket is not None and self._admission is not None:
                try:
                    self._admission.release(ticket)
                except Exception:  # pragma: no cover
                    log.exception("runtime: admission release failed for %s", jid)

    def _resolve_handler(self, kind: str) -> Optional[JobHandler]:
        with self._cond:
            h = self._handlers.get(kind)
        if h is not None:
            return h
        try:
            return self._registry.get("job", kind)
        except ForgeError:
            return None

    def _run(self, jid: str, handler: JobHandler, q: _Queued) -> None:
        with self._cond:
            rec = self._store.get_job(jid)
            if rec.state is not JobState.QUEUED:
                return
            rec = self._store.update_job(jid, state=JobState.RUNNING, started_at=now(),
                                         attempts=rec.attempts + 1, finished_at=None)
            ctx = JobContextImpl(self, rec)
            if rec.cancel_requested:
                ctx._request_cancel("cancel")
            self._running[jid] = _Running(ctx=ctx, thread=threading.current_thread().name)
            self._emit_state(rec, JobState.QUEUED)
        timer = None
        if rec.spec.timeout_s:
            timer = threading.Timer(rec.spec.timeout_s, ctx._on_timeout)
            timer.daemon = True
            timer.start()
        result: Optional[Dict[str, Any]] = None
        error: Optional[ForgeError] = None
        try:
            out = handler(ctx, rec.spec)
            if out is not None and not isinstance(out, dict):
                out = {"value": out}
            if out is not None:
                json.dumps(out, allow_nan=False)
            result = out
        except ForgeError as exc:
            error = exc
        except (TypeError, ValueError) as exc:
            error = RuntimeFailure("job handler %r failed: %s: %s" % (rec.spec.kind, type(exc).__name__, exc))
        except Exception as exc:
            log.debug("job %s handler raised", jid, exc_info=True)
            error = RuntimeFailure("job handler %r raised %s: %s" % (rec.spec.kind, type(exc).__name__, exc),
                                   details={"exception": type(exc).__name__})
        finally:
            if timer is not None:
                timer.cancel()
        # flags win over a normal return: a timed-out/cancelled job is not "succeeded"
        if ctx.timed_out and not isinstance(error, JobTimeout):
            error = JobTimeout("job %s exceeded timeout of %ss" % (jid, rec.spec.timeout_s),
                               details={"timeout_s": rec.spec.timeout_s})
        elif error is None and ctx._cancel.is_set():
            error = JobCancelled("job %s was cancelled (%s)" % (jid, ctx.cancel_reason or "cancel"))
        elif isinstance(error, JobCancelled) and not ctx._cancel.is_set():
            pass  # handler chose to cancel itself
        with self._cond:
            self._running.pop(jid, None)
            if error is None:
                self._finish(jid, JobState.SUCCEEDED, result=result, progress=1.0)
            elif isinstance(error, JobCancelled):
                if ctx.cancel_reason == "shutdown" and self._stopping:
                    # leave RUNNING-equivalent: mark INTERRUPTED so the next start resumes it
                    r = self._store.update_job(jid, state=JobState.INTERRUPTED, result=result)
                    self._emit_state(r, JobState.RUNNING, reason="shutdown")
                else:
                    self._finish(jid, JobState.CANCELLED, result=result, error=error.to_dict())
            else:
                cur = self._store.get_job(jid)
                if (error.retryable and cur.attempts < cur.spec.max_attempts and not cur.cancel_requested
                        and not self._stopping):
                    r = self._store.update_job(jid, state=JobState.QUEUED, error=error.to_dict())
                    self._emit_state(r, JobState.RUNNING, reason="retry")
                    delay = min(_MAX_BACKOFF_S, 0.05 * (2 ** (cur.attempts - 1)))
                    self._enqueue(jid, cur.spec.priority, delay=delay)
                else:
                    self._finish(jid, JobState.FAILED, result=result, error=error.to_dict())

    def _finish(self, jid: str, state: JobState, **fields: Any) -> JobRecord:
        prev = self._store.get_job(jid).state
        rec = self._store.update_job(jid, state=state, finished_at=now(), **fields)
        self._emit_state(rec, prev)
        if state is JobState.SUCCEEDED:
            for dep in sorted(self._dependents.pop(jid, set())):
                unmet = self._pending.get(dep)
                if unmet is None:
                    continue
                unmet.discard(jid)
                if not unmet:
                    del self._pending[dep]
                    d = self._store.update_job(dep, state=JobState.QUEUED)
                    self._emit_state(d, JobState.PENDING)
                    self._enqueue(dep, d.spec.priority)
        elif state in _FAILED_DEP_STATES:
            self._fail_dependents(jid)
        self._cond.notify_all()
        return rec

    def _fail_dependents(self, jid: str) -> None:
        for dep in sorted(self._dependents.pop(jid, set())):
            if dep not in self._pending:
                continue
            self._drop_pending(dep)
            self._finish(dep, JobState.FAILED, error=DependencyFailed(
                "dependency %s did not succeed" % jid, details={"dependency": jid}).to_dict())

    def _emit_state(self, rec: JobRecord, previous: Optional[JobState], reason: str = "") -> None:
        data: Dict[str, Any] = {"state": rec.state.value, "previous": previous.value if previous else None,
                                "attempt": rec.attempts, "kind": rec.spec.kind}
        if reason:
            data["reason"] = reason
        if rec.error and rec.state in (JobState.FAILED, JobState.CANCELLED, JobState.QUEUED):
            data["error"] = {"code": rec.error.get("code"), "message": rec.error.get("message")}
        level = "error" if rec.state is JobState.FAILED else "info"
        self._emit(Event(kind="job.state", job_id=rec.id, data=data, level=level))

    def _emit(self, event: Event) -> None:
        try:
            self._store.add_event(event)
        except ForgeError:
            log.warning("runtime: could not store event %s", event.kind, exc_info=True)
        if self._sink is not None:
            try:
                self._sink.emit(event)
            except Exception:
                log.warning("runtime: event sink failed", exc_info=True)


def _needs_admission(req: Any) -> bool:
    """A zero request (no memory, no CPU, not exclusive) marks a coordinator job whose own
    stages request admission; the runtime does not admit it again (avoids double counting)."""
    return bool(req.memory_bytes or req.cpu_cores or req.exclusive)


def _topo_order(specs: Mapping[str, JobSpec]) -> List[str]:
    """Order batch jobs so dependencies come first; raise ValidationError on a cycle."""
    order: List[str] = []
    mark: Dict[str, int] = {}

    def visit(n: str, path: List[str]) -> None:
        m = mark.get(n)
        if m == 2:
            return
        if m == 1:
            cyc = path[path.index(n):] + [n]
            raise ValidationError("dependency cycle: %s" % " -> ".join(cyc), details={"cycle": cyc})
        mark[n] = 1
        for d in specs[n].depends_on:
            if d in specs:
                visit(d, path + [n])
        mark[n] = 2
        order.append(n)

    for n in specs:
        visit(n, [])
    return order
