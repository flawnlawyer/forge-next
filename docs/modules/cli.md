# forge.cli (A1 Core)

The CLI is `forge` (entry point `forge.cli:main`) and also `python -m forge`.
`main(argv=None, *, forge_factory=None, stdout=None, stderr=None) -> int` runs in-process.
`forge_factory(config, start_runtime=, telemetry=)` lets tests inject a `Forge` built with fakes.

Global flags:
- `--config FILE`
- `--home DIR`, which also reads `<DIR>/forge.toml`
- `--json` for machine-readable output. It is also accepted after the subcommand
  (`forge doctor --json`) anywhere before a `--` separator (fix for E17). Streaming commands print one JSON object per line.

| Command | Notes |
|---|---|
| `version` | forge, contract, python, platform |
| `doctor [--no-selftest]` | Checks python, optional extras, storage, provider health (Ollama), sandbox availability, resources, evaluation, optimize, hardware tier, `limits_supported()` and `forge.resources.selftest.limits_selftest(quick=True)` (the self-test spawns small limited children). Exits 1 only if a required check (python, storage) fails |
| `hw` | `HardwareProfile` |
| `resources [--watch N] [--count M]` | Snapshot plus budget. `--watch` prints a line every N s |
| `models list\|show NAME\|load NAME\|unload NAME` | Uses the configured provider |
| `run PROMPT \| --task FILE.json [--strategy --budget --model --out DIR]` | Synchronous; prints the best reward. With `--out` it writes `<run_id>.js` and `<run_id>.png` |
| `submit ... [--priority P] [--wait [--timeout S]]` | Queues a `pipeline.run` job. `--wait` runs it in this process |
| `jobs list [--state S --limit N] \| show ID \| cancel ID \| wait ID [--timeout S]` | Cancelling a job that runs in another process sets `cancel_requested`, which that runtime picks up |
| `worker [--until-idle] [--timeout S]` | Executes queued jobs. Added so `submit` jobs can run without the dashboard |
| `events [--job ID] [--kind K] [--since ID] [--follow [--interval S] [--timeout S]]` | |
| `runs list \| show ID [--full]` | |
| `bench list \| run SUITE [--strategy --budget --repetitions --model]` | Uses `forge.evaluation` |
| `experiments list \| show ID` | `show` includes trials |
| `config show \| path \| init [--force]` | `show` output is redacted. `init` leaves default budget values commented so they are derived from the hardware |
| `dashboard [--host --port]` | Starts the runtime and telemetry, then serves until Ctrl-C |

## Exit codes

| Exit | Meaning / `ForgeError.code` |
|---|---|
| 0 | success |
| 1 | generic `forge_error`, unexpected internal error, failed benchmark, failed required doctor check |
| 2 | usage error (argparse), `validation_error`, `config_error` |
| 3 | `not_found` |
| 4 | `plugin_error` (optional module missing or plugin failed) |
| 5 | `resource_error`, `admission_denied`, `resource_exhausted`, `limits_unavailable` |
| 6 | `model_error`, `model_unavailable`, `model_timeout` |
| 7 | `sandbox_error`, `sandbox_unavailable`, `sandbox_timeout`, `sandbox_violation` |
| 8 | `runtime_error`, `job_cancelled`, `job_timeout`, `dependency_failed`. Also used by `jobs wait` on a failed or cancelled job, mapped from that job's error code |
| 9 | `storage_error` |
| 10 | `pipeline_error`, `code_extraction_error`, `evaluation_error`, `optimization_error`, `artifact_error` |
| 124 | `jobs wait` or `submit --wait` timed out while the job was still non-terminal |
| 130 | interrupted (Ctrl-C) |

Errors go to stderr as `forge: <code>: <message>`. With `--json`, stdout also receives
`{"error": {...}}`. Tracebacks are printed only when `FORGE_DEBUG=1`. A test checks that every
`ForgeError` subclass code has a mapping.

## Runtime lock
`worker` and `dashboard` must own the home's runtime lock. If another process holds it, they print
the holder (pid, host, start time) and exit 8. `submit`, `jobs ...` and other client commands
never start a runtime. `submit --wait` on a locked home submits the job and waits while the lock
holder executes it.

## Tests
`py -3.13 -m pytest tests/cli -q` → `12 passed`. Every command runs in-process with fakes; covered:
`--json` output parsing, exit codes, config init/show/validation, and a `python -m forge`
subprocess. A real `forge doctor` run on the dev machine (live Ollama, real resources and
self-test) exited 0. Sandbox and evaluation showed as unavailable because those modules are not
merged in this worktree.
