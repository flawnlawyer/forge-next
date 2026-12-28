"""Sabotage cases of test_sec_network_isolation.py. They change a worker from the inside, so it runs in the test process, and
a worker needs a logon session of its own: that file starts this one through ``run_in_new_session``. Not collected directly."""
import os
import socket
import sys
import time
from pathlib import Path

import pytest

from forge.contracts.errors import SandboxUnavailable
from forge.contracts.types import SandboxRequest
from forge.sandbox import _isolation, _netns, _session

sys.path.insert(0, os.path.dirname(__file__))
from net_vectors import DRAW, VECTORS, Listeners  # noqa: E402


WINDOWS = sys.platform == "win32"
windows_only = pytest.mark.skipif(not WINDOWS, reason="Windows-only")
linux_only = pytest.mark.skipif(not _isolation.LINUX, reason="Linux-only")


def _request(code):
    return SandboxRequest(code=DRAW + code, width=100, height=100, timeout_s=6, settle_ms=700, checks=["__forge.pixel(5,5)[0]===255"])


@pytest.fixture(scope="module")
def net():
    with Listeners() as listeners:
        yield listeners


@pytest.fixture(scope="module")
def station():
    return _session.create_window_station() if WINDOWS else None     # one per session, so the workers here share it


# ------------------------------------------------------------------ a broken boundary is noticed
class _Out:
    def send(self, obj):
        pass


@pytest.fixture
def worker(station):
    """A real worker in this process, so that its boundary can be sabotaged."""
    from forge.sandbox._worker import Worker
    w = Worker(_Out())
    w.station = station
    yield w
    w.stop()


def _sabotage(monkeypatch, *, probe=False):
    """A fully open browser: with only the container removed, its pages crash before they could connect."""
    real = _isolation.launch_options

    def uncontained(exe, *a, **kw):
        opts = real(exe, *a, **kw)
        return dict(opts, executable_path=exe, args=opts["args"][4:] + ["--no-sandbox"])
    monkeypatch.setattr(_isolation, "launch_options", uncontained)
    if probe:
        monkeypatch.setattr("forge.sandbox._worker.Worker._probe",
                            lambda self: self.network.update(isolation="enforced"))


def test_probe_detects_a_browser_outside_the_container(worker, monkeypatch):
    _sabotage(monkeypatch)
    with pytest.raises(SandboxUnavailable, match="reached a local listener") as err:
        worker.start()
    assert err.value.details["network"]["isolation"] == "failed" and worker.browser is None


def test_token_check_detects_a_browser_outside_the_container(worker, monkeypatch):
    _sabotage(monkeypatch, probe=True)
    worker.start()
    res = worker.execute(1, _request(""))["result"]
    assert res["network"]["isolation"] == "failed" and not res["ok"]
    assert not any(c["passed"] for c in res["checks"]) and worker.browser is None
    assert _isolation.describe(res["network"], 0)["attempts"] == "unknown"


def _no_native_sandbox(monkeypatch):
    real = _isolation.launch_options

    def options(*a, **kw):
        opts = real(*a, **kw)
        return dict(opts, args=opts["args"] + ["--no-sandbox"])
    monkeypatch.setattr(_isolation, "launch_options", options)


def test_start_fails_without_the_native_sandbox(worker, monkeypatch):
    _no_native_sandbox(monkeypatch)
    with pytest.raises(SandboxUnavailable, match="native sandbox is not in force"):
        worker.start()
    assert worker.browser is None and not worker.chromium_sandbox


def test_token_check_detects_a_missing_native_sandbox(worker, monkeypatch):
    _no_native_sandbox(monkeypatch)
    monkeypatch.setattr("forge.sandbox._worker.Worker._probe", lambda self: self.network.update(isolation="enforced"))
    worker.start()
    res = worker.execute(1, _request(""))["result"]
    assert res["network"]["isolation"] == "failed" and "native sandbox" in res["network"]["reason"] and not res["ok"]
    assert not any(c["passed"] for c in res["checks"])


@windows_only
def test_station_is_created_only_once(station):
    with pytest.raises(OSError, match="CreateWindowStation"):
        _session.create_window_station()


def test_traffic_at_the_tripwire_fails_the_request(worker, monkeypatch):
    worker.start()
    real = _isolation.verify_browser

    def touched(exe):
        socket.create_connection(("127.0.0.1", worker.tripwire.port), timeout=2).close()
        time.sleep(0.1)
        return real(exe)
    monkeypatch.setattr(_isolation, "verify_browser", touched)
    resp = worker.execute(1, _request(""))
    res = resp["result"]
    assert not res["ok"] and "screenshot_b64" not in resp
    assert _isolation.describe(res["network"], 0)["attempts"] == "allowed"


def test_tripwire_catches_webrtc_from_an_open_browser(worker, monkeypatch, net):
    """Second layer alone: without the container the target still gets nothing and the attempt is noticed."""
    _sabotage(monkeypatch, probe=True)
    monkeypatch.setattr(_isolation, "FRAME_GUARD_JS", "")
    monkeypatch.setattr(_isolation, "verify_browser", lambda exe, **kw: 1)
    worker.start()
    new_context = worker.browser.new_context            # offline mode alone stops this vector in Chromium 161, before the tripwire
    monkeypatch.setattr(worker.browser, "new_context", lambda **kw: new_context(**dict(kw, offline=False)))
    net.take(0)
    res = worker.execute(1, _request(net.fill(VECTORS["webrtc_frame_turn_tcp"])))["result"]
    assert net.take() == [] and res["network"]["isolation"] == "failed" and res["network"]["escaped"]


@windows_only
@pytest.mark.parametrize("module,function", [
    ("_appcontainer", "register"), ("_appcontainer", "container_sid"), ("_appcontainer", "inspect_process"),
    ("_isolation", "container_browser"), ("_isolation", "new_user_data_dir"), ("_isolation", "_processes")])
def test_failing_windows_service_means_no_sandbox(worker, monkeypatch, module, function):
    """Simulated: really stopping Windows' services would change the security settings of the computer."""
    import importlib

    def fail(*a, **kw):
        raise OSError(1058, "the service cannot be started")
    monkeypatch.setattr(importlib.import_module("forge.sandbox." + module), function, fail)
    with pytest.raises((SandboxUnavailable, OSError)):
        worker.start()
    assert worker.browser is None and worker.network["isolation"] != "enforced"


@windows_only
def test_browser_does_not_start_without_the_station(worker, station):
    """Runs last: gives the station up. Chromium then makes its own, without access for the container, and aborts."""
    import ctypes
    assert ctypes.WinDLL("user32").CloseWindowStation(ctypes.c_void_p(station))
    with pytest.raises(SandboxUnavailable, match="cannot launch Chromium"):
        worker.start()


# ------------------------------------------------------------------ Linux
@linux_only
@pytest.mark.parametrize("function", ["inspect_process", "processes", "require_contained", "native_problem"])
def test_failing_check_means_no_sandbox(worker, monkeypatch, function):
    def fail(*a, **kw):
        raise PermissionError(13, "not readable")
    monkeypatch.setattr(_netns, function, fail)
    with pytest.raises((SandboxUnavailable, OSError)):
        worker.start()
    assert worker.browser is None and worker.network["isolation"] != "enforced"


@linux_only
@pytest.mark.parametrize("noticed_by", ["probe", "check"])
def test_container_with_the_hosts_network_is_noticed(worker, monkeypatch, tmp_path, noticed_by):
    """Everything is right except the network namespace, and the launcher's own check is gone too."""
    text = Path(_netns.__file__).read_text(encoding="utf-8")
    for old, new in (("uid, gid, _NEWNET | _NEWNS", "uid, gid, _NEWNS"),
                     ("    require_contained(inspect_process(os.getpid()), host) ", "    pass ")):
        assert text.count(old) == 1
        text = text.replace(old, new)
    (tmp_path / "launcher.py").write_text(text, encoding="utf-8")
    monkeypatch.setattr(_isolation._netns, "problem", lambda: "")
    monkeypatch.setattr(_isolation._netns, "__file__", str(tmp_path / "launcher.py"))
    if noticed_by == "check":
        monkeypatch.setattr("forge.sandbox._worker.Worker._probe", lambda self: self.network.update(isolation="enforced"))
        worker.start()
        res = worker.execute(1, _request(""))["result"]
        assert res["network"]["isolation"] == "failed" and "outside the network-less container" in res["network"]["reason"] and not res["ok"]
    else:
        with pytest.raises(SandboxUnavailable, match="reached a local listener"):
            worker.start()
    assert worker.browser is None
