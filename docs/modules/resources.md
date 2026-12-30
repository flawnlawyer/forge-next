# forge.resources (A2: resource intelligence and process limits)

Hardware discovery, live telemetry, budget derivation, admission control and process
limits for untrusted child process trees. Standard library only; `psutil` (extra `telemetry`)
is optional and only fills fields the native path leaves empty.

## Public API (docs/INTERFACES.md §forge.resources)

| Name | Module | Notes |
|---|---|---|
| `detect_hardware(*, refresh=False) -> HardwareProfile` | `hardware.py` | cached, returns a copy, never raises |
| `classify_tier(hw) -> str` | `hardware.py` | minimal / low / standard / high |
| `SystemMonitor(*, disk_path=None, use_psutil=None)` | `monitor.py` | implements `ResourceMonitor` |
| `TelemetrySampler(monitor, interval_s=1.0, *, on_sample=None, history=600)` | `monitor.py` | daemon thread, bounded deque |
| `derive_budget(hw, base=None, *, explicit=None)`, `hardware_budget(hw)` | `budget.py` | |
| `Governor(monitor, budget, *, reserved_cores=1)` | `governor.py` | implements `AdmissionController` |
| `spawn_limited(...) -> LimitedProcess`, `default_limiter()`, `limits_supported()` | `limits.py` | `SubprocessLimiter` implements `ProcessLimiter`; aliases `JobObjectLimiter`, `PosixLimiter` |
| `limits_selftest(quick=True) -> dict` | `selftest.py` | for `forge doctor` |

Registry: `REGISTRY` kind `monitor`, name `default` → `SystemMonitor()` (registered when
`forge.resources` is imported).

Additions beyond the interface (all keyword-only with defaults, so they don't break it):
`spawn_limited(..., cancel=None, rlimit_as=False)`, `LimitedProcess.pids()`,
`LimitedProcess.contains(pid)`, `LimitedProcess.killed_by`, `derive_budget(..., explicit=...)`,
`SystemMonitor(use_psutil=...)`, `Governor.stats`, `pressure_level(snapshot, min_free)`.

## Hardware detection

| Field | Windows | Linux |
|---|---|---|
| cpu_logical | `GetActiveProcessorCount(ALL_GROUPS)` | `sched_getaffinity` |
| cpu_physical | `GetLogicalProcessorInformationEx(RelationProcessorCore)` | unique (package, core_id) in `/sys/devices/system/cpu/*/topology`, then `/proc/cpuinfo` |
| cpu_model | registry `CentralProcessor\0\ProcessorNameString` | `/proc/cpuinfo` `model name` |
| mem_total | `GlobalMemoryStatusEx` | `/proc/meminfo` MemTotal, lowered to the cgroup `memory.max` if smaller (noted) |
| gpus (informational) | display adapter class key `{4d36e968-…}` (DriverDesc, ProviderName, DriverVersion, reported memory) | `/sys/class/drm/card*` (vendor, device, driver) |

psutil is a fallback only for missing RAM or physical cores. Failures go to `notes`.
Tier: minimal if RAM < 6 GiB or ≤ 2 logical CPUs (or RAM unknown); low < 10 GiB;
standard < 24 GiB; high otherwise. On this laptop: `standard` (16 438 382 592 bytes, 12 logical / 6 physical).

## Monitor

`snapshot()` never raises. `source` is `winapi`, `procfs`, optionally `+psutil`.

* `cpu_busy_pct`: system-wide busy share between two consecutive `snapshot()` calls of the
  same monitor (`GetSystemTimes` deltas: (kernel+user−idle)/(kernel+user); Linux `/proc/stat`
  with idle+iowait as idle). The first call returns None.
* `process_peak_rss`: kernel-maintained peak (`PeakWorkingSetSize` / `VmHWM`). M0
  (`evidence/m0/win_experiments_ac_r3.json`, polling-miss experiment) showed polling at ≥ 50 ms
  misses 5–20 ms spikes, so polled maxima are never reported as peaks.
* Windows `swap_total` = commit limit − physical RAM (page-file size); `swap_free` only via
  psutil (not derivable from `GlobalMemoryStatusEx`).
* Power: `GetSystemPowerStatus` (`on_battery` None when unknown) / `/sys/class/power_supply`.

## Budget formulas (`derive_budget`)

RAM = `hw.mem_total`; P = physical cores (logical//2 when unknown).

| Field | Derived value |
|---|---|
| min_free_memory_bytes | max(1 GiB, 10 % RAM) |
| max_memory_bytes | min(60 % RAM, RAM − min_free); None if RAM unknown |
| max_cpu_cores | max(1, P − 1) |
| max_concurrency | clamp(P // 3, 1, 4); 1 on tier minimal |
| max_browser_instances | 1 (2 on tier high) |
| max_loaded_models | 1 |
| pause_on_battery | False (opt-in) |

Examples: this laptop (16 GB, 6 P) → concurrency 2, max_cpu 5, max_memory 9.6 GB (60 %), min_free 1.6 GB.
4 GB / 2 cores → concurrency 1, max_cpu 1, max_memory 2.4 GB, min_free 1 GiB.

Explicit values always win: without `explicit`, every non-None field of `base` is kept and
None fields are derived; with `explicit=[names]`, exactly those fields are kept. (Because
`ResourceBudget` v1 gives most fields non-None defaults, the config loader should pass
`explicit=` with the keys the user actually set; see contract change request 1.)

A3 measured qwen2.5-coder:1.5b under Ollama on this machine at ~1.18 GB working set,
~1.55 GB private bytes (evidence/models/ on main): a `ResourceRequest(tag="model")` for it
should declare `memory_bytes ≈ 1.6 GiB`.

## Governor (admission)

Admit iff, under one lock: not paused on battery (`pause_on_battery`), pressure not critical,
exclusivity respected (an `exclusive` request runs alone, nothing joins it), outstanding+1 ≤
`max_concurrency`, reserved CPU + request ≤ `max_cpu_cores` (an over-sized request alone is
admitted degraded with `num_threads = recommended_threads()`), outstanding `browser` <
`max_browser_instances`, outstanding `model` < `max_loaded_models`, and memory:
`available − reserved − request ≥ min_free` and `reserved + request ≤ max_memory`
(`available` is a fresh snapshot, so memory of running work can be counted twice —
conservative by design). A request larger than `max_memory_bytes` is denied with
`retry_after_s=None` (retrying cannot help); other denials carry 1 s (busy), 5 s (pressure)
or 30 s (battery).

Pressure: critical if available < min_free or memory load ≥ 95 %; elevated if
available < 2×min_free or load ≥ 85 %; else normal.

**Thread counts are stable.** `recommended_threads()` = physical cores − `reserved_cores`
(default 1), capped by `max_cpu_cores`, ≥ 1, derived from hardware only. It never follows
momentary load: A3 measured that changing Ollama's `num_thread` between requests restarts the
runner (1.4–2.3 s cold load), and num_thread=4 was not faster than Ollama's default under load.
Pressure-based degradation is therefore expressed through admission: under elevated pressure
a request is deferred while anything else runs, and admitted alone with `degraded=True`,
`adjustments={"pressure": "elevated", "max_parallel": 1}`. The governor never emits a
`num_threads` different from `recommended_threads()`.

Release is idempotent; unknown tickets are ignored. If the monitor raises, admission still
enforces the reservation-based limits (concurrency, tags, CPU, max_memory).

## Process limits

### Windows (Job Object), design from M0 evidence

1. Create a Job Object with `KILL_ON_JOB_CLOSE`, an I/O completion port for notifications,
   a per-process commit limit (`memory_bytes`), a **job-wide user CPU-time limit set before
   any process is assigned** (`cpu_time_s`), optional CPU-rate hard cap (`cpu_rate_cores`)
   and optional active process limit (`max_processes`).
2. `subprocess.Popen(..., creationflags=CREATE_SUSPENDED | CREATE_NEW_PROCESS_GROUP)`, assign
   `popen._handle` to the job, then `ntdll.NtResumeProcess`. Verified on this machine: before
   resume the child is in the job, has 0.0 s CPU and has not executed (test writes a marker
   file at start; it does not exist 0.4 s after creation).
3. Children inherit the job (verified with a grandchild: in the job, listed by
   `JobObjectBasicProcessIdList`, dead after the tree kill).
4. A supervisor thread polls job accounting every 20 ms and calls `TerminateJobObject`
   (exit code 137) on cpu_time_s (user+kernel of all processes, current and exited),
   wall_timeout_s (lifetime from resume) or cancel. When the main child exits, stragglers are
   terminated (if `kill_on_close`).

`killed_by`: wall_timeout / cpu_time / cancel are exact. cpu_time is also attributed when the
kernel limit fires first (exit 0xC0000044 or `END_OF_JOB_TIME`). **memory is best-effort**: the
Job limit makes allocations fail rather than killing; we report "memory" when the job posted
`PROCESS_MEMORY_LIMIT`/`JOB_MEMORY_LIMIT` and the child exited non-zero (fallback without a
port: kernel peak ≥ 95 % of the cap and non-zero exit). A child that catches the failure and
exits 0 gets `killed_by=None` with `stats()["memory_limit_hits"] > 0`.

`peak_memory_bytes` on Windows = `PeakJobMemoryUsed` (kernel peak of the job's **committed**
memory, summed over its processes), not working set.

### POSIX

`start_new_session=True`; `preexec_fn` sets `RLIMIT_CPU` (soft = ceil(cpu_time_s), hard
soft+1) and, only with `rlimit_as=True`, `RLIMIT_AS = memory_bytes` (Chromium reserves huge
virtual ranges and breaks under RLIMIT_AS, so it is off by default). The supervisor reads the
main process `/proc/<pid>/stat` every 20 ms and scans `/proc/*/stat` for the session every
100 ms, with all descendants in other sessions (Playwright starts Chromium in one), summing memory
and CPU (incl. reaped children via cutime/cstime); on violation it kills the group and those descendants.
Memory is `RssAnon + RssShmem`: file-backed pages are shared by many processes and would be counted once for each.
Peak memory = max(VmHWM of the main child, polled sum).

### Platform guarantee table

| Limit | Windows | Linux |
|---|---|---|
| memory | enforced by the kernel per process (commit; allocations fail at the cap) | `RLIMIT_DATA` per process in the kernel; the sum over the tree is polled every 100 ms against the smaller of `memory_bytes` and `job_memory_bytes`, then the tree is killed (can miss short spikes of the sum); RLIMIT_AS only if opted in |
| cpu_time | job-wide, supervisor at 20 ms + kernel job time backstop; measured overshoot 0–0.031 s | supervisor on session sum + RLIMIT_CPU per process |
| cpu_rate | Job Object hard cap (holds on average, M0; **had no effect on one tested computer**, an i5-8350U with build 26300, cause unknown) | not enforced (needs cgroups) |
| max_processes | Job active-process limit (creation fails) | not enforced (RLIMIT_NPROC is per-user) |
| wall timeout | supervisor, whole tree | supervisor, killpg |
| tree containment | all descendants inherit the job; no breakaway | descendants, also in other sessions; one whose parent has ended after `setsid` escapes |
| kill on parent crash | KILL_ON_JOB_CLOSE | no (orphans survive a parent crash) |

## Measured behaviour (this machine, Windows 11, Python 3.13.7, shared with other agents)

From `tests/resources/test_limits.py -s` (2026-12-17) and
`evidence/resources/win_limits_selftest_20261217T103735Z.json` (3 selftest runs):

| Check | Result |
|---|---|
| 256 MiB-allocating child, 128 MiB cap | MemoryError at the cap; killed_by memory; peak 117.6 MiB committed; 0.09 s |
| unhandled allocation, 96 MiB cap | exit 1, killed_by memory, peak 85.7 MiB |
| 3 s spinner, 1.0 s CPU cap (3 trials) | killed_by cpu_time at 1.015625 / 1.0 / 1.0 CPU-s (overshoot ≤ 15.6 ms, one accounting tick); wall 1.03–1.16 s |
| two spinning processes, 1.0 s job CPU cap | killed at 1.031 CPU-s after 0.63 s wall (job-wide accounting) |
| sleeper, 1.0 s wall timeout | killed at 1.037 s |
| cancel after 0.5 s | killed at 0.555 s |
| CPU-rate cap 0.25 cores, 1.5 s spin | 0.5 CPU-s over 1.88 s wall (incl. interpreter start) |
| selftest (quick=False), 3 runs | ok each, 1.28–1.31 s total; cpu 0.5 s cap → 0.5 / 0.516 / 0.5 CPU-s; memory 64 MiB cap → peak ~63.7 MiB |

Resolution: Windows CPU accounting advances in 15.625 ms ticks.

## Limitations / known defects

* Linux limits are tested in CI (Ubuntu) only: CPU time, wall time, memory and the end of a tree with several sessions. Their overshoot was not measured.
* Memory attribution on Windows is best-effort (see above).
* Windows memory limit is per process; a tree of many processes can use N × cap. Use a job
  memory limit (`Job.set_job_memory_limit`, available in `_winapi`) if a tree-wide cap is needed
  (not exposed via `ProcessLimits` v1).
* `text=True` pipes are decoded as UTF-8 with `errors="replace"`.
* `run()` captures at most 8 Mi characters per stream (then marks truncation).
* The governor's memory check double-counts memory of already-running work (conservative).

### Open: one unexplained test failure (2026-12-27)

`test_suspended_start_child_cannot_run_before_assignment` failed once in a full run (1,468 passed, 1 failed, 6 skipped).
Windows reported 0.015625 s of CPU time, one accounting tick, for a child that was still suspended; the test requires
0.0. The child was in the job and had not run its code (no marker file). It did not recur in 410 direct trials or in
three reruns of `tests/resources tests/runtime`. The cause is **not established**; a tick charged during process
creation is only a hypothesis. The test is unchanged and must not be relaxed to hide this. To be investigated separately.

## Tests

`py -3.13 -m pytest tests/resources -q` — Windows-only tests skip elsewhere; limit tests skip
when < 2 GiB RAM is available. Every test child allocates ≤ 256 MiB and spins ≤ 3 s.

## Contract change requests

1. `ResourceBudget`: make `min_free_memory_bytes`, `max_concurrency`, `max_browser_instances`,
   `max_loaded_models` Optional (None = derive from hardware), so `derive_budget` can tell
   explicit from default without the `explicit=` side channel.
2. `ProcessLimits`: optional `job_memory_bytes` (tree-wide cap) and `posix_rlimit_as: bool`.
3. `LimitedRunResult`: optional `memory_limit_hits: int` (Windows allocation-failure count), and
   document `peak_memory_bytes` as "kernel peak committed memory (Windows) / peak RSS (POSIX)".
4. `AdmissionDecision.adjustments`: document the keys `num_threads` (stable value),
   `pressure`, `max_parallel`.

## Dependencies

None required. psutil (optional): fills swap_free and battery if missing; first
`swap_memory()` call on Windows took ~0.37 s here.
