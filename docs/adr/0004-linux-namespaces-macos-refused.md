# ADR 0004 — On Linux, run Chromium in namespaces without a network; keep macOS refused

Status: **proposed** (2026-12-28), awaiting the owner. Implemented on branch `feat/posix-isolation`.
Evidence: `evidence/posix/`. The Windows design is ADR 0003 and does not change.

## Context

Since 0.1.0rc2 the sandbox runs only where the operating system keeps every Chromium process off the network, and that existed only on
Windows. The same properties are required elsewhere: no network for any browser process, loopback included; no root; Chromium's native
sandbox on; both verified from kernel state; no fallback.

## Decision for Linux

Playwright starts a small launcher (`_netns.py`, standard library only) instead of Chromium:

```
worker -> Playwright driver -> launcher -> first process of the container -> Chromium -> its zygotes, renderers, ...
                               (host)      (new user, network, mount, process, IPC and host-name namespaces)
```

| Control | What it does | Checked by FORGE |
|---|---|---|
| Network namespace | No address and no route, not even loopback. Also hides abstract Unix sockets | at start and after each request, for each process: not the host's; owned by the container; no route, no IPv6 address |
| Mount namespace with a new root | Holds only system libraries, fonts and the browser (read-only) and memory for temporary files. No home, `/run`, `/var/run` or host `/tmp`, so D-Bus, Docker and X11 sockets are not there | not the host's |
| Process namespace | When its first process ends, the kernel kills the rest, whatever session they are in | not the host's |
| No capabilities, `no_new_privs` | Nothing in the container can change it | for each process |
| System call filter | Refuses socket families without namespaces (such as vsock, which reaches the host of a virtual machine) and `io_uring`, which could open sockets past the filter | for each process |
| Chromium's native sandbox | On. It makes further namespaces inside the container and adds its own filter | each renderer: own user, network and process namespace, one filter more than the container, no capabilities |
| Start-up probe | A page tries to reach the worker's tripwire | must fail |

**Not all browser processes share one network namespace.** Chromium gives its zygote and renderers a second one, made inside the container. So FORGE does not
compare for equality. It asks the kernel which user namespace owns the network and follows its parents, which must lead to the container.

**The filter count matters.** The container's own filter makes every process show `Seccomp: 2`. A renderer without Chromium's sandbox would look the
same, so its number of filters must be higher than the container's.

**Descriptors.** Only the standard streams and Playwright's pipe are passed on; all others are closed, and a network socket among them stops the start.

**End of life.** Playwright starts the browser in a new session, so killing the worker's process group does not reach it. The launcher and the first process
each ask the kernel to kill them when the process above ends (`PR_SET_PDEATHSIG`), and the process namespace takes the rest along. For the same
reason the resource supervisor now follows descendants into other sessions; before, it counted neither Chromium's memory nor its CPU time.

## Ubuntu's restriction

Ubuntu 23.10 and later let only programs with an AppArmor profile use user namespaces. Chromium's own sandbox needs them too. FORGE tries the namespaces once,
refuses with the reason, and never changes a setting. `docs/modules/sandbox.md` lists the options and what each costs.

## Decision for macOS: refused

Seatbelt can deny the network: a program under `sandbox-exec` with `(deny network*)` could not connect. But a process in a Seatbelt sandbox may not enter
another one, and Chromium's native sandbox is Seatbelt as well. Measured on macOS 26 (Apple silicon) with the bundled headless Chromium:

| Case | Result |
|---|---|
| No outer sandbox, native sandbox on | works |
| Network denied, native sandbox on | `sandbox initialization failed: Operation not permitted`; the browser stops |
| Outer sandbox that allows everything, native sandbox on | the same, so the network rule is not the cause |
| Network denied, `--no-sandbox` (diagnostic only) | works |

The only combination that works turns the native sandbox off, so macOS stays unavailable. Packet filter rules need root.

## Alternatives for Linux

| Alternative | Rejected because |
|---|---|
| Network namespace alone | Leaves Unix sockets with a path: through D-Bus or Docker, a compromised browser process could ask the host to connect for it |
| bubblewrap, Firejail | One more program to install and trust. The launcher needs few of their features |
| Landlock | Its network rules cover TCP, not UDP |
| System call filter alone | Cannot tell a harmless `connect` from others without breaking Chromium |
| Containers (Docker, Podman) | A service or root to set up; their default profiles block the namespaces that Chromium's sandbox needs |

## Limits

- Tested on GitHub's computers only (virtual machines, Ubuntu). No desktop, no other distribution, no other processor type than x86-64 and ARM64.
- Needs Linux 5.9 or later, because older kernels do not report the number of filters; without it every renderer is refused.
- Refused: running as root, Chrome, Edge and headed mode. Inside most containers user namespaces or `/proc` are restricted, and FORGE refuses there too.
- Out of scope: kernel flaws. User namespaces give unprivileged programs access to more kernel code, which is why Ubuntu restricts them.
- Chromium itself leaves its main, network and, in this configuration, GPU process without a sandbox of their own on Linux. They have the container.
- The memory of the whole tree is capped by polling; the kernel caps only each process, at 1 GiB or more (`docs/modules/sandbox.md`). `max_processes` and `cpu_rate_cores` are not enforced on Linux.
- No exploit was tested.
