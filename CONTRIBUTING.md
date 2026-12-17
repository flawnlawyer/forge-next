# Contributing to FORGE

Read `CLAUDE.md` (ground rules) and `.claude/skills/forge-dev/SKILL.md` (how-to) first.
For setup and commands, see `DEVELOPMENT.md`.

## Rules that block a merge

1. **Evidence over claims.** Every number in docs must come from a file under `evidence/` or
   `benchmarks/results/` that code in this repo produced. Label simulated or estimated numbers.
   A skipped test is not a passing test.
2. **Generated code is hostile.** Model output goes only to `forge.sandbox`. Never pass it to
   `eval`/`exec`, a shell or `pickle`. `tools/policy_scan.py` must report 0 findings.
3. **Minimal core.** Module-level imports must be stdlib only. Import `playwright`, `psutil`,
   `PIL` and `numpy` inside functions or `try` blocks, and raise `*Unavailable` when they are missing.
4. **Contracts first.** Don't redefine types from `src/forge/contracts/`. Request changes from the
   architect (`docs/modules/<module>.md` → "Contract change requests").
5. **Ownership.** Edit only your own paths (`docs/ARCHITECTURE.md` §Ownership).
6. **Machine safety.** Tests may run ≤ 1 Chromium per process and allocate ≤ 512 MB per child, and
   every wait needs a timeout. Live Ollama tests are opt-in.
7. **No secrets** in code, logs, events, fixtures or commits.
8. **Python 3.11 and 3.13; Windows primary, Linux secondary.**

## Workflow

- One branch per agent or feature (`agent/<name>`), worked in its own git worktree. Make small
  commits with imperative messages prefixed by module, e.g. `runtime: add job cancellation`,
  `qa: …`, `ci: …`, `docs: …`.
- Before asking for a merge:
  ```
  py -3.13 tools/policy_scan.py
  py -3.13 -m pytest tests/<module> -q
  py -3.13 -m pytest tests/security/test_static_policy.py -q
  py -3.11 -m compileall -q src/forge/<module>
  ```
  Paste the real summary lines into your report.
- The architect merges with `--no-ff` and runs the full suite after each merge. Nobody force-pushes
  or rewrites `main`.

## Tests

- Unit tests go in `tests/<module>/`. Cross-module suites live in `tests/integration`,
  `tests/security` and `tests/regression` (owned by QA).
- Test files must have unique basenames across directories. Pytest uses rootdir-relative imports
  without `__init__.py`, so prefix them (QA uses `test_int_*`, `test_sec_*`, `test_reg_*`).
- Markers: `browser`, `live`, `windows`, `linux`, `slow`. Platform tests must `skip` cleanly elsewhere.
- Every bug fix comes with a regression test. Every new sandbox capability or bypass comes with a
  corpus sample in `tests/security/corpus/` and an entry in `expected.json`.
- Known contract defects are strict xfails (`tests/regression/test_contract_edges.py`). When you fix
  one, remove its marker.

## Security issues

Do not file public issues. Follow `SECURITY.md` §6.
