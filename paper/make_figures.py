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
LABEL = {"single": "single (mean over seeds 0, 1, 2)", "best_of_n": "best-of-4", "refine": "refine (budget 4)"}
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


def _m0_cpu_trials():
    """Every M0 CPU-time trial: (condition, overshoot_s, fired) across all Windows runs."""
    conds = {"per_process_before": "Per-process limit,\nset before assign",
             "per_process_after": "Per-process limit,\nset after assign",
             "job_before": "Job-wide limit,\nset before assign",
             "job_after": "Job-wide limit,\nset after assign",
             "supervisor": "Supervisor only\n(20 ms poll)"}
    out = []
    for f in sorted(glob.glob(os.path.join(ROOT, "evidence", "m0", "win_experiments_*.json"))):
        d = json.load(open(f, encoding="utf-8"))
        e = d.get("experiments", {})
        for name, v in (e.get("cpu_time_limit", {}).get("variants") or {}).items():
            if "cpu_s_consumed" not in v:
                continue
            if name.startswith("per_process_limit_set_before"):
                c = "per_process_before"
            elif name.startswith("per_process_limit_set_after"):
                c = "per_process_after"
            elif name in ("job_wide_limit_set_before_assign", "job_wide_time_limit"):
                c = "job_before"          # v0.2 'job_wide_time_limit' was set before assignment
            elif name == "job_wide_limit_set_after_assign":
                c = "job_after"
            else:
                continue
            fired = str(v.get("outcome", "")).startswith("ENFORCED")
            out.append((c, v["cpu_s_consumed"] - v["limit_cpu_s"], fired))
        sv = e.get("supervisor_cpu_limit")
        if sv and sv.get("overshoot_s") is not None:
            out.append(("supervisor", sv["overshoot_s"], bool(sv.get("stopped_by_supervisor"))))
    return conds, out


def fig_cpu_overshoot():
    conds, trials = _m0_cpu_trials()
    sel = json.load(open(glob.glob(os.path.join(ROOT, "evidence", "resources", "win_limits_selftest_*.json"))[0],
                         encoding="utf-8"))
    forge_over = [run["checks"]["cpu_time"]["overshoot_s"] for run in sel["runs"]]
    order = ["per_process_before", "per_process_after", "job_before", "job_after", "supervisor", "forge"]
    labels = [conds.get(k) for k in order[:-1]] + ["FORGE: job-wide limit before\nresume + 20 ms supervisor"]
    fig, ax = plt.subplots(figsize=(6.3, 3.0))
    for row, key in enumerate(order):
        y = len(order) - 1 - row
        pts = [(o, f) for c, o, f in trials if c == key] if key != "forge" else [(o, True) for o in forge_over]
        color = SERIES["single"] if key == "forge" else TEXT2
        for i, (o, fired) in enumerate(pts):
            jitter = (i - (len(pts) - 1) / 2) * 0.07
            ax.scatter([o], [y + jitter], s=30, zorder=3, linewidths=1.2,
                       facecolors=color if fired else "white", edgecolors=color)
        n_f = sum(1 for _, f in pts if f)
        ax.text(4.15, y, "fired %d/%d" % (n_f, len(pts)), va="center", fontsize=7.5, color=TEXT)
    ax.set_yticks(range(len(order)))
    ax.set_yticklabels(list(reversed(labels)), fontsize=7.5)
    ax.set_xlim(-0.15, 4.0)
    ax.set_xlabel("CPU time consumed past the cap (s); hollow = limit never fired (child ran its full ~4 s spin)")
    ax.grid(axis="x", color=GRID, linewidth=0.6, zorder=0)
    ax.tick_params(axis="y", length=0)
    fig.tight_layout()
    fig.subplots_adjust(right=0.86)
    fig.savefig(os.path.join(OUT, "fig_cpu_overshoot.svg"))
    plt.close(fig)
    return trials, forge_over


if __name__ == "__main__":
    runs = load_results()
    fig_per_task(runs)
    print("cpu overshoot (m0, forge):", fig_cpu_overshoot())
    print("figures written to", OUT)


def fig_architecture():
    """Vector architecture diagram (Figure 1); boxes and arrows only, no data."""
    from matplotlib.patches import FancyArrowPatch, FancyBboxPatch
    fig, ax = plt.subplots(figsize=(6.3, 3.5))
    ax.set_xlim(0, 100)
    ax.set_ylim(0, 58)
    ax.axis("off")

    def box(x, y, w, h, title, sub="", fill="#f4f4f4", edge=TEXT2, bold=False):
        ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0.4,rounding_size=1.2",
                                    facecolor=fill, edgecolor=edge, linewidth=0.8))
        ax.text(x + w / 2, y + h - 2.6, title, ha="center", va="center", fontsize=7.4,
                fontweight="bold" if bold else "normal", color=TEXT)
        if sub:
            ax.text(x + w / 2, y + h / 2 - 1.8, sub, ha="center", va="center", fontsize=6.1, color=TEXT2,
                    linespacing=1.15)

    def arrow(x0, y0, x1, y1):
        ax.add_patch(FancyArrowPatch((x0, y0), (x1, y1), arrowstyle="-|>", mutation_scale=7,
                                     color=TEXT2, linewidth=0.7))

    # clients
    for x, t in ((6, "CLI"), (40, "Python SDK"), (74, "Dashboard")):
        box(x, 50, 20, 6, t)
        arrow(x + 10, 50, x + 10, 46.5)
    box(4, 40, 92, 6, "forge.api.Forge", "stable API · composition root", fill="#e8f0fb", edge=SERIES["single"], bold=True)
    # services row
    services = [("forge.runtime", "jobs · DAG · cancel\ncheckpoints · lock"), ("forge.resources", "monitor · budget\nadmission · limits"),
                ("forge.models", "Ollama · scripted\ncatalog · manager"), ("forge.storage", "SQLite: jobs, events,\nruns, experiments")]
    for i, (t, sub) in enumerate(services):
        x = 4 + i * 23.5
        box(x, 27, 21, 9.5, t, sub)
        arrow(x + 10.5, 40, x + 10.5, 36.9)
    # pipeline row
    stages = ["prompt", "generate", "extract", "sandbox", "evaluate", "reward"]
    ax.text(50, 22.2, "forge.optimize  (single · best-of-N · refine · bandit)  drives  forge.pipeline:",
            ha="center", fontsize=6.6, color=TEXT)
    for i, st in enumerate(stages):
        x = 4 + i * 15.6
        hl = st == "sandbox"
        box(x, 11, 13, 7, st, fill="#e8f0fb" if hl else "#f4f4f4", edge=SERIES["single"] if hl else TEXT2)
        if i:
            arrow(x - 2.4, 14.5, x - 0.2, 14.5)
    ax.text(4 + 3 * 15.6 + 6.5, 6.6, "Chromium worker in a\nWindows Job Object", ha="center", fontsize=6.1,
            color=SERIES["single"], linespacing=1.15)
    ax.text(4 + 4.5 * 15.6 + 6.5, 6.6, "checks · image metrics\nweighted reward", ha="center", fontsize=6.1,
            color=TEXT2, linespacing=1.15)
    arrow(50, 27, 50, 23.8)
    fig.savefig(os.path.join(OUT, "fig_architecture.svg"), bbox_inches="tight")
    plt.close(fig)


if __name__ == "__main__":
    fig_architecture()
