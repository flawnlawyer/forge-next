"""Dashboard endpoints through a real HTTP server bound to 127.0.0.1:0."""
from __future__ import annotations

import json

import pytest

from dashboard_probe import start_dashboard
from qa_int_support import make_config, open_forge_or_skip

pytest.importorskip("forge.api")
pytest.importorskip("forge.dashboard")


@pytest.fixture
def dash(tmp_path):
    f = open_forge_or_skip(make_config(tmp_path))
    d = start_dashboard(f)
    try:
        yield f, d
    finally:
        d.stop()
        f.close()


def _get_json(d, path):
    status, headers, body = d.request("GET", path)
    assert status == 200, (path, status, body[:300])
    ctype = {k.lower(): v for k, v in headers.items()}.get("content-type", "")
    assert "json" in ctype, (path, ctype)
    return json.loads(body)


def test_server_binds_loopback_only(dash):
    _, d = dash
    assert d.host in ("127.0.0.1", "::1", "localhost"), d.host
    assert d.port > 0


def test_index_page_served(dash):
    _, d = dash
    status, headers, body = d.request("GET", "/")
    assert status == 200
    assert b"<html" in body.lower()


def test_health_endpoint(dash):
    _, d = dash
    data = _get_json(d, "/api/health")
    assert isinstance(data, dict) and data


def test_jobs_runs_events_reflect_api(dash):
    f, d = dash
    run = f.run_task("draw a red square")
    runs = _get_json(d, "/api/runs")
    items = runs.get("items", runs) if isinstance(runs, dict) else runs
    assert any(r.get("id") == run.id for r in items), runs
    one = _get_json(d, "/api/runs/%s" % run.id)
    assert one.get("id") == run.id
    events = _get_json(d, "/api/events?run=%s&run_id=%s" % (run.id, run.id))
    items = events.get("items", events) if isinstance(events, dict) else events
    assert items, "no events over HTTP"
    assert all(e.get("run_id") in (run.id, None) for e in items), "run filter ignored"
    _get_json(d, "/api/jobs")


def test_unknown_resource_404_json_without_traceback(dash):
    _, d = dash
    status, _, body = d.request("GET", "/api/runs/run-does-not-exist")
    assert status == 404
    assert b"Traceback" not in body


def test_authorised_cancel_via_http(tmp_path):
    """Positive path of the only mutating endpoint: same-origin POST with the token cancels a job."""
    f = open_forge_or_skip(make_config(tmp_path), start_runtime=False)
    d = start_dashboard(f)
    try:
        job = f.submit_task("draw a red square")
        status, _, body = d.request("POST", "/api/jobs/%s/cancel" % job.id,
                                    headers={"Origin": "http://%s:%d" % (d.host, d.port)})
        assert status == 200, (status, body[:300])
        assert f.job(job.id).state.value == "cancelled"
        status, _, _ = d.request("POST", "/api/jobs/%s/cancel" % job.id, auth=False)
        assert status == 403
    finally:
        d.stop()
        f.close()
