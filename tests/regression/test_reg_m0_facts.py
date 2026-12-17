"""M0 facts (CLAUDE.md, evidence/m0/) as regression tests against forge.resources (A2).

Skips until forge.resources lands. Children allocate <= 300 MB (machine safety: <= 512 MB).
"""
from __future__ import annotations

import json
import os
import sys
import textwrap
import time
from pathlib import Path

import pytest

from forge.contracts.types import LimitedRunResult, ProcessLimits

MB = 1024 * 1024
EVIDENCE = Path(__file__).resolve().parents[2] / "evidence" / "m0"


def _limits_mod():
    mod = pytest.importorskip("forge.resources.limits")
    for n in ("default_limiter", "limits_supported", "spawn_limited"):
        if not hasattr(mod, n):
            pytest.skip("forge.resources.limits.%s not available yet" % n)
    return mod


def _py(code: str):
    return [sys.executable, "-I", "-c", textwrap.dedent(code)]


# ----------------------------------------------------------------- evidence presence
def test_m0_evidence_files_present_and_parse():
    files = sorted(EVIDENCE.glob("*.json"))
    assert len(files) >= 6, files
    for f in files:
        json.loads(f.read_text(encoding="utf-8"))


# ------------------------------------------------------------------- shape of support
def test_limits_supported_shape():
    mod = _limits_mod()
    s = mod.limits_supported()
    for k in ("memory", "cpu_time", "cpu_rate", "platform", "notes"):
        assert k in s, s
    if os.name == "nt":
        assert s["memory"] is True and s["cpu_time"] is True, s


# ------------------------------------------------- fact: kernel peak, not polled peak
def test_peak_memory_is_kernel_peak_not_polled():
    """A ~160 MB spike held ~15 ms must show up: polling at >=50 ms misses it (M0)."""
    mod = _limits_mod()
    code = """
        import time
        b = bytearray(160 * 1024 * 1024)
        for i in range(0, len(b), 4096): b[i] = 1
        time.sleep(0.015)
        del b
        time.sleep(0.6)
    """
    res = mod.default_limiter().run(_py(code), ProcessLimits(memory_bytes=512 * MB, wall_timeout_s=60))
    assert isinstance(res, LimitedRunResult)
    assert res.exit_code == 0, res.stderr[-500:]
    assert res.peak_memory_bytes is not None, "peak memory not reported"
    assert res.peak_memory_bytes >= 150 * MB, res.peak_memory_bytes / MB


# -------------------------------------------------------- fact: memory cap is enforced
def test_memory_limit_enforced():
    mod = _limits_mod()
    if not mod.limits_supported().get("memory"):
        pytest.skip("memory limit unsupported here: %s" % mod.limits_supported().get("notes"))
    code = """
        chunks = []
        for _ in range(300):
            chunks.append(bytearray(1024 * 1024))
        print("allocated-all")
    """
    res = mod.default_limiter().run(_py(code), ProcessLimits(memory_bytes=256 * MB, wall_timeout_s=60))
    assert "allocated-all" not in res.stdout, "allocated 300 MB under a 256 MB cap"
    assert res.exit_code != 0
    assert res.killed_by == "memory" or "MemoryError" in res.stderr, (res.killed_by, res.stderr[-300:])


# -------------------------------- fact: job-wide CPU-time limit + 20 ms supervisor poll
@pytest.mark.slow
def test_cpu_time_limit_stops_busy_child_promptly():
    mod = _limits_mod()
    if not mod.limits_supported().get("cpu_time"):
        pytest.skip("cpu_time limit unsupported here")
    code = """
        x = 0
        while True:
            x += 1
    """
    t0 = time.monotonic()
    res = mod.default_limiter().run(_py(code), ProcessLimits(cpu_time_s=1.0, wall_timeout_s=30))
    wall = time.monotonic() - t0
    assert res.killed_by == "cpu_time", res.killed_by
    assert wall < 10, wall
    if res.cpu_s is not None:
        # M0: per-process limit overshot ~1.8 s; job-wide + 20 ms poll stops within one 15.625 ms tick.
        assert res.cpu_s <= 1.0 + 0.25, res.cpu_s


# --------------------------------------------------------------- wall / cancel paths
def test_wall_timeout_kills_sleeping_child():
    mod = _limits_mod()
    t0 = time.monotonic()
    res = mod.default_limiter().run(_py("import time; time.sleep(30)"), ProcessLimits(wall_timeout_s=1.0))
    assert res.killed_by == "wall_timeout", res.killed_by
    assert time.monotonic() - t0 < 6


def test_cancel_callback_kills_child():
    mod = _limits_mod()
    start = time.monotonic()
    res = mod.default_limiter().run(_py("import time; time.sleep(30)"), ProcessLimits(wall_timeout_s=30),
                                    cancel=lambda: time.monotonic() - start > 0.5)
    assert res.killed_by == "cancel", res.killed_by
    assert time.monotonic() - start < 6


def test_child_tree_is_killed_with_parent():
    """kill_on_close: grandchildren must not outlive the limited child (Job Object / process group)."""
    psutil = pytest.importorskip("psutil")
    mod = _limits_mod()
    code = """
        import subprocess, sys, time
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        print(p.pid, flush=True)
        time.sleep(60)
    """
    res = mod.default_limiter().run(_py(code), ProcessLimits(wall_timeout_s=2.0))
    pid = int(res.stdout.split()[0]) if res.stdout.strip() else None
    assert pid, res.stdout
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and psutil.pid_exists(pid):
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                break
        except psutil.NoSuchProcess:
            break
        time.sleep(0.1)
    alive = psutil.pid_exists(pid) and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    if alive:
        psutil.Process(pid).kill()
    assert not alive, "grandchild survived its limited parent"


def test_spawn_limited_long_lived_worker_roundtrip():
    mod = _limits_mod()
    code = "import sys\nfor line in sys.stdin:\n    print(line.strip().upper(), flush=True)\n"
    lp = mod.spawn_limited(_py(code), ProcessLimits(memory_bytes=256 * MB, wall_timeout_s=60))
    try:
        lp.popen.stdin.write("ping\n")
        lp.popen.stdin.flush()
        assert lp.popen.stdout.readline().strip() == "PING"
        assert lp.poll() is None
    finally:
        lp.kill("cancel")
        lp.close()
    assert lp.poll() is not None


# ------------------------------------------- fact: quantities and kernel-peak snapshot
def test_snapshot_units_and_kernel_peak():
    res = pytest.importorskip("forge.resources")
    if not hasattr(res, "SystemMonitor"):
        pytest.skip("SystemMonitor not available yet")
    snap = res.SystemMonitor().snapshot()
    assert snap.mem_total > 0 and 0 < snap.mem_available <= snap.mem_total
    if snap.cpu_busy_pct is not None:
        assert 0.0 <= snap.cpu_busy_pct <= 100.0
    if snap.process_rss is not None and snap.process_peak_rss is not None:
        assert snap.process_peak_rss >= snap.process_rss
    hw = res.SystemMonitor().hardware()
    assert hw.cpu_logical >= 1 and hw.mem_total > 0
    assert res.classify_tier(hw) in ("minimal", "low", "standard", "high")


def test_detect_hardware_never_raises_and_is_cached():
    res = pytest.importorskip("forge.resources")
    if not hasattr(res, "detect_hardware"):
        pytest.skip("detect_hardware not available yet")
    a = res.detect_hardware()
    b = res.detect_hardware()
    assert a == b and a.cpu_logical >= 1
