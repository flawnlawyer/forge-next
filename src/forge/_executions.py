"""Which process and job run a benchmark, and which recorded benchmarks were abandoned.

A running benchmark holds an OS lock on ``<home>/running/<owner>.lock``. The OS releases it when the process dies,
so "the record says running, but its lock is free" means that nobody will ever finish it. Process ids are not used:
they are reused by the operating system.
"""
from __future__ import annotations

import logging
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional

from .contracts.errors import StorageError
from .contracts.types import Event, ExperimentRecord, new_id, now
from .runtime import RuntimeLock, RuntimeLocked

log = logging.getLogger("forge.api")

_OWNER = re.compile(r"bench-[0-9a-f-]{1,64}")
_ALL = 100000


def _execution(exp: ExperimentRecord) -> Dict[str, Any]:
    x = exp.config.get("execution")
    return dict(x) if isinstance(x, Mapping) else {}


class Executions:
    def __init__(self, store: Any, runtime: Any) -> None:
        self._store, self._runtime = store, runtime
        # next to the runtime lock; None for in-memory stores, which no other process can see
        self._dir: Optional[Path] = Path(runtime.lock_path).parent / "running" if runtime.lock_path else None

    # ------------------------------------------------------------- queries
    def _experiments(self, **want: str) -> List[ExperimentRecord]:
        """Experiments by ``status`` or ``job_id``, oldest first."""
        try:
            found = self._store.list_experiments(limit=_ALL, **want)
        except TypeError:                         # a custom store without these filters
            found = [x for x in self._store.list_experiments(limit=_ALL)
                     if want.get("status", x.status) == x.status
                     and want.get("job_id") in (None, _execution(x).get("job_id"))]
        return sorted(found, key=lambda x: x.created_at)

    # ------------------------------------------------------------- running
    @contextmanager
    def running(self, job_id: Optional[str], attempt: Optional[int]) -> Iterator[Dict[str, Any]]:
        """Hold the lock of a new benchmark; yields what its record must say about this execution."""
        owner = lock = None
        if self._dir is not None:
            owner = new_id("bench-")
            lock = RuntimeLock(str(self._dir / (owner + ".lock")))
            try:
                lock.acquire()
            except OSError as exc:
                raise StorageError("cannot create the lock file of the benchmark: %s" % exc) from exc
        try:
            earlier = self._experiments(job_id=job_id) if job_id else []
            yield {"job_id": job_id, "attempt": attempt, "owner": owner,
                   "earlier_experiments": [{"id": x.id, "status": x.status} for x in earlier]}
        finally:
            if lock is not None:
                self._remove(lock)

    @staticmethod
    def _remove(lock: RuntimeLock) -> None:
        lock.release()
        try:
            lock.path.unlink(missing_ok=True)
        except OSError:
            log.warning("could not delete %s", lock.path)

    # ----------------------------------------------------------- abandoned
    def mark_abandoned(self) -> List[str]:
        """Set experiments whose process is gone to ``interrupted``. The caller holds the runtime lock.

        Rows, journal and results file are not touched. Never raises: a benchmark record that cannot be updated
        must not keep the runtime from starting.
        """
        marked: List[str] = []
        try:
            records = self._experiments(status="running")
            jobs = self._jobs_from_events() if any(not _execution(x) for x in records) else {}
        except Exception:
            log.warning("could not look for abandoned benchmarks", exc_info=True)
            return marked
        for exp in records:
            try:
                if self._mark(exp, jobs.get(exp.id)):
                    marked.append(exp.id)
            except Exception:
                log.warning("could not mark experiment %s as interrupted", exp.id, exc_info=True)
        return marked

    def _jobs_from_events(self) -> Dict[str, str]:
        """Records made before ``config.execution`` existed: the stored start event names the job."""
        return {str(ev.data.get("experiment_id")): ev.job_id
                for ev in self._store.list_events(kinds=["benchmark.start"], limit=_ALL) if ev.job_id}

    def _mark(self, exp: ExperimentRecord, job_from_event: Optional[str]) -> bool:
        execution = _execution(exp)
        owner = execution.get("owner")
        if owner is None:
            # Jobs run only in the process that holds the runtime lock, and that is this one now. Without a job
            # nothing shows whether the process that ran it still exists, so such a record is left as it is.
            job_id = execution.get("job_id") or job_from_event
            if not job_id or job_id in self._runtime.stats()["running"]:
                return False
            if not execution:
                execution = {"job_id": job_id, "attempt": None, "owner": None, "earlier_experiments": [],
                             "source": "the stored start event; the record had no execution data"}
            return self._write(exp.id, execution)
        if self._dir is None or not isinstance(owner, str) or not _OWNER.fullmatch(owner):
            return False
        path = self._dir / (owner + ".lock")
        if not path.exists():                     # removed only by its own process, or by an earlier recovery
            return self._write(exp.id, execution)
        lock = RuntimeLock(str(path))
        try:
            lock.acquire()
        except RuntimeLocked:
            return False                          # alive
        try:
            done = self._write(exp.id, execution)
        except BaseException:
            lock.release()                        # keep the file, so that the next recovery sees the same
            raise
        self._remove(lock)
        return done

    def _write(self, exp_id: str, execution: Dict[str, Any]) -> bool:
        exp = self._store.get_experiment(exp_id)  # again: it may have finished before its lock was free
        if exp.status != "running":
            return False
        n = len(self._store.list_trials(exp_id))
        exp.status = "interrupted"
        exp.config["execution"] = dict(execution, interrupted={"found_at": now(), "trials_stored": n})
        exp.limitations.append("Interrupted: the process ended before the benchmark did. The %d finished trial(s) are kept; "
                               "no averages were computed. The time of the interruption is not known." % n)
        self._store.put_experiment(exp)
        log.warning("experiment %s was abandoned by its process and is now marked interrupted", exp_id)
        try:
            self._store.add_event(Event(kind="benchmark.interrupted", job_id=execution.get("job_id"), level="warning",
                                        data={"experiment_id": exp_id, "trials_stored": n}))
        except Exception:
            log.warning("could not store the event for experiment %s", exp_id, exc_info=True)
        return True
