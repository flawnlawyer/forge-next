# F1 evidence

Produced on 2026-12-28 by `scripts/` in this folder. Corrected source: branch `fix/f1-network-isolation`, measured before it was committed, based on `823cf8e`. Old source: `823cf8e`.
Ryzen 5 8640HS, 16 GB, Windows 11 26H2 (26300.10253), standard user, on mains power (`first-version/`: on battery). Python 3.13.7, Playwright 1.62.0, Chromium 151.0.7922.34.
The user name in paths was replaced with `<user>`, and the name server in `dns_forwarding.json` with `<resolver>`.

**Commit number.** The baseline commit was `3247f6e` when the measurements were made. On 2026-12-28 the messages of unpushed commits were edited, which
changed its number to `823cf8e`; its files are identical. The raw records `regression_proof.txt` and `first-version/test_totals.txt` keep the old number.

| File | Question |
|---|---|
| `vectors-old.json`, `vectors-new.json` | Which of 37 page vectors reach a local listener? |
| `vectors-v0.1.0rc1.json` | The same 37 vectors on the release described in the paper (tag `v0.1.0rc1`, `3aeb3b5`): 6 connected, none reported |
| `vectors-v0.1.0rc1-playwright-1.66.1.json`, `vectors-new-playwright-1.66.1.json` | The same 37 vectors with Playwright 1.66.1, Chromium 161.0.8219.4, on the release and on the corrected code (source of 0.1.0rc2): 0 connected on both; only the corrected code reports the six |
| `offline_mode-1.62.0.json`, `offline_mode-1.66.1.json` | Does offline mode alone stop the six? No in Chromium 151, yes in Chromium 161; without it all six connect in both |
| `regression_proof.txt` | Do the new corpus tests fail on the old source? |
| `os_boundary.json` | Does the container stop native programs? (control = same command outside) |
| `name_resolution.json` | Does Chromium pass names to Windows? |
| `overhead-*.json`, `overhead_summary.txt` | Cost; 3 alternating blocks of 2 cold starts and 24 timed requests per version |
| `modes.txt` | Three sandboxes at once, fresh browsers, other browser channels |
| `websocket_hang.txt` | S1, a separate defect |
| `test_totals.txt` | Test counts |
| `dns_forwarding.json` | Does Windows forward lookups made in the container? |
| `browser_log.json` | Do unreported attempts reach Chromium's network stack? |
| `external-open.json`, `external-container.json`, `external-forge.json` | Page code against external hosts: control, container alone, FORGE |
| `udp_adapter.json` | Does UDP leave the computer? |
| `udp_resolver_inconclusive.json` | An earlier attempt at the same question. The control was noticed in only 2 of 12 runs, so it proves nothing; kept for the record |
| `process_tree.json` | Token of every process during crashes and restarts |
| `cross_sandbox-shared.json`, `cross_sandbox-separate.json` | One sandbox against another, before and after separate identities. In the first, "file created by attacker" was made by the control run |
| `second-version/` | Timings, vectors and totals of the version with one shared container identity |
| `startup/` | Why Chromium aborted in the container (`c1s1` contained + native sandbox; `c1s0`, `c0s1`, `ctl*` controls; `give*` handles supplied), and per-process protections. Scripts are kept as they were run, for the record |
| `first-version/` | Results of the superseded version with the native sandbox off. `vectors-old`, `os_boundary`, `name_resolution`, `regression_proof` and `websocket_hang` also date from it |

`browser_log.py`, `websocket_hang.py` on the new source and other scripts that start a `Worker` themselves run through `scripts/in_session.py`.
