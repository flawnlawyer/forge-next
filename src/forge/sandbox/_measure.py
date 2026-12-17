"""Measure sandbox cold start and per-request latency: ``python -m forge.sandbox._measure [out.json] [reps]``.

Records hardware/OS/software, procedure and raw rows. One Chromium at a time.
"""
from __future__ import annotations

import json
import os
import platform
import statistics
import sys
import tempfile
import time
from datetime import datetime, timezone

from forge.artifacts import FileArtifactStore
from forge.contracts.config import SandboxConfig
from forge.contracts.types import SandboxRequest
from forge.sandbox import PlaywrightSandbox

DRAW = ("const g=document.getElementById('forge-canvas').getContext('2d');"
        "for(let i=0;i<50;i++){g.fillStyle='hsl('+(i*7)+',70%,50%)';g.fillRect(Math.random()*480,Math.random()*480,32,32);}")


def _summary(xs):
    return {"n": len(xs), "mean": statistics.fmean(xs), "median": statistics.median(xs),
            "min": min(xs), "max": max(xs), "stdev": statistics.stdev(xs) if len(xs) > 1 else 0.0}


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    out = argv[0] if argv else None
    reps = int(argv[1]) if len(argv) > 1 else 20
    try:
        from importlib.metadata import version
        pw_version = version("playwright")
    except Exception:
        pw_version = "unknown"
    arts = FileArtifactStore(tempfile.mkdtemp(prefix="forge-measure-"))
    rows = []
    cold = []
    for _ in range(3):  # cold starts (fresh worker each)
        sb = PlaywrightSandbox(SandboxConfig(), artifacts=arts)
        cold.append(sb.warm())
        info = sb.worker_info
        sb.close()
    sb = PlaywrightSandbox(SandboxConfig(), artifacts=arts)
    try:
        sb.warm()
        for settle in (0, 500):
            for i in range(reps):
                t0 = time.perf_counter()
                r = sb.execute(SandboxRequest(code=DRAW, settle_ms=settle, seed=i,
                                              checks=["__forge.colorFraction('#ffffff') < 1"]))
                rows.append({"settle_ms": settle, "rep": i, "host_s": time.perf_counter() - t0,
                             "worker_s": r.dom_stats.get("worker_duration_s"), "ok": r.ok,
                             "cpu_s": r.resource_usage.cpu_s if r.resource_usage else None})
        t0 = time.perf_counter()
        r = sb.execute(SandboxRequest(code="while(true){}", timeout_s=3.0))
        timeout_row = {"timeout_s": 3.0, "returned_after_s": time.perf_counter() - t0, "timed_out": r.timed_out}
        t0 = time.perf_counter()
        r = sb.execute(SandboxRequest(code=DRAW, settle_ms=0))
        timeout_row["next_request_incl_restart_s"] = time.perf_counter() - t0
        timeout_row["next_ok"] = r.ok
    finally:
        sb.close()
    doc = {
        "name": "sandbox-latency",
        "utc": datetime.now(timezone.utc).isoformat(),
        "hardware": {"machine": platform.machine(), "processor": platform.processor(), "cpu_count": os.cpu_count()},
        "os": platform.platform(),
        "python": sys.version.split()[0],
        "playwright": pw_version,
        "browser_version": info.get("browser_version"),
        "worker_mode": info.get("applied", {}).get("mode"),
        "chromium_sandbox": info.get("chromium_sandbox"),
        "procedure": ("3 cold starts (new worker: python + playwright driver + Chromium launch) via warm(); then one "
                      "warm worker: %d requests each at settle_ms 0 and 500 (512x512, 50 rects, 1 check, "
                      "screenshot); then while(true) with timeout 3 s and the following request (includes restart). "
                      "Machine shared with other concurrently running agents: numbers are indicative." % reps),
        "cold_start_s": cold,
        "per_request": {str(s): _summary([r["host_s"] for r in rows if r["settle_ms"] == s]) for s in (0, 500)},
        "timeout": timeout_row,
        "raw": rows,
    }
    text = json.dumps(doc, indent=2)
    if out:
        os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
        with open(out, "w", encoding="utf-8") as fh:
            fh.write(text)
    print(json.dumps({k: doc[k] for k in ("cold_start_s", "per_request", "timeout", "worker_mode")}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
