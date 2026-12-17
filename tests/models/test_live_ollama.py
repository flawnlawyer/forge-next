"""Live tests against a real local Ollama. Opt-in: FORGE_LIVE_OLLAMA=1.

Uses the first installed of ``llama3.2`` / ``qwen2.5-coder:1.5b`` (override with
FORGE_LIVE_MODEL, keep it <= 3B; never a 7B+ model), num_predict <= 64, one
request at a time, and unloads the model at the end. Never pulls models: if the model is not
installed the generation tests SKIP (a skip is not a pass).
"""
import os

import pytest

from forge.contracts.types import GenerationRequest
from forge.models import OllamaProvider

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(os.environ.get("FORGE_LIVE_OLLAMA") != "1",
                       reason="set FORGE_LIVE_OLLAMA=1 to run live Ollama tests"),
]

URL = os.environ.get("FORGE_OLLAMA_URL", "http://127.0.0.1:11434")
APPROVED_SMALL = ("llama3.2", "qwen2.5-coder:1.5b")
MODEL_OVERRIDE = os.environ.get("FORGE_LIVE_MODEL", "")


def _norm(name: str) -> str:
    return name if ":" in name else name + ":latest"


@pytest.fixture(scope="module")
def provider():
    p = OllamaProvider(URL, timeout_s=180, keep_alive_s=60)
    if not p.health()["ok"]:
        pytest.skip("Ollama not reachable at %s" % URL)
    return p


@pytest.fixture(scope="module")
def model(provider):
    names = {m.name for m in provider.list_models()}
    wanted = (MODEL_OVERRIDE,) if MODEL_OVERRIDE else APPROVED_SMALL
    chosen = next((w for w in wanted if _norm(w) in names or w in names), None)
    if chosen is None:
        pytest.skip("none of %s installed (installed: %s); FORGE never pulls models"
                    % (list(wanted), sorted(names)))
    yield chosen
    provider.unload(chosen)


def test_live_health(provider):
    h = provider.health()
    assert h["ok"] and h["version"]


def test_live_list_models(provider):
    for m in provider.list_models():
        assert m.name and m.provider == "ollama" and m.digest
        assert m.size_bytes and m.size_bytes > 0


def test_live_generate_and_unload(provider, model):
    toks = []
    res = provider.generate(GenerationRequest(model=model, prompt="Say hello in five words.",
                                              max_tokens=32, temperature=0.0, seed=1,
                                              timeout_s=180), on_token=toks.append)
    assert res.text and "".join(toks) == res.text
    assert res.completion_tokens and res.completion_tokens <= 32
    assert res.tokens_per_s and res.tokens_per_s > 0
    assert res.finish_reason in ("stop", "length")
    assert _norm(model) in [_norm(n) for n in provider.loaded_models()]
    provider.unload(model)
    assert _norm(model) not in [_norm(n) for n in provider.loaded_models()]


def test_live_describe_installed_metadata_only(provider):
    """/api/show reads metadata; it does not load the model into memory."""
    for m in provider.list_models():
        info = provider.describe(m.name)
        assert info.context_length and info.context_length > 0
        assert "completion" in info.capabilities
        assert info.est_memory_bytes and info.est_memory_bytes > (info.size_bytes or 0)
