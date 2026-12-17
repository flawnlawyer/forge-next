"""Build the paper's figures from committed result/evidence files only.

    py -3.13 paper/make_figures.py

Every plotted number is read from benchmarks/results/*.json or evidence/**.json.
"""
import glob
import json
import os
import statistics

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "paper", "figures")
os.makedirs(OUT, exist_ok=True)

# validated categorical slots 1-3 (dataviz reference palette, light mode), text inks
SERIES = {"single": "#257de0", "best_of_n": "#f47230", "refine": "#00b894"}
LABEL = {"single": "single (budget 1, 3 reps)", "best_of_n": "best-of-4", "refine": "refine (budget 4)"}
TEXT, TEXT2, GRID = "#191919", "#666666", "#e6e6e6"

plt.rcParams.update({
    "font.family": "DejaVu Serif", "font.size": 8.5, "axes.edgecolor": TEXT2, "axes.labelcolor": TEXT,
    "xtick.color": TEXT2, "ytick.color": TEXT2, "axes.spines.top": False, "axes.spines.right": False,
    "svg.fonttype": "none",
})


def load_results():
    runs = {}
    for f in sorted(glob.glob(os.path.join(ROOT, "benchmarks", "results", "*.json"))):
        d = json.load(open(f, encoding="utf-8"))
        strategy = d["name"].rsplit("-", 1)[-1]
        per = {}
        for r in d["rows"]:
            per.setdefault(r["task_id"], []).append(r["metrics"]["reward"])
        runs[strategy] = {t: statistics.mean(v) for t, v in per.items()}
    return runs


def fig_per_task(runs):
    tasks = list(runs["single"])
    # order: tasks every strategy solved perfectly last, the interesting ones on top
    tasks.sort(key=lambda t: (min(runs[s][t] for s in runs), t), reverse=True)
    fig, ax = plt.subplots(figsize=(6.3, 5.2))
    offsets = {"single": -0.22, "best_of_n": 0.0, "refine": 0.22}
    for s in ("single", "best_of_n", "refine"):
        ys = [i + offsets[s] for i in range(len(tasks))]
        ax.scatter([runs[s][t] for t in tasks], ys, s=26, color=SERIES[s], label=LABEL[s],
                   edgecolors="white", linewidths=1.0, zorder=3)
    ax.set_yticks(range(len(tasks)))
    ax.set_yticklabels(tasks)
    ax.set_xlim(0.3, 1.03)
    ax.set_xlabel("reward (mean over repetitions)")
    ax.grid(axis="x", color=GRID, linewidth=0.6, zorder=0)
    ax.tick_params(axis="y", length=0)
    ax.legend(loc="lower left", frameon=False, fontsize=7.5)
    ax.set_title("Per-task reward on canvas-basic v1.0.0, qwen2.5-coder:1.5b (measured)",
                 fontsize=8.5, color=TEXT, loc="left")
    fig.tight_layout()
    fig.savefig(os.path.join(OUT, "fig_per_task.svg"))
    plt.close(fig)


def fig_cpu_overshoot():
    m0 = json.load(open(os.path.join(ROOT, "evidence", "m0", "win_experiments_ac_r3.json"), encoding="utf-8"))
    summ = m0["experiments"]["cpu_time_limit"]["per_process_after_assign_summary"]
    m0_over = [c - summ["limit_s"] for c in summ["cpu_s_when_stopped"]]
    sel = json.load(open(glob.glob(os.path.join(ROOT, "evidence", "resources", "win_limits_selftest_*.json"))[0],
                         encoding="utf-8"))
    forge_over = [run["checks"]["cpu_time"]["overshoot_s"] for run in sel["runs"]]
    labels = ["M0: per-process limit\n(set after assign, 3 of 5 fired)",
              "FORGE: job-wide limit before resume\n+ 20 ms supervisor"]
    vals = [statistics.mean(m0_over), statistics.mean(forge_over) if forge_over else 0.0]
    fig, ax = plt.subplots(figsize=(6.3, 1.9))
    ax.barh([1, 0], vals, height=0.5, color=[TEXT2, SERIES["single"]], zorder=3)
    for y, v, raw in ((1, vals[0], m0_over), (0, vals[1], forge_over)):
        ax.text(v + 0.03, y, "%.3f s (n=%d)" % (v, len(raw)), va="center", color=TEXT, fontsize=8)
    ax.set_yticks([1, 0])
    ax.set_yticklabels(labels)
    ax.set_xlabel("CPU-time overshoot past a 1.0 s / 0.5 s cap (s), Windows Job Objects")
    ax.set_xlim(0, 2.3)
    ax.grid(axis="x", color=GRID, linewidth=0.6, zorder=0)
    ax.tick_params(axis="y", length=0)
    fig.tight_layout()
    fig.savefig(os.path.join(OUT, "fig_cpu_overshoot.svg"))
    plt.close(fig)
    return m0_over, forge_over


if __name__ == "__main__":
    runs = load_results()
    fig_per_task(runs)
    print("cpu overshoot (m0, forge):", fig_cpu_overshoot())
    print("figures written to", OUT)
