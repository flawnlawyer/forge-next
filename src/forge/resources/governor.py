"""Admission control: ``Governor`` implements ``AdmissionController``.

A request is admitted iff ALL of these hold (checked under one lock, so concurrent admits
cannot over-commit):

1. not paused (``pause_on_battery`` and the snapshot says on battery) -> else retry in 30 s;
2. memory pressure is not ``critical`` -> else retry in 5 s;
3. exclusivity: an ``exclusive`` request runs alone; nothing is admitted while one runs;
4. concurrency: outstanding + 1 <= ``max_concurrency``;
5. CPU: reserved cores + request <= ``max_cpu_cores`` (a single over-sized request is admitted
   alone, degraded, with ``num_threads`` clamped);
6. tags: outstanding "browser" < ``max_browser_instances``; "model" < ``max_loaded_models``;
7. memory: available - reserved - request >= ``min_free_memory_bytes`` and
   reserved + request <= ``max_memory_bytes``. ``available`` comes from a fresh snapshot, so
   memory already used by running work is partly counted twice: deliberately conservative.
   A request larger than ``max_memory_bytes`` on its own is denied with ``retry_after_s=None``
   (retrying cannot help).

Pressure levels (from the snapshot): ``critical`` if available < min_free or load >= 95 %;
``elevated`` if available < 2 x min_free or load >= 85 %; otherwise ``normal``. Under
``elevated`` pressure work is serialised: a request is deferred (denied, retry in 1 s) while
anything else runs, and admitted alone with ``degraded=True`` and
``adjustments={"pressure": "elevated", "max_parallel": 1}``.

Thread counts are STABLE: ``recommended_threads()`` = physical cores - ``reserved_cores``
(default 1), capped by ``max_cpu_cores``, >= 1, computed once from hardware. It never follows
momentary load, because changing Ollama's ``num_thread`` between requests restarts the model
runner (A3 measured 1.4-2.3 s cold loads on this machine). The only ``num_threads`` adjustment
the governor ever emits is that same stable value (for an over-sized CPU request run alone).
"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Optional

from forge.contracts.errors import ValidationError
from forge.contracts.types import AdmissionDecision, ResourceBudget, ResourceRequest, ResourceSnapshot

NORMAL, ELEVATED, CRITICAL = "normal", "elevated", "critical"

RETRY_BUSY_S = 1.0
RETRY_PRESSURE_S = 5.0
RETRY_BATTERY_S = 30.0


@dataclass
class _Reservation:
    ticket: str
    request: ResourceRequest
    admitted_at: float
    degraded: bool


def pressure_level(snap: Optional[ResourceSnapshot], min_free: int) -> str:
    """Classify memory pressure from a snapshot. Unknown memory -> ``normal``."""
    if snap is None or not snap.mem_total:
        return NORMAL
    avail = int(snap.mem_available)
    load = snap.mem_load_pct
    if load is None and snap.mem_total:
        load = (1.0 - avail / float(snap.mem_total)) * 100.0
    if avail < min_free or (load is not None and load >= 95.0):
        return CRITICAL
    if avail < 2 * min_free or (load is not None and load >= 85.0):
        return ELEVATED
    return NORMAL


def memory_shortage(snap: Optional[ResourceSnapshot], reserved: int, wanted: int, min_free: int) -> str:
    """What is missing, in words a user can act on."""
    gib = float(1024 ** 3)
    return ("%.1f GiB of memory is available, %.1f GiB is needed (%.1f to keep free, %.1f for this step, %.1f for running steps); "
            "close other programs, or lower resources.budget.min_free_memory_bytes"
            % ((snap.mem_available if snap else 0) / gib, (min_free + wanted + reserved) / gib, min_free / gib, wanted / gib, reserved / gib))


class Governor:
    """Thread-safe admission controller over a ``ResourceMonitor`` and a ``ResourceBudget``."""

    def __init__(self, monitor: Any, budget: ResourceBudget, *, reserved_cores: int = 1,
                 clock: Any = time.monotonic) -> None:
        self.monitor = monitor
        self.budget = budget
        self.reserved_cores = max(0, int(reserved_cores))
        self._clock = clock
        self._lock = threading.RLock()
        self._res: Dict[str, _Reservation] = {}
        self._physical: Optional[int] = None
        self.stats = {"admitted": 0, "degraded": 0, "denied": 0, "released": 0}

    # ------------------------------------------------------------------ info
    def _snapshot(self) -> Optional[ResourceSnapshot]:
        try:
            return self.monitor.snapshot()
        except Exception:
            return None

    def _physical_cores(self) -> int:
        if self._physical is None:
            phys = None
            try:
                hw = self.monitor.hardware()
                phys = hw.cpu_physical or max(1, int(hw.cpu_logical or 1) // 2)
            except Exception:
                phys = None
            self._physical = int(phys or 1)
        return self._physical

    def pressure(self) -> str:
        return pressure_level(self._snapshot(), int(self.budget.min_free_memory_bytes))

    def recommended_threads(self) -> int:
        """Stable: physical cores minus reserved cores, capped by ``max_cpu_cores``; >= 1.

        Derived from hardware and budget only, never from current load (see module doc)."""
        n = self._physical_cores() - self.reserved_cores
        if self.budget.max_cpu_cores is not None:
            n = min(n, int(self.budget.max_cpu_cores))
        return max(1, n)

    def outstanding(self) -> dict:
        with self._lock:
            now = self._clock()
            tags: Dict[str, int] = {}
            for r in self._res.values():
                if r.request.tag:
                    tags[r.request.tag] = tags.get(r.request.tag, 0) + 1
            return {
                "count": len(self._res),
                "memory_bytes": sum(r.request.memory_bytes for r in self._res.values()),
                "cpu_cores": sum(r.request.cpu_cores for r in self._res.values()),
                "exclusive": any(r.request.exclusive for r in self._res.values()),
                "tags": tags,
                "tickets": [{"ticket": r.ticket, "tag": r.request.tag,
                             "memory_bytes": r.request.memory_bytes, "cpu_cores": r.request.cpu_cores,
                             "exclusive": r.request.exclusive, "degraded": r.degraded,
                             "age_s": round(now - r.admitted_at, 3)} for r in self._res.values()],
            }

    # ------------------------------------------------------------- admission
    def _deny(self, reason: str, retry: Optional[float]) -> AdmissionDecision:
        self.stats["denied"] += 1
        return AdmissionDecision(admitted=False, reason=reason, retry_after_s=retry)

    def admit(self, request: ResourceRequest) -> AdmissionDecision:
        if request.memory_bytes < 0 or request.cpu_cores < 0:
            raise ValidationError("ResourceRequest memory_bytes and cpu_cores must be >= 0",
                                  details={"memory_bytes": request.memory_bytes,
                                           "cpu_cores": request.cpu_cores})
        b = self.budget
        snap = self._snapshot()
        with self._lock:
            if b.pause_on_battery and snap is not None and snap.on_battery:
                return self._deny("paused: running on battery (pause_on_battery)", RETRY_BATTERY_S)
            level = pressure_level(snap, int(b.min_free_memory_bytes))
            if level == CRITICAL:
                return self._deny("critical memory pressure: " + memory_shortage(
                    snap, sum(r.request.memory_bytes for r in self._res.values()), request.memory_bytes, int(b.min_free_memory_bytes)),
                    RETRY_PRESSURE_S)
            res = list(self._res.values())
            if any(r.request.exclusive for r in res):
                return self._deny("an exclusive job is running", RETRY_BUSY_S)
            if request.exclusive and res:
                return self._deny("exclusive request waits for %d running job(s)" % len(res), RETRY_BUSY_S)
            if len(res) + 1 > b.max_concurrency:
                return self._deny("concurrency limit %d reached" % b.max_concurrency, RETRY_BUSY_S)

            adjustments: Dict[str, Any] = {}
            degraded = False
            reasons = []
            if b.max_cpu_cores is not None:
                cpu_reserved = sum(r.request.cpu_cores for r in res)
                if cpu_reserved + request.cpu_cores > b.max_cpu_cores + 1e-9:
                    if res:
                        return self._deny("cpu budget: %.2f reserved + %.2f requested > %.2f cores"
                                          % (cpu_reserved, request.cpu_cores, b.max_cpu_cores), RETRY_BUSY_S)
                    degraded = True
                    adjustments["num_threads"] = self.recommended_threads()
                    reasons.append("cpu request clamped to %.2f cores" % b.max_cpu_cores)

            tag_limits = {"browser": b.max_browser_instances, "model": b.max_loaded_models}
            if request.tag in tag_limits:
                used = sum(1 for r in res if r.request.tag == request.tag)
                if used + 1 > tag_limits[request.tag]:
                    return self._deny("%s limit %d reached" % (request.tag, tag_limits[request.tag]),
                                      RETRY_BUSY_S)

            mem_reserved = sum(r.request.memory_bytes for r in res)
            if b.max_memory_bytes is not None:
                if request.memory_bytes > b.max_memory_bytes:
                    return self._deny("request of %d bytes exceeds max_memory_bytes %d"
                                      % (request.memory_bytes, b.max_memory_bytes), None)
                if mem_reserved + request.memory_bytes > b.max_memory_bytes:
                    return self._deny("memory budget: %d reserved + %d requested > %d"
                                      % (mem_reserved, request.memory_bytes, b.max_memory_bytes), RETRY_BUSY_S)
            if snap is not None and snap.mem_total:
                headroom = snap.mem_available - mem_reserved - request.memory_bytes
                if headroom < b.min_free_memory_bytes:
                    retry = RETRY_BUSY_S if res else RETRY_PRESSURE_S
                    return self._deny("insufficient free memory: " + memory_shortage(
                        snap, mem_reserved, request.memory_bytes, int(b.min_free_memory_bytes)), retry)
            if level == ELEVATED:
                # Degrade by deferral, never by changing thread counts (changing Ollama's
                # num_thread restarts its runner: 1.4-2.3 s cold load measured by A3).
                if res:
                    return self._deny("elevated memory pressure: deferring until %d running job(s) "
                                      "finish" % len(res), RETRY_BUSY_S)
                degraded = True
                adjustments["pressure"] = ELEVATED
                adjustments["max_parallel"] = 1
                reasons.append("elevated memory pressure: running alone")

            ticket = "adm-" + uuid.uuid4().hex[:16]
            self._res[ticket] = _Reservation(ticket, request, self._clock(), degraded)
            self.stats["admitted"] += 1
            if degraded:
                self.stats["degraded"] += 1
            return AdmissionDecision(admitted=True, reason="; ".join(reasons) or "ok", ticket=ticket,
                                     degraded=degraded, adjustments=adjustments)

    def release(self, ticket: str) -> None:
        """Idempotent; unknown tickets are ignored."""
        with self._lock:
            if self._res.pop(ticket, None) is not None:
                self.stats["released"] += 1
