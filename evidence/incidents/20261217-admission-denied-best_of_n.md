# Incident: best-of-4 benchmark invalidated by admission failures (2026-12-17)

**File:** `20261217T111746Z-canvas-basic-qwen1.5b-best_of_n.{json,md}` (kept here verbatim; NOT a result).

**What happened.** During the first best-of-4 run on `canvas-basic` with qwen2.5-coder:1.5b, free
physical memory on the development laptop fell to ~1.95 GB (ordinary desktop load: browser, chat
client, editor, antivirus, plus the loaded model at ~1.16 GB). The resource governor correctly
refused new `model`/`browser` work to protect its 1.64 GB free-memory floor and returned a retryable
denial (`retry_after_s=5`). `GenerationPipeline` treated the retryable denial as a stage failure,
so 9 of 24 tasks were scored reward 0 in ~1 ms each.

**Why the file is invalid.** 9/24 rows record `admission_denied`, an infrastructure condition, not
model output. Its summary (mean reward 0.619, pass rate 0.583) therefore does not measure the model
or the optimiser and must not be quoted.

**Fix.** `GenerationPipeline._admit` now waits out retryable denials (cancel-aware, bounded by
`config.extra["admission_wait_s"]`, default 120 s) and emits `admission.wait`/`admission.granted`
events. Regression tests: `tests/pipeline/test_pipeline_generation.py::test_retryable_denial_is_waited_out_regression`,
`test_admission_wait_is_bounded`, `test_cancel_during_admission_wait`. The benchmark was re-run after the fix.
