# Personal scoring research

**Update, 2026-12-25.** The owner approved the frozen Nemotron model with its rank-8 heads for live use on 2026-12-22. The [final check](#final-check-on-held-out-employers) on 88 sealed jobs followed on 2026-12-25. It should have come before the switch. Of the 24 jobs the live scorer approved, 15 (62.5%) were good by the owner's ratings, against 35% of all 88. It found 15 of the 31 good jobs. The sections after the final check describe the earlier development work as it was written.

## Final check on held-out employers

The measures, thresholds and scripts were fixed before anyone read a sealed rating. A rehearsal on the 39 development jobs reproduced the study's eight hits in eight recommendations. The scorer then rated all 88 jobs once, on the owner's PC, with the live model, heads and prompts. No job came from an employer used in training or development. Good means the owner rated both work and fit at least 7, which is also the live approval rule.

| Measure | Development, 39 jobs | Final check, 88 jobs |
| --- | ---: | ---: |
| Good jobs in the set | 13 (33%) | 31 (35%) |
| Approved jobs that were good | 11/16 (69%) | 15/24 (62.5%, 95% interval 43–79%) |
| Good jobs approved | 11/13 (85%) | 15/31 (48%, 95% interval 32–65%) |
| Approved jobs the owner gave fit of 4 or less | 2 | 0 |
| Work MAE | 0.67 | 0.83 |
| Fit MAE | 1.03 | 1.19 |
| Chance a good job outranks another job (AUC) | 0.89 | 0.75 |
| Top three per date under the live rule | 7/8 | 5/6 |

- Approving 24 of these jobs at random would find about eight good ones. The chance of finding 15 or more that way is about 0.1%.
- All nine wrong approvals had one rating of 6 and the other at least 7, so each missed the cutoff by one point.
- The scorer missed 16 good jobs. Ten of them fell short by one point on one rating.
- High odds held up. Of 11 jobs with match odds of at least 75%, 10 were good. Middle odds were too high, with 3 of 8 good at 50–75%. Low odds were too low, with 24% good where the scorer said 7%.
- The previous untrained Qwen scorer had saved ratings for 87 of these jobs, 30 of them good. Its live rule approved none of the 87. Nemotron approved 14 of the 30. The practice pool leaves out earlier recommendations, so a few Qwen approvals could not appear here. Qwen approved 13 of about 1,180 scored jobs in total.

The result falls between the two thresholds set in advance, 70% for a good result and 50% for one that needs work. It supports using the scorer with the owner still reading every pick. It covers one person's ratings from three rating dates, and the practice pool is not a random sample of nightly jobs. These employers can't serve as an unseen test again. A changed scorer needs new ratings from new employers.

## Development decision before the switch

**Decision at the time.** Keep the live scorer unchanged. The strongest candidate for a fresh blinded comparison is a frozen Nemotron 3.5 Decision 8B model with separate rank-8 work and fit heads and probability ordering within tiers. It found eight targets in eight recommendations on three development dates. That figure describes the best observed ordering on a repeatedly examined sample. No internally fine-tuned candidate qualified for rollout.

## What the numbers measure

The frozen study used 273 training jobs and 39 development jobs from 33 development employers across three review dates. Work alignment and résumé fit received separate 1–10 ratings. They describe one person's judgments and cannot estimate hiring probability. The final holdout stayed sealed throughout this development work.

The original benchmark required fit of at least 8 and the applicable work floor. The revised comparison below counts a target when work meets both 7 and the applicable floor, and fit is at least 7. The floor is 6 or 8 depending on the market. After targets, the shortlist can include one stretch (work at least 9, fit 6) and one backup (work 6, fit at least 8), subject to the same floor. No date can have more than three recommendations.

There were 13 targets. The daily cap made **eight hits the maximum possible** even with perfect ordering. A hit is a displayed job that met the target under the independent ratings. The denominator in hits/cards counts actual recommendations, including any misses. Mean absolute error (MAE) is in rating points. Lower is better. nDCG@3 measures how early real targets appear in the first three slots relative to an ideal ordering. Higher is better.

## Historical Qwen and Stage A

| System | Work MAE | Fit MAE | Hits/cards | nDCG@3 |
| --- | ---: | ---: | ---: | ---: |
| Qwen3.5-4B external rank 4 | 0.5128 | 1.0256 | 8/9 | 0.9732 |
| Qwen scores-only QLoRA | 0.4872 | 0.7949 | 7/9 | 0.8710 |
| Qwen joint QLoRA | 0.462 | 0.872 | 3/4 | 0.333 |
| Gemma 4 E4B IT ordinal | 0.513 | 1.103 | 4/9 | 0.462 |
| Granite 4.2 8B ridge | 0.462 | 1.128 | 6/8 | 0.667 |
| Nemotron 3.5 Decision 8B ordinal | 0.5641 | 1.1026 | 5/8 | 0.6941 |
| Nemotron external rank 8 (E), integer ordering | 0.6667 | 1.0000 | 7/8 | 0.9218 |
| E, exploratory probability ordering | 0.6667 | 1.0000 | 8/8 | 1.0000 |

The Qwen QLoRA runs trained internal rank-8 adapters with alpha 16 on a frozen NF4 backbone for two epochs. The other rows used external heads. Stage A compared heads using five employer-disjoint folds on training data. Selection minimized average work and fit MAE, with target Brier score as the first tiebreaker. Gemma ordinal narrowly won that comparison. Minimizing score error did not reliably maximize shortlist yield.

Stage A used remote inference. Initial head fitting and cross-validation ran locally. Subsequent Nemotron checks ran remotely. Different runtime settings, prompts and quantization recipes limit comparisons across architectures.

E used the public Q4_K_M model's native `/v1/systemone` distributions. Separate learned heads adjusted centered log probabilities. The exploratory ordering ranked jobs inside their existing tiers using the product of the two relevant marginal probabilities. The ratings and gates stayed fixed. Its eight hits represent 100% precision and 61.54% recall. E still made two severe fit overestimates outside the displayed set. Evidence for mandatory qualifications needs separate review.

The historical Qwen rank-4 result depends on deterministic tiebreaks. Permissible tie orders yield six to eight hits with an expectation of 7.1. The fixed eight-hit advancement requirement remained in place. One extra hit in this sample does not establish superiority.

## Stage Zero and internal Nemotron adaptation

The corrective synthetic checks covered learning, adapter reload, merged export, conversion and quantization, independent inference and retained behavior. Only Nemotron BF16 LoRA at rank 32 and alpha 64 passed all six original gates. Granite and Gemma missed one or more gates. No configuration passed both additional ordinal checks in Stage Zero-B. In a separately frozen follow-up using the same synthetic Nemotron adapter, only Q6_K passed both ordinal panels at the tested longer-context allocation. On the independent panel it matched 154/160 work scores, 151/160 fit scores and 155/160 tiers. These were compatibility checks on synthetic examples.

Stage B and its follow-ups trained internal LoRA matrices on a frozen BF16 Nemotron backbone. They used rank 32, alpha 64, no dropout, AdamW, a peak learning rate of 0.00002, two epochs and 138 updates per seed. The following figures are means across seeds 7 and 42 for the prescribed epoch-2 **Q6_K** artifacts under integer ordering. Requirement macro-F1 averages performance across supported, partial and missing qualifications.

| Family and objective | Hits | Work MAE | Fit MAE | Requirement macro-F1 | nDCG@3 |
| --- | ---: | ---: | ---: | ---: | ---: |
| F · work and fit | 7.0 | 0.5385 | 0.8718 | 0.5716 | 0.8333 |
| G · added requirement supervision | 7.0 | 0.5128 | 0.8462 | 0.7080 | 0.8710 |
| H · threshold loss | 7.0 | 0.5256 | 0.8462 | 0.7080 | 0.8710 |
| I · cumulative ordinal loss | 5.5 | 0.4487 | 1.0000 | 0.7123 | 0.6276 |
| J · pairwise ranking | 7.0 | 0.5385 | 0.8462 | 0.7080 | 0.8710 |
| K · out-of-fold requirement conditioning | 6.5 | 0.5256 | 0.8590 | 0.7080 | 0.7551 |

F saw 546 primary questions per epoch. G added 226 requirement questions per epoch, weighting mean support loss by 0.25 at the same update count. G improved requirement classification without improving mean hits. Additional examples and supervision changed together.

Advancement required at least eight mean hits, zero severe displayed mismatches across both seeds and all technical checks. No family advanced. The active-to-BF16 merge changed some selections. For H–K, all eight adapter reloads succeeded, all eight merges exceeded both probability error limits (0.005 mean and 0.05 maximum), and the separate Q6_K conversion checks passed. Even the active adapters fell short of the yield requirement. Fixing the merge alone is unlikely to close the gap.

## Reproducibility and next decision

- Reconstructed E heads reproduced all 780 cached probability values. End-to-end replay matched 78/78 ratings, 39/39 tiers and all three ordered lists despite small numerical differences.
- The historical Qwen rank-4 run reproduced 72/78 ratings and one of three ordered lists. A separately frozen stateless comparator passed synthetic order checks alongside E on 81 fictional openings over 30 simulated dates. It has no independent personal ratings. The historical eight hits cannot be attributed to this new comparator.
- A four-job synthetic desktop check fit both systems under a 6,656 MiB GPU budget with partial CPU offload. E peaked at 6,165 MiB and Qwen at 6,186 MiB. Both repeated their reference shortlists. Neither matched probabilities exactly across hardware. Four examples cannot establish deployment parity or job quality.

The next informative comparison would use new dates, blinded ratings, a fixed runtime and independent qualification checks. No new dates were enrolled in these results. Repeated seeds and repeated analyses of the same jobs do not increase the number of independent dates.

## Archive scope

These aggregate figures come from the saved development comparisons, synthetic verification reports, Stage B retrospective, follow-up experiments and runtime replay records. Precision follows the source tables. No new model run was used to prepare this archive.

The [sanitized Stage A harness](../training/sweep/README.md) records the methods and public download revisions. Its generic work rubric differs from the historical private prompt. Full reports, example-level decisions, personalized heads, training adapters, private worker configurations and caches stay outside Git. The archived fine-tunes cannot recreate E, which uses a frozen public model and separate personalized scoring heads.
