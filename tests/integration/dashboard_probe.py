"""Start the FORGE dashboard on 127.0.0.1:0 for tests (A7 QA).

docs/INTERFACES.md does not yet fix the dashboard's public API (see
docs/reviews/contracts-review.md). This adapter tries the plausible stdlib shapes and skips
with a precise reason when none match, so the suites run unchanged once the API is fixed.
"""
from __future__ import annotations

import http.client
import json
import threading
from dataclasses import dataclass, field
from typing import Dict, Optional

import pytest


@dataclass
class Dash:
    host: str
    port: int
    token: Optional[str]
    server: object
    thread: Optional[threading.Thread] = None
    headers: Dict[str, str] = field(default_factory=dict)

    def request(self, method: str, path: str, body=None, headers=None, auth: bool = True, raw_path: bool = False):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=15)
        h = {"Host": "%s:%d" % (self.host, self.port)}
        if auth and self.token:
            h["Authorization"] = "Bearer " + self.token
            h["X-Forge-Token"] = self.token
        if body is not None and not isinstance(body, (bytes, str)):
            body = json.dumps(body)
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        try:
            conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            for k, v in h.items():
                conn.putheader(k, v)
            data = body.encode() if isinstance(body, str) else body
            if data is not None:
                conn.putheader("Content-Length", str(len(data)))
            conn.endheaders(data)
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()

    def stop(self):
        for name in ("shutdown", "stop", "close"):
            fn = getattr(self.server, name, None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
        closer = getattr(self.server, "server_close", None)
        if callable(closer):
            closer()
        if self.thread:
            self.thread.join(timeout=10)


def start_dashboard(forge) -> Dash:
    dash = pytest.importorskip("forge.dashboard")
    attempts = []
    for name in ("create_server", "make_server", "DashboardServer", "start_server", "serve_background"):
        factory = getattr(dash, name, None)
        if factory is None:
            continue
        for kwargs in ({"host": "127.0.0.1", "port": 0}, {"port": 0}):
            try:
                srv = factory(forge, **kwargs)
                break
            except TypeError as exc:
                attempts.append("%s(%s): %s" % (name, kwargs, exc))
                srv = None
        if srv is None:
            continue
        addr = getattr(srv, "server_address", None) or (getattr(srv, "host", "127.0.0.1"), getattr(srv, "port", 0))
        host, port = addr[0], int(addr[1])
        th = None
        if hasattr(srv, "serve_forever") and not getattr(srv, "_forge_started", False) and name != "start_server":
            th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
            th.start()
        token = getattr(srv, "token", None) or getattr(srv, "auth_token", None)
        return Dash(host=host, port=port, token=token, server=srv, thread=th)
    pytest.skip("forge.dashboard exposes no recognised server factory (tried create_server/make_server/"
                "DashboardServer/start_server/serve_background); INTERFACES.md must specify it. %s" % attempts)
