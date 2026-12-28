"""Benchmark runner, experiment comparison and Markdown reports.

Integrity rules implemented here (see BENCHMARKS.md):
  * every trial is recorded as a raw row, including failures (reward 0, error recorded);
  * the results file records hardware, OS, software versions, model config, dataset name +
    version + sha256, procedure text, repetitions, raw rows, summary and limitations;
  * runs with a scripted provider or fake sandbox are marked ``is_simulated`` prominently.
"""
from __future__ import annotations

import functools
import hashlib
import json
import logging
import math
import os
import re
import tempfile
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from forge.contracts.errors import ForgeError, JobCancelled, ValidationError
from forge.contracts.protocols import EventSink, Generator, Optimizer, Store
from forge.contracts.types import (Candidate, Event, ExperimentRecord, GenerativeTask,
                                   HardwareProfile, ModelInfo, PipelineRun, TrialRecord, new_id)

from forge.sandbox import check_timeout

from . import _outcomes, stats
from ._compare import _map, _rows, check_results, component_means, compare_experiments
from ._isolation import own_optimizer
from ._manifest import RequestRecorder, build_manifest, plain
from ._seeds import Journal, audit_trial, pending, verification
from .stats import BOOTSTRAP_RESAMPLES, BOOTSTRAP_SEED
from .tasks import BenchmarkSuite, check_unique_ids
from .tracking import ExperimentTracker, capture_environment, capture_hardware

log = logging.getLogger(__name__)

__all__ = ["run_suite", "trial_seed", "shared_seeds", "compare_experiments", "render_markdown", "RESULTS_SCHEMA",
           "summarize_trials"]

RESULTS_SCHEMA = "forge.benchmark.results/1"
SIMULATED_BANNER = ("SIMULATED RESULT: produced with a scripted model provider and/or fake "
                    "sandbox. These numbers do not measure any real model and must not be "
                    "reported as model performance.")
PASS_AT_K = (1, 3, 5, 10)


# ----------------------------------------------------------------- helpers
MISSING_NOT_RANDOM = ("Cancellation may not be random: slow or difficult tasks are more likely to be cut short, and leaving them "
                      "out can make performance look better than it is.")
OUTAGE_NOT_A_RESULT = ("An infrastructure failure (browser, model server, admission, storage or scoring code) says nothing about the "
                       "strategy. It may not be random either, so leaving the trial out can also change the averages.")


def _emit(sink: Optional[EventSink], kind: str, data: Mapping[str, Any]) -> None:
    if sink is None:
        return
    try:
        sink.emit(Event(kind=kind, data=dict(data), stage="benchmark"))
    except Exception:  # observability must never break a benchmark
        pass


def _err(exc: BaseException) -> Dict[str, Any]:
    if isinstance(exc, ForgeError):
        return exc.to_dict()
    return {"code": "internal_error", "message": "%s: %s" % (type(exc).__name__, exc)}


def _finite(v: Any) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _model_memory(generator: Any, metrics: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """GPU memory of the benchmark's model right after a trial. None: not applicable, the answers were scripted."""
    if metrics["provider"] == "scripted":
        return None
    provider = getattr(generator, "provider", None)
    ask = getattr(provider, "model_memory", None)
    if not callable(ask):
        return None if getattr(provider, "name", None) == "scripted" else {"gpu_bytes": None, "reason": "the provider does not report it"}
    try:
        return plain(ask(metrics["model"] or getattr(generator, "model", "")))
    except Exception as exc:             # a measurement beside the benchmark must not end it
        return {"gpu_bytes": None, "reason": "model_memory() failed with %s" % type(exc).__name__}


def _memory_summary(rows: Sequence[Mapping[str, Any]]) -> Tuple[Dict[str, Any], List[str]]:
    """Was the model on the CPU only? ``status`` is ``zero`` only if every trial says so. Second: limitations."""
    seen = [_map(r["metrics"]["model_memory"]) for r in rows if r["metrics"].get("model_memory") is not None]
    known = [m["gpu_bytes"] for m in seen if isinstance(m.get("gpu_bytes"), int)]
    used = sum(1 for v in known if v > 0)
    missing = [str(m.get("reason", "not reported")) for m in seen if not isinstance(m.get("gpu_bytes"), int)]
    status = "nonzero" if used else "unknown" if missing else "zero" if known else "not_applicable"
    limits = []
    if used:
        limits.append("The model used GPU memory, up to %d bytes, in %d of %d trials: this is not a CPU-only run." % (max(known), used, len(seen)))
    if missing:
        limits.append("GPU memory of the model is unknown for %d of %d trials (%s), so CPU-only use is not shown for them."
                      % (len(missing), len(seen), ", ".join(sorted(set(missing)))))
    return {"status": status, "max_gpu_bytes": max(known, default=None), "trials_measured": len(known),
            "trials_unknown": len(missing), "when": "asked once after each trial"}, limits


def _best_candidate(run: PipelineRun) -> Optional[Candidate]:
    best = run.best
    if best is None and run.candidates:
        best = max(run.candidates, key=lambda c: c.reward)
    return best


def _trial_metrics(task: GenerativeTask, cand: Optional[Candidate], wall_s: float,
                   n_candidates: int, seed: Optional[int],
                   error: Optional[Dict[str, Any]] = None,
                   candidate_seeds: Sequence[Optional[int]] = (), *, index: int = 0,
                   requests: Sequence[Mapping[str, Any]] = (),
                   seed_audit: Optional[Mapping[str, Any]] = None, replication: Optional[str] = None) -> Dict[str, Any]:
    m: Dict[str, Any] = OrderedDict()
    ev = cand.evaluation if cand is not None else None
    m["reward"] = float(ev.score) if ev is not None else 0.0
    m["passed"] = bool(ev.passed) if ev is not None else False
    m["components"] = dict(ev.components) if ev is not None else {}
    m["category"] = task.category
    m["task_weight"] = task.weight
    # repetition_seed: base seed the runner assigned. seed: sampling seed ACTUALLY used by the scored
    # candidate (review M1), None if unknown. sandbox_seed: Math.random seed, as recorded by the sandbox.
    m["replication"] = replication       # None: the default seeds
    m["repetition_seed"] = seed
    m["seed"] = cand.seed if cand is not None else None
    m["candidate_seeds"] = list(candidate_seeds)
    shot = cand.sandbox.screenshot if cand is not None and cand.sandbox is not None else None
    m["sandbox_seed"] = shot.meta.get("seed") if shot is not None else None
    m["candidates"] = n_candidates
    # Noted before each call, so present even if the trial crashed: "candidates" counts what came back.
    m["candidate_requests"] = [dict(r) for r in requests]
    m["seed_audit"] = seed_audit         # planned, delivered and recorded seed of every candidate
    m["trial_index"] = index             # position in execution order
    m["wall_s"] = round(wall_s, 6)
    stages: Dict[str, float] = {}
    if cand is not None:
        for st in cand.stages:
            stages[st.name] = round(stages.get(st.name, 0.0) + float(st.duration_s or 0.0), 6)
    m["stage_durations_s"] = stages
    gen = cand.generation if cand is not None else None
    m["model"] = (gen.model if gen is not None else (cand.model if cand is not None else "")) or ""
    m["provider"] = gen.provider if gen is not None else ""
    m["generation_s"] = _finite(gen.total_s) if gen is not None else None
    m["generation_tokens_per_s"] = _finite(gen.tokens_per_s) if gen is not None else None
    m["prompt_tokens"] = gen.prompt_tokens if gen is not None else None
    m["completion_tokens"] = gen.completion_tokens if gen is not None else None
    sb = cand.sandbox if cand is not None else None
    m["sandbox_ok"] = bool(sb.ok) if sb is not None else None
    m["sandbox_duration_s"] = _finite(sb.duration_s) if sb is not None else None
    m["sandbox_timeouts"] = next((dict(st.output["timeouts"]) for st in (cand.stages if cand is not None else ())
                                  if isinstance(st.output, dict) and "timeouts" in st.output), None)
    m["sandbox_timed_out"] = bool(sb.timed_out) if sb is not None else None
    m["error"] = error
    if error is None and ev is not None and isinstance(ev.details, dict) and "error" in ev.details:
        m["error"] = ev.details["error"]
    return m


def summarize_trials(rows: Sequence[Mapping[str, Any]], tasks: Optional[Sequence[GenerativeTask]] = None,
                     *, seed: int = BOOTSTRAP_SEED) -> Dict[str, Any]:
    """Aggregate raw rows (dicts with task_id, repetition, metrics) into a summary.

    Unit of analysis is the task: rewards are averaged over repetitions per task, then
    across tasks; the 95% intervals are Student's t over tasks (``intervals`` says so, with cautions).

    Rows with ``outcome`` "cancelled" or "infrastructure_failed" are left out of every number here; ``denominators`` says what each average
    is over. Rows without an ``outcome`` (older results) all count, as before. Rows from before ``infrastructure_failures``
    existed (up to 0.1.0rc2) get the bootstrap intervals of that time, so that published summaries stay reproducible.
    """
    all_rows, rows = rows, _outcomes.scored(rows)
    per_task: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
    seen = set()
    for r in all_rows:
        key = (r["task_id"], r.get("repetition"))
        if key in seen:
            raise ValidationError("duplicate rows for task %r repetition %r cannot be summarised as one task" % key)
        seen.add(key)
    for r in rows:
        m = r["metrics"]
        d = per_task.setdefault(r["task_id"], {"rewards": [], "passes": 0, "n": 0,
                                               "category": m.get("category", ""), "errors": 0})
        d["rewards"].append(float(m.get("reward", 0.0)))
        d["passes"] += 1 if m.get("passed") else 0
        d["n"] += 1
        d["errors"] += 1 if m.get("error") else 0
    summary: Dict[str, Any] = OrderedDict()
    summary["n_trials"] = sum(d["n"] for d in per_task.values())
    summary["n_tasks"] = len(per_task)
    summary["n_errors"] = sum(d["errors"] for d in per_task.values())
    if not per_task:
        summary.update({"mean_reward": None, "reward_ci95": None, "pass_rate": None,
                        "pass_rate_ci95": None, "pass_at_k": {}, "per_task": {},
                        "per_category": {}, "denominators": {}})
        return summary
    task_means = [stats.mean(d["rewards"]) for d in per_task.values()]
    task_pass = [d["passes"] / d["n"] for d in per_task.values()]
    old = not any("infrastructure_failures" in r["metrics"] for r in all_rows)
    ci, pci = (stats.bootstrap_ci(v, n_resamples=BOOTSTRAP_RESAMPLES, seed=seed) if old else stats.mean_interval(v, 0.0, 1.0)
               for v in (task_means, task_pass))
    summary["mean_reward"] = stats.mean(task_means)
    summary["reward_ci95"] = [ci.low, ci.high] if ci else None
    summary["reward_stdev_across_tasks"] = stats.stdev(task_means)
    summary["median_task_reward"] = stats.median(task_means)
    summary["mean_components"] = component_means(rows)
    weights = {t.id: t.weight for t in (tasks or [])}
    wsum = math.fsum(weights.get(k, 1.0) for k in per_task)
    summary["weighted_mean_reward"] = math.fsum(
        weights.get(k, 1.0) * m for k, m in zip(per_task, task_means)) / wsum
    summary["pass_rate"] = stats.mean(task_pass)
    summary["pass_rate_ci95"] = [pci.low, pci.high] if pci else None
    if not old:
        summary["intervals"] = {"method": stats.INTERVAL_METHOD, "tasks": len(per_task), "min_tasks": stats.MIN_TASKS, "cautions": {
            k: note for k, given in (("mean_reward", ci), ("pass_rate", pci)) if (note := stats.interval_note(len(per_task), given is not None))}}
    n_min = min(d["n"] for d in per_task.values())
    summary["pass_at_k"] = {str(k): stats.mean([stats.pass_at_k(d["n"], d["passes"], k)
                                                for d in per_task.values()])
                            for k in PASS_AT_K if k <= n_min}
    summary["per_task"] = OrderedDict(
        (k, {"mean_reward": stats.mean(d["rewards"]), "passes": d["passes"], "n": d["n"],
             "errors": d["errors"], "category": d["category"]}) for k, d in per_task.items())
    cats: Dict[str, List[float]] = OrderedDict()
    for k, d in per_task.items():
        cats.setdefault(d["category"], []).append(stats.mean(d["rewards"]))
    summary["per_category"] = {c: {"mean_reward": stats.mean(v), "n_tasks": len(v)}
                               for c, v in cats.items()}
    walls = [float(r["metrics"]["wall_s"]) for r in rows if _finite(r["metrics"].get("wall_s"))
             is not None]
    if walls:
        summary["trial_wall_s"] = {"mean": stats.mean(walls), "median": stats.median(walls),
                                   "p95": stats.percentile(walls, 95), "total": math.fsum(walls)}
    tps = [v for v in (_finite(r["metrics"].get("generation_tokens_per_s")) for r in rows)
           if v is not None]
    if tps:
        summary["generation_tokens_per_s"] = {"mean": stats.mean(tps), "median": stats.median(tps),
                                              "n": len(tps)}
    sbd = [v for v in (_finite(r["metrics"].get("sandbox_duration_s")) for r in rows) if v is not None]
    if sbd:
        summary["sandbox_duration_s"] = {"mean": stats.mean(sbd), "median": stats.median(sbd)}
    over = {"tasks": len(per_task), "trials": len(rows)}
    denominators = {k: dict(over) for k in ("mean_reward", "weighted_mean_reward", "pass_rate", "pass_at_k")}
    denominators.update((k, {"trials": len(v)}) for k, v in (("trial_wall_s", walls), ("generation_tokens_per_s", tps),
                                                              ("sandbox_duration_s", sbd)) if v)
    summary["denominators"] = denominators         # per_task has its own n, per_category its own n_tasks
    return summary


def _slug(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.")
    return (s or "benchmark")[:80]


def _write_json_atomic(path: str, payload: Mapping[str, Any]) -> None:
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, indent=1, sort_keys=False, allow_nan=False, default=str)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _results_path(results_dir: str, name: str, started: float) -> str:
    """Create an empty results file and return its path. Creating it is what claims the name: benchmarks
    that start in the same second would otherwise pick the same path and overwrite each other."""
    os.makedirs(results_dir, exist_ok=True)
    stamp = datetime.fromtimestamp(started, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = os.path.join(results_dir, "%s-%s" % (stamp, _slug(name)))
    path, i = base + ".json", 1
    while True:
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            return path
        except FileExistsError:
            i += 1
            path = "%s-%d.json" % (base, i)


def _model_config(model_info: Optional[ModelInfo], config: Mapping[str, Any],
                  observed: Iterable[Tuple[str, str]]) -> Dict[str, Any]:
    if model_info is not None:
        mc = {"name": model_info.name, "provider": model_info.provider,
              "quantization": model_info.quantization, "digest": model_info.digest,
              "parameter_size": model_info.parameter_size, "family": model_info.family,
              "context_length": model_info.context_length, "source": "model_info"}
    else:
        mc = {"name": str(config.get("model", "")), "provider": str(config.get("provider", "")),
              "quantization": str(config.get("quantization", "")),
              "digest": str(config.get("digest", "")), "source": "config"}
    obs = sorted(set(o for o in observed if any(o)))
    mc["observed"] = [{"model": m, "provider": p} for m, p in obs]
    if not mc["name"] and obs:
        mc["name"], mc["provider"] = obs[0]
        mc["source"] = "observed"
    for k in ("quantization", "digest"):
        if not mc.get(k):
            mc[k] = "unknown"
    return mc


# ------------------------------------------------------------------ runner
SEED_SCHEME = "per-task-v1"
REPLICATION_SCHEME = "per-task-replication-v1"
_REPLICATION_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_RESERVED_IDS = ("default", "none", "null")          # would read like "no identifier" but give other seeds
_MAX_SEED_WIDTH = 2 ** 16              # samples per trial; base seeds leave room for base_seed + i < 2**31
_SEED_SPAN = 2 ** 31 - _MAX_SEED_WIDTH
_MAX_CHECKED_EXPERIMENTS = 100_000


def _check_replication(replication: Any) -> None:
    if replication is None:
        return
    if not isinstance(replication, str) or not _REPLICATION_ID.fullmatch(replication) or replication in _RESERVED_IDS:
        raise ValidationError("replication must be a string matching %s and not one of %s, or None for the default seeds; got %r"
                              % (_REPLICATION_ID.pattern, ", ".join(_RESERVED_IDS), replication))


def trial_seed(task_id: str, repetition: int, replication: Optional[str] = None) -> int:
    """Base sampling seed of one trial: distinct per (task, repetition), the same for every strategy.

    One seed shared by all tasks makes the model repeat one coding style, and its bugs, across the suite,
    so tasks are not the independent units that the task bootstrap and the sign test assume.

    ``replication`` selects another set of seeds. Without it the result is what it was before replications existed.
    """
    if not isinstance(task_id, str) or not task_id:
        raise ValidationError("task_id must be a non-empty string")
    if isinstance(repetition, bool) or not isinstance(repetition, int) or repetition < 0:
        raise ValidationError("repetition must be an integer >= 0")
    _check_replication(replication)
    if replication is None:
        text = "forge-trial|%s|%d" % (task_id, repetition)
    else:           # another prefix, so never the text of a default seed; JSON keeps the three parts apart
        text = "forge-trial-replication|" + json.dumps([replication, task_id, repetition], separators=(",", ":"))
    h = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return int(h[:16], 16) % _SEED_SPAN


def _overlaps(a: Mapping[str, Sequence[int]], width_a: int, b: Mapping[str, Sequence[int]], width_b: int) -> List[Dict[str, Any]]:
    """Trials of two plans whose seeds ``base .. base + width - 1`` have a seed in common."""
    marks = sorted([(s, 0, t, r) for t, seeds in a.items() for r, s in enumerate(seeds)]
                   + [(s, 1, t, r) for t, seeds in b.items() for r, s in enumerate(seeds)])
    found, open_ = [], ([], [])           # per plan: the trials whose seeds may still reach the next one
    widths = (width_a, width_b)
    for s, side, t, r in marks:
        other = 1 - side
        open_[other][:] = [m for m in open_[other] if m[0] + widths[other] > s]
        for s2, t2, r2 in open_[other]:
            pair = ([t, r], [t2, r2]) if side == 0 else ([t2, r2], [t, r])
            found.append({"a": pair[0], "b": pair[1], "first_seed": s,
                          "count": min(s + widths[side], s2 + widths[other]) - s})
        open_[side].append((s, t, r))
    return found


def _recorded_plan(config: Any) -> Optional[Tuple[Mapping[str, Sequence[int]], int]]:
    """Seed plan and seeds per trial from an experiment's config; None if it has no usable plan."""
    plan = (config.get("seed_schedule") or {}).get("base_seeds") if isinstance(config, Mapping) else None
    width = 1 if plan and config.get("optimizer") == "none" else config.get("budget") if plan else None
    return (plan, width) if isinstance(width, int) else None


def shared_seeds(a: ExperimentRecord, b: ExperimentRecord) -> Optional[List[Dict[str, Any]]]:
    """Model seeds that the plans of two experiments have in common, as pairs of [task id, repetition].

    An empty list means that no model seed was planned in both. It does not mean that the results are statistically
    independent. ``None`` means unknown: a record without a seed plan, like the published v0.1.0rc1 results.
    """
    pa, pb = _recorded_plan(a.config), _recorded_plan(b.config)
    return None if pa is None or pb is None else _overlaps(*pa, *pb)


def _check_other_replications(schedule: Mapping[str, Sequence[int]], width: int, replication: str, repetitions: int,
                              dataset: str, store: Optional[Store]) -> Dict[str, Any]:
    """Refuse a replication that would reuse seeds of the default plan or of another replication in ``store``."""
    def refuse(what: str, shared: List[Dict[str, Any]], **details: Any) -> None:
        if shared:
            raise ValidationError("replication %r would reuse %d model seed(s) of %s; choose another identifier"
                                  % (replication, sum(x["count"] for x in shared), what),
                                  details=dict(details, replication=replication, shared=shared[:20]))
    refuse("the default plan", _overlaps(schedule, width, _seed_plan(list(schedule), repetitions), width))
    checked = without_plan = 0
    for exp in store.list_experiments(limit=_MAX_CHECKED_EXPERIMENTS) if store is not None else ():
        plan = _recorded_plan(exp.config)
        if exp.dataset != dataset or exp.config.get("replication") == replication:
            continue                      # the same identifier repeats the same seeds on purpose
        if plan is None:
            without_plan += 1
            continue
        other = exp.config.get("replication")
        refuse("experiment %s (%s)" % (exp.id, "default plan" if other is None else "replication %r" % other),
               _overlaps(schedule, width, *plan), experiment_id=exp.id)
        checked += 1
    return {"default_plan": True, "stored_experiments": checked, "stored_without_plan": without_plan}


def _seed_plan(task_ids: Sequence[str], repetitions: int, replication: Optional[str] = None) -> Dict[str, List[int]]:
    extra = () if replication is None else (replication,)
    return OrderedDict((t, [trial_seed(t, r, *extra) for r in range(repetitions)]) for t in task_ids)


def _seed_schedule(task_ids: Sequence[str], repetitions: int, width: int,
                   replication: Optional[str] = None) -> Dict[str, List[int]]:
    """Base seeds per task. Refuses a plan in which two trials could draw the same ``base + i`` (i < width)."""
    if width > _MAX_SEED_WIDTH:
        raise ValidationError("budget must be <= %d" % _MAX_SEED_WIDTH)
    plan = _seed_plan(task_ids, repetitions, replication)
    used = sorted((s, t, r) for t, seeds in plan.items() for r, s in enumerate(seeds))
    for (s1, t1, r1), (s2, t2, r2) in zip(used, used[1:]):
        if s2 - s1 < width:
            raise ValidationError("trials would share sampling seeds; rename a task or lower the budget",
                                  details={"trials": [[t1, r1], [t2, r2]], "seeds": [s1, s2], "budget": width})
    return plan


def run_suite(generator: Generator, suite: BenchmarkSuite, *, store: Optional[Store] = None,
              optimizer: Optional[Optimizer] = None,
              optimizer_factory: Optional[Callable[[], Optimizer]] = None,
              budget: int = 1, repetitions: int = 1, name: str = "", config: Optional[dict] = None,
              hardware: Optional[HardwareProfile] = None, model_info: Optional[ModelInfo] = None,
              simulated: bool = False, results_dir: Optional[str] = None,
              sink: Optional[EventSink] = None,
              cancel: Optional[Callable[[], bool]] = None,
              replication: Optional[str] = None) -> ExperimentRecord:
    """Run every task of ``suite`` ``repetitions`` times and record an experiment.

    Without an optimizer each trial is ``generator.generate_candidate(task, seed=trial_seed(task.id, rep))``;
    with one, ``optimizer.optimize(task, generator, budget=budget, ...)`` and the run's best
    candidate is scored. Generator/optimizer failures become failed rows (reward 0), never
    an aborted benchmark. ``cancel()`` is checked before each trial; a cancelled experiment
    has status "cancelled". A trial that was cut short is marked ``cancelled``, one hit by an outage of the browser, model
    server or machine ``infrastructure_failed``; both are left out of every average. Failed and timed-out trials count. ``summary["trial_outcomes"]`` accounts for every planned trial.

    The benchmark never runs ``optimizer`` itself. It works on a new one from ``optimizer.fresh()`` or
    ``optimizer_factory()``, so runs that overlap in time cannot change each other's seeds or learning
    state. An optimizer that cannot be isolated is refused with ``ValidationError`` before any work.
    So is a suite in which a task id occurs more than once.

    ``replication`` names another set of model seeds for the same configuration; None keeps the default ones. The
    same name gives the same seeds again, so running it twice is a repeat and not new evidence.
    """
    if not isinstance(repetitions, int) or repetitions < 1:
        raise ValidationError("repetitions must be an integer >= 1")
    if not isinstance(budget, int) or budget < 1:
        raise ValidationError("budget must be an integer >= 1")
    if not suite.tasks:
        raise ValidationError("suite has no tasks")
    check_unique_ids(suite.tasks)
    _check_replication(replication)
    for t in suite.tasks:                    # suites built in code skip the checks of parse_suite
        check_timeout(t.timeout_s, "task %r: timeout_s" % t.id)
    optimizer = own_optimizer(optimizer, optimizer_factory)      # from here on, private to this benchmark
    cfg: Dict[str, Any] = dict(config or {})
    name = name or "%s-%s" % (suite.name, cfg.get("model") or (model_info.name if model_info else "run"))
    hw = hardware if hardware is not None else capture_hardware()
    provider = getattr(generator, "provider", None)
    software = capture_environment(provider if callable(getattr(provider, "health", None)) else None)
    opt_name = getattr(optimizer, "name", type(optimizer).__name__) if optimizer else "none"
    sim_reasons: List[str] = []
    if simulated:
        sim_reasons.append("caller marked the run as simulated")
    if str(cfg.get("provider", "")).lower() == "scripted" or (
            model_info is not None and model_info.provider == "scripted"):
        sim_reasons.append("model provider is 'scripted'")
    if str(cfg.get("sandbox", "")).lower() == "fake":
        sim_reasons.append("sandbox is 'fake'")

    width = budget if optimizer else 1                           # model seeds per trial
    schedule = _seed_schedule([t.id for t in suite.tasks], repetitions, width, replication)
    compared = None if replication is None else \
        _check_other_replications(schedule, width, replication, repetitions, suite.name, store)
    # "base_seed" first: PromptBandit also has "seed", which seeds its arm choice, not the model
    seed_attr = next((a for a in ("base_seed", "seed") if hasattr(optimizer, a)), None) if optimizer else None
    seeds_paired = optimizer is None or seed_attr is not None

    total = repetitions * len(suite.tasks)
    procedure = (
        "For each of %d repetition(s), every task of suite '%s' v%s (sha256 %s, %d tasks) was run "
        "once, in suite order (repetition-major). %s Base sampling seeds are derived from (task id, "
        "repetition), so tasks do not share seeds and every strategy gets the same ones. Each "
        "candidate's JavaScript runs in the configured sandbox; the generator's evaluator scores "
        "components executed/checks/visual/safety/efficiency in [0,1] and its reward function combines them. Failures are kept as "
        "rows with reward 0; trials hit by an infrastructure failure are kept but not averaged. Aggregation: mean over repetitions per task, then across tasks; "
        "95%% CIs are Student's t over tasks (none if all tasks are equal); pass@k uses the "
        "unbiased estimator of Chen et al. (2021) over repetitions."
        % (repetitions, suite.name, suite.version, suite.sha256 or "unknown", len(suite.tasks),
           ("Candidates came from optimizer '%s' with budget %d; the run's best candidate was "
            "scored." % (opt_name, budget)) if optimizer else
           ("A single candidate per trial was generated (budget ignored)." if budget > 1 else
            "A single candidate per trial was generated.")))
    if replication is not None:
        procedure += " Replication '%s': its seeds also depend on that identifier." % replication
    limitations = [
        "Checks are pixel probes and colour-coverage heuristics; they test the specified "
        "drawing, not code quality or visual aesthetics.",
        "Timings were measured on a shared, non-isolated machine; background load is not "
        "controlled.",
    ]
    if len(suite.tasks) < 30:
        limitations.append("Small dataset (%d tasks): confidence intervals are wide."
                           % len(suite.tasks))
    if repetitions == 1:
        limitations.append("One repetition per task: no within-task variance estimate; pass@k "
                           "only for k=1.")
    if optimizer is None and budget > 1:
        limitations.append("budget=%d ignored because no optimizer was given." % budget)
    if not seeds_paired:
        limitations.append("Optimizer '%s' has no base_seed/seed attribute, so the assigned seeds were not "
                           "applied; its trials are not seed-paired with other strategies." % opt_name)
    if replication is not None and seed_attr == "base_seed" and hasattr(optimizer, "seed"):
        limitations.append("Optimizer '%s' has a seed of its own (seed = %r) for its choices. The replication changes the "
                           "model seeds, not that one, so replications share it." % (opt_name, plain(optimizer.seed)))
    earlier = (cfg.get("execution") or {}).get("earlier_experiments")
    if earlier:
        limitations.append("Attempt %s of job %s. It started again from the first trial, with the same seeds as the earlier "
                           "experiment(s) %s, and uses none of their rows." % (
                               cfg["execution"].get("attempt"), cfg["execution"].get("job_id"),
                               ", ".join("%s (%s)" % (x["id"], x["status"]) for x in earlier)))
    if any("fallback hardware profile" in n for n in (hw.notes or [])):
        limitations.append("Hardware profile is a platform-module fallback (memory/tier not "
                           "measured).")

    scheme = SEED_SCHEME if replication is None else REPLICATION_SCHEME
    derivation = "int(sha256('%s').hex[:16], 16) %% %d" % (
        "forge-trial|<task id>|<repetition>" if replication is None else
        "forge-trial-replication|<compact JSON of [replication, task id, repetition]>", _SEED_SPAN)
    manifest = build_manifest(
        generator=generator, optimizer=optimizer, seed_attr=seed_attr, tasks=suite.tasks, schedule=schedule,
        suite={"name": suite.name, "version": suite.version,
               "sha256": suite.sha256 or {"unknown": "the suite was built in code; see tasks[].sha256"}},
        budget=budget, repetitions=repetitions, model_info=model_info, model_name=cfg.get("model"),
        replication=replication,
        arguments=cfg.pop("requested", None), software=software, hardware=hw,
        seed_rules={"scheme": scheme, "replication": replication, "derivation": derivation, "candidate": "base seed + candidate index",
                    "sandbox": "the candidate's sampling seed"},
        scoring={"scored_candidate": "highest reward, earliest on ties", "failed_trial_reward": 0,
                 "aggregation": "mean over repetitions per task, then over tasks", "intervals": stats.INTERVAL_METHOD, "pass_at_k": list(PASS_AT_K),
                 "cancelled_trials": _outcomes.POLICY,
                 "infrastructure_failures": "a trial with at least one is " + _outcomes.POLICY})
    longest = manifest["effective"]["sandbox"].get("max_task_timeout_s")
    if isinstance(longest, (int, float)):
        too_long = [t["id"] for t in manifest["effective"]["tasks"]
                    if isinstance(t["effective_timeout_s"], (int, float)) and t["effective_timeout_s"] > longest]
        if too_long:                     # each of these trials would fail and be scored 0
            raise ValidationError("%d task(s) have an effective timeout above %g s, the most that sandbox.worker_limits."
                                  "wall_timeout_s allows: %s" % (len(too_long), longest, ", ".join(too_long[:10])),
                                  details={"tasks": too_long, "max_task_timeout_s": longest})
    capped = [t["id"] for t in manifest["effective"]["tasks"] if t["effective_timeout_s"] != t["requested_timeout_s"]
              and isinstance(t["effective_timeout_s"], (int, float))]
    if capped:
        limitations.append("%d task(s) asked for more time than sandbox.timeout_s = %g s allows and were capped: %s."
                           % (len(capped), manifest["effective"]["sandbox_timeout_s"], ", ".join(capped[:10])))
    if manifest["unknown"]:
        limitations.append("%d setting(s) could not be determined and are listed in config.manifest.unknown."
                           % len(manifest["unknown"]))
    limitations.append("The recorded configuration identifies this experiment. It does not guarantee the same model "
                       "output on a repeat, even with the same seeds.")
    limitations.append("Only the optimizer is private to this run. Runs at the same time in one process may share "
                       "the model provider, sandbox, evaluator and reward objects.")
    if manifest["effective"]["provider"].get("responses") == "list":
        limitations.append("The scripted provider hands out its responses in call order, so a run at the same time "
                           "that uses it would change which response each trial gets.")
    if "initial_state" in manifest["effective"]["optimizer"]:
        limitations.append("The optimizer learns from trial to trial, so its choices depend on task order "
                           "(config.manifest.effective.tasks) and on its initial state.")

    run_config = dict(cfg)
    run_config.update({"manifest": manifest, "optimizer": opt_name, "budget": budget, "repetitions": repetitions,
                       "suite": suite.name, "suite_version": suite.version,
                       "suite_sha256": suite.sha256, "seed_scheme": scheme, "replication": replication,
                       "seed_schedule": {
                           "base_seeds": schedule,      # task id -> base seed per repetition
                           "derivation": derivation,
                           "compared_with": compared,   # plans searched for shared seeds; null without a replication
                           "applied": False,            # true only after every candidate of every trial was verified
                           "verification": pending(),
                           "sandbox_seed": "metrics.sandbox_seed; the pipeline uses the candidate's sampling seed"}})
    tracker = ExperimentTracker(store)
    exp = tracker.start(name, config=run_config, hardware=hw, software=software,
                        dataset=suite.name, dataset_version=suite.version, procedure=procedure,
                        repetitions=repetitions, is_simulated=bool(sim_reasons),
                        limitations=limitations)
    started = exp.created_at
    initial_model = _model_config(model_info, cfg, [])
    path = None

    def save(model: Mapping[str, Any]) -> None:
        _write_json_atomic(path, build_results_payload(exp, tracker.trials, suite, model, sim_reasons))
    if results_dir:
        # On disk before the first trial, with status "running": a killed process leaves its configuration behind.
        path = _results_path(results_dir, name, started)
        try:
            save(initial_model)
        except BaseException:
            os.unlink(path)           # still the empty placeholder
            tracker.finish({"n_trials": 0}, status="failed")
            raise
    _emit(sink, "benchmark.start", {"experiment_id": exp.id, "suite": suite.name,
                                    "replication": replication, "trials": total})
    status = "completed"
    observed: List[Tuple[str, str]] = []
    done = 0
    audits: List[Dict[str, Any]] = []    # per started trial: were the planned seeds delivered and recorded?
    journal = Journal(path[:-5] + ".journal.jsonl" if path else None, {"experiment_id": exp.id, "name": name,
                                                                          "replication": replication})

    def verify_seeds() -> List[str]:
        """Settle ``seed_schedule``; returns the limitation to add if the seeds are not verified."""
        result = verification(audits, total, done)
        exp.config["seed_schedule"].update(applied=result["status"] == "verified", verification=result)
        if result["status"] == "verified":
            return []
        text = "Seeds are not verified for this run (config.seed_schedule.verification): %s." % (
            "%d problem(s), first: %s" % (result["problem_count"], result["problems"][0]["reason"])
            if result["problems"] else "%d of %d trials finished, %d cut short" % (done, total, result["trials_cut_short"]))
        log.warning("%s: %s", exp.id, text)
        return [text]
    current: Dict[str, Any] = {}         # the trial in progress; kept in the summary if the run stops inside it
    try:
        for rep in range(repetitions):
            for task in suite.tasks:
                if cancel is not None and cancel():
                    status = "cancelled"
                    break
                seed = schedule[task.id][rep]
                t0 = time.perf_counter()
                cand: Optional[Candidate] = None
                error = None
                n_cands = 0
                cand_seeds: List[Optional[int]] = []
                run_id = None
                returned: Optional[List[Candidate]] = None       # None: the strategy gave nothing back
                stopped = False
                where = {"task_id": task.id, "repetition": rep}
                calls = RequestRecorder(generator, functools.partial(journal.write, **where))
                journal.write("trial", planned=[seed + i for i in range(width)], **where)
                current = {"task_id": task.id, "repetition": rep, "replication": replication, "repetition_seed": seed,
                           "candidate_requests": calls.requests}
                arms = None
                try:
                    with calls.observe_unplanned():
                        if optimizer is not None:
                            run_id = new_id("run-")
                            # Trials must be independent samples (review M1): give the optimizer a seed
                            # per (task, repetition). Before this fix every repetition of SingleShot used
                            # seed 0, so repetitions were identical by construction.
                            if seed_attr:
                                setattr(optimizer, seed_attr, seed)
                            run = optimizer.optimize(task, calls, budget=budget, run_id=run_id, sink=sink)
                            arms = run.config.get("arm_stats") if isinstance(run.config, dict) else None
                            n_cands = len(run.candidates)
                            cand_seeds = [c.seed for c in run.candidates]
                            returned = list(run.candidates)
                            stopped = isinstance(run.config, dict) and run.config.get("cancelled") is True
                            cand = _best_candidate(run)
                            if store is not None:
                                store.put_run(run)
                        else:
                            cand = calls.generate_candidate(task, seed=seed)
                            n_cands = 1
                            cand_seeds = [cand.seed]
                            returned = [cand]
                except JobCancelled:
                    status = "cancelled"
                    break
                except Exception as exc:
                    error = _err(exc)
                finally:                  # also when the run stops here, so that this trial can be audited
                    audit = audit_trial(calls, seed, width, returned, stopped)
                    audits.append({"task_id": task.id, "repetition": rep, "seed_audit": audit})
                    current["seed_audit"] = audit
                    current["wall_s"] = round(time.perf_counter() - t0, 6)
                wall = time.perf_counter() - t0
                if returned is None:      # nothing came back: say which seeds were used, not that there were none
                    cand_seeds = [c["recorded"] for c in audit["candidates"]]
                metrics = _trial_metrics(task, cand, wall, n_cands, seed, error, cand_seeds,
                                         index=done, requests=calls.requests, seed_audit=audit, replication=replication)
                metrics["infrastructure_failures"] = _outcomes.infrastructure_failures(task, calls, error)
                metrics["outcome"] = _outcomes.outcome_of(metrics, has_candidate=cand is not None, cut_short=audit["cut_short"])
                if arms is not None:
                    metrics["arm_stats_after"] = plain(arms)
                if metrics["provider"] == "scripted" and \
                        "model provider is 'scripted'" not in sim_reasons:
                    sim_reasons.append("model provider is 'scripted'")
                observed.append((metrics["model"], metrics["provider"]))
                metrics["model_memory"] = _model_memory(generator, metrics)
                tracker.trial(task.id, rep, metrics,
                              candidate_id=cand.id if cand is not None else None, run_id=run_id)
                done += 1
                current = {}
                journal.write("row", metrics=metrics, run_id=run_id, **where)
                _emit(sink, "benchmark.trial", {"experiment_id": exp.id, "task_id": task.id,
                                                "repetition": rep, "reward": metrics["reward"],
                                                "passed": metrics["passed"], "outcome": metrics["outcome"], "done": done,
                                                "total": total})
            if status == "cancelled":
                break
    except BaseException:
        stored = False
        try:
            tracker.finish({"n_trials": done, "interrupted_trial": plain(current) or None}, status="failed",
                           limitations=verify_seeds())
            if path:
                try:
                    save(initial_model)
                    stored = True
                except OSError:       # the original error matters more, and the "running" file is still there
                    pass
        finally:
            journal.close(remove=stored)
        raise

    rows = [t.to_dict() for t in tracker.trials]
    summary = summarize_trials(rows, suite.tasks)
    summary["trials_planned"] = total
    if current:
        current["outcome"] = _outcomes.CANCELLED
        summary["interrupted_trial"] = plain(current)
    outcomes = _outcomes.count(rows, total, bool(current))
    summary["trial_outcomes"] = outcomes
    lost = outcomes[_outcomes.CANCELLED]
    outages = _outcomes.lost_trials(rows)
    summary["trials_completed"] = finished = done - (lost - bool(current)) - len(outages)      # with a result, good or bad
    if finished < total:
        if lost:
            status = "cancelled"          # also when only the strategy was told to stop
        ids = [t.id for t in suite.tasks]
        have = {r["task_id"] for r in _outcomes.scored(rows)}
        summary["missing_results"] = {
            "cancelled": _outcomes.cancelled_trials(rows, current), "infrastructure_failed": outages,
            "tasks_without_result": [t for t in ids if t not in have],
            "pass_rate_if_all_missing_failed_or_passed": _outcomes.pass_rate_bounds(rows, ids, repetitions)}
    summary["is_simulated"] = bool(sim_reasons)
    summary["model_memory"], memory_limits = _memory_summary(rows)
    final_limits: List[str] = verify_seeds() + memory_limits
    if outages:
        text = "Infrastructure failures: %d of %d trials were hit (%s) and are in no average. %s" % (
            len(outages), total, ", ".join(sorted({f["code"] for o in outages for f in o["failures"]})), OUTAGE_NOT_A_RESULT)
        final_limits.append(text)
        log.warning("%s: %s", exp.id, text)
    if status == "cancelled":
        final_limits.append("Cancelled: %d of %d trials finished, %d were cut short and %d never started. Averages cover the "
                            "finished trials only." % (finished, total, lost, outcomes[_outcomes.NOT_STARTED]))
        final_limits.append(MISSING_NOT_RANDOM)
    for what, note in _map(_map(summary.get("intervals")).get("cautions")).items():
        final_limits.append("%s: %s." % (what, note))
    if sim_reasons:
        final_limits.insert(0, SIMULATED_BANNER + " Reasons: " + "; ".join(sim_reasons) + ".")
    exp.is_simulated = bool(sim_reasons)
    model_cfg = _model_config(model_info, cfg, observed)
    exp.config["model_config"] = model_cfg
    if path:
        summary["results_file"] = path
    if journal.error:
        final_limits.append("The benchmark journal could not be written: %s." % journal.error)
    stored = False
    try:
        exp = tracker.finish(summary, status=status, limitations=final_limits)
        if path:
            save(model_cfg)
            stored = True
    finally:
        journal.close(remove=stored)      # if saving failed, the journal is the only file with the rows
    if path:
        md_path = path[:-5] + ".md"
        with open(md_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(render_markdown(exp, tracker.trials))
    _emit(sink, "benchmark.end", {"experiment_id": exp.id, "status": status,
                                  "mean_reward": summary.get("mean_reward"),
                                  "results_file": path, "is_simulated": exp.is_simulated})
    return exp


def build_results_payload(exp: ExperimentRecord, trials: Sequence[TrialRecord],
                          suite: BenchmarkSuite, model_cfg: Mapping[str, Any],
                          sim_reasons: Sequence[str]) -> Dict[str, Any]:
    hw = exp.hardware.to_dict() if exp.hardware is not None else None
    sw = dict(exp.software)
    payload: Dict[str, Any] = OrderedDict()
    payload["schema"] = RESULTS_SCHEMA
    payload["is_simulated"] = exp.is_simulated
    if exp.is_simulated:
        payload["SIMULATED"] = SIMULATED_BANNER
        payload["simulated_reasons"] = list(sim_reasons)
    payload["experiment_id"] = exp.id
    payload["name"] = exp.name
    payload["status"] = exp.status
    payload["created_at_utc"] = datetime.fromtimestamp(exp.created_at, tz=timezone.utc).isoformat()
    payload["finished_at_utc"] = (datetime.fromtimestamp(exp.finished_at, tz=timezone.utc).isoformat()
                                  if exp.finished_at else None)
    payload["hardware"] = hw
    payload["os"] = {"system": sw.get("os", (hw or {}).get("os", "")),
                     "release": sw.get("os_release", ""),
                     "version": sw.get("os_version", (hw or {}).get("os_version", "")),
                     "platform": sw.get("platform", "")}
    payload["software"] = sw
    payload["model"] = dict(model_cfg)
    payload["dataset"] = {"name": suite.name, "version": suite.version, "sha256": suite.sha256,
                          "n_tasks": len(suite.tasks), "source": suite.source}
    payload["config"] = exp.config
    payload["procedure"] = exp.procedure
    payload["repetitions"] = exp.repetitions
    payload["summary"] = exp.summary
    payload["limitations"] = list(exp.limitations)
    payload["rows"] = [t.to_dict() for t in trials]
    return _jsonable(payload)


def _jsonable(v: Any) -> Any:
    if isinstance(v, float) and not math.isfinite(v):
        return None
    if isinstance(v, dict):
        return OrderedDict((str(k), _jsonable(x)) for k, x in v.items())
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    return v


# ---------------------------------------------------------------- markdown
def _f(v: Any, nd: int = 3) -> str:
    if v is None:
        return "n/a"
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, float):
        return ("%%.%df" % nd) % v
    return str(v)


def _outcome_lines(s: Mapping[str, Any]) -> List[str]:
    n = _map(s.get("trial_outcomes"))
    if not n:                                 # reports of older results stay as they are
        return []
    over = _map(_map(s.get("denominators")).get("mean_reward"))
    return ["- Trials: " + ", ".join("%s %s" % (_f(n.get(k)), k.replace("_", " ")) for k in _outcomes.OUTCOMES + (_outcomes.NOT_STARTED,)),
            "- Averages are over %s finished trial(s) of %s task(s). Failed and timed-out trials count; cancelled ones and "
            "those hit by an infrastructure failure do not."
            % (_f(over.get("trials", 0)), _f(over.get("tasks", 0)))]


def _missing_lines(s: Mapping[str, Any]) -> List[str]:
    missing = _map(s.get("missing_results"))
    if not missing:
        return []
    out = ["## Trials without a full result", ""]
    hit = [_map(o) for o in missing["infrastructure_failed"]] if isinstance(missing.get("infrastructure_failed"), list) else []
    if not hit or missing.get("cancelled") or _map(s.get("trial_outcomes")).get(_outcomes.NOT_STARTED):
        out += ["> **%s**" % MISSING_NOT_RANDOM, ""]
    if hit:
        out += ["> **%s**" % OUTAGE_NOT_A_RESULT, ""]
    limits = missing.get("pass_rate_if_all_missing_failed_or_passed")
    if isinstance(limits, list) and len(limits) == 2:
        out += ["Over all planned trials, the pass rate would be %s if every missing trial had failed and %s if every one had "
                "passed. These are limits, not an estimate." % (_f(limits[0]), _f(limits[1])), ""]
    lost = missing.get("tasks_without_result")
    if isinstance(lost, list) and lost:
        out += ["Tasks without any finished trial, absent from every average: %s." % ", ".join(map(str, lost)), ""]
    cut = [_map(c) for c in missing["cancelled"]] if isinstance(missing.get("cancelled"), list) else []
    if cut:
        out += ["| Cancelled trial | Repetition | Candidates | Seconds | Partial reward (not counted) |", "|---|---|---|---|---|"]
        out += ["| %s | %s | %s | %s | %s |" % (c.get("task_id"), c.get("repetition"), c.get("candidates"), _f(c.get("wall_s")),
                                                 _f(c.get("partial_reward"))) for c in cut] + [""]
    if hit:
        out += ["| Trial hit by an infrastructure failure | Repetition | Candidates | Failures |", "|---|---|---|---|"]
        for o in hit:
            found = [_map(f) for f in o["failures"]] if isinstance(o.get("failures"), list) else []
            why = "; ".join("%s: %s" % (f.get("code"), str(f.get("message"))[:100]) for f in found[:3])
            out.append("| %s | %s | %s | %d (%s) |" % (o.get("task_id"), o.get("repetition"), o.get("candidates"), len(found),
                                                      why.replace("|", "\\|").replace("\n", " ")))
        out.append("")
    return out


def render_markdown(exp: ExperimentRecord, trials) -> str:
    """Human-readable report of one experiment (all numbers come from ``exp``/``trials``)."""
    rows = _rows(trials)
    s = _map(exp.summary)                     # a damaged record must still be shown, so shapes are not trusted

    def interval(key: str) -> List[Any]:
        v = s.get(key)
        return v if isinstance(v, list) and len(v) == 2 else [None, None]
    out: List[str] = []
    out.append("# Benchmark: %s" % exp.name)
    out.append("")
    if exp.is_simulated:
        out.append("> **%s**" % SIMULATED_BANNER)
        out.append("")
    problems = check_results(exp, rows)
    if problems:
        out.append("> **DAMAGED RECORD: the numbers below cannot be trusted and must not be used in comparisons.**")
        out.extend("> - %s" % p["message"].replace("\n", " ") for p in problems)
        out.append("")
    hw = exp.hardware.to_dict() if exp.hardware else {}
    mc = _map(exp.config.get("model_config"))
    out.append("| Field | Value |")
    out.append("|---|---|")
    fields = [
        ("Experiment id", exp.id), ("Status", exp.status), ("Simulated", exp.is_simulated),
        ("Dataset", "%s v%s" % (exp.dataset, exp.dataset_version)),
        ("Dataset sha256", exp.config.get("suite_sha256", "")),
        ("Model", "%s (%s)" % (mc.get("name", ""), mc.get("provider", ""))),
        ("Quantization / digest", "%s / %s" % (mc.get("quantization", ""), mc.get("digest", ""))),
        ("Optimizer / budget", "%s / %s" % (exp.config.get("optimizer"), exp.config.get("budget"))),
        ("Repetitions", exp.repetitions),
        ("Configuration fingerprint", _map(exp.config.get("manifest")).get("config_fingerprint", "not recorded")),
        ("Hardware", "%s, %s logical CPUs, %s bytes RAM" % (hw.get("cpu_model", "?"),
                                                           hw.get("cpu_logical", "?"),
                                                           hw.get("mem_total", "?"))),
        ("OS", "%s %s" % (exp.software.get("os", hw.get("os", "")), exp.software.get("os_release", ""))),
        ("Python / forge", "%s / %s" % (exp.software.get("python", ""), exp.software.get("forge", ""))),
        ("Trials", "%s of %s" % (s.get("trials_completed", len(rows)), s.get("trials_planned", len(rows)))),
    ]
    if "replication" in exp.config:          # reports of older results stay as they are
        fields.insert(7, ("Replication", exp.config["replication"] or "none (default seeds)"))
    if _map(s.get("model_memory")):
        gpu = s["model_memory"]
        fields.append(("GPU memory of the model", "%s (largest value %s bytes, %s trial(s) measured, %s unknown)" % (
            gpu.get("status"), _f(gpu.get("max_gpu_bytes")), gpu.get("trials_measured"), gpu.get("trials_unknown"))))
    for k, v in fields:
        out.append("| %s | %s |" % (k, str(_f(v)).replace("|", "\\|")))
    out.append("")
    out.append("## Summary")
    out.append("")
    ci = interval("reward_ci95")
    pci = interval("pass_rate_ci95")
    out.extend(_outcome_lines(s))
    cautions = _map(_map(s.get("intervals")).get("cautions"))
    for label, key, (low, high) in (("Mean reward", "mean_reward", ci), ("Pass rate", "pass_rate", pci)):
        note = " **Caution:** %s." % cautions[key] if cautions.get(key) else ""
        out.append("- %s: %s (95%% CI %s to %s)%s" % (label, _f(s.get(key)), _f(low), _f(high), note))
    for k, v in _map(s.get("pass_at_k")).items():
        out.append("- pass@%s: %s" % (k, _f(v)))
    out.append("- Errors: %s" % _f(s.get("n_errors")))
    if _map(s.get("generation_tokens_per_s")):
        out.append("- Generation tokens/s (mean): %s" % _f(s["generation_tokens_per_s"].get("mean"), 2))
    out.append("")
    out.extend(_missing_lines(s))
    out.append("## Per task")
    out.append("")
    out.append("| Task | Category | Mean reward | Passes | n |")
    out.append("|---|---|---|---|---|")
    for tid, d in _map(s.get("per_task")).items():
        d = _map(d)
        out.append("| %s | %s | %s | %s | %s |" % (tid, d.get("category", ""), _f(d.get("mean_reward")),
                                                d.get("passes"), d.get("n")))
    out.append("")
    out.append("## Procedure")
    out.append("")
    out.append(exp.procedure)
    out.append("")
    out.append("## Limitations")
    out.append("")
    for item in exp.limitations:
        out.append("- %s" % item)
    out.append("")
    return "\n".join(out)
