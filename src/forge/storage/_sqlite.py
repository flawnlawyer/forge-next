"""SQLite implementation of the ``Store`` protocol.

One connection guarded by an ``RLock`` (``check_same_thread=False``): SQLite serialises
writers anyway and FORGE's write rate is low, so a single locked connection is simpler
and safer than a per-thread pool. File databases use WAL so readers in other processes
(the CLI while a dashboard runs) are not blocked by the writer.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

from ..contracts.errors import NotFound, StorageError, ValidationError
from ..contracts.types import (ArtifactRef, Event, ExperimentRecord, JobRecord, JobState, ModelInfo,
                               PipelineRun, ResourceSnapshot, TrialRecord)
from ._schema import MIGRATIONS, SCHEMA_VERSION

_JOB_FIELDS = {"state", "attempts", "started_at", "finished_at", "result", "error", "checkpoint",
               "progress", "cancel_requested", "spec", "created_at"}


def _dumps(obj: Any) -> str:
    try:
        return json.dumps(obj, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValidationError("value is not JSON-serialisable: %s" % exc) from exc


def _loads(text: str) -> Any:
    return json.loads(text)


class SQLiteStore:
    """Thread-safe SQLite store. ``path`` may be ``":memory:"``."""

    def __init__(self, path: str, *, timeout_s: float = 10.0) -> None:
        self.path = str(path)
        self._lock = threading.RLock()
        self._closed = False
        try:
            if self.path != ":memory:" and not self.path.startswith("file:"):
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(self.path, timeout=timeout_s, check_same_thread=False,
                                         isolation_level=None)  # autocommit; explicit BEGIN below
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=%d" % int(timeout_s * 1000))
            if self.path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA synchronous=NORMAL")
            self._migrate()
        except sqlite3.Error as exc:
            raise StorageError("cannot open store %r: %s" % (self.path, exc)) from exc

    # ------------------------------------------------------------ internals
    def _migrate(self) -> None:
        with self._lock:
            c = self._conn
            c.execute("CREATE TABLE IF NOT EXISTS schema_version ("
                      "version INTEGER PRIMARY KEY, description TEXT, applied_at REAL NOT NULL)")
            row = c.execute("SELECT MAX(version) FROM schema_version").fetchone()
            current = row[0] or 0
            if current > SCHEMA_VERSION:
                raise StorageError("database schema v%d is newer than this FORGE (v%d)"
                                   % (current, SCHEMA_VERSION))
            for version, desc, statements in MIGRATIONS:
                if version <= current:
                    continue
                c.execute("BEGIN IMMEDIATE")
                try:
                    if c.execute("SELECT 1 FROM schema_version WHERE version=?", (version,)).fetchone():
                        c.execute("COMMIT")       # another process migrated while this one waited for the lock
                        continue
                    for sql in statements:
                        c.execute(sql)
                    c.execute("INSERT INTO schema_version(version, description, applied_at) VALUES (?,?,?)",
                              (version, desc, time.time()))
                    c.execute("COMMIT")
                except BaseException:
                    c.execute("ROLLBACK")
                    raise

    def _exec(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        if self._closed:
            raise StorageError("store is closed")
        try:
            return self._conn.execute(sql, tuple(params))
        except sqlite3.Error as exc:
            raise StorageError("sqlite error: %s" % exc) from exc

    def _query(self, sql: str, params: Iterable[Any] = ()) -> List[sqlite3.Row]:
        with self._lock:
            return self._exec(sql, params).fetchall()

    def schema_version(self) -> int:
        with self._lock:
            return int(self._exec("SELECT MAX(version) FROM schema_version").fetchone()[0] or 0)

    # ------------------------------------------------------------------ jobs
    def put_job(self, job: JobRecord) -> None:
        data = _dumps(job.to_dict())
        with self._lock:
            self._exec("INSERT INTO jobs(id, kind, state, priority, created_at, updated_at, data) "
                       "VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET kind=excluded.kind, "
                       "state=excluded.state, priority=excluded.priority, updated_at=excluded.updated_at, "
                       "data=excluded.data",
                       (job.id, job.spec.kind, JobState(job.state).value, int(job.spec.priority),
                        float(job.created_at), time.time(), data))

    def get_job(self, job_id: str) -> JobRecord:
        rows = self._query("SELECT data FROM jobs WHERE id=?", (job_id,))
        if not rows:
            raise NotFound("job %r not found" % job_id)
        return JobRecord.from_dict(_loads(rows[0]["data"]))

    def list_jobs(self, *, states: Optional[Iterable[JobState]] = None, limit: int = 100,
                  offset: int = 0, kind: Optional[str] = None) -> List[JobRecord]:
        sql = "SELECT data FROM jobs"
        where, params = [], []  # type: List[str], List[Any]
        if states is not None:
            st = [JobState(s).value for s in states]
            if not st:
                return []
            where.append("state IN (%s)" % ",".join("?" * len(st)))
            params.extend(st)
        if kind:
            where.append("kind=?")
            params.append(kind)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"
        params.extend([int(limit), int(offset)])
        return [JobRecord.from_dict(_loads(r["data"])) for r in self._query(sql, params)]

    def update_job(self, job_id: str, **fields: Any) -> JobRecord:
        unknown = set(fields) - _JOB_FIELDS
        if unknown:
            raise ValidationError("unknown job fields: %s" % sorted(unknown))
        if "state" in fields:
            try:
                fields["state"] = JobState(fields["state"])
            except ValueError:
                raise ValidationError("unknown job state %r" % (fields["state"],)) from None
        with self._lock:
            # BEGIN IMMEDIATE takes SQLite's write lock: the read-modify-write is atomic across
            # processes too (e.g. a CLI cancel racing the worker process).
            self._exec("BEGIN IMMEDIATE")
            try:
                job = self.get_job(job_id)
                new_state = fields.get("state")
                if job.state.terminal and new_state is not None and new_state is not job.state:
                    raise ValidationError("job %s is already %s; cannot move it to %s"
                                          % (job_id, job.state.value, new_state.value),
                                          details={"state": job.state.value})
                for k, v in fields.items():
                    setattr(job, k, v)
                self.put_job(job)
                if "checkpoint" in fields and fields["checkpoint"] is not None:
                    self._exec("INSERT INTO job_checkpoints(job_id, attempt, created_at, data) VALUES (?,?,?,?)",
                               (job_id, job.attempts, time.time(), _dumps(fields["checkpoint"])))
                self._exec("COMMIT")
            except BaseException:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            return job

    def list_checkpoints(self, job_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        """Checkpoint history of a job (newest first): ``{"attempt", "created_at", "state"}``."""
        rows = self._query("SELECT attempt, created_at, data FROM job_checkpoints WHERE job_id=? "
                           "ORDER BY id DESC LIMIT ?", (job_id, int(limit)))
        return [{"attempt": r["attempt"], "created_at": r["created_at"], "state": _loads(r["data"])}
                for r in rows]

    # ---------------------------------------------------------------- events
    def add_event(self, event: Event) -> int:
        d = event.to_dict()
        d.pop("id", None)
        with self._lock:
            cur = self._exec("INSERT INTO events(kind, job_id, run_id, stage, level, timestamp, data) "
                             "VALUES (?,?,?,?,?,?,?)",
                             (event.kind, event.job_id, event.run_id, event.stage, event.level,
                              float(event.timestamp), _dumps(d)))
            event.id = int(cur.lastrowid)
            return event.id

    def list_events(self, *, job_id: Optional[str] = None, run_id: Optional[str] = None,
                    since_id: int = 0, kinds: Optional[Iterable[str]] = None,
                    limit: int = 500, since: Optional[float] = None) -> List[Event]:
        where, params = ["id > ?"], [int(since_id)]  # type: List[str], List[Any]
        if job_id:
            where.append("job_id=?")
            params.append(job_id)
        if run_id:
            where.append("run_id=?")
            params.append(run_id)
        if since is not None:
            where.append("timestamp >= ?")
            params.append(float(since))
        if kinds is not None:
            ks = list(kinds)
            if not ks:
                return []
            where.append("kind IN (%s)" % ",".join("?" * len(ks)))
            params.extend(ks)
        sql = "SELECT id, data FROM events WHERE %s ORDER BY id ASC LIMIT ?" % " AND ".join(where)
        params.append(int(limit))
        out = []
        for r in self._query(sql, params):
            ev = Event.from_dict(_loads(r["data"]))
            ev.id = int(r["id"])
            out.append(ev)
        return out

    def last_event_id(self) -> int:
        return int(self._query("SELECT COALESCE(MAX(id), 0) FROM events")[0][0])

    # ------------------------------------------------------------------ runs
    def put_run(self, run: PipelineRun) -> None:
        best = run.best
        with self._lock:
            self._exec("INSERT OR REPLACE INTO runs(id, task_id, job_id, strategy, started_at, finished_at, "
                       "best_reward, data) VALUES (?,?,?,?,?,?,?,?)",
                       (run.id, run.task.id, run.job_id, run.strategy, float(run.started_at),
                        run.finished_at, best.reward if best else None, _dumps(run.to_dict())))

    def get_run(self, run_id: str) -> PipelineRun:
        rows = self._query("SELECT data FROM runs WHERE id=?", (run_id,))
        if not rows:
            raise NotFound("run %r not found" % run_id)
        return PipelineRun.from_dict(_loads(rows[0]["data"]))

    def list_runs(self, *, task_id: Optional[str] = None, limit: int = 100,
                  job_id: Optional[str] = None) -> List[PipelineRun]:
        where, params = [], []  # type: List[str], List[Any]
        if task_id:
            where.append("task_id=?")
            params.append(task_id)
        if job_id:
            where.append("job_id=?")
            params.append(job_id)
        sql = "SELECT data FROM runs"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY started_at DESC, id DESC LIMIT ?"
        params.append(int(limit))
        return [PipelineRun.from_dict(_loads(r["data"])) for r in self._query(sql, params)]

    # ----------------------------------------------------------- experiments
    def put_experiment(self, exp: ExperimentRecord) -> None:
        execution = exp.config.get("execution")
        job_id = execution.get("job_id") if isinstance(execution, dict) else None
        with self._lock:
            self._exec("INSERT OR REPLACE INTO experiments(id, name, kind, status, created_at, data, job_id) "
                       "VALUES (?,?,?,?,?,?,?)",
                       (exp.id, exp.name, exp.kind, exp.status, float(exp.created_at), _dumps(exp.to_dict()),
                        job_id if isinstance(job_id, str) else None))

    def get_experiment(self, exp_id: str) -> ExperimentRecord:
        rows = self._query("SELECT data FROM experiments WHERE id=?", (exp_id,))
        if not rows:
            raise NotFound("experiment %r not found" % exp_id)
        return ExperimentRecord.from_dict(_loads(rows[0]["data"]))

    def list_experiments(self, limit: int = 100, *, status: Optional[str] = None,
                         job_id: Optional[str] = None) -> List[ExperimentRecord]:
        where = [(c, v) for c, v in (("status=?", status), ("job_id=?", job_id)) if v is not None]
        rows = self._query("SELECT data FROM experiments%s ORDER BY created_at DESC, id DESC LIMIT ?"
                           % (" WHERE " + " AND ".join(c for c, _ in where) if where else ""),
                           [v for _, v in where] + [int(limit)])
        return [ExperimentRecord.from_dict(_loads(r["data"])) for r in rows]

    def add_trial(self, trial: TrialRecord) -> int:
        d = trial.to_dict()
        d.pop("id", None)
        with self._lock:
            cur = self._exec("INSERT INTO trials(experiment_id, task_id, repetition, timestamp, data) "
                             "VALUES (?,?,?,?,?)",
                             (trial.experiment_id, trial.task_id, int(trial.repetition),
                              float(trial.timestamp), _dumps(d)))
            trial.id = int(cur.lastrowid)
            return trial.id

    def list_trials(self, experiment_id: str) -> List[TrialRecord]:
        rows = self._query("SELECT id, data FROM trials WHERE experiment_id=? ORDER BY id ASC",
                           (experiment_id,))
        out = []
        for r in rows:
            t = TrialRecord.from_dict(_loads(r["data"]))
            t.id = int(r["id"])
            out.append(t)
        return out

    # ------------------------------------------------------------- artifacts
    def put_artifact(self, ref: ArtifactRef) -> None:
        """Index ``ref`` (one row per content, the last one wins) and add it to the uses of that content."""
        data = _dumps(ref.to_dict())
        with self._lock:
            self._exec("BEGIN IMMEDIATE")
            try:
                self._exec("INSERT OR REPLACE INTO artifacts(id, kind, mime, size, created_at, data) "
                           "VALUES (?,?,?,?,?,?)",
                           (ref.id, ref.kind, ref.mime, int(ref.size), float(ref.created_at), data))
                self._exec("INSERT INTO artifact_uses(artifact_id, used_at, data) VALUES (?,?,?)",
                           (ref.id, time.time(), data))
                self._exec("COMMIT")
            except BaseException:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def list_artifact_uses(self, artifact_id: str) -> List[Dict[str, Any]]:
        """Every recorded use, oldest first: ``{"used_at", "kind", "mime", "meta"}``. ``used_at`` is None for the
        one use that a database from before schema version 3 still knew about."""
        out = []
        for r in self._query("SELECT used_at, data FROM artifact_uses WHERE artifact_id=? ORDER BY id ASC", (artifact_id,)):
            ref = ArtifactRef.from_dict(_loads(r["data"]))
            out.append({"used_at": r["used_at"], "kind": ref.kind, "mime": ref.mime, "meta": ref.meta})
        return out

    def get_artifact(self, artifact_id: str) -> ArtifactRef:
        rows = self._query("SELECT data FROM artifacts WHERE id=?", (artifact_id,))
        if not rows:
            raise NotFound("artifact %r not found" % artifact_id)
        return ArtifactRef.from_dict(_loads(rows[0]["data"]))

    # ---------------------------------------------------------------- models
    def put_model(self, info: ModelInfo) -> None:
        with self._lock:
            self._exec("INSERT OR REPLACE INTO models(provider, name, updated_at, data) VALUES (?,?,?,?)",
                       (info.provider, info.name, time.time(), _dumps(info.to_dict())))

    def list_models(self) -> List[ModelInfo]:
        rows = self._query("SELECT data FROM models ORDER BY provider, name")
        return [ModelInfo.from_dict(_loads(r["data"])) for r in rows]

    # -------------------------------------------------------- config history
    def add_config_snapshot(self, config: Mapping[str, Any], note: str = "") -> int:
        data = _dumps(dict(config))
        digest = hashlib.sha256(data.encode("utf-8")).hexdigest()
        with self._lock:
            cur = self._exec("INSERT INTO config_snapshots(created_at, note, digest, data) VALUES (?,?,?,?)",
                             (time.time(), note, digest, data))
            return int(cur.lastrowid)

    def list_config_snapshots(self, limit: int = 20) -> List[Dict[str, Any]]:
        rows = self._query("SELECT id, created_at, note, digest, data FROM config_snapshots "
                           "ORDER BY id DESC LIMIT ?", (int(limit),))
        return [{"id": r["id"], "created_at": r["created_at"], "note": r["note"], "digest": r["digest"],
                 "config": _loads(r["data"])} for r in rows]

    # -------------------------------------------------------- resource samples
    def add_resource_sample(self, snap: ResourceSnapshot) -> None:
        with self._lock:
            self._exec("INSERT INTO resource_samples(timestamp, data) VALUES (?,?)",
                       (float(snap.timestamp), _dumps(snap.to_dict())))

    def list_resource_samples(self, *, since: float = 0.0, limit: int = 1000) -> List[ResourceSnapshot]:
        # newest `limit` samples after `since`, returned oldest-first (chart order)
        rows = self._query("SELECT data FROM (SELECT id, data FROM resource_samples WHERE timestamp >= ? "
                           "ORDER BY timestamp DESC, id DESC LIMIT ?) ORDER BY id ASC",
                           (float(since), int(limit)))
        return [ResourceSnapshot.from_dict(_loads(r["data"])) for r in rows]

    # ------------------------------------------------------------ retention
    def prune(self, older_than: float, *, events: bool = True, samples: bool = True) -> Dict[str, int]:
        """Delete resource samples / events with timestamp < ``older_than`` (POSIX seconds)."""
        out = {"events": 0, "resource_samples": 0}
        with self._lock:
            if samples:
                out["resource_samples"] = self._exec("DELETE FROM resource_samples WHERE timestamp < ?",
                                                     (float(older_than),)).rowcount
            if events:
                out["events"] = self._exec("DELETE FROM events WHERE timestamp < ?",
                                           (float(older_than),)).rowcount
        return out

    def counts(self) -> Dict[str, int]:
        tables = ("jobs", "events", "runs", "experiments", "trials", "artifacts", "models",
                  "config_snapshots", "resource_samples")
        with self._lock:
            return {t: int(self._exec("SELECT COUNT(*) FROM %s" % t).fetchone()[0]) for t in tables}

    # ------------------------------------------------------------ lifecycle
    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._conn.close()
            except sqlite3.Error:  # pragma: no cover
                pass

    def __enter__(self) -> "SQLiteStore":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def __repr__(self) -> str:
        return "SQLiteStore(%r)" % self.path
