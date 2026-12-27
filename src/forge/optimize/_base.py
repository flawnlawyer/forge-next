"""Shared machinery for optimizers: safe generation, ranking, events, cancellation.

Private module. Behaviour that every strategy shares is defined once here so the
strategies differ only in *which* candidate they ask for next.
"""
from __future__ import annotations

import math
from typing import Any, Callable, Dict, List, Optional, Sequence

from forge.contracts.errors import ForgeError, JobCancelled, ValidationError
from forge.contracts.protocols import EventSink, Generator
from forge.contracts.types import (Candidate, EvalResult, Event, GenerativeTask, PipelineRun,
                                   StageRecord, StageStatus, new_id, now)

CancelFn = Callable[[], bool]

_MAX_ERR_MSG = 500


def reward_of(candidate: Optional[Candidate]) -> float:
    """Reward used for ranking: ``candidate.reward`` clamped to [0, 1]; NaN/None/inf -> 0."""
    if candidate is None:
        return 0.0
    try:
        r = float(candidate.reward)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(r):
        return 0.0
    return min(1.0, max(0.0, r))


def error_dict(exc: BaseException) -> Dict[str, Any]:
    if isinstance(exc, ForgeError):
        d = exc.to_dict()
        d["message"] = str(d.get("message", ""))[:_MAX_ERR_MSG]
        return d
    return {"code": "generator_exception", "message": ("%s: %s" % (type(exc).__name__, exc))[:_MAX_ERR_MSG],
            "retryable": False, "details": {}}


def failed_candidate(task: GenerativeTask, exc: BaseException, *, seed: Optional[int],
                     temperature: Optional[float], parent_id: Optional[str]) -> Candidate:
    """Candidate recorded when the generator itself raised: reward 0, one failed stage."""
    err = error_dict(exc)
    return Candidate(
        id=new_id("cand-"), task_id=task.id, prompt="", seed=seed, temperature=temperature,
        parent_id=parent_id,
        evaluation=EvalResult(score=0.0, passed=False, components={},
                              details={"error": err}, evaluator="forge.optimize"),
        stages=[StageRecord(name="generate", status=StageStatus.FAILED, error=err)],
    )


class GeneratorCancelled(Exception):
    """Internal signal: the generator raised JobCancelled; stop the strategy loop."""


class RunContext:
    """Per-``optimize`` call state: the run being built, events, cancellation, best tracking."""

    def __init__(self, strategy: str, task: GenerativeTask, generator: Generator, *, budget: int,
                 run_id: str, sink: Optional[EventSink], cancel: Optional[CancelFn],
                 config: Dict[str, Any]) -> None:
        if not isinstance(budget, int) or isinstance(budget, bool) or budget < 1:
            raise ValidationError("budget must be an integer >= 1", details={"budget": repr(budget)})
        if not run_id:
            raise ValidationError("run_id must be a non-empty string")
        self.strategy = strategy
        self.task = task
        self.generator = generator
        self.budget = budget
        self.sink = sink
        self.cancel = cancel
        self.stopped_reason = "budget"
        self.best: Optional[Candidate] = None
        self.trace: List[Dict[str, Any]] = []
        cfg = dict(config)
        cfg.update({"strategy": strategy, "budget": budget})
        self.run = PipelineRun(id=run_id, task=task, strategy=strategy, config=cfg)

    # -------------------------------------------------------------- control
    def cancelled(self) -> bool:
        if self.cancel is None:
            return False
        try:
            return bool(self.cancel())
        except Exception:  # a broken cancel callback must not kill the run
            return False

    def remaining(self) -> int:
        return self.budget - len(self.run.candidates)

    # ----------------------------------------------------------- generation
    def generate(self, *, seed: Optional[int] = None, temperature: Optional[float] = None,
                 feedback: Optional[str] = None, prompt_variant: Optional[str] = None,
                 parent_id: Optional[str] = None) -> Candidate:
        """Call the generator once; never raises except GeneratorCancelled.

        Any other exception (including a non-Candidate return) becomes a reward-0 candidate
        whose ``evaluation.details["error"]`` and failed ``generate`` stage carry the error.
        """
        try:
            cand = self.generator.generate_candidate(
                self.task, seed=seed, temperature=temperature, feedback=feedback or None,
                prompt_variant=prompt_variant, parent_id=parent_id)
            if not isinstance(cand, Candidate):
                raise TypeError("generator returned %s, expected Candidate" % type(cand).__name__)
        except JobCancelled as exc:
            raise GeneratorCancelled() from exc
        except Exception as exc:
            cand = failed_candidate(self.task, exc, seed=seed, temperature=temperature,
                                    parent_id=parent_id)
        if cand.parent_id is None and parent_id is not None:
            cand.parent_id = parent_id
        self._record(cand, seed=seed, temperature=temperature, feedback=feedback,
                     prompt_variant=prompt_variant, parent_id=parent_id)
        return cand

    def _record(self, cand: Candidate, *, seed, temperature, feedback, prompt_variant, parent_id) -> None:
        self.run.candidates.append(cand)
        improved = self.best is None or reward_of(cand) > reward_of(self.best)  # earlier wins ties
        if improved:
            self.best = cand
            self.run.best_id = cand.id
        entry = {"candidate_id": cand.id, "index": len(self.run.candidates) - 1, "seed": seed,
                 "temperature": temperature, "prompt_variant": prompt_variant,
                 "parent_id": parent_id, "feedback_chars": len(feedback or ""),
                 "reward": reward_of(cand)}
        self.trace.append(entry)
        data = dict(entry)
        data.update({"strategy": self.strategy, "task_id": self.task.id,
                     "best_id": self.run.best_id, "best_reward": reward_of(self.best),
                     "improved": improved})
        self.emit("optimize.candidate", data)

    # --------------------------------------------------------------- events
    def emit(self, kind: str, data: Dict[str, Any], level: str = "info") -> None:
        if self.sink is None:
            return
        try:
            self.sink.emit(Event(kind=kind, data=data, run_id=self.run.id, stage="optimize",
                                 level=level))
        except Exception:  # observability must never break optimisation
            pass

    # --------------------------------------------------------------- finish
    def finish(self, extra: Optional[Dict[str, Any]] = None) -> PipelineRun:
        self.run.config["stopped_reason"] = self.stopped_reason
        self.run.config["cancelled"] = self.stopped_reason == "cancelled"
        self.run.config["trace"] = self.trace
        if extra:
            self.run.config.update(extra)
        self.run.finished_at = now()
        self.emit("optimize.done", {
            "strategy": self.strategy, "task_id": self.task.id, "best_id": self.run.best_id,
            "best_reward": reward_of(self.best), "n_candidates": len(self.run.candidates),
            "budget": self.budget, "stopped_reason": self.stopped_reason})
        return self.run


def resolve_cancel(own: Optional[CancelFn], override: Optional[CancelFn]) -> Optional[CancelFn]:
    return override if override is not None else own


def rebuild(optimizer: Any, cls: type, state: Sequence[str] = (), **settings: Any) -> Any:
    """``cls(**settings)``, for ``fresh()``: refuses if that would lose anything set on ``optimizer``.

    ``state`` names the attributes that hold learning state, which a fresh optimizer must not inherit.
    """
    if type(optimizer) is not cls:
        raise ValidationError("%s must define its own fresh(): the one inherited from %s would build a %s"
                              % (type(optimizer).__name__, cls.__name__, cls.__name__))
    new = cls(**settings)
    have, got = vars(optimizer), vars(new)
    lost = sorted(k for k in set(have) | set(got) if k not in state
                  and (k not in have or k not in got or have[k] != got[k]))
    if lost:
        raise ValidationError("%s cannot be reconstructed: %s would not carry over; pass settings to the constructor"
                              % (cls.__name__, ", ".join(lost)), details={"attributes": lost})
    return new


def check_threshold(value: float, name: str = "threshold") -> float:
    v = float(value)
    if not math.isfinite(v):
        raise ValidationError("%s must be finite" % name)
    return v
