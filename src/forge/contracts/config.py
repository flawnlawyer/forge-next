"""Configuration schema (contract v1). Loading/validation lives in ``forge.config`` (A1).

Precedence: defaults < config file (TOML) < environment (FORGE_<SECTION>_<KEY>) < explicit kwargs.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .types import ProcessLimits, ResourceBudget, Serializable


@dataclass
class StorageConfig(Serializable):
    home: str = ""                    # default: %LOCALAPPDATA%/forge or ~/.local/share/forge
    db_name: str = "forge.db"
    artifacts_dir: str = "artifacts"
    max_artifact_bytes: int = 32 * 1024 * 1024


@dataclass
class ResourceConfig(Serializable):
    budget: ResourceBudget = field(default_factory=ResourceBudget)
    sample_interval_s: float = 1.0
    history_retention_s: float = 24 * 3600.0
    auto_budget: bool = True          # derive budget from detected hardware if fields are None


@dataclass
class ModelConfig(Serializable):
    provider: str = "ollama"
    default_model: str = "qwen2.5-coder:1.5b"
    vision_model: str = ""
    ollama_url: str = "http://127.0.0.1:11434"
    request_timeout_s: float = 300.0
    keep_alive_s: float = 300.0
    temperature: float = 0.2
    max_tokens: int = 1024
    num_threads: Optional[int] = None  # None = governor decides
    cpu_only: bool = False            # True: ask Ollama for zero GPU layers; False: the server decides


@dataclass
class SandboxConfig(Serializable):
    backend: str = "playwright"
    browser_channel: str = ""         # "" = bundled chromium; "msedge"/"chrome" = system browser
    headless: bool = True
    timeout_s: float = 10.0
    worker_limits: ProcessLimits = field(default_factory=lambda: ProcessLimits(
        memory_bytes=1536 * 1024 * 1024, cpu_time_s=60.0, wall_timeout_s=60.0))
    reuse_browser: bool = True
    max_code_bytes: int = 256 * 1024


@dataclass
class PipelineConfig(Serializable):
    strategy: str = "single"          # optimizer name: "single", "best_of_n", "refine", ...
    budget: int = 1                   # max candidates per task
    evaluator: str = "default"
    reward: str = "weighted"


@dataclass
class RuntimeConfig(Serializable):
    workers: int = 2
    poll_interval_s: float = 0.2
    recover_on_start: bool = True
    retry_interrupted: bool = True


@dataclass
class DashboardConfig(Serializable):
    host: str = "127.0.0.1"           # never 0.0.0.0 by default
    port: int = 8765


@dataclass
class ForgeConfig(Serializable):
    storage: StorageConfig = field(default_factory=StorageConfig)
    resources: ResourceConfig = field(default_factory=ResourceConfig)
    models: ModelConfig = field(default_factory=ModelConfig)
    sandbox: SandboxConfig = field(default_factory=SandboxConfig)
    pipeline: PipelineConfig = field(default_factory=PipelineConfig)
    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)
    dashboard: DashboardConfig = field(default_factory=DashboardConfig)
    plugins: List[str] = field(default_factory=list)   # extra modules to import for registration
    log_level: str = "INFO"
    extra: Dict[str, object] = field(default_factory=dict)
