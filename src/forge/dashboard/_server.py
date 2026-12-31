"""Stdlib HTTP dashboard serving JSON from the same ``Forge`` facade the CLI uses.

Security model (local tool, loopback by default):
  * Host header must be a loopback name or the bound address (DNS-rebinding defence).
  * State-changing requests (POST cancel) need ``X-Forge-Token`` equal to a per-server random
    token embedded in the index page, and are rejected when ``Origin``/``Sec-Fetch-Site`` show a
    cross-origin caller.
  * Artifacts are served only by 64-hex content id through the artifact store; untrusted
    HTML/JS/SVG is never served with an executable MIME type.
  * CSP with per-response nonce, nosniff, no-store, frame-ancestors 'none'.
"""
from __future__ import annotations

import hmac
import json
import logging
import re
import secrets
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, TextIO, Tuple
from urllib.parse import parse_qs, urlsplit

from ..contracts.errors import ForgeError, NotFound, ValidationError

log = logging.getLogger("forge.dashboard")

_ID = r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}"
_ROUTES_ID = {
    "jobs": re.compile(r"^/api/jobs/(%s)$" % _ID),
    "runs": re.compile(r"^/api/runs/(%s)$" % _ID),
    "experiments": re.compile(r"^/api/experiments/(%s)$" % _ID),
}
_CANCEL = re.compile(r"^/api/jobs/(%s)/cancel$" % _ID)
_ARTIFACT = re.compile(r"^/artifacts/([0-9a-f]{64})$")
_SAFE_MIME = {"image/png", "image/jpeg", "image/webp", "image/gif", "application/json", "text/plain"}
_TEXTLIKE = re.compile(r"^(text/|application/(javascript|json|xml|xhtml)|image/svg)")
_LOOPBACK_NAMES = {"localhost", "127.0.0.1", "::1", "[::1]"}
_STATUS = {"not_found": 404, "validation_error": 400, "config_error": 400, "model_unavailable": 503,
           "plugin_error": 503, "sandbox_unavailable": 503}
_MAX_LIMIT = 1000
_INDEX_PATH = Path(__file__).with_name("static") / "index.html"


def _jsonable(v: Any) -> Any:
    if hasattr(v, "to_dict"):
        return v.to_dict()
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    return v


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False
    max_connections = 32

    def __init__(self, forge: Any, host: str = "127.0.0.1", port: int = 0, *, token: Optional[str] = None,
                 allowed_hosts: Optional[Any] = None) -> None:
        self.forge = forge
        self.token = token or secrets.token_urlsafe(32)
        self.bind_host = host
        names = {h.lower().strip("[]") for h in (allowed_hosts or ())}
        if host in ("0.0.0.0", "", "::"):
            import socket
            for n in (socket.gethostname(), socket.getfqdn()):
                if n:
                    names.add(n.lower())
            try:
                names.update(ip for ip in socket.gethostbyname_ex(socket.gethostname())[2])
            except OSError:
                pass
        self.allowed_hosts = frozenset(names)
        self._slots = threading.BoundedSemaphore(self.max_connections)
        super().__init__((host, port), _Handler)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):     # full: drop it instead of starting another thread
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    @property
    def port(self) -> int:
        return int(self.server_address[1])

    @property
    def url(self) -> str:
        host = self.bind_host
        if host in ("0.0.0.0", "", "::"):
            host = "127.0.0.1"
        if ":" in host and not host.startswith("["):
            host = "[%s]" % host
        return "http://%s:%d/" % (host, self.port)

    def host_allowed(self, host_header: Optional[str]) -> bool:
        """DNS-rebinding defence, always on: loopback names, the bound address, and (when bound
        to a wildcard address) this machine's hostname/FQDN and ``allowed_hosts``."""
        if not host_header:
            return False
        h = host_header.strip().lower()
        if h.startswith("["):
            name = h[: h.find("]") + 1] if "]" in h else h
        else:
            name = h.rsplit(":", 1)[0] if h.count(":") == 1 else h
        name = name.strip("[]")
        return (name in _LOOPBACK_NAMES or name == self.bind_host.lower().strip("[]")
                or name in self.allowed_hosts)


class _Handler(BaseHTTPRequestHandler):
    server: DashboardServer
    server_version = "forge-dashboard"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 15        # seconds a client may leave the connection silent

    def log_message(self, fmt: str, *args: Any) -> None:  # quiet; never print request data to stderr
        log.debug("%s %s", self.address_string(), fmt % args)

    # --------------------------------------------------------------- responses
    def _headers(self, status: int, ctype: str, length: int, csp: str, extra: Optional[Dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        # One request per connection: a body that was not read must never be taken for the next request.
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", csp)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def _json(self, data: Any, status: int = 200) -> None:
        body = json.dumps(_jsonable(data), default=str).encode("utf-8")
        self._headers(status, "application/json; charset=utf-8", len(body), "default-src 'none'; frame-ancestors 'none'")
        if self.command != "HEAD":
            self.wfile.write(body)

    def _error(self, status: int, code: str, message: str) -> None:
        self._json({"error": {"code": code, "message": message}}, status)

    def _forge_error(self, exc: ForgeError) -> None:
        self._json({"error": {"code": exc.code, "message": exc.message}}, _STATUS.get(exc.code, 500))

    # ----------------------------------------------------------------- routing
    def _guard(self) -> bool:
        if not self.server.host_allowed(self.headers.get("Host")):
            self._error(403, "forbidden", "host not allowed")
            return False
        return True

    def do_GET(self) -> None:  # noqa: N802
        if not self._guard():
            return
        raw = self.path
        parts = urlsplit(raw)
        path, q = parts.path, parse_qs(parts.query, keep_blank_values=False)
        try:
            if path in ("/", "/index.html"):
                return self._index()
            m = _ARTIFACT.match(path)
            if m:
                return self._artifact(m.group(1))
            if path.startswith("/artifacts/"):
                return self._error(400, "validation_error", "invalid artifact id")
            if path.startswith("/api/"):
                return self._api_get(path, q)
            self._error(404, "not_found", "no such page")
        except ForgeError as exc:
            self._forge_error(exc)
        except Exception as exc:  # never leak tracebacks
            log.warning("dashboard error on %s: %r", path, exc)
            self._error(500, "internal_error", type(exc).__name__)

    do_HEAD = do_GET

    def do_POST(self) -> None:  # noqa: N802
        if not self._guard():
            return
        path = urlsplit(self.path).path
        raw_len = (self.headers.get("Content-Length") or "0").strip()
        if not raw_len.isdigit() or len(raw_len) > 6:
            self.close_connection = True
            return self._error(400, "validation_error", "invalid Content-Length")
        length = int(raw_len)
        if length > 65536:
            self.close_connection = True
            return self._error(413, "validation_error", "body too large")
        if length:
            self.rfile.read(length)
        origin = self.headers.get("Origin")
        host = self.headers.get("Host", "")
        if origin is not None and origin.rstrip("/") != "http://%s" % host:
            return self._error(403, "forbidden", "cross-origin request rejected")
        site = self.headers.get("Sec-Fetch-Site")
        if site is not None and site not in ("same-origin", "none"):
            return self._error(403, "forbidden", "cross-site request rejected")
        token = self.headers.get("X-Forge-Token", "")
        if not hmac.compare_digest(token.encode("utf-8"), self.server.token.encode("utf-8")):
            return self._error(403, "forbidden", "missing or invalid X-Forge-Token")
        m = _CANCEL.match(path)
        if not m:
            return self._error(404, "not_found", "no such endpoint")
        try:
            self._json(self.server.forge.cancel(m.group(1)))
        except ForgeError as exc:
            self._forge_error(exc)

    def _method_not_allowed(self) -> None:
        self._error(405, "method_not_allowed", "method not allowed")

    do_PUT = do_DELETE = do_PATCH = _method_not_allowed  # noqa: N815

    # ----------------------------------------------------------------- handlers
    def _index(self) -> None:
        nonce = secrets.token_urlsafe(16)
        html = _INDEX_PATH.read_text(encoding="utf-8")
        html = html.replace("__FORGE_NONCE__", nonce).replace("__FORGE_TOKEN__", self.server.token)
        body = html.encode("utf-8")
        csp = ("default-src 'none'; script-src 'nonce-%s'; style-src 'nonce-%s'; img-src 'self'; "
               "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'" % (nonce, nonce))
        self._headers(200, "text/html; charset=utf-8", len(body), csp)
        if self.command != "HEAD":
            self.wfile.write(body)

    def _artifact(self, aid: str) -> None:
        f = self.server.forge
        ref = f.artifact(aid)
        data = f.artifact_bytes(aid)
        mime = (ref.mime or "").split(";")[0].strip().lower()
        if mime not in _SAFE_MIME:
            mime = "text/plain" if _TEXTLIKE.match(mime) else "application/octet-stream"
        ctype = mime + ("; charset=utf-8" if mime.startswith("text/") or mime == "application/json" else "")
        disp = "inline" if mime.startswith("image/") or mime.startswith("text/") else "attachment"
        self._headers(200, ctype, len(data), "default-src 'none'; img-src 'self'; sandbox",
                      {"Content-Disposition": '%s; filename="%s"' % (disp, aid)})
        if self.command != "HEAD":
            self.wfile.write(data)

    def _api_get(self, path: str, q: Dict[str, Any]) -> None:
        f = self.server.forge

        def qs(name: str, default: Any = None) -> Any:
            v = q.get(name)
            return v[0] if v else default

        def qi(name: str, default: int, lo: int = 0, hi: int = _MAX_LIMIT) -> int:
            v = qs(name)
            if v is None:
                return default
            try:
                return max(lo, min(hi, int(v)))
            except ValueError:
                raise ValidationError("query parameter %s must be an integer" % name) from None

        def qf(name: str, default: float) -> float:
            v = qs(name)
            try:
                return float(v) if v is not None else default
            except ValueError:
                raise ValidationError("query parameter %s must be a number" % name) from None

        if path == "/api/health":
            return self._json(f.health())
        if path == "/api/hardware":
            return self._json(f.hardware())
        if path == "/api/resources":
            return self._json({"snapshot": f.resources(), "budget": f.budget()})
        if path == "/api/resources/history":
            return self._json(f.resource_history(since=qf("since", 0.0), limit=qi("limit", 600, 1)))
        if path == "/api/jobs":
            return self._json(f.jobs(state=qs("state"), limit=qi("limit", 100, 1)))
        if path == "/api/runs":
            return self._json([_run_summary(r) for r in f.runs(task_id=qs("task"), limit=qi("limit", 50, 1))])
        if path == "/api/models":
            return self._json(self._models())
        if path == "/api/experiments":
            return self._json(f.experiments(limit=qi("limit", 100, 1)))
        if path == "/api/events":
            kinds = [qs("kind")] if qs("kind") else None
            return self._json(f.events(job_id=qs("job"), run_id=qs("run"), since_id=qi("since", 0, 0, 2**62),
                                       kinds=kinds, limit=qi("limit", 200, 1)))
        for name, rx in _ROUTES_ID.items():
            m = rx.match(path)
            if m:
                oid = m.group(1)
                if name == "jobs":
                    return self._json(f.job(oid))
                if name == "runs":
                    return self._json(f.run(oid))
                return self._json({"experiment": f.experiment(oid), "trials": f.trials(oid)})
        raise NotFound("no such endpoint")

    def _models(self) -> Dict[str, Any]:
        f = self.server.forge
        cfg = f.config.models
        out: Dict[str, Any] = {"provider": cfg.provider, "default_model": cfg.default_model,
                               "ollama_url": cfg.ollama_url if not _has_userinfo(cfg.ollama_url) else "(redacted)",
                               "temperature": cfg.temperature, "max_tokens": cfg.max_tokens,
                               "num_threads": cfg.num_threads, "strategy": f.config.pipeline.strategy,
                               "budget": f.config.pipeline.budget, "error": None, "models": []}
        try:
            out["models"] = f.models()
        except ForgeError as exc:
            out["error"] = "%s: %s" % (exc.code, exc.message)
            try:
                out["models"] = f.store.list_models()  # last known
            except ForgeError:
                pass
        return out


def _has_userinfo(url: str) -> bool:
    return "@" in (urlsplit(url).netloc or "")


def _run_summary(r: Any) -> Dict[str, Any]:
    best = r.best
    return {"id": r.id, "task_id": r.task.id, "prompt": r.task.prompt[:200], "strategy": r.strategy,
            "candidates": len(r.candidates), "best_id": r.best_id,
            "best_reward": best.reward if best else None,
            "components": (best.evaluation.components if best is not None and best.evaluation else {}),
            "screenshot": (best.sandbox.screenshot.id if best is not None and best.sandbox is not None
                           and best.sandbox.screenshot is not None else None),
            "job_id": r.job_id, "started_at": r.started_at, "finished_at": r.finished_at,
            "cancelled": bool(r.config.get("cancelled")), "model": r.config.get("model")}


def make_server(forge: Any, host: str = "127.0.0.1", port: int = 0, *, token: Optional[str] = None,
                allowed_hosts: Optional[Any] = None) -> DashboardServer:
    """Create (bind) but do not start a server. ``port=0`` picks a free port (tests).
    ``allowed_hosts``: extra Host-header names accepted besides loopback and the bound address."""
    return DashboardServer(forge, host, port, token=token, allowed_hosts=allowed_hosts)


def serve(forge: Any, host: Optional[str] = None, port: Optional[int] = None, *, out: Optional[TextIO] = None) -> None:
    """Serve until Ctrl-C. Defaults come from ``forge.config.dashboard`` (127.0.0.1:8765)."""
    host = host or forge.config.dashboard.host
    port = forge.config.dashboard.port if port is None else port
    server = make_server(forge, host, port)
    if out is not None:
        out.write("FORGE dashboard on %s (Ctrl-C to stop)\n" % server.url)
        out.flush()
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def start_in_thread(forge: Any, host: str = "127.0.0.1", port: int = 0) -> Tuple[DashboardServer, threading.Thread]:
    """Helper for tests/embedding: start serving on a daemon thread; call ``server.shutdown()``."""
    server = make_server(forge, host, port)
    th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, name="forge-dashboard",
                          daemon=True)
    th.start()
    return server, th
