"""PromptBandit: learn which prompt variant works best, across tasks, at inference time.

Arms are prompt variant names understood by the pipeline (``build_prompt(..., variant=)``).
Statistics live on the optimizer instance and persist across ``optimize`` calls; they can be
saved/restored as JSON via ``state_dict()`` / ``load_state_dict()`` (or ``save``/``load``).

Algorithms (rewards are in [0, 1]):

* ``"ucb1"`` (Auer et al. 2002): play each unplayed arm once (in declared order), then pick
  ``argmax mean_i + c * sqrt(ln N / n_i)``; ties -> earliest arm. Deterministic.
* ``"thompson"``: Beta(alpha, beta) per arm with *fractional* updates
  ``alpha += r, beta += 1 - r`` (Beta-Bernoulli posterior generalised to [0,1] rewards);
  sample from each posterior with a seeded ``random.Random`` and pick the max.
"""
from __future__ import annotations

import json
import math
import random
import threading
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from forge.contracts.errors import ValidationError
from forge.contracts.protocols import EventSink, Generator
from forge.contracts.types import GenerativeTask, PipelineRun

from ._base import CancelFn, GeneratorCancelled, RunContext, check_threshold, rebuild, resolve_cancel, reward_of

DEFAULT_VARIANTS = ("default", "concise", "stepwise")
ALGORITHMS = ("ucb1", "thompson")
STATE_VERSION = 1
# attributes that learning or load_state_dict() changes; fresh() starts them anew
_STATE = ("variants", "algorithm", "seed", "exploration", "_lock", "_rng", "_arms", "_total", "_pull_seed", "_current")


def _new_arm() -> Dict[str, float]:
    return {"pulls": 0, "reward_sum": 0.0, "reward_sq_sum": 0.0, "alpha": 1.0, "beta": 1.0}


class PromptBandit:
    name = "bandit"

    def __init__(self, variants: Optional[List[str]] = None, algorithm: str = "ucb1", seed: int = 0, *,
                 threshold: float = 0.99, exploration: float = math.sqrt(2.0),
                 temperature: Optional[float] = None, cancel: Optional[CancelFn] = None,
                 base_seed: Optional[int] = None) -> None:
        vs = list(variants) if variants else list(DEFAULT_VARIANTS)
        if len(set(vs)) != len(vs) or not all(isinstance(v, str) and v for v in vs):
            raise ValidationError("variants must be distinct non-empty strings", details={"variants": vs})
        if algorithm not in ALGORITHMS:
            raise ValidationError("unknown bandit algorithm %r" % algorithm,
                                  details={"algorithms": list(ALGORITHMS)})
        self.variants: List[str] = vs
        self.algorithm = algorithm
        self.seed = int(seed)             # arm choice (Thompson); not a model sampling seed
        # model sampling seed of pull i in one run is base_seed + i; None -> global pull counter
        self.base_seed = None if base_seed is None else int(base_seed)
        self.threshold = check_threshold(threshold)
        self.exploration = float(exploration)
        self.temperature = temperature
        self.cancel = cancel
        self._lock = threading.RLock()
        self._rng = random.Random(self.seed)
        self._arms: Dict[str, Dict[str, float]] = {v: _new_arm() for v in vs}
        self._total = 0
        self._pull_seed = 0   # global pull counter -> distinct generator seeds across tasks
        # what fresh() starts from; load_state_dict() and update() change the public attributes, not this
        self._initial = (tuple(vs), self.algorithm, self.seed, self.exploration)
        self._current = self._initial[1:]         # as last set by the constructor or load_state_dict()

    def fresh(self) -> "PromptBandit":
        """A new bandit as the constructor made this one: same settings, nothing learned or loaded."""
        with self._lock:
            if (self.algorithm, self.seed, self.exploration) != self._current:
                raise ValidationError("PromptBandit cannot be reconstructed: algorithm, seed or exploration was "
                                      "assigned after construction; pass it to the constructor")
            return rebuild(self, PromptBandit, _STATE, **self.settings(), cancel=self.cancel)

    def settings(self) -> Dict[str, Any]:
        """Constructor arguments that recreate this bandit untrained."""
        variants, algorithm, seed, exploration = self._initial
        return {"variants": list(variants), "algorithm": algorithm, "seed": seed, "exploration": exploration,
                "threshold": self.threshold, "temperature": self.temperature, "base_seed": self.base_seed}

    def effective_config(self, budget: Optional[int] = None) -> Dict[str, Any]:
        """What a run with ``budget`` uses, including what the bandit knows right now.

        ``initial_state`` and the (prompt variant, reward) pairs of the run's candidates, in order, determine
        every later arm statistic: replay them through ``update()``.
        """
        with self._lock:
            state = self.state_dict()
            rng = state.pop("rng_state")
            if self._rng.getstate() == random.Random(self.seed).getstate():
                rng = "as seeded by arm_choice_seed"
            return {"max_candidates": budget, "algorithm": self.algorithm, "arm_choice_seed": self.seed,
                    "exploration": self.exploration if self.algorithm == "ucb1" else None,
                    "threshold": self.threshold, "temperatures": [self.temperature], "learns": "after every candidate",
                    "initial_state": {"variants": state["variants"], "arms": state["arms"],
                                      "total_pulls": state["total_pulls"], "rng": rng}}

    # ------------------------------------------------------------- policy
    def select_arm(self) -> str:
        with self._lock:
            if self.algorithm == "ucb1":
                for v in self.variants:
                    if self._arms[v]["pulls"] == 0:
                        return v
                ln_n = math.log(max(1, self._total))
                best_v, best_s = self.variants[0], -math.inf
                for v in self.variants:
                    a = self._arms[v]
                    s = a["reward_sum"] / a["pulls"] + self.exploration * math.sqrt(ln_n / a["pulls"])
                    if s > best_s:
                        best_v, best_s = v, s
                return best_v
            best_v, best_s = self.variants[0], -math.inf
            for v in self.variants:
                a = self._arms[v]
                s = self._rng.betavariate(a["alpha"], a["beta"])
                if s > best_s:
                    best_v, best_s = v, s
            return best_v

    def update(self, variant: str, reward: float) -> None:
        r = min(1.0, max(0.0, float(reward))) if math.isfinite(float(reward)) else 0.0
        with self._lock:
            a = self._arms.setdefault(variant, _new_arm())
            if variant not in self.variants:
                self.variants.append(variant)
            a["pulls"] += 1
            a["reward_sum"] += r
            a["reward_sq_sum"] += r * r
            a["alpha"] += r
            a["beta"] += 1.0 - r
            self._total += 1

    def stats(self) -> Dict[str, Dict[str, float]]:
        """Per-arm summary: pulls, mean reward, posterior mean (Thompson)."""
        with self._lock:
            out = {}
            for v in self.variants:
                a = self._arms[v]
                out[v] = {"pulls": a["pulls"],
                          "mean": a["reward_sum"] / a["pulls"] if a["pulls"] else 0.0,
                          "posterior_mean": a["alpha"] / (a["alpha"] + a["beta"])}
            return out

    def best_arm(self) -> str:
        """Arm with the highest empirical mean among pulled arms (earliest on ties)."""
        s = self.stats()
        pulled = [v for v in self.variants if s[v]["pulls"] > 0]
        if not pulled:
            return self.variants[0]
        return max(pulled, key=lambda v: (s[v]["mean"], -self.variants.index(v)))

    # ----------------------------------------------------------- optimize
    def optimize(self, task: GenerativeTask, generator: Generator, *, budget: int, run_id: str,
                 sink: Optional[EventSink] = None, cancel: Optional[CancelFn] = None) -> PipelineRun:
        ctx = RunContext(self.name, task, generator, budget=budget, run_id=run_id, sink=sink,
                         cancel=resolve_cancel(self.cancel, cancel),
                         config={"algorithm": self.algorithm, "variants": list(self.variants),
                                 "threshold": self.threshold, "bandit_seed": self.seed, "base_seed": self.base_seed})
        variants_used: Dict[str, str] = {}
        try:
            for i in range(budget):
                if ctx.cancelled():
                    ctx.stopped_reason = "cancelled"
                    break
                arm = self.select_arm()
                with self._lock:
                    seed = self._pull_seed if self.base_seed is None else self.base_seed + i
                    self._pull_seed += 1
                cand = ctx.generate(seed=seed, temperature=self.temperature, prompt_variant=arm)
                variants_used[cand.id] = arm
                self.update(arm, reward_of(cand))
                if reward_of(ctx.best) >= self.threshold:
                    ctx.stopped_reason = "threshold"
                    break
        except GeneratorCancelled:
            ctx.stopped_reason = "cancelled"
        return ctx.finish({"prompt_variants": variants_used, "arm_stats": self.stats()})

    # -------------------------------------------------------- persistence
    def state_dict(self) -> Dict[str, Any]:
        with self._lock:
            version, internal, gauss = self._rng.getstate()
            return {"version": STATE_VERSION, "algorithm": self.algorithm, "seed": self.seed,
                    "exploration": self.exploration, "variants": list(self.variants),
                    "arms": {v: dict(a) for v, a in self._arms.items()},
                    "total_pulls": self._total, "pull_seed": self._pull_seed,
                    "rng_state": [version, list(internal), gauss]}

    def load_state_dict(self, state: Mapping[str, Any]) -> None:
        try:
            if int(state.get("version", -1)) != STATE_VERSION:
                raise ValueError("unsupported state version %r" % state.get("version"))
            algorithm = state["algorithm"]
            if algorithm not in ALGORITHMS:
                raise ValueError("unknown algorithm %r" % algorithm)
            variants = [str(v) for v in state["variants"]]
            arms = {}
            for v in variants:
                a = state["arms"][v]
                arms[v] = {"pulls": int(a["pulls"]), "reward_sum": float(a["reward_sum"]),
                           "reward_sq_sum": float(a.get("reward_sq_sum", 0.0)),
                           "alpha": float(a["alpha"]), "beta": float(a["beta"])}
                if arms[v]["pulls"] < 0 or arms[v]["alpha"] <= 0 or arms[v]["beta"] <= 0:
                    raise ValueError("invalid arm stats for %r" % v)
            rng = random.Random()
            rs = state.get("rng_state")
            if rs is not None:
                rng.setstate((int(rs[0]), tuple(int(x) for x in rs[1]), rs[2]))
            else:
                rng.seed(int(state.get("seed", 0)))
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            raise ValidationError("invalid bandit state: %s" % exc) from exc
        with self._lock:
            self.algorithm = algorithm
            self.seed = int(state.get("seed", self.seed))
            self.exploration = float(state.get("exploration", self.exploration))
            # keep constructor arms that the saved state doesn't know about (fresh stats)
            extra = [v for v in self.variants if v not in arms]
            self.variants = variants + extra
            self._arms = dict(arms)
            for v in extra:
                self._arms[v] = _new_arm()
            self._total = int(state.get("total_pulls", sum(a["pulls"] for a in arms.values())))
            self._pull_seed = int(state.get("pull_seed", self._total))
            self._rng = rng
            self._current = (self.algorithm, self.seed, self.exploration)

    def save(self, path: str) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(self.state_dict(), sort_keys=True), encoding="utf-8")
        tmp.replace(p)

    def load(self, path: str) -> None:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValidationError("cannot read bandit state %s: %s" % (path, exc)) from exc
        if not isinstance(data, Mapping):
            raise ValidationError("bandit state must be a JSON object")
        self.load_state_dict(data)
