import pytest

from forge.contracts.types import ModelInfo
from forge.models import CATALOG, RECOMMENDED_CODE_MODEL, catalog_entry, estimate_memory, select_model
from forge.models.catalog import (GiB, MiB, infer_capabilities, kv_cache_bytes,
                                  parse_parameter_count)


def test_catalog_marked_approximate():
    names = {m.name for m in CATALOG}
    for n in ("qwen2.5-coder:0.5b", "qwen2.5-coder:1.5b", "qwen2.5-coder:3b", "qwen2.5-coder:7b",
              "llama3.2:1b", "llama3.2:3b", "deepseek-coder:1.3b", "llava:7b", "moondream:1.8b"):
        assert n in names
    for m in CATALOG:
        assert m.details["approximate"] is True
        assert m.details["source"] == "public model cards"
        assert m.size_bytes and m.est_memory_bytes > m.size_bytes
        assert m.capabilities
    assert RECOMMENDED_CODE_MODEL == "qwen2.5-coder:1.5b"
    assert catalog_entry(RECOMMENDED_CODE_MODEL).details["recommended_default"] is True
    assert catalog_entry("nope") is None


def test_catalog_entry_is_copy():
    e = catalog_entry("llava:7b")
    e.capabilities.append("x")
    assert "x" not in catalog_entry("llava:7b").capabilities


@pytest.mark.parametrize("s,v", [("1.5B", 1.5e9), ("494.03M", 494.03e6), ("7B", 7e9),
                                 ("", None), ("big", None)])
def test_parse_params(s, v):
    assert parse_parameter_count(s) == (pytest.approx(v) if v else None)


def test_kv_cache_known_architecture():
    info = ModelInfo(name="q", provider="t", details={"block_count": 28, "head_count": 12,
                                                     "head_count_kv": 2, "embedding_length": 1536})
    # 2 * 28 layers * 4096 ctx * 2 kv heads * 128 head_dim * 2 bytes = 112 MiB
    assert kv_cache_bytes(info, 4096) == 112 * MiB


def test_estimate_from_size_bytes():
    info = ModelInfo(name="q", provider="t", size_bytes=1 * GiB, parameter_size="1.5B")
    est = estimate_memory(info, 4096)
    expected = GiB + int(3e-5 * 1.5e9 * 4096) + 256 * MiB + 0.05 * GiB
    assert est == pytest.approx(expected, rel=1e-6)
    assert estimate_memory(info, 8192) > est


def test_estimate_from_params_and_quant():
    a = ModelInfo(name="a", provider="t", parameter_size="7B", quantization="Q4_K_M")
    b = ModelInfo(name="b", provider="t", parameter_size="7B", quantization="Q8_0")
    assert estimate_memory(b, 0) > estimate_memory(a, 0)
    assert estimate_memory(a, 0) == pytest.approx(7e9 * 4.85 / 8 * 1.05 + 256 * MiB, rel=1e-6)
    assert estimate_memory(ModelInfo(name="?", provider="t")) == 0


def test_select_model():
    cands = [m for m in CATALOG]
    pick = select_model(cands, available_bytes=int(2.2 * GiB), capability="code")
    assert pick is not None and "code" in pick.capabilities
    assert pick.est_memory_bytes <= 2.2 * GiB
    bigger = [m for m in cands if "code" in m.capabilities and m.est_memory_bytes <= 2.2 * GiB]
    assert pick.est_memory_bytes == max(m.est_memory_bytes for m in bigger)
    assert select_model(cands, available_bytes=10 * MiB) is None
    v = select_model(cands, available_bytes=16 * GiB, capability="vision")
    assert v.name == "llava:7b"
    assert select_model([], available_bytes=GiB) is None


def test_infer_capabilities():
    assert infer_capabilities("qwen2.5-coder:7b", "qwen2", ["qwen2"], ["completion", "tools"]) == \
        ["completion", "tools", "code"]
    assert infer_capabilities("llava:latest", "llama", ["llama", "clip"], None) == \
        ["completion", "vision"]
    assert infer_capabilities("x", "", [], ["completion"], has_projector=True) == \
        ["completion", "vision"]
    assert infer_capabilities("nomic-embed-text", "nomic-bert", [], None) == ["embedding"]
    assert infer_capabilities("llama3.2", "llama", ["llama"], ["completion"]) == ["completion"]
