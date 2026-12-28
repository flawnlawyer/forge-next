"""F1: generated code must not reach the network, and FORGE must not claim more than it checked.

The listeners are on loopback only. ``test_control_*`` run the same code in a browser WITHOUT the boundary: they must
record connections, otherwise the zero counts of the other tests would mean nothing.
Tests without a platform mark run on Windows and Linux. What only Linux has is in ``test_sec_linux_namespaces.py``.
"""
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
from forge.contracts.errors import SandboxUnavailable
from forge.contracts.types import SandboxRequest
from forge.sandbox import _appcontainer as ac
from forge.sandbox import _isolation

sys.path.insert(0, os.path.dirname(__file__))
from net_vectors import DRAW, VECTORS, Listeners  # noqa: E402

WINDOWS = sys.platform == "win32"
# Only the kind of system decides: on Linux a sandbox that does not start must fail these tests, not skip them.
pytestmark = [pytest.mark.browser, pytest.mark.skipif(not (WINDOWS or _isolation.LINUX), reason="no network isolation on this platform")]


def windows_only(test):
    return pytest.mark.windows(pytest.mark.skipif(not WINDOWS, reason="AppContainer and logon sessions are Windows-only")(test))


# Reached a listener, unreported and with ok=True, at commit 823cf8e.
_PROBE = ac.NAME_PREFIX + "1.test"                     # no process has id 1: removed by the next worker as a leftover
ESCAPED = ["speculation_prerender", "speculation_prefetch", "webrtc_frame_turn_tcp", "webrtc_frame_turns_tls",
           "webrtc_frame_turn_tcp_ipv6", "webrtc_srcdoc_turn_tcp"]


def _request(code, **kw):
    kw.setdefault("settle_ms", 700)
    return SandboxRequest(code=DRAW + code, width=100, height=100, timeout_s=kw.pop("timeout_s", 6),
                          checks=["__forge.pixel(5,5)[0]===255"], **kw)


@pytest.fixture(scope="module")
def net():
    with Listeners() as listeners:
        yield listeners


# ------------------------------------------------------------------ controls: no boundary
@pytest.fixture(scope="module")
def open_page_hits(net):
    """Run the escaping vectors with interception, CSP and stubs only.

    Without offline mode, which the vulnerable version also used: it does not stop them in Chromium 151 (Playwright 1.62) but
    does in 161 (1.66.1), and then the listeners would not be shown to notice anything (evidence/f1/offline_mode-*.json).
    """
    sync_api = pytest.importorskip("playwright.sync_api")
    from forge.sandbox._harness import build_harness
    from forge.sandbox._worker import CHROMIUM_ARGS
    hits = {}
    with sync_api.sync_playwright() as pw:
        browser = pw.chromium.launch(args=CHROMIUM_ARGS, chromium_sandbox=True)
        for name in ESCAPED:
            ctx = browser.new_context(service_workers="block")
            ctx.route("**/*", lambda route: route.abort())
            page = ctx.new_page()
            page.set_content(build_harness(_request("")))
            net.take(0)
            page.evaluate("(c) => window.__forgeRun(c)", net.fill(VECTORS[name]))
            deadline = time.monotonic() + 5
            while not net.hits and time.monotonic() < deadline:
                page.wait_for_timeout(50)
            hits[name] = net.take(0)
            ctx.close()
        browser.close()
    return hits


@pytest.mark.parametrize("name", ESCAPED)
def test_control_vector_escapes_without_the_boundary(open_page_hits, name):
    assert open_page_hits[name], "the control reached nothing: the matching isolation test proves nothing"


# ------------------------------------------------------------------ the boundary
@pytest.fixture(scope="module")
def sandbox(open_page_hits, tmp_path_factory):          # after the control browser has closed: one at a time
    from forge.artifacts import FileArtifactStore
    from forge.sandbox import PlaywrightSandbox
    sb = PlaywrightSandbox(SandboxConfig(), artifacts=FileArtifactStore(str(tmp_path_factory.mktemp("net"))))
    if WINDOWS and not sb.available():
        pytest.skip("Playwright/Chromium not available")
    assert sb.available(), sb._unavailable_reason
    yield sb
    sb.close()


def _network(result):
    return result.resource_usage.limits_applied["network"]


@pytest.mark.parametrize("name", sorted(VECTORS))
def test_vector_reaches_nothing(sandbox, net, name):
    net.take(0)
    r = sandbox.execute(_request(net.fill(VECTORS[name])))
    assert net.take() == []
    info = _network(r)
    assert info["isolation"] == "enforced" and info["verified"] == "after_request", info
    assert info["attempts"] == ("blocked" if r.blocked_requests else "not_observed")
    if name in ESCAPED:
        assert info["attempts"] == "blocked", "the attempt was not reported"


def _socket_code(net, body):
    return net.fill("{F}const log=e=>console.log('WS '+e);" + body)


@pytest.mark.parametrize("delay", [0, 100])
def test_blocked_websocket_does_not_hang_the_request(sandbox, net, delay):
    """S1: closing the socket inside Playwright's handler never returned, so each one cost the host timeout and the worker."""
    assert sandbox.execute(_request("")).ok
    worker = sandbox.worker_pid
    net.take(0)
    code = _socket_code(net, "setTimeout(()=>{const s=new w.WebSocket('ws://{T4}/w');s.onopen=()=>log('open');s.onerror=()=>log('error');"
                             "s.onclose=e=>log('close '+e.code)},%d);" % delay)
    r = sandbox.execute(_request(code))
    assert net.take() == [] and _network(r)["isolation"] == "enforced" and _network(r)["attempts"] == "blocked"
    assert r.ok and r.checks[0].passed and r.duration_s < 4, r.error
    assert sandbox.worker_pid == worker, "the worker was restarted"
    assert any(b.startswith("websocket:ws://127.0.0.1") for b in r.blocked_requests)
    events = [c for c in r.console if "WS " in c]
    assert len(events) == 1 and "WS close 1008" in events[0], events     # the program never believes that it is connected


def test_many_websockets_do_not_hang_the_request(sandbox, net):
    assert sandbox.execute(_request("")).ok
    worker = sandbox.worker_pid
    net.take(0)
    r = sandbox.execute(_request(_socket_code(net, "for(let i=0;i<300;i++)new w.WebSocket('ws://{T4}/'+i).onclose=()=>{window.n=(window.n||0)+1;if(n===300)log('all')};"),
                                 settle_ms=2000))
    assert r.ok and net.take() == [] and sandbox.worker_pid == worker, r.error
    assert any("WS all" in c for c in r.console)


def test_quiet_program_is_not_observed_rather_than_clean(sandbox):
    r = sandbox.execute(_request(""))
    assert r.ok and r.checks[0].passed
    assert _network(r)["attempts"] == "not_observed" and _network(r)["observed_attempts"] == 0


def _kill(pid):
    if WINDOWS:
        subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, timeout=15)
    else:
        os.kill(pid, signal.SIGKILL)


def _browser_tokens(sandbox):
    """Tokens of the browser processes in the job. One that ends while it is read is left out; a live one never is."""
    if not WINDOWS:
        from test_sec_linux_namespaces import contained
        return contained(sandbox.worker_job_pids())[1]
    procs, tokens = _isolation._processes(), {}
    for pid in sandbox.worker_job_pids():
        if "chrome" not in procs.get(pid, (0, ""))[1].lower():
            continue
        try:
            tokens[pid] = ac.inspect_process(pid)
        except ac.AppContainerError:
            until = time.monotonic() + 2                # an ending process stays in the list for a moment
            while pid in _isolation._processes():
                if time.monotonic() > until:
                    raise
                time.sleep(0.02)
    return tokens


@windows_only
@pytest.mark.parametrize("ends", [True, False])
def test_token_helper_leaves_out_only_processes_that_ended(monkeypatch, ends):
    class Job:
        def worker_job_pids(self):
            return [11, 12]

    def inspect(pid):
        if pid == 11:
            raise ac.AppContainerError("cannot read a process's command line")
        return {"pid": pid}

    both, left = {11: (1, "chrome.exe"), 12: (1, "chrome.exe")}, {12: (1, "chrome.exe")}
    lists = [both, both, left]                          # still listed once after the failed read, then gone
    monkeypatch.setattr(_isolation, "_processes", lambda: lists.pop(0) if ends else both)
    monkeypatch.setattr(ac, "inspect_process", inspect)
    if ends:
        assert _browser_tokens(Job()) == {12: {"pid": 12}}
    else:
        with pytest.raises(ac.AppContainerError):
            _browser_tokens(Job())


def test_a_reused_parent_number_does_not_make_other_programs_our_children():
    sec = 10_000_000
    table = {4: (0, "System", 0), 700: (500, "wininit.exe", 10 * sec), 900: (700, "chrome.exe", 90 * sec),   # 500 ended long ago
             100: (4, "python.exe", 50 * sec), 500: (100, "node.exe", 60 * sec), 501: (500, "chrome.exe", 61 * sec),
             502: (500, "chrome.exe", 60 * sec - sec // 2), 503: (77, "x.exe", sec)}
    parents = {pid: p for pid, (p, _) in _isolation._true_parents(table).items()}
    assert parents == {4: 0, 700: 0, 900: 700, 100: 4, 500: 100, 501: 500, 502: 500, 503: 77}


@windows_only
def test_the_process_table_agrees_with_an_independent_reader():
    psutil = pytest.importorskip("psutil")
    child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        table, start = _isolation._process_table(), psutil.Process(child.pid).create_time()
        parent, name, created = table[child.pid]
        assert (parent, name.lower()) == (os.getpid(), os.path.basename(psutil.Process(child.pid).name()).lower())
        assert abs(created / 1e7 - 11644473600 - start) < 0.01 and _isolation._processes()[child.pid][0] == os.getpid()
        assert len(set(table) & set(psutil.pids())) > 0.9 * len(table)
    finally:
        child.communicate()


@windows_only
@pytest.mark.parametrize("ends", [True, False])
def test_verification_forgives_only_a_process_that_is_ending(monkeypatch, ends):
    me, sid = os.getpid(), _isolation.own_identity()
    fine = {"app_container": True, "capabilities": 0, "sid": sid, "type": "browser"}
    both, left = {11: (me, "chrome.exe"), 12: (me, "chrome.exe")}, {12: (me, "chrome.exe")}
    lists = [both, both, both, left]                    # unreadable, still listed twice, then gone

    def inspect(pid):
        if pid == 11:
            raise ac.AppContainerError("cannot read a process's command line")
        return fine
    monkeypatch.setattr(_isolation, "_processes", lambda: (lists.pop(0) if len(lists) > 1 else left) if ends else both)
    monkeypatch.setattr(ac, "inspect_process", inspect)
    monkeypatch.setattr(_isolation, "ENDING_MS", 300)
    if ends:
        assert _isolation.verify_browser("chrome.exe") == 1
    else:
        with pytest.raises(SandboxUnavailable, match="cannot inspect"):
            _isolation.verify_browser("chrome.exe")


@windows_only
def test_every_browser_process_has_a_token_without_network_rights(sandbox):
    assert sandbox.execute(_request("")).ok
    tokens = _browser_tokens(sandbox)
    assert len(tokens) >= 2
    for info in tokens.values():
        assert info["app_container"] and info["capabilities"] == 0 and info["sid"] == sandbox._holder[0].ready["network"]["container"]


@windows_only
def test_native_sandbox_is_on_inside_the_container(sandbox):
    """Same per-process restrictions as Chromium applies outside a container (evidence/f1/protections-*.json)."""
    assert sandbox.execute(_request("")).ok
    done, kinds = [], {}
    run = threading.Thread(target=lambda: done.append(sandbox.execute(_request("", settle_ms=2500))))
    run.start()                                         # renderers exist only while a request runs
    time.sleep(1.2)
    for info in _browser_tokens(sandbox).values():
        kinds.setdefault(info["type"], []).append(info)
    run.join(20)
    r = done[0]
    assert r.ok and r.resource_usage.limits_applied["chromium_sandbox"] is True and r.dom_stats["chromium_sandbox"] is True
    assert kinds["renderer"] and all(i["restricted"] and i["integrity"] == 0 for i in kinds["renderer"])
    assert all(i["restricted"] for i in kinds["gpu-process"])


@windows_only
def test_everything_runs_in_the_job(sandbox):
    """A new logon session must not be a way out of the Job Object: the job holds the worker, driver and browser, and kills them."""
    assert sandbox.execute(_request("")).ok
    pids, procs = set(sandbox.worker_job_pids()), _isolation._processes()
    inner = int(sandbox._holder[0].ready["pid"])
    assert inner != sandbox.worker_pid and inner in pids
    below, todo = set(), [inner]
    while todo:
        p = todo.pop()
        below.add(p)
        todo += [c for c, (parent, _) in procs.items() if parent == p and c not in below]
    assert len(below) >= 6 and below <= pids
    sandbox._drop_worker(sandbox._holder[0], kill=True)
    deadline = time.monotonic() + 5
    while below & set(_isolation._processes()) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not below & set(_isolation._processes())


def test_isolation_survives_browser_and_worker_restart(sandbox, net):
    leak = _request(net.fill(VECTORS["speculation_prerender"]))
    assert sandbox.execute(leak).ok
    worker, old = sandbox.worker_pid, set(_browser_tokens(sandbox))
    procs = _isolation._processes()
    root = next(p for p in old if procs[p][0] not in old)
    _kill(root)
    for _ in range(3):                                  # the request that meets the dead browser may fail
        r = sandbox.execute(leak)
        if r.ok:
            break
    assert r.ok and sandbox.worker_pid == worker and _network(r)["isolation"] == "enforced"
    assert old.isdisjoint(_browser_tokens(sandbox))
    sandbox._drop_worker(sandbox._holder[0], kill=True)
    r = sandbox.execute(leak)
    assert r.ok and sandbox.worker_pid != worker and _network(r)["isolation"] == "enforced"
    assert net.take() == []


# ------------------------------------------------------------------ the operating system, without a browser
_CURL = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "curl.exe")


@windows_only
@pytest.mark.parametrize("host", ["127.0.0.1", "[::1]"])
def test_container_blocks_a_native_program(net, host):
    if not os.path.isfile(_CURL):
        pytest.skip("curl.exe not present")
    port = net.t4 if host == "127.0.0.1" else net.t6
    cmd = [_CURL, "-g", "-s", "-m", "3", "-o", "NUL", "http://%s:%d/" % (host, port)]
    net.take(0)
    assert subprocess.run(cmd, timeout=15).returncode == 0 and len(net.take()) == 1          # control
    launcher = [sys.executable, "-I", ac.__file__, "--launch", _PROBE]
    assert subprocess.run(launcher + cmd, timeout=15, capture_output=True).returncode != 0
    assert net.take() == []


@windows_only
def test_launcher_fails_closed(tmp_path):
    out = subprocess.run([sys.executable, "-I", ac.__file__, "--launch", _PROBE, str(tmp_path / "missing.exe")],
                         capture_output=True, text=True, timeout=15)
    assert out.returncode == ac.LAUNCH_FAILED_EXIT and "forge-appcontainer" in out.stderr


# ------------------------------------------------------------------ the private logon session
_ENTER = "import sys; from forge.sandbox._session import run_in_new_session as r; sys.exit(r([sys.executable] + sys.argv[1:]))"


def _env():
    from forge.sandbox._playwright import _child_env
    return _child_env()


@windows_only
def test_job_memory_limit_holds_in_the_new_session():
    from forge.contracts.types import ProcessLimits
    from forge.resources.limits import spawn_limited
    code = "try:\n b = bytearray(%d << 20); print('got it')\nexcept MemoryError: print('refused')"
    seen = []
    for mb in (40, 300):                                # the first is the control: the program itself works
        lp = spawn_limited([sys.executable, "-c", _ENTER, "-c", code % mb], ProcessLimits(memory_bytes=200 << 20, wall_timeout_s=30),
                           env=_env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        with lp:
            seen.append(lp.popen.communicate(timeout=30)[0].strip())
    assert seen == ["got it", "refused"]


@windows_only
def test_new_session_passes_exit_code_and_streams_and_keeps_the_user():
    from forge.sandbox import _session
    code = "import sys; from forge.sandbox import _session as s; print(s.entered(), s.logon_id(), s._user_sid(), sys.stdin.read()); sys.exit(7)"
    out = subprocess.run([sys.executable, "-c", _ENTER, "-c", code], input="hello", capture_output=True, text=True, env=_env(), timeout=30)
    entered, logon, user, text = out.stdout.split()
    assert out.returncode == 7 and entered == "True" and text == "hello"
    assert logon != _session.logon_id() and user == _session._user_sid()


@windows_only
def test_shared_window_station_is_never_touched(monkeypatch):
    from forge.sandbox import _session
    for marker in (None, "1", _session.logon_id()):
        monkeypatch.delenv(_session.CALLER, raising=False)
        if marker:
            monkeypatch.setenv(_session.CALLER, marker)
        with pytest.raises(ac.AppContainerError, match="not in a logon session of its own"):
            _session.create_window_station()


@windows_only
def test_worker_reports_when_no_session_can_be_created():
    """Without a private session there is no fallback."""
    code = ("from forge.sandbox import _session, _worker\n"
            "def no(argv): raise OSError(1058, 'service disabled')\n"
            "_session.run_in_new_session = no\nraise SystemExit(_worker.main([]))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=_env(), timeout=30)
    assert out.returncode == 2 and '"event":"fatal"' in out.stdout and "own logon session" in out.stdout


# ------------------------------------------------------------------ one container per sandbox
_PS = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
_ATTACK = ("try{[IO.File]::ReadAllText('%s')}catch{'no read'};try{[IO.File]::WriteAllText('%s','x');'written'}catch{'no write'};"
           "$k=Add-Type -PassThru -Name K -Namespace N -MemberDefinition '[DllImport(\"kernel32.dll\")]public static extern IntPtr "
           "OpenProcess(uint a,bool i,int p);';foreach($a in 0x1000,0x10,0x20,1){$k::OpenProcess($a,$false,%d) -ne 0}")


@windows_only
def test_one_sandbox_cannot_touch_another(sandbox, tmp_path):
    """The attacker is a native program in a container of its own, the position of browser code after a renderer exploit."""
    assert sandbox.execute(_request("")).ok
    victim = "%s%d." % (ac.NAME_PREFIX, sandbox._holder[0].ready["pid"])
    folder = next(p for p in _isolation._local_folder("", "Packages").iterdir() if p.name.startswith(victim))
    profile = next((folder / "AC").glob("run-*"))
    (profile / "secret.txt").write_text("SECRET")
    procs = _isolation._processes()
    pids = set(_browser_tokens(sandbox))
    root = next(p for p in pids if procs[p][0] not in pids)
    cmd = [_PS, "-NoProfile", "-c", _ATTACK % (profile / "secret.txt", profile / "planted.txt", root)]
    control = subprocess.run(cmd, capture_output=True, text=True, timeout=120).stdout.split("\n")
    assert [x.strip() for x in control if x.strip()] == ["SECRET", "written"] + ["True"] * 4
    os.remove(profile / "planted.txt")
    other = ac.NAME_PREFIX + "1.%s" % os.urandom(8).hex()
    try:
        out = subprocess.run([sys.executable, "-I", ac.__file__, "--launch", other] + cmd, capture_output=True, text=True, timeout=120).stdout.split("\n")
    finally:
        ac.unregister(other)
    assert [x.strip() for x in out if x.strip()] == ["no read", "no write"] + ["False"] * 4
    assert not (profile / "planted.txt").exists() and ac.container_folder(other) is None


@windows_only
def test_containers_are_removed(sandbox):
    """At normal shutdown by the worker itself; after a kill by the next worker."""
    def mine(pid):
        return [p for p in _isolation._local_folder("", "Packages").glob("%s%d.*" % (ac.NAME_PREFIX, pid))]
    assert sandbox.execute(_request("")).ok
    first = sandbox._holder[0].ready["pid"]
    assert len(mine(first)) == 1
    sandbox._drop_worker(sandbox._holder[0], kill=True)
    assert sandbox.execute(_request("")).ok
    second = sandbox._holder[0].ready["pid"]
    assert not mine(first) and len(mine(second)) == 1
    sandbox._drop_worker(sandbox._holder[0], kill=False)
    deadline = time.monotonic() + 5
    while mine(second) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not mine(second)


@windows_only
def test_every_new_process_is_contained_when_browser_processes_die(sandbox):
    """Tokens are read from outside all the time, while renderer, GPU and network process and the browser itself are killed."""
    seen, stop = {}, threading.Event()

    def watch():
        while not stop.is_set():
            for pid in sandbox.worker_job_pids():
                try:
                    info = ac.inspect_process(pid)
                except OSError:
                    continue
                if "headless" in _isolation._processes().get(pid, (0, ""))[1]:
                    seen[pid] = info
            time.sleep(0.005)
    assert sandbox.execute(_request("")).ok
    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        for kind in ("renderer", "gpu-process", "utility", "browser"):
            def kill():
                for pid, info in _browser_tokens(sandbox).items():
                    if info["type"] == kind:
                        subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, timeout=15)
            timer = threading.Timer(0.8, kill)
            timer.start()
            r = sandbox.execute(_request("", settle_ms=2000))
            timer.join()
            if kind in ("renderer", "browser"):
                assert not r.ok and not any(c.passed for c in r.checks), kind
            r = sandbox.execute(_request(""))
            assert r.ok and _network(r)["isolation"] == "enforced", kind
    finally:
        stop.set()
        watcher.join(5)
    assert {i["type"] for i in seen.values()} == {"browser", "renderer", "gpu-process", "utility"} and len(seen) > 12
    assert all(i["app_container"] and i["capabilities"] == 0 for i in seen.values())
    assert all(i["restricted"] for i in seen.values() if i["type"] in ("renderer", "gpu-process"))


@windows_only
@pytest.mark.slow
def test_windows_drops_udp_from_the_container():
    """The program is told that sending worked; the network adapters' own counters show that nothing left. No answer is awaited."""
    psutil = pytest.importorskip("psutil")
    send = ("$u=New-Object Net.Sockets.UdpClient;$b=[byte[]](1..20);for($i=0;$i -lt 1000;$i++){[void]$u.Send($b,20,'192.0.2.7',9);"
            "if($i%50 -eq 0){Start-Sleep -m 5}}")

    def sent(pre):
        def count():
            return sum(v.packets_sent for k, v in psutil.net_io_counters(pernic=True).items() if "Loopback" not in k)
        before = count()
        subprocess.run(pre + [_PS, "-NoProfile", "-c", send], capture_output=True, timeout=40)
        time.sleep(1)
        return count() - before
    if sent([]) < 900:
        pytest.skip("the control does not leave the computer: no network route")
    name = ac.NAME_PREFIX + "1.%s" % os.urandom(8).hex()
    try:
        # The counters include all other programs, which can only add packets. A leak adds about 1000 in every round.
        rounds = []
        while not rounds or (rounds[-1] >= 500 and len(rounds) < 3):
            rounds.append(sent([sys.executable, "-I", ac.__file__, "--launch", name]))
        assert min(rounds) < 500, rounds
    finally:
        ac.unregister(name)


# ------------------------------------------------------------------ sabotage, in a private session (cases: net_session_cases.py)
@pytest.fixture(scope="module")
def session_cases(sandbox):
    sandbox._drop_worker(sandbox._holder[0], kill=False)            # one browser at a time
    cases = os.path.join(os.path.dirname(__file__), "net_session_cases.py")
    out = subprocess.run([sys.executable] + (["-c", _ENTER] if WINDOWS else []) + ["-m", "pytest", cases, "-q", "-rA", "-p", "no:cacheprovider"],
                         capture_output=True, text=True, timeout=150, env=_env())
    return out.stdout + out.stderr


@pytest.mark.parametrize("case", [
    "test_probe_detects_a_browser_outside_the_container", "test_token_check_detects_a_browser_outside_the_container",
    "test_start_fails_without_the_native_sandbox", "test_token_check_detects_a_missing_native_sandbox",
    *(["test_failing_windows_service_means_no_sandbox[%s]" % x for x in (
        "_appcontainer-register", "_appcontainer-container_sid", "_appcontainer-inspect_process", "_isolation-container_browser",
        "_isolation-new_user_data_dir", "_isolation-_processes")] +
      ["test_browser_does_not_start_without_the_station", "test_station_is_created_only_once"] if WINDOWS else
      ["test_failing_check_means_no_sandbox[%s]" % x for x in ("inspect_process", "processes", "require_contained", "native_problem")] +
      ["test_container_with_the_hosts_network_is_noticed[%s]" % x for x in ("probe", "check")]),
    "test_traffic_at_the_tripwire_fails_the_request", "test_tripwire_catches_webrtc_from_an_open_browser"])
def test_broken_boundary_is_noticed(session_cases, case):
    assert any(line.startswith("PASSED") and line.split("::")[-1].strip() == case for line in session_cases.splitlines()), session_cases[-3000:]
