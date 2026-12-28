"""The Linux boundary of ADR 0004 by itself: what a program in the container can reach, and how it ends.

The page vectors and the sabotage cases are in ``test_sec_network_isolation.py``, shared with Windows."""
from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import threading
import time

import pytest

from forge.contracts.config import SandboxConfig
from forge.contracts.types import SandboxRequest
from forge.sandbox import _isolation, _netns

sys.path.insert(0, os.path.dirname(__file__))
from net_vectors import DRAW, Listeners  # noqa: E402

linux = [pytest.mark.linux, pytest.mark.skipif(not _isolation.LINUX, reason="Linux namespaces")]
CURL, PYTHON = "/usr/bin/curl", "/usr/bin/python3"


def on_linux(test):
    for mark in linux:
        test = mark(test)
    return test


# ------------------------------------------------------------------ rules, on every platform
HOST = {"net": "h-net", "user": "h-user", "pid": "h-pid", "mnt": "h-mnt"}
FIRST = {"net": "c-net", "user": "c-user", "pid": "c-pid", "mnt": "c-mnt", "net_owners": ["c-user", "h-user"], "ways_out": 0,
         "capabilities": 0, "no_new_privs": 1, "seccomp": 2, "seccomp_filters": 1}
RENDERER = dict(FIRST, net="r-net", user="r-user", pid="r-pid", net_owners=["r-user", "c-user", "h-user"], seccomp_filters=3)


def test_rules_accept_the_intended_state():
    _netns.require_contained(FIRST, HOST)
    _netns.require_contained(FIRST, HOST, FIRST)
    _netns.require_contained(RENDERER, HOST, FIRST)
    assert _netns.native_problem(RENDERER, FIRST) is None


@pytest.mark.parametrize("change", [
    {"net": "h-net"}, {"user": "h-user"}, {"pid": "h-pid"}, {"mnt": "h-mnt"}, {"net_owners": ["h-user"]}, {"ways_out": 1},
    {"net_owners": ["other", "h-user"]}, {"no_new_privs": 0}, {"seccomp": 0}, {"capabilities": 1, "user": "c-user"}])
def test_rules_refuse_each_missing_protection(change):
    with pytest.raises(_netns.NamespaceError):
        _netns.require_contained(dict(RENDERER, **change), HOST, FIRST)


@pytest.mark.parametrize("change", [
    {"user": "c-user"}, {"net": "c-net"}, {"pid": "c-pid"}, {"seccomp": 0}, {"seccomp_filters": 1}, {"capabilities": 1}, {"no_new_privs": 0}])
def test_rules_refuse_a_renderer_without_its_own_sandbox(change):
    assert _netns.native_problem(dict(RENDERER, **change), FIRST)


@pytest.mark.parametrize("setting,value,text", [
    ("kernel/apparmor_restrict_unprivileged_userns", 1, "AppArmor"), ("kernel/unprivileged_userns_clone", 0, "unprivileged_userns_clone"),
    ("user/max_user_namespaces", 0, "max_user_namespaces")])
def test_hint_names_the_setting(monkeypatch, setting, value, text):
    monkeypatch.setattr(_netns, "_sysctl", lambda name: value if name == setting else None)
    assert text in _netns._hint()


# ------------------------------------------------------------------ a native program in the container
def _launch(argv, **kw):
    kw = dict(dict(capture_output=True, text=True, timeout=20), **kw)
    return subprocess.run([sys.executable, "-I", _netns.__file__, "--launch", str(os.getpid())] + argv, **kw)


@pytest.fixture(scope="module")
def net():
    with Listeners() as listeners:
        yield listeners


@on_linux
@pytest.mark.parametrize("host", ["127.0.0.1", "[::1]"])
def test_loopback_is_out_of_reach(net, host):
    cmd = [CURL, "-g", "-s", "-m", "3", "-o", "/dev/null", "http://%s:%d/" % (host, net.t4 if host == "127.0.0.1" else net.t6)]
    net.take(0)
    assert subprocess.run(cmd, timeout=15).returncode == 0 and len(net.take()) == 1          # control
    out = _launch(cmd)
    assert out.returncode == 7 and "forge-netns" not in out.stderr, out                      # curl ran, and could not connect
    assert net.take() == []


@on_linux
@pytest.mark.parametrize("kind", ["abstract", "path"])
def test_unix_sockets_of_the_host_are_out_of_reach(tmp_path, kind):
    """D-Bus, Docker and X11 listen on such sockets. A network namespace alone hides only the abstract ones."""
    name = "forge-test-%d" % os.getpid() if kind == "abstract" else str(tmp_path / "s")
    hits, server = [], socket.socket(socket.AF_UNIX)
    server.bind("\0" + name if kind == "abstract" else name)
    server.listen(5)

    def serve():
        while True:
            try:
                c, _ = server.accept()
            except OSError:
                return
            hits.append(1)
            c.recv(1000)
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            c.close()
    threading.Thread(target=serve, daemon=True).start()
    cmd = [CURL, "-s", "-m", "3", "--abstract-unix-socket" if kind == "abstract" else "--unix-socket", name, "http://x/"]
    try:
        assert subprocess.run(cmd, timeout=15).returncode == 0 and hits == [1]               # control
        assert _launch(cmd).returncode == 7 and hits == [1]
    finally:
        server.close()


_LOOK = """import os, socket
def t(f):
    try: return f() or 'yes'
    except OSError as e: return e.errno
print([t(lambda: socket.socket(f, socket.SOCK_STREAM).close()) for f in (1, 2, 10, 40)])
print(sorted(os.listdir('/')), os.path.exists(%r), [p for p in os.listdir('/proc') if p.isdigit()].__len__() < 5)
print([t(lambda: open(p, 'w').close()) for p in ('/x', '/usr/x', '/etc/x', '/proc/sys/kernel/hostname')])
import ctypes; l = ctypes.CDLL(None, use_errno=True)
print(l.syscall(425, 8, 0), ctypes.get_errno())
"""


@on_linux
def test_what_a_program_in_the_container_sees(tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("x")
    sockets, files, writes, uring = _launch([PYTHON, "-I", "-c", _LOOK % str(secret)]).stdout.strip().splitlines()
    assert sockets == "['yes', 'yes', 'yes', 97]"                     # the last is vsock, which has no namespaces
    assert files.endswith("False True") and "home" not in files and "'run'" not in files
    assert all(int(x) in (13, 30) for x in writes.strip("[]").split(","))
    assert uring == "-1 1"


@on_linux
def test_launcher_fails_closed(tmp_path):
    missing = _launch([str(tmp_path / "missing")])
    assert missing.returncode == _netns.LAUNCH_FAILED_EXIT and "forge-netns" in missing.stderr
    s = socket.socket()
    try:                                                             # a socket of the host's network as standard input
        out = _launch(["/usr/bin/true"], stdin=s)
        assert out.returncode == _netns.LAUNCH_FAILED_EXIT and "network socket" in out.stderr
    finally:
        s.close()
    stranger = subprocess.run([sys.executable, "-I", _netns.__file__, "--launch", "4194000", "/usr/bin/true"], timeout=20)
    assert stranger.returncode == _netns.LAUNCH_FAILED_EXIT          # started for a worker that is not there
    assert _launch(["/usr/bin/true"]).returncode == 0


@on_linux
@pytest.mark.parametrize("step", ["_NEWNET | ", "_NEWPID | ", "    _drop_rights()\n", "user namespace"])
def test_launcher_refuses_an_incomplete_container(tmp_path, step):
    text = open(_netns.__file__, encoding="utf-8").read()
    if step == "user namespace":
        text = text.replace("_ok(_libc().unshare(_NEWUSER | flags), \"unshare\")", "return")
    else:
        before, after = text.split("def launch(") if "NEW" in step else ("", text)
        assert after.count(step) == 1
        text = before + "def launch(" * bool(before) + after.replace(step, "")
    (tmp_path / "l.py").write_text(text, encoding="utf-8")
    out = subprocess.run([sys.executable, "-I", str(tmp_path / "l.py"), "--launch", str(os.getpid()), "/usr/bin/echo", "started"],
                         capture_output=True, text=True, timeout=20)
    assert out.returncode == _netns.LAUNCH_FAILED_EXIT and "started" not in out.stdout, out


# ------------------------------------------------------------------ the end of a container
def _alive(pids):
    return [p for p in pids if _netns.running(p)]


def _gone(pids, seconds=5.0):
    until = time.monotonic() + seconds
    while _alive(pids) and time.monotonic() < until:
        time.sleep(0.02)
    return not _alive(pids)


def _below(pid):
    procs, out, todo = _netns.processes(), [], [pid]
    while todo:
        at = todo.pop()
        kids = [p for p, (parent, _) in procs.items() if parent == at]
        out += kids
        todo += kids
    return out


@on_linux
def test_a_new_session_does_not_survive_the_launcher():
    p = subprocess.Popen([sys.executable, "-I", _netns.__file__, "--launch", str(os.getpid()),
                          PYTHON, "-c", "import subprocess, time; subprocess.Popen(['/usr/bin/sleep', '60'], start_new_session=True); time.sleep(60)"])
    try:
        until = time.monotonic() + 10
        while len(_below(p.pid)) < 3 and time.monotonic() < until:
            time.sleep(0.05)
        pids = _below(p.pid)
        assert len(pids) >= 3
        assert len({_netns._read(x, "stat").rsplit(")", 1)[1].split()[3] for x in pids}) >= 2       # several sessions
    finally:
        p.kill()
        p.wait(10)
    assert _gone(pids)


# ------------------------------------------------------------------ the browser
def contained(pids):
    """(first process of the container, {pid: state} of the others) among ``pids``, read from the kernel."""
    host, procs, info = _netns._ns(os.getpid(), "pid"), _netns.processes(), {}
    for pid in pids:
        try:
            state = _netns.inspect_process(pid)
        except OSError:
            assert _netns.ends(pid)
            continue
        if state["pid"] != host:
            info[pid] = state
    first = [p for p in info if procs.get(p, (0,))[0] not in info]
    return {p: info[p] for p in first}, {p: i for p, i in info.items() if p not in first}


def _request(code="", **kw):
    return SandboxRequest(code=DRAW + code, width=100, height=100, timeout_s=8, checks=["__forge.pixel(5,5)[0]===255"], **kw)


@pytest.fixture(scope="module")
def sandbox(tmp_path_factory):
    from forge.artifacts import FileArtifactStore
    from forge.sandbox import PlaywrightSandbox
    with PlaywrightSandbox(SandboxConfig(), artifacts=FileArtifactStore(str(tmp_path_factory.mktemp("ns")))) as sb:
        assert sb.available(), sb._unavailable_reason
        yield sb


@on_linux
@pytest.mark.browser
def test_state_of_every_browser_process(sandbox):
    assert sandbox.execute(_request()).ok
    done = []
    run = threading.Thread(target=lambda: done.append(sandbox.execute(_request(settle_ms=2500))))
    run.start()                                                     # renderers exist only while a request runs
    time.sleep(1.2)
    first, others = contained(sandbox.worker_job_pids())
    run.join(20)
    assert done[0].ok, done[0].error
    (first,), host = first.values(), {k: _netns._ns(os.getpid(), k) for k in ("net", "user", "pid", "mnt")}
    assert first["net"] == done[0].resource_usage.limits_applied["network"]["container"]
    kinds = {}
    for info in others.values():
        _netns.require_contained(info, host, first)
        kinds.setdefault(info["type"], []).append(info)
    print({k: [(i["net"] == first["net"], i["seccomp_filters"], i["capabilities"]) for i in v] for k, v in kinds.items()})
    assert len(kinds["browser"]) >= 1 and len(others) >= 4
    assert kinds["renderer"] and not any(_netns.native_problem(i, first) for i in kinds["renderer"])


@on_linux
@pytest.mark.browser
@pytest.mark.parametrize("victim", ["worker", "driver", "launcher", "first", "group"])
def test_the_browser_ends_with_each_process_above_it(sandbox, victim):
    assert sandbox.execute(_request()).ok
    worker, pids = sandbox.worker_pid, sandbox.worker_job_pids()
    first, others = contained(pids)
    (first,), procs = first, _netns.processes()
    launcher = procs[first][0]
    assert len(others) >= 3 and set(others) | {first, launcher, procs[launcher][0], worker} <= set(pids)
    if victim == "group":
        sandbox._drop_worker(sandbox._holder[0], kill=True)
    else:
        os.kill({"worker": worker, "driver": procs[launcher][0], "launcher": launcher, "first": first}[victim], signal.SIGKILL)
    assert _gone(list(others) + [first, launcher])
    if victim == "driver":                                          # the worker cannot start a browser any more, and says so
        sandbox.execute(_request())
        assert not sandbox.execute(_request()).ok
        sandbox._drop_worker(sandbox._holder[0], kill=True)
    for _ in range(3):                                              # the request that meets the dead browser may fail
        r = sandbox.execute(_request())
        if r.ok:
            break
    assert r.ok and r.resource_usage.limits_applied["network"]["isolation"] == "enforced"


@on_linux
@pytest.mark.browser
def test_every_new_process_is_contained_when_browser_processes_die(sandbox):
    """The state is read from outside all the time, while each kind of browser process is killed."""
    seen, stop, host = {}, threading.Event(), {k: _netns._ns(os.getpid(), k) for k in ("net", "user", "pid", "mnt")}

    def watch():
        while not stop.is_set():
            first, others = contained(sandbox.worker_job_pids())
            for pid, info in others.items():
                container = next(iter(first.values())) if len(first) == 1 else None
                seen[(pid, info["type"])] = (info, container)
            time.sleep(0.005)
    assert sandbox.execute(_request()).ok
    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        for kind in ("renderer", "gpu-process", "utility", "browser"):
            def kill():
                for pid, info in contained(sandbox.worker_job_pids())[1].items():
                    if info["type"] == kind:
                        os.kill(pid, signal.SIGKILL)
            timer = threading.Timer(0.8, kill)
            timer.start()
            r = sandbox.execute(_request(settle_ms=2000))
            timer.join()
            if kind in ("renderer", "browser"):
                assert not r.ok and not any(c.passed for c in r.checks), kind
            r = sandbox.execute(_request())
            assert r.ok and r.resource_usage.limits_applied["network"]["isolation"] == "enforced", kind
        assert watcher.is_alive()
    finally:
        stop.set()
        watcher.join(5)
    assert {k for _, k in seen} >= {"browser", "renderer", "gpu-process", "utility", "zygote"} and len(seen) > 12
    for info, container in seen.values():
        assert info["net_owners"][-1] == host["user"]
        # While one browser ends and the next starts, the snapshot has no first process or two. The container's user namespace is then
        # still known: the one directly below the host's. Chromium's zygote holds a capability, but over a namespace inside that one.
        user = info["net_owners"][-2]
        assert container is None or container["user"] == user
        _netns.require_contained(info, host, container or {"user": user})


@on_linux
@pytest.mark.browser
def test_other_browsers_and_visible_windows_are_refused(tmp_path):
    from forge.artifacts import FileArtifactStore
    from forge.contracts.errors import SandboxUnavailable
    from forge.sandbox import PlaywrightSandbox
    with PlaywrightSandbox(SandboxConfig(headless=False), artifacts=FileArtifactStore(str(tmp_path))) as sb:
        with pytest.raises(SandboxUnavailable, match="only the bundled headless Chromium"):
            sb.execute(_request())
