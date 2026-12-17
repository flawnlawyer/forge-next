# Superseded results

`20261217T110822Z-canvas-basic-qwen1.5b-single.*` — single-shot, 3 repetitions. **Superseded** by
`benchmarks/results/20261217T120853Z-canvas-basic-qwen1.5b-single.*`.

Defect (found in paper review, item M1): the benchmark runner did not pass a per-repetition seed to the
optimizer, so all three repetitions used seed 0 and were identical by construction; the `seed` field
recorded the repetition index (0/1/2), not the seed actually sent. The file is therefore a valid
seed-0-only measurement (pass rate 0.708) but NOT an estimate of single-sample pass@1, and its
repetitions carry no information about variance. Fixed in commit 887da86. The corrected run's seed-0
rows reproduce this file's pass/fail outcome on 24/24 tasks.
