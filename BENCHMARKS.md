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
Playwright 1.62 / Chromium 151 headless; dataset sha256 `f130b4e2…`. CPU-only inference. Load was not
controlled: ordinary desktop applications were open, so wall times are indicative only.

**Primary metric: pass rate** (all checks and visual expectations met). Reward is secondary.

| Strategy | Budget | Seeds | Pass rate (95% CI) | Mean reward | Samples total (on failing tasks) | File |
|---|---|---|---|---|---|---|
| single, pass@1 | 1 | 0,1,2 per task | 0.597 (0.458–0.736, task bootstrap) | 0.820 | 72 | [single](benchmarks/results/20261217T120853Z-canvas-basic-qwen1.5b-single.md) |
| single, pass@3 | — | 0,1,2 | 0.833 | — | 72 | same file |
| best_of_n | 4 | 0–3, T = 0.2/0.6/0.8/0.8 | 0.792 (0.578–0.929, exact) | 0.953 | 43 (20 on 5 tasks) | [best_of_n](benchmarks/results/20261217T112546Z-canvas-basic-qwen1.5b-best_of_n.md) |
| refine | 4 | feedback rounds, patience 1 | 0.792 (0.578–0.929, exact) | 0.949 | 31 (10 on 5 tasks) | [refine](benchmarks/results/20261217T113156Z-canvas-basic-qwen1.5b-refine.md) |

Paired by task against single-shot pass@1 (mean over the three seeds):

| Strategy | Δ pass rate (paired bootstrap 95% CI) | Tasks better / worse | Exact sign test p | Δ reward (95% CI) |
|---|---|---|---|---|
| best_of_n | +0.194 (+0.097 to +0.306) | 12 / 1 | 0.0034 | +0.133 (+0.078 to +0.194) |
| refine | +0.194 (+0.069 to +0.306) | 12 / 1 | 0.0034 | +0.129 (+0.070 to +0.191) |

Reading: against an average single sample, both strategies raise the pass rate by about 19 points.
**Both use oracle verifiers** (selection and feedback read the task's own checks), and best-of-4 does
not exceed three independent oracle-scored samples (pass@3 = 0.833). Refinement reaches the same pass
rate with half the samples on failing tasks. Unsolved by every strategy: grid-lines, bar-chart,
pie-chart, smiley.

Reproducibility: the corrected single-shot run reproduced the seed-0 pass/fail outcome of the earlier
run on 24/24 tasks. The earlier single-shot file (seed 0 only, repetitions identical by a runner bug)
is kept in `evidence/superseded/`; an earlier best-of-4 run invalidated by an infrastructure defect is
kept in `evidence/incidents/`. Neither is quoted as a result.

Limitations: one model, one 24-task synthetic suite written by the authors (17 tasks are solved by
every strategy, so comparisons rest on 7), single runs of best_of_n/refine, uncontrolled machine load.

> **Note added 2026-12-27. The text and numbers above are as published.** Read the differences between strategies as
> descriptions only, and do not rely on their intervals or p-values: all tasks shared the same seeds, and three
> single-shot repetitions were compared with one run of the others. Of the +0.194, +0.111 comes from starting at seed 0
> and +0.083 (2 tasks) from later candidates; 10 of the 12 "better" tasks used one candidate. Explanation and a fair
> design: [COMPARING_STRATEGIES.md](docs/research/COMPARING_STRATEGIES.md). The paper was corrected in
> version 2: [paper-statistics-correction.md](docs/reviews/paper-statistics-correction.md).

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
| `executed` | 1 if the sandbox ran the page with no uncaught errors and no timeout; after 0.1.0rc2, errors that the page marks as handled count too (audit F3); 0.5 if it ran but logged page errors; 0 if not ok, timed out, or no sandbox result |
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
- **Seeds:** each (task, repetition) has its own base seed, the same for every strategy
  (`config.seed_scheme = per-task-v1`; assignments in `config.seed_schedule`, seeds used in every row).
  `config.seed_schedule.applied` is true only if the planned seed, the seed the provider sent and the recorded seed
  were compared and agree for every candidate; see `verification` beside it and `seed_audit` in each row. It does not
  prove that the model server used the seed.
  Results recorded before this scheme have no `seed_scheme`: all their tasks shared seeds, so tasks were
  less independent than the intervals and the sign test assume. New runs do not repeat those seeds; use tag
  `v0.1.0rc1` to rerun them.
- **Repetition, repeat, replication** are three different things:

  | | Model seeds | What it adds |
  |---|---|---|
  | *repetition* (`repetitions=n`) | different for each repetition of a task, within one run | within-task variation |
  | *repeat*: the same run again, with the same replication identifier or again without one | the same | a check that the result reproduces; **not new evidence** |
  | *replication* (`replication="r2"`, CLI `--replication r2`) | different from the default and from other identifiers | new model samples for the same tasks |

  Do not pool repeats or count them as separate observations. A replication has new seeds, but a different identifier
  alone does not make results statistically independent:
  - *What is guaranteed:* with an identifier the base seed is
    `int(sha256('forge-trial-replication|' + compact JSON of [replication, task id, repetition]).hex[:16], 16) % 2147418112`.
    Without one the formula is the earlier one, unchanged. A run is refused if any of its planned seeds (base seed to
    base seed + budget - 1) is also in the default plan of the same size or in a recorded run of the same suite with
    another identifier in the same store. `config.seed_schedule.compared_with` says how many runs were searched.
  - *How likely a collision is:* seeds are 31-bit, so identifiers can collide. For plans of `n1` and `n2` trials with
    `w1` and `w2` seeds each, about `n1 * n2 * (w1 + w2 - 1) / 2147418112` pairs overlap by chance: about 0.00001
    for two runs of `canvas-basic` with 3 repetitions and budget 3.
  - *What is not checked:* runs in other stores, runs that start at the same moment, and records without a seed plan.
    `forge.evaluation.shared_seeds(a, b)` compares any two experiment records afterwards.
  - *What stays the same:* the tasks, model, machine and prompts, and a bandit's own arm-choice seed. More
    replications narrow the uncertainty from sampling, not the uncertainty from having few tasks, so tasks remain
    the unit of analysis.
- **Cancelled trials** (runs recorded after 2026-12-27) and **infrastructure failures** (after 0.1.0rc2). Each row has an `outcome`:

  | Outcome | Meaning | In the averages? |
  |---|---|---|
  | `completed` | ran to its end, right or wrong | yes |
  | `failed` | no candidate, a recorded error, or a program that did not run cleanly | yes |
  | `timed_out` | the scored candidate or the whole trial ended at a time limit | yes |
  | `cancelled` | stopped from outside before the strategy was done; the result is partial | **no** |
  | `infrastructure_failed` | at least one candidate was lost to the browser, model server, admission control, storage or scoring code | **no** |

  - `summary.trial_outcomes` counts these five and `not_started`; together they are all planned trials.
    `summary.denominators` gives the tasks and trials behind each average.
  - Nothing is discarded. A cancelled trial keeps its row, partial reward, candidates and seeds, or, if nothing came
    back, `summary.interrupted_trial`. `summary.missing_results` lists all of them, and the run has status `cancelled`.
  - **Leaving them out can bias a result.** Slow or difficult tasks are more likely to be cut short, which makes the
    averages look better. Reports say so and give the pass rate over all planned trials if every missing trial had
    failed, and if every one had passed. These are limits, not an estimate or a confidence interval.
  - A run with cancelled trials is never `paired` in a comparison. An outcome that does not fit the row's seed audit or the
    counts makes the record `invalid`.
  - When a time limit on the whole benchmark job stops it, FORGE sees a cancellation, so the trial in progress is `cancelled`.
  - **Infrastructure failures** say nothing about the strategy. The row keeps its reward and lists them in
    `infrastructure_failures` (candidate, stage, code, message); the summary, limitations and report name them. The run
    stays `completed`, but a comparison with such a run is never `paired`: no interval, p-value or effect size.
    - One lost candidate is enough, even if another one passed. Keeping only trials that passed in spite of an outage
      would select by result.
    - Only what the generated program *cannot* have caused counts: an unavailable sandbox, a worker that failed or timed
      out before the program began, isolation that could not be confirmed after a clean run, an unreachable or failing
      model server, refused admission, storage errors, and errors of the evaluator or of reading its screenshot.
    - A wrong, crashing or endless program, and a worker that dies or reaches its memory or time limit while a program
      runs, is a result as before. If somebody else kills the worker at that moment, FORGE cannot tell and counts `failed`.
      The same holds for a model that is too slow and for unexpected exceptions raised by a strategy or custom generator.
  - Older results have no `outcome` and are not recalculated. In a comparison, an outage that an older row shows by its
    error code is named too, and prevents inference.
- **Confidence intervals** (runs recorded after 0.1.0rc2): 95% Student's t over tasks, cut at the possible range (0 to 1; -1 to 1
  for differences). Up to 0.1.0rc2 it was a percentile bootstrap (2000 resamples, seed 0), which is too narrow with few tasks. The
  published results and their intervals were made with it and are not recalculated.
  - *Evidence:* a simulation with seven populations and 2 to 30 tasks, not counting samples without any spread (`tools/interval_coverage.py`, raw output and table in
    [evidence/f7](evidence/f7/README.md)). An interval called 95% should miss the true mean in 5% of samples. In the worst population
    the bootstrap missed it in 18.7% (5 tasks), 12.4% (10) and 7.7% (24), Student's t in 8.8%, 7.9% and 6.6%.
  - *Fewer than 12 tasks:* the interval is given with a caution (`summary.intervals.cautions`, `few_tasks` in a comparison). From 12
    tasks on, Student's t missed at most 7.4% in every simulated population. It is still not exactly 95%.
  - *No interval* is given for one task, or if all tasks have the same value or difference: that says nothing about the spread.
  - The simulation draws tasks independently from one population. Real tasks are chosen, not drawn, so the interval is a
    description of the uncertainty under that assumption.
- **pass@k:** the unbiased estimator of Chen et al. (2021), `1 - C(n-c, k)/C(n, k)`, computed
  per task over its `n` repetitions and averaged. It is reported only for
  k <= min repetitions (k in {1, 3, 5, 10}). With an optimizer, each repetition is already the
  best of `budget` candidates.
- **Comparing two experiments** (`compare_experiments`): the result has a `classification`, and `reasons` for it.

  | Classification | Meaning | Numbers given |
  |---|---|---|
  | `paired` | same task definitions, repetitions and verified seeds, complete runs, and every condition except the one under study recorded and equal | mean of per-task differences (B - A), 95% CI (Student's t over tasks), exact two-sided sign test (ties dropped), paired effect size d_z |
  | `unpaired` | both records are sound, but pairing is not justified or cannot be shown | differences and means as a description; no interval, p-value or effect size |
  | `invalid` | a record contradicts itself: duplicate or missing rows, a summary or seeds that do not fit the rows, an altered manifest | none |

  - `varying` declares the factor under study, `"optimizer"` (default) or `"model"`. It may differ; model, sampling,
    evaluator, reward, scoring, sandbox, prompts, their code and the model server version must otherwise match.
  - An equal replication identifier is never enough. Different identifiers, or one against the default seeds, are
    `unpaired`. What a record does not say counts as "cannot be shown", so results without a manifest are `unpaired`.
  - *Cautions* do not change the class but belong next to the numbers: unequal candidate budgets, strategies that learn
    from task to task, simulated runs, other hardware, settings nobody could determine, and repeats of one configuration.
  - `paired` says that the design allows a paired test. It does not say that the difference has one cause or that tasks
    are a random sample.
  - `load_results(path)` reads results files of any age, `check_results` lists the contradictions in one of them, and
    reports of damaged records carry a warning at the top. Nothing is repaired. This is an integrity *consistency* check,
    not cryptographic proof of authenticity: a file that was fabricated consistently can pass.
    Confidence intervals, pass@k and timings in the summary are not recomputed.
    Score components must give the recorded reward, which can be recomputed for FORGE's own rewards, and must fit
    `summary.mean_components` (runs after 0.1.0rc2). Without a manifest and that field, as in the published results, a changed
    component is not noticed.
  - The comparison published above was computed before these rules. Its files have no manifest or seed plan and three
    repetitions against one, so `compare_experiments` now classifies it as `unpaired`: it reproduces the differences,
    but no longer gives the intervals and p-values.
  - Best-of-N includes the single-shot candidate and has more attempts, so comparing the two does not isolate selection.
    Use equal candidate budgets for that; see [COMPARING_STRATEGIES.md](docs/research/COMPARING_STRATEGIES.md).
  - Replications of a Thompson-sampling bandit share the bandit's own seed. They are not independent runs of it.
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
- `rows[].metrics.model_memory` and `summary.model_memory` (runs after 0.1.0rc2): GPU memory of the loaded model as Ollama reports it
  (`/api/ps`, `size_vram`), asked once after each trial. A nonzero or unknown value is a limitation of the run. `zero` means
  zero at those moments. The published results have no such value, so CPU-only use is inferred for them, not recorded.
- `summary`: mean reward with CI, pass rate with CI, pass@k, per-task and per-category
  means, timing and throughput aggregates
- `limitations`: generated automatically (small dataset, single repetition, shared machine,
  simulated, cancelled, fallback hardware profile, and so on)

A Markdown rendering (`render_markdown`) is written next to the JSON file.

### The experiment manifest (`config.manifest`)

Runs recorded after v0.1.0rc1 also contain a manifest, written before the first model call. The published
results above predate it, so what it would have said about them is not known.

| Section | Contents |
|---|---|
| `requested` | what the caller passed: strategy settings, budget, repetitions, model; omitted values are `null` |
| `effective` | what the run used: optimizer settings and initial state, model, provider, sampling parameters and where each came from, prompt templates, sandbox, evaluator, reward, scoring, and the tasks in run order with their planned seeds |
| `environment` | software versions, hardware, FORGE commit, whether the code differed from it, hash of the package |
| `unknown` | every value that could not be determined, with the reason; nothing is guessed |

Each task lists `requested_timeout_s`, `effective_timeout_s` (after the `sandbox_timeout_s` cap) and
`killed_after_s`, when the host kills a program that does not end. Capped tasks are named in the limitations.

`config_fingerprint` hashes `effective`; `environment_fingerprint` hashes `environment`. The same settings give the
same text and the same fingerprints. Each row adds `candidate_requests`: the seed, temperature and prompt variant
asked for, noted before each call, and what the pipeline built from them. `candidates` counts what came back.
For a bandit, `initial_state` plus the (prompt variant, reward) pairs in row order reproduce all its learning.

A run that crashes keeps all of this. With a store or a results directory, the manifest and the planned seeds are
saved before the first trial, so even a killed process leaves them, with status `running`.

### What the record is and is not enough for

**Reproducing the configuration is not reproducing the execution.** The manifest lets you set up the same experiment.
It does not promise the same model output, even with equal fingerprints:

- Ollama and llama.cpp can produce different text for the same seed across versions, thread counts, CPU or GPU
  back ends, and batching or caching states.
- Ollama does not report the defaults it applies to options that FORGE does not send (for example `top_p`,
  `num_ctx`, `repeat_penalty`). They are recorded when the model file sets them and are `unknown` otherwise.
  Server environment variables are not visible either.
- Without a model digest, a model name alone does not identify the weights.
- With `uncommitted_changes: true`, the commit does not identify the code. The package hash can confirm a copy
  but cannot recreate it.
- Plugin classes without `effective_config()` are `unknown` apart from their class and file hash. For an optimizer
  a hash of its state is added, which shows that two differ but not how.
- Timing, memory pressure and background load are not controlled, and a timeout changes a result.

To repeat a run as closely as possible: check out the commit with no local changes, confirm both fingerprints, and
compare `unknown` before trusting the match.

### Runs at the same time

Only the optimizer is private to a benchmark. **Experiments in one process are not completely isolated:** the model
provider, sandbox, evaluator and reward objects are shared. In particular, a `ScriptedProvider` given a list of
responses hands them out in call order, so overlapping runs change which response each trial gets. Run experiments
one at a time when that matters. A bandit also learns from trial to trial, so its results depend on task order.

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
5. Report failures as well as successes: errored and timed-out trials stay in the rows and in the mean. Cancelled trials
   stay in the rows and are counted, but are not in the mean.
6. Live model benchmarks follow CLAUDE.md: opt-in, small models, no `ollama pull` without
   approval.
7. Task ids are unique within a suite. A benchmark with duplicates is refused before it starts.

## Known limitations of the method

- Checks are pixel probes and colour-coverage heuristics. They verify the specified drawing,
  not code quality or aesthetics. Text rendering is checked only loosely (ink location).
- Check robustness assumes the harness contract: `pixel` returns raw canvas RGBA, and
  `colorFraction` compares per channel within the tolerance after compositing onto white.
  If the production harness uses another distance or alpha handling, a few coverage
  thresholds may need re-validation. An integration test against A4's harness is required.
- 24 tasks is a small dataset, so confidence intervals will be wide.
