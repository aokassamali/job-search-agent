from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict
from pathlib import Path
import sqlite3

from jobagent.pipeline.normalize import Job


SCHEMA_VERSION = 1

_SCHEMA = (
    """
    CREATE TABLE jobs (
        id INTEGER PRIMARY KEY,
        source TEXT NOT NULL,
        company TEXT NOT NULL,
        title TEXT NOT NULL,
        location TEXT,
        url TEXT NOT NULL UNIQUE,
        ats TEXT,
        posted_at TEXT,
        first_seen_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        raw_text TEXT NOT NULL,
        dedupe_key TEXT NOT NULL UNIQUE
    ) STRICT
    """,
    """
    CREATE TABLE job_scores (
        job_id INTEGER NOT NULL REFERENCES jobs(id),
        model TEXT NOT NULL,
        track TEXT NOT NULL CHECK (track IN ('da', 'ds', 'mle', 'other')),
        fit INTEGER NOT NULL CHECK (fit BETWEEN 1 AND 5),
        years_required REAL CHECK (years_required >= 0),
        work_mode TEXT CHECK (work_mode IN ('remote', 'hybrid', 'onsite')),
        reason TEXT NOT NULL,
        evidence TEXT NOT NULL CHECK (json_valid(evidence) AND json_type(evidence) = 'array'),
        flags TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(flags) AND json_type(flags) = 'array'),
        scored_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        PRIMARY KEY (job_id, model)
    ) STRICT
    """,
    """
    CREATE TABLE picks (
        job_id INTEGER NOT NULL UNIQUE REFERENCES jobs(id),
        pick_date TEXT NOT NULL,
        track TEXT NOT NULL CHECK (track IN ('da', 'ds', 'mle')),
        rank INTEGER NOT NULL CHECK (rank BETWEEN 1 AND 3),
        discord_message_id TEXT UNIQUE,
        PRIMARY KEY (pick_date, track)
    ) STRICT
    """,
    """
    CREATE TABLE feedback (
        id INTEGER PRIMARY KEY,
        job_id INTEGER NOT NULL REFERENCES jobs(id),
        action TEXT NOT NULL CHECK (action IN ('applied', 'skip', 'later')),
        reason TEXT,
        note TEXT,
        discord_interaction_id TEXT UNIQUE,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    ) STRICT
    """,
    """
    CREATE TABLE runs (
        id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL,
        run_date TEXT NOT NULL,
        started_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        finished_at TEXT,
        status TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'partial', 'failed')),
        counts TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(counts) AND json_type(counts) = 'object'),
        error TEXT,
        UNIQUE (kind, run_date)
    ) STRICT
    """,
)

_TABLES = ("jobs", "job_scores", "picks", "feedback", "runs")


class DatabaseSchemaError(RuntimeError):
    """The database schema is incompatible with this version of the agent."""


@contextmanager
def connect_db(path: Path, *, read_only: bool = False) -> Iterator[sqlite3.Connection]:
    target = f"{path.resolve().as_uri()}?mode=ro" if read_only else str(path)
    with closing(sqlite3.connect(target, uri=read_only)) as connection, connection:
        connection.execute("PRAGMA foreign_keys = ON")
        yield connection


def initialize_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with connect_db(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        version = _schema_version(connection)
        if version == SCHEMA_VERSION:
            return
        if version != 0:
            raise DatabaseSchemaError(f"Expected database schema {SCHEMA_VERSION}, found {version}.")

        for statement in _SCHEMA:
            connection.execute(statement)
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def database_counts(path: Path) -> dict[str, int]:
    with connect_db(path, read_only=True) as connection:
        connection.execute("BEGIN")
        version = _schema_version(connection)
        if version != SCHEMA_VERSION:
            raise DatabaseSchemaError(f"Expected database schema {SCHEMA_VERSION}, found {version}.")
        return {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in _TABLES
        }


def save_jobs(path: Path, jobs: list[Job]) -> int:
    if not jobs:
        return 0
    with connect_db(path) as connection:
        result = connection.executemany(
            """
            INSERT INTO jobs (
                source, company, title, location, url, ats, posted_at, raw_text, dedupe_key
            ) VALUES (
                :source, :company, :title, :location, :url, :ats, :posted_at, :raw_text, :dedupe_key
            )
            ON CONFLICT DO NOTHING
            """,
            (asdict(job) for job in jobs),
        )
        return result.rowcount


def _schema_version(connection: sqlite3.Connection) -> int:
    return connection.execute("PRAGMA user_version").fetchone()[0]
