import logging
from pathlib import Path

import pytest

from forge import config as fc
from forge.contracts.config import ForgeConfig
from forge.contracts.errors import ConfigError


def _write(tmp_path, text):
    p = tmp_path / "forge.toml"
    p.write_text(text, encoding="utf-8")
    return str(p)


def test_defaults_without_file(tmp_path):
    cfg = fc.load_config(env={"FORGE_HOME": str(tmp_path)})
    base = ForgeConfig()
    assert cfg.runtime == base.runtime and cfg.models == base.models
    assert cfg.storage.home == str(tmp_path)


def test_precedence_file_env_overrides(tmp_path):
    path = _write(tmp_path, '[runtime]\nworkers = 3\npoll_interval_s = 0.5\n'
                            '[models]\nprovider = "scripted"\ntemperature = 0.7\n'
                            '[resources.budget]\nmax_concurrency = 5\n')
    env = {"FORGE_RUNTIME_WORKERS": "4", "FORGE_RESOURCES_BUDGET_MAX_CONCURRENCY": "6",
           "FORGE_MODELS_NUM_THREADS": "2", "FORGE_SANDBOX_HEADLESS": "false",
           "FORGE_LIVE_OLLAMA": "1", "FORGE_UNRELATED_THING": "x", "FORGE_LOG_LEVEL": "debug",
           "FORGE_PLUGINS": "a.b, c.d"}
    cfg = fc.load_config(path, env=env, overrides={"runtime.workers": 7, "models": {"temperature": 0.1}})
    assert cfg.runtime.workers == 7                       # override beats env beats file
    assert cfg.runtime.poll_interval_s == 0.5             # file
    assert cfg.resources.budget.max_concurrency == 6      # nested env
    assert cfg.models.provider == "scripted" and cfg.models.temperature == 0.1
    assert cfg.models.num_threads == 2 and cfg.sandbox.headless is False
    assert cfg.log_level == "debug".upper() or cfg.log_level == "debug"
    assert cfg.plugins == ["a.b", "c.d"]


def test_default_file_and_forge_config_env(tmp_path):
    (tmp_path / "forge.toml").write_text("[runtime]\nworkers = 5\n", encoding="utf-8")
    assert fc.load_config(env={"FORGE_HOME": str(tmp_path)}).runtime.workers == 5
    other = tmp_path / "other.toml"
    other.write_text("[runtime]\nworkers = 6\n", encoding="utf-8")
    assert fc.load_config(env={"FORGE_HOME": str(tmp_path), "FORGE_CONFIG": str(other)}).runtime.workers == 6


@pytest.mark.parametrize("text,needle", [
    ("[runtime]\nworkers = 0\n", "runtime.workers"),
    ("[dashboard]\nport = 70000\n", "dashboard.port"),
    ("[sandbox]\ntimeout_s = 0\n", "sandbox.timeout_s"),
    ("[models]\nrequest_timeout_s = -1\n", "models.request_timeout_s"),
    ("[runtime]\nworkerz = 1\n", "unknown configuration key"),
    ("[runtime]\nworkers = \"many\"\n", "runtime.workers"),
    ("[runtime\n", "invalid TOML"),
])
def test_validation_errors(tmp_path, text, needle):
    with pytest.raises(ConfigError) as ei:
        fc.load_config(_write(tmp_path, text), env={})
    assert needle in str(ei.value)


def test_env_type_errors_and_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="runtime.workers"):
        fc.load_config(env={"FORGE_RUNTIME_WORKERS": "lots", "FORGE_HOME": str(tmp_path)})
    with pytest.raises(ConfigError, match="not found"):
        fc.load_config(str(tmp_path / "missing.toml"), env={})


def test_non_loopback_dashboard_warns(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger="forge.config"):
        cfg = fc.load_config(env={"FORGE_HOME": str(tmp_path), "FORGE_DASHBOARD_HOST": "0.0.0.0"})
    assert cfg.dashboard.host == "0.0.0.0"
    assert any("loopback" in r.message for r in caplog.records)
    assert fc.validate_config(ForgeConfig()) == []


def test_default_home(monkeypatch):
    assert fc.default_home({"FORGE_HOME": "/x/y"}) == Path("/x/y")
    if fc.sys.platform == "win32":
        assert fc.default_home({"LOCALAPPDATA": "C:/L"}) == Path("C:/L") / "forge"
    else:
        assert fc.default_home({"XDG_DATA_HOME": "/d"}) == Path("/d/forge")


def test_dump_toml_roundtrip(tmp_path):
    cfg = ForgeConfig()
    cfg.runtime.workers = 3
    cfg.models.num_threads = 4
    cfg.plugins = ["x.y"]
    cfg.extra = {"note": "hi \"there\"", "n": 2}
    cfg.storage.home = str(tmp_path)
    back = fc.load_config(_write(tmp_path, fc.dump_toml(cfg)), env={})
    assert back == cfg
    assert fc.load_config(_write(tmp_path, fc.dump_toml(ForgeConfig())), env={}) == ForgeConfig()


def test_redact():
    cfg = ForgeConfig()
    cfg.models.ollama_url = "http://user:pw@127.0.0.1:11434"
    cfg.extra = {"api_key": "sekrit", "nested": {"auth_token": "t"}, "_private": 1}
    r = fc.redact(cfg)
    assert r["models"]["ollama_url"] == "http://***@127.0.0.1:11434"
    assert r["extra"] == {"api_key": "***", "nested": {"auth_token": "***"}}
    assert r["models"]["keep_alive_s"] == 300.0


def test_open_forge_style_overrides():
    cfg = ForgeConfig()
    fc.apply_overrides(cfg, {"home": "/h", "runtime__workers": 2})
    assert cfg.storage.home == "/h" and cfg.runtime.workers == 2


def test_explicit_budget_keys_tracked(tmp_path):
    path = _write(tmp_path, "[resources.budget]\nmax_concurrency = 3\n")
    cfg = fc.load_config(path, env={"FORGE_RESOURCES_BUDGET_MAX_LOADED_MODELS": "2"},
                         overrides={"resources.budget.pause_on_battery": True, "runtime.workers": 1})
    assert fc.explicit_budget_keys(cfg) == ["max_concurrency", "max_loaded_models", "pause_on_battery"]
    assert "runtime.workers" in fc.explicit_keys(cfg)
    assert fc.explicit_budget_keys(ForgeConfig()) is None
    assert fc.explicit_budget_keys(fc.load_config(env={"FORGE_HOME": str(tmp_path / "x")})) == []


def test_config_init_style_dump_leaves_budget_auto(tmp_path):
    path = _write(tmp_path, fc.dump_toml(ForgeConfig(), comment_default_budget=True))
    cfg = fc.load_config(path, env={})
    assert cfg == ForgeConfig() and fc.explicit_budget_keys(cfg) == []


def test_redact_strips_user_home_directory():
    """Shared outputs (benchmark files, `config show`) must not reveal the OS username."""
    import os
    from forge.config import redact
    home = os.path.expanduser("~")
    out = redact({"storage": {"home": os.path.join(home, "forge")}, "p": home.replace("\\", "/") + "/x"})
    assert home not in str(out) and home.replace("\\", "/") not in str(out)
    assert out["storage"]["home"].startswith("~")
