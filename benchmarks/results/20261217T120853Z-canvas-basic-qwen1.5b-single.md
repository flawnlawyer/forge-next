# Benchmark: canvas-basic-qwen1.5b-single

| Field | Value |
|---|---|
| Experiment id | exp-1a283e7c10e-f8742e0daea3 |
| Status | completed |
| Simulated | no |
| Dataset | canvas-basic v1.0.0 |
| Dataset sha256 | f130b4e2f715a2f4ec0d91cb5bc2e652ba615417eb62128b8f905f348d80c7b5 |
| Model | qwen2.5-coder:1.5b (ollama) |
| Quantization / digest | Q4_K_M / d7372fd828518a4d38b1eb196c673c31a85f2ed302b3d1e406c4c2d1b64a0668 |
| Optimizer / budget | single / 1 |
| Repetitions | 3 |
| Hardware | AMD Ryzen 5 8640HS w/ Radeon 760M Graphics, 12 logical CPUs, 16438382592 bytes RAM |
| OS | Windows 11 |
| Python / forge | 3.13.7 / 0.1.0rc1 |
| Trials | 72 of 72 |

## Summary

- Mean reward: 0.820 (95% CI 0.749 to 0.885)
- Pass rate: 0.597 (95% CI 0.458 to 0.736)
- pass@1: 0.597
- pass@3: 0.833
- Errors: 0
- Generation tokens/s (mean): 33.73

## Per task

| Task | Category | Mean reward | Passes | n |
|---|---|---|---|---|
| solid-fill | fill | 1.000 | 3 | 3 |
| vertical-split | fill | 1.000 | 3 | 3 |
| quadrants | fill | 0.572 | 1 | 3 |
| flag-stripes | fill | 0.788 | 2 | 3 |
| red-square | shapes | 0.883 | 2 | 3 |
| centered-circle | shapes | 0.917 | 2 | 3 |
| triangle | shapes | 0.489 | 1 | 3 |
| diamond | shapes | 0.944 | 2 | 3 |
| ring-outline | shapes | 1.000 | 3 | 3 |
| horizontal-gradient | gradient | 1.000 | 3 | 3 |
| checkerboard-8 | pattern | 1.000 | 3 | 3 |
| checkerboard-5 | pattern | 0.792 | 2 | 3 |
| grid-lines | pattern | 0.633 | 0 | 3 |
| concentric-rings | pattern | 0.792 | 2 | 3 |
| radial-gradient | gradient | 1.000 | 3 | 3 |
| bar-chart | chart | 0.589 | 0 | 3 |
| line-chart | chart | 0.892 | 2 | 3 |
| pie-chart | chart | 0.471 | 0 | 3 |
| sine-wave | curve | 0.800 | 1 | 3 |
| alpha-overlap | compositing | 1.000 | 3 | 3 |
| circle-grid | pattern | 0.591 | 1 | 3 |
| text-label | text | 0.818 | 2 | 3 |
| seeded-stars | random | 0.950 | 2 | 3 |
| smiley | composite | 0.761 | 0 | 3 |

## Procedure

For each of 3 repetition(s), every task of suite 'canvas-basic' v1.0.0 (sha256 f130b4e2f715a2f4ec0d91cb5bc2e652ba615417eb62128b8f905f348d80c7b5, 24 tasks) was run once, in suite order (repetition-major). Candidates came from optimizer 'single' with budget 1; the run's best candidate was scored. Each candidate's JavaScript runs in the configured sandbox; the generator's evaluator scores components executed/checks/visual/safety/efficiency in [0,1] and its reward function combines them. Failures are kept as rows with reward 0. Aggregation: mean over repetitions per task, then across tasks; 95% CIs are percentile bootstrap over tasks (2000 resamples, seed 0); pass@k uses the unbiased estimator of Chen et al. (2021) over repetitions.

## Limitations

- Checks are pixel probes and colour-coverage heuristics; they test the specified drawing, not code quality or visual aesthetics.
- Timings were measured on a shared, non-isolated machine; background load is not controlled.
- Small dataset (24 tasks): confidence intervals are wide.
