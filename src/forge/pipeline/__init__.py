"""forge.pipeline — prompt → model → code → sandbox → evaluate → reward (A4 GenExec)."""
from ._extract import extract_code
from ._pipeline import STAGES, GenerationPipeline
from ._prompt import DEFAULT_VARIANT, PROMPT_VARIANTS, build_prompt

__all__ = ["GenerationPipeline", "build_prompt", "extract_code", "PROMPT_VARIANTS", "DEFAULT_VARIANT", "STAGES"]
