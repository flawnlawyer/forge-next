# forge.runtime (A1 Core)

## Purpose
Runs `JobSpec`s: priority queue, dependency DAG, admission control, worker pool, cooperative
cancellation and timeouts, retries, checkpoints, events, crash recovery.

## Public API
```python
from forge.runtime import Runtime, JobContextImpl
Runtime(store, *, admission=None, config: RuntimeConfig | None = None, sink=None, registry=None)
  register_handler(kind, handler); handler_kinds()
  start(); stop(*, wait=True, timeout=30.0)
  submit(spec, *, job_id=None) -> JobRecord
  submit_many({job_id: spec}) -> list[JobRecord]   # batch with intra-batch deps; cycle detection
  cancel(job_id) -> JobRecord; wait(job_id, timeout=None) -> JobRecord
  run_until_idle(timeout=60.0); recover() -> list[str]; stats() -> dict
```
`registry` (default: the global `REGISTRY`) was added so tests can isolate `job` handlers.

## Semantics
- **Order:** highest `priority` runs first, FIFO within a priority. Workers = `config.workers`.
- **DAG:** dependencies must already exist (otherwise `ValidationError`). If a dependency ends
  FAILED or CANCELLED, the job becomes FAILED with `dependency_failed`. This applies transitively
  and also to jobs submitted later. A cycle can only be expressed through `submit_many` or an
  explicit self-referencing `job_id`. Both raise `ValidationError` and persist nothing.
- **Admission:** `admission.admit(spec.resources)` runs before a job starts. If it is denied, the
  job is re-queued with backoff `max(retry_after_s, poll_interval·2^denials)`, capped at 5 s. A
  `job.deferred` event is emitted on the first denial and on every 10th. The ticket is released
  in `finally`. A **zero** `ResourceRequest` (memory 0, cpu 0, not exclusive) skips runtime
  admission. `pipeline.run` and `benchmark.run` use it: they are coordinator jobs whose stages
  request admission themselves, so this avoids double counting and deadlock.
- **Cancel:** PENDING, QUEUED and INTERRUPTED jobs become CANCELLED immediately. For a RUNNING
  job the runtime sets `cancel_requested=True` in the store and sets the context flag. `ctx.cancelled()`
  also polls the store (throttled to `poll_interval_s`), so another process (CLI, dashboard) can
  cancel. A handler that returns after cancellation still ends CANCELLED, and its result is kept.
- **Timeout:** `timeout_s` sets the cancel flag (cooperative), and the job ends with `job_timeout`.
  That error is retryable per the contracts, so it is retried if `max_attempts` allows.
- **Retries:** if the error is a `ForgeError` with `retryable` set and `attempts < max_attempts`,
  the job is re-queued with backoff `0.05·2^(attempt-1)` s. Non-Forge exceptions are wrapped in
  `RuntimeFailure`, which is not retryable.
- **Checkpoints:** `ctx.checkpoint(dict)` validates the dict as JSON, then stores it on the job
  and in the checkpoint history. `ctx.last_checkpoint()` returns it on the next attempt and after
  recovery.
- **Events:** every transition emits `job.state` `{state, previous, attempt, kind, reason?, error?}`.
  The runtime also emits `job.progress`, `job.checkpoint`, `job.timeout`, `job.deferred` and
  `job.cancel_requested`, plus whatever handlers send with `ctx.emit(...)`. All events are stored
  with `store.add_event` and forwarded to `sink`.
- **Recovery** (in `start()` when `recover_on_start` is set): a RUNNING job becomes INTERRUPTED,
  then QUEUED with its checkpoint if `retry_interrupted` is set, otherwise FAILED. A crash grants
  up to 2 extra attempts beyond `max_attempts`. QUEUED and PENDING jobs are re-indexed. If `stop()`
  has to abandon a running job, it marks the job INTERRUPTED.
- **Unknown handler:** the job becomes FAILED with `not_found` and the list of available kinds.
- `wait(timeout)` returns the current record on timeout, which may be non-terminal. It never
  raises for a timeout.

## Limitations
- **Per-home runtime lock.** A Runtime on a file DB takes `<home>/runtime.lock` when it starts
  or recovers: `msvcrt.locking` on Windows (on a byte far past the text), `fcntl.flock` on POSIX.
  The file holds `{pid, started_at, host}` for diagnostics. The lock is released on `stop()`, and
  the OS releases it if the process dies, so stale locks cannot occur. If another live runtime
  holds the lock, `start()` and `recover()` raise `RuntimeLocked` (a `RuntimeFailure`, code
  `runtime_error`) naming the holder, and RUNNING jobs are left alone. In-memory stores take no
  lock. `Runtime(..., lock_path=None, use_lock=True)` can override the default.
- **Jobs submitted by other processes:** the runtime that holds the lock rescans the store for
  QUEUED/PENDING jobs it has not indexed, throttled to `max(0.1 s, 10·poll_interval_s)`, so jobs
  submitted with `forge submit` while a worker or dashboard runs get executed.
- Cancellation and timeouts are cooperative. A handler that never checks `ctx.cancelled()` runs to
  completion. Sandbox and model calls enforce their own hard limits in their modules.
- The event sink is called while the runtime lock is held. Sinks must be fast and must not call
  back into the runtime.

## Tests
`py -3.13 -m pytest tests/runtime -q` → `23 passed`. Covered: priority, DAG, cycles, dependency
failure, cancel of queued, running and cross-process jobs, timeout, retry with checkpoint,
non-retryable errors, admission denial followed by success with ticket release, crash recovery
from a pre-seeded store, events, stop/restart. The 4 lock tests cover: a second Runtime on the same DB is refused, the lock is released after stop, a subprocess holding the lock blocks recovery until it is killed, and Forge client mode with CLI `worker` exiting 8. The suite was run 5 times with no flakes.

## Contract change requests
- Consider documenting the zero-`ResourceRequest` coordinator convention (not admitted by the
  runtime) in the contracts. Today it exists only in the runtime.
