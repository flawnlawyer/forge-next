"""FORGE stable Python API: the ``Forge`` facade and composition root.

This is the only place where concrete classes from different modules are wired together.
Every optional module (resources, models, sandbox, artifacts, pipeline, evaluation, optimize)
is imported lazily inside functions; when one is missing or broken the facade still opens
and ``health()`` reports the component as not ok. Nothing here raises at import time.
"""
from __future__ import annotations

import importlib
import logging
import os
import platform
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional

from .config import load_config, redact, resolve_home
from .contracts.config import ForgeConfig
from .contracts.errors import (ForgeError, JobCancelled, ModelUnavailable, NotFound, OptimizationError, PipelineError,
                               PluginError, SandboxError, SandboxUnavailable, ValidationError)
from .contracts.registry import REGISTRY, Registry
from .contracts.types import (CONTRACT_VERSION, ArtifactRef, Event, ExperimentRecord, GenerativeTask,
                              HardwareProfile, JobRecord, JobSpec, JobState, ModelInfo, PipelineRun,
                              ResourceRequest, ResourceSnapshot, TrialRecord, new_id, now)

__all__ = ["Forge", "open_forge", "COMPONENTS"]

log = logging.getLogger("forge.api")

COMPONENTS = ("storage", "resources", "models", "sandbox", "evaluation", "optimize", "runtime")
_KIND_MODULE = {"monitor": "forge.resources", "provider": "forge.models", "sandbox": "forge.sandbox",
                "evaluator": "forge.evaluation", "reward": "forge.evaluation", "optimizer": "forge.optimize"}
_ARTIFACT_ID = re.compile(r"^[0-9a-f]{64}$")
_SIMULATED_PROVIDERS = ("scripted", "fake")
# A zero request tells the runtime not to admit the job itself: pipeline jobs are coordinators
# whose stages (model call, browser) request admission individually inside the pipeline.
_COORDINATOR = dict(memory_bytes=0, cpu_cores=0.0, tag="pipeline")


def _status(ok: bool, error: Optional[str] = None, **details: Any) -> Dict[str, Any]:
    return {"ok": bool(ok), "error": error, "details": details}


def _err_text(exc: BaseException) -> str:
    if isinstance(exc, ForgeError):
        return "%s: %s" % (exc.code, exc.message)
    return "%s: %s" % (type(exc).__name__, exc)


class _BasicMonitor:
    """Stdlib-only fallback used when ``forge.resources`` is unavailable."""

    def __init__(self, disk_path: str) -> None:
        self._disk = disk_path

    def hardware(self) -> HardwareProfile:
        disk = None
        try:
            disk = shutil.disk_usage(self._disk).total
        except OSError:
            pass
        return HardwareProfile(os=platform.system(), os_version=platform.version(), machine=platform.machine(),
                               cpu_model=platform.processor(), cpu_logical=os.cpu_count() or 1,
                               disk_total=disk, python=platform.python_version(),
                               notes=["forge.resources unavailable: minimal stdlib probe, memory unknown"])

    def snapshot(self) -> ResourceSnapshot:
        snap = ResourceSnapshot(cpu_logical=os.cpu_count() or 1, source="fallback")
        try:
            du = shutil.disk_usage(self._disk)
            snap.disk_total, snap.disk_free = du.total, du.free
        except OSError:
            pass
        return snap


class _SerializedSandbox:
    """Serialises calls into one sandbox instance (browser drivers are not thread-safe)."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self._lock = threading.Lock()
        self.name = getattr(inner, "name", "sandbox")

    def available(self) -> bool:
        return bool(self._inner.available())

    def execute(self, request: Any) -> Any:
        with self._lock:
            return self._inner.execute(request)

    def close(self) -> None:
        with self._lock:
            self._inner.close()

    def __getattr__(self, item: str) -> Any:
        return getattr(self._inner, item)


class _Broadcast:
    """EventSink that forwards to subscribers (never raises)."""

    def __init__(self) -> None:
        self._subs: List[Callable[[Event], None]] = []
        self._lock = threading.Lock()

    def add(self, fn: Callable[[Event], None]) -> None:
        with self._lock:
            self._subs.append(fn)

    def remove(self, fn: Callable[[Event], None]) -> None:
        with self._lock:
            if fn in self._subs:
                self._subs.remove(fn)

    def emit(self, event: Event) -> None:
        with self._lock:
            subs = list(self._subs)
        for fn in subs:
            try:
                fn(event)
            except Exception:
                log.warning("event subscriber failed", exc_info=True)


class _StoreSink:
    """EventSink for pipeline/benchmark stages: tags job/run ids, stores, then broadcasts."""

    def __init__(self, store: Any, broadcast: _Broadcast, *, job_id: Optional[str] = None,
                 run_id: Optional[str] = None) -> None:
        self._store, self._bc, self.job_id, self.run_id = store, broadcast, job_id, run_id

    def emit(self, event: Event) -> None:
        if event.job_id is None:
            event.job_id = self.job_id
        if event.run_id is None:
            event.run_id = self.run_id
        try:
            self._store.add_event(event)
        except ForgeError:
            log.warning("could not store event %s", event.kind, exc_info=True)
        self._bc.emit(event)


def _scrub(text: str) -> str:
    """Strip URL credentials (user:pass@) from a message before it is stored or shown."""
    from .config import _URL_USERINFO
    return _URL_USERINFO.sub(r"\g<scheme>***@", text)


def _all_generate_unavailable(run: PipelineRun) -> Optional[ModelUnavailable]:
    """INTERFACES: no model → ``ModelUnavailable``. The pipeline scores a failed generation 0
    instead of raising, so detect a run where EVERY candidate failed at the generate stage with
    ``model_unavailable`` (a model outage, not a bad answer)."""
    if not run.candidates or run.config.get("cancelled"):
        return None
    msgs = []
    for c in run.candidates:
        st = next((x for x in c.stages if x.name == "generate"), None)
        code = (st.error or {}).get("code") if st is not None and st.error else None
        if code != "model_unavailable":
            return None
        msgs.append(str((st.error or {}).get("message", "")))
    return ModelUnavailable("model unavailable for all %d candidate(s) of run %s: %s"
                            % (len(run.candidates), run.id, _scrub(msgs[0])[:300]),
                            details={"run_id": run.id})


def _coerce_task(task: Any) -> GenerativeTask:
    if isinstance(task, GenerativeTask):
        if not task.prompt or not str(task.prompt).strip():
            raise ValidationError("task prompt must not be empty")
        return task
    if isinstance(task, str):
        if not task.strip():
            raise ValidationError("prompt must not be empty")
        return GenerativeTask(id=new_id("task-"), prompt=task.strip())
    if isinstance(task, Mapping):
        data = dict(task)
        if not str(data.get("prompt") or "").strip():
            raise ValidationError("task needs a non-empty 'prompt'")
        data.setdefault("id", new_id("task-"))
        try:
            return GenerativeTask.from_dict(data)
        except (TypeError, ValueError) as exc:
            raise ValidationError("invalid task: %s" % exc) from exc
    raise ValidationError("task must be a GenerativeTask, a dict or a prompt string")


class Forge:
    """Facade over storage, runtime, resources, models, sandbox, pipeline, evaluation, optimize.

    Every collaborator can be injected (tests); anything not injected is built from ``config``
    via the plugin registry. Extra keyword-only injection points beyond INTERFACES.md:
    ``evaluator``, ``reward``, ``optimizers`` (name → Optimizer), ``pipeline_factory``
    (callable taking GenerationPipeline's keyword arguments), ``registry``, ``telemetry``.
    """

    def __init__(self, config: Optional[ForgeConfig] = None, *, store: Any = None, provider: Any = None,
                 sandbox: Any = None, monitor: Any = None, admission: Any = None, artifacts: Any = None,
                 start_runtime: bool = True, evaluator: Any = None, reward: Any = None,
                 optimizers: Optional[Mapping[str, Any]] = None,
                 pipeline_factory: Optional[Callable[..., Any]] = None,
                 registry: Optional[Registry] = None, telemetry: Optional[bool] = None) -> None:
        self.config = config if config is not None else load_config()
        self.registry = registry if registry is not None else REGISTRY
        self.home = resolve_home(self.config)
        self._init_errors: Dict[str, str] = {}
        self._closed = False
        self._lock = threading.RLock()
        self._broadcast = _Broadcast()
        self._owned: List[str] = []
        self._sampler: Any = None
        self._samples_seen = 0
        self._evaluator, self._reward = evaluator, reward
        self._optimizers: Dict[str, Any] = dict(optimizers or {})
        self._owned_optimizers: set = set()
        self._pipeline_factory = pipeline_factory
        self._sandbox: Any = _SerializedSandbox(sandbox) if sandbox is not None else None

        self._load_plugins()
        # storage (required) ---------------------------------------------------
        if store is None:
            from .storage import open_store
            store = open_store(self.config)
            self._owned.append("store")
        self.store = store
        self._snapshot_config()
        # resources --------------------------------------------------------------
        self.monitor = monitor if monitor is not None else self._build_monitor()
        self.admission = admission if admission is not None else self._build_admission()
        # artifacts ----------------------------------------------------------------
        self.artifacts = artifacts if artifacts is not None else self._build_artifacts()
        # models -------------------------------------------------------------------
        self.provider = provider
        if provider is None:
            try:
                self.provider = self._create("provider", self.config.models.provider, self.config)
                self._owned.append("provider")
            except Exception as exc:
                self._init_errors["models"] = _err_text(exc)
        # runtime ------------------------------------------------------------------
        from .runtime import Runtime
        self.runtime = Runtime(self.store, admission=self.admission, config=self.config.runtime,
                               sink=self._broadcast, registry=self.registry)
        self.runtime.register_handler("pipeline.run", self._job_pipeline)
        self.runtime.register_handler("benchmark.run", self._job_benchmark)
        from ._executions import Executions
        self._executions = Executions(self.store, self.runtime)
        self.runtime.add_recovery_hook(self._executions.mark_abandoned)
        self.runtime_error: Optional[ForgeError] = None   # set in client mode
        if start_runtime:
            from .runtime import RuntimeLocked
            try:
                self.runtime.start()
            except RuntimeLocked as exc:
                # another process owns this home's runtime: act as a client that only submits
                # jobs to the store (no execution, no recovery, no duplicate telemetry)
                self.runtime_error = exc
                log.warning("runtime client mode: %s", exc.message)
        if (telemetry if telemetry is not None else start_runtime) and self.runtime_error is None:
            self._start_telemetry()

    # ================================================================= building
    def _load_plugins(self) -> None:
        for mod in self.config.plugins:
            try:
                importlib.import_module(mod)
            except Exception as exc:
                self._init_errors.setdefault("plugins", "")
                self._init_errors["plugins"] += "%s: %s; " % (mod, _err_text(exc))

    def _create(self, kind: str, name: str, *args: Any, **kwargs: Any) -> Any:
        mod = _KIND_MODULE.get(kind)
        import_error = None
        if mod:
            try:
                importlib.import_module(mod)
            except Exception as exc:  # a missing module must not crash the facade
                import_error = exc
        try:
            factory = self.registry.get(kind, name)
        except NotFound as exc:
            if import_error is not None:
                raise PluginError("%s %r unavailable: cannot import %s (%s)"
                                  % (kind, name, mod, _err_text(import_error))) from import_error
            raise exc
        return factory(*args, **kwargs)

    def _build_monitor(self) -> Any:
        try:
            return self._create("monitor", "default", self.config)
        except Exception as exc:
            self._init_errors["resources"] = _err_text(exc)
            return _BasicMonitor(str(self.home))

    def _build_admission(self) -> Any:
        try:
            res = importlib.import_module("forge.resources")
            budget = self.config.resources.budget
            if self.config.resources.auto_budget:
                from .config import explicit_budget_keys
                budget = res.derive_budget(self.hardware(), budget, explicit=explicit_budget_keys(self.config))
            return res.Governor(self.monitor, budget)
        except Exception as exc:
            self._init_errors.setdefault("resources", _err_text(exc))
            return None

    def _build_artifacts(self) -> Any:
        try:
            mod = importlib.import_module("forge.artifacts")
            root = self.home / self.config.storage.artifacts_dir
            root.mkdir(parents=True, exist_ok=True)
            return mod.FileArtifactStore(str(root), store=self.store,
                                         max_bytes=self.config.storage.max_artifact_bytes)
        except Exception as exc:
            self._init_errors["artifacts"] = _err_text(exc)
            return None

    def _limiter(self) -> Any:
        try:
            return importlib.import_module("forge.resources.limits").default_limiter()
        except Exception as exc:
            self._init_errors["limiter"] = _err_text(exc)
            return None

    @property
    def sandbox(self) -> Any:
        """The configured sandbox, created on first use. Raises ``SandboxUnavailable``."""
        with self._lock:
            if self._sandbox is None:
                try:
                    sb = self._create("sandbox", self.config.sandbox.backend, self.config,
                                      artifacts=self.artifacts, limiter=self._limiter())
                except SandboxError:
                    raise
                except Exception as exc:
                    raise SandboxUnavailable("sandbox backend %r unavailable: %s"
                                             % (self.config.sandbox.backend, _err_text(exc))) from exc
                self._sandbox = _SerializedSandbox(sb)
                self._owned.append("sandbox")
            return self._sandbox

    def _get_evaluator(self) -> Any:
        with self._lock:
            if self._evaluator is None:
                self._evaluator = self._create("evaluator", self.config.pipeline.evaluator, self.config,
                                               artifacts=self.artifacts)
            return self._evaluator

    def _get_reward(self) -> Any:
        with self._lock:
            if self._reward is None:
                self._reward = self._create("reward", self.config.pipeline.reward, self.config)
            return self._reward

    def _get_optimizer(self, strategy: Optional[str]) -> Any:
        """ONE optimizer instance per strategy name per Forge, so learning strategies (bandit)
        accumulate across tasks. Persistent state (``state_dict``) is loaded from
        ``<home>/state/<name>.json`` on creation and saved on ``close()``."""
        name = strategy or self.config.pipeline.strategy
        with self._lock:
            if name in self._optimizers:
                return self._optimizers[name]
            try:
                opt = self._create("optimizer", name, self.config)
            except NotFound as exc:
                raise ValidationError("unknown strategy %r" % name, details=exc.details) from exc
            path = self._optimizer_state_path(name)
            if hasattr(opt, "load") and hasattr(opt, "state_dict") and path.is_file():
                try:
                    opt.load(str(path))
                except Exception as exc:
                    log.warning("ignoring unreadable optimizer state %s: %s", path, exc)
            self._optimizers[name] = opt
            self._owned_optimizers.add(name)
            return opt

    def _benchmark_optimizer(self, strategy: Optional[str]) -> Dict[str, Any]:
        """``run_suite`` arguments that give a benchmark its own optimizer.

        Never the cached one from ``_get_optimizer``: jobs run at the same time, and what a bandit learned
        elsewhere (or saved under ``<home>/state``) must not leak into an experiment.
        """
        name = strategy or self.config.pipeline.strategy
        with self._lock:
            if name in self._optimizers and name not in self._owned_optimizers:
                return {"optimizer": self._optimizers[name]}         # supplied by the caller; needs fresh()

        def build() -> Any:
            try:
                return self._create("optimizer", name, self.config)
            except NotFound as exc:
                raise ValidationError("unknown strategy %r" % name, details=exc.details) from exc
        return {"optimizer_factory": build}

    def _optimizer_state_path(self, name: str) -> Path:
        fname = "bandit.json" if name == "bandit" else "%s.json" % re.sub(r"[^A-Za-z0-9_.-]", "_", name)
        return self.home / "state" / fname

    def _save_optimizer_state(self) -> None:
        for name in sorted(self._owned_optimizers):
            opt = self._optimizers.get(name)
            if opt is None or not (hasattr(opt, "save") and hasattr(opt, "state_dict")):
                continue
            try:
                opt.save(str(self._optimizer_state_path(name)))
            except Exception:
                log.warning("could not save optimizer state for %s", name, exc_info=True)

    def _require_provider(self) -> Any:
        if self.provider is None:
            raise ModelUnavailable("model provider %r unavailable: %s"
                                   % (self.config.models.provider, self._init_errors.get("models", "unknown")))
        return self.provider

    def _check_provider(self) -> None:
        """Raise ``ModelUnavailable`` if there is no provider or its health check fails."""
        provider = self._require_provider()
        try:
            h = dict(provider.health() or {})
        except ForgeError as exc:
            if isinstance(exc, ModelUnavailable):
                raise ModelUnavailable(_scrub(exc.message)) from None
            return  # other provider errors surface from the run itself
        except Exception:
            return
        if not h.get("ok", True):
            raise ModelUnavailable("model provider %r is not available: %s"
                                   % (getattr(provider, "name", self.config.models.provider),
                                      _scrub(str(h.get("error") or "health check failed"))))

    def _make_pipeline(self, *, model: Optional[str] = None, cancel: Optional[Callable[[], bool]] = None,
                       sink: Any = None) -> Any:
        kwargs = dict(provider=self._require_provider(), sandbox=self.sandbox, evaluator=self._get_evaluator(),
                      reward=self._get_reward(), config=self.config,
                      model=model or self.config.models.default_model, admission=self.admission,
                      sink=sink, cancel=cancel)
        if self._pipeline_factory is not None:
            return self._pipeline_factory(**kwargs)
        try:
            mod = importlib.import_module("forge.pipeline")
        except Exception as exc:
            raise PipelineError("forge.pipeline unavailable: %s" % _err_text(exc)) from exc
        return mod.GenerationPipeline(**kwargs)

    def _snapshot_config(self) -> None:
        try:
            data = redact(self.config)
            last = self.store.list_config_snapshots(1)
            if not last or last[0]["config"] != data:
                self.store.add_config_snapshot(data, note="open")
        except Exception as exc:  # pragma: no cover - non-fatal
            log.warning("config snapshot failed: %s", exc)

    def _start_telemetry(self) -> None:
        try:
            res = importlib.import_module("forge.resources")
            self._sampler = res.TelemetrySampler(self.monitor, interval_s=self.config.resources.sample_interval_s,
                                                 on_sample=self._on_sample)
            self._sampler.start()
        except Exception as exc:
            self._sampler = None
            self._init_errors["telemetry"] = _err_text(exc)

    def _on_sample(self, snap: ResourceSnapshot) -> None:
        try:
            self.store.add_resource_sample(snap)
            self._samples_seen += 1
            if self._samples_seen % 300 == 1:
                self.store.prune(time.time() - self.config.resources.history_retention_s)
        except Exception:
            log.debug("telemetry sample not stored", exc_info=True)

    # ============================================================ observability
    def subscribe(self, fn: Callable[[Event], None]) -> None:
        """Receive every runtime/pipeline event in-process (callback must be fast, never block)."""
        self._broadcast.add(fn)

    def unsubscribe(self, fn: Callable[[Event], None]) -> None:
        self._broadcast.remove(fn)

    def health(self) -> Dict[str, Any]:
        """Per-component ``{"ok", "error", "details"}``; never raises."""
        out: Dict[str, Any] = {}

        def check(name: str, fn: Callable[[], Dict[str, Any]]) -> None:
            try:
                out[name] = fn()
            except Exception as exc:
                out[name] = _status(False, _err_text(exc))

        check("storage", self._health_storage)
        check("resources", self._health_resources)
        check("models", self._health_models)
        check("sandbox", self._health_sandbox)
        check("evaluation", self._health_evaluation)
        check("optimize", self._health_optimize)
        check("runtime", self._health_runtime)
        from . import __version__
        out["overall"] = _status(all(out[c]["ok"] for c in COMPONENTS), None, version=__version__,
                                 contract=CONTRACT_VERSION, home=str(self.home),
                                 init_errors=dict(self._init_errors))
        return out

    @property
    def client_mode(self) -> bool:
        """True when another process holds this home's runtime lock (jobs are only submitted)."""
        return self.runtime_error is not None

    def _health_runtime(self) -> Dict[str, Any]:
        stats = self.runtime.stats()
        common = dict(handlers=self.runtime.handler_kinds(), lock=self.runtime.lock_path, **stats)
        if self.client_mode:
            holder = dict(getattr(self.runtime_error, "details", {}).get("holder") or {})
            return _status(True, None, mode="client", holder=holder,
                           note="jobs are executed by the process holding the runtime lock", **common)
        if self.runtime.started:
            return _status(True, None, mode="runtime", **common)
        return _status(False, "not started", mode="stopped", **common)

    def _health_storage(self) -> Dict[str, Any]:
        self.store.list_jobs(limit=1)
        details: Dict[str, Any] = {"path": getattr(self.store, "path", None)}
        if hasattr(self.store, "schema_version"):
            details["schema_version"] = self.store.schema_version()
        return _status(True, **details)

    def _health_resources(self) -> Dict[str, Any]:
        snap = self.monitor.snapshot()
        err = self._init_errors.get("resources")
        details: Dict[str, Any] = {"mem_available": snap.mem_available, "cpu_busy_pct": snap.cpu_busy_pct,
                                   "source": snap.source, "admission": self.admission is not None,
                                   "telemetry": self._sampler is not None}
        if self.admission is not None and hasattr(self.admission, "pressure"):
            details["pressure"] = self.admission.pressure()
            if details["pressure"] == "critical":
                details["warning"] = ("not enough free memory: %.1f GiB available, FORGE keeps %.1f GiB free; close other programs"
                                      % (snap.mem_available / 2**30, self.admission.budget.min_free_memory_bytes / 2**30))
        if "telemetry" in self._init_errors:
            details["telemetry_error"] = self._init_errors["telemetry"]
        return _status(err is None, err, **details)

    def _health_models(self) -> Dict[str, Any]:
        if self.provider is None:
            return _status(False, self._init_errors.get("models", "no provider"), provider=self.config.models.provider)
        h = dict(self.provider.health() or {})
        ok = bool(h.pop("ok", False))
        err = h.pop("error", None)
        details = {k: (_scrub(v) if isinstance(v, str) else v) for k, v in h.items()}  # ours win on clashes
        err = _scrub(str(err)) if err else err
        details.update(provider=getattr(self.provider, "name", self.config.models.provider),
                       default_model=self.config.models.default_model)
        return _status(ok, None if ok else (str(err) if err else "provider not healthy"), **details)

    def _health_sandbox(self) -> Dict[str, Any]:
        sb = self.sandbox
        ok = sb.available()
        details: Dict[str, Any] = {"backend": getattr(sb, "name", self.config.sandbox.backend),
                                   "artifacts": self.artifacts is not None}
        if "limiter" in self._init_errors:
            details["limiter_error"] = self._init_errors["limiter"]
        return _status(ok, None if ok else "sandbox backend not available", **details)

    def _health_evaluation(self) -> Dict[str, Any]:
        ev = self._get_evaluator()
        self._get_reward()
        suites: List[str] = []
        try:
            suites = list(importlib.import_module("forge.evaluation").list_suites())
        except Exception:
            pass
        return _status(True, evaluator=getattr(ev, "name", "?"), reward=self.config.pipeline.reward, suites=suites)

    def _health_optimize(self) -> Dict[str, Any]:
        opt = self._get_optimizer(None)
        names = sorted(set(self.registry.names("optimizer")) | set(self._optimizers))
        return _status(True, strategy=getattr(opt, "name", self.config.pipeline.strategy), available=names)

    # ================================================================ resources
    def hardware(self) -> HardwareProfile:
        hw = self.monitor.hardware()
        if hw.tier == "unknown":
            try:
                hw.tier = importlib.import_module("forge.resources").classify_tier(hw)
            except Exception:
                pass
        return hw

    def resources(self) -> ResourceSnapshot:
        if self._sampler is not None:
            try:
                latest = self._sampler.latest()
                if latest is not None and time.time() - latest.timestamp < 5 * self.config.resources.sample_interval_s:
                    return latest
            except Exception:
                pass
        return self.monitor.snapshot()

    def resource_history(self, *, since: float = 0.0, limit: int = 600) -> List[ResourceSnapshot]:
        return self.store.list_resource_samples(since=since, limit=limit)

    def budget(self) -> Dict[str, Any]:
        b = getattr(self.admission, "budget", None) or self.config.resources.budget
        out = b.to_dict()
        if self.admission is not None and hasattr(self.admission, "outstanding"):
            try:
                out["outstanding"] = self.admission.outstanding()
            except Exception:
                pass
        return out

    # =================================================================== models
    def models(self) -> List[ModelInfo]:
        provider = self._require_provider()
        try:
            infos = list(provider.list_models())
        except ForgeError:
            raise
        except Exception as exc:
            raise ModelUnavailable("listing models failed: %s" % _err_text(exc)) from exc
        for info in infos:
            try:
                self.store.put_model(info)
            except ForgeError:
                pass
        return infos

    def model(self, name: str) -> ModelInfo:
        return self._require_provider().describe(name)

    def load_model(self, name: str) -> None:
        self._require_provider().load(name)

    def unload_model(self, name: str) -> None:
        self._require_provider().unload(name)

    def loaded_models(self) -> List[str]:
        return list(self._require_provider().loaded_models())

    # ================================================================= pipeline
    def _execute(self, task: GenerativeTask, *, strategy: Optional[str], budget: Optional[int],
                 model: Optional[str], run_id: str, job_id: Optional[str],
                 cancel: Optional[Callable[[], bool]]) -> PipelineRun:
        self._check_provider()  # fail fast with ModelUnavailable before building anything else
        strategy = strategy or self.config.pipeline.strategy
        # E15: fall back to config.pipeline.budget rather than passing None (not every optimizer
        # honours the v1.1 "None = optimizer default" rule)
        budget = int(budget) if budget is not None else int(self.config.pipeline.budget)
        if budget < 1:
            raise ValidationError("budget must be >= 1")
        model = model or self.config.models.default_model
        sink = _StoreSink(self.store, self._broadcast, job_id=job_id, run_id=run_id)
        optimizer = self._get_optimizer(strategy)
        pipeline = self._make_pipeline(model=model, cancel=cancel, sink=sink)
        sink.emit(Event(kind="run.start", data={"task_id": task.id, "strategy": strategy, "budget": budget,
                                                "model": model}))
        started = now()
        try:
            run = optimizer.optimize(task, pipeline, budget=budget, run_id=run_id, sink=sink, cancel=cancel)
        except ForgeError as exc:
            sink.emit(Event(kind="run.error", level="error", data=exc.to_dict()))
            raise
        except Exception as exc:
            err = OptimizationError("optimizer %r failed: %s" % (strategy, _err_text(exc)))
            sink.emit(Event(kind="run.error", level="error", data=err.to_dict()))
            raise err from exc
        run.id = run.id or run_id
        run.job_id = job_id
        run.strategy = run.strategy or strategy
        run.started_at = run.started_at or started
        run.finished_at = run.finished_at or now()
        for k, v in (("model", model), ("provider", getattr(self.provider, "name", "")), ("budget", budget),
                     ("strategy", strategy)):
            run.config.setdefault(k, v)
        self.store.put_run(run)
        failure = _all_generate_unavailable(run)
        if failure is not None:
            sink.emit(Event(kind="run.error", level="error", data=failure.to_dict()))
            raise failure
        best = run.best
        sink.emit(Event(kind="run.end", data={"best_id": run.best_id, "best_reward": best.reward if best else 0.0,
                                              "candidates": len(run.candidates),
                                              "cancelled": bool(run.config.get("cancelled"))}))
        return run

    def run_task(self, task: Any, *, strategy: Optional[str] = None, budget: Optional[int] = None,
                 model: Optional[str] = None, cancel: Optional[Callable[[], bool]] = None) -> PipelineRun:
        """Run a task synchronously and store the resulting ``PipelineRun``.

        In client mode (another process holds this home's runtime lock) the task is NOT executed
        here: it is submitted as a job to the lock holder and awaited, so every model load and browser
        stays under ONE governor and the machine-wide budget holds (QA P2-1).
        """
        t = _coerce_task(task)
        if self.client_mode:
            return self._run_via_owner(t, strategy=strategy, budget=budget, model=model, cancel=cancel)
        return self._execute(t, strategy=strategy, budget=budget, model=model, run_id=new_id("run-"),
                             job_id=None, cancel=cancel)

    def _run_via_owner(self, task: GenerativeTask, *, strategy: Optional[str], budget: Optional[int],
                       model: Optional[str], cancel: Optional[Callable[[], bool]],
                       poll_s: float = 0.2) -> PipelineRun:
        from forge.contracts import errors as _errors
        job = self.submit_task(task, strategy=strategy, budget=budget, model=model)
        cancel_sent = False
        while True:
            rec = self.store.get_job(job.id)
            if rec.state.terminal:
                break
            if cancel is not None and not cancel_sent and cancel():
                self.cancel(job.id)
                cancel_sent = True
            time.sleep(poll_s)
        if rec.state is JobState.SUCCEEDED and rec.result and rec.result.get("run_id"):
            return self.store.get_run(rec.result["run_id"])
        err = rec.error or {}
        code = err.get("code", "runtime_error")
        cls = next((c for c in vars(_errors).values()
                    if isinstance(c, type) and issubclass(c, _errors.ForgeError) and c.code == code),
                   _errors.RuntimeFailure)
        exc = cls.__new__(cls)
        _errors.ForgeError.__init__(exc, err.get("message") or "job %s ended %s" % (job.id, rec.state.value),
                                    details=dict(err.get("details") or {}, job_id=job.id))
        raise exc

    def submit_task(self, task: Any, *, strategy: Optional[str] = None, budget: Optional[int] = None,
                    model: Optional[str] = None, priority: int = 0, timeout_s: Optional[float] = None,
                    max_attempts: int = 1, depends_on: Iterable[str] = ()) -> JobRecord:
        """Queue a ``pipeline.run`` job; returns immediately."""
        t = _coerce_task(task)
        if budget is not None and int(budget) < 1:
            raise ValidationError("budget must be >= 1")
        spec = JobSpec(kind="pipeline.run", name="run %s" % t.id,
                       params={"task": t.to_dict(), "strategy": strategy, "budget": budget, "model": model},
                       priority=priority, resources=ResourceRequest(**_COORDINATOR), depends_on=list(depends_on),
                       max_attempts=max_attempts, timeout_s=timeout_s, tags=["pipeline"])
        return self.runtime.submit(spec)

    def _job_pipeline(self, ctx: Any, spec: JobSpec) -> Dict[str, Any]:
        p = spec.params
        task = _coerce_task(p.get("task"))
        ckpt = ctx.last_checkpoint() or {}
        run_id = ckpt.get("run_id") or p.get("run_id") or new_id("run-")
        ctx.checkpoint({"run_id": run_id, "task_id": task.id})
        run = self._execute(task, strategy=p.get("strategy"), budget=p.get("budget"), model=p.get("model"),
                            run_id=run_id, job_id=ctx.job_id, cancel=ctx.cancelled)
        best = run.best
        result = {"run_id": run.id, "best_reward": best.reward if best else 0.0, "best_id": run.best_id}
        if run.config.get("cancelled"):
            # v1.1: optimizers RETURN a partial run on cancel; it is already stored by _execute
            raise JobCancelled("job %s cancelled; partial run %s stored" % (ctx.job_id, run.id),
                               details=result)
        ctx.raise_if_cancelled()
        return result

    # ================================================================ benchmarks
    def benchmark(self, suite: str, *, strategy: Optional[str] = None, budget: int = 1, repetitions: int = 1,
                  model: Optional[str] = None, name: str = "", results_dir: Optional[str] = None,
                  cancel: Optional[Callable[[], bool]] = None, job_id: Optional[str] = None,
                  attempt: Optional[int] = None, replication: Optional[str] = None) -> ExperimentRecord:
        try:
            ev = importlib.import_module("forge.evaluation")
        except Exception as exc:
            raise PluginError("forge.evaluation unavailable: %s" % _err_text(exc)) from exc
        if budget < 1 or repetitions < 1:
            raise ValidationError("budget and repetitions must be >= 1")
        suite_obj = ev.load_suite(suite)
        orig_model, model = model, model or self.config.models.default_model
        sink = _StoreSink(self.store, self._broadcast, job_id=job_id)
        pipeline = self._make_pipeline(model=model, cancel=cancel, sink=sink)
        own = self._benchmark_optimizer(strategy)
        model_info = None
        try:
            model_info = self.provider.describe(model)
        except Exception:
            pass
        provider_name = getattr(self.provider, "name", self.config.models.provider)
        cfg = {"strategy": strategy or self.config.pipeline.strategy, "budget": budget, "model": model,
               "provider": provider_name, "forge": redact(self.config),
               # as asked, before defaults were filled in; run_suite moves it into the manifest
               "requested": {"suite": suite if suite in ev.list_suites() else "file", "strategy": strategy, "budget": budget,
                             "repetitions": repetitions, "model": orig_model}}
        out_dir = results_dir if results_dir is not None else str(self.home / "results")
        with self._executions.running(job_id, attempt) as execution:
            cfg["execution"] = execution
            return ev.run_suite(pipeline, suite_obj, store=self.store, budget=budget,
                                repetitions=repetitions, name=name or suite_obj.name, config=cfg,
                                hardware=self.hardware(), model_info=model_info,
                                simulated=str(provider_name).startswith(_SIMULATED_PROVIDERS),
                                results_dir=out_dir, sink=sink, cancel=cancel, replication=replication, **own)

    def submit_benchmark(self, suite: str, *, strategy: Optional[str] = None, budget: int = 1,
                         repetitions: int = 1, model: Optional[str] = None, priority: int = 0,
                         replication: Optional[str] = None) -> JobRecord:
        spec = JobSpec(kind="benchmark.run", name="bench %s" % suite,
                       params={"suite": suite, "strategy": strategy, "budget": budget,
                               "repetitions": repetitions, "model": model, "replication": replication},
                       priority=priority, resources=ResourceRequest(**_COORDINATOR), tags=["benchmark"])
        return self.runtime.submit(spec)

    def _job_benchmark(self, ctx: Any, spec: JobSpec) -> Dict[str, Any]:
        p = spec.params
        if ctx.attempt > 1:
            self._executions.mark_abandoned()     # in case the store refused it during recovery
        exp = self.benchmark(p["suite"], strategy=p.get("strategy"), budget=int(p.get("budget") or 1),
                             repetitions=int(p.get("repetitions") or 1), model=p.get("model"),
                             cancel=ctx.cancelled, job_id=ctx.job_id, replication=p.get("replication"),
                             attempt=ctx.attempt)
        ctx.raise_if_cancelled()
        return {"experiment_id": exp.id, "status": exp.status, "summary": exp.summary}

    def suites(self) -> List[str]:
        try:
            return list(importlib.import_module("forge.evaluation").list_suites())
        except ImportError as exc:
            raise PluginError("forge.evaluation unavailable: %s" % exc) from exc

    def experiments(self, limit: int = 100) -> List[ExperimentRecord]:
        return self.store.list_experiments(limit=limit)

    def experiment(self, exp_id: str) -> ExperimentRecord:
        return self.store.get_experiment(exp_id)

    def trials(self, exp_id: str) -> List[TrialRecord]:
        return self.store.list_trials(exp_id)

    # ===================================================================== jobs
    def jobs(self, *, state: Any = None, states: Optional[Iterable[Any]] = None, kind: Optional[str] = None,
             limit: int = 100, offset: int = 0) -> List[JobRecord]:
        st = list(states) if states is not None else ([state] if state else None)
        try:
            st_enum = [JobState(s) for s in st] if st is not None else None
        except ValueError as exc:
            raise ValidationError("unknown job state: %s" % exc) from exc
        if kind is not None and hasattr(self.store, "list_jobs"):
            try:
                return self.store.list_jobs(states=st_enum, limit=limit, offset=offset, kind=kind)
            except TypeError:
                return [j for j in self.store.list_jobs(states=st_enum, limit=limit, offset=offset)
                        if j.spec.kind == kind]
        return self.store.list_jobs(states=st_enum, limit=limit, offset=offset)

    def job(self, job_id: str) -> JobRecord:
        return self.store.get_job(job_id)

    def submit(self, spec: JobSpec) -> JobRecord:
        return self.runtime.submit(spec)

    def cancel(self, job_id: str) -> JobRecord:
        return self.runtime.cancel(job_id)

    def wait(self, job_id: str, timeout: Optional[float] = None) -> JobRecord:
        return self.runtime.wait(job_id, timeout)

    # ===================================================================== runs
    def runs(self, *, task_id: Optional[str] = None, job_id: Optional[str] = None, limit: int = 100) -> List[PipelineRun]:
        if job_id is not None:
            return self.store.list_runs(task_id=task_id, limit=limit, job_id=job_id)
        return self.store.list_runs(task_id=task_id, limit=limit)

    def run(self, run_id: str) -> PipelineRun:
        return self.store.get_run(run_id)

    def events(self, *, job_id: Optional[str] = None, run_id: Optional[str] = None, since_id: int = 0,
               kinds: Optional[Iterable[str]] = None, kind: Optional[str] = None, limit: int = 500) -> List[Event]:
        if kind and kinds is None:
            kinds = [kind]
        return self.store.list_events(job_id=job_id, run_id=run_id, since_id=since_id, kinds=kinds, limit=limit)

    # ================================================================ artifacts
    def artifact(self, artifact_id: str) -> ArtifactRef:
        if not isinstance(artifact_id, str) or not _ARTIFACT_ID.match(artifact_id):
            raise ValidationError("invalid artifact id")
        if self.artifacts is None:
            raise NotFound("artifact store unavailable")
        return self.artifacts.get(artifact_id)

    def artifact_uses(self, artifact_id: str) -> List[Dict[str, Any]]:
        """Every recorded use of an artifact, oldest first; ``artifact()`` describes only the last one."""
        ref = self.artifact(artifact_id)
        if hasattr(self.artifacts, "uses"):
            return self.artifacts.uses(artifact_id)
        return [{"used_at": None, "kind": ref.kind, "mime": ref.mime, "meta": dict(ref.meta)}]

    def artifact_bytes(self, artifact_id: str) -> bytes:
        self.artifact(artifact_id)
        return self.artifacts.read_bytes(artifact_id)

    # ================================================================ lifecycle
    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        if self._sampler is not None:
            try:
                self._sampler.stop(timeout=5.0)
            except Exception:
                log.warning("telemetry stop failed", exc_info=True)
        try:
            self.runtime.stop(timeout=10.0)
        except Exception:
            log.warning("runtime stop failed", exc_info=True)
        self._save_optimizer_state()
        if "sandbox" in self._owned and self._sandbox is not None:
            try:
                self._sandbox.close()
            except Exception:
                log.warning("sandbox close failed", exc_info=True)
        if "provider" in self._owned and hasattr(self.provider, "close"):
            try:
                self.provider.close()
            except Exception:
                pass
        if "store" in self._owned:
            self.store.close()

    def __enter__(self) -> "Forge":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


_FORGE_KWARGS = ("store", "provider", "sandbox", "monitor", "admission", "artifacts", "start_runtime",
                 "evaluator", "reward", "optimizers", "pipeline_factory", "registry", "telemetry")


def open_forge(config_path: Optional[str] = None, **overrides: Any) -> Forge:
    """Load config (file < env < ``overrides``) and open a ``Forge``.

    Overrides use dotted or ``__`` keys (``runtime__workers=1``), section dicts
    (``models={"provider": "scripted"}``) or ``home=...``. Component keyword arguments of
    ``Forge`` (``start_runtime``, ``provider``, ...) are passed through.
    """
    kwargs = {k: overrides.pop(k) for k in list(overrides) if k in _FORGE_KWARGS}
    cfg = load_config(config_path, overrides=overrides or None)
    return Forge(cfg, **kwargs)
