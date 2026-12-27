# Comparing single-shot, best-of-N and refinement

How to compare FORGE's strategies so that the result says what caused it. The numbers below are recomputed from the
published files in `benchmarks/results/` by `tests/evaluation/test_strategy_guidance.py`; they are descriptions, with
no new intervals or p-values. The experiment in §6 is a **proposal. It has not been run on this version.**

## 1. Best-of-N contains the single-shot candidate

`SingleShot` and `BestOfN` start from the same request: same prompt, base seed and temperature (0.2 with the default
settings). Refinement does too. Best-of-N then draws more candidates (seed + 1, + 2, …) and keeps the highest reward,
the earliest on a tie.

So for the same base seed:

- best-of-N's reward **cannot be lower** than single-shot's, provided the model repeats its answer for a repeated
  request. It can only tie or win.
- its first candidate is not evidence for best-of-N. It is the single-shot result.

The published runs show this. In both best-of-4 and refinement, 17 of 24 tasks stopped after one candidate, and on
all 17 the reward, outcome and token count equal those of single-shot with seed 0.

## 2. A larger candidate budget is an advantage in itself

Keeping the best of N gives more chances to succeed. If each independent sample passed with probability *p*, at least
one of N would pass with probability 1 − (1 − p)^N. For p = 0.5 and N = 4 that is 0.94 (arithmetic, not a measurement).
Nothing about the method became better; it had more attempts and a judge that recognises a success.

Two consequences:

- **Best-of-N against single-shot does not test selection.** It mixes more attempts with the choice among them.
- **A significance test of it is nearly empty.** With the same base seed, no task can get worse on the reward. Six
  improved tasks and no worse ones already give a two-sided sign test of 0.031. It only confirms that a later
  candidate sometimes wins.

The judge matters as well. FORGE's best-of-N selects with the task's own checks, the same ones that score the result.
That is an *oracle*: it shows the most a selector could gain from those candidates, not what a user without checks gets.
`pass@k` is the same kind of number, because it counts a task as solved if any of k samples passes.

## 3. What the published difference consists of

Published: best-of-4 +0.194 pass rate and +0.133 reward against single-shot; refinement +0.194 and +0.129. These
differences are reproducible from the files. But single-shot is the mean of seeds 0, 1 and 2, while the other two
started from seed 0 only, and seed 0 was better than that mean.

| Part of the difference | Best-of-4, pass rate | Best-of-4, reward | Refinement, pass rate | Refinement, reward |
|---|---|---|---|---|
| Starting from seed 0 instead of the three-seed mean | +0.111 | +0.092 | +0.111 | +0.092 |
| Everything after the first candidate | +0.083 | +0.041 | +0.083 | +0.037 |
| **Published total** | **+0.194** | **+0.133** | **+0.194** | **+0.129** |

- The first row is not an effect of either strategy. It is one single-shot sample compared with the average of three.
- The second row is 2 tasks of 24: `flag-stripes` and `seeded-stars` for best-of-4, `flag-stripes` and `sine-wave`
  for refinement. It still combines more attempts with oracle selection or oracle feedback.
- Of the 12 tasks counted as improved, 10 used **one** candidate. Nothing was selected or refined on them.
- Single-shot with seed 0, compared with the three-seed mean in the same way, also "improves" 10 tasks and worsens 3.
- A single pass or fail cannot tie with a mean of 1/3 or 2/3. All 13 tasks whose outcome varied between seeds were
  therefore counted as better or worse, whatever the strategy did.

This is a decomposition after the fact on 24 tasks, not a new estimate of either strategy's effect.

## 4. Four effects that need separate names

| Effect | Question | How to isolate it |
|---|---|---|
| Additional sampling | What do more candidates offer? | Keep the selector, change N |
| Selection | How good is the choice among given candidates? | Keep the candidates, change the selector |
| Refinement | Does feedback improve the next attempt? | Same number of attempts, seeds and temperatures, with and without feedback |
| Compute cost | What does it cost? | Report candidates, tokens and time for every arm |

More candidates alone change nothing: with "always take the first" the result is single-shot's at N times the generation
cost. They create an *opportunity*, and only a selector turns it into a result.

**Use equal candidate budgets when the claim is about selection.** Preferably every selector gets the *same* candidates,
not just the same number. Unequal budgets are acceptable when the question is "is it worth the extra cost?"; then the
cost belongs next to the result. `compare_experiments` adds the caution `budgets_differ` when the caps differ.

An equal cap is not equal use. With a cap of 4, the published runs generated 43 candidates (best-of-4) and 31
(refinement) for 24 tasks, because both stop early.

Early stopping is also a use of the checks: best-of-N stops at a reward of 0.99. Turn it off for a selection experiment
with a threshold above 1, for example `BestOfN(4, threshold=1.01)`.

## 5. Refinement is not a kind of best-of-N

Both make several attempts and keep the best, so both have the advantage from §2. They differ in what they test:

| | Best-of-N | Refinement |
|---|---|---|
| Later attempts | do not see earlier results | depend on the best attempt so far |
| Prompt | the same each time | longer; adds failed checks and errors |
| Use of the checks | to choose and to stop | to choose, to stop, **and in the prompt**, including the failed check expressions |
| Temperature | 0.2, 0.6, 0.8, 0.8 | 0.2 throughout |
| Stops | at 0.99 or the cap | also after one round without improvement |

- Equal scores do not make them equivalent. The published runs have the same pass rate but solved different tasks.
- Fewer candidates in refinement can come from its stopping rule rather than from better use of samples.
- One candidate is not one unit of cost, because refinement prompts are longer. Compare tokens and time too.
- Refinement candidates depend on each other, so they cannot be reused as a pool for testing selectors.

To isolate feedback, compare these two. They use the same seeds, temperature, cap and stopping rule, and only the second
gets feedback:

```python
BestOfN(4, temperatures=(0.2,))
IterativeRefinement(max_rounds=3, patience=4)
```

This assumes a configured model temperature of 0.2. The feedback still comes from the checks, so the result is about
feedback *from an oracle*.

## 6. Proposed experiment: sampling or selection?

### Arms

For each task and repetition, generate one pool of four candidates, once. Arms 2 to 4 use that same pool.

| Arm | Candidates generated | Selector | Sees the checks? |
|---|---|---|---|
| 1. Single-shot | 1 | none | no |
| 2. Select-first control | 4 | always the first | no |
| 3. Best-of-4 | 4 | highest reward | **yes, oracle** |
| 4. Check-free selector | 4 | fixed rule on blind evidence | no |

| Comparison | What it tells you |
|---|---|
| 2 − 1 | Should be zero, since both return the same request's answer. Anything else is irreproducible generation or scoring; investigate before going on. Also shows the cost of the extra candidates. |
| 3 − 2 | What the extra candidates could give with a perfect judge. The upper limit on reward, never negative by construction. |
| **4 − 2** | **What selection gives without the answer key. It can be negative, so it is a real test. Primary comparison.** |
| 3 − 4 | What is lost by not having the checks. |

Two additions cost no generation:

- **A random candidate from the pool**, as the exact average over the four. The first candidate has temperature 0.2 and
  the others 0.6 to 0.8, so "first" is not a typical member. This shows how much of a result is only avoiding, or
  preferring, the later temperatures.
- **The first 2 and 3 candidates of each pool.** With the selector fixed, this shows the effect of more sampling.

### Matching and seeds

- **Tasks:** the same suite version for every arm; held-out tasks for the primary result, written before generation.
- **Repetitions:** the same number for every arm. Three against one, as in the published comparison, is not matched.
- **Seeds:** a different base seed for each task and repetition, the same across arms (FORGE's default). Require
  `config.seed_schedule.applied` to be true. This shows what was sent and received, not what the model server did.
- **Budget:** exactly four candidates per pool, no early stopping. A failed generation stays in the pool as a failure.
- **Everything else:** same model digest, temperatures, token limit, prompt, sandbox, evaluator and reward.
- **Order:** mix or alternate arms if time is reported. Do not compare times taken under different load.

### Keeping the answer key away from the check-free selector

The selector may use the execution status, page errors and a screenshot. It must **not** receive:

- check expressions, results or counts, or failure messages that quote them;
- `task.visual`, or any score from it. The host-side image score compares against the *expected* colours and coverage,
  so it is oracle information although it needs no page code;
- reward, `passed`, `best_id`, or a `Candidate` object, which carries all of these;
- the reference solution, tags or a recognisable task id;
- anything learned from the evaluation tasks: thresholds, weights, a bandit's saved state, or the choice of selector.

Enforce it by order, not by promise:

1. Generate all pools and save them.
2. Render every candidate **with no checks**, so that evidence is not shaped by them.
3. Run the selector in a process that gets only that evidence, under opaque pool ids. Save its choices.
4. Only then score the candidates.
5. Report candidates whose blind and scored screenshots differ.

A selector that reads the prompt needs its own row. The prompt is available in real use, but it often states colours
and coordinates, so reading it comes close to rebuilding the checks.

### Analysis, fixed before generation

- **Unit:** the task. Average over its repetitions first; more repetitions are not more tasks.
- **Primary result:** pass rate, arm 4 − arm 2, on held-out tasks. One comparison and one decision rule, written down first.
- **Everything else** is descriptive, or corrected for the number of comparisons.
- **Report** tasks better, worse and tied, pools where no candidate or every candidate passed (no selector can matter
  there), and candidates, tokens and time per arm.
- **Number of tasks:** from a power calculation on pilot data. This document does not guess one.
- **Null or negative results** are reported in the same way.

### What FORGE can do today

| Step | Status |
|---|---|
| Arms 1 and 3 | Available: `SingleShot()`, `BestOfN(4, threshold=1.01)` with equal repetitions |
| The refinement comparison in §5 | Available |
| Arm 2 | No strategy for it. Its *score* equals arm 1 under the assumption in §1; the cost is that of arm 3 |
| Arm 4, saved pools, blind render, separate scoring | **Not available on this branch.** `run_suite` scores each candidate as it is generated |

The unmerged branch `research/check-free-selection` has an earlier study with this structure (`research/checkfree/`).
It is not a result of this version: its evaluator was the one whose checks could be forged, its suite and selectors have
the same author, and it is not in `benchmarks/results/`. Use it as a pilot and for its blinding tools, not as confirmation.

## 7. Bandits and replication

A replication (`--replication r2`) gives new *model* seeds. It does not change a Thompson-sampling bandit's own seed, so
every replication draws its arm choices from the **same random stream**. Replications then understate how much the
result depends on that randomness, and must not be presented as independent runs of the bandit. To vary it, set
`PromptBandit(seed=…)` explicitly and report it as a separate factor. UCB1 makes no random choices.

A bandit also learns from task to task, so its tasks are not independent and their order matters. Its rewards come from
the checks, so it is an oracle method too.

## 8. Before you publish a comparison

- [ ] Are the claim (sampling, selection, refinement or cost) and the comparison that isolates it both stated?
- [ ] Same tasks, repetitions, verified seeds and candidate budget? If not, is the difference stated next to the result?
- [ ] Is every use of the checks named: choosing, stopping, feedback, bandit rewards?
- [ ] Does `compare_experiments` say `paired`? If `unpaired`, give differences only. Are its cautions reported?
- [ ] Are candidates, tokens and time reported for every arm?
- [ ] `paired` permits a paired test. It does not show that the test answers your question.
