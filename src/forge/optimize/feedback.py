"""Turn a scored candidate into short, actionable, deterministic feedback text.

The text is appended to the next prompt by the pipeline during iterative refinement.
Everything quoted from the candidate (page errors, check values, URLs) is untrusted model
output: it is truncated, stripped of control characters, and the whole result never exceeds
``max_chars``.
"""
from __future__ import annotations

import json
import re
import threading
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from forge.contracts.types import Candidate, GenerativeTask, StageStatus, now
from forge.sandbox import is_page_check

from ._base import reward_of

MAX_PAGE_ERRORS = 3
MAX_CHECKS = 5
MAX_URLS = 2
_ITEM_CHARS = 160
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def _clean(text: Any, limit: int = _ITEM_CHARS) -> str:
    """Single-line, control-free, truncated rendering of an untrusted value."""
    s = text if isinstance(text, str) else repr(text)
    s = _ANSI.sub("", s)
    s = "".join(" " if unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") else ch for ch in s)
    s = " ".join(s.split())
    if len(s) > limit:
        s = s[: max(0, limit - 3)] + "..."
    return s


def _strip_controls(text: str) -> str:
    """Remove control characters except newlines (used on the assembled text)."""
    text = _ANSI.sub("", text)
    return "".join(ch for ch in text if ch == "\n" or unicodedata.category(ch) not in ("Cc", "Cf"))


def _err_code(err: Optional[Mapping[str, Any]]) -> str:
    return str(err.get("code", "")) if isinstance(err, Mapping) else ""


def _err_msg(err: Optional[Mapping[str, Any]]) -> str:
    return _clean(err.get("message", "")) if isinstance(err, Mapping) else ""


def _issues(c: Candidate) -> List[str]:
    out: List[str] = []
    failed = {s.name: s for s in c.stages if s.status == StageStatus.FAILED}
    sb = c.sandbox

    gen = failed.get("generate")
    if gen is not None:
        out.append("The previous attempt produced no usable output (%s%s). Answer with one "
                   "complete JavaScript program." % (_err_code(gen.error) or "generation failed",
                                                     ": " + _err_msg(gen.error) if _err_msg(gen.error) else ""))
    ext = failed.get("extract")
    if ext is not None:
        msg = _err_msg(ext.error)
        out.append("No runnable JavaScript could be extracted%s. Reply with exactly one "
                   "```javascript code block containing the whole program, no external <script src>."
                   % (" (" + msg + ")" if msg else ""))

    timed_out = bool(sb and sb.timed_out) or _err_code(sb.error if sb else None) == "sandbox_timeout" \
        or any(_err_code(s.error) == "sandbox_timeout" for s in failed.values())
    if timed_out:
        out.append("Execution timed out: avoid infinite loops and long blocking work; draw once or "
                   "animate with requestAnimationFrame.")
    elif "sandbox" in failed and not (sb and sb.page_errors):
        err = failed["sandbox"].error
        code = _err_code(err)
        if code == "sandbox_violation":
            out.append("The code attempted a blocked capability (%s). Use only the canvas and plain "
                       "JavaScript." % (_err_msg(err) or "violation"))
        elif code or _err_msg(err):
            out.append("The sandbox run failed (%s%s)." % (code or "error",
                                                            ": " + _err_msg(err) if _err_msg(err) else ""))

    if sb is not None:
        if sb.page_errors:
            shown = [_clean(e) for e in sb.page_errors[:MAX_PAGE_ERRORS]]
            more = len(sb.page_errors) - len(shown)
            out.append("Fix these runtime errors: " + "; ".join(shown)
                       + (" (+%d more)" % more if more > 0 else ""))
        failed_checks = [ch for ch in sb.checks if not ch.passed or is_page_check(ch.expression)]
        for ch in failed_checks[:MAX_CHECKS]:
            if is_page_check(ch.expression):
                out.append("Check not counted: `%s` (page: checks never earn credit; ignore it)."
                           % _clean(ch.expression, 120))
                continue
            if ch.error:
                obs = "error: " + _clean(ch.error, 100)
            else:
                obs = "observed " + _clean(ch.value, 80)
            out.append("Check failed: `%s` (%s)." % (_clean(ch.expression, 120), obs))
        if len(failed_checks) > MAX_CHECKS:
            out.append("(%d more checks failed.)" % (len(failed_checks) - MAX_CHECKS))
        if sb.blocked_requests:
            urls = ", ".join(_clean(u, 80) for u in sb.blocked_requests[:MAX_URLS])
            out.append("There is no network access: do not fetch or load external resources "
                       "(images, fonts, scripts); draw everything in code. Blocked: %s." % urls)

    ev = c.evaluation
    if ev is not None:
        visual = ev.components.get("visual")
        if isinstance(visual, (int, float)) and visual < 1.0 and not timed_out:
            detail = _visual_detail(ev.details.get("visual") if isinstance(ev.details, Mapping) else None)
            out.append("Visual check scored %.2f/1.00%s." % (
                float(visual), ": " + detail if detail else
                " (e.g. blank canvas, too few colours, or expected colours missing)"))
    return out


def _visual_detail(v: Any) -> str:
    if isinstance(v, str):
        return _clean(v, 200)
    if isinstance(v, Mapping):
        for key in ("failures", "reasons", "failed"):
            if isinstance(v.get(key), (list, tuple)) and v[key]:
                return "; ".join(_clean(x, 80) for x in list(v[key])[:3])
        if "reason" in v:
            return _clean(v["reason"], 200)
    if isinstance(v, (list, tuple)) and v:
        return "; ".join(_clean(x, 80) for x in list(v)[:3])
    return ""


def build_feedback(candidate: Candidate, *, max_chars: int = 1200) -> str:
    """Deterministic feedback for ``candidate``; ``""`` if nothing is wrong or ``max_chars <= 0``.

    Order: generation/extraction failure, timeout, sandbox failure, page errors, failed checks
    (expression + observed value), blocked network requests, visual score, then — only if
    nothing specific was found and the reward is below 1 — the weakest reward components.
    """
    if max_chars <= 0:
        return ""
    issues = _issues(candidate)
    r = reward_of(candidate)
    if not issues and r < 1.0 and candidate.evaluation is not None:
        weak = sorted((v, k) for k, v in candidate.evaluation.components.items()
                      if isinstance(v, (int, float)) and v < 1.0)
        if weak:
            issues.append("Weakest scores: " + ", ".join("%s %.2f" % (_clean(k, 30), v)
                                                         for v, k in weak[:3])
                          + ". Improve these while keeping what already works.")
    if not issues:
        return ""
    lines = ["The previous attempt scored %.2f/1.00. Fix the following and return the full "
             "corrected program:" % r]
    lines += ["- " + i for i in issues]
    text = _strip_controls("\n".join(lines))
    if len(text) > max_chars:
        cut = text[: max(0, max_chars - 3)]
        nl = cut.rfind("\n")
        if nl >= max_chars // 2:  # prefer cutting at a line boundary
            cut = cut[:nl]
        text = (cut + "...")[:max_chars]
    return text


class FeedbackLog:
    """Thread-safe log of (task, candidate, reward, components, feedback) rows; JSONL export.

    If ``path`` is given, each row is also appended to that file immediately.
    """

    def __init__(self, path: Optional[str] = None, *, max_feedback_chars: int = 1200) -> None:
        self._rows: List[Dict[str, Any]] = []
        self._lock = threading.Lock()
        self.path = path
        self.max_feedback_chars = max_feedback_chars

    def append(self, task: GenerativeTask, candidate: Candidate, reward: Optional[float] = None,
               components: Optional[Mapping[str, float]] = None) -> Dict[str, Any]:
        comps = dict(components if components is not None else
                     (candidate.evaluation.components if candidate.evaluation else {}))
        row = {"timestamp": now(), "task_id": task.id, "candidate_id": candidate.id,
               "parent_id": candidate.parent_id, "model": candidate.model, "seed": candidate.seed,
               "temperature": candidate.temperature,
               "reward": float(reward) if reward is not None else reward_of(candidate),
               "components": comps,
               "feedback": build_feedback(candidate, max_chars=self.max_feedback_chars)}
        line = json.dumps(row, sort_keys=True, ensure_ascii=False)
        with self._lock:
            self._rows.append(row)
            if self.path:
                p = Path(self.path)
                p.parent.mkdir(parents=True, exist_ok=True)
                with p.open("a", encoding="utf-8", errors="replace") as f:
                    f.write(line + "\n")
        return row

    def rows(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._rows]

    def __len__(self) -> int:
        with self._lock:
            return len(self._rows)

    def export_jsonl(self, path: str) -> int:
        rows = self.rows()
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("w", encoding="utf-8", errors="replace") as f:
            for r in rows:
                f.write(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n")
        return len(rows)
