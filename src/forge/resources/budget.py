"""Derive a conservative ``ResourceBudget`` from a ``HardwareProfile``.

Formulas (RAM = ``hw.mem_total``, P = physical cores, or logical//2 when unknown):

=========================  ===================================================================
field                      derived value
=========================  ===================================================================
min_free_memory_bytes      max(1 GiB, 10 % RAM)
max_memory_bytes           min(60 % RAM, RAM - min_free)   (None if RAM unknown)
max_cpu_cores              max(1, P - 1)                    (one core left for the OS/UI)
max_concurrency            clamp(P // 3, 1, 4); forced to 1 on tier "minimal"
max_browser_instances      1; 2 on tier "high"
max_loaded_models          1
pause_on_battery           False (explicit opt-in)
=========================  ===================================================================

Explicit values always win. ``ResourceBudget`` (contract v1) gives most fields non-None
defaults, so "explicit" is decided as follows:

* ``base is None``: every field is derived.
* ``base`` given and ``explicit`` is None: fields that are None in ``base`` are derived; all
  non-None fields of ``base`` are kept (they are treated as explicit).
* ``explicit`` given (an iterable of field names, e.g. the keys a user actually set in the
  config file): exactly those fields are kept from ``base``; all others are derived.
"""
from __future__ import annotations

import dataclasses
from typing import Iterable, Optional

from forge.contracts.errors import ValidationError
from forge.contracts.types import HardwareProfile, ResourceBudget

from .hardware import classify_tier

GiB = 1024 ** 3


def _clamp(v: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, v))


def hardware_budget(hw: HardwareProfile) -> ResourceBudget:
    """The fully derived budget for ``hw`` (no overrides)."""
    ram = int(hw.mem_total or 0)
    logical = max(1, int(hw.cpu_logical or 1))
    phys = int(hw.cpu_physical or 0) or max(1, logical // 2)
    tier = hw.tier if hw.tier in ("minimal", "low", "standard", "high") else classify_tier(hw)

    min_free = max(GiB, ram // 10)
    max_mem = None
    if ram > 0:
        max_mem = max(0, min(int(ram * 0.6), ram - min_free))
    concurrency = 1 if tier == "minimal" else _clamp(phys // 3, 1, 4)
    return ResourceBudget(
        max_memory_bytes=max_mem,
        min_free_memory_bytes=min_free,
        max_cpu_cores=float(max(1, phys - 1)),
        max_concurrency=concurrency,
        max_browser_instances=2 if tier == "high" else 1,
        max_loaded_models=1,
        pause_on_battery=False,
    )


def derive_budget(hw: HardwareProfile, base: Optional[ResourceBudget] = None, *,
                  explicit: Optional[Iterable[str]] = None) -> ResourceBudget:
    """Fill a budget from hardware; explicit ``base`` values always win (see module doc)."""
    derived = hardware_budget(hw)
    if base is None:
        return derived
    names = [f.name for f in dataclasses.fields(ResourceBudget)]
    if explicit is not None:
        keep = set(explicit)
        unknown = keep - set(names)
        if unknown:
            raise ValidationError("unknown ResourceBudget fields: %s" % sorted(unknown))
    else:
        keep = {n for n in names if getattr(base, n) is not None}
    values = {n: (getattr(base, n) if n in keep else getattr(derived, n)) for n in names}
    return ResourceBudget(**values)
