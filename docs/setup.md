# Setup and operation

How to install, configure and run the agent. Start with the [project overview](../README.md) if you are new here.

The agent finds up to three recent jobs a day that meet your work alignment and resume fit minimums. It searches data, ML, business operations, strategy, and finance roles. Each pick explains the fit with evidence from the posting. The owner handles application answers and submission.

## Current checkpoint

The agent saves deliveries locally and sends one Discord notice a day. The private site opens on **Today**, with **Applied**, **People**, **Archive**, **Outcomes** and **Practice** in the sidebar. To move an existing installation to this release, use the [upgrade command](scheduling.md#upgrade-an-installed-service). It backs up the database first. Older releases cannot open an upgraded database.

For an offline preview, run `uv run --offline --no-sync jobagent site --demo` from the repository root. Open the private link printed in the terminal. The **Demo** label identifies fictional data on port 8793. Contact research and employer checks use fictional results. LinkedIn, X and Apollo controls show a demo notice. Ctrl+C removes the temporary database. The demo ignores `--data-dir`, the private environment file and provider keys.

The nightly agent checks the local inventory first, including jobs saved by the FreeHire and Headcount pilot. It checks postings from the last 24 hours first. If qualifying first-day matches leave open seats, it requests a FreeHire page, checks the results, then tries Headcount Labs and alternates while slots and budgets remain. If first-day slots remain, it checks eight of the 16 employer boards, HiringCafe, Himalayas and [Next Play](#connect-next-play) when connected. [Default employer boards](../sample_data/public_boards.yaml)

## Automate an existing WSL setup

[Install and check Nemotron](#install-the-nemotron-scorer) before restarting an existing service. Stop any manual model servers first. The automatic service starts each worker on demand.

```sh
cd ~/job-search-agent
git pull --ff-only && uv sync --locked && systemctl --user restart jobagent.service
systemctl --user is-active jobagent.service
```

To check GPU discovery from an installed clone, run `uv run --offline --no-sync --env-file .env jobagent model-status`. This asks the installed llama.cpp binary to list devices without loading the model, searching for jobs or reading your profile. Expect `CUDA0` on a working NVIDIA installation. See [WSL runtime discovery](scheduling.md#check-the-model-runtime) if the device list is empty.

### First installation

Install the scorer first. The optional `--model` argument configures a Qwen GGUF for model notes. The default rules mode needs only the installed Nemotron scorer. Stop the manual `jobagent post` process with Ctrl+C. From your Ubuntu clone, pull the update and install the scheduler.

```sh
git pull --ff-only
uv run --locked --env-file .env python ops/install-wsl.py
systemctl --user is-active jobagent.service
```

The service uses your existing profile and Discord settings. It checks the inventory at 02:00 Pacific, starts the local model when there are eligible jobs to score, and publishes the picks locally at 07:00 before notifying Discord. It catches up when your PC resumes. Setup, health reports, and service controls are in the [WSL scheduling guide](scheduling.md).

## Posting age and personal outreach

The default daily limit stays at three. Each pick must meet the work, fit, eligibility and [link rules](#save-the-daily-shortlist). Confirmed openings come first. The agent uses these windows within each group. The agent looks for contacts on every delivered main pick with a confirmed open link. This includes older and undated picks. Stretches get no automatic lookup. **Find a contact** uses the same rule for main picks. For a pasted application, the posting must be at most seven days old.

| Age at review | Use |
| --- | --- |
| Up to 24 hours | First priority |
| Over 24 through 72 hours | Second priority |
| Over 72 through 168 hours | Third priority |
| Over 168 hours through 30 days | Fallback |
| Unconfirmed publication date | Last resort within the existing age screen |

Date-only postings use midnight in the configured time zone and are labeled. First discovery and Himalayas updates do not prove when a job was posted. Outreach statistics still use the seven-day window at application. The optional reviewer breaks ties within the same confirmation group, age window and match odds. Existing delivered ranks stay stable. A night with just older matches can use more of the existing discovery budget. None of the source caps change.

The job poster can appear without a key. The agent saves the poster with the link check for up to seven days. The agent reads the public LinkedIn job page it already opened. It skips people searches for a poster. A capped Monid email lookup can take 60 seconds per run or status check. The morning notice still waits at most 60 seconds.

For optional provider searches, add Monid or Exa keys to the WSL environment file and restart the service. The [contact guide](discord.md#private-contact-research) covers usage limits, which job information leaves WSL, and how to record outreach.

## Track applications

After you submit an application, record it on the local dashboard or run `uv run --offline --no-sync jobagent applied` and paste the public posting URL. Existing Discord cards still accept **Applied**, **Log links** and **History** in the owner's daily channel.

**Rate** on an existing card is optional. Give separate scores for how much you want the work and how well your résumé supports the requirements. Applying or skipping never fills in these scores. See [application history and ratings](discord.md#application-history-and-ratings) for the WSL alternative, local exports and privacy details.

### Private application and outreach dashboard

The WSL service hosts the site on `127.0.0.1:8791` by default. Print your private link in WSL from the `job-search-agent` folder.

```sh
uv run --offline --no-sync jobagent site --link
```

Open the complete link once in the browser you use for Discord links. The browser removes the key from the address bar and remembers it after sign-in. The morning notice links to **Today** at `/` without a key. All pages share that sign-in. Old `/board` links redirect to `/applied`. Keep the private link out of messages and screenshots.

`uv run --offline --no-sync jobagent site` starts the site in the terminal. If the same site is already running, the command prints its link and exits. A different listener on that port produces an error. Use Ctrl+C to stop a site you started in the terminal. The `outreach` and `reviews --web` subcommands are aliases of `site`.

On **Today**, open a pick to see pay, posting age, work and fit, the scorer and the saved description. **Main requirements** quotes up to six required lines or, when there are none, duties. **Check first** flags up to three issues with credentials, years, absent required tools or ownership. An uncertain credential prompts you to check whether it is required. A separate **Stretch** can appear beside the picks. Open the employer page or posting to apply yourself. **I applied**, **Later** and **Skip** advance to the next job. Use **Undo** in the confirmation to reverse the last decision while it is still safe. Earlier undecided jobs stay available for 14 days, including jobs marked **Later**.

The contact card shows the evidence for a suggestion. The same poster can appear on several jobs. A warning flags previous contact. The agent skips people abroad unless they posted the job, are the named hiring manager or have conflicting US location evidence. The card flags these exceptions. Copy the address, check the profile and write and send any message yourself. **I reached out** records LinkedIn, Email or X and starts the existing follow-up timer. Use **Add someone** when you find a person independently. The notice for due follow-ups opens Applied.

Use **Log an application** on **Applied** to paste posting links. Search by company, title or person and open a job for its history and contact card. **Find a contact** checks eligible postings. **People** lists conversations and follow-ups. You send each message yourself.

By default the site reminds you after five weekdays to reach out or follow up. After 14 days without news, even a conversation moves to **The void**. Offers stay open. After another 90 days the service records an automatic rejection. **Archive** separates these from company rejections and also lists withdrawn, accepted and skipped jobs. Use **Got a reply** to bring back a conversation or **Reopen** to start again. **Outcomes** shows weekly totals, counts and rates.

See the [outreach guide and evaluation](outreach.md) and [contact guide](discord.md#private-contact-research).

## Collect blind ratings

Open [Practice](reviews.md#local-review-desk) to label one job at a time. The page works with either practice setting. Use these commands in WSL to turn off scheduled Discord practice without changing the daily notice or the site.

```sh
uv sync --locked
uv run --offline --no-sync jobagent reviews --interface web
systemctl --user restart jobagent.service
```

Open the full private link printed by the command in your Windows browser and select **Practice**. You can bookmark `/practice` once the access key disappears. No terminal needs to stay open. Switching back with `uv run --offline --no-sync jobagent reviews --interface discord` and restarting the service keeps the same key and port.

Read the full saved posting on the left and score on the right. Press **9**, **7**, **Enter** to save work 9 and résumé fit 7. Use **0** for 10. Uncheck **Show qualification checks after saving** to do them later in **Checks**. **History** lets you find and correct your earlier ratings, including blind Discord ratings. No model scores appear in this view.

The goal is 400 independent ratings with two or three qualification judgments on about 120 jobs. Use `uv run --offline --no-sync jobagent reviews --inventory` for progress. Practice uses the same local dataset in the browser, [Discord](discord.md#blind-review-setup) and the [terminal](reviews.md#check-progress-and-export). Practice never applies, dismisses, reserves or reorders a job.

## Test personalized scores offline

Run `uv run --offline --no-sync jobagent pilot smoke` to exercise local training and comparison on fictional examples before you have any ratings. Use the WSL repository root with your installed Qwen GGUF and an idle llama-server port. No additional Python packages or training service are required.

To freeze your current independent ratings, train separate work and fit adapters and compare them on development employers, run the following command. Use a fresh name each time you include more ratings.

```sh
uv run --offline --no-sync jobagent pilot run first
```

This pilot trains the final scoring layer. The backbone stays frozen. The nightly scorer is unchanged. See the [experiment guide](experiments.md) for the split, metrics, resource use and final holdout check.

## Fine-tune Qwen3.5-4B

The [QLoRA experiment](qlora.md) compares two internal adapters, a matched frozen model, BM25 and the optional local pilot. Training dependencies live in a separate environment. Discord, the nightly scorer and the main lockfile require no ML packages. Private training and evaluation files stay local unless you explicitly transfer them.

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

The optional source pilot compares live listings with your existing SQLite inventory using your current title, duties, location, salary and experience rules. The manual command produces a comparison report. Its saved postings are available for the next nightly résumé review. The WSL service and `jobagent run` run the local-first workflow automatically. FreeHire works without a key. For Headcount, add `HEADCOUNT_LABS_API_KEY=your-key` to your local `.env` in WSL. The command reads that variable and sends it only to the Headcount API.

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

The [December 10 source comparison](progress.md#freehire-and-headcount-labs-source-pilot) records the live results.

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
- With `location.scope = "us"`, on-site and hybrid jobs qualify anywhere in the United States. A single US office is enough. Today lists US offices first and shows the work arrangement when known. Skip cities you would avoid.
- A plain city counts as an office. Conditional remote language in the description does not set the work arrangement. A fully remote role that explicitly requires living elsewhere can still be excluded.
- A remote label naming only a state or list of states limits where you can live unless the posting opens the role more widely. The screen checks residence rules, including distance requirements and lists of approved states. A label such as **Remote · Atlanta, GA** can refer to the employer’s office. Today keeps the job and prompts you under **Check first** when the posting leaves the residence question open.
- If the label is missing or generic, the posting must identify a US workplace, require US work authorization or give US dollar pay alongside a US employment statement. For remote labels such as “Nationwide” or “Multiple States”, explicit US pay or US work authorization is enough. Jobs with uncertain locations stay unscored. The next local import checks earlier FreeHire and Headcount exclusions again within the posting window. This needs no extra requests.
- For a custom metro list, set `location.scope` to `"markets"` and supply `location.markets` from the names in `src/jobagent/pipeline/markets.py`. Existing configurations without a scope retain their metro list or search radius. The US scope ignores those settings and any secondary work floor.
- The annual base-pay floor is $80,000 USD. A $70,000–$95,000 range qualifies and is labeled as crossing the floor. A $65,000–$75,000 range is excluded. Undisclosed or unverified base pay stays eligible with a label. When the employer publishes different ranges by location, a qualifying office or remote option must have suitable or undisclosed pay. Hourly rates use the published weekly hours or a full-time equivalent of 2,080 hours per year. Part-time postings with unspecified hours get an unverified label.
- The default experience limit is five required years. A six-year minimum is excluded before model scoring. A range of five to seven years, a preferred seven years, or an unstated minimum can proceed to resume review.
- Greenhouse, Lever, and Ashby are low effort. Workday is high effort. Other application systems receive an unknown label.

## Release undecided Qwen picks

After [installing and checking Nemotron](#install-the-nemotron-scorer), preview the one-time release from the project directory. Each command prints a count. Only the forms with `--yes` change the inventory.

```sh
uv run --offline --no-sync jobagent site release-undecided
uv run --offline --no-sync jobagent site release-undecided --yes
```

This returns all undecided deliveries from before revision 6 to the pool, including old close matches and jobs marked Later. It uses the revision at delivery, even if the job was subsequently rescored. The 14-day Today window does not limit the release. Jobs already shown by Nemotron, applications, skips and application tracking stay in place. Outreach alone does not prevent release. People and reminders stay available, and the old Discord buttons still work.

The release keeps the original receipts in one private SQLite record. It writes no feedback. The next run considers released openings first under the current filters, age limit and 7/7 thresholds. One qualifying job per day can return in a regular seat as **Second look**, with its first showing date. It must pass the same link, credential and duplicate checks. If none qualifies, all three seats follow the usual order.

To reverse the release, preview the remaining restorable receipts and confirm separately.

```sh
uv run --offline --no-sync jobagent site release-undecided --undo
uv run --offline --no-sync jobagent site release-undecided --undo --yes
```

Undo preserves subsequent picks, skips, applications and tracking changes. Neither operation sends a message, changes a Practice rating or makes a previously seen job eligible for blind review.

## Install the Nemotron scorer

Use the Decision 8B GGUF, a CUDA build of llama.cpp with the native `/v1/systemone` endpoint, the matching private rank-eight JSON export and its private rating scales. The layer must have `heads`, `rank` and `snapshot`. Training metadata such as steps, seed, runtime and source fingerprint is allowed. All matrix checks still apply. Use local paths on the PC. Never put the layer, labels, reference inputs or personal ratings in the public checkout.

```sh
uv run --offline --no-sync jobagent scorer install \
  --model /path/to/decision.gguf --server /path/to/llama-server --head /path/to/head.json --labels /private/labels.json
uv run --offline --no-sync jobagent scorer check
uv run --offline --no-sync jobagent scorer check --reference /private/reference.json
```

The labels JSON must contain `work` and `fit`, each an ordered array of ten nonempty strings from the same training run. Installation copies the head and labels into `data/models/nemotron/` with mode 600. Keep the model and server in place. The private `scorer.json` records absolute paths, sizes, SHA-256 digests, GPU layers and thread count. Reinstall deliberately when changing files. Every start verifies the server, head and labels. Model verification is cached by file identity, size and modification time. The check scores a fictional job and prints the model name, layers, free graphics memory and elapsed time without loading a personal profile.

The optional private reference JSON contains an `items` array. Each item supplies a `task` of `work` or `fit`, the original `payload` string and an `expected` array of ten adjusted probabilities. Include both tasks. The command prints agreement counts and the largest absolute probability difference for each task. It exits nonzero if either score agrees on fewer than 95% of examples. The last server run's numeric diagnostics and GPU release status are in the private `data/logs/nemotron.log`.

Use a GPU with at least 5,000 MiB free. Nemotron runs locally at nice 19 with four CPU threads, ten GPU layers, an 8,192-token context and a private key on a free loopback port. The worker exits after scoring. For CUDA library discovery see [Check the model runtime](scheduling.md#check-the-model-runtime).

**If scoring can't start**, run `uv run --offline --no-sync jobagent scorer check --quick`. It checks the installed files and reports free GPU memory without loading the model. Below 5,000 MiB it prints a note and still exits successfully. If the tool is missing, check that `nvidia-smi` is executable on `PATH` or at `/usr/lib/wsl/lib/nvidia-smi`. If the memory reading fails, run `nvidia-smi -i 0 --query-gpu=memory.free --format=csv,noheader,nounits` and check for a single number. For failures only in the service, [repeat the check through systemd](scheduling.md#upgrade-an-installed-service).

### Score eligible jobs

Place your resume profile in `data/master_resume.yaml` using the JSON-compatible structure in `sample_data/master_resume.yaml`. Give each accomplishment its own unique ID and describe its scope, including independent project work. The local model sees every resume bullet and the full stored posting when assessing qualifications. An optional `provenance` on each bullet identifies employment, an internship, an independent project, education or advisory work. The local reviewer also receives the role and organization metadata. Optional `goals` guide work alignment. You can add private copies of the track rubrics under `data/rubrics/`.

For [contact matching](outreach.md#10b--contact-gates-and-ordering), you can list past employers in a top-level `employment` array with `organization`, `role` and optional `aliases`. This private field leaves scores and **Check first** notes unchanged.

The intake limit in `selection.maximum_required_experience_years` uses the smallest mandatory minimum when a job offers multiple degree paths.

Set `professional_experience_years` in your profile to total professional experience. The older `experience_years_upper_bound` field also works. Notes can use dated employment and internships when both are absent. Independent projects count for skills.

```sh
uv run --locked jobagent triage
uv run --locked jobagent status
```

Use `--profile PATH` to select another profile. `--limit N` stops after N attempts. `--all` continues through older tiers. `--rescore` refreshes eligible unshown jobs. Every run shares the local nightly limit of 400 attempts, including retries after a restart.

### How the shortlist is scored

Nemotron reads the complete posting for work and fit. Work uses goals and track rubrics. Fit uses résumé facts, origins and documented years. A private layer adjusts each ten-value distribution. The most likely values are the two scores. Work and fit must each reach 7, in all accepted locations. Nemotron judges fit for education requirements. A degree never blocks a pick. Selection checks the posting for a required current clearance, including on saved scores. A required license or exact graduation date still has to match. No rescore is needed and delivered picks stay in place. Gaps in years, scope, ownership and tools never lower the scores.

After any released jobs, the agent upgrades visible undecided jobs on Today before scoring new candidates. They retain their dates and positions. Earlier scores stay in SQLite. Applied, skipped and tracked jobs keep their scores. Run `jobagent triage --recheck-misses` to do just the upgrades and preview available jobs. Revision 6 alone qualifies for new picks. Overlong or truncated inputs are deferred until the text changes.

Each freshness group must finish before it fills seats. Inside a group, the probability of meeting the work floor times the probability of meeting fit 7 determines order. Posting time breaks equal odds. Older groups run only while seats remain open.

### Requirements and freelance work

Set `selection.notes` in `config.yaml` to `"rules"` (default) or `"model"`. Rules mode uses the current posting and résumé when you open a job. It ignores saved model notes, skips the Qwen worker and has no pending notes. Model notes are off because even validated citations sometimes paired requirements with unrelated résumé lines. Both modes filter boilerplate and look for individual duties and qualifications in postings without headings. A higher degree comes first among requirement checks. The note distinguishes a request from a preference and compares it with the documented degree. Unclear wording prompts a question. An MSc abbreviation needs academic context to trigger a degree note.

Use `selection.quiet_tools` in `config.yaml` to silence missing-tool warnings in either notes mode. The supplied list is `["Excel", "spreadsheets", "Tableau"]`. Omit the setting or use `[]` to keep all tool warnings. Each entry must be a non-empty tool name the notes recognize. Matching ignores case and treats Excel and spreadsheets as the same tool. With the supplied list, “Tableau or Power BI” gives no warning. A separate Power BI requirement still does if it's missing from your résumé. The list adds no résumé evidence and leaves scores and selection unchanged.

The screen reads each security clearance field with its value, even across lines or after a preferred list. A named level generally blocks selection. An option to obtain the clearance, eligibility or sponsorship gets a reminder instead. A named type with no clearance required to start also gets a reminder. A separate requirement to hold a lower clearance at the start still blocks selection. Conditional requirements prompt a question. Preferences, Public Trust and negative values such as “None” produce no notice.

In `config.yaml`, `selection.title_exclusions` takes two lists of whole-word phrases. A title matching `terms` is excluded unless it also matches `unless`. Omit the setting to turn this off. Invalid settings stop the run.

The defaults exclude corporate development, corp dev, M&A, mergers and acquisitions, and investor relations. The exceptions are analytics, data, data science, data scientist, machine learning, quantitative, pricing and forecasting. “Analyst” alone does not qualify. The screen runs before scoring and again for pending picks and stretches. It preserves delivered jobs and application history. Check `excluded_title` in `jobagent coverage`.

With `selection.include_freelance_gigs` set to `false`, the screen excludes freelance or independent contractor work training AI models or assessing their output. Ordinary employer contracts, consulting and employee evaluation roles remain eligible. Set it to `true` to include these gigs. `jobagent coverage` reports the `freelance_gig` count. Employer names and titles display decoded HTML references while imported job identities stay stable.

To opt in to model notes, configure the Qwen GGUF with the service installer’s `--model PATH` option and set `selection.notes` to `"model"`. **What matches** pairs up to five requirements with résumé excerpts. **Worth checking** lists up to three requirement warnings. After Nemotron exits, Qwen checks up to 20 jobs before 06:45. It receives up to ten substantive requirements and duties per job in batches of six with relevant facts first. Matches need a shared skill or distinctive term. Each résumé fact supports at most two matches. Missing credentials, years, required tools and ownership take precedence over model concerns on required lines. Unchecked claims stay in the closed disclosure. Health reports why notes remain pending.

### Verify saved matches without running the model

```sh
uv run --offline --no-sync jobagent verify-matches
```

This checks public availability for current, eligible finalists in order until confirmed jobs fill the slots or it runs out of candidates or requests. It reuses valid checks, prints link exclusions and labels any unconfirmed openings in the preview. It can look up hiring sites, update the link cache and restore the source application URL. It skips new job feeds and inference. It reserves no picks and sends no Discord messages. The `--offline` flag applies to uv. The agent still needs network access for uncached status checks.

The preview includes saved match odds. Add `--near-misses` to check the separate stretch even when all three seats are filled.

## Save the daily shortlist

```sh
uv run --locked jobagent select
```

`select` saves up to three regular picks. Every accepted location uses work and fit thresholds of 7/10. Installations using metro lists can opt into `location.secondary_minimum_work_alignment` with configured core markets. The minimum annual base pay and worksite rules still apply.

The agent checks the posting link and looks for the job on the company's hiring site. Schema 31 saves both results. A job board can keep an old listing online.

- **Confirmed** means the employer lists the job. **Apply** opens that posting even if the board link failed.
- **Not listed** means every known company list was complete and no title was the same or close. The next job gets a chance. Run `jobagent misses --date YYYY-MM-DD` to see the reason.
- **Can't tell** includes an unknown site, an incomplete list and a location conflict. These jobs only fill empty seats. Both notes modes show **Couldn't confirm this on the company's site.** once under **Check first**.

The agent checks saved links and hiring IDs for that employer first. It ignores legal endings such as Inc. and LLC. Other words still matter. A careers page can redirect between the same name on .com, .org and .io. A title or heading must name the employer. A mention in the page body is insufficient. The page must link to a supported hiring site.

The agent reads Workday, Greenhouse, Lever, Ashby, Paylocity and Oracle lists. An active job page on www.usajobs.gov confirms a federal opening. It can confirm other employer pages through the original link check. The agent checks each page as it arrives and stops after a match. It skips malformed rows and keeps the jobs read before a page failed. A partial list, a guessed hiring address or a title search can confirm a job. None can rule one out.

If the board gives only US, USA or United States, any US listing with the exact title can qualify. This includes remote US jobs. A foreign listing cannot confirm a US job. A named city or state still needs a compatible location. The agent checks available descriptions for conflicts.

Workday may show a subsidiary as the legal employer. An identified Workday site still counts. A missing location leaves a matching or similar title uncertain. It has no effect on unrelated roles. An older confirmed job ranks ahead of a fresh board listing. The same rule applies to **Stretch** and **Second look**. Recruiter jobs keep their place beside confirmed jobs. The agent skips the agency search.

Without a company match, a blocked link can qualify only for a regular seat. The supplied `selection.unconfirmed` settings require a posting within `max_age_hours` (72) and match odds of at least `minimum_match` (0.75) at reservation. A date alone counts from local midnight. First discovery and a Himalayas feed update cannot establish the posting date. Omit the object to require an active link or a company match.

HTTP 401, 403, 429, 999 or 5xx, a challenge, a timeout or a page without a job-specific signal can qualify. A closure, changed posting, expired deadline, missing posting, general careers page or page with multiple postings cannot qualify on its own. Link checks keep their existing retry times. The agent refreshes expired evidence before delivery. Link results last up to two hours for active postings, seven days for closed postings and at least an hour for inconclusive checks. A deadline can shorten the active window. The agent respects longer retry waits.

If the posting describes hiring for a client, Today shows **Posted by a recruiter. Ask who the employer is before you apply.** It quotes the relevant sentence. This includes an agency working with a business to hire someone. Ordinary partnerships do not count. Without a poster, the agent only suggests a recruiter or recruitment consultant at the agency who covers the role. A staffing or recruitment company name alone triggers the same reminder without a quote. The agent cannot check an unnamed employer against your exclusion list. The reminder leaves scores and ranking unchanged.

Today also quotes the posting when investor relations or mergers and acquisitions make up a large part of the job. A duties heading must name that work and give it at least 25% or list two duties. Three separate duties naming the work also qualify. These notices leave room for all three requirement checks.

Pending picks are checked again at delivery against current office/remote eligibility, salary, experience, age, scores and feedback. Delivered picks count toward the daily limit even if Discord is offline. The database retains the scores from earlier scoring versions.

Himalayas protects its web pages against automated checks. A finalist uses the [single-job status API](https://himalayas.app/docs/remote-jobs-api) in place of a page request. A matching open record must include its own application link. A 410 or passed deadline confirms closure. An unknown path, access restriction, rate limit or incomplete response leaves the job unverified. A cached 403 from the old listing page can be checked immediately through the API. API failures keep their retry times. The agent caches a successful lookup for at most 15 minutes. This confirms the listing on Himalayas, which can differ from the employer’s final application form.

Run `jobagent audit-picks --date YYYY-MM-DD` to inspect saved scores, odds and credential blocks. Use `--details` only locally because it includes posting text and private evidence. The optional replay below is a research comparison with historical Qwen scoring. It never writes live scores.

```sh
uv run --locked --env-file .env jobagent audit-picks --date 2026-12-11 --replay
```

In a checkout installed with `ops/install-wsl.py --model`, replay uses the saved GGUF and llama-server paths. It waits for ongoing triage, reuses a running server, and shuts down a server it starts. To override either path, set `JOBAGENT_MODEL_PATH` or `JOBAGENT_LLAMA_SERVER` in your shell or local `.env`. Omit `--replay` to read the saved digest without loading a model.

### Compare historical Qwen reasoning modes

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

The summary shows the saved Nemotron scores, credential blocks, work and fit passes, source activity and deferred jobs. Older hybrid diagnostics describe historical scores only. Model mode also counts jobs without evidence notes.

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

The scorer upgrade preserves revision 5 rows. The previous software can still open the database. No migration or deletion of scores is needed.

### Rank the finalists with a subscription CLI

With two or three new finalists, the default reviewer is Codex. It can flag thin evidence and break ties at equal match odds within a freshness group. It receives numeric scores and a restricted set of locally recognized job attributes. Personal résumé text and the private layer stay local. Notes are prepared after selection.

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

`providers.shortlist.daily_call_limit` defaults to two CLI attempts per local calendar day, shared across providers, manual selection and the scheduler in the same inventory. Its maximum is 40. A typical reviewed night uses one Codex attempt. A rate limit, timeout, missing CLI, ineligible sign-in or invalid reply uses the configured fallback. Local ranking uses freshness, Nemotron match odds and the usual tie-breakers. The agent records the outcome in `select`, the scheduled health report and SQLite. Subscription usage is subject to your account's allowance and any overage settings you have enabled. The agent does not enable billing or use API-key sign-ins. [ChatGPT usage](https://learn.chatgpt.com/docs/pricing) · [Claude usage](https://support.claude.com/en/articles/11145838-use-claude-code-with-your-pro-max-or-ultra-plan)

## Deliver locally and notify Discord

Create the bot and set the three local Discord values using the [Discord setup guide](discord.md). After `select`, run the following command from the repo root.

```sh
uv run --locked --env-file .env jobagent post
```

`post` saves today's picks locally, prepares contacts and sends one notice in the daily channel. The notice mentions only the owner when there are matches, due follow-ups or a scoring outage. It includes counts and the local link without an access key. An empty day after a successful search gets a short message without a mention. The command keeps listening for buttons on existing cards until stopped.

### One additional stretch

`selection.stretch` sets `minimum_work_alignment` to 8, `resume_fit` to 6 and `minimum_fit_probability` to 0.30 for reaching fit 7. Set `max_daily` to 0 to disable or 1 to show one verified **Stretch** alongside zero to three picks. A credential block prevents delivery. Missing notes leave the job visible.

SQLite records each delivery. The agent compares normalized titles, duties, locations and posting text across boards, preferring direct employer links over board copies. Copies of prior deliveries, applications and skips stay out of later picks.

Use `--once` to refresh today's local picks and exit without starting another listener. It can retry a failed notice. A saved receipt prevents a second message.

```sh
uv run --locked --env-file .env jobagent post --once
```

## Exclude employers and industries

Create `excluded_employers.json` beside `agent.db` in your private data directory (the directory selected by `--data-dir`). Keep it local and restrict access to your account, for example with `chmod 600 excluded_employers.json` from that directory. The following example is fictional.

```json
{
  "groups": [
    {
      "name": "Widgets",
      "names": ["example widgets"],
      "contains": ["widget works"],
      "except": ["widget credit union"],
      "phrases": ["widget factory", ["WDG", "Department of Widgets"]],
      "decisive": ["WX/QZ"]
    }
  ]
}
```

Give each group a `name` and the three arrays `names`, `contains` and `phrases`. Use `[]` for an unused array. The `except` and `decisive` arrays are optional.

- Employer names ignore case and treat punctuation as spaces. `names` matches the whole name with or without an initial “the” and trailing Inc, LLC, Ltd, Corp, Corporation, Company, Co, LP or PLC. `contains` matches whole words anywhere in the name. An exact `except` entry keeps that employer eligible across all groups, including text matches.
- The title and description can identify work even when a listing omits the employer or names an agency. A phrase containing capitals is case-sensitive. Lowercase phrases match any case. All matches use whole words. The two spellings in the inner array above count as one phrase.
- One decisive mention, two different phrases from the same group or three occurrences of one phrase exclude a posting. Sentences about equal opportunity, veterans, military status or spouses, discrimination, drug tests, smoke-free or tobacco-free workplaces, health insurance surcharges and benefits do not count.
- A weaker mention keeps the job eligible and adds the matched wording under **Check first**. The site never displays the group list.

A missing file turns the filter off. An invalid file stops the run with a format or permissions error. The filter runs before scoring and again when choosing jobs, including jobs with saved scores. Existing deliveries, saved jobs and applications keep their history. Excluded employers receive no board checks or contact lookups.

Use `jobagent coverage` to check the **Employer exclusions** count. Nightly health reports the same measure. It includes current postings filtered out of the local feed cache before import. Neither report lists the matches.

## Discovery and coverage

The agent keeps its inventory and review history in `data/agent.db`. Newest eligible openings reach the local model first. Previously scored, unshown openings can still fill a later shortlist while fresh. Three qualifying first-day matches can end discovery early, including eligible unconfirmed picks. After the scheduled searches, older matches can fill open slots.

| Source | What a successful fetch covers | Nightly behavior |
| --- | --- | --- |
| Direct employer boards | Greenhouse hosts Airbnb, Affirm, Anthropic, Chime, Coinbase, DoorDash, Faire, Mercury, Oscar Health and StackAdapt. Ashby hosts Modal, Plaid, Ramp, Snowflake and Vanta. Lever hosts Wealthfront. | Fetch each selected employer’s public listings and follow Lever pages to the end. The default schedules eight employers per night and remembers its place after missed nights. |
| Himalayas | Remote job board that gathers employer openings and also accepts direct posts. The agent searches its US-remote feed. | Refresh page one and resume older numbered pages for Data Analyst and one rotating phrase. Allow four discovery requests per local calendar day, including failed attempts. Finalist availability checks are separate. |
| HiringCafe | Cross-employer search returning up to 25 results per query. | Rotate titles with one US remote and one US hybrid/on-site search per track. Allow up to eight searches and ten full descriptions within 20 total HTTP requests per local calendar day, including setup and retries. |
| Next Play | Optional startup discovery through the official MCP. Requires a local read-only login. | Up to four 20-result searches and 12 full descriptions within 24 MCP requests per local day, shared across manual and scheduled fetches. |

Run `uv run --locked jobagent sources` to see your employer list, nightly board count and enabled aggregators. The local database tracks the employers selected for each search night. A retry reuses that night’s group. The next run prioritizes employers least recently scheduled, including any newly added employers. Every full posting faces the same local title or duties, age, location, pay and required-experience checks before scoring. FreeHire and Headcount use US country filters. Himalayas uses its US remote feed and time-zone checks. Next Play searches by title and the employer boards supply their listings directly. None requires a metro filter.

**Himalayas.** Set the first item in `himalayas.phrases` to the search to run nightly. The remaining phrases rotate. Each page's stable IDs and full descriptions are saved in the same transaction as its page number. Successful pages survive restarts. An empty page ends the walk and the next visit begins a fresh pass. A short page or a repeated ID can occur before the end. Provider estimates and page contents change as employers add and close jobs. Only the US-remote search uses this source. [Himalayas public API](https://himalayas.app/api)

Himalayas supplies the most recent update in `pubDate`. The original opening date can be older, even when the feed date at discovery falls inside the age limit. Later updates do not reset the stored age. A listing keeps its `guid` for deduplication and its attributed `applicationLink` for applications.

If a listing shows an earlier **Open since** day, use `uv run --locked jobagent record-opening URL YYYY-MM-DD` with its Himalayas URL and the day you verified. This replaces the stored feed timestamp with the earlier opening day for that exact listing in SQLite. It affects ordering and all age checks, even with a cached active status. Repeating the command is safe. It cannot move a job forward in time or change scores, feedback or delivery history. It requires no network or model calls. Other listings keep the feed date until a correction is available.

**HiringCafe.** `tracks.*.discovery_phrases` sets priority titles. With the supplied configuration, two of three turns per track go to priority titles and one to other title aliases. Periodic searches omit the experience filter to catch employers with missing metadata. The public connector exposes a single batch and offers no next-page parameter. An ID returned by any query enters the same local queue. IDs awaiting descriptions carry over within the posting window. The agent requests descriptions newest first. For ties on one date, it uses available card titles, locations and experience to favor analyst and data scientist openings within the search policy. Missing metadata leaves an ID in the queue. Cards only guide the order of the ten daily detail requests. Full postings still go through the normal filters and scoring. Previously seen IDs retain their history after that queue expires. Private resume data stays local. [HiringCafe connector documentation](https://hiringcafe.com/documentation/hiringcafe-claude-connector)

**Next Play.** The first two entries in `nextplay.phrases` refresh on each discovery day. The third search rotates through other phrases. The fourth continues one of the first two searches from a saved offset through 200 when available, or tries another phrase. This samples the feed and can miss jobs. The connector reserves requests before sending them and honors provider cooldowns. Next Play also applies a rolling allowance shared across your connected apps. Repeated or empty pages can use that allowance. [Connector limits](https://nextplay.so/agents.txt)

The only supported tools are `search_jobs` and `get_job_details`. The agent sends search terms and job identifiers to Next Play. Your résumé and model scores stay out of those requests. The local queue deduplicates IDs, links known employer URLs and carries unprocessed hits forward while fresh. Search previews help order details. A full description is required for scoring.

For a read-only report, run `uv run --locked jobagent coverage`. Add `--phrase "data analyst"` for that search. It reports page positions, new and repeated IDs, eligible jobs awaiting scoring, current scores and local deliveries. On the first run after updating, Himalayas history starts with its first successful fetch. Run `fetch --source himalayas` or `fetch --source hiringcafe` to fetch one of them manually.

## Board lists and checks

For your own board list, copy `sample_data/public_boards.yaml` to `data/companies.yaml` and edit the company names, ATS providers and board slugs. Your local file takes precedence over the defaults. Set `employer_boards.per_night` in `config.yaml` to the desired number of employers or `null` to check the whole list when the employer-board stage runs. One board can require multiple requests for pagination or retries. Use `fetch --source boards` for the scheduled group or `fetch --boards PATH` to fetch every eligible board in that file. Both modes respect employer exclusions. The YAML files use JSON syntax so the standard library can read them.

Run `uv run --locked pytest` to test with fictional postings. For a live smoke test that uses a disposable database, run the following commands.

```sh
demo_dir=$(mktemp -d)
uv run --locked jobagent --data-dir "$demo_dir" fetch
uv run --locked jobagent --data-dir "$demo_dir" filter
uv run --locked jobagent --data-dir "$demo_dir" triage --profile sample_data/master_resume.yaml
uv run --locked jobagent --data-dir "$demo_dir" select
```

A repeat fetch inserts zero rows when the live boards return the same listings. If a new role appears between the requests, the agent can insert it as a new posting.

See [DESIGN.md](../DESIGN.md) for the scope and milestone sequence and [docs/progress.md](progress.md) for checkpoint results.

The site bundles Alegreya by The Alegreya Project Authors under the [SIL Open Font License 1.1](../src/jobagent/site/fonts/OFL.txt).
