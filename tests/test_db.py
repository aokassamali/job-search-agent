from concurrent.futures import ThreadPoolExecutor
import sqlite3

import pytest

from jobagent.cli import main
from jobagent.db import (
    SCHEMA_VERSION, SCORE_REVISION, DatabaseSchemaError, connect_db, database_counts,
    initialize_db, read_stored_jobs, save_job_score,
)


def _insert_job(connection, posting):
    return connection.execute(
        """
        INSERT INTO jobs (
            source, company, title, location, url, ats, posted_at, raw_text, dedupe_key
        ) VALUES (
            :source, :company, :title, :location, :url, :ats, :posted_at, :raw_text, :dedupe_key
        )
        """,
        posting,
    ).lastrowid


def test_initialization_preserves_existing_state(database, postings):
    with connect_db(database) as connection:
        for posting in postings:
            _insert_job(connection, posting)

    initialize_db(database)

    assert database_counts(database) == {
        "jobs": 5,
        "job_scores": 0,
        "picks": 0,
        "feedback": 0,
        "runs": 0,
    }
    with connect_db(database, read_only=True) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)


def test_concurrent_initializations_create_one_schema(tmp_path):
    path = tmp_path / "concurrent" / "agent.db"
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(initialize_db, [path] * 4))

    assert database_counts(path)["jobs"] == 0


def test_initialization_rejects_a_newer_schema(tmp_path):
    path = tmp_path / "newer.db"
    newer = SCHEMA_VERSION + 1
    with connect_db(path) as connection:
        connection.execute(f"PRAGMA user_version = {newer}")

    with pytest.raises(DatabaseSchemaError, match=f"found {newer}"):
        initialize_db(path)

    with connect_db(path, read_only=True) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (newer,)


def test_initialization_rolls_back_if_schema_creation_fails(tmp_path):
    path = tmp_path / "collision.db"
    with connect_db(path) as connection:
        connection.execute("CREATE TABLE job_scores (example TEXT)")

    with pytest.raises(sqlite3.OperationalError, match="already exists"):
        initialize_db(path)

    with connect_db(path, read_only=True) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (0,)
        assert connection.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall() == [
            ("job_scores",)
        ]


@pytest.mark.parametrize("field", ["url", "dedupe_key"])
def test_duplicate_job_identity_is_rejected(database, postings, field):
    first, second = postings[:2]
    duplicate = {**second, field: first[field]}

    with connect_db(database) as connection:
        _insert_job(connection, first)
        with pytest.raises(sqlite3.IntegrityError, match=f"jobs.{field}"):
            _insert_job(connection, duplicate)

    assert database_counts(database)["jobs"] == 1


def test_picks_cannot_repeat_a_slot_or_job(database, postings):
    with connect_db(database) as connection:
        first = _insert_job(connection, postings[0])
        second = _insert_job(connection, postings[1])
        insert_pick = "INSERT INTO picks (job_id, pick_date, track, rank) VALUES (?, ?, ?, ?)"
        connection.execute(insert_pick, (first, "2026-01-01", "da", 1))

        with pytest.raises(sqlite3.IntegrityError, match="picks.pick_date, picks.rank"):
            connection.execute(insert_pick, (second, "2026-01-01", "ds", 1))
        with pytest.raises(sqlite3.IntegrityError, match="picks.job_id"):
            connection.execute(insert_pick, (first, "2026-01-02", "da", 1))
        connection.execute(insert_pick, (second, "2026-01-01", "da", 2))

    assert database_counts(database)["picks"] == 2


def test_cli_migrates_legacy_scores_picks_and_feedback(database, postings):
    with connect_db(database) as connection:
        first, second, unshown = (_insert_job(connection, posting) for posting in postings[:3])
        connection.execute("DROP TABLE job_scores")
        connection.execute("""
            CREATE TABLE job_scores (
                job_id INTEGER NOT NULL REFERENCES jobs(id), model TEXT NOT NULL,
                track TEXT NOT NULL CHECK (track IN ('da', 'ds', 'mle', 'other')),
                fit INTEGER NOT NULL CHECK (fit BETWEEN 1 AND 5), years_required REAL, work_mode TEXT,
                reason TEXT NOT NULL, evidence TEXT NOT NULL, flags TEXT NOT NULL DEFAULT '[]',
                scored_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                PRIMARY KEY (job_id, model)
            ) STRICT
        """)
        connection.execute("DROP TABLE picks")
        connection.execute("""
            CREATE TABLE picks (
                job_id INTEGER NOT NULL UNIQUE REFERENCES jobs(id), pick_date TEXT NOT NULL,
                track TEXT NOT NULL CHECK (track IN ('da', 'ds', 'mle')),
                rank INTEGER NOT NULL CHECK (rank BETWEEN 1 AND 3), discord_message_id TEXT UNIQUE,
                PRIMARY KEY (pick_date, track)
            ) STRICT
        """)
        connection.executemany(
            "INSERT INTO job_scores (job_id, model, track, fit, reason, evidence) VALUES (?, 'fixture-model', ?, 4, 'Saved', '[]')",
            [(first, "da"), (second, "ds"), (unshown, "da")],
        )
        connection.executemany(
            "INSERT INTO picks VALUES (?, '2026-12-09', ?, 1, ?)",
            [(first, "da", "100"), (second, "ds", "101")],
        )
        connection.execute(
            "INSERT INTO feedback (job_id, action, discord_interaction_id) VALUES (?, 'later', '200')",
            (first,),
        )
        connection.execute("PRAGMA user_version = 1")

    assert main(["--data-dir", str(database.parent), "status"]) == 0
    initialize_db(database)
    with connect_db(database, read_only=True) as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("SELECT job_id, rank, discord_message_id FROM picks ORDER BY rank").fetchall() == [
            (first, 1, "100"), (second, 2, "101"),
        ]
        assert connection.execute("SELECT job_id, discord_interaction_id FROM feedback").fetchall() == [(first, "200")]
        assert connection.execute("SELECT DISTINCT work_alignment FROM job_scores").fetchall() == [(None,)]
    assert [job.id for job in read_stored_jobs(database) if not job.already_seen] == [unshown]

    assert save_job_score(database, unshown, "fixture-model", {
        "fit": 8, "work_alignment": 6, "track": "biz", "years_required": None, "work_mode": None,
        "reason": "Verified business experience.", "evidence": ["Build financial models"], "flags": [],
    })
    with connect_db(database, read_only=True) as connection:
        assert connection.execute(
            "SELECT score_revision, track, fit, work_alignment FROM job_scores WHERE job_id = ? ORDER BY score_revision",
            (unshown,),
        ).fetchall() == [(0, "da", 4, None), (SCORE_REVISION, "biz", 8, 6)]


def test_schema_four_keeps_both_generations_of_a_delivered_rank(database, postings):
    with connect_db(database) as db:
        first, second = (_insert_job(db, posting) for posting in postings[:2])
        # Schema 4 can hold two cards for one day's rank after a scorer upgrade.
        for revision, job_id, message in [(0, first, "100"), (1, second, "101")]:
            db.execute("""
                INSERT INTO picks (job_id, pick_date, track, rank, discord_message_id, score_revision)
                VALUES (?, '2026-12-10', 'da', 1, ?, ?)
            """, (job_id, message, revision))
            db.execute("""
                INSERT INTO job_scores (job_id, model, track, fit, work_alignment, reason, evidence, score_revision)
                VALUES (?, 'fixture-model', 'da', 4, 3, 'Old score', '[]', ?)
            """, (job_id, revision))
        db.execute("INSERT INTO feedback (job_id, action) VALUES (?, 'applied')", (first,))
        db.execute("PRAGMA user_version = 4")
    assert main(["--data-dir", str(database.parent), "status"]) == 0
    assert [j.id for j in read_stored_jobs(database, pick_date="2026-12-10") if not j.already_seen] == []
    with connect_db(database, read_only=True) as db:
        assert db.execute("SELECT score_revision, discord_message_id FROM picks ORDER BY score_revision").fetchall() == [
            (0, "100"), (1, "101"),
        ]
        assert db.execute("SELECT fit, work_alignment FROM job_scores").fetchall() == [(4, 3), (4, 3)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_feedback_requires_a_job_and_deduplicates_discord_retries(database, postings):
    insert_feedback = "INSERT INTO feedback (job_id, action, discord_interaction_id) VALUES (?, ?, ?)"
    with connect_db(database) as connection:
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            connection.execute(insert_feedback, (1, "later", "100"))
        job_id = _insert_job(connection, postings[0])
        connection.execute(insert_feedback, (job_id, "later", "100"))
        with pytest.raises(sqlite3.IntegrityError, match="feedback.discord_interaction_id"):
            connection.execute(insert_feedback, (job_id, "later", "100"))
        connection.execute(insert_feedback, (job_id, "applied", "101"))

    assert database_counts(database)["feedback"] == 2


@pytest.mark.parametrize(("fit", "evidence"), [(11, "[]"), (0, "[]"), (8, "{}")])
def test_score_requires_a_fit_in_range_and_an_array_of_evidence(database, postings, fit, evidence):
    with connect_db(database) as connection:
        job_id = _insert_job(connection, postings[0])
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint"):
            connection.execute(
                """
                INSERT INTO job_scores (job_id, model, track, fit, reason, evidence)
                VALUES (?, 'fixture-model', 'da', ?, 'Product experimentation', ?)
                """,
                (job_id, fit, evidence),
            )


def test_schema_14_upgrades_preserving_regular_receipts(database, postings):
    with connect_db(database) as db:
        job_id = _insert_job(db, postings[0])
        db.execute("ALTER TABLE picks DROP COLUMN delivered_at")
        db.execute("INSERT INTO picks VALUES(?, '2026-12-09', 'ds', 1, '9876', ?)", (job_id, SCORE_REVISION))
        db.execute("DROP TABLE stretch_picks")
        db.execute("PRAGMA user_version = 14")
    initialize_db(database)
    initialize_db(database)
    with connect_db(database) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
        assert db.execute("SELECT job_id,discord_message_id FROM picks").fetchall() == [(job_id, "9876")]
        assert db.execute("SELECT * FROM stretch_picks").fetchall() == []
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_schema_29_gains_only_nullable_poster(database, suggestions):
    def contents(db):
        return {name: db.execute(f'SELECT * FROM "{name}" ORDER BY rowid').fetchall()
                for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    with connect_db(database) as db:
        db.execute("ALTER TABLE job_availability DROP COLUMN poster")
        db.execute("PRAGMA user_version=29")
        before = contents(db)
        assert before["job_availability"] and before["contact_cache"]
    initialize_db(database)
    initialize_db(database)
    with connect_db(database) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (30,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        before["job_availability"] = [(*row, None) for row in before["job_availability"]]
        assert contents(db) == before
