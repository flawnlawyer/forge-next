"""forge.resources — hardware discovery, telemetry, budgets, admission control, process limits.

Public API (docs/INTERFACES.md §forge.resources). Standard library only; psutil is optional.
"""
from __future__ import annotations

from forge.contracts.errors import PluginError
from forge.contracts.registry import REGISTRY

from .budget import derive_budget, hardware_budget
from .governor import Governor, pressure_level
from .hardware import classify_tier, detect_hardware
from .limits import (JobObjectLimiter, LimitedProcess, PosixLimiter, SubprocessLimiter, default_limiter,
                     limits_supported, spawn_limited)
from .monitor import SystemMonitor, TelemetrySampler
from .selftest import limits_selftest

__all__ = [
    "detect_hardware", "classify_tier", "SystemMonitor", "TelemetrySampler", "derive_budget",
    "hardware_budget", "Governor", "pressure_level", "LimitedProcess", "spawn_limited",
    "default_limiter", "limits_supported", "SubprocessLimiter", "JobObjectLimiter", "PosixLimiter",
    "limits_selftest",
]


def _default_monitor(config=None):  # REGISTRY factory: f(config: ForgeConfig) -> ResourceMonitor
    return SystemMonitor()


try:
    REGISTRY.register("monitor", "default", _default_monitor)
except PluginError:  # already registered (e.g. module reloaded); keep the existing factory
    pass
