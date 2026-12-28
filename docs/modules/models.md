# forge.models (owner: A3)

Model providers, a CPU-friendly model catalog, memory estimation, model selection, an
admission-aware model manager and an inference measurement helper. Standard library only
(`urllib`, `json`; `http.server` in tests).

## Public API (per docs/INTERFACES.md §forge.models)

| Name | Purpose |
|---|---|
| `OllamaProvider(base_url="http://127.0.0.1:11434", *, timeout_s=300.0, keep_alive_s=300.0, allow_remote=False, cpu_only=False)` | `ModelProvider` over the Ollama REST API |
| `ScriptedProvider(responses=None, *, latency_s=0.0, name="scripted")` | deterministic fake provider; `None` = built-in demo canvas JS generator |
| `ModelManager(provider, *, admission=None, store=None, max_loaded=1)` | `ensure_loaded`, `unload_all` (+ extras `unload`, `loaded`) |
| `estimate_memory(info, context_tokens=4096) -> int` | heuristic RAM to load a model |
| `select_model(models, *, available_bytes, capability="code") -> ModelInfo \| None` | largest fitting model with the capability |
| `CATALOG: list[ModelInfo]` | known CPU-friendly models, all values approximate |
| `measure_inference(provider, model, prompts, *, repetitions, max_tokens, num_threads=None) -> dict` | raw-row inference measurement |
| `describe_image(provider, model, image_path, question)` | vision helper |

Extras exported: `RECOMMENDED_CODE_MODEL` (= `"qwen2.5-coder:1.5b"`, matching
`ModelConfig.default_model`), `catalog_entry`, `infer_capabilities`, `demo_program`.

Registry: `provider/ollama` → `OllamaProvider(config.models.ollama_url,
timeout_s=config.models.request_timeout_s, keep_alive_s=config.models.keep_alive_s, cpu_only=config.models.cpu_only)`;
`provider/scripted` → `ScriptedProvider()`. Registered with `replace=True` so a module reload
is idempotent.

## Default coding model

**`qwen2.5-coder:1.5b` (Q4_K_M)** — installed on the dev machine with owner approval
(digest `d7372fd82851…`, 986,062,089 bytes, context 32768, Ollama-reported capabilities
`completion, tools, insert`; FORGE adds `code`). Measured on this machine: ~30–36 tokens/s
decode, ~1.1 GB resident (see docs/research/cpu_inference.md). FORGE never pulls models;
other machines must install it themselves (`ollama pull qwen2.5-coder:1.5b`), and the
`ModelUnavailable` hint says exactly that.

## OllamaProvider

| Protocol method | Endpoint | Notes |
|---|---|---|
| `health()` | `GET /api/version` | never raises; `{"ok", "version", "url", "latency_s"}` or `{"ok": False, "code", "error", "hint"}` |
| `list_models()` | `GET /api/tags` (+ `/api/ps`) | name, size, digest, family, parameter_size, quantization_level, loaded, estimated memory |
| `describe(model)` | `POST /api/show` (+ tags, ps) | `capabilities` as reported by Ollama, plus `"code"` for coder families and `"vision"` when a CLIP projector is present; `context_length` from `model_info["<arch>.context_length"]`; architecture (block_count, head_count, head_count_kv, embedding_length, parameter_count) kept in `details` for KV-cache estimates. Reads metadata only; does not load the model. |
| `generate(request, on_token)` | `POST /api/generate`, `stream: true` | NDJSON; `on_token` per chunk; options `num_predict=max_tokens`, `temperature`, `top_p`, `seed`, `stop`, `num_thread=num_threads`, then `request.options` (wins on conflict); `keep_alive` = request override or provider default; images → base64 |
| `model_memory(model)` | `GET /api/ps` | `gpu_bytes` (`size_vram`) and `total_bytes` of a loaded model; `None` with a `reason` if not reported, never 0; does not raise |
| `load(model)` | `POST /api/generate`, empty prompt, `keep_alive` | |
| `unload(model, wait_s=None)` | `POST /api/generate`, empty prompt, `keep_alive: 0`; then polls `/api/ps` | waits up to `unload_wait_s` (10 s) for the model to leave `/api/ps` — see "Findings" |
| `loaded_models()` | `GET /api/ps` | extra `running()` returns raw rows (size, size_vram, context_length, expires_at) |

Timings: Ollama reports nanoseconds; converted to seconds (`load_s`, `prompt_eval_s`, `eval_s`,
`total_s`). `tokens_per_s = eval_count / eval_s`; `meta["prompt_tokens_per_s"]`,
`meta["time_to_first_token_s"]` (client-side), `meta["wall_s"]`. `finish_reason = done_reason`.

Error mapping:

| Condition | Error | details |
|---|---|---|
| connection refused / DNS failure / other socket error | `ModelUnavailable` | `hint`: start Ollama (`ollama serve`) |
| HTTP 404 or error body containing "not found" | `ModelUnavailable` | `hint`: ask the owner to run `ollama pull <name>` — FORGE never pulls |
| socket timeout (connect, headers, or between stream chunks), overall deadline, HTTP 408/504 | `ModelTimeout` | `partial_chars` for streams |
| malformed JSON, unexpected shape, truncated stream, HTTP 5xx, error chunk in stream | `ModelError` | |
| missing image / image > 10 MB / non-path image | `ValidationError` (before any request) | |
| non-loopback host without `allow_remote=True`, bad scheme/URL | `ConfigError` (constructor) | |

Design decisions:
- **Offline-core policy:** only `localhost`, `127.0.0.0/8` and `::1` accepted by default.
  Hostnames are not resolved for the check (anything but `localhost` counts as remote).
- **Proxies ignored:** the opener uses an empty `ProxyHandler`, so `HTTP_PROXY` cannot divert
  local traffic (tested).
- **Timeouts:** effective = `min(provider.timeout_s, request.timeout_s)`, applied as socket
  timeout and as an overall deadline checked between stream chunks.
- **Logging:** prompts/responses are never logged at any level; DEBUG logs only lengths
  (tested with `caplog`).
- **Seed reporting:** every `generate` calls `report_delivery(seed)` with the seed taken from the request body
  after `request.options` was merged, and updates the state when the server answers or the request fails.
  Custom providers should do the same once per attempt; benchmarks cannot verify their seeds otherwise.
- Images given as artifact ids are not resolved here (no ArtifactStore dependency).

**GPU use.** FORGE does not control it by default: Ollama decides how many layers go to a GPU. `models.cpu_only = true`
(`FORGE_MODELS_CPU_ONLY=1`, off by default) sends `num_gpu: 0`, the number of layers on the GPU, with every generation and load.
It applies to the Ollama provider only. It is a request; `model_memory` shows what the server reports. Not tried on a live server.

## ScriptedProvider

- `responses=None`: `demo_program(prompt)` returns one ```` ```javascript ```` fenced block that
  draws on `#forge-canvas`. Recognised words: colours (red, green, blue, yellow, orange, purple,
  pink, cyan, magenta, black, white, gray/grey, brown, teal, navy) and shapes (checkerboard,
  gradient, stripes, circle, square, rectangle, triangle, line, text — quoted text is drawn,
  JS-escaped). Unrecognised prompts get a shape/colour picked from sha256(prompt). The code
  begins with a comment stating it is simulated output, not produced by a model. Each shape is in
  its own JS block; tests syntax-check output with `node --check` when node is present.
- list → cycled (thread-safe); callable(request) → str.
- `provider="scripted"`, `meta["simulated"]=True`, token counts `ceil(chars/4)` labelled
  approximate. `max_tokens` truncates to `max_tokens*4` chars (`finish_reason="length"`); `stop`
  honoured; `latency_s` sleeps once per call; `calls` records requests.

## Catalog and memory heuristic

`CATALOG` entries carry `details["approximate"]=True`, `details["source"]="public model cards"`,
`details["installed"]=False` (static; says nothing about any machine — use `list_models()`).
`qwen2.5-coder:7b` and `llava:7b` sizes/architecture were read from local Ollama 0.13.3 and are
marked `verified_locally`. `qwen2.5-coder:1.5b` is `recommended_default`.

```
weights  = size_bytes                                   (GGUF file size, if known)
         = parameters × bits_per_weight(quant) / 8      (Q4_K_M 4.85, Q4_0 4.5, Q8_0 8.5, F16 16 …)
kv_cache = 2 × layers × context × kv_heads × head_dim × 2 bytes   (if architecture known)
         = 3e-5 × parameters × context                   (conservative fallback)
overhead = 256 MiB + 5 % of weights
estimate = weights + kv_cache + overhead
```

Estimates (**heuristic, not measured**):

| model | params | quant | download GB (approx) | KV@4k GiB | est@4k GiB | est@16k GiB | capabilities |
|---|---|---|---|---|---|---|---|
| qwen2.5-coder:0.5b | 0.5B | Q4_K_M | 0.40 | 0.05 | 0.69 | 0.83 | completion, code, insert |
| qwen2.5-coder:1.5b | 1.5B | Q4_K_M | 0.99 | 0.11 | 1.32 | 1.65 | completion, code, insert, tools |
| qwen2.5-coder:3b | 3.1B | Q4_K_M | 1.90 | 0.14 | 2.25 | 2.67 | completion, code, insert |
| qwen2.5-coder:7b | 7.6B | Q4_K_M | 4.68 | 0.22 | 5.05 | 5.70 | completion, code, insert, tools |
| llama3.2:1b | 1.2B | Q8_0 | 1.30 | 0.12 | 1.65 | 2.02 | completion, tools |
| llama3.2:3b | 3.2B | Q4_K_M | 2.00 | 0.44 | 2.64 | 3.96 | completion, tools |
| deepseek-coder:1.3b | 1.3B | Q4_0 | 0.78 | 0.15 | 1.16 | 1.60 | completion, code |
| starcoder2:3b | 3B | Q4_0 | 1.70 | 0.34 | 2.26 | 3.29 | completion, code |
| codegemma:2b | 2B | Q4_0 | 1.60 | 0.23 | 2.04 | 2.73 | completion, code, insert |
| llava:7b | 7B | Q4_0 | 4.73 | 0.50 | 5.38 | 6.88 | completion, vision |
| moondream:1.8b | 1.8B | Q4_0 | 1.70 | 0.21 | 2.12 | 2.74 | completion, vision |

One validation point (qwen2.5-coder:1.5b, ctx 4096, measured): estimate 1.42 GB (from
`describe()`, using the real architecture) vs Ollama `/api/ps` size 1.10 GB, runner process
working set 1.18 GB (peak 1.19 GB), private bytes 1.55 GB. The estimate is above resident memory
(safe side for admission) and below commit charge. One model only — not a general validation.

`select_model` filters by capability, uses `est_memory_bytes` (or computes it), keeps those
≤ `available_bytes`, returns the largest estimate (ties by name).

## ModelManager

`ensure_loaded(model)`: hit → move to MRU, return. Miss → `describe` → estimate → evict LRU
until fewer than `max_loaded` are resident (eviction happens **before** admission so freed
memory counts) → `admission.admit(ResourceRequest(memory_bytes=estimate, tag="model",
exclusive=False))` → `AdmissionDenied(retry_after_s=…)` if refused → `provider.load` (ticket
released if loading fails) → `store.put_model(info)`. The ticket is held while resident and
released on unload/eviction. One re-entrant lock serialises all operations (loads are
effectively exclusive on a CPU-only box). Store failures are logged, never fatal. Degraded
admissions are recorded in `info.details["admission"]`.

## measure_inference

Sequential, one request at a time; rows: `load_s`, prompt tokens/s, eval tokens/s, `total_s`,
client `wall_s`, `time_to_first_token_s`, `finish_reason`, `cold` (first row), `simulated`,
`error` (ForgeError dict; errors don't abort). Environment: UTC timestamp, OS, CPU, Python,
provider health (Ollama version), full `describe()` (digest, quantization). Summary = medians
over warm non-error rows, labelled as derived. Does not write files (A5's runner does).

## Findings from live runs (Ollama 0.13.3, this machine)

1. `keep_alive: 0` returns before the runner exits; `/api/ps` still listed the model right after
   (live test failed). `unload` now polls `/api/ps` (bounded) — regression tests added.
2. Changing `num_thread` between requests makes Ollama start a **new runner** (new PID; the row
   after the change was cold again with load_s 2.29 s). The governor should keep `num_threads`
   stable per loaded model rather than vary it per request.
3. The briefing said `llama3`/`llama3.2` were installed; they were not (installed:
   `qwen2.5-coder:1.5b` after approval, `qwen2.5-coder:7b`, `llava:latest`). Live tests use the
   first installed of `llama3.2`, `qwen2.5-coder:1.5b`; 7B models are never loaded.

## Test status

```
py -3.13 -m pytest tests/models -q
91 passed, 4 skipped in 8.56s            (skips = live tests without FORGE_LIVE_OLLAMA=1)

FORGE_LIVE_OLLAMA=1 py -3.13 -m pytest tests/models -q -m live
4 passed, 91 deselected in 3.10s         (model: qwen2.5-coder:1.5b)
```

Unit tests use an in-test fake Ollama (`tests/models/conftest.py`, `ThreadingHTTPServer` on
port 0): tags/show/ps parsing, streaming + `on_token`, timing math, options mapping, error
mapping (refused, DNS, 404, slow headers, mid-stream stall, garbage JSON, truncated stream, error
chunk, HTTP 500), remote refusal, proxy env ignored, image encoding + size limit,
prompt-not-logged, unload wait; Scripted determinism/extraction/JS syntax; catalog/estimate/
select; manager LRU, admission denial, ticket release on failure, thread safety; bench rows;
registry. `py -3.11 -m compileall` passes.

## Limitations

- Memory heuristic validated against one model only.
- `/api/chat` is not used (single-turn `/api/generate` suffices for the pipeline).
- `list_models()` estimates use the fallback KV formula (tags carry no architecture);
  `describe()` is more accurate.
- Vision path tested only against the fake server (no vision model run live; llava is 7B).

## Contract change requests

1. `GenerationRequest.images` says "artifact ids or file paths". Providers cannot resolve artifact
   ids without an `ArtifactStore`; propose the pipeline resolves ids to paths before calling the
   provider (doc note in the contract; no type change).
2. Ownership: measurement evidence was written to `evidence/models/` (not in any owner's list);
   architect please confirm or move it under `benchmarks/results/`.

## Dependencies

Standard library only. Runtime cost: one HTTP connection per call to local Ollama; no threads.
