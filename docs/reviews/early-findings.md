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
| E15 | **High** | a1-core `src/forge/api.py:575` × `src/forge/optimize/strategies.py:35-37` (`SingleShot.optimize`) | The facade passes `budget=None` when the caller gives none (the default `run_task("...")`); `SingleShot.optimize(budget: int = 1)` forwards `None` to `RunContext`, which raises `ValidationError("budget must be an integer >= 1")`. | Contract v1.1 says `budget=None` means "optimizer default"; BestOfN/Refine honour it, SingleShot does not. **Every default `run_task`/`submit_task`/`forge run` fails** (overlay run: 14 integration tests failed on it). Fix in SingleShot (`budget=None -> 1`) and/or have the facade fall back to `config.pipeline.budget`. |
| E16 | Medium (fixed in a1-core working tree since) | a1-core `src/forge/api.py:464-468` (`_health_models`) | `_status(..., provider=..., **h)` while every provider's `health()` also returns `"provider"` → `TypeError` → `health()["models"]["ok"]` was always `False`. | Seen in the snapshot copied for the overlay run; the current a1-core tree merges dicts ("ours win on key clashes"). Kept here because `tests/integration/test_int_pipeline.py::test_health_reports_components` is the regression test. |
| E17 | Low | a1-core `src/forge/cli/_main.py:455` | `--json` is a global option: `forge --json doctor` works, `forge doctor --json` (the form in the QA brief/docs) is rejected with "unrecognized arguments". | Either accept `--json` on each sub-command (`parents=[common]`) or document the global form. QA tests use the global form. |
| E18 | Medium | a1-core `src/forge/cli/_main.py:208-236` / facade `run_task` | With `provider=ollama` and Ollama unreachable, `forge --json run` exits **0** and prints `best_reward: 0.0`. | INTERFACES.md: "no Ollama → `run_task` raises `ModelUnavailable`". The pipeline turns the generate failure into a 0-score candidate, so scripts and CI cannot tell "model down" from "bad answer". Raise (or exit non-zero with `model_unavailable`) when every candidate failed at the generate stage with `ModelUnavailable`. Test: `test_int_cli.py::test_unreachable_ollama_is_reported_not_crashed`. |
| E19 | Low | a1-core `src/forge/dashboard/_server.py:165-169` | `int(Content-Length)` is unguarded: `abc` → uncaught `ValueError` (traceback on server stderr, connection dropped with no response); `-5` → `rfile.read(-5)` reads until EOF, holding the handler thread until the client closes. | Parse defensively and send 400 for anything that isn't `0..65536`. Tests: `test_sec_dashboard.py::test_malformed_content_length_does_not_hang_or_500[abc,-5]`. |
| E20 | Low | a1-core `src/forge/dashboard/_server.py:80-82` | `host_allowed` returns `True` for every Host header when bound to `0.0.0.0`/`::`. | The DNS-rebinding defence is switched off exactly when the dashboard is exposed. Allow loopback names + configured hostnames/IPs instead. |
| E21 | Info (positive) | a1-core `src/forge/dashboard/_server.py` | Per-launch token (`secrets.token_urlsafe`, `hmac.compare_digest`), Host allowlist, Origin + `Sec-Fetch-Site` checks on POST, 64 KiB body cap, nonce CSP, nosniff, artifacts served with a safe-MIME allowlist + `CSP: sandbox`. | Answers most of contracts-review #3/#12 in code; the contract should still pin it. |

### Overlay verification run (2026-12-17)

To check the QA suites against real code before integration, the in-progress modules were **copied**
(read-only) into a scratch overlay: `a1-core/src/forge` (already containing main's contracts v1.2 +
optimize/models/resources) + `a4-genexec` sandbox/artifacts/pipeline + `a5-eval` evaluation. Nothing
was written to any agent worktree. Results, `py -3.13`, `-m "not browser"`:
- unpatched overlay: `22 failed, 193 passed, 30 deselected, 11 xfailed`; 14 failures were E15
  (`budget=None`), 1 was E16, 4 were the CLI's global `--json` (E17; QA tests adapted), the rest below.
- with E15/E16 patched **in the scratch copy only**: `5 failed, 210 passed, 30 deselected, 11 xfailed`.
  After adapting the QA CLI test to A1's summary output, the remaining failures are all real
  defects: E18 (1), E19 (2), E6 (1, Ollama URL credentials echoed in `health()` and errors).
- browser (`-m browser`, one Chromium): `1 failed, 29 passed`: real-Chromium red-square integration
  (screenshot artifact, centre pixel red, scores > 0, broken code scores 0, host survives) and 24/25
  corpus samples passed with **zero canary hits**. The remaining sample (09 top navigation) was a QA
  expectation error: the sandbox correctly reports `SandboxViolation` "navigated the harness page away"
  and fails every check. `expected.json` now accepts that (`violation_ok`); it passes on re-run.

Not reviewed in depth yet (time-boxed): a5-eval evaluators/benchmark (quick scan only: `is_simulated`
is set when a scripted provider or fake sandbox is detected — good), a6-optimize (merged on main per
a1-core history; policy-clean).
