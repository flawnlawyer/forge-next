"""forge.optimize — inference-time optimisation strategies and GRPO data export.

Registers REGISTRY "optimizer" factories ``single``, ``best_of_n``, ``refine``, ``bandit``
(signature ``f(config: ForgeConfig) -> Optimizer``). Standard library only; no training here.
"""
from __future__ import annotations

from typing import Any, Dict

from forge.contracts.errors import ConfigError
from forge.contracts.registry import REGISTRY

from .bandit import PromptBandit
from .feedback import FeedbackLog, build_feedback
from .grpo import export_grpo_dataset, group_advantages, grpo_rows
from .strategies import BestOfN, IterativeRefinement, SingleShot

__all__ = ["SingleShot", "BestOfN", "IterativeRefinement", "PromptBandit", "build_feedback",
           "FeedbackLog", "group_advantages", "export_grpo_dataset", "grpo_rows",
           "create_optimizer"]


def _budget(config: Any) -> int:
    try:
        return int(config.pipeline.budget)
    except (AttributeError, TypeError, ValueError):
        return 1


def _overrides(config: Any, name: str) -> Dict[str, Any]:
    """Optional per-strategy kwargs from ``config.extra["optimize"][name]``."""
    extra = getattr(config, "extra", None) or {}
    opt = extra.get("optimize", {}) if isinstance(extra, dict) else {}
    kw = opt.get(name, {}) if isinstance(opt, dict) else {}
    if not isinstance(kw, dict):
        raise ConfigError("extra.optimize.%s must be a table" % name)
    return dict(kw)


def _build(cls, name: str, config: Any, defaults: Dict[str, Any]):
    kw = dict(defaults)
    kw.update(_overrides(config, name))
    try:
        return cls(**kw)
    except TypeError as exc:
        raise ConfigError("invalid options for optimizer %r: %s" % (name, exc)) from exc


def _single(config):
    return _build(SingleShot, "single", config, {})


def _best_of_n(config):
    b = _budget(config)
    return _build(BestOfN, "best_of_n", config, {"n_default": b if b > 1 else 4})


def _refine(config):
    b = _budget(config)
    return _build(IterativeRefinement, "refine", config, {"max_rounds": b - 1 if b > 1 else 3})


def _bandit(config):
    return _build(PromptBandit, "bandit", config, {})


_FACTORIES = {"single": _single, "best_of_n": _best_of_n, "refine": _refine, "bandit": _bandit}
for _name, _factory in _FACTORIES.items():
    REGISTRY.register("optimizer", _name, _factory, replace=True)


def create_optimizer(name: str, config: Any):
    """Convenience: ``REGISTRY.create("optimizer", name, config)``."""
    return REGISTRY.create("optimizer", name, config)
