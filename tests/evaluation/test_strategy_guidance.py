"""The facts docs/research/COMPARING_STRATEGIES.md and the paper correction draft rely on. No model, no browser."""
import glob
import hashlib
import json
import re
from pathlib import Path

import pytest

from forge.contracts.types import EvalResult
from forge.evaluation import load_results, run_suite
from forge.evaluation.stats import sign_test_counts
from forge.models import ScriptedProvider
from forge.optimize import BestOfN, IterativeRefinement, PromptBandit, SingleShot

from eval_fakes import MemStore
from test_manifest import HW, INFO, pipeline
from test_optimizer_isolation import suite

ROOT = Path(__file__).resolve().parents[2]
GUIDE = (ROOT / "docs/research/COMPARING_STRATEGIES.md").read_text(encoding="utf-8")
DRAFT = (ROOT / "docs/reviews/paper-statistics-correction.md").read_text(encoding="utf-8")
EPS = 1e-9
V1 = {"forge.html": "fc321697324c696563ae112320a6dd58c3ce30233e803b99c38bbcabc8155b1f",
      "forge.pdf": "f4d93ffe04a65395fc8f72288fdd374413086a5dd890d15d9b0285cc0189a08d"}


@pytest.fixture(scope="module")
def published():
    out = {}
    for name in ("single", "best_of_n", "refine"):
        path, = glob.glob(str(ROOT / "benchmarks" / "results" / ("*-%s.json" % name)))
        out[name] = {(r["task_id"], r["repetition"]): r["metrics"] for r in load_results(path)[1]}
    return out


def by_task(rows, key, reps):
    tasks = sorted({t for t, _ in rows})
    return {t: sum(float(rows[t, r][key]) for r in reps) / len(reps) for t in tasks}


def mean_diff(a, b):
    return sum(a[t] - b[t] for t in b) / len(b)


@pytest.mark.parametrize("name", ["best_of_n", "refine"])
def test_published_one_candidate_trials_are_the_single_shot_trial(published, name):
    single, rows = published["single"], published[name]
    same = [t for t, r in rows if rows[t, r]["candidates"] == 1]
    assert len(rows) == 24 and len(same) == 17
    for t in same:
        for key in ("reward", "passed", "completion_tokens"):
            assert rows[t, 0][key] == single[t, 0][key], (t, key)
        assert rows[t, 0]["passed"]
    assert sum(m["candidates"] for m in rows.values()) == {"best_of_n": 43, "refine": 31}[name]


@pytest.mark.parametrize("key,start,later,total", [
    ("passed", "+0.111", {"best_of_n": "+0.083", "refine": "+0.083"}, {"best_of_n": "+0.194", "refine": "+0.194"}),
    ("reward", "+0.092", {"best_of_n": "+0.041", "refine": "+0.037"}, {"best_of_n": "+0.133", "refine": "+0.129"}),
])
def test_published_difference_splits_as_documented(published, key, start, later, total):
    mean, seed0 = by_task(published["single"], key, range(3)), by_task(published["single"], key, [0])
    assert "%+.3f" % mean_diff(seed0, mean) == start
    for name in later:
        got = by_task(published[name], key, [0])
        assert "%+.3f" % mean_diff(got, seed0) == later[name]
        assert "%+.3f" % mean_diff(got, mean) == total[name]
        assert all(got[t] >= seed0[t] - EPS for t in got)                # never below its own first candidate
    rows = {label: re.search(r"^\|[^|]*%s[^|]*\|(.*)\|$" % label, GUIDE, re.M).group(1).replace("*", "").split("|")
            for label in ("Starting from seed 0", "Everything after", "Published total")}
    column = 0 if key == "passed" else 1
    for i, name in enumerate(("best_of_n", "refine")):
        assert [rows[k][2 * i + column].strip() for k in rows] == [start, later[name], total[name]]


def test_published_better_and_worse_counts(published):
    mean, seed0 = by_task(published["single"], "passed", range(3)), by_task(published["single"], "passed", [0])
    varied = {t for t in mean if 0 < mean[t] < 1}
    solved = {}
    for name in ("best_of_n", "refine"):
        got = by_task(published[name], "passed", [0])
        better, worse = {t for t in got if got[t] > mean[t] + EPS}, {t for t in got if got[t] < mean[t] - EPS}
        assert (len(better), len(worse)) == (12, 1)
        assert sum(published[name][t, 0]["candidates"] == 1 for t in better) == 10
        assert better | worse == varied and len(varied) == 13            # a pass or fail cannot tie with 1/3 or 2/3
        solved[name] = {t for t in got if got[t] > seed0[t]}
    assert solved == {"best_of_n": {"flag-stripes", "seeded-stars"}, "refine": {"flag-stripes", "sine-wave"}}
    assert (sum(seed0[t] > mean[t] + EPS for t in mean), sum(seed0[t] < mean[t] - EPS for t in mean)) == (10, 3)
    assert sum(seed0.values()) == 17


class Recorder(ScriptedProvider):
    def __init__(self):
        super().__init__()
        self.requests = []

    def generate(self, request, **kw):
        self.requests.append(request)
        return super().generate(request, **kw)


class ByCall:
    """Reward of candidate i of each task, from a list."""
    name = "by-call"

    def __init__(self, rewards):
        self.rewards, self.n = rewards, {}

    def evaluate(self, task, candidate):
        i = self.n[task.id] = self.n.get(task.id, -1) + 1
        v = self.rewards[i % len(self.rewards)]
        return EvalResult(score=v, passed=v >= 1.0,
                          components=dict.fromkeys(("executed", "checks", "visual", "safety", "efficiency"), v))


def requests(optimizer, budget, rewards=(0.1,), tasks=2, **kw):
    p, st = Recorder(), MemStore()
    run_suite(pipeline(p, evaluator=ByCall(list(rewards))), suite("t", tasks), optimizer=optimizer, budget=budget, model_info=INFO,
              hardware=HW, store=st, **kw)
    return p.requests, st.trials


def sent(request):
    return request.prompt, request.system, request.seed, request.temperature, request.max_tokens


def test_all_strategies_start_with_the_single_shot_request():
    single = [sent(r) for r in requests(SingleShot(), 1)[0]]
    assert len(single) == 2
    for optimizer in (BestOfN(4, threshold=1.01), IterativeRefinement(max_rounds=3, patience=4)):
        got = [sent(r) for r in requests(optimizer, 4)[0]]
        assert len(got) == 8 and [got[0], got[4]] == single


def test_reward_never_falls_below_the_first_candidate():
    for rewards in ((0.6, 0.1, 0.2, 0.3), (0.1, 0.9, 0.2, 0.3), (0.4,)):
        first = requests(SingleShot(), 1, rewards)[1]
        for optimizer in (BestOfN(4), IterativeRefinement()):
            for a, b in zip(first, requests(optimizer, 4, rewards)[1]):
                assert b.metrics["reward"] >= a.metrics["reward"]


def test_threshold_above_one_turns_off_early_stopping():
    assert len(requests(BestOfN(4), 4, (1.0,), tasks=1)[0]) == 1
    assert len(requests(BestOfN(4, threshold=1.01), 4, (1.0,), tasks=1)[0]) == 4


@pytest.mark.parametrize("rewards,n", [((0.5, 0.4, 0.3, 0.2), 4), ((0.5, 0.4, 1.0, 0.2), 3)])
def test_documented_feedback_comparison_differs_only_in_the_prompt(rewards, n):
    plain = requests(BestOfN(4, temperatures=(0.2,)), 4, rewards, tasks=1)[0]
    feedback = requests(IterativeRefinement(max_rounds=3, patience=4), 4, rewards, tasks=1)[0]
    assert len(plain) == len(feedback) == n
    assert [sent(r)[2:] for r in plain] == [sent(r)[2:] for r in feedback]
    assert len({r.prompt for r in plain}) == 1
    assert all(r.prompt != plain[0].prompt for r in feedback[1:])


def test_thompson_replications_share_the_arm_choices_but_not_the_model_seeds():
    def run(seed=0, **kw):
        got = requests(PromptBandit(algorithm="thompson", seed=seed), 1, (0.5,), tasks=12, **kw)[0]
        return [(r.prompt, r.system) for r in got], {r.seed for r in got}
    default, r2, other = run(), run(replication="r2"), run(seed=1)
    assert default[0] == r2[0] and not default[1] & r2[1]
    assert other[0] != default[0]


def test_arithmetic_in_the_guide():
    assert round(1 - 0.5 ** 4, 2) == 0.94 and "that is 0.94" in GUIDE
    assert round(sign_test_counts(6, 0), 3) == 0.031 and "0.031" in GUIDE


def text_of(path):
    return " ".join(re.sub(r"<[^>]+>", "", (ROOT / path).read_text(encoding="utf-8")).split())


def test_correction_quotes_version_1_and_version_2_no_longer_says_it():
    table = DRAFT.split("## Other sentences", 1)[1].split("## Suggested note", 1)[0]
    quotes = re.findall(r'^\| §\S+ \| "([^"]+)" \|', table, re.M)
    assert len(quotes) == 7
    old, new = text_of("paper/versions/v1/forge.html"), text_of("paper/forge.html")
    assert all(q in old for q in quotes), [q for q in quotes if q not in old]
    still_true = "half as many samples on the tasks it ultimately failed"            # correct, but needed its reason
    assert [q for q in quotes if q in new and q != still_true] == []


def test_paper_version_2_keeps_the_measurements_and_withdraws_the_inference():
    old, new = text_of("paper/versions/v1/forge.html"), text_of("paper/forge.html")
    for measured in ("59.7%", "79.2%", "pass@3 = 83.3%", "0.194", "0.133", "0.129", "0.820", "0.953", "0.949", "43 (20 on 5 tasks)",
                     "31 (10 on 5 tasks)", "0.708", "0.597"):
        assert measured in old and measured in new, measured
    for inference in ("0.097 to 0.306", "0.069 to 0.306", "gives p = 0.0034", "(paired sign test p = 0.003)"):
        assert inference in old and inference not in new, inference
    for said in ("Version 2, 28 December 2026", "We withdraw them", "have not run it", "Thompson-sampling bandit therefore share", "two of the seven"):
        assert said in new, said
    assert "It has not been run" in " ".join(GUIDE.split())


def test_paper_version_2_corrects_the_network_claims():
    old, new = (" ".join(text_of(p).split()) for p in ("paper/versions/v1/forge.html", "paper/forge.html"))
    for wrong in ("it never reaches a Python eval, a shell or the host network", "Every request other than the harness page is aborted",
                  "removing the network from the browser context is an invariant. Asking"):
        assert wrong in old and wrong not in new, wrong
    vectors = json.loads((ROOT / "evidence/f1/vectors-v0.1.0rc1.json").read_text(encoding="utf-8"))
    escaped = [v for v in vectors.values() if v["hits"]]
    assert len(vectors) == 37 and len(escaped) == 6 and not any(v["blocked"] for v in escaped) and all(v["check"] == [True] for v in escaped)
    assert "with 37 vectors found six that connected to a local listener" in new


def test_paper_version_1_is_unchanged():
    """Hashes of the files under tag v0.1.0rc1, with line endings as in Git."""
    got = {p: hashlib.sha256((ROOT / "paper/versions/v1" / p).read_bytes().replace(b"\r\n", b"\n") if p.endswith("html") else
                             (ROOT / "paper/versions/v1" / p).read_bytes()).hexdigest() for p in V1}
    assert got == V1
