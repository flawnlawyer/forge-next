"""Comparisons are paired, unpaired (inspect only) or invalid (damaged record), and say why."""
import copy
import glob
import json
import logging
import os
import random
import re
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest

from forge.contracts.errors import JobCancelled, ValidationError
from forge.contracts.types import EvalResult
from forge.evaluation import WeightedReward, check_results, compare_experiments, load_results, render_markdown, run_suite
from forge.evaluation._manifest import fingerprint
from forge.evaluation import benchmark as bm
from forge.evaluation import stats
from forge.models import ScriptedProvider
from forge.optimize import BestOfN, PromptBandit, SingleShot
from forge.sandbox import FakeSandbox

from eval_fakes import FakeGenerator, MemArtifacts, MemStore
from test_manifest import CODE, HW, INFO, pipeline
from test_optimizer_isolation import suite

ROOT = Path(__file__).resolve().parents[2]
PUBLISHED = {re.search(r"1\.5b-(\w+)\.json", p).group(1): p for p in glob.glob(str(ROOT / "benchmarks" / "results" / "*.json"))}
A = [[0.2, 0.4], [0.5, 0.5], [0.1, 0.1], [0.9, 0.9], [0.3, 0.3]]
B = [[0.8, 0.8], [1.0, 1.0], [0.1, 0.1], [1.0, 1.0], [0.6, 0.6]]
INFERENCE = ("diff_ci95", "sign_test_p", "effect_size_dz")
NUMBERS = INFERENCE + ("diff", "mean_a", "mean_b", "wins_a", "wins_b", "ties", "pass_rate_a", "pass_rate_b", "per_task")


class Evaluator:
    """Gives each trial its reward from a table, and describes itself like the built-in one."""
    name = "table"

    def __init__(self, table, strictness=1):
        self.table, self.strictness, self.seen = table, strictness, Counter()

    def effective_config(self):
        return {"name": self.name, "strictness": self.strictness}

    def evaluate(self, task, candidate):
        n = self.seen[task.id]
        self.seen[task.id] += 1
        v = self.table[int(task.id[1:])][n % len(self.table[0])]
        return EvalResult(score=v, passed=v >= 1.0, components=dict.fromkeys(("executed", "checks", "visual", "safety", "efficiency"), v))


def experiment(table=A, *, s=None, evaluator=None, optimizer="single", budget=1, repetitions=2, info=INFO, results_dir=None,
               replication=None, cancel=None, name="run", **models):
    if optimizer == "single":
        optimizer = SingleShot()
    st = MemStore()
    g = pipeline(ScriptedProvider(), evaluator=evaluator or Evaluator(table), **models)
    exp = run_suite(g, s or suite("t", len(table)), optimizer=optimizer, budget=budget, repetitions=repetitions, model_info=info,
                    hardware=HW, store=st, replication=replication, cancel=cancel, name=name,
                    results_dir=str(results_dir) if results_dir else None)
    return exp, st.trials


def compare(a, b, **kw):
    r = compare_experiments(a[0], b[0], a[1], b[1], **kw)
    assert r["warnings"] == [x["message"] for x in r["reasons"]]
    kinds = {x["severity"] for x in r["reasons"]}
    assert r["classification"] == ("invalid" if "invalid" in kinds else "unpaired" if "unpaired" in kinds else "paired")
    json.dumps(r, allow_nan=False)
    if r["classification"] != "paired":
        assert all(r[k] is None for k in INFERENCE)
    if r["classification"] == "invalid":
        assert all(r[k] is None for k in NUMBERS) and r["n_pairs"] == 0
    return r


def codes(r, severity=None):
    return {x["code"] for x in r["reasons"] if severity in (None, x["severity"])}


@pytest.fixture(scope="module")
def base():
    return experiment(A)


# ------------------------------------------------------------------ paired
def test_paired_statistics(base):
    r = compare(base, experiment(B, optimizer=BestOfN(threshold=0.0)))
    assert r["classification"] == "paired" and r["varying"] == "optimizer" and r["n_pairs"] == 5 and r["excluded_tasks"] == []
    # per-task a: .3,.5,.1,.9,.3 ; b: .8,1,.1,1,.6 ; diffs .5,.5,0,.1,.3
    assert r["diff"] == pytest.approx(0.28)
    assert r["mean_a"] == pytest.approx(0.42) and r["mean_b"] == pytest.approx(0.70)
    assert r["wins_b"] == 4 and r["wins_a"] == 0 and r["ties"] == 1
    assert r["sign_test_p"] == pytest.approx(2 / 16)
    assert r["diff_ci95"][0] <= 0.28 <= r["diff_ci95"][1]
    assert r["effect_size_dz"] > 0
    assert codes(r) == {"simulated", "few_tasks"}                               # a scripted model, which the result must keep saying


def test_a_file_compares_like_the_run_that_wrote_it(tmp_path):
    runs = [experiment(A, results_dir=tmp_path, name="a"), experiment(B, optimizer=BestOfN(threshold=0.0), results_dir=tmp_path, name="b")]
    files = [load_results(e.summary["results_file"]) for e, _ in runs]
    assert compare(*files) == compare(*runs) == compare(files[0], runs[1])
    assert compare(*files)["classification"] == "paired" and all(check_results(*f) == [] for f in files)


def test_same_configuration_twice_is_a_repeat_and_says_so(base):
    r = compare(base, experiment(A))
    assert r["classification"] == "paired" and "nothing_varies" in codes(r, "caution")
    assert compare(base, base)["classification"] == "unpaired" and "same_experiment" in codes(compare(base, base))


@pytest.mark.parametrize("other,code", [
    (dict(optimizer=BestOfN(threshold=0.0), budget=3), "budgets_differ"),
    (dict(optimizer=PromptBandit(threshold=0.0)), "learning_strategy"),
])
def test_cautions_do_not_change_the_class(base, other, code):
    r = compare(base, experiment(B, **other))
    assert r["classification"] == "paired" and code in codes(r, "caution") and r["sign_test_p"] is not None


def test_task_order_is_a_caution(base):
    s = suite("t", 5)
    s.tasks = s.tasks[::-1]
    r = compare(base, experiment(A, s=s))
    assert r["classification"] == "paired" and "task_order_differs" in codes(r, "caution")


# ------------------------------------------------------------------ unpaired
def _with_task(**change):
    s = suite("t", 5)
    s.tasks[2] = replace(s.tasks[2], **change)
    return s


OTHER = {
    "different replications": (dict(replication="r1"), dict(replication="r2"), "replications_differ"),
    "default and replicated": ({}, dict(replication="r1"), "default_vs_replicated"),
    "model": ({}, dict(info=replace(INFO, digest="d2")), "model_differs"),
    "unknown model": (dict(info=None), dict(info=None), "model_unknown"),
    "sampling": ({}, dict(max_tokens=99), "sampling_differs"),
    "evaluator": ({}, dict(evaluator=Evaluator(A, strictness=2)), "evaluator_differs"),
    "repetitions": ({}, dict(repetitions=1), "repetitions_differ"),
    "task missing": ({}, dict(s=suite("t", 4)), "task_sets_differ"),
    "task definition": ({}, dict(s=_with_task(prompt="another prompt")), "task_definitions_differ"),
    "look-alike task id": ({}, dict(s=_with_task(id="t2 ")), "task_sets_differ"),
}


@pytest.mark.parametrize("case", sorted(OTHER))
def test_incompatible_runs_are_described_but_not_tested(case):
    first, second, code = OTHER[case]
    a, b = experiment(A, **first), experiment(B if "evaluator" not in second else A, **second)
    assert check_results(*a) == check_results(*b) == []                   # both records are sound
    for r in (compare(a, b), compare(b, a)):
        assert r["classification"] == "unpaired" and code in codes(r, "unpaired"), r["warnings"]
        assert r["diff"] is not None and r["mean_a"] is not None and r["per_task"]


def test_reward_weights_and_sandbox():
    class Slow(FakeSandbox):
        pass
    a = experiment(A)
    g = pipeline(ScriptedProvider(), evaluator=Evaluator(A), reward=WeightedReward({"checks": 1.0}))
    h = pipeline(ScriptedProvider(), evaluator=Evaluator(A), sandbox=Slow(artifacts=MemArtifacts()))
    for gen, code in ((g, "reward_differs"), (h, "sandbox_differs")):
        st = MemStore()
        e = run_suite(gen, suite("t", 5), optimizer=SingleShot(), repetitions=2, model_info=INFO, hardware=HW, store=st)
        r = compare(a, (e, st.trials))
        assert r["classification"] == "unpaired" and code in codes(r, "unpaired")


def test_equal_replication_identifier_alone_never_pairs():
    a = experiment(A, replication="r1")
    assert compare(a, experiment(B, replication="r1", optimizer=BestOfN(threshold=0.0)))["classification"] == "paired"
    for other in (dict(evaluator=Evaluator(A, strictness=2)), dict(max_tokens=99), dict(info=replace(INFO, digest="d2")),
                  dict(repetitions=1), dict(s=_with_task(prompt="x"))):
        r = compare(a, experiment(A, replication="r1", **other))
        assert r["classification"] == "unpaired" and not codes(r) & {"replications_differ", "default_vs_replicated"}


def test_a_shared_id_for_two_tasks_is_left_out_of_the_numbers(base):
    r = compare(base, experiment(B, s=_with_task(prompt="another prompt")))
    assert r["excluded_tasks"] == ["t2"] and "t2" not in r["per_task"] and r["n_pairs"] == 4


def test_equal_task_definitions_outweigh_another_suite_label(base):
    s = suite("t", 5)
    s.version, s.sha256 = "2.0.0", "0" * 64
    r = compare(base, experiment(B, s=s, optimizer=BestOfN(threshold=0.0)))
    assert r["classification"] == "paired" and {"dataset_differs", "suite_differs"} <= codes(r, "caution")


def test_seeds_that_were_not_verified(base):
    class Silent(ScriptedProvider):
        def generate(self, request, on_token=None):
            from forge.models import observe_deliveries
            with observe_deliveries(lambda d: None):
                return super().generate(request, on_token)
    st = MemStore()
    e = run_suite(pipeline(Silent(), evaluator=Evaluator(A)), suite("t", 5), optimizer=SingleShot(), repetitions=2, model_info=INFO,
                  hardware=HW, store=st)
    assert "seeds_not_verified" in codes(compare(base, (e, st.trials)), "unpaired")


def test_incomplete_run_can_be_inspected(base):
    calls = []
    b = experiment(A, cancel=lambda: calls.append(1) or len(calls) > 7)
    assert b[0].status == "cancelled" and check_results(*b) == []
    r = compare(base, b)
    assert r["classification"] == "unpaired" and {"incomplete_run", "repetitions_differ"} <= codes(r) and r["diff"] is not None


@pytest.mark.parametrize("where,code", [
    (("components", "evaluator", "file_sha256"), "implementation_differs"), (("components", "provider", "file_sha256"), "implementation_differs"),
    (("software", "provider_version"), "model_server_differs"), (("forge_source", "package_sha256"), None)])
def test_other_code_or_model_server(base, where, code):
    b = copy.deepcopy(experiment(A))
    d = b[0].config["manifest"]["environment"]
    for k in where[:-1]:
        d = d[k]
    d[where[-1]] = "something else"
    r = compare(base, b)
    assert code in codes(r, "unpaired") if code else r["classification"] == "paired" and "source_differs" in codes(r, "caution")


def test_factor_under_study_is_declared():
    a, b = experiment(A), experiment(B, info=replace(INFO, name="m2", digest="d2", details={"parameters": {"top_k": 9}}))
    assert compare(a, b)["classification"] == "unpaired"
    r = compare(a, b, varying="model")
    assert r["classification"] == "paired" and r["varying"] == "model"
    both = experiment(B, info=replace(INFO, digest="d2"), optimizer=BestOfN(threshold=0.0))
    assert "optimizer_differs" in codes(compare(a, both, varying="model"), "unpaired")
    assert "sampling_differs" in codes(compare(a, experiment(B, info=replace(INFO, digest="d2"), max_tokens=9), varying="model"), "unpaired")
    with pytest.raises(ValidationError, match="varying"):
        compare(a, b, varying="everything")


def test_components_that_do_not_describe_themselves_cannot_be_shown_equal():
    runs = []
    for _ in "ab":
        st = MemStore()
        runs.append((run_suite(FakeGenerator(lambda t, s: (0.5, False)), suite("t", 5), hardware=HW, store=st, model_info=INFO), st.trials))
    assert "evaluator_unknown" in codes(compare(*runs), "unpaired")


# ------------------------------------------------------------------ published results
def test_published_results_are_sound_but_cannot_be_shown_to_be_paired():
    """They have no manifest or seed plan, and three repetitions against one. The differences still match BENCHMARKS.md."""
    single = load_results(PUBLISHED["single"])
    for name, diff, passes in (("best_of_n", 0.133, 0.194), ("refine", 0.129, 0.194)):
        other = load_results(PUBLISHED[name])
        assert check_results(*single) == check_results(*other) == []
        r = compare(single, other)
        assert r["classification"] == "unpaired" and r["n_pairs"] == 24
        assert {"conditions_not_recorded", "seeds_not_recorded", "repetitions_differ"} == codes(r, "unpaired")
        assert r["diff"] == pytest.approx(diff, abs=5e-4) and r["pass_rate_b"] - r["pass_rate_a"] == pytest.approx(passes, abs=5e-4)


@pytest.mark.parametrize("name", sorted(PUBLISHED))
def test_published_results_load_and_render_as_published(name):
    text = render_markdown(*load_results(PUBLISHED[name]))
    with open(PUBLISHED[name][:-5] + ".md", encoding="utf-8") as fh:
        assert text.replace("| Configuration fingerprint | not recorded |\n", "") == fh.read()


# ------------------------------------------------------------------ damaged files
def _copy_row(d):
    d["rows"].append(copy.deepcopy(d["rows"][0]))


def _merge_duplicate(d):
    """What a suite with a repeated id left behind: both rows, and a summary that already averages them."""
    row = copy.deepcopy(d["rows"][0])
    row["metrics"]["reward"], row["metrics"]["passed"] = 0.0, False
    d["rows"].append(row)
    rows = [dict(r, repetition=i) for i, r in enumerate(d["rows"])]            # distinct keys, so that it can be computed at all
    d["summary"].update({k: v for k, v in bm.summarize_trials(rows).items() if k in d["summary"]})
    d["summary"]["trials_planned"] = d["summary"]["trials_completed"] = len(rows)


def _hide_duplicate(d):
    _copy_row(d)
    d["rows"][-1]["repetition"] = d["repetitions"]


def _set(path, value):
    def change(d):
        for k in path[:-1]:
            d = d[k]
        d[path[-1]] = value
    return change


def _swap_rewards(d):
    """Two tasks exchange their rewards, so that the overall mean stays right."""
    hi = next(r for r in d["rows"] if r["metrics"]["reward"] == max(x["metrics"]["reward"] for x in d["rows"]))["metrics"]
    lo = next(r for r in d["rows"] if r["metrics"]["reward"] == min(x["metrics"]["reward"] for x in d["rows"]))["metrics"]
    assert hi["reward"] != lo["reward"]
    hi["reward"], lo["reward"] = lo["reward"], hi["reward"]


ANY_AGE = {
    "row twice": (_copy_row, "duplicate_rows"),
    "duplicate already merged in the summary": (_merge_duplicate, "duplicate_rows"),
    "duplicate under another repetition": (_hide_duplicate, "unplanned_repetitions"),
    "row removed": (lambda d: d["rows"].pop(), "missing_rows"),
    "all rows removed": (lambda d: d["rows"].clear(), "missing_rows"),
    "reward changed": (_set(("rows", 0, "metrics", "reward"), 0.123), "summary_contradicts_rows"),
    "rewards swapped": (_swap_rewards, "summary_contradicts_rows"),
    "summary changed": (_set(("summary", "mean_reward"), 0.999), "summary_contradicts_rows"),
    "summary no number": (_set(("summary", "pass_rate"), "high"), "summary_contradicts_rows"),
    "row of another experiment": (_set(("rows", 0, "experiment_id"), "exp-other"), "foreign_rows"),
    "row no record": (_set(("rows", 0), "text"), "malformed_rows"),
    "row without task": (lambda d: d["rows"][0].pop("task_id"), "malformed_rows"),
    "row without reward": (_set(("rows", 0, "metrics", "reward"), None), "malformed_rows"),
    "reward as text": (_set(("rows", 0, "metrics", "reward"), "1.0"), "malformed_rows"),
    "passed as text": (_set(("rows", 0, "metrics", "passed"), "false"), "malformed_rows"),
    "negative repetition": (_set(("rows", 0, "repetition"), -1), "malformed_rows"),
    "scripted model called real": (lambda d: (d.update(is_simulated=False), d["rows"][0]["metrics"].update(provider="scripted")),
                                   "simulation_hidden"),
    "per-task summary no table": (_set(("summary", "per_task"), [1]), "summary_contradicts_rows"),
    "metrics missing": (_set(("rows", 0, "metrics"), None), "malformed_rows"),
}


def _rename_task(d):
    d["rows"][0]["task_id"] = d["rows"][5]["task_id"] = "t0x"


def _duplicate_task_in_manifest(d):
    m = d["config"]["manifest"]
    m["effective"]["tasks"].append(copy.deepcopy(m["effective"]["tasks"][0]))
    m["config_fingerprint"] = fingerprint(m["effective"])


NEW_ONLY = {
    "manifest edited": (_set(("config", "manifest", "effective", "evaluator", "strictness"), 2), "manifest_altered"),
    "manifest gone": (_set(("config", "manifest"), None), "manifest_altered"),
    "tasks no list": (_set(("config", "manifest", "effective", "tasks"), "t0"), "manifest_altered"),
    "duplicate task in the manifest": (_duplicate_task_in_manifest, "duplicate_tasks"),
    "task renamed in the rows": (_rename_task, "unknown_tasks"),
    "replication relabelled": (_set(("config", "replication"), "r2"), "seeds_contradict"),
    "replication relabelled with its scheme": (lambda d: d["config"].update(replication="r2", seed_scheme="per-task-replication-v1"),
                                               "seeds_contradict"),
    "planned seed changed": (_set(("config", "seed_schedule", "base_seeds", "t0"), [1, 2]), "seeds_contradict"),
    "row seed changed": (_set(("rows", 0, "metrics", "repetition_seed"), 1), "seeds_contradict"),
    "row replication changed": (_set(("rows", 0, "metrics", "replication"), "r9"), "seeds_contradict"),
    "row audit failed": (_set(("rows", 0, "metrics", "seed_audit", "status"), "mismatch"), "seeds_contradict"),
    "delivered seed changed": (_set(("rows", 0, "metrics", "seed_audit", "candidates", 0, "delivered", 0, "seed"), 1), "seeds_contradict"),
    "delivery removed": (_set(("rows", 0, "metrics", "seed_audit", "candidates", 0, "delivered"), []), "seeds_contradict"),
    "candidate seed changed": (_set(("rows", 0, "metrics", "candidate_seeds"), [1]), "seeds_contradict"),
    "seed plan no table": (_set(("config", "seed_schedule", "base_seeds", "t0"), None), "seeds_contradict"),
}


def _damage(source, change, tmp_path):
    with open(source, encoding="utf-8") as fh:
        data = json.load(fh)
    change(data)
    path = tmp_path / "damaged.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _check_damaged(path, code, other):
    before = path.read_bytes()
    damaged = load_results(path)                                       # still readable
    assert code in {p["code"] for p in check_results(*damaged)}, check_results(*damaged)
    for r in (compare(damaged, other), compare(other, damaged)):
        assert r["classification"] == "invalid" and code in codes(r, "invalid")
    text = render_markdown(*damaged)                                   # and can still be shown, marked
    assert "DAMAGED RECORD" in text and "## Per task" in text
    assert path.read_bytes() == before and load_results(path)[1] == damaged[1]      # nothing was repaired


@pytest.mark.parametrize("name", ["single", "best_of_n"])
@pytest.mark.parametrize("case", sorted(ANY_AGE))
def test_damaged_published_file(case, name, tmp_path):
    change, code = ANY_AGE[case]
    _check_damaged(_damage(PUBLISHED[name], change, tmp_path), code, load_results(PUBLISHED["refine"]))


@pytest.fixture(scope="module")
def new_file(tmp_path_factory):
    return experiment(A, results_dir=tmp_path_factory.mktemp("new"))[0].summary["results_file"]


@pytest.mark.parametrize("case", sorted(ANY_AGE) + sorted(NEW_ONLY))
def test_damaged_new_file(case, new_file, base, tmp_path):
    change, code = {**ANY_AGE, **NEW_ONLY}[case]
    _check_damaged(_damage(new_file, change, tmp_path), code, base)


@pytest.mark.parametrize("path,value", [
    (("repetitions",), 10 ** 30), (("limitations",), 5), (("summary",), None), (("summary", "reward_ci95"), [1]), (("summary", "pass_at_k"), "x"),
    (("summary", "generation_tokens_per_s"), 3), (("config", "model_config"), []), (("config",), None), (("hardware",), "?"),
    (("rows", 0, "metrics", "reward"), 10 ** 400)])
def test_absurd_values_are_survived(path, value, new_file, tmp_path):
    """The first one made the check run practically for ever; the others broke loading or rendering."""
    exp, rows = load_results(_damage(new_file, _set(path, value), tmp_path))
    assert "## Per task" in render_markdown(exp, rows)
    compare((exp, rows), experiment(A))


def test_random_damage_never_crashes_or_hides_simulation(new_file, tmp_path):
    with open(new_file, encoding="utf-8") as fh:
        clean = json.load(fh)
    other, rng = experiment(B, optimizer=BestOfN(threshold=0.0)), random.Random(7)
    for _ in range(150):
        data = copy.deepcopy(clean)
        node = data
        while True:
            key = rng.choice(list(node) if isinstance(node, dict) else range(len(node)))
            if not isinstance(node[key], (dict, list)) or not node[key] or rng.random() < 0.2:
                break
            node = node[key]
        node[key] = rng.choice([None, 0, -1, 1.5, True, "x", [], {}, [None], {"a": 1}, 10 ** 30])
        path = tmp_path / "z.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        try:
            damaged = load_results(path)
        except ValidationError:
            continue
        render_markdown(*damaged)
        r = compare(damaged, other)
        assert r["classification"] == "invalid" or "simulated" in codes(r)


def test_duplicates_are_named_and_never_averaged(tmp_path):
    exp, rows = load_results(_damage(PUBLISHED["best_of_n"], _merge_duplicate, tmp_path))
    problem = next(p for p in check_results(exp, rows) if p["code"] == "duplicate_rows")
    assert problem["details"]["duplicates"] == [["solid-fill", 0, 2]] and "'solid-fill' repetition 0 (2 rows)" in problem["message"]
    assert len(rows) == 25
    with pytest.raises(ValidationError, match="duplicate rows for task 'solid-fill'"):
        bm.summarize_trials(rows)


def test_one_id_for_two_results_is_invalid(base):
    b = copy.deepcopy(experiment(B))
    b[0].id = base[0].id
    for t in b[1]:
        t.experiment_id = base[0].id
    assert "identity_conflict" in codes(compare(base, b), "invalid")


def test_damage_outweighs_every_other_difference(tmp_path):
    damaged = load_results(_damage(PUBLISHED["single"], _copy_row, tmp_path))
    r = compare(damaged, experiment(A))
    assert r["classification"] == "invalid" and {"task_sets_differ", "seeds_not_recorded"} <= codes(r, "unpaired")


def test_result_that_is_not_paired_is_logged(base, caplog):
    with caplog.at_level(logging.WARNING):
        compare(base, experiment(A, replication="r1"))
    assert "is unpaired" in caplog.text and "default seeds" in caplog.text


@pytest.mark.parametrize("text,match", [
    ("{", "cannot read"), ("[]", "not a FORGE results file"), ('{"schema": "other/1"}', "not a FORGE results file"),
    ('{"schema": "forge.benchmark.results/1", "rows": []}', "no usable experiment_id"),
    ('{"schema": "forge.benchmark.results/1", "rows": [], "rows": [1]}', "'rows' twice")])
def test_files_that_are_no_results(text, match, tmp_path):
    path = tmp_path / "x.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValidationError, match=match):
        load_results(path)
    with pytest.raises(ValidationError, match="cannot read"):
        load_results(os.path.join(str(tmp_path), "missing.json"))


def test_a_record_with_the_older_crash_rule_is_not_paired_with_a_new_one(monkeypatch):
    """F3 changed what ``executed`` means, so scores from before and after must not be compared as equals."""
    from forge.evaluation import DefaultEvaluator
    new = experiment(evaluator=DefaultEvaluator())
    now = DefaultEvaluator.effective_config
    monkeypatch.setattr(DefaultEvaluator, "effective_config", lambda self: {k: v for k, v in now(self).items() if k != "executed"})
    old = experiment(evaluator=DefaultEvaluator(), optimizer=BestOfN(threshold=0.0))
    r = compare(old, new)
    assert r["classification"] == "unpaired" and "evaluator_differs" in codes(r)
