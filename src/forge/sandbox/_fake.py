"""Deterministic in-process sandbox for tests and browserless runs. Never executes the code."""
from __future__ import annotations

import hashlib
import threading
from typing import Any, Callable, Dict, List, Optional

from forge.contracts.errors import ValidationError
from forge.contracts.types import CheckResult, SandboxRequest, SandboxResult
from forge.sandbox._png import encode_png


def fake_png(code: str, width: int, height: int) -> bytes:
    """Deterministic two-colour PNG derived from sha256(code): top half colour A, bottom half B."""
    d = hashlib.sha256(code.encode("utf-8", "surrogatepass")).digest()
    a, b = d[0:3], d[3:6]
    if a == b:
        b = bytes((255 - a[0], 255 - a[1], 255 - a[2]))
    top = height // 2
    rgb = a * (width * top) + b * (width * (height - top))
    return encode_png(width, height, rgb)


class FakeSandbox:
    """Implements the Sandbox protocol without a browser.

    ``behaviour(request) -> SandboxResult`` overrides the default (ok=True, every check passes,
    screenshot = :func:`fake_png`). Requests are recorded in ``self.requests``.
    """

    name = "fake"

    def __init__(self, *, artifacts: Any = None,
                 behaviour: Optional[Callable[[SandboxRequest], SandboxResult]] = None) -> None:
        self.artifacts = artifacts
        self.behaviour = behaviour
        self.requests: List[SandboxRequest] = []
        self.closed = False
        self._lock = threading.Lock()

    def effective_config(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"name": self.name, "behaviour": "default"}
        if self.behaviour is not None:
            out["behaviour"] = {"unknown": "a custom Python callable"}
        return out

    def available(self) -> bool:
        return True

    def execute(self, request: SandboxRequest) -> SandboxResult:
        with self._lock:
            self.requests.append(request)
        if self.behaviour is not None:
            return self.behaviour(request)
        if not isinstance(request.code, str):
            return SandboxResult(ok=False, error=ValidationError("code must be a string").to_dict())
        w = max(1, min(int(request.width), 4096))
        h = max(1, min(int(request.height), 4096))
        result = SandboxResult(
            ok=True, duration_s=0.0,
            checks=[CheckResult(expression=c, passed=True, value=True) for c in request.checks],
            dom_stats={"element_count": 5, "canvas_count": 1, "fake": True})
        if request.capture_screenshot and self.artifacts is not None:
            result.screenshot = self.artifacts.put_bytes(
                fake_png(request.code, w, h), kind="screenshot", mime="image/png",
                meta={"width": w, "height": h, "seed": int(request.seed), "sandbox": self.name})
        return result

    def close(self) -> None:
        self.closed = True
