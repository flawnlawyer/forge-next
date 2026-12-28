"""Comparing two recorded experiments: may they be paired, only inspected, or not used at all?

* ``paired``: same task definitions, same seeds, complete runs, and every condition except the one under study is
  recorded and equal. Only then are a confidence interval, a sign test and a paired effect size given.
* ``unpaired``: both records are sound, but pairing is not justified or cannot be shown. Differences are described,
  without inference.
* ``invalid``: a record contradicts itself or its identity is broken. No number is computed from it.

What is not recorded counts as "cannot be shown", never as "equal". Records are read, never repaired.
"""
from __future__ import annotations

import json
import logging
import math
from collections import Counter, OrderedDict
from datetime import datetime
from itertools import islice
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from forge.contracts.errors import ForgeError, ValidationError
from forge.contracts.types import ExperimentRecord, HardwareProfile, TrialRecord

from . import _outcomes, stats
from ._manifest import _find_unknown, canonical, fingerprint, is_unknown, plain
from .rewards import clamp01

log = logging.getLogger(__name__)

PAIRED, UNPAIRED, INVALID = "paired", "unpaired", "invalid"
CAUTION = "caution"                       # worth knowing, does not change the classification
FACTORS = ("optimizer", "model")
_INSTRUMENT = ("evaluator", "reward", "scoring", "sandbox", "sandbox_timeout_s", "generator")
_SHOWN = 10
_TOL = 1e-6


def _reason(code: str, severity: str, message: str, experiment: Optional[str] = None, **details: Any) -> Dict[str, Any]:
    return {"code": code, "severity": severity, "experiment": experiment, "message": message, "details": plain(details)}


def _map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _some(items: Iterable[Any]) -> str:
    items = list(items)
    return ", ".join(str(i) for i in items[:_SHOWN]) + (", and %d more" % (len(items) - _SHOWN) if len(items) > _SHOWN else "")


def _rows(trials: Any) -> List[Any]:
    """Rows as dicts; anything that is no row is kept as it is, for ``check_results`` to report."""
    return [t.to_dict() if isinstance(t, TrialRecord) else dict(t) if isinstance(t, Mapping) else t for t in trials or []]


def _number(v: Any) -> bool:
    try:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    except OverflowError:                 # an integer too large for a float
        return False


def _tasks(exp: ExperimentRecord) -> Optional[List[Mapping[str, Any]]]:
    """Task entries of the manifest, None if there is no readable one."""
    tasks = _map(_map(_map(exp.config).get("manifest")).get("effective")).get("tasks")
    return tasks if isinstance(tasks, list) and tasks and all(isinstance(t, Mapping) and isinstance(t.get("id"), str)
                                                             for t in tasks) else None


def _plan(exp: ExperimentRecord) -> Mapping[str, Any]:
    return _map(_map(_map(exp.config).get("seed_schedule")).get("base_seeds"))


# ------------------------------------------------------------------ one record
def check_results(exp: ExperimentRecord, trials: Any) -> List[Dict[str, Any]]:
    """Contradictions inside one recorded experiment, as reasons with severity ``invalid``. Empty means none was found.
    This is an integrity consistency check, not cryptographic proof of authenticity: a consistent fabrication passes."""
    out: List[Dict[str, Any]] = []

    def bad(code: str, message: str, **details: Any) -> None:
        out.append(_reason(code, INVALID, message, **details))
    config, summary, rows = _map(exp.config), _map(exp.summary), _rows(trials)

    broken = [i for i, r in enumerate(rows) if not isinstance(r, dict) or not isinstance(r.get("task_id"), str) or not r["task_id"]
              or type(r.get("repetition")) is not int or r["repetition"] < 0 or not isinstance(r.get("metrics"), Mapping)
              or not _number(r["metrics"].get("reward")) or not isinstance(r["metrics"].get("passed"), bool)]
    if broken:
        bad("malformed_rows", "%d row(s) lack a usable task id, repetition, reward or passed value: rows %s"
            % (len(broken), _some(broken)), rows=broken)
    skip = set(broken)
    good = [r for i, r in enumerate(rows) if i not in skip]
    foreign = sorted({str(r.get("experiment_id")) for r in good if r.get("experiment_id") != exp.id})
    if foreign:
        bad("foreign_rows", "rows belong to another experiment: %s" % _some(foreign), experiments=foreign)
    if not exp.is_simulated and any(r["metrics"].get("provider") == "scripted" for r in good):
        bad("simulation_hidden", "rows come from the scripted provider, but the record does not say that it is simulated")
    keys = Counter((r["task_id"], r["repetition"]) for r in good)
    twice = [k for k, n in keys.items() if n > 1]
    if twice:
        bad("duplicate_rows", "duplicate task records, which must not be merged: %s"
            % _some("%r repetition %d (%d rows)" % (t, r, keys[t, r]) for t, r in twice), duplicates=[[t, r, keys[t, r]] for t, r in twice])
    beyond = sorted({"%r repetition %d" % k for k in keys if k[1] >= exp.repetitions})
    if beyond:
        bad("unplanned_repetitions", "rows beyond the recorded %s repetition(s): %s" % (exp.repetitions, _some(beyond)))

    tasks = _tasks(exp)
    if "manifest" in config:
        manifest = _map(config["manifest"])
        try:
            intact = isinstance(manifest.get("effective"), Mapping) and fingerprint(manifest["effective"]) == manifest.get("config_fingerprint")
        except (TypeError, ValueError):
            intact = False
        if not intact or tasks is None:
            bad("manifest_altered", "the manifest is unreadable or does not match its fingerprint")
    if tasks is not None:
        double = [t for t, n in Counter(t["id"] for t in tasks).items() if n > 1]
        if double:
            bad("duplicate_tasks", "the suite had duplicate task ids: %s" % _some(map(repr, double)), tasks=double)
        strange = sorted({t for t, _ in keys} - {t["id"] for t in tasks})
        if strange:
            bad("unknown_tasks", "rows for tasks that were not part of the run: %s" % _some(map(repr, strange)), tasks=strange)
    planned = summary.get("trials_planned")
    if exp.status == "completed":
        # Lazy, and only a few: a damaged repetition count may be astronomically large.
        gaps = list(islice(((t["id"], r) for t in tasks or () for r in range(exp.repetitions) if (t["id"], r) not in keys), _SHOWN))
        if gaps:
            bad("missing_rows", "a completed run lacks rows, first: %s" % _some("%r repetition %d" % k for k in gaps))
        elif type(planned) is int and planned != len(rows):
            bad("missing_rows", "a completed run of %d trials has %d rows" % (planned, len(rows)))
    out += _check_outcomes(config, summary, good, planned)
    if not broken and not twice:
        out += _check_summary(summary, _outcomes.scored(good))
    out += _check_components(config, summary, good)
    out += _check_seeds(exp, good, tasks)
    return out


def _check_outcomes(config: Mapping[str, Any], summary: Mapping[str, Any], rows: Sequence[Mapping[str, Any]],
                    planned: Any) -> List[Dict[str, Any]]:
    """A trial must not leave or enter the averages by a changed label."""
    scoring = _map(_map(_map(config.get("manifest")).get("effective")).get("scoring"))
    if "cancelled_trials" not in scoring and "trial_outcomes" not in summary and not any("outcome" in r["metrics"] for r in rows):
        return []                                                        # recorded before outcomes existed
    wrong = []
    for r in rows:
        m, where = r["metrics"], "%r repetition %d" % (r["task_id"], r["repetition"])
        if m.get("outcome") not in _outcomes.OUTCOMES:
            wrong.append("%s has outcome %r" % (where, m.get("outcome")))
        elif (m["outcome"] == _outcomes.CANCELLED) != (_map(m.get("seed_audit")).get("cut_short") is True):
            wrong.append("%s has outcome %r, its seed audit says otherwise" % (where, m["outcome"]))
        elif m["outcome"] != _outcomes.CANCELLED and (m["outcome"] == _outcomes.INFRASTRUCTURE_FAILED) != bool(m.get("infrastructure_failures")):
            wrong.append("%s has outcome %r, its infrastructure failures say otherwise" % (where, m["outcome"]))
        elif "infrastructure_failures" in scoring and not isinstance(m.get("infrastructure_failures"), list):
            wrong.append("%s does not say whether an infrastructure failure hit it" % where)
    counts = summary.get("trial_outcomes")
    if counts is not None and not wrong and type(planned) is int:
        found = _outcomes.count(rows, planned, bool(summary.get("interrupted_trial")))
        if "infrastructure_failures" not in scoring and not found[_outcomes.INFRASTRUCTURE_FAILED]:
            found.pop(_outcomes.INFRASTRUCTURE_FAILED)                       # recorded before this outcome existed
        if counts != found:
            wrong.append("the outcome counts are %s, the rows give %s" % (counts, dict(found)))
    return [_reason("outcomes_contradict", INVALID, "trial outcomes contradict each other: " + _some(wrong))] if wrong else []


def _check_summary(summary: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Do the stored statistics follow from the rows?"""
    means = _task_means(rows)
    n = Counter(r["task_id"] for r in rows)
    found = {"n_trials": len(rows), "n_tasks": len(means)}
    if means:
        found["mean_reward"] = stats.mean([m for m, _ in means.values()])
        found["pass_rate"] = stats.mean([p for _, p in means.values()])
    pairs = [(k, summary[k], v) for k, v in found.items() if summary.get(k) is not None]
    per_task = summary.get("per_task")
    if per_task is not None and not isinstance(per_task, Mapping):
        pairs += [("per_task", per_task, len(means))]
    elif per_task:
        pairs += [("tasks in per_task", len(per_task), len(means))]
        for t, d in per_task.items():
            if not isinstance(d, Mapping):
                pairs += [("%r" % t, d, 0)]
            elif t in means:
                pairs += [("%r mean_reward" % t, d["mean_reward"], means[t][0])] if d.get("mean_reward") is not None else []
                pairs += [("%r n" % t, d["n"], n[t])] if d.get("n") is not None else []
    wrong = ["%s is %s, the rows give %s" % (k, a, b) for k, a, b in pairs if not _number(a) or abs(a - b) > _TOL]
    return [_reason("summary_contradicts_rows", INVALID, "the summary does not follow from the rows: " + _some(wrong))] if wrong else []


def component_means(rows: Sequence[Mapping[str, Any]]) -> Dict[str, float]:
    """Mean of each score component: over a task's trials, then over tasks. A missing component counts as 0, as in the reward."""
    names = sorted({str(k) for r in rows for k in _map(r["metrics"].get("components"))})
    tasks: Dict[str, List[Mapping[str, Any]]] = OrderedDict()
    for r in rows:
        tasks.setdefault(r["task_id"], []).append(_map(r["metrics"].get("components")))
    return OrderedDict((k, stats.mean([stats.mean([clamp01(c.get(k)) for c in v]) for v in tasks.values()])) for k in names)


def _reward_from(components: Mapping[str, Any], reward: Mapping[str, Any], weights: Any) -> Optional[float]:
    """What FORGE's own rewards give for ``components``; None if the record does not describe such a reward."""
    if "additional_settings" in reward or "settings" in reward:
        return None
    if reward.get("class") == "forge.evaluation.rewards.GatedReward":
        inner = _reward_from(components, _map(reward.get("inner")), weights)
        return 0.0 if inner is not None and clamp01(components.get(reward.get("gate"))) < 1e-9 else inner
    weights = reward.get("weights") if weights is None else weights
    if reward.get("class") != "forge.evaluation.rewards.WeightedReward" or not isinstance(weights, Mapping) \
            or not all(map(_number, weights.values())):
        return None
    return clamp01(math.fsum(w * clamp01(components.get(k)) for k, w in weights.items()))


def _check_components(config: Mapping[str, Any], summary: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Do the score components fit the reward and the summary? With a custom reward only the summary can tell."""
    wrong = ["%r repetition %d has unusable components" % (r["task_id"], r["repetition"]) for r in rows
             if "components" in r["metrics"] and not (isinstance(r["metrics"]["components"], Mapping)
                                                       and all(map(_number, r["metrics"]["components"].values())))]
    effective = _map(_map(config.get("manifest")).get("effective"))
    if not wrong and _map(effective.get("generator")).get("class") == "forge.pipeline._pipeline.GenerationPipeline":
        tasks = effective.get("tasks") if isinstance(effective.get("tasks"), list) else []
        own = {str(_map(t).get("id")): _map(t).get("reward_weights") for t in tasks}
        for r in rows:
            m = r["metrics"]
            want = _reward_from(_map(m.get("components")), _map(effective.get("reward")), own.get(r["task_id"]))
            if want is not None and abs(want - m["reward"]) > _TOL:
                wrong.append("%r repetition %d has reward %s, its components give %s" % (r["task_id"], r["repetition"], m["reward"], round(want, 6)))
    out = [_reason("components_contradict", INVALID, "score components do not fit the rewards: " + _some(wrong))] if wrong else []
    noted = summary.get("mean_components")
    if noted is not None and not wrong:
        found = component_means(_outcomes.scored(rows))
        if not isinstance(noted, Mapping) or set(noted) != set(found) or any(not _number(noted[k]) or abs(noted[k] - v) > _TOL
                                                                            for k, v in found.items()):
            out.append(_reason("summary_contradicts_rows", INVALID, "the summary does not follow from the rows: mean_components differ"))
    return out


def _check_seeds(exp: ExperimentRecord, rows: Sequence[Mapping[str, Any]],
                 tasks: Optional[Sequence[Mapping[str, Any]]]) -> List[Dict[str, Any]]:
    from . import benchmark as bm
    config, plan, wrong = _map(exp.config), _plan(exp), []
    replication = config.get("replication")
    schemes = {bm.SEED_SCHEME: True, bm.REPLICATION_SCHEME: False}
    if config.get("seed_scheme") in schemes and plan:
        if (replication is None) != schemes[config["seed_scheme"]]:
            wrong.append("replication %r does not belong to seed scheme %s" % (replication, config["seed_scheme"]))
        else:
            extra = () if replication is None else (replication,)
            try:
                wrong += ["the plan for %r is not the one that its identifier gives" % t for t, s in plan.items()
                          if list(s) != [bm.trial_seed(t, r, *extra) for r in range(len(s))]]
            except (ForgeError, TypeError):
                wrong.append("the seed plan cannot be read")
    for t in tasks or ():
        if plan and t.get("base_seeds") != plan.get(t["id"]):
            wrong.append("manifest and seed plan disagree about %r" % t["id"])
    applied = _map(config.get("seed_schedule")).get("applied") is True and "verification" in config["seed_schedule"]
    for r in rows:
        m, where = r["metrics"], "%r repetition %d" % (r["task_id"], r["repetition"])
        seeds = plan.get(r["task_id"])
        if plan and "repetition_seed" in m and (not isinstance(seeds, list) or r["repetition"] >= len(seeds)
                                                or m["repetition_seed"] != seeds[r["repetition"]]):
            wrong.append("%s has a seed that was not planned" % where)
        if "replication" in m and m["replication"] != replication:
            wrong.append("%s names replication %r, the run %r" % (where, m["replication"], replication))
        if applied and not _audit_holds(m, seeds[r["repetition"]] if isinstance(seeds, list) and r["repetition"] < len(seeds) else None):
            wrong.append("%s does not show the verified seeds that the run claims" % where)
    return [_reason("seeds_contradict", INVALID, "seed records contradict each other: " + _some(wrong))] if wrong else []


def _audit_holds(metrics: Mapping[str, Any], base: Any) -> bool:
    """Read the three facts again instead of trusting the word ``verified``."""
    audit = _map(metrics.get("seed_audit"))
    entries = audit.get("candidates")
    if audit.get("status") != "verified" or not isinstance(entries, list) or not entries or type(base) is not int:
        return False
    for i, e in enumerate(entries):
        e = _map(e)
        sent = e.get("delivered")
        if not isinstance(sent, list) or not sent or e.get("status") != "verified":
            return False
        if any(type(v) is not int or v != base + i for v in [e.get("planned"), e.get("recorded")] + [_map(d).get("seed") for d in sent]):
            return False
    return metrics.get("candidate_seeds") == [base + i for i in range(len(entries))]


# ------------------------------------------------------------------ two records
def _task_means(rows: Iterable[Mapping[str, Any]]) -> "OrderedDict[str, Tuple[float, float]]":
    """Mean reward and pass rate per task. Callers must have ruled out duplicate rows."""
    acc: "OrderedDict[str, List[Tuple[float, bool]]]" = OrderedDict()
    for r in rows:
        acc.setdefault(r["task_id"], []).append((float(r["metrics"]["reward"]), r["metrics"]["passed"]))
    return OrderedDict((k, (stats.mean([x for x, _ in v]), sum(p for _, p in v) / len(v))) for k, v in acc.items())


def _differences(a: Any, b: Any, path: str) -> List[str]:
    if isinstance(a, Mapping) and isinstance(b, Mapping) and not is_unknown(a) and not is_unknown(b):
        return [d for k in sorted(set(a) | set(b)) for d in _differences(a.get(k), b.get(k), "%s.%s" % (path, k))]
    if canonical(plain(a)) == canonical(plain(b)):
        return []
    short = [json.dumps(plain(v), ensure_ascii=True)[:60] for v in (a, b)]
    return ["%s (%s vs %s)" % (path, *short)]


def _pair_reasons(a: ExperimentRecord, b: ExperimentRecord, ra: Sequence[Mapping[str, Any]], rb: Sequence[Mapping[str, Any]],
                  varying: str) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Why two sound records may not be paired, and the shared ids that stand for different tasks."""
    out: List[Dict[str, Any]] = []

    def add(code: str, severity: str, message: str, **details: Any) -> None:
        out.append(_reason(code, severity, message, **details))
    ca, cb = _map(a.config), _map(b.config)

    # --- the same tasks?
    ta, tb = ({t["id"]: t.get("sha256") for t in _tasks(e) or ()} for e in (a, b))
    ids_a, ids_b = ({r["task_id"] for r in rows} for rows in (ra, rb))
    common = ids_a & ids_b
    known = bool(common) and all(isinstance(ta.get(t), str) and isinstance(tb.get(t), str) for t in common)
    conflicts = sorted(t for t in common if isinstance(ta.get(t), str) and isinstance(tb.get(t), str) and ta[t] != tb[t])
    if conflicts:
        add("task_definitions_differ", UNPAIRED, "%d task id(s) stand for different tasks and were excluded: %s"
            % (len(conflicts), _some(map(repr, conflicts))), tasks=conflicts)
    if ids_a != ids_b:
        only = [_some(map(repr, sorted(x - y))) or "none" for x, y in ((ids_a, ids_b), (ids_b, ids_a))]
        add("task_sets_differ", UNPAIRED, "%d task(s) not present in both experiments were excluded (only in A: %s; only in B: %s)"
            % (len(ids_a ^ ids_b), *only), tasks=sorted(ids_a ^ ids_b))
    label = CAUTION if known and not conflicts else UNPAIRED       # equal definitions outweigh a different label
    if (a.dataset, a.dataset_version) != (b.dataset, b.dataset_version):
        add("dataset_differs", label, "experiments used different datasets/versions (%s@%s vs %s@%s)"
            % (a.dataset, a.dataset_version, b.dataset, b.dataset_version))
    sha_a, sha_b = ca.get("suite_sha256"), cb.get("suite_sha256")
    if sha_a and sha_b and sha_a != sha_b:
        add("suite_differs", label, "suite content hashes differ")
    if not known and not (sha_a and sha_a == sha_b):
        add("task_identity_unknown", UNPAIRED, "the records do not show that equal task ids mean equal tasks")
    grid_a, grid_b = ({(r["task_id"], r["repetition"]) for r in rows if r["task_id"] in common} for rows in (ra, rb))
    if grid_a != grid_b:
        add("repetitions_differ", UNPAIRED, "the experiments have different repetitions of the shared tasks (%d vs %d trials)"
            % (len(grid_a), len(grid_b)))
    for side, e in (("a", a), ("b", b)):
        if e.status != "completed":
            out.append(_reason("incomplete_run", UNPAIRED, "experiment %s is not complete (status %s)" % (side.upper(), e.status), side))
        lost = _map(_map(e.summary).get("trial_outcomes")).get(_outcomes.CANCELLED)
        if lost:
            out.append(_reason("cancelled_trials", UNPAIRED, "experiment %s leaves out %s cancelled trial(s), which may not be a random "
                               "selection: slow or difficult tasks are more likely to be cut short" % (side.upper(), lost), side))

    # --- the same seeds?
    rep_a, rep_b = ca.get("replication"), cb.get("replication")
    if rep_a != rep_b:
        if rep_a is None or rep_b is None:
            add("default_vs_replicated", UNPAIRED, "one experiment used the default seeds and the other replication %r"
                % (rep_b if rep_a is None else rep_a))
        else:
            add("replications_differ", UNPAIRED, "experiments are different replications (%r vs %r)" % (rep_a, rep_b))
    scheme_a, scheme_b = ca.get("seed_scheme"), cb.get("seed_scheme")
    if scheme_a != scheme_b:
        old = " Results recorded before per-task seeds share seeds across tasks, so their intervals and p-values may be too narrow." \
            if None in (scheme_a, scheme_b) else ""
        add("seed_schemes_differ", UNPAIRED, "experiments used different seed schemes (%s vs %s).%s"
            % (scheme_a or "not recorded", scheme_b or "not recorded", old))
    pa, pb = _plan(a), _plan(b)
    if not pa or not pb:
        add("seeds_not_recorded", UNPAIRED, "no seed plan is recorded for %s, so equal seeds cannot be shown"
            % ("both experiments" if not pa and not pb else "experiment A" if not pa else "experiment B"))
    else:
        other = sorted(t for t in common if pa.get(t) != pb.get(t))
        if other:
            add("seeds_differ", UNPAIRED, "the planned seeds differ for %d shared task(s): %s" % (len(other), _some(map(repr, other))))
        for side, c in (("a", ca), ("b", cb)):
            seeds = _map(c.get("seed_schedule"))
            if seeds.get("applied") is not True or _map(seeds.get("verification")).get("status") != "verified":
                out.append(_reason("seeds_not_verified", UNPAIRED, "experiment %s does not show that its planned seeds were used"
                                   % side.upper(), side))

    out += _condition_reasons(a, b, varying)
    if a.is_simulated or b.is_simulated:
        add("simulated", CAUTION, "at least one experiment is SIMULATED; the comparison does not measure real models")
    ha, hb = (e.hardware.to_dict() if e.hardware else {} for e in (a, b))
    if (ha.get("cpu_model"), ha.get("mem_total")) != (hb.get("cpu_model"), hb.get("mem_total")):
        add("hardware_differs", CAUTION, "experiments ran on different hardware; timing comparisons are invalid")
    ga, gb = (_map(_map(e.summary).get("model_memory")).get("status") for e in (a, b))
    if ga and gb and ga != gb:
        add("gpu_use_differs", CAUTION, "GPU memory of the model was %s in A and %s in B; timing comparisons may be invalid" % (ga, gb))
    if a.id == b.id:
        add("same_experiment", UNPAIRED, "this is one experiment compared with itself")
    return out, conflicts


def _condition_reasons(a: ExperimentRecord, b: ExperimentRecord, varying: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []

    def add(code: str, severity: str, message: str, **details: Any) -> None:
        out.append(_reason(code, severity, message, **details))
    ea, eb = (_map(_map(_map(e.config).get("manifest")).get("effective")) for e in (a, b))
    if not ea or not eb:
        add("conditions_not_recorded", UNPAIRED, "no manifest is recorded for %s, so equal sampling, evaluator and scoring settings "
            "cannot be shown" % ("both experiments" if not ea and not eb else "experiment A" if not ea else "experiment B"))
        ma, mb = (_map(_map(e.config).get("model_config")) for e in (a, b))         # older records name at least the model
        diff = [d for k in ("name", "provider", "digest", "quantization") for d in _differences(ma.get(k), mb.get(k), "model." + k)]
        if diff and varying != "model":
            add("model_differs", UNPAIRED, "the experiments used different models: " + _some(diff), differences=diff)
        return out

    def section(name: str) -> List[str]:
        va, vb = ea.get(name), eb.get(name)
        if name == "provider":                                    # the address says where, not what
            va, vb = ({k: v for k, v in _map(x).items() if k != "endpoint"} for x in (va, vb))
        if name == "sampling" and isinstance(va, Mapping) and isinstance(vb, Mapping):
            sa, sb = _map(va.get("sources")), _map(vb.get("sources"))
            drop = {"sources"}
            if varying == "optimizer":
                drop.add("temperatures")                          # set by the strategy, so part of what is compared
            else:
                drop |= {k for k in set(va) | set(vb) if all(x.get(k) in ("model file", "server") for x in (sa, sb))}
            va, vb = ({k: v for k, v in x.items() if k not in drop} for x in (va, vb))
        return _differences(va, vb, name)
    names = {"model": ("model", "provider", "sampling"), "optimizer": ("optimizer",)}
    for factor in FACTORS:
        for name in names[factor]:
            diff = section(name)
            if factor == varying and name != "sampling":
                continue
            if diff:
                add("%s_differs" % name, UNPAIRED, "%s settings differ, but the comparison is about the %s: %s"
                    % (name, varying, _some(diff)), differences=diff)
    if not any(section(n) for n in names[varying]) and not _differences(_map(ea.get("sampling")).get("temperatures"),
                                                                     _map(eb.get("sampling")).get("temperatures"), ""):
        add("nothing_varies", CAUTION, "both experiments have the same %s configuration; with equal seeds this is a repeat, "
            "not new evidence" % varying)
    for name in _INSTRUMENT:
        diff = _differences(ea.get(name), eb.get(name), name)
        if diff:
            add("%s_differs" % name, UNPAIRED, "%s settings differ, so the scores do not measure the same thing: %s"
                % (name, _some(diff)), differences=diff)

    # --- equal but unknown is not the same as equal
    for name in ("evaluator", "reward", "scoring") + (("optimizer",) if varying == "model" else ()):
        gaps = sorted({p for e in (ea, eb) for p in _find_unknown(e.get(name, {"unknown": "not recorded"}), name)})
        if gaps:
            add("%s_unknown" % name, UNPAIRED, "%s settings are not fully known: %s" % (name, _some(gaps)), settings=gaps)
    if varying != "model" and any(is_unknown(_map(e.get("model")).get(k, {"unknown": ""})) for e in (ea, eb) for k in ("name", "digest")):
        add("model_unknown", UNPAIRED, "the exact model is not known, so an equal model cannot be shown")
    gaps = sorted({p for e in (ea, eb) for n in ("sampling", "provider", "sandbox", "generator") for p in _find_unknown(e.get(n), n)})
    if varying == "optimizer":
        gaps += sorted({p for e in (ea, eb) for p in _find_unknown(e.get("optimizer"), "optimizer")})
    if gaps:
        add("settings_unknown", CAUTION, "settings that neither record could determine may differ: " + _some(gaps), settings=gaps)

    # --- things that make even a paired result easy to misread
    na, nb = (_map(e.get("optimizer")).get("max_candidates") for e in (ea, eb))
    if canonical(plain(na)) != canonical(plain(nb)):
        add("budgets_differ", CAUTION, "candidates per trial differ (%s vs %s), so the difference includes the effect of "
            "additional sampling" % (na, nb))
    if any("initial_state" in _map(e.get("optimizer")) for e in (ea, eb)):
        add("learning_strategy", CAUTION, "a strategy learned from task to task, so its tasks are not independent units; "
            "interval and p-value may be too narrow")
    order_a, order_b = ([t["id"] for t in _tasks(e) or ()] for e in (a, b))
    if order_a != order_b and set(order_a) == set(order_b):
        add("task_order_differs", CAUTION, "tasks ran in a different order")

    # --- the same code?
    xa, xb = (_map(_map(_map(e.config)["manifest"]).get("environment")) for e in (a, b))
    for name in ("evaluator", "reward", "sandbox", "generator") + (("provider",) if varying != "model" else ("optimizer",)):
        diff = _differences(_map(xa.get("components")).get(name), _map(xb.get("components")).get(name), name)
        if diff:
            add("implementation_differs", UNPAIRED, "the code of the %s differs: %s" % (name, _some(diff)), differences=diff)
    diff = _differences(_map(xa.get("software")).get("provider_version"), _map(xb.get("software")).get("provider_version"), "provider_version")
    if diff and varying != "model":
        add("model_server_differs", UNPAIRED, "the model server version differs: " + _some(diff), differences=diff)
    if _differences(_map(xa.get("forge_source")).get("package_sha256"), _map(xb.get("forge_source")).get("package_sha256"), ""):
        add("source_differs", CAUTION, "the FORGE source differs between the experiments")
    return out


def compare_experiments(a: ExperimentRecord, b: ExperimentRecord, trials_a, trials_b, *, varying: str = "optimizer",
                        seed: int = 0, tol: float = 1e-9) -> Dict[str, Any]:
    """Compare B against A over the tasks present in both, as far as the records allow.

    ``classification`` is ``paired``, ``unpaired`` or ``invalid`` (see the module docstring) and ``reasons`` says why;
    ``warnings`` has the same messages as text. ``varying`` declares the factor under study, ``"optimizer"`` or
    ``"model"``: it may differ, everything else must be shown to be equal.

    ``diff`` is mean(B - A) of per-task mean rewards. ``diff_ci95`` (Student's t over tasks), ``sign_test_p``
    (exact, two-sided, ties within ``tol`` dropped) and ``effect_size_dz`` are ``None`` unless the comparison is paired.
    An invalid comparison has no numbers at all. Fewer than ``stats.MIN_TASKS`` tasks add the caution ``few_tasks``; if all
    tasks differ by the same amount there is no interval (``no_interval``). ``interval_method`` names the method. ``seed`` has
    no effect any more, because the interval uses no random numbers.
    """
    if varying not in FACTORS:
        raise ValidationError("varying must be one of %s" % ", ".join(FACTORS))
    ra, rb = _rows(trials_a), _rows(trials_b)
    reasons = [dict(r, experiment=side, message="experiment %s: %s" % (side.upper(), r["message"]))
               for side, e, rows in (("a", a, ra), ("b", b, rb)) for r in check_results(e, rows)]
    sound = not reasons
    usable = [[r for r in rows if isinstance(r, dict) and isinstance(r.get("task_id"), str)
               and (not isinstance(r.get("metrics"), Mapping) or _outcomes.counts_in_averages(r))] for rows in (ra, rb)]
    pair, conflicts = _pair_reasons(a, b, *[[r for r in rows if type(r.get("repetition")) is int] for rows in usable], varying)
    reasons += pair
    for side, rows in (("a", ra), ("b", rb)):
        hit = Counter(filter(None, map(_outcomes.outage_in, rows)))
        if hit:
            reasons.append(_reason("infrastructure_failures", UNPAIRED, "experiment %s has %d trial(s) hit by an infrastructure failure "
                                   "(%s), which says nothing about the strategy and may not be random" % (side.upper(), sum(hit.values()),
                                   _some(sorted(hit))), side, codes=dict(hit)))
    if a.id == b.id and canonical(plain(ra)) != canonical(plain(rb)) and sound:
        reasons.append(_reason("identity_conflict", INVALID, "two different sets of results have the same experiment id"))
        sound = False
    ids_a, ids_b = ([*OrderedDict.fromkeys(r["task_id"] for r in rows)] for rows in usable)
    common = [t for t in ids_a if t in set(ids_b) and t not in conflicts]
    if sound and not common:
        reasons.append(_reason("no_common_tasks", UNPAIRED, "the experiments have no task in common"))
    severities = {r["severity"] for r in reasons}
    kind = INVALID if INVALID in severities else UNPAIRED if UNPAIRED in severities else PAIRED
    ci = None
    if kind == PAIRED:
        ma, mb = _task_means(usable[0]), _task_means(usable[1])
        ci = stats.mean_interval([mb[k][0] - ma[k][0] for k in common], -1.0, 1.0)
        note = stats.interval_note(len(common), ci is not None)
        if len(common) < stats.MIN_TASKS:
            reasons.append(_reason("few_tasks", CAUTION, "only %d task(s) were compared, fewer than %d%s" % (
                len(common), stats.MIN_TASKS, "; " + note if note else ""), tasks=len(common), min_tasks=stats.MIN_TASKS))
        elif note:
            reasons.append(_reason("no_interval", CAUTION, note, tasks=len(common)))

    result: Dict[str, Any] = OrderedDict()
    result["classification"] = kind
    result["varying"] = varying
    result["a"] = {"id": a.id, "name": a.name}
    result["b"] = {"id": b.id, "name": b.name}
    result["n_pairs"] = len(common) if kind != INVALID else 0
    result["excluded_tasks"] = sorted((set(ids_a) ^ set(ids_b)) | set(conflicts))
    result["warnings"] = [r["message"] for r in reasons]
    result["reasons"] = reasons
    result.update(OrderedDict.fromkeys(("mean_a", "mean_b", "diff", "diff_ci95", "interval_method", "wins_b", "wins_a", "ties", "sign_test_p",
                                        "effect_size_dz", "pass_rate_a", "pass_rate_b", "per_task")))
    if kind != PAIRED:
        log.warning("comparison of %s and %s is %s: %s", a.id, b.id, kind,
                    "; ".join(r["message"] for r in reasons if r["severity"] == kind))
    if kind == INVALID or not common:
        return result
    ma, mb = _task_means(usable[0]), _task_means(usable[1])
    xa, xb = [ma[k][0] for k in common], [mb[k][0] for k in common]
    wins_b = sum(1 for x, y in zip(xb, xa) if x - y > tol)
    wins_a = sum(1 for x, y in zip(xb, xa) if y - x > tol)
    result.update(mean_a=stats.mean(xa), mean_b=stats.mean(xb), diff=stats.mean([x - y for x, y in zip(xb, xa)]),
                  wins_b=wins_b, wins_a=wins_a, ties=len(common) - wins_a - wins_b,
                  pass_rate_a=stats.mean([ma[k][1] for k in common]), pass_rate_b=stats.mean([mb[k][1] for k in common]),
                  per_task=OrderedDict((k, {"a": ma[k][0], "b": mb[k][0], "diff": mb[k][0] - ma[k][0]}) for k in common))
    if kind == PAIRED:
        result.update(diff_ci95=[ci.low, ci.high] if ci else None, interval_method=stats.INTERVAL_METHOD if ci else None, sign_test_p=stats.sign_test_counts(wins_b, wins_a),
                      effect_size_dz=stats.paired_effect_size(xb, xa) if len(common) > 1 else None)
    return result


# ------------------------------------------------------------------ reading a results file
def _no_repeated_keys(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    double = [k for k, n in Counter(k for k, _ in pairs).items() if n > 1]
    if double:
        raise ValidationError("the file gives %r twice in one object, so what it says is ambiguous" % double[0])
    return dict(pairs)


def load_results(path: Union[str, "Any"]) -> Tuple[ExperimentRecord, List[Any]]:
    """Read a results file written by ``run_suite``, of any age, as (experiment, rows).

    The content is returned as it is, damaged or not: ``check_results`` and ``compare_experiments`` judge it. Only a file
    that cannot be read as one unambiguous results document raises ``ValidationError``."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh, object_pairs_hook=_no_repeated_keys)
    except (OSError, ValueError) as exc:
        if isinstance(exc, ForgeError):
            raise
        raise ValidationError("cannot read results file: %s" % exc) from exc
    if not isinstance(data, dict) or not str(data.get("schema", "")).startswith("forge.benchmark.results/"):
        raise ValidationError("not a FORGE results file")
    if not isinstance(data.get("experiment_id"), str) or not isinstance(data.get("rows"), list) or type(data.get("repetitions")) is not int:
        raise ValidationError("the results file has no usable experiment_id, repetitions or rows")
    dataset = _map(data.get("dataset"))

    def when(key: str, default: Optional[float]) -> Optional[float]:
        try:
            return datetime.fromisoformat(data[key]).timestamp()
        except (KeyError, TypeError, ValueError):
            return default
    try:
        hardware = HardwareProfile.from_dict(data["hardware"]) if data.get("hardware") else None
    except (ForgeError, TypeError, ValueError, AttributeError):
        hardware = None
    exp = ExperimentRecord(
        id=data["experiment_id"], name=str(data.get("name", "")), config=dict(_map(data.get("config"))), hardware=hardware,
        software=dict(_map(data.get("software"))), dataset=str(dataset.get("name", "")), dataset_version=str(dataset.get("version", "")),
        procedure=str(data.get("procedure", "")), repetitions=data["repetitions"], status=str(data.get("status", "")),
        summary=dict(_map(data.get("summary"))), limitations=[str(x) for x in data["limitations"]] if isinstance(data.get("limitations"), list) else [],
        is_simulated=bool(data.get("is_simulated")), created_at=when("created_at_utc", 0.0), finished_at=when("finished_at_utc", None))
    return exp, data["rows"]
