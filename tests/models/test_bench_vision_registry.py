import json

import pytest

from forge.contracts.config import ForgeConfig
from forge.contracts.errors import ModelError
from forge.contracts.registry import REGISTRY
from forge.models import OllamaProvider, ScriptedProvider, describe_image, measure_inference


def test_registry_factories():
    cfg = ForgeConfig()
    cfg.models.request_timeout_s = 12.0
    cfg.models.keep_alive_s = 30.0
    p = REGISTRY.create("provider", "ollama", cfg)
    assert isinstance(p, OllamaProvider) and p.timeout_s == 12.0 and p.keep_alive_s == 30.0
    assert p.base_url == "http://127.0.0.1:11434"
    assert isinstance(REGISTRY.create("provider", "scripted", cfg), ScriptedProvider)


def test_registry_reimport_is_idempotent():
    import importlib

    import forge.models
    importlib.reload(forge.models)
    assert "ollama" in REGISTRY.names("provider")


def test_measure_inference_fake_ollama(fake_ollama):
    out = measure_inference(OllamaProvider(fake_ollama.url), "qwen2.5-coder:1.5b",
                            ["a", "b"], repetitions=2, max_tokens=8, num_threads=2)
    assert len(out["rows"]) == 4 and out["rows"][0]["cold"] and not out["rows"][1]["cold"]
    r = out["rows"][1]
    assert r["eval_tokens_per_s"] == pytest.approx(30.0)
    assert r["prompt_tokens_per_s"] == pytest.approx(80.0) and r["load_s"] == pytest.approx(0.5)
    assert out["environment"]["provider_health"]["version"] == "0.13.3"
    assert out["environment"]["model"]["digest"] == "abc123"
    assert out["summary"]["eval_tokens_per_s"]["n"] == 3
    assert out["simulated"] is False
    body = fake_ollama.last("/api/generate")["body"]
    assert body["options"]["num_predict"] == 8 and body["options"]["num_thread"] == 2
    json.dumps(out)  # fully JSON-serialisable


def test_measure_inference_records_errors(fake_ollama):
    out = measure_inference(OllamaProvider(fake_ollama.url), "ghost", ["a"], repetitions=2)
    assert out["summary"]["n_errors"] == 2
    assert out["rows"][0]["error"]["code"] == "model_unavailable"
    assert out["environment"]["model"]["error"]["code"] == "model_unavailable"


def test_measure_inference_scripted_flagged_simulated():
    out = measure_inference(ScriptedProvider(["x" * 40]), "s", ["p"], repetitions=1)
    assert out["simulated"] is True and out["rows"][0]["simulated"] is True


def test_measure_inference_validates():
    with pytest.raises(ValueError):
        measure_inference(ScriptedProvider(), "s", [], repetitions=1)


def test_describe_image(fake_ollama, tmp_path):
    img = tmp_path / "x.png"
    img.write_bytes(b"png")
    p = OllamaProvider(fake_ollama.url)
    res = describe_image(p, "llava:latest", str(img), "What colour?")
    assert res.text == "Hello, world!"
    body = fake_ollama.last("/api/generate")["body"]
    assert body["prompt"] == "What colour?" and len(body["images"]) == 1
    with pytest.raises(ModelError, match="no vision"):
        describe_image(p, "qwen2.5-coder:1.5b", str(img))
