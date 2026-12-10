# Job Search Agent

A local job-search pipeline that finds up to three recent jobs a day that meet your work alignment and resume fit minimums. It searches data, ML, business operations, strategy, and finance roles. Each pick explains the fit with evidence from the posting. The owner handles application answers and submission.

## Current checkpoint

Milestone 7 searches each title phrase separately on HiringCafe alongside the nightly company boards. SQLite holds the IDs, full postings, scores, and delivery receipts. The agent reviews the newest eligible jobs until three qualify for Discord. [Default employer boards](sample_data/public_boards.yaml)

## Automate an existing WSL setup

If the service is already active, update it once from the Ubuntu clone. The next scheduled search includes HiringCafe automatically.

```sh
cd ~/job-search-agent
git pull --ff-only && uv sync --locked && systemctl --user restart jobagent.service
systemctl --user is-active jobagent.service
```

### First installation

Stop the manual `jobagent post` process with Ctrl+C. From your Ubuntu clone, pull the update and install the scheduler with your GGUF path.

```sh
git pull --ff-only
uv run --locked --env-file .env python ops/install-wsl.py --model "$HOME/models/Qwen3.5-4B-Q6_K.gguf"
systemctl --user is-active jobagent.service
```

The service uses your existing profile and Discord settings. It fetches and scores at 02:00 Pacific, starts the local model when there are eligible jobs to score, and posts at 07:00. It catches up when your PC resumes. Setup, health reports, and service controls are in the [WSL scheduling guide](docs/scheduling.md).

## Run from a local clone

From the repository root with Python 3.12 and uv, run the following commands.

```sh
uv sync --locked
uv run --locked jobagent fetch
uv run --locked jobagent filter
```

`fetch` creates `data/agent.db` on the first run. It recognizes repeat listings by URL, normalized company/title/locations, and HiringCafe job ID. Each feed reports its results independently, including any openings it saved before a failure. A matched listing keeps its job ID, first-seen time, scores, picks, and feedback.

`filter` reads the database and prints eligible jobs and rejection counts. Use `filter --json` to inspect each posting's decision or `filter --config PATH` to use a custom policy.

- The 30-day window uses the publication date when available and the first-seen time otherwise. A date-only posting qualifies through the entire cutoff day in the configured timezone. Triage skips jobs with a current score or feedback, along with picks from earlier days.
- Title queries, deny lists, and job duties determine which tracks reach triage. Two configured duty signals can identify a track under an adjacent or generic title. Overlapping matches remain one posting with multiple possible tracks.
- The location check accepts US-remote options or a listed place within 50 straight-line miles of the Fremont 94539 reference point. A posting needs a qualifying location before it reaches the model.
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

Place your resume profile in `data/master_resume.yaml` using the JSON-compatible structure in `sample_data/master_resume.yaml`. Give each accomplishment its own unique ID and describe its scope, including independent project work. The local model sees every resume entry and the full stored posting when assessing qualifications. Optional `goals` guide work alignment. You can add private copies of the track rubrics under `data/rubrics/`.

`selection.maximum_required_experience_years` sets the intake and shortlist limit for all sources. The agent rechecks previously scored listings and undelivered picks against it. Within that limit, a lower `experience_years_upper_bound` in the private profile can still reduce resume fit. For example, a four-year profile can receive up to 7/10 on a role requiring five years.

```sh
uv run --locked jobagent triage
uv run --locked jobagent status
```

Use `--profile PATH` to choose a different profile or `--limit N` to cap one run. Normal triage stops when the daily slots are filled. Use `triage --all` to evaluate the whole unscored queue, or `triage --rescore` to refresh eligible, unshown roles after changing your resume. Triage scores work alignment from the duties and your goals on a 1–10 scale. A 6 represents an acceptable bridge, a 7 involves recurring quantitative decisions, and 8–10 reflect increasing ownership of your preferred work.

Resume fit uses a separate 1–10 scale. A 6 is a stretch with a material gap. A 7 can reflect a one-year experience shortfall or one partially supported requirement alongside demonstrated work that exceeds another requirement. An 8 means the evidence supports each assessed core requirement at the scope of the role. A 9 or 10 requires evidence above that scope on one or at least two requirements, respectively. A missing mandatory doctorate caps fit at 3. The CLI shows a short explanation and posting evidence. Detailed checks and retry errors go to `data/traces/`.

The agent upgrades existing databases automatically. After a scoring change, run `jobagent triage` and then `jobagent select`. Triage revisits eligible jobs scored under the old rules, including today's saved picks that have no feedback. Selection fills today's ranks from fresh ten-point scores. The database keeps earlier five-point scores as history alongside past picks, feedback, and Discord message links.

Triage requests direct JSON with reasoning disabled. If a server returns reasoning without an answer, restart `llama-server` with `--reasoning off` and retry triage.

Stop `llama-server` with Ctrl+C when triage finishes to release the model's memory. Discord reads the saved picks and feedback from SQLite.

## Save the daily shortlist

```sh
uv run --locked jobagent select
```

`select` saves up to three picks overall. The default floors are work alignment 6/10 and resume fit 8/10. The agent walks from newest posting to oldest, using the local first-seen time when a publication date is missing. A cached qualifying score counts at its place in that order. Ties among already scored jobs favor combined score, resume fit, application effort and target companies. Parallel inference schedules at most as many possible winners as there are open slots. Rerunning selection under the same scoring rules preserves today's ranks. Unshown scores remain available for 14 days from scoring while the posting is within the configured age window. The supplied config declares `selection.score_scale` as 10. Custom configs from the five-point version retain their equivalent cutoffs.

When ranks remain open, the CLI shows how many other recent, unacted-on scores in your tracks and locations fell below fit, alignment, or both. `select --json` returns the ordered picks and the same counts in `shortfall`. Use `jobagent filter` to see earlier exclusions such as posting age and location.

## Deliver to Discord

Create the bot and set the three local Discord values using the [Discord setup guide](docs/discord.md). After `select`, run the following command from the repo root.

```sh
uv run --locked --env-file .env jobagent post
```

`post` sends today's saved picks and listens for feedback until stopped. Applied and Later save immediately. Skip opens a reason picker with a note prompt for Other.

## HiringCafe discovery

With the supplied config, each night the agent searches all 69 distinct title phrases in two places, US remote and within 50 miles of Fremont. All 138 searches ask HiringCafe to filter by the configured experience limit before returning results. Another 46 searches per night omit the experience filter so jobs with missing metadata can surface. These broader searches cover all 138 title and location combinations over three nights. Larger custom title lists rotate to fit the request budget. A phrase shared by multiple tracks is searched once per scope and filter. Additional plain phrases belong in `tracks.*.discovery_phrases`.

`hiringcafe.results_per_search` defaults to 25. The public connector returns one batch per query and defaults to one role per employer. It exposes no page number or cursor for the next 25. Filtered and broad searches can overlap. The agent sees a listing when at least one query returns its ID. SQLite merges those IDs and keeps unread listings until the posting cutoff, even if they drop out of later search results. Up to 40 full descriptions are fetched per day, newest first. Your resume and scores stay local. [HiringCafe connector documentation](https://hiringcafe.com/documentation/hiringcafe-claude-connector)

Run `uv run --locked jobagent fetch --source hiringcafe` for immediate discovery. Its summary shows completed searches, total results, distinct IDs, and how many still need a full description. Repeating a fetch reuses successful searches and stored descriptions. The local ceiling of 240 HTTP requests per search day includes searches, details, handshakes and retries. Provider cooldowns persist across restarts. Following an interrupted sweep, phrases searched least recently go first. HiringCafe links retain their attribution and unknown application systems keep their unknown effort label.

## Board lists and checks

For a local board list, copy `sample_data/public_boards.yaml` to `data/companies.yaml` and edit the company names, ATS providers, and board slugs. Use `fetch --source boards` for just the configured boards, `fetch --boards PATH` for a specific board list, or `fetch --source all --boards PATH` to combine that list with HiringCafe. The YAML files use JSON syntax so the standard library can read them.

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
