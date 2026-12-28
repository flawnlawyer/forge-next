"""A page that used up the memory limit must not leave its worker to the next page."""
from __future__ import annotations

import sys

import pytest

from forge.contracts.config import SandboxConfig
from forge.contracts.types import ProcessLimits, SandboxRequest
from forge.sandbox import PlaywrightSandbox, _isolation

DRAW = "const c = window.__forge.canvas.getContext('2d'); c.fillStyle = '#ff0000'; c.fillRect(0, 0, 200, 200);"
BOMB = "const h = []; for (let k = 0; k < 96; k++) h.push(new Float64Array(1024 * 1024).fill(k)); window.__hoard = h;"


def _request(code):
    return SandboxRequest(code=code, width=200, height=200, timeout_s=8.0, settle_ms=0,
                          checks=["window.__forge.colorFraction('#ff0000') > 0.5"])


@pytest.mark.browser
@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="counts Job Object limit messages")
def test_the_page_after_a_memory_bomb_gets_a_new_worker(session_artifacts):
    mb = 1024 * 1024
    limits = ProcessLimits(memory_bytes=512 * mb, cpu_time_s=120.0, wall_timeout_s=600.0)
    with PlaywrightSandbox(SandboxConfig(worker_limits=limits, timeout_s=8.0), artifacts=session_artifacts) as sb:
        assert sb.execute(_request(DRAW)).ok
        first = sb.worker_pid
        assert sb.execute(_request(DRAW)).ok and sb.worker_pid == first      # an ordinary page keeps the worker
        bomb = sb.execute(_request(BOMB))
        assert not bomb.ok
        after = sb.execute(_request(DRAW))
        assert after.ok and after.checks[0].passed and sb.worker_pid != first, after.error


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="Windows process table")
def test_the_process_check_allocates_its_buffer_only_once(monkeypatch):
    _isolation._processes()

    def refuse(*_):
        raise MemoryError
    monkeypatch.setattr(_isolation.ctypes, "create_string_buffer", refuse)
    assert len(_isolation._processes()) > 10
