# Building examples for the job scorer

The goal is to measure two judgments separately. A role can be fascinating and still require experience your résumé does not document. Use these two questions.

1. How much would you want to do the work itself? Ignore the pay, location and employer brand.
2. How well does your résumé substantiate the duties and requirements? Count specific evidence. Distinguish a project from employment, and a related accomplishment from years of specialist experience.

Use the full description, including any additional requirements. A score of 8 or above on fit means you consider yourself a strong match. A 7 can mean a credible stretch. An optional short note can identify a decisive qualification or explain why a skill transfers. Pass if there is too little information. Application decisions, replies and rejections do not assign scores.

## How the examples are selected

The same local batch is available in [Discord](discord.md#blind-review-setup) and through `jobagent reviews --practice`. It uses the configured local day and checks existing eligibility rules, stored deadlines, known closures, prior application activity and previous recommendations. The service sends practice cards after successful scheduled delivery, including an empty digest. There is no backfill of missed days.

A typical draw includes two jobs a point or two below the fit cutoff, a different miss, an unscored posting and a random eligible job. The draw fills shortages from the remaining inventory and shuffles the display order. It can produce fewer than five if there are too few eligible unseen descriptions. This deliberately samples difficult cases. The resulting error rates describe the reviewed examples and cannot estimate the quality of the entire job market.

SQLite freezes the text and the available agent scores at draw time. It deduplicates normalized employer and title pairs and identical descriptions. An unscored job can still get owner labels. If the agent assigned the other track and skipped résumé scoring, its placeholder fit value is excluded from comparisons.

## Reading a practice job

**Full posting** reads the frozen text locally. An expired link does not invalidate a useful rating. Rate what was saved even if a live page has changed. Use **Can't judge** if the saved posting is too incomplete. Card titles omit unchecked redirects and the bot updates existing linked cards in place on restart.

Only **Check live link** requests a public page. It prefers an unambiguous direct address already associated with that job ID. It can follow HTTP redirects or one distinct Apply link on an intermediary such as Dice, with at most six requests in a chain. It checks the actual browser destination for a matching title, employer, description and open posting signal. A successful check can be reused for up to ten minutes and an unsuccessful one for one minute in the running bot. The reader falls back to saved text after ten seconds. This never reserves a job, changes availability for the shortlist or spends a discovery request.

Himalayas confirms its own listing and [requires its supplied link for applications](https://himalayas.app/docs/remote-jobs-api). A Himalayas-only practice job uses the saved description with source credit. An independently recorded employer URL for the same job can still be checked for reading. Application links on the daily shortlist are unchanged.

## Check progress and export

The collection target is 400 independent jobs including held-out employers. Six days at 60 plus another 40 would finish in seven days. Discord’s **Keep going** can extend the current day. Aim for two or three [requirement judgments](discord.md#requirement-checks) on 120 jobs. Each set has up to five jobs. Skips and exposed ratings leave room for replacements. There is no extra search or model call just to refill the queue.

Use `--inventory` to count pending jobs for today, estimate how many distinct eligible descriptions remain in SQLite and see how many more you would need if all were usable. This check leaves the queue untouched. The count can change as jobs age, enter the regular shortlist or arrive from the scheduled feeds. Use `--practice` if you want to keep going past Discord's daily target. Enter `q` to pause. The terminal stops at the initial dataset goal or when it runs out of jobs.

```sh
uv run --offline --no-sync jobagent reviews --inventory
```

The report separates training, held-out, skipped, pending and exposed examples from ordinary Discord ratings. It reports mean absolute score errors on comparable training examples and counts jobs crossing the fit cutoff of 8 in either direction. Stored agent scores can span several rubric versions. Re-score paired examples under a fixed baseline before making a model decision.

The batch can include a job later recommended by the production system. If that happens before the owner rates it, its rating is kept separately. A rating saved before the recommendation is protected from subsequent edits. Ordinary daily and stretch ratings stay in `jobagent ratings` because those cards display model scores.

The following optional commands write private JSONL datasets to the ignored data directory.

```sh
umask 077
uv run --offline --no-sync jobagent reviews --export train > data/reviews-train.jsonl
uv run --offline --no-sync jobagent reviews --export holdout > data/reviews-holdout.jsonl
```

Each row contains the local job ID, company, title, stored description, two owner scores and optional note. A deterministic hash of the normalized employer name assigns roughly one employer in five to the held-out set. The actual fraction of jobs can vary. Keep held-out companies out of training and prompt iteration. The exports omit model predictions, résumé files, application history, contacts, links and credentials. Review your own notes before sharing anything. This legacy export omits requirement checks. Use [the private QLoRA workflow](qlora.md) to include them. The export contains labels for future work and has no automatic training or upload step.

## First model experiment

You can run the [training and evaluation pilot](experiments.md) immediately using fictional jobs. A personal run needs at least one employer in each of the training and development partitions. There is no 100-rating gate.

Check the first 25–30 independent ratings for score range, mistakes and missing examples. Around 100 total ratings, inspect how many strong and weak fits are represented and whether both partitions include enough examples near the cutoff. These are planning targets. Preserve a separate private résumé and goals version for the comparison. Use the same inputs for direct Qwen, the existing hybrid pipeline and a candidate adapter.

For work and fit, compare errors separately. At the fit threshold of 8, count strong matches recovered and extra false positives. Check missed mandatory degrees, specialized tenure and unsupported production claims individually. Keep the held-out cases untouched until the candidate is fixed. Review the results with the owner before changing the nightly scorer.
