# forge.optimize (owner: A6 Optimize)

Inference-time optimisation strategies that use rewards to pick or improve candidates, a
feedback builder for refinement, and GRPO **data export** (no training). Standard library only.

## Public API

```python
from forge.optimize import (SingleShot, BestOfN, IterativeRefinement, PromptBandit,
                            build_feedback, FeedbackLog, group_advantages,
                            export_grpo_dataset, grpo_rows, create_optimizer)

SingleShot(*, seed=0, cancel=None)
BestOfN(n_default=4, threshold=0.99, *, temperatures=(0.2, 0.6, 0.8), base_seed=0, cancel=None)
IterativeRefinement(max_rounds=3, threshold=0.99, patience=1, *, temperature=None, base_seed=0,
                    feedback_chars=1200, cancel=None)
PromptBandit(variants=None, algorithm="ucb1", seed=0, *, base_seed=None, threshold=0.99,
             exploration=sqrt(2), temperature=None, cancel=None)
    .select_arm() / .update(variant, reward) / .stats() / .best_arm()
    .state_dict() / .load_state_dict(d) / .save(path) / .load(path)

opt.optimize(task, generator, *, budget, run_id, sink=None, cancel=None) -> PipelineRun
opt.fresh() -> new optimizer, same settings, nothing learned   # what a benchmark runs on
opt.settings() -> dict          # constructor arguments; fresh() is built from them
opt.effective_config(budget) -> dict   # what a run uses; for the bandit, also its current state

build_feedback(candidate, *, max_chars=1200) -> str
FeedbackLog(path=None).append(task, candidate, reward=None, components=None); .rows(); .export_jsonl(path)
group_advantages(rewards, eps=1e-6, *, ddof=0) -> list[float]
grpo_rows(runs, *, min_group_size=2, eps=1e-6, ddof=0) -> list[dict]
export_grpo_dataset(runs, path, *, min_group_size=2, eps=1e-6, ddof=0) -> int
```

Registry (`REGISTRY`, kind `optimizer`, registered on `import forge.optimize`): `single`,
`best_of_n`, `refine`, `bandit`, each `f(config: ForgeConfig)`. Defaults read
`config.pipeline.budget` (best_of_n: `n_default = budget` if > 1 else 4; refine:
`max_rounds = budget − 1` if > 1 else 3). Optional constructor overrides from
`config.extra["optimize"][<name>]` (a dict of kwargs; unknown keys → `ConfigError`).

## Behaviour common to all strategies

- `budget` is the hard cap on generator calls; must be an `int >= 1` (else `ValidationError`).
  `BestOfN` / `IterativeRefinement` also accept `budget=None` (use their defaults).
- **Best** = highest reward (`candidate.reward`, clamped to [0, 1]; NaN/inf → 0). Ties keep the
  **earlier** candidate. Deterministic given a deterministic generator.
- **Generator errors:** any exception other than `JobCancelled` (and a non-`Candidate` return) is
  converted into a candidate with reward 0, `evaluation.details["error"]` = the error dict
  (`ForgeError.to_dict()`, or code `generator_exception` with `"Type: message"` truncated to 500
  chars), and a failed `generate` `StageRecord`. The loop continues; the run is always returned.
  Refinement turns such a failure into feedback for the next round.
- **Cancellation:** `cancel` (constructor attribute, or `optimize(..., cancel=)` which overrides it)
  is polled before every candidate; a raising callback is treated as "not cancelled". A generator
  raising `JobCancelled` also stops the loop. In both cases the partial run is **returned** (not
  raised) with `config["stopped_reason"] == "cancelled"` and `config["cancelled"] is True`. A
  generator call already in progress is not interrupted — the pipeline's own `cancel` handles that.
- **Events** (to `sink`, failures swallowed): `optimize.candidate` per candidate with
  `candidate_id, index, seed, temperature, prompt_variant, parent_id, feedback_chars, reward,
  strategy, task_id, best_id, best_reward, improved`; `optimize.done` with `strategy, task_id,
  best_id, best_reward, n_candidates, budget, stopped_reason`. `run_id` and `stage="optimize"` set.
- `PipelineRun.config` holds the strategy parameters, `budget`, `stopped_reason`
  (`done | budget | threshold | plateau | max_rounds | no_feedback | cancelled`), `cancelled`, and
  `trace` (per-candidate seed/temperature/variant/parent/feedback length/reward). `PromptBandit`
  adds `prompt_variants` (candidate id → variant — `Candidate` has no variant field) and `arm_stats`.

## Strategies

- **SingleShot** (`single`): one call, seed 0, generator-default temperature.
- **BestOfN** (`best_of_n`): seeds `base_seed + i`, temperature `temperatures[i]` (last repeats):
  first sample near-greedy, later ones explore. Early stop when best ≥ `threshold`.
- **IterativeRefinement** (`refine`): round 0 plain; round k uses `build_feedback(best)` and
  `parent_id = best.id`, seed `base_seed + k`. Feedback is always derived from the *best* candidate
  so far, not the latest. At most `min(budget, 1 + max_rounds)` calls. Stops on threshold,
  `patience` consecutive rounds without strict improvement, or empty feedback (nothing actionable).
- **PromptBandit** (`bandit`): arms = prompt variants (default `default, concise, stepwise`).
  UCB1 (unplayed arms first in declared order, then mean + c·sqrt(ln N / n)) or Thompson sampling
  with Beta posteriors updated fractionally (alpha += r, beta += 1 − r), seeded `random.Random`.
  Stats persist across `optimize` calls on the same instance; generator seeds are a global pull
  counter (distinct across tasks). `state_dict()` includes arm stats, counters and RNG state, so a
  restored bandit continues identically. `threshold`/`temperature` are configuration, not state.
  Thread-safe (internal lock), but concurrent tasks on one instance interleave arm statistics.
- **`fresh()`** calls the constructor with the current settings. It raises `ValidationError` instead of losing
  something: for a subclass without its own `fresh()`, or an attribute the constructor does not set. A bandit
  restarts from its constructor arguments, whatever it has learned or loaded since.

## Comparing strategies

With the same base seed, `single`, `best_of_n` and `refine` start from the same request (at the default temperature 0.2).
The other two add attempts and keep the best according to the task's own checks, so on the reward they cannot lose to
`single`. That difference does not show that selection or feedback works. For equal budgets, a select-first control and
a check-free selector, see [COMPARING_STRATEGIES.md](../research/COMPARING_STRATEGIES.md). `threshold` above 1 turns
off early stopping in `best_of_n`. Thompson-sampling replications share the bandit's own `seed`.

## Feedback (`build_feedback`)

Deterministic bullet list prefixed by `The previous attempt scored X.XX/1.00. ...`, in order:
generation failure; extraction failure (asks for one ```javascript block); sandbox timeout
("avoid infinite loops ... requestAnimationFrame"); sandbox violation / other sandbox error;
first 3 page errors (160 chars each, `(+n more)`); first 5 failed checks with expression and
observed value or error; blocked network requests ("no network access", 2 URLs); visual
component < 1 (uses `evaluation.details["visual"]` failures/reason if present). If none apply
but reward < 1: the 3 weakest components. Perfect candidates → `""`. All quoted values are
untrusted: ANSI escapes and control/format characters (incl. bidi overrides) removed, whitespace
collapsed; total length ≤ `max_chars` (cut at a line boundary when possible, suffix `...`).

## GRPO export

`group_advantages`: `(r − mean) / (std + eps)`, population std by default (`ddof=1` for the sample
std that `torch.std` / TRL use); zero-variance groups and singletons → zeros; non-finite rewards →
`ValidationError`. `export_grpo_dataset` writes one JSONL row per group (same run, same prompt text,
same model; failed generations skipped; groups < `min_group_size` dropped), atomically:
`{prompt, completions, rewards, advantages, task_id, model, meta}` with `meta.format =
"forge-grpo/1"`. TRL's `GRPOTrainer` samples online and computes rewards via reward functions, so
the file is a prompt dataset (`prompt` column; `task_id` forwarded to reward functions) plus
pre-scored groups for offline analysis — not a drop-in offline trainer input. Training is out of
scope for FORGE core; see `docs/research/GRPO_FEASIBILITY.md` (recommendation: do not train now).

## Tests

`py -3.13 -m pytest tests/optimize -q` → `80 passed` (fake generators only; no models/browsers;
< 1 s). `py -3.11 -m compileall -q src/forge/optimize` OK (pytest is not installed for 3.11 here).
Coverage: single; best-of-N max/budget/early-stop/tie-break/seeds/temperature schedule/NaN;
refinement feedback + lineage, best-not-latest parent, plateau, threshold, budget, no-feedback,
error-to-feedback; bandit convergence (UCB1 and Thompson, 80 tasks × 3 pulls, seeded noisy arms),
determinism, save/load continuation, bad-state rejection; cancellation (kwarg, attribute,
generator `JobCancelled`, raising callback); events; broken sink; generator exceptions and
garbage returns; feedback per failure type, control chars, `max_chars` bound; GRPO math, zero
variance, grouping, JSONL validity, unicode; registry factories and config overrides; PipelineRun
JSON round-trip.

## Limitations

- No integration test with the real `GenerationPipeline` (built in parallel by A4); only the
  `Generator` protocol is exercised. Assumes the pipeline accepts variants `default`, `concise`,
  `stepwise`; an unknown variant is the pipeline's error and would be scored 0 here.
- Bandit statistics live in the optimizer instance; if `forge.api` creates a fresh optimizer per
  run via the registry, nothing is learned across tasks unless it caches the instance or persists
  `state_dict()` (see contract requests).
- No in-flight cancellation of a generator call; no parallel candidate generation (by design:
  1 browser, 1 model on this machine).
- Reward ranking trusts `EvalResult.score`; no statistical re-scoring of noisy rewards.

## Contract change requests

1. `Optimizer.optimize` protocol: add `cancel: Optional[Callable[[], bool]] = None` keyword
   (implemented here as an extra kwarg + attribute; the protocol does not declare it).
2. `Candidate`: add `prompt_variant: Optional[str] = None` (currently tracked in
   `PipelineRun.config["prompt_variants"]` / `trace`).
3. A place to persist optimizer learning state (e.g. `Store.put_state(key, dict)` / `get_state`),
   or a documented rule that `forge.api` keeps one bandit instance per process and saves
   `state_dict()` under the FORGE home.
4. `INTERFACES.md`: document that `BestOfN`/`IterativeRefinement` accept `budget=None` and that
   cancellation returns a partial run rather than raising `JobCancelled` (the runtime job handler
   should check `run.config["cancelled"]`).

## Dependencies

Standard library only (`math`, `random`, `json`, `threading`, `unicodedata`, `re`, `pathlib`).
Imports only `forge.contracts`. No torch/transformers/numpy.
