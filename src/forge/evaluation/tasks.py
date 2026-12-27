"""Benchmark suites: versioned, validated lists of :class:`GenerativeTask` + reference solutions.

Suite file format (JSON, ``format`` 1)::

    {
      "format": 1,
      "name": "canvas-basic",
      "version": "1.0.0",                       # semver; bump on ANY task/check change
      "description": "...",
      "defaults": {"width": 256, "height": 256, "timeout_s": 10.0},   # optional
      "tasks": [ {"id": ..., "prompt": ..., "category": ..., "checks": [...],
                  "visual": {...}, "width": ..., "height": ..., "timeout_s": ...,
                  "weight": ..., "reward_weights": {...}, "tags": [...]} ],
      "references": {"<task id>": "<hand-written JavaScript solution>"}
    }

The suite's ``sha256`` is computed over a canonical JSON serialisation (sorted keys, no
whitespace) so it does not depend on line endings or formatting of the file on disk.
Validation is strict: every problem is collected and reported in one ValidationError.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from importlib import resources
from typing import Any, Dict, List, Mapping, Optional, Sequence

from forge.contracts.errors import NotFound, ValidationError
from forge.contracts.types import GenerativeTask, VisualExpectation
from forge.sandbox import is_page_check

__all__ = ["BenchmarkSuite", "load_suite", "list_suites", "parse_suite", "suite_sha256",
           "SUITE_FORMAT"]

SUITE_FORMAT = 1
_SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-[0-9A-Za-z.-]+)?$")
_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
_TOP_KEYS = {"format", "name", "version", "description", "defaults", "tasks", "references"}
_TASK_KEYS = {"id", "prompt", "category", "checks", "visual", "width", "height", "timeout_s",
              "weight", "reward_weights", "tags"}
_VISUAL_KEYS = {"non_blank", "min_distinct_colors", "dominant_colors", "min_color_coverage",
                "reference_artifact", "max_reference_distance"}
_DEFAULT_KEYS = {"width", "height", "timeout_s", "category"}
MIN_SIZE, MAX_SIZE = 16, 4096
MAX_TASKS = 10_000
MAX_CHECK_CHARS = 4000
MAX_PROMPT_CHARS = 8000
MAX_REFERENCE_CHARS = 64 * 1024


@dataclass
class BenchmarkSuite:
    name: str
    version: str
    description: str
    tasks: List[GenerativeTask]
    references: Dict[str, str]
    sha256: str = ""               # of the canonical JSON content (see module doc)
    source: str = ""               # file path or "builtin:<name>"

    def task(self, task_id: str) -> GenerativeTask:
        for t in self.tasks:
            if t.id == task_id:
                return t
        raise NotFound("suite %s has no task %r" % (self.name, task_id))

    @property
    def task_ids(self) -> List[str]:
        return [t.id for t in self.tasks]


def check_unique_ids(tasks: Sequence[GenerativeTask]) -> None:
    """Refuse a task list in which an id occurs twice, even for equal tasks. Suites built in code skip ``parse_suite``.

    Seeds, rows and statistics are keyed by task id, so tasks with one id would get the same seeds and be averaged
    as one task. Ids are compared exactly as given: FORGE does not normalise them anywhere.
    """
    where: Dict[str, List[int]] = {}
    for i, t in enumerate(tasks):
        if isinstance(t.id, str):            # other types are refused when the seeds are planned
            where.setdefault(t.id, []).append(i)
    repeated = {k: v for k, v in where.items() if len(v) > 1}
    if repeated:
        shown = ["%r at %s" % (k, ", ".join("tasks[%d]" % i for i in v[:5]) + (", ..." if len(v) > 5 else ""))
                 for k, v in list(repeated.items())[:10]]
        if len(repeated) > 10:
            shown.append("and %d more" % (len(repeated) - 10))
        raise ValidationError("%d duplicate task id(s): %s. Every task in a suite needs its own id; to run a task "
                              "several times use repetitions" % (len(repeated), "; ".join(shown)),
                              details={"duplicate_task_ids": repeated})


def suite_sha256(data: Mapping[str, Any]) -> str:
    canon = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _builtin_dir():
    return resources.files("forge.evaluation").joinpath("suites")


def list_suites() -> List[str]:
    """Names of the built-in suites packaged with forge.evaluation."""
    names = []
    for entry in _builtin_dir().iterdir():
        if entry.name.endswith(".json"):
            names.append(entry.name[:-5])
    return sorted(names)


def load_suite(name_or_path: str) -> BenchmarkSuite:
    """Load a built-in suite by name, or a suite JSON file by path."""
    if not isinstance(name_or_path, str) or not name_or_path:
        raise ValidationError("suite name or path required")
    if name_or_path in list_suites():
        text = _builtin_dir().joinpath(name_or_path + ".json").read_text(encoding="utf-8")
        source = "builtin:" + name_or_path
    elif os.path.isfile(name_or_path):
        try:
            with open(name_or_path, "r", encoding="utf-8") as fh:
                text = fh.read(32 * 1024 * 1024)
        except OSError as exc:
            raise ValidationError("cannot read suite file: %s" % exc) from exc
        source = os.path.abspath(name_or_path)
    else:
        raise NotFound("no suite named %r" % name_or_path, details={"available": list_suites()})
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValidationError("suite %s is not valid JSON: %s" % (source, exc)) from exc
    suite = parse_suite(data)
    suite.source = source
    return suite


def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v


def parse_suite(data: Any) -> BenchmarkSuite:
    """Validate a decoded suite document and build a :class:`BenchmarkSuite`."""
    errs: List[str] = []
    if not isinstance(data, dict):
        raise ValidationError("suite must be a JSON object")
    extra = set(data) - _TOP_KEYS
    if extra:
        errs.append("unknown top-level keys: %s" % sorted(extra))
    if data.get("format", SUITE_FORMAT) != SUITE_FORMAT:
        errs.append("unsupported suite format %r (expected %d)" % (data.get("format"), SUITE_FORMAT))
    name = data.get("name")
    if not isinstance(name, str) or not _ID.match(name or ""):
        errs.append("name must match %s" % _ID.pattern)
    version = data.get("version")
    if not isinstance(version, str) or not _SEMVER.match(version):
        errs.append("version must be semver (MAJOR.MINOR.PATCH), got %r" % (version,))
    desc = data.get("description", "")
    if not isinstance(desc, str):
        errs.append("description must be a string")
    defaults = data.get("defaults", {}) or {}
    if not isinstance(defaults, dict) or set(defaults) - _DEFAULT_KEYS:
        errs.append("defaults must be an object with keys from %s" % sorted(_DEFAULT_KEYS))
        defaults = {}
    raw_tasks = data.get("tasks")
    tasks: List[GenerativeTask] = []
    if not isinstance(raw_tasks, list) or not raw_tasks:
        errs.append("tasks must be a non-empty list")
        raw_tasks = []
    if len(raw_tasks) > MAX_TASKS:
        errs.append("too many tasks (max %d)" % MAX_TASKS)
    seen = set()
    for i, rt in enumerate(raw_tasks):
        tid = rt.get("id") if isinstance(rt, dict) else None
        if isinstance(tid, str):
            if tid in seen:
                errs.append("duplicate task id %r" % tid)
            seen.add(tid)
        t = _parse_task(rt, i, defaults, errs)
        if t is not None:
            tasks.append(t)
    refs = data.get("references", {}) or {}
    if not isinstance(refs, dict):
        errs.append("references must be an object")
        refs = {}
    for k, v in refs.items():
        if k not in seen:
            errs.append("reference for unknown task %r" % k)
        if not isinstance(v, str) or not v.strip():
            errs.append("reference for %r must be non-empty JavaScript text" % k)
        elif len(v) > MAX_REFERENCE_CHARS:
            errs.append("reference for %r too long" % k)
    if errs:
        raise ValidationError("invalid benchmark suite: %d problem(s): %s"
                              % (len(errs), "; ".join(errs[:20])), details={"errors": errs})
    return BenchmarkSuite(name=name, version=version, description=desc, tasks=tasks,
                          references=dict(refs), sha256=suite_sha256(data))


def _parse_task(rt: Any, i: int, defaults: Mapping[str, Any],
                errs: List[str]) -> Optional[GenerativeTask]:
    where = "task[%d]" % i
    if not isinstance(rt, dict):
        errs.append("%s must be an object" % where)
        return None
    tid = rt.get("id")
    if not isinstance(tid, str) or not _ID.match(tid):
        errs.append("%s: id must match %s" % (where, _ID.pattern))
        return None
    where = "task %r" % tid
    n0 = len(errs)
    extra = set(rt) - _TASK_KEYS
    if extra:
        errs.append("%s: unknown keys %s" % (where, sorted(extra)))
    prompt = rt.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > MAX_PROMPT_CHARS:
        errs.append("%s: prompt must be a non-empty string <= %d chars" % (where, MAX_PROMPT_CHARS))
    category = rt.get("category", defaults.get("category", "general"))
    if not isinstance(category, str) or not category:
        errs.append("%s: category must be a non-empty string" % where)
    checks = rt.get("checks", [])
    if not isinstance(checks, list):
        errs.append("%s: checks must be a list of strings" % where)
        checks = []
    for j, c in enumerate(checks):
        if not isinstance(c, str) or not c.strip():
            errs.append("%s: check[%d] must be a non-empty string expression" % (where, j))
        elif len(c) > MAX_CHECK_CHARS:
            errs.append("%s: check[%d] too long" % (where, j))
        elif is_page_check(c):
            errs.append("%s: check[%d] uses 'page:', which the code under test can forge" % (where, j))
    if len(set(c for c in checks if isinstance(c, str))) != len(checks):
        errs.append("%s: duplicate checks" % where)
    width = rt.get("width", defaults.get("width", 512))
    height = rt.get("height", defaults.get("height", 512))
    for nm, v in (("width", width), ("height", height)):
        if not isinstance(v, int) or isinstance(v, bool) or not MIN_SIZE <= v <= MAX_SIZE:
            errs.append("%s: %s must be an integer in [%d, %d]" % (where, nm, MIN_SIZE, MAX_SIZE))
    timeout = rt.get("timeout_s", defaults.get("timeout_s", 10.0))
    if not _num(timeout) or not 0 < timeout <= 300:
        errs.append("%s: timeout_s must be in (0, 300]" % where)
    weight = rt.get("weight", 1.0)
    if not _num(weight) or weight <= 0:
        errs.append("%s: weight must be > 0" % where)
    rw = rt.get("reward_weights", {}) or {}
    if not isinstance(rw, dict) or any(not isinstance(k, str) or not _num(v) or v < 0
                                       for k, v in rw.items()):
        errs.append("%s: reward_weights must map component -> weight >= 0" % where)
        rw = {}
    tags = rt.get("tags", [])
    if not isinstance(tags, list) or any(not isinstance(x, str) for x in tags):
        errs.append("%s: tags must be a list of strings" % where)
        tags = []
    visual = _parse_visual(rt.get("visual"), where, errs)
    if len(errs) != n0:
        return None
    return GenerativeTask(id=tid, prompt=prompt, category=category, checks=list(checks),
                          visual=visual, width=width, height=height, timeout_s=float(timeout),
                          weight=float(weight), reward_weights={k: float(v) for k, v in rw.items()},
                          tags=list(tags))


def _parse_visual(v: Any, where: str, errs: List[str]) -> Optional[VisualExpectation]:
    if v is None:
        return None
    if not isinstance(v, dict):
        errs.append("%s: visual must be an object" % where)
        return None
    extra = set(v) - _VISUAL_KEYS
    if extra:
        errs.append("%s: visual has unknown keys %s" % (where, sorted(extra)))
    nb = v.get("non_blank", True)
    if not isinstance(nb, bool):
        errs.append("%s: visual.non_blank must be a boolean" % where)
    mdc = v.get("min_distinct_colors", 2)
    if not isinstance(mdc, int) or isinstance(mdc, bool) or not 0 <= mdc <= 4096:
        errs.append("%s: visual.min_distinct_colors must be an integer in [0, 4096]" % where)
    colors = v.get("dominant_colors", [])
    if not isinstance(colors, list) or any(not isinstance(c, str) or not _HEX.match(c)
                                           for c in colors):
        errs.append("%s: visual.dominant_colors must be '#rrggbb' strings" % where)
        colors = []
    cov = v.get("min_color_coverage", 0.01)
    if not _num(cov) or not 0 < cov <= 1:
        errs.append("%s: visual.min_color_coverage must be in (0, 1]" % where)
    ref = v.get("reference_artifact")
    if ref is not None and (not isinstance(ref, str) or not re.match(r"^[0-9a-f]{64}$", ref)):
        errs.append("%s: visual.reference_artifact must be a sha256 artifact id" % where)
    mrd = v.get("max_reference_distance")
    if mrd is not None and (not _num(mrd) or not 0 <= mrd <= 1):
        errs.append("%s: visual.max_reference_distance must be in [0, 1]" % where)
    try:
        return VisualExpectation(non_blank=nb, min_distinct_colors=mdc,
                                 dominant_colors=[c.lower() for c in colors],
                                 min_color_coverage=float(cov) if _num(cov) else 0.01,
                                 reference_artifact=ref, max_reference_distance=mrd)
    except Exception:  # pragma: no cover - defensive
        return None
