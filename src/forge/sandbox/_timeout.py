"""The one rule for how long generated code may run: the task's timeout, capped by ``sandbox.timeout_s``."""
from __future__ import annotations

import math
from typing import Any, Dict

from forge.contracts.errors import ValidationError

MAX_TIMEOUT_S = 600.0


def check_timeout(value: Any, name: str = "timeout_s") -> float:
    """``value`` as float; ValidationError unless it is a number in (0, 600]."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
            or not 0 < value <= MAX_TIMEOUT_S:
        raise ValidationError("%s must be a number in (0, %g], got %r" % (name, MAX_TIMEOUT_S, value))
    return float(value)


def resolve_timeout(requested: Any, configured: Any) -> Dict[str, float]:
    """The three values, kept apart: what the task asked for, the global cap, and what applies."""
    want, cap = check_timeout(requested), check_timeout(configured, "sandbox.timeout_s")
    return {"requested_s": want, "configured_s": cap, "effective_s": min(want, cap)}
