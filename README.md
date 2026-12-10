# Job Search Agent

A local job-search pipeline for surfacing up to one data analyst, one data scientist, and one ML engineer role a day. Each pick should explain the fit with evidence from the posting. The owner handles application answers and submission.

## Current checkpoint

Milestone 3 scores eligible jobs with a local model against resume facts and the role rubric. The starter boards are Anthropic and StackAdapt on Greenhouse, Wealthfront on Lever, and Modal and Vanta on Ashby.

## Run from a local clone

From the repository root with Python 3.12 and uv, run the following commands.

```sh
uv sync --locked
uv run --locked jobagent fetch
uv run --locked jobagent filter
```

`fetch` creates `data/agent.db` on the first run. Later runs skip duplicate postings by application URL or normalized company, title, and locations. A repeat fetch can fill a missing publication date for a known URL while keeping its original first-seen time. Each feed reports its results independently, and completed boards persist even if another board fails.

`filter` reads the database and prints eligible jobs and rejection counts. Use `filter --json` to inspect each posting's decision or `filter --config PATH` to use a custom policy.

- The 21-day window uses the publication date when available and the first-seen time otherwise. Jobs already scored, picked, or acted on are excluded from another triage pass.
- The track queries and deny lists in `config.yaml` match titles. Overlapping matches remain one posting with multiple possible tracks.
- The location check accepts US-remote options or a listed place within 50 straight-line miles of the Fremont 94539 reference point. A posting needs a qualifying location before it reaches the model.
- Greenhouse, Lever, and Ashby are low effort. Workday is high effort. Other application systems receive an unknown label.

## Score with a local model

Start a llama.cpp server with a local instruct GGUF and keep its terminal open while triage runs. The configured API is `http://127.0.0.1:8080/v1`. The server reports the default model through `/v1/models`.

```sh
llama-server -m /path/to/instruct-model.gguf -ngl 99 -c 8192 -np 2 --host 127.0.0.1 --port 8080
```

Place your short resume profile in `data/master_resume.yaml` using the JSON-compatible structure in `sample_data/master_resume.yaml`. Put your strongest bullets first. The scorer reads up to ten and uses their IDs to ground strong matches. You can add private copies of the track rubrics under `data/rubrics/`.

```sh
uv run --locked jobagent triage
uv run --locked jobagent status
```

Use `--profile PATH` to choose a different profile or `--limit N` to try a small batch. Triage saves valid scores in SQLite, checks each quote against the supplied posting, and retries an invalid response once. Model calls and rejection reasons are written to `data/traces/`.

For a local board list, copy `sample_data/public_boards.yaml` to `data/companies.yaml` and edit the company names, ATS providers, and board slugs. Use `fetch --boards PATH` to choose a file for one run. The YAML files use JSON syntax so the standard library can read them.

Run `uv run --locked pytest` to test with fictional postings. For a live smoke test that uses a disposable database, run the following commands.

```sh
demo_dir=$(mktemp -d)
uv run --locked jobagent --data-dir "$demo_dir" fetch
uv run --locked jobagent --data-dir "$demo_dir" filter
uv run --locked jobagent --data-dir "$demo_dir" triage --profile sample_data/master_resume.yaml
```

A repeat fetch inserts zero rows when the live boards return the same listings. If a new role appears between the requests, the agent can insert it as a new posting.

`config.yaml` also records the planned Pacific schedule and local-model backend. HiringCafe's read-only search connector is planned for milestone 7.

See [DESIGN.md](DESIGN.md) for the scope and milestone sequence and [docs/progress.md](docs/progress.md) for checkpoint results.
