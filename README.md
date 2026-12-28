# FORGE — Framework for Optimized Resource-Constrained Generative Execution

FORGE is a CPU-first, offline-capable framework for generative execution on modest hardware.
It turns a prompt into JavaScript with a **local** model, runs that code in a **locked-down
headless browser** inside OS-level resource limits, captures what it draws, **scores** the result
against deterministic checks, and uses those scores to **pick or improve** candidates — all under an
explicit CPU/memory budget.

```
prompt → local model (Ollama) → code extraction → sandboxed Chromium (Job Object limits)
       → screenshot artifact → evaluation → reward → optimisation (best-of-N / refine / bandit)
```

Status: **0.1.0rc3 — release candidate.** See [CHANGELOG.md](CHANGELOG.md) and
[docs/ACCEPTANCE.md](docs/ACCEPTANCE.md) for what is verified.

> **Security notice: 0.1.0rc1 is affected.** Generated code can open network connections in the release tagged
> `v0.1.0rc1`. Do not use it to run code from a model. See
> [SECURITY.md](SECURITY.md#security-notice-network-isolation-in-010rc1).

## Why

- **No GPU, no cloud.** Designed and measured on a Ryzen 5 8640HS laptop with 16 GB RAM and an
  integrated GPU; nothing requires a dedicated GPU or network access.
- **Resource-aware by construction.** Hardware detection → derived budget → admission control for
  every job, model load and browser instance. Measured, not assumed: see `evidence/`.
- **Generated code is treated as hostile.** It runs only in Chromium, which the operating system keeps off the network (Windows and
  Linux; on macOS the sandbox does not start), with a strict CSP, timeouts, and on Windows a worker process confined by a Job Object (memory cap,
  job-wide CPU-time cap with ≤ 15.6 ms measured overshoot, kill-on-close for the whole tree).
- **Honest evaluation.** Versioned benchmark suites with reference solutions validated in a real
  browser; every benchmark result records hardware, software versions, model digest, procedure,
  repetitions and raw rows. Simulated runs are labelled as such.

## Install

Python 3.11+ (3.13 recommended). The core is standard-library only.

```
pip install -e .                 # core
pip install -e ".[all,dev]"      # + playwright, psutil, pillow, numpy, pytest
python -m playwright install chromium
```

On Linux use `playwright install --with-deps chromium`. Ubuntu 23.10 and later also need an AppArmor profile, otherwise the sandbox
refuses to start: see [docs/modules/sandbox.md](docs/modules/sandbox.md#linux). On macOS the sandbox does not start.

Local models via [Ollama](https://ollama.com). Default coding model (≈1 GB, Q4_K_M):

```
ollama pull qwen2.5-coder:1.5b
```

## Quick start

```
forge doctor                                   # environment, hardware tier, limits self-test
forge run "draw a red square in the centre"    # one task end-to-end
forge run --strategy best_of_n --budget 4 "draw a checkerboard 8x8"
forge bench run smoke                          # benchmark suite → results JSON
forge dashboard                                # local dashboard on http://127.0.0.1:8765
```

Python API:

```python
from forge import open_forge

with open_forge() as f:
    run = f.run_task("draw a blue circle", strategy="refine", budget=3)
    print(run.best.reward, run.best.sandbox.screenshot.path)
```

Add `--out DIR` to save the generated `.js` and the `.png` screenshot.

Run fully offline without a model (deterministic, labelled `scripted`):
`FORGE_MODELS_PROVIDER=scripted forge run "draw a red square"`.

Scoring note: a free-text prompt has no task checks, so its reward only says the code ran,
stayed inside the sandbox and drew something non-blank. Precise scores need a task with checks
(`forge run --task task.json`, or the benchmark suites).

## Architecture

| Module | Responsibility |
|---|---|
| `forge.contracts` | shared types, protocols, errors, plugin registry, config schema |
| `forge.resources` | hardware discovery, telemetry, budgets, admission governor, process limits |
| `forge.runtime` / `forge.storage` | job lifecycle, DAG, cancellation, checkpoints, recovery, SQLite |
| `forge.models` | Ollama and scripted providers, catalog, memory estimates, model manager |
| `forge.sandbox` / `forge.artifacts` | Playwright sandbox worker, harness page, content-addressed artifacts |
| `forge.pipeline` | prompt → generate → extract → sandbox → evaluate → reward |
| `forge.evaluation` | PNG metrics, evaluators, rewards, suites, statistics, benchmark runner |
| `forge.optimize` | single, best-of-N, iterative refinement, prompt bandit, GRPO dataset export |
| `forge.api` / `forge.cli` / `forge.dashboard` | stable Python API, CLI and local dashboard on that API |

Details: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/INTERFACES.md](docs/INTERFACES.md),
decisions in [docs/adr/](docs/adr/), per-module notes in [docs/modules/](docs/modules/).

## Measured so far (this machine; raw data linked)

| What | Result | Evidence |
|---|---|---|
| qwen2.5-coder:1.5b Q4_K_M decode on CPU (Ollama 0.13.3) | ~30–36 tokens/s, cold load ~1.4 s, runner ~1.2 GB working set (noisy: measured under parallel load) | `evidence/models/` |
| Job Object CPU-time cap 1.0 s | stopped at 1.000–1.016 CPU-s | `evidence/resources/` |
| Job Object memory cap | allocation fails at the cap | `evidence/resources/` |

| canvas-basic (24 tasks), qwen2.5-coder:1.5b | pass rate: single pass@1 0.597, best-of-4 0.792, refine 0.792 (oracle verifiers; +0.19 vs a single sample, sign test p = 0.003) | [BENCHMARKS.md](BENCHMARKS.md) |
FORGE makes **no** efficiency claims relative to other systems.

## Documentation

[DEVELOPMENT.md](DEVELOPMENT.md) · [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) ·
[ROADMAP.md](ROADMAP.md) · [BENCHMARKS.md](BENCHMARKS.md) · [docs/research/](docs/research/)

## History

FORGE M0 (repository `flawnlawyer/forge`) was a Windows feasibility study whose measurements
shaped the resource-limit design; its evidence is preserved in `evidence/m0/` (ADR 0001).

## License

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 Ayush Ojha (flawnlawyer) and Mamata Ghimire.
