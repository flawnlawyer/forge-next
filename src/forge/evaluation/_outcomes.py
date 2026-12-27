"""How each benchmark trial ended, which trials count in the averages, and what leaving some out could hide.

* ``completed``: ran to its end. The result may still be wrong.
* ``failed``: no candidate, a recorded error, or a program that did not run cleanly.
* ``timed_out``: the scored candidate, or the whole trial, ended at a time limit.
* ``cancelled``: stopped from outside before the strategy was done, so its result is partial.

The first three are results and count in every average, normally with a low reward. A cancelled trial does not count,
but it stays in the record. Cancellation may not be random: slow or hard tasks run longer and are more likely to be
hit, and then leaving them out makes the averages look better. ``bounds`` shows how much that could matter.

Rows written before this policy have no ``outcome``. They are counted as they always were.
"""
from __future__ import annotations

from collections import Counter, OrderedDict
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

COMPLETED, FAILED, TIMED_OUT, CANCELLED = OUTCOMES = ("completed", "failed", "timed_out", "cancelled")
NOT_STARTED = "not_started"
POLICY = "left out of every average, kept in the record"
_TIMEOUT_CODES = {"model_timeout", "sandbox_timeout", "job_timeout"}


def outcome_of(metrics: Mapping[str, Any], *, has_candidate: bool, cut_short: bool) -> str:
    if cut_short:
        return CANCELLED
    error = metrics.get("error")
    if metrics.get("sandbox_timed_out") or (isinstance(error, Mapping) and error.get("code") in _TIMEOUT_CODES):
        return TIMED_OUT
    if error or not has_candidate or metrics.get("sandbox_ok") is False:
        return FAILED
    return COMPLETED


def counts_in_averages(row: Mapping[str, Any]) -> bool:
    return row["metrics"].get("outcome") != CANCELLED


def scored(rows: Iterable[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    return [r for r in rows if counts_in_averages(r)]


def count(rows: Sequence[Mapping[str, Any]], planned: int, interrupted: bool) -> Dict[str, int]:
    """Every planned trial is in exactly one of the counts. ``interrupted``: one was cancelled before it had a row."""
    n = Counter(r["metrics"]["outcome"] for r in rows)
    n[CANCELLED] += int(interrupted)
    out = OrderedDict((k, n[k]) for k in OUTCOMES)
    out[NOT_STARTED] = planned - sum(out.values())
    return out


def cancelled_trials(rows: Sequence[Mapping[str, Any]], interrupted: Optional[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """What was seen of each cancelled trial. The full observations are in its row, or in ``interrupted_trial``."""
    out = [{"task_id": r["task_id"], "repetition": r["repetition"], "candidates": r["metrics"]["candidates"],
            "wall_s": r["metrics"]["wall_s"], "partial_reward": r["metrics"]["reward"] if r["metrics"]["candidates"] else None,
            "recorded_in": "rows"} for r in rows if not counts_in_averages(r)]
    if interrupted:
        out.append({"task_id": interrupted["task_id"], "repetition": interrupted["repetition"], "candidates": 0,
                    "wall_s": interrupted.get("wall_s"), "partial_reward": None, "recorded_in": "summary.interrupted_trial"})
    return out


def pass_rate_bounds(rows: Sequence[Mapping[str, Any]], task_ids: Sequence[str], repetitions: int) -> List[float]:
    """Pass rate over all planned trials if every trial without a full result had failed, and if every one had passed.

    Arithmetic limits, not an estimate and not a confidence interval."""
    done, passed = Counter(), Counter()
    for r in scored(rows):
        done[r["task_id"]] += 1
        passed[r["task_id"]] += bool(r["metrics"]["passed"])
    n = len(task_ids) * repetitions
    low = sum(passed[t] for t in task_ids)
    return [low / n, (low + n - sum(done[t] for t in task_ids)) / n]
