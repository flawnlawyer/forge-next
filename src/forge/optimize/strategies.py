"""Inference-time optimisers: SingleShot, BestOfN, IterativeRefinement.

All implement ``forge.contracts.protocols.Optimizer``. Common behaviour (see ``_base``):

* ``budget`` is the hard cap on generator calls (must be an int >= 1).
* The best candidate is the one with the highest reward; ties keep the earlier candidate.
* A generator exception becomes a reward-0 candidate; the run is still returned.
  ``JobCancelled`` raised by the generator, or ``cancel()`` returning True (checked before
  every candidate), stops the loop; the partial run is returned with
  ``config["stopped_reason"] == "cancelled"``.
* Events ``optimize.candidate`` (one per candidate) and ``optimize.done`` go to ``sink``.
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Sequence, Tuple

from forge.contracts.errors import ValidationError
from forge.contracts.protocols import EventSink, Generator
from forge.contracts.types import GenerativeTask, PipelineRun

from ._base import (CancelFn, GeneratorCancelled, RunContext, check_threshold, rebuild, resolve_cancel,
                    reward_of)
from .feedback import build_feedback


class SingleShot:
    """One candidate, seed 0, generator-default temperature."""

    name = "single"

    def __init__(self, *, seed: int = 0, cancel: Optional[CancelFn] = None) -> None:
        self.seed = seed
        self.cancel = cancel

    def fresh(self) -> "SingleShot":
        """A new, independent optimizer with the same settings (a benchmark uses one of its own)."""
        return rebuild(self, SingleShot, **self.settings(), cancel=self.cancel)

    def settings(self) -> Dict[str, Any]:
        """Constructor arguments that recreate this optimizer. ``fresh()`` uses them, so none can be missing."""
        return {"seed": self.seed}

    def effective_config(self, budget: Optional[int] = None) -> Dict[str, Any]:
        """What a run with ``budget`` uses. Sampling seeds are left out: a benchmark assigns them per trial.
        ``temperatures[i]`` is for candidate ``i`` (the last repeats); None means the generator's default."""
        return {"max_candidates": 1, "temperatures": [None]}

    def optimize(self, task: GenerativeTask, generator: Generator, *, budget: Optional[int] = None,
                 run_id: str, sink: Optional[EventSink] = None,
                 cancel: Optional[CancelFn] = None) -> PipelineRun:
        # contract v1.1: budget=None means "optimizer default" (1 for single-shot)
        ctx = RunContext(self.name, task, generator, budget=1 if budget is None else budget,
                         run_id=run_id, sink=sink,
                         cancel=resolve_cancel(self.cancel, cancel), config={"seed": self.seed})
        try:
            if ctx.cancelled():
                ctx.stopped_reason = "cancelled"
            else:
                ctx.generate(seed=self.seed)
                ctx.stopped_reason = "done"
        except GeneratorCancelled:
            ctx.stopped_reason = "cancelled"
        return ctx.finish()


class BestOfN:
    """Sample up to ``budget`` candidates with distinct seeds; keep the best.

    Seeds are ``base_seed + i``. Temperature of sample ``i`` is ``temperatures[i]`` (the last
    entry repeats), so the first sample is near-greedy and later ones explore. Stops early once
    a candidate reaches ``threshold``. ``budget=None`` means ``n_default``.
    """

    name = "best_of_n"

    def __init__(self, n_default: int = 4, threshold: float = 0.99, *,
                 temperatures: Sequence[float] = (0.2, 0.6, 0.8), base_seed: int = 0,
                 cancel: Optional[CancelFn] = None) -> None:
        if int(n_default) < 1:
            raise ValidationError("n_default must be >= 1")
        if not temperatures:
            raise ValidationError("temperatures must be non-empty")
        self.n_default = int(n_default)
        self.threshold = check_threshold(threshold)
        self.temperatures: Tuple[float, ...] = tuple(float(t) for t in temperatures)
        self.base_seed = int(base_seed)
        self.cancel = cancel

    def fresh(self) -> "BestOfN":
        """A new, independent optimizer with the same settings."""
        return rebuild(self, BestOfN, **self.settings(), cancel=self.cancel)

    def settings(self) -> Dict[str, Any]:
        """Constructor arguments that recreate this optimizer."""
        return {"n_default": self.n_default, "threshold": self.threshold, "temperatures": self.temperatures,
                "base_seed": self.base_seed}

    def effective_config(self, budget: Optional[int] = None) -> Dict[str, Any]:
        """What a run with ``budget`` uses; see ``SingleShot.effective_config``."""
        n = self.n_default if budget is None else budget
        return {"max_candidates": n, "threshold": self.threshold, "temperatures": list(self.temperatures[:n])}

    def temperature_for(self, i: int) -> float:
        return self.temperatures[min(i, len(self.temperatures) - 1)]

    def optimize(self, task: GenerativeTask, generator: Generator, *, budget: Optional[int] = None,
                 run_id: str, sink: Optional[EventSink] = None,
                 cancel: Optional[CancelFn] = None) -> PipelineRun:
        n = self.n_default if budget is None else budget
        ctx = RunContext(self.name, task, generator, budget=n, run_id=run_id, sink=sink,
                         cancel=resolve_cancel(self.cancel, cancel),
                         config={"threshold": self.threshold, "temperatures": list(self.temperatures),
                                 "base_seed": self.base_seed})
        try:
            for i in range(n):
                if ctx.cancelled():
                    ctx.stopped_reason = "cancelled"
                    break
                ctx.generate(seed=self.base_seed + i, temperature=self.temperature_for(i))
                if reward_of(ctx.best) >= self.threshold:
                    ctx.stopped_reason = "threshold"
                    break
        except GeneratorCancelled:
            ctx.stopped_reason = "cancelled"
        return ctx.finish()


class IterativeRefinement:
    """generate -> build_feedback(best) -> regenerate with feedback and parent_id -> keep best.

    At most ``min(budget, 1 + max_rounds)`` candidates. Stops when the best reward reaches
    ``threshold``, the budget is spent, ``patience`` consecutive rounds bring no strict
    improvement, or the best candidate yields no feedback (nothing actionable to fix).
    Round ``k`` uses seed ``base_seed + k``.
    """

    name = "refine"

    def __init__(self, max_rounds: int = 3, threshold: float = 0.99, patience: int = 1, *,
                 temperature: Optional[float] = None, base_seed: int = 0,
                 feedback_chars: int = 1200, cancel: Optional[CancelFn] = None) -> None:
        if int(max_rounds) < 0:
            raise ValidationError("max_rounds must be >= 0")
        if int(patience) < 1:
            raise ValidationError("patience must be >= 1")
        self.max_rounds = int(max_rounds)
        self.threshold = check_threshold(threshold)
        self.patience = int(patience)
        self.temperature = temperature
        self.base_seed = int(base_seed)
        self.feedback_chars = int(feedback_chars)
        self.cancel = cancel

    def fresh(self) -> "IterativeRefinement":
        """A new, independent optimizer with the same settings."""
        return rebuild(self, IterativeRefinement, **self.settings(), cancel=self.cancel)

    def settings(self) -> Dict[str, Any]:
        """Constructor arguments that recreate this optimizer."""
        return {"max_rounds": self.max_rounds, "threshold": self.threshold, "patience": self.patience,
                "temperature": self.temperature, "base_seed": self.base_seed, "feedback_chars": self.feedback_chars}

    def effective_config(self, budget: Optional[int] = None) -> Dict[str, Any]:
        """What a run with ``budget`` uses; see ``SingleShot.effective_config``."""
        n = 1 + self.max_rounds if budget is None else min(budget, 1 + self.max_rounds)
        return {"max_candidates": n, "threshold": self.threshold, "patience": self.patience,
                "feedback_chars": self.feedback_chars, "temperatures": [self.temperature]}

    def optimize(self, task: GenerativeTask, generator: Generator, *, budget: Optional[int] = None,
                 run_id: str, sink: Optional[EventSink] = None,
                 cancel: Optional[CancelFn] = None) -> PipelineRun:
        n = (1 + self.max_rounds) if budget is None else budget
        ctx = RunContext(self.name, task, generator, budget=n, run_id=run_id, sink=sink,
                         cancel=resolve_cancel(self.cancel, cancel),
                         config={"threshold": self.threshold, "max_rounds": self.max_rounds,
                                 "patience": self.patience, "temperature": self.temperature,
                                 "base_seed": self.base_seed})
        limit = min(n, 1 + self.max_rounds)
        stale = 0
        try:
            for k in range(limit):
                if ctx.cancelled():
                    ctx.stopped_reason = "cancelled"
                    break
                if k == 0:
                    ctx.generate(seed=self.base_seed, temperature=self.temperature)
                else:
                    parent = ctx.best
                    fb = build_feedback(parent, max_chars=self.feedback_chars)
                    if not fb:
                        ctx.stopped_reason = "no_feedback"
                        break
                    before = reward_of(parent)
                    ctx.generate(seed=self.base_seed + k, temperature=self.temperature,
                                 feedback=fb, parent_id=parent.id)
                    if reward_of(ctx.best) > before:
                        stale = 0
                    else:
                        stale += 1
                if reward_of(ctx.best) >= self.threshold:
                    ctx.stopped_reason = "threshold"
                    break
                if stale >= self.patience:
                    ctx.stopped_reason = "plateau"
                    break
            else:
                ctx.stopped_reason = "budget" if limit == n else "max_rounds"
        except GeneratorCancelled:
            ctx.stopped_reason = "cancelled"
        return ctx.finish()
