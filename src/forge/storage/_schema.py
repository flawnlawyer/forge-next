"""Versioned SQLite schema. Each migration is applied once, in order, inside a transaction.

Never edit a released migration; append a new one.
"""
from __future__ import annotations

from typing import List, Tuple

MIGRATIONS: List[Tuple[int, str, List[str]]] = [
    (1, "initial schema", [
        """CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            state TEXT NOT NULL,
            priority INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            data TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS ix_jobs_state ON jobs(state, created_at)",
        "CREATE INDEX IF NOT EXISTS ix_jobs_created ON jobs(created_at)",
        """CREATE TABLE IF NOT EXISTS job_checkpoints (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL,
            attempt INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            data TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS ix_ckpt_job ON job_checkpoints(job_id, id)",
        """CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            job_id TEXT,
            run_id TEXT,
            stage TEXT,
            level TEXT NOT NULL DEFAULT 'info',
            timestamp REAL NOT NULL,
            data TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS ix_events_job ON events(job_id, id)",
        "CREATE INDEX IF NOT EXISTS ix_events_run ON events(run_id, id)",
        "CREATE INDEX IF NOT EXISTS ix_events_ts ON events(timestamp)",
        """CREATE TABLE IF NOT EXISTS runs (
            id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            job_id TEXT,
            strategy TEXT,
            started_at REAL NOT NULL,
            finished_at REAL,
            best_reward REAL,
            data TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS ix_runs_task ON runs(task_id, started_at)",
        "CREATE INDEX IF NOT EXISTS ix_runs_started ON runs(started_at)",
        """CREATE TABLE IF NOT EXISTS experiments (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            kind TEXT,
            status TEXT,
            created_at REAL NOT NULL,
            data TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS ix_exp_created ON experiments(created_at)",
        """CREATE TABLE IF NOT EXISTS trials (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            experiment_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            repetition INTEGER NOT NULL DEFAULT 0,
            timestamp REAL NOT NULL,
            data TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS ix_trials_exp ON trials(experiment_id, id)",
        """CREATE TABLE IF NOT EXISTS artifacts (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            mime TEXT,
            size INTEGER,
            created_at REAL NOT NULL,
            data TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS models (
            provider TEXT NOT NULL,
            name TEXT NOT NULL,
            updated_at REAL NOT NULL,
            data TEXT NOT NULL,
            PRIMARY KEY (provider, name)
        )""",
        """CREATE TABLE IF NOT EXISTS config_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at REAL NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            digest TEXT NOT NULL,
            data TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS resource_samples (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp REAL NOT NULL,
            data TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS ix_samples_ts ON resource_samples(timestamp)",
    ]),
    (2, "experiments: job id", [
        "ALTER TABLE experiments ADD COLUMN job_id TEXT",      # from config.execution.job_id; NULL for older records
        "CREATE INDEX IF NOT EXISTS ix_exp_job ON experiments(job_id)",
        "CREATE INDEX IF NOT EXISTS ix_exp_status ON experiments(status)",
    ]),
    (3, "artifacts: every use of a content", [
        # `artifacts` has one row per content, so equal content from a second use replaced the first one's metadata.
        """CREATE TABLE IF NOT EXISTS artifact_uses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            artifact_id TEXT NOT NULL,
            used_at REAL,
            data TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS ix_artifact_uses ON artifact_uses(artifact_id, id)",
        # The surviving metadata is from the last use, while created_at is from the first: the time is not known.
        "INSERT INTO artifact_uses(artifact_id, used_at, data) SELECT id, NULL, data FROM artifacts",
    ]),
]

SCHEMA_VERSION = MIGRATIONS[-1][0]
