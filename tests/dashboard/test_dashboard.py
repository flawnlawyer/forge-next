import http.client
import json
import re
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "api"))
from core_fakes import FakeOptimizer, make_forge  # noqa: E402

from forge.contracts.types import ExperimentRecord, TrialRecord  # noqa: E402
from forge.dashboard import start_in_thread  # noqa: E402


@pytest.fixture
def dash(tmp_path):
    started = threading.Event()
    f = make_forge(tmp_path, optimizers={"single": FakeOptimizer("single"),
                                         "slow": FakeOptimizer("slow", delay_s=5.0, started=started)})
    server, th = start_in_thread(f)
    server.started_evt = started
    yield f, server
    server.shutdown()
    server.server_close()
    th.join(5)
    f.close()


def get(server, path, headers=None):
    req = urllib.request.Request(server.url.rstrip("/") + path, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def get_json(server, path):
    status, headers, body = get(server, path)
    return status, json.loads(body)


def raw(server, method, path, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    try:
        c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        hdrs = {"Host": "127.0.0.1:%d" % server.port}
        hdrs.update(headers or {})
        for k, v in hdrs.items():
            if v is not None:
                c.putheader(k, v)
        c.putheader("Content-Length", "0")
        c.endheaders()
        r = c.getresponse()
        return r.status, dict(r.getheaders()), r.read()
    finally:
        c.close()


def test_index_page_security_headers_and_token(dash):
    f, server = dash
    status, headers, body = get(server, "/")
    html = body.decode()
    assert status == 200 and headers["Content-Type"].startswith("text/html")
    assert server.token in html and "__FORGE_" not in html
    nonce = re.search(r"script-src 'nonce-([^']+)'", headers["Content-Security-Policy"]).group(1)
    assert 'nonce="%s"' % nonce in html
    assert headers["X-Content-Type-Options"] == "nosniff" and headers["Cache-Control"] == "no-store"
    assert "http://" not in html.replace("http://www.w3.org", "") and "https://" not in html  # no CDN


def test_json_endpoints(dash):
    f, server = dash
    run = f.run_task("draw")
    job = f.wait(f.submit_task("queued thing").id, timeout=10)
    f.store.put_experiment(ExperimentRecord(id="exp-1", name="smoke", summary={"mean_reward": 0.5}))
    f.store.add_trial(TrialRecord(experiment_id="exp-1", task_id="t", metrics={"reward": 0.5}))
    s, h = get_json(server, "/api/health")
    assert s == 200 and h["storage"]["ok"] and "overall" in h
    assert get_json(server, "/api/hardware")[1]["os"] == "FakeOS"
    s, r = get_json(server, "/api/resources")
    assert r["snapshot"]["cpu_logical"] == 8 and "max_concurrency" in r["budget"]
    assert get_json(server, "/api/resources/history?since=0&limit=10") == (200, [])
    s, jobs = get_json(server, "/api/jobs?state=succeeded")
    assert [j["id"] for j in jobs] == [job.id]
    assert get_json(server, "/api/jobs/" + job.id)[1]["state"] == "succeeded"
    s, runs = get_json(server, "/api/runs")
    assert {x["id"] for x in runs} >= {run.id} and runs[0]["components"]
    assert get_json(server, "/api/runs/" + run.id)[1]["best_id"] == run.best_id
    s, m = get_json(server, "/api/models")
    assert m["models"][0]["name"] == "fake-coder" and m["provider"] == "fake"
    assert get_json(server, "/api/experiments")[1][0]["id"] == "exp-1"
    s, x = get_json(server, "/api/experiments/exp-1")
    assert x["experiment"]["summary"] == {"mean_reward": 0.5} and len(x["trials"]) == 1
    s, evs = get_json(server, "/api/events?job=" + job.id)
    assert evs and all(e["job_id"] == job.id for e in evs)
    last = evs[-1]["id"]
    assert get_json(server, "/api/events?job=%s&since=%d" % (job.id, last))[1] == []
    assert get_json(server, "/api/jobs/does-not-exist")[0] == 404
    assert get_json(server, "/api/nope")[0] == 404
    assert get_json(server, "/api/events?since=abc")[0] == 400


def test_cancel_requires_token_and_same_origin(dash):
    f, server = dash
    job = f.submit_task("slow", strategy="slow")
    assert server.started_evt.wait(5)
    path = "/api/jobs/%s/cancel" % job.id
    assert raw(server, "POST", path)[0] == 403
    assert raw(server, "POST", path, {"X-Forge-Token": "wrong"})[0] == 403
    assert raw(server, "POST", path, {"X-Forge-Token": server.token, "Origin": "http://evil.example"})[0] == 403
    assert raw(server, "POST", path, {"X-Forge-Token": server.token, "Sec-Fetch-Site": "cross-site"})[0] == 403
    assert f.job(job.id).cancel_requested is False
    origin = "http://127.0.0.1:%d" % server.port
    status, _, body = raw(server, "POST", path, {"X-Forge-Token": server.token, "Origin": origin,
                                                 "Sec-Fetch-Site": "same-origin"})
    assert status == 200 and json.loads(body)["cancel_requested"] is True
    assert f.wait(job.id, timeout=10).state.value == "cancelled"
    assert raw(server, "POST", "/api/jobs/nope/cancel", {"X-Forge-Token": server.token})[0] == 404
    assert raw(server, "DELETE", path)[0] == 405


def test_host_header_rebinding_rejected(dash):
    f, server = dash
    assert raw(server, "GET", "/api/health", {"Host": "evil.example:80"})[0] == 403
    assert raw(server, "GET", "/api/health", {"Host": "localhost:%d" % server.port})[0] == 200


def test_artifacts_served_with_strict_ids(dash):
    f, server = dash
    run = f.run_task("draw")
    aid = run.best.sandbox.screenshot.id
    status, headers, body = get(server, "/artifacts/" + aid)
    assert status == 200 and headers["Content-Type"] == "image/png" and body.startswith(b"\x89PNG")
    assert "sandbox" in headers["Content-Security-Policy"]
    html = f.artifacts.put_bytes(b"<script>alert(1)</script>", "html", "text/html")
    status, headers, body = get(server, "/artifacts/" + html.id)
    assert status == 200 and headers["Content-Type"].startswith("text/plain")
    for bad in ("/artifacts/../forge.db", "/artifacts/..%2f..%2fforge.db", "/artifacts/" + "A" * 64,
                "/artifacts/" + aid + "/../../x", "/artifacts/" + aid[:-1], "/artifacts/%2e%2e/forge.db",
                "/artifacts/" + aid + "%00", "/artifacts/..\\forge.db"):
        status, _, body = raw(server, "GET", bad)
        assert status in (400, 404), bad
        assert not body.startswith(b"SQLite"), bad
    assert raw(server, "GET", "/artifacts/" + "0" * 64)[0] == 404
    assert raw(server, "GET", "/../../etc/passwd")[0] == 404


@pytest.mark.parametrize("value", ["abc", "-5", "99999999999999999999", "1e3"])
def test_e19_malformed_content_length_gets_400(dash, value):
    import socket
    f, server = dash
    s = socket.create_connection(("127.0.0.1", server.port), timeout=5)
    try:
        s.sendall(("POST /api/jobs/x/cancel HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Length: %s\r\n"
                   "Connection: close\r\n\r\n" % (server.port, value)).encode())
        data = s.recv(4096)
    finally:
        s.close()
    assert data.split(b"\r\n", 1)[0].endswith(b"400 Bad Request"), data[:80]
    assert get_json(server, "/api/health")[0] == 200


def test_e20_host_check_stays_on_for_wildcard_bind(tmp_path):
    from forge.dashboard import make_server
    f = make_forge(tmp_path, start_runtime=False)
    server = make_server(f, "0.0.0.0", 0, allowed_hosts=["forge.lan"])   # bound, never served
    try:
        assert not server.host_allowed("evil.example:80")
        assert not server.host_allowed(None)
        assert server.host_allowed("127.0.0.1:%d" % server.port)
        assert server.host_allowed("localhost") and server.host_allowed("[::1]:8765")
        assert server.host_allowed("forge.lan:8765")
    finally:
        server.server_close()
        f.close()
