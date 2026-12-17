import base64
import socket
import time

import pytest

from forge.contracts.errors import (ConfigError, ModelError, ModelTimeout, ModelUnavailable,
                                    ValidationError)
from forge.contracts.protocols import ModelProvider
from forge.contracts.types import GenerationRequest
from forge.models import OllamaProvider
from forge.models.ollama import MAX_IMAGE_BYTES


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_is_model_provider(fake_ollama):
    assert isinstance(OllamaProvider(fake_ollama.url), ModelProvider)


def test_health_ok(fake_ollama):
    h = OllamaProvider(fake_ollama.url).health()
    assert h["ok"] is True and h["version"] == "0.13.3" and h["provider"] == "ollama"


def test_health_down_never_raises():
    h = OllamaProvider("http://127.0.0.1:%d" % _free_port(), timeout_s=3).health()
    assert h["ok"] is False and h["code"] == "model_unavailable"
    assert "ollama serve" in h["hint"]


def test_list_models_parses_tags_and_ps(fake_ollama):
    fake_ollama.ps = [{"name": "llava:latest", "model": "llava:latest"}]
    models = {m.name: m for m in OllamaProvider(fake_ollama.url).list_models()}
    q = models["qwen2.5-coder:1.5b"]
    assert q.provider == "ollama" and q.family == "qwen2" and q.parameter_size == "1.5B"
    assert q.quantization == "Q4_K_M" and q.size_bytes == 986061892 and q.digest == "abc123"
    assert "code" in q.capabilities and "completion" in q.capabilities
    assert q.est_memory_bytes and q.est_memory_bytes > q.size_bytes
    assert q.loaded is False
    v = models["llava:latest"]
    assert v.loaded is True and "vision" in v.capabilities and "code" not in v.capabilities


def test_describe_show(fake_ollama):
    info = OllamaProvider(fake_ollama.url).describe("qwen2.5-coder:1.5b")
    assert info.context_length == 32768
    assert info.capabilities == ["completion", "insert", "code"]
    assert info.size_bytes == 986061892 and info.digest == "abc123"
    assert info.details["block_count"] == 28 and info.details["head_count_kv"] == 2
    assert info.details["parameter_count"] == 1543714304
    llava = OllamaProvider(fake_ollama.url).describe("llava:latest")
    assert "vision" in llava.capabilities


def test_describe_missing_model_hint(fake_ollama):
    with pytest.raises(ModelUnavailable) as ei:
        OllamaProvider(fake_ollama.url).describe("nope:1b")
    assert "ollama pull nope:1b" in ei.value.details["hint"]
    assert ei.value.retryable


def test_loaded_models(fake_ollama):
    fake_ollama.ps = [{"name": "a:1"}, {"model": "b:2"}, {"bogus": 1}]
    assert OllamaProvider(fake_ollama.url).loaded_models() == ["a:1", "b:2"]


def test_generate_streams_tokens_and_timing(fake_ollama):
    p = OllamaProvider(fake_ollama.url)
    seen = []
    res = p.generate(GenerationRequest(model="qwen2.5-coder:1.5b", prompt="hi"), on_token=seen.append)
    assert seen == ["Hello", ", ", "world", "!"]
    assert res.text == "Hello, world!" and res.provider == "ollama"
    assert res.model == "qwen2.5-coder:1.5b"
    assert res.total_s == pytest.approx(2.0) and res.load_s == pytest.approx(0.5)
    assert res.prompt_eval_s == pytest.approx(0.25) and res.eval_s == pytest.approx(1.0)
    assert res.prompt_tokens == 20 and res.completion_tokens == 30
    assert res.tokens_per_s == pytest.approx(30.0)
    assert res.meta["prompt_tokens_per_s"] == pytest.approx(80.0)
    assert res.finish_reason == "stop" and res.meta["simulated"] is False
    assert res.meta["time_to_first_token_s"] is not None


def test_generate_finish_reason_length(fake_ollama):
    fake_ollama.final["done_reason"] = "length"
    res = OllamaProvider(fake_ollama.url).generate(
        GenerationRequest(model="qwen2.5-coder:1.5b", prompt="x"))
    assert res.finish_reason == "length"


def test_generate_missing_timings_tolerated(fake_ollama):
    fake_ollama.final = {"done": True}
    res = OllamaProvider(fake_ollama.url).generate(
        GenerationRequest(model="qwen2.5-coder:1.5b", prompt="x"))
    assert res.tokens_per_s is None and res.load_s is None and res.total_s > 0


def test_options_mapping(fake_ollama):
    p = OllamaProvider(fake_ollama.url, keep_alive_s=120)
    p.generate(GenerationRequest(model="qwen2.5-coder:1.5b", prompt="p", system="sys",
                                 temperature=0.7, top_p=0.9, seed=42, max_tokens=33,
                                 stop=["```\n"], num_threads=3,
                                 options={"num_ctx": 2048, "temperature": 0.1}))
    body = fake_ollama.last("/api/generate")["body"]
    assert body["stream"] is True and body["system"] == "sys" and body["prompt"] == "p"
    assert body["keep_alive"] == 120
    o = body["options"]
    assert o == {"num_predict": 33, "temperature": 0.1, "top_p": 0.9, "seed": 42,
                 "stop": ["```\n"], "num_thread": 3, "num_ctx": 2048}


def test_options_minimal_and_request_keep_alive(fake_ollama):
    p = OllamaProvider(fake_ollama.url)
    p.generate(GenerationRequest(model="qwen2.5-coder:1.5b", prompt="p", keep_alive_s=0.5))
    body = fake_ollama.last("/api/generate")["body"]
    assert set(body["options"]) == {"num_predict", "temperature"}
    assert "system" not in body and "images" not in body and body["keep_alive"] == 0.5


def test_load_unload(fake_ollama):
    p = OllamaProvider(fake_ollama.url, keep_alive_s=60)
    p.load("qwen2.5-coder:1.5b")
    assert fake_ollama.last("/api/generate")["body"]["keep_alive"] == 60
    assert p.loaded_models() == ["qwen2.5-coder:1.5b"]
    p.unload("qwen2.5-coder:1.5b")
    assert fake_ollama.last("/api/generate")["body"]["keep_alive"] == 0
    assert p.loaded_models() == []


def test_generate_missing_model_404(fake_ollama):
    with pytest.raises(ModelUnavailable) as ei:
        OllamaProvider(fake_ollama.url).generate(GenerationRequest(model="ghost:7b", prompt="x"))
    assert "ollama pull ghost:7b" in ei.value.details["hint"]
    assert ei.value.details["status"] == 404


def test_connection_refused():
    p = OllamaProvider("http://127.0.0.1:%d" % _free_port(), timeout_s=5)
    with pytest.raises(ModelUnavailable) as ei:
        p.list_models()
    assert "ollama serve" in ei.value.details["hint"]


def test_dns_failure_maps_to_unavailable():
    p = OllamaProvider("http://forge-no-such-host.invalid:11434", timeout_s=5, allow_remote=True)
    with pytest.raises(ModelUnavailable):
        p.loaded_models()


def test_timeout_slow_headers(fake_ollama):
    fake_ollama.overrides["/api/tags"] = lambda h, b: (time.sleep(1.0), h._send(200, {}))
    p = OllamaProvider(fake_ollama.url, timeout_s=0.2)
    t0 = time.perf_counter()
    with pytest.raises(ModelTimeout):
        p.list_models()
    assert time.perf_counter() - t0 < 0.9


def test_timeout_mid_stream(fake_ollama):
    fake_ollama.overrides["/api/generate"] = lambda h, b: fake_ollama.stream(
        h, b["model"], tokens=["a", "b", "c"], delay_s=0.6)
    p = OllamaProvider(fake_ollama.url)
    seen = []
    with pytest.raises(ModelTimeout) as ei:
        p.generate(GenerationRequest(model="qwen2.5-coder:1.5b", prompt="x", timeout_s=0.3),
                   on_token=seen.append)
    assert seen == ["a"] and ei.value.details["partial_chars"] == 1


def test_garbage_json_non_stream(fake_ollama):
    fake_ollama.overrides["/api/tags"] = lambda h, b: h._send(200, None, raw=b"{not json")
    with pytest.raises(ModelError) as ei:
        OllamaProvider(fake_ollama.url).list_models()
    assert type(ei.value) is ModelError


def test_garbage_json_in_stream(fake_ollama):
    def bad(h, b):
        h.send_response(200)
        h.end_headers()
        h.wfile.write(b'{"response": "ok", "done": false}\n<html>oops</html>\n')
    fake_ollama.overrides["/api/generate"] = bad
    with pytest.raises(ModelError) as ei:
        OllamaProvider(fake_ollama.url).generate(GenerationRequest(model="m", prompt="x"))
    assert type(ei.value) is ModelError


def test_stream_truncated(fake_ollama):
    def trunc(h, b):
        h.send_response(200)
        h.end_headers()
        h.wfile.write(b'{"response": "par", "done": false}\n')
    fake_ollama.overrides["/api/generate"] = trunc
    with pytest.raises(ModelError, match="ended before completion"):
        OllamaProvider(fake_ollama.url).generate(GenerationRequest(model="m", prompt="x"))


def test_error_inside_stream(fake_ollama):
    def err(h, b):
        h.send_response(200)
        h.end_headers()
        h.wfile.write(b'{"error": "out of memory"}\n')
    fake_ollama.overrides["/api/generate"] = err
    with pytest.raises(ModelError, match="out of memory"):
        OllamaProvider(fake_ollama.url).generate(GenerationRequest(model="m", prompt="x"))


def test_http_500_is_model_error(fake_ollama):
    fake_ollama.overrides["/api/ps"] = lambda h, b: h._send(500, {"error": "boom"})
    with pytest.raises(ModelError) as ei:
        OllamaProvider(fake_ollama.url).loaded_models()
    assert type(ei.value) is ModelError and ei.value.details["status"] == 500


@pytest.mark.parametrize("url", ["http://192.168.1.5:11434", "http://example.com:11434",
                                 "http://0.0.0.0:11434", "https://ollama.internal"])
def test_remote_host_refused(url):
    with pytest.raises(ConfigError):
        OllamaProvider(url)
    OllamaProvider(url, allow_remote=True)  # explicit opt-in allowed


@pytest.mark.parametrize("url", ["http://127.0.0.1:11434", "http://localhost:1/",
                                 "http://[::1]:11434", "http://127.5.6.7"])
def test_loopback_allowed(url):
    OllamaProvider(url)


@pytest.mark.parametrize("url", ["", "ftp://127.0.0.1", "127.0.0.1:11434", "http://"])
def test_invalid_url(url):
    with pytest.raises(ConfigError):
        OllamaProvider(url)


def test_proxy_env_ignored(fake_ollama, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:%d" % _free_port())
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:%d" % _free_port())
    assert OllamaProvider(fake_ollama.url).health()["ok"] is True


def test_images_base64(fake_ollama, tmp_path):
    img = tmp_path / "a.png"
    img.write_bytes(b"\x89PNG fake bytes")
    OllamaProvider(fake_ollama.url).generate(
        GenerationRequest(model="llava:latest", prompt="what?", images=[str(img)]))
    body = fake_ollama.last("/api/generate")["body"]
    assert base64.b64decode(body["images"][0]) == b"\x89PNG fake bytes"


def test_image_missing_rejected_before_request(fake_ollama, tmp_path):
    with pytest.raises(ValidationError):
        OllamaProvider(fake_ollama.url).generate(GenerationRequest(
            model="llava:latest", prompt="x", images=[str(tmp_path / "missing.png")]))
    assert not [r for r in fake_ollama.requests if r["path"] == "/api/generate"]


def test_image_too_large_rejected(fake_ollama, tmp_path):
    big = tmp_path / "big.bin"
    with open(big, "wb") as fh:
        fh.truncate(MAX_IMAGE_BYTES + 1)  # sparse; no real 10 MB write
    with pytest.raises(ValidationError, match="too large"):
        OllamaProvider(fake_ollama.url).generate(
            GenerationRequest(model="llava:latest", prompt="x", images=[str(big)]))


def test_prompt_not_logged_above_debug(fake_ollama, caplog):
    import logging
    caplog.set_level(logging.DEBUG, logger="forge.models")
    OllamaProvider(fake_ollama.url).generate(
        GenerationRequest(model="qwen2.5-coder:1.5b", prompt="SECRET-PROMPT-TEXT"))
    assert "SECRET-PROMPT-TEXT" not in caplog.text
    assert "Hello, world" not in caplog.text


def test_unload_waits_until_ps_clears(fake_ollama):
    """Regression: real Ollama 0.13.3 still lists a model in /api/ps right after keep_alive 0."""
    fake_ollama.ps = [{"name": "qwen2.5-coder:1.5b"}]
    polls = {"n": 0}

    def ps(h, b):
        polls["n"] += 1
        h._send(200, {"models": [{"name": "qwen2.5-coder:1.5b"}] if polls["n"] < 3 else []})

    fake_ollama.overrides["/api/ps"] = ps
    fake_ollama.overrides["/api/generate"] = lambda h, b: h._send(
        200, {"done": True, "done_reason": "unload"})
    OllamaProvider(fake_ollama.url).unload("qwen2.5-coder:1.5b")
    assert polls["n"] == 3


def test_unload_wait_bounded(fake_ollama):
    fake_ollama.overrides["/api/ps"] = lambda h, b: h._send(200, {"models": [{"name": "m"}]})
    fake_ollama.overrides["/api/generate"] = lambda h, b: h._send(200, {"done": True})
    t0 = time.perf_counter()
    OllamaProvider(fake_ollama.url).unload("m", wait_s=0.3)
    assert 0.25 <= time.perf_counter() - t0 < 2.0
