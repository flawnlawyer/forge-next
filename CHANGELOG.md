# Changelog

All notable changes to FORGE (forge-next). Format: Keep a Changelog; versions follow SemVer.

## [Unreleased]

## [0.1.0rc4] — 2026-12-31

### Added
- **Portable test kit for Windows** (`tools/portable`). A folder with Python, the browser, FORGE and its tests that runs with one
  double-click on a computer where nothing is installed. It reports as PDF, HTML and JSON, with the computer's hardware and settings, and
  lists several computers in one table. `py -3.13 tools/portable/build.py --out FOLDER` builds it from the committed state.
  It names the files that Windows refuses to run (result BLOCKED), and measures what a processor limit does on that computer.

### Fixed
- **Sandbox: a blocked file was reported as "playwright is not installed".** On a computer with Smart App Control, Windows refused a file that
  Playwright needs. The sandbox stayed unavailable, as it should, but gave the wrong reason. It now gives the reason of Windows.
- **Sandbox: works without the compiled `greenlet` module.** Playwright needs it, it is not signed, and Smart App Control refused it on a
  tested computer. If it cannot be loaded, FORGE uses the few functions Playwright needs from a plain Python version of its own.
- **Low memory looked like a hang.** FORGE waits up to two minutes for free memory. It now says so at once, with how much is there, how much is
  needed and what to do. `forge doctor` warns too. The waiting time is unchanged.
- **A CPU-rate cap that has no effect is now noticed.** The result has `limits_applied["cpu_rate_exceeded"]` with the cores really used, and a warning is logged.
- **Portable kit:** a part that ran out of time lost its results and showed 0 failed tests. They are now read from its log.

### Security
Found by attacking FORGE on 2026-12-31. The first one can be triggered by a model's answer alone. The attacks on the network and
process isolation on Windows found no way out; the known limits are in ADR 0003.
- **A short model answer could freeze FORGE.** Reading the code out of an answer took time that grew much faster than its length: 3,000 backticks took
  10 seconds, during which no timeout or cancel could act. It now grows with the length only; the worst 4 MB answer tried took 1.2 seconds.
- **Dashboard: the check of the host name could be passed around** by a second request hidden in the body of a refused one. Each connection now
  carries one request.
- **Dashboard: silent connections were kept for ever.** They end after 15 seconds, and at most 32 are open at a time.
- **Settings named `cookie`, `private_key`, `pat`, `bearer` or `passphrase`** were shown and stored in the clear when they were text. They are masked now.
- **Terminal control characters** in names, prompts and error messages are shown as text by the CLI.
- **A crash in a second window did not count.** `document.open` with three arguments opened a real window, and exceptions in it were not seen.
  A program that opens one is no longer clean. *This changes what `executed` means:* the rule is recorded with each experiment, and a comparison
  with older records is `unpaired`. The drawing itself was always measured correctly.
- **Seeded randomness could be left** through a new frame or `Crypto.prototype`. Both are seeded now.
- **The documentation named one way to hide a crash; there are more**, for example a throw after `resolve()`. They are listed in
  `docs/modules/sandbox.md` and have tests that fail once a browser closes them.
- Model text with half a Unicode pair no longer stops an export, and a PNG that unpacks to more than its size is refused.

### Known problems
- **Smart App Control may still block the browser on Windows 11.** Playwright's Chromium is not signed. Microsoft Edge is, but it cannot
  replace it: inside a container without network it does not open the channel that controls it.
- **The CPU-rate cap (`cpu_rate_cores`) did not hold on one computer** (Intel i5-8350U, Windows 11 build 26300, High performance power plan): a program
  limited to 0.25 cores used about 1. The cause is not known. Nothing in FORGE uses this cap by default. The CPU-time and wall-time limits passed there.

## [0.1.0rc3] — 2026-12-28

**Before you update:** the database moves to schema version 3. A FORGE home that this version has opened cannot be opened by
0.1.0rc2 or older. Copy the folder first if you may need to go back.

### Added
- **Sandbox on Linux.** Chromium runs in namespaces without a network, with its native sandbox on. Both are checked in the kernel at start and
  after each request, and without them the sandbox stays unavailable. Ubuntu 23.10 and later need an AppArmor profile. macOS stays refused, because
  Chromium's native sandbox cannot start inside another one there. See ADR 0004.

### Fixed
- **Linux process limits missed Chromium.** Playwright starts it in a session of its own, so its memory and CPU time were not counted and the kill did not
  reach it. The supervisor now follows descendants. It counts private and shared memory instead of RSS, which counts shared program files once per process.
  A worker stopped for its memory is reported as `resource_exhausted`. `job_memory_bytes` now also lowers the cap of the tree on Linux.
- **Sandbox: the page after a memory bomb no longer fails.** A worker whose processes had reached the memory limit was used for
  the next page, which sometimes found no memory left. The worker is now replaced. On GitHub's Windows machines the case
  failed in 2 of 261 repetitions before the change and in none of 402 after it. An error inside the worker now names its type.
- **Sandbox: a healthy Windows browser is no longer refused by mistake.** The isolation check could take another worker's
  browser for its own, because Windows reuses process numbers, and it did not wait for a process that was just ending. Both
  refused the page; neither let anything out. In a stress test on GitHub's Windows machines that repeats the check 20 times
  per start, 1739 of 2071 starts failed before the change and none of 2086 after it. Normal use met it far less often.
- **Runtime: a finished job is no longer lost or repeated when its last write fails** (audit F4). One "database is locked"
  left the job `running` with no owner, `wait()` blocked for ever, and a restart ran the work again. The write is now retried,
  the job stays owned until it is stored, and an outcome that cannot be stored before shutdown is kept in
  `<home>/unsaved-jobs/` for the next start. Behaviour change: `wait()` raises `StorageError` when a result cannot be
  stored for 30 s. Jobs still run at least once, not exactly once, after a hard kill; see `docs/modules/runtime.md`.
  Also fixed: a refused write while indexing jobs ended a worker thread, and a failed recovery was not repeated.
- **Benchmarks: a killed run no longer looks active for ever** (audit F5). The next runtime start sets its experiment to
  `interrupted` and keeps its rows and journal. `config.execution` records job, attempt and the earlier experiments of the
  same job, and a repeated run says so in its limitations. Benchmarks of other live processes are left alone. The database
  moves to schema version 2, which older versions of FORGE cannot open.
- **Artifacts: storing content again repairs a damaged file** (audit F8). Only the size was compared, so a file with a changed
  byte stayed unreadable for ever. The hash is now compared, and a damaged file is replaced atomically. If Windows does not
  allow that because the file is open, the put waits and then fails instead of reporting success.
- **Artifacts: equal screenshots keep the seed of every use** (audit F9, first half). The latest seed replaced the earlier one
  in the index. `Forge.artifact_uses(id)` now lists every use; `artifact(id)` still describes the last one. Schema version 3.
  Uses that were overwritten before this change cannot be recovered.

### Changed
- **Limits: the Linux memory cap is enforced by the kernel for each process** (`RLIMIT_DATA`). It was only polled every 100 ms, so
  a fast child could allocate 300 MB under a 256 MB cap. The sum over all processes is still polled. For the sandbox worker this cap is
  at least 1 GiB, because it counts reserved memory and Playwright's driver does not start below about 714 MiB on x86-64.
- **Benchmarks: an outage no longer counts against the strategy** (audit F2). A trial that lost a candidate to the browser,
  model server, admission control, storage or scoring code has the new outcome `infrastructure_failed`. It is kept, counted
  and shown, but is in no average, and a comparison with such a run gives no interval, p-value or effect size. Failures of
  the generated program count as before. This is a scoring-policy change: configuration fingerprints differ. Sandbox errors
  now say in `details.program_started` if the worker failed before the program began. Older results are not recalculated.
- **Benchmarks: wider intervals for few tasks** (audit F7). Reported 95% intervals are now Student's t over tasks instead of a
  percentile bootstrap, which was too narrow. Below 12 tasks they carry a caution, and there is none (`null`) for a single task or if
  all tasks are equal; two tasks could give 0.5 to 0.5 before. Chosen by simulation (`evidence/f7/`). `compare_experiments` gains
  `interval_method`; its `seed` no longer has an effect. `bootstrap_seed` is no longer recorded. Published results are unchanged.
- **Benchmarks: GPU memory of the model is recorded** (audit F6) from Ollama's `/api/ps` after each trial. A nonzero or unknown value
  is listed as a limitation. New setting `models.cpu_only` (off by default) asks Ollama for zero GPU layers.
- **Benchmarks: changed score components are noticed** (audit F9). `check_results` recomputes the reward from them for FORGE's own
  rewards and compares them with the new `summary.mean_components`. A contradiction makes the record `invalid`.
- **Scoring: a program can no longer hide its own crash.** `window.onerror = () => true` or `preventDefault()` in an error listener
  kept an exception out of `page_errors`, so a crashed program could pass with score 1.0. Every exception that escapes the program
  now counts. Caught exceptions still do not. *This changes what `executed`, `passed` and the reward mean:* the rule is recorded in
  the evaluator settings of each experiment, a comparison with older records is `unpaired`, and old results are not recalculated.
  One route remains, see `docs/modules/sandbox.md`.
- **Security notice: Playwright versions added.** The six connections of `v0.1.0rc1` were measured with Playwright 1.62.0. With
  1.66.1 the browser's offline mode stops them. The advice is unchanged.
- **Tests:** network controls no longer depend on offline mode, and end-to-end browser tests skip where the sandbox is unsupported.

## [0.1.0rc2] — 2026-12-28

### Security
- **`v0.1.0rc1` does not block all network access by generated code.** See the notice in `SECURITY.md`.

### Changed
- **Sandbox: network isolation enforced by Windows.** All Chromium processes run in an AppContainer without network access;
  if that cannot be set up or verified, the sandbox is unavailable. Behaviour change: Edge, Chrome, headed mode, Linux and
  macOS no longer run the sandbox. See `F1_NETWORK_AUDIT.md` and ADR 0003.
- **Sandbox: a blocked WebSocket no longer hangs the request** until the host timeout.
- **Sandbox: page scripts can no longer redefine what checks call.** Checks ran in the page's world, where
  `Math.abs = () => 0` made a wrong drawing pass with reward 1.0. They now run in an isolated world, on one
  copy of the canvas, and fail if the canvas or document is replaced.
  *Behaviour change:* checks may use only `__forge`, DOM reads and language built-ins; page globals, event
  handlers, custom properties, `__forge.errors`/`.console`/`.stats`, `eval`/`Function` and `async` checks fail with an error. `page:` checks can read them,
  but never count towards a score.
- **Benchmarks: tasks no longer share seeds.** Seeds derive from (task id, repetition), are the same for every
  strategy (now including `PromptBandit`, new `base_seed` option) and are recorded in full. `metrics.seed` is
  `null` when unknown instead of repeating the assigned seed. New runs do not repeat published seeds.
- **Benchmarks: each run owns its optimizer.** Benchmarks running at the same time in one `Forge` shared one
  optimizer and overwrote each other's seeds. Every run now constructs its own, and is refused if that is not
  possible. Behaviour change: a benchmarked bandit always starts untrained and no longer trains the bandit
  that `run_task` uses; custom optimizers need `fresh()` or `optimizer_factory`.
- **Sandbox: `worker_limits.wall_timeout_s` is enforced as configured.** It was silently raised to 6 h, so worker
  and browser could outlive the configured 60 s; the long-lived worker always enforced per-request deadlines
  (task timeout + 2 s). Behaviour change: an effective timeout above `wall_timeout_s - 13 s` is refused instead of
  run, and the browser restarts about once a minute.
- **Sandbox: `sandbox.timeout_s` now caps every task** (it was validated but never used). The effective timeout is
  the smaller of it and the task's, in all execution modes, enforced by the host. One-shot mode had no
  per-program deadline and could run a 2 s task for 60 s. A success reported after the timeout is now a timeout.
  Behaviour change: with the default of 10 s, tasks that ask for more are capped; raise the setting for them.
  Built-in tasks ask for 10 s and are unaffected. Non-numeric, non-finite and non-positive timeouts are rejected.
- **Benchmarks: full configuration recorded before the run** in `config.manifest`: requested and effective settings
  of every component, bandit initial state, task order, planned seeds, commit and environment, with undeterminable
  values marked unknown. Rows gain `candidate_requests`, `trial_index` and `arm_stats_after`; results files now
  exist from the start with status `running`. Scoring is unchanged and older results stay readable.
- **Benchmarks: seeds are verified, not assumed.** `config.seed_schedule.applied` was true whenever the optimizer had a
  seed attribute, even if it ignored it. It now requires planned, delivered (reported by the provider at the moment
  of sending) and recorded seeds to agree for every candidate of a finished run. Rows gain `seed_audit`; crashed
  trials keep their seeds in `candidate_seeds`; a killed run leaves a journal. Mismatches are reported, never
  repaired, and scoring is unchanged. Custom providers must call `forge.models.report_delivery` to be verifiable.
- **Benchmarks: duplicate task ids are refused in every suite.** Only suite files were checked. A suite built in code
  could repeat an id; those tasks got the same seeds and were averaged as one task in a `completed` result.
- **Benchmarks: optional replication identifiers** (`replication=`, `forge bench run --replication ID`). An identifier
  gives another reproducible set of model seeds, is recorded in every result record, and is refused if it would reuse
  seeds of the default plan or of another recorded replication. Without one, seeds are exactly as before.
- **Benchmarks: comparisons are classified** as `paired`, `unpaired` or `invalid`, with reasons. Before, any two results
  got a paired p-value, and duplicate task rows were averaged. Behaviour change: `diff_ci95`, `sign_test_p` and
  `effect_size_dz` are `None` unless pairing is justified, and damaged records give no numbers. Results without a
  manifest, including the published ones, are `unpaired`. New: `varying=`, `check_results`, `load_results`.
- **Benchmarks: cancelled trials are left out of the averages, visibly.** A trial cut short was scored on its partial result.
  It is now marked `cancelled`, kept and counted, and reports state each denominator and that cancellation may not be random.
  Failed and timed-out trials still count. Behaviour change: `trials_completed` no longer includes cut-short trials, and a
  run with one has status `cancelled`. The policy is part of the recorded configuration, so its fingerprint changes.
  Results of uncancelled runs are the same as before, and older results are not recalculated.
- **Docs: comparing strategies.** `docs/research/COMPARING_STRATEGIES.md` explains why best-of-N against single-shot does
  not isolate selection, and proposes an experiment that does (not run). `BENCHMARKS.md` has a dated note on the published
  comparison; its numbers are unchanged.
- **Paper: version 2.** Withdraws the p-value and confidence intervals of the differences between strategies and corrects
  related statements; measured results are unchanged. Version 1 is kept in `paper/versions/v1`. Reasons:
  `docs/reviews/paper-statistics-correction.md`.
- **Benchmarks: same-named runs finishing in the same second** could overwrite each other's results file.
  Published result files are unchanged.

## [0.1.0rc1] — 2026-12-17

### Added
- **Contracts** (`forge.contracts`, v1.4): shared types with validated JSON round-trip, protocols,
  error hierarchy with stable codes, plugin registry with entry points, configuration schema.
- **Resources** (`forge.resources`): hardware detection and tiering, system monitor with kernel
  peak memory, telemetry sampler, budget derivation, admission governor (concurrency, browser,
  model, memory, pressure, battery), Windows Job Object process limits with suspended start,
  job-wide CPU time + 20 ms supervisor, per-process and whole-tree memory caps, CPU-rate cap,
  active-process limit; POSIX rlimit + supervisor backend; `limits_selftest`.
- **Runtime & storage** (`forge.runtime`, `forge.storage`): SQLite store (WAL, migrations,
  retention), job runtime with priorities, DAG dependencies, admission, cooperative cancel and
  timeouts, retries, checkpoints, crash recovery, per-home runtime lock with client mode and
  cross-process job pickup.
- **Config** (`forge.config`): TOML < env < overrides, validation, redaction, explicit budget keys.
- **Models** (`forge.models`): stdlib Ollama provider (streaming, timings, error mapping,
  loopback-only by default, credential redaction), deterministic scripted provider, CPU model
  catalog, memory estimate, model selection, model manager with LRU unload and admission,
  inference measurement helper, optional vision helper.
- **Sandbox & artifacts** (`forge.sandbox`, `forge.artifacts`): Playwright worker process under
  Job Object limits; per-request fresh context; network interception, strict CSP, hardened
  `window.__forge` helpers, deterministic randomness/time, dialog and console caps, host-side
  deadline with worker restart; SHA-256 content-addressed artifact store; fake sandbox.
- **Pipeline** (`forge.pipeline`): prompt variants, robust code extraction, observable
  prompt → generate → extract → sandbox → evaluate → reward stages with admission and cancel.
- **Evaluation** (`forge.evaluation`): pure-Python PNG codec and image metrics, default
  evaluator (executed, checks, visual, safety, efficiency), weighted/gated rewards, versioned
  `smoke` (5) and `canvas-basic` (24) suites with browser-validated reference solutions,
  statistics (bootstrap CI, pass@k, paired bootstrap, sign test), experiment tracking and a
  benchmark runner recording hardware, software, model, dataset hash, procedure and raw rows.
- **Optimisation** (`forge.optimize`): single, best-of-N, iterative refinement with feedback,
  UCB1/Thompson prompt bandit with persistent state, GRPO group advantages and dataset export;
  GRPO feasibility study (`docs/research/GRPO_FEASIBILITY.md`).
- **Interfaces**: `forge.api.Forge` / `open_forge`, `forge` CLI (doctor, run, submit, jobs,
  events, runs, models, bench, experiments, config, worker, dashboard), local offline dashboard
  (token + Origin + Host checks, strict artifact ids, CSP nonce).
- **QA**: AST policy scanner, integration/security/regression suites (25-sample malicious JS
  corpus), GitHub Actions CI definition (Windows/Ubuntu × 3.11/3.13), acceptance matrix,
  SECURITY/CONTRIBUTING/DEVELOPMENT guides, contract review.
- Evidence: M0 (carried forward), Job Object limits self-test, qwen2.5-coder:1.5b CPU inference,
  sandbox latency.

### Fixed during integration
- E15: default `run_task` failed (`budget=None` rejected by single-shot optimizer).
- E6: Ollama URL credentials echoed into errors/health/repr.
- E18: unreachable Ollama now raises `ModelUnavailable` (CLI exit 6) instead of reward 0.
- E19/E20: dashboard malformed Content-Length and Host check on wildcard binds.
- E1/E2: cross-process job double execution (runtime lock) and non-atomic `update_job`.
- CR-01..CR-07: contract serialisation/validation and registry loading defects.
- Whole-tree memory cap (`job_memory_bytes`) was not applied by the Job Object backend.
- Ollama `unload` returned before the runner exited.
- Pipeline scored retryable admission denials as reward 0 (invalidated one benchmark run; see
  `evidence/incidents/`); it now waits, bounded and cancellable.
- E5: non-string/nested secret values were not redacted. E9: sandbox worker environment is now an
  allowlist. P2-1: client-mode `run_task` now runs in the lock holder, keeping one budget per home.

### Known issues (open, low severity — see docs/reviews/early-findings.md)
- P2-2: a sandbox memory-cap hit is reported as a generic failure, not `resource_exhausted`.
- P2-3: sandbox requests can overrun `timeout_s` by up to ~2.5 s (host grace + worker restart).
- E7/E8: fallback to an unlimited worker or a disabled Chromium OS sandbox is recorded per request
  but not surfaced in `health()`; no `require_limits` switch yet.
- E3: `Store.list_runs(job_id=...)` is used but not in the protocol. E4: `wait(timeout=None)` can
  block indefinitely. E10: the sandbox ignores most of an injected `limiter`. E11: Linux peak memory
  covers only the process-group leader.
- Separate FORGE homes have separate budgets; Linux paths are untested on a real host; CI has not run.
