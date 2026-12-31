"""GRPO data export (no training in FORGE core).

GRPO (Group Relative Policy Optimization, Shao et al. 2024, DeepSeekMath) samples a *group*
of G completions for the same prompt, scores them, and uses the group-normalised reward
``A_i = (r_i - mean(r)) / (std(r) + eps)`` as each completion's advantage — no value model.

FORGE already produces exactly such groups (best-of-N / bandit runs), so this module only
*exports* them. Training, if ever approved, happens outside FORGE core
(see docs/research/GRPO_FEASIBILITY.md).

JSONL row format (one row per group = same run, same prompt text, same model)::

    {"prompt": str, "completions": [str, ...], "rewards": [float, ...],
     "advantages": [float, ...], "task_id": str, "model": str,
     "meta": {"format": "forge-grpo/1", "run_id", "strategy", "candidate_ids", "seeds",
              "temperatures", "components", "group_size", "std_ddof", "eps"}}

Relation to TRL ``GRPOTrainer``: TRL trains *online* — it needs a dataset with a ``prompt``
column and computes rewards itself through reward functions (extra dataset columns are passed
to reward functions as keyword arguments). This file is therefore usable (a) directly as a
TRL prompt dataset (``prompt`` column), with ``task_id`` available to a reward function that
calls back into FORGE's evaluator, and (b) as an offline, pre-scored group dataset for
analysis or offline/reward-model methods. It is not a drop-in replacement for online sampling.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any, Dict, Iterable, List, Sequence, Tuple

from forge.contracts.errors import ValidationError
from forge.contracts.types import Candidate, PipelineRun, StageStatus

from ._base import reward_of

FORMAT = "forge-grpo/1"


def group_advantages(rewards: Sequence[float], eps: float = 1e-6, *, ddof: int = 0) -> List[float]:
    """Group-relative advantages ``(r - mean) / (std + eps)``.

    ``ddof=0`` uses the population std (as in the DeepSeekMath formula); pass ``ddof=1`` for the
    sample std (what ``torch.Tensor.std`` — and hence TRL — uses by default). A group whose rewards
    are all equal (zero variance) gets all-zero advantages, as does a group of size 1 (or 1 with
    ddof=1). Raises ``ValidationError`` for non-finite rewards or negative ``eps``.
    """
    rs = [float(r) for r in rewards]
    if any(not math.isfinite(r) for r in rs):
        raise ValidationError("rewards must be finite", details={"rewards": [repr(r) for r in rs]})
    if not (eps >= 0 and math.isfinite(eps)):
        raise ValidationError("eps must be a finite number >= 0")
    if ddof not in (0, 1):
        raise ValidationError("ddof must be 0 or 1")
    n = len(rs)
    if n == 0:
        return []
    mean = math.fsum(rs) / n
    if n - ddof <= 0 or max(rs) - min(rs) == 0.0:
        return [0.0] * n
    var = math.fsum((r - mean) ** 2 for r in rs) / (n - ddof)
    std = math.sqrt(var)
    denom = std + eps
    if denom == 0.0:
        return [0.0] * n
    return [(r - mean) / denom for r in rs]


def _completion(c: Candidate) -> str:
    return c.raw_output or c.code or ""


def _usable(c: Candidate) -> bool:
    """Exclude candidates whose generator call itself failed (no model completion to learn from)."""
    if not _completion(c):
        return False
    return not any(s.name == "generate" and s.status == StageStatus.FAILED for s in c.stages)


def _groups(run: PipelineRun, min_group_size: int) -> Iterable[Tuple[str, str, List[Candidate]]]:
    buckets: Dict[Tuple[str, str], List[Candidate]] = {}
    for c in run.candidates:
        if not _usable(c):
            continue
        prompt = c.prompt or run.task.prompt
        buckets.setdefault((prompt, c.model or ""), []).append(c)
    for (prompt, model), cands in buckets.items():  # dict preserves first-seen order
        if len(cands) >= min_group_size:
            yield prompt, model, cands


def grpo_rows(runs: Sequence[PipelineRun], *, min_group_size: int = 2, eps: float = 1e-6,
              ddof: int = 0) -> List[Dict[str, Any]]:
    """Build export rows (see module docstring) without writing them."""
    if min_group_size < 1:
        raise ValidationError("min_group_size must be >= 1")
    rows: List[Dict[str, Any]] = []
    for run in runs:
        for prompt, model, cands in _groups(run, min_group_size):
            rewards = [reward_of(c) for c in cands]
            rows.append({
                "prompt": prompt,
                "completions": [_completion(c) for c in cands],
                "rewards": rewards,
                "advantages": group_advantages(rewards, eps, ddof=ddof),
                "task_id": run.task.id,
                "model": model,
                "meta": {"format": FORMAT, "run_id": run.id, "strategy": run.strategy,
                         "candidate_ids": [c.id for c in cands],
                         "seeds": [c.seed for c in cands],
                         "temperatures": [c.temperature for c in cands],
                         "components": [dict(c.evaluation.components) if c.evaluation else {}
                                        for c in cands],
                         "group_size": len(cands), "std_ddof": ddof, "eps": eps},
            })
    return rows


def export_grpo_dataset(runs: Sequence[PipelineRun], path: str, *, min_group_size: int = 2,
                        eps: float = 1e-6, ddof: int = 0) -> int:
    """Write GRPO groups from ``runs`` to JSONL at ``path`` (atomic replace). Returns rows written.

    Groups are candidates of one run sharing prompt text and model; candidates whose generation
    failed are skipped; groups smaller than ``min_group_size`` (default 2, the smallest group with
    a usable relative signal) are dropped.
    """
    rows = grpo_rows(runs, min_group_size=min_group_size, eps=eps, ddof=ddof)
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    with tmp.open("w", encoding="utf-8", errors="replace", newline="\n") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, allow_nan=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(p)
    return len(rows)
