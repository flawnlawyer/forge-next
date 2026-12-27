# Correction of the paper's strategy comparison

**Status: approved and applied on 2026-12-27 in version 2 of the paper (`paper/forge.html`, `paper/forge.pdf`).** Version 1 is
kept unchanged in `paper/versions/v1` and under tag `v0.1.0rc1`. This file is the reasoning behind the revision; it quotes
version 1, and the wording in version 2 differs slightly. It concerns §5.4 and the passages that rely on it. Background: [COMPARING_STRATEGIES.md](../research/COMPARING_STRATEGIES.md).

## Recommendation

Publish a **revised version** with its own version number, date and a "Changes in this version" note. Keep the original
version, its tag and its result files available. Do not replace the PDF silently.

Keep every measured value: pass rates, mean rewards, sample counts and the differences +0.194 / +0.133 (best-of-4) and
+0.194 / +0.129 (refinement). Withdraw the *inference* from them, namely p = 0.0034 and the confidence intervals of the
differences. No replacement values are offered: the existing data cannot supply them, and a new experiment is needed.

## Why the inference does not hold

1. **Shared seeds.** Seeds 0, 1 and 2 were used for every task. The bootstrap and the sign test treat tasks as
   independent, so they can be too confident. This also affects the intervals of the individual pass rates in Table 3.
2. **Different baselines.** Single-shot is a mean of three seeds; the other strategies ran once, starting from seed 0.
   Seed 0 alone passed 0.708, against 0.597 for the mean. That accounts for +0.111 of the +0.194.
3. **The test counts something else.** 10 of the 12 "improved" tasks used one candidate, so no selection or refinement
   took place. Single-shot with seed 0, compared in the same way, improves 10 tasks and worsens 3.
4. **Nested candidates and unequal budgets.** Both strategies include the single-shot candidate and may then draw up to
   three more. With the same seed they cannot score lower.
5. **Oracle.** Selection, stopping and feedback use the checks that also score the result.
6. **Not verifiable.** The files have no experiment manifest or verified seed plan. FORGE now classifies the comparison
   as `unpaired` and gives no interval or p-value.

These points do not show that the strategies have no effect. They show that this experiment cannot tell how large it is.

## Proposed wording

**Abstract**, replacing "a gain of 19 points (paired sign test p = 0.003), but both select …":

> Best-of-4 and iterative refinement each passed 79.2%. This is 19 points above the three-seed single-shot mean, but
> 11 of those points come from the seed both strategies started from; attempts after the first solved 2 more tasks of
> 24. Both use the benchmark's own checks, and best-of-4 does not exceed three samples scored the same way (pass@3 =
> 83.3%).

**§5.4**, replacing the paragraph "Paired by task against single-shot pass@1 …":

> Compared with the three-seed single-shot mean, the pass rate was 0.194 higher for both strategies, and mean reward was
> 0.133 (best-of-4) and 0.129 (refinement) higher. We report these as descriptive differences. Best-of-4 and refinement
> were run once, starting from seed 0, which alone passed 0.708 of tasks against a three-seed mean of 0.597. Relative to
> that same first candidate, each strategy solved two more tasks (+0.083). On the 17 tasks where the first candidate
> already reached the stopping threshold, neither strategy selected or refined anything.
>
> An earlier version of this paper gave confidence intervals for these differences and a sign test p-value of 0.0034. We
> withdraw them. They assumed independent tasks although all tasks shared the same seeds, and they compared a single run
> with a mean of three. We do not give corrected values, because the recorded data cannot support them.

**§5.4**, added to the caption of Table 3:

> Intervals assume independent tasks. All tasks used the same seeds, so the intervals may be too narrow.

**§7 Limitations**, replacing "Best-of-4 and refinement were run once each …":

> - *Statistical inference.* The strategy comparison is descriptive. Repetitions were unequal (three for single-shot,
>   one for the others), seeds were shared by all tasks, and the seed plan was not recorded in a verifiable form.
>   Thirteen of 24 tasks changed outcome between single-shot seeds, so one run per strategy says little about its average.
> - *Selection is not isolated.* Best-of-4 includes the single-shot candidate and may draw three more, so its advantage
>   combines additional attempts with the choice among them. Isolating selection needs equal candidate budgets,
>   preferably the same candidates for every selector, and a control that always takes the first.
> - *Oracle use.* Best-of-4 selects and stops with the checks that score it, and refinement also puts failed checks in
>   the prompt. The results do not show what either would achieve without those checks.
> - *Refinement and best-of-4 are different methods.* Their equal pass rates come from different tasks and different
>   numbers of samples, and do not show equivalence.
> - *Prompt bandit.* We report no bandit results. In FORGE, replications change the model seeds but not the bandit's own
>   seed. Replications of a Thompson-sampling bandit therefore share one stream of arm-choice randomness and are not
>   independent runs of the bandit.

## Other sentences that need correction

| Where | Text | Problem |
|---|---|---|
| §5.4 | "three independent seeds per task" | The same three seeds were used for all tasks. Suggest: "three seeds, the same for every task". |
| §5.4 | "with an oracle, sampling more is the main effect" | The experiment does not separate sampling from selection. |
| §5.4 | "a check-free signal such as the host-side image score" | That score uses the expected colours and coverage, so it is not check-free. |
| §5.4 | "half as many samples on the tasks it ultimately failed" | Correct (10 against 20), but refinement stops after one round without improvement and best-of-4 does not. |
| §6 | "a few extra samples or one round of feedback recover most of the remaining tasks" | Not supported: after the first candidate 7 tasks remained, and each strategy solved 2. |
| §7 | "repetitions were outcome-stable" | Contradicts §5.4, where 13 of 24 tasks changed outcome. |
| §7 | "Wider confidence intervals would require more tasks" | Should read "narrower". |

`BENCHMARKS.md` repeats the intervals and p-values. Its published section is unchanged; a dated note there points here.

## Suggested note for the revised version

> **Changes in this version.** Measured results are unchanged. We withdrew the p-values and confidence intervals of the
> strategy differences, separated the effect of the starting seed from the effect of later candidates, and corrected
> statements in §5.4, §6 and §7. The original version remains available.

## Decisions

- The revision is published without waiting for the experiment proposed in COMPARING_STRATEGIES.md §6.
- The individual intervals in Table 3 are kept with the caveat above.
- Version 2 also states that the checks could be forged in the release used (§7), and corrects §6, which said that a
  host-side measurement backs them.
