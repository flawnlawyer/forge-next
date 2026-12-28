"""Concurrent benchmarks through ``Forge``: real optimizers and pipeline, seeds read from the provider's requests."""
import json
import threading

import pytest

from core_fakes import (FakeArtifacts, FakeEvaluator, FakeMonitor, FakeOptimizer, FakeReward, FakeSandbox, OpenAdmission,
                        fake_config)
from forge.api import Forge
from forge.contracts.errors import ValidationError
from forge.contracts.registry import REGISTRY
from forge.contracts.types import JobState
from forge.evaluation import trial_seed
from forge.models import ScriptedProvider

WAIT_S = 20
CODE = "```js\nctx.fillRect(0,0,1,1)\n```"


def write_suite(tmp_path, who, n=3):
    path = tmp_path / (who + ".json")
    path.write_text(json.dumps({"format": 1, "name": who, "version": "1.0.0", "description": "t", "references": {},
                                "tasks": [{"id": "%s-%d" % (who, i), "prompt": "draw <%s-%d>" % (who, i), "checks": ["1"],
                                           "category": "c"} for i in range(n)]}), encoding="utf-8")
    return str(path)


def task_of(request):
    return request.prompt.split("<", 1)[1].split(">", 1)[0]


@pytest.fixture
def forge(tmp_path):
    made = []

    def make(respond=None, home="h", **kw):
        provider = ScriptedProvider(respond or (lambda request: CODE))
        config = fake_config(tmp_path / home)
        config.extra = {"optimize": {n: {"threshold": 2.0} for n in ("best_of_n", "bandit")}}    # no early stop
        artifacts = FakeArtifacts(tmp_path / home / "artifacts")
        f = Forge(config, provider=provider, sandbox=FakeSandbox(artifacts), monitor=FakeMonitor(), artifacts=artifacts,
                  admission=OpenAdmission(), evaluator=FakeEvaluator(), reward=FakeReward(), registry=REGISTRY,
                  telemetry=False, **kw)
        made.append(f)
        return f, provider
    yield make
    for f in made:
        f.close()


def sent(provider, who):
    return [(task_of(r), r.seed) for r in list(provider.calls) if task_of(r).startswith(who)]


def planned(who, n, reps, budget):
    return [("%s-%d" % (who, t), trial_seed("%s-%d" % (who, t), r) + i)
            for r in range(reps) for t in range(n) for i in range(budget)]


def saved(f, job):
    rec = f.wait(job.id, timeout=WAIT_S)
    assert rec.state is JobState.SUCCEEDED, rec.error
    exp = f.experiment(rec.result["experiment_id"])
    with open(exp.summary["results_file"], encoding="utf-8") as fh:
        data = json.load(fh)
    assert data["experiment_id"] == exp.id
    return exp, data


@pytest.mark.parametrize("strategy", ["best_of_n", "bandit"])
def test_queued_benchmarks_interleave_without_mixing_seeds(forge, tmp_path, strategy):
    meet = threading.Barrier(2, timeout=WAIT_S)

    def respond(request):
        meet.wait()                       # neither benchmark's call returns before the other's has arrived
        return CODE
    f, provider = forge(respond)
    jobs = {w: f.submit_benchmark(write_suite(tmp_path, w), strategy=strategy, budget=3, repetitions=2) for w in "ab"}
    for who, job in jobs.items():
        exp, data = saved(f, job)
        assert sent(provider, who) == planned(who, 3, 2, 3)
        assert data["dataset"]["name"] == who
        assert [(r["task_id"], s) for r in data["rows"] for s in r["metrics"]["candidate_seeds"]] == sent(provider, who)
        assert [t.metrics for t in f.trials(exp.id)] == [r["metrics"] for r in data["rows"]]


def test_queued_benchmark_that_starts_first_and_finishes_last(forge, tmp_path):
    started, release = threading.Event(), threading.Event()

    def respond(request):
        if task_of(request) == "a-0" and not started.is_set():
            started.set()
            assert release.wait(WAIT_S)
        return CODE
    f, provider = forge(respond)
    ja = f.submit_benchmark(write_suite(tmp_path, "a"), strategy="best_of_n", budget=3)
    assert started.wait(WAIT_S)
    jb = f.submit_benchmark(write_suite(tmp_path, "b", 2), strategy="best_of_n", budget=2)
    eb, db = saved(f, jb)
    assert f.job(ja.id).state is JobState.RUNNING
    release.set()
    ea, da = saved(f, ja)
    assert ea.finished_at >= eb.finished_at and ea.id != eb.id
    for who, data, n, budget in (("a", da, 3, 3), ("b", db, 2, 2)):
        assert sent(provider, who) == planned(who, n, 1, budget)
        assert data["dataset"]["name"] == who and data["config"]["budget"] == budget
        assert [r["task_id"] for r in data["rows"]] == ["%s-%d" % (who, i) for i in range(n)]


def test_task_running_beside_a_benchmark_keeps_its_own_seeds(forge, tmp_path):
    meet = threading.Barrier(2, timeout=WAIT_S)

    def respond(request):
        meet.wait()
        return CODE
    f, provider = forge(respond)
    bench = f.submit_benchmark(write_suite(tmp_path, "a", 2), strategy="best_of_n", budget=3)
    task = f.submit_task("draw <task>", strategy="best_of_n", budget=6)
    saved(f, bench)
    assert f.wait(task.id, timeout=WAIT_S).state is JobState.SUCCEEDED
    assert sent(provider, "a") == planned("a", 2, 1, 3)
    assert [s for _, s in sent(provider, "task")] == [0, 1, 2, 3, 4, 5]


def test_benchmark_neither_uses_nor_changes_what_the_bandit_learned(forge, tmp_path):
    path = write_suite(tmp_path, "a", 4)

    def arms(f):
        exp = f.benchmark(path, strategy="bandit", budget=2)
        return [c.prompt_variant for t in f.trials(exp.id) for c in f.store.get_run(t.run_id).candidates]
    clean = arms(forge(home="clean")[0])
    assert len(clean) == 8 and len(set(clean)) > 1
    f, _ = forge(home="used")
    for _ in range(3):
        f.run_task("draw <x>", strategy="bandit", budget=2)
    learned = f._get_optimizer("bandit").state_dict()
    assert learned["total_pulls"] == 6                          # ordinary tasks still learn
    assert arms(f) == arms(f) == clean
    assert f._get_optimizer("bandit").state_dict() == learned
    f.close()                                                   # saves <home>/state/bandit.json
    again, _ = forge(home="used")
    assert arms(again) == clean                                 # not started from the saved file either
    assert again._get_optimizer("bandit").state_dict() == learned


def test_unknown_or_unisolatable_strategy_fails_clearly(forge, tmp_path):
    class NoFresh:
        name = "mine"

        def optimize(self, *a, **k):
            raise AssertionError("must not run")
    mine = FakeOptimizer("ok")
    f, provider = forge(optimizers={"mine": NoFresh(), "ok": mine})
    path = write_suite(tmp_path, "a")
    with pytest.raises(ValidationError, match="unknown strategy"):
        f.benchmark(path, strategy="nope")
    with pytest.raises(ValidationError, match="no fresh"):
        f.benchmark(path, strategy="mine")
    job = f.submit_benchmark(path, strategy="mine")
    rec = f.wait(job.id, timeout=WAIT_S)
    assert rec.state is JobState.FAILED and "no fresh" in str(rec.error)
    assert provider.calls == [] and f.experiments() == []
    f.benchmark(path, strategy="ok")
    assert mine.calls == 0 and len(provider.calls) == 3         # ran, on a new object


def test_queued_benchmarks_record_their_own_configuration(forge, tmp_path):
    """Requested as submitted, effective as run, and each manifest belongs to its own experiment."""
    f, provider = forge()
    f.config.pipeline.strategy = "best_of_n"                    # the default used when none is asked for
    a = f.submit_benchmark(write_suite(tmp_path, "a"), budget=2)
    b = f.submit_benchmark(write_suite(tmp_path, "b", 2), strategy="bandit", budget=3, repetitions=2)
    (ea, da), (eb, db) = saved(f, a), saved(f, b)
    ma, mb = da["config"]["manifest"], db["config"]["manifest"]
    assert ma == ea.config["manifest"] and mb == eb.config["manifest"] and ma["config_fingerprint"] != mb["config_fingerprint"]
    assert ma["requested"]["arguments"] == {"suite": "file", "strategy": None, "budget": 2, "repetitions": 1, "model": None}
    assert ma["effective"]["optimizer"]["name"] == "best_of_n" and ma["effective"]["optimizer"]["threshold"] == 2.0
    assert ma["effective"]["model"]["name"] == "fake-coder"
    assert mb["effective"]["optimizer"]["initial_state"]["total_pulls"] == 0
    for m, data, who, n in ((ma, da, "a", 3), (mb, db, "b", 2)):
        assert [t["id"] for t in m["effective"]["tasks"]] == ["%s-%d" % (who, i) for i in range(n)]
        assert str(tmp_path) not in json.dumps(m)
        sent_seeds = [c["effective"]["seed"] for r in data["rows"] for c in r["metrics"]["candidate_requests"]]
        assert sent_seeds == [s for _, s in sent(provider, who)]
        assert m["effective"]["sampling"]["num_threads"] == 1   # what the governor in core_fakes recommends


@pytest.mark.parametrize("built_in_code", [False, True])
def test_duplicate_task_ids_fail_the_job_and_leave_no_result(forge, tmp_path, monkeypatch, built_in_code):
    path = write_suite(tmp_path, "a", 2)
    if built_in_code:                                           # past the check that suite files get when they are loaded
        import forge.evaluation as ev
        suite = ev.load_suite(path)
        suite.tasks.append(suite.tasks[0])
        monkeypatch.setattr(ev, "load_suite", lambda name: suite)
    else:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
        doc["tasks"].append(dict(doc["tasks"][0], prompt="another"))
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
    f, provider = forge()
    with pytest.raises(ValidationError, match="duplicate task id.*'a-0'"):
        f.benchmark(path, strategy="best_of_n", budget=2)
    rec = f.wait(f.submit_benchmark(path, strategy="best_of_n", budget=2).id, timeout=WAIT_S)
    assert rec.state is JobState.FAILED and "'a-0'" in str(rec.error) and rec.result is None
    assert provider.calls == [] and f.experiments() == []
    assert not list(tmp_path.rglob("results/*"))
