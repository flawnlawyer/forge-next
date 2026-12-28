"""Seed verification: planned, delivered and recorded seeds of every candidate, compared and never repaired.

* planned: base seed of the trial + position of the model call, from the schedule made before the run.
* delivered: reported by the model provider from the request it sends (``forge.models.report_delivery``).
* recorded: the seed on the candidate that the result row describes.

A seed counts as verified only if all three are present and equal. Everything else has a status and a reason.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from collections import Counter
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from forge.models._delivery import ARRIVED, SENDING

from ._manifest import RequestRecorder, plain

log = logging.getLogger(__name__)

VERIFIED, UNVERIFIABLE, MISSING, MISMATCH = "verified", "unverifiable", "missing", "mismatch"
_WORST_LAST = (VERIFIED, UNVERIFIABLE, MISSING, MISMATCH)
MAX_PROBLEMS = 20


def _same(a: Any, b: Any) -> bool:
    return type(a) is int and type(b) is int and a == b       # True == 1 and 1.0 == 1 are not the same seed


def _verdict(planned: Optional[int], requested: Any, delivered: Sequence[Mapping[str, Any]], recorded: Any) -> Tuple[str, str]:
    if planned is None:
        return MISMATCH, "the plan has no seed for this model call: the strategy made more calls than its budget"
    facts = [("requested", requested)] + [("delivered", d["seed"]) for d in delivered] + [("recorded", recorded)]
    wrong = ["%s %r" % (k, v) for k, v in facts if v is not None and not _same(v, planned)]
    if wrong:
        return MISMATCH, "planned %d, but %s" % (planned, ", ".join(wrong))
    absent = sorted({k for k, v in facts if v is None})
    if absent:
        return MISSING, "no seed was %s" % " or ".join(absent)
    if not delivered:
        return UNVERIFIABLE, "no delivery was reported: the provider does not report seeds, or the call ended before it"
    states = [d["state"] for d in delivered]
    if SENDING in states:
        return UNVERIFIABLE, "the call was interrupted while the request was being sent"
    if not any(s in ARRIVED for s in states):
        return MISSING, "the request did not reach the model"
    return VERIFIED, ""


def _sandbox_seeds(cand: Any) -> Dict[str, Any]:
    """Seed given to the sandbox and seed the sandbox noted on its screenshot; None if there is none."""
    given = next((s.output["seed"] for s in getattr(cand, "stages", None) or []
                  if s.name == "sandbox" and isinstance(s.output, dict) and "seed" in s.output), None)
    shot = getattr(getattr(cand, "sandbox", None), "screenshot", None)
    return {"given": plain(given), "recorded": plain(shot.meta.get("seed")) if shot is not None else None}


def audit_trial(calls: RequestRecorder, base: int, width: int, candidates: Optional[Sequence[Any]],
                cancelled: bool = False) -> Dict[str, Any]:
    """Compare the seeds of one trial. ``candidates`` is what the strategy returned, None if it returned nothing;
    ``cancelled`` is true if it said that it stopped early for a cancellation."""
    pool = list(candidates or [])

    def take(match: Any) -> Any:
        for i, c in enumerate(pool):
            if match(c):
                return pool.pop(i)
        return None
    # Returned candidates first: a call that raised must not claim the candidate of another call.
    found = [None if (got := call["candidate"]) is None else
             take(lambda c: c is got) or take(lambda c: getattr(c, "id", None) == getattr(got, "id", got))
             for call in calls.calls]
    entries: List[Dict[str, Any]] = []
    for i, (entry, call) in enumerate(zip(calls.requests, calls.calls)):
        got = call["candidate"]
        if got is not None:
            cand = found[i]
            source = "result" if cand is not None else "returned candidate, not in the result"
            cand = cand if cand is not None else got
        else:           # the generator raised: strategies stand in a failed candidate, without a generation
            cand = take(lambda c: getattr(c, "generation", None) is None)
            source = "result" if cand is not None else "request, noted before the call"
        planned = base + i if i < width else None
        recorded = getattr(cand, "seed", None) if cand is not None else entry["seed"]
        delivered = [{"seed": plain(d.seed), "state": d.state} for d in call["delivered"]]
        status, reason = _verdict(planned, entry["seed"], delivered, recorded)
        entries.append({"index": i, "planned": planned, "requested": plain(entry["seed"]), "delivered": delivered,
                        "recorded": plain(recorded), "recorded_from": source, "status": status, "reason": reason,
                        "sandbox": _sandbox_seeds(cand)})
    problems = [{"index": e["index"], "status": e["status"], "reason": e["reason"]} for e in entries if e["status"] != VERIFIED]
    if not entries:
        problems.append({"index": None, "status": MISSING, "reason": "the trial made no model call through the benchmark"})
    for d in calls.unplanned:
        problems.append({"index": None, "status": MISMATCH, "reason": "a model call outside the benchmark's generator used seed %r" % (d.seed,)})
    for c in pool:
        problems.append({"index": None, "status": MISMATCH, "reason": "candidate %s with seed %r belongs to no model call"
                         % (getattr(c, "id", "?"), getattr(c, "seed", None))})
    status = max([p["status"] for p in problems], key=_WORST_LAST.index) if problems else VERIFIED
    # Strategies answer a cancellation with a partial result, so the trial looks finished although it was not.
    cut_short = cancelled or any(r["outcome"] == "raised JobCancelled" for r in calls.requests)
    return {"status": status, "cut_short": cut_short, "candidates": entries, "problems": problems}


def pending() -> Dict[str, Any]:
    return {"status": "pending"}


def verification(audits: Sequence[Mapping[str, Any]], trials_planned: int, trials_completed: int) -> Dict[str, Any]:
    """Result for the whole run. ``status`` is ``verified`` only if every planned trial finished and was verified.

    ``audits`` has one entry per trial that started: ``task_id``, ``repetition`` and its ``seed_audit``."""
    counts, states, sandbox = Counter(), Counter(), Counter()
    problems: List[Dict[str, Any]] = []
    for a in audits:
        for e in a["seed_audit"]["candidates"]:
            counts[e["status"]] += 1
            states.update(d["state"] for d in e["delivered"])
            given, seen = e["sandbox"]["given"], e["sandbox"]["recorded"]
            sandbox["not_recorded" if seen is None or given is None else "same" if _same(given, seen) else "different"] += 1
        problems += [dict(p, task_id=a["task_id"], repetition=a["repetition"]) for p in a["seed_audit"]["problems"]]
    cut_short = sum(1 for a in audits if a["seed_audit"]["cut_short"])
    whole = trials_completed == trials_planned == len(audits) and not cut_short
    status = "not_verified" if problems else "verified" if whole else "incomplete"
    return {"status": status, "trials_planned": trials_planned, "trials_completed": trials_completed,
            "trials_cut_short": cut_short,
            "candidates": {k: counts[k] for k in _WORST_LAST}, "deliveries": dict(sorted(states.items())),
            "sandbox_seeds": {k: sandbox[k] for k in ("same", "different", "not_recorded")},
            "problem_count": len(problems), "problems": problems[:MAX_PROBLEMS]}


class Journal:
    """What happened so far, one JSON line each, written before it can be lost.

    It exists only while the results file is incomplete: a killed process leaves it behind, a saved run removes it.
    Lines are flushed to the operating system, so they survive the end of the process but maybe not a power cut."""

    def __init__(self, path: Optional[str], header: Mapping[str, Any]) -> None:
        self.path, self._lock, self._fh = path, threading.Lock(), None
        self.error: Optional[str] = None
        if path is None:
            return
        try:
            self._fh = open(path, "a", encoding="utf-8", newline="\n")
        except OSError as exc:
            self._broken(exc)
        self.write("start", **header)

    def _broken(self, exc: OSError) -> None:
        self.error = "%s: %s" % (type(exc).__name__, exc.strerror or exc)
        log.warning("the benchmark journal cannot be written (%s); a killed run would lose its partial records", self.error)

    def write(self, event: str, **data: Any) -> None:
        with self._lock:
            if self._fh is None or self.error:
                return
            try:
                self._fh.write(json.dumps({"event": event, **plain(data)}) + "\n")
                self._fh.flush()
            except OSError as exc:
                self._broken(exc)

    def close(self, *, remove: bool) -> None:
        with self._lock:
            fh, self._fh = self._fh, None
        if fh is None:
            return
        try:
            fh.close()
            if remove:
                os.unlink(self.path)
        except OSError as exc:
            log.warning("could not close or remove %s: %s", self.path, exc)
