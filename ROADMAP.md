# FORGE Roadmap

Status markers: **done** = merged and tested on main · **rc** = in the 0.1.0 release candidate · **planned**.

## 0.1.0 — first integrated release candidate (this campaign)

- Contracts v1, module interfaces, ADRs — **done**
- Resource intelligence: hardware discovery, telemetry, budgets, admission, Windows Job Object
  limits ported from M0 evidence — **done (rc)**
- Execution runtime: jobs, DAG, priorities, cancellation, timeouts, retries, checkpoints, crash
  recovery, SQLite persistence — **done (rc)**
- Models: Ollama provider (stdlib HTTP), scripted provider, catalog, memory estimates, manager — **done (rc)**
- Generative execution: prompt → code → Playwright sandbox → screenshot artifact — **done (rc)**
- Evaluation: pure-python PNG metrics, evaluators, rewards, built-in suites, stats, benchmark runner — **done (rc)**
- Optimisation: single, best-of-N, refinement, prompt bandit; GRPO dataset export and feasibility study — **done (rc)**
- CLI, Python API, local dashboard — **done (rc)**
- QA: static policy scan, integration and security suites, CI definition, acceptance matrix — **done (rc)**

## 0.2.0 — measured baselines

- ~~Owner-approved pull of `qwen2.5-coder:1.5b` and the first real benchmark on `canvas-basic`
  (single vs best-of-N vs refine)~~ — **done in 0.1.0rc1** (BENCHMARKS.md).
- A larger, held-out task suite (enough tasks for significance at the observed effect size).
- Close the known issues listed in CHANGELOG.md (P2-2, P2-3, E3, E4, E7/E8, E10, E11).
- Linux verification run (cgroup v2 memory limits for the sandbox worker).
- Vision-model evaluator (optional, LLaVA/moondream) as an extra evaluator component.

## 0.3.0 — learning, only if justified

- GRPO/LoRA experiment **only** if the 0.2 measurements show a best-of-N/refinement plateau
  (criteria in docs/research/GRPO_FEASIBILITY.md) and the owner approves the torch install and
  compute budget. Training runs out-of-process, separate from the inference runtime.

## Later

- Plugin SDK docs and a sample third-party provider package (entry point `forge.plugins`).
- Optional llama.cpp server provider; packaging (wheel, Windows installer).
