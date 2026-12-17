"""Hardware discovery: ``detect_hardware()`` (cached, never raises) and ``classify_tier()``.

Sources (stdlib only; psutil is used only as a last-resort fallback when present):

* Windows: GetActiveProcessorCount / GetLogicalProcessorInformationEx (cores),
  GlobalMemoryStatusEx (RAM), ``HKLM\\HARDWARE\\DESCRIPTION\\System\\CentralProcessor\\0``
  (CPU model), display-adapter class key (GPUs, informational).
* Linux: /proc/cpuinfo (model), /sys/devices/system/cpu/*/topology (physical cores),
  sched_getaffinity (logical), /proc/meminfo + cgroup memory.max (RAM), /sys/class/drm (GPUs).

GPU data is informational only; nothing in FORGE requires a GPU.
"""
from __future__ import annotations

import os
import platform
import shutil
import sys
import threading
from typing import Any, Dict, List, Optional

from forge.contracts.types import HardwareProfile

from . import _procfs, _winapi

GiB = 1024 ** 3

_cache: Optional[HardwareProfile] = None
_cache_lock = threading.Lock()

# Display adapter device class (stable, documented GUID).
_DISPLAY_CLASS_KEY = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"


def classify_tier(hw: HardwareProfile) -> str:
    """minimal (<6 GiB RAM or <=2 logical CPUs), low (<10 GiB), standard (<24 GiB), high.

    Unknown RAM (0) is classified ``minimal`` so budgets stay conservative.
    """
    mem = int(hw.mem_total or 0)
    if mem < 6 * GiB or int(hw.cpu_logical or 1) <= 2:
        return "minimal"
    if mem < 10 * GiB:
        return "low"
    if mem < 24 * GiB:
        return "standard"
    return "high"


def detect_hardware(*, refresh: bool = False) -> HardwareProfile:
    """Describe this host. Cached after the first call; never raises (failures go to ``notes``)."""
    global _cache
    with _cache_lock:
        if _cache is not None and not refresh:
            return _copy(_cache)
        try:
            hw = _detect()
        except Exception as exc:  # last line of defence: never raise
            hw = HardwareProfile(os=platform.system(), python=platform.python_version(),
                                 cpu_logical=os.cpu_count() or 1,
                                 notes=["hardware detection failed: %s: %s" % (type(exc).__name__, exc)])
            hw.tier = classify_tier(hw)
        _cache = hw
        return _copy(hw)


def _copy(hw: HardwareProfile) -> HardwareProfile:
    return HardwareProfile.from_dict(hw.to_dict())


def _try(notes: List[str], what: str, fn: Any, default: Any = None) -> Any:
    try:
        return fn()
    except Exception as exc:
        notes.append("%s unavailable: %s: %s" % (what, type(exc).__name__, exc))
        return default


def _detect() -> HardwareProfile:
    notes: List[str] = []
    hw = HardwareProfile(
        os=platform.system() or sys.platform,
        os_version=_try(notes, "os version", platform.version, "") or "",
        machine=platform.machine() or "",
        python=platform.python_version(),
        cpu_logical=os.cpu_count() or 1,
    )
    if _winapi.IS_WINDOWS:
        _detect_windows(hw, notes)
    elif _procfs.available():
        _detect_linux(hw, notes)
    else:
        notes.append("no native backend for %s; using os/platform/psutil only" % sys.platform)
    _psutil_fill(hw, notes)
    if not hw.cpu_model:
        hw.cpu_model = platform.processor() or ""
    disk = _try(notes, "disk size", lambda: shutil.disk_usage(_disk_anchor()).total)
    hw.disk_total = int(disk) if disk else None
    if hw.mem_total <= 0:
        notes.append("total RAM unknown; tier is conservative")
    hw.tier = classify_tier(hw)
    hw.notes = notes
    return hw


def _disk_anchor() -> str:
    return os.path.abspath(os.sep) if not _winapi.IS_WINDOWS else os.path.splitdrive(os.getcwd())[0] + "\\"


# ------------------------------------------------------------------ windows
def _detect_windows(hw: HardwareProfile, notes: List[str]) -> None:
    lp = _try(notes, "processor topology", _winapi.logical_processors)
    if lp:
        hw.cpu_logical = int(lp["active_logical"]) or hw.cpu_logical
        hw.cpu_physical = int(lp["physical_cores"]) or None
    mem = _try(notes, "memory status", _winapi.global_memory_status)
    if mem:
        hw.mem_total = int(mem["total_phys"])
    hw.cpu_model = _try(notes, "cpu model (registry)", _windows_cpu_model, "") or ""
    hw.gpus = _try(notes, "gpu list (registry)", _windows_gpus, []) or []
    try:
        rel = platform.release()
        if rel:
            hw.os_version = "%s (release %s)" % (hw.os_version, rel) if hw.os_version else rel
    except Exception:
        pass


def _windows_cpu_model() -> str:
    import winreg  # stdlib, Windows only

    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                        r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
        return str(winreg.QueryValueEx(key, "ProcessorNameString")[0]).strip()


def _windows_gpus() -> List[Dict[str, Any]]:
    import winreg  # stdlib, Windows only

    out: List[Dict[str, Any]] = []
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _DISPLAY_CLASS_KEY) as cls:
        i = 0
        while True:
            try:
                sub = winreg.EnumKey(cls, i)
            except OSError:
                break
            i += 1
            if not sub.isdigit():
                continue
            try:
                with winreg.OpenKey(cls, sub) as k:
                    info: Dict[str, Any] = {"source": "registry-display-class"}
                    for name, field in (("DriverDesc", "name"), ("ProviderName", "vendor"),
                                        ("DriverVersion", "driver_version")):
                        try:
                            info[field] = str(winreg.QueryValueEx(k, name)[0]).strip()
                        except OSError:
                            pass
                    for name in ("HardwareInformation.qwMemorySize", "HardwareInformation.MemorySize"):
                        try:
                            v = winreg.QueryValueEx(k, name)[0]
                        except OSError:
                            continue
                        if isinstance(v, bytes):
                            v = int.from_bytes(v[:8], "little")
                        if isinstance(v, int) and v > 0:
                            info["dedicated_memory_bytes_reported"] = v
                            break
                    if "name" in info:
                        out.append(info)
            except OSError:
                continue
    return out


# -------------------------------------------------------------------- linux
def _detect_linux(hw: HardwareProfile, notes: List[str]) -> None:
    hw.cpu_logical = _procfs.logical_cpus()
    hw.cpu_physical = _procfs.physical_cores()
    hw.cpu_model = _procfs.cpu_model()
    mi = _procfs.meminfo()
    hw.mem_total = int(mi.get("MemTotal", 0))
    cg = _procfs.cgroup_memory_limit()
    if cg is not None and hw.mem_total and cg < hw.mem_total:
        notes.append("cgroup memory limit %d bytes is below physical RAM %d; using the cgroup limit"
                     % (cg, hw.mem_total))
        hw.mem_total = cg
    hw.gpus = list(_procfs.drm_gpus())
    if hw.os_version and platform.release():
        hw.os_version = "%s %s" % (platform.release(), hw.os_version)


# ------------------------------------------------------------------- psutil
def _psutil_fill(hw: HardwareProfile, notes: List[str]) -> None:
    """Fill only fields the native path could not provide. psutil is optional."""
    if hw.mem_total > 0 and hw.cpu_physical:
        return
    try:
        import psutil  # type: ignore[import-not-found]
    except ImportError:
        if not hw.cpu_physical:
            notes.append("physical core count unknown (psutil not installed)")
        return
    try:
        if hw.mem_total <= 0:
            hw.mem_total = int(psutil.virtual_memory().total)
        if not hw.cpu_physical:
            hw.cpu_physical = psutil.cpu_count(logical=False) or None
        notes.append("psutil used as fallback")
    except Exception as exc:
        notes.append("psutil fallback failed: %r" % exc)
