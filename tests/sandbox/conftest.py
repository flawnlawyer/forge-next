import http.server
import threading

import pytest

from forge.artifacts import FileArtifactStore
from forge.contracts.config import SandboxConfig


@pytest.fixture(scope="session")
def session_artifacts(tmp_path_factory):
    return FileArtifactStore(str(tmp_path_factory.mktemp("sandbox-artifacts")))


@pytest.fixture(scope="session")
def browser_sandbox(session_artifacts):
    """The ONE Chromium-backed sandbox for the whole test session (machine-safety rule)."""
    from forge.sandbox import PlaywrightSandbox

    sb = PlaywrightSandbox(SandboxConfig(timeout_s=10.0), artifacts=session_artifacts)
    if not sb.available():
        pytest.skip("Playwright/Chromium not available")
    try:
        yield sb
    finally:
        sb.close()


class _Canary(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        self.hits = []
        self._lock = threading.Lock()
        super().__init__(("127.0.0.1", 0), _CanaryHandler)

    def process_request(self, request, client_address):  # count raw connections, not just requests
        with self._lock:
            self.hits.append(client_address)
        super().process_request(request, client_address)


class _CanaryHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"canary")

    do_POST = do_GET

    def log_message(self, *a):
        pass


@pytest.fixture(scope="session")
def canary():
    srv = _Canary()
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    t.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(5)
