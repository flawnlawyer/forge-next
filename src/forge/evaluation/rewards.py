"""Reward functions: collapse evaluator components into one scalar in [0, 1]."""
from __future__ import annotations

import math
from typing import Dict, Mapping, Optional

from forge.contracts.errors import ValidationError
from forge.contracts.protocols import RewardFunction
from forge.contracts.types import GenerativeTask

from ._manifest import describe

COMPONENTS = ("executed", "checks", "visual", "safety", "efficiency")
DEFAULT_WEIGHTS: Dict[str, float] = {"executed": 0.25, "checks": 0.45, "visual": 0.2,
                                     "safety": 0.1, "efficiency": 0.0}

__all__ = ["WeightedReward", "GatedReward", "DEFAULT_WEIGHTS", "COMPONENTS", "clamp01"]


def clamp01(x: object) -> float:
    """Coerce to float in [0, 1]; NaN/None/non-numeric -> 0.0."""
    try:
        v = float(x)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(v):
        return 0.0
    return 0.0 if v < 0.0 else 1.0 if v > 1.0 else v


def _check_weights(weights: Mapping[str, float], where: str) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for k, w in weights.items():
        if not isinstance(k, str) or not k:
            raise ValidationError("%s: component names must be non-empty strings" % where)
        try:
            fw = float(w)
        except (TypeError, ValueError):
            raise ValidationError("%s: weight for %r is not a number" % (where, k)) from None
        if math.isnan(fw) or math.isinf(fw) or fw < 0:
            raise ValidationError("%s: weight for %r must be finite and >= 0" % (where, k),
                                  details={"weight": w})
        out[k] = fw
    return out


class WeightedReward:
    """Weighted mean of components, weights normalised to sum 1, result clamped to [0, 1].

    ``weights`` *replace* the defaults when given (unknown component names are allowed, for
    custom evaluators). A task's ``reward_weights`` override individual entries; invalid task
    overrides (negative/NaN) are ignored rather than raised, so a bad task cannot crash
    scoring. Missing components count as 0. If all weights are 0 the reward is 0.
    """

    name = "weighted"

    def __init__(self, weights: Optional[Dict[str, float]] = None) -> None:
        self.weights = _check_weights(DEFAULT_WEIGHTS if weights is None else weights, "weights")

    def effective_weights(self, task: Optional[GenerativeTask]) -> Dict[str, float]:
        w = dict(self.weights)
        overrides = getattr(task, "reward_weights", None) or {}
        for k, v in overrides.items():
            try:
                fv = float(v)
            except (TypeError, ValueError):
                continue
            if isinstance(k, str) and not math.isnan(fv) and not math.isinf(fv) and fv >= 0:
                w[k] = fv
        total = math.fsum(w.values())
        if total <= 0:
            return {k: 0.0 for k in w}
        return {k: v / total for k, v in w.items()}

    def __call__(self, task: GenerativeTask, components: Mapping[str, float]) -> float:
        w = self.effective_weights(task)
        return clamp01(math.fsum(wt * clamp01(components.get(k, 0.0)) for k, wt in w.items()))

    def settings(self) -> Dict[str, Dict[str, float]]:
        return {"weights": dict(self.weights)}

    def effective_config(self) -> Dict[str, object]:
        """Normalised weights, before any per-task override."""
        return {"name": self.name, "weights": self.effective_weights(None)}

    def __repr__(self) -> str:
        return "WeightedReward(%r)" % (self.weights,)


class GatedReward:
    """``inner`` reward, but 0 when the ``gate`` component is (numerically) zero.

    Typical use: no reward at all for code that never executed.
    """

    name = "gated"

    def __init__(self, gate: str = "executed", inner: Optional[RewardFunction] = None) -> None:
        if not isinstance(gate, str) or not gate:
            raise ValidationError("gate must be a component name")
        self.gate = gate
        self.inner: RewardFunction = inner if inner is not None else WeightedReward()

    def __call__(self, task: GenerativeTask, components: Mapping[str, float]) -> float:
        if clamp01(components.get(self.gate, 0.0)) < 1e-9:
            return 0.0
        return clamp01(self.inner(task, components))

    def effective_config(self) -> Dict[str, object]:
        return {"name": self.name, "gate": self.gate, "inner": describe(self.inner)}

    def __repr__(self) -> str:
        return "GatedReward(gate=%r, inner=%r)" % (self.gate, self.inner)
