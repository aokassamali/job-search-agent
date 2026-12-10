# Job Search Agent

A local job-search pipeline for surfacing up to one data analyst, one data scientist, and one ML engineer role a day. Each pick should explain the fit with evidence from the posting. The owner handles application answers and submission.

## Current checkpoint

Milestone 2 filters stored postings for eligibility and labels application effort. The starter boards are Anthropic and StackAdapt on Greenhouse, Wealthfront on Lever, and Modal and Vanta on Ashby.

## Run from a local clone

From the repository root with Python 3.12 and uv, run the following commands.

```sh
uv sync --locked
uv run --locked jobagent fetch
uv run --locked jobagent filter
uv run --locked jobagent status
```

`fetch` creates `data/agent.db` on the first run. Later runs skip duplicate postings by application URL or normalized company, title, and locations. A repeat fetch can fill a missing publication date for a known URL while keeping its original first-seen time. Each feed reports its results independently, and completed boards persist even if another board fails.

`filter` reads the database and prints eligible jobs and rejection counts. Use `filter --json` to inspect each posting's decision or `filter --config PATH` to use a custom policy.

- The seven-day window uses the publication date when available and the first-seen time otherwise. Jobs already scored, picked, or acted on are excluded from another triage pass.
- The track queries and deny lists in `config.yaml` match titles. Overlapping matches remain one posting with multiple possible tracks.
- The location check accepts Bay Area and US-remote options and passes ambiguous locations to triage for review.
- Greenhouse, Lever, and Ashby are low effort. Workday is high effort. Other application systems receive an unknown label.

For a local board list, copy `sample_data/public_boards.yaml` to `data/companies.yaml` and edit the company names, ATS providers, and board slugs. Use `fetch --boards PATH` to choose a file for one run. The YAML files use JSON syntax so the standard library can read them.

Run `uv run --locked pytest` to test with fictional postings. For a live smoke test that uses a disposable database, run the following commands.

```sh
demo_dir=$(mktemp -d)
uv run --locked jobagent --data-dir "$demo_dir" fetch
uv run --locked jobagent --data-dir "$demo_dir" filter
uv run --locked jobagent --data-dir "$demo_dir" status
```

A repeat fetch inserts zero rows when the live boards return the same listings. If a new role appears between the requests, the agent can insert it as a new posting.

`config.yaml` also records the planned Pacific schedule and local-model backend. HiringCafe's read-only search connector is planned for milestone 7.

See [DESIGN.md](DESIGN.md) for the scope and milestone sequence and [docs/progress.md](docs/progress.md) for checkpoint results.
