# ADR 0001 — Rebuild as forge-next; carry forward M0 evidence and Windows bindings

Status: accepted (2026-12-17)

## Context

The historical repository (`flawnlawyer/forge`, local `D:\Projects\forge_m0`, 3 commits) is a
Windows feasibility spike ("M0"), not a framework: ~1,300 lines of stdlib Python (`winapi.py`
ctypes bindings, `probes.py`, `limits_lab.py`, `m0_child.py`, `run_m0.py`, `test_m0.py`) and
six JSON evidence files measured on the target laptop (Ryzen 5 8640HS, 12 logical / 6 physical,
16 GB, Windows 11) on AC and on battery.

## Decision

- New repository `forge-next` with its own history; the original is read-only.
- Copy `evidence/*.json` verbatim to `evidence/m0/` (provenance preserved by file name and the
  `meta.version`/`utc` fields inside each file).
- Port, not copy, the Windows bindings into `forge.resources` (A2): keep the verified struct
  layouts, the Job Object wrapper, the CPU-quantity distinctions and the kernel-peak memory
  reading; drop the experiment harness itself.
- Design resource limits from the measured behaviour:
  - memory: Job Object per-process memory limit (enforced, as allocation failure);
  - CPU time: job-wide limit **set before assignment** + host supervisor polling job accounting
    at ≤ 20 ms (per-process limit proved unreliable: 0/1 and 3/5 enforcement, ~1.8 s overshoot);
  - CPU rate: Job Object hard cap (held on average within ~10%);
  - peak memory: kernel peak counters, because polling at ≥ 50 ms missed 5–20 ms spikes.

## Consequences

- Isolation of the browser sandbox runs the Playwright driver in a worker process placed in a
  Job Object; Chromium child processes inherit the job.
- On Linux, RLIMIT_AS is unusable for Chromium (huge virtual reservations); use RLIMIT_CPU,
  a cgroup when available, and supervisor polling of RSS; document the weaker guarantee.
