# Lab baseline — before F1

Recorded 2026-12-28, before any change.

| Item | Value |
|---|---|
| Commit / branch | `823cf8e` / `fix/check-integrity-and-seeds`, 17 commits ahead of `main` (`3aeb3b5`) |
| Working tree | tracked files clean; one untracked file, `CLASSROOM_AUDIT.md`, in the `fix` worktree |
| Diff `main..HEAD` | 73 files, +9,383 / −426 (reviewed by file list; the sandbox, limits and security-test code was read in full or in part for F1) |
| Hardware | Ryzen 5 8640HS, Radeon 760M, 16 GB (15.3 GB visible, 5.4 GB free at the start) |
| Power | **On battery, 53%.** The brief says external power is available; Windows reported none |
| Windows | 11 Pro 26H2, build 26300.10253; standard user, not elevated |
| Python | 3.13.7 (tests), 3.11.9 (syntax check) |
| Browser | Playwright 1.62.0, Chromium 151.0.7922.34 |
| Ollama | client 0.13.3, server not running. Not needed for F1, so no live model test was run |

**Tests at the baseline:** 1,498 passed, 6 skipped, 0 failed. Skipped: 4 live Ollama tests (opt-in), 2 non-Windows checks.

**Known exceptions:** one earlier unexplained failure of the suspended-start CPU test (it passed here); no Linux run ever.

**Worktrees**

| Path | Branch | Use |
|---|---|---|
| `D:\Projects\forge-next` | `main` | untouched |
| `D:\Projects\forge-next-wt\breakforge` | `research/check-free-selection` (`ce0e5fd`) | untouched |
| `D:\Projects\forge-next-wt\fix` | `fix/check-integrity-and-seeds` (`823cf8e`) | vulnerable baseline, untouched |
| `D:\Projects\forge-next-wt\f1` | `fix/f1-network-isolation`, new, from `823cf8e` | F1 work, uncommitted |

No stashes. Backups exist in `D:\Projects\forge-next-backups` (`20261227-before-commits`, `20261227-after-commits`); an earlier version of this file wrongly said there were none. The paper's version 1 is archived in `paper/versions/v1`.

**Historical evidence:** `git status` shows no change under `benchmarks/results`, `paper` or the existing `evidence` folders, before or after F1.

**Commit number.** The baseline commit was `3247f6e` when the measurements were made. On 2026-12-28 the messages of unpushed commits were edited, which
changed its number to `823cf8e`; its files are identical. The raw records `regression_proof.txt` and `first-version/test_totals.txt` keep the old number.
