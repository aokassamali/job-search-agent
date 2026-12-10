from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json

import pytest

from jobagent.cli import main
from jobagent.db import SCORE_REVISION, connect_db, database_counts, read_stored_jobs, save_job_score, save_jobs
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.selection import read_daily_picks, select_daily


NOW = datetime(2026, 12, 10, 3, tzinfo=UTC)


@pytest.fixture
def add_score(database, postings):
    posting = Job(**postings[0])

    def add(
        name, *, track="da", fit=8, alignment=7, ats="greenhouse", company="Example Company",
        posted="2026-12-06T00:00:00Z", scored=NOW, location="San Francisco, CA",
    ):
        job = replace(
            posting, title=name, raw_text="Responsibilities\nAnalyze activation funnels and product metrics.", url=f"https://example.com/jobs/{name.replace(' ', '-')}",
            dedupe_key=name, ats=ats, company=company, posted_at=posted, location=location,
        )
        assert save_jobs(database, [job]) == 1
        with connect_db(database) as connection:
            job_id, = connection.execute("SELECT id FROM jobs WHERE dedupe_key = ?", (name,)).fetchone()
        _score(database, job_id, "fixture-model", track, fit, scored, alignment=alignment)
        return job_id

    return add


def _score(database, job_id, model, track, fit, date, *, alignment=7):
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


def test_select_prioritizes_recency_then_breaks_ties_by_effort_and_target_without_track_quotas(database, sample_data, add_score):
    newest = add_score("Data Analyst Recent Workday", ats="workday", posted="2026-12-09T00:00:00Z", company="Target")
    add_score("Data Analyst Older Target", company="Target", posted="2026-12-05T00:00:00Z")
    unlisted = add_score("Data Analyst Unlisted")
    chosen = add_score("Data Analyst Tied Target", company="Target")

    result = select_daily(database, sample_data.parent / "config.yaml", {"Target"}, now=NOW)

    assert result.date == "2026-12-09"
    assert [pick.job_id for pick in result.picks] == [newest, chosen, unlisted]
    assert [pick.rank for pick in result.picks] == [1, 2, 3]
    assert {pick.track for pick in result.picks} == {"da"}
    assert database_counts(database)["picks"] == 3


def test_select_requires_both_score_floors_and_orders_by_average(database, sample_data, add_score):
    first = add_score("Pricing Scientist", track="ds", fit=9, alignment=7, ats="workday")
    second = add_score("Product Analyst", track="da", fit=8, alignment=8)
    third = add_score("Strategic Finance Associate", track="biz", fit=8, alignment=6)
    add_score("Poor Work Alignment", fit=9, alignment=5)
    add_score("Insufficient Resume Fit", fit=7, alignment=8)
    add_score("Outside Search Scope", track="other", fit=9, alignment=8)

    result = select_daily(database, sample_data.parent / "config.yaml", set(), now=NOW)

    assert [pick.job_id for pick in result.picks] == [first, second, third]
    assert (result.picks[2].work_alignment, result.picks[2].fit) == (6, 8)


@pytest.mark.parametrize("legacy", [False, True])
def test_underfilled_shortlist_counts_each_eligible_miss_once(database, sample_data, add_score, legacy):
    config = json.loads((sample_data.parent / "config.yaml").read_text())
    if legacy:
        del config["selection"]["score_scale"]
        config["selection"].update(minimum_work_alignment=3, minimum_resume_fit=4)
    local_config = database.parent / "config.yaml"
    local_config.write_text(json.dumps(config))
    chosen = add_score("Strategy Associate", fit=8, alignment=6)
    add_score("Senior Lead", fit=5, alignment=7)
    add_score("Near match", fit=7, alignment=9)
    add_score("Mostly reporting", fit=9, alignment=5)
    add_score("Weak on both", fit=6, alignment=4)
    add_score("Different track", track="other", fit=2, alignment=3)
    add_score("Outside commuting range", fit=6, alignment=4, location="Albany, NY")
    add_score("Expired score", fit=3, alignment=2, scored=NOW - timedelta(days=20))
    acted = add_score("Skipped earlier", fit=3, alignment=2)
    with connect_db(database) as connection:
        connection.execute("INSERT INTO feedback (job_id, action) VALUES (?, 'skip')", (acted,))

    for _ in range(2):
        result = select_daily(database, local_config, set(), now=NOW)
        assert [pick.job_id for pick in result.picks] == [chosen]
        counts = result.shortfall
        assert (counts.minimum_work_alignment, counts.minimum_resume_fit) == (6, 8)
        assert (counts.below_fit_only, counts.below_alignment_only, counts.below_both) == (2, 1, 1)


def test_select_is_repeatable_and_remembers_prior_picks(database, sample_data, add_score):
    first = add_score("Data Analyst First", fit=8)
    config = sample_data.parent / "config.yaml"
    original = select_daily(database, config, set(), now=NOW)
    better = add_score("Data Analyst Better", fit=9)

    same_day = select_daily(database, config, set(), now=NOW + timedelta(hours=1))
    next_day = select_daily(database, config, set(), now=NOW + timedelta(days=1))

    assert original.picks[0].job_id == first
    assert same_day.picks[0] == original.picks[0]
    assert same_day.picks[1].job_id == better
    assert next_day.picks == ()
    assert database_counts(database)["picks"] == 2


def test_concurrent_selects_save_one_set(database, sample_data, add_score):
    add_score("Data Analyst First", fit=9)
    add_score("Data Analyst Second", fit=8)
    config = sample_data.parent / "config.yaml"
    with ThreadPoolExecutor(max_workers=2) as executor:
        reports = list(executor.map(lambda _: select_daily(database, config, set(), now=NOW), range(2)))
    first, second = reports

    assert first == second
    assert database_counts(database)["picks"] == 2


def test_select_excludes_skipped_out_of_area_and_expired_scores(database, sample_data, add_score):
    skipped = add_score("Data Analyst Skipped", fit=9)
    add_score("Data Analyst Expired", fit=9, scored=NOW - timedelta(days=14, seconds=1))
    add_score("Data Analyst Recently Scored Old Posting", fit=10, alignment=10, posted="2026-10-01")
    add_score("Data Scientist Albany", fit=9, track="ds", location="Albany, NY")
    retained = add_score(
        "Data Analyst Retained", posted="2026-11-11T00:00:00Z", scored=NOW - timedelta(days=14),
    )
    with connect_db(database) as connection:
        connection.execute("INSERT INTO feedback (job_id, action) VALUES (?, 'skip')", (skipped,))

    result = select_daily(database, sample_data.parent / "config.yaml", set(), now=NOW)

    assert [pick.job_id for pick in result.picks] == [retained]


def test_select_uses_latest_score_instead_of_old_fit(database, sample_data, add_score):
    downgraded = add_score("Data Analyst Revised", fit=9, scored=NOW - timedelta(hours=1))
    _score(database, downgraded, "second-model", "da", 6, NOW)
    result = select_daily(database, sample_data.parent / "config.yaml", set(), now=NOW)
    assert result.picks == ()


def test_experience_limit_rechecks_cached_scores_and_unsent_picks(database, sample_data, add_score):
    config = sample_data.parent / "config.yaml"
    sent = add_score("Data Analyst Sent")
    pending = add_score("Data Analyst Reserved")
    assert len(select_daily(database, config, set(), now=NOW).picks) == 2
    cached = add_score("Data Analyst Cached", fit=10)
    unknown = add_score("Data Analyst No Minimum")
    five = add_score("Data Analyst Five Years")
    with connect_db(database) as db:
        db.execute("UPDATE picks SET discord_message_id='12345' WHERE job_id=?", (sent,))
        db.execute("UPDATE jobs SET raw_text='Qualifications\n7+ years of experience.' WHERE id IN (?,?)", (sent, pending))
        db.execute("UPDATE job_scores SET years_required=8 WHERE job_id=?", (cached,))
        db.execute("UPDATE jobs SET raw_text='Requirements\n5+ years of experience.' WHERE id=?", (five,))
    waiting, receipts = read_daily_picks(database, config, now=NOW)
    assert [p.job_id for p in waiting.picks] == [sent] and receipts == {sent: "12345"}
    selected = select_daily(database, config, set(), now=NOW)
    assert [p.job_id for p in selected.picks] == [sent, unknown, five]
    assert read_daily_picks(database, config, now=NOW) == (selected, receipts)


@pytest.mark.parametrize("version", [2, 3, 4])
def test_upgrade_only_reopens_picks_from_today_with_an_old_score(database, sample_data, add_score, version):
    shown = add_score("Data Analyst Already Shown", fit=9)
    pending = add_score("Data Analyst Still Pending", fit=9)
    today = add_score("Data Analyst Picked Today", fit=8)
    config = sample_data.parent / "config.yaml"
    with connect_db(database) as connection:
        connection.execute("INSERT INTO picks (job_id, pick_date, track, rank, discord_message_id) VALUES (?, '2026-12-08', 'da', 1, '100')", (shown,))
        connection.execute("INSERT INTO picks (job_id, pick_date, track, rank) VALUES (?, '2026-12-09', 'da', 1)", (today,))
        connection.execute("INSERT INTO feedback (job_id, action) VALUES (?, 'later')", (shown,))
        connection.execute("UPDATE job_scores SET fit = 4, work_alignment = 3, score_revision = 0")
        if version >= 3:
            connection.execute("UPDATE job_scores SET score_revision = 1 WHERE job_id = ?", (today,))
        columns = "job_id, model, track, fit, work_alignment, years_required, work_mode, reason, evidence, flags, scored_at"
        if version >= 3:
            columns += ", score_revision"
        connection.execute(f"CREATE TABLE v_scores AS SELECT {columns} FROM job_scores")
        connection.execute("DROP TABLE job_scores")
        connection.execute("ALTER TABLE v_scores RENAME TO job_scores")
        if version == 4:
            connection.execute("CREATE UNIQUE INDEX old_model_key ON job_scores (job_id, model, score_revision)")
            connection.execute("UPDATE picks SET score_revision = 1 WHERE job_id = ?", (today,))
        else:
            connection.execute("CREATE UNIQUE INDEX old_model_key ON job_scores (job_id, model)")
            connection.execute("CREATE TABLE v_picks AS SELECT job_id, pick_date, track, rank, discord_message_id FROM picks")
            connection.execute("DROP TABLE picks")
            connection.execute("ALTER TABLE v_picks RENAME TO picks")
            connection.execute("CREATE UNIQUE INDEX old_rank_key ON picks (pick_date, rank)")
        connection.execute(f"PRAGMA user_version = {version}")

    assert main(["--data-dir", str(database.parent), "status"]) == 0
    selection = select_daily(database, config, set(), now=NOW)
    assert selection.date == "2026-12-09"
    assert selection.picks == ()
    queue = [job.id for job in read_stored_jobs(database, pick_date=selection.date) if not job.already_seen]
    assert queue == [pending, today]
    _score(database, pending, "fixture-model", "da", 8, NOW)
    picks = select_daily(database, config, set(), now=NOW).picks
    assert [pick.job_id for pick in picks] == [pending]
    with connect_db(database, read_only=True) as connection:
        assert connection.execute("SELECT discord_message_id FROM picks WHERE job_id = ?", (shown,)).fetchone() == ("100",)
        assert connection.execute("SELECT action FROM feedback WHERE job_id = ?", (shown,)).fetchone() == ("later",)
        assert connection.execute("SELECT fit, work_alignment FROM job_scores WHERE job_id = ?", (today,)).fetchone() == (4, 3)


def test_select_keeps_saved_track_after_another_model_score(database, sample_data, add_score):
    original = add_score("Data Analyst Saved", fit=9)
    config = sample_data.parent / "config.yaml"
    assert select_daily(database, config, set(), now=NOW).picks[0].job_id == original
    _score(database, original, "second-model", "ds", 8, NOW + timedelta(minutes=10))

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
    assert (pick["rank"], pick["work_alignment"], pick["fit"]) == (1, 7, 8)
    assert pick["effort"] == "low"
    assert pick["evidence"] == ["Design controlled experiments"]
    assert main(args) == 0
    assert "Work alignment 7/10 · Resume fit 8/10" in capsys.readouterr().out
    assert database_counts(database)["picks"] == 1
