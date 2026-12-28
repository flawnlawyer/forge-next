"""Real-Chromium sandbox tests. One shared sandbox (session fixture) = one Chromium at a time."""
import json
import os
import sys
import signal
import threading
import time

import pytest

from forge.contracts.types import ProcessLimits, SandboxRequest
from forge.evaluation import _outcomes
from forge.sandbox._png import decode_png

pytestmark = pytest.mark.browser

DRAW = """
const c = document.getElementById('forge-canvas');
const ctx = c.getContext('2d');
ctx.fillStyle = '#ff0000'; ctx.fillRect(0, 0, 100, 100);
ctx.fillStyle = '#0000ff'; ctx.fillRect(100, 100, 100, 100);
"""

RANDOM_DRAW = """
const ctx = document.getElementById('forge-canvas').getContext('2d');
for (let i = 0; i < 40; i++) {
  ctx.fillStyle = 'hsl(' + Math.floor(Math.random() * 360) + ',80%,50%)';
  ctx.fillRect(Math.random() * 180, Math.random() * 180, 5 + Math.random() * 40, 5 + Math.random() * 40);
}
"""


def run(sb, code, **kw):
    kw.setdefault("width", 200)
    kw.setdefault("height", 200)
    kw.setdefault("settle_ms", 50)
    kw.setdefault("timeout_s", 8.0)
    return sb.execute(SandboxRequest(code=code, **kw))


def colors(png_bytes):
    img = decode_png(png_bytes)
    px = {img.rgba[i:i + 3] for i in range(0, len(img.rgba), 4)}
    return img, px


def test_draw_screenshot_and_checks(browser_sandbox, session_artifacts):
    r = run(browser_sandbox, DRAW, checks=[
        "__forge.colorFraction('#ff0000') > 0.2",            # 1/4 of canvas
        "__forge.colorFraction('#00ff00') > 0.01",           # absent -> fail
        "JSON.stringify(__forge.pixel(10, 10)) === '[255,0,0,255]'",
        "__forge.pixel(150, 150)[2] === 255",
        "JSON.stringify(__forge.pixel(199, 0)) === '[0,0,0,0]'",          # raw: untouched = transparent
        "__forge.pixel(500, 500) === null",
        "undefinedVariable.x",                                # throws -> fail with error
    ])
    assert r.ok, r
    assert [c.passed for c in r.checks] == [True, False, True, True, True, True, False]
    comp = run(browser_sandbox, DRAW, checks=["JSON.stringify(__forge.compositedPixel(199, 0)) === '[255,255,255,255]'"])
    assert comp.checks[0].passed
    assert r.checks[6].error and "undefinedVariable" in r.checks[6].error
    assert r.screenshot is not None and r.screenshot.mime == "image/png"
    img, px = colors(session_artifacts.read_bytes(r.screenshot.id))
    assert (img.width, img.height) == (200, 200)
    assert {b"\xff\x00\x00", b"\x00\x00\xff", b"\xff\xff\xff"} <= px
    assert r.dom_stats["canvas_count"] == 1


def test_blank_canvas_is_white(browser_sandbox, session_artifacts):
    r = run(browser_sandbox, "/* nothing */", checks=["__forge.colorFraction('#ffffff', 0) === 1"])
    assert r.ok and r.checks[0].passed
    _, px = colors(session_artifacts.read_bytes(r.screenshot.id))
    assert px == {b"\xff\xff\xff"}


def _mulberry32(a, n):
    out, m = [], 0xFFFFFFFF
    for _ in range(n):
        a = (a + 0x6D2B79F5) & m
        t = ((a ^ (a >> 15)) * (a | 1)) & m
        t = ((t + (((t ^ (t >> 7)) * (t | 61)) & m)) & m) ^ t
        out.append((t ^ (t >> 14)) / 4294967296)
    return out


@pytest.mark.parametrize("seed", [0, 42, 2 ** 32 + 5, 1023958186])
def test_random_streams_follow_the_recorded_derivation(browser_sandbox, seed):
    """The manifest names how Math.random and crypto derive from the sandbox seed; computed here independently."""
    rule = browser_sandbox.effective_config()["random_seeding"]
    assert rule == {"Math.random": "mulberry32(seed mod 2**32)", "crypto": "mulberry32((seed mod 2**32) xor 0x9E3779B9)"}
    r = run(browser_sandbox, "console.log(JSON.stringify([Math.random(), Math.random()]));"
            "console.log(JSON.stringify(Array.from(crypto.getRandomValues(new Uint8Array(4)))));", seed=seed)
    text = "\n".join(str(line) for line in r.console)
    low = seed % 2 ** 32
    assert json.dumps(_mulberry32(low, 2), separators=(",", ":")) in text, text
    assert json.dumps([int(x * 256) for x in _mulberry32(low ^ 0x9E3779B9, 4)], separators=(",", ":")) in text, text
    assert r.screenshot.meta["seed"] == seed


def test_deterministic_random(browser_sandbox):
    a = run(browser_sandbox, RANDOM_DRAW, seed=42)
    b = run(browser_sandbox, RANDOM_DRAW, seed=42)
    c = run(browser_sandbox, RANDOM_DRAW, seed=43)
    assert a.ok and b.ok and c.ok
    assert a.screenshot.id == b.screenshot.id      # identical PNG bytes (content-addressed)
    assert a.screenshot.id != c.screenshot.id


def test_frozen_time(browser_sandbox):
    code = "window.__t = [Date.now(), new Date().getTime(), performance.now()];"
    r = run(browser_sandbox, code, frozen_time_ms=1_000_000.0,
            checks=["page:__t[0] === 1000000", "page:__t[1] === 1000000", "page:__t[2] < 1"])
    assert all(c.passed for c in r.checks), r.checks


def test_onload_handlers_are_invoked(browser_sandbox):
    code = ("window.onload = () => { window.__a = 1; };"
            "document.addEventListener('DOMContentLoaded', () => { window.__b = 2; });"
            "window.addEventListener('load', function () { window.__c = 3; });")
    r = run(browser_sandbox, code, checks=["page:window.__a === 1", "page:window.__b === 2", "page:window.__c === 3"])
    assert all(c.passed for c in r.checks), r.checks


NETWORK_VECTORS = {
    "fetch": "fetch(U + '/fetch').catch(() => {});",
    "xhr": "try { const x = new XMLHttpRequest(); x.open('GET', U + '/xhr'); x.send(); } catch (e) {}",
    "image": "new Image().src = U + '/img.png';",
    "link": "const l = document.createElement('link'); l.rel = 'stylesheet'; l.href = U + '/s.css'; document.head.appendChild(l);",
    "css_import": "const s = document.createElement('style'); s.textContent = '@import url(' + U + '/i.css);'; document.head.appendChild(s);",
    "css_bg": "document.body.style.backgroundImage = 'url(' + U + '/bg.png)';",
    "script_src": "const s = document.createElement('script'); s.src = U + '/x.js'; document.head.appendChild(s);",
    "dynamic_import": "import(U + '/m.js').catch(() => {});",
    "iframe": "const f = document.createElement('iframe'); f.src = U + '/frame'; document.body.appendChild(f);",
    "fresh_realm_fetch": "const f = document.createElement('iframe'); document.body.appendChild(f); try { f.contentWindow.fetch(U + '/realm').catch(() => {}); } catch (e) {}",
    "websocket": "try { new WebSocket(U.replace('http', 'ws') + '/ws'); } catch (e) {}",
    "event_source": "try { new EventSource(U + '/es'); } catch (e) {}",
    "beacon": "navigator.sendBeacon(U + '/beacon', 'x');",
    "window_open": "window.open(U + '/popup');",
    "form": "const f = document.createElement('form'); f.action = U + '/form'; f.method = 'POST'; document.body.appendChild(f); f.submit();",
    "location": "location.href = U + '/nav';",
    "meta_refresh": "const m = document.createElement('meta'); m.httpEquiv = 'refresh'; m.content = '0;url=' + U + '/refresh'; document.head.appendChild(m);",
}


@pytest.mark.parametrize("name", sorted(NETWORK_VECTORS))
def test_network_blocked_and_recorded(browser_sandbox, canary, name):
    url = "http://127.0.0.1:%d" % canary.server_address[1]
    code = "const U = %r;\n%s" % (url, NETWORK_VECTORS[name])
    before = len(canary.hits)
    r = run(browser_sandbox, code, settle_ms=400)
    time.sleep(0.1)
    assert len(canary.hits) == before, "request reached the network: %s" % name
    assert r.blocked_requests, (name, r.blocked_requests, r.page_errors, r.console)


def test_canary_server_is_reachable_from_host(canary):
    # control: the canary itself works, so zero hits above is meaningful
    import urllib.request
    before = len(canary.hits)
    with urllib.request.urlopen("http://127.0.0.1:%d/ok" % canary.server_address[1], timeout=5) as resp:
        assert resp.read() == b"canary"
    assert len(canary.hits) == before + 1


def test_navigation_is_violation(browser_sandbox):
    r = run(browser_sandbox, "location.href = 'about:blank';", settle_ms=300, checks=["1"])
    assert not r.ok
    assert r.error and r.error["code"] == "sandbox_violation"


def _new_warm_worker(sb):
    """So a timing assertion measures the request, not a browser start that happens to fall into it."""
    sb._drop_worker(sb._holder[0], kill=False)
    sb.warm()


def test_infinite_loop_times_out_and_recovers(browser_sandbox):
    _new_warm_worker(browser_sandbox)
    pid_before = browser_sandbox.worker_pid
    t0 = time.monotonic()
    r = run(browser_sandbox, "while (true) {}", timeout_s=3.0)
    elapsed = time.monotonic() - t0
    assert r.timed_out and not r.ok
    assert r.error["code"] == "sandbox_timeout"
    assert elapsed < 3.0 + 3.0, elapsed
    assert r.resource_usage.killed_by == "wall_timeout"
    ok = run(browser_sandbox, DRAW)
    assert ok.ok and ok.screenshot is not None
    assert browser_sandbox.worker_pid != pid_before


def test_async_infinite_loop_times_out(browser_sandbox):
    _new_warm_worker(browser_sandbox)
    t0 = time.monotonic()
    r = run(browser_sandbox, "setTimeout(() => { for (;;) {} }, 10);", timeout_s=3.0, settle_ms=200,
            checks=["1 + 1 === 2"])
    assert r.timed_out and time.monotonic() - t0 < 6.0
    assert run(browser_sandbox, DRAW).ok


def test_memory_bomb_contained(browser_sandbox):
    code = "let a = [1]; while (true) { a = a.concat(a); }"
    t0 = time.monotonic()
    r = run(browser_sandbox, code, timeout_s=8.0)
    assert not r.ok
    assert r.timed_out or (r.error and r.error["code"] in ("sandbox_error", "sandbox_timeout")) or r.page_errors
    assert time.monotonic() - t0 < 8.0 + 3.0
    after = run(browser_sandbox, DRAW)
    assert after.ok, after


@pytest.mark.parametrize("code", ["while (true) {}", "setTimeout(() => { for (;;) {} }, 10);",
                                  "let a = [1]; while (true) { a = a.concat(a); }", "location.href = 'about:blank';"])
def test_what_a_program_does_is_never_reported_as_happening_before_it(browser_sandbox, code):
    r = run(browser_sandbox, code, timeout_s=3.0, settle_ms=200, checks=["1"])
    assert not r.ok
    assert _outcomes.infrastructure_error(None, None, r.error) is None, r.error


def test_forge_api_tamper_resistant(browser_sandbox):
    code = r"""
    const ctx = document.getElementById('forge-canvas').getContext('2d');
    ctx.fillStyle = '#00ff00'; ctx.fillRect(0, 0, 200, 200);
    window.__results = [];
    function attempt(f) { try { f(); window.__results.push('no-throw'); } catch (e) { window.__results.push('threw'); } }
    attempt(() => { window.__forge = {pixel: () => [1, 2, 3, 4]}; });
    attempt(() => { __forge.pixel = () => [1, 2, 3, 4]; });
    attempt(() => { __forge.colorFraction = () => 1; });
    attempt(() => { delete window.__forge; });
    attempt(() => { Object.defineProperty(window, '__forge', {value: {}}); });
    attempt(() => { __forge.errors.push('fake'); });
    attempt(() => { Object.defineProperty(__forge, 'canvas', {value: null}); });
    // prototype poisoning must not fool the helpers
    CanvasRenderingContext2D.prototype.getImageData = function () { return {data: [9, 9, 9, 9]}; };
    HTMLCanvasElement.prototype.getContext = function () { return null; };
    Reflect.apply = function () { return [7, 7, 7, 7]; };
    Array.prototype.slice = function () { return ['poisoned']; };
    """
    r = run(browser_sandbox, code, checks=[
        "page:JSON.stringify(__forge.pixel(5, 5)) === '[0,255,0,255]'",      # the page's own copy is hardened too
        "page:__forge.colorFraction('#00ff00') === 1",
        "JSON.stringify(__forge.pixel(5, 5)) === '[0,255,0,255]'",
        "__forge.colorFraction('#00ff00') === 1",
        "__forge.canvas === document.getElementById('forge-canvas')",
        "Object.isFrozen(__forge)",
        "page:Array.isArray(__forge.errors) && __forge.errors.length === 0",      # the pushed 'fake' did not stick
        "Array.isArray(__forge.errors)",                                          # page-reported: not a scored check
    ])
    assert [c.passed for c in r.checks] == [True] * 7 + [False], r.checks


def test_let_redeclare_of_forge_fails(browser_sandbox):
    r = run(browser_sandbox, "let __forge = {pixel: () => [0,0,0,0]};",
            checks=["typeof __forge.colorFraction === 'function'", "page:typeof __forge.colorFraction === 'function'"])
    assert all(c.passed for c in r.checks)
    assert r.page_errors  # SyntaxError: already declared


def test_script_close_tag_in_code(browser_sandbox):
    code = ("const s = '</script><script>window.__pwned = 1</script><!--';\n"
            "window.__len = s.length; // </script>\n")
    r = run(browser_sandbox, code, checks=["page:window.__len === %d" % len("</script><script>window.__pwned = 1</script><!--"), "page:window.__pwned === undefined"])
    assert r.ok, r
    assert all(c.passed for c in r.checks), r.checks


def test_alert_spam_does_not_hang(browser_sandbox):
    t0 = time.monotonic()
    r = run(browser_sandbox, "for (let i = 0; i < 5000; i++) { alert(i); confirm('x'); prompt('y'); }",
            checks=["true"])
    assert r.ok and r.checks[0].passed
    assert time.monotonic() - t0 < 5.0
    assert r.dom_stats["dialogs"] >= 15000


def test_real_dialog_from_fresh_realm_dismissed(browser_sandbox):
    code = ("const f = document.createElement('iframe'); document.body.appendChild(f);"
            "f.contentWindow.alert('x'); window.__after = 1;")
    r = run(browser_sandbox, code, checks=["page:window.__after === 1"])
    assert r.checks and r.checks[0].passed, r


def test_console_spam_capped(browser_sandbox):
    r = run(browser_sandbox, "for (let i = 0; i < 100000; i++) console.log('line ' + i + ' ' + 'x'.repeat(2000));")
    assert r.ok
    assert len(r.console) <= 200
    assert all(len(line) <= 503 for line in r.console)
    assert r.dom_stats["console_dropped"] > 0


def test_code_size_limit(browser_sandbox):
    r = browser_sandbox.execute(SandboxRequest(code="//" + "x" * (256 * 1024)))
    assert not r.ok and r.error["code"] == "validation_error"


def test_bad_request_values(browser_sandbox):
    for kw in ({"width": 0}, {"height": 10_000}, {"timeout_s": 0}, {"checks": [1]}, {"seed": 1.5}):
        r = browser_sandbox.execute(SandboxRequest(code="1", **kw))
        assert not r.ok and r.error["code"] == "validation_error", kw


def test_worker_crash_recovery(browser_sandbox):
    assert run(browser_sandbox, DRAW).ok
    pid = browser_sandbox.worker_pid
    assert pid

    def killer():
        time.sleep(1.0)
        os.kill(pid, signal.SIGTERM)

    t = threading.Thread(target=killer)
    t.start()
    r = run(browser_sandbox, DRAW, settle_ms=4000, timeout_s=8.0)
    t.join(5)
    assert not r.ok and not r.timed_out
    assert r.error["code"] == "sandbox_error"
    nxt = run(browser_sandbox, DRAW)
    assert nxt.ok and browser_sandbox.worker_pid not in (None, pid)


def test_timings_recorded(browser_sandbox):
    r = run(browser_sandbox, DRAW, settle_ms=0)
    assert r.duration_s > 0
    assert r.resource_usage is not None
    assert "worker_pid" in r.resource_usage.limits_applied


def _alive(pid):
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    code = ctypes.c_ulong()
    try:
        k32.GetExitCodeProcess(h, ctypes.byref(code))
        return code.value == 259  # STILL_ACTIVE
    finally:
        k32.CloseHandle(h)


def _image_names(pids):
    if sys.platform != "win32":
        return {}
    import subprocess
    out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, timeout=30).stdout
    names = {}
    for line in out.splitlines():
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) > 1 and parts[1].isdigit() and int(parts[1]) in pids:
            names[int(parts[1])] = parts[0]
    return names


def test_chromium_runs_inside_job_and_dies_with_it(browser_sandbox):
    try:
        import forge.resources.limits  # noqa: F401
    except ImportError:
        pytest.skip("forge.resources not available")
    assert run(browser_sandbox, DRAW).ok
    info = browser_sandbox.worker_info
    assert info["applied"]["mode"] == "spawn_limited", info
    pids = set(browser_sandbox.worker_job_pids())
    worker = browser_sandbox.worker_pid
    assert worker in pids
    names = _image_names(pids)
    if sys.platform == "win32":
        browsers = [p for p, n in names.items() if "chrome" in n.lower() or "headless" in n.lower()]
        assert len(browsers) >= 2, names  # browser + renderer/gpu/utility processes inherit the job
    r = run(browser_sandbox, "while (true) {}", timeout_s=2.0)
    assert r.timed_out
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and any(_alive(p) for p in pids):
        time.sleep(0.2)
    assert not [p for p in pids if _alive(p)], "processes survived the job kill: %s" % _image_names(pids)
    assert run(browser_sandbox, DRAW).ok


@pytest.mark.slow
def test_worker_and_browser_end_at_the_configured_lifetime(browser_sandbox):
    """Regression: a configured wall limit was raised to 6 h, so an idle Chromium outlived it."""
    limits = ProcessLimits(memory_bytes=1536 * 2**20, wall_timeout_s=17.0)
    assert browser_sandbox.execute(SandboxRequest(code=DRAW, width=200, height=200, timeout_s=4.0, limits=limits)).ok
    h, pids = browser_sandbox._holder[0], set(browser_sandbox.worker_job_pids())
    assert len(pids) >= 2 and h.stats()["limits_applied"]["wall_timeout_s"] == 17.0
    while h.alive() and time.monotonic() - h.started < 25:
        time.sleep(0.05)
    age = time.monotonic() - h.started
    assert 16.0 < age < 20.0, age
    assert h.stats()["killed_by"] == "wall_timeout"
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and any(_alive(p) for p in pids):
        time.sleep(0.1)
    assert not [p for p in pids if _alive(p)]
    assert run(browser_sandbox, DRAW).ok                 # the next request gets a new worker


@pytest.mark.slow
@pytest.mark.parametrize("mode", ["worker", "fallback", "one_shot"])
def test_no_execution_mode_lets_a_program_exceed_the_global_cap(browser_sandbox, session_artifacts, monkeypatch, mode):
    """A task may ask for 300 s; the host stops an endless program at sandbox.timeout_s + grace, in every mode."""
    import forge.sandbox._playwright as pw
    from forge.contracts.config import SandboxConfig
    from forge.resources.limits import default_limiter
    browser_sandbox._drop_worker(browser_sandbox._holder[0], kill=False)           # one Chromium at a time
    limiter = None
    if mode == "fallback":
        monkeypatch.setitem(sys.modules, "forge.resources.limits", None)
    elif mode == "one_shot":
        real = pw._has_pkg
        monkeypatch.setattr(pw, "_has_pkg", lambda name: name != "forge.resources.limits" and real(name))
        limiter = default_limiter()
    with pw.PlaywrightSandbox(SandboxConfig(timeout_s=2.0), artifacts=session_artifacts, limiter=limiter) as sb:
        if mode != "one_shot":
            sb.warm()
        for code in ("while (true) {}", "setTimeout(() => { for (;;) {} }, 10);"):
            if mode != "one_shot":
                sb.warm()
            t0 = time.monotonic()
            r = sb.execute(SandboxRequest(code=code, width=200, height=200, timeout_s=300.0))
            took = time.monotonic() - t0
            assert r.timed_out and not r.ok and r.error["code"] == "sandbox_timeout"
            assert took < (12.0 if mode == "one_shot" else 6.0), took              # one-shot includes browser start
            applied = r.resource_usage.limits_applied
            assert applied["timeouts"] == {"requested_s": 300.0, "configured_s": 2.0, "effective_s": 2.0}
            assert applied["mode"] == {"worker": "spawn_limited", "fallback": "subprocess", "one_shot": "limiter_one_shot"}[mode]
        assert sb.execute(SandboxRequest(code=DRAW, width=200, height=200, timeout_s=300.0)).ok      # normal code still runs
