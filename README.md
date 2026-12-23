# Job Search Agent

A local job-search pipeline that finds up to three recent jobs a day that meet your work alignment and resume fit minimums. It searches data, ML, business operations, strategy, and finance roles. Each pick explains the fit with evidence from the posting. The owner handles application answers and submission.

## Current checkpoint

This branch saves deliveries locally and sends one Discord notice a day. The private site opens on **Today**, with **Applied**, **People**, **Archive**, **Outcomes** and **Practice** in the sidebar. Keep this branch separate from the live installation until the [planned rollout](docs/specs/site-first.md#milestones). Back up the database before upgrading to schema 29. Older releases cannot open it.

For an offline preview, run `uv run --offline --no-sync jobagent site --demo` in this worktree. Open the private link printed in the terminal. The **Demo** label identifies fictional data on port 8793. Contact research and employer checks use fictional results. LinkedIn, X and Apollo controls show a demo notice. Ctrl+C removes the temporary database. The demo ignores `--data-dir`, the private environment file and provider keys.

The nightly agent checks the local inventory first, including jobs saved by the FreeHire and Headcount pilot. It checks postings from the last 24 hours first. If fewer than three verified first-day matches meet both thresholds, it requests a FreeHire page, checks the results, then tries Headcount Labs and alternates while slots and budgets remain. If first-day slots remain, it checks eight of the 16 employer boards, HiringCafe, Himalayas and [Next Play](#connect-next-play) when connected. [Default employer boards](sample_data/public_boards.yaml)

## Automate an existing WSL setup

If the service is already active, update it once from the Ubuntu clone. The next scheduled search picks up the enabled sources automatically.

```sh
cd ~/job-search-agent
git pull --ff-only && uv sync --locked && systemctl --user restart jobagent.service
systemctl --user is-active jobagent.service
```

To check GPU discovery from an installed clone, run `uv run --offline --no-sync --env-file .env jobagent model-status`. This asks the installed llama.cpp binary to list devices without loading the model, searching for jobs or reading your profile. Expect `CUDA0` on a working NVIDIA installation. See [WSL runtime discovery](docs/scheduling.md#check-the-model-runtime) if the device list is empty.

### First installation

Stop the manual `jobagent post` process with Ctrl+C. From your Ubuntu clone, pull the update and install the scheduler with your GGUF path.

```sh
git pull --ff-only
uv run --locked --env-file .env python ops/install-wsl.py --model "$HOME/models/Qwen3.5-4B-Q6_K.gguf"
systemctl --user is-active jobagent.service
```

The service uses your existing profile and Discord settings. It checks the inventory at 02:00 Pacific, starts the local model when there are eligible jobs to score, and publishes the picks locally at 07:00 before notifying Discord. It catches up when your PC resumes. Setup, health reports, and service controls are in the [WSL scheduling guide](docs/scheduling.md).

## Posting age and personal outreach

The default daily limit stays at three. A posting must still meet the same work, fit and eligibility rules and pass the availability check. The agent fills the earliest window first. Only openings still within seven days at lookup time are eligible for contact research.

| Age at review | Use |
| --- | --- |
| Up to 24 hours | First priority for applications and outreach |
| Over 24 through 72 hours | Next priority for both |
| Over 72 through 168 hours | Last outreach window |
| Over 168 hours through 30 days | Application fallback only |
| Unconfirmed publication date | Last resort within the existing age screen, application only |

Date-only postings use midnight in the configured time zone and are labeled. First discovery and Himalayas feed updates do not establish outreach eligibility. The optional final reviewer can reorder peers within one window. Existing delivered ranks stay stable. A night with just older matches can use more of the existing discovery budget. None of the source caps change.

For optional contact research, add Monid or Exa keys to the WSL environment file and restart the service. The [contact guide](docs/discord.md#private-contact-research) covers usage limits, which job information leaves WSL, and how to record outreach.

## Track applications

After you submit an application, record it on the local dashboard or run `uv run --offline --no-sync jobagent applied` and paste the public posting URL. Existing Discord cards still accept **Applied**, **Log links** and **History** in the owner's daily channel.

**Rate** on an existing card is optional. Give separate scores for how much you want the work and how well your résumé supports the requirements. Applying or skipping never fills in these scores. See [application history and ratings](docs/discord.md#application-history-and-ratings) for the WSL alternative, local exports and privacy details.

### Private application and outreach dashboard

Once the shared site is deployed, the WSL service hosts it on `127.0.0.1:8791` by default. Print your private link in WSL from the `job-search-agent` folder.

```sh
uv run --offline --no-sync jobagent site --link
```

Open the complete link once in the browser you use for Discord links. The browser removes the key from the address bar and remembers it after sign-in. The morning notice links to **Today** at `/` without a key. All pages share that sign-in. Old `/board` links redirect to `/applied`. Keep the private link out of messages and screenshots.

`uv run --offline --no-sync jobagent site` starts the site in the terminal. If the same site is already running, the command prints its link and exits. A different listener on that port produces an error. Use Ctrl+C to stop a site you started in the terminal. The `outreach` and `reviews --web` subcommands are aliases of `site`.

On **Today**, open a pick to see pay, posting age, work and fit, supporting evidence and the saved description. When no pick qualified, the site shows any delivered close matches and their gaps. Open the employer page or posting to apply yourself. **I applied**, **Later** and **Skip** advance to the next job. Use **Undo** in the confirmation to reverse the last decision while it is still safe. Earlier undecided jobs stay available for 14 days, including jobs marked **Later**.

The contact card shows the evidence for a suggestion. Copy the address, check the profile and write and send any message yourself. **I reached out** records LinkedIn, Email or X and starts the existing follow-up timer. Use **Add someone** when you find a person independently. The notice for due follow-ups opens Applied.

Use **Log an application** on **Applied** to paste posting links. Search by company, title or person and open a job for its history and contact card. **Find a contact** checks eligible postings. **People** lists conversations and follow-ups. You send each message yourself.

By default the site reminds you after five weekdays to reach out or follow up. After 14 days without news, even a conversation moves to **The void**. Offers stay open. After another 90 days the service records an automatic rejection. **Archive** separates these from company rejections and also lists withdrawn, accepted and skipped jobs. Use **Got a reply** to bring back a conversation or **Reopen** to start again. **Outcomes** shows weekly totals, counts and rates.

See the [outreach guide and evaluation](docs/outreach.md) and [contact guide](docs/discord.md#private-contact-research).

## Collect blind ratings

Open [Practice](docs/reviews.md#local-review-desk) to label one job at a time. The page works with either practice setting. After rollout, use these commands in WSL to turn off scheduled Discord practice without changing the daily notice or the site.

```sh
uv sync --locked
uv run --offline --no-sync jobagent reviews --interface web
systemctl --user restart jobagent.service
```

Open the full private link printed by the command in your Windows browser and select **Practice**. You can bookmark `/practice` once the access key disappears. No terminal needs to stay open. Switching back with `uv run --offline --no-sync jobagent reviews --interface discord` and restarting the service keeps the same key and port.

Read the full saved posting on the left and score on the right. Press **9**, **7**, **Enter** to save work 9 and résumé fit 7. Use **0** for 10. Uncheck **Show qualification checks after saving** to do them later in **Checks**. **History** lets you find and correct your earlier ratings, including blind Discord ratings. No model scores appear in this view.

The goal is 400 independent ratings with two or three qualification judgments on about 120 jobs. Use `uv run --offline --no-sync jobagent reviews --inventory` for progress. Practice uses the same local dataset in the browser, [Discord](docs/discord.md#blind-review-setup) and the [terminal](docs/reviews.md#check-progress-and-export). Practice never applies, dismisses, reserves or reorders a job.

## Test personalized scores offline

Run `uv run --offline --no-sync jobagent pilot smoke` to exercise local training and comparison on fictional examples before you have any ratings. Use the WSL repository root with your installed Qwen GGUF and an idle llama-server port. No additional Python packages or training service are required.

To freeze your current independent ratings, train separate work and fit adapters and compare them on development employers, run the following command. Use a fresh name each time you include more ratings.

```sh
uv run --offline --no-sync jobagent pilot run first
```

This pilot trains the final scoring layer. The backbone stays frozen. The nightly scorer is unchanged. See the [experiment guide](docs/experiments.md) for the split, metrics, resource use and final holdout check.

## Fine-tune Qwen3.5-4B

The [QLoRA experiment](docs/qlora.md) compares two internal adapters, a matched frozen model, BM25 and the optional local pilot. Training dependencies live in a separate environment. Discord, the nightly scorer and the main lockfile require no ML packages. Private training and evaluation files stay local unless you explicitly transfer them.

## Connect Next Play

This source is optional. After updating the WSL service, run the following commands from the same Ubuntu clone. Keep the terminal open, follow the printed sign-in link in the browser on this PC within five minutes and approve only `nextplay:read`. Next Play requires an existing employee profile. Company or dual accounts are ineligible. [Next Play setup](https://nextplay.so/integrations/mcp)

```sh
uv run --offline --no-sync jobagent nextplay login &&
uv run --offline --no-sync jobagent fetch --source nextplay
```

The first command saves a private OAuth grant to `data/nextplay.oauth.json` (mode 600, ignored by Git). You need no new environment variables. Keep the link, callback and token file private. The second command runs a live search, adds full postings to the local inventory and counts how many new jobs pass local filters. It shares today's budget with the scheduler. It starts no model and sends no Discord messages. Local eligibility is the first step. The nightly run still needs to score each eligible job and verify the application destination before recommending it.

If a fetch stops after saving search pages, rerun `uv run --offline --no-sync jobagent fetch --source nextplay` after resolving the error. On the same local day, the agent skips completed pages and uses the remaining allowance to retrieve queued descriptions. **Next Play today** counts completed pages for the day. **This fetch** counts only new pages and jobs from this invocation. A job needs a full description before the local screen can count it.

Use `uv run --offline --no-sync jobagent nextplay status` to check the local grant. To see progress by search phrase, use `uv run --offline --no-sync jobagent coverage`. A search failure or account restriction appears in the health report and the other feeds can still deliver. Explicit eligibility denials suspend network retries until you resolve access and sign in again. For an unfamiliar tool format, share just the error line and counts.

To pause, set `nextplay.enabled` to `false` in `config.yaml` and restart the service. To disconnect, run `uv run --offline --no-sync jobagent nextplay logout` and revoke the connection in [Connected apps](https://nextplay.so/settings/connections). Previously imported jobs stay in the local database.

## Compare FreeHire and Headcount Labs

The optional source pilot compares live listings with your existing SQLite inventory using your current title, duties, metro, US remote, salary and experience rules. The manual command produces a comparison report. Its saved postings are available for the next nightly résumé review. The WSL service and `jobagent run` run the local-first workflow automatically. FreeHire works without a key. For Headcount, add `HEADCOUNT_LABS_API_KEY=your-key` to your local `.env` in WSL. The command reads that variable and sends it only to the Headcount API.

```sh
uv run --locked --env-file .env jobagent source-pilot
```

Use `--source freehire` to try just FreeHire, `--count-only` to see the size of each current query window without retrieving job records, or `--json` for the aggregate report. Counts from overlapping title batches can include the same jobs. The manual command defaults to reading up to ten rows from each batch, with at most 200 rows and 60 HTTP requests per source per run. Adjust `--page-size` (1–100) and `--max-records` for a larger pilot. Repeating the command resumes the saved searches.

- Headcount uses `title_advanced`. Each request stays within 200 characters and 64 tokens. The pilot counts the window before fetching rows and splits dense windows by first-seen time to keep short-lived cursors from restarting an entire backfill. After a window is fully covered, the next incremental pass uses `first_seen_since` with six hours of overlap. A rejected cursor restarts its pending time slice.
- Headcount has a fixed ceiling of **90,000 records per UTC calendar month** for this client. Before each page it checks the account's reported usage and reserves the whole page in SQLite. Missing quota information stops retrieval. A failed request whose charge is uncertain keeps its reservation. The client uses only the jobs count and list GET endpoints. Other clients using the same Headcount account spend from the same allowance.
- FreeHire uses title-scoped, quoted word groups with at most five alternatives. FreeHire quotes allow words in any order. The agent rechecks the configured Boolean expressions locally and leaves unstated pay and experience eligible. The guest agent endpoint returns descriptions and attributed application redirects. The pilot counts each query, pages by first-recorded date and saves its offset. The live index can shift between offset pages. A search that reaches FreeHire's 10,000-row limit records an incomplete historical window and continues looking for newer postings.
- `data/source-pilot.db` holds the records, checkpoints and budget. The baseline defaults to a read-only connection to `data/agent.db`. Supply `--baseline-db PATH` to compare another inventory. The report distinguishes stable ID or URL matches from possible employer/title overlaps, counts publication dates separately from first-seen dates, flags explicit test-posting markers, and groups application links by destination type. The 500-character description count measures how much text is available. The nightly scheduler imports eligible cached postings into the main inventory and sends them through normal résumé scoring and selection. Re-running the comparison itself only produces the report and updates the source cache.

Nightly pages default to up to 100 records each. `discovery_fallback.page_size` accepts 1–100. With the default eight requests per provider, four count/page pairs can retrieve up to 400 rows per provider. Counts, narrower time windows, a full shortlist and remaining quota can all reduce that number. Larger pages may consume more of the Headcount allowance. The monthly cap stays at 90,000.

The first request pair per provider samples recent postings for a rotating group of analyst and data science titles. The providers search different groups each night. A group only uses phrases already in the configured title queries. The first sample covers up to three days and later samples overlap by six hours within that window. This sample can miss jobs beyond its first page. Separate saved searches keep paging through all four tracks. Set `discovery_fallback.priority_titles` to `[]` to dedicate the whole budget to regular searches. `jobagent status` includes rows and new eligible jobs from the recent search.

The [December 10 source comparison](docs/progress.md#freehire-and-headcount-labs-source-pilot) records the live results.

## Run from a local clone

From the repository root with Python 3.12 and uv, run the following commands.

```sh
uv sync --locked
uv run --locked jobagent fetch
uv run --locked jobagent filter
```

`fetch` creates `data/agent.db` on the first run. It recognizes repeat listings by URL, normalized company/title/locations, and provider listing IDs. Each feed reports its results independently, including any openings it saved before a failure. A matched listing keeps its job ID, first-seen time, scores, picks, and feedback.

`filter` reads the database and prints eligible jobs and rejection counts. Use `filter --json` to inspect each posting's decision or `filter --config PATH` to use a custom policy.

- The 30-day window uses the publication date when available and the first-seen time otherwise. A date-only posting qualifies through the entire cutoff day in the configured timezone. Triage skips jobs with a current score or feedback, along with picks from earlier days.
- Title queries, deny lists, and job duties determine which tracks reach triage. Two configured duty signals can identify a track under an adjacent or generic title. Overlapping matches remain one posting with multiple possible tracks.
- The location check accepts US remote or an office in a configured metro, including its suburbs. The defaults cover NYC and North Jersey, central NJ and the NJ side of the Philadelphia metro, Seattle, Boston, Chicago, Northern Virginia and DC, Austin, Dallas–Fort Worth, Houston, Raleigh–Durham, Atlanta, Los Angeles, Orange County, San Diego, Minneapolis–St. Paul, Denver, Boulder, Colorado Springs, Fort Collins–Loveland, and the San Francisco Bay Area. A state-only label needs a specific worksite in the posting.
- The annual base-pay floor is $80,000 USD. A $70,000–$95,000 range qualifies and is labeled as crossing the floor. A $65,000–$75,000 range is excluded. Undisclosed or unverified base pay stays eligible with a label. When the employer publishes different ranges by location, a qualifying office or remote option must have suitable or undisclosed pay. Hourly rates use the published weekly hours or a full-time equivalent of 2,080 hours per year. Part-time postings with unspecified hours get an unverified label.
- The default experience limit is five required years. A six-year minimum is excluded before model scoring. A range of five to seven years, a preferred seven years, or an unstated minimum can proceed to resume review.
- Greenhouse, Lever, and Ashby are low effort. Workday is high effort. Other application systems receive an unknown label.

## Score with a local model

For manual triage, start a llama.cpp server with a local instruct GGUF and keep its terminal open while triage runs. The configured API is `http://127.0.0.1:8080/v1`. The server reports the default model through `/v1/models`.

```sh
llama-server -m /path/to/instruct-model.gguf -ngl 99 -c 16384 -np 2 --host 127.0.0.1 --port 8080
```

With llama.cpp build 13132, these settings give each of the two slots 8,192 tokens. That leaves room for a complete resume, a long posting, and the structured answer.

Run the server in the same WSL distribution as the agent. If triage cannot reach `/v1/models`, wait for the model to load and check the address from a second WSL terminal.

```sh
curl -fsS http://127.0.0.1:8080/health
curl -fsS http://127.0.0.1:8080/v1/models
```

Place your resume profile in `data/master_resume.yaml` using the JSON-compatible structure in `sample_data/master_resume.yaml`. Give each accomplishment its own unique ID and describe its scope, including independent project work. The local model sees every resume entry and the full stored posting when assessing qualifications. An optional `provenance` on each bullet identifies employment, an internship, an independent project, education or advisory work. The local reviewer also receives the role and organization metadata. Optional `goals` guide work alignment. You can add private copies of the track rubrics under `data/rubrics/`.

The setting `selection.maximum_required_experience_years` governs which jobs can enter the search and shortlist. For a role offering multiple degree paths, intake uses the smallest mandatory minimum. Fit checks the minimum for a degree the candidate has documented.

Set the top-level `professional_experience_years` number in the private `data/master_resume.yaml` to your total professional experience. The agent also accepts the older `experience_years_upper_bound` field. With neither value, it checks dated employment or internship entries and caps fit at 7 if a stated minimum cannot be established. A posting with no minimum stays eligible. A candidate with four years can receive up to 7/10 on a five-year requirement. Independent projects can support methods, while specialist tenure needs an explicit duration or dated roles in the field. Use `provenance` labels such as `employment`, `independent_project`, or `education` to distinguish bullets.

```sh
uv run --locked jobagent triage
uv run --locked jobagent status
```

Use `--profile PATH` to choose a different profile or `--limit N` to cap one run. Normal triage stops when the daily slots are filled. Use `triage --all` to evaluate the whole unscored queue, or `triage --rescore` to refresh eligible, unshown roles after changing your resume. Triage scores work alignment from the duties and your goals on a 1–10 scale. A 6 represents an acceptable bridge, a 7 involves recurring quantitative decisions, and 8–10 reflect increasing ownership of your preferred work.

### How fit and work alignment are scored

Work alignment uses the full posting, goals and track rubrics. It never sees résumé facts. Its explanation quotes the posting. The separate fit review sees the complete résumé and posting, without goals or the work score.

The hybrid fit scorer runs locally. Its weights are starting assumptions and have not been fitted to application outcomes. It requires no new model, service, API key or dependency.

1. The agent extracts mandatory qualifications and duties, skipping preferences and administrative steps. It checks degree paths, professional credentials, relevant experience and ownership. A missing mandatory degree or recognized license caps fit at 3. Unmet years, specialist experience or required ownership keep fit below 8. Projects can demonstrate a method without establishing professional tenure.
2. The classical component measures distinct skill coverage. It groups aliases and common alternatives such as Python or R. A required skill counts twice as much as a duty skill. Employment gives full credit, independent projects 90% and education or labeled skills lists 65%. When a posting states a minimum, documented time up to that minimum contributes 20% of this component. Repetition earns no extra credit.
3. Local BM25 retrieval suggests evidence. Qwen checks up to six criteria and reviews the remaining material statements for unmet essential work. For up to two disputed criteria, the agent can submit one to three complementary facts to the evidence and scope reviews, including a fact Qwen already cited. For example, one project can show SQL and another Python. A deployment in one project and use of production data in another cannot establish production deployment. Both reviews must accept the same evidence to clear a disputed requirement. A failed or incomplete model response cannot promote a job.
4. When the literal match fails on a method, scope or other task, the agent can ask Qwen to look for equivalent work in the résumé. This requires at least 7.5/10 classical coverage across at least two matched skill groups, preliminary fit of at least 5 and at most two disputed checks. This extra local request sees only those tasks and substantive résumé facts. It can propose up to three IDs per task or return an empty list. A named tool must still be documented. The agent checks every ID and requires separate evidence and scope approvals. Invalid responses follow the normal retry and deferral policy.
5. For a fully reviewed job, Qwen’s evidence contributes 70% and classical coverage 30%. With just one recognized skill group, coverage gets 15%. With none, the agent uses the evidence alone. Required checks count twice, partial duties earn half credit and missing duties earn zero. Only one ordinary duty can remain open, with at least two verified checks and two corroborated skill groups. The digest identifies that gap. A remaining mandatory gap cannot be offset. Fit 9 or 10 still requires verified work exceeding the requested scope.

The base evidence score is nine times the weighted fraction supported. The agent rounds the blend to the nearest whole point, with halves rounding up, and caps it at 8. A fully covered job at 8 gains one point per verified above-scope check, up to 10. See `assessment.components` in SQLite for the inputs, limits and review decision. A missing component means the agent stopped early, for example at a missing degree.

SQLite checkpoints work and fit separately. A retry reuses a completed half only if its inputs match. The scheduler defers an individual timeout, output limit, context overflow or exhausted validation retry for the night. Treat trace files and individual job audits as private.

### Recheck a previous near miss

The next scheduled run automatically checks earlier unshown near misses that cleared the local work floor. It considers fit 6–7 with one or two disputed checks. For criteria versions 3 and 4 it can also reconsider a 5 when two of three checks were disputed. It skips those versions if the evidence was already reconsidered or the score was blended. A local screen checks the current résumé before launching Qwen. When a single ordinary duty lacks proof, the rest of the evidence can still earn a full review. That duty stays in the denominator.

Criteria version 6 also revisits older ownership gaps tied to learning benefits, explicitly excluded duties or work assigned to another team. Other version 5 scores stay cached. Every completed recheck saves prior scores in `assessment.previous`. Existing rules for age, work, feedback, shown jobs, availability, credentials and tenure still apply. The agent stops when verified jobs fill the open slots.

To run only the affected rechecks now, use the following command from the WSL checkout.

```sh
uv run --locked jobagent triage --recheck-misses
```

This uses the installed WSL model launcher on demand, prints score changes, saves completed assessments and checks the public links of finalists. It previews the main matches or a separate set of verified stretches if the main list is empty. It leaves daily slots open and makes no Discord, subscription reviewer or job discovery calls. The next scheduled run can select the saved scores. Use `--limit N` to restrict the number reviewed. For an earlier run’s original counts, run the date-specific audit below first.

### Verify saved matches without running the model

```sh
uv run --offline --no-sync jobagent verify-matches
```

This checks public availability for current, eligible finalists in order until the open slots are covered. It reuses valid checks, prints any exclusions for closed or unverified links, and previews verified matches. It can update the link cache and restore the source application URL. It makes no discovery requests, runs no inference, reserves no picks and sends no Discord messages. The `--offline` flag applies to uv. The agent still needs network access for uncached status checks.

With `triage --recheck-misses`, the report counts only scores saved by this command and labels previously scored jobs in the preview. It shows why local screening skipped jobs. A verified evidence score of “not calculated” means the weighted decision was never reached.

With `verify-matches`, the preview summarizes saved hybrid rechecks from the local calendar day. A mixed day also shows separate counts by criteria version. Use `--rechecked-on YYYY-MM-DD` to see another day's score changes alongside **current** availability. The offline `audit-misses --date YYYY-MM-DD --summary` includes the same recheck statistics. These cover the latest scores still on file with a saved previous fit, including rechecks outside the scheduled run window. A scheduled recheck can appear in both groups. The counts should not be added.

Triage requests direct JSON with reasoning disabled. If a server returns reasoning without an answer, restart `llama-server` with `--reasoning off` and retry triage.

If you started `llama-server` manually, stop it with Ctrl+C after triage. The agent shuts down a server it starts itself. SQLite retains the picks and feedback.

## Save the daily shortlist

```sh
uv run --locked jobagent select
```

`select` saves up to three picks overall. All locations require résumé fit ≥8/10. US remote, the SF Bay Area, San Diego, NYC, Chicago and Seattle require work alignment ≥6/10. Other approved metros require ≥8/10. Richardson qualifies geographically through Dallas–Fort Worth. Each posting needs at least one eligible worksite with qualifying or undisclosed pay, and the lower work threshold requires such a core or remote option. The agent checks known publication dates newest first. Jobs with unconfirmed dates come last. A cached qualifying score counts at its place in that order. Ties among already scored jobs favor combined score, resume fit, application effort and target companies. Parallel inference schedules at most as many possible winners as there are open slots. Rerunning selection under the same scoring rules preserves today's ranks. Unshown scores remain available for 14 days from scoring while the posting is within the configured age window. The supplied config declares `selection.score_scale` as 10. Custom configs from the five-point version retain their equivalent cutoffs.

A public availability check runs on candidates that qualify for a slot. Greenhouse, Lever and Oracle can confirm a specific published requisition. The agent also reads public employer pages, follows FreeHire redirects, and recognizes UKG's job-specific application status. An employer closure message or a missing requisition can rule out a job even if an aggregator still lists it. A blank page, sign-in wall, rate limit or temporary error defers the job. SQLite caches verified openings for up to two hours, confirmed closures for seven days, and uncertain results for at least one hour. A posting deadline shortens the active cache and a longer Retry-After extends a deferral. The nightly pipeline continues in posting-date order until all three slots have verified jobs or its eligible inventory and discovery budget are exhausted.

Pending picks are checked again at delivery against current office/remote eligibility, salary, experience, age, scores and feedback. Delivered picks count toward the daily limit even if Discord is offline. The database retains the scores from earlier scoring versions.

Himalayas protects its web pages against automated checks. A finalist uses the [single-job status API](https://himalayas.app/docs/remote-jobs-api) in place of a page request. A matching open record must include its own application link. A 410 or passed deadline confirms closure. An unknown path, access restriction, rate limit or incomplete response leaves the job unverified. A cached 403 from the old listing page can be checked immediately through the API. API failures keep their retry times. The agent caches a successful lookup for at most 15 minutes. This confirms the listing on Himalayas, which can differ from the employer’s final application form.

To inspect and replay one digest from WSL using the canonical local résumé, run the following command. Adding `--details` includes the stored job text, original trace outputs found for the saved model and date, numbered requirements, and the new evidence and scope verdicts. The replay uses the local model and checks the public links. It leaves scoring and delivery tables untouched.

```sh
uv run --locked --env-file .env jobagent audit-picks --date 2026-12-11 --replay
```

In a checkout installed with `ops/install-wsl.py --model`, replay uses the saved GGUF and llama-server paths. It waits for ongoing triage, reuses a running server, and shuts down a server it starts. To override either path, set `JOBAGENT_MODEL_PATH` or `JOBAGENT_LLAMA_SERVER` in your shell or local `.env`. Omit `--replay` to read the saved digest without loading a model.

### Compare reasoning on the same local model

Use a saved pick date and an internal job ID from `uv run --offline --no-sync jobagent select --json` or a pick audit. Omit `--job-id` to compare the whole digest.

```sh
uv run --locked --env-file .env jobagent audit-picks --date 2026-12-11 --job-id 1 --compare-reasoning --summary
```

The comparison waits for triage to finish and needs an idle port. It runs the same GGUF twice in sequence, with one 8,192-token slot. The second pass requests up to 256 extra tokens for reasoning. The managed server must support `--reasoning-budget`. Neither pass queries job sources, checks links, posts to Discord, calls a subscription reviewer, or writes to the database. Nightly reasoning stays off.

The summary shows both scores, total inference time, per-call token counts when available, and the failed stage when applicable. A blank fit means the assessment did not complete. A mode warning means the response did not confirm the requested setting. Compare evidence locally before enabling any change. `--details` includes private text and traces. The agent discards model reasoning text. Use `--summary` in place of `--details` to omit job and résumé text.

When ranks remain open, the CLI shows how many other recent, unacted-on scores in your tracks and locations fell below fit, alignment, or both. `select --json` returns the ordered picks and the same counts in `shortfall`. Use `uv run --offline --no-sync jobagent filter` to see earlier exclusions such as posting age and location.

### Diagnose an empty shortlist

To see the current unshown jobs one point below fit across recent runs, use `uv run --offline --no-sync jobagent audit-misses --recent`. This prints public posting links and recorded gaps without checking availability. To preview the active subset when there are no regular picks, use `uv run --offline --no-sync jobagent verify-matches --near-misses`. Neither command marks jobs shown.

Use the local date of the search. This command reads existing SQLite records, needs no résumé or API keys and makes no calls to the model or the job sources.

```sh
uv run --offline --no-sync jobagent audit-misses --date 2026-12-15 --summary
```

The summary shows the saved scores still available for that run, the work and fit thresholds they cleared, the fit distribution, the most common gaps, source activity and deferred jobs. Each job counts once per gap category and can have multiple categories. One flagged check can leave other checks unverified. Criteria version 2 includes the administrative requirement fixes. Version 3 introduced hybrid scoring. Version 4 adds combined evidence review and records the reasons for fit limits. Version 5 adds a targeted search for equivalent work when coverage is strong and the initial evidence is disputed. Older rows marked `v3 flagged` report the stored gap categories because those scores did not record which rule stopped the review. For a passing score the summary shows the local job ID and available evidence of delivery, filtering or link status. A newer link check can replace the original status. No job text, URLs or résumé details appear in the summary. A later rescore can replace an older result.

In the recheck summary, `blended` counts jobs that used both scores. `semantic` means there were no recognized skill groups to weight. `limited` indicates a qualification or scope constraint. `incomplete` indicates too little verified evidence, which can include a review that stopped early. `unresolved` means the remaining gaps exceeded the allowance for a secondary duty. The second-review count overlaps those categories.

On an empty day, the Discord notice can include the reason from **Recent unshown jobs**. It covers eligible scores from this run and earlier nights, including jobs that missed cutoffs or had closed or unverified links. See the health report for scoring totals. A deferred posting has no completed assessment from that attempt. It can be retried on a later night if still eligible.

### Inspect jobs just below the fit cutoff

Use the local search date, including a day with no picks. First review the jobs locally without seeing scores. Then compare your judgment with the saved checks for the same sample.

```sh
uv run --locked jobagent audit-misses --date 2026-12-14 --blind
uv run --locked jobagent audit-misses --date 2026-12-14
```

Both commands read SQLite without changing it. They make no network or model calls. The blind view shows application links and posting excerpts. Keep those links local. Judge fit and your application decision separately. A job you skip for pay can still be a good fit.

The comparison view omits links, résumé text, fact IDs, model replies and private explanations. It includes job titles, companies, public requirement excerpts, profile years used by the current rules and counts of terms found in the current résumé. Check it before sharing. The term counts cover a small vocabulary of tools and methods, separated by required qualifications and duties. Alternatives can contribute several terms. A mention tells you nothing about professional depth. An unverified check has no final scope verdict.

The report samples up to eight jobs per score in the two bands directly below your fit cutoff. Change the limit with `--per-fit`. It uses the current market-specific work thresholds and the latest available score per job from the current scoring revision inside the scheduled run window. Rescores can overwrite older data. The report diagnoses fit, so it does not recheck age, application history or live availability. Use it for calibration only.

To see the full text the agent has on file, use the internal job IDs from `uv run --offline --no-sync jobagent select --json` or an audit. For example, the following command prints two stored descriptions and their source links. Press `q` to leave the viewer.

```sh
uv run --locked jobagent show-job 1 2 | less
```

This command works offline and does not check whether applications are open. A stored description can be shorter than the employer's original. Review the complete qualification sections before labeling a role.

Version 0.0.23 lets affected, unshown jobs return to the regular queue when an old gap flagged an application step, a source credit, an equivalent degree or platform option, or a metric definition duty treated as ownership. The agent still checks eligibility, respects feedback and stops when the shortlist is full. It replaces an affected score for the same model only after completing a new review. There is no need to rescore the database manually.

### Rank the finalists with a subscription CLI

With two or three new finalists, the default reviewer is Codex. It can reorder jobs in the same posting window and flag thin qualification evidence in the same call. Qwen has already compared each full posting with the full résumé. Codex receives local job IDs, both scores, track, required years, application effort, target-employer status and topics matched in duties and locally reviewed qualifications. The agent also sends counts of criteria, scope confirmations, distinct primary facts, repeated use of one fact and overlap with local retrieval suggestions. It keeps free-form posting text, résumé text, résumé IDs, explanations and credentials out of the Codex prompt. A flag adds a note in the ranking report. It cannot change a score, disqualify a candidate or add a new one. Zero or one new finalist needs no review.

Install the current Codex CLI in the Ubuntu distribution running the service. Sign in there with your ChatGPT account. Check the agent's access at any time, including on a day with no picks. This check runs the CLIs' sign-in status commands and consumes no model allowance. [Codex CLI setup](https://developers.openai.com/codex/cli/) · [Codex authentication](https://learn.chatgpt.com/docs/auth)

```sh
codex login
uv run --locked --env-file .env jobagent ranker-status
```

The service looks for each CLI on its PATH, in `~/.local/bin` and in `~/bin`. If your interactive shell can find Codex but the nightly health report says it is unavailable, run `command -v codex` in Ubuntu and put the absolute path in `JOBAGENT_CODEX_BIN` in your local `.env`. Claude accepts `JOBAGENT_CLAUDE_BIN` the same way.

| Desired behavior | Local setting |
| --- | --- |
| Codex first, then local ranking on failure | Shipped default |
| Codex first, then Claude on failure, then local | Add `JOBAGENT_SHORTLIST_FALLBACK=claude_cli` to `.env` |
| Claude first, then local | Set `JOBAGENT_SHORTLIST_PROVIDER=claude_cli` and `JOBAGENT_SHORTLIST_FALLBACK=local` |
| Local ranking throughout | Set `JOBAGENT_SHORTLIST_PROVIDER=local` |

To enable Claude, install Claude Code in WSL and run `claude auth login` with your Claude plan. Its restricted worker receives each finalist's full public title and job description along with the same local signals. Both providers return an ordered list of IDs and, when evidence counts are present, a subset to double-check. The agent validates both lists before using the response. Existing ranks and delivery times persist across retries. The scheduled service loads `.env` automatically. For manual selection with these overrides, use `uv run --locked --env-file .env jobagent select`. [Claude CLI](https://code.claude.com/docs/en/cli-reference) · [Claude plan usage](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan)

`providers.shortlist.daily_call_limit` defaults to two CLI attempts per local calendar day, shared across providers, manual selection and the scheduler in the same inventory. Its maximum is 40. A typical reviewed night uses one Codex attempt. A rate limit, timeout, missing CLI, ineligible sign-in or invalid reply uses the configured fallback. Local ranking reuses Qwen's saved scores and the recency tie-breaks. The agent records the outcome in `select`, the scheduled health report and SQLite. Subscription usage is subject to your account's allowance and any overage settings you have enabled. The agent does not enable billing or use API-key sign-ins. [ChatGPT usage](https://learn.chatgpt.com/docs/pricing) · [Claude usage](https://support.claude.com/en/articles/11145838-use-claude-code-with-your-pro-max-or-ultra-plan)

## Deliver locally and notify Discord

Create the bot and set the three local Discord values using the [Discord setup guide](docs/discord.md). After `select`, run the following command from the repo root.

```sh
uv run --locked --env-file .env jobagent post
```

`post` saves today's verified picks locally, prepares contacts and sends one notice in the daily channel. The notice mentions only the owner when there are matches or follow-ups due. It includes counts and the local link without an access key. An empty day gets a short message without a mention. The command keeps listening for buttons on existing cards until stopped.

### Stretches on empty days

With the 8/10 fit floor, a day with zero main picks can have up to three **close matches** (stretches). Each has exactly 7/10 fit and a recorded gap. The work minimum still applies in each market. Stretches must pass the same location, age, salary, experience, prior-action and availability checks. Newest openings come first. The agent skips closed and unverified links and continues down the list. A valid active check can be reused for two hours. Link verification only confirms evidence that the posting is open. Review the qualification gap before applying.

Stretch checks happen at delivery. They never stop discovery, fill a main slot, use a ranking call or change a score. SQLite records each delivered stretch so it stays out of future runs. Set `selection.show_stretches_when_empty` to `false` to disable automatic close matches.

Use `--once` to refresh today's local picks and exit without starting another listener. It can retry a failed notice. A saved receipt prevents a second message.

```sh
uv run --locked --env-file .env jobagent post --once
```

## Discovery and coverage

The agent keeps its inventory and review history in `data/agent.db`. Newest eligible openings reach the local model first. Previously scored, unshown openings can still fill a later shortlist while fresh. Only three verified first-day matches can end discovery early. After the scheduled searches, older matches can fill open slots.

| Source | What a successful fetch covers | Nightly behavior |
| --- | --- | --- |
| Direct employer boards | Greenhouse hosts Airbnb, Affirm, Anthropic, Chime, Coinbase, DoorDash, Faire, Mercury, Oscar Health and StackAdapt. Ashby hosts Modal, Plaid, Ramp, Snowflake and Vanta. Lever hosts Wealthfront. | Fetch each selected employer’s public listings and follow Lever pages to the end. The default schedules eight employers per night and remembers its place after missed nights. |
| Himalayas | Remote job board that gathers employer openings and also accepts direct posts. The agent searches its US-remote feed. | Refresh page one and resume older numbered pages for Data Analyst and one rotating phrase. Allow four discovery requests per local calendar day, including failed attempts. Finalist availability checks are separate. |
| HiringCafe | Cross-employer search returning up to 25 results per query. | Rotate titles through US-remote, nationwide hybrid/onsite, and metro-centered searches. Allow up to eight searches and ten full descriptions within 20 total HTTP requests per local calendar day, including setup and retries. |
| Next Play | Optional startup discovery through the official MCP. Requires a local read-only login. | Up to four 20-result searches and 12 full descriptions within 24 MCP requests per local day, shared across manual and scheduled fetches. |

Run `uv run --locked jobagent sources` to see your employer list, nightly board count and enabled aggregators. The local database tracks the employers selected for each search night. A retry reuses that night’s group. The next run prioritizes employers least recently scheduled, including any newly added employers. Every full posting faces the same local title or duties, age, location, pay and required-experience checks before scoring. The query radius helps HiringCafe find jobs around a metro center.

**Himalayas.** Set the first item in `himalayas.phrases` to the search to run nightly. The remaining phrases rotate. Each page's stable IDs and full descriptions are saved in the same transaction as its page number. Successful pages survive restarts. An empty page ends the walk and the next visit begins a fresh pass. A short page or a repeated ID can occur before the end. Provider estimates and page contents change as employers add and close jobs. Only the US-remote search uses this source. [Himalayas public API](https://himalayas.app/api)

Himalayas supplies the most recent update in `pubDate`. The original opening date can be older, even when the feed date at discovery falls inside the age limit. Later updates do not reset the stored age. A listing keeps its `guid` for deduplication and its attributed `applicationLink` for applications.

If a listing shows an earlier **Open since** day, use `uv run --locked jobagent record-opening URL YYYY-MM-DD` with its Himalayas URL and the day you verified. This replaces the stored feed timestamp with the earlier opening day for that exact listing in SQLite. It affects ordering and all age checks, even with a cached active status. Repeating the command is safe. It cannot move a job forward in time or change scores, feedback or delivery history. It requires no network or model calls. Other listings keep the feed date until a correction is available.

**HiringCafe.** `tracks.*.discovery_phrases` sets priority titles. With the supplied configuration, two of three turns per track go to priority titles and one to other title aliases. Periodic searches omit the experience filter to catch employers with missing metadata. The public connector exposes a single batch and offers no next-page parameter. An ID returned by any query enters the same local queue. IDs awaiting descriptions carry over within the posting window. The agent requests descriptions newest first. For ties on one date, it uses available card titles, locations and experience to favor analyst and data scientist openings within the search policy. Missing metadata leaves an ID in the queue. Cards only guide the order of the ten daily detail requests. Full postings still go through the normal filters and scoring. Previously seen IDs retain their history after that queue expires. Private resume data stays local. [HiringCafe connector documentation](https://hiringcafe.com/documentation/hiringcafe-claude-connector)

**Next Play.** The first two entries in `nextplay.phrases` refresh on each discovery day. The third search rotates through other phrases. The fourth continues one of the first two searches from a saved offset through 200 when available, or tries another phrase. This samples the feed and can miss jobs. The connector reserves requests before sending them and honors provider cooldowns. Next Play also applies a rolling allowance shared across your connected apps. Repeated or empty pages can use that allowance. [Connector limits](https://nextplay.so/agents.txt)

The only supported tools are `search_jobs` and `get_job_details`. The agent sends search terms and job identifiers to Next Play. Your résumé and model scores stay out of those requests. The local queue deduplicates IDs, links known employer URLs and carries unprocessed hits forward while fresh. Search previews help order details. A full description is required for scoring.

For a read-only report, run `uv run --locked jobagent coverage`. Add `--phrase "data analyst"` for that search. It reports page positions, new and repeated IDs, eligible jobs awaiting scoring, current scores and local deliveries. On the first run after updating, Himalayas history starts with its first successful fetch. Run `fetch --source himalayas` or `fetch --source hiringcafe` to fetch one of them manually.

## Board lists and checks

For your own board list, copy `sample_data/public_boards.yaml` to `data/companies.yaml` and edit the company names, ATS providers and board slugs. Your local file takes precedence over the defaults. Set `employer_boards.per_night` in `config.yaml` to the desired number of employers or `null` to check the whole list when the employer-board stage runs. One board can require multiple requests for pagination or retries. Use `fetch --source boards` for the scheduled group or `fetch --boards PATH` to explicitly fetch every board in that file. The YAML files use JSON syntax so the standard library can read them.

Run `uv run --locked pytest` to test with fictional postings. For a live smoke test that uses a disposable database, run the following commands.

```sh
demo_dir=$(mktemp -d)
uv run --locked jobagent --data-dir "$demo_dir" fetch
uv run --locked jobagent --data-dir "$demo_dir" filter
uv run --locked jobagent --data-dir "$demo_dir" triage --profile sample_data/master_resume.yaml
uv run --locked jobagent --data-dir "$demo_dir" select
```

A repeat fetch inserts zero rows when the live boards return the same listings. If a new role appears between the requests, the agent can insert it as a new posting.

See [DESIGN.md](DESIGN.md) for the scope and milestone sequence and [docs/progress.md](docs/progress.md) for checkpoint results.

The site bundles Alegreya by The Alegreya Project Authors under the [SIL Open Font License 1.1](src/jobagent/site/fonts/OFL.txt).
