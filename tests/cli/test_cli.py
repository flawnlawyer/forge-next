import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "api"))
from core_fakes import make_forge  # noqa: E402

from forge.cli import EXIT_CODES, main  # noqa: E402
from forge.contracts import errors as e  # noqa: E402


class Runner:
    def __init__(self, home):
        self.home = home

    def factory(self, cfg, *, start_runtime=False, telemetry=False):
        cfg.runtime.poll_interval_s = 0.02
        return make_forge(self.home, start_runtime=start_runtime, config=cfg)

    def __call__(self, *argv, json_out=True):
        out, err = io.StringIO(), io.StringIO()
        args = ["--home", str(self.home)] + (["--json"] if json_out else []) + list(argv)
        code = main(args, forge_factory=self.factory, stdout=out, stderr=err)
        self.err = err.getvalue()
        text = out.getvalue()
        if json_out and text.strip():
            try:
                return code, json.loads(text)
            except ValueError:
                pass
        return code, text


@pytest.fixture
def cli(tmp_path, monkeypatch):
    monkeypatch.delenv("FORGE_CONFIG", raising=False)
    return Runner(tmp_path)


def test_version_and_usage(cli):
    code, data = cli("version")
    assert code == 0 and data["contract"] and data["forge"]
    code, _ = cli("bogus-command")
    assert code == 2 and "invalid choice" in cli.err
    code, text = cli("version", json_out=False)
    assert text.startswith("forge ")


def test_run_prompt_writes_code_and_screenshot(cli, tmp_path):
    out_dir = tmp_path / "out"
    code, data = cli("run", "draw a square", "--budget", "2", "--strategy", "best_of_n", "--out", str(out_dir))
    assert code == 0, cli.err
    assert data["best_reward"] == 0.75 and data["candidates"] == 2
    assert Path(data["code_path"]).read_text() == "ctx.fillRect(0,0,10,10)\n"
    assert Path(data["screenshot_path"]).read_bytes().startswith(b"\x89PNG")
    code, text = cli("run", "again", json_out=False)
    assert code == 0 and "best reward 0.750" in text


def test_run_task_file_and_errors(cli, tmp_path):
    tf = tmp_path / "task.json"
    tf.write_text(json.dumps({"id": "t-file", "prompt": "blue circle"}))
    code, data = cli("run", "--task", str(tf))
    assert code == 0 and data["task_id"] == "t-file"
    code, data = cli("run")
    assert code == EXIT_CODES["validation_error"] == 2 and data["error"]["code"] == "validation_error"
    code, _ = cli("run", "x", "--strategy", "nope")
    assert code == 2 and "unknown strategy" in cli.err


def test_submit_worker_jobs_lifecycle(cli):
    code, job = cli("submit", "queued prompt")
    assert code == 0 and job["state"] == "queued"
    code, lst = cli("jobs", "list", "--state", "queued")
    assert [j["id"] for j in lst] == [job["id"]]
    code, stats = cli("worker", "--until-idle", "--timeout", "20")
    assert code == 0, cli.err
    code, rec = cli("jobs", "wait", job["id"], "--timeout", "5")
    assert code == 0 and rec["state"] == "succeeded"
    code, shown = cli("jobs", "show", job["id"])
    assert shown["result"]["best_reward"] == 0.75
    code, runs = cli("runs", "list")
    assert runs[0]["job_id"] == job["id"]
    code, run = cli("runs", "show", runs[0]["id"])
    assert run["candidates"][0]["reward"] == 0.75
    code, evs = cli("events", "--job", job["id"])
    assert "job.state" in {ev["kind"] for ev in evs}
    code, text = cli("events", "--follow", "--timeout", "0.1", "--interval", "0.05", json_out=False)
    assert code == 0 and "job.state" in text


def test_submit_wait_and_cancel(cli):
    code, rec = cli("submit", "x", "--wait", "--timeout", "20")
    assert code == 0 and rec["state"] == "succeeded"
    code, job = cli("submit", "y")
    code, rec = cli("jobs", "cancel", job["id"])
    assert code == 0 and rec["state"] == "cancelled"
    code, rec = cli("jobs", "wait", job["id"], "--timeout", "1")
    assert code == EXIT_CODES["job_cancelled"] and rec["state"] == "cancelled"
    code, rec = cli("submit", "z")
    code, rec = cli("jobs", "wait", rec["id"], "--timeout", "0.1")
    assert code == 124  # still queued: no worker running


def test_not_found_exit_code(cli):
    code, data = cli("jobs", "show", "nope")
    assert code == EXIT_CODES["not_found"] == 3 and data["error"]["code"] == "not_found"
    assert "forge: not_found" in cli.err


def test_hw_resources_models_doctor(cli):
    code, hw = cli("hw")
    assert code == 0 and hw["os"] == "FakeOS"
    code, r = cli("resources")
    assert code == 0 and r["snapshot"]["cpu_logical"] == 8 and "max_concurrency" in r["budget"]
    code, text = cli("resources", "--watch", "0.01", "--count", "2", json_out=False)
    assert code == 0 and text.count("cpu=") == 2
    code, ms = cli("models", "list")
    assert ms[0]["name"] == "fake-coder"
    assert cli("models", "load", "fake-coder")[0] == 0
    assert cli("models", "show", "fake-coder")[1]["name"] == "fake-coder"
    assert cli("models", "show", "missing")[0] == 3
    code, doc = cli("doctor", "--no-selftest")
    assert code == 0 and doc["ok"] is True
    names = {c["name"] for c in doc["checks"]}
    assert {"python", "storage", "models (provider)", "sandbox", "hardware", "process limits"} <= names


def test_config_commands(cli, tmp_path):
    code, p = cli("config", "path")
    assert code == 0 and p["path"] == str(tmp_path / "forge.toml") and p["exists"] is False
    code, w = cli("config", "init")
    assert code == 0 and (tmp_path / "forge.toml").is_file()
    code, _ = cli("config", "init")
    assert code == 2 and "already exists" in cli.err
    code, shown = cli("config", "show")
    assert code == 0 and shown["runtime"]["workers"] == 2
    code, text = cli("config", "show", json_out=False)
    assert "[runtime]" in text
    (tmp_path / "forge.toml").write_text("[runtime]\nworkers = 0\n")
    code, _ = cli("config", "show")
    assert code == EXIT_CODES["config_error"] and "runtime.workers" in cli.err


def test_bench_without_evaluation_module_reports_plugin_error(cli, monkeypatch):
    import importlib
    real = importlib.import_module

    def fake_import(name, *a, **k):
        if name == "forge.evaluation":
            raise ImportError("no forge.evaluation in this test")
        return real(name, *a, **k)

    monkeypatch.setattr(importlib, "import_module", fake_import)
    code, data = cli("bench", "list")
    assert code == EXIT_CODES["plugin_error"] and data["error"]["code"] == "plugin_error"


def test_experiments_commands(cli):
    from forge.contracts.types import ExperimentRecord, TrialRecord
    f = make_forge(cli.home, start_runtime=False)
    f.store.put_experiment(ExperimentRecord(id="exp1", name="smoke", is_simulated=True))
    f.store.add_trial(TrialRecord(experiment_id="exp1", task_id="t", metrics={"reward": 0.5}))
    f.close()
    code, lst = cli("experiments", "list")
    assert code == 0 and lst[0]["id"] == "exp1"
    code, x = cli("experiments", "show", "exp1")
    assert x["trials"][0]["metrics"] == {"reward": 0.5}


def test_exit_code_table_covers_all_error_codes():
    codes = {cls.code for cls in _all_subclasses(e.ForgeError)}
    assert codes - set(EXIT_CODES) == set()


def _all_subclasses(cls):
    out = set()
    for s in cls.__subclasses__():
        out.add(s)
        out |= _all_subclasses(s)
    return out


def test_python_dash_m_forge_version(tmp_path):
    src = str(Path(__file__).resolve().parents[2] / "src")
    env = {"PYTHONPATH": src, "FORGE_HOME": str(tmp_path), "SYSTEMROOT": __import__("os").environ.get("SYSTEMROOT", "")}
    r = subprocess.run([sys.executable, "-m", "forge", "--json", "version"], capture_output=True, text=True,
                       timeout=60, env=env)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["forge"]


def test_e18_model_unavailable_exit_code(cli):
    from core_fakes import FakeProvider

    def factory(cfg, *, start_runtime=False, telemetry=False):
        return make_forge(cli.home, start_runtime=start_runtime, config=cfg, provider=FakeProvider(healthy=False))

    out, err = io.StringIO(), io.StringIO()
    code = main(["--home", str(cli.home), "--json", "run", "x"], forge_factory=factory, stdout=out, stderr=err)
    assert code == EXIT_CODES["model_unavailable"] == 6
    assert json.loads(out.getvalue())["error"]["code"] == "model_unavailable"


def test_e17_json_flag_after_subcommand(cli):
    out = io.StringIO()
    code = main(["--home", str(cli.home), "version", "--json"], stdout=out, stderr=io.StringIO())
    assert code == 0 and json.loads(out.getvalue())["forge"]


def test_bench_run_passes_the_replication_on(cli, monkeypatch):
    from forge.api import Forge
    from forge.contracts.types import ExperimentRecord
    seen = []
    monkeypatch.setattr(Forge, "benchmark", lambda self, suite, **kw: seen.append(kw["replication"]) or ExperimentRecord(id="e", name="n"))
    assert cli("bench", "run", "smoke", "--replication", "r1")[0] == 0
    assert cli("bench", "run", "smoke")[0] == 0
    assert cli("bench", "run", "smoke", "--replication", "")[0] == 0
    assert seen == ["r1", None, ""]                       # "" reaches the check that refuses it, it is not dropped
