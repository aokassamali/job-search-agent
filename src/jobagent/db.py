from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import sqlite3

from jobagent.pipeline.normalize import Job


SCHEMA_VERSION = 3
SCORE_REVISION = 1

_SCORES_SCHEMA = """
    CREATE TABLE job_scores (
        job_id INTEGER NOT NULL REFERENCES jobs(id),
        model TEXT NOT NULL,
        track TEXT NOT NULL CHECK (track IN ('da', 'ds', 'mle', 'biz', 'other')),
        fit INTEGER NOT NULL CHECK (fit BETWEEN 1 AND 5),
        work_alignment INTEGER CHECK (work_alignment BETWEEN 1 AND 5),
        score_revision INTEGER NOT NULL DEFAULT 0 CHECK (score_revision >= 0),
        years_required REAL CHECK (years_required >= 0),
        work_mode TEXT CHECK (work_mode IN ('remote', 'hybrid', 'onsite')),
        reason TEXT NOT NULL,
        evidence TEXT NOT NULL CHECK (json_valid(evidence) AND json_type(evidence) = 'array'),
        flags TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(flags) AND json_type(flags) = 'array'),
        scored_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        PRIMARY KEY (job_id, model)
    ) STRICT
    """
_PICKS_SCHEMA = """
    CREATE TABLE picks (
        job_id INTEGER NOT NULL UNIQUE REFERENCES jobs(id),
        pick_date TEXT NOT NULL,
        track TEXT NOT NULL CHECK (track IN ('da', 'ds', 'mle', 'biz')),
        rank INTEGER NOT NULL CHECK (rank BETWEEN 1 AND 3),
        discord_message_id TEXT UNIQUE,
        PRIMARY KEY (pick_date, rank)
    ) STRICT
    """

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
    _SCORES_SCHEMA,
    _PICKS_SCHEMA,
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


@dataclass(frozen=True)
class StoredJob:
    id: int
    posting: Job
    first_seen_at: str
    already_seen: bool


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
        if version == 0:
            for statement in _SCHEMA:
                connection.execute(statement)
        elif version == 1:
            _upgrade_ranked_picks(connection)
        elif version == 2:
            connection.execute("""
                ALTER TABLE job_scores ADD COLUMN score_revision INTEGER NOT NULL DEFAULT 0 CHECK (score_revision >= 0)
            """)
        else:
            raise DatabaseSchemaError(f"Expected database schema {SCHEMA_VERSION}, found {version}.")
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def upgrade_db_if_needed(path: Path) -> None:
    with connect_db(path, read_only=True) as connection:
        version = _schema_version(connection)
    if version in (1, 2):
        initialize_db(path)


def _upgrade_ranked_picks(connection: sqlite3.Connection) -> None:
    connection.execute("ALTER TABLE job_scores RENAME TO job_scores_v1")
    connection.execute(_SCORES_SCHEMA)
    connection.execute("""
        INSERT INTO job_scores (
            job_id, model, track, fit, years_required, work_mode, reason, evidence, flags, scored_at
        )
        SELECT job_id, model, track, fit, years_required, work_mode, reason, evidence, flags, scored_at
        FROM job_scores_v1 ORDER BY rowid
    """)
    connection.execute("DROP TABLE job_scores_v1")
    connection.execute("ALTER TABLE picks RENAME TO picks_v1")
    connection.execute(_PICKS_SCHEMA)
    connection.execute("""
        INSERT INTO picks (job_id, pick_date, track, rank, discord_message_id)
        SELECT job_id, pick_date, track,
               ROW_NUMBER() OVER (PARTITION BY pick_date ORDER BY rank, job_id), discord_message_id
        FROM picks_v1
    """)
    connection.execute("DROP TABLE picks_v1")


def database_counts(path: Path) -> dict[str, int]:
    with connect_db(path, read_only=True) as connection:
        connection.execute("BEGIN")
        check_schema(connection)
        return {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in _TABLES
        }


def save_jobs(path: Path, jobs: list[Job]) -> int:
    if not jobs:
        return 0
    with connect_db(path) as connection:
        inserted = connection.executemany(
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
        connection.executemany(
            "UPDATE jobs SET posted_at = ? WHERE url = ? AND posted_at IS NULL",
            ((job.posted_at, job.url) for job in jobs if job.posted_at is not None),
        )
        return inserted.rowcount


def read_stored_jobs(path: Path, *, include_scored: bool = False) -> Iterator[StoredJob]:
    with connect_db(path, read_only=True) as connection:
        connection.execute("BEGIN")
        check_schema(connection)
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """
            SELECT jobs.*,
                   (? AND EXISTS(
                       SELECT 1 FROM job_scores WHERE job_id = jobs.id AND score_revision = ?
                   ))
                   OR EXISTS(SELECT 1 FROM picks WHERE job_id = jobs.id)
                   OR EXISTS(SELECT 1 FROM feedback WHERE job_id = jobs.id) AS already_seen
            FROM jobs
            ORDER BY jobs.id
            """,
            (not include_scored, SCORE_REVISION),
        )
        for row in rows:
            fields = dict(row)
            job_id = fields.pop("id")
            first_seen_at = fields.pop("first_seen_at")
            already_seen = bool(fields.pop("already_seen"))
            yield StoredJob(job_id, Job(**fields), first_seen_at, already_seen)


def save_job_score(
    path: Path,
    job_id: int,
    model: str,
    score: dict,
    *,
    refresh_unshown: bool = False,
) -> bool:
    with connect_db(path) as connection:
        cursor = connection.execute(
            """
            INSERT INTO job_scores (
                job_id, model, track, fit, work_alignment, years_required, work_mode, reason, evidence, flags, score_revision
            )
            SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            WHERE NOT ? OR (
                NOT EXISTS (SELECT 1 FROM picks WHERE job_id = ?)
                AND NOT EXISTS (SELECT 1 FROM feedback WHERE job_id = ?)
            )
            ON CONFLICT (job_id, model) DO UPDATE SET
                track = excluded.track,
                fit = excluded.fit,
                work_alignment = excluded.work_alignment,
                years_required = excluded.years_required,
                work_mode = excluded.work_mode,
                reason = excluded.reason,
                evidence = excluded.evidence,
                flags = excluded.flags,
                score_revision = excluded.score_revision,
                scored_at = excluded.scored_at
            WHERE (? OR job_scores.score_revision < excluded.score_revision)
              AND NOT EXISTS (SELECT 1 FROM picks WHERE picks.job_id = job_scores.job_id)
              AND NOT EXISTS (SELECT 1 FROM feedback WHERE feedback.job_id = job_scores.job_id)
            """,
            (
                job_id, model, score["track"], score["fit"], score.get("work_alignment"), score["years_required"],
                score["work_mode"], score["reason"], json.dumps(score["evidence"]),
                json.dumps(score["flags"]), SCORE_REVISION, refresh_unshown, job_id, job_id, refresh_unshown,
            ),
        )
        return cursor.rowcount == 1


def link_pick_message(path: Path, job_id: int, message_id: str) -> None:
    with connect_db(path) as connection:
        linked = connection.execute(
            """
            UPDATE picks SET discord_message_id = ?
            WHERE job_id = ? AND (discord_message_id IS NULL OR discord_message_id = ?)
            """,
            (message_id, job_id, message_id),
        )
        if not linked.rowcount:
            raise ValueError(f"Could not link Discord message for saved pick {job_id}.")


def save_discord_feedback(
    path: Path,
    *,
    message_id: str,
    interaction_id: str,
    action: str,
    reason: str | None = None,
    note: str | None = None,
) -> tuple[str, bool] | None:
    with connect_db(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        linked = connection.execute(
            "SELECT job_id FROM picks WHERE discord_message_id = ?", (message_id,),
        ).fetchone()
        if linked is None:
            return None
        job_id, = linked

        replay = connection.execute(
            "SELECT action, job_id FROM feedback WHERE discord_interaction_id = ?", (interaction_id,),
        ).fetchone()
        if replay is not None:
            return (replay[0], False) if replay[1] == job_id else None
        previous = connection.execute(
            "SELECT action FROM feedback WHERE job_id = ? ORDER BY id DESC LIMIT 1", (job_id,),
        ).fetchone()
        if previous is not None and previous[0] in ("applied", "skip", action):
            return previous[0], False

        connection.execute(
            """
            INSERT INTO feedback (job_id, action, reason, note, discord_interaction_id)
            VALUES (?, ?, ?, ?, ?)
            """,
            (job_id, action, reason, note, interaction_id),
        )
        return action, True


def check_schema(connection: sqlite3.Connection) -> None:
    version = _schema_version(connection)
    if version != SCHEMA_VERSION:
        raise DatabaseSchemaError(f"Expected database schema {SCHEMA_VERSION}, found {version}.")


def _schema_version(connection: sqlite3.Connection) -> int:
    return connection.execute("PRAGMA user_version").fetchone()[0]
