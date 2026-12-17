# ADR 0002 — Standard-library core; Playwright, psutil, Pillow/NumPy optional; no torch

Status: accepted (2026-12-17)

## Decision

| Dependency | Extra | Purpose | Resource cost |
|---|---|---|---|
| (stdlib) sqlite3, urllib, ctypes, http.server, tomllib | core | storage, Ollama HTTP, Windows APIs, dashboard, config | — |
| playwright + Chromium | `browser` | JS sandbox and screenshots | ~150 MB disk; ~150–400 MB RAM per browser |
| psutil | `telemetry` | richer cross-platform telemetry (fallback: winapi / procfs) | negligible |
| pillow, numpy | `vision` | visual evaluation (colour coverage, reference diff) | ~50 MB disk |
| Ollama (external app) | — | local quantized LLM serving (GGUF, CPU) | model-dependent: 1.5B Q4 ≈ 1–1.5 GB RAM |

Not adopted: PyTorch, Transformers (multi-GB, no measured need; GRPO feasibility is studied
on paper first — see docs/research), any cloud API SDK, web frameworks (dashboard uses
`http.server` + static HTML).

## Consequences

The full system runs and is testable with zero third-party packages via `ScriptedProvider`
and `FakeSandbox`; features needing extras raise `*Unavailable` with an install hint.
