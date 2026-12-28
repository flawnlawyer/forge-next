import json
import sqlite3
import threading
import time

import pytest

from forge.contracts import errors as e
from forge.contracts import types as t
from forge.contracts.config import ForgeConfig
from forge.contracts.protocols import Store
from forge.storage import SCHEMA_VERSION, SQLiteStore, open_store
from forge.storage import _schema


@pytest.fixture(params=["memory", "file"])
def store(request, tmp_path):
    s = SQLiteStore(":memory:" if request.param == "memory" else str(tmp_path / "f.db"))
    yield s
    s.close()


def _job(i="j1", **kw):
    return t.JobRecord(id=i, spec=t.JobSpec(kind="k", priority=kw.pop("priority", 0)), **kw)


def _run(i="r1", task="t1", reward=0.5):
    c = t.Candidate(id="c1", task_id=task, prompt="p", evaluation=t.EvalResult(reward, True))
    return t.PipelineRun(id=i, task=t.GenerativeTask(id=task, prompt="p"), candidates=[c], best_id="c1")


def test_implements_store_protocol(store):
    assert isinstance(store, Store)
    assert store.schema_version() == SCHEMA_VERSION


def test_job_crud_and_filters(store):
    store.put_job(_job("a", created_at=1.0))
    store.put_job(_job("b", created_at=2.0, state=t.JobState.RUNNING))
    store.put_job(_job("c", created_at=3.0, state=t.JobState.SUCCEEDED))
    assert store.get_job("b").state is t.JobState.RUNNING
    assert [j.id for j in store.list_jobs()] == ["c", "b", "a"]
    assert [j.id for j in store.list_jobs(states=[t.JobState.RUNNING, t.JobState.PENDING])] == ["b", "a"]
    assert store.list_jobs(states=[]) == []
    assert [j.id for j in store.list_jobs(limit=1, offset=1)] == ["b"]
    j = store.update_job("a", state="running", attempts=1, progress=0.5)
    assert j.state is t.JobState.RUNNING and store.get_job("a").progress == 0.5
    with pytest.raises(e.NotFound):
        store.get_job("nope")
    with pytest.raises(e.NotFound):
        store.update_job("nope", attempts=1)
    with pytest.raises(e.ValidationError):
        store.update_job("a", bogus=1)


def test_checkpoint_persisted_with_history(store):
    store.put_job(_job("a"))
    store.update_job("a", checkpoint={"step": 1})
    store.update_job("a", checkpoint={"step": 2})
    assert store.get_job("a").checkpoint == {"step": 2}
    assert [c["state"]["step"] for c in store.list_checkpoints("a")] == [2, 1]
    with pytest.raises(e.ValidationError):
        store.update_job("a", checkpoint={"x": object()})


def test_events(store):
    ids = [store.add_event(t.Event(kind="job.state", job_id="j%d" % (i % 2), data={"i": i})) for i in range(5)]
    assert ids == sorted(ids)
    assert [ev.data["i"] for ev in store.list_events(job_id="j0")] == [0, 2, 4]
    assert [ev.id for ev in store.list_events(since_id=ids[2])] == ids[3:]
    store.add_event(t.Event(kind="log", run_id="r"))
    assert [ev.kind for ev in store.list_events(kinds=["log"])] == ["log"]
    assert store.list_events(run_id="r")[0].kind == "log"
    assert len(store.list_events(limit=2)) == 2
    assert store.last_event_id() == ids[-1] + 1


def test_runs_experiments_trials(store):
    store.put_run(_run("r1", "t1"))
    store.put_run(_run("r2", "t2"))
    assert store.get_run("r1").best.reward == 0.5
    assert [r.id for r in store.list_runs(task_id="t2")] == ["r2"]
    with pytest.raises(e.NotFound):
        store.get_run("x")
    exp = t.ExperimentRecord(id="e1", name="bench", hardware=t.HardwareProfile(cpu_logical=8))
    store.put_experiment(exp)
    assert store.get_experiment("e1") == exp
    assert [x.id for x in store.list_experiments()] == ["e1"]
    tid = store.add_trial(t.TrialRecord(experiment_id="e1", task_id="t1", metrics={"reward": 1.0}))
    trials = store.list_trials("e1")
    assert trials[0].id == tid and trials[0].metrics == {"reward": 1.0}
    with pytest.raises(e.NotFound):
        store.get_experiment("x")


def test_artifacts_models_config_samples(store):
    ref = t.ArtifactRef(id="a" * 64, kind="screenshot", mime="image/png", size=3)
    store.put_artifact(ref)
    assert store.get_artifact("a" * 64) == ref
    with pytest.raises(e.NotFound):
        store.get_artifact("b" * 64)
    store.put_model(t.ModelInfo(name="m", provider="p"))
    store.put_model(t.ModelInfo(name="m", provider="p", loaded=True))
    assert store.list_models() == [t.ModelInfo(name="m", provider="p", loaded=True)]
    sid = store.add_config_snapshot({"a": 1}, note="n")
    snaps = store.list_config_snapshots()
    assert snaps[0]["id"] == sid and snaps[0]["config"] == {"a": 1} and snaps[0]["note"] == "n"
    for ts in (10.0, 20.0, 30.0):
        store.add_resource_sample(t.ResourceSnapshot(timestamp=ts, mem_total=1))
    assert [s.timestamp for s in store.list_resource_samples(since=15)] == [20.0, 30.0]
    assert [s.timestamp for s in store.list_resource_samples(limit=2)] == [20.0, 30.0]


def test_prune(store):
    for ts in (10.0, 20.0):
        store.add_resource_sample(t.ResourceSnapshot(timestamp=ts))
        store.add_event(t.Event(kind="x", timestamp=ts))
    assert store.prune(15.0) == {"events": 1, "resource_samples": 1}
    assert len(store.list_resource_samples()) == 1 and len(store.list_events()) == 1


def test_concurrent_writers(tmp_path):
    s = SQLiteStore(str(tmp_path / "c.db"))
    errors = []

    def writer(n):
        try:
            for i in range(40):
                jid = "w%d-%d" % (n, i)
                s.put_job(_job(jid))
                s.update_job(jid, attempts=1)
                s.add_event(t.Event(kind="x", job_id=jid))
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(6)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(30)
    assert not errors
    assert s.counts()["jobs"] == 240 and s.counts()["events"] == 240
    s.close()


def test_migration_idempotent_and_reopen(tmp_path):
    p = str(tmp_path / "m.db")
    s = SQLiteStore(p)
    s.put_job(_job("a", state=t.JobState.RUNNING))
    s.update_job("a", checkpoint={"k": 1})
    s.close()
    for _ in range(2):
        s = SQLiteStore(p)
        assert s.schema_version() == SCHEMA_VERSION
        rec = s.get_job("a")
        assert rec.state is t.JobState.RUNNING and rec.checkpoint == {"k": 1}
        s.close()
    rows = sqlite3.connect(p).execute("SELECT COUNT(*) FROM schema_version").fetchone()
    assert rows[0] == len(__import__("forge.storage._schema", fromlist=["x"]).MIGRATIONS)
    assert sqlite3.connect(p).execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


def test_newer_schema_rejected(tmp_path):
    p = str(tmp_path / "n.db")
    SQLiteStore(p).close()
    con = sqlite3.connect(p)
    con.execute("INSERT INTO schema_version VALUES (999, 'future', 0)")
    con.commit()
    con.close()
    with pytest.raises(e.StorageError):
        SQLiteStore(p)


def test_closed_store_raises(store):
    store.close()
    store.close()  # idempotent
    with pytest.raises(e.StorageError):
        store.list_jobs()


def test_open_store_uses_home(tmp_path):
    cfg = ForgeConfig()
    cfg.storage.home = str(tmp_path / "home")
    s = open_store(cfg)
    try:
        assert (tmp_path / "home" / "forge.db").exists()
    finally:
        s.close()


def test_e2_update_job_validates_state_and_protects_terminal(store):
    store.put_job(_job("a"))
    with pytest.raises(e.ValidationError):
        store.update_job("a", state="bogus")
    store.update_job("a", state=t.JobState.CANCELLED)
    with pytest.raises(e.ValidationError, match="already cancelled"):
        store.update_job("a", state=t.JobState.RUNNING)
    assert store.get_job("a").state is t.JobState.CANCELLED
    store.update_job("a", progress=0.5)              # non-state fields still allowed
    store.update_job("a", state=t.JobState.CANCELLED)  # same state is a no-op transition


def test_e2_update_job_atomic_across_connections(tmp_path):
    p = str(tmp_path / "x.db")
    a, b = SQLiteStore(p), SQLiteStore(p)
    a.put_job(_job("j"))
    errors = []

    def bump(st):
        try:
            for _ in range(30):
                with st._lock:
                    cur = st.get_job("j")
                st.update_job("j", attempts=st.get_job("j").attempts)  # exercises BEGIN IMMEDIATE path
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    ths = [threading.Thread(target=bump, args=(s,)) for s in (a, b)]
    for th in ths:
        th.start()
    for th in ths:
        th.join(30)
    assert not errors
    a.close()
    b.close()


def _old_database(path, version):
    """A database exactly as an older FORGE created it."""
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE schema_version (version INTEGER PRIMARY KEY, description TEXT, applied_at REAL NOT NULL)")
    for v, desc, statements in _schema.MIGRATIONS:
        if v <= version:
            for sql in statements:
                con.execute(sql)
            con.execute("INSERT INTO schema_version VALUES (?,?,0)", (v, desc))
    con.commit()
    return con


def _insert_v1_experiment(con, exp):
    con.execute("INSERT INTO experiments(id, name, kind, status, created_at, data) VALUES (?,?,?,?,?,?)",
                (exp.id, exp.name, exp.kind, exp.status, exp.created_at, json.dumps(exp.to_dict())))
    con.commit()


def test_version_1_database_opens_and_keeps_its_experiments(tmp_path):
    p = str(tmp_path / "v1.db")
    con = _old_database(p, 1)
    old = t.ExperimentRecord(id="exp-old", name="n", status="completed", summary={"mean_reward": 0.5}, created_at=1.0)
    _insert_v1_experiment(con, old)
    con.close()
    with SQLiteStore(p) as s:
        assert s.schema_version() == SCHEMA_VERSION
        assert s.get_experiment("exp-old") == old
        s.put_experiment(t.ExperimentRecord(id="exp-new", name="n", config={"execution": {"job_id": "j1"}}, created_at=2.0))
        assert [x.id for x in s.list_experiments()] == ["exp-new", "exp-old"]
        assert [x.id for x in s.list_experiments(status="running")] == ["exp-new"]
        assert [x.id for x in s.list_experiments(job_id="j1")] == ["exp-new"]
        assert s.list_experiments(job_id="j1", status="completed") == []


def test_two_openers_migrate_an_old_database_once(tmp_path):
    for n in range(5):
        p = str(tmp_path / ("v1-%d.db" % n))
        _old_database(p, 1).close()
        errors, gate = [], threading.Barrier(4)

        def open_it():
            try:
                gate.wait(10)
                SQLiteStore(p).close()
            except Exception as exc:
                errors.append(exc)
        ts = [threading.Thread(target=open_it) for _ in range(4)]
        for th in ts:
            th.start()
        for th in ts:
            th.join(30)
        assert not errors


@pytest.mark.parametrize("version", [1, 2])
def test_artifacts_of_an_older_database_keep_their_last_known_use(tmp_path, version):
    p = str(tmp_path / "old.db")
    ref = t.ArtifactRef(id="a" * 64, kind="screenshot", mime="image/png", size=3, created_at=5.0, meta={"seed": 7})
    con = _old_database(p, version)
    con.execute("INSERT INTO artifacts(id, kind, mime, size, created_at, data) VALUES (?,?,?,?,?,?)",
                (ref.id, ref.kind, ref.mime, ref.size, ref.created_at, json.dumps(ref.to_dict())))
    con.commit()
    con.close()
    with SQLiteStore(p) as s:
        assert s.get_artifact(ref.id) == ref
        # earlier uses were overwritten by the older version, and it is not known when this one happened
        assert s.list_artifact_uses(ref.id) == [{"used_at": None, "kind": "screenshot", "mime": "image/png", "meta": {"seed": 7}}]
        ref.meta = {"seed": 8}
        s.put_artifact(ref)
        assert [u["meta"]["seed"] for u in s.list_artifact_uses(ref.id)] == [7, 8]
        assert s.list_artifact_uses("b" * 64) == []


def test_artifact_and_its_use_are_stored_together(store):
    ref = t.ArtifactRef(id="a" * 64, kind="k", meta={"seed": 1})
    store.put_artifact(ref)
    store._conn.execute("DROP TABLE artifact_uses")
    ref.meta = {"seed": 2}
    with pytest.raises(e.StorageError):
        store.put_artifact(ref)
    assert store.get_artifact(ref.id).meta == {"seed": 1}
