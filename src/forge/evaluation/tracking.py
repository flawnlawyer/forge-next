"""Experiment tracking: environment capture and experiment/trial recording."""
from __future__ import annotations

import platform
import sys
import threading
from typing import Any, Dict, List, Mapping, Optional

from forge.contracts.errors import ValidationError
from forge.contracts.protocols import ModelProvider, Store
from forge.contracts.types import (ExperimentRecord, HardwareProfile, TrialRecord, new_id, now)

__all__ = ["capture_environment", "capture_hardware", "ExperimentTracker", "TRACKED_PACKAGES"]

# distribution name -> key in the software dict
TRACKED_PACKAGES = {"playwright": "playwright", "pillow": "pillow", "numpy": "numpy",
                    "psutil": "psutil", "forge-next": "forge_dist"}


def _pkg_version(dist: str) -> str:
    try:
        from importlib.metadata import PackageNotFoundError, version
    except ImportError:  # pragma: no cover - always present on 3.11+
        return "unknown"
    try:
        return version(dist)
    except PackageNotFoundError:
        return "not installed"
    except Exception as exc:  # broken metadata
        return "unknown (%s)" % type(exc).__name__


def capture_environment(provider: Optional[ModelProvider] = None) -> Dict[str, str]:
    """Software versions relevant to reproducing a benchmark. Values are strings; never raises.

    Keys: python, python_implementation, python_build, platform, os, os_release, os_version,
    machine, forge, forge_contract, playwright, pillow, numpy, psutil, forge_dist and, if a
    provider is given, provider, provider_version (e.g. the Ollama version from health()).
    """
    env: Dict[str, str] = {}
    try:
        env["python"] = platform.python_version()
        env["python_implementation"] = platform.python_implementation()
        env["python_build"] = " ".join(platform.python_build())
        env["platform"] = platform.platform()
        env["os"] = platform.system()
        env["os_release"] = platform.release()
        env["os_version"] = platform.version()
        env["machine"] = platform.machine()
    except Exception as exc:  # pragma: no cover - platform module failure
        env["platform_error"] = repr(exc)
    try:
        import forge
        env["forge"] = str(getattr(forge, "__version__", "unknown"))
        env["forge_contract"] = str(getattr(forge, "CONTRACT_VERSION", "unknown"))
    except Exception:  # pragma: no cover
        env["forge"] = "unknown"
    for dist, key in TRACKED_PACKAGES.items():
        env[key] = _pkg_version(dist)
    if provider is not None:
        env["provider"] = str(getattr(provider, "name", type(provider).__name__))
        try:
            h = provider.health() or {}
            if h.get("ok"):
                env["provider_version"] = str(h.get("version", "unknown"))
            else:
                env["provider_version"] = "unavailable: %s" % str(h.get("error", "not ok"))[:200]
        except Exception as exc:
            env["provider_version"] = "unavailable: %s" % type(exc).__name__
    return env


def capture_hardware() -> HardwareProfile:
    """``forge.resources.detect_hardware()`` when available, else a ``platform``-module
    fallback (labelled in ``notes``). Never raises."""
    try:
        from forge.resources import detect_hardware  # type: ignore
        hw = detect_hardware()
        if isinstance(hw, HardwareProfile):
            return hw
        return HardwareProfile.from_dict(hw.to_dict() if hasattr(hw, "to_dict") else dict(hw))
    except Exception as exc:
        reason = type(exc).__name__
    import os
    return HardwareProfile(
        os=platform.system(), os_version=platform.version(), machine=platform.machine(),
        cpu_model=platform.processor() or "unknown", cpu_logical=os.cpu_count() or 1,
        python=platform.python_version(),
        notes=["fallback hardware profile from the platform module (forge.resources "
               "unavailable: %s); memory, physical cores and tier not measured" % reason])


class ExperimentTracker:
    """Records one experiment and its raw trial rows, optionally persisting to a Store.

    Store failures propagate (a benchmark must not silently lose rows).
    """

    def __init__(self, store: Optional[Store] = None) -> None:
        self.store = store
        self.experiment: Optional[ExperimentRecord] = None
        self.trials: List[TrialRecord] = []
        self._lock = threading.Lock()

    def start(self, name: str, *, kind: str = "benchmark", config: Optional[Mapping[str, Any]] = None,
              hardware: Optional[HardwareProfile] = None, software: Optional[Mapping[str, str]] = None,
              dataset: str = "", dataset_version: str = "", procedure: str = "",
              repetitions: int = 1, is_simulated: bool = False,
              limitations: Optional[List[str]] = None) -> ExperimentRecord:
        if self.experiment is not None:
            raise ValidationError("tracker already started")
        if not name:
            raise ValidationError("experiment name required")
        exp = ExperimentRecord(id=new_id("exp-"), name=name, kind=kind, config=dict(config or {}),
                               hardware=hardware, software=dict(software or {}), dataset=dataset,
                               dataset_version=dataset_version, procedure=procedure,
                               repetitions=repetitions, status="running",
                               limitations=list(limitations or []), is_simulated=bool(is_simulated))
        self.experiment = exp
        if self.store is not None:
            self.store.put_experiment(exp)
        return exp

    def trial(self, task_id: str, repetition: int, metrics: Mapping[str, Any], *,
              candidate_id: Optional[str] = None, run_id: Optional[str] = None) -> TrialRecord:
        if self.experiment is None:
            raise ValidationError("tracker not started")
        t = TrialRecord(experiment_id=self.experiment.id, task_id=task_id, repetition=repetition,
                        metrics=dict(metrics), candidate_id=candidate_id, run_id=run_id)
        with self._lock:
            if self.store is not None:
                tid = self.store.add_trial(t)
                if isinstance(tid, int):
                    t.id = tid
            self.trials.append(t)
        return t

    def finish(self, summary: Optional[Mapping[str, Any]] = None, *, status: str = "completed",
               limitations: Optional[List[str]] = None) -> ExperimentRecord:
        if self.experiment is None:
            raise ValidationError("tracker not started")
        exp = self.experiment
        exp.summary = dict(summary or {})
        exp.status = status
        if limitations:
            for item in limitations:
                if item not in exp.limitations:
                    exp.limitations.append(item)
        exp.finished_at = now()
        if self.store is not None:
            self.store.put_experiment(exp)
        return exp
