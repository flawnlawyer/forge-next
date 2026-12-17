# GRPO feasibility on the FORGE dev machine

Status: research note, A6 (Optimize). **No measurements were taken for this note.** Every number
below is an ESTIMATE derived by arithmetic from stated assumptions; none may be quoted in
BENCHMARKS.md as a result. Nothing here was run: torch/transformers are not installed for FORGE
and are not dependencies.

## 1. Question

Can FORGE improve its generator by *training* the policy model with GRPO (Group Relative Policy
Optimization, Shao et al. 2024, "DeepSeekMath") on this machine, and is that better value than
the inference-time optimisation FORGE already ships (best-of-N, iterative refinement, prompt
bandits)?

## 2. Target machine (from CLAUDE.md and the brief)

| Item | Value | Source / confidence |
|---|---|---|
| CPU | AMD Ryzen 5 8640HS, 6 cores / 12 threads, Zen 4 | CLAUDE.md; core count from AMD spec (public) |
| ISA | AVX-512 incl. AVX512_BF16 and VNNI (Zen 4 executes 512-bit ops as 2x256-bit) | public Zen 4 documentation; not probed on this machine |
| RAM | 16 GB, shared with the iGPU and the OS | CLAUDE.md |
| GPU | Radeon 760M iGPU (RDNA3, gfx1103), no discrete GPU, no CUDA | brief |
| Memory bandwidth | unknown (DDR5-5600 or LPDDR5x depending on laptop) | **not measured** |

**iGPU for PyTorch on Windows.** To the best of our knowledge (uncertain, the landscape changes
quickly): official ROCm support for PyTorch on Windows targets a short list of discrete/flagship
RDNA3/RDNA4 parts and Strix Halo; gfx1103 (760M/780M) is not on the officially supported list.
`torch-directml` exists but is in maintenance mode and has incomplete operator/autograd coverage for
training transformer models. Even if it worked, the iGPU shares the same 16 GB of system RAM and the
same memory bandwidth, so it would not relieve the memory budget. **Planning assumption: CPU only.**
Owner verification would be needed before relying on any GPU path.

## 3. GRPO in one paragraph (what costs what)

Per optimisation step, for each prompt: (1) **sample a group** of G completions from the current
policy; (2) **score** each with the reward (for FORGE: sandbox + evaluator, ~seconds each);
(3) compute advantages `A_i = (r_i − mean(r)) / (std(r) + eps)` (implemented in
`forge.optimize.group_advantages`); (4) **forward + backward** through the policy on all G
sequences to apply the clipped policy-gradient loss, optionally with a KL penalty to a frozen
**reference model** (needs an extra forward pass and its weights; recent TRL versions default
`beta = 0`, i.e. no reference model — stated with moderate confidence). No value network, which is
GRPO's main saving over PPO. Cost = generation (inference) + training forward/backward, every step.

## 4. Assumptions (all ESTIMATE inputs)

| Symbol | Value | Why |
|---|---|---|
| Models | Qwen2.5(-Coder)-0.5B: N ≈ 0.494 B params, 24 layers, h = 896, MLP I = 4864, KV dim 128, vocab V = 151 936, tied embeddings. Qwen2.5(-Coder)-1.5B: N ≈ 1.544 B, 28 layers, h = 1536, I = 8960, KV dim 256, same V, tied | public model configs (values approximate) |
| P | 300 prompt tokens | FORGE task prompt + system prompt, typical size (assumed) |
| C | 512 completion tokens | a canvas program; the pipeline caps generation at 1024 |
| T | P + C = 812 tokens per sequence | |
| G | 8 completions per group (also consider 4) | smallest group sizes used in public GRPO recipes are 4–16 |
| Batch | 1 prompt per step, micro-batch 1 sequence (gradient accumulation over the G sequences) | minimise memory |
| LoRA | rank r = 16 on q,k,v,o,gate,up,down | common default |
| Optimizer | AdamW: fp32 master weights + 2 fp32 moments | standard |
| Sustained CPU throughput | **100 GFLOP/s central, range 50–300 GFLOP/s** for PyTorch training on this CPU | see below |
| Effective memory bandwidth | 50 GB/s | assumed; not measured |
| Usable RAM for training | ~10 GB (16 GB minus ~5–6 GB for Windows, IDE/browser, sandbox Chromium) | assumed; Ollama must be stopped |

**Throughput assumption, step by step.** Theoretical FP32 peak ≈ 6 cores × ~4.0 GHz × 32 FLOP/cycle
(2 × 256-bit FMA pipes × 8 lanes × 2) ≈ **768 GFLOP/s**; BF16 dot-product instructions could double
that (~1.5 TFLOP/s) in GEMM kernels. A thin-and-light laptop cannot hold 4 GHz all-core (thermal/
power limit), and PyTorch CPU training at micro-batch 1 spends much time in non-GEMM ops
(softmax, norms, elementwise, autograd bookkeeping, Python), so typical utilisation is low. We
assume **100 GFLOP/s sustained (≈13 % of FP32 peak)** and carry a 50–300 range. This is the
single most uncertain input; a 10-step pilot would replace it with a measurement (§9).

## 5. Memory arithmetic (ESTIMATE)

### 5.1 Parameter-proportional state

Per-parameter bytes: fp32 weights 4; fp32 grads 4; AdamW m + v 8 → **16 B/param** for full fp32
fine-tuning (18 B/param for bf16 mixed precision: bf16 copy 2 + fp32 master 4 + grads 4 + moments 8).

| | 0.5B (N = 0.494 B) | 1.5B (N = 1.544 B) |
|---|---|---|
| Full FT, fp32 AdamW: 16 × N | **7.90 GB** | **24.70 GB** |
| Full FT, bf16 mixed: 18 × N | 8.89 GB | 27.79 GB |
| Frozen base in bf16: 2 × N | 0.99 GB | 3.09 GB |
| Frozen base 4-bit (≈0.5625 B/param incl. block scales) | 0.28 GB | 0.87 GB |
| LoRA params (r = 16, 7 projections) | 366 592/layer × 24 = **8.80 M** | 659 456/layer × 28 = **18.46 M** |
| LoRA trainable state: 16 × params | 0.14 GB | 0.30 GB |
| Reference model (only if beta > 0), bf16 | +0.99 GB | +3.09 GB (LoRA: 0 — disable adapter instead) |

LoRA count per layer = r × Σ(d_in + d_out) over q (h→h), k (h→kv), v (h→kv), o (h→h),
gate (h→I), up (h→I), down (I→h). For 0.5B: 16 × (2·1792 + 2·1024 + 3·5760) = 366 592.
For 1.5B: 16 × (2·3072 + 2·1792 + 3·10496) = 659 456.

With LoRA, the reference model is the same base with the adapter disabled, so no second copy.

### 5.2 Activations (micro-batch of one sequence, T = 812 tokens, bf16)

Rough stored-activation size per token per layer ≈ 2 bytes × (6h + 4I) (attention inputs/q/k/v/
output ≈ 6h; SwiGLU gate, up, activation, product ≈ 4I), assuming fused/SDPA attention that does not
materialise the T×T score matrix:

| | 0.5B | 1.5B |
|---|---|---|
| per token per layer: 2(6h + 4I) | 49.7 KB | 90.1 KB |
| per token, all layers | 1.19 MB | 2.52 MB |
| one sequence, no checkpointing: × 812 | **0.97 GB** | **2.05 GB** |
| one sequence, gradient checkpointing (layer inputs + one layer live) | 0.08 GB | 0.14 GB |
| logits for the C = 512 scored tokens: 512 × V × 4 B × ~3 live copies (logits, log-softmax, grad) | **0.93 GB** | **0.93 GB** |
| KV cache while sampling G = 8 sequences: 2 × layers × kv × 2 B × 8 × 812 | 0.08 GB | 0.19 GB |

The 151 936-token vocabulary makes the logits tensor as large as all the layer activations of the
0.5B model; chunked log-prob computation would shrink it, but not all trainer versions do that.

Processing all G = 8 sequences as one batch instead of micro-batch 1 multiplies the activation and
logit rows by 8 (0.5B: ≈ 15 GB without checkpointing) → micro-batching is mandatory here.

### 5.3 Totals (add ~1.5 GB for Python + PyTorch + transformers/TRL runtime, ESTIMATE)

| Configuration | Params/state | Activ. + logits | Runtime | **Total (ESTIMATE)** | Fits in ~10 GB usable? |
|---|---|---|---|---|---|
| 0.5B full FT fp32, ckpt, beta = 0 | 7.90 | 0.08 + 0.93 | 1.5 | **≈ 10.4 GB** | marginal — paging likely |
| 0.5B full FT fp32, ckpt, beta > 0 | 7.90 + 0.99 | 1.01 | 1.5 | ≈ 11.4 GB | no |
| 0.5B LoRA, bf16 base, no ckpt | 0.99 + 0.14 | 0.97 + 0.93 | 1.5 | **≈ 4.5 GB** | yes |
| 0.5B LoRA, bf16 base, ckpt | 1.13 | 1.01 | 1.5 | ≈ 3.6 GB | yes |
| 0.5B QLoRA-style 4-bit base, ckpt | 0.28 + 0.14 | 1.01 | 1.5 | ≈ 2.9 GB | yes (saves little) |
| 1.5B full FT fp32 | 24.70 | — | — | **> 24 GB** | **no (infeasible)** |
| 1.5B LoRA, bf16 base, no ckpt | 3.09 + 0.30 | 2.05 + 0.93 | 1.5 | **≈ 7.9 GB** | tight |
| 1.5B LoRA, bf16 base, ckpt | 3.39 | 1.07 | 1.5 | ≈ 6.0 GB | yes, if nothing else heavy runs |
| 1.5B QLoRA-style 4-bit base, ckpt | 0.87 + 0.30 | 1.07 | 1.5 | ≈ 3.7 GB | yes |

QLoRA caveat: the standard implementation (bitsandbytes 4-bit) has historically been CUDA-first;
its CPU backend on Windows is, to our knowledge, immature. 4-bit dequantisation also adds compute
on every forward/backward on a CPU. Treat QLoRA on this machine as **unverified**.

**Memory conclusion:** 0.5B LoRA and 1.5B LoRA (with checkpointing) fit on paper; full fine-tuning
fits only for 0.5B and only marginally; 1.5B full fine-tuning is impossible in 16 GB. Memory is
not the binding constraint for LoRA — **time is**.

## 6. Compute-time arithmetic (ESTIMATE)

FLOP model (standard approximations): forward ≈ 2N FLOP/token; backward ≈ 4N (2N activation
grads + 2N weight grads). With LoRA the base weight-gradient half is skipped (≈ 2N backward), and
gradient checkpointing re-runs the forward (+2N). Hence per token:
generation 2N · LoRA+ckpt training 6N (2 fwd + 2 recompute + 2 bwd) · full+ckpt 8N ·
reference-model forward 2N. Tokens per step = G × T = 8 × 812 = 6 496 (prompt tokens are counted
in the training pass; conservative).

Generation on CPU is often memory-bandwidth-bound rather than FLOP-bound; check: 512 decode steps
× weight bytes / 50 GB/s = 10 s (0.5B bf16), 32 s (1.5B bf16) — below the FLOP-based numbers below
when G = 8 sequences are batched, so the FLOP estimate is used.

| Per GRPO step (1 prompt, G = 8) | 0.5B @ 50 / **100** / 300 GFLOP/s | 1.5B @ 50 / **100** / 300 GFLOP/s |
|---|---|---|
| sampling, 2N × 6 496 | 128 / **64** / 21 s | 401 / **201** / 67 s |
| LoRA + ckpt train, 6N × 6 496 | 385 / **193** / 64 s | 1 204 / **602** / 201 s |
| reference forward (beta > 0), 2N × 6 496 | 128 / **64** / 21 s | 401 / **201** / 67 s |
| reward: 8 sandbox runs × ~2 s (assumed, serial, 1 browser) | ~16 s | ~16 s |
| **step total, LoRA, beta = 0** | 8.8 / **4.6** / 1.7 min | 27 / **13.7** / 4.7 min |
| step total, LoRA, beta > 0 | 11 / **5.6** / 2.0 min | 34 / **17** / 5.9 min |

**How many steps?** Public small-model GRPO recipes typically run hundreds of steps with many
prompts per step (often 8–64 prompts × G). The most minimal plausible experiment here is
~300 steps × 1 prompt × G = 8 (≈ 2 400 sampled programs) — and it is uncertain whether that is
enough signal for any improvement.

| Minimal run (300 steps, beta = 0, LoRA) | 50 GFLOP/s | **100 GFLOP/s** | 300 GFLOP/s |
|---|---|---|---|
| 0.5B | ≈ 44 h | **≈ 23 h** | ≈ 8.5 h |
| 1.5B | ≈ 135 h | **≈ 68 h (~3 days)** | ≈ 24 h |

During that time the machine is fully loaded (thermal throttling and battery use make the 100
GFLOP/s assumption optimistic for sustained multi-hour runs), FORGE cannot run Ollama or the
benchmark concurrently without distorting both, and the result still has to be merged/converted
(LoRA → merged weights → GGUF → Ollama) before the pipeline can use it.

## 7. Comparison with what FORGE already does (inference-time optimisation)

| | Best-of-N | Iterative refinement | Prompt bandit | GRPO (LoRA, 0.5B/1.5B) |
|---|---|---|---|---|
| Upfront cost | none | none | none (learns online) | ≈ 1–3 days CPU (ESTIMATE) + tooling |
| Per-task cost | N generations + N sandbox runs | ≤ 1 + rounds generations | budget generations | 1 generation (after training) |
| New dependencies | none | none | none | torch, transformers, trl, peft (+ GGUF conversion) |
| Uses the reward signal | selection | selection + textual feedback | variant selection, persists across tasks | gradient update of weights |
| Risk | latency × N | can drift; needs good feedback | small gains if variants similar | reward hacking, overfitting to ~tens of tasks, model regression |
| Reversible | trivially | trivially | reset state | need model versioning |

Cost per task for best-of-4 with the 1.5B model via Ollama (Q4_K_M ≈ 1 GB, bandwidth-bound upper
bound ≈ 50 tok/s at 50 GB/s; assume 20–40 tok/s, ESTIMATE, **not measured**): 512 tokens ≈ 13–26 s
per candidate → **≈ 1–2 min per task for N = 4**. A 23–68 h GRPO run pays for itself in wall time
only if it replaces best-of-N on thousands of task executions, and only if the trained single
sample actually matches best-of-N quality — which is precisely what is unknown.

Note the asymmetry: GRPO *training* itself spends ~2 400 sampled programs to (maybe) move the policy;
best-of-N spends its samples directly on the task at hand.

## 8. Recommendation

**Do not train now.** Keep FORGE's optimisation inference-time only (best-of-N, refinement, bandit),
and keep `export_grpo_dataset` so that every optimisation run already accumulates scored groups at
zero extra cost. Revisit GRPO only when the criteria in §9 are met with measured evidence.

If training is later approved, the cheapest credible experiment is **0.5B (or 1.5B) LoRA r = 16,
beta = 0, G = 4–8, gradient checkpointing, micro-batch 1, outside FORGE core** (a separate script /
optional extra), evaluated on a held-out task split by the FORGE benchmark runner.

## 9. Decision criteria that would justify training later (all must be measured in-repo)

1. **Plateau of inference-time methods.** On `canvas-basic` (and a held-out split), mean best reward
   of best-of-N at N = 8 is not significantly higher than at N = 4 (paired bootstrap 95 % CI of the
   difference includes 0, ≥ 3 repetitions), **and** remains below the target (e.g. pass rate < 80 %).
   Same for refinement (rounds 2→3) and for the bandit's best arm.
2. **Systematic, learnable failures.** Failure analysis of the exported groups (`FeedbackLog`,
   `export_grpo_dataset`) shows repeated policy errors (e.g. wrong API usage) rather than
   sandbox/extraction/prompting issues that a prompt variant could fix.
3. **Enough signal.** ≥ 30 % of exported groups have non-zero reward variance (zero-variance groups
   give GRPO zero gradient), from ≥ 200 distinct tasks — tens of tasks risk pure overfitting.
4. **Measured pilot.** A 10-step pilot measures seconds/step and peak RSS (kernel peak counter) on
   this machine; projected full-run time fits an owner-approved window.
5. **Payoff.** Projected inference savings (N − 1 fewer samples per task × expected task volume)
   exceed the training cost, or quality gain on the held-out split is > the best-of-N gain.

## 10. Owner approvals required before any training experiment

- Installing PyTorch CPU (wheel ≈ 200 MB download, ≈ 1 GB installed — ESTIMATE) plus
  transformers, trl, peft, accelerate, datasets (several hundred MB more) — in a separate venv,
  never as FORGE dependencies.
- Downloading model weights from Hugging Face (0.5B bf16 ≈ 1 GB, 1.5B ≈ 3.1 GB) — network access and
  licence review (Qwen2.5 0.5B/1.5B are Apache-2.0 per their model cards; verify at download time).
- Multi-hour to multi-day CPU runs (≈ 8.5–135 h ESTIMATE range) at full load: thermals, battery,
  machine unavailability; Ollama and the browser sandbox stopped meanwhile.
- Disk for checkpoints (adapter ~35–75 MB each in fp32; merged models 1–3 GB each).
- Tooling to convert merged weights to GGUF for Ollama (llama.cpp scripts) and an Ollama model
  create step — note `ollama pull` is separately gated in CLAUDE.md.
- Acceptance that results are an experiment and must be reported as measured evidence
  (benchmarks/results/) before any claim.

## 11. Threats to validity of this note

- Throughput (§4) and bandwidth are assumptions; actual values could differ by 2–5×.
- Activation estimate ignores allocator fragmentation, temporary buffers and framework copies;
  real peaks are often 1.3–2× the analytic number.
- Step counts needed for any gain are unknown for this task family.
- iGPU support status may have changed after the knowledge used here.
