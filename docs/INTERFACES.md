# FORGE module interfaces (contract v1, binding for all agents)

`src/forge/contracts/` defines types and protocols. This file fixes the **public names,
constructor signatures and registry factory signatures** each module must export, so modules
built in parallel compose without seeing each other's code. Anything not listed is private.

## Registry factories (`forge.contracts.registry.REGISTRY`)

Each module registers its built-ins **at import time of the package** (`forge/<module>/__init__.py`).

| kind | names | factory signature | returns |
|---|---|---|---|
| `monitor` | `default` | `f(config: ForgeConfig)` | `ResourceMonitor` |
| `provider` | `ollama`, `scripted` | `f(config: ForgeConfig)` | `ModelProvider` |
| `sandbox` | `playwright`, `fake` | `f(config: ForgeConfig, *, artifacts: ArtifactStore, limiter: ProcessLimiter \| None = None)` | `Sandbox` |
| `evaluator` | `default` | `f(config: ForgeConfig, *, artifacts: ArtifactStore)` | `Evaluator` |
| `reward` | `weighted`, `gated` | `f(config: ForgeConfig)` | `RewardFunction` |
| `optimizer` | `single`, `best_of_n`, `refine`, `bandit` | `f(config: ForgeConfig)` | `Optimizer` |
| `job` | third-party only | `JobHandler` | — |

Built-in job handlers `pipeline.run` and `benchmark.run` are bound to one `Forge` instance and are
registered on that instance's `Runtime` (not the global REGISTRY). A job whose `ResourceRequest` is all
zero is a **coordinator**: the runtime does not admit it; its pipeline stages request admission
themselves (model, browser).

## forge.resources (A2)

```python
detect_hardware() -> HardwareProfile                       # cached; never raises
classify_tier(hw: HardwareProfile) -> str                  # "minimal" | "low" | "standard" | "high"
class SystemMonitor:                                       # implements ResourceMonitor
    def __init__(self, *, disk_path: str | None = None): ...
class TelemetrySampler:                                    # background sampling thread
    def __init__(self, monitor, interval_s: float = 1.0, *, on_sample=None, history: int = 600): ...
    def start(self) -> None; def stop(self, timeout: float = 5.0) -> None
    def history(self) -> list[ResourceSnapshot]; def latest(self) -> ResourceSnapshot | None
derive_budget(hw: HardwareProfile, base: ResourceBudget | None = None) -> ResourceBudget
class Governor:                                            # implements AdmissionController
    def __init__(self, monitor: ResourceMonitor, budget: ResourceBudget): ...
    def pressure(self) -> str                              # "normal" | "elevated" | "critical"
    def outstanding(self) -> dict
# forge.resources.limits
class LimitedProcess:                                      # long-lived limited child (context manager)
    popen: subprocess.Popen; pid: int; limits: ProcessLimits
    def poll(self) -> int | None; def wait(self, timeout: float | None = None) -> int
    def kill(self, reason: str = "cancel") -> None; def stats(self) -> dict
    def result(self) -> LimitedRunResult; def close(self) -> None
def spawn_limited(argv, limits: ProcessLimits, *, cwd=None, env=None, stdin=PIPE, stdout=PIPE,
                  stderr=PIPE, text=True) -> LimitedProcess
def default_limiter() -> ProcessLimiter                    # Windows Job Object or POSIX rlimit+supervisor
def limits_supported() -> dict                             # {"memory": bool, "cpu_time": bool, "cpu_rate": bool, "platform": str, "notes": [...]}
```

Contract v1.2 (after A2 delivery): `ProcessLimits.job_memory_bytes`, `ProcessLimits.posix_rlimit_as`,
`LimitedRunResult.memory_limit_hits`. `recommended_threads()` is STABLE (physical cores − 1, capped by
`max_cpu_cores`); pressure degrades by deferral (`adjustments={"pressure","max_parallel"}`), never by
changing thread counts (an Ollama `num_thread` change forces a model reload). `derive_budget(hw, base,
explicit=[field names])` — the config loader passes the budget keys the user actually set.

`ProcessLimits.wall_timeout_s` is the child's **lifetime** limit. The sandbox worker gets
the configured value, enforces per-request deadlines itself and is replaced before a request could outlive it.
`SandboxConfig.timeout_s` caps every request: the effective timeout is the smaller of it and the request's.

## forge.storage (A1)

```python
class SQLiteStore:                                         # implements Store; ":memory:" supported
    def __init__(self, path: str): ...
def open_store(config: ForgeConfig) -> SQLiteStore         # <home>/<db_name>, creates dirs
```

## forge.artifacts (A4)

```python
class FileArtifactStore:                                   # implements ArtifactStore
    def __init__(self, root: str, *, store: Store | None = None, max_bytes: int = 32 * 2**20): ...
```

## forge.models (A3)

```python
class OllamaProvider:    def __init__(self, base_url="http://127.0.0.1:11434", *, timeout_s=300.0, keep_alive_s=300.0, allow_remote=False, cpu_only=False)
class ScriptedProvider:  def __init__(self, responses=None, *, latency_s=0.0, name="scripted")
    # responses: None (built-in demo JS generator), list[str] (cycled), or callable(GenerationRequest)->str
class ModelManager:      def __init__(self, provider: ModelProvider, *, admission: AdmissionController | None = None,
                                      store: Store | None = None, max_loaded: int = 1)
    def ensure_loaded(self, model: str) -> ModelInfo; def unload_all(self) -> None
def estimate_memory(info: ModelInfo, context_tokens: int = 4096) -> int
def select_model(models: list[ModelInfo], *, available_bytes: int, capability: str = "code") -> ModelInfo | None
CATALOG: list[ModelInfo]                                   # known CPU-friendly models; values marked approximate
def report_delivery(seed, state="received") -> Delivery    # providers: once per attempt, with the seed in the request
def observe_deliveries(callback) -> ContextManager         # hears the reports made in the current context
```

## forge.sandbox (A4)

```python
class PlaywrightSandbox:  def __init__(self, config: SandboxConfig, *, artifacts: ArtifactStore, limiter=None)
class FakeSandbox:        def __init__(self, *, artifacts: ArtifactStore | None = None, behaviour=None)
    # behaviour: callable(SandboxRequest) -> SandboxResult; default: ok=True, all checks pass,
    # screenshot = deterministic PNG derived from sha256(code)
def build_harness(request: SandboxRequest) -> str          # the HTML page
```

**Harness page contract** (used by task checks in A5 suites):
- canvas `<canvas id="forge-canvas" width=W height=H>`; `document.body` margin 0, background `#ffffff`.
- `window.__forge.canvas`, `window.__forge.pixel(x, y) -> [r, g, b, a]` (RAW canvas RGBA from
  getImageData, no compositing),
  `window.__forge.colorFraction("#rrggbb", tolerance=24) -> 0..1`: fraction of canvas pixels whose colour,
  after compositing onto WHITE using alpha, has per-channel max |difference| <= tolerance (v1.3),
  `window.__forge.errors` (array of strings; page-reported, so readable only by `page:` checks, never scored).
- Checks run in an isolated world: same DOM and canvas, separate globals and built-ins, so generated code
  cannot redefine them. Helpers read one copy of the canvas taken after settling. A check that cannot be
  evaluated fails. Only `__forge`, DOM reads and language built-ins are in scope; anything else is an error
  (list in `docs/modules/sandbox.md`). `page:<expr>` reads page globals; it is forgeable and never counts as passed in scoring.
- Checks measure the canvas; `VisualExpectation` measures the screenshot. Passing one does not imply the other.
- Each sandbox request runs in a FRESH page/context (top-level `const` from a previous candidate must
  not leak).
- `Math.random` seeded (mulberry32, `SandboxRequest.seed`); network APIs stubbed; real enforcement
  by request interception (all non-harness requests aborted and listed in `blocked_requests`).

## forge.pipeline (A4)

```python
class GenerationPipeline:                                  # implements Generator; exposes .provider, .sandbox, .model (v1.3)
    def __init__(self, *, provider: ModelProvider, sandbox: Sandbox, evaluator: Evaluator,
                 reward: RewardFunction, config: ForgeConfig, model: str | None = None,
                 admission: AdmissionController | None = None, sink: EventSink | None = None,
                 cancel: Callable[[], bool] | None = None,
                 artifacts: ArtifactStore | None = None): ...   # artifacts: resolves image artifact ids to paths
def build_prompt(task: GenerativeTask, *, feedback=None, variant=None) -> tuple[str, str]  # (system, prompt)
def extract_code(text: str, *, max_bytes: int = 256 * 1024) -> str                          # raises CodeExtractionError
PROMPT_VARIANTS: dict[str, str]                            # variant name -> template id
```

## forge.evaluation (A5)

```python
class DefaultEvaluator:   def __init__(self, *, artifacts: ArtifactStore | None = None, reward: RewardFunction | None = None)
class WeightedReward:     def __init__(self, weights: dict[str, float] | None = None)
class GatedReward:        def __init__(self, gate: str = "executed", inner: RewardFunction | None = None)
@dataclass class BenchmarkSuite: name: str; version: str; description: str; tasks: list[GenerativeTask]; references: dict[str, str]; sha256: str = ""; source: str = ""
# task ids must be unique: load_suite and run_suite raise ValidationError otherwise
def load_suite(name_or_path: str) -> BenchmarkSuite        # built-ins: "smoke", "canvas-basic"
def list_suites() -> list[str]
def capture_environment(provider: ModelProvider | None = None) -> dict   # software versions
def run_suite(generator: Generator, suite: BenchmarkSuite, *, store: Store | None = None,
              optimizer: Optimizer | None = None,      # must have fresh(); never run itself
              optimizer_factory: Callable[[], Optimizer] | None = None,
              budget: int = 1, repetitions: int = 1, name: str = "", config: dict | None = None, hardware: HardwareProfile | None = None,
              model_info: ModelInfo | None = None, simulated: bool = False,
              results_dir: str | None = None, sink: EventSink | None = None,
              cancel: Callable[[], bool] | None = None,
              replication: str | None = None) -> ExperimentRecord      # another set of model seeds; None = default seeds
def shared_seeds(a: ExperimentRecord, b: ExperimentRecord) -> list[dict] | None    # planned in both; None = unknown
def compare_experiments(a: ExperimentRecord, b: ExperimentRecord, trials_a, trials_b, *, varying="optimizer") -> dict
    # ["classification"]: "paired" | "unpaired" (no CI, p-value, effect size) | "invalid" (no numbers)
def check_results(exp: ExperimentRecord, trials) -> list[dict]             # contradictions inside one record
def load_results(path) -> tuple[ExperimentRecord, list]                    # results file of any age, unrepaired
# forge.evaluation.stats: mean, stdev, median, percentile, bootstrap_ci, pass_at_k, paired_bootstrap
# forge.evaluation.image: decode_png(bytes) -> Image(width, height, rgba bytes); pure-python fallback when Pillow absent
```

Component names produced by `DefaultEvaluator` (reward weights refer to these):
`executed`, `checks`, `visual`, `safety`, `efficiency` — all in [0, 1].

## forge.optimize (A6)

```python
class SingleShot; class BestOfN(n_default=4, threshold=0.99); class IterativeRefinement(max_rounds=3, threshold=0.99, patience=1)
class PromptBandit(variants: list[str] | None = None, algorithm="ucb1", seed=0)
def build_feedback(candidate: Candidate, *, max_chars: int = 1200) -> str
def group_advantages(rewards: list[float], eps: float = 1e-6) -> list[float]
def export_grpo_dataset(runs: list[PipelineRun], path: str) -> int   # JSONL rows written
```

Contract v1.1 (after A6 delivery): `Optimizer.optimize(..., budget: int | None, cancel=None)`;
`budget=None` uses the optimizer default; cancellation returns a partial run with
`run.config["cancelled"] is True` (the `pipeline.run` job handler must check it and finish the job
as CANCELLED). `Candidate.prompt_variant` records the template used. Bandit learning state lives on
the optimizer instance: `forge.api` keeps ONE optimizer instance per strategy per `Forge` and may
persist `PromptBandit.state_dict()` under `<home>/state/bandit.json`. Benchmarks do not use that instance: each
constructs its own through `fresh()` or the registry factory.

Optional on any component: `effective_config() -> dict` (JSON data; optimizers take `budget`). Benchmarks record it
in `config.manifest`; a component without it is recorded as unknown.

## forge.runtime (A1)

```python
class Runtime:
    def __init__(self, store: Store, *, admission: AdmissionController | None = None,
                 config: RuntimeConfig | None = None, sink: EventSink | None = None): ...
    def register_handler(self, kind: str, handler: JobHandler) -> None
    def start(self) -> None; def stop(self, *, wait: bool = True, timeout: float = 30.0) -> None
    def submit(self, spec: JobSpec) -> JobRecord; def cancel(self, job_id: str) -> JobRecord
    def wait(self, job_id: str, timeout: float | None = None) -> JobRecord
    def run_until_idle(self, timeout: float = 60.0) -> None
    def recover(self) -> list[str]                         # ids of jobs re-queued after a crash
```

## forge.api (A1) — composition root, stable public API

```python
class Forge:
    def __init__(self, config: ForgeConfig | None = None, *, store=None, provider=None, sandbox=None,
                 monitor=None, admission=None, artifacts=None, start_runtime: bool = True): ...
    def health(self) -> dict; def hardware(self) -> HardwareProfile; def resources(self) -> ResourceSnapshot
    def models(self) -> list[ModelInfo]
    def run_task(self, task: GenerativeTask | str, *, strategy=None, budget=None, model=None) -> PipelineRun
    def submit_task(self, task, *, strategy=None, budget=None, model=None) -> JobRecord
    def jobs(self, **filters) -> list[JobRecord]; def job(self, job_id) -> JobRecord
    def cancel(self, job_id) -> JobRecord; def wait(self, job_id, timeout=None) -> JobRecord
    def runs(self, **filters) -> list[PipelineRun]; def run(self, run_id) -> PipelineRun
    def events(self, **filters) -> list[Event]
    def benchmark(self, suite: str, *, strategy=None, budget=1, repetitions=1, model=None) -> ExperimentRecord
    def experiments(self) -> list[ExperimentRecord]
    def close(self) -> None                                # also context manager
def open_forge(config_path: str | None = None, **overrides) -> Forge
```

Additional keyword-only injection arguments (evaluator, reward, optimizers, pipeline_factory, registry,
telemetry) and helper methods are documented in `docs/modules/core.md`. Only one runtime should run per
FORGE home at a time (`forge worker` / `forge dashboard`); a home lock is planned.

Missing optional pieces degrade: no Ollama → `health()["models"]["ok"] is False` and `run_task` raises
`ModelUnavailable` (unless provider is `scripted`); no Playwright → sandbox `fake` is NOT substituted
silently — `SandboxUnavailable` is raised unless config selects `fake`.
