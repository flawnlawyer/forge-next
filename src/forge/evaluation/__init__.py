"""forge.evaluation: evaluators, rewards, benchmark suites, statistics, tracking (owner A5).

Registers on import (``forge.contracts.registry.REGISTRY``):
  * ``evaluator`` ``default``  -> ``f(config, *, artifacts)`` -> DefaultEvaluator
  * ``reward``    ``weighted`` -> ``f(config)`` -> WeightedReward
  * ``reward``    ``gated``    -> ``f(config)`` -> GatedReward

Factory configuration is read from ``config.extra`` (optional):
  ``reward_weights`` (dict component -> weight), ``reward_gate`` (component name, default
  "executed"). The default evaluator uses the reward named by ``config.pipeline.reward``.
"""
from __future__ import annotations

from typing import Any, Optional

from forge.contracts.errors import PluginError
from forge.contracts.registry import REGISTRY

from . import image, stats
from ._compare import check_results, compare_experiments, load_results
from .benchmark import render_markdown, run_suite, shared_seeds, trial_seed
from .evaluators import CompositeEvaluator, DefaultEvaluator
from .image import Image, decode_png, encode_png
from .rewards import DEFAULT_WEIGHTS, GatedReward, WeightedReward
from .tasks import BenchmarkSuite, list_suites, load_suite
from .tracking import ExperimentTracker, capture_environment, capture_hardware

__all__ = [
    "DefaultEvaluator", "CompositeEvaluator", "WeightedReward", "GatedReward", "DEFAULT_WEIGHTS",
    "BenchmarkSuite", "load_suite", "list_suites", "capture_environment", "capture_hardware",
    "ExperimentTracker", "run_suite", "trial_seed", "shared_seeds", "compare_experiments",
    "check_results", "load_results", "render_markdown", "Image", "decode_png", "encode_png", "stats", "image",
]


def _extra(config: Any) -> dict:
    extra = getattr(config, "extra", None)
    return extra if isinstance(extra, dict) else {}


def weighted_reward_factory(config: Any) -> WeightedReward:
    weights = _extra(config).get("reward_weights")
    return WeightedReward(dict(weights) if weights else None)


def gated_reward_factory(config: Any) -> GatedReward:
    gate = _extra(config).get("reward_gate", "executed")
    return GatedReward(gate=gate, inner=weighted_reward_factory(config))


def default_evaluator_factory(config: Any, *, artifacts: Optional[Any] = None) -> DefaultEvaluator:
    reward_name = getattr(getattr(config, "pipeline", None), "reward", "weighted") or "weighted"
    if reward_name == "gated":
        reward = gated_reward_factory(config)
    elif reward_name == "weighted":
        reward = weighted_reward_factory(config)
    else:
        reward = REGISTRY.create("reward", reward_name, config)
    return DefaultEvaluator(artifacts=artifacts, reward=reward)


def _register() -> None:
    for kind, name, factory in (("evaluator", "default", default_evaluator_factory),
                                ("reward", "weighted", weighted_reward_factory),
                                ("reward", "gated", gated_reward_factory)):
        try:
            REGISTRY.register(kind, name, factory)
        except PluginError:
            # Already registered by an earlier import of this package (e.g. reload in tests).
            pass


_register()
