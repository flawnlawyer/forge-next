# Developing FORGE

## Setup

FORGE's core is pure standard library on Python ≥ 3.11. Extras are optional.

### Windows (primary)

```powershell
py -3.13 -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -e ".[all,dev]"
python -m playwright install chromium
```

### Linux (secondary)

```bash
python3.13 -m venv .venv && . .venv/bin/activate
python -m pip install -e ".[all,dev]"
python -m playwright install --with-deps chromium
python -I src/forge/sandbox/_netns.py --check      # no output: the sandbox can run
```

If the check is refused, see `docs/modules/sandbox.md`, section Linux.

Without installing, tests still run from a checkout: `pyproject.toml` sets `pythonpath = ["src"]`.
On the shared dev laptop, `py -3.13` already has every optional dependency. `py -3.11` exists but
has no pytest, so there you can run only `tools/policy_scan.py` and `compileall`.

### Ollama (optional, for live models)

Install Ollama and keep it on `127.0.0.1:11434`. On the dev machine use `qwen2.5-coder:1.5b` or
`llama3.2` (or smaller). Pulling models needs owner approval. Nothing in the default test run
needs Ollama: `ScriptedProvider` and `FakeSandbox` cover the full pipeline offline.

## Dependencies

| Package | Extra | Why | Cost |
|---|---|---|---|
| stdlib (sqlite3, urllib, ctypes, http.server, tomllib) | core | storage, Ollama HTTP, Windows APIs, dashboard, config | — |
| playwright + Chromium | `browser` | sandbox and screenshots | ~150 MB disk; 150–400 MB RAM per browser |
| psutil | `telemetry` | richer telemetry (fallback: winapi/procfs) | negligible |
| pillow, numpy | `vision` | visual evaluation | ~50 MB disk |
| pytest ≥ 8 | `dev` | tests | — |
| Ollama (external app) | — | local quantized LLM serving | 1.5B Q4 ≈ 1–1.5 GB RAM |

## Commands

```
py -3.13 -m pytest -q                                  # everything (browser tests included if Chromium present)
py -3.13 -m pytest -q -m "not browser and not live"    # fast loop, no Chromium
py -3.13 -m pytest tests/<module> -q                   # one module
py -3.13 -m pytest tests/integration tests/security tests/regression -q   # QA suites
py -3.13 -m pytest -m browser -q                       # real Chromium only (one browser at a time)
FORGE_LIVE_OLLAMA=1 py -3.13 -m pytest tests/models -m live   # live Ollama (opt-in)
FORGE_QA_STRICT_CONTRACTS=1 py -3.13 -m pytest tests/regression/test_contract_edges.py   # known contract bugs as hard failures
py -3.13 tools/policy_scan.py [--json] [--list-rules] [PATH ...]   # static security policy (exit 1 on findings)
py -3.11 -m compileall -q src tests tools              # 3.11 syntax check
py -3.13 -m forge --help                               # CLI (e.g. forge --json doctor)
```

In PowerShell, set environment variables first: `$env:FORGE_LIVE_OLLAMA = "1"; py -3.13 -m pytest …`.

### Markers

| Marker | Meaning | Default CI |
|---|---|---|
| `browser` | needs Playwright + Chromium | runs (Chromium installed in CI) |
| `live` | needs a running Ollama (`FORGE_LIVE_OLLAMA=1`) | excluded (`-m "not live"`) |
| `windows` / `linux` | platform-specific; skip elsewhere | run on the matching runner |
| `slow` | more than ~5 s | runs |

### Configuration for manual runs

Use environment variables `FORGE_<SECTION>_<KEY>`, e.g. `FORGE_MODELS_PROVIDER=scripted`,
`FORGE_SANDBOX_BACKEND=fake`, plus `FORGE_HOME=<dir>` for the data directory. A TOML file at
`<home>/forge.toml` or `--config` also works. Precedence: defaults < file < env < explicit overrides.

## Worktree workflow (multi-agent)

- The integration checkout is `D:\Projects\forge-next` (architect only). Each agent works in
  `D:\Projects\forge-next-wt\<agent>` on branch `agent/<agent>`:
  `git worktree add ..\forge-next-wt\<agent> -b agent/<agent>` (architect does this).
- Commit with `git -C <your worktree> …`. Never commit in another agent's worktree. Never merge
  or push from an agent worktree.
- You may read other worktrees to review them. Don't run git commands that change them, and don't
  run their code in place: copy files to a scratch directory first, because running Python writes
  `__pycache__`.
- The historical M0 repo `D:\Projects\forge_m0` is read-only.

## CI

`.github/workflows/ci.yml` runs on push to `main`, on pull requests and manually:
- `compile`: `compileall` on 3.11/3.13, plus a stdlib-only import of `forge`;
- `policy`: `tools/policy_scan.py src/forge`;
- `test`: matrix {windows-latest, ubuntu-latest} × {3.11, 3.13}. Each job installs `.[all,dev]`
  and Chromium, runs the policy scan and `pytest -m "not live"` with JUnit XML (uploaded as an
  artifact), then runs the strict contract-edge job as information only. On Linux it first checks that the sandbox refuses while
  Ubuntu restricts user namespaces, then adds an AppArmor profile for its Python, so the browser and isolation tests really run.

It uses no secrets. **It does not run until the owner pushes the repository to GitHub.**

## Running the security corpus by hand

```
py -3.13 -m pytest tests/security/test_sec_sandbox_corpus.py -m browser -q
```

It starts a canary HTTP server on `127.0.0.1:0`, runs each `tests/security/corpus/*.js` through
the real `PlaywrightSandbox` with a 512 MB worker cap and a 5 s timeout, and asserts zero canary
connections, a bounded duration, the per-sample expectations in `expected.json`, and that a benign
request succeeds afterwards. The memory-bomb sample is bounded at ~768 MB of attempted allocation.
