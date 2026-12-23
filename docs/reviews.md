# Building examples for the job scorer

The goal is to measure two judgments separately. A role can be fascinating and still require experience your résumé does not document. Use these two questions.

1. How much would you want to do the work itself? Ignore the pay, location and employer brand.
2. How well does your résumé substantiate the duties and requirements? Count specific evidence. Distinguish a project from employment, and a related accomplishment from years of specialist experience.

Use the full description, including any additional requirements. A score of 8 or above on fit means you consider yourself a strong match. A 7 can mean a credible stretch worth applying for and meets the live fit threshold. An optional short note can identify a decisive qualification or explain why a skill transfers. Pass if there is too little information. Application decisions, replies and rejections do not assign scores.

## Local review desk

Choose **Practice** on the [local site](outreach.md#daily-use) or open `http://127.0.0.1:8791/practice` after signing in. Today, Board and Practice share the sign-in and work with either practice setting. To stop scheduled practice messages and interactions in Discord after the site is deployed, run these commands from the installed WSL checkout.

```sh
uv sync --locked
uv run --offline --no-sync jobagent reviews --interface web
systemctl --user restart jobagent.service
```

Open the entire private link from the second command in a browser on the same PC, then select **Practice**. Keep the part after `#` for the first visit. The page removes it from the address bar and remembers access in this browser profile after the first successful request. The old browser sign-in still works on the same port. Bookmark the clean address. Run `uv run --offline --no-sync jobagent site --link` to print the link again if you change browsers or clear site data. Keep it out of messages and screenshots. Anyone on your computer with the link could see and edit your reviews, open résumé excerpts and access your application history.

The service binds to `127.0.0.1` on port 8791 by default. The practice setting, port and key live in `data/agent.review-web.json` with owner-only permissions. An older file keeps its key and port and selects web practice. With no file the service creates a key and keeps Discord practice. If the port is busy, the site retries every minute while delivery continues. To change ports, add `--port 8794` to either `reviews --interface` command, restart the service and open the link from `uv run --offline --no-sync jobagent site --link`. The key stays the same, but browser storage is separate for each port. Avoid forwarding this port.

1. **Rate jobs** resumes the oldest unfinished blind review, including jobs already sent to Discord. Saved scores and completed checks carry over. An unsaved score is only a draft. Save both numbers before closing the tab.
2. The job title and source link open the saved public address in a new tab. It may redirect or expire. **Check employer page** runs the separate employer check on demand. On success the title opens that verified page and the original source stays available. Use **Work**, **Qualifications**, **Preferred** or browser Find to navigate the full stored text. Available jumps depend on the headings saved by the source.
3. Press a number for work and then another for fit. Use **0** for 10 and **Enter** to save, or use the two button rows and **Save & next**. A note is optional. **Can’t judge** passes the job without adding a training example or changing application status.
4. On selected jobs, the next screen highlights an exact qualification. Keys **1–5** select Supported, Partial, Missing, Skip or Bad line, respectively. Only required and preferred qualifications are eligible. A bad line is set aside and replaced when possible. **Link a résumé bullet** loads excerpts locally, only on request. Linking is optional.
5. To rate jobs uninterrupted, turn off **Show qualification checks after saving**. **Checks** resumes outstanding questions later. Its count is the number of questions left. **History** searches previous independent ratings by company or title. Use **Edit** to correct scores or **Checks** to revisit the qualifications. Once the agent reserves a pick or close match, its earlier blind rating is protected from changes.

Leave the review channel setting in place. Older Discord messages stay in the channel. The daily notice and existing shortlist buttons continue working. Switch back with `uv run --offline --no-sync jobagent reviews --interface discord` and restart the service. The site, saved sign-in and ratings remain available.

To host the site in a terminal, use `uv run --offline --no-sync jobagent site`. The `reviews --web` subcommand is an alias. Both use the saved key and port and leave the practice setting unchanged. If the service is already hosting the site, the command prints the private link and exits. For a disposable practice queue with fictional jobs and résumé excerpts, use `uv run --offline --no-sync jobagent site --demo`.

## How the examples are selected

The browser, [Discord](discord.md#blind-review-setup) and terminal practice share the local SQLite queue. New draws use the configured local day and check existing eligibility rules, stored deadlines, known closures, prior application activity and previous recommendations. The web page can draw jobs whenever you open it and continues beyond 60 per day up to 400. Discord practice runs after successful scheduled delivery, including an empty digest. There is no backfill of missed days.

A typical draw includes two jobs at fit 5 or 6 under the default thresholds, a different miss, an unscored posting and a random eligible job. The draw fills shortages from the remaining inventory and shuffles the display order. It can produce fewer than five if there are too few eligible unseen descriptions. This deliberately samples difficult cases. The resulting error rates describe the reviewed examples and cannot estimate the quality of the entire job market.

SQLite freezes the text and the available agent scores at draw time. It deduplicates normalized employer and title pairs and identical descriptions. An unscored job can still get owner labels. If the agent assigned the other track and skipped résumé scoring, its placeholder fit value is excluded from comparisons.

Today defaults to quoted requirements and rule checks because model notes sometimes cited unrelated résumé lines. These checks are separate from owner ratings and stay hidden during a blind review. [Model notes are optional](setup.md#requirements-and-freelance-work).

Reserved and delivered picks and stretches are excluded from blind practice. The [one-time Qwen release](setup.md#release-undecided-qwen-picks) preserves that exclusion and all existing ratings. Practice never returns model scores, sampling groups or split assignments. History and Edit show your own ratings. If a job already drawn for Practice appears on Today or Board, its model scores stay hidden until you rate it or choose **Can’t judge**. This includes Today cards, the saved job detail and Board rates. Today also omits scoring explanations and gaps during the blind review. Recording an application, a contact or a skip never completes that review.

## Reading a practice job in Discord

**Full posting** reads the frozen text locally. An expired link does not invalidate a useful rating. Rate what was saved even if a live page has changed. Use **Can't judge** if the saved posting is too incomplete. Card titles omit unchecked redirects and the bot updates existing linked cards in place on restart.

Only **Check live link** requests a public page. It prefers an unambiguous direct address already associated with that job ID. It can follow HTTP redirects or one distinct Apply link on an intermediary such as Dice, with at most six requests in a chain. It checks the actual browser destination for a matching title, employer, description and open posting signal. A successful check can be reused for up to ten minutes and an unsuccessful one for one minute in the running bot. The reader falls back to saved text after ten seconds. This never reserves a job, changes availability for the shortlist or spends a discovery request.

Himalayas confirms its own listing and [requires its supplied link for applications](https://himalayas.app/docs/remote-jobs-api). A Himalayas-only practice job uses the saved description with source credit. An independently recorded employer URL for the same job can still be checked for reading. Application links on the daily shortlist are unchanged.

## Check progress and export

The collection target is 400 independent jobs including held-out employers. Six days at 60 plus another 40 would finish in seven days. Discord’s **Keep going** can extend the current day. Aim for two or three [requirement judgments](discord.md#requirement-checks) on 120 jobs. Each set has up to five jobs. Skips and exposed ratings leave room for replacements. There is no extra search or model call just to refill the queue.

Use `--inventory` to count pending jobs for today, estimate how many distinct eligible descriptions remain in SQLite and see how many more you would need if all were usable. This check leaves the queue untouched. The count can change as jobs age, enter the regular shortlist or arrive from the scheduled feeds. Run `uv run --offline --no-sync jobagent reviews --practice` if you want to keep going past Discord's daily target. Enter two whole numbers for work and fit, in that order. For example, enter `9 6 Missing production ownership`. The note is optional. Enter `p` to pass or `q` to pause. The terminal stops at the initial dataset goal or when it runs out of jobs.

```sh
uv run --offline --no-sync jobagent reviews --inventory
```

The report separates training, held-out, skipped, pending and exposed examples from ordinary Discord ratings. It reports mean absolute score errors on comparable training examples and counts jobs crossing the fit cutoff of 7 in either direction. Stored agent scores can span several rubric versions. Re-score paired examples under a fixed baseline before making a model decision.

Blind review excludes picks and stretches as soon as the agent reserves them, even before morning delivery. If a job already in the review queue becomes a pick, the agent keeps any later rating separate from independent ratings. This applies even when the job has no Discord card. Ordinary daily and stretch ratings stay in `jobagent ratings` because those cards display model scores.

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

For work and fit, compare errors separately. At the fit threshold of 7, count qualifying matches recovered and extra false positives. Review how the model judges education, specialized tenure and production claims. Degrees affect fit through the model alone. Test clearance fields with values on the same line and in the next bullet. Check required levels, obtainable clearances, preferred sections and explicit negative values separately. Keep the held-out cases untouched until the candidate is fixed. Review the results with the owner before changing the nightly scorer.
