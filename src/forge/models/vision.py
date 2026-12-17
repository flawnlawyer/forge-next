"""Vision helper: ask a vision-capable model about an image file."""
from __future__ import annotations

from typing import Any, Optional

from forge.contracts.errors import ModelError
from forge.contracts.types import GenerationRequest, GenerationResult


def describe_image(provider: Any, model: str, image_path: str,
                   question: str = "Describe this image.", *, max_tokens: int = 256,
                   temperature: float = 0.0, timeout_s: float = 300.0,
                   require_capability: bool = True,
                   num_threads: Optional[int] = None) -> GenerationResult:
    """Send ``image_path`` + ``question`` to ``model``. Raises ModelError if the model does
    not report the ``vision`` capability (unless ``require_capability=False``)."""
    if require_capability:
        info = provider.describe(model)
        if "vision" not in (info.capabilities or []):
            raise ModelError("model %r has no vision capability" % model,
                             details={"model": model, "capabilities": list(info.capabilities)})
    return provider.generate(GenerationRequest(
        model=model, prompt=question, images=[image_path], max_tokens=max_tokens,
        temperature=temperature, timeout_s=timeout_s, num_threads=num_threads))
