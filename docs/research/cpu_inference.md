# CPU inference with Ollama on the dev machine (A3)

What was measured, what is estimated, and why `qwen2.5-coder:1.5b` is the default coding model.

## 1. Measured: qwen2.5-coder:1.5b

Raw data: [`evidence/models/20261217T103251Z-qwen2.5-coder-1.5b-cpu-inference.json`](../../evidence/models/20261217T103251Z-qwen2.5-coder-1.5b-cpu-inference.json)
(produced by `forge.models.measure_inference`; every row is in the file).

| Item | Value |
|---|---|
| Hardware | AMD Ryzen 5 8640HS (Family 25 Model 117), 12 logical CPUs, 16 GB RAM, no dGPU; CPU inference only (`/api/ps` size_vram = 0) |
| OS | Windows 11 Pro 10.0.26300 |
| Python | 3.13.7 |
| Ollama | 0.13.3, http://127.0.0.1:11434 |
| Model | `qwen2.5-coder:1.5b`, digest `d7372fd828518a4d38b1eb196c673c31a85f2ed302b3d1e406c4c2d1b64a0668`, Q4_K_M, 986,062,089 bytes, ctx 4096 (Ollama default) |
| Procedure | sequential single requests; temperature 0, seed 0, `num_predict` 64; 2 prompts × 3 repetitions; run A `num_thread` unset (Ollama default), run B `num_thread` = 4; first row of each run is cold |
| Prompts | (0) "Write a JavaScript function that draws a red square on a canvas with id forge-canvas." (47 prompt tokens) (1) "Explain in one sentence what a checkerboard pattern is." (41 prompt tokens) |
| Conditions | **shared machine**: six other agents were working concurrently (tests, browsers). Numbers are noisy and probably pessimistic. Not a controlled benchmark. |

Raw rows (rounded to 3 decimals; s = seconds, t/s = tokens per second):

| run | rep | prompt | cold | load_s | prompt tok | prompt t/s | gen tok | eval t/s | total_s | TTFT s | finish |
|---|---|---|---|---|---|---|---|---|---|---|---|
| A default | 0 | 0 | yes | 1.388 | 47 | 59.3 | 64 | 32.2 | 4.275 | 2.191 | length |
| A default | 0 | 1 | | 0.125 | 41 | 132.7 | 19 | 30.2 | 1.095 | 0.458 | stop |
| A default | 1 | 0 | | 0.181 | 47 | 128.6 | 64 | 31.0 | 2.709 | 0.552 | length |
| A default | 1 | 1 | | 0.122 | 41 | 133.6 | 19 | 31.4 | 1.067 | 0.436 | stop |
| A default | 2 | 0 | | 0.155 | 47 | 118.2 | 64 | 33.8 | 2.539 | 0.577 | length |
| A default | 2 | 1 | | 0.121 | 41 | 166.6 | 19 | 35.6 | 0.932 | 0.389 | stop |
| B num_thread=4 | 0 | 0 | yes | 2.293 | 47 | 45.5 | 64 | 28.3 | 5.680 | 3.336 | length |
| B num_thread=4 | 0 | 1 | | 0.133 | 41 | 119.6 | 19 | 26.1 | 1.240 | 0.494 | stop |
| B num_thread=4 | 1 | 0 | | 0.388 | 47 | 80.5 | 64 | 27.7 | 3.386 | 1.005 | length |
| B num_thread=4 | 1 | 1 | | 0.119 | 41 | 128.7 | 19 | 31.6 | 1.069 | 0.442 | stop |
| B num_thread=4 | 2 | 0 | | 0.121 | 47 | 112.6 | 64 | 30.1 | 2.764 | 0.543 | length |
| B num_thread=4 | 2 | 1 | | 0.124 | 41 | 130.0 | 19 | 32.2 | 1.061 | 0.464 | stop |

Memory while loaded (sampled once after each run, not a peak over the run):
Ollama `/api/ps` size 1,097,538,048 B; runner process working set 1.18 GB (peak 1.19 GB),
private bytes 1.55 GB. `estimate_memory(describe(...), 4096)` = 1,421,241,161 B.
(An `ollama app` process showed a 4.77 GB working set; it is not the runner and was not
investigated — recorded as observed, not attributed.)

Observations (n = 5 warm rows per run; no statistical claim):
- Warm decode 30.2–35.6 t/s with default threads; 26.1–32.2 t/s with `num_thread=4`. On this
  sample, forcing 4 threads did not help; with only 5 noisy rows per arm this is not a conclusion.
- Switching `num_thread` started a new runner process (new PID, row B0 cold, load_s 2.29 s).
  Recommendation for A2/A4: pick thread count once per loaded model.
- A 64-token generation completes in ~2.5–2.8 s warm; a typical canvas program (300–600 tokens)
  would take on the order of 10–20 s at ~30 t/s (extrapolation, not measured).
- Unloading with `keep_alive: 0` returns before the runner exits (`/api/ps` still listed it);
  `OllamaProvider.unload` now waits for `/api/ps` to clear.

## 2. Not measured: llama3.2, other models

`llama3.2` / `llama3` are **not installed** on this machine (the briefing assumed they were).
`qwen2.5-coder:7b` and `llava:latest` (7B) are installed but were deliberately **not loaded**
(4.7 GB each; shared 16 GB machine). No numbers exist for them.

## 3. Estimates (clearly not measurements)

CPU decoding is roughly memory-bandwidth bound: each generated token streams all weights once,
so an upper bound is `tokens/s ≈ effective bandwidth / weight bytes`. Back-solving from the
measurement above (≈33 t/s × 0.99 GB ≈ 33 GB/s effective) and scaling by file size gives the
following **rough** expectations for this machine, assuming the same effective bandwidth and
an idle-ish machine:

| model | weights GB (approx) | est. decode t/s | est. RAM @4k ctx GiB (heuristic) |
|---|---|---|---|
| qwen2.5-coder:0.5b | 0.40 | ~60–80 (bandwidth bound breaks down for tiny models; compute overheads dominate) | 0.69 |
| qwen2.5-coder:1.5b | 0.99 | **measured 30–36** | 1.32 (measured resident ≈1.1 GB) |
| qwen2.5-coder:3b | 1.90 | ~15–18 | 2.25 |
| llama3.2:3b | 2.00 | ~15–17 | 2.64 |
| qwen2.5-coder:7b | 4.68 | ~6–7 | 5.05 |
| llava:7b | 4.73 | ~6–7 (plus image encoding time) | 5.38 |

Prompt processing (prefill) is compute bound and scales differently; not estimated here.

## 4. Recommendation: default coding model = qwen2.5-coder:1.5b (Q4_K_M)

- **Fits the budget:** ~1.1 GB resident (measured) leaves room for the 1.5 GB browser worker
  cap and ≥1 GiB free on a 16 GB machine shared with other work; 7B (≈5 GiB est.) does not
  coexist comfortably with Chromium + other agents.
- **Fast enough to iterate:** ~30 t/s warm decode (measured) makes best-of-N / refinement loops
  practical (several candidates per minute); a 7B model would be ~5× slower (estimate).
- **Code-specialised** (Qwen2.5-Coder, Apache-2.0 per its model card) and supports FIM
  (`insert` capability reported by Ollama); 32k context.
- 0.5b is a fallback for `minimal` tier machines; 3b is the step up if quality is insufficient
  and memory allows — quality comparisons must come from A5's benchmark suites, not from here.

It is installed on the dev machine with owner approval. On any other machine FORGE does not
install it; the `ModelUnavailable` hint tells the operator to run `ollama pull qwen2.5-coder:1.5b`.
