# Security policy — FORGE

FORGE asks a language model for JavaScript, runs it in a headless browser, takes a screenshot and
scores it, all on the user's own machine. **Every byte the model produces is treated as hostile.**
This document gives the threat model, the defences at each layer, what FORGE does **not**
guarantee, and how to report a problem.

## Security notice: network isolation in 0.1.0rc1

*28 December 2026. Severity: critical (our own rating). No CVE has been assigned.*

**Problem.** FORGE 0.1.0rc1 says that generated code runs with the network blocked. That is not true. JavaScript in the
sandbox can open network connections, and FORGE does not report them. The run can still finish as successful, with an
empty `blocked_requests` list.

**Affected.** The tag `v0.1.0rc1` and every version before 0.1.0rc2. We confirmed the problem on Windows with the bundled
headless Chromium from Playwright 1.62.0. We did not test the release on Linux or macOS, or with Edge or Chrome. Treat them
as affected.

**What we measured.** We tried 37 ways for a page to make a connection. On `v0.1.0rc1`, 6 of them reached a test server on
the same computer: two through speculative page loading and four through WebRTC. We did not test this release against other
computers. Assume that generated code could contact services on your computer, your local network or the internet.

**Newer Playwright versions** (added later on 28 December 2026). With Playwright 1.66.1 (Chromium 161), none of the 37 attempts
connected on `v0.1.0rc1`, because the browser's offline mode now stops the six. The release accepts any Playwright from 1.40,
and we tested only these two. It still has no protection outside the browser and does not report the six attempts. The advice
below is the same for every Playwright version.

**Cause.** FORGE relied on browser-level blocking. Chromium starts these connections itself, so that blocking never saw them.

**Fix.** On Windows, 0.1.0rc2 (merge `dc96ce5`) runs Chromium in a container to which Windows gives no network access. If
FORGE cannot set up or confirm this, it refuses to run the code. In the same test, 0 of 37 attempts connected. This was
tested on one Windows 11 computer with Playwright 1.62.0 and 1.66.1. The isolation tests, with the same 37 attempts, also pass on
GitHub's Windows Server 2025 computers with Playwright 1.66.1
([CI run](https://github.com/flawnlawyer/forge-next/actions/runs/52266517380)).

**What to do**

- **Windows:** stop using `v0.1.0rc1` and update to 0.1.0rc2. Edge, Chrome and visible-window mode no longer work there;
  use the bundled headless Chromium.
- **Linux:** update to 0.1.0rc3. It runs Chromium in namespaces without a network and refuses to run if it cannot confirm this.
  In the same test, 0 of 37 attempts connected on three Ubuntu systems (`evidence/posix/`). Ubuntu 23.10 and later also need an
  AppArmor profile, see [docs/modules/sandbox.md](docs/modules/sandbox.md#linux). The sandbox does not start in 0.1.0rc2.
- **macOS:** there is no fix yet. The sandbox does not start since 0.1.0rc2. Do not go back to `v0.1.0rc1` to get around this.
- **If you must run the old release:** use a virtual machine with no network access and no sensitive data.

**If you already used it.** An empty `blocked_requests` list does not show that no connection was made. We do not know
whether any generated program used this problem. Our published benchmark files do not include the generated programs, so
they cannot answer that.

**Paper.** Version 1 repeats the incorrect claim. Version 2 corrects it.

Technical details: [F1_NETWORK_AUDIT.md](F1_NETWORK_AUDIT.md). Raw results:
[Playwright 1.62.0](evidence/f1/vectors-v0.1.0rc1.json),
[Playwright 1.66.1](evidence/f1/vectors-v0.1.0rc1-playwright-1.66.1.json).

## 1. Assets

- The user's machine: files, other processes, CPU and memory (it is a 16 GB laptop, not a server).
- Secrets in the environment and config (API keys, tokens, credentials inside URLs).
- The FORGE data directory: SQLite database, artifacts, benchmark results.
- The integrity of scores and benchmark results (they drive optimisation and published numbers).

## 2. Threats

| # | Threat | Source |
|---|---|---|
| T1 | Generated JS tries to exfiltrate data, reach the LAN/Internet, read local files, navigate away, open popups, download files, or register workers | the model (or a prompt injection that steers it) |
| T2 | Generated JS tries to exhaust the host: infinite loops, timer storms, memory bombs, deep recursion, console/dialog floods | the model |
| T3 | Generated JS tries to inflate its own score ("reward hacking"): tampering with `window.__forge`, prototypes, `Math.random`, canvas read-back | the model, and optimisers that reward whatever works |
| T4 | Model text reaches a Python code-execution sink (`eval`, `exec`, `pickle`, shell) | the model |
| T5 | A malicious web page in the user's browser drives the local dashboard (CSRF, DNS rebinding, cross-origin reads) | any website the user visits |
| T6 | Path traversal through artifact ids/names or dashboard URLs | dashboard clients, task files |
| T7 | Secrets leak into logs, events, the database, CLI output, error messages, benchmark files or child processes | FORGE itself |
| T8 | Supply chain: compromised dependencies, plugins auto-loaded via entry points, unpinned model downloads | third parties |

## 3. Defences by layer

**Pipeline (Python).** Model output is only ever *text*: `forge.pipeline.extract_code` pulls the
code out, caps its size and rejects external `<script src>`. That string is passed only to the
sandbox as `SandboxRequest.code`. Python never evaluates, compiles, unpickles or shells it.
Enforced statically for all of `src/forge` by `tools/policy_scan.py` (rules FP001–FP011: no
`eval`/`exec`/`compile`, no `shell=True`, no `os.system`/`os.popen`, no `pickle`/`marshal` loads,
no `yaml.load`, list argv only, no wildcard binds, no whole-environment logging, no hard-coded
secrets, no disabled TLS) and dynamically by `tests/security/test_sec_harness.py`.

**Harness page.** User code is never written into HTML. It is passed to the page as a value and
run as an inline script element, so `</script>`/`<!--` cannot break out. The page has a strict CSP
(`default-src 'none'`, `connect-src 'none'`, `form-action 'none'`, no frames/workers/objects).
Network APIs (`fetch`, XHR, WebSocket, EventSource, workers, WebRTC, `sendBeacon`) are stubbed and
reported. `window.__forge` (helpers used by checks) is frozen and non-configurable, built from
primitives captured before user code runs. `Math.random` and `crypto.getRandomValues` are seeded.

**Network boundary (Windows and Linux).** On Windows every Chromium process runs in an AppContainer without network capabilities, so
Windows refuses its connections. On Linux every one runs in namespaces of its own, whose network has no address and no route, and whose
file system holds no home folder and no sockets of the host (ADR 0004). Both are checked at each browser start and after each completed
request. If the boundary cannot be set up or verified, the sandbox is unavailable; there is no unrestricted fallback. macOS has none, so the
sandbox does not start there. Everything below about requests is reporting and
defence in depth: interception does not see speculative loads or WebRTC. See `F1_NETWORK_AUDIT.md`.

**Browser.** Each request runs in a fresh, offline browser context. Ordinary requests go through
`route("**/*")`, which aborts anything that isn't the harness and lists it in `blocked_requests`.
WebSocket routes are blocked too. Downloads are refused, service workers blocked, dialogs dismissed,
popups closed. Navigating away is reported as `SandboxViolation` and every check fails. Chromium's
native sandbox is on inside the container, and each renderer is checked for it: by its token on Windows, by its namespaces and system call
filters on Linux. On Windows the worker runs in a logon session of its own to make this possible (ADR 0003).

**Process isolation.** The Playwright driver and Chromium run in a separate worker process, never in
the FORGE interpreter. On Windows it is placed in a Job Object: a memory cap (enforced as allocation
failure, measured in M0), a job-wide CPU-time cap set *before* assignment plus a 20 ms supervisor
(the per-process limit proved unreliable in M0), and kill-on-close for the whole tree. On POSIX it
gets its own session, `RLIMIT_CPU` and a supervisor that polls the memory and CPU time of the whole tree; on Linux the kernel ends the browser when
the process that started it ends. The host enforces a
wall-clock deadline per request and kills and restarts the worker if it overruns. Peak memory is
read from kernel counters (PeakWorkingSetSize / VmHWM), not from polling.

**Scores.** Visual scores are computed from the screenshot in Python. Check expressions come from
task definitions (not the model) and run in a Chromium isolated world that shares the DOM but no globals or
built-ins with the generated code, so page scripts cannot redefine what a check calls. All checks measure
one copy of the canvas. If the canvas, the document or the isolated world is lost, checks fail; they never
fall back to the page's world. See `docs/modules/sandbox.md`. Runs with a scripted provider
or fake sandbox are labelled `is_simulated`.

**Artifacts.** Content-addressed: the id is the sha256 of the bytes and must match
`^[0-9a-f]{64}$`. Caller-supplied names never form a path. Sizes are capped. Files are written
under the artifact root only.

**Dashboard.** Binds to `127.0.0.1` by default (a policy test fails if the default changes).
Mutating requests need a per-launch random token (compared in constant time) and are rejected if
`Origin`/`Sec-Fetch-Site` show a cross-site caller. The `Host` header must be a loopback name,
which blocks DNS rebinding. No CORS. Request bodies are capped. Responses carry a nonce CSP,
`nosniff` and `frame-ancestors 'none'`. Artifacts are served with an allowlisted MIME type and
`CSP: sandbox`. Errors never include tracebacks.

**Secrets.** Config output and stored config snapshots go through `forge.config.redact`, which
masks secret-named keys and strips URL credentials. Child processes get a filtered environment.
Nobody logs the whole environment (policy rule FP008). `tests/security/test_sec_secrets.py` plants
fake secrets in the environment and config, then searches events, runs, jobs, health, the DB file,
logs and CLI output for them.

**Offline core.** The Ollama provider refuses non-loopback hosts unless `allow_remote=True` and
ignores proxy environment variables. The core has no third-party dependencies. Torch and
Transformers are not used.

## 4. Explicit non-guarantees

- **Chromium sandbox escapes are out of scope.** A renderer or V8 zero-day that escapes Chromium
  still runs in the AppContainer or the Linux namespaces; one that also escapes those has the user's rights. Job Object/rlimit caps contain resource use, not code
  execution. If you need that guarantee, run FORGE inside a VM or a dedicated low-privilege account.
- **Linux limits are weaker than Windows limits.** Linux does not use `RLIMIT_AS` (Chromium
  reserves huge virtual ranges). `RLIMIT_DATA` caps each process in the kernel; the total of all processes is
  policed by polling, which can miss short spikes, and peak memory for child processes may be under-reported. A cgroup v2 limit, when available, is the
  stronger option.
- If `forge.resources` limits are unavailable, the sandbox currently falls back to an unlimited
  worker process and only records it (QA finding E7). Check `health()["sandbox"]` and
  `resource_usage.limits_applied`.
- Network isolation exists only on Windows and Linux and is known to work only with the bundled headless Chromium. On macOS the sandbox is
  unavailable. On Linux it needs unprivileged user namespaces, which Ubuntu 23.10 and later restrict: FORGE then refuses, and
  `docs/modules/sandbox.md` lists the options and what they cost. The Linux version was tested only on GitHub's Ubuntu computers. `attempts: not_observed` means that no attempt was seen, not that there was none.
- A renderer exploit meets Chromium's native sandbox and then the container. This follows from the state of the processes; no exploit was tested.
- On Linux, Chromium's main, network and GPU processes have no native sandbox of their own; Chromium starts them the same way without FORGE. The container holds them.
- The page can still burn CPU up to its caps and the wall timeout. Timing side channels inside the
  page are not addressed.
- Canvas checks and the screenshot are separate measurements. Passing canvas checks does not establish that
  the page is visually correct: an overlay can hide a correct canvas. Only the visual score, computed from
  the screenshot, covers what is visible. A weak check can be satisfied by a wrong drawing.
- `__forge.errors`, `.console` and `.stats` are collected in the page. They are diagnostics: a check that reads
  them fails, and nothing the page reports is passed into the checks' world.
- Checks have a deny-by-default scope, so page JavaScript state is rejected rather than read as a default. This
  bounds what check code can reach; it is not a proof about arbitrary JavaScript.
- `page:` checks run in the page's world and can be forged. They never count as passed in scoring.
- The dashboard is for a single local user. Binding it to a non-loopback address exposes it to the
  network. The token is in the served index page, and the Host check is off for wildcard binds (E20).
- FORGE does not authenticate model files or verify Ollama model digests beyond recording them.
- Third-party plugins (entry-point group `forge.plugins`, `config.plugins`) run with full rights
  when loaded. Only install plugins you trust.

## 5. Verification

| Control | Test |
|---|---|
| Static policy over `src/forge` | `tests/security/test_static_policy.py`, `python tools/policy_scan.py` (CI job `policy`) |
| 25-sample malicious JS corpus, canary server, host survival | `tests/security/test_sec_sandbox_corpus.py` (`-m browser`) |
| Network boundary, with controls that open it on purpose | `tests/security/test_sec_network_isolation.py`, `tests/security/test_sec_linux_namespaces.py` |
| Harness breakout, model output never evaluated | `tests/security/test_sec_harness.py` |
| Artifact traversal and caps | `tests/security/test_sec_artifacts.py` |
| Dashboard token/CSRF/rebinding/traversal/headers | `tests/security/test_sec_dashboard.py` |
| Secret leakage and redaction | `tests/security/test_sec_secrets.py` |
| Process limits (M0 facts) | `tests/regression/test_reg_m0_facts.py` |

Current status of each item is in `docs/ACCEPTANCE.md`. Open findings are in `docs/reviews/`.

## 6. Reporting a vulnerability

Do **not** open a public issue for a security problem. Report it privately with GitHub's
[report form for `forge-next`](https://github.com/flawnlawyer/forge-next/security/advisories/new)
(it needs a GitHub account). Please include:

1. affected version/commit and platform (Windows/Linux, Python version, Chromium version);
2. a minimal reproduction: the generated JS, task file or HTTP request;
3. what you observed (network hit, file read, crash, score inflation) and what you expected.

We aim to acknowledge within 7 days. Once a fix is available we will publish an advisory, add a
regression test (corpus sample or security test) and credit you if you want. Supported version:
the latest `main` and the latest release candidate.
