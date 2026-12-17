"""Fake Generators for optimizer tests (no models, no browsers)."""
from __future__ import annotations

import random
from typing import Any, Callable, Dict, List, Optional

from forge.contracts.types import (Candidate, CheckResult, EvalResult, Event, GenerativeTask,
                                   SandboxResult, StageRecord, StageStatus)


def make_candidate(task_id: str, reward: float, *, cid: str, prompt: str = "P", seed=None,
                   temperature=None, parent_id=None, model: str = "fake-model",
                   raw_output: Optional[str] = None, sandbox: Optional[SandboxResult] = None,
                   stages: Optional[List[StageRecord]] = None,
                   components: Optional[Dict[str, float]] = None) -> Candidate:
    return Candidate(
        id=cid, task_id=task_id, prompt=prompt, model=model, seed=seed, temperature=temperature,
        raw_output=raw_output if raw_output is not None else "```js\n// %s\n```" % cid,
        code="// %s" % cid, parent_id=parent_id, sandbox=sandbox or SandboxResult(ok=True),
        evaluation=EvalResult(score=reward, passed=reward >= 0.5,
                              components=components if components is not None else
                              {"executed": 1.0, "checks": reward, "visual": reward},
                              evaluator="fake"),
        stages=stages or [])


class FakeGenerator:
    """Scripted generator: reward for call i is ``rewards[i]`` (or ``reward_fn(call)``).

    Records every call's kwargs. An item that is an Exception instance is raised instead.
    """

    def __init__(self, rewards=None, reward_fn: Optional[Callable[[Dict[str, Any]], Any]] = None,
                 on_call: Optional[Callable[[int], None]] = None) -> None:
        self.rewards = list(rewards or [])
        self.reward_fn = reward_fn
        self.on_call = on_call
        self.calls: List[Dict[str, Any]] = []

    def generate_candidate(self, task: GenerativeTask, *, seed=None, temperature=None, feedback=None,
                           prompt_variant=None, parent_id=None) -> Candidate:
        i = len(self.calls)
        call = {"seed": seed, "temperature": temperature, "feedback": feedback,
                "prompt_variant": prompt_variant, "parent_id": parent_id, "task_id": task.id}
        self.calls.append(call)
        if self.on_call:
            self.on_call(i)
        r = self.reward_fn(call) if self.reward_fn else self.rewards[i % len(self.rewards)]
        if isinstance(r, BaseException):
            raise r
        if isinstance(r, Candidate):
            return r
        return make_candidate(task.id, r, cid="c%d" % i, prompt="P|%s|%s" % (prompt_variant, feedback),
                              seed=seed, temperature=temperature, parent_id=parent_id)


class ListSink:
    def __init__(self) -> None:
        self.events: List[Event] = []

    def emit(self, event: Event) -> None:
        self.events.append(event)

    def kinds(self) -> List[str]:
        return [e.kind for e in self.events]


__all__ = ["FakeGenerator", "ListSink", "make_candidate", "CheckResult", "StageRecord", "StageStatus",
           "SandboxResult", "random"]
