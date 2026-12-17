"""Live resource telemetry: ``SystemMonitor`` (implements ``ResourceMonitor``) and
``TelemetrySampler`` (background sampling thread with bounded history).

Native sources: Windows ``GlobalMemoryStatusEx``/``GetSystemTimes``/``GetSystemPowerStatus``/
``GetProcessMemoryInfo``; Linux ``/proc/meminfo``, ``/proc/stat``, ``/proc/self/status``,
``/sys/class/power_supply``. psutil, when installed, only fills fields the native path left None.

``process_peak_rss`` is the kernel-maintained peak (PeakWorkingSetSize / VmHWM). M0 showed
that polling at >= 50 ms misses 5-20 ms spikes, so polled maxima are never reported as peaks.
``cpu_busy_pct`` is the system-wide busy share between two consecutive ``snapshot()`` calls of
the same monitor; the first call returns None (no window yet).
"""
from __future__ import annotations

import collections
import logging
import os
import shutil
import threading
import time
from typing import Any, Callable, Deque, List, Optional, Tuple

from forge.contracts.types import HardwareProfile, ResourceSnapshot

from . import _procfs, _winapi
from .hardware import detect_hardware

log = logging.getLogger(__name__)


def _psutil() -> Any:
    try:
        import psutil  # type: ignore[import-not-found]
    except ImportError:
        return None
    return psutil


class SystemMonitor:
    """Point-in-time snapshots of this machine and of the current (FORGE) process.

    Thread-safe. ``use_psutil``: None = use it if installed, False = never.
    """

    def __init__(self, *, disk_path: Optional[str] = None, use_psutil: Optional[bool] = None) -> None:
        self.disk_path = disk_path or os.getcwd()
        self._use_psutil = use_psutil
        self._lock = threading.Lock()
        self._last_cpu: Optional[Tuple[float, float]] = None   # (busy, total) cumulative
        self._hw: Optional[HardwareProfile] = None

    # ---------------------------------------------------------------- protocol
    def hardware(self) -> HardwareProfile:
        if self._hw is None:
            self._hw = detect_hardware()
        return self._hw

    def snapshot(self) -> ResourceSnapshot:
        """Never raises; fields a platform cannot provide are None."""
        hw = self.hardware()
        snap = ResourceSnapshot(cpu_logical=hw.cpu_logical, cpu_physical=hw.cpu_physical,
                                mem_total=hw.mem_total)
        sources: List[str] = []
        try:
            if _winapi.IS_WINDOWS:
                self._fill_windows(snap)
                sources.append("winapi")
            elif _procfs.available():
                self._fill_procfs(snap)
                sources.append("procfs")
        except Exception as exc:  # never raise from telemetry
            log.debug("native snapshot failed: %r", exc)
        try:
            du = shutil.disk_usage(self.disk_path)
            snap.disk_total, snap.disk_free = int(du.total), int(du.free)
        except OSError:
            pass
        if self._use_psutil is not False and self._needs_psutil(snap):
            ps = _psutil()
            if ps is not None and self._fill_psutil(ps, snap):
                sources.append("psutil")
        snap.source = "+".join(sources) or "none"
        return snap

    # ----------------------------------------------------------------- helpers
    def _cpu_busy(self, busy: float, total: float) -> Optional[float]:
        with self._lock:
            prev, self._last_cpu = self._last_cpu, (busy, total)
        if prev is None:
            return None
        d_total = total - prev[1]
        if d_total <= 0:
            return None
        return max(0.0, min(100.0, (busy - prev[0]) / d_total * 100.0))

    def _fill_windows(self, snap: ResourceSnapshot) -> None:
        m = _winapi.global_memory_status()
        snap.mem_total = m["total_phys"]
        snap.mem_available = m["avail_phys"]
        snap.mem_load_pct = float(m["memory_load_pct"])
        # The page-file fields are the commit limit (RAM + page files); the page-file size is
        # their difference. Free page-file space is not derivable here (psutil may fill it).
        snap.swap_total = max(0, m["total_pagefile_raw"] - m["total_phys"])
        t = _winapi.system_times()
        total = t["kernel_incl_idle_s"] + t["user_s"]
        snap.cpu_busy_pct = self._cpu_busy(total - t["idle_s"], total)
        try:
            p = _winapi.power_status()
            raw = p["ac_line_raw"]
            snap.on_battery = None if raw == 255 else raw == 0
            snap.battery_pct = None if p.get("no_system_battery") else p["battery_percent"]
        except OSError:
            pass
        pm = _winapi.process_memory()
        snap.process_rss = pm["working_set"]
        snap.process_peak_rss = pm["peak_working_set"]

    def _fill_procfs(self, snap: ResourceSnapshot) -> None:
        mi = _procfs.meminfo()
        if mi.get("MemTotal"):
            snap.mem_total = min(snap.mem_total or mi["MemTotal"], mi["MemTotal"])
            avail = mi.get("MemAvailable", mi.get("MemFree", 0) + mi.get("Cached", 0))
            snap.mem_available = min(avail, snap.mem_total)
            snap.mem_load_pct = round((1 - snap.mem_available / float(snap.mem_total)) * 100.0, 1)
        if "SwapTotal" in mi:
            snap.swap_total, snap.swap_free = mi["SwapTotal"], mi.get("SwapFree")
        ct = _procfs.cpu_times()
        if ct:
            snap.cpu_busy_pct = self._cpu_busy(*ct)
        snap.on_battery, snap.battery_pct = _procfs.battery()
        st = _procfs.proc_status("self")
        snap.process_rss, snap.process_peak_rss = st.get("VmRSS"), st.get("VmHWM")

    @staticmethod
    def _needs_psutil(snap: ResourceSnapshot) -> bool:
        return (snap.mem_available <= 0 or snap.swap_free is None or snap.process_rss is None
                or snap.mem_load_pct is None)

    def _fill_psutil(self, ps: Any, snap: ResourceSnapshot) -> bool:
        used = False
        try:
            if snap.mem_available <= 0 or snap.mem_load_pct is None:
                vm = ps.virtual_memory()
                snap.mem_total = snap.mem_total or int(vm.total)
                snap.mem_available = int(vm.available)
                snap.mem_load_pct = float(vm.percent)
                used = True
            if snap.swap_free is None:
                sw = ps.swap_memory()
                if snap.swap_total is None:
                    snap.swap_total = int(sw.total)
                snap.swap_free = int(sw.free)
                used = True
            if snap.process_rss is None:
                snap.process_rss = int(ps.Process().memory_info().rss)
                used = True
            if snap.on_battery is None:
                b = ps.sensors_battery() if hasattr(ps, "sensors_battery") else None
                if b is not None:
                    snap.on_battery = not b.power_plugged if b.power_plugged is not None else None
                    snap.battery_pct = int(b.percent)
                    used = True
        except Exception as exc:
            log.debug("psutil enrichment failed: %r", exc)
        return used


class TelemetrySampler:
    """Samples ``monitor.snapshot()`` every ``interval_s`` on a daemon thread.

    Keeps the last ``history`` snapshots (bounded deque). ``on_sample`` exceptions are caught
    and counted (``errors``) so a faulty consumer cannot kill sampling.
    """

    def __init__(self, monitor: Any, interval_s: float = 1.0, *,
                 on_sample: Optional[Callable[[ResourceSnapshot], None]] = None, history: int = 600) -> None:
        if interval_s <= 0:
            raise ValueError("interval_s must be > 0")
        if history < 1:
            raise ValueError("history must be >= 1")
        self.monitor = monitor
        self.interval_s = float(interval_s)
        self.on_sample = on_sample
        self._history: Deque[ResourceSnapshot] = collections.deque(maxlen=int(history))
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.errors = 0
        self.samples = 0

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="forge-telemetry", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout)

    @property
    def running(self) -> bool:
        t = self._thread
        return t is not None and t.is_alive()

    def sample_once(self) -> Optional[ResourceSnapshot]:
        try:
            snap = self.monitor.snapshot()
        except Exception as exc:
            self.errors += 1
            log.debug("snapshot failed: %r", exc)
            return None
        with self._lock:
            self._history.append(snap)
            self.samples += 1
        if self.on_sample is not None:
            try:
                self.on_sample(snap)
            except Exception as exc:
                self.errors += 1
                log.debug("on_sample failed: %r", exc)
        return snap

    def _run(self) -> None:
        while not self._stop.is_set():
            t0 = time.monotonic()
            self.sample_once()
            self._stop.wait(max(0.0, self.interval_s - (time.monotonic() - t0)))

    def history(self) -> List[ResourceSnapshot]:
        with self._lock:
            return list(self._history)

    def latest(self) -> Optional[ResourceSnapshot]:
        with self._lock:
            return self._history[-1] if self._history else None

    def __enter__(self) -> "TelemetrySampler":
        self.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.stop()
