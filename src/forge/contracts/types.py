"""FORGE shared data types (contract v1).

Plain dataclasses, standard library only. All types serialise with ``to_dict`` and
round-trip with ``from_dict`` so they can be stored as JSON in SQLite and sent over
the dashboard HTTP API.

Units are part of the contract:
  * memory / disk: bytes (int)
  * time: seconds (float); timestamps are POSIX seconds UTC (float)
  * CPU: ``cpu_cores`` = core-equivalents (cpu_seconds / wall_seconds), NOT percent
"""
from __future__ import annotations

import dataclasses
import enum
import math
import time
import typing
import uuid
from dataclasses import dataclass, field
from .errors import ValidationError
from typing import Any, Dict, List, Mapping, Optional, Tuple, Type, TypeVar

CONTRACT_VERSION = "1.4"

T = TypeVar("T")


def new_id(prefix: str = "") -> str:
    """Sortable-enough unique id: ``<prefix><unix ms hex>-<random hex>``."""
    return "%s%011x-%s" % (prefix, int(time.time() * 1000), uuid.uuid4().hex[:12])


def now() -> float:
    return time.time()


def _to_jsonable(v: Any) -> Any:
    if dataclasses.is_dataclass(v) and not isinstance(v, type):
        return {f.name: _to_jsonable(getattr(v, f.name)) for f in dataclasses.fields(v)}
    if isinstance(v, enum.Enum):
        return v.value
    if isinstance(v, float) and not math.isfinite(v):
        return None                                   # strict JSON: no NaN/Infinity (CR-05)
    if isinstance(v, (list, tuple)):
        return [_to_jsonable(x) for x in v]
    if isinstance(v, (set, frozenset)):
        return sorted(_to_jsonable(x) for x in v)
    if isinstance(v, dict):
        return {_key(k): _to_jsonable(x) for k, x in v.items()}
    if isinstance(v, bytes):
        raise TypeError("bytes are not JSON-serialisable; store them as an artifact")
    return v


def _key(k: Any) -> str:
    return str(k.value) if isinstance(k, enum.Enum) else str(k)   # CR-01


class Serializable:
    """Mixin: ``to_dict`` / ``from_dict`` for nested contract dataclasses.

    ``from_dict`` resolves real type hints, so nested dataclasses, enums, Optional[...],
    List[...], Dict[str, ...], Set and Tuple all round-trip. Unknown keys are ignored
    (forward compatibility with newer stored records). It is also a validator: malformed input
    (missing required fields, wrong scalar types, a string where a list is expected, None for a
    required value, bad enum values) raises ``ValidationError`` (CR-02..CR-04).
    """

    def to_dict(self) -> dict:
        return _to_jsonable(self)

    @classmethod
    def from_dict(cls: Type[T], data: Mapping[str, Any]) -> T:
        if isinstance(data, cls):
            return data  # type: ignore[return-value]
        if not isinstance(data, Mapping):
            raise ValidationError("%s expects an object, got %s" % (cls.__name__, type(data).__name__))
        hints = _hints(cls)
        kwargs = {}
        try:
            for f in dataclasses.fields(cls):  # type: ignore[arg-type]
                if f.name in data:
                    try:
                        kwargs[f.name] = _coerce(hints.get(f.name, Any), data[f.name])
                    except ValidationError:
                        raise
                    except (TypeError, ValueError) as exc:
                        raise ValidationError("%s.%s: %s" % (cls.__name__, f.name, exc),
                                              details={"field": f.name}) from exc
            return cls(**kwargs)  # type: ignore[call-arg]
        except TypeError as exc:
            raise ValidationError("%s: %s" % (cls.__name__, exc)) from exc


_HINT_CACHE: Dict[type, Dict[str, Any]] = {}


def _hints(cls: type) -> Dict[str, Any]:
    h = _HINT_CACHE.get(cls)
    if h is None:
        h = typing.get_type_hints(cls)
        _HINT_CACHE[cls] = h
    return h


_TRUE = {"true", "1", "yes", "on"}
_FALSE = {"false", "0", "no", "off"}


def _coerce(tp: Any, value: Any) -> Any:
    if tp is Any:
        return value
    origin = typing.get_origin(tp)
    args = typing.get_args(tp)
    if origin is typing.Union:
        if value is None:
            if type(None) in args:
                return None
            raise ValueError("null is not allowed")
        last: Optional[Exception] = None
        for a in (a for a in args if a is not type(None)):
            try:
                return _coerce(a, value)
            except (TypeError, ValueError) as exc:
                last = exc
        raise ValueError(str(last) if last else "no matching type")
    if value is None:
        raise ValueError("null is not allowed for %s" % getattr(tp, "__name__", tp))
    if origin in (list, List, set, frozenset, tuple):
        if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple, set, frozenset)):
            raise ValueError("expected a list, got %s" % type(value).__name__)
        et = args[0] if args and args[-1] is not Ellipsis else (args[0] if args else Any)
        items = [_coerce(et, x) for x in value]
        if origin in (set, frozenset):
            return set(items)
        return tuple(items) if origin is tuple else items
    if origin in (dict, Dict):
        if not isinstance(value, Mapping):
            raise ValueError("expected an object, got %s" % type(value).__name__)
        vt = args[1] if len(args) == 2 else Any
        return {k: _coerce(vt, v) for k, v in value.items()}
    if isinstance(tp, type):
        if issubclass(tp, enum.Enum):
            return tp(value)
        if dataclasses.is_dataclass(tp):
            if not isinstance(value, Mapping):
                if isinstance(value, tp):
                    return value
                raise ValueError("expected an object for %s" % tp.__name__)
            return tp.from_dict(value) if hasattr(tp, "from_dict") else tp(**value)
        if tp is bool:
            if isinstance(value, bool):
                return value
            if isinstance(value, str) and value.strip().lower() in _TRUE | _FALSE:
                return value.strip().lower() in _TRUE
            raise ValueError("expected a boolean, got %r" % (value,))
        if tp is int:
            if isinstance(value, int) and not isinstance(value, bool):
                return value
            if isinstance(value, float) and value.is_integer():
                return int(value)
            raise ValueError("expected an integer, got %r" % (value,))
        if tp is float:
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return value
            raise ValueError("expected a number, got %r" % (value,))
    return value


# =============================================================== resources
@dataclass
class ResourceSnapshot(Serializable):
    """Point-in-time view of the machine. Fields that a platform cannot provide are None."""
    timestamp: float = field(default_factory=now)
    cpu_logical: int = 1
    cpu_physical: Optional[int] = None
    cpu_busy_pct: Optional[float] = None          # system-wide, 0..100, over the last sample window
    mem_total: int = 0
    mem_available: int = 0
    mem_load_pct: Optional[float] = None
    swap_total: Optional[int] = None
    swap_free: Optional[int] = None
    disk_total: Optional[int] = None
    disk_free: Optional[int] = None
    on_battery: Optional[bool] = None
    battery_pct: Optional[int] = None
    process_rss: Optional[int] = None             # FORGE's own process
    process_peak_rss: Optional[int] = None        # kernel-maintained peak, not polled
    gpu: Optional[Dict[str, Any]] = None          # informational only; never required
    source: str = ""                              # e.g. "winapi", "procfs", "psutil"


@dataclass
class HardwareProfile(Serializable):
    """Static description of the host, recorded with every benchmark."""
    os: str = ""
    os_version: str = ""
    machine: str = ""
    cpu_model: str = ""
    cpu_logical: int = 1
    cpu_physical: Optional[int] = None
    mem_total: int = 0
    disk_total: Optional[int] = None
    python: str = ""
    gpus: List[Dict[str, Any]] = field(default_factory=list)
    tier: str = "unknown"                         # "minimal" | "low" | "standard" | "high"
    notes: List[str] = field(default_factory=list)


@dataclass
class ResourceRequest(Serializable):
    """What a unit of work expects to need. Estimates, used for admission."""
    memory_bytes: int = 256 * 1024 * 1024
    cpu_cores: float = 1.0
    expected_wall_s: Optional[float] = None
    exclusive: bool = False                       # e.g. a model load that should run alone
    tag: str = ""                                 # "model", "browser", "eval", ...


@dataclass
class ResourceBudget(Serializable):
    """Global limits FORGE must stay within. None = no explicit limit."""
    max_memory_bytes: Optional[int] = None        # total FORGE-attributed memory
    min_free_memory_bytes: int = 1024 * 1024 * 1024
    max_cpu_cores: Optional[float] = None
    max_concurrency: int = 2
    max_browser_instances: int = 1
    max_loaded_models: int = 1
    pause_on_battery: bool = False


@dataclass
class AdmissionDecision(Serializable):
    admitted: bool
    reason: str = ""
    retry_after_s: Optional[float] = None
    ticket: Optional[str] = None                  # pass to release()
    degraded: bool = False                        # admitted with reduced parameters
    adjustments: Dict[str, Any] = field(default_factory=dict)  # keys: "num_threads", "pressure", "max_parallel"


@dataclass
class ProcessLimits(Serializable):
    """Limits applied to an isolated child process tree.

    Per M0 evidence: memory via Job Object/rlimit is enforced; CPU-time is enforced by a
    job-wide limit set before assignment PLUS a supervisor poll; wall timeout always by host.
    """
    memory_bytes: Optional[int] = None
    cpu_time_s: Optional[float] = None
    cpu_rate_cores: Optional[float] = None
    wall_timeout_s: float = 30.0
    max_processes: Optional[int] = None
    kill_on_close: bool = True
    job_memory_bytes: Optional[int] = None        # cap on the whole process tree (Windows job-wide)
    posix_rlimit_as: bool = False                 # apply RLIMIT_AS on POSIX (breaks Chromium; off by default)


@dataclass
class LimitedRunResult(Serializable):
    exit_code: Optional[int]
    wall_s: float
    cpu_s: Optional[float] = None
    peak_memory_bytes: Optional[int] = None       # Windows: job peak COMMIT; POSIX: peak RSS (polled)
    killed_by: Optional[str] = None               # None | "wall_timeout" | "cpu_time" | "memory" | "cancel"
    memory_limit_hits: Optional[int] = None       # allocation failures reported by the OS limit
    stdout: str = ""
    stderr: str = ""
    limits_applied: Dict[str, Any] = field(default_factory=dict)


# ================================================================== runtime
class JobState(str, enum.Enum):
    PENDING = "pending"          # created, dependencies not yet satisfied
    QUEUED = "queued"            # ready, waiting for admission / a worker
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"  # process died while RUNNING; recovery decides

    @property
    def terminal(self) -> bool:
        return self in (JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED)


@dataclass
class JobSpec(Serializable):
    kind: str                                     # registered job handler name, e.g. "pipeline.run"
    params: Dict[str, Any] = field(default_factory=dict)
    name: str = ""
    priority: int = 0                             # higher runs first
    resources: ResourceRequest = field(default_factory=ResourceRequest)
    depends_on: List[str] = field(default_factory=list)
    max_attempts: int = 1
    timeout_s: Optional[float] = None
    tags: List[str] = field(default_factory=list)


@dataclass
class JobRecord(Serializable):
    id: str
    spec: JobSpec
    state: JobState = JobState.PENDING
    attempts: int = 0
    created_at: float = field(default_factory=now)
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    result: Optional[Dict[str, Any]] = None
    error: Optional[Dict[str, Any]] = None        # ForgeError.to_dict()
    checkpoint: Optional[Dict[str, Any]] = None   # last saved progress, for resume
    progress: float = 0.0                         # 0..1
    cancel_requested: bool = False


@dataclass
class Event(Serializable):
    """Observability event. Emitted by every stage; stored and streamed to the dashboard."""
    kind: str                                     # "job.state", "stage.start", "stage.end", "resource.sample", "log", ...
    data: Dict[str, Any] = field(default_factory=dict)
    job_id: Optional[str] = None
    run_id: Optional[str] = None
    stage: Optional[str] = None
    level: str = "info"
    timestamp: float = field(default_factory=now)
    id: Optional[int] = None                      # assigned by the store


# =================================================================== models
@dataclass
class ModelInfo(Serializable):
    name: str                                     # provider-local name, e.g. "qwen2.5-coder:1.5b"
    provider: str                                 # "ollama", "scripted", ...
    family: str = ""
    parameter_size: str = ""                      # as reported, e.g. "1.5B"
    quantization: str = ""                        # e.g. "Q4_K_M"
    size_bytes: Optional[int] = None              # on-disk size
    est_memory_bytes: Optional[int] = None        # estimated RAM to load
    context_length: Optional[int] = None
    capabilities: List[str] = field(default_factory=list)   # "completion", "code", "vision", "embedding"
    digest: str = ""
    loaded: bool = False
    details: Dict[str, Any] = field(default_factory=dict)


@dataclass
class GenerationRequest(Serializable):
    model: str
    prompt: str
    system: str = ""
    temperature: float = 0.2
    top_p: Optional[float] = None
    seed: Optional[int] = None
    max_tokens: int = 1024
    stop: List[str] = field(default_factory=list)
    images: List[str] = field(default_factory=list)  # artifact ids or file paths (never raw bytes)
    num_threads: Optional[int] = None             # CPU threads hint; set by resource governor
    timeout_s: float = 300.0
    keep_alive_s: Optional[float] = None
    options: Dict[str, Any] = field(default_factory=dict)


@dataclass
class GenerationResult(Serializable):
    text: str
    model: str
    provider: str
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    total_s: float = 0.0
    load_s: Optional[float] = None
    prompt_eval_s: Optional[float] = None
    eval_s: Optional[float] = None
    tokens_per_s: Optional[float] = None
    finish_reason: str = ""                       # "stop", "length", "timeout", ...
    meta: Dict[str, Any] = field(default_factory=dict)


# ================================================================ artifacts
@dataclass
class ArtifactRef(Serializable):
    id: str                                       # sha256 hex of content
    kind: str                                     # "screenshot", "code", "html", "log", "report", ...
    mime: str = "application/octet-stream"
    size: int = 0
    path: str = ""                                # absolute path under the artifact root
    created_at: float = field(default_factory=now)
    meta: Dict[str, Any] = field(default_factory=dict)


# ================================================================== sandbox
@dataclass
class SandboxRequest(Serializable):
    code: str                                     # untrusted JavaScript
    width: int = 512
    height: int = 512
    timeout_s: float = 10.0                       # total wall budget for load+run+capture
    settle_ms: int = 500                          # wait after load before capture (animation frames)
    capture_screenshot: bool = True
    checks: List[str] = field(default_factory=list)  # JS expressions evaluated after settle; truthy = pass
    seed: int = 0                                 # Math.random is seeded deterministically
    frozen_time_ms: Optional[float] = None        # if set, Date.now/performance.now start here
    limits: Optional[ProcessLimits] = None        # override of configured worker limits


@dataclass
class CheckResult(Serializable):
    expression: str
    passed: bool
    value: Any = None
    error: Optional[str] = None


@dataclass
class SandboxResult(Serializable):
    ok: bool                                      # page loaded and script ran without uncaught error
    duration_s: float = 0.0
    timed_out: bool = False
    error: Optional[Dict[str, Any]] = None        # ForgeError.to_dict()
    console: List[str] = field(default_factory=list)
    page_errors: List[str] = field(default_factory=list)
    blocked_requests: List[str] = field(default_factory=list)
    checks: List[CheckResult] = field(default_factory=list)
    screenshot: Optional[ArtifactRef] = None
    dom_stats: Dict[str, Any] = field(default_factory=dict)   # e.g. element count, canvas count
    resource_usage: Optional[LimitedRunResult] = None


# =========================================================== tasks / eval
@dataclass
class VisualExpectation(Serializable):
    """Cheap, deterministic visual assertions on the captured screenshot."""
    non_blank: bool = True                        # image is not a single flat colour
    min_distinct_colors: int = 2
    dominant_colors: List[str] = field(default_factory=list)   # "#rrggbb", each must cover >= min_color_coverage
    min_color_coverage: float = 0.01
    reference_artifact: Optional[str] = None      # artifact id of a reference image
    max_reference_distance: Optional[float] = None  # 0..1 normalised mean abs diff


@dataclass
class GenerativeTask(Serializable):
    """One workload: a prompt plus how to judge the result. Benchmark datasets are lists of these."""
    id: str
    prompt: str
    category: str = "general"
    checks: List[str] = field(default_factory=list)
    visual: Optional[VisualExpectation] = None
    width: int = 512
    height: int = 512
    timeout_s: float = 10.0
    weight: float = 1.0
    reward_weights: Dict[str, float] = field(default_factory=dict)  # component -> weight override
    tags: List[str] = field(default_factory=list)


@dataclass
class EvalResult(Serializable):
    score: float                                  # 0..1 aggregate, the reward
    passed: bool
    components: Dict[str, float] = field(default_factory=dict)   # each 0..1
    details: Dict[str, Any] = field(default_factory=dict)
    evaluator: str = ""


# ================================================================= pipeline
class StageStatus(str, enum.Enum):
    OK = "ok"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass
class StageRecord(Serializable):
    name: str                                     # "prompt", "generate", "extract", "sandbox", "evaluate", "reward"
    status: StageStatus = StageStatus.OK
    started_at: float = field(default_factory=now)
    duration_s: float = 0.0
    output: Dict[str, Any] = field(default_factory=dict)      # JSON-safe summary
    error: Optional[Dict[str, Any]] = None
    artifacts: List[str] = field(default_factory=list)        # artifact ids


@dataclass
class Candidate(Serializable):
    """One generated solution and everything known about it."""
    id: str
    task_id: str
    prompt: str
    model: str = ""
    seed: Optional[int] = None
    temperature: Optional[float] = None
    raw_output: str = ""
    code: str = ""
    sandbox: Optional[SandboxResult] = None
    evaluation: Optional[EvalResult] = None
    generation: Optional[GenerationResult] = None
    stages: List[StageRecord] = field(default_factory=list)
    parent_id: Optional[str] = None               # refinement lineage
    prompt_variant: Optional[str] = None          # prompt template used (bandit arm)

    @property
    def reward(self) -> float:
        return self.evaluation.score if self.evaluation else 0.0


@dataclass
class PipelineRun(Serializable):
    id: str
    task: GenerativeTask
    candidates: List[Candidate] = field(default_factory=list)
    best_id: Optional[str] = None
    strategy: str = "single"
    started_at: float = field(default_factory=now)
    finished_at: Optional[float] = None
    config: Dict[str, Any] = field(default_factory=dict)
    job_id: Optional[str] = None

    @property
    def best(self) -> Optional[Candidate]:
        for c in self.candidates:
            if c.id == self.best_id:
                return c
        return None


# ============================================================ experiments
@dataclass
class ExperimentRecord(Serializable):
    id: str
    name: str
    kind: str = "benchmark"                       # "benchmark", "optimization", "ablation"
    config: Dict[str, Any] = field(default_factory=dict)
    hardware: Optional[HardwareProfile] = None
    software: Dict[str, str] = field(default_factory=dict)
    model: Dict[str, Any] = field(default_factory=dict)   # name, provider, quantization, digest, options
    dataset: str = ""
    dataset_version: str = ""
    procedure: str = ""
    repetitions: int = 1
    status: str = "running"                       # "running", "completed", "failed", "cancelled", "interrupted"
    summary: Dict[str, Any] = field(default_factory=dict)
    limitations: List[str] = field(default_factory=list)
    is_simulated: bool = False
    created_at: float = field(default_factory=now)
    finished_at: Optional[float] = None


@dataclass
class TrialRecord(Serializable):
    """One raw measurement row of an experiment."""
    experiment_id: str
    task_id: str
    repetition: int = 0
    metrics: Dict[str, Any] = field(default_factory=dict)
    candidate_id: Optional[str] = None
    run_id: Optional[str] = None
    timestamp: float = field(default_factory=now)
    id: Optional[int] = None



__all__ = [n for n in dir() if not n.startswith("_") and n not in ("annotations", "dataclasses", "enum", "time", "typing", "uuid")]
