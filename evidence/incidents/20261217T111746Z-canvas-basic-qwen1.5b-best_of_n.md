# Benchmark: canvas-basic-qwen1.5b-best_of_n

| Field | Value |
|---|---|
| Experiment id | exp-1a283b8f76a-e14360a13598 |
| Status | completed |
| Simulated | no |
| Dataset | canvas-basic v1.0.0 |
| Dataset sha256 | f130b4e2f715a2f4ec0d91cb5bc2e652ba615417eb62128b8f905f348d80c7b5 |
| Model | qwen2.5-coder:1.5b (ollama) |
| Quantization / digest | Q4_K_M / d7372fd828518a4d38b1eb196c673c31a85f2ed302b3d1e406c4c2d1b64a0668 |
| Optimizer / budget | best_of_n / 4 |
| Repetitions | 1 |
| Hardware | AMD Ryzen 5 8640HS w/ Radeon 760M Graphics, 12 logical CPUs, 16438382592 bytes RAM |
| OS | Windows 11 |
| Python / forge | 3.13.7 / 0.1.0rc1 |
| Trials | 24 of 24 |

## Summary

- Mean reward: 0.619 (95% CI 0.417 to 0.792)
- Pass rate: 0.583 (95% CI 0.375 to 0.751)
- pass@1: 0.583
- Errors: 9
- Generation tokens/s (mean): 31.72

## Per task

| Task | Category | Mean reward | Passes | n |
|---|---|---|---|---|
| solid-fill | fill | 1.000 | 1 | 1 |
| vertical-split | fill | 1.000 | 1 | 1 |
| quadrants | fill | 1.000 | 1 | 1 |
| flag-stripes | fill | 1.000 | 1 | 1 |
| red-square | shapes | 1.000 | 1 | 1 |
| centered-circle | shapes | 1.000 | 1 | 1 |
| triangle | shapes | 1.000 | 1 | 1 |
| diamond | shapes | 1.000 | 1 | 1 |
| ring-outline | shapes | 1.000 | 1 | 1 |
| horizontal-gradient | gradient | 1.000 | 1 | 1 |
| checkerboard-8 | pattern | 1.000 | 1 | 1 |
| checkerboard-5 | pattern | 1.000 | 1 | 1 |
| grid-lines | pattern | 0.865 | 0 | 1 |
| concentric-rings | pattern | 1.000 | 1 | 1 |
| radial-gradient | gradient | 1.000 | 1 | 1 |
| bar-chart | chart | 0.000 | 0 | 1 |
| line-chart | chart | 0.000 | 0 | 1 |
| pie-chart | chart | 0.000 | 0 | 1 |
| sine-wave | curve | 0.000 | 0 | 1 |
| alpha-overlap | compositing | 0.000 | 0 | 1 |
| circle-grid | pattern | 0.000 | 0 | 1 |
| text-label | text | 0.000 | 0 | 1 |
| seeded-stars | random | 0.000 | 0 | 1 |
| smiley | composite | 0.000 | 0 | 1 |

## Procedure

For each of 1 repetition(s), every task of suite 'canvas-basic' v1.0.0 (sha256 f130b4e2f715a2f4ec0d91cb5bc2e652ba615417eb62128b8f905f348d80c7b5, 24 tasks) was run once, in suite order (repetition-major). Candidates came from optimizer 'best_of_n' with budget 4; the run's best candidate was scored. Each candidate's JavaScript runs in the configured sandbox; the generator's evaluator scores components executed/checks/visual/safety/efficiency in [0,1] and its reward function combines them. Failures are kept as rows with reward 0. Aggregation: mean over repetitions per task, then across tasks; 95% CIs are percentile bootstrap over tasks (2000 resamples, seed 0); pass@k uses the unbiased estimator of Chen et al. (2021) over repetitions.

## Limitations

- Checks are pixel probes and colour-coverage heuristics; they test the specified drawing, not code quality or visual aesthetics.
- Timings were measured on a shared, non-isolated machine; background load is not controlled.
- Small dataset (24 tasks): confidence intervals are wide.
- One repetition per task: no within-task variance estimate; pass@k only for k=1.
