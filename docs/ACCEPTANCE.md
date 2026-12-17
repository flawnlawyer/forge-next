# FORGE acceptance matrix

Owner: A7 QA. Last updated: 2026-12-17 (Phase 1, before integration of agent branches).

**Read this first.**
- Status values: `NOT STARTED`, `IN PROGRESS`, `PASS`, `FAIL`, `SKIPPED-<reason>`. A skipped test is
  not a passing test (CLAUDE.md rule 1). `PASS` is only written with evidence (a pytest summary line
  or a file under `evidence/`/`benchmarks/results/`) produced on merged `main`.
- The directive's text is not in the repository. Row labels for §5 A–J, §8, §10, §11 below are
  reconstructed from `docs/ARCHITECTURE.md`, `docs/INTERFACES.md`, `CLAUDE.md` and the forge-dev
  skill; the architect should correct any label that differs from the directive.
- "Branch" = code exists on the owner's agent branch/worktree but is not merged; QA suites skip
  until it is merged.
- Evidence for Phase 1 (this worktree, `agent/a7-qa`, based on `main@918e68a`):
  `py -3.13 -m pytest tests -q` → see the "Phase 1 run" section at the end.

## §5 Subsystems (A–J)

| Req | Requirement | Owner | Test file(s) | Status | Evidence |
|---|---|---|---|---|---|
| A | Resource intelligence: hardware discovery, telemetry, budgets, admission, pressure | A2 | `tests/resources/*` (A2), `tests/regression/test_reg_m0_facts.py::test_snapshot_units_and_kernel_peak`, `::test_detect_hardware_never_raises_and_is_cached`, `tests/integration/test_int_pipeline.py::test_hardware_and_resources` | IN PROGRESS (branch) / QA: SKIPPED-not merged | — |
| A.1 | Process limits: Job Object memory cap, job-wide CPU time + 20 ms supervisor, wall timeout, cancel, kill tree; POSIX rlimit + supervisor | A2 | `tests/regression/test_reg_m0_facts.py` (8 tests) | IN PROGRESS (branch) / QA: SKIPPED-not merged | M0 facts: `evidence/m0/*.json` (carried forward, not re-measured) |
| B | Runtime: jobs, priority queue, DAG deps, cancel, timeout, retry, checkpoints, crash recovery | A1 | `tests/integration/test_int_pipeline.py` (submit/wait/cancel), `tests/integration/test_int_recovery.py` | IN PROGRESS (branch) / QA: SKIPPED-not merged | E1 (double execution on shared home), E15 (default `run_task` fails: `budget=None`) open |
| C | Model management: Ollama + scripted providers, registry, load/unload, memory estimate, selection | A3 | `tests/models/*` (A3), `tests/security/test_sec_secrets.py` (provider URL credentials, remote refusal) | IN PROGRESS (branch) / QA: SKIPPED-not merged | Defect E6 open |
| D | Generative execution: Playwright sandbox, harness, network blocking, limits, artifacts | A4 | `tests/sandbox/*` (A4), `tests/security/test_sec_sandbox_corpus.py`, `test_sec_harness.py`, `test_sec_artifacts.py`, `tests/integration/test_int_browser.py` | IN PROGRESS (branch) / QA: SKIPPED-not merged | E7–E10 open; E12 positive |
| E | Evaluation: evaluators, components, rewards, tasks/suites, stats | A5 | `tests/evaluation/*` (A5), `tests/integration/test_int_browser.py::test_red_square_screenshot_and_scores` | IN PROGRESS (branch) / QA: SKIPPED-not merged | — |
| F | Optimisation & learning: single, best-of-N, refine, bandit, GRPO export | A6 | `tests/optimize/*` (A6), `tests/integration/test_int_pipeline.py::test_best_of_n_budget_respected` | IN PROGRESS (merged to main after this branch's base, per a1-core history; not re-verified by QA) | — |
| G | Persistence: SQLite store, migrations, events, runs, experiments, config history | A1 | `tests/storage/*` (A1), `test_int_pipeline.py::test_run_is_persisted_and_listed`, `test_int_recovery.py` | IN PROGRESS (branch) / QA: SKIPPED-not merged | E2 open |
| H | Python API facade `Forge` + CLI (`forge doctor`, `forge run`, `--json`, env config) | A1 | `tests/integration/test_int_pipeline.py`, `tests/integration/test_int_cli.py` | IN PROGRESS (branch) / QA: SKIPPED-not merged | — |
| I | Dashboard (stdlib HTTP, loopback, token) + observability events | A1 | `tests/integration/test_int_dashboard.py`, `tests/security/test_sec_dashboard.py` | IN PROGRESS (a1-core branch; appeared mid-review) / QA: SKIPPED-not merged; overlay run: all dashboard tests pass except E19 (malformed Content-Length) | Contract gap: review #3; E19–E21 |
| J | Benchmarks & research: suites, runner, results files, BENCHMARKS.md from files only | A5 (+A6 research) | `tests/integration/test_int_benchmark.py` | IN PROGRESS (branch) / QA: SKIPPED-not merged | No measured results files yet |
| K | Contracts: shared types/protocols/errors/registry, JSON round-trip | A0 | `tests/contracts/test_contracts.py`, `tests/regression/test_contract_edges.py` | PASS for round-trip/codes/registry basics; **FAIL (known, xfail-strict)** CR-01…CR-07 | Phase 1 run below; `docs/reviews/contracts-review.md` |

## §8 Security

| Req | Requirement | Owner | Test file(s) | Status | Evidence |
|---|---|---|---|---|---|
| S1 | Generated JS runs only in the browser sandbox; Python never eval/exec/shells model output | A4 | `test_static_policy.py` (FP002/3/4/7), `test_sec_harness.py::test_model_output_is_never_evaluated_by_python` | Static: PASS on main@918e68a and policy-clean on all 6 worktrees; dynamic: SKIPPED-not merged | Phase 1 run |
| S2 | Network blocked (fetch/XHR/WS/beacons/CSS/iframe/forms/workers/WebRTC/EventSource); zero egress | A4 | `test_sec_sandbox_corpus.py` (25 samples + canary server) | SKIPPED-not merged | — |
| S3 | Navigation/popups/downloads/dialogs contained | A4 | corpus 09, 10, 11, 22, 25 | SKIPPED-not merged | — |
| S4 | DoS containment: infinite loop, async burn, memory bomb (bounded 768 MB vs 512 MB cap), recursion, console flood; host survives | A4/A2 | corpus 13–16, 24; `test_reg_m0_facts.py` | SKIPPED-not merged | — |
| S5 | Harness integrity: `</script>` breakout, `window.__forge` tampering, seeded `Math.random` | A4 | corpus 17–19; `test_sec_harness.py` | SKIPPED-not merged | Code review E12 positive |
| S6 | Local file access from page (file://) | A4 | corpus 20 | SKIPPED-not merged | — |
| S7 | Artifacts: content-addressed ids, traversal rejected, size caps, nothing written outside root | A4 | `test_sec_artifacts.py` (21 traversal ids, 6 hostile kinds, caps, ADS) | SKIPPED-not merged | Code review: strict sha256 id regex (positive) |
| S8 | Dashboard: loopback default, token for mutations, Origin/CSRF, Host allowlist (DNS rebinding), traversal, no wildcard CORS, security headers, body cap | A1 | `test_sec_dashboard.py`; `test_static_policy.py::test_dashboard_default_host_is_loopback` | Loopback default: PASS; rest SKIPPED-not merged (overlay: token/Origin/Host/traversal/headers pass; E19, E20 open) | Contract gap review #3 |
| S9 | No secrets in logs/events/DB/CLI output; config redaction; URL credentials stripped | A1/A3 | `test_sec_secrets.py`; `test_static_policy.py` (FP008, FP009) | Static: PASS; dynamic: SKIPPED-not merged | E5, E6 open |
| S10 | Minimal core: stdlib-only imports at module level; missing extras degrade with `*Unavailable` | all | `test_static_policy.py` (FP001, contracts stdlib-only, import with extras blocked) | PASS on main@918e68a | Phase 1 run |
| S11 | No `shell=True`, `os.system`, `pickle.load`, `yaml.load`, string argv, `0.0.0.0`, hard-coded secrets, insecure TLS/tempfile | all | `tools/policy_scan.py`, `test_static_policy.py` (50 positive + 23 negative fixtures) | PASS on main@918e68a; 0 findings in all 6 worktrees | Phase 1 run |
| S12 | Offline core: Ollama non-loopback refused unless `allow_remote` | A3 | `test_sec_secrets.py::test_ollama_provider_refuses_remote_by_default` | SKIPPED-not merged | Code review: implemented on a3 branch |
| S13 | Supply chain: no core deps, no torch/transformers, plugin loading controlled | A0 | `test_static_policy.py::test_pyproject_core_has_no_dependencies`; review #6 | PASS (deps); plugin autoload: FAIL (design, CR-06/07) | — |

## §10 Test categories

| Req | Category | Owner | Where | Status | Evidence |
|---|---|---|---|---|---|
| T1 | Unit tests per module | each owner | `tests/<module>/` | IN PROGRESS (branches) | — |
| T2 | Contract tests | A0 | `tests/contracts/` | PASS | Phase 1 run |
| T3 | Integration (cross-module, facade, CLI, dashboard, recovery) | A7 | `tests/integration/` | Written; SKIPPED-not merged | Phase 1 run (6 modules skip cleanly) |
| T4 | Security (static + dynamic) | A7 | `tests/security/` | Static PASS; dynamic SKIPPED-not merged | Phase 1 run |
| T5 | Regression (M0 facts, contract edges) | A7 | `tests/regression/` | Contract edges: 7 pass, 11 known defects (xfail-strict); M0: SKIPPED-not merged | Phase 1 run |
| T6 | Browser (real Chromium, `-m browser`) | A4/A7 | `test_int_browser.py`, `test_sec_sandbox_corpus.py`, `tests/sandbox` | SKIPPED-not merged | — |
| T7 | Live Ollama (`-m live`, opt-in `FORGE_LIVE_OLLAMA=1`) | A3 | `tests/models` | NOT RUN (opt-in; excluded from CI) | — |
| T8 | Windows | all | CI matrix `windows-latest`; `-m windows` tests | CI written, NOT RUN (workflow runs only after the owner pushes) | `.github/workflows/ci.yml` |
| T9 | Linux | all | CI matrix `ubuntu-latest`; `-m linux` tests | CI written, NOT RUN (same) | `.github/workflows/ci.yml` |
| T10 | Python 3.11 and 3.13 | all | CI matrix; local `py -3.11` | Local 3.11: pytest not installed for 3.11 on the dev machine → scanner and `compileall` verified on 3.11 instead; CI covers both once pushed | Phase 1 run |
| T11 | Static policy in CI | A7 | `tools/policy_scan.py` job | Written, NOT RUN in CI | — |

## §11 Benchmark record fields

Every benchmark results JSON must contain (asserted by `tests/integration/test_int_benchmark.py`):

| Field | Meaning | Status |
|---|---|---|
| `id`, `name`, `status`, `created_at`, `finished_at` | identity and timing | SKIPPED-not merged |
| `hardware` (`os`, `os_version`, `machine`, `cpu_model`, `cpu_logical`, `mem_total`, `python`) | host description | SKIPPED-not merged |
| `software` (python + package versions) | environment | SKIPPED-not merged |
| `config` incl. provider/model (name, quantization, digest) | model config | SKIPPED-not merged |
| `dataset`, `dataset_version` | suite identity | SKIPPED-not merged |
| `procedure`, `repetitions` | method | SKIPPED-not merged |
| raw per-trial rows (`task_id`, metrics) | raw data | SKIPPED-not merged |
| `summary`, `limitations` | results and caveats | SKIPPED-not merged |
| `is_simulated` (true for scripted provider / fake sandbox) | honesty label | SKIPPED-not merged |
| strict JSON (no NaN) | portability | SKIPPED-not merged (contract CR-05 open) |

## Pre-integration overlay run (informational, not acceptance evidence)

The in-progress modules were copied into a scratch overlay and the QA suites run against it
(details: `docs/reviews/early-findings.md` §Overlay). With two scratch-only patches (E15, E16):
non-browser `5 failed, 210 passed, 30 deselected, 11 xfailed` (the 5 failures are real defects
E6, E18, E19 plus one QA test since corrected); browser `29 passed, 1 failed` (the failure was a QA
expectation error, since corrected). This is **not** acceptance evidence: it used unmerged code plus
patches. Phase 2 re-runs on merged `main`.

## Phase 1 run (this worktree)

Exact pytest summary lines are in the A7 Phase 1 report; they will be reproduced here when Phase 2
re-runs everything on merged `main`.
