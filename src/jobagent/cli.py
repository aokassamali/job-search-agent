import argparse
from pathlib import Path
import sqlite3
import sys

from jobagent.db import SCHEMA_VERSION, DatabaseSchemaError, database_counts, initialize_db


_PLANNED_COMMANDS = {
    "fetch": (1, "Fetch and store job postings"),
    "triage": (3, "Score eligible postings with the local model"),
    "select": (4, "Save the daily picks"),
    "post": (5, "Deliver saved picks to Discord"),
    "run": (6, "Run the scheduled pipeline once"),
    "eval": (11, "Compare ranking quality on labeled examples"),
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="jobagent",
        description="Build a local shortlist of jobs to review.",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("data"),
        help="Directory containing agent.db (default: data)",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Create the local database")
    commands.add_parser("status", help="Show the local database and its row counts")
    for command, (milestone, description) in _PLANNED_COMMANDS.items():
        planned_help = f"{description} (planned for milestone {milestone})"
        commands.add_parser(command, help=planned_help, description=planned_help)

    args = parser.parse_args(argv)
    if args.command in _PLANNED_COMMANDS:
        milestone, _ = _PLANNED_COMMANDS[args.command]
        print(f"{args.command} is planned for milestone {milestone}.", file=sys.stderr)
        return 2

    db_path = args.data_dir / "agent.db"
    try:
        if args.command == "init":
            initialize_db(db_path)
            print(f"Database schema v{SCHEMA_VERSION} ready at {db_path}")
            return 0

        if not db_path.is_file():
            print(f"Database missing at {db_path}. Run jobagent init first.", file=sys.stderr)
            return 1

        counts = database_counts(db_path)
        print(f"Database schema v{SCHEMA_VERSION} at {db_path}")
        for table, count in counts.items():
            print(f"  {table:<12} {count}")
    except (OSError, sqlite3.Error, DatabaseSchemaError) as error:
        print(f"jobagent could not {args.command} {db_path}. {error}", file=sys.stderr)
        return 1
    return 0
