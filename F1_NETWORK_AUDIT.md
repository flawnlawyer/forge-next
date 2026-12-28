# F1 — Sandbox network isolation

2026-12-28 · worktree `f1`, based on `823cf8e`, developed on `fix/f1-network-isolation`, merged into `main`, released in 0.1.0rc2 · evidence in `evidence/f1/`

## 1. Verdict

**CONFIRMED and corrected on Windows for the bundled headless Chromium.** At `823cf8e`, 6 of 37 tested page vectors opened
connections, and FORGE reported none of them. With the correction 0 of 37 did, and Windows itself refuses the connections.

This is the third version. The first ran Chromium with its native sandbox off and said that nothing else was possible. **That was wrong.**
The second gave all sandboxes of a user one container identity, so compromised browser code in one could have written to another's files and
opened its processes. **Confirmed and corrected:** each worker now has a container of its own (§6).
The native sandbox, the AppContainer, the Job Object and Playwright's pipe now work together, and FORGE refuses to run without the first two.
Cause and design: `docs/adr/0003-sandbox-network-container.md`.

The cost: slower worker starts (§7), and Edge, Chrome, headed mode and Linux no longer run (§8).

## 2. Finding

| | |
|---|---|
| Severity | Critical |
| Where | `sandbox/_worker.py` (`Worker._launch`, `Worker.execute`), `sandbox/_harness.py` (stubs, CSP) |
| Reproduce | `evidence/f1/scripts/vector_matrix.py <old src> out.json 0/1` |
| Expected | no connection, attempt reported |
| Observed | connection made, `blocked_requests` empty, `ok` true, check passed |
| Escaping vectors | speculative prefetch and prerender; WebRTC from a new frame over TURN/TCP (IPv4, IPv6), TURN/TLS, and from a `srcdoc` frame |

**Root cause.** Nothing outside the page and Playwright's interception enforced isolation. Chromium starts speculative loads
and WebRTC connections itself, so interception, offline mode and CSP never see them. The replaced page APIs did not exist in frames that the code created.

## 3. Attack surface

| Path | Old code | Now |
|---|---|---|
| fetch, XHR, EventSource, beacon, image, script, style, font, media, iframe, form, link ping | intercepted | intercepted, and refused by Windows |
| WebSocket | closed by interception | same; still hangs the request (§9) |
| Navigation, popup, meta refresh | intercepted, reported | same |
| Speculation rules | **escaped, unreported** | refused, reported |
| WebRTC in a new frame | **escaped, unreported** (TCP, TLS, IPv6) | refused, reported; a STUN/UDP attempt never arrived on either version |
| Preconnect, DNS prefetch, prerender link, service worker | did not arrive | did not arrive; not reported, because no request is made (§5) |
| WebTransport | not available in the frame | same; not reported, no request is made |
| Chromium child processes | open | each one checked for the container token |
| Python worker and Playwright driver | open | **still open**: trusted, and never run generated code |

## 4. Design

| Layer | Mechanism | Role |
|---|---|---|
| 1 | AppContainer with no network capability, holding every Chromium process | **Enforcement**, by Windows |
| 1b | Chromium's native sandbox, on inside the container | Confines a compromised renderer further |
| 2 | Chromium's proxy points at a "tripwire" listener in the worker | Fallback and detection: if layer 1 fails, proxied traffic lands there |
| 3 | Chromium answers every host name with "not found" | Stops lookups by the browser |
| 4 | Interception, offline mode, CSP, replaced APIs, now in every frame | Reporting and defence in depth only |

- **Control channel.** Playwright drives Chromium through inherited pipe handles. No socket and no loopback exemption is needed.
- **Start-up proof.** Before any request, a trusted page tries to reach the tripwire and must fail. Then the kernel token of
  every browser process is read; a renderer must also carry the native sandbox's restricted token. The tokens and the tripwire are checked again after each request.
- **Private logon session.** The worker re-enters itself in one, so that Chromium gets a window station which the container may use (ADR 0003).
- **Fails closed.** Set-up errors, a missing native sandbox, a reached tripwire, a wrong token, or a worker that does not report isolation give
  `SandboxUnavailable` or a failed result with no passing check. There is no unrestricted fallback.

**Windows specifics.** No administrator rights are needed; firewall and WFP rules would need them. The container cannot read
the user's profile, so FORGE copies the browser once (270 MB, 1.6 s) to `%LOCALAPPDATA%\forge\sandbox-browser-2`. Permissions of the
Playwright installation are not changed. Each worker registers a container named `forge.sandbox.<process id>.<random>`
and removes it at shutdown; the next worker removes those of killed workers.

**Tried and useless without the container:** disabling `Prerender2` and related features, disabling the blink feature `SpeculationRules`, and
CSP `webrtc 'block'`. All six vectors still escaped.

## 5. Reporting

`resource_usage.limits_applied["network"]`:

| Situation | `isolation` | `attempts` |
|---|---|---|
| Attempt blocked | `enforced` | `blocked` |
| No attempt seen (**not** proof that there was none) | `enforced` | `not_observed` |
| Traffic left the browser | `failed` | `allowed` |
| Enforcement failed, traffic unknown | `failed` | `unknown` |
| Isolation cannot be set up | `unavailable`, in the raised error | — |

**The five features that are not reported make no request in this browser.** Chromium's own network log, which the page cannot alter, shows
no event for them, with or without FORGE's interception. A plain fetch without interception leaves nine kinds of event there, and the start-up
probe appears in every log (`browser_log.json`). An upgraded Chromium could behave differently, so `not_observed` still means only "not seen".

After a host-side timeout `verified` stays `at_start`, because the browser is killed before a second check.

## 6. Results

| Test | Result |
|---|---|
| Page vectors reaching a listener | old 6/37, new **0/37**; isolation confirmed for 37/37 |
| The six escapes reported | old 0/6, new 6/6 |
| Same two corpus tests on both sources | old **2 failed**, new 2 passed |
| Native sandbox in the container | renderer restricted, untrusted, no capabilities; same per-process protections as outside a container |
| Job Object | worker, driver and browser are inside; killing it ends all; a 200 MB limit refused a 300 MB allocation in the new session |
| Native programs in the container | loopback, external IPv4 and IPv6, HTTP, HTTPS, redirect, UDP and a child process: none connected. Outside it, all did |
| Three sandboxes at once | 24 requests, 24 enforced, 0 connections |
| Worker reuse, browser killed, worker killed, new browser per request | isolation held |
| Full suite | baseline 1,498 passed, 6 skipped; now **1,583 passed, 6 skipped, 0 failed** (+85 new) |

**Page code against external hosts** (`external-*.json`). Nine probes: HTTP over IPv4 and IPv6, HTTPS, image, WebSocket, STUN over UDP by name and address, TURN over TCP and TLS.

| Browser | Result |
|---|---|
| Open (control) | HTTP, HTTPS, image, WebSocket and both STUN probes connected. The two TURN probes got no relay, so they show nothing by themselves; the browser did open connections to their hosts |
| Container alone: FORGE's proxy, name rule, interception and CSP **removed** | none connected; no external entry in the Windows TCP table; TCP refused with Windows error 10013, access denied |
| FORGE as shipped | none connected; all eight probes run were reported. WebSocket is left to its own test because of S1 |

**UDP** (`udp_adapter.json`). Windows tells a contained program that sending worked, so the program's own view proves nothing. The network adapters' counters do:
1,000 packets sent outside the container raised them by 1,014 to 1,043, inside by 18 to 21, and an idle period by 18 to 45 (four runs each).

**All processes** (`process_tree.json`), read from outside every few milliseconds while pages ran out of memory and the renderer, GPU, network and browser processes were killed:
32 browser processes, none outside the container; all 21 renderers restricted and at "untrusted" integrity. If the renderer or the browser dies during a request, that request fails.

**Two sandboxes** (`cross_sandbox-*.json`). A native program in one container tried to list, read and write the other's browser profile and to open its main process:

| | Shared identity (second version) | Own identity (now) |
|---|---|---|
| Files | read and written | denied |
| Process, including the right to write its memory | opened | denied |

**Missing Windows services** were simulated by making each call that FORGE depends on fail. No case started a browser or reported isolation. Services were not really stopped, because that changes the computer's security settings.

**Negative controls.** With the container removed on purpose, each detector was tested alone:

- The six vectors reach the listeners again.
- The start-up probe refuses the browser.
- The token check fails the request.
- With `--no-sandbox` added, the start is refused; with the start check also removed, the request fails.
- Without the prepared window station, Chromium does not start.
- The tripwire catches WebRTC, and the target gets nothing.

**Newer browser** (added later on 2026-12-28; `offline_mode-*.json`, `vectors-*-playwright-1.66.1.json`). Everything above was measured with
Playwright 1.62.0 and Chromium 151. In Chromium 161 (Playwright 1.66.1) offline mode itself stops the six vectors, so `v0.1.0rc1` let 0 of 37 through
there; the corrected code also 0 of 37, and it reports the six. With offline mode off, all six connect in both versions. The control tests used offline
mode and therefore reached nothing in CI, which installs the newest Playwright. They now run without it.

## 7. Cost

Medians, on mains power, three alternating blocks per version:

| | Old | New |
|---|---|---|
| Worker cold start (n = 6) | 0.93 s | 1.76 s |
| Warm request (n = 72) | 149 ms | 163 ms |
| Peak memory, whole worker tree (n = 6) | 250 MB | 280 MB |

A recycled worker pays the cold start again. All 72 screenshots were byte-identical between versions.

## 8. Limitations

1. **Tested on one computer.** Windows 11, standard user, no third-party security software considered. The private logon session needs the Windows
   service "Secondary Logon", and may be logged or flagged as unusual.
2. **Edge, Chrome and headed mode worked before and now fail to start.** Chrome and the full Chromium abort because their crash
   reporter cannot create a pipe in the container. The cause for Edge under Playwright was not established.
3. **Linux and macOS: the sandbox is unavailable.** Nothing equivalent is implemented. Browser tests will be skipped in Linux CI.
4. **DNS: Windows did not forward the lookups tested.** New random names were looked up with `curl` and then searched in Windows' resolver cache.
   Outside the container they were there in 3 of 3 runs, inside in 0 of 3. `ping`, `Resolve-DnsName` and `nslookup` also got no address inside, and all did
   outside; `Resolve-DnsName` reports "Access is denied". For those three the cache shows nothing even outside, so only their failure counts
   (`dns_forwarding.json`). This was measured with the second version, whose container had the same rights. Other Windows services that might relay data for a container were not tested.

**Remaining bypass possibilities (UNVERIFIED RISK)**

- A Windows kernel or AppContainer flaw, or another local process that relays traffic for the container.
- An administrator's loopback exemption or a stopped Windows filtering service. The start-up probe should notice an open loopback; neither was tested.
- Sandboxes still compete for CPU and memory. Requests handled by one worker share a browser process, in separate contexts.
- Another program that connects to the tripwire port causes a false failure, not a false pass.
- Playwright's launch switches are copied from version 1.62 and need review when it is upgraded.

## 9. S1, the WebSocket hang: a separate defect

**Fixed later, on branch `fix/s1-websocket-hang`:** the handler now returns the close to Playwright instead of waiting for it. The text below describes F1's own state.

**CONFIRMED, not F1, not fixed.** `on_ws` in `_worker.py` calls Playwright's blocking `ws.close()` inside an event handler, and the call
never returns. It hangs identically on both versions. With that call disabled the request finishes in about 0.6 s and nothing connects. The host timeout
contains it, at the price of a worker restart. Likely fix: do not call `close()`; an unanswered route never connects.

## 10. What can be claimed

**Supported:** "On Windows, with the bundled headless Chromium, generated code runs in browser processes that Windows denies
network access. This is verified at each browser start and after each completed request. 37 tested vectors made no connection."

**Not supported:** "complete isolation", "no DNS traffic is possible", "every attempt is reported", or any claim about Linux,
Edge, Chrome or an attacker with a browser exploit.

## 11. Historical impact

- **Benchmarks:** not recalculated. The committed result files do not contain the generated programs, so whether any of them
  used the network cannot be checked from those files.
- **Paper:** the count of seventeen blocked vectors stands for those vectors. Three statements were wrong for the version described
  (`v0.1.0rc1`, on which the same six vectors escaped: `vectors-v0.1.0rc1.json`). They were corrected in paper version 2 on 28 December 2026,
  with the owner's approval; version 1 is unchanged.

## 12. Files

| | |
|---|---|
| New code | `src/forge/sandbox/_appcontainer.py`, `_isolation.py`, `_session.py` |
| Changed code | `src/forge/sandbox/_worker.py`, `_playwright.py` |
| New tests | `tests/security/test_sec_network_isolation.py` (74, of which 14 run `net_session_cases.py`), `net_vectors.py`, corpus samples 30 and 31, 9 unit tests |
| Changed tests | `test_sandbox_unit.py`: fake workers now report isolation and the native sandbox. `test_check_integrity.py`: its driver enters a session first. `test_sec_sandbox_corpus.py`: new `must_report` check. No check was weakened |
| Docs | `docs/adr/0003-sandbox-network-container.md`, `SECURITY.md`, `docs/modules/sandbox.md`, this file, `LAB_BASELINE.md` |
