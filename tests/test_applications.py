"""Private application history and optional, independent-of-action card ratings."""

from concurrent.futures import ThreadPoolExecutor
import csv
from dataclasses import replace
from datetime import UTC, datetime
from io import StringIO
import json
import sys

import pytest

from jobagent import applications as app
from jobagent.cli import main
from jobagent.db import (
    SCHEMA_VERSION, connect_db, initialize_db, read_stored_jobs, save_jobs, save_job_score,
)
from jobagent.pipeline import availability
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.selection import select_daily


JOB = "https://job-boards.greenhouse.io/example/jobs/42"
OTHER = "https://job-boards.greenhouse.io/another/jobs/42"
FEED = "https://freehire.me/api/v1/go/test-aaa?src=web"
NOW = datetime(2026, 12, 17, 16, tzinfo=UTC)


@pytest.mark.parametrize("raw", [
    "https://a:b@host.example/jobs/3", "https://site.example/signin?next=job",
    "https://site.example/jobs", "file:///private", "javascript:run()", "https://site.example/jobs/4?token=private",
    "https://site.example/link?access_token=x", "https://site.example/jobs/3?%73ignature=y",
    "https://localhost/1", "https://127.0.0.1/3", "https://site.example/1 bad", "https://[::1]:3000/1",
    "https://example.com/portal#/jobs/123?auth=private",
])
def test_invalid_paste_is_atomic_and_never_echoes_input(raw, database):
    with pytest.raises(ValueError, match="line 2") as exc:
        app.log_links(database, JOB + "\n" + raw)
    assert raw not in str(exc.value)
    assert app.history(database) == []


def test_duplicate_paste_separate_employers_and_safe_urls(database):
    uid = "858a83a1-54a1-4152-99ea-ef9133ef6d54"
    raw = "\n".join((
        JOB, "<https://boards.greenhouse.io/example/jobs/42/?gh_src=zz>", OTHER,
        f"https://jobs.lever.co/test/{uid}/apply", f"https://jobs.lever.co/test/{uid}?lever-source=social",
        "https://www.linkedin.com/jobs/view/analyst-892/?trk=job", "https://linkedin.com/jobs/view/892",
        "https://www.linkedin.com/jobs/collections/recommended/?currentJobId=892&trk=rec",
        "https://www.indeed.com/viewjob?jk=abc&from=alerts", "https://indeed.com/m/viewjob?jk=abc",
        "https://example.org/open?id=1&utm_source=a", "https://example.org/open?id=2", FEED, FEED.split("?")[0],
    ))
    assert app.log_links(database, raw) == app.Logged(8, 6)
    assert app.log_links(database, raw) == app.Logged(0, 14)
    assert len(app.history(database)) == 8
    assert all("utm_" not in entry.url and "gh_src" not in entry.url for entry in app.history(database))
    assert list(read_stored_jobs(database)) == []


def test_unknown_link_becomes_applied_on_later_fetch_with_original_timestamp(database, postings):
    with ThreadPoolExecutor(max_workers=3) as pool:
        assert sum(r.added for r in pool.map(lambda _: app.log_links(database, JOB), range(3))) == 1
    with connect_db(database) as conn:
        conn.execute("UPDATE application_links SET applied_at='2026-12-14T17:30:00Z'")
    job = replace(Job(**postings[0]), url=JOB + "?gh_src=tracker")
    save_jobs(database, [job])
    save_jobs(database, [job])
    assert app.log_links(database, JOB) == app.Logged(0, 1)
    row, = read_stored_jobs(database)
    assert row.already_seen
    entry, = app.history(database)
    assert entry.company == job.company and entry.title == job.title and entry.date == "2026-12-14"
    with connect_db(database, read_only=True) as conn:
        assert conn.execute("SELECT job_id FROM application_links").fetchall() == [(row.id,)]
        actions = conn.execute("SELECT action,created_at FROM feedback").fetchall()
        assert actions == [("applied", "2026-12-14T17:30:00Z")]


def test_upgrade_preserves_old_applied_and_resolved_destination(database, postings):
    save_jobs(database, [replace(Job(**postings[0]), url=FEED)])
    with connect_db(database) as db:
        db.execute("INSERT INTO feedback(job_id,action) VALUES(1,'applied')")
        db.execute("INSERT INTO job_availability VALUES(1,?,'active','test',?,0,1,NULL)", (FEED, JOB))
        db.execute("DELETE FROM job_aliases WHERE alias LIKE 'tracker:%'")
        db.execute("DROP TABLE application_links")
        db.execute("DROP TABLE card_ratings")
        db.execute("PRAGMA user_version=17")
    initialize_db(database)
    initialize_db(database)
    assert app.log_links(database, JOB + "\n" + FEED) == app.Logged(0, 2)
    assert len(app.history(database)) == 1
    with connect_db(database) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT action FROM feedback").fetchall() == [("applied",)]


def test_applied_destination_discovered_during_verification_does_not_spend_slot(
    database, postings, sample_data, monkeypatch,
):
    app.log_links(database, JOB)
    for i in range(4):
        posting = replace(
            Job(**postings[0]), title=f"Data Analyst {i}", company=f"Example {i}",
            url=FEED if i == 0 else f"https://example.org/jobs/{i}",
            dedupe_key=str(i), location="San Francisco, CA", posted_at=f"2026-12-{16-i}",
        )
        save_jobs(database, [posting])
        save_job_score(database, i + 1, "test", dict(
            fit=8, work_alignment=8, track="da", years_required=None, work_mode=None,
            reason="Analysis.", evidence=["Analysis."], flags=[],
        ))
    with connect_db(database) as conn:
        conn.execute("UPDATE job_scores SET scored_at='2026-12-16T12:00:00Z'")
    monkeypatch.setattr(availability, "probe", lambda url, *args: availability.Availability(
        "active", "verified", JOB if url == FEED else url,
    ))
    result = select_daily(database, sample_data.parent / "config.yaml", set(), now=NOW)
    assert [p.job_id for p in result.picks] == [2, 3, 4]
    entry, = app.history(database)
    assert entry.title == "Data Analyst 0" and entry.url == JOB
    assert app.log_links(database, FEED) == app.Logged(0, 1)


def test_cli_stdin_csv_and_separate_explicit_ratings(database, postings, capsys, monkeypatch):
    job = replace(Job(**postings[0]), company="=INERT()", url=JOB)
    save_jobs(database, [job])
    with connect_db(database) as conn:
        conn.execute("INSERT INTO stretch_picks VALUES(1,'2026-12-17',1,NULL,'2026-12-17T16:00:00Z')")
    args = ["--data-dir", str(database.parent)]
    monkeypatch.setattr(sys, "stdin", StringIO(f"{JOB}\n{OTHER}\n"))
    assert main([*args, "applied"]) == 0
    assert "2 new" in capsys.readouterr().out
    assert main([*args, "applications", "--csv"]) == 0
    rows = list(csv.reader(StringIO(capsys.readouterr().out)))
    assert len(rows) == 3 and "'=INERT()" in {r[1] for r in rows}
    assert main([*args, "ratings"]) == 0 and not capsys.readouterr().out
    assert not app.rate_card(database, "wrong", 7, 5)
    assert app.rate_card(database, 1, 7, 5)
    assert app.rate_card(database, 1, 7, 6)
    assert main([*args, "ratings"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["fit"] == 6 and result["work"] == 7 and result["independent"] is False
    assert "raw_text" not in result and result["agent_fit"] is None
    assert main([*args, "ratings", "--with-posting"]) == 0
    assert json.loads(capsys.readouterr().out) == {**result, "raw_text": job.raw_text}
    assert len(app.history(database)) == 2
