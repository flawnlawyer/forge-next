"""Deterministic, model-free provider for tests, demos and offline runs.

Results are always labelled ``provider = self.name`` (default ``"scripted"``) and
``meta["simulated"] = True`` so they can never be mistaken for model output. Token counts are
approximations (``ceil(len(text) / 4)``), labelled as such in ``meta``.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Union

from forge.contracts.errors import ModelError, ValidationError
from forge.contracts.types import GenerationRequest, GenerationResult, ModelInfo

from ._delivery import report_delivery

Responses = Union[None, Sequence[str], Callable[[GenerationRequest], str]]

COLORS = {
    "red": "#ff0000", "green": "#00a000", "blue": "#0000ff", "yellow": "#ffd700",
    "orange": "#ff8c00", "purple": "#800080", "pink": "#ff69b4", "cyan": "#00ffff",
    "magenta": "#ff00ff", "black": "#000000", "white": "#ffffff", "gray": "#808080",
    "grey": "#808080", "brown": "#8b4513", "teal": "#008080", "navy": "#000080",
}
SHAPES = ("checkerboard", "gradient", "stripes", "circle", "square", "rectangle", "triangle",
          "line", "text")
_PALETTE = ["#e6194b", "#3cb44b", "#4363d8", "#f58231", "#911eb4", "#46f0f0", "#f032e6"]


def approx_tokens(text: str) -> int:
    return int(math.ceil(len(text) / 4.0)) if text else 0


def _words(prompt: str) -> List[str]:
    return re.findall(r"[a-z]+", prompt.lower())


def _colors_in(prompt: str) -> List[str]:
    out = []
    for w in _words(prompt):
        if w in COLORS and COLORS[w] not in out:
            out.append(COLORS[w])
    return out


def _shapes_in(prompt: str) -> List[str]:
    words = set(_words(prompt))
    return [s for s in SHAPES if s in words or (s + "s") in words]


def _quoted_text(prompt: str) -> Optional[str]:
    m = re.search(r"[\"']([^\"'\n]{1,40})[\"']", prompt)
    return m.group(1) if m else None


def _js_str(s: str) -> str:
    return "'" + s.replace("\\", "\\\\").replace("'", "\\'").replace("<", "\\x3c") + "'"


def demo_program(prompt: str) -> str:
    """Return a fenced ```javascript block that draws on ``#forge-canvas``.

    Deterministic in ``prompt``: recognised colour and shape words drive the drawing; the
    sha256 of the prompt picks defaults when nothing is recognised.
    """
    digest = hashlib.sha256(prompt.encode("utf-8")).digest()
    colors = _colors_in(prompt)
    shapes = _shapes_in(prompt)
    if not colors:
        colors = [_PALETTE[digest[0] % len(_PALETTE)]]
    if not shapes:
        shapes = [("circle", "square", "triangle")[digest[1] % 3]]
    c1 = colors[0]
    c2 = colors[1] if len(colors) > 1 else ("#ffffff" if c1 != "#ffffff" else "#000000")
    lines = [
        "// FORGE ScriptedProvider demo program (simulated output, NOT produced by a model)",
        "const canvas = document.getElementById('forge-canvas');",
        "const ctx = canvas.getContext('2d');",
        "const W = canvas.width, H = canvas.height;",
        "ctx.fillStyle = '#ffffff';",
        "ctx.fillRect(0, 0, W, H);",
    ]
    for i, shape in enumerate(shapes):
        col = colors[i % len(colors)]
        start = len(lines)
        if shape == "checkerboard":
            lines += ["const N = 8, cw = W / N, ch = H / N;",
                      "for (let y = 0; y < N; y++) {",
                      "  for (let x = 0; x < N; x++) {",
                      "    ctx.fillStyle = (x + y) %% 2 === 0 ? %s : %s;" % (_js_str(c1), _js_str(c2)),
                      "    ctx.fillRect(x * cw, y * ch, cw, ch);",
                      "  }",
                      "}"]
        elif shape == "gradient":
            lines += ["const grad = ctx.createLinearGradient(0, 0, W, 0);",
                      "grad.addColorStop(0, %s);" % _js_str(c1),
                      "grad.addColorStop(1, %s);" % _js_str(c2),
                      "ctx.fillStyle = grad;",
                      "ctx.fillRect(0, 0, W, H);"]
        elif shape == "stripes":
            lines += ["for (let i = 0; i < 8; i++) {",
                      "  ctx.fillStyle = i %% 2 === 0 ? %s : %s;" % (_js_str(c1), _js_str(c2)),
                      "  ctx.fillRect(i * W / 8, 0, W / 8, H);",
                      "}"]
        elif shape == "circle":
            lines += ["ctx.fillStyle = %s;" % _js_str(col),
                      "ctx.beginPath();",
                      "ctx.arc(W / 2, H / 2, Math.min(W, H) * 0.3, 0, Math.PI * 2);",
                      "ctx.fill();"]
        elif shape in ("square", "rectangle"):
            w = "Math.min(W, H) * 0.5" if shape == "square" else "W * 0.6"
            h = "Math.min(W, H) * 0.5" if shape == "square" else "H * 0.35"
            lines += ["ctx.fillStyle = %s;" % _js_str(col),
                      "{ const w = %s, h = %s;" % (w, h),
                      "  ctx.fillRect((W - w) / 2, (H - h) / 2, w, h); }"]
        elif shape == "triangle":
            lines += ["ctx.fillStyle = %s;" % _js_str(col),
                      "ctx.beginPath();",
                      "ctx.moveTo(W / 2, H * 0.2);",
                      "ctx.lineTo(W * 0.8, H * 0.8);",
                      "ctx.lineTo(W * 0.2, H * 0.8);",
                      "ctx.closePath();",
                      "ctx.fill();"]
        elif shape == "line":
            lines += ["ctx.strokeStyle = %s;" % _js_str(col),
                      "ctx.lineWidth = Math.max(4, W / 40);",
                      "ctx.beginPath();",
                      "ctx.moveTo(W * 0.1, H * 0.1);",
                      "ctx.lineTo(W * 0.9, H * 0.9);",
                      "ctx.stroke();"]
        elif shape == "text":
            label = _quoted_text(prompt) or "FORGE"
            lines += ["ctx.fillStyle = %s;" % _js_str(col if col != "#ffffff" else "#000000"),
                      "ctx.font = Math.floor(H / 8) + 'px sans-serif';",
                      "ctx.textAlign = 'center';",
                      "ctx.textBaseline = 'middle';",
                      "ctx.fillText(%s, W / 2, H / 2);" % _js_str(label)]
        # one block per shape: no clashing const declarations when shapes combine
        lines[start:] = ["{ // %s" % shape] + ["  " + ln for ln in lines[start:]] + ["}"]
    body = "\n".join(lines)
    return ("Here is a canvas program (scripted demo output).\n\n```javascript\n%s\n```\n" % body)


class ScriptedProvider:
    """ModelProvider that returns scripted text; thread-safe and deterministic."""

    def __init__(self, responses: Responses = None, *, latency_s: float = 0.0,
                 name: str = "scripted") -> None:
        if responses is not None and not callable(responses):
            responses = list(responses)
            if not responses:
                raise ValidationError("responses list must not be empty")
            if not all(isinstance(r, str) for r in responses):
                raise ValidationError("responses must be strings")
        if latency_s < 0:
            raise ValidationError("latency_s must be >= 0")
        self.name = name
        self.responses = responses
        self.latency_s = float(latency_s)
        self._lock = threading.Lock()
        self._index = 0
        self._loaded: List[str] = []
        self.calls: List[GenerationRequest] = []

    def effective_config(self) -> Dict[str, Any]:
        """A fixed list is handed out in call order, whoever calls: ``next_response`` is where a run starts."""
        out: Dict[str, Any] = {"name": self.name, "latency_s": self.latency_s, "decided_by_server": []}
        if self.responses is None:
            out["responses"] = "demo"
        elif callable(self.responses):
            out.update(responses="callable", callable={"unknown": "the behaviour of a Python callable is not recorded"})
        else:
            text = json.dumps(self.responses).encode("ascii")
            with self._lock:
                out.update(responses="list", count=len(self.responses), sha256=hashlib.sha256(text).hexdigest(),
                           next_response=self._index % len(self.responses))
        return out

    # ---------------------------------------------------------------- protocol
    def health(self) -> Dict[str, Any]:
        return {"ok": True, "provider": self.name, "version": "scripted", "simulated": True}

    def _info(self, model: str) -> ModelInfo:
        return ModelInfo(name=model, provider=self.name, family="scripted",
                         parameter_size="0", quantization="none", size_bytes=0,
                         est_memory_bytes=0, context_length=None,
                         capabilities=["completion", "code"], digest="scripted",
                         loaded=model in self._loaded,
                         details={"simulated": True,
                                  "mode": "demo" if self.responses is None else
                                  ("callable" if callable(self.responses) else "list")})

    def list_models(self) -> List[ModelInfo]:
        with self._lock:
            return [self._info("scripted-demo")]

    def describe(self, model: str) -> ModelInfo:
        with self._lock:
            return self._info(model)

    def _text_for(self, request: GenerationRequest) -> str:
        if self.responses is None:
            return demo_program(request.prompt)
        if callable(self.responses):
            text = self.responses(request)
            if not isinstance(text, str):
                raise ModelError("scripted callable must return str",
                                 details={"type": type(text).__name__})
            return text
        with self._lock:
            text = self.responses[self._index % len(self.responses)]
            self._index += 1
        return text

    def generate(self, request: GenerationRequest,
                 on_token: Optional[Callable[[str], None]] = None) -> GenerationResult:
        t0 = time.perf_counter()
        with self._lock:
            self.calls.append(request)
        report_delivery(request.seed)
        text = self._text_for(request)
        finish = "stop"
        if request.max_tokens and approx_tokens(text) > request.max_tokens:
            text = text[: request.max_tokens * 4]
            finish = "length"
        for stop in request.stop or []:
            if stop and stop in text:
                text = text[: text.index(stop)]
                finish = "stop"
        if self.latency_s:
            time.sleep(self.latency_s)
        if on_token is not None:
            for i in range(0, len(text), 4):
                on_token(text[i:i + 4])
        wall = time.perf_counter() - t0
        c_tok = approx_tokens(text)
        p_tok = approx_tokens(request.system) + approx_tokens(request.prompt)
        return GenerationResult(
            text=text, model=request.model, provider=self.name, prompt_tokens=p_tok,
            completion_tokens=c_tok, total_s=wall, load_s=0.0, prompt_eval_s=0.0, eval_s=wall,
            tokens_per_s=(c_tok / wall) if wall > 0 else None, finish_reason=finish,
            meta={"simulated": True, "token_counts": "approximate: ceil(chars / 4)",
                  "latency_s": self.latency_s})

    def load(self, model: str) -> None:
        with self._lock:
            if model not in self._loaded:
                self._loaded.append(model)

    def unload(self, model: str) -> None:
        with self._lock:
            if model in self._loaded:
                self._loaded.remove(model)

    def loaded_models(self) -> List[str]:
        with self._lock:
            return list(self._loaded)
