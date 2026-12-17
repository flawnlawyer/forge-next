"""FORGE error hierarchy. The only exceptions allowed to cross module boundaries.

Every error carries a stable machine-readable ``code`` (used by the CLI exit codes,
the API and the dashboard) and an optional ``details`` dict that must never contain
secrets.
"""
from __future__ import annotations

from typing import Any, Mapping, Optional


class ForgeError(Exception):
    code = "forge_error"
    retryable = False

    def __init__(self, message: str, *, details: Optional[Mapping[str, Any]] = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = dict(details or {})

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "retryable": self.retryable,
                "details": self.details}


# --- input / configuration ---------------------------------------------------
class ValidationError(ForgeError):
    code = "validation_error"


class ConfigError(ForgeError):
    code = "config_error"


class NotFound(ForgeError):
    code = "not_found"


class PluginError(ForgeError):
    code = "plugin_error"


# --- resources ---------------------------------------------------------------
class ResourceError(ForgeError):
    code = "resource_error"


class AdmissionDenied(ResourceError):
    """The governor refused to start work now. ``retry_after_s`` may be set."""
    code = "admission_denied"
    retryable = True

    def __init__(self, message: str, *, retry_after_s: Optional[float] = None, **kw) -> None:
        super().__init__(message, **kw)
        self.retry_after_s = retry_after_s


class ResourceExhausted(ResourceError):
    """A limit was hit while running (memory cap, CPU-time cap, disk)."""
    code = "resource_exhausted"


class LimitsUnavailable(ResourceError):
    """Process limits cannot be applied on this platform/configuration."""
    code = "limits_unavailable"


# --- runtime -----------------------------------------------------------------
class RuntimeFailure(ForgeError):
    code = "runtime_error"


class JobCancelled(RuntimeFailure):
    code = "job_cancelled"


class JobTimeout(RuntimeFailure):
    code = "job_timeout"
    retryable = True


class DependencyFailed(RuntimeFailure):
    code = "dependency_failed"


# --- storage -----------------------------------------------------------------
class StorageError(ForgeError):
    code = "storage_error"


# --- models ------------------------------------------------------------------
class ModelError(ForgeError):
    code = "model_error"


class ModelUnavailable(ModelError):
    """Provider not reachable or model not installed."""
    code = "model_unavailable"
    retryable = True


class ModelTimeout(ModelError):
    code = "model_timeout"
    retryable = True


# --- sandbox / generative execution -------------------------------------------
class SandboxError(ForgeError):
    code = "sandbox_error"


class SandboxUnavailable(SandboxError):
    """Browser backend missing (e.g. playwright not installed, Chromium absent)."""
    code = "sandbox_unavailable"


class SandboxTimeout(SandboxError):
    code = "sandbox_timeout"


class SandboxViolation(SandboxError):
    """Generated code attempted a blocked capability (network, navigation, ...)."""
    code = "sandbox_violation"


class CodeExtractionError(ForgeError):
    code = "code_extraction_error"


class PipelineError(ForgeError):
    code = "pipeline_error"


# --- evaluation / optimisation -----------------------------------------------
class EvaluationError(ForgeError):
    code = "evaluation_error"


class OptimizationError(ForgeError):
    code = "optimization_error"


# --- artifacts ---------------------------------------------------------------
class ArtifactError(ForgeError):
    code = "artifact_error"
