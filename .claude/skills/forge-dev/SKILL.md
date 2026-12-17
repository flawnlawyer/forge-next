---
name: forge-dev
description: How to build, change, test and integrate code in the FORGE (forge-next) repository. Use before implementing or reviewing any FORGE module, adding a provider/evaluator/reward/optimizer plugin, touching the sandbox or resource limits, recording a benchmark, or merging an agent branch.
---

# Working on FORGE

Read `CLAUDE.md` first (rules, commands, layout). This skill is the how-to.

## 1. Before you write code

1. Find the module owner in `docs/ARCHITECTURE.md` §Ownership. Edit only your own files.
2. Read the contracts you depend on: `src/forge/contracts/{types,protocols,errors,registry}.py`.
   They are the integration surface. If one is wrong or missing, write the requested change
   into your report (`docs/modules/<module>.md` → "Contract change requests") and work around it
   locally (adapter in your own module) — don't edit contracts.
3. Check `evidence/m0/` facts in CLAUDE.md before designing anything about limits or telemetry.

## 2. Implementing a module

- Public surface: export from `src/forge/<module>/__init__.py`; everything else is private (`_x.py`).
- Raise only `forge.contracts.errors` exceptions across module boundaries; wrap third-party errors
  with `raise XError(...) from exc`.
- Optional dependency pattern (never import at module top level):

```python
def _playwright():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise SandboxUnavailable("install forge[browser]: playwright missing") from exc
    return sync_playwright
```

- Every blocking call has a timeout. Every subprocess has a kill path. Every resource
  (browser, DB connection, Job handle) is closed in `finally`/context manager.
- Thread-safety: runtime executes jobs on worker threads; anything shared must be locked or
  per-thread (SQLite: one connection per thread or a lock).
- Register plugins via `forge.contracts.registry.REGISTRY.register(kind, name, factory)` in your
  module's `__init__` or `plugin.py`; third parties use entry-point group `forge.plugins`.

## 3. Tests (required for "done")

Location `tests/<module>/test_*.py`. Each module needs: unit tests, error-path tests,
at least one integration-style test with real collaborators (or the in-repo fakes:
`ScriptedProvider`, `FakeSandbox`, in-memory store), and regression tests for any bug fixed.

```
py -3.13 -m pytest tests/<module> -q
py -3.13 -m pytest tests/<module> -q -m "not browser and not live"   # fast loop
```

Markers: `browser`, `live`, `windows`, `linux`, `slow`. Platform-specific tests must
`pytest.skip` cleanly elsewhere. Keep the machine safe: one Chromium per test process,
no allocation > 512 MB, no unbounded waits, no `ollama pull`.

Also confirm 3.11 compatibility for syntax: `py -3.11 -m compileall -q src/forge/<module>`.

## 4. Sandbox and security checklist (any code path touching model output)

- Model output → `forge.pipeline` extraction → `SandboxRequest.code` only. Never Python eval/exec,
  never subprocess/shell.
- Browser: network routed to abort (`page.route("**/*", abort)` except the harness `about:blank`/data),
  no downloads, no file chooser, JS dialogs auto-dismissed, timeout enforced both in-page and by
  the host (kill the worker process on overrun).
- Process limits from `forge.resources.limits` (Windows Job Object; POSIX rlimits + supervisor).
- Artifacts: content-addressed names (sha256), written under the artifact root only; reject path
  separators/`..` in any caller-provided name; cap sizes.

## 5. Benchmarks and research claims

Use `forge.evaluation` benchmark runner; it records hardware, OS, Python/package versions,
model config (name, quantization, digest), dataset version, procedure, repetitions and raw rows
into `benchmarks/results/<UTC>-<name>.json`. BENCHMARKS.md may only quote such files, linking
them. Say "simulated"/"estimated" whenever true. No cross-system efficiency claims without a
controlled comparison run in-repo.

## 6. Finishing work on an agent branch

1. `py -3.13 -m pytest tests/<module> -q` green (paste the summary line into your report).
2. Write/refresh `docs/modules/<module>.md`: purpose, public API, design decisions, limitations,
   test status, contract change requests, dependencies (purpose + resource cost).
3. Commit in small logical commits on your branch. Do not merge; the architect merges.
4. Final report: files, tests (real output), known defects, blockers, requested contract changes.

## 7. Integrating (architect)

```
cd D:\Projects\forge-next
git merge --no-ff agent/<name> -m "integrate: <module>"
py -3.13 -m pytest -q
```

Resolve conflicts in favour of the contracts; rerun the full suite before the next merge;
update CHANGELOG.md and the acceptance matrix (`docs/ACCEPTANCE.md`).
