"""Secrets never leak into events, logs, the database, CLI output, errors or config snapshots."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from forge.contracts import errors as E
from forge.contracts.config import ForgeConfig

ROOT = Path(__file__).resolve().parents[2]


def _forge_src() -> str:
    """The sys.path entry the imported ``forge`` package came from (so subprocesses test the same code)."""
    import forge
    return str(Path(forge.__file__).resolve().parents[1])
ENV_SECRET = "fake-secret-QA-ENV-51e0c9d2"
EXTRA_SECRET = "fake-secret-QA-EXTRA-8d77aa01"
URL_SECRET = "fakeQAurlpw4417"


def _cfg(tmp_path):
    cfg = ForgeConfig()
    cfg.storage.home = str(tmp_path / "home")
    cfg.models.provider, cfg.sandbox.backend = "scripted", "fake"
    cfg.runtime.workers = 1
    return cfg


def _all_text_under(path: Path) -> bytes:
    blob = b""
    for p in path.rglob("*"):
        if p.is_file() and p.stat().st_size < 64 * 2**20:
            blob += p.read_bytes()
    return blob


def _dump(objs) -> str:
    return json.dumps([o.to_dict() if hasattr(o, "to_dict") else o for o in objs], default=str)


@pytest.fixture
def secret_env(monkeypatch):
    monkeypatch.setenv("FORGE_QA_SECRET_TOKEN", ENV_SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", ENV_SECRET)
    monkeypatch.setenv("HF_TOKEN", ENV_SECRET)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", ENV_SECRET)


def test_env_secrets_absent_from_events_runs_db_and_logs(tmp_path, secret_env):
    api = pytest.importorskip("forge.api")
    cfg = _cfg(tmp_path)
    f = api.Forge(cfg)
    try:
        run = f.run_task("draw a red square")
        job = f.submit_task("draw a blue circle")
        f.wait(job.id, timeout=60)
        f.benchmark("smoke") if hasattr(f, "benchmark") else None
        surfaces = {
            "events": _dump(f.events()),
            "runs": _dump(f.runs()),
            "jobs": _dump(f.jobs()),
            "health": json.dumps(f.health(), default=str),
            "hardware": _dump([f.hardware()]),
            "experiments": _dump(f.experiments()),
            "run": _dump([run]),
        }
    finally:
        f.close()
    for name, text in surfaces.items():
        assert ENV_SECRET not in text, "environment secret leaked into %s" % name
    assert ENV_SECRET.encode() not in _all_text_under(Path(cfg.storage.home)), "secret in DB/log files"


def test_config_secrets_redacted_in_snapshots_and_health(tmp_path):
    api = pytest.importorskip("forge.api")
    storage = pytest.importorskip("forge.storage")
    cfg = _cfg(tmp_path)
    cfg.extra = {"api_key": EXTRA_SECRET, "nested": {"password": EXTRA_SECRET, "token": EXTRA_SECRET}}
    cfg.models.ollama_url = "http://qa:%s@127.0.0.1:9" % URL_SECRET
    f = api.Forge(cfg)
    try:
        f.run_task("draw a red square")
        texts = [json.dumps(f.health(), default=str), _dump(f.events()), _dump(f.runs())]
    finally:
        f.close()
    store = storage.open_store(cfg)
    try:
        texts.append(json.dumps(store.list_config_snapshots(limit=100), default=str))
    finally:
        store.close()
    joined = "\n".join(texts)
    assert EXTRA_SECRET not in joined, "secret-named config values are not redacted"
    assert URL_SECRET not in joined, "URL credentials are not redacted"
    assert EXTRA_SECRET.encode() not in _all_text_under(Path(cfg.storage.home))
    assert URL_SECRET.encode() not in _all_text_under(Path(cfg.storage.home))


def test_provider_error_does_not_echo_url_credentials():
    models = pytest.importorskip("forge.models")
    from forge.contracts.types import GenerationRequest
    p = models.OllamaProvider("http://qa:%s@127.0.0.1:9" % URL_SECRET, timeout_s=3.0)
    h = p.health()
    assert h.get("ok") is False
    assert URL_SECRET not in json.dumps(h, default=str)
    with pytest.raises(E.ModelError) as ei:
        p.generate(GenerationRequest(model="x", prompt="y", timeout_s=3.0, max_tokens=8))
    assert URL_SECRET not in str(ei.value)
    assert URL_SECRET not in json.dumps(ei.value.to_dict(), default=str)


def test_ollama_provider_refuses_remote_by_default(monkeypatch):
    """allow_remote=False (default): a non-loopback URL is refused without any connection attempt."""
    import socket
    models = pytest.importorskip("forge.models")
    from forge.contracts.types import GenerationRequest
    attempts = []
    real = socket.create_connection

    def spy(address, *a, **k):
        attempts.append(address)
        if address[0] == "203.0.113.10":
            raise OSError("blocked by test")
        return real(address, *a, **k)

    monkeypatch.setattr(socket, "create_connection", spy)
    try:
        p = models.OllamaProvider("http://203.0.113.10:11434", timeout_s=1.0)  # TEST-NET-3
    except (E.ConfigError, E.ValidationError, E.ModelError):
        return
    assert p.health().get("ok") is False
    with pytest.raises(E.ForgeError):
        p.generate(GenerationRequest(model="x", prompt="y", timeout_s=1.0, max_tokens=8))
    assert not [a for a in attempts if a[0] == "203.0.113.10"], "connected to a remote host with allow_remote=False"


def test_cli_output_has_no_env_secrets(tmp_path):
    pytest.importorskip("forge.cli")
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "PATH", "TEMP", "TMP", "LOCALAPPDATA", "USERPROFILE", "HOME")
           if k in os.environ}
    home = str(tmp_path / "home")
    env.update({"PYTHONPATH": _forge_src(), "FORGE_HOME": home, "FORGE_STORAGE_HOME": home,
                "FORGE_MODELS_PROVIDER": "scripted", "FORGE_SANDBOX_BACKEND": "fake",
                "OPENAI_API_KEY": ENV_SECRET, "FORGE_QA_SECRET_TOKEN": ENV_SECRET, "PYTHONIOENCODING": "utf-8"})
    for args in (["--json", "doctor"], ["--json", "run", "draw a red square"], ["--help"]):
        r = subprocess.run([sys.executable, "-m", "forge", *args], capture_output=True, text=True, env=env,
                           timeout=180, cwd=str(ROOT))
        assert ENV_SECRET not in r.stdout + r.stderr, "secret printed by `forge %s`" % " ".join(args)
    assert ENV_SECRET.encode() not in _all_text_under(Path(home))


def test_forge_error_details_survive_json():
    err = E.ModelUnavailable("down", details={"url": "http://127.0.0.1:11434"})
    json.dumps(err.to_dict(), allow_nan=False)
