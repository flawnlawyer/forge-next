"""In-test fake Ollama HTTP server (http.server on port 0, threaded)."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional

import pytest

TAGS = {"models": [
    {"name": "qwen2.5-coder:1.5b", "model": "qwen2.5-coder:1.5b", "size": 986061892,
     "digest": "abc123", "modified_at": "2026-01-01T00:00:00Z",
     "details": {"format": "gguf", "family": "qwen2", "families": ["qwen2"],
                 "parameter_size": "1.5B", "quantization_level": "Q4_K_M"}},
    {"name": "llava:latest", "model": "llava:latest", "size": 4733363377, "digest": "def456",
     "details": {"format": "gguf", "family": "llama", "families": ["llama", "clip"],
                 "parameter_size": "7B", "quantization_level": "Q4_0"}},
]}

SHOW = {
    "qwen2.5-coder:1.5b": {
        "capabilities": ["completion", "insert"],
        "details": {"format": "gguf", "family": "qwen2", "families": ["qwen2"],
                    "parameter_size": "1.5B", "quantization_level": "Q4_K_M"},
        "model_info": {"general.architecture": "qwen2", "general.parameter_count": 1543714304,
                       "qwen2.context_length": 32768, "qwen2.block_count": 28,
                       "qwen2.attention.head_count": 12, "qwen2.attention.head_count_kv": 2,
                       "qwen2.embedding_length": 1536},
    },
    "llava:latest": {
        "capabilities": ["completion", "vision"],
        "details": {"family": "llama", "families": ["llama", "clip"], "parameter_size": "7B",
                    "quantization_level": "Q4_0"},
        "model_info": {"general.architecture": "llama", "llama.context_length": 32768},
        "projector_info": {"clip.has_vision_encoder": True},
    },
}

FINAL = {"done": True, "done_reason": "stop", "total_duration": 2_000_000_000,
         "load_duration": 500_000_000, "prompt_eval_count": 20,
         "prompt_eval_duration": 250_000_000, "eval_count": 30, "eval_duration": 1_000_000_000,
         "created_at": "2026-01-01T00:00:00Z"}


class FakeOllama:
    def __init__(self) -> None:
        self.requests: List[Dict[str, Any]] = []
        self.ps: List[Dict[str, Any]] = []
        self.tokens = ["Hello", ", ", "world", "!"]
        self.final = dict(FINAL)
        # path -> callable(handler, body) overriding default behaviour
        self.overrides: Dict[str, Callable[[Any, Dict[str, Any]], None]] = {}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # silence
                pass

            def _send(self, status: int, obj: Any, raw: Optional[bytes] = None) -> None:
                data = raw if raw is not None else json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _body(self) -> Dict[str, Any]:
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n) or b"{}") if n else {}

            def _handle(self) -> None:
                body = self._body()
                fake.requests.append({"path": self.path, "method": self.command, "body": body})
                try:
                    if self.path in fake.overrides:
                        return fake.overrides[self.path](self, body)
                    return fake.route(self, body)
                except (ConnectionError, OSError):
                    pass

            do_GET = _handle
            do_POST = _handle

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        self.thread.start()

    def route(self, h, body: Dict[str, Any]) -> None:
        if h.path == "/api/version":
            return h._send(200, {"version": "0.13.3"})
        if h.path == "/api/tags":
            return h._send(200, TAGS)
        if h.path == "/api/ps":
            return h._send(200, {"models": self.ps})
        if h.path == "/api/show":
            m = body.get("model")
            if m not in SHOW:
                return h._send(404, {"error": "model '%s' not found" % m})
            return h._send(200, SHOW[m])
        if h.path == "/api/generate":
            m = body.get("model")
            if m not in SHOW:
                return h._send(404, {"error": "model '%s' not found" % m})
            if body.get("stream") is False:  # load / unload
                if body.get("keep_alive") == 0:
                    self.ps = [p for p in self.ps if p["name"] != m]
                    reason = "unload"
                else:
                    if not any(p["name"] == m for p in self.ps):
                        self.ps.append({"name": m, "model": m, "size": 1})
                    reason = "load"
                return h._send(200, {"model": m, "response": "", "done": True,
                                     "done_reason": reason})
            return self.stream(h, m)
        h._send(404, {"error": "no route"})

    def stream(self, h, model: str, tokens=None, final=None, delay_s: float = 0.0) -> None:
        h.send_response(200)
        h.send_header("Content-Type", "application/x-ndjson")
        h.end_headers()
        for tok in (self.tokens if tokens is None else tokens):
            h.wfile.write((json.dumps({"model": model, "response": tok, "done": False})
                           + "\n").encode())
            h.wfile.flush()
            if delay_s:
                time.sleep(delay_s)
        fin = dict(self.final if final is None else final)
        fin.setdefault("model", model)
        fin.setdefault("response", "")
        h.wfile.write((json.dumps(fin) + "\n").encode())
        h.wfile.flush()

    def last(self, path: str) -> Dict[str, Any]:
        return [r for r in self.requests if r["path"] == path][-1]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake_ollama():
    srv = FakeOllama()
    try:
        yield srv
    finally:
        srv.close()
