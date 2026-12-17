# FORGE Roadmap

Status markers: **done** = merged and tested on main · **rc** = in the 0.1.0 release candidate · **planned**.

## 0.1.0 — first integrated release candidate (this campaign)

- Contracts v1, module interfaces, ADRs — **done**
- Resource intelligence: hardware discovery, telemetry, budgets, admission, Windows Job Object
  limits ported from M0 evidence — **rc**
- Execution runtime: jobs, DAG, priorities, cancellation, timeouts, retries, checkpoints, crash
  recovery, SQLite persistence — **rc**
- Models: Ollama provider (stdlib HTTP), scripted provider, catalog, memory estimates, manager — **rc**
- Generative execution: prompt → code → Playwright sandbox → screenshot artifact — **rc**
- Evaluation: pure-python PNG metrics, evaluators, rewards, built-in suites, stats, benchmark runner — **rc**
- Optimisation: single, best-of-N, refinement, prompt bandit; GRPO dataset export and feasibility study — **rc**
- CLI, Python API, local dashboard — **rc**
- QA: static policy scan, integration and security suites, CI definition, acceptance matrix — **rc**

## 0.2.0 — measured baselines

- Owner-approved pull of `qwen2.5-coder:1.5b` (Q4_K_M) and the first real benchmark on
  `canvas-basic` (scripted vs model; single vs best-of-N vs refine), published in BENCHMARKS.md.
- Linux verification run (cgroup v2 memory limits for the sandbox worker).
- Vision-model evaluator (optional, LLaVA/moondream) as an extra evaluator component.

## 0.3.0 — learning, only if justified

- GRPO/LoRA experiment **only** if the 0.2 measurements show a best-of-N/refinement plateau
  (criteria in docs/research/GRPO_FEASIBILITY.md) and the owner approves the torch install and
  compute budget. Training runs out-of-process, separate from the inference runtime.

## Later

- Plugin SDK docs and a sample third-party provider package (entry point `forge.plugins`).
- Optional llama.cpp server provider; packaging (wheel, Windows installer).
