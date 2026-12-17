"""Shared helpers for cross-module integration tests (A7 QA). Imported by test_int_* modules.

Everything here is written against docs/INTERFACES.md only. Tests skip cleanly while the
modules they need are not merged yet (``pytest.importorskip``); once merged they run for real.
File names are prefixed ``test_int_`` to avoid basename clashes with per-module test dirs.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _forge_src() -> str:
    """The sys.path entry the imported ``forge`` package came from (so subprocesses test the same code)."""
    import forge
    return str(Path(forge.__file__).resolve().parents[1])

RED_SQUARE_JS = r"""
const c = window.__forge && window.__forge.canvas ? window.__forge.canvas
        : document.getElementById('forge-canvas');
const ctx = c.getContext('2d');
ctx.fillStyle = '#ffffff';
ctx.fillRect(0, 0, c.width, c.height);
ctx.fillStyle = '#ff0000';
ctx.fillRect(Math.floor(c.width / 4), Math.floor(c.height / 4), Math.floor(c.width / 2), Math.floor(c.height / 2));
"""


def require(module: str, *names: str):
    """importorskip + skip if a public name from INTERFACES.md is not there yet."""
    mod = pytest.importorskip(module)
    for n in names:
        if not hasattr(mod, n):
            pytest.skip("%s.%s not available yet (INTERFACES.md)" % (module, n))
    return mod


def make_config(tmp_path: Path, *, provider: str = "scripted", sandbox: str = "fake"):
    from forge.contracts.config import ForgeConfig
    cfg = ForgeConfig()
    cfg.storage.home = str(tmp_path / "forge-home")
    cfg.models.provider = provider
    cfg.sandbox.backend = sandbox
    cfg.sandbox.timeout_s = 10.0
    cfg.sandbox.worker_limits.memory_bytes = 512 * 1024 * 1024   # CLAUDE.md: child <= 512 MB
    cfg.runtime.workers = 1
    cfg.runtime.poll_interval_s = 0.05
    cfg.pipeline.strategy = "single"
    cfg.pipeline.budget = 1
    return cfg


def open_forge_or_skip(cfg, **kw):
    api = require("forge.api", "Forge")
    try:
        return api.Forge(cfg, **kw)
    except ImportError as exc:  # a module the facade needs is not merged yet
        pytest.skip("Forge facade dependencies missing: %s" % exc)


def health_components(h: dict) -> dict:
    """``health()`` schema is not fixed by INTERFACES.md; accept {"components": {...}} or flat."""
    comps = h.get("components") if isinstance(h.get("components"), dict) else h
    return {k: v for k, v in comps.items() if isinstance(v, dict)}


def cli_env(tmp_path: Path, **extra: str) -> dict:
    """Minimal environment for subprocess CLI runs: never copies the whole parent env."""
    keep = ("SYSTEMROOT", "SystemRoot", "PATH", "TEMP", "TMP", "HOME", "USERPROFILE", "LOCALAPPDATA",
            "APPDATA", "PLAYWRIGHT_BROWSERS_PATH", "LANG", "LC_ALL", "COMSPEC", "PATHEXT")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    home = str(tmp_path / "forge-home")
    env.update({
        "PYTHONPATH": _forge_src(),
        "PYTHONIOENCODING": "utf-8",
        "FORGE_HOME": home,
        "FORGE_STORAGE_HOME": home,
        "FORGE_MODELS_PROVIDER": "scripted",
        "FORGE_SANDBOX_BACKEND": "fake",
        "FORGE_RUNTIME_WORKERS": "1",
    })
    env.update(extra)
    return env


def run_cli(args, env, timeout=180):
    import subprocess
    return subprocess.run([sys.executable, "-m", "forge", *args], capture_output=True, text=True,
                          env=env, timeout=timeout, cwd=str(ROOT))
