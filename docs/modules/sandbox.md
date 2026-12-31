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
  kill deadline = eff. timeout+2 s       route("**/*") abort, offline, CSP, stubs, dialogs dismissed
  on overrun: kill whole tree, restart    screenshot → base64 → host → ArtifactStore (kind="screenshot")
```

* The worker is long-lived (one Chromium launch is reused) and is started lazily under
  `forge.resources.limits.spawn_limited` with `config.worker_limits`. `max_processes` gets a floor of 32 (default 64) because Chromium spawns several processes, and
  `job_memory_bytes` defaults to `memory_bytes`. The worker is recycled before reaching 70 % of the
  job-wide CPU-time limit, when its remaining lifetime cannot cover the next request, after 500 requests,
  or when a request carries different `limits`.
* **Three wall-clock limits apply:**

  | Limit | Value | What it stops |
  |---|---|---|
  | program | effective timeout: the smaller of the task's `timeout_s` and `sandbox.timeout_s` (both 10 s by default) | nothing that takes longer can succeed: the worker stops a responsive page, and the host turns a success that arrives later into a timeout |
  | host kill | effective timeout + 2 s (default 12 s) | a program that does not end, such as `while(true){}`: the host kills the whole tree |
  | worker lifetime | `worker_limits.wall_timeout_s` (default 60 s) | worker and browser, busy or idle, counted from their start |

  The lifetime is enforced as configured. It never cuts a request short: a request longer than
  `wall_timeout_s - 13 s` (2 s grace, 1 s margin, 10 s to start a browser) is refused, and a benchmark with such a
  task does not start. Only the effective timeout counts here. A
  higher value also saves browser starts (about 1 s each).
* **`sandbox.timeout_s` is a global cap.** It shortens tasks that ask for more and never lengthens one that asks
  for less. To run 30 s tasks, set it to 30 or more; above 47 s, also raise `wall_timeout_s`.
  - It applies to the long-lived worker, the plain-subprocess fallback and one-shot mode. The pipeline applies it
    too, so other sandbox backends receive the capped value; enforcing it is then up to them.
  - The host enforces it with its own clock; nothing in the page is trusted. The 2 s are for the worker to report
    a timeout, not extra running time that can still pass. An endless program does keep a CPU busy until the kill.
  - In one-shot mode the worker signals when it starts the request, and the host counts from there. Without the
    signal the lifetime limit applies.
  - Requested, configured and effective values are recorded in `resource_usage.limits_applied["timeouts"]`, in the
    sandbox stage, in every benchmark row (`sandbox_timeouts`) and per task in the experiment manifest.
  - All timeouts must be numbers in (0, 600]; anything else is rejected.
* If `forge.resources` is missing (or reports `LimitsUnavailable`) the worker runs as a plain subprocess
  in its own process group, with only the host deadline and tree kill (`taskkill /T` / `killpg`). This is
  recorded as `resource_usage.limits_applied["fallback"]`. If a `ProcessLimiter` is given and
  `spawn_limited` is missing, each request runs as a one-shot worker under `limiter.run()`.
* The host reads replies on a reader thread with a deadline of the effective timeout + 2 s. If the reply
  is late (e.g. `while(true){}`), the whole tree is killed (`LimitedProcess.kill("wall_timeout")`). The
  result is `ok=False, timed_out=True, error=SandboxTimeout`, and the next request starts a fresh worker.
  If the worker crashes, the result carries `SandboxError` (exit code, stderr tail) and the worker restarts.
* Blocked requests are streamed to the host while a request runs, so they still show up in a timeout result.

## Linux

The launcher `_netns.py` puts Chromium in user, network, mount, process, IPC and host-name namespaces of its own. Design, checks and
limits: ADR 0004. Tested on Ubuntu 22.04 and 26.04 (x86-64) and 24.04 (ARM64), on GitHub's computers only.

| Needed | Otherwise |
|---|---|
| Linux 5.9 or later, x86-64 or ARM64, not root | the sandbox is unavailable, with the reason |
| Unprivileged user namespaces | the same. `python -I src/forge/sandbox/_netns.py --check` tries them: no output means that it works |
| The bundled headless Chromium and its system libraries (`playwright install --with-deps chromium`) | the same |

**Ubuntu 23.10 and later** let only programs with an AppArmor profile use user namespaces, because these give programs access to more
kernel code. FORGE does not change that setting. An administrator can choose:

| Option | Cost |
|---|---|
| A profile for a Python used only for FORGE (below) | Any program that you run can start this Python and get user namespaces through it. Other programs stay restricted |
| The same profile for the system's Python | As above, for every Python program |
| `kernel.apparmor_restrict_unprivileged_userns=0` | Removes the protection for every program and user. Not recommended |
| Run FORGE elsewhere, or not | None |

```bash
python3 -m venv --copies ~/forge-venv        # --copies: a profile belongs to a file, and a link would lead to the system's Python
sudo tee /etc/apparmor.d/forge-venv <<END
abi <abi/4.0>,
profile forge-venv $HOME/forge-venv/bin/python* flags=(unconfined) {
  userns,
}
END
sudo apparmor_parser -r /etc/apparmor.d/forge-venv
```

Both kinds of profile were tried in CI: the check passed with this one while the system's Python was still refused, and CI runs the tests with one for its own Python.

**macOS** stays unavailable: Chromium's native sandbox cannot start inside another Seatbelt sandbox (ADR 0004, `evidence/posix/macos-seatbelt.json`).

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

## Where code runs and how checks measure

| World | What runs there | Trust |
|---|---|---|
| Page (main) world | generated code, the harness prelude, `page:` checks | attacker-controlled |
| Isolated world `forge-checks` | all other checks and their `__forge` helpers | not reachable from page scripts |
| Host (Python) | screenshot decoding, visual score, reward | trusted |

1. The harness page loads. The worker creates the isolated world over CDP and pins it to the canvas
   element, before the generated code runs. The two worlds share the DOM, not globals or prototypes.
2. The generated code runs and settles. Page-reported errors, console lines and counters are read as
   untrusted data for the result record. Nothing the page reports is passed to the isolated world.
3. The isolated world copies the canvas once. `pixel`, `compositedPixel` and `colorFraction` read that copy,
   so all checks measure the same frame. `__forge.canvas` is still the live element.
4. Checks run one by one, then the screenshot is taken, then the world is probed again.

**Failure is closed.** There is no fallback to the page world.

| Event | Result |
|---|---|
| A check throws or has a syntax error | that check fails |
| Canvas removed, moved to another document or unreadable | all checks fail with the reason |
| Document replaced before, during or just after the checks | all checks fail, `ok=False`, `sandbox_violation` |
| CDP session lost | remaining checks fail and the request reports an error |
| Isolated world cannot be created | request error, no checks |

The world is addressed by its unique context id, so a new document cannot take its place.

### What "executed cleanly" means

A program executed cleanly (`ok=True`) if it finished inside its time limit, the harness page was not replaced, it opened no
other window, and **the browser reported no uncaught exception**.

| Counts as a crash | Does not count |
|---|---|
| An exception nothing in the program catches: main code, timers, animation frames, event handlers, observers, `load` listeners, code run through `eval`/`Function`, frames the program creates | An exception caught with `try`/`catch` |
| A syntax error in any script the program adds | A rejection with a handler by the end of the same task (`.catch()`, `await` in `try`, `Promise.allSettled`) |
| A promise rejection that is still unhandled when the browser reports it, even if a handler is added later | An `error` event the program creates itself; an image that fails to load |
| An exception passed to `reportError()` | "ResizeObserver loop" notices |

Marking the error as handled changes nothing: `window.onerror` returning true and `preventDefault()` in an `error` or
`unhandledrejection` listener do not catch an exception. Such errors are in `page_errors` with the suffix
`(marked as handled by the page)` and are counted in `dom_stats.suppressed_errors`.

**How it is detected.** Two sources; either one makes `ok` false.

1. Playwright's `pageerror`. The browser does not raise it for errors marked as handled.
2. The crash guard (`_CRASH_GUARD` in `_harness.py`): the first `error` and `unhandledrejection` listeners of every window,
   added before any generated code. They report to the worker at once through the browser's own console function.

The guard runs in the page's world, because Chromium delivers these events nowhere else. The page cannot get in front of it,
remove it or change what it calls: listeners run in the order they were added, the page has no reference to the functions, and
the guard uses only native functions saved beforehand. `document.open()` and `document.write()` remove all listeners of a
window, so both are wrapped and put the guard back before any new script runs. The in-page list `dom_stats.inpage_errors` is
still only diagnostic.

**Alternatives tried** (Chromium 151):

| Candidate | Result |
|---|---|
| CDP `Runtime.exceptionThrown` | suppressed exactly like `pageerror` |
| Listeners in an isolated world | receive no page errors, only ResizeObserver notices |
| `Debugger.setPauseOnExceptions`, state `uncaught` | misses syntax errors and a handler that throws inside `try { dispatchEvent() }`; reports caught ones (`.catch()` in the next statement, `Promise.allSettled`); stops the page at every exception until the worker answers |

**Remaining routes.** The browser says nothing at all in these cases, so such a program still counts as clean:

- Code of a frame that removes the frame and then throws, also when the exception comes from a function of the main page that it
  called, or from an `async` function of a frame that is already gone.
- Platform features that take an exception for themselves: a throw after `resolve()` in `new Promise(...)`, or in the `pull` or
  async `start` of a `ReadableStream`.

This gives a program little: `try { ... } catch {}` around everything is allowed too, and the checks and the picture are measured
the same either way. A bug in the browser's event dispatch would also defeat the guard.

A real second window (`window.open` is only a stub) makes `ok` false, because exceptions in it are not reported.

### What is seeded

`Math.random`, `crypto.getRandomValues` and `crypto.randomUUID`, in the page and in every frame it creates. This makes honest
programs repeatable. It is not a barrier: timing and other browser features still differ from run to run.

### Two separate measurements

| Channel | Measures | Used for |
|---|---|---|
| Canvas checks | pixels of the harness canvas, copied by the isolated world | did the program draw the expected canvas? |
| Screenshot | the visible page, decoded on the host | visual score: presentation, background, anything over the canvas |

They are not interchangeable and are not required to match: page styling and animation can make them differ
for honest programs. **Passing canvas checks does not establish that the page is visually correct**, and a
good visual score does not establish that the canvas checks hold. A task that cares about both needs both.

### What a check may use

A check either measures DOM/rendered state or calls a supported API. Everything else is rejected with
`'<name>' is unsupported in checks`; it never reads as `undefined` or `null`. The scope is deny-by-default
and defined in `src/forge/sandbox/_checkscope.py`:

| Supported | Details |
|---|---|
| `__forge` | `pixel`, `compositedPixel`, `colorFraction`, `canvas`, `width`, `height`, `seed` |
| DOM through `document` and `__forge.canvas` | reading text, attributes, `title`, `value`, `checked`, `classList`, `dataset`, `style`, tree navigation, `querySelector(All)`, layout boxes; the 2D context's `getImageData` and state |
| `getComputedStyle`, `innerWidth`, `innerHeight`, `devicePixelRatio`, `scrollX`, `scrollY` | also as `window.*` |
| Language | `Math`, `JSON`, `Object`, `Array`, `String`, `Number`, `RegExp`, `Date(value)`, `Map`, `Set`, typed arrays and similar; `instanceof` with common element types |

| Rejected | Why |
|---|---|
| Page globals (`window.x`, `x`, `'x' in window`) | they exist only in the page's world |
| Event handlers and reassigned built-ins (`window.onresize`, `window.fetch`) | each world has its own value |
| Custom properties on DOM objects (`canvas.flag`) | each world has its own |
| `document.defaultView`, `top`, `parent`, `.prototype`, `__proto__`, `Object.getPrototypeOf` | routes to the above |
| `Math.random`, `Date.now()`, `new Date()` | the page's are seeded or frozen, this world's are not |
| `eval`, `Function`, and the constructors behind function values | code built at run time |
| `__forge.errors`, `.console`, `.stats` | written by the page: diagnostics, not evidence of correctness |
| Assigning globals, writing to the DOM, `async` checks, a function as the result, more than one expression | not a measurement |

How it is enforced: names resolve through a scope object, DOM objects are proxies with a fixed property list
read through getters captured before the generated code ran, and checks are strict code, so `this` does not
lead to the real window. The JavaScript engine parses the check; nothing is matched as text. An unsupported
access fails the check even if the check catches the exception.

**Boundary.** This is a guarantee about what a check's own code can name or reach through the objects it is
given. It is not a proof about arbitrary JavaScript: it relies on the property list, on Chromium's world
isolation and on V8. Two things stay legal and must not be misread:

* Values a check creates are its own. `({}).x === undefined` says nothing about the page's `Object.prototype`.
* DOM content is written by the generated code. `document.title === 'done'` measures the title, not that any
  work was done.

### Migrating old checks

Suites that use `__forge.*`, language built-ins and DOM reads need no change. Rewrite a rejected check as a
pixel or DOM measurement. `Array.prototype.slice.call(list)` becomes `Array.from(list)`.

`page:<expr>` runs in the page world, for diagnostics and tests of the harness. Suite files that contain it
are rejected, `DefaultEvaluator` counts it as not passed and lists it under
`details["checks"]["not_authoritative"]`, the pipeline's `checks_passed` leaves it out, and optimizer feedback
says why. The prefix was a syntax error before, so no old check changes meaning by it.

## Threat model and layers of defence

Attacker: the generated JS, with full control of the page realm. Goals: reach the network or the host
filesystem, exhaust host CPU/RAM, hang the pipeline, fake its own score, or crash the host.

| # | Layer | Enforces |
|---|---|---|
| 1 | Python never evaluates model output; code is passed only as a JSON string to Chromium | no host code execution |
| 2 | Separate worker process inside a Job Object (Windows) / session + rlimits (POSIX) | memory per process, job-wide CPU time, tree kill on close |
| 3 | Host deadline + tree kill + lazy restart | hangs (`while(true)`), dead/wedged worker |
| 4 | A container without a network around every Chromium process (`_isolation`), with Chromium's native sandbox on inside it. Windows: AppContainer without network capabilities (`_appcontainer`, `_session`, ADR 0003). Linux: namespaces (`_netns`, ADR 0004). Verified at start and after each request; required, no fallback | no network; no access to the user's files; restricted renderer |
| 5 | Fresh offline `BrowserContext` per request: `service_workers="block"`, `accept_downloads=False`, no permissions, `route("**/*")` aborts ordinary requests (not speculative loads or WebRTC), `route_web_socket` closes sockets | reporting, no state carried between candidates |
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

* **Network isolation** works on Windows and Linux with the bundled headless Chromium. Edge, Chrome, headed mode, macOS and other platforms
  are refused. Status is in `resource_usage.limits_applied["network"]`; meaning, evidence and limits are in `F1_NETWORK_AUDIT.md`.
* A blocked WebSocket is closed with code 1008 and never opens. (Until S1 was fixed it hung the request until the host timeout.)

* **What a passing check proves:** the expression was true of the pixels copied from the harness canvas at
  one moment after settling. It says nothing about what is visible: an element can cover the canvas, or the
  page can repaint before the screenshot (see "Two separate measurements"). A weak check can also be satisfied by a wrong drawing.
* `SandboxResult.console` and `dom_stats` include what the page reported. They are hardened, not independent.
  A scored check on `__forge.errors`, `.console` or `.stats` is an error; `page:` checks can show them, unscored.
* **`page:` checks can be forged** (see below). The evaluator never counts them as passed.
* Isolation between worlds is Chromium's. A renderer exploit would defeat it.
* Check expressions come from task authors and are wrapped textually; they are trusted input.
* **Whole-tree memory cap.** On Windows `memory_bytes` is a *per-process* commit cap. The sandbox sets
  `ProcessLimits.job_memory_bytes`, but the merged `forge.resources.limits` does not apply it yet: its
  `limits_applied` has no job-memory entry. Until it does, total tree memory is bounded only by
  `memory_bytes` × process count (`max_processes` 64) and the V8 heap flag.
* Without `forge.resources` (fallback mode) there is no memory or CPU cap; only the host deadline applies.
* Linux: `memory_bytes` caps the whole tree by polling (100 ms), which can miss spikes. The kernel also caps each process, at `memory_bytes`
  but never below 1 GiB: it counts memory that is only reserved, and Playwright's driver reserves 714 MiB on x86-64 while using 77 MiB
  (`evidence/posix/memory-*.json`). So with a cap below 1 GiB one process can pass it for up to about 100 ms. Over the limit, the whole worker is stopped and the
  request fails with `resource_exhausted`; on Windows an allocation fails instead. Files in the container's temporary memory (at most
  576 MB) are not counted. `max_processes` is not enforced.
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
