# FORGE core: config + API facade (A1 Core)

## forge.config
```python
load_config(path=None, *, env=None, overrides=None) -> ForgeConfig
validate_config(cfg) -> list[str]            # raises ConfigError; returns warnings
default_home(env=None) -> Path               # FORGE_HOME | %LOCALAPPDATA%\forge | $XDG_DATA_HOME/forge | ~/.local/share/forge
resolve_home(cfg) -> Path; default_config_path(env=None) -> Path   # FORGE_CONFIG | <home>/forge.toml
explicit_keys(cfg) -> list[str] | None; explicit_budget_keys(cfg) -> list[str] | None
dump_toml(cfg, *, comment_default_budget=False) -> str; redact(cfg_or_dict) -> dict; apply_overrides(cfg, mapping)
```
- Precedence: defaults < TOML file < env < overrides. If `path` is not given, `FORGE_CONFIG` or
  `<home>/forge.toml` is read when it exists.
- Env variables: `FORGE_<SECTION>_<KEY>`, nested keys such as
  `FORGE_RESOURCES_BUDGET_MAX_CONCURRENCY`, top-level `FORGE_LOG_LEVEL`, and `FORGE_PLUGINS`
  (comma list or JSON). Values are coerced using the type hints: bool accepts 1/true/yes/on, and
  `none` or empty gives None for Optional fields. Unrelated `FORGE_*` variables are ignored.
- Overrides accept dotted keys (`"runtime.workers"`), `__`-separated keys, nested dicts, and the
  `home=` shorthand.
- Unknown keys and values of the wrong type raise `ConfigError` naming the key. Validation checks
  workers ≥ 1, port 1–65535, every timeout > 0, budgets ≥ 1, the log level and a plain db file
  name, among others. A non-loopback `dashboard.host` or `models.ollama_url` logs a warning on the
  `forge.config` logger.
- **Explicit keys:** `load_config` records every dotted key that the file, env or overrides set.
  It keeps them in a non-field attribute, so they are not compared and not serialised.
  `explicit_budget_keys(cfg)` returns the `ResourceBudget` field names among them. It is passed to
  `derive_budget(hw, base, explicit=...)` so `auto_budget` never overrides a value the user set.
  It returns `None` for configs that were not built by `load_config`.
- `dump_toml` round-trips: `load_config(dump) == cfg`. `None` values are written as comments.
  `forge config init` uses `comment_default_budget=True`, so a fresh config file leaves the budget
  to auto-derivation.
- `redact` masks keys that look secret (token/secret/password/api_key/credential/auth), strips URL
  userinfo, and drops `_`-prefixed keys in `extra`.

## forge.api
```python
Forge(config=None, *, store=None, provider=None, sandbox=None, monitor=None, admission=None,
      artifacts=None, start_runtime=True,
      # additions for tests/embedding:
      evaluator=None, reward=None, optimizers=None, pipeline_factory=None, registry=None, telemetry=None)
open_forge(config_path=None, **overrides)  # overrides + pass-through of the Forge kwargs above
```
Methods from INTERFACES.md, plus additions marked +: `health`, `hardware`, `resources`,
`+resource_history`, `+budget`, `models`, `+model/load_model/unload_model/loaded_models`, `run_task`,
`submit_task(+priority, timeout_s, max_attempts, depends_on)`, `+submit`,
`jobs(state/states/kind/limit/offset)`, `job`, `cancel`, `wait`, `runs(task_id/job_id/limit)`, `run`,
`events(job_id/run_id/since_id/kinds/kind/limit)`, `benchmark`, `+submit_benchmark`, `+suites`,
`experiments`, `+experiment`, `+trials`, `+artifact/artifact_bytes` (strict 64-hex ids),
`+subscribe/unsubscribe`, and `close` (also usable as a context manager).

### Composition
| Component | Built from |
|---|---|
| store | `forge.storage.open_store(config)` |
| monitor | REGISTRY `monitor/default(config)` (`SystemMonitor`); fallback is the stdlib `_BasicMonitor` (memory unknown) |
| admission | `forge.resources.Governor(monitor, derive_budget(hw, config.resources.budget, explicit=explicit_budget_keys(config)))`; the plain config budget if `auto_budget=False` |
| artifacts | `forge.artifacts.FileArtifactStore(home/artifacts_dir, store=store, max_bytes=...)` |
| provider | REGISTRY `provider/<models.provider>(config)` (`ollama`, `scripted`) |
| sandbox | created lazily from REGISTRY `sandbox/<sandbox.backend>(config, artifacts=, limiter=forge.resources.limits.default_limiter())`; calls into one instance are serialised by a wrapper |
| evaluator / reward | REGISTRY `evaluator/<pipeline.evaluator>(config, artifacts=)`, `reward/<pipeline.reward>(config)` |
| optimizer | REGISTRY `optimizer/<strategy>(config)`, with **one cached instance per strategy** so the bandit learns across tasks. Optimizers with `state_dict` are saved to `<home>/state/bandit.json` (`<name>.json` for others) on close and loaded on creation. **Benchmarks never use this instance:** each builds its own, untrained, from the registry. An instance passed as `optimizers=` must have `fresh()` to be benchmarked |
| pipeline | `forge.pipeline.GenerationPipeline(provider=, sandbox=, evaluator=, reward=, config=, model=, admission=, sink=, cancel=)`, one per run |
| runtime | `Runtime(store, admission=, config=config.runtime, sink=broadcast)` with handlers `pipeline.run` and `benchmark.run` |
| telemetry | `forge.resources.TelemetrySampler(monitor, interval_s=, on_sample=store.add_resource_sample)`, plus periodic pruning per `history_retention_s` |

Every optional module is imported lazily. If one fails, the failure is recorded and reported by
`health()`. A missing optional module never stops the facade from opening; only storage is
required. A missing provider makes `run_task` raise `ModelUnavailable`. A missing or broken
sandbox backend raises `SandboxUnavailable`; there is no silent fallback to `fake`.

### Jobs
- `pipeline.run` takes params `{task: dict, strategy, budget, model}`.
  1. It first checkpoints `{run_id, task_id}`, so a retry or recovery reuses the run id.
  2. It calls `optimizer.optimize(task, pipeline, budget=, run_id=, sink=, cancel=ctx.cancelled)`.
  3. It stores the `PipelineRun`, including partial runs, and returns `{run_id, best_reward, best_id}`.

  Under contract v1.1, a returned run with `config["cancelled"] is True` ends the job CANCELLED
  (`JobCancelled`, with the result in `error.details`).
- `benchmark.run` takes params `{suite, strategy, budget, repetitions, model, replication}` and calls
  `forge.evaluation.run_suite`. The results file goes under `<home>/results`. `simulated=True` is
  set when the provider is `scripted` or `fake*`.
- Both jobs use a zero `ResourceRequest`: they are coordinators, and their stages request
  admission through the pipeline.
- If `budget` is None, `config.pipeline.budget` is used. The facade never passes None to an
  optimizer, because `SingleShot` rejected it (fix for E15).
- **Model outage, not a bad answer (E18):** `run_task` and `pipeline.run` first check
  `provider.health()` and raise `ModelUnavailable` if it is not ok. If every candidate of a run
  failed at the generate stage with `model_unavailable`, the run is still stored, and then
  `ModelUnavailable` is raised (CLI exit 6) with `details.run_id`. URL credentials are scrubbed
  from these messages and from the provider details shown by `health()`.
- `run_task` runs synchronously in the caller's thread, not through the queue.

### Benchmark executions
Every benchmark started through `Forge` records `config.execution`:
`{job_id, attempt, owner, earlier_experiments: [{id, status}]}`. `job_id` and `attempt` are null for a direct call.
A repeated job starts again from the first trial with the same seeds; its new experiment names the earlier ones, also
in its limitations, and uses none of their rows.

While it runs, a benchmark holds an OS lock on `<home>/running/<owner>.lock`, which the OS frees when the process dies.
`Runtime.recover()` calls `Executions.mark_abandoned()` before it queues jobs again. An experiment with status `running` and
a free or missing lock becomes `interrupted`: rows and journal stay, no averages are computed, `finished_at` stays empty,
and a `benchmark.interrupted` event is stored. If the lock is held, by a job or by `forge bench run`, nothing changes.

Limits: marking happens at a runtime start, not at the moment of the crash. `forge bench run` alone does not start a runtime.
Records from before this change have no `execution`: they are marked if their stored start event names a job, otherwise
they stay `running`, because nothing shows whether their process is alive. The results file on disk is not rewritten.

### Client mode
If `Forge(start_runtime=True)` finds the home's runtime lock held by another process, it
degrades to a client: jobs are submitted to the store (the lock holder runs them), there is no
recovery and no telemetry, `client_mode` is True, `runtime_error` holds the `RuntimeLocked`, and
`health()["runtime"]` is `ok` with `details.mode == "client"` and the holder's info.

### Events
Run-level events are `run.start`, `run.end {best_id, best_reward, candidates, cancelled}` and
`run.error`. Pipeline and optimizer events are tagged with `job_id`/`run_id`, stored, and
broadcast to subscribers.

### health()
Returns `{component: {"ok": bool, "error": str|None, "details": {...}}}` for storage, resources,
models, sandbox, evaluation, optimize and runtime, plus `overall` (`version`, `contract`, `home`,
`init_errors`). It never raises because each probe is wrapped.

## Tests
- `tests/config`: `18 passed`.
- `tests/api`: `17 passed`. Covered: run_task with a prompt string, submit+wait, cancelling a
  running job and storing its partial run, health all-ok with fakes and with missing modules, an
  unhealthy provider, artifact id validation, config snapshot dedup, bandit state persistence.
  Integration tests run against the merged `forge.optimize`, and against the real
  `forge.resources` (`SystemMonitor`, `Governor`, telemetry samples stored, explicit budget value
  kept) with the real `scripted` provider.

## Assumptions about other modules (beyond INTERFACES.md)
- `Governor` exposes `budget`, `pressure()` and `outstanding()`. They are used only if present.
- `ArtifactStore.get` raises `NotFound` for unknown ids.
- `ModelProvider` may have `close()`; it is called if present.
- `run_suite` writes its results file into `results_dir` when one is given.
- Sandbox instances may not be thread-safe, so the facade serialises calls into them.
- `forge.pipeline.GenerationPipeline`, `forge.sandbox` and `forge.evaluation` are not merged in
  this worktree. They are coded only against INTERFACES.md; tests use fakes for them.

## Contract change requests
- INTERFACES says `job` handlers are "registered by forge.api" in the REGISTRY. They are bound to
  a `Forge` instance, so they are registered on that instance's `Runtime` instead. A global
  registration would bind to whichever Forge was created last. Suggest updating the table.
- Suggest adding the extra `Forge` injection kwargs and helper methods listed above to INTERFACES.
