"""``limits_selftest()``: a short, real check that this machine enforces process limits.

Used by ``forge doctor``. Spawns tiny Python children (``sys.executable``):

* memory: a child allocates up to 128 MiB in 8 MiB touched steps under a 64 MiB cap;
  pass = it did not complete the allocation and was stopped (killed_by "memory" or a
  non-zero exit).
* cpu_time: a child busy-loops for up to 3 s under a 0.5 s CPU-time cap; pass = killed_by
  "cpu_time" before it finished. Overshoot (cpu_s - cap) is reported.
* (quick=False) wall_timeout: a sleeper is killed at a 0.5 s lifetime.

Refuses (status "skipped") when less than 2 GiB RAM is available. Never raises.
"""
from __future__ import annotations

import subprocess
import sys
import time
from typing import Any, Dict

from forge.contracts.types import ProcessLimits

from .limits import limits_supported, spawn_limited
from .monitor import SystemMonitor

MiB = 1024 * 1024
MIN_AVAILABLE = 2 * 1024 * MiB

_MEM_CHILD = (
    "import sys\n"
    "chunks=[]\n"
    "for i in range(16):\n"
    "    b=bytearray(8*1024*1024); b[::4096]=b'\\x01'*len(range(0,len(b),4096)); chunks.append(b)\n"
    "    print('alloc', (i+1)*8, flush=True)\n"
    "print('completed', flush=True)\n"
)
_CPU_CHILD = (
    "import time\n"
    "end=time.perf_counter()+3.0\n"
    "while time.perf_counter()<end: pass\n"
    "print('done', flush=True)\n"
)
_SLEEP_CHILD = "import time; time.sleep(5); print('done', flush=True)"


def _run(code: str, limits: ProcessLimits) -> Dict[str, Any]:
    lp = spawn_limited([sys.executable, "-I", "-c", code], limits, stdin=subprocess.DEVNULL,
                       stderr=subprocess.STDOUT)
    with lp:
        out = lp.popen.stdout.read() if lp.popen.stdout else ""
        lp.wait()
        r = lp.result()
        st = lp.stats()
    return {"exit_code": r.exit_code, "killed_by": r.killed_by, "cpu_s": r.cpu_s,
            "wall_s": round(r.wall_s, 3), "peak_memory_bytes": r.peak_memory_bytes,
            "memory_limit_hits": st.get("memory_limit_hits"), "stdout_tail": out.strip().splitlines()[-2:]}


def limits_selftest(quick: bool = True) -> dict:
    t0 = time.monotonic()
    report: Dict[str, Any] = {"ok": False, "status": "error", "supported": limits_supported(), "checks": {}}
    try:
        snap = SystemMonitor(use_psutil=False).snapshot()
        report["available_bytes"] = snap.mem_available
        if snap.mem_total and snap.mem_available < MIN_AVAILABLE:
            report.update(status="skipped", note="available RAM below the 2 GiB safety floor")
            return report
        checks = report["checks"]

        mem = _run(_MEM_CHILD, ProcessLimits(memory_bytes=64 * MiB, wall_timeout_s=10.0))
        mem["cap_bytes"] = 64 * MiB
        mem["ok"] = "completed" not in mem["stdout_tail"] and (
            mem["killed_by"] == "memory" or (mem["exit_code"] or 0) != 0)
        checks["memory"] = mem

        cpu = _run(_CPU_CHILD, ProcessLimits(cpu_time_s=0.5, wall_timeout_s=10.0))
        cpu["cap_s"] = 0.5
        cpu["overshoot_s"] = (cpu["cpu_s"] - 0.5) if cpu["cpu_s"] is not None else None
        cpu["ok"] = cpu["killed_by"] == "cpu_time" and "done" not in cpu["stdout_tail"]
        checks["cpu_time"] = cpu

        if not quick:
            wall = _run(_SLEEP_CHILD, ProcessLimits(wall_timeout_s=0.5))
            wall["ok"] = wall["killed_by"] == "wall_timeout" and wall["wall_s"] < 2.0
            checks["wall_timeout"] = wall

        report["ok"] = all(c.get("ok") for c in checks.values())
        report["status"] = "ok" if report["ok"] else "failed"
    except Exception as exc:  # doctor output must never crash
        report["error"] = "%s: %s" % (type(exc).__name__, exc)
        report["status"] = "error"
    finally:
        report["duration_s"] = round(time.monotonic() - t0, 3)
    return report
