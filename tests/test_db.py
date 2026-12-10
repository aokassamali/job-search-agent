from concurrent.futures import ThreadPoolExecutor
import sqlite3

import pytest

from jobagent.db import DatabaseSchemaError, connect_db, database_counts, initialize_db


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
        assert connection.execute("PRAGMA user_version").fetchone() == (1,)


def test_concurrent_initializations_create_one_schema(tmp_path):
    path = tmp_path / "concurrent" / "agent.db"
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(initialize_db, [path] * 4))

    assert database_counts(path)["jobs"] == 0


def test_initialization_rejects_a_newer_schema(tmp_path):
    path = tmp_path / "newer.db"
    with connect_db(path) as connection:
        connection.execute("PRAGMA user_version = 2")

    with pytest.raises(DatabaseSchemaError, match="found 2"):
        initialize_db(path)

    with connect_db(path, read_only=True) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (2,)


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

        with pytest.raises(sqlite3.IntegrityError, match="picks.pick_date, picks.track"):
            connection.execute(insert_pick, (second, "2026-01-01", "da", 1))
        with pytest.raises(sqlite3.IntegrityError, match="picks.job_id"):
            connection.execute(insert_pick, (first, "2026-01-02", "da", 1))
        connection.execute(insert_pick, (second, "2026-01-02", "da", 1))

    assert database_counts(database)["picks"] == 2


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


@pytest.mark.parametrize(("fit", "evidence"), [(6, "[]"), (4, "{}")])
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
