"""FORGE contracts: the shared integration surface. Architect-owned; see docs/ARCHITECTURE.md."""
from . import config, errors, protocols, registry, types
from .registry import REGISTRY
from .types import CONTRACT_VERSION

__all__ = ["config", "errors", "protocols", "registry", "types", "REGISTRY", "CONTRACT_VERSION"]
