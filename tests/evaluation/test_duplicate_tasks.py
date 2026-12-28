"""Duplicate task ids are refused before anything runs: seeds, rows and statistics are all keyed by task id."""
import copy
import hashlib
import json
from dataclasses import replace

import pytest

from forge.contracts.errors import ValidationError
from forge.evaluation import load_suite, run_suite, trial_seed
from forge.evaluation import benchmark as bm
from forge.evaluation.tasks import BenchmarkSuite, parse_suite

from eval_fakes import FakeGenerator, ListSink, MemStore
from test_optimizer_isolation import HW, STRATEGIES, suite


def built(*tasks):
    """A suite made in code, which never passes through ``parse_suite``."""
    return BenchmarkSuite(name="mine", version="1.0.0", description="", tasks=list(tasks), references={})


A, B, C = suite("t", 3).tasks
DUPLICATES = {
    "same object": built(A, B, A),
    "equal definition": built(A, B, copy.deepcopy(A)),
    "different definition": built(A, B, replace(C, id=A.id, prompt="something else", width=64)),
    "only the duplicate": built(A, A),
    "from a loaded suite": replace(load_suite("smoke"), tasks=load_suite("smoke").tasks * 2),
}


@pytest.mark.parametrize("strategy", [None, "best_of_n", "ucb1"])
@pytest.mark.parametrize("case", sorted(DUPLICATES))
def test_regression_duplicates_in_a_suite_built_in_code_were_run_and_merged(case, strategy, tmp_path):
    """Before: status "completed", the same seeds twice, and both tasks averaged into one."""
    gen, store, sink, results = FakeGenerator(lambda t, s: (0.5, False)), MemStore(), ListSink(), tmp_path / "results"
    built_optimizers = []

    def factory():
        built_optimizers.append(1)
        return STRATEGIES[strategy]()
    with pytest.raises(ValidationError, match="duplicate task id") as err:
        run_suite(gen, DUPLICATES[case], optimizer_factory=factory if strategy else None, budget=2, repetitions=2,
                  hardware=HW, store=store, sink=sink, results_dir=str(results))
    assert repr(DUPLICATES[case].tasks[0].id) in str(err.value)
    assert gen.calls == [] and built_optimizers == []                                  # nothing ran
    assert store.experiments == {} and store.trials == [] and store.runs == {}         # nothing was recorded
    assert sink.events == [] and not results.exists()                                  # no "running" file, no journal


def test_error_names_every_duplicate_and_its_positions():
    with pytest.raises(ValidationError) as err:
        run_suite(FakeGenerator(None), built(A, B, A, C, B, A), hardware=HW)
    assert "'t0' at tasks[0], tasks[2], tasks[5]; 't1' at tasks[1], tasks[4]" in str(err.value)
    assert "t2" not in str(err.value) and "repetitions" in str(err.value)
    assert err.value.details["duplicate_task_ids"] == {"t0": [0, 2, 5], "t1": [1, 4]}


def test_long_lists_are_cut_in_the_message_but_complete_in_the_details():
    tasks = [replace(A, id="x%02d" % i) for i in range(30)]
    with pytest.raises(ValidationError) as err:
        run_suite(FakeGenerator(None), built(*tasks * 7), hardware=HW)
    assert "30 duplicate task id(s)" in str(err.value) and "and 20 more" in str(err.value) and len(str(err.value)) < 1500
    assert len(err.value.details["duplicate_task_ids"]) == 30 and len(err.value.details["duplicate_task_ids"]["x29"]) == 7


def test_duplicate_in_a_suite_file_is_still_refused_when_loading(tmp_path):
    t = {"id": "a", "prompt": "p", "checks": ["1"], "category": "c"}
    doc = {"format": 1, "name": "s", "version": "1.0.0", "description": "", "tasks": [t, dict(t, prompt="q")], "references": {}}
    with pytest.raises(ValidationError, match="duplicate task id 'a'"):
        parse_suite(doc)
    path = tmp_path / "s.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(ValidationError, match="duplicate task id 'a'"):
        load_suite(str(path))


def test_ids_are_compared_exactly_because_nothing_normalises_them():
    """Look-alikes stay separate from the seed to the row and the statistics, so they do not merge."""
    ids = ["a", "A", "a ", " a", "\u00e9", "e\u0301", "a\n"]          # the two e-acute forms differ only by Unicode normalisation
    store = MemStore()
    exp = run_suite(FakeGenerator(lambda t, s: (0.5, False)), built(*[replace(A, id=i) for i in ids]), hardware=HW, store=store)
    assert [t.task_id for t in store.trials] == ids and list(exp.summary["per_task"]) == ids
    assert exp.config["seed_schedule"]["base_seeds"] == {i: [trial_seed(i, 0)] for i in ids}
    assert len({t.metrics["seed"] for t in store.trials}) == len(ids)


@pytest.mark.parametrize("bad", [None, 7, "", ["a"]])
def test_ids_that_are_no_names_are_refused_before_any_call(bad, tmp_path):
    gen = FakeGenerator(None)
    with pytest.raises(ValidationError, match="task_id must be a non-empty string"):
        run_suite(gen, built(A, replace(B, id=bad), replace(C, id=bad) if bad != "" else C), hardware=HW, results_dir=str(tmp_path))
    assert gen.calls == [] and list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("name,digest", [          # recorded with the source before duplicates were refused
    ("canvas-basic", "907aec5327fdbdeef2e6f0e96e92d2f707ad67675575aacaf6d5c152b9bff48e"),
    ("smoke", "0c8436a4d630f69aa95159ab850432a607ab77212089e41916be8627f0b3c823")])
def test_seeds_of_built_in_suites_are_unchanged(name, digest):
    s = load_suite(name)
    assert hashlib.sha256(json.dumps(bm._seed_schedule(s.task_ids, 5, 5)).encode()).hexdigest() == digest
    store = MemStore()
    run_suite(FakeGenerator(lambda t, s: (0.5, False)), s, repetitions=2, hardware=HW, store=store)
    assert [(t.task_id, t.metrics["seed"]) for t in store.trials] == [(i, trial_seed(i, r)) for r in range(2) for i in s.task_ids]
