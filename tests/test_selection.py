from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json

import pytest

from jobagent.cli import main
from jobagent.db import SCORE_REVISION, connect_db, database_counts, read_stored_jobs, save_job_score, save_jobs
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.selection import select_daily


NOW = datetime(2026, 12, 10, 3, tzinfo=UTC)


@pytest.fixture
def add_score(database, postings):
    posting = Job(**postings[0])

    def add(
        name, *, track="da", fit=4, alignment=4, ats="greenhouse", company="Example Company",
        posted="2026-12-06T00:00:00Z", scored=NOW, location="San Francisco, CA",
    ):
        job = replace(
            posting, title=name, url=f"https://example.com/jobs/{name.replace(' ', '-')}",
            dedupe_key=name, ats=ats, company=company, posted_at=posted, location=location,
        )
        assert save_jobs(database, [job]) == 1
        with connect_db(database) as connection:
            job_id, = connection.execute("SELECT id FROM jobs WHERE dedupe_key = ?", (name,)).fetchone()
        _score(database, job_id, "fixture-model", track, fit, scored, alignment=alignment)
        return job_id

    return add


def _score(database, job_id, model, track, fit, date, *, alignment=4):
    assert save_job_score(database, job_id, model, {
        "fit": fit, "work_alignment": alignment, "track": track, "years_required": None, "work_mode": "hybrid",
        "reason": "The job involves product experimentation.", "evidence": ["Design controlled experiments"],
        "flags": [],
    })
    with connect_db(database) as connection:
        connection.execute(
            "UPDATE job_scores SET scored_at = ? WHERE job_id = ? AND model = ? AND score_revision = ?",
            (date.isoformat(), job_id, model, SCORE_REVISION),
        )


def test_select_orders_ties_by_effort_recency_and_target_without_track_quotas(database, sample_data, add_score):
    add_score("Data Analyst Recent Workday", ats="workday", posted="2026-12-09T00:00:00Z", company="Target")
    older = add_score("Data Analyst Older Target", company="Target", posted="2026-12-05T00:00:00Z")
    unlisted = add_score("Data Analyst Unlisted")
    chosen = add_score("Data Analyst Tied Target", company="Target")

    result = select_daily(database, sample_data.parent / "config.yaml", {"Target"}, now=NOW)

    assert result.date == "2026-12-09"
    assert [pick.job_id for pick in result.picks] == [chosen, unlisted, older]
    assert [pick.rank for pick in result.picks] == [1, 2, 3]
    assert {pick.track for pick in result.picks} == {"da"}
    assert database_counts(database)["picks"] == 3


def test_select_requires_both_score_floors_and_orders_by_average(database, sample_data, add_score):
    first = add_score("Pricing Scientist", track="ds", fit=5, alignment=4, ats="workday")
    second = add_score("Product Analyst", track="da", fit=4, alignment=5)
    third = add_score("Strategic Finance Associate", track="biz", fit=4, alignment=3)
    add_score("Poor Work Alignment", fit=5, alignment=2)
    add_score("Insufficient Resume Fit", fit=3, alignment=5)
    add_score("Outside Search Scope", track="other", fit=5, alignment=5)

    result = select_daily(database, sample_data.parent / "config.yaml", set(), now=NOW)

    assert [pick.job_id for pick in result.picks] == [first, second, third]
    assert (result.picks[2].work_alignment, result.picks[2].fit) == (3, 4)


def test_select_is_repeatable_and_remembers_prior_picks(database, sample_data, add_score):
    first = add_score("Data Analyst First", fit=4)
    config = sample_data.parent / "config.yaml"
    original = select_daily(database, config, set(), now=NOW)
    better = add_score("Data Analyst Better", fit=5)

    same_day = select_daily(database, config, set(), now=NOW + timedelta(hours=1))
    next_day = select_daily(database, config, set(), now=NOW + timedelta(days=1))

    assert original.picks[0].job_id == first
    assert same_day.picks[0] == original.picks[0]
    assert same_day.picks[1].job_id == better
    assert next_day.picks == ()
    assert database_counts(database)["picks"] == 2


def test_concurrent_selects_save_one_set(database, sample_data, add_score):
    add_score("Data Analyst First", fit=5)
    add_score("Data Analyst Second", fit=4)
    config = sample_data.parent / "config.yaml"
    with ThreadPoolExecutor(max_workers=2) as executor:
        reports = list(executor.map(lambda _: select_daily(database, config, set(), now=NOW), range(2)))
    first, second = reports

    assert first == second
    assert database_counts(database)["picks"] == 2


def test_select_excludes_skipped_out_of_area_and_expired_scores(database, sample_data, add_score):
    skipped = add_score("Data Analyst Skipped", fit=5)
    add_score("Data Analyst Expired", fit=5, scored=NOW - timedelta(days=14, seconds=1))
    add_score("Data Scientist New York", fit=5, track="ds", location="New York, NY")
    retained = add_score(
        "Data Analyst Retained", posted="2026-11-11T00:00:00Z", scored=NOW - timedelta(days=14),
    )
    with connect_db(database) as connection:
        connection.execute("INSERT INTO feedback (job_id, action) VALUES (?, 'skip')", (skipped,))

    result = select_daily(database, sample_data.parent / "config.yaml", set(), now=NOW)

    assert [pick.job_id for pick in result.picks] == [retained]


def test_select_uses_latest_score_instead_of_old_fit(database, sample_data, add_score):
    downgraded = add_score("Data Analyst Revised", fit=5, scored=NOW - timedelta(hours=1))
    _score(database, downgraded, "second-model", "da", 3, NOW)
    result = select_daily(database, sample_data.parent / "config.yaml", set(), now=NOW)
    assert result.picks == ()


@pytest.mark.parametrize("version", [2, 3])
def test_upgrade_only_reopens_picks_from_today_with_an_old_score(database, sample_data, add_score, version):
    shown = add_score("Data Analyst Already Shown", fit=5)
    pending = add_score("Data Analyst Still Pending", fit=5)
    today = add_score("Data Analyst Picked Today", fit=4)
    config = sample_data.parent / "config.yaml"
    with connect_db(database) as connection:
        connection.execute("INSERT INTO picks (job_id, pick_date, track, rank, discord_message_id) VALUES (?, '2026-12-08', 'da', 1, '100')", (shown,))
        connection.execute("INSERT INTO picks (job_id, pick_date, track, rank) VALUES (?, '2026-12-09', 'da', 1)", (today,))
        connection.execute("INSERT INTO feedback (job_id, action) VALUES (?, 'later')", (shown,))
        connection.execute("UPDATE job_scores SET score_revision = 0 WHERE job_id != ?", (today,))
        columns = "job_id, model, track, fit, work_alignment, years_required, work_mode, reason, evidence, flags, scored_at"
        if version == 3:
            columns += ", score_revision"
        connection.execute(f"CREATE TABLE v_scores AS SELECT {columns} FROM job_scores")
        connection.execute("DROP TABLE job_scores")
        connection.execute("ALTER TABLE v_scores RENAME TO job_scores")
        connection.execute("CREATE UNIQUE INDEX old_model_key ON job_scores (job_id, model)")
        connection.execute("CREATE TABLE v_picks AS SELECT job_id, pick_date, track, rank, discord_message_id FROM picks")
        connection.execute("DROP TABLE picks")
        connection.execute("ALTER TABLE v_picks RENAME TO picks")
        connection.execute("CREATE UNIQUE INDEX old_rank_key ON picks (pick_date, rank)")
        connection.execute(f"PRAGMA user_version = {version}")

    assert main(["--data-dir", str(database.parent), "status"]) == 0
    selection = select_daily(database, config, set(), now=NOW)
    assert selection.date == "2026-12-09"
    kept = [today] if version == 3 else []
    assert [pick.job_id for pick in selection.picks] == kept
    queue = [job.id for job in read_stored_jobs(database, pick_date=selection.date) if not job.already_seen]
    assert queue == ([pending] if version == 3 else [pending, today])
    _score(database, pending, "fixture-model", "da", 4, NOW)
    picks = select_daily(database, config, set(), now=NOW).picks
    assert [pick.job_id for pick in picks] == [*kept, pending]
    with connect_db(database, read_only=True) as connection:
        assert connection.execute("SELECT discord_message_id FROM picks WHERE job_id = ?", (shown,)).fetchone() == ("100",)
        assert connection.execute("SELECT action FROM feedback WHERE job_id = ?", (shown,)).fetchone() == ("later",)


def test_select_keeps_saved_track_after_another_model_score(database, sample_data, add_score):
    original = add_score("Data Analyst Saved", fit=5)
    config = sample_data.parent / "config.yaml"
    assert select_daily(database, config, set(), now=NOW).picks[0].job_id == original
    _score(database, original, "second-model", "ds", 4, NOW + timedelta(minutes=10))

    result = select_daily(database, config, set(), now=NOW + timedelta(hours=1))

    assert len(result.picks) == 1
    assert (result.picks[0].job_id, result.picks[0].track) == (original, "da")


def test_select_cli_saves_an_ordered_list_with_both_scores(database, sample_data, add_score, capsys):
    add_score("Data Analyst Sample", scored=datetime.now(UTC))
    args = [
        "--data-dir", str(database.parent), "select", "--config", str(sample_data.parent / "config.yaml"),
        "--boards", str(sample_data / "companies.yaml"),
    ]
    assert main([*args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    pick, = report["picks"]
    assert (pick["rank"], pick["work_alignment"], pick["fit"]) == (1, 4, 4)
    assert pick["effort"] == "low"
    assert pick["evidence"] == ["Design controlled experiments"]
    assert main(args) == 0
    assert "Work alignment 4/5 · Resume fit 4/5" in capsys.readouterr().out
    assert database_counts(database)["picks"] == 1
