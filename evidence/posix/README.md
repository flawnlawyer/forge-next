# Linux and macOS sandbox evidence

Produced on 2026-12-28 by `scripts/` in this folder on GitHub's computers (virtual machines), with the bundled headless Chromium 161.0.8219.4.
`processes-*`, `vectors-*` and `macos-seatbelt.json`: [run 52273810889](https://github.com/flawnlawyer/forge-next/actions/runs/52273810889), commit `eb2d552`, by a workflow
that existed only while this was developed. Its test step on ARM64 failed because of a mistake in a test, corrected afterwards; the scripts here ran before it.
`memory-*`: [run 52278711110](https://github.com/flawnlawyer/forge-next/actions/runs/52278711110), commit `ef7c656`, before the correction it led to.
`capabilities-*`: [run 52279537507](https://github.com/flawnlawyer/forge-next/actions/runs/52279537507), commit `df98798`.
Design and conclusions: `docs/adr/0004-linux-namespaces-macos-refused.md`.

| File | Question |
|---|---|
| `processes-<system>.json` | What does the kernel say about each process of a running sandbox, and about the same browser without FORGE's container? Also start and request times |
| `vectors-<system>.json` | Which of the 37 page vectors reach a local listener? Made by `evidence/f1/scripts/vector_matrix.py` |
| `macos-seatbelt.json` | Can Chromium's native sandbox start inside a Seatbelt sandbox? |
| `capabilities-<system>.json` | Does any process hold rights over the container while browsers are killed and restarted (60 rounds)? |
| `memory-<system>.json` | How much memory does the kernel's cap per process (`RLIMIT_DATA`) count, and at which cap does the browser start? |
| `test_totals.txt` | Test counts and the runs they come from |

| System | Kernel | Python | Vectors that connected | Isolation confirmed | Cold start, median of 6 | Warm request, median of 20 |
|---|---|---|---|---|---|---|
| Ubuntu 22.04.5, x86-64 | 6.8.0-1077-azure | 3.11.18 | 0 of 37 | 37 of 37 | 0.75 s | 88 ms |
| Ubuntu 24.04.5, ARM64 | 7.0.0-1020-azure | 3.13.18 | 0 of 37 | 37 of 37 | 0.63 s | 96 ms |
| Ubuntu 26.04.1, x86-64 | 7.0.0-1024-azure | 3.13.18 | 0 of 37 | 37 of 37 | 0.77 s | 99 ms |

**Reading the files**

- On all three systems 32 of 37 attempts were reported. The other five make no request in this browser, as on Windows (`F1_NETWORK_AUDIT.md` §6).
- Zero connections mean something only because the control tests connect: `test_control_*` in `tests/security/test_sec_network_isolation.py` run six of
  the vectors without the container on the same computers, and all six arrive.
- Times are not comparable with those of the Windows laptop, and there is no Linux measurement without the container, so they do not show its cost.
- `peak_rss_sum_bytes` holds the supervisor's sum of private and shared memory, not RSS; the script now calls it `peak_memory_bytes`.
- In `processes-*.json` namespaces are numbered in order of appearance; 0 is the host's.

**"It has rights over the container"** (run 52273810889, ARM64). The test names the container by its first process. While one browser ends and the
next starts, a snapshot can show none or several such processes. The test then had no container to compare with and objected to any capability. The
failed run did not record which process it was. The new measurement met this state again, six times on ARM64, twice on 22.04 and once on 26.04. Each time
the capability was `CAP_SYS_ADMIN` over a user namespace that Chromium had made inside the container, never over the container's own or the host's.
Chromium's zygote has it without FORGE too (`processes-*.json`). The test now takes the container's user namespace from the kernel's chain of
owners; in every snapshot where both ways were possible they agreed. The check in the product was not changed.

**Memory.** Playwright's driver uses about 77 MiB, but has up to 714 MiB of private writable mappings on x86-64 (459 MiB on ARM64), and `RLIMIT_DATA` counts
those. On x86-64 no browser started with that limit at 512 or 640 MiB, and all did from 768 MiB. The sandbox therefore sets it to at least 1 GiB on Linux.
`rlimit_data` false means: polled cap only.
