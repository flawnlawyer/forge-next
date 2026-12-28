#!/usr/bin/env python3
"""SIMULATION: how often does a 95% interval for a mean over few tasks miss the true mean? (audit finding F7)

    py -3.13 tools/interval_coverage.py --out evidence/f7/interval_coverage.json

Tasks are drawn independently from a population whose mean is known, so every miss is known. No model, browser or
benchmark is run. Needs NumPy (extra ``vision``). Methods:

* ``percentile``      percentile bootstrap over tasks, FORGE's method up to 0.1.0rc2
* ``student_t``       mean +/- t(n - 1) * s / sqrt(n)
* ``expanded``        percentile bootstrap at wider levels that undo its small-sample narrowness (Hesterberg 2015)
* ``bootstrap_t``     studentised bootstrap; resamples without spread are left out

Per cell: ``miss`` = share of simulated samples whose interval does not contain the true mean, ``no_spread`` = share of
samples in which all tasks are equal (every method then gives an interval of width 0), ``miss_with_spread`` = misses among
the other samples, ``width`` = mean width among those.
"""
from __future__ import annotations

import argparse
import glob
import json
import math
import platform
import sys
import time
from collections import defaultdict
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from forge.evaluation import stats  # noqa: E402

SIZES = (2, 3, 4, 5, 6, 8, 10, 12, 15, 20, 24, 30)
METHODS = ("percentile", "student_t", "expanded", "bootstrap_t")
EPS = 1e-12


def published():
    """Per-task mean rewards of the published runs: used only as realistic population shapes, never as an estimate."""
    out = {}
    for path in sorted(glob.glob(str(ROOT / "benchmarks" / "results" / "20261217T*.json"))):
        data, tasks = json.loads(Path(path).read_text(encoding="utf-8")), defaultdict(list)
        for row in data["rows"]:
            tasks[row["task_id"]].append(row["metrics"]["reward"])
        out[data["config"]["optimizer"]] = {t: sum(v) / len(v) for t, v in tasks.items()}
    return out


def populations():
    runs = published()
    single = next(v for k, v in runs.items() if k in ("single", "none"))
    best = runs["best_of_n"]
    return {
        "difference, normal": None,
        "difference, mostly ties": [0.0] * 7 + [0.5, -0.5, 0.0],
        "difference, one-sided": [0.0] * 8 + [0.6, 0.6],
        "difference, shape of best_of_n - single as published": [best[t] - single[t] for t in sorted(single)],
        "reward, shape of single as published": [single[t] for t in sorted(single)],
        "pass rate 0.6": [1.0] * 6 + [0.0] * 4,
        "pass rate 0.8": [1.0] * 8 + [0.0] * 2,
    }


def simulate(rng, population, n, sims, resamples):
    if population is None:
        x, truth = rng.normal(0.0, 0.25, (sims, n)), 0.0
    else:
        values = np.asarray(population)
        x, truth = values[rng.integers(0, len(values), (sims, n))], float(values.mean())
    mean, sd = x.mean(1), x.std(1, ddof=1)
    t = stats.t_quantile(0.975, n - 1)
    limits = {"student_t": (mean - t * sd / math.sqrt(n), mean + t * sd / math.sqrt(n))}
    boot_mean, boot_t = np.empty((sims, resamples)), np.empty((sims, resamples))
    for i in range(sims):
        pick = x[i][rng.integers(0, n, (resamples, n))]
        boot_mean[i] = pick.mean(1)
        spread = pick.std(1, ddof=1)
        with np.errstate(divide="ignore", invalid="ignore"):
            boot_t[i] = np.where(spread > EPS, (boot_mean[i] - mean[i]) * math.sqrt(n) / spread, np.nan)
    limits["percentile"] = tuple(np.percentile(boot_mean, [2.5, 97.5], axis=1))
    level = 100 * 0.5 * math.erfc(math.sqrt(n / (n - 1)) * t / math.sqrt(2))
    limits["expanded"] = tuple(np.percentile(boot_mean, [level, 100 - level], axis=1))
    some = sd > EPS
    boot_t[~some] = 0.0
    q_low, q_high = np.nanpercentile(boot_t, [2.5, 97.5], axis=1)
    limits["bootstrap_t"] = (mean - q_high * sd / math.sqrt(n), mean - q_low * sd / math.sqrt(n))
    cell = {"no_spread": float((~some).mean())}
    for name in METHODS:
        low, high = limits[name]
        missed = (truth < low - 1e-9) | (truth > high + 1e-9)
        cell[name] = {"miss": round(float(missed.mean()), 5), "miss_with_spread": round(float(missed[some].mean()), 5),
                      "width": round(float((high - low)[some].mean()), 5)}
    return cell


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--sims", type=int, default=2000)
    ap.add_argument("--resamples", type=int, default=1000)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--out")
    args = ap.parse_args()
    t0, cells = time.perf_counter(), []
    for p, (name, population) in enumerate(populations().items()):
        for n in SIZES:
            rng = np.random.default_rng([args.seed, p, n])
            cells.append({"population": name, "tasks": n, **simulate(rng, population, n, args.sims, args.resamples)})
    result = {"kind": "SIMULATION, no model or browser was run", "nominal_miss": 0.05, "sims": args.sims, "resamples": args.resamples,
              "seed": args.seed, "monte_carlo_standard_error_at_nominal": round(math.sqrt(0.05 * 0.95 / args.sims), 5),
              "python": platform.python_version(), "numpy": np.__version__, "seconds": round(time.perf_counter() - t0, 1),
              "populations": {k: v if v is None else [round(x, 6) for x in v] for k, v in populations().items()}, "cells": cells}
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8", newline="\n")
    for key in ("miss", "miss_with_spread"):
        print("\n%s (%%), nominal 5" % key)
        print("%-54s %5s %9s" % ("population", "tasks", "no spread") + "".join("%13s" % m for m in METHODS))
        for c in cells:
            print("%-54s %5d %9.1f" % (c["population"], c["tasks"], 100 * c["no_spread"])
                  + "".join("%13.1f" % (100 * c[m][key]) for m in METHODS))
    print("%.1f s" % result["seconds"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
