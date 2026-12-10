from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json

import pytest

from jobagent.cli import main
from jobagent.db import connect_db, database_counts, save_job_score, save_jobs
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.selection import select_daily


NOW = datetime(2026, 12, 10, 3, tzinfo=UTC)


@pytest.fixture
def add_score(database, postings):
    posting = Job(**postings[0])

    def add(
        name, *, track="da", fit=4, ats="greenhouse", company="Example Company",
        posted="2026-12-06T00:00:00Z", scored=NOW, location="San Francisco, CA",
    ):
        job = replace(
            posting, title=name, url=f"https://example.com/jobs/{name.replace(' ', '-')}",
            dedupe_key=name, ats=ats, company=company, posted_at=posted, location=location,
        )
        assert save_jobs(database, [job]) == 1
        with connect_db(database) as connection:
            job_id, = connection.execute("SELECT id FROM jobs WHERE dedupe_key = ?", (name,)).fetchone()
        _score(database, job_id, "fixture-model", track, fit, scored)
        return job_id

    return add


def _score(database, job_id, model, track, fit, date):
    assert save_job_score(database, job_id, model, {
        "fit": fit, "track": track, "years_required": None, "work_mode": "hybrid",
        "reason": "The job involves product experimentation.", "evidence": ["Design controlled experiments"],
        "flags": [],
    })
    with connect_db(database) as connection:
        connection.execute(
            "UPDATE job_scores SET scored_at = ? WHERE job_id = ? AND model = ?",
            (date.isoformat(), job_id, model),
        )


def test_select_orders_by_fit_effort_recency_then_target(database, sample_data, add_score):
    add_score("Data Analyst Recent Workday", ats="workday", posted="2026-12-09T00:00:00Z", company="Target")
    add_score("Data Analyst Older Target", company="Target", posted="2026-12-05T00:00:00Z")
    add_score("Data Analyst Unlisted")
    chosen = add_score("Data Analyst Tied Target", company="Target")
    add_score("Data Scientist Easy", track="ds", fit=4)
    strong = add_score("Data Scientist Better", track="ds", fit=5, ats="workday")
    add_score("Research Engineer Under Threshold", track="mle", fit=3)
    add_score("Other Track", track="other", fit=5)

    result = select_daily(database, sample_data.parent / "config.yaml", {"Target"}, now=NOW)

    assert result.date == "2026-12-09"
    assert result.picks["da"].job_id == chosen
    assert result.picks["ds"].job_id == strong
    assert result.picks["mle"] is None
    assert database_counts(database)["picks"] == 2


def test_select_is_repeatable_and_remembers_prior_picks(database, sample_data, add_score):
    first = add_score("Data Analyst First", fit=4)
    config = sample_data.parent / "config.yaml"
    original = select_daily(database, config, set(), now=NOW)
    better = add_score("Data Analyst Better", fit=5)

    same_day = select_daily(database, config, set(), now=NOW + timedelta(hours=1))
    next_day = select_daily(database, config, set(), now=NOW + timedelta(days=1))
    third_day = select_daily(database, config, set(), now=NOW + timedelta(days=2))

    assert original.picks["da"].job_id == first
    assert same_day == original
    assert next_day.picks["da"].job_id == better
    assert third_day.picks["da"] is None
    assert database_counts(database)["picks"] == 2


def test_concurrent_selects_save_one_set(database, sample_data, add_score):
    add_score("Data Analyst First", fit=5)
    add_score("Data Analyst Second", fit=4)
    config = sample_data.parent / "config.yaml"
    with ThreadPoolExecutor(max_workers=2) as executor:
        reports = list(executor.map(lambda _: select_daily(database, config, set(), now=NOW), range(2)))
    first, second = reports

    assert first == second
    assert database_counts(database)["picks"] == 1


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

    assert result.picks["da"].job_id == retained
    assert result.picks["ds"] is None


def test_select_uses_latest_score_instead_of_old_fit(database, sample_data, add_score):
    downgraded = add_score("Data Analyst Revised", fit=5, scored=NOW - timedelta(hours=1))
    _score(database, downgraded, "second-model", "da", 3, NOW)
    result = select_daily(database, sample_data.parent / "config.yaml", set(), now=NOW)
    assert result.picks["da"] is None


def test_select_keeps_saved_track_after_another_model_score(database, sample_data, add_score):
    original = add_score("Data Analyst Saved", fit=5)
    config = sample_data.parent / "config.yaml"
    assert select_daily(database, config, set(), now=NOW).picks["da"].job_id == original
    _score(database, original, "second-model", "ds", 4, NOW + timedelta(minutes=10))

    result = select_daily(database, config, set(), now=NOW + timedelta(hours=1))

    assert result.picks["da"].job_id == original
    assert result.picks["ds"] is None


def test_select_cli_saves_json_and_displays_empty_slots(database, sample_data, add_score, capsys):
    add_score("Data Analyst Sample", scored=datetime.now(UTC))
    args = [
        "--data-dir", str(database.parent), "select", "--config", str(sample_data.parent / "config.yaml"),
        "--boards", str(sample_data / "companies.yaml"),
    ]
    assert main([*args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["picks"]["da"]["fit"] == 4
    assert report["picks"]["da"]["effort"] == "low"
    assert report["picks"]["da"]["evidence"] == ["Design controlled experiments"]
    assert report["picks"]["ds"] is None
    assert main(args) == 0
    assert "DS — No pick today." in capsys.readouterr().out
    assert database_counts(database)["picks"] == 1
