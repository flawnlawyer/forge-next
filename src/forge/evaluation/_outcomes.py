"""How each benchmark trial ended, which trials count in the averages, and what leaving some out could hide.

* ``completed``: ran to its end. The result may still be wrong.
* ``failed``: no candidate, a recorded error, or a program that did not run cleanly.
* ``timed_out``: the scored candidate, or the whole trial, ended at a time limit.
* ``cancelled``: stopped from outside before the strategy was done, so its result is partial.
* ``infrastructure_failed``: at least one candidate was lost to FORGE's surroundings: browser, model server, admission,
  storage, or scoring code. The strategy did not get the attempts it asked for, so its result is not a measurement of it.

The first three are results and count in every average, normally with a low reward. The other two do not count, but stay
in the record. Neither may be random: slow or hard tasks run longer and are more likely to be hit, and then leaving them
out makes the averages look better. ``pass_rate_bounds`` shows how much that could matter.

One lost candidate is enough, whatever the others scored. Keeping only the trials that passed in spite of an outage would
select by result. A program that crashes, hangs, or uses up memory or time is a result, also when it takes the sandbox
worker with it: only what cannot be the program's doing counts as infrastructure (``infrastructure_error``).

Rows written before this policy have no ``outcome``. They are counted as they always were.
"""
from __future__ import annotations

from collections import Counter, OrderedDict
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from forge.models import _delivery

COMPLETED, FAILED, TIMED_OUT, CANCELLED, INFRASTRUCTURE_FAILED = OUTCOMES = (
    "completed", "failed", "timed_out", "cancelled", "infrastructure_failed")
NOT_RESULTS = (CANCELLED, INFRASTRUCTURE_FAILED)
NOT_STARTED = "not_started"
POLICY = "left out of every average, kept in the record"
_TIMEOUT_CODES = {"model_timeout", "sandbox_timeout", "job_timeout"}
# Raised only by FORGE's surroundings, wherever they occur. "resource_exhausted" is not here: a program can cause it.
_INFRASTRUCTURE_CODES = {"sandbox_unavailable", "model_unavailable", "model_error", "admission_denied", "limits_unavailable",
                         "storage_error", "artifact_error"}
_SCORING_CODES = {"internal_error", "evaluation_error"}          # in what an evaluator reports: the evaluator itself failed
_STAGES_OUTSIDE_PROGRAM = ("generate", "sandbox", "evaluate", "reward")


def _map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _scoring_errors(details: Any) -> List[Any]:
    """Errors of the evaluators themselves, and pictures they needed but could not read."""
    details = _map(details)
    found = [details[k] for k in ("screenshot_error", "reference_error") if details.get(k)]
    if _map(details.get("error")).get("code") in _SCORING_CODES:
        found.append(details["error"])
    members = details.get("members")
    for m in members if isinstance(members, list) else ():
        found += _scoring_errors(_map(m).get("details"))
    return found


def _is_infrastructure(error: Mapping[str, Any], stage: Optional[str] = None) -> bool:
    code, details = error.get("code"), _map(error.get("details"))
    if code in _INFRASTRUCTURE_CODES:
        return True
    if code in ("sandbox_error", "sandbox_timeout"):
        if details.get("program_started") is False:
            return True
        network = _map(details.get("network"))                   # isolation could not be confirmed after a clean run
        return bool(network) and details.get("program_failed") is False and not network.get("escaped")
    return code == "pipeline_error" and stage in _STAGES_OUTSIDE_PROGRAM


def infrastructure_error(task: Any, candidate: Any, error: Any = None, delivered: Sequence[Any] = ()) -> Optional[Dict[str, Any]]:
    """What the surroundings did to one candidate, None if nothing is known. ``error``: raised instead of a candidate.
    ``delivered``: how far its model requests got."""
    evaluation = getattr(candidate, "evaluation", None)
    details = _map(getattr(evaluation, "details", None))
    stage = details.get("failed_stage")
    error = _map(error if error is not None else details.get("error"))
    if _is_infrastructure(error, stage) or (error.get("code") == "model_timeout" and delivered
                                            and all(d.state == _delivery.FAILED for d in delivered)):
        return _short(error, stage)
    if candidate is None or stage is not None:
        return None
    problems = _scoring_errors(details)
    lost = _map(getattr(getattr(candidate, "sandbox", None), "dom_stats", None)).get("screenshot_error")
    if lost and getattr(task, "visual", None) is not None:       # set by the host, never by the page
        problems.append({"code": "artifact_error", "message": "the screenshot was not stored: %s" % lost})
    return _short(_map(problems[0]), "evaluate") if problems else None


def _short(error: Mapping[str, Any], stage: Optional[str]) -> Dict[str, Any]:
    return {"stage": stage, "code": str(error.get("code")), "message": str(error.get("message", ""))[:300]}


def infrastructure_failures(task: Any, calls: Any, error: Any) -> List[Dict[str, Any]]:
    """Every candidate of a trial that was lost, in call order. Read from the calls and not from the strategy's result,
    which may leave them out. ``error`` ended the whole trial."""
    out = []
    for i, call in enumerate(calls.calls):
        found = infrastructure_error(task, call["candidate"], call["error"], call["delivered"])
        if found:
            out.append(dict(found, candidate=i))
    if not out and error:
        found = infrastructure_error(task, None, error)
        out += [dict(found, candidate=None)] if found else []
    return out


def outage_in(row: Any) -> Optional[str]:
    """Error code of an infrastructure failure in a recorded row. Rows from before this policy show it only if it hit the
    scored candidate."""
    metrics = _map(_map(row).get("metrics"))
    noted = metrics.get("infrastructure_failures")
    if noted is not None:
        return str(_map(noted[0]).get("code")) if isinstance(noted, list) and noted else None
    code = _map(metrics.get("error")).get("code")
    return code if isinstance(code, str) and code in _INFRASTRUCTURE_CODES else None


def outcome_of(metrics: Mapping[str, Any], *, has_candidate: bool, cut_short: bool) -> str:
    if cut_short:
        return CANCELLED
    if metrics.get("infrastructure_failures"):
        return INFRASTRUCTURE_FAILED
    error = metrics.get("error")
    if metrics.get("sandbox_timed_out") or (isinstance(error, Mapping) and error.get("code") in _TIMEOUT_CODES):
        return TIMED_OUT
    if error or not has_candidate or metrics.get("sandbox_ok") is False:
        return FAILED
    return COMPLETED


def counts_in_averages(row: Mapping[str, Any]) -> bool:
    return row["metrics"].get("outcome") not in NOT_RESULTS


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
            "recorded_in": "rows"} for r in rows if r["metrics"].get("outcome") == CANCELLED]
    if interrupted:
        out.append({"task_id": interrupted["task_id"], "repetition": interrupted["repetition"], "candidates": 0,
                    "wall_s": interrupted.get("wall_s"), "partial_reward": None, "recorded_in": "summary.interrupted_trial"})
    return out


def lost_trials(rows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Trials hit by an infrastructure failure. The reward is what the row holds, not a result."""
    return [{"task_id": r["task_id"], "repetition": r["repetition"], "candidates": r["metrics"]["candidates"],
             "reward_not_counted": r["metrics"]["reward"], "failures": r["metrics"]["infrastructure_failures"]}
            for r in rows if r["metrics"].get("outcome") == INFRASTRUCTURE_FAILED]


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
