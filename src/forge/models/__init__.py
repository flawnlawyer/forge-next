"""forge.models: model providers (Ollama, scripted), catalog, manager, measurement helpers."""
from __future__ import annotations

from forge.contracts.registry import REGISTRY

from ._delivery import observe_deliveries, report_delivery
from .bench import measure_inference
from .catalog import (CATALOG, RECOMMENDED_CODE_MODEL, catalog_entry, estimate_memory,
                      infer_capabilities, select_model)
from .manager import ModelManager
from .ollama import OllamaProvider
from .scripted import ScriptedProvider, demo_program
from .vision import describe_image


def _ollama_factory(config):
    return OllamaProvider(config.models.ollama_url, timeout_s=config.models.request_timeout_s,
                          keep_alive_s=config.models.keep_alive_s, cpu_only=config.models.cpu_only)


def _scripted_factory(config):
    return ScriptedProvider()


REGISTRY.register("provider", "ollama", _ollama_factory, replace=True)
REGISTRY.register("provider", "scripted", _scripted_factory, replace=True)

__all__ = ["OllamaProvider", "ScriptedProvider", "ModelManager", "CATALOG",
           "RECOMMENDED_CODE_MODEL", "catalog_entry", "estimate_memory", "select_model",
           "infer_capabilities", "measure_inference", "describe_image", "demo_program",
           "report_delivery", "observe_deliveries"]
