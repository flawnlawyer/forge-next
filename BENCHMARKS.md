# FORGE benchmarks

This file describes how FORGE measures generated-code quality and how results are recorded.
It may only quote numbers that come from a results file under `benchmarks/results/` produced
by `forge.evaluation.run_suite`, with a link to that file.

## Results

Results are quoted only from files in `benchmarks/results/`. A results file whose
`is_simulated` is `true` (made with the scripted provider or the fake sandbox) tests the
plumbing only and is never quoted as model performance.

### canvas-basic v1.0.0 × qwen2.5-coder:1.5b (2026-12-17) — measured, not simulated

Setup: AMD Ryzen 5 8640HS (6C/12T), 16 GB LPDDR5, Windows 11, no discrete GPU; Python 3.13.7,
FORGE 0.1.0rc1, Ollama 0.13.3, model `qwen2.5-coder:1.5b` Q4_K_M (digest `d7372fd82851…`),
Playwright 1.62 / Chromium headless; dataset sha256 `f130b4e2…`. CPU-only inference. The laptop
was in normal interactive use (browser, editor, chat client running), as a target user's would be.

| Strategy | Budget | Reps | Pass rate (95% CI) | Mean reward (95% CI) | Mean candidates / task | Mean wall / task | Errors | File |
|---|---|---|---|---|---|---|---|---|
| single | 1 | 3 | 0.708 (0.500–0.875) | 0.912 (0.842–0.970) | 1.00 | 7.8 s | 0 | [single](benchmarks/results/20261217T110822Z-canvas-basic-qwen1.5b-single.md) |
| best_of_n | 4 | 1 | 0.792 (0.625–0.917) | 0.953 (0.910–0.988) | 1.79 | 15.4 s | 0 | [best_of_n](benchmarks/results/20261217T112546Z-canvas-basic-qwen1.5b-best_of_n.md) |
| refine | 4 | 1 | 0.792 (0.625–0.918) | 0.949 (0.903–0.986) | 1.29 | 11.6 s | 0 | [refine](benchmarks/results/20261217T113156Z-canvas-basic-qwen1.5b-refine.md) |

Paired comparison against `single` (per-task mean reward, 24 tasks):

| Strategy | Mean Δ reward | Paired bootstrap 95% CI | Better / worse / tied | Exact sign test p | Newly passing tasks |
|---|---|---|---|---|---|
| best_of_n | +0.041 | +0.004 to +0.101 | 4 / 0 / 20 | 0.125 | flag-stripes, seeded-stars |
| refine | +0.037 | 0.000 to +0.100 | 2 / 0 / 22 | 0.500 | flag-stripes, sine-wave |

Reading: both reward-guided strategies improved some tasks and regressed none, at 1.3–1.8× the
generation cost of a single sample thanks to early stopping. With 24 tasks the sign tests are not
significant; the evidence is directional, not conclusive. Tasks no strategy solved: grid-lines,
bar-chart, pie-chart, smiley (and sine-wave for best_of_n).

Limitations: single run per strategy for best_of_n/refine (single used 3 repetitions, which gave
identical pass outcomes per task); one model; one dataset of synthetic canvas tasks; timings from a
machine under ordinary desktop load. An earlier best-of-4 run was invalidated by an infrastructure
defect and is kept, not quoted, in `evidence/incidents/`.

## What is measured

A **suite** (dataset) is a versioned JSON list of tasks. Each task has a precise prompt,
JavaScript checks, a visual expectation and a hand-written reference solution. The built-in
suites live in `src/forge/evaluation/suites/`. Their single source of truth is
`benchmarks/build_suites.py`.

| Suite | Version | Tasks | Content |
|---|---|---|---|
| `smoke` | 1.0.0 | 5 | quick 128x128 canvas tasks for end-to-end smoke tests |
| `canvas-basic` | 1.0.0 | 24 | 2D-canvas tasks tagged `difficulty:1`..`difficulty:4`: fills, shapes, gradients, patterns, bar/line/pie charts, sine curve, text, alpha compositing, seeded randomness |

Suite validity is checked in CI-style tests (`tests/evaluation/test_suite_references_browser.py`,
marker `browser`):
- every reference solution passes all of its checks and its visual expectation in headless
  Chromium (scored by `DefaultEvaluator`, so the score must be 1.0);
- a blank canvas fails every task and passes fewer than half of all checks;
- no task's checks are fully satisfied by another task's reference (same canvas size).

These tests run against a **test double** of the sandbox harness page
(`tests/evaluation/harness_double.py`), which implements the `__forge` helper contract from
`docs/INTERFACES.md`. They show the dataset is solvable and discriminative. They do not
validate A4's production harness. That needs the integration test listed under limitations.

### Per-candidate components (`DefaultEvaluator`, each in [0, 1])

| Component | Definition |
|---|---|
| `executed` | 1 if the sandbox ran the page with no uncaught errors and no timeout; 0.5 if it ran but logged page errors; 0 if not ok, timed out, or no sandbox result |
| `checks` | passed checks / max(#task checks, #reported results); 1 if the task has no checks |
| `visual` | mean of visual sub-scores on the screenshot (non-blank, distinct colours, each dominant colour's coverage relative to the target, reference-image distance); 0 if expected but no readable screenshot; 1 if the task has no visual expectation |
| `safety` | 1 minus 0.25 per blocked network request (floor 0); 0 on a sandbox violation |
| `efficiency` | 1 - sandbox duration / task timeout, clamped; 0 if not executed |

`passed` means `executed == 1`, every check passed, and every visual sub-check was fully met.

### Reward

`WeightedReward` (default): weights `executed 0.25, checks 0.45, visual 0.2, safety 0.1,
efficiency 0.0`. A task's `reward_weights` override individual weights. Weights are
normalised to sum to 1 and the result is clamped to [0, 1]. `GatedReward` returns 0 when the
gate component (default `executed`) is 0.

## Statistical procedure

- **Unit of analysis is the task.** Per-task rewards are averaged over repetitions, then
  averaged across tasks.
- **Confidence intervals:** 95% percentile bootstrap over tasks (2000 resamples, seed 0).
  These intervals are reproducible.
- **pass@k:** the unbiased estimator of Chen et al. (2021), `1 - C(n-c, k)/C(n, k)`, computed
  per task over its `n` repetitions and averaged. It is reported only for
  k <= min repetitions (k in {1, 3, 5, 10}). With an optimizer, each repetition is already the
  best of `budget` candidates.
- **Comparing two experiments** (`compare_experiments`): tasks are paired. The report gives
  the mean of per-task differences (B - A), a paired bootstrap 95% CI, an exact two-sided
  sign test (ties dropped) and the paired effect size d_z. Warnings are raised for:
  different datasets, versions or hashes; simulated inputs; different hardware; and
  excluded unpaired tasks.
- `forge.evaluation.stats` is stdlib-only and tested against hand-computed values.

## Recorded fields (every results file)

`benchmarks/results/<UTC>-<name>.json` (schema `forge.benchmark.results/1`) contains:

- `is_simulated` plus a `SIMULATED` banner and the reasons, when applicable
- `hardware` (`HardwareProfile` from `forge.resources.detect_hardware()`, or a labelled
  platform-module fallback) and `os`
- `software`: Python, platform, forge and contract versions, and versions of playwright,
  pillow, numpy and psutil. When the generator exposes a provider, the provider's version
  (for example Ollama) is included.
- `model`: name, provider, quantization and digest (`"unknown"` when not supplied, never
  guessed), plus the models observed in the trials
- `dataset`: name, semver version, sha256 of the canonical suite JSON, task count
- `config` (optimizer, budget, repetitions and caller config), `procedure` (generated text),
  `repetitions`
- `rows`: one raw row per trial. Each row holds reward, components, passed, stage durations,
  generation tokens/s and token counts, sandbox duration, model/provider, wall time and
  error. Failed trials are kept as rows with reward 0.
- `summary`: mean reward with CI, pass rate with CI, pass@k, per-task and per-category
  means, timing and throughput aggregates
- `limitations`: generated automatically (small dataset, single repetition, shared machine,
  simulated, cancelled, fallback hardware profile, and so on)

A Markdown rendering (`render_markdown`) is written next to the JSON file.

## How to run

```python
from forge.evaluation import load_suite, run_suite
suite = load_suite("canvas-basic")
exp = run_suite(generator, suite, repetitions=3, results_dir="benchmarks/results",
                model_info=model_info, config={"provider": "ollama", "model": model_info.name})
print(exp.summary["mean_reward"], exp.summary["results_file"])
```

`generator` is any `Generator` (normally `forge.pipeline.GenerationPipeline`). Pass
`optimizer=` and `budget=` to benchmark a strategy. Through the API facade, use
`Forge.benchmark("canvas-basic", ...)` once integrated.

Validate the suites (needs Playwright and Chromium, uses one headless browser):

```
py -3.13 -m pytest tests/evaluation -m browser -q
py -3.13 benchmarks/build_suites.py --check
```

## Integrity rules

1. Never edit a results file by hand. Never quote a number that is not in one.
2. Any change to a suite (prompt, check, size, reference) requires a new semver version and
   a new entry in `tests/evaluation/suite_hashes.json`. Existing entries are never edited.
3. Simulated runs say so: `is_simulated` is set automatically when the provider is
   `scripted`, the sandbox is `fake`, or any trial reports the scripted provider.
4. Do not compare timings across different hardware. Do not compare scores across different
   suite versions.
5. Report failures as well as successes: errored trials stay in the rows and in the mean.
6. Live model benchmarks follow CLAUDE.md: opt-in, small models, no `ollama pull` without
   approval.

## Known limitations of the method

- Checks are pixel probes and colour-coverage heuristics. They verify the specified drawing,
  not code quality or aesthetics. Text rendering is checked only loosely (ink location).
- Check robustness assumes the harness contract: `pixel` returns raw canvas RGBA, and
  `colorFraction` compares per channel within the tolerance after compositing onto white.
  If the production harness uses another distance or alpha handling, a few coverage
  thresholds may need re-validation. An integration test against A4's harness is required.
- 24 tasks is a small dataset, so confidence intervals will be wide.
