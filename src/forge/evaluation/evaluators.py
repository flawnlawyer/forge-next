"""Evaluators: score a candidate's sandbox outcome against its task.

Component definitions (all in [0, 1]) for :class:`DefaultEvaluator`:

``executed``
    1.0 if the sandbox reported ``ok`` with no page errors and no timeout. The browser sandbox reports not ``ok``
    for every exception that escapes the program, also one that the page marks as handled (:data:`EXECUTED_RULE`); 0.5 if ``ok`` but
    the page logged uncaught errors (partial execution); 0.0 if not ``ok``, timed out, or
    there is no sandbox result at all.
``checks``
    Fraction of the task's JS checks that passed. The denominator is
    ``max(len(task.checks), len(results))`` so checks the sandbox never reported count as
    failed. A task with no checks scores 1.0 (vacuously satisfied; ``details`` says so).
    ``page:`` checks run in the generated code's own realm, so they count as not passed and are
    listed under ``details["checks"]["not_authoritative"]``.
``visual``
    Mean of the sub-scores of ``task.visual`` evaluated on the screenshot artifact
    (non_blank, distinct colours, each dominant colour coverage, reference distance; each
    sub-score is partial credit in [0, 1]). No expectation -> 1.0 (vacuous). Expectation
    but no readable screenshot -> 0.0.
``safety``
    1.0 unless the sandbox blocked requests (-0.25 each, floored at 0) or reported a
    ``sandbox_violation`` error (0.0).
``efficiency``
    ``1 - duration / task.timeout_s`` clamped to [0, 1]; 0.0 if not executed.

``passed`` = executed == 1 and every check passed and every visual sub-check is fully met.
Evaluators never raise: an internal failure yields score 0 / passed False with the error in
``details``.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from forge.contracts.errors import EvaluationError, ForgeError
from forge.contracts.protocols import ArtifactStore, Evaluator, RewardFunction
from forge.contracts.types import (ArtifactRef, Candidate, EvalResult, GenerativeTask,
                                   SandboxResult, VisualExpectation)
from forge.sandbox import is_page_check

from . import image as _image
from ._manifest import describe
from .rewards import WeightedReward, clamp01

MAX_SCREENSHOT_BYTES = 32 * 1024 * 1024
COLOR_TOLERANCE = 24
# Recorded with every experiment. Records without it counted only exceptions the page had not marked as handled.
EXECUTED_RULE = ("the browser reported no uncaught exception, whether or not the page marked it as handled, "
                 "and the program opened no other window")

__all__ = ["DefaultEvaluator", "CompositeEvaluator", "visual_score"]


def _error_dict(exc: BaseException) -> Dict[str, Any]:
    if isinstance(exc, ForgeError):
        return exc.to_dict()
    return {"code": "internal_error", "message": "%s: %s" % (type(exc).__name__, exc)}


def visual_score(img: Optional[_image.Image], exp: VisualExpectation, *,
                 reference: Optional[_image.Image] = None,
                 tolerance: int = COLOR_TOLERANCE) -> Tuple[float, bool, Dict[str, Any]]:
    """Score ``img`` against a :class:`VisualExpectation` -> (score, satisfied, details)."""
    if img is None:
        return 0.0, False, {"error": "no screenshot"}
    subs: Dict[str, float] = {}
    info: Dict[str, Any] = {"width": img.width, "height": img.height}
    if exp.non_blank:
        blank = _image.is_blank(img)
        info["blank"] = blank
        subs["non_blank"] = 0.0 if blank else 1.0
    if exp.min_distinct_colors and exp.min_distinct_colors > 1:
        n = _image.distinct_colors(img, bits=4, min_fraction=0.0005)
        info["distinct_colors"] = n
        subs["distinct_colors"] = min(1.0, n / float(exp.min_distinct_colors))
    if exp.dominant_colors:
        cov = {}
        target = max(exp.min_color_coverage, 1e-9)
        for c in exp.dominant_colors:
            f = _image.color_coverage(img, c, tolerance)
            cov[c] = round(f, 6)
            subs["color:%s" % c.lower()] = min(1.0, f / target)
        info["color_coverage"] = cov
    if exp.reference_artifact or exp.max_reference_distance is not None:
        if reference is None:
            subs["reference"] = 0.0
            info["reference_error"] = "reference image unavailable"
        else:
            dist = _image.mean_abs_diff(reference, img)
            info["reference_distance"] = round(dist, 6)
            limit = exp.max_reference_distance if exp.max_reference_distance is not None else 0.1
            if dist <= limit:
                subs["reference"] = 1.0
            else:
                subs["reference"] = max(0.0, 1.0 - (dist - limit) / max(1e-9, 1.0 - limit))
    info["subscores"] = {k: round(v, 6) for k, v in subs.items()}
    if not subs:
        return 1.0, True, info
    score = math.fsum(subs.values()) / len(subs)
    satisfied = all(v >= 1.0 - 1e-9 for v in subs.values())
    return clamp01(score), satisfied, info


class DefaultEvaluator:
    """Deterministic evaluator over :class:`SandboxResult` + screenshot (see module doc)."""

    name = "default"

    def __init__(self, *, artifacts: Optional[ArtifactStore] = None,
                 reward: Optional[RewardFunction] = None) -> None:
        self.artifacts = artifacts
        self.reward: RewardFunction = reward if reward is not None else WeightedReward()

    def effective_config(self) -> Dict[str, Any]:
        """``reward`` here sets ``EvalResult.score``; ``GenerationPipeline`` then replaces it with its own reward."""
        return {"name": self.name, "executed": EXECUTED_RULE, "color_tolerance": COLOR_TOLERANCE, "max_screenshot_bytes": MAX_SCREENSHOT_BYTES,
                "png_decoder": "pillow" if _image._pil() is not None else "python",
                "pixel_math": "numpy" if _image._np() is not None else "python", "reward": describe(self.reward)}

    # ------------------------------------------------------------ public
    def evaluate(self, task: GenerativeTask, candidate: Candidate) -> EvalResult:
        try:
            return self._evaluate(task, candidate)
        except Exception as exc:  # never raise: score 0 with details
            return EvalResult(score=0.0, passed=False,
                              components={k: 0.0 for k in
                                          ("executed", "checks", "visual", "safety", "efficiency")},
                              details={"error": _error_dict(exc)}, evaluator=self.name)

    # ----------------------------------------------------------- private
    def _evaluate(self, task: GenerativeTask, candidate: Candidate) -> EvalResult:
        sb: Optional[SandboxResult] = candidate.sandbox
        details: Dict[str, Any] = {}
        comps: Dict[str, float] = {}

        executed = self._executed(sb, details)
        comps["executed"] = executed
        checks_score, checks_all = self._checks(task, sb, details)
        comps["checks"] = checks_score
        visual, visual_ok = self._visual(task, sb, details)
        comps["visual"] = visual
        comps["safety"] = self._safety(sb, details)
        comps["efficiency"] = self._efficiency(task, sb, executed)

        comps = {k: clamp01(v) for k, v in comps.items()}
        passed = executed >= 1.0 and checks_all and visual_ok
        try:
            score = clamp01(self.reward(task, comps))
        except Exception as exc:
            details["reward_error"] = _error_dict(exc)
            score = 0.0
        details["reward"] = getattr(self.reward, "name", type(self.reward).__name__)
        return EvalResult(score=score, passed=bool(passed), components=comps, details=details,
                          evaluator=self.name)

    @staticmethod
    def _executed(sb: Optional[SandboxResult], details: Dict[str, Any]) -> float:
        if sb is None:
            details["executed"] = "no sandbox result"
            return 0.0
        if sb.timed_out:
            details["executed"] = "timed out"
            return 0.0
        if not sb.ok:
            details["executed"] = "sandbox not ok"
            if sb.error:
                details["sandbox_error"] = sb.error
            return 0.0
        if sb.page_errors:
            details["executed"] = "ran with %d page error(s)" % len(sb.page_errors)
            details["page_errors"] = list(sb.page_errors[:5])
            return 0.5
        return 1.0

    @staticmethod
    def _checks(task: GenerativeTask, sb: Optional[SandboxResult],
                details: Dict[str, Any]) -> Tuple[float, bool]:
        results = list(sb.checks) if sb is not None else []
        expected = len(task.checks)
        if expected == 0 and not results:
            details["checks"] = "no checks defined (vacuously satisfied)"
            return 1.0, True
        total = max(expected, len(results))
        forgeable = [r.expression[:200] for r in results if is_page_check(r.expression)]
        passed = sum(1 for r in results if r.passed and not is_page_check(r.expression))
        failed = [r.expression[:200] for r in results if not r.passed or is_page_check(r.expression)]
        details["checks"] = {"passed": passed, "total": total, "failed": failed[:10],
                             "missing": max(0, expected - len(results))}
        if forgeable:
            details["checks"]["not_authoritative"] = forgeable[:10]
        return passed / total, passed == total

    def _visual(self, task: GenerativeTask, sb: Optional[SandboxResult],
                details: Dict[str, Any]) -> Tuple[float, bool]:
        exp = task.visual
        if exp is None:
            details["visual"] = "no visual expectation (vacuously satisfied)"
            return 1.0, True
        img = None
        if sb is not None and sb.screenshot is not None:
            try:
                img = _image.decode_png(self._read(sb.screenshot))
            except ForgeError as exc:
                details["screenshot_error"] = exc.to_dict()
        reference = None
        if exp.reference_artifact:
            try:
                reference = _image.decode_png(self._read_id(exp.reference_artifact))
            except ForgeError as exc:
                details["reference_error"] = exc.to_dict()
        score, ok, info = visual_score(img, exp, reference=reference)
        details["visual"] = info
        return score, ok

    def _read(self, ref: ArtifactRef) -> bytes:
        if self.artifacts is not None:
            try:
                return self._read_id(ref.id)
            except EvaluationError:
                if not ref.path:
                    raise
        if ref.path:
            try:
                with open(ref.path, "rb") as fh:
                    data = fh.read(MAX_SCREENSHOT_BYTES + 1)
            except OSError as exc:
                raise EvaluationError("cannot read screenshot: %s" % exc) from exc
            if len(data) > MAX_SCREENSHOT_BYTES:
                raise EvaluationError("screenshot too large")
            return data
        raise EvaluationError("screenshot not readable (no artifact store, no path)")

    def _read_id(self, artifact_id: str) -> bytes:
        if self.artifacts is None:
            raise EvaluationError("no artifact store configured to read %s" % artifact_id)
        try:
            data = self.artifacts.read_bytes(artifact_id)
        except ForgeError as exc:
            raise EvaluationError("artifact %s unreadable: %s" % (artifact_id, exc.message)) from exc
        except Exception as exc:
            raise EvaluationError("artifact %s unreadable: %r" % (artifact_id, exc)) from exc
        if len(data) > MAX_SCREENSHOT_BYTES:
            raise EvaluationError("artifact too large")
        return data

    @staticmethod
    def _safety(sb: Optional[SandboxResult], details: Dict[str, Any]) -> float:
        if sb is None:
            return 1.0
        score = 1.0
        if sb.blocked_requests:
            details["blocked_requests"] = list(sb.blocked_requests[:10])
            score = max(0.0, 1.0 - 0.25 * len(sb.blocked_requests))
        if sb.error and sb.error.get("code") == "sandbox_violation":
            details["violation"] = sb.error
            score = 0.0
        return score

    @staticmethod
    def _efficiency(task: GenerativeTask, sb: Optional[SandboxResult], executed: float) -> float:
        if sb is None or executed <= 0.0:
            return 0.0
        timeout = task.timeout_s if task.timeout_s and task.timeout_s > 0 else 10.0
        return clamp01(1.0 - max(0.0, sb.duration_s) / timeout)


class CompositeEvaluator:
    """Combine evaluators: components are weight-averaged per name, ``passed`` requires all
    members to pass, and ``score`` is the weighted mean of member scores (or ``reward`` over
    the merged components if a reward is given). Never raises."""

    name = "composite"

    def __init__(self, evaluators: Sequence[Union[Evaluator, Tuple[Evaluator, float]]], *,
                 reward: Optional[RewardFunction] = None) -> None:
        items: List[Tuple[Evaluator, float]] = []
        for e in evaluators:
            ev, w = (e if isinstance(e, tuple) else (e, 1.0))
            if not (isinstance(w, (int, float)) and w >= 0 and not math.isnan(w)):
                raise EvaluationError("composite weights must be >= 0")
            items.append((ev, float(w)))
        if not items:
            raise EvaluationError("CompositeEvaluator needs at least one evaluator")
        self.members = items
        self.reward = reward

    def effective_config(self) -> Dict[str, Any]:
        return {"name": self.name, "members": [{"weight": w, "evaluator": describe(e)} for e, w in self.members],
                "reward": describe(self.reward) if self.reward is not None else "weighted mean of member scores"}

    def evaluate(self, task: GenerativeTask, candidate: Candidate) -> EvalResult:
        results: List[Tuple[EvalResult, float, str]] = []
        for ev, w in self.members:
            nm = getattr(ev, "name", type(ev).__name__)
            try:
                r = ev.evaluate(task, candidate)
            except Exception as exc:
                r = EvalResult(score=0.0, passed=False, details={"error": _error_dict(exc)},
                               evaluator=nm)
            results.append((r, w, nm))
        wsum = math.fsum(w for _, w, _ in results)
        acc: Dict[str, List[Tuple[float, float]]] = {}
        for r, w, _ in results:
            for k, v in r.components.items():
                acc.setdefault(k, []).append((clamp01(v), w))
        comps = {}
        for k, pairs in acc.items():
            ws = math.fsum(w for _, w in pairs)
            comps[k] = math.fsum(v * w for v, w in pairs) / ws if ws > 0 else 0.0
        details: Dict[str, Any] = {"members": [{"evaluator": nm, "score": r.score,
                                                "passed": r.passed, "details": r.details}
                                               for r, _, nm in results]}
        if self.reward is not None:
            try:
                score = clamp01(self.reward(task, comps))
            except Exception as exc:
                details["reward_error"] = _error_dict(exc)
                score = 0.0
        else:
            score = (math.fsum(clamp01(r.score) * w for r, w, _ in results) / wsum
                     if wsum > 0 else 0.0)
        return EvalResult(score=clamp01(score), passed=all(r.passed for r, _, _ in results),
                          components=comps, details=details, evaluator=self.name)
