# forge.storage (A1 Core)

## Purpose
Persistent state for FORGE: jobs (+ checkpoint history), events, pipeline runs, experiments and
trials, artifact index, model cache, config snapshots, resource telemetry samples.

## Public API
```python
from forge.storage import SQLiteStore, open_store, SCHEMA_VERSION, store_path
SQLiteStore(path: str, *, timeout_s=10.0)     # implements forge.contracts.protocols.Store; ":memory:" ok
open_store(config: ForgeConfig) -> SQLiteStore # <home>/<storage.db_name>, creates directories
```
Extras beyond the `Store` protocol (all optional for other modules):
`schema_version()`, `list_checkpoints(job_id)`, `last_event_id()`, `prune(older_than, *, events=True, samples=True)`,
`counts()`, `list_jobs(..., kind=)`, `list_events(..., since=)`, `list_runs(..., job_id=)`, context manager.

## Design
- One `sqlite3` connection, `check_same_thread=False`, guarded by an `RLock`; autocommit mode,
  explicit `BEGIN IMMEDIATE` for migrations. File DBs use `journal_mode=WAL`, `synchronous=NORMAL`,
  `busy_timeout`, so a CLI process can read while a dashboard/worker process writes.
- Records stored as JSON (`to_dict`/`from_dict` from contracts) plus indexed scalar columns used
  for filtering/ordering (state, created_at, task_id, job_id, timestamp…).
- Versioned migrations in `_schema.py` (`schema_version` table, each applied once in a transaction).
  Opening a DB with a newer schema raises `StorageError`. Never edit a released migration.
- `update_job(checkpoint=...)` also appends to `job_checkpoints` (recovery metadata/history).
- `list_resource_samples` returns the newest `limit` samples after `since`, oldest first (chart order).
- `update_job` runs inside `BEGIN IMMEDIATE`, so the read-modify-write is atomic across processes.
  An unknown state raises `ValidationError`. Moving a terminal job (succeeded/failed/cancelled) to
  a different state raises `ValidationError`, so a late writer cannot overwrite it (fix for E2).
- Non-JSON-serialisable values raise `ValidationError`; SQLite failures raise `StorageError`;
  missing records raise `NotFound`.

- Schema version 2 adds `experiments.job_id` (from `config.execution.job_id`, NULL for older records) and
  `list_experiments(status=, job_id=)`. A migration checks its version again under the write lock, so processes that
  open an old database at the same time apply it once.
- Schema version 3 adds `artifact_uses`: `put_artifact` replaces the index row and appends a use in one transaction, and
  `list_artifact_uses(id)` returns them. Existing artifacts start with their last known use, without a time.
- An older FORGE refuses to open a migrated database.

## Limitations
- Single-writer-at-a-time (SQLite). Fine for FORGE's write rate; not a server database.
- `prune` is explicit; the `Forge` facade calls it periodically for telemetry retention
  (`resources.history_retention_s`). Job/run/experiment records are never pruned automatically.

## Tests
`py -3.13 -m pytest tests/storage -q` → `20 passed` (CRUD for every table, memory + file,
6 concurrent writer threads, migration idempotence, reopen-from-disk, newer-schema rejection, prune).

## Contract change requests
None required. Suggest (optional) adding `prune(older_than)` and `list_checkpoints` to the `Store`
protocol so other stores can offer retention/recovery metadata.
