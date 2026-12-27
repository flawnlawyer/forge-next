"""Sandbox tests that need no browser."""
import json
import subprocess
import sys
import types

import pytest

import forge.sandbox._playwright as pwmod
from forge.artifacts import FileArtifactStore
from forge.contracts.config import ForgeConfig, SandboxConfig
from forge.contracts.errors import SandboxUnavailable, ValidationError
from forge.contracts.protocols import Sandbox
from forge.contracts.registry import REGISTRY
from forge.contracts.types import LimitedRunResult, ProcessLimits, SandboxRequest, SandboxResult
from forge.sandbox import CSP, FakeSandbox, PlaywrightSandbox, build_harness, fake_png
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
            " 'chromium_sandbox': False}), flush=True)\n"
            "for line in sys.stdin:\n"
            "    m = json.loads(line)\n"
            "    if m.get('op') == 'shutdown': break\n"
            "    code = m['request']['code']\n"
            "    print(json.dumps({'event': 'blocked', 'id': m['id'], 'url': 'http://x/'}), flush=True)\n"
            "    if code == 'hang':\n"
            "        import time; time.sleep(60)\n"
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
    assert lp.limits.memory_bytes == 512 * 2**20 and lp.limits.cpu_time_s == 60.0
    assert lp.limits.wall_timeout_s >= 3600  # long-lived worker: lifetime, not per request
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


def test_recycle_on_cpu_budget(arts, fake_limits_module):
    cfg = SandboxConfig(worker_limits=ProcessLimits(cpu_time_s=2.0, wall_timeout_s=60.0))
    sb = PlaywrightSandbox(cfg, artifacts=arts)
    for _ in range(4):
        assert sb.execute(SandboxRequest(code="ok", timeout_s=5)).ok
    assert len(_FakeLP.instances) >= 2  # recycled before the job-wide CPU limit would kill it
    sb.close()


def test_request_limits_override_restarts_worker(arts, fake_limits_module):
    sb = PlaywrightSandbox(SandboxConfig(), artifacts=arts)
    assert sb.execute(SandboxRequest(code="ok")).ok
    assert sb.execute(SandboxRequest(code="ok", limits=ProcessLimits(memory_bytes=256 * 2**20))).ok
    assert _FakeLP.instances[-1].limits.memory_bytes == 256 * 2**20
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
    monkeypatch.setattr(pwmod, "_has_pkg", lambda name: name != "forge.resources.limits")
    reply = json.dumps({"id": 1, "result": {"ok": True, "checks": [{"expression": "1", "passed": True, "value": 1}]}})
    lim = _FakeLimiter(LimitedRunResult(exit_code=0, wall_s=1.0, stdout='{"event":"ready"}\n'
                                        '{"event":"blocked","id":1,"url":"u"}\n' + reply + "\n"))
    sb = PlaywrightSandbox(SandboxConfig(), artifacts=arts, limiter=lim)
    r = sb.execute(SandboxRequest(code="1", checks=["1"]))
    assert r.ok and r.checks[0].passed
    argv, limits, stdin = lim.calls[0]
    assert "--once" in argv and json.loads(stdin)["request"]["code"] == "1"
    assert r.resource_usage.limits_applied["mode"] == "limiter_one_shot"

    lim.result = LimitedRunResult(exit_code=None, wall_s=9.0, killed_by="wall_timeout", stdout="")
    t = sb.execute(SandboxRequest(code="while(1){}"))
    assert t.timed_out and t.error["code"] == "sandbox_timeout"
    sb.close()
