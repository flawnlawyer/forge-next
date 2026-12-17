# Contract review — `src/forge/contracts` (v1.0, with v1.1 delta) and `docs/INTERFACES.md`

Reviewer: A7 QA/Security. Date: 2026-12-17. Base reviewed: `918e68a` (contract v1.0) plus the
v1.1 delta (`e7b396c`: `Optimizer.optimize(budget: int | None, cancel=...)`, `Candidate.prompt_variant`).
Method: read every contract file; probed behaviour with small scripts on `py -3.13` and `py -3.11`;
cross-checked against in-progress implementations in the agent worktrees (read-only).

Executable evidence: `tests/regression/test_contract_edges.py`. Confirmed defects are
**strict xfails** tagged `CR-01…CR-07` (main stays green; a fix without removing the marker turns
the suite red; `FORGE_QA_STRICT_CONTRACTS=1` runs them as plain failures). Every issue below that
has a test says so; the rest are design gaps that cannot be expressed as a failing test of today's code.

Severity: **High** = can cause wrong results, duplicate execution or a security bypass in a normal
deployment; **Medium** = likely bug or leak under realistic use; **Low** = footgun / hygiene.

## Ranked issues

### 1. High — Jobs have no owner/lease: recovery re-runs jobs that are still running in another process
`JobRecord` has no owner (pid/host/boot id) and no heartbeat. `Runtime.recover()` can therefore
only assume that every `RUNNING` job's owner is dead. FORGE explicitly has several processes on one
home dir (CLI `forge run`, a long-running dashboard, a benchmark). The A1 implementation does exactly
this (`a1-core/src/forge/runtime/_runtime.py:321-336`): the second process marks the first process's
live jobs `INTERRUPTED` and re-queues them → the same task runs twice, two browsers, double model
load (breaks the 1-browser/1-model budget on a 16 GB machine), and the two writers race on the row.
**Fix:** add `owner: str` (pid@host + process start time) and `heartbeat_at: float` to `JobRecord`;
recover only jobs whose owner is not alive (or heartbeat older than N×poll); or take a lock file per
home (`<home>/runtime.lock`) and refuse a second runtime. Specify it in INTERFACES.md.

### 2. High — Check results and in-page helpers are evaluated inside the realm the untrusted code controls
`SandboxRequest.checks` are "JS expressions evaluated after settle" in the same page as the model's
code, and `EvalResult.components["checks"]` feeds the reward used for best-of-N, refinement, bandits
and GRPO export. Any check that reads page state (`window.score === 1`, `document.title`, a global the
task told the model to set) is trivially satisfiable by the model — reward hacking that an optimiser
will discover. The A4 harness is good here (frozen non-configurable `window.__forge`, captured
primitives, code injected as a value — corpus sample `17_tamper_forge.js` attacks it), but the
**contract** does not require any of that, so a different `Sandbox` implementation is conformant
while being gameable. **Fix:** state in `protocols.Sandbox`/INTERFACES that (a) the visual score must
be computed host-side from the screenshot artifact (A5 already can), (b) in-page helpers must be
frozen before user code runs, (c) checks are task-authored and must only use `window.__forge.*`
helpers, and (d) add an `integrity` component (did the code touch `__forge`, `Math.random`,
prototypes) so rewards can gate on it.

### 3. High — Dashboard security surface is not in the contract
`DashboardConfig` has only `host`/`port`. INTERFACES.md does not define the `forge.dashboard` public
API (constructor/factory, port-0 support, shutdown), the endpoint list, or the auth model. Missing:
per-launch random token (and how the CLI hands it to the browser), `Host`-header allowlist against
DNS rebinding (a loopback bind alone does **not** protect a local HTTP API from a malicious web page),
`Origin` check / no CORS for mutations, request-body cap, which endpoints mutate, and how artifacts
are served (see 12). A1's in-progress `forge.dashboard` implements most of this (early-findings E21), but none of it is binding. QA suites `tests/integration/test_int_dashboard.py` and
`tests/security/test_sec_dashboard.py` encode the expected behaviour and currently skip via a probing
adapter (`tests/integration/dashboard_probe.py`). **Fix:** add `DashboardConfig.token: str = ""`
(empty = generate per launch), `allowed_hosts`, `max_body_bytes`; specify
`create_server(forge, *, host, port) -> ThreadingHTTPServer` (or similar) and the endpoint table.

### 4. Medium-High — `Serializable.from_dict` is used at trust boundaries but is not a validator (CR-02, CR-03, CR-04)
Probed on 3.11 and 3.13:
- missing required field → `TypeError`; bad enum value → `ValueError` — neither is a `ForgeError`,
  violating "only forge errors cross module boundaries" (**CR-02**, 2 tests);
- a `str` where `List[str]` is expected is split into characters:
  `GenerativeTask.from_dict({"checks": "window.ok"})` → 9 one-character check expressions;
  `ForgeConfig.from_dict({"plugins": "mypkg"})` → `['m','y','p','k','g']` (**CR-03**, 2 tests);
- scalars are never checked: `{"recover_on_start": "false"}` stays the truthy string `"false"`,
  `width="huge"` is accepted, `spec=None` is accepted for a required dataclass (**CR-04**, 3 tests).
These inputs arrive from dashboard POST bodies, suite JSON files (`load_suite(path)`), TOML and DB rows.
A1's `forge.config` has its own coercer and is fine; everyone else gets the raw one.
**Fix:** `from_dict(data, *, strict=False)`; in strict mode coerce/validate scalars (bool from
"true"/"false" only, int/float with range), reject `str` for list fields, and wrap all errors in
`ValidationError(details={"field": path})`. Use strict mode at every external boundary.

### 5. Medium — `to_dict` output is not strict JSON (CR-05)
`EvalResult(score=nan).to_dict()` serialises as `NaN`; `JSON.parse` in the dashboard rejects the whole
payload, and SQLite/JSON consumers disagree on it. NaN arises naturally (stdev of one sample, 0/0 in
coverage). **Fix:** map non-finite floats to `None` in `_to_jsonable` (or raise) and document it.

### 6. Medium — Plugin loading is an implicit code-execution and supply-chain surface (CR-06, CR-07)
`Registry.get()` silently imports every installed distribution's `forge.plugins` entry point on first
use; there is no opt-out or allowlist; `ForgeConfig.plugins` imports arbitrary module names (and via
CR-03 a string becomes single-letter module names). `load_entry_points` sets the "loaded" flag before
loading, outside the lock, so a concurrent `get()` sees `NotFound` for a plugin that is mid-load
(**CR-06**, deterministic repro). Load errors are returned only to the first caller and `get()`
discards them (**CR-07**). **Fix:** load under a dedicated lock (others wait); keep `errors`
on the registry and surface them in `health()`; `FORGE_PLUGINS_AUTOLOAD=0` / `allowed_plugins`.

### 7. Medium — No state-machine or compare-and-set in `Store.update_job`
`update_job(**fields)` is read-modify-write. With two processes (issue 1) or a cancel racing a
finishing worker, last writer wins; there is no allowed-transition table (e.g. `CANCELLED → SUCCEEDED`
must be impossible). A1 holds an in-process lock only (`storage/_sqlite.py:137-151`) and
`JobState(v)` there raises `ValueError`. **Fix:** `update_job(job_id, *, expect_state=None, **fields)`
performing `UPDATE … WHERE state=?` atomically and raising `ValidationError` on a forbidden transition;
document the transition table next to `JobState`.

### 8. Medium — Errors cross processes and storage as dicts but cannot be re-hydrated; `details` is unpoliced
`ForgeError.to_dict()` exists, there is no `error_from_dict()`/code→class registry, so
`JobRecord.error`, `SandboxResult.error`, `StageRecord.error` cannot be turned back into the right
exception (`retryable` is lost for logic). `details` "must never contain secrets" but nothing helps:
A3 already puts the full Ollama URL (with any `user:password@`) into `details` and the message
(`a3-models/src/forge/models/ollama.py:98-102,140-141,199-201,436`). **Fix:** add
`errors.from_dict()`, and a `errors.safe_details()` helper (truncate strings, redact URL userinfo and
secret-named keys, JSON-only) used by `ForgeError.__init__`.

### 9. Medium — Unbounded fields in persisted/streamed records
No size limits for `SandboxResult.console/page_errors/blocked_requests`, `CheckResult.value`
(model-controlled!), `Event.data`, `GenerationResult.text`, `Candidate.raw_output`, `StageRecord.output`.
The model controls several of them (`24_console_flood.js`, a check returning a 100 MB string).
A4 caps console at 200 entries × 500 chars in practice; the contract should make caps normative
(e.g. 200 entries, 2 KiB per entry, 64 KiB per check value, 1 MiB per record) so the store and
dashboard can rely on them.

### 10. Medium — Timeouts: unbounded defaults and three sources of truth
`Forge.wait`/`Runtime.wait(timeout=None)` wait forever (CLAUDE.md: "every wait has a timeout"); what
`wait` returns on timeout is unspecified (A1 returns the non-terminal record; a caller checking only
`.state` may misread it). The sandbox deadline exists three times (`SandboxConfig.timeout_s`,
`GenerativeTask.timeout_s`, `SandboxRequest.timeout_s`) with no precedence rule; code size limits
exist twice (`SandboxConfig.max_code_bytes`, `extract_code(max_bytes)`). **Fix:** document
"request = min(task, config)"; give `wait` a finite default or raise `JobTimeout`.

### 11. Medium — Underspecified facade outputs block black-box testing
- Job ↔ run linkage: the `pipeline.run` job `result` schema is unspecified (A1 uses
  `{"run_id","best_reward","best_id"}`); A1 also added `job_id=` to `Store.list_runs`, which is not in
  the `Store` protocol (other Store implementations/fakes will break).
- `health()` schema unspecified (A1: flat `{component: {"ok","error","details"}, "overall": …}`).
- `Forge.jobs(**filters)` / `runs(**filters)` / `events(**filters)` filter names unspecified.
- Benchmark results location: A1 writes `<home>/results/`; the forge-dev skill says
  `benchmarks/results/<UTC>-<name>.json`; §11 fields of the results file are not listed in INTERFACES.
**Fix:** pin these in INTERFACES.md; QA tests currently accept either shape where reasonable.

### 12. Low-Medium — Artifacts: no lifecycle, absolute paths, caller-chosen MIME
`ArtifactStore` has no `exists/list/delete/gc`, so retention is impossible to implement uniformly
(screenshots accumulate on a small disk). `ArtifactRef.path` is absolute and will be sent over HTTP
(home-path disclosure). `mime` is caller-supplied: if the dashboard serves an artifact with its stored
MIME (`text/html`, `image/svg+xml`) it becomes stored XSS on the dashboard origin.
(A1's dashboard already serves artifacts with a safe-MIME allowlist and `CSP: sandbox`, see early-findings E21.) **Fix:** add `delete`/`iter_refs`; the contract should require the dashboard to serve artifacts with an allowlisted MIME map,
`X-Content-Type-Options: nosniff`, `Content-Security-Policy: sandbox`.

### 13. Low-Medium — Child environment default
`ProcessLimiter.run(env=None)` means "inherit everything", so every limited child (Chromium worker)
receives all user secrets. A4 filters with a denylist regex (`a4-genexec/.../sandbox/_playwright.py:48`)
which misses e.g. `DATABASE_URL=postgres://u:pw@…`, `*_SESSION`, `*_PAT`. **Fix:** contract default =
minimal allowlisted environment (PATH, SYSTEMROOT, TEMP, LOCALAPPDATA, PLAYWRIGHT_BROWSERS_PATH …).

### 14. Low-Medium — Configuration gaps
- `ModelConfig` has no `allow_remote` although `OllamaProvider(allow_remote=False)` exists; a remote
  Ollama URL in config can therefore never be enabled deliberately — or will be enabled by a facade
  that hard-codes `True`.
- `FORGE_<SECTION>_<KEY>` is ambiguous for nested sections (`resources.budget.*`), and `FORGE_HOME`
  (used by the CLI) is outside the scheme; list/dict env parsing is unspecified. A1 resolves this in
  `forge.config` docstrings — promote that to the contract.
- `ForgeConfig.extra` is free-form, so secrets end up in config snapshots unless every writer calls
  `redact`; make "config snapshots are redacted" normative (QA test: `test_sec_secrets.py`).

### 15. Low — `JobState` (`str, Enum`) stringifies as `"JobState.RUNNING"` (CR-01)
`json.dumps` is fine, but `str()`, `"%s"` and f-strings give `JobState.RUNNING`, and `_to_jsonable`
uses `str(k)` for dict keys, so `{JobState.RUNNING: n}` (a natural "jobs by state" summary) serialises
to `{"JobState.RUNNING": n}` and does not round-trip (**CR-01**). **Fix:** `__str__ = lambda s: s.value`
on `JobState`/`StageStatus`, and `_to_jsonable` should use `k.value` for Enum keys.

### 16. Low — `GenerationRequest.images` accepts "file paths"
A provider will read any path it is given and send the bytes to the model server. If a task or
request can be influenced from the dashboard or a suite file, that is an arbitrary local file read.
**Fix:** artifact ids only; resolve through `ArtifactStore`.

### 17. Low — Missing schema stamps
Persisted records (`ExperimentRecord`, results JSON, JobRecord rows) do not carry `CONTRACT_VERSION`;
with v1.1 already shipped, readers cannot tell which shape they hold. Add `schema: str` to stored
envelopes (A1's SQLite has its own migration version, which covers tables but not JSON payloads).

### 18. Low — Miscellaneous
- `from_dict(instance)` returns the *same* object (aliasing; mutation of the "copy" mutates the original).
- `_HINT_CACHE` is an unlocked dict (benign race, duplicate work only).
- `AdmissionController.release(ticket)`: double release and leaked tickets on crash are unspecified.
- Long-lived sandbox workers accumulate job-wide CPU time across requests; A4 mitigates by recycling
  at a fraction of the cap — the contract should state that `ProcessLimits` on a reusable worker are
  lifetime limits and per-request CPU must be enforced by the owner.
- `new_id` is ms-sortable only; fine, but do not rely on ordering within one millisecond.

## What holds (verified)

- Every contract dataclass round-trips its defaults through strict JSON on 3.11 and 3.13
  (`test_every_contract_type_roundtrips_defaults_through_json`).
- Error codes are unique and their dicts are JSON-safe.
- Mutable defaults are not shared between instances; `DashboardConfig.host` defaults to loopback;
  default sandbox worker limits are all set (memory, CPU time, wall, kill-on-close).
- `ForgeError` subclasses pickle with `details` and extra attributes intact (they should still never be
  pickled across the sandbox boundary — workers use JSON lines, which A4 does).
