"""FORGE component protocols (contract v1).

Structural interfaces between modules. Implementations live in their owner's module;
consumers depend only on these protocols, never on concrete classes from another
owner's module (the API facade in ``forge.api`` wires concrete instances together).
"""
from __future__ import annotations

from typing import (Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Protocol,
                    Sequence, runtime_checkable)

from .types import (AdmissionDecision, ArtifactRef, Candidate, EvalResult, Event, ExperimentRecord,
                    GenerationRequest, GenerationResult, GenerativeTask, HardwareProfile, JobRecord,
                    JobSpec, JobState, LimitedRunResult, ModelInfo, PipelineRun, ProcessLimits,
                    ResourceBudget, ResourceRequest, ResourceSnapshot, SandboxRequest, SandboxResult,
                    TrialRecord)


# ================================================================ events
@runtime_checkable
class EventSink(Protocol):
    def emit(self, event: Event) -> None: ...


class NullSink:
    """Default sink; drops everything."""

    def emit(self, event: Event) -> None:  # pragma: no cover - trivial
        return None


# ============================================================= resources
@runtime_checkable
class ResourceMonitor(Protocol):
    def snapshot(self) -> ResourceSnapshot: ...
    def hardware(self) -> HardwareProfile: ...


@runtime_checkable
class AdmissionController(Protocol):
    """Decides whether work may start now under the ResourceBudget."""

    budget: ResourceBudget

    def admit(self, request: ResourceRequest) -> AdmissionDecision: ...
    def release(self, ticket: str) -> None: ...
    def recommended_threads(self) -> int: ...      # CPU threads to give a model call


@runtime_checkable
class ProcessLimiter(Protocol):
    """Runs a child process tree under ProcessLimits (Job Object / rlimit + supervisor)."""

    def available(self) -> bool: ...
    def run(self, argv: Sequence[str], limits: ProcessLimits, *, stdin: Optional[str] = None,
            cwd: Optional[str] = None, env: Optional[Mapping[str, str]] = None,
            cancel: Optional[Callable[[], bool]] = None) -> LimitedRunResult: ...


# ================================================================ models
@runtime_checkable
class ModelProvider(Protocol):
    name: str

    def health(self) -> Dict[str, Any]: ...        # {"ok": bool, "version": ..., "error": ...}
    def list_models(self) -> List[ModelInfo]: ...
    def describe(self, model: str) -> ModelInfo: ...
    def generate(self, request: GenerationRequest,
                 on_token: Optional[Callable[[str], None]] = None) -> GenerationResult: ...
    def load(self, model: str) -> None: ...
    def unload(self, model: str) -> None: ...
    def loaded_models(self) -> List[str]: ...


# =============================================================== sandbox
@runtime_checkable
class Sandbox(Protocol):
    name: str

    def available(self) -> bool: ...
    def execute(self, request: SandboxRequest) -> SandboxResult: ...
    def close(self) -> None: ...


# ============================================================= artifacts
@runtime_checkable
class ArtifactStore(Protocol):
    root: str

    def put_bytes(self, data: bytes, kind: str, mime: str = "application/octet-stream",
                  meta: Optional[Mapping[str, Any]] = None) -> ArtifactRef: ...
    def put_file(self, path: str, kind: str, mime: str = "application/octet-stream",
                 meta: Optional[Mapping[str, Any]] = None) -> ArtifactRef: ...
    def get(self, artifact_id: str) -> ArtifactRef: ...
    def read_bytes(self, artifact_id: str) -> bytes: ...
    def path(self, artifact_id: str) -> str: ...


# ============================================================ evaluation
@runtime_checkable
class Evaluator(Protocol):
    """Scores one candidate's sandbox outcome against its task. Pure w.r.t. inputs."""
    name: str

    def evaluate(self, task: GenerativeTask, candidate: Candidate) -> EvalResult: ...


@runtime_checkable
class RewardFunction(Protocol):
    """Collapses component scores to a scalar reward in [0, 1]."""
    name: str

    def __call__(self, task: GenerativeTask, components: Mapping[str, float]) -> float: ...


# ============================================================== pipeline
@runtime_checkable
class Generator(Protocol):
    """Produces ONE scored candidate for a task (prompt → model → code → sandbox → eval → reward).

    Implemented by forge.pipeline.GenerationPipeline. Optimizers call this repeatedly.
    ``feedback`` is optional text appended to the prompt for refinement.
    """

    def generate_candidate(self, task: GenerativeTask, *, seed: Optional[int] = None,
                           temperature: Optional[float] = None, feedback: Optional[str] = None,
                           prompt_variant: Optional[str] = None,
                           parent_id: Optional[str] = None) -> Candidate: ...


@runtime_checkable
class Optimizer(Protocol):
    """Strategy that uses rewards to pick or improve candidates for a task."""
    name: str

    def optimize(self, task: GenerativeTask, generator: Generator, *,
                 budget: Optional[int], run_id: str,
                 sink: Optional[EventSink] = None,
                 cancel: Optional[Callable[[], bool]] = None) -> PipelineRun: ...
    # Cancellation contract: checked between candidates; a cancelled run is RETURNED (partial),
    # not raised, with run.config["cancelled"] = True and run.config["stopped_reason"] = "cancelled".
    # budget=None means "use the optimizer's own default".


# =============================================================== storage
@runtime_checkable
class Store(Protocol):
    """Persistent state (SQLite). All methods are thread-safe."""

    # jobs
    def put_job(self, job: JobRecord) -> None: ...
    def get_job(self, job_id: str) -> JobRecord: ...
    def list_jobs(self, *, states: Optional[Iterable[JobState]] = None, limit: int = 100,
                  offset: int = 0) -> List[JobRecord]: ...
    def update_job(self, job_id: str, **fields: Any) -> JobRecord: ...
    # events
    def add_event(self, event: Event) -> int: ...
    def list_events(self, *, job_id: Optional[str] = None, run_id: Optional[str] = None,
                    since_id: int = 0, kinds: Optional[Iterable[str]] = None,
                    limit: int = 500) -> List[Event]: ...
    # pipeline runs
    def put_run(self, run: PipelineRun) -> None: ...
    def get_run(self, run_id: str) -> PipelineRun: ...
    def list_runs(self, *, task_id: Optional[str] = None, limit: int = 100) -> List[PipelineRun]: ...
    # experiments
    def put_experiment(self, exp: ExperimentRecord) -> None: ...
    def get_experiment(self, exp_id: str) -> ExperimentRecord: ...
    def list_experiments(self, limit: int = 100) -> List[ExperimentRecord]: ...
    def add_trial(self, trial: TrialRecord) -> int: ...
    def list_trials(self, experiment_id: str) -> List[TrialRecord]: ...
    # artifacts index
    def put_artifact(self, ref: ArtifactRef) -> None: ...
    def get_artifact(self, artifact_id: str) -> ArtifactRef: ...
    # models
    def put_model(self, info: ModelInfo) -> None: ...
    def list_models(self) -> List[ModelInfo]: ...
    # config history
    def add_config_snapshot(self, config: Mapping[str, Any], note: str = "") -> int: ...
    def list_config_snapshots(self, limit: int = 20) -> List[Dict[str, Any]]: ...
    # resource samples (telemetry history)
    def add_resource_sample(self, snap: ResourceSnapshot) -> None: ...
    def list_resource_samples(self, *, since: float = 0.0, limit: int = 1000) -> List[ResourceSnapshot]: ...
    # lifecycle
    def close(self) -> None: ...


# ============================================================== runtime
JobHandler = Callable[["JobContext", JobSpec], Optional[Dict[str, Any]]]


@runtime_checkable
class JobContext(Protocol):
    """Handed to a job handler while it runs."""
    job_id: str

    def cancelled(self) -> bool: ...
    def raise_if_cancelled(self) -> None: ...      # raises JobCancelled
    def checkpoint(self, state: Mapping[str, Any]) -> None: ...
    def last_checkpoint(self) -> Optional[Dict[str, Any]]: ...
    def progress(self, fraction: float, message: str = "") -> None: ...
    def emit(self, kind: str, data: Optional[Mapping[str, Any]] = None, *, level: str = "info",
             stage: Optional[str] = None) -> None: ...
