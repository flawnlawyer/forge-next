"""Linux /proc and /sys readers (private). Every function is import-safe everywhere and
returns None / empty values instead of raising when the file is missing or malformed.

``root`` parameters exist so the parsers can be unit-tested on any OS with fake trees.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

PROC = Path("/proc")
SYS = Path("/sys")


def available(root: Path = PROC) -> bool:
    return (root / "meminfo").is_file() and (root / "stat").is_file()


def _read(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def clk_tck() -> int:
    try:
        return int(os.sysconf("SC_CLK_TCK"))  # type: ignore[attr-defined]
    except (AttributeError, ValueError, OSError):
        return 100


def page_size() -> int:
    try:
        return int(os.sysconf("SC_PAGE_SIZE"))  # type: ignore[attr-defined]
    except (AttributeError, ValueError, OSError):
        return 4096


# ---------------------------------------------------------------- memory
def meminfo(root: Path = PROC) -> Dict[str, int]:
    """/proc/meminfo as bytes (only "kB" lines are scaled)."""
    text = _read(root / "meminfo")
    out: Dict[str, int] = {}
    if not text:
        return out
    for line in text.splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        parts = v.split()
        if not parts:
            continue
        try:
            n = int(parts[0])
        except ValueError:
            continue
        out[k.strip()] = n * 1024 if len(parts) > 1 and parts[1] == "kB" else n
    return out


def cgroup_memory_limit(root: Path = SYS) -> Optional[int]:
    """cgroup v2 ``memory.max`` (or v1 limit) of the root cgroup view, if numeric."""
    for rel in ("fs/cgroup/memory.max", "fs/cgroup/memory/memory.limit_in_bytes"):
        text = _read(root / rel)
        if text:
            text = text.strip()
            if text.isdigit():
                v = int(text)
                if 0 < v < (1 << 60):
                    return v
    return None


# ------------------------------------------------------------------- cpu
def cpu_times(root: Path = PROC) -> Optional[Tuple[float, float]]:
    """(busy_ticks, total_ticks) from the aggregate ``cpu`` line of /proc/stat."""
    text = _read(root / "stat")
    if not text:
        return None
    for line in text.splitlines():
        if line.startswith("cpu "):
            vals = [float(x) for x in line.split()[1:]]
            if len(vals) < 4:
                return None
            # user nice system idle iowait irq softirq steal [guest guest_nice are in user]
            vals = vals[:8]
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0.0)
            total = sum(vals)
            return total - idle, total
    return None


def cpu_model(root: Path = PROC) -> str:
    text = _read(root / "cpuinfo") or ""
    for key in ("model name", "Hardware", "Processor", "cpu model"):
        for line in text.splitlines():
            if line.startswith(key) and ":" in line:
                v = line.split(":", 1)[1].strip()
                if v:
                    return v
    return ""


def physical_cores(sys_root: Path = SYS, proc_root: Path = PROC) -> Optional[int]:
    """Unique (package, core) pairs from /sys topology; falls back to /proc/cpuinfo."""
    base = sys_root / "devices/system/cpu"
    pairs = set()
    try:
        cpus = sorted(p for p in base.glob("cpu[0-9]*") if p.name[3:].isdigit())
    except OSError:
        cpus = []
    for cpu in cpus:
        core = _read(cpu / "topology/core_id")
        pkg = _read(cpu / "topology/physical_package_id")
        if core is None:
            continue
        pairs.add(((pkg or "0").strip(), core.strip()))
    if pairs:
        return len(pairs)
    text = _read(proc_root / "cpuinfo") or ""
    phys = core = None
    for line in text.splitlines() + [""]:
        if not line.strip():
            if core is not None:
                pairs.add((phys or "0", core))
            phys = core = None
            continue
        if ":" in line:
            k, v = (s.strip() for s in line.split(":", 1))
            if k == "physical id":
                phys = v
            elif k == "core id":
                core = v
    return len(pairs) or None


def logical_cpus() -> int:
    try:
        return len(os.sched_getaffinity(0))  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return os.cpu_count() or 1


# ------------------------------------------------------------- processes
def proc_status(pid: "int | str", root: Path = PROC) -> Dict[str, int]:
    """VmRSS / VmHWM / VmSize / VmPeak / RssAnon / RssShmem in bytes for one process (empty if gone)."""
    text = _read(root / str(pid) / "status")
    out: Dict[str, int] = {}
    if not text:
        return out
    for line in text.splitlines():
        if line.startswith(("VmRSS:", "VmHWM:", "VmSize:", "VmPeak:", "RssAnon:", "RssShmem:")):
            k, v = line.split(":", 1)
            try:
                out[k] = int(v.split()[0]) * 1024
            except (ValueError, IndexError):
                pass
    return out


def parse_stat(text: str) -> Optional[Dict[str, int]]:
    """Parse /proc/<pid>/stat (comm may contain spaces and parentheses)."""
    try:
        rpar = text.rindex(")")
        pid = int(text[: text.index("(")].strip())
        rest = text[rpar + 2:].split()
        # rest[0]=state(3) rest[1]=ppid(4) rest[2]=pgrp(5) rest[3]=session(6)
        # utime(14)=rest[11] stime(15)=rest[12] cutime(16)=rest[13] cstime(17)=rest[14] rss(24)=rest[21]
        return {
            "pid": pid,
            "state": ord(rest[0][0]),
            "ppid": int(rest[1]),
            "pgrp": int(rest[2]),
            "session": int(rest[3]),
            "utime": int(rest[11]),
            "stime": int(rest[12]),
            "cutime": int(rest[13]),
            "cstime": int(rest[14]),
            "rss_pages": int(rest[21]),
        }
    except (ValueError, IndexError):
        return None


def proc_stat(pid: "int | str", root: Path = PROC) -> Optional[Dict[str, int]]:
    text = _read(root / str(pid) / "stat")
    return parse_stat(text) if text else None


def iter_pids(root: Path = PROC) -> Iterable[str]:
    try:
        for entry in os.scandir(root):
            if entry.name.isdigit():
                yield entry.name
    except OSError:
        return


def group_usage(pgid: int, root: Path = PROC) -> Dict[str, float]:
    """Sum RSS and CPU over all live processes whose process group (or session) is ``pgid``, and their descendants:
    Playwright starts Chromium in a session of its own.

    ``memory_bytes`` leaves out file-backed pages. They are mostly programs and libraries, which processes share and the kernel can
    drop, and RSS counts them once per process: a small Chromium has over 700 MB of RSS. It is the closest to Windows' commit charge.
    Zombies (state 'Z') are skipped for RSS. CPU of reaped descendants is included through
    the cutime/cstime of their (live) parents. Returns rss_bytes, cpu_s, processes, pids, memory_bytes.
    """
    tck, pg = float(clk_tck()), page_size()
    rss = memory = 0
    ticks = 0
    pids: List[int] = []
    procs = {st["pid"]: st for st in (proc_stat(name, root) for name in iter_pids(root)) if st}
    children: Dict[int, List[int]] = {}
    for st in procs.values():
        children.setdefault(st["ppid"], []).append(st["pid"])
    todo = [p for p, st in procs.items() if pgid in (st["pgrp"], st["session"])]
    seen = set()
    while todo:
        pid = todo.pop()
        if pid in seen:
            continue
        seen.add(pid)
        todo += children.get(pid, [])
        st = procs[pid]
        pids.append(pid)
        ticks += st["utime"] + st["stime"] + st["cutime"] + st["cstime"]
        if st["state"] != ord("Z"):
            rss += st["rss_pages"] * pg
            own = proc_status(pid, root)
            memory += own["RssAnon"] + own.get("RssShmem", 0) if "RssAnon" in own else st["rss_pages"] * pg
    return {"rss_bytes": float(rss), "memory_bytes": float(memory), "cpu_s": ticks / tck, "processes": float(len(pids)),
            "pids": pids}  # type: ignore[dict-item]


# ----------------------------------------------------------------- power
def battery(sys_root: Path = SYS) -> Tuple[Optional[bool], Optional[int]]:
    """(on_battery, percent) from /sys/class/power_supply; (None, None) if unknown."""
    base = sys_root / "class/power_supply"
    try:
        supplies = list(base.iterdir())
    except OSError:
        return None, None
    ac_online: Optional[bool] = None
    pct: Optional[int] = None
    discharging = False
    for s in supplies:
        typ = (_read(s / "type") or "").strip()
        if typ == "Mains":
            online = (_read(s / "online") or "").strip()
            if online in ("0", "1"):
                ac_online = ac_online or online == "1"
        elif typ == "Battery":
            cap = (_read(s / "capacity") or "").strip()
            if cap.isdigit():
                pct = int(cap)
            if (_read(s / "status") or "").strip() == "Discharging":
                discharging = True
    if ac_online is not None:
        return (not ac_online), pct
    if pct is not None:
        return discharging, pct
    return None, None


# ------------------------------------------------------------------ gpus
def drm_gpus(sys_root: Path = SYS) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    base = sys_root / "class/drm"
    try:
        cards = sorted(p for p in base.glob("card[0-9]*") if p.name[4:].isdigit())
    except OSError:
        return out
    for card in cards:
        dev = card / "device"
        info = {"name": card.name, "source": "sysfs-drm"}
        for f in ("vendor", "device"):
            v = _read(dev / f)
            if v:
                info[f] = v.strip()
        try:
            info["driver"] = os.path.basename(os.readlink(dev / "driver"))
        except OSError:
            pass
        out.append(info)
    return out
