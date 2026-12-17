# CLAUDE.md — FORGE (forge-next)

FORGE = Framework for Optimized Resource-Constrained Generative Execution.
A CPU-first, offline-capable framework that turns prompts into sandboxed JavaScript,
renders it in a locked-down browser, evaluates the visual/functional output, scores it,
and uses the scores to improve results — all under explicit CPU/memory budgets.

This repository is the rebuild. The historical reference is `D:\Projects\forge_m0`
(GitHub `flawnlawyer/forge`). **Never modify, commit to, branch, or create worktrees in
`forge_m0`.** Read-only.

## Ground rules (non-negotiable)

1. **Evidence over claims.** Never invent measurements. Every number in docs or BENCHMARKS.md
   must come from a file under `evidence/` or `benchmarks/results/` produced by code in this repo,
   with hardware, OS, software versions, procedure, repetitions and raw data. Label simulations
   and estimates as such. A skipped test is not a passing test.
2. **Generated code is hostile.** JS from a model runs only inside the browser sandbox
   (`forge.sandbox`), with network blocked, timeouts, and process-level limits. Never `eval`/`exec`
   model output in Python, never pass it to a shell.
3. **Minimal core.** `forge` core imports only the standard library. Optional extras:
   `browser` (playwright), `telemetry` (psutil), `vision` (pillow, numpy). Missing extras must
   degrade with a clear `*Unavailable` error, not an ImportError at import time.
   Torch/transformers are NOT dependencies.
4. **Contracts first.** Shared types, protocols and errors live in `src/forge/contracts/`
   (architect-owned). Do not redefine them elsewhere. Need a change? Report it; do not edit.
5. **Ownership.** Each module has one owner (see `docs/ARCHITECTURE.md` §Ownership). Don't edit
   another owner's files; `pyproject.toml` and `src/forge/__init__.py` are architect-owned.
6. **Machine safety.** Dev machine: Ryzen 5 8640HS, 16 GB RAM, no dGPU. Tests must be light:
   ≤1 browser at a time per test process, child allocations ≤512 MB, every wait has a timeout.
   Live Ollama tests are opt-in (`FORGE_LIVE_OLLAMA=1`), use `qwen2.5-coder:1.5b` (installed,
   owner-approved default), `num_predict` ≤ 128, one request at a time. Also installed but too heavy
   to load during parallel work: `qwen2.5-coder:7b`, `llava:latest` (7B). Never `ollama pull`/`rm`
   without owner approval. Changing `num_thread` restarts the Ollama runner (cold load) — pick it
   once per loaded model.
7. **No secrets in logs.** Redact env/credentials; never log full environment dicts.
8. **Python 3.11+.** Must run on 3.11 and 3.13. Windows primary, Linux secondary. Use `pathlib`,
   no shell=True, no POSIX-only calls without a guarded branch.

## Commands

Python with all optional deps preinstalled on the dev machine: `py -3.13` (Windows).

```
py -3.13 -m pytest                       # all tests (pythonpath=src via pyproject)
py -3.13 -m pytest tests/runtime -q      # one module
py -3.13 -m pytest -m "not browser"      # skip Chromium tests
py -3.13 -m forge --help                 # CLI (python -m forge)
FORGE_LIVE_OLLAMA=1 py -3.13 -m pytest tests/models -m live
```

Test markers: `browser` (needs Playwright+Chromium), `live` (needs a running Ollama),
`windows` / `linux` (platform-specific), `slow` (> 5 s).

## Layout

```
src/forge/contracts/   shared types, protocols, errors, registry   (architect)
src/forge/runtime/     jobs, queue, scheduler, executor, recovery  (A1 core)
src/forge/storage/     SQLite store, migrations                    (A1 core)
src/forge/config.py    config loading/validation                   (A1 core)
src/forge/api.py       stable Python API facade `Forge`            (A1 core)
src/forge/cli/         `forge` CLI                                 (A1 core)
src/forge/dashboard/   stdlib HTTP dashboard on the same API       (A1 core)
src/forge/resources/   hardware discovery, telemetry, budgets,
                       admission, process limits (Job Objects)     (A2 resources)
src/forge/models/      providers (Ollama, scripted), registry      (A3 models)
src/forge/sandbox/     Playwright sandbox, harness page, limits    (A4 genexec)
src/forge/artifacts/   content-addressed artifact store            (A4 genexec)
src/forge/pipeline/    prompt→code→sandbox→eval→reward stages      (A4 genexec)
src/forge/evaluation/  evaluators, rewards, tasks, stats, tracking (A5 eval)
src/forge/optimize/    best-of-N, refinement, bandits, GRPO export (A6 optimize)
tests/<module>/        unit tests per owner; tests/integration, tests/security (A7 QA)
benchmarks/            task suites + runner + results/             (A5 eval)
evidence/m0/           carried-forward M0 Windows evidence (read-only)
docs/                  ARCHITECTURE, adr/, modules/, research/
```

## Facts carried forward from M0 (measured on this machine, see evidence/m0/)

- Job Object per-process **memory limit is enforced** (child got MemoryError at 240/256 MB).
- Per-process **CPU-time limit is unreliable** (never fired set-before-assign; 3/5 set-after,
  overshoot ~1.8 s). **Job-wide CPU-time limit set before assign was enforced.**
- **Supervisor polling of job accounting at 20 ms stops a child within one 15.625 ms tick.**
- **CPU-rate hard cap holds on average** (0.25 target→0.27, 0.5→0.52 core-equivalents).
- **Polling at ≥50 ms misses short memory spikes**; use kernel peak counters
  (PeakWorkingSetSize / VmHWM), not polled maxima, for peak memory.
- cpu_seconds, core_equivalents and normalized_pct are different quantities; never mix them.
- Windows CPU accounting has 15.625 ms resolution.

## Git

Work on your agent branch in your worktree (`D:\Projects\forge-next-wt\<agent>`). Small logical
commits, imperative messages, prefix with module: `runtime: add job cancellation`.
The architect merges into `main`. Never force-push, never rewrite `main`.
