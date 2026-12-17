# Early findings — in-progress agent worktrees (read-only review)

Reviewer: A7 QA/Security. Snapshot: 2026-12-17, working trees as found (including uncommitted files).
Line numbers refer to that snapshot and will drift. Nothing here was modified in those worktrees.

Automated: `py -3.13 tools/policy_scan.py <worktree>/src/forge` → **0 findings in all six trees**
(a1-core 23 files, a2-resources 16, a3-models 14, a4-genexec 21, a5-eval 15, a6-optimize 13).

| # | Sev | Where | Finding | Reasoning / fix |
|---|---|---|---|---|
| E1 | High | a1-core `src/forge/runtime/_runtime.py:321-336` (`recover`) | Every `RUNNING` job is treated as orphaned and re-queued on start. | A second process on the same home (CLI while the dashboard runs) re-runs live jobs: duplicate execution, 2 browsers / 2 model loads, racing writers. Needs owner+heartbeat or a home lock file (contract review #1). |
| E2 | Medium | a1-core `src/forge/storage/_sqlite.py:137-151` (`update_job`) | Read-modify-write, in-process `RLock` only; `JobState(v)` raises `ValueError`. | Lost updates across processes; terminal state can be overwritten. Use `UPDATE … WHERE state=?` and raise `ValidationError` (review #7). |
| E3 | Low | a1-core `src/forge/api.py:723-725` | `self.store.list_runs(..., job_id=job_id)` — parameter not in the `Store` protocol. | Breaks any other Store implementation/fake; either add to the contract or filter in the facade. |
| E4 | Low | a1-core `src/forge/runtime/_runtime.py:279-281`, `api.py:719-720` | `wait(timeout=None)` blocks forever; on timeout returns a non-terminal record silently. | CLAUDE.md rule "every wait has a timeout"; callers must check `.state.terminal`. |
| E5 | Low | a1-core `src/forge/config.py:356-366` (`redact`) | Only `str` values under secret-looking keys are masked. | `{"token": 12345678}` or `{"password": {"value": "x"}}` pass through. Mask any non-empty value under a secret key, recursively. |
| E6 | Medium | a3-models `src/forge/models/ollama.py:98,102,140-141,199-201,436` | The full `base_url` (incl. any `user:password@`) is put in `ConfigError`/`ModelUnavailable` messages and `details`, in `health()["url"]`, and in `__repr__`. | These flow into events, job errors, the DB and the dashboard. Strip userinfo before storing `self.base_url` for display (test: `test_sec_secrets.py::test_provider_error_does_not_echo_url_credentials`). |
| E7 | Medium | a4-genexec `src/forge/sandbox/_playwright.py:189-214` | If `forge.resources.limits` is missing or raises `LimitsUnavailable`, the Chromium worker silently runs as a plain subprocess with no memory/CPU cap (recorded only in `applied`). | Security posture degrades without a signal. Emit a warning event, expose it in `health()["sandbox"]`, and allow `sandbox.require_limits=true` to refuse. |
| E8 | Medium-Low | a4-genexec `src/forge/sandbox/_worker.py:115-123` | `chromium_sandbox=True` failure silently retries with the OS-level Chromium sandbox **off**. | Same as E7: report in health/`resource_usage.limits_applied`; make it opt-in on Linux (root/containers) rather than automatic. |
| E9 | Low-Medium | a4-genexec `src/forge/sandbox/_playwright.py:48,130-137` | Child env filtered by a secret-name **denylist** regex. | Misses `DATABASE_URL=postgres://u:pw@…`, `*_SESSION`, `*_PAT`, `*_COOKIE`. Use an allowlist (PATH, SYSTEMROOT, TEMP/TMP, LOCALAPPDATA, PLAYWRIGHT_BROWSERS_PATH, PYTHON* set explicitly). |
| E10 | Low | a4-genexec `src/forge/sandbox/_playwright.py:337,497-499` | `limiter=` from the registry factory signature is only used to choose "one-shot" mode when `forge.resources.limits` is absent; otherwise ignored. | Surprising for callers injecting a limiter (tests, alternative platforms). Document or honour it. |
| E11 | Low-Medium | a2-resources `src/forge/resources/limits.py:527` | Linux peak memory = `VmHWM` of the group leader only, max'd with polled group RSS. | Chromium renderer peaks (children) are only seen by polling, which M0 showed misses short spikes. Document as a Linux limitation or read `memory.peak` from a cgroup v2 when available. |
| E12 | Info (positive) | a4-genexec `src/forge/sandbox/_harness.py` | User code is never embedded in HTML (passed as an `evaluate` argument, set via `script.text`); `window.__forge` is frozen/non-configurable with captured primitives; CSP `default-src 'none'`; network APIs stubbed; context `offline=True`, `service_workers="block"`, `accept_downloads=False`, `route("**/*")` abort. | Matches the security checklist; the corpus suite will verify it in a real browser at Phase 2. |
| E13 | Info | a4-genexec `_harness.py:59` | `Math.random` is assigned, not locked — user code can replace it. | Determinism only, not a security boundary; corpus sample `18_math_random_restore.js` documents it. |
| E14 | Info | repo root (architect) | `pyproject.toml` declares `readme = "README.md"` but no README.md exists. | Current setuptools builds anyway (verified offline wheel build), stricter build backends/`twine check` will complain; CI installs `.[all,dev]`. |

Not reviewed in depth yet (time-boxed): a5-eval evaluators/benchmark (quick scan only: `is_simulated`
is set when a scripted provider or fake sandbox is detected — good), a6-optimize (merged on main per
a1-core history; policy-clean).
