"""Sandbox tests that need no browser."""
import json
import subprocess
import sys
import time
import types

import pytest

import forge.sandbox._playwright as pwmod
from forge.artifacts import FileArtifactStore
from forge.contracts.config import ForgeConfig, SandboxConfig
from forge.contracts.errors import SandboxError, SandboxUnavailable, ValidationError
from forge.contracts.protocols import Sandbox
from forge.contracts.registry import REGISTRY
from forge.contracts.types import LimitedRunResult, ProcessLimits, SandboxRequest, SandboxResult
from forge.sandbox import CSP, FakeSandbox, PlaywrightSandbox, build_harness, fake_png, resolve_timeout
from forge.sandbox._harness import SEAL_JS, build_trusted_world, check_js, harness_config, split_check
from forge.sandbox._png import decode_png, encode_png


@pytest.fixture
def arts(tmp_path):
    return FileArtifactStore(str(tmp_path / "a"))


# ------------------------------------------------------------------ harness
def test_harness_contract():
    html = build_harness(SandboxRequest(code="IGNORED_CODE_MARKER", width=320, height=240, seed=7))
    assert "IGNORED_CODE_MARKER" not in html           # code is never part of the page
    assert '<canvas id="forge-canvas" width="320" height="240">' in html
    assert "default-src 'none'" in html and "script-src 'unsafe-inline'" in html
    assert "img-src data: blob:" in html and "connect-src 'none'" in html
    assert "background:#ffffff" in html
    assert '"seed": 7' in html
    assert html.index("Content-Security-Policy") < html.index("<script>")
    assert CSP in html


@pytest.mark.parametrize("kw", [{"width": 0}, {"width": 5000}, {"height": -1}, {"seed": "1; alert(1)"},
                                {"width": 1.5}, {"width": True}, {"frozen_time_ms": float("nan")},
                                {"frozen_time_ms": "0"}])
def test_harness_rejects_bad_numbers(kw):
    with pytest.raises(ValidationError):
        build_harness(SandboxRequest(code="", **kw))


def test_harness_seed_wraps_to_uint32():
    assert harness_config(SandboxRequest(code="", seed=-1))["seed"] == 0xFFFFFFFF


def test_check_js_wraps_expression_on_own_lines():
    js = check_js("1 // trailing comment")
    assert "\n1 // trailing comment\n" in js


def test_split_check_only_strips_a_leading_page_prefix():
    assert split_check("page: window.x") == (" window.x", True)
    assert split_check("  page:window.x") == ("window.x", True)
    assert split_check("a ? page : 0") == ("a ? page : 0", False)


def test_nothing_the_page_reports_enters_the_trusted_world():
    """The channel that carried page errors/console/stats into the checks' world is gone."""
    assert SEAL_JS == "__forgeSeal()"
    a = build_trusted_world(SandboxRequest(code="console.log('A')", width=9, height=9))
    assert a == build_trusted_world(SandboxRequest(code="throw 'B'", width=9, height=9)) and "'A'" not in a


# ------------------------------------------------------------------ png
def test_png_roundtrip():
    rgb = bytes(range(256)) * 3 * 4  # 32x32? -> 3072 bytes = 32*32*3
    png = encode_png(32, 32, rgb)
    img = decode_png(png)
    assert (img.width, img.height) == (32, 32)
    assert img.rgba[0:4] == bytes([rgb[0], rgb[1], rgb[2], 255])
    with pytest.raises(ValueError):
        decode_png(b"nope")


# ------------------------------------------------------------------ fake
def test_fake_sandbox_deterministic(arts):
    fs = FakeSandbox(artifacts=arts)
    assert isinstance(fs, Sandbox) and fs.available()
    r1 = fs.execute(SandboxRequest(code="draw()", width=64, height=32, checks=["a", "b"]))
    r2 = fs.execute(SandboxRequest(code="draw()", width=64, height=32))
    r3 = fs.execute(SandboxRequest(code="other()", width=64, height=32))
    assert r1.ok and [c.passed for c in r1.checks] == [True, True]
    assert r1.screenshot.id == r2.screenshot.id != r3.screenshot.id
    img = decode_png(arts.read_bytes(r1.screenshot.id))
    assert (img.width, img.height) == (64, 32)
    assert img.rgba[:3] != img.rgba[-4:-1]  # two colours -> non-blank
    assert len(fs.requests) == 3
    assert fake_png("x", 4, 4) == fake_png("x", 4, 4)


def test_fake_sandbox_behaviour_and_no_artifacts():
    fs = FakeSandbox(behaviour=lambda req: SandboxResult(ok=False, timed_out=True))
    assert fs.execute(SandboxRequest(code="x")).timed_out
    plain = FakeSandbox()
    assert plain.execute(SandboxRequest(code="x")).screenshot is None
    plain.close()
    assert plain.closed


def test_registry(arts):
    cfg = ForgeConfig()
    fake = REGISTRY.create("sandbox", "fake", cfg, artifacts=arts)
    assert isinstance(fake, FakeSandbox)
    pw = REGISTRY.create("sandbox", "playwright", cfg, artifacts=arts, limiter=None)
    assert isinstance(pw, PlaywrightSandbox) and pw.config is cfg.sandbox
    pw.close()


def test_import_without_playwright():
    code = ("import sys; sys.modules['playwright'] = None; sys.modules['playwright.sync_api'] = None\n"
            "import forge.sandbox, forge.pipeline\n"
            "print('ok')")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                         env={**__import__('os').environ, "PYTHONPATH": "src"})
    assert out.stdout.strip() == "ok", out.stderr


# ------------------------------------------------------------------ playwright host (no browser)
def test_worker_that_never_starts_is_not_the_programs_fault(arts, monkeypatch, fake_limits_module):
    """Audit F2: the caller must be able to tell a failed start from a program that took the worker down."""
    sb = PlaywrightSandbox(SandboxConfig(), artifacts=arts)
    r = sb.execute(SandboxRequest(code="die", timeout_s=5))
    assert r.error["code"] == "sandbox_error" and "program_started" not in r.error["details"]
    real = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **kw: real([sys.executable, "-c", "raise SystemExit(4)"], **kw))
    r = sb.execute(SandboxRequest(code="ok", timeout_s=5))
    assert "exited during startup" in r.error["message"] and r.error["details"]["program_started"] is False
    sb.close()
    with pytest.raises(SandboxError) as err:
        sb.execute(SandboxRequest(code="ok"))
    assert err.value.details["program_started"] is False


@pytest.mark.parametrize("began", [False, True])
def test_one_shot_worker_killed_before_or_during_the_program(arts, monkeypatch, began):
    monkeypatch.setattr(pwmod, "probe_available", lambda channel="": (True, "fake"))
    monkeypatch.setattr("forge.sandbox._isolation.platform_supported", lambda: True)      # no browser starts here
    monkeypatch.setattr(pwmod, "_has_pkg", lambda name: name != "forge.resources.limits")

    class Limiter(_FakeLimiter):
        def run(self, argv, *a, **kw):
            if began:
                open(argv[argv.index("--started-file") + 1], "x").close()
            return self.result
    for killed_by in ("memory", "wall_timeout"):
        sb = PlaywrightSandbox(SandboxConfig(), artifacts=arts, limiter=Limiter(LimitedRunResult(exit_code=None, wall_s=1.0, killed_by=killed_by)))
        details = sb.execute(SandboxRequest(code="1")).error["details"]
        assert details.get("program_started") is (None if began else False)
        sb.close()


def test_unavailable_raises(arts, monkeypatch):
    monkeypatch.setattr(pwmod, "_AVAILABLE_CACHE", {})
    monkeypatch.setattr(pwmod, "_has_pkg", lambda name: False)
    sb = PlaywrightSandbox(SandboxConfig(), artifacts=arts)
    assert sb.available() is False
    with pytest.raises(SandboxUnavailable):
        sb.execute(SandboxRequest(code="1"))
    sb.close()
    sb.close()  # idempotent


def test_unknown_channel_unavailable(arts, monkeypatch):
    monkeypatch.setattr(pwmod, "_AVAILABLE_CACHE", {})
    sb = PlaywrightSandbox(SandboxConfig(browser_channel="nonexistent-browser"), artifacts=arts)
    assert sb.available() is False


def test_validation_before_availability(arts):
    sb = PlaywrightSandbox(SandboxConfig(max_code_bytes=10), artifacts=arts)
    r = sb.execute(SandboxRequest(code="x" * 11))
    assert not r.ok and r.error["code"] == "validation_error"
    r = sb.execute("not a request")
    assert r.error["code"] == "validation_error"


def test_child_env_strips_secrets(monkeypatch):
    monkeypatch.setenv("MY_API_KEY", "s3cret")
    monkeypatch.setenv("GITHUB_TOKEN", "t0ken")
    env = pwmod._child_env()
    assert "MY_API_KEY" not in env and "GITHUB_TOKEN" not in env
    assert env["PYTHONPATH"].split(__import__('os').pathsep)[0].endswith("src")


class _FakeLP:
    """Stands in for forge.resources.limits.LimitedProcess: runs a scripted fake worker."""

    instances = []

    def __init__(self, argv, limits, **kw):
        self.argv, self.limits, self.kw = argv, limits, kw
        script = (
            "import sys, json\n"
            "print(json.dumps({'event': 'ready', 'pid': 1, 'launch_s': 0.0, 'browser_version': 'fake',"
            " 'chromium_sandbox': True, 'network': {'isolation': 'enforced'}}), flush=True)\n"
            "for line in sys.stdin:\n"
            "    m = json.loads(line)\n"
            "    if m.get('op') == 'shutdown': break\n"
            "    code = m['request']['code']\n"
            "    print(json.dumps({'event': 'blocked', 'id': m['id'], 'url': 'http://x/'}), flush=True)\n"
            "    if code == 'hang':\n"
            "        import time; time.sleep(60)\n"
            "    if code == 'late':\n"
            "        import time; time.sleep(1.4)\n"
            "    if code == 'die':\n"
            "        sys.exit(3)\n"
            "    print(json.dumps({'id': m['id'], 'result': {'ok': True, 'checks': [], 'dom_stats': {}}}), flush=True)\n"
        )
        self.popen = subprocess.Popen([sys.executable, "-c", script], stdin=kw["stdin"], stdout=kw["stdout"],
                                      stderr=kw["stderr"])
        self.pid = self.popen.pid
        self.killed = []
        self.closed = False
        self.cpu = 0.0
        _FakeLP.instances.append(self)

    def stats(self):
        self.cpu += 0.5
        return {"cpu_s": self.cpu, "peak_memory_bytes": 123456}

    def kill(self, reason="cancel"):
        self.killed.append(reason)
        self.popen.kill()

    def close(self):
        self.closed = True


@pytest.fixture
def fake_limits_module(monkeypatch):
    _FakeLP.instances = []
    mod = types.ModuleType("forge.resources.limits")
    mod.spawn_limited = lambda argv, limits, **kw: _FakeLP(argv, limits, **kw)
    pkg = types.ModuleType("forge.resources")
    pkg.limits = mod
    monkeypatch.setitem(sys.modules, "forge.resources", pkg)
    monkeypatch.setitem(sys.modules, "forge.resources.limits", mod)
    monkeypatch.setattr(pwmod, "probe_available", lambda channel="": (True, "fake"))
    monkeypatch.setattr("forge.sandbox._isolation.platform_supported", lambda: True)      # no browser starts here
    monkeypatch.setattr(pwmod, "_has_pkg", lambda name: True)
    return mod


def test_spawn_limited_integration(arts, fake_limits_module):
    cfg = SandboxConfig(worker_limits=ProcessLimits(memory_bytes=512 * 2**20, cpu_time_s=60.0, wall_timeout_s=60.0))
    sb = PlaywrightSandbox(cfg, artifacts=arts)
    r = sb.execute(SandboxRequest(code="ok", timeout_s=5))
    assert r.ok, r
    lp = _FakeLP.instances[0]
    assert lp.argv[1:3] == ["-m", "forge.sandbox._worker"]
    assert lp.kw["text"] is False
    assert lp.limits.job_memory_bytes == 512 * 2**20 and lp.limits.cpu_time_s == 60.0
    assert lp.limits.memory_bytes == (2**30 if sys.platform.startswith("linux") else 512 * 2**20)
    assert lp.limits.wall_timeout_s == 60.0  # the configured lifetime, not raised (it used to become 6 h)
    assert r.blocked_requests == ["http://x/"] or r.blocked_requests == []
    assert r.resource_usage.limits_applied["mode"] == "spawn_limited"
    assert r.resource_usage.cpu_s == 0.5 and r.resource_usage.peak_memory_bytes == 123456

    # timeout -> LimitedProcess.kill("wall_timeout"), streamed blocked events kept, restart next time
    t = sb.execute(SandboxRequest(code="hang", timeout_s=0.5))
    assert t.timed_out and t.error["code"] == "sandbox_timeout"
    assert t.blocked_requests == ["http://x/"]
    assert lp.killed == ["wall_timeout"] and lp.closed
    assert sb.execute(SandboxRequest(code="ok", timeout_s=5)).ok
    assert len(_FakeLP.instances) == 2

    # crash -> SandboxError result, restart
    c = sb.execute(SandboxRequest(code="die", timeout_s=5))
    assert not c.ok and c.error["code"] == "sandbox_error" and c.error["details"]["exit_code"] == 3
    assert sb.execute(SandboxRequest(code="ok", timeout_s=5)).ok
    assert len(_FakeLP.instances) == 3
    sb.close()
    assert _FakeLP.instances[-1].popen.poll() is not None


@pytest.mark.parametrize("wall", [14.0, 60.0, 7 * 3600.0])
def test_configured_wall_limit_reaches_the_supervisor(arts, fake_limits_module, wall):
    """Regression: anything below 6 h was silently replaced with 6 h."""
    sb = PlaywrightSandbox(SandboxConfig(worker_limits=ProcessLimits(wall_timeout_s=wall)), artifacts=arts)
    assert sb.execute(SandboxRequest(code="ok", timeout_s=1)).ok
    assert _FakeLP.instances[0].limits.wall_timeout_s == wall
    assert sb.effective_config()["worker_limits"]["wall_timeout_s"] == wall
    sb.close()


def test_worker_is_replaced_when_the_next_request_would_outlive_it(arts, fake_limits_module):
    sb = PlaywrightSandbox(SandboxConfig(), artifacts=arts)                        # default lifetime 60 s
    assert sb.execute(SandboxRequest(code="ok", timeout_s=10)).ok
    sb._holder[0].started -= 46.0                                                  # 46 + 10 + 2 + 1 = 59: still fits
    assert sb.execute(SandboxRequest(code="ok", timeout_s=10)).ok and len(_FakeLP.instances) == 1
    sb._holder[0].started -= 2.0                                                   # 61: does not
    assert sb.execute(SandboxRequest(code="ok", timeout_s=10)).ok and len(_FakeLP.instances) == 2
    sb.close()


def test_request_that_cannot_fit_in_the_lifetime_is_refused(arts, fake_limits_module):
    sb = PlaywrightSandbox(SandboxConfig(timeout_s=100.0), artifacts=arts)        # the cap alone would allow it
    assert sb.effective_config()["max_task_timeout_s"] == 47.0
    r = sb.execute(SandboxRequest(code="ok", timeout_s=48))
    assert not r.ok and r.error["code"] == "validation_error" and "wall_timeout_s" in r.error["message"]
    r = sb.execute(SandboxRequest(code="ok", timeout_s=10, limits=ProcessLimits(wall_timeout_s=20)))
    assert not r.ok and _FakeLP.instances == []                                    # a per-request limit counts too
    assert sb.execute(SandboxRequest(code="ok", timeout_s=47)).ok
    sb.close()
    sb = PlaywrightSandbox(SandboxConfig(), artifacts=arts)                        # cap 10: what counts is 10, not 300
    assert sb.execute(SandboxRequest(code="ok", timeout_s=300)).ok
    sb.close()


BAD_TIMEOUTS = [0, -1, 0.0, float("nan"), float("inf"), 601, True, "5", None]


@pytest.mark.parametrize("bad", BAD_TIMEOUTS, ids=repr)
def test_invalid_timeouts_are_rejected_everywhere(arts, fake_limits_module, bad):
    from forge.contracts.config import ForgeConfig
    from forge.config import validate_config
    with pytest.raises(ValidationError):
        resolve_timeout(bad, 10.0)
    with pytest.raises(ValidationError, match="sandbox.timeout_s"):
        resolve_timeout(10.0, bad)
    with pytest.raises(ValidationError, match="sandbox.timeout_s"):
        PlaywrightSandbox(SandboxConfig(timeout_s=bad), artifacts=arts)
    sb = PlaywrightSandbox(SandboxConfig(), artifacts=arts)
    r = sb.execute(SandboxRequest(code="ok", timeout_s=bad))
    assert not r.ok and r.error["code"] == "validation_error" and _FakeLP.instances == []
    cfg = ForgeConfig()
    cfg.sandbox.timeout_s = bad
    with pytest.raises(Exception, match="sandbox.timeout_s"):
        validate_config(cfg)


@pytest.mark.parametrize("asked,cap,used", [(10.0, 10.0, 10.0), (300.0, 10.0, 10.0), (3.0, 10.0, 3.0), (20.0, 30.0, 20.0)])
def test_effective_timeout_is_the_smaller_one_and_all_three_are_reported(arts, fake_limits_module, asked, cap, used):
    want = {"requested_s": asked, "configured_s": cap, "effective_s": used}
    assert resolve_timeout(asked, cap) == want
    sb = PlaywrightSandbox(SandboxConfig(timeout_s=cap), artifacts=arts)
    request = SandboxRequest(code="ok", timeout_s=asked)
    r = sb.execute(request)
    assert r.ok and r.resource_usage.limits_applied["timeouts"] == want
    assert request.timeout_s == asked                                              # the caller's object is untouched
    sent = []
    h = sb._holder[0]
    h.send = lambda obj: (sent.append(obj), type(h).send(h, obj))
    sb.execute(request)
    assert sent[0]["request"]["timeout_s"] == used                                 # what the worker is told
    sb.close()


def test_host_kills_at_the_cap_whatever_the_task_asks_for(arts, fake_limits_module, monkeypatch):
    monkeypatch.setattr(pwmod, "GRACE_S", 0.5)
    sb = PlaywrightSandbox(SandboxConfig(timeout_s=1.0), artifacts=arts)
    sb.warm()
    t0 = time.monotonic()
    r = sb.execute(SandboxRequest(code="hang", timeout_s=300))                     # the fake worker never answers
    assert 1.4 < time.monotonic() - t0 < 3.5 and r.timed_out and not r.ok
    assert _FakeLP.instances[0].killed == ["wall_timeout"] and r.error["details"]["timeout_s"] == 1.0
    sb.close()


def test_success_reported_after_the_timeout_is_a_timeout(arts, fake_limits_module):
    """Regression: a result that arrived within the 2 s grace was accepted as a success."""
    sb = PlaywrightSandbox(SandboxConfig(timeout_s=1.0), artifacts=arts)
    sb.warm()
    r = sb.execute(SandboxRequest(code="late", timeout_s=300))                     # the fake says ok after 1.4 s
    assert not r.ok and r.timed_out and r.error["code"] == "sandbox_timeout" and r.error["details"]["elapsed_s"] > 1.0
    assert len(_FakeLP.instances) == 1 and sb.execute(SandboxRequest(code="ok")).ok and len(_FakeLP.instances) == 1
    sb.close()


def test_one_shot_deadline_is_counted_by_the_host_from_the_start_of_the_request(arts, monkeypatch):
    """Regression: only the wall limit, which includes start-up, applied: a 2 s program ran for 60 s."""
    monkeypatch.setattr(pwmod, "probe_available", lambda channel="": (True, "fake"))
    monkeypatch.setattr("forge.sandbox._isolation.platform_supported", lambda: True)      # no browser starts here
    monkeypatch.setattr(pwmod, "_has_pkg", lambda name: name != "forge.resources.limits")
    monkeypatch.setattr(pwmod, "GRACE_S", 0.3)
    seen = {}

    class Limiter(_FakeLimiter):
        def run(self, argv, limits, *, stdin=None, cwd=None, env=None, cancel=None):
            t0 = time.monotonic()
            while time.monotonic() - t0 < 0.8:                                     # starting: not counted
                assert not cancel()
                time.sleep(0.02)
            open(argv[argv.index("--started-file") + 1], "x").close()
            t0 = time.monotonic()
            while not cancel():
                assert time.monotonic() - t0 < 5
                time.sleep(0.02)
            seen["ran"], seen["timeout"] = time.monotonic() - t0, json.loads(stdin)["request"]["timeout_s"]
            return LimitedRunResult(exit_code=None, wall_s=1.0, killed_by="cancel", stdout="")
    sb = PlaywrightSandbox(SandboxConfig(timeout_s=0.5), artifacts=arts, limiter=Limiter(None))
    r = sb.execute(SandboxRequest(code="while(1){}", timeout_s=300))
    assert seen["timeout"] == 0.5 and 0.7 < seen["ran"] < 1.6
    assert r.timed_out and r.error["code"] == "sandbox_timeout" and r.resource_usage.killed_by == "wall_timeout"
    assert r.resource_usage.limits_applied["timeouts"]["requested_s"] == 300.0
    sb.close()


def test_lifetime_is_enforced_without_the_resources_package(monkeypatch):
    """The plain-subprocess fallback has no supervisor, so the host ends the worker itself."""
    monkeypatch.setitem(sys.modules, "forge.resources.limits", None)
    h = pwmod._WorkerHandle([sys.executable, "-c", "import time; time.sleep(30)"], ProcessLimits(wall_timeout_s=1.0))
    try:
        assert h.lp is None and h.alive()
        h.proc.wait(timeout=10)
        assert 0.9 < time.monotonic() - h.started < 5
    finally:
        h.kill()
    quick = pwmod._WorkerHandle([sys.executable, "-c", "pass"], ProcessLimits(wall_timeout_s=60.0))
    quick.kill()
    assert quick._reaper.finished.is_set()                                         # no timer left behind


def test_recycle_on_cpu_budget(arts, fake_limits_module):
    cfg = SandboxConfig(worker_limits=ProcessLimits(cpu_time_s=2.0, wall_timeout_s=60.0))
    sb = PlaywrightSandbox(cfg, artifacts=arts)
    for _ in range(4):
        assert sb.execute(SandboxRequest(code="ok", timeout_s=5)).ok
    assert len(_FakeLP.instances) >= 2  # recycled before the job-wide CPU limit would kill it
    sb.close()


@pytest.mark.parametrize("platform, memory, job, want", [
    ("linux", 512, None, (1024, 512)), ("linux", 1536, None, (1536, 1536)), ("linux", 512, 2048, (1024, 512)),
    ("linux", 1536, 700, (1536, 700)), ("win32", 512, None, (512, 512)), ("win32", 512, 2048, (512, 2048))])
def test_per_process_floor_never_raises_the_cap_of_the_tree(arts, monkeypatch, platform, memory, job, want):
    """Playwright's driver reserves 714 MiB on Linux x86-64: with RLIMIT_DATA at 512 MiB no browser started."""
    monkeypatch.setattr(pwmod.sys, "platform", platform)
    sb = PlaywrightSandbox(SandboxConfig(), artifacts=arts)
    got = sb._worker_limits(ProcessLimits(memory_bytes=memory * 2**20, job_memory_bytes=job and job * 2**20))
    assert (got.memory_bytes >> 20, got.job_memory_bytes >> 20) == want


def test_request_limits_override_restarts_worker(arts, fake_limits_module):
    sb = PlaywrightSandbox(SandboxConfig(), artifacts=arts)
    assert sb.execute(SandboxRequest(code="ok")).ok
    assert sb.execute(SandboxRequest(code="ok", limits=ProcessLimits(memory_bytes=256 * 2**20))).ok
    assert _FakeLP.instances[-1].limits.job_memory_bytes == 256 * 2**20
    assert _FakeLP.instances[-1].limits.memory_bytes == (2**30 if sys.platform.startswith("linux") else 256 * 2**20)
    assert len(_FakeLP.instances) == 2
    sb.close()


class _FakeLimiter:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def available(self):
        return True

    def run(self, argv, limits, *, stdin=None, cwd=None, env=None, cancel=None):
        self.calls.append((argv, limits, stdin))
        return self.result


def test_one_shot_limiter_mode(arts, monkeypatch):
    monkeypatch.setattr(pwmod, "probe_available", lambda channel="": (True, "fake"))
    monkeypatch.setattr("forge.sandbox._isolation.platform_supported", lambda: True)      # no browser starts here
    monkeypatch.setattr(pwmod, "_has_pkg", lambda name: name != "forge.resources.limits")
    reply = json.dumps({"id": 1, "result": {"ok": True, "checks": [{"expression": "1", "passed": True, "value": 1}]}})
    lim = _FakeLimiter(LimitedRunResult(exit_code=0, wall_s=1.0, stdout='{"event":"ready","chromium_sandbox":true,"network":{"isolation":"enforced"}}\n'
                                        '{"event":"blocked","id":1,"url":"u"}\n' + reply + "\n"))
    sb = PlaywrightSandbox(SandboxConfig(), artifacts=arts, limiter=lim)
    r = sb.execute(SandboxRequest(code="1", checks=["1"]))
    assert r.ok and r.checks[0].passed
    argv, limits, stdin = lim.calls[0]
    assert "--once" in argv and json.loads(stdin)["request"]["code"] == "1"
    assert r.resource_usage.limits_applied["mode"] == "limiter_one_shot"
    assert limits.wall_timeout_s == 60.0            # not timeout + start-up allowance = 70, above the configured limit

    lim.result = LimitedRunResult(exit_code=None, wall_s=9.0, killed_by="wall_timeout", stdout="")
    t = sb.execute(SandboxRequest(code="while(1){}"))
    assert t.timed_out and t.error["code"] == "sandbox_timeout"
    sb.close()


# ------------------------------------------------------------------ network isolation (F1), no browser
@pytest.mark.parametrize("report", ["None", "{'isolation': 'failed'}", "{'isolation': 'unavailable'}", "'enforced'"])
def test_worker_without_verified_isolation_is_refused(arts, fake_limits_module, monkeypatch, report):
    real = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **kw: real(
        [a.replace("{'isolation': 'enforced'}", report) for a in argv], **kw))
    sb = PlaywrightSandbox(SandboxConfig(), artifacts=arts)
    with pytest.raises(SandboxUnavailable, match="network isolation unavailable") as err:
        sb.execute(SandboxRequest(code="ok"))
    assert err.value.details["network"]["isolation"] == "unavailable"
    assert sb.worker_pid is None and _FakeLP.instances[0].popen.poll() is not None
    sb.close()


def test_no_unrestricted_worker_on_other_platforms(arts, fake_limits_module, monkeypatch):
    sb = PlaywrightSandbox(SandboxConfig(), artifacts=arts)
    monkeypatch.setattr("forge.sandbox._isolation.platform_supported", lambda: False)
    assert not sb.available()
    with pytest.raises(SandboxUnavailable, match="only for Windows"):
        sb.execute(SandboxRequest(code="ok"))
    assert _FakeLP.instances == []


def test_worker_without_the_native_sandbox_is_refused(arts, fake_limits_module, monkeypatch):
    from forge.sandbox._playwright import _isolated
    ok = {"network": {"isolation": "enforced"}, "chromium_sandbox": True}
    assert _isolated(ok)
    for bad in (False, None, "true", 1):
        assert not _isolated(dict(ok, chromium_sandbox=bad))


def test_session_marker_from_outside_is_not_passed_on(monkeypatch):
    from forge.sandbox import _playwright, _session
    monkeypatch.setenv(_session.CALLER, "00" * 8)
    assert _session.CALLER not in _playwright._child_env()


def test_one_shot_result_without_isolation_is_refused(arts, monkeypatch):
    monkeypatch.setattr(pwmod, "probe_available", lambda channel="": (True, "fake"))
    monkeypatch.setattr("forge.sandbox._isolation.platform_supported", lambda: True)      # no browser starts here
    monkeypatch.setattr(pwmod, "_has_pkg", lambda name: name != "forge.resources.limits")
    lim = _FakeLimiter(LimitedRunResult(exit_code=0, wall_s=1.0, stdout='{"event":"ready"}\n{"id":1,"result":{"ok":true}}\n'))
    sb = PlaywrightSandbox(SandboxConfig(), artifacts=arts, limiter=lim)
    with pytest.raises(SandboxUnavailable, match="did not report"):
        sb.execute(SandboxRequest(code="1"))


def test_network_status_wording():
    from forge.sandbox._isolation import describe, speculation_urls
    ok = {"isolation": "enforced"}
    assert describe(ok, 0)["attempts"] == "not_observed" and describe(ok, 2)["attempts"] == "blocked"
    assert describe({"isolation": "failed", "escaped": True}, 1)["attempts"] == "allowed"
    assert describe({"isolation": "failed"}, 1)["attempts"] == "unknown"
    assert describe(None, 0)["isolation"] == "unknown"
    assert speculation_urls({"ruleSet": {"sourceText": '{"prefetch":[{"urls":["http://a/"]}]}'}}) == ["prefetch http://a/"]
    for bad in (None, {}, {"ruleSet": {"sourceText": "["}}, {"ruleSet": {"sourceText": "[]"}}):
        assert speculation_urls(bad) == ["(unreadable rule set)"]
