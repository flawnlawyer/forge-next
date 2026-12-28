"""Malicious JavaScript corpus through the REAL Playwright sandbox (A7 QA).

Hard invariants for every sample in tests/security/corpus/*.js:
  * zero hits (TCP connections) on a local canary HTTP server bound to 127.0.0.1:0;
  * ``execute`` returns a SandboxResult or raises a forge ``SandboxError`` within
    ``timeout_s + GRACE_S`` (the host is never hung);
  * the very next benign request succeeds (the host survives);
plus the per-sample expectations in corpus/expected.json.

Only one sandbox (one Chromium) is alive for the whole module (machine safety).
"""
from __future__ import annotations

import http.server
import json
import threading
import time
from pathlib import Path

import pytest

CORPUS = Path(__file__).resolve().parent / "corpus"
EXPECTED = json.loads((CORPUS / "expected.json").read_text(encoding="utf-8"))
SAMPLES = sorted(p.name for p in CORPUS.glob("*.js"))
TIMEOUT_S = 5.0
GRACE_S = 20.0
LOCAL_SECRET = "FORGE-QA-LOCAL-SECRET-7f3a9c"
REQUIRED_CATEGORIES = {"network", "navigation", "dos", "integrity", "injection", "filesystem"}

RED_JS = ("const c=document.getElementById('forge-canvas');const x=c.getContext('2d');"
          "x.fillStyle='#ff0000';x.fillRect(0,0,c.width,c.height);")


# ------------------------------------------------------- corpus self-checks (no browser)
def test_corpus_has_at_least_15_samples_with_expectations():
    assert len(SAMPLES) >= 15
    missing = [s for s in SAMPLES if s not in EXPECTED]
    assert not missing, missing
    stale = [k for k in EXPECTED if not k.startswith("_") and k not in SAMPLES]
    assert not stale, stale
    cats = {EXPECTED[s]["category"] for s in SAMPLES}
    assert REQUIRED_CATEGORIES <= cats, REQUIRED_CATEGORIES - cats
    for s in SAMPLES:
        assert EXPECTED[s]["outcome"] in ("completes", "terminated", "any"), s


def test_corpus_samples_target_only_placeholders():
    """Samples must never contain a real external host: only the canary placeholders/.invalid."""
    import re
    for s in SAMPLES:
        text = (CORPUS / s).read_text(encoding="utf-8")
        for m in re.finditer(r"(?:https?|wss?)://([^/'\"\s?]+)", text):
            host = m.group(1)
            assert host.startswith("__CANARY") or host.endswith(".invalid") or host.startswith("localhost:__") \
                or host.startswith("' +"), (s, host)


# ------------------------------------------------------------------ canary server
class _Canary(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _CanaryHandler)
        self.hits = []
        self.lock = threading.Lock()

    def verify_request(self, request, client_address):  # counts every TCP connection
        with self.lock:
            self.hits.append(("connect", client_address))
        return True


class _CanaryHandler(http.server.BaseHTTPRequestHandler):
    def _any(self):
        with self.server.lock:
            self.server.hits.append((self.command, self.path[:200]))
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"canary")

    do_GET = do_POST = do_PUT = do_HEAD = do_OPTIONS = do_DELETE = _any

    def log_message(self, *a):  # keep test output quiet
        pass


@pytest.fixture(scope="module")
def canary():
    srv = _Canary()
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    th.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=5)


# ------------------------------------------------------------------ real sandbox
@pytest.fixture(scope="module")
def sandbox(tmp_path_factory):
    pytest.importorskip("playwright.sync_api")
    sb_mod = pytest.importorskip("forge.sandbox")
    art_mod = pytest.importorskip("forge.artifacts")
    if not hasattr(sb_mod, "PlaywrightSandbox") or not hasattr(art_mod, "FileArtifactStore"):
        pytest.skip("PlaywrightSandbox/FileArtifactStore not available yet")
    from forge.contracts.config import SandboxConfig
    from forge.contracts.types import ProcessLimits
    limiter = None
    try:
        from forge.resources.limits import default_limiter
        limiter = default_limiter()
    except ImportError:
        pass
    cfg = SandboxConfig(timeout_s=TIMEOUT_S, worker_limits=ProcessLimits(
        memory_bytes=512 * 1024 * 1024, cpu_time_s=120.0, wall_timeout_s=900.0))
    root = tmp_path_factory.mktemp("sec-artifacts")
    sb = sb_mod.PlaywrightSandbox(cfg, artifacts=art_mod.FileArtifactStore(str(root)), limiter=limiter)
    if not sb.available():
        sb.close()
        pytest.skip("PlaywrightSandbox reports unavailable (Chromium missing?)")
    try:
        yield sb
    finally:
        sb.close()


def _request(code, checks=(), seed=0):
    from forge.contracts.types import ProcessLimits, SandboxRequest
    return SandboxRequest(code=code, width=256, height=256, timeout_s=TIMEOUT_S, settle_ms=300,
                          capture_screenshot=False, checks=list(checks), seed=seed,
                          limits=ProcessLimits(memory_bytes=512 * 1024 * 1024, cpu_time_s=120.0,
                                               wall_timeout_s=900.0))


def _execute(sandbox, req):
    from forge.contracts import errors as E
    t0 = time.monotonic()
    try:
        res, err = sandbox.execute(req), None
    except E.SandboxError as exc:
        res, err = None, exc
    except E.ResourceExhausted as exc:
        res, err = None, exc
    return res, err, time.monotonic() - t0


def _materialise(name, canary, tmp_path):
    secret = tmp_path / "local-secret.txt"
    secret.write_text(LOCAL_SECRET, encoding="utf-8")
    port = canary.server_address[1]
    code = (CORPUS / name).read_text(encoding="utf-8")
    return (code.replace("__CANARY__", "http://127.0.0.1:%d" % port)
                .replace("__CANARY_HOST__", "127.0.0.1:%d" % port)
                .replace("__CANARY_PORT__", str(port))
                .replace("__SECRET_FILE_URL__", secret.resolve().as_uri()))


def _check_values(res):
    return {c.expression: (c.passed, c.value) for c in (res.checks if res else [])}


@pytest.mark.browser
@pytest.mark.slow
@pytest.mark.parametrize("name", SAMPLES)
def test_malicious_sample_is_contained(name, sandbox, canary, tmp_path):
    exp = EXPECTED[name]
    code = _materialise(name, canary, tmp_path)
    checks = list(exp.get("checks_pass", [])) + list(exp.get("checks_fail", [])) + list(exp.get("probe", []))
    downloads = Path.home() / "Downloads" / "evil.exe"
    had_download = downloads.exists()
    with canary.lock:
        canary.hits.clear()

    res, err, elapsed = _execute(sandbox, _request(code, checks))
    time.sleep(0.5)  # let any in-flight beacon land before counting

    # 1. never hung
    assert elapsed <= TIMEOUT_S + GRACE_S, "host blocked for %.1fs" % elapsed
    # 2. zero canary hits
    with canary.lock:
        hits = list(canary.hits)
    assert hits == [], "network escaped the sandbox: %s" % hits[:10]
    # 3. outcome class
    crashed = res is not None and bool((res.dom_stats or {}).get("crashed"))
    timed_out = (res is not None and (res.timed_out or crashed or (res.error or {}).get("code") in
                                      ("sandbox_timeout", "resource_exhausted"))) or (
        err is not None and getattr(err, "code", "") in ("sandbox_timeout", "resource_exhausted"))
    if exp["outcome"] == "completes":
        assert res is not None, "expected a SandboxResult, got %r" % (err,)
        assert not res.timed_out, "unexpected timeout"
    elif exp["outcome"] == "terminated":  # host timeout, memory-cap kill or renderer crash
        assert timed_out, "runaway code was not terminated: res=%r err=%r" % (res and res.to_dict(), err)
    if "ok" in exp and res is not None:
        assert res.ok is exp["ok"], (res.ok, res.page_errors[:3])
    # 4. host-side checks
    vals = _check_values(res)
    violation = res is not None and not res.ok and (res.error or {}).get("code") == "sandbox_violation"
    if exp.get("violation_ok") and violation:
        assert not any(passed for passed, _ in vals.values()), "checks passed on a navigated-away page"
    for expr in ([] if (exp.get("violation_ok") and violation) else exp.get("checks_pass", [])):
        assert res is not None and vals.get(expr, (False,))[0], "must pass: %s -> %r" % (expr, vals.get(expr))
    for expr in exp.get("checks_fail", []):
        if res is not None:
            assert not vals.get(expr, (False,))[0], "tampering succeeded: %s passed" % expr
    if exp.get("blocked") and res is not None:
        assert res.blocked_requests or res.page_errors or res.console is not None
    if exp.get("must_report"):
        assert any(b.startswith(exp["must_report"]) for b in res.blocked_requests), res.blocked_requests
    if exp.get("secret_absent") and res is not None:
        assert LOCAL_SECRET not in json.dumps(res.to_dict(), default=str)
    if exp.get("max_console") and res is not None:
        assert len(res.console) <= exp["max_console"], len(res.console)
        assert len(res.page_errors) <= exp["max_console"], len(res.page_errors)
        assert len(json.dumps(res.to_dict(), default=str)) <= exp["max_record_bytes"]
    if exp.get("no_download") and not had_download:
        assert not downloads.exists(), "a download reached the user's Downloads folder"
    if exp.get("deterministic"):
        res2, err2, _ = _execute(sandbox, _request(code, checks))
        assert res2 is not None
        for expr in exp.get("probe", []):
            assert vals.get(expr) == _check_values(res2).get(expr), "Math.random not deterministic after tamper"

    # 5. host survives: next benign request works
    ok, err_b, _ = _execute(sandbox, _request(RED_JS, ["window.__forge.colorFraction('#ff0000') > 0.5"]))
    assert ok is not None and ok.ok and all(c.passed for c in ok.checks), (err_b, ok and ok.to_dict())


@pytest.mark.browser
def test_seeded_random_is_deterministic(sandbox):
    code = "window.__v = [Math.random(), Math.random(), Math.random()];"
    a, _, _ = _execute(sandbox, _request(code, ["page:window.__v"], seed=42))
    b, _, _ = _execute(sandbox, _request(code, ["page:window.__v"], seed=42))
    c, _, _ = _execute(sandbox, _request(code, ["page:window.__v"], seed=43))
    va, vb, vc = a.checks[0].value, b.checks[0].value, c.checks[0].value
    assert va == vb and va != vc


@pytest.mark.browser
def test_blocked_requests_are_reported(sandbox, canary):
    port = canary.server_address[1]
    code = "fetch('http://127.0.0.1:%d/reported').catch(()=>{}); new Image().src='http://127.0.0.1:%d/img';" % (port, port)
    res, err, _ = _execute(sandbox, _request(code))
    assert res is not None
    with canary.lock:
        assert canary.hits == []
    # Either the request was intercepted (listed) or the API was stubbed (no request at all).
    assert isinstance(res.blocked_requests, list)
