# forge.pipeline (A4 GenExec)

Produces ONE scored candidate: prompt → generate → extract → sandbox → evaluate → reward.

```python
GenerationPipeline(*, provider, sandbox, evaluator, reward, config: ForgeConfig, model=None,
                   admission=None, sink=None, cancel=None, artifacts=None)    # Generator
  .generate_candidate(task, *, seed=None, temperature=None, feedback=None,
                      prompt_variant=None, parent_id=None) -> Candidate
  .provider / .sandbox / .model / .evaluator / .reward   (public attributes)
build_prompt(task, *, feedback=None, variant=None) -> (system, prompt)
extract_code(text, *, max_bytes=256 * 1024) -> str            # raises CodeExtractionError
PROMPT_VARIANTS = {"default": "canvas-js/v1/default", "concise": ..., "stepwise": ...}
STAGES = ("prompt", "generate", "extract", "sandbox", "evaluate", "reward")
```

## Behaviour

* **Stages.** Each stage yields a `StageRecord` with a duration and a JSON-safe `output` summary, and
  emits `stage.start`/`stage.end` events (`data.candidate_id`, `status`, `duration_s`, `error_code`).
  Exceptions raised by the sink are swallowed.
* **Failures.** Any exception in a stage gives a FAILED record (`error` = `ForgeError.to_dict()`;
  other exceptions become `pipeline_error`). The remaining stages are SKIPPED, and the candidate gets
  `EvalResult(score=0, passed=False, details={"failed_stage", "error"}, evaluator="pipeline")`.
* **What propagates.** `JobCancelled` (the `cancel()` callable is checked before every stage and just
  before the model call) and `ValidationError` for an unknown `prompt_variant`, raised before any work
  (the optimizers convert it).
* **Sandbox outcome.** A timeout, `sandbox_error`, `sandbox_unavailable`, `validation_error` or
  `resource_exhausted` fails the stage (score 0). A page error or a violation *does not*: the candidate
  is still evaluated, so partial drawings get partial credit and the evaluator's `safety` component
  sees blocked requests.
* **Reward.** `reward(task, evaluation.components)` is clamped to [0, 1] (NaN becomes 0) and stored in
  `evaluation.score`.
* **Candidate fields.** `id = new_id("cand-")`; `prompt_variant` is the variant actually used
  (`"default"` when None). The screenshot artifact id is listed in the sandbox stage's `artifacts`.
* **Admission.** With an `AdmissionController`, the model call is admitted with
  `ResourceRequest(tag="model")` and the sandbox with `ResourceRequest(tag="browser")`; tickets are
  released in `finally`. A denial fails the stage with retryable `admission_denied`.
* **Threads.** `GenerationRequest.num_threads` is decided **once per (provider, model)** and cached:
  `config.models.num_threads`, else `admission.recommended_threads()`, else None. A3 measured that
  changing `num_thread` makes Ollama reload the model (1.4–2.3 s). Degraded
  `adjustments["num_threads"]` are recorded in the generate stage output, not applied.
* **Images.** `GenerationRequest.images` must be file paths; artifact ids are resolved via
  `artifacts.path(id)` when an `artifacts` store is given. No current task type supplies images.

## Prompts

The system prompt tells the model it is writing plain browser JS for the existing
`#forge-canvas` (W×H, white background), with no external resources, network, imports, dialogs or
infinite loops, and that it must output a single ```` ```javascript ```` block with no HTML wrapper.
Variants: `concise` (short, code only) and `stepwise` (a `//` plan at the top, then code). Feedback
is appended as a "Feedback on your previous attempt" section (truncated at 4,000 chars). Task text is
truncated at 8,000 chars.

## Extraction

Text processing only; nothing is executed. Steps:
1. Strip the BOM, zero-width characters and NULs, and normalise newlines.
2. Pick a block, in this order of preference:
   * the largest ```` ```js|javascript|jsx|mjs ```` block (an unclosed fence from a truncated reply is
     accepted);
   * the inline `<script>` bodies of an html block (non-JS `type=` skipped);
   * the largest unlabelled block that looks like JS;
   * a ts block;
   * unfenced HTML or bare code.
3. Reject external `<script src=`, static `import`, dynamic `import()`, `require(`, and empty or
   oversized code. Strip `export` keywords and a wrapping `<script>` tag.

There are 32 corpus cases plus size tests in `tests/pipeline/test_pipeline_extract.py`.

## Tests

`py -3.13 -m pytest tests/pipeline -q` runs 62 tests. They cover prompts, the extraction corpus,
and the pipeline with a fake provider, FakeSandbox, fake evaluator and fake admission:
* happy path, event order, JSON-safety;
* the three variants and an unknown variant;
* model error and provider bug;
* extraction failure, sandbox timeout, page error still evaluated, evaluator failure;
* reward clamp, cancellation, admission threads/release/denial, sink failure, parallel use.

There is also a real `forge.optimize.BestOfN`/`PromptBandit` over the pipeline with `ScriptedProvider`.
A real-browser end-to-end run (ScriptedProvider → PlaywrightSandbox → DefaultEvaluator → WeightedReward)
is in `tests/sandbox/test_sandbox_suites.py`.

## Recorded settings

`effective_config()` returns the settings every candidate gets, read from the same request objects that
`generate_candidate` sends. The generate stage's output has `request`: seed, temperature, `top_p`, `max_tokens`,
threads and timeout. It is set before the model call, so failed and timed-out generations keep it.

## Contract change requests

* INTERFACES.md: add the optional `artifacts=` kwarg to `GenerationPipeline` (used only to resolve
  image artifact ids to paths).
