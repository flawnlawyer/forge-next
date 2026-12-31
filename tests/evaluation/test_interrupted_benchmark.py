"""A benchmark whose process died must not look active, and its successor must name it (audit F5)."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "api"))

from core_fakes import make_forge  # noqa: E402

from forge.contracts import errors as e  # noqa: E402
from forge.contracts.types import Event, ExperimentRecord, JobRecord, JobSpec, JobState, TrialRecord  # noqa: E402
from forge.evaluation import load_results, render_markdown  # noqa: E402
from forge.storage import SQLiteStore  # noqa: E402

CHILD = r'''
import os, sys, time
from pathlib import Path
home, mode = Path(sys.argv[1]), sys.argv[2]
from core_fakes import FakePipeline, make_forge

class Pipeline(FakePipeline):
    calls = 0
    def generate_candidate(self, task, **kw):
        Pipeline.calls += 1
        if Pipeline.calls == 4:
            if mode == "kill":
                os._exit(9)
            (home / "busy").write_text("x")
            while not (home / "go").exists():
                time.sleep(0.02)
        return super().generate_candidate(task, **kw)

f = make_forge(home, start_runtime=mode == "kill", pipeline_factory=Pipeline)
if mode == "kill":
    f.wait(f.submit_benchmark("smoke", repetitions=2).id, timeout=60)
else:                                              # like `forge bench run`: no job, no runtime lock
    print(f.benchmark("smoke", repetitions=2).status, flush=True)
f.close()
'''


def child(home, mode):
    # sys.path and not PYTHONPATH, which the Python of the portable kit ignores
    paths = "import sys; sys.path[:0] = %r\n" % [str(ROOT / "src"), str(ROOT / "tests" / "api")]
    return subprocess.Popen([sys.executable, "-c", paths + CHILD, str(home), mode], text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def test_killed_benchmark_is_marked_and_linked(tmp_path):
    proc = child(tmp_path, "kill")
    _, err = proc.communicate(timeout=60)
    assert proc.returncode == 9, err[-2000:]
    f = make_forge(tmp_path)
    try:
        job = f.wait(f.jobs()[0].id, timeout=30)
        assert job.state is JobState.SUCCEEDED and job.attempts == 2
        second, first = f.experiments()
        assert first.status == "interrupted" and first.summary == {} and first.finished_at is None
        assert len(f.trials(first.id)) == 3                       # the partial rows are kept
        assert first.config["execution"]["job_id"] == job.id and first.config["execution"]["attempt"] == 1
        assert any("Interrupted" in x and "3 finished trial(s)" in x for x in first.limitations)

        assert second.status == "completed" and len(f.trials(second.id)) == 10
        run = second.config["execution"]
        assert (run["job_id"], run["attempt"]) == (job.id, 2)
        assert run["earlier_experiments"] == [{"id": first.id, "status": "interrupted"}]
        assert first.id in render_markdown(second, f.trials(second.id))
        journals = list((tmp_path / "results").glob("*.journal.jsonl"))
        assert len(journals) == 1
        assert json.loads(journals[0].read_text(encoding="utf-8").splitlines()[0])["experiment_id"] == first.id
        exp, rows = load_results(second.summary["results_file"])
        assert exp.config["execution"] == run and len(rows) == 10
        assert not list((tmp_path / "running").glob("*"))
        marked = f.events(kind="benchmark.interrupted")
        assert [x.data["experiment_id"] for x in marked] == [first.id]
    finally:
        f.close()


def test_benchmark_of_another_live_process_is_left_alone(tmp_path):
    proc = child(tmp_path, "hold")
    try:
        deadline = time.monotonic() + 60
        while not (tmp_path / "busy").exists():
            assert proc.poll() is None and time.monotonic() < deadline, proc.stderr.read()[-2000:]
            time.sleep(0.02)
        f = make_forge(tmp_path)                                  # owns the runtime lock, and recovers
        try:
            assert f.runtime.started and f.runtime_error is None
            assert [x.status for x in f.experiments()] == ["running"]
            (tmp_path / "go").write_text("x")
            out, err = proc.communicate(timeout=60)
            assert out.strip() == "completed", err[-2000:]
            assert [x.status for x in f.experiments()] == ["completed"]
        finally:
            f.close()
    finally:
        proc.kill()
        proc.communicate(timeout=30)


def _running(store, exp_id, **config):
    store.put_experiment(ExperimentRecord(id=exp_id, name="old", config=config))
    store.add_trial(TrialRecord(experiment_id=exp_id, task_id="t"))


def test_older_records_are_marked_only_if_a_job_owned_them(tmp_path):
    """Records from before this change have no execution data; the stored events name the job."""
    s = SQLiteStore(str(tmp_path / "forge.db"))
    s.put_job(JobRecord(id="job-1", spec=JobSpec(kind="benchmark.run", params={"suite": "smoke"}),
                        state=JobState.RUNNING, attempts=1))
    _running(s, "exp-job")
    s.add_event(Event(kind="benchmark.start", job_id="job-1", data={"experiment_id": "exp-job"}))
    _running(s, "exp-direct")                                     # its process may still be alive: unknown
    s.close()
    cfg_name = make_forge(tmp_path / "other", start_runtime=False)
    db_name = cfg_name.config.storage.db_name
    cfg_name.close()
    if db_name != "forge.db":
        (tmp_path / "forge.db").rename(tmp_path / db_name)
    f = make_forge(tmp_path)
    try:
        assert f.wait("job-1", timeout=30).state is JobState.SUCCEEDED
        assert f.experiment("exp-job").status == "interrupted"
        assert f.experiment("exp-direct").status == "running"
        new = next(x for x in f.experiments() if x.status == "completed")
        assert new.config["execution"]["earlier_experiments"] == [{"id": "exp-job", "status": "interrupted"}]
    finally:
        f.close()


def test_a_first_and_a_direct_run_mention_no_earlier_experiment(tmp_path):
    f = make_forge(tmp_path)
    try:
        exp = f.benchmark("smoke")
        assert exp.config["execution"]["job_id"] is None and exp.config["execution"]["earlier_experiments"] == []
        job = f.wait(f.submit_benchmark("smoke").id, timeout=30)
        got = f.experiment(job.result["experiment_id"])
        assert got.config["execution"]["attempt"] == 1 and got.config["execution"]["earlier_experiments"] == []
        assert not any("earlier" in x.lower() for x in exp.limitations + got.limitations)
        assert not list((tmp_path / "running").glob("*"))
    finally:
        f.close()


def test_a_finished_experiment_is_never_overwritten_by_recovery(tmp_path):
    """The benchmark ends between the moment recovery lists it and the moment it can take its lock."""
    f = make_forge(tmp_path)
    try:
        exp = f.benchmark("smoke")
        stale = ExperimentRecord.from_dict(dict(exp.to_dict(), status="running", summary={}))
        real = f.store.list_experiments
        f.store.list_experiments = lambda *a, **kw: [stale]
        try:
            f.runtime.recover()
        finally:
            f.store.list_experiments = real
        assert f.experiment(exp.id).status == "completed" and f.experiment(exp.id).summary
    finally:
        f.close()


def test_failure_to_mark_does_not_stop_the_start(tmp_path):
    f = make_forge(tmp_path, start_runtime=False)
    _running(f.store, "exp-x", execution={"job_id": None, "attempt": None, "owner": "bench-0-dead", "earlier_experiments": []})
    put, f.store.put_experiment = f.store.put_experiment, lambda x: (_ for _ in ()).throw(e.StorageError("locked"))
    try:
        f.runtime.start()
        assert f.runtime.started and f.experiment("exp-x").status == "running"
        f.runtime.stop()
        f.store.put_experiment = put
        f.runtime.start()
        assert f.experiment("exp-x").status == "interrupted"
    finally:
        f.close()


@pytest.mark.parametrize("owner", ["../../evil", "", 5, None])
def test_strange_owner_values_are_not_used_as_paths(tmp_path, owner):
    f = make_forge(tmp_path, start_runtime=False)
    _running(f.store, "exp-x", execution={"job_id": None, "owner": owner})
    try:
        f.runtime.start()
        assert f.experiment("exp-x").status == "running"          # not provably dead
    finally:
        f.close()
