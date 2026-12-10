# Job Search Agent

A local job-search pipeline for surfacing up to one data analyst, one data scientist, and one ML engineer role a day. Each pick should explain the fit with evidence from the posting. The owner handles application answers and submission.

## Current checkpoint

Milestone 1 fetches public career postings into SQLite. The starter boards are Anthropic and StackAdapt on Greenhouse, Wealthfront on Lever, and Modal and Vanta on Ashby.

## Run from a local clone

From the repository root with Python 3.12 and uv, run the following commands.

```sh
uv sync --locked
uv run --locked jobagent fetch
uv run --locked jobagent status
```

`fetch` creates `data/agent.db` on the first run. Later runs skip postings with a matching application URL or normalized company, title, and locations. Each feed reports its results independently, and completed boards persist even if another board fails. `status` opens the database read-only. This checkpoint gathers postings. The next milestone adds eligibility filters.

For a local board list, copy `sample_data/public_boards.yaml` to `data/companies.yaml` and edit the company names, ATS providers, and board slugs. Use `fetch --boards PATH` to choose a file for one run. The YAML files use JSON syntax so the standard library can read them.

Run `uv run --locked pytest` to test with fictional postings. For a live smoke test that uses a disposable database, run the following commands.

```sh
demo_dir=$(mktemp -d)
uv run --locked jobagent --data-dir "$demo_dir" fetch
uv run --locked jobagent --data-dir "$demo_dir" fetch
uv run --locked jobagent --data-dir "$demo_dir" status
```

A repeat fetch inserts zero rows when the live boards return the same listings. If a new role appears between the requests, the agent can insert it as a new posting.

`config.yaml` records the planned track queries, thresholds, Pacific schedule, and backend. HiringCafe's read-only search connector is planned for milestone 7.

See [DESIGN.md](DESIGN.md) for the scope and milestone sequence and [docs/progress.md](docs/progress.md) for checkpoint results.
