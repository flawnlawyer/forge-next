"""CLI end-to-end through ``python -m forge`` in a subprocess (scripted provider, fake sandbox).

Configuration is passed only through FORGE_* environment variables and a temporary FORGE_HOME.
``--json`` is a global option of the A1 CLI (``forge --json doctor``); see early-findings E17.
"""
from __future__ import annotations

import json

import pytest

from qa_int_support import cli_env, run_cli

pytest.importorskip("forge.cli")
pytest.importorskip("forge.api")


def _json(out: str):
    out = out.strip()
    try:
        return json.loads(out)
    except ValueError:
        # tolerate a trailing newline-delimited document; the last line must be the JSON payload
        return json.loads(out.splitlines()[-1])


def test_help(tmp_path):
    r = run_cli(["--help"], cli_env(tmp_path))
    assert r.returncode == 0, r.stderr
    for cmd in ("doctor", "run"):
        assert cmd in r.stdout


def test_doctor_json(tmp_path):
    r = run_cli(["--json", "doctor"], cli_env(tmp_path))
    assert r.returncode == 0, (r.stdout[-2000:], r.stderr[-2000:])
    data = _json(r.stdout)
    assert isinstance(data, dict) and data
    assert "Traceback" not in r.stderr


def test_run_red_square_json(tmp_path):
    r = run_cli(["--json", "run", "draw a red square"], cli_env(tmp_path))
    assert r.returncode == 0, (r.stdout[-2000:], r.stderr[-2000:])
    data = _json(r.stdout)
    # Accept either a full PipelineRun dict or the A1 summary ({run_id, best_id, best_reward, ...}).
    assert (data.get("id") or data.get("run_id")) and data.get("best_id") and data.get("candidates"), data
    if isinstance(data["candidates"], list):
        best = [c for c in data["candidates"] if c["id"] == data["best_id"]]
        assert best and best[0]["code"].strip()
    else:
        assert 0.0 <= float(data["best_reward"]) <= 1.0
    assert (tmp_path / "forge-home").is_dir(), "FORGE_HOME was not honoured"


def test_unknown_command_fails_cleanly(tmp_path):
    r = run_cli(["definitely-not-a-command"], cli_env(tmp_path))
    assert r.returncode != 0
    assert "Traceback" not in r.stderr


def test_unreachable_ollama_is_reported_not_crashed(tmp_path):
    env = cli_env(tmp_path, FORGE_MODELS_PROVIDER="ollama", FORGE_MODELS_OLLAMA_URL="http://127.0.0.1:9",
                  FORGE_MODELS_REQUEST_TIMEOUT_S="3")
    r = run_cli(["--json", "run", "draw a red square"], env, timeout=120)
    assert r.returncode != 0
    assert "Traceback" not in r.stderr, r.stderr[-2000:]
    assert "model_unavailable" in (r.stdout + r.stderr), (r.stdout[-1000:], r.stderr[-1000:])


def test_invalid_config_env_is_config_error(tmp_path):
    env = cli_env(tmp_path, FORGE_RUNTIME_WORKERS="not-a-number")
    r = run_cli(["--json", "doctor"], env)
    assert r.returncode != 0
    assert "Traceback" not in r.stderr
    assert "config" in (r.stdout + r.stderr).lower()


def test_doctor_json_per_command_form(tmp_path):
    """E17 regression: `forge doctor --json` (per-command form) must work as well as `forge --json doctor`."""
    r = run_cli(["doctor", "--json"], cli_env(tmp_path))
    assert r.returncode == 0, (r.stdout[-1000:], r.stderr[-1000:])
    assert isinstance(_json(r.stdout), dict)
