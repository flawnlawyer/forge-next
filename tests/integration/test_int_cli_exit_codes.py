"""Phase 2: CLI exit codes and error paths (no tracebacks, stable code per error class)."""
from __future__ import annotations

import json

import pytest

from qa_int_support import cli_env, run_cli

pytest.importorskip("forge.cli")
from forge.cli._main import EXIT_CODES  # noqa: E402

URL_SECRET = "fakeCliUrlPw7731"
EXTRA_SECRET = "fake-secret-CLI-EXTRA-2b9f"


def _clean(r):
    assert "Traceback" not in r.stderr, r.stderr[-1500:]
    assert "Traceback" not in r.stdout, r.stdout[-1500:]


def test_not_found_exit_code(tmp_path):
    r = run_cli(["--json", "jobs", "show", "job-does-not-exist"], cli_env(tmp_path))
    _clean(r)
    assert r.returncode == EXIT_CODES["not_found"] == 3, (r.returncode, r.stdout, r.stderr)


def test_empty_prompt_is_validation_exit_code(tmp_path):
    r = run_cli(["--json", "run", ""], cli_env(tmp_path))
    _clean(r)
    assert r.returncode == EXIT_CODES["validation_error"], (r.returncode, r.stdout[-500:], r.stderr[-500:])


def test_unknown_sandbox_backend_fails_cleanly(tmp_path):
    r = run_cli(["--json", "run", "draw a red square"], cli_env(tmp_path, FORGE_SANDBOX_BACKEND="no-such-backend"))
    _clean(r)
    assert r.returncode != 0


def test_unreachable_ollama_exit_code_is_model_error(tmp_path):
    env = cli_env(tmp_path, FORGE_MODELS_PROVIDER="ollama", FORGE_MODELS_OLLAMA_URL="http://127.0.0.1:9",
                  FORGE_MODELS_REQUEST_TIMEOUT_S="3")
    r = run_cli(["--json", "run", "draw a red square"], env, timeout=120)
    _clean(r)
    assert r.returncode == EXIT_CODES["model_unavailable"], (r.returncode, r.stdout[-800:])


def test_wait_timeout_exit_code_124(tmp_path):
    env = cli_env(tmp_path)
    r = run_cli(["--json", "submit", "draw a red square"], env)
    _clean(r)
    assert r.returncode == 0, r.stderr[-800:]
    job_id = json.loads(r.stdout)["id"]
    r = run_cli(["--json", "jobs", "wait", job_id, "--timeout", "0.5"], env)
    _clean(r)
    assert r.returncode == 124, (r.returncode, r.stdout[-500:])


def test_submitted_job_is_executed_by_worker(tmp_path):
    env = cli_env(tmp_path)
    job_id = json.loads(run_cli(["--json", "submit", "draw a red square"], env).stdout)["id"]
    r = run_cli(["--json", "worker", "--until-idle"], env, timeout=180)
    _clean(r)
    assert r.returncode == 0, (r.stdout[-800:], r.stderr[-800:])
    r = run_cli(["--json", "jobs", "show", job_id], env)
    assert json.loads(r.stdout)["state"] == "succeeded"


def test_config_show_redacts_secrets(tmp_path):
    cfg = tmp_path / "forge.toml"
    cfg.write_text('[models]\nollama_url = "http://qa:%s@127.0.0.1:11434"\n\n[extra]\napi_key = "%s"\n'
                   % (URL_SECRET, EXTRA_SECRET), encoding="utf-8")
    r = run_cli(["--json", "--config", str(cfg), "config", "show"], cli_env(tmp_path))
    _clean(r)
    assert r.returncode == 0, r.stderr[-800:]
    assert URL_SECRET not in r.stdout + r.stderr
    assert EXTRA_SECRET not in r.stdout + r.stderr


def test_run_out_dir_contains_only_expected_files(tmp_path):
    out = tmp_path / "out"
    r = run_cli(["--json", "run", "draw a red square", "--out", str(out)], cli_env(tmp_path))
    _clean(r)
    assert r.returncode == 0, r.stderr[-800:]
    written = [p for p in tmp_path.rglob("*") if p.is_file() and "forge-home" not in p.parts]
    assert all(out in p.parents for p in written), written
