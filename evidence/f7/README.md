# F7 evidence: intervals over few tasks

**Simulation.** No model, browser or benchmark was run. Produced on 2026-12-28 on a Ryzen 5 8640HS laptop (Windows 11, other work running)
by `py -3.13 tools/interval_coverage.py --out evidence/f7/interval_coverage.json`: Python 3.13.7, NumPy 2.3.4, seed 7, 66 s.

`interval_coverage.json` has every cell: 7 populations, 12 numbers of tasks, 4 methods, 2000 simulated samples each and 1000 resamples
for the bootstrap methods. Two populations have the shape of published per-task values and two are pass rates. The populations are listed in the file.

Share of samples (%) whose 95% interval misses the true mean, **in the worst of the 7 populations**; 5 is expected, and the simulation
error is about 0.5 points. Samples in which all tasks are equal are left out here, because FORGE gives no interval for them; the last column is
their largest share.

| Tasks | Percentile bootstrap (up to 0.1.0rc2) | Student's t | Expanded percentile | Bootstrap-t | No spread |
|---|---|---|---|---|---|
| 2 | 49.0 | 5.1 | 49.0 | 100.0 | 69.8 |
| 3 | 27.2 | 7.5 | 26.9 | 100.0 | 52.7 |
| 4 | 24.5 | 8.3 | 13.3 | 58.7 | 42.4 |
| 5 | 18.7 | 8.8 | 10.2 | 36.4 | 32.9 |
| 6 | 15.5 | 7.8 | 8.7 | 57.5 | 27.9 |
| 8 | 15.8 | 9.2 | 8.8 | 41.8 | 16.7 |
| 10 | 12.4 | 7.9 | 7.8 | 31.3 | 10.2 |
| 12 | 10.8 | 7.2 | 7.3 | 23.2 | 6.7 |
| 15 | 9.9 | 7.4 | 7.8 | 14.1 | 4.1 |
| 20 | 9.2 | 6.9 | 6.6 | 19.7 | 1.1 |
| 24 | 7.7 | 6.6 | 5.9 | 12.4 | 0.8 |
| 30 | 6.8 | 7.1 | 5.8 | 8.3 | 0.1 |

**Choice: Student's t.** It is the best or close to the best at every size, needs no random numbers, and does not break down with many ties or
pass/fail values, as bootstrap-t does. It is not perfect: with one-sided populations it still misses too often.

**Minimum of 12 tasks for an interval without a caution.** From 12 on, no population missed more than 7.4%, and samples without any spread are
less common. The limit was set after looking at this table; it is a convention, not a sharp boundary.

Limits: tasks are drawn independently from one population, which a benchmark suite is not. Other populations can be worse.
