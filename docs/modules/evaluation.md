# forge.evaluation (owner: A5)

## Purpose

`forge.evaluation` scores sandboxed candidates and turns the scores into rewards. It also
defines versioned benchmark suites, runs them with full provenance, and does the statistics.
The core is stdlib-only. Pillow and NumPy are optional accelerators that give identical
results (tested both ways).

## Public API

```python
from forge.evaluation import (
    DefaultEvaluator, CompositeEvaluator,          # Evaluator implementations
    WeightedReward, GatedReward, DEFAULT_WEIGHTS,  # RewardFunction implementations
    BenchmarkSuite, load_suite, list_suites,       # suites ("smoke", "canvas-basic")
    capture_environment, capture_hardware, ExperimentTracker,
    run_suite, compare_experiments, render_markdown,
    Image, decode_png, encode_png, stats, image)
```

- `DefaultEvaluator(*, artifacts=None, reward=None)`: components `executed`, `checks`,
  `visual`, `safety`, `efficiency` (definitions in `evaluators.py` and BENCHMARKS.md). It
  never raises.
- `CompositeEvaluator(evaluators_or_(evaluator, weight), *, reward=None)`.
- `executed` counts every exception that escapes the program, also one the page marks as handled (see "What executed cleanly
  means" in `sandbox.md`). The rule is recorded as `evaluator.executed` in the experiment manifest. Records without it used the
  older rule, which missed suppressed errors; they are not recalculated, and comparing them with new ones is `unpaired`.
- `WeightedReward(weights=None)`, `GatedReward(gate="executed", inner=None)`.
- `load_suite(name_or_path)`, `list_suites()`. `BenchmarkSuite` has the contract fields
  plus `sha256` and `source` (both defaulted).
- `run_suite(generator, suite, *, store, optimizer, optimizer_factory, budget, repetitions, name, config,
  hardware, model_info, simulated, results_dir, sink, cancel) -> ExperimentRecord`
- `compare_experiments(a, b, trials_a, trials_b, *, varying="optimizer") -> dict` (B - A; `classification` is `paired`,
  `unpaired` or `invalid`, and inference is given only for `paired`; rules in `BENCHMARKS.md`, code in `_compare.py`).
  Which comparison supports which claim: `docs/research/COMPARING_STRATEGIES.md`.
  `reasons` lists `code`, `severity` (`invalid`, `unpaired`, `caution`), `experiment`, `message`, `details`.
- `check_results(exp, rows) -> list` (contradictions in one record) and `load_results(path) -> (exp, rows)`
- `forge.evaluation.stats`: `mean, stdev, median, percentile, bootstrap_ci, pass_at_k,
  paired_bootstrap, mean_interval, t_quantile, sign_test, sign_test_counts, cohen_d, paired_effect_size`
- `forge.evaluation.image`: `decode_png, decode_png_pure, encode_png, is_flat, is_blank,
  distinct_colors, color_coverage, mean_abs_diff, resize_nearest, edge_density`

Registry (registered on import): `evaluator/default` `f(config, *, artifacts)`,
`reward/weighted` `f(config)`, `reward/gated` `f(config)`. Factory options are read from
`config.extra`: `reward_weights` and `reward_gate`. The default evaluator uses the reward
named by `config.pipeline.reward`.

## Design decisions

- **Partial credit everywhere, a strict `passed`.** Rewards need a gradient for optimisers,
  so components give partial credit. `passed` needs everything fully met.
- **Vacuous components are 1.0.** A task with no checks or no visual expectation is not
  penalised. `details` says the component was vacuous.
- **Colours are compared after compositing onto white.** This matches the screenshot of a
  harness page with a white background. A transparent canvas counts as white, not black.
- **Canonical suite hash.** The sha256 is computed over sorted-key compact JSON, so CRLF
  checkouts do not change it. Hashes are pinned per version in
  `tests/evaluation/suite_hashes.json`.
- **Unit of analysis is the task.** Intervals are over tasks, not trials, so repetitions
  are not treated as independent tasks.
- **Intervals are Student's t** (`stats.mean_interval`), with a caution below `stats.MIN_TASKS` = 12 tasks and none at all if
  the tasks show no spread. Chosen by simulation, see `evidence/f7/`. `summarize_trials` still gives rows from 0.1.0rc2 and
  earlier their bootstrap intervals, so published summaries can be checked.
- **Seeds are per trial.** `trial_seed(task_id, repetition)` hashes both into a base seed, so it does not
  depend on suite order, strategy or run order. Sample `i` of a trial uses `base + i`. A plan in which two
  trials could share a seed is refused before any work.
  - *Pairing:* every built-in strategy starts from the same base seed. `PromptBandit` still learns across
    the trials of one benchmark, so its prompt choice (not its seeds) depends on task order. A custom optimizer without a
    `base_seed` or `seed` attribute cannot be paired; the run says so in its limitations.
  - *Recorded:* `config.seed_schedule` has all assignments. Each row has `repetition_seed` (assigned),
    `seed` (scored candidate, `null` if unknown), `candidate_seeds` (all samples) and `sandbox_seed`
    (`Math.random`, equal to the candidate's seed in the pipeline). Intervals use no random numbers;
    a bandit's `seed` drives only its arm choice.
  - *Replications:* `run_suite(..., replication="r2")` adds an identifier to the hash and gives another set of seeds;
    `None` keeps the formula and seeds above. It is recorded in `config.replication`, the manifest (`requested`,
    `effective.seeds`), every row, the journal, the events and the report. The scheme is then
    `per-task-replication-v1`. Identifiers are lower-case (`[a-z0-9][a-z0-9._-]{0,63}`); `default`, `none` and
    `null` are refused because they would look like no identifier. Seeds shared with the default plan or with
    another recorded replication are refused; terms and limits are in `BENCHMARKS.md`.
  - *Verified:* `config.seed_schedule.applied` is `false` until the run ends. It becomes `true` only if every planned
    trial finished and, for every candidate, three facts exist and are equal (`metrics.seed_audit`, `_seeds.py`):
    `planned` (base seed + position of the call), `delivered` (reported by the provider from the request it sends,
    once per attempt) and `recorded` (the seed on the candidate in the row).
    - Each candidate is `verified`, `mismatch`, `missing` or `unverifiable`, with a reason.
      `config.seed_schedule.verification` has the counts and the first 20 problems. Nothing is corrected, no trial is
      stopped and no score changes; the run gets a limitation and a log warning.
    - Delivery states: `received` (the server answered), `sent` (request written completely, no answer, for example a
      timeout), `failed` (not sent completely), `sending` (interrupted). Only the first two count as delivered.
    - A crashed trial keeps its audit; `recorded` then comes from the returned candidate or the request noted before the
      call (`recorded_from`). A trial cut short by a cancellation makes the run `incomplete`.
    - Sandbox seeds are separate (`given`, `recorded` per candidate) and do not decide `applied`. How `Math.random` and
      `crypto` derive from them is in `config.manifest.effective.sandbox.random_seeding`.
  - *Killed runs:* `<results file>.journal.jsonl` gets one line per trial, model call, delivery and finished row as it
    happens. It is removed once the results file holds everything, so a leftover journal marks a run that did not
    get that far. Lines survive the end of the process, not necessarily a power failure.
    The next runtime start on that home sets the experiment to `interrupted` and keeps its rows; see
    `docs/modules/core.md`, "Benchmark executions". The results file keeps its first content, with status `running`.
  - *Limits of verification:* it shows what was sent to the model server, not that the server used it. Providers must
    call `forge.models.report_delivery`; without it nothing is verified. A false report is not detected. Reports from a
    thread the generator starts itself are not seen, and an evaluator that calls a model through a reporting provider
    counts as an extra attempt. Runs without `verification` predate this: their `applied` was not checked.
  - *Limits:* the same config gives the same seeds, not necessarily the same model output. That also
    depends on the model digest, Ollama and llama.cpp versions, thread count and hardware.
- **Task ids are unique within a suite.** Seeds, rows and statistics are keyed by task id. `parse_suite` refuses
  duplicates in files, and `run_suite` refuses them in suites built in code, before any model call or saved record.
  Equal definitions are refused too; use `repetitions` to run a task again. The error names each id and its positions
  (`details["duplicate_task_ids"]`).
  - Ids are compared exactly, because nothing in FORGE normalises them: `a`, `A` and `a ` are different tasks with
    different seeds. Suite files allow only lower-case ids; suites built in code are not restricted.
- **Each benchmark owns its optimizer.** `run_suite` never runs the `optimizer` it is given. It works on a new
  one from `optimizer.fresh()` or `optimizer_factory()`, so overlapping runs cannot change each other's seeds
  or learning state, and a bandit starts every benchmark untrained.
  - *Checked before any work:* two optimizers are built and compared. If they share a mutable object with each
    other or with the original, keep state on the class, or differ (clock, unseeded random), the run is refused
    with a `ValidationError` that names the attribute. There is no fallback to the shared object.
  - *Custom optimizers* need a `fresh()` that returns a newly constructed object, or a factory. `cancel` is the
    one attribute that may be shared. To benchmark a pre-trained bandit, load its state inside a factory.
  - *Limits:* state in module globals, on disk or inside a C extension is not visible to the check. The
    generator and model provider are still shared.
- **The configuration is recorded before the run** in `config.manifest` (`_manifest.py`; contents and limits in
  `BENCHMARKS.md`). Requested, effective and unknown values are kept apart.
  - Components describe themselves with an optional `effective_config()` that returns JSON data. Optimizers get the
    budget as argument and may also define `settings()`, their constructor arguments. Without the method a component
    is recorded as `unknown`, never as a dump of its attributes, which could hold credentials.
  - An inherited `effective_config()` is recorded but marked incomplete, because a subclass may add settings.
- **Every trial has an outcome** (`_outcomes.py`): `completed`, `failed`, `timed_out`, `cancelled` or
  `infrastructure_failed`. The last two are left out of averages; they stay in the rows and counts. `infrastructure_error`
  decides whose fault a failure was, from the error code, the stage and `program_started` in sandbox errors. It reads the
  generator calls, not the strategy's result, so a strategy cannot hide a lost candidate. Definitions, bias warning and limits are in `BENCHMARKS.md`.
- **CPU-only is recorded, not assumed.** After each trial the provider is asked for the model's GPU memory (optional method
  `model_memory(model)`). `summary.model_memory.status` is `zero`, `nonzero`, `unknown` or `not_applicable` (scripted answers).
- **Failures are data.** A generator or optimizer exception becomes a row with reward 0 and
  the error dict. Only `cancel()` or `JobCancelled` stops a run (status `cancelled`).
- **Simulation is detected, not trusted.** A run is marked `is_simulated` if the caller
  says so, the config names the `scripted` provider or the `fake` sandbox, or any trial's
  `GenerationResult.provider` is `scripted`.
- **Hardware:** `forge.resources.detect_hardware()` is imported lazily. If it is missing,
  a platform-module profile is used, labelled in `notes`, and a limitation is added.

## Limitations / known gaps

- The pure PNG decoder rejects interlaced, 16-bit and sub-8-bit greyscale images with
  `EvaluationError`. Pillow handles those when installed.
- The pure-Python decoder and metrics loop over every pixel, so they are much slower than
  the Pillow/NumPy paths. Install `forge[vision]` for speed. No benchmark has been recorded.
- Suite checks were validated only against the harness **test double**. An integration
  test against A4's real harness (`build_harness`) is still needed (A7/A4). The double
  implements `colorFraction` as a per-channel (Chebyshev) tolerance after compositing onto
  white. If A4 uses a Euclidean distance or raw RGBA, re-validate the coverage checks.
- `PromptBandit` still learns a reward of 0 from a candidate lost to an outage, and refinement still gets feedback from it.
  Such a benchmark gives no inference, but outside a benchmark the bandit keeps the wrong lesson.
- `efficiency` uses sandbox wall time only. Model latency is recorded in the rows but not
  scored.
- `ExperimentRecord` has no dedicated field for model config, so it is stored in
  `config["model_config"]`. The results file has a top-level `model`.

## Tests

`py -3.13 -m pytest tests/evaluation -q`. Browser tests are marked `browser`; they start one
headless Chromium per module and close it afterwards.

## Contract change requests

1. `docs/INTERFACES.md` harness contract: specify the alpha handling and the distance metric
   of `colorFraction` (proposal: composite onto white, per-channel max-abs ≤ tolerance).
   Also specify that `pixel` returns raw canvas RGBA. Suite thresholds depend on this.
2. Optional: an `ExperimentRecord.model: Dict[str, Any]` field. This would replace
   `config["model_config"]`.
3. Optional: `BenchmarkSuite` in INTERFACES.md should list the extra defaulted fields
   `sha256` and `source`.
4. The A4 pipeline should expose `provider` as an attribute on `GenerationPipeline`.
   `run_suite` then records the provider version (for example Ollama) through
   `capture_environment(provider)` automatically.

## Dependencies

- stdlib only (zlib, struct, json, hashlib, random, importlib.resources/metadata)
- optional: Pillow (fast and complete PNG decoding), NumPy (vectorised metrics), and
  Playwright (browser validation tests only; one Chromium, at most about 300 MB, closed
  after each module)
