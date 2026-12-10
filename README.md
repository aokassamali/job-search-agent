# Job Search Agent

A local job-search pipeline that ranks up to three jobs a day by work alignment and resume fit. It searches data, ML, business operations, strategy, and finance roles. Each pick explains the fit with evidence from the posting. The owner handles application answers and submission.

## Current checkpoint

Milestone 5 posts the ranked shortlist to Discord and records feedback from its buttons. The default employer feeds are listed in [sample_data/public_boards.yaml](sample_data/public_boards.yaml).

## Run from a local clone

From the repository root with Python 3.12 and uv, run the following commands.

```sh
uv sync --locked
uv run --locked jobagent fetch
uv run --locked jobagent filter
```

`fetch` creates `data/agent.db` on the first run. Later runs skip duplicate postings by application URL or normalized company, title, and locations. A repeat fetch can fill a missing publication date for a known URL while keeping its original first-seen time. Each feed reports its results independently, and completed boards persist even if another board fails.

`filter` reads the database and prints eligible jobs and rejection counts. Use `filter --json` to inspect each posting's decision or `filter --config PATH` to use a custom policy.

- The 30-day window uses the publication date when available and the first-seen time otherwise. Triage skips jobs with a current score or feedback, along with picks from earlier days.
- Title queries, deny lists, and job duties determine which tracks reach triage. Two configured duty signals can identify a track under an adjacent or generic title. Overlapping matches remain one posting with multiple possible tracks.
- The location check accepts US-remote options or a listed place within 50 straight-line miles of the Fremont 94539 reference point. A posting needs a qualifying location before it reaches the model.
- Greenhouse, Lever, and Ashby are low effort. Workday is high effort. Other application systems receive an unknown label.

## Score with a local model

Start a llama.cpp server with a local instruct GGUF and keep its terminal open while triage runs. The configured API is `http://127.0.0.1:8080/v1`. The server reports the default model through `/v1/models`.

```sh
llama-server -m /path/to/instruct-model.gguf -ngl 99 -c 16384 -np 2 --host 127.0.0.1 --port 8080
```

With llama.cpp build 13132, these settings give each of the two slots 8,192 tokens. That leaves room for a complete resume, a long posting, and the structured answer.

Run the server in the same WSL distribution as the agent. If triage cannot reach `/v1/models`, wait for the model to load and check the address from a second WSL terminal.

```sh
curl -fsS http://127.0.0.1:8080/health
curl -fsS http://127.0.0.1:8080/v1/models
```

Place your resume profile in `data/master_resume.yaml` using the JSON-compatible structure in `sample_data/master_resume.yaml`. Give each accomplishment its own unique ID and describe its scope, including independent project work. Include the experience, research, education, and skills you want scored. The local model sees every resume entry and the full stored posting when assessing qualifications. Optional `goals` guide the work alignment assessment. An optional `experience_years_upper_bound` caps fit at 3 when a stated minimum exceeds the total experience documented by the resume. You can add private copies of the track rubrics under `data/rubrics/`.

```sh
uv run --locked jobagent triage
uv run --locked jobagent status
```

Use `--profile PATH` to choose a different profile or `--limit N` to try a small batch. Use `--rescore` to refresh previously scored roles that are still eligible and unshown, for example after updating your resume. Each replacement requires a valid new score. Triage assesses work alignment from duties and goals, then compares core requirements with the resume. Additional checks for proposed strong matches compare each requirement with the cited resume text and review the match in the context of the role's duties. Partial or missing evidence for a core requirement caps fit at 3. A clearly required doctorate without a documented doctorate caps fit at 2. The shortlist links a requirement to the resume evidence cited for it. The raw structured assessments and retry errors are written to `data/traces/`.

The agent upgrades existing databases automatically. After a scoring change, run `jobagent triage` and then `jobagent select`. Triage revisits eligible jobs scored under the old rules, including today's saved picks that have no feedback. Selection fills today's ranks from current scores. The database keeps earlier scores, past picks, feedback, and Discord message links.

Triage requests direct JSON with reasoning disabled. If a server returns reasoning without an answer, restart `llama-server` with `--reasoning off` and retry triage.

Stop `llama-server` with Ctrl+C when triage finishes to release the model's memory. Discord reads the saved picks and feedback from SQLite.

## Save the daily shortlist

```sh
uv run --locked jobagent select
```

`select` saves up to three picks overall. The default floors are work alignment 3 and resume fit 4. The agent sorts by the average of those two scores, then higher resume fit, lower application effort, fresher postings, and target companies. Rerunning selection under the same scoring rules preserves today's ranks. Unshown scores are eligible for 14 days from scoring.

Use `select --json` to read the ordered picks. The list is empty when no posting clears both floors.

## Deliver to Discord

Create the bot and set the three local Discord values using the [Discord setup guide](docs/discord.md). After `select`, run the following command from the repo root.

```sh
uv run --locked --env-file .env jobagent post
```

`post` sends today's saved picks and listens for feedback until stopped. Applied and Later save immediately. Skip opens a reason picker with a note prompt for Other.

## Board lists and checks

For a local board list, copy `sample_data/public_boards.yaml` to `data/companies.yaml` and edit the company names, ATS providers, and board slugs. Use `fetch --boards PATH` to choose a file for one run. The YAML files use JSON syntax so the standard library can read them.

Run `uv run --locked pytest` to test with fictional postings. For a live smoke test that uses a disposable database, run the following commands.

```sh
demo_dir=$(mktemp -d)
uv run --locked jobagent --data-dir "$demo_dir" fetch
uv run --locked jobagent --data-dir "$demo_dir" filter
uv run --locked jobagent --data-dir "$demo_dir" triage --profile sample_data/master_resume.yaml
uv run --locked jobagent --data-dir "$demo_dir" select
```

A repeat fetch inserts zero rows when the live boards return the same listings. If a new role appears between the requests, the agent can insert it as a new posting.

`config.yaml` also records the planned Pacific schedule and local-model backend. HiringCafe's read-only search connector is planned for milestone 7.

See [DESIGN.md](DESIGN.md) for the scope and milestone sequence and [docs/progress.md](docs/progress.md) for checkpoint results.
