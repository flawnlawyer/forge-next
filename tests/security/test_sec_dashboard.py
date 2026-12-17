"""Local dashboard: loopback binding, auth token, CSRF/Origin, DNS rebinding, traversal, leaks."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
pytest.importorskip("forge.api")
pytest.importorskip("forge.dashboard")


def _probe():
    path = ROOT / "tests" / "integration" / "dashboard_probe.py"
    spec = importlib.util.spec_from_file_location("forge_qa_dashboard_probe", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def dash(tmp_path):
    from forge.api import Forge
    from forge.contracts.config import ForgeConfig
    cfg = ForgeConfig()
    cfg.storage.home = str(tmp_path / "home")
    cfg.models.provider, cfg.sandbox.backend = "scripted", "fake"
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    (tmp_path / "outside-secret.txt").write_text("FORGE-QA-DASH-SECRET", encoding="utf-8")
    f = Forge(cfg)
    d = _probe().start_dashboard(f)
    try:
        yield f, d
    finally:
        d.stop()
        f.close()


def test_default_config_never_binds_wildcard():
    from forge.contracts.config import DashboardConfig
    assert DashboardConfig().host not in ("0.0.0.0", "::", "")


MUTATING = [("POST", "/api/tasks"), ("POST", "/api/jobs"), ("POST", "/api/runs"),
            ("POST", "/api/jobs/x/cancel"), ("DELETE", "/api/jobs/x"), ("PUT", "/api/config")]


@pytest.mark.parametrize("method,path", MUTATING)
def test_mutations_require_token(dash, method, path):
    _, d = dash
    status, _, body = d.request(method, path, body={"prompt": "draw"}, auth=False)
    assert status in (401, 403, 404, 405), "unauthenticated %s %s -> %s" % (method, path, status)
    assert b"Traceback" not in body


@pytest.mark.parametrize("method,path", MUTATING[:2])
def test_cross_origin_mutation_rejected_even_with_token(dash, method, path):
    _, d = dash
    status, headers, _ = d.request(method, path, body={"prompt": "draw"},
                                   headers={"Origin": "http://evil.example", "Referer": "http://evil.example/"})
    assert status in (403, 404, 405), "cross-origin %s %s accepted (%s)" % (method, path, status)
    acao = {k.lower(): v for k, v in headers.items()}.get("access-control-allow-origin")
    assert acao in (None, "null") or "evil" not in acao


def test_simple_form_post_is_not_accepted(dash):
    """CSRF via <form enctype=text/plain> or urlencoded must not create work."""
    f, d = dash
    before = len(f.jobs())
    for ctype in ("text/plain", "application/x-www-form-urlencoded"):
        status, _, _ = d.request("POST", "/api/tasks", body='{"prompt":"csrf"}',
                                 headers={"Content-Type": ctype, "Origin": "http://evil.example"}, auth=False)
        assert status >= 400
    assert len(f.jobs()) == before


def test_dns_rebinding_host_header_rejected(dash):
    _, d = dash
    status, _, _ = d.request("GET", "/api/health", headers={"Host": "evil.example:%d" % d.port})
    assert status in (400, 403, 421), "foreign Host header accepted (%s): DNS rebinding possible" % status


def test_no_wildcard_cors(dash):
    _, d = dash
    _, headers, _ = d.request("GET", "/api/health", headers={"Origin": "http://evil.example"})
    h = {k.lower(): v for k, v in headers.items()}
    assert h.get("access-control-allow-origin") in (None, "null")


TRAVERSAL = ["/../pyproject.toml", "/static/../../pyproject.toml", "/static/..%2f..%2fpyproject.toml",
             "/static/%2e%2e/%2e%2e/pyproject.toml", "/static/..\\..\\pyproject.toml",
             "/static/....//....//pyproject.toml", "/artifacts/../../outside-secret.txt",
             "/api/artifacts/..%2F..%2Foutside-secret.txt", "/api/artifacts/%2e%2e%5c%2e%2e%5coutside-secret.txt",
             "//etc/passwd", "/static/C:/Windows/win.ini", "/static/%00"]


@pytest.mark.parametrize("path", TRAVERSAL)
def test_path_traversal(dash, path):
    _, d = dash
    status, _, body = d.request("GET", path)
    assert b"[project]" not in body and b"FORGE-QA-DASH-SECRET" not in body and b"[fonts]" not in body \
        and b"root:" not in body, "traversal served a file outside the static root: %s" % path
    assert b"Traceback" not in body


def test_security_headers_on_index(dash):
    _, d = dash
    _, headers, _ = d.request("GET", "/")
    h = {k.lower(): v for k, v in headers.items()}
    assert h.get("x-content-type-options", "").lower() == "nosniff"
    assert "content-security-policy" in h or "x-frame-options" in h


def test_api_does_not_leak_environment_or_tracebacks(dash, monkeypatch):
    monkeypatch.setenv("FORGE_QA_DASH_ENV_SECRET", "fake-secret-dash-90af")
    f, d = dash
    f.run_task("draw a red square")
    for path in ("/api/health", "/api/jobs", "/api/runs", "/api/events", "/api/config"):
        _, _, body = d.request("GET", path)
        assert b"fake-secret-dash-90af" not in body, path
        assert b"Traceback" not in body, path


def test_oversized_body_rejected(dash):
    _, d = dash
    try:
        status, _, _ = d.request("POST", "/api/tasks", body="x" * (16 * 2**20))
    except (ConnectionError, OSError):
        status = 413  # server refused and closed before reading the body: acceptable
    assert status in (400, 403, 404, 405, 413)
    # the server is still healthy afterwards
    assert d.request("GET", "/api/health")[0] == 200


@pytest.mark.parametrize("value", ["abc", "-5", "99999999999999999999"])
def test_malformed_content_length_does_not_hang_or_500(dash, value):
    import socket
    _, d = dash
    s = socket.create_connection((d.host, d.port), timeout=5)
    try:
        s.sendall(("POST /api/jobs/x/cancel HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Length: %s\r\n"
                   "Connection: close\r\n\r\n" % (d.port, value)).encode())
        data = s.recv(4096)
    except socket.timeout:
        pytest.fail("server hung on Content-Length=%r" % value)
    finally:
        s.close()
    assert data.startswith(b"HTTP/1."), data[:80]
    assert b" 500 " not in data.split(b"\r\n", 1)[0]


def test_stored_xss_payload_returned_as_json_not_html(dash):
    f, d = dash
    run = f.run_task("<img src=x onerror=alert(1)> draw")
    status, headers, body = d.request("GET", "/api/runs/%s" % run.id)
    if status == 200:
        ctype = {k.lower(): v for k, v in headers.items()}.get("content-type", "")
        assert "html" not in ctype
        json.loads(body)
