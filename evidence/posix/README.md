# Linux and macOS sandbox evidence

Produced on 2026-12-28 by `scripts/` in this folder on GitHub's computers (virtual machines), with the bundled headless Chromium 161.0.8219.4.
Linux files and `macos-seatbelt.json`: [run 52273810889](https://github.com/flawnlawyer/forge-next/actions/runs/52273810889), commit `eb2d552`, by a workflow
that existed only while this was developed. Its test step on ARM64 failed because of a mistake in a test, corrected afterwards; the scripts here ran before it.
Design and conclusions: `docs/adr/0004-linux-namespaces-macos-refused.md`.

| File | Question |
|---|---|
| `processes-<system>.json` | What does the kernel say about each process of a running sandbox, and about the same browser without FORGE's container? Also start and request times |
| `vectors-<system>.json` | Which of the 37 page vectors reach a local listener? Made by `evidence/f1/scripts/vector_matrix.py` |
| `macos-seatbelt.json` | Can Chromium's native sandbox start inside a Seatbelt sandbox? |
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
