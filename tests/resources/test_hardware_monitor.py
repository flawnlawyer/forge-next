import sys
import threading
import time

import pytest

from forge.contracts.protocols import ResourceMonitor
from forge.contracts.registry import REGISTRY
from forge.contracts.types import HardwareProfile, ResourceSnapshot
from forge.resources import (SystemMonitor, TelemetrySampler, classify_tier, detect_hardware, hardware as hwmod)
from forge.resources import _procfs, monitor as monmod

GiB = 1024 ** 3


# ------------------------------------------------------------------ hardware
def test_detect_hardware_plausible():
    hw = detect_hardware()
    assert isinstance(hw, HardwareProfile)
    assert hw.os and hw.python
    assert hw.cpu_logical >= 1
    if hw.cpu_physical is not None:
        assert 1 <= hw.cpu_physical <= hw.cpu_logical
    assert hw.mem_total > 512 * 1024 * 1024
    assert hw.tier in ("minimal", "low", "standard", "high")
    assert isinstance(hw.gpus, list)
    if sys.platform == "win32":
        assert hw.cpu_model and hw.cpu_physical


def test_detect_hardware_cached_and_copy():
    a = detect_hardware()
    a.notes.append("mutated")
    b = detect_hardware()
    assert "mutated" not in b.notes
    assert b.to_dict() == detect_hardware().to_dict()


def test_detect_hardware_never_raises(monkeypatch):
    def boom():
        raise RuntimeError("probe exploded")
    monkeypatch.setattr(hwmod, "_detect", boom)
    hw = detect_hardware(refresh=True)
    assert any("probe exploded" in n for n in hw.notes)
    assert hw.tier == "minimal"
    monkeypatch.undo()
    assert detect_hardware(refresh=True).mem_total > 0


@pytest.mark.parametrize("mem_gib,logical,tier", [
    (4, 2, "minimal"), (5.9, 8, "minimal"), (16, 2, "minimal"), (8, 4, "low"),
    (16, 12, "standard"), (23.9, 8, "standard"), (32, 16, "high"), (0, 8, "minimal"),
])
def test_classify_tier(mem_gib, logical, tier):
    assert classify_tier(HardwareProfile(mem_total=int(mem_gib * GiB), cpu_logical=logical)) == tier


def test_hardware_without_psutil(monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", None)  # import psutil -> ImportError
    hw = detect_hardware(refresh=True)
    assert hw.mem_total > 0 and hw.cpu_logical >= 1
    monkeypatch.undo()
    detect_hardware(refresh=True)


# -------------------------------------------------------------- procfs parsers
def _fake_proc(tmp_path):
    proc = tmp_path / "proc"
    (proc / "1234").mkdir(parents=True)
    (proc / "1235").mkdir()
    (proc / "meminfo").write_text("MemTotal:       4000000 kB\nMemFree:  100 kB\nMemAvailable:   1000000 kB\n"
                                  "SwapTotal: 2048 kB\nSwapFree: 1024 kB\n")
    (proc / "stat").write_text("cpu  100 0 50 800 50 0 0 0 0 0\ncpu0 1 2 3 4\n")
    (proc / "cpuinfo").write_text("processor\t: 0\nmodel name\t: Fake CPU 9000\nphysical id\t: 0\ncore id\t: 0\n\n"
                                  "processor\t: 1\nmodel name\t: Fake CPU 9000\nphysical id\t: 0\ncore id\t: 0\n\n"
                                  "processor\t: 2\nmodel name\t: Fake CPU 9000\nphysical id\t: 0\ncore id\t: 1\n\n")
    stat = "1234 (my (odd) proc) S 1 1234 1234 0 -1 0 0 0 0 0 150 50 20 10 20 0 1 0 0 100000 2560 0"
    (proc / "1234" / "stat").write_text(stat)
    (proc / "1235" / "stat").write_text("1235 (kid) R 1234 1234 1234 0 -1 0 0 0 0 0 100 0 0 0 20 0 1 0 0 1 512 0")
    (proc / "1234" / "status").write_text("Name: x\nVmPeak:  5000 kB\nVmHWM:   3000 kB\nVmRSS:   2000 kB\n")
    return proc


def test_procfs_parsers(tmp_path):
    proc = _fake_proc(tmp_path)
    mi = _procfs.meminfo(proc)
    assert mi["MemTotal"] == 4000000 * 1024 and mi["MemAvailable"] == 1000000 * 1024
    busy, total = _procfs.cpu_times(proc)
    assert (busy, total) == (150.0, 1000.0)
    assert _procfs.cpu_model(proc) == "Fake CPU 9000"
    assert _procfs.physical_cores(tmp_path / "nosys", proc) == 2
    st = _procfs.proc_stat(1234, proc)
    assert st["pgrp"] == 1234 and st["utime"] == 150 and st["cutime"] == 20 and st["rss_pages"] == 2560
    assert _procfs.proc_status(1234, proc) == {"VmPeak": 5000 * 1024, "VmHWM": 3000 * 1024, "VmRSS": 2000 * 1024}
    g = _procfs.group_usage(1234, proc)
    assert sorted(g["pids"]) == [1234, 1235]
    assert g["rss_bytes"] == (2560 + 512) * _procfs.page_size()
    assert g["cpu_s"] == pytest.approx((150 + 50 + 20 + 10 + 100) / _procfs.clk_tck())
    assert g["memory_bytes"] == g["rss_bytes"]                          # this kernel does not tell them apart


def test_group_usage_follows_descendants_into_other_sessions(tmp_path):
    proc = _fake_proc(tmp_path)
    for pid, parent, group in ((1236, 1235, 1236), (1237, 1236, 1237), (1300, 1, 1300)):       # Chromium, its child, a stranger
        (proc / str(pid)).mkdir()
        (proc / str(pid) / "stat").write_text("%d (x) S %d %d %d 0 -1 0 0 0 0 0 100 0 0 0 20 0 1 0 0 1 512 0" % (pid, parent, group, group))
        (proc / str(pid) / "status").write_text("RssAnon:  300 kB\nRssFile: 1700 kB\nRssShmem: 48 kB\n")
    g = _procfs.group_usage(1234, proc)
    assert sorted(g["pids"]) == [1234, 1235, 1236, 1237]
    assert g["memory_bytes"] == (2560 + 512) * _procfs.page_size() + 2 * 348 * 1024


def test_sysfs_topology_battery_gpu(tmp_path):
    sysr = tmp_path / "sys"
    for cpu, core in ((0, 0), (1, 0), (2, 1), (3, 1)):
        t = sysr / ("devices/system/cpu/cpu%d/topology" % cpu)
        t.mkdir(parents=True)
        (t / "core_id").write_text("%d\n" % core)
        (t / "physical_package_id").write_text("0\n")
    assert _procfs.physical_cores(sysr, tmp_path / "noproc") == 2
    ps = sysr / "class/power_supply"
    (ps / "AC").mkdir(parents=True)
    (ps / "AC/type").write_text("Mains\n")
    (ps / "AC/online").write_text("0\n")
    (ps / "BAT0").mkdir()
    (ps / "BAT0/type").write_text("Battery\n")
    (ps / "BAT0/capacity").write_text("42\n")
    assert _procfs.battery(sysr) == (True, 42)
    (sysr / "class/drm/card0/device").mkdir(parents=True)
    (sysr / "class/drm/card0/device/vendor").write_text("0x1002\n")
    gpus = _procfs.drm_gpus(sysr)
    assert gpus[0]["vendor"] == "0x1002" and gpus[0]["name"] == "card0"
    assert _procfs.battery(tmp_path / "none") == (None, None)


# ------------------------------------------------------------------- monitor
def test_monitor_protocol_and_snapshot_fields():
    m = SystemMonitor()
    assert isinstance(m, ResourceMonitor)
    s = m.snapshot()
    assert isinstance(s, ResourceSnapshot)
    assert s.mem_total > 0 and 0 < s.mem_available <= s.mem_total
    assert s.cpu_logical >= 1
    assert s.disk_total and s.disk_free is not None and s.disk_free <= s.disk_total
    assert s.source and s.source != "none"
    assert s.process_rss and s.process_peak_rss and s.process_peak_rss >= s.process_rss
    assert s.cpu_busy_pct is None  # first call: no window yet
    ResourceSnapshot.from_dict(s.to_dict())


def test_cpu_busy_after_two_calls():
    m = SystemMonitor()
    m.snapshot()
    end = time.perf_counter() + 0.25
    while time.perf_counter() < end:
        pass
    s = m.snapshot()
    assert s.cpu_busy_pct is not None and 0.0 <= s.cpu_busy_pct <= 100.0


def test_kernel_peak_sees_spike():
    """process_peak_rss is the kernel peak: a freed 64 MiB buffer still shows in it."""
    m = SystemMonitor(use_psutil=False)
    before = m.snapshot().process_peak_rss
    buf = bytearray(64 * 1024 * 1024)
    buf[::4096] = b"\x01" * len(range(0, len(buf), 4096))
    del buf
    after = m.snapshot()
    assert after.process_peak_rss >= before
    assert after.process_peak_rss - after.process_rss >= 32 * 1024 * 1024 or after.process_peak_rss > before


def test_monitor_without_psutil(monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", None)
    m = SystemMonitor()
    s = m.snapshot()
    assert "psutil" not in s.source
    assert s.mem_total > 0 and s.mem_available > 0
    assert monmod._psutil() is None


def test_monitor_psutil_disabled():
    s = SystemMonitor(use_psutil=False).snapshot()
    assert "psutil" not in s.source


def test_monitor_never_raises_on_backend_failure(monkeypatch):
    m = SystemMonitor(use_psutil=False)
    monkeypatch.setattr(m, "_fill_windows", lambda snap: (_ for _ in ()).throw(OSError("x")))
    monkeypatch.setattr(m, "_fill_procfs", lambda snap: (_ for _ in ()).throw(OSError("x")))
    s = m.snapshot()
    assert isinstance(s, ResourceSnapshot)


def test_registry_monitor_factory():
    import forge.resources  # noqa: F401  (registration at import)
    mon = REGISTRY.create("monitor", "default", None)
    assert isinstance(mon, SystemMonitor)


# ------------------------------------------------------------------- sampler
class _CountingMonitor:
    def __init__(self):
        self.n = 0

    def snapshot(self):
        self.n += 1
        return ResourceSnapshot(mem_total=self.n)

    def hardware(self):
        return HardwareProfile()


def test_sampler_history_bound_and_stop():
    mon = _CountingMonitor()
    seen = []
    s = TelemetrySampler(mon, interval_s=0.01, history=5, on_sample=seen.append)
    s.start()
    s.start()  # idempotent
    deadline = time.monotonic() + 5
    while mon.n < 12 and time.monotonic() < deadline:
        time.sleep(0.01)
    s.stop(timeout=2)
    assert not s.running
    h = s.history()
    assert len(h) == 5
    assert [x.mem_total for x in h] == sorted(x.mem_total for x in h)
    assert s.latest() is h[-1]
    n = mon.n
    time.sleep(0.05)
    assert mon.n == n  # really stopped
    assert len(seen) >= 12


def test_sampler_callback_errors_do_not_kill_thread():
    mon = _CountingMonitor()

    def bad(_):
        raise ValueError("consumer bug")
    with TelemetrySampler(mon, interval_s=0.01, history=3, on_sample=bad) as s:
        deadline = time.monotonic() + 5
        while mon.n < 5 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert s.running
    assert s.errors >= 5 and not s.running


def test_sampler_validation_and_real_monitor():
    with pytest.raises(ValueError):
        TelemetrySampler(_CountingMonitor(), interval_s=0)
    s = TelemetrySampler(SystemMonitor(), interval_s=0.05, history=10)
    assert s.latest() is None
    s.start()
    deadline = time.monotonic() + 5
    while len(s.history()) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    s.stop()
    h = s.history()
    assert len(h) >= 2 and h[-1].cpu_busy_pct is not None
    assert not any(t.name == "forge-telemetry" and t.is_alive() for t in threading.enumerate())
