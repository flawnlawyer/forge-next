"""Catalog of CPU-friendly models plus memory estimation and model selection.

Every catalog value is APPROXIMATE, taken from public model cards / the Ollama library page
(``details["approximate"] = True``, ``details["source"] = "public model cards"``). The two
entries whose numbers were read from a real local Ollama install are additionally marked
``details["verified_locally"]``. Nothing here is a measurement of inference speed.

Memory heuristic (``estimate_memory``), documented in docs/modules/models.md:

    weights   = size_bytes (GGUF file size)            if known
              = parameters * bits_per_weight / 8        otherwise (bits from quantization)
    kv_cache  = 2 (K,V) * layers * context * kv_heads * head_dim * 2 bytes (f16)
                if the architecture is known, else 3e-5 bytes * parameters * context
                (a deliberately conservative fallback; GQA models measured from their
                configs fall between 0.75e-5 and 3.6e-5)
    overhead  = 256 MiB (runtime + compute buffers) + 5 % of weights
"""
from __future__ import annotations

import re
from typing import Iterable, List, Optional, Sequence

from forge.contracts.types import ModelInfo

MiB = 1024 * 1024
GiB = 1024 * MiB

# Effective bits per weight for common GGUF quantizations (llama.cpp block formats, incl. scales).
BITS_PER_WEIGHT = {
    "Q2_K": 2.6, "Q3_K_S": 3.5, "Q3_K_M": 3.9, "Q3_K_L": 4.3,
    "Q4_0": 4.5, "Q4_1": 5.0, "Q4_K_S": 4.6, "Q4_K_M": 4.85,
    "Q5_0": 5.5, "Q5_1": 6.0, "Q5_K_S": 5.5, "Q5_K_M": 5.7,
    "Q6_K": 6.6, "Q8_0": 8.5, "F16": 16.0, "BF16": 16.0, "F32": 32.0,
}
DEFAULT_BITS = 4.85
OVERHEAD_FIXED = 256 * MiB
OVERHEAD_FRACTION = 0.05
KV_FALLBACK_BYTES_PER_PARAM_TOKEN = 3e-5

_CODE_MARKERS = ("coder", "code", "starcoder", "codellama", "codegemma", "codestral",
                 "deepseek-coder", "wizardcoder", "granite-code")
_VISION_MARKERS = ("llava", "moondream", "bakllava", "llama3.2-vision", "minicpm-v", "qwen2.5vl",
                   "qwen2-vl", "gemma3")
_EMBED_MARKERS = ("embed", "bge-", "minilm")


def infer_capabilities(name: str, family: str = "", families: Optional[Sequence[str]] = None,
                       reported: Optional[Sequence[str]] = None, *,
                       has_projector: bool = False) -> List[str]:
    """Capabilities list: Ollama's reported list (if any) plus FORGE heuristics.

    Adds ``"code"`` for coder families (Ollama has no such capability) and ``"vision"`` when a
    CLIP projector is present on servers that do not report capabilities.
    """
    low = (name or "").lower()
    fams = [f.lower() for f in (families or [])]
    caps: List[str] = [str(c) for c in reported] if reported else []
    if not caps:
        caps = ["embedding"] if any(m in low for m in _EMBED_MARKERS) else ["completion"]
    if "vision" not in caps and (has_projector or "clip" in fams or
                                 (reported is None and any(m in low for m in _VISION_MARKERS))):
        caps.append("vision")
    if "code" not in caps and any(m in low or m in (family or "").lower() for m in _CODE_MARKERS):
        caps.append("code")
    return caps


def parse_parameter_count(parameter_size: str) -> Optional[float]:
    """``"1.5B"`` -> 1.5e9, ``"494.03M"`` -> 4.9403e8; None if unparseable."""
    m = re.match(r"^\s*([0-9]*\.?[0-9]+)\s*([KMBT]?)\s*$", parameter_size or "", re.I)
    if not m:
        return None
    mult = {"": 1.0, "K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}[m.group(2).upper()]
    return float(m.group(1)) * mult


def bits_per_weight(quantization: str) -> float:
    return BITS_PER_WEIGHT.get((quantization or "").upper(), DEFAULT_BITS)


def _params(info: ModelInfo) -> Optional[float]:
    pc = info.details.get("parameter_count") if info.details else None
    if isinstance(pc, (int, float)) and pc > 0:
        return float(pc)
    return parse_parameter_count(info.parameter_size)


def kv_cache_bytes(info: ModelInfo, context_tokens: int) -> int:
    d = info.details or {}
    layers, kv_heads = d.get("block_count"), d.get("head_count_kv")
    head_dim = d.get("key_length")
    if not head_dim and d.get("embedding_length") and d.get("head_count"):
        head_dim = d["embedding_length"] // d["head_count"]
    if all(isinstance(x, int) and x > 0 for x in (layers, kv_heads, head_dim)):
        return int(2 * layers * context_tokens * kv_heads * head_dim * 2)
    params = _params(info)
    if params is None:
        return 0
    return int(KV_FALLBACK_BYTES_PER_PARAM_TOKEN * params * context_tokens)


def weights_bytes(info: ModelInfo) -> int:
    if info.size_bytes:
        return int(info.size_bytes)
    params = _params(info)
    if params is None:
        return 0
    return int(params * bits_per_weight(info.quantization) / 8)


def estimate_memory(info: ModelInfo, context_tokens: int = 4096) -> int:
    """Heuristic RAM (bytes) needed to load ``info`` with a ``context_tokens`` KV cache.

    Returns 0 only if neither size nor parameter count is known. See module docstring.
    """
    w = weights_bytes(info)
    if w == 0:
        return 0
    return int(w + kv_cache_bytes(info, max(0, int(context_tokens)))
               + OVERHEAD_FIXED + OVERHEAD_FRACTION * w)


def select_model(models: Iterable[ModelInfo], *, available_bytes: int,
                 capability: str = "code", context_tokens: int = 4096) -> Optional[ModelInfo]:
    """Largest model (by estimated memory) that has ``capability`` and fits ``available_bytes``.

    Models whose memory cannot be estimated are skipped. Ties broken by name for determinism.
    """
    best: Optional[ModelInfo] = None
    best_key = None
    for m in models:
        if capability and capability not in (m.capabilities or []):
            continue
        need = m.est_memory_bytes or estimate_memory(m, context_tokens)
        if not need or need > available_bytes:
            continue
        key = (need, m.name)
        if best_key is None or key > best_key:
            best, best_key = m, key
    return best


def _entry(name: str, family: str, parameter_size: str, quantization: str, size_bytes: int,
           capabilities: List[str], context_length: Optional[int] = None,
           arch: Optional[dict] = None, **extra) -> ModelInfo:
    details = {"approximate": True, "source": "public model cards", "installed": False}
    details.update(arch or {})
    details.update(extra)
    info = ModelInfo(name=name, provider="ollama", family=family, parameter_size=parameter_size,
                     quantization=quantization, size_bytes=size_bytes,
                     context_length=context_length, capabilities=list(capabilities),
                     details=details)
    info.est_memory_bytes = estimate_memory(info, 4096)
    return info


def _arch(layers: int, heads: int, kv_heads: int, hidden: int) -> dict:
    return {"block_count": layers, "head_count": heads, "head_count_kv": kv_heads,
            "embedding_length": hidden}


_MB = 1000 * 1000
_GB = 1000 * _MB

# Download sizes: Ollama library listing (decimal units, rounded). Architecture numbers: the
# models' published config.json. All approximate. "installed" reflects nothing about any machine.
CATALOG: List[ModelInfo] = [
    _entry("qwen2.5-coder:0.5b", "qwen2", "0.5B", "Q4_K_M", 398 * _MB,
           ["completion", "code", "insert"], 32768, _arch(24, 14, 2, 896)),
    _entry("qwen2.5-coder:1.5b", "qwen2", "1.5B", "Q4_K_M", 986062089,
           ["completion", "code", "insert", "tools"], 32768, _arch(28, 12, 2, 1536),
           recommended_default=True,
           verified_locally="size/quantization/context read from local Ollama 0.13.3 "
                            "(digest d7372fd82851)"),
    _entry("qwen2.5-coder:3b", "qwen2", "3.1B", "Q4_K_M", 1900 * _MB,
           ["completion", "code", "insert"], 32768, _arch(36, 16, 2, 2048)),
    _entry("qwen2.5-coder:7b", "qwen2", "7.6B", "Q4_K_M", 4683087561,
           ["completion", "code", "insert", "tools"], 32768, _arch(28, 28, 4, 3584),
           verified_locally="size/quantization/architecture read from local Ollama 0.13.3 /api/tags+/api/show"),
    _entry("llama3.2:1b", "llama", "1.2B", "Q8_0", 1300 * _MB,
           ["completion", "tools"], 131072, _arch(16, 32, 8, 2048)),
    _entry("llama3.2:3b", "llama", "3.2B", "Q4_K_M", 2000 * _MB,
           ["completion", "tools"], 131072, _arch(28, 24, 8, 3072)),
    _entry("deepseek-coder:1.3b", "llama", "1.3B", "Q4_0", 776 * _MB,
           ["completion", "code"], 16384),
    _entry("starcoder2:3b", "starcoder2", "3B", "Q4_0", 1700 * _MB,
           ["completion", "code"], 16384),
    _entry("codegemma:2b", "gemma", "2B", "Q4_0", 1600 * _MB,
           ["completion", "code", "insert"], 8192),
    _entry("llava:7b", "llama", "7B", "Q4_0", 4733363377,
           ["completion", "vision"], 32768, _arch(32, 32, 8, 4096),
           verified_locally="size/quantization/architecture read from local Ollama 0.13.3 (llava:latest)"),
    _entry("moondream:1.8b", "phi2", "1.8B", "Q4_0", 1700 * _MB,
           ["completion", "vision"], 2048),
]

RECOMMENDED_CODE_MODEL = "qwen2.5-coder:1.5b"


def catalog_entry(name: str) -> Optional[ModelInfo]:
    for m in CATALOG:
        if m.name == name:
            return ModelInfo.from_dict(m.to_dict())
    return None
