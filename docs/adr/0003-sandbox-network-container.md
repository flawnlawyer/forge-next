# ADR 0003 — Run Chromium in a network-less AppContainer, with its native sandbox, in a private logon session

Status: **proposed** (2026-12-28), awaiting the owner. Implemented on branch `fix/f1-network-isolation` and merged into `main`; released in 0.1.0rc2. Windows only.
Evidence: `evidence/f1/`. Finding and measurements: `F1_NETWORK_AUDIT.md`.

## Context

Generated code could reach the network at `823cf8e` (F1). Windows refuses connections from a process in an AppContainer without network
capabilities, needing no administrator. The first correction used one but turned Chromium's native sandbox off, because Chromium aborted in the container.

**Why it aborted.** Chromium's sandbox puts its restricted processes on a desktop in an extra window station.

1. It asks Windows for an unnamed station. Windows names it after the logon session (`Service-0x0-<id>$`), so every Chromium program of a
   logon session shares one.
2. That station already existed. Its access list gives containers `0x20327`, which lacks the right to create a desktop (`0x8`).
3. `NtUserCreateWindowStation` fails with access denied (`0xC0000022`), and Chromium stops on purpose (`int3`) at `chrome-headless-shell.exe+0x24BF7E8`.
4. Given a station handle by a debugger, it stops at the next call, `NtUserCreateDesktopEx`. Given both, it starts with its sandbox on.

Controls: contained without the native sandbox, and uncontained with it, the browser did not abort. So the obstacle is one access list, not a conflict between the two sandboxes.

## Decision

Every worker has a container identity of its own. The worker starts itself again in a new logon session of the same user (`CreateProcessWithLogonW`, `LOGON_NETCREDENTIALS_ONLY`), creates
that session's window station with an access list naming the container, and starts an unmodified Chromium in the container.

| Control | State | Checked by FORGE |
|---|---|---|
| AppContainer, no capabilities, one per worker | on, all browser processes | token of each process, at start and after each completed request |
| Chromium native sandbox | on | renderer token must be restricted and at "untrusted" integrity |
| Job Object | unchanged; includes the new session | tests: membership, memory limit, kill |
| Playwright over inherited pipes | unchanged; no socket, no loopback exemption | — |

If any step fails, the sandbox is unavailable. There is no weaker mode and no switch to ask for one.

## Security properties of the new logon session

- **Same user, same rights.** It adds no privilege and needs no administrator. The credentials passed are placeholders, not secrets; Windows would offer them only to network servers.
- **The shared station is not opened or changed.** The worker refuses to create a station unless its logon session differs from its caller's, and creation fails if one exists.
- **The container's rights on the private station** are read, enumerate and create desktop. Clipboard, global atoms and hooks are not granted.
- **It is not a boundary by itself.** The trusted worker still has the user's rights and network access.
- **It looks unusual.** Windows can log each worker start as a "new credentials" logon (type 9), which security products may flag. Not tested.
- **It depends on the "Secondary Logon" service.** If an administrator disabled it, FORGE's sandbox is unavailable.

## Protection by configuration

| | `823cf8e` | Container only (first correction) | **This decision** |
|---|---|---|---|
| Page vectors reaching a listener | 6 of 37 | 0 of 37 | **0 of 37** |
| Renderer token | restricted, untrusted | **not restricted, low** | restricted, untrusted, in container |
| Renderer Win32k lockdown | yes | **no** | yes |
| Renderer exploit alone | native sandbox | container | native sandbox, then container |
| Browser or network process exploit | user's rights and network | container | container |

Per-process values: `evidence/f1/startup/protections-*.json`. The last two rows follow from the tokens; no exploit was tested.

## Alternatives

| Alternative | Rejected because |
|---|---|
| Container with `--no-sandbox` | Loses the renderer's restricted token and Win32k lockdown |
| Native sandbox with Chromium switches only | All six vectors still escaped with every feature switch and CSP rule tried |
| Loosen the shared window station | Weakens every other Chromium program of the user |
| Supply the handles with a debugger or a patched browser | Diagnostic only; unmaintainable |
| Firewall/WFP rules, or a separate Windows account | Need administrator rights to set up |
| One container for all sandboxes (second version) | Code in one could write to another's files and open its processes (`cross_sandbox-shared.json`) |
| Virtual machine | Stronger, and still advisable against browser exploits; too heavy as the default on the target laptop |

## Outside the threat model

Windows kernel or AppContainer flaws; an exploit chain through both sandboxes; another local process that relays traffic for the container;
an administrator who exempts the container or disables filtering; CPU side channels; sandboxes competing for CPU and memory.

Other programs' named pipes and ALPC ports are not network connections, so this container does not block them as such. One whose access
list admits all app containers could in principle be opened by a browser process that is already compromised. Not tested.

## Recommendation

**Promising candidate for the default on Windows 11 with the bundled headless Chromium.** It works on the one computer tested. That does not
establish that it works on other Windows configurations, with endpoint security products, or after browser upgrades.

- Within the F1 branch it is the only mode, because the alternative is a sandbox with a known network escape.
- Edge was tried again on 2026-12-30 (159.0.4402.78), because it is signed and Chromium is not. It runs in the container, but there it never answers on
  `--remote-debugging-pipe`; with the same switches outside the container it does. A debugging port works, but generated code in the same container could reach it.
- Edge, Chrome, headed mode, Linux and macOS stay refused.
- Before a release calls it the supported default: a second Windows computer, ideally with endpoint security software.
- Do not claim complete network isolation or resistance to browser exploits. No exploit was tested.

## Consequences

- Median cold start 0.93 → 1.76 s, warm request 149 → 163 ms, peak memory 250 → 280 MB, one more Python process per worker.
- Code that starts a `Worker` itself (tests, scripts) must enter a session first; see `evidence/f1/scripts/in_session.py`.
- A Playwright or Chromium upgrade must rerun `tests/security/test_sec_network_isolation.py` and `evidence/f1/scripts/`.
