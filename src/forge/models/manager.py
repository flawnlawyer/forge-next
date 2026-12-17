"""ModelManager: admission-controlled loading with LRU eviction.

* ``ensure_loaded(model)`` describes the model, evicts least-recently-used models so at most
  ``max_loaded`` stay resident, asks the AdmissionController (if any) for
  ``ResourceRequest(memory_bytes=estimate, tag="model", exclusive=False)``, then loads it.
* The admission ticket is held while the model stays loaded and released on unload.
* All public methods are serialised by one lock: a model load is a heavyweight, effectively
  exclusive operation on a CPU-only machine, so concurrent loads would only thrash memory.
"""
from __future__ import annotations

import logging
import threading
from collections import OrderedDict
from typing import Any, Dict, List, Optional

from forge.contracts.errors import AdmissionDenied, ForgeError, ValidationError
from forge.contracts.types import ModelInfo, ResourceRequest

from .catalog import estimate_memory

log = logging.getLogger("forge.models.manager")


class ModelManager:
    def __init__(self, provider: Any, *, admission: Any = None, store: Any = None,
                 max_loaded: int = 1, context_tokens: int = 4096) -> None:
        if max_loaded < 1:
            raise ValidationError("max_loaded must be >= 1", details={"max_loaded": max_loaded})
        self.provider = provider
        self.admission = admission
        self.store = store
        self.max_loaded = int(max_loaded)
        self.context_tokens = int(context_tokens)
        self._lock = threading.RLock()
        # model name -> (ModelInfo, admission ticket or None); order = LRU (oldest first)
        self._loaded: "OrderedDict[str, tuple]" = OrderedDict()

    def ensure_loaded(self, model: str) -> ModelInfo:
        if not model:
            raise ValidationError("model name required")
        with self._lock:
            if model in self._loaded:
                self._loaded.move_to_end(model)
                return self._loaded[model][0]
            info = self.provider.describe(model)
            est = info.est_memory_bytes or estimate_memory(info, self.context_tokens)
            info.est_memory_bytes = est or None
            while len(self._loaded) >= self.max_loaded:
                victim = next(iter(self._loaded))
                log.info("evicting LRU model %s to load %s", victim, model)
                self._unload_locked(victim)
            ticket = None
            if self.admission is not None:
                decision = self.admission.admit(ResourceRequest(
                    memory_bytes=int(est or 0), tag="model", exclusive=False))
                if not decision.admitted:
                    raise AdmissionDenied("model load not admitted: %s" % (decision.reason or "?"),
                                          retry_after_s=decision.retry_after_s,
                                          details={"model": model, "memory_bytes": est,
                                                   "reason": decision.reason})
                ticket = decision.ticket
                if decision.degraded or decision.adjustments:
                    info.details["admission"] = {"degraded": decision.degraded,
                                                 "adjustments": dict(decision.adjustments)}
            try:
                self.provider.load(model)
            except BaseException:
                self._release(ticket)
                raise
            info.loaded = True
            self._loaded[model] = (info, ticket)
            self._record(info)
            return info

    def unload(self, model: str) -> None:
        with self._lock:
            if model in self._loaded:
                self._unload_locked(model)

    def unload_all(self) -> None:
        errors: List[Dict[str, Any]] = []
        with self._lock:
            for name in list(self._loaded):
                try:
                    self._unload_locked(name)
                except ForgeError as exc:
                    errors.append({"model": name, **exc.to_dict()})
        if errors:
            log.warning("unload_all: %d model(s) failed to unload cleanly", len(errors))

    def loaded(self) -> List[str]:
        """Models this manager has loaded, least recently used first."""
        with self._lock:
            return list(self._loaded)

    # ---------------------------------------------------------------- private
    def _unload_locked(self, model: str) -> None:
        info, ticket = self._loaded.pop(model)
        info.loaded = False
        try:
            self.provider.unload(model)
        finally:
            self._release(ticket)
            self._record(info)

    def _release(self, ticket: Optional[str]) -> None:
        if ticket and self.admission is not None:
            try:
                self.admission.release(ticket)
            except Exception:  # never let release failure mask the real outcome
                log.exception("admission.release failed for ticket %s", ticket)

    def _record(self, info: ModelInfo) -> None:
        if self.store is None:
            return
        try:
            self.store.put_model(info)
        except Exception:
            log.exception("store.put_model failed for %s", info.name)
