# Job Search Agent

A local job-search pipeline for surfacing up to one data analyst, one data scientist, and one ML engineer role a day. Each pick should explain the fit with evidence from the posting. The owner handles application answers and submission.

## Current checkpoint

Milestone 0 provides a command-line entry point, versioned SQLite storage, configuration for the planned pipeline, and fictional sample data. The help output marks the commands for later milestones.

## Run the checkpoint

With Python 3.12 and uv:

```sh
uv sync --locked
uv run --locked jobagent --help
uv run --locked pytest

demo_dir=$(mktemp -d)
uv run --locked jobagent --data-dir "$demo_dir" init
uv run --locked jobagent --data-dir "$demo_dir" status
```

`init` can be rerun against the same directory. `status` opens the database read-only. The default runtime directory is `data/`.

`config.yaml` records the track queries, thresholds, Pacific schedule, and backend. It uses JSON syntax within YAML so it can be parsed with the Python standard library when the pipeline starts using it. `sample_data/` contains a fictional profile, five companies and postings, track rubrics, and example labels.

See [DESIGN.md](DESIGN.md) for the scope and milestone sequence and [docs/progress.md](docs/progress.md) for checkpoint results.
