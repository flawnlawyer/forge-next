"""Ollama model provider (standard library HTTP only).

Talks to a local Ollama server (default ``http://127.0.0.1:11434``). Offline-core policy:
non-loopback hosts are refused unless ``allow_remote=True``. Proxies from the environment are
ignored (a localhost call must never leave the machine through a proxy).

This module never pulls, creates or deletes models. When a model is missing the raised
:class:`ModelUnavailable` carries a hint telling the operator which command to run.

Prompts and responses are never logged above DEBUG, and even at DEBUG only their lengths.
"""
from __future__ import annotations

import base64
import ipaddress
import json
import logging
import os
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional

from forge.contracts.errors import (ConfigError, ModelError, ModelTimeout, ModelUnavailable,
                                    ValidationError)
from forge.contracts.types import GenerationRequest, GenerationResult, ModelInfo

from ._delivery import FAILED, RECEIVED, SENDING, SENT, report_delivery
from .catalog import estimate_memory, infer_capabilities

log = logging.getLogger("forge.models.ollama")

MAX_IMAGE_BYTES = 10 * 1024 * 1024
DEFAULT_CONTEXT_TOKENS = 4096      # Ollama's default num_ctx; used only for memory estimates
_NS = 1e-9

_START_HINT = "is Ollama running? start it with `ollama serve` (or the Ollama app)"


def _pull_hint(model: str) -> str:
    return ("model %r is not installed; ask the machine owner to run `ollama pull %s` "
            "(FORGE never pulls models itself)" % (model, model))


def _is_loopback(host: str) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _ns_to_s(v: Any) -> Optional[float]:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v) * _NS
    return None


# Sampling and context options of /api/generate that change the output.
_SERVER_OPTIONS = ("num_ctx", "num_batch", "num_gpu", "num_keep", "num_thread", "top_k", "top_p", "min_p", "typical_p",
                   "repeat_last_n", "repeat_penalty", "presence_penalty", "frequency_penalty", "stop")


_CPU_ONLY = {"num_gpu": 0}               # num_gpu is the number of model layers on the GPU, not of GPUs
_PS_TIMEOUT_S = 5.0


def _model_file_parameters(text: str) -> Dict[str, Any]:
    """Parse ``parameters`` of /api/show: one ``name   value`` per line, strings quoted, ``stop`` repeated."""
    out: Dict[str, Any] = {}
    for line in text.splitlines():
        name, _, raw = line.strip().partition(" ")
        if not name:
            continue
        try:
            value = json.loads(raw.strip())
        except ValueError:
            value = raw.strip().strip('"')
        if name == "stop":
            out.setdefault("stop", []).append(value)
        else:
            out[name] = value
    return out


def _keep_alive(seconds: Optional[float]) -> Any:
    """Ollama accepts a number of seconds (0 unloads, negative keeps forever)."""
    if seconds is None:
        return None
    s = float(seconds)
    return int(s) if s.is_integer() else s


def _encode_image(path: str) -> str:
    if not isinstance(path, str) or not path:
        raise ValidationError("image must be a file path", details={"image": repr(path)[:200]})
    if not os.path.isfile(path):
        raise ValidationError("image file not found (artifact ids must be resolved to paths by "
                              "the caller)", details={"image": path})
    size = os.path.getsize(path)
    if size > MAX_IMAGE_BYTES:
        raise ValidationError("image too large", details={"image": path, "size": size,
                                                           "max_bytes": MAX_IMAGE_BYTES})
    with open(path, "rb") as fh:
        data = fh.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:   # file grew between stat and read
        raise ValidationError("image too large", details={"image": path,
                                                           "max_bytes": MAX_IMAGE_BYTES})
    return base64.b64encode(data).decode("ascii")


def _redact_url(url: str) -> str:
    """Strip userinfo (user:password@) so credentials never reach errors, health or repr."""
    try:
        parts = urllib.parse.urlsplit(url or "")
    except ValueError:
        return "<invalid url>"
    if parts.username is None and parts.password is None:
        return url
    host = parts.hostname or ""
    if parts.port:
        host = "%s:%d" % (host, parts.port)
    return urllib.parse.urlunsplit((parts.scheme, "***@" + host, parts.path, parts.query, parts.fragment))


def _delivery_state(cause: Optional[BaseException]) -> str:
    """How far a failed request got. urllib wraps errors in URLError only until the request is fully written."""
    if isinstance(cause, urllib.error.HTTPError):       # a subclass of URLError: the server answered
        return RECEIVED
    return FAILED if isinstance(cause, urllib.error.URLError) else SENT


class OllamaProvider:
    """:class:`forge.contracts.protocols.ModelProvider` backed by the Ollama REST API."""

    name = "ollama"

    def __init__(self, base_url: str = "http://127.0.0.1:11434", *, timeout_s: float = 300.0,
                 keep_alive_s: float = 300.0, allow_remote: bool = False, cpu_only: bool = False) -> None:
        parsed = urllib.parse.urlsplit(base_url or "")
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ConfigError("invalid Ollama URL", details={"url": _redact_url(base_url)})
        if not allow_remote and not _is_loopback(parsed.hostname):
            raise ConfigError("refusing non-loopback Ollama host (offline-core policy); "
                              "pass allow_remote=True to override",
                              details={"url": _redact_url(base_url), "host": parsed.hostname})
        if timeout_s <= 0:
            raise ConfigError("timeout_s must be > 0", details={"timeout_s": timeout_s})
        self.base_url = base_url.rstrip("/")
        self.display_url = _redact_url(self.base_url)
        self.timeout_s = float(timeout_s)
        self.keep_alive_s = keep_alive_s
        self.allow_remote = allow_remote
        self.cpu_only = bool(cpu_only)             # zero GPU layers in every request that loads or uses a model
        self.unload_wait_s = 10.0
        # Explicitly no proxies: environment HTTP(S)_PROXY must not intercept local traffic.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def effective_config(self) -> Dict[str, Any]:
        """``decided_by_server``: options that a request leaves out unless they are set. The model file or the
        Ollama server then chooses, and only the model file's choice is reported (``describe()``).
        ``fixed_options`` are sent with every request; the key is there only if there are any."""
        out = {"name": self.name, "endpoint": self.display_url, "timeout_s": self.timeout_s,
               "keep_alive_s": self.keep_alive_s, "decided_by_server": list(_SERVER_OPTIONS)}
        if self.cpu_only:
            out["fixed_options"] = dict(_CPU_ONLY)
        return out

    # ------------------------------------------------------------------ http
    def _open(self, path: str, payload: Optional[Dict[str, Any]], timeout: float,
              model: str = ""):
        url = self.base_url + path
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method="POST" if data is not None else "GET")
        try:
            return self._opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            raise self._http_error(exc, path, model) from exc
        except urllib.error.URLError as exc:
            raise self._url_error(exc.reason, path) from exc
        except (socket.timeout, TimeoutError) as exc:
            raise ModelTimeout("Ollama request timed out", details={"path": path,
                                                                    "timeout_s": timeout}) from exc
        except (ConnectionError, OSError) as exc:
            raise self._url_error(exc, path) from exc

    def _url_error(self, reason: Any, path: str) -> Exception:
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return ModelTimeout("Ollama request timed out", details={"path": path})
        kind = type(reason).__name__
        return ModelUnavailable("cannot reach Ollama at %s (%s)" % (self.display_url, kind),
                                details={"url": self.display_url, "path": path, "reason": str(reason),
                                         "hint": _START_HINT})

    def _http_error(self, exc: urllib.error.HTTPError, path: str, model: str) -> Exception:
        msg = ""
        try:
            body = exc.read(64 * 1024).decode("utf-8", "replace")
            try:
                msg = str(json.loads(body).get("error", ""))
            except (ValueError, AttributeError):
                msg = body[:500]
        except Exception:  # pragma: no cover - broken socket while reading error body
            pass
        details = {"status": exc.code, "path": path, "error": msg}
        if exc.code == 404 or "not found" in msg.lower():
            details["hint"] = _pull_hint(model or "<model>")
            details["model"] = model
            return ModelUnavailable("Ollama model not found: %s" % (model or msg), details=details)
        if exc.code in (408, 504):
            return ModelTimeout("Ollama reported a timeout (HTTP %d)" % exc.code, details=details)
        if exc.code == 503:
            return ModelUnavailable("Ollama busy/unavailable (HTTP 503)", details=details)
        return ModelError("Ollama HTTP %d: %s" % (exc.code, msg[:200]), details=details)

    def _json(self, path: str, payload: Optional[Dict[str, Any]] = None, *,
              timeout: Optional[float] = None, model: str = "") -> Dict[str, Any]:
        t = timeout or self.timeout_s
        resp = self._open(path, payload, t, model)
        try:
            raw = resp.read()
        except (socket.timeout, TimeoutError) as exc:
            raise ModelTimeout("Ollama response timed out", details={"path": path}) from exc
        finally:
            resp.close()
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ModelError("malformed JSON from Ollama", details={"path": path,
                                                                    "bytes": len(raw)}) from exc
        if not isinstance(data, dict):
            raise ModelError("unexpected JSON shape from Ollama", details={"path": path})
        if data.get("error"):
            self._raise_body_error(str(data["error"]), path, model)
        return data

    def _raise_body_error(self, msg: str, path: str, model: str) -> None:
        details = {"path": path, "error": msg}
        if "not found" in msg.lower():
            details["hint"] = _pull_hint(model or "<model>")
            raise ModelUnavailable("Ollama model not found: %s" % (model or msg), details=details)
        raise ModelError("Ollama error: %s" % msg[:200], details=details)

    # --------------------------------------------------------------- protocol
    def health(self) -> Dict[str, Any]:
        t0 = time.perf_counter()
        try:
            data = self._json("/api/version", timeout=min(self.timeout_s, 10.0))
        except ModelError as exc:
            return {"ok": False, "provider": self.name, "url": self.display_url,
                    "error": exc.message, "code": exc.code, "hint": exc.details.get("hint", "")}
        return {"ok": True, "provider": self.name, "url": self.display_url,
                "version": data.get("version", ""),
                "latency_s": round(time.perf_counter() - t0, 6)}

    def version(self) -> str:
        return str(self._json("/api/version").get("version", ""))

    def list_models(self) -> List[ModelInfo]:
        data = self._json("/api/tags")
        loaded = set()
        try:
            loaded = set(self.loaded_models())
        except ModelError:
            pass
        out = []
        for m in data.get("models") or []:
            if not isinstance(m, dict):
                continue
            info = self._info_from_tag(m)
            info.loaded = info.name in loaded
            out.append(info)
        return out

    def _info_from_tag(self, m: Dict[str, Any]) -> ModelInfo:
        d = m.get("details") or {}
        name = str(m.get("name") or m.get("model") or "")
        families = [str(f) for f in (d.get("families") or []) if f]
        info = ModelInfo(
            name=name, provider=self.name, family=str(d.get("family") or ""),
            parameter_size=str(d.get("parameter_size") or ""),
            quantization=str(d.get("quantization_level") or ""),
            size_bytes=m.get("size") if isinstance(m.get("size"), int) else None,
            digest=str(m.get("digest") or ""),
            details={"format": d.get("format", ""), "families": families,
                     "modified_at": m.get("modified_at", "")})
        info.capabilities = infer_capabilities(name, info.family, families, None)
        info.est_memory_bytes = estimate_memory(info, DEFAULT_CONTEXT_TOKENS)
        return info

    def describe(self, model: str) -> ModelInfo:
        data = self._json("/api/show", {"model": model}, model=model)
        d = data.get("details") or {}
        mi = data.get("model_info") or {}
        families = [str(f) for f in (d.get("families") or []) if f]
        info = ModelInfo(name=model, provider=self.name, family=str(d.get("family") or ""),
                         parameter_size=str(d.get("parameter_size") or ""),
                         quantization=str(d.get("quantization_level") or ""),
                         details={"format": d.get("format", ""), "families": families,
                                  "modified_at": data.get("modified_at", "")})
        if isinstance(data.get("parameters"), str) or "parameters" not in data:
            info.details["parameters"] = _model_file_parameters(data.get("parameters") or "")
        arch = mi.get("general.architecture") if isinstance(mi, dict) else None
        if isinstance(mi, dict):
            for key, value in mi.items():
                if key.endswith(".context_length") and isinstance(value, int):
                    info.context_length = value
            if isinstance(mi.get("general.parameter_count"), int):
                info.details["parameter_count"] = mi["general.parameter_count"]
            if arch:
                info.details["architecture"] = arch
                for k in ("block_count", "attention.head_count", "attention.head_count_kv",
                          "embedding_length", "attention.key_length"):
                    v = mi.get("%s.%s" % (arch, k))
                    if isinstance(v, int):
                        info.details[k.replace("attention.", "")] = v
        caps = data.get("capabilities")
        has_projector = bool(data.get("projector_info"))
        info.capabilities = infer_capabilities(model, info.family, families,
                                               caps if isinstance(caps, list) else None,
                                               has_projector=has_projector)
        # size/digest come from /api/tags; loaded state from /api/ps (best effort).
        try:
            for m in self._json("/api/tags").get("models") or []:
                if isinstance(m, dict) and model in (m.get("name"), m.get("model")):
                    if isinstance(m.get("size"), int):
                        info.size_bytes = m["size"]
                    info.digest = str(m.get("digest") or "")
                    break
        except ModelError:
            pass
        try:
            info.loaded = model in self.loaded_models()
        except ModelError:
            pass
        info.est_memory_bytes = estimate_memory(info, DEFAULT_CONTEXT_TOKENS)
        return info

    def build_payload(self, request: GenerationRequest, *, stream: bool = True) -> Dict[str, Any]:
        """The /api/generate body for ``request`` (public for inspection and tests)."""
        options: Dict[str, Any] = {"num_predict": int(request.max_tokens),
                                   "temperature": float(request.temperature)}
        if request.top_p is not None:
            options["top_p"] = float(request.top_p)
        if request.seed is not None:
            options["seed"] = int(request.seed)
        if request.stop:
            options["stop"] = list(request.stop)
        if request.num_threads:
            options["num_thread"] = int(request.num_threads)
        if self.cpu_only:
            options.update(_CPU_ONLY)
        options.update(request.options or {})
        payload: Dict[str, Any] = {"model": request.model, "prompt": request.prompt,
                                   "stream": stream, "options": options}
        if request.system:
            payload["system"] = request.system
        ka = request.keep_alive_s if request.keep_alive_s is not None else self.keep_alive_s
        if ka is not None:
            payload["keep_alive"] = _keep_alive(ka)
        if request.images:
            payload["images"] = [_encode_image(p) for p in request.images]
        return payload

    def generate(self, request: GenerationRequest,
                 on_token: Optional[Callable[[str], None]] = None) -> GenerationResult:
        payload = self.build_payload(request, stream=True)
        timeout = min(self.timeout_s, float(request.timeout_s or self.timeout_s))
        log.debug("generate model=%s prompt_chars=%d system_chars=%d images=%d",
                  request.model, len(request.prompt), len(request.system), len(request.images))
        t0 = time.perf_counter()
        deadline = t0 + timeout
        delivery = report_delivery(payload["options"].get("seed"), SENDING)     # from the body, not from the request
        try:
            resp = self._open("/api/generate", payload, timeout, request.model)
        except (ModelError, ModelTimeout, ModelUnavailable) as exc:
            delivery.update(_delivery_state(exc.__cause__))
            raise
        delivery.update(RECEIVED)
        parts: List[str] = []
        final: Optional[Dict[str, Any]] = None
        first_token_s: Optional[float] = None
        try:
            while True:
                if time.perf_counter() > deadline:
                    raise ModelTimeout("generation exceeded timeout",
                                       details={"timeout_s": timeout, "model": request.model,
                                                "partial_chars": sum(map(len, parts))})
                try:
                    line = resp.readline()
                except (socket.timeout, TimeoutError) as exc:
                    raise ModelTimeout("Ollama stopped sending tokens (socket timeout)",
                                       details={"timeout_s": timeout, "model": request.model,
                                                "partial_chars": sum(map(len, parts))}) from exc
                except (ConnectionError, OSError) as exc:
                    raise ModelError("connection to Ollama lost during generation",
                                     details={"model": request.model,
                                              "reason": type(exc).__name__}) from exc
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    chunk = json.loads(line.decode("utf-8"))
                except (ValueError, UnicodeDecodeError) as exc:
                    raise ModelError("malformed JSON in Ollama stream",
                                     details={"model": request.model,
                                              "line_bytes": len(line)}) from exc
                if not isinstance(chunk, dict):
                    raise ModelError("unexpected stream chunk", details={"model": request.model})
                if chunk.get("error"):
                    self._raise_body_error(str(chunk["error"]), "/api/generate", request.model)
                piece = chunk.get("response") or ""
                if piece:
                    if first_token_s is None:
                        first_token_s = time.perf_counter() - t0
                    parts.append(piece)
                    if on_token is not None:
                        on_token(piece)
                if chunk.get("done"):
                    final = chunk
                    break
        finally:
            resp.close()
        wall = time.perf_counter() - t0
        if final is None:
            raise ModelError("Ollama stream ended before completion",
                             details={"model": request.model, "partial_chars": sum(map(len, parts))})
        text = "".join(parts)
        log.debug("generate done model=%s response_chars=%d wall_s=%.3f",
                  request.model, len(text), wall)
        return self._result(request.model, text, final, wall, first_token_s)

    def _result(self, model: str, text: str, final: Dict[str, Any], wall: float,
                first_token_s: Optional[float]) -> GenerationResult:
        load_s = _ns_to_s(final.get("load_duration"))
        prompt_eval_s = _ns_to_s(final.get("prompt_eval_duration"))
        eval_s = _ns_to_s(final.get("eval_duration"))
        total_s = _ns_to_s(final.get("total_duration"))
        p_tok = final.get("prompt_eval_count")
        c_tok = final.get("eval_count")
        p_tok = p_tok if isinstance(p_tok, int) else None
        c_tok = c_tok if isinstance(c_tok, int) else None
        tps = (c_tok / eval_s) if (c_tok and eval_s) else None
        ptps = (p_tok / prompt_eval_s) if (p_tok and prompt_eval_s) else None
        meta = {"wall_s": wall, "time_to_first_token_s": first_token_s,
                "prompt_tokens_per_s": ptps, "server_total_s": total_s,
                "created_at": final.get("created_at", ""), "simulated": False}
        return GenerationResult(text=text, model=str(final.get("model") or model),
                                provider=self.name, prompt_tokens=p_tok, completion_tokens=c_tok,
                                total_s=total_s if total_s is not None else wall, load_s=load_s,
                                prompt_eval_s=prompt_eval_s, eval_s=eval_s, tokens_per_s=tps,
                                finish_reason=str(final.get("done_reason") or "stop"), meta=meta)

    def load(self, model: str, keep_alive_s: Optional[float] = None) -> None:
        ka = keep_alive_s if keep_alive_s is not None else self.keep_alive_s
        payload: Dict[str, Any] = {"model": model, "prompt": "", "stream": False}
        if self.cpu_only:                          # else the first real request would reload the model
            payload["options"] = dict(_CPU_ONLY)
        if ka is not None:
            payload["keep_alive"] = _keep_alive(ka)
        self._json("/api/generate", payload, model=model)

    def unload(self, model: str, wait_s: Optional[float] = None) -> None:
        """Request unload (keep_alive 0) and wait up to ``wait_s`` (default
        ``self.unload_wait_s``) until the model leaves /api/ps.

        Measured on Ollama 0.13.3: the request returns before the runner has exited, so
        /api/ps still lists the model briefly. Waiting makes "unloaded" mean memory freed
        (as far as Ollama reports), which ModelManager/admission rely on.
        """
        self._json("/api/generate", {"model": model, "prompt": "", "stream": False,
                                     "keep_alive": 0}, model=model)
        wait = self.unload_wait_s if wait_s is None else float(wait_s)
        deadline = time.perf_counter() + max(0.0, wait)
        while True:
            try:
                still = model in self.loaded_models()
            except ModelError:
                return
            if not still:
                return
            if time.perf_counter() >= deadline:
                log.warning("model %s still listed in /api/ps %.1fs after unload", model, wait)
                return
            time.sleep(0.1)

    def loaded_models(self) -> List[str]:
        data = self._json("/api/ps")
        return [str(m.get("name") or m.get("model")) for m in data.get("models") or []
                if isinstance(m, dict) and (m.get("name") or m.get("model"))]

    def running(self) -> List[Dict[str, Any]]:
        """Raw /api/ps rows (size, size_vram, expires_at, context_length) for telemetry."""
        return [m for m in self._json("/api/ps").get("models") or [] if isinstance(m, dict)]

    def model_memory(self, model: str) -> Dict[str, Any]:
        """Memory of a loaded model, as Ollama reports it now: ``gpu_bytes`` and ``total_bytes``.

        A value that is not reported is None with a ``reason``, never 0. Does not raise."""
        try:
            rows = self._json("/api/ps", timeout=min(self.timeout_s, _PS_TIMEOUT_S)).get("models")
        except ModelError as exc:
            return {"gpu_bytes": None, "total_bytes": None, "reason": "/api/ps failed: %s" % exc.code}
        names = {model, model + ":latest"}
        row = next((m for m in (rows if isinstance(rows, list) else [])
                    if isinstance(m, dict) and names & {m.get("name"), m.get("model")}), None)
        if row is None:
            return {"gpu_bytes": None, "total_bytes": None, "reason": "the model was not listed as loaded"}
        gpu, total = (v if type(v) is int and v >= 0 else None for v in (row.get("size_vram"), row.get("size")))
        out: Dict[str, Any] = {"gpu_bytes": gpu, "total_bytes": total}
        if gpu is None:
            out["reason"] = "the server did not report size_vram"
        return out

    def __repr__(self) -> str:
        return "OllamaProvider(%r)" % self.display_url
