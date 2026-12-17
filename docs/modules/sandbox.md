# forge.sandbox (A4 GenExec)

Runs **untrusted, model-generated JavaScript** in headless Chromium and returns a `SandboxResult`
(checks, console, page errors, blocked network attempts, DOM stats, screenshot artifact, resource usage).
Generated code is treated as hostile. It never touches the Python interpreter: it is only ever a string
passed into the browser.

## Public API

```python
PlaywrightSandbox(config: SandboxConfig, *, artifacts: ArtifactStore, limiter=None)  # Sandbox
FakeSandbox(*, artifacts=None, behaviour=None)                                        # Sandbox, no browser
build_harness(request: SandboxRequest) -> str                                          # harness HTML
find_browser(channel="") / probe_available(channel="")                                 # cheap discovery
```
Registry: `sandbox/playwright` → `PlaywrightSandbox(config.sandbox, artifacts=..., limiter=...)`,
`sandbox/fake` → `FakeSandbox(artifacts=...)`. Importing `forge.sandbox` never imports Playwright. A
missing Playwright or Chromium makes `available()` return False and `execute()` raise `SandboxUnavailable`.

`PlaywrightSandbox` extras: `warm()` (start the worker now), `worker_pid`, `worker_job_pids()`,
`worker_info`, `close()` (idempotent), context manager.

## Architecture

```
host (forge process)                    worker: python -m forge.sandbox._worker (JSON lines on stdin/stdout)
PlaywrightSandbox ──spawn_limited──►    Job Object / POSIX session  ─── Playwright driver ─── Chromium (+renderers)
  reader thread (stdout → queue)          per request: new BrowserContext + page, closed afterwards
  per-request deadline = timeout+2 s      route("**/*") abort, offline, CSP, stubs, dialogs dismissed
  on overrun: kill whole tree, restart    screenshot → base64 → host → ArtifactStore (kind="screenshot")
```

* The worker is long-lived (one Chromium launch is reused) and is started lazily under
  `forge.resources.limits.spawn_limited` with `config.worker_limits`. Its lifetime wall is set to 6 h,
  `max_processes` gets a floor of 32 (default 64) because Chromium spawns several processes, and
  `job_memory_bytes` defaults to `memory_bytes`. The worker is recycled before reaching 70 % of the
  job-wide CPU-time limit or of its lifetime, after 500 requests, or when a request carries different
  `limits`.
* If `forge.resources` is missing (or reports `LimitsUnavailable`) the worker runs as a plain subprocess
  in its own process group, with only the host deadline and tree kill (`taskkill /T` / `killpg`). This is
  recorded as `resource_usage.limits_applied["fallback"]`. If a `ProcessLimiter` is given and
  `spawn_limited` is missing, each request runs as a one-shot worker under `limiter.run()`.
* The host reads replies on a reader thread with a deadline of `request.timeout_s + 2 s`. If the reply
  is late (e.g. `while(true){}`), the whole tree is killed (`LimitedProcess.kill("wall_timeout")`). The
  result is `ok=False, timed_out=True, error=SandboxTimeout`, and the next request starts a fresh worker.
  If the worker crashes, the result carries `SandboxError` (exit code, stderr tail) and the worker restarts.
* Blocked requests are streamed to the host while a request runs, so they still show up in a timeout result.

## Harness page contract (v1.3)

`<canvas id="forge-canvas" width=W height=H>`; body margin 0, background `#ffffff`.
`window.__forge` is a frozen object on a non-writable, non-configurable `window` property:

| member | meaning |
|---|---|
| `canvas` | the original canvas element |
| `pixel(x, y)` | **raw** canvas RGBA (`getImageData`), `null` if out of bounds |
| `compositedPixel(x, y)` | colour composited onto white (what the screenshot shows) |
| `colorFraction(hex, tol=24)` | fraction of canvas pixels whose colour composited onto white has per-channel max abs diff ≤ tol |
| `errors`, `console`, `stats` | copies of the in-page error list, console buffer and counters |
| `width`, `height`, `seed` | request values |

Prelude, which runs before the user code:
* `Math.random` = mulberry32(seed); `crypto.getRandomValues`/`randomUUID` are seeded too.
* `frozen_time_ms` (optional) sets up a virtual clock. `Date`/`Date.now`/`performance.now` start there,
  advance 1/60 s per animation frame and 1 µs per read, so busy-wait loops still end.
* Stubs that record and fail: `fetch`, `XMLHttpRequest`, `WebSocket`, `EventSource`, `Worker`,
  `SharedWorker`, `importScripts`, `RTCPeerConnection`, `WebTransport`, `navigator.sendBeacon`,
  `window.open`. `alert`/`confirm`/`prompt`/`print` become counted no-ops.
* Console methods write to a capped in-page buffer: 200 entries, 500 chars each, plus a drop counter.
  This is so `console.log` spam cannot flood the CDP channel.
* Capture-phase `error` and `unhandledrejection` listeners.

**Injection.** The code is never part of the HTML. After `set_content`, the worker calls
`page.evaluate(RUN_USER_CODE_JS, code)`, which receives the code as a JSON value and sets it as the
`.text` of a new `<script>`. A `</script>` sequence in the code therefore cannot break out (tested).
`load`/`DOMContentLoaded` listeners and `window.onload` registered by the code are invoked after it
runs, because the page has already loaded by then.

Helpers capture `Reflect.apply`, canvas/2D prototype methods and property accessors at prelude time.
Poisoning `getImageData`, `getContext`, `Reflect.apply` or `Array.prototype.slice` does not change
`pixel`/`colorFraction` (tested).

## Threat model and layers of defence

Attacker: the generated JS, with full control of the page realm. Goals: reach the network or the host
filesystem, exhaust host CPU/RAM, hang the pipeline, fake its own score, or crash the host.

| # | Layer | Enforces |
|---|---|---|
| 1 | Python never evaluates model output; code is passed only as a JSON string to Chromium | no host code execution |
| 2 | Separate worker process inside a Job Object (Windows) / session + rlimits (POSIX) | memory per process, job-wide CPU time, tree kill on close |
| 3 | Host deadline + tree kill + lazy restart | hangs (`while(true)`), dead/wedged worker |
| 4 | Chromium OS sandbox (`chromium_sandbox=True`, falls back only if the launch fails; reported in `dom_stats.chromium_sandbox`) | renderer cannot touch the filesystem/OS |
| 5 | Fresh offline `BrowserContext` per request: `service_workers="block"`, `accept_downloads=False`, no permissions, `route("**/*")` aborts **every** request, `route_web_socket` closes sockets | no network, no state carried between candidates |
| 6 | CSP `default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:` plus `connect-src/frame-src/worker-src/object-src/base-uri/form-action 'none'` | subresources, eval, workers, frames |
| 7 | API stubs, dialog auto-dismiss, popups closed, main-frame navigation detected → `SandboxViolation` | convenience and recording |
| 8 | `--js-flags=--max-old-space-size=256` | JS heap bombs crash the renderer early (contained, reported as `SandboxError`) |

### Verified on this machine (Windows 11, Playwright 1.62, Chromium 151, real `spawn_limited`)

Browser tests in `tests/sandbox/test_sandbox_browser.py` cover these. A local HTTP canary on port 0
received **zero** connections across 17 exfiltration vectors, and each vector was recorded in
`blocked_requests`. The vectors: fetch, XHR, `new Image().src`, `<link>` stylesheet, CSS `@import`, CSS
background, `<script src>`, dynamic `import()`, iframe to http, fetch from a fresh iframe realm,
WebSocket, EventSource, sendBeacon, `window.open`, form submit, `location.href`, meta refresh.
They also verify:
* `while(true){}` and async infinite loops time out within timeout + 3 s; the next request succeeds.
* A memory bomb (array doubling) is contained; the next request succeeds.
* Worker crash recovery (worker killed mid-request).
* Alert spam (15,000 dialogs) finishes in under 5 s; a real dialog from a fresh iframe realm is dismissed.
* Console spam is capped.
* Tampering with `__forge` fails, including `let __forge = ...` (SyntaxError).
* The `max_code_bytes` limit is enforced.
* The worker and its Chromium processes are inside the Job Object (`LimitedProcess.pids()`), and none
  survive a timeout kill.
* All 24 `canvas-basic` reference solutions (A5) pass on the real harness with `DefaultEvaluator`;
  a blank canvas fails.

### Not guaranteed / known limits

* **In-page checks are not authoritative.** They run in the same realm as the hostile code. They are
  hardened against casual tampering, but code can still draw whatever satisfies them or redefine
  globals that checks reference. The screenshot, evaluated on the host, is the trustworthy signal.
  Check expressions come from task authors and are wrapped textually; they are trusted input.
* **Whole-tree memory cap.** On Windows `memory_bytes` is a *per-process* commit cap. The sandbox sets
  `ProcessLimits.job_memory_bytes`, but the merged `forge.resources.limits` does not apply it yet: its
  `limits_applied` has no job-memory entry. Until it does, total tree memory is bounded only by
  `memory_bytes` × process count (`max_processes` 64) and the V8 heap flag.
* Without `forge.resources` (fallback mode) there is no memory or CPU cap; only the host deadline applies.
* POSIX: memory enforcement is polled (100 ms) by A2's supervisor and can miss spikes. Not tested here
  (Windows-only machine).
* CSP-blocked attempts are recorded by parsing Chromium's console text ("Content Security Policy").
  A Chromium wording change would lose the *record*, not the *block*.
* `pixel`/`colorFraction` read WebGL canvases via `drawImage`; without `preserveDrawingBuffer` they
  may read blank.
* CPU spin inside the timeout and timing side channels are not prevented. `Date` is only virtualised
  when `frozen_time_ms` is set.
* `available()` checks that *some* Chromium build exists under the Playwright browsers path (or the
  channel's executable). It does not check for the exact revision Playwright expects; a mismatch surfaces
  as `SandboxUnavailable` from the worker at first use.

## Measured timings

From `evidence/sandbox/20261217T105051Z-sandbox-latency.json` (`python -m forge.sandbox._measure`;
machine shared with other agents, so indicative):
* Cold start (python + driver + Chromium launch): 1.20 / 1.11 / 1.03 s.
* Warm request (512×512, 50 rects, 1 check, screenshot): `settle_ms=0` median 0.136 s (n=20);
  `settle_ms=500` median 0.671 s.
* `while(true)` with `timeout_s=3`: returned after 5.24 s. The next request, including the worker
  restart, took 1.25 s.

## Tests

`py -3.13 -m pytest tests/sandbox -q` covers 41 browser tests (one session-scoped Chromium) and 24 unit
tests. The unit tests cover the harness, PNG, FakeSandbox, the registry, import without Playwright,
`spawn_limited` wiring via a fake module, the recycle policy, limits override and one-shot limiter mode.

## Contract change requests

1. `forge.resources.limits`: apply `ProcessLimits.job_memory_bytes`. `_winapi.Job.set_job_memory_limit`
   exists but `_JobBackend` does not call it. (A2)
2. `SandboxResult` has no fields for `console_dropped`, `dialogs`, `chromium_sandbox` or
   `worker_duration_s`; they currently live in `dom_stats`. Consider a `diagnostics: dict` field.
