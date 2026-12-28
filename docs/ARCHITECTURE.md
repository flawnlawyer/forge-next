# FORGE Architecture (contract v1)

FORGE turns a prompt into JavaScript with a local model, runs that code in a locked-down
headless browser, captures what it draws, scores it, and uses scores to pick or improve
candidates. Every step runs under an explicit resource budget on a CPU-only machine.

```
             ┌──────────────── forge.api.Forge (stable Python API) ───────────────┐
 CLI ───────►│  submit / jobs / runs / models / resources / experiments / events  │◄──── Dashboard (HTTP JSON)
             └──────┬───────────────┬──────────────────┬───────────────┬──────────┘
                    │               │                  │               │
              forge.runtime   forge.resources     forge.models    forge.storage (SQLite)
              jobs, queue,    monitor, budget,    providers,       jobs, events, runs,
              scheduler,      admission,          registry,        experiments, models,
              cancel, ckpt,   process limits ◄─┐  load/unload      config history, artifacts
              recovery            ▲            │       ▲
                    │             │            │       │
                    ▼             │            │       │
             job "pipeline.run" ──┼────────────┼───────┘
                    │             │            │
              forge.optimize ─► forge.pipeline (Generator)
              single/best-of-N/   prompt → generate → extract → sandbox → evaluate → reward
              refine/bandit           │                              │          │
                                      ▼                              ▼          ▼
                               forge.sandbox ──► forge.artifacts   forge.evaluation
                               Playwright worker   sha256 store     evaluators, rewards,
                               (limited process)                    tasks, stats, benchmarks
```

## Principles

1. **CPU-first, offline core.** Nothing requires a GPU, network or cloud API. Ollama on
   localhost is the default model provider; a deterministic `ScriptedProvider` lets the whole
   system run and be tested without any model.
2. **Admission before execution.** Every job declares a `ResourceRequest`; the governor admits,
   degrades (fewer threads, smaller model) or defers it. Defaults: 2 workers, 1 browser,
   1 loaded model, keep ≥1 GiB free.
3. **Untrusted code stays in the browser sandbox**, inside a separate worker process placed in a
   Windows Job Object (memory cap + job-wide CPU-time cap + supervisor poll + wall timeout) or
   POSIX rlimits + supervisor. The operating system keeps the browser off the network (ADR 0003, 0004); request interception only reports.
4. **Every stage is observable** (events), **testable** (protocol fakes), and **recoverable**
   (checkpoints in SQLite; `INTERRUPTED` jobs are resumed or retried on start).
5. **Minimal core.** Stdlib only; optional extras `browser`, `telemetry`, `vision`.

## Ownership

| Area | Path | Owner |
|---|---|---|
| Contracts, pyproject, `forge/__init__`, ADRs, integration | `src/forge/contracts/`, `pyproject.toml`, `docs/ARCHITECTURE.md`, `docs/adr/` | A0 Architect |
| Runtime, storage, config, API facade, CLI, dashboard | `runtime/`, `storage/`, `config.py`, `api.py`, `cli/`, `dashboard/`, `__main__.py` | A1 Core |
| Resource intelligence and process limits | `resources/` | A2 Resources |
| Model providers | `models/` | A3 Models |
| Sandbox, artifacts, pipeline | `sandbox/`, `artifacts/`, `pipeline/` | A4 GenExec |
| Evaluation, rewards, tasks, benchmarks | `evaluation/`, `benchmarks/`, `BENCHMARKS.md` | A5 Eval |
| Optimisation and learning | `optimize/`, `docs/research/` | A6 Optimize |
| Cross-module tests, security, CI, release checks | `tests/integration/`, `tests/security/`, `.github/`, `docs/ACCEPTANCE.md`, `SECURITY.md` | A7 QA |

Each owner also owns `tests/<their module>/` and `docs/modules/<module>.md`, and may add raw
measurement files under `evidence/<module>/` (never edit existing evidence). `evidence/m0/` is frozen.
`GenerationRequest.images` must contain file paths: the pipeline resolves artifact ids to paths
before calling a provider.

## Dependency graph (imports allowed)

```
contracts  ◄── everyone
resources  ◄── runtime, models (thread hints), sandbox (limits), api
storage    ◄── runtime, api            (others use the Store protocol only)
artifacts  ◄── sandbox, pipeline, evaluation (reads), api
models     ◄── pipeline (via ModelProvider protocol), api
sandbox    ◄── pipeline (via Sandbox protocol), api
evaluation ◄── pipeline (via Evaluator/RewardFunction protocols), api, benchmarks
pipeline   ◄── optimize (via Generator protocol), api
optimize   ◄── api, runtime job handler "pipeline.run"
runtime    ◄── api
api        ◄── cli, dashboard
```

No cycles. Concrete cross-module construction happens only in `forge.api` (composition root).

## Interfaces required first (critical path)

1. `contracts` — done at Checkpoint A.
2. `resources.limits.JobObjectLimiter` → needed by sandbox worker isolation.
3. `artifacts.FileArtifactStore` → needed by sandbox screenshots and evaluation.
4. `storage.SQLiteStore` → needed by runtime and api.
5. Fakes for parallel work: `models.ScriptedProvider`, `sandbox.FakeSandbox`,
   `storage.memory store` — each owner ships one so others can test early.

## Generative pipeline (stage contract)

| Stage | Input | Output | Failure mode |
|---|---|---|---|
| prompt | `GenerativeTask` (+feedback, variant) | prompt text, system text | `ValidationError` |
| generate | `GenerationRequest` | `GenerationResult` | `ModelUnavailable`, `ModelTimeout` |
| extract | raw model text | JS code (validated size, no `<script src>`) | `CodeExtractionError` |
| sandbox | `SandboxRequest` | `SandboxResult` + screenshot artifact | `SandboxTimeout`, `SandboxViolation` |
| evaluate | task + candidate | `EvalResult.components` | `EvaluationError` (scored 0, never crash) |
| reward | components | scalar in [0,1] | — |
| optimize | many candidates | best candidate / refined lineage | — |

Each stage produces a `StageRecord` on the `Candidate`, emits `stage.start`/`stage.end` events,
and failures make the candidate score 0 rather than aborting the run.

## Integration schedule

- **Checkpoint A (architecture):** contracts + this document + CLAUDE.md + skill committed on `main`.
- **Checkpoint B (components):** each agent delivers a tested module on `agent/<name>`.
- **Checkpoint C (integration):** architect merges in order resources → storage/runtime →
  artifacts/sandbox → models → evaluation → pipeline → optimize → api/cli/dashboard → QA; full
  suite after each merge.
- **Checkpoint D (verification):** QA suites (integration, security, regression) on merged main;
  real Chromium sandbox; live Ollama smoke where available.
- **Checkpoint E (release):** docs, CHANGELOG, measured benchmark files, `0.1.0rc1`.
