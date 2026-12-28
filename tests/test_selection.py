import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
import sys
from unittest.mock import AsyncMock

import pytest

from jobagent.cli import main
from jobagent.db import SCORE_REVISION, connect_db, database_counts, read_stored_jobs, save_job_score, save_jobs
from jobagent.pipeline import availability
from jobagent.pipeline.filters import load_filter_policy
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.selection import delivery_picks, read_daily_picks, save_delivery, select_daily
from jobagent.providers import shortlist
from jobagent.scheduler import Pipeline, read_stages


NOW = datetime(2026, 12, 10, 3, tzinfo=UTC)


def _enable_review(monkeypatch, review, *, fallback="local"):
    monkeypatch.setenv("JOBAGENT_SHORTLIST_PROVIDER", "codex_cli")
    monkeypatch.setenv("JOBAGENT_SHORTLIST_FALLBACK", fallback)
    monkeypatch.setattr(shortlist, "complete", review)


@pytest.fixture
def add_score(database, postings):
    posting = Job(**postings[0])
    serial = 0

    def add(
        name, *, track="da", fit=8, alignment=7, ats="greenhouse", company=None,
        posted="2026-12-06T00:00:00Z", scored=NOW, location="San Francisco, CA", match=None,
    ):
        nonlocal serial
        serial += 1
        job = replace(
            posting, title=name, raw_text="Responsibilities\nAnalyze activation funnels and product metrics.", url=f"https://example.com/jobs/{name.replace(' ', '-')}",
            dedupe_key=name, ats=ats, company=company or f"Example Works {serial}", posted_at=posted, location=location,
        )
        assert save_jobs(database, [job]) == 1
        with connect_db(database) as connection:
            job_id, = connection.execute("SELECT id FROM jobs WHERE dedupe_key = ?", (name,)).fetchone()
        _score(database, job_id, "fixture-model", track, fit, scored, alignment=alignment, match=match)
        return job_id

    return add


def _score(database, job_id, model, track, fit, date, *, alignment=7, match=None):
    assert save_job_score(database, job_id, model, {
        "fit": fit, "work_alignment": alignment, "track": track, "years_required": None, "work_mode": "hybrid",
        "reason": "The job involves product experimentation.", "evidence": ["Design controlled experiments"],
        "flags": [], "assessment": {} if match is None else {"match": match},
    })
    with connect_db(database) as connection:
        connection.execute(
            "UPDATE job_scores SET scored_at = ? WHERE job_id = ? AND model = ? AND score_revision = ?",
            (date.isoformat(), job_id, model, SCORE_REVISION),
        )


def test_reviewer_only_reorders_first_three_and_does_not_repeat_calls(database, sample_data, add_score, monkeypatch):
    config = sample_data.parent / "config.yaml"
    # The reviewer can reorder peers with identical publication times.
    ids = [add_score(f"Data Analyst Candidate {i}", posted=(NOW - timedelta(hours=1)).isoformat()) for i in range(4)]
    add_score("Data Analyst Below Fit", posted="2026-12-09", fit=6)
    add_score("Data Analyst Below Alignment", posted="2026-12-09", alignment=5)
    with connect_db(database) as conn:
        conn.execute("UPDATE jobs SET raw_text='Duties: Analyze product metrics using SQL. PRIVATE_SENTINEL' WHERE id=?", (ids[0],))
        conn.execute("UPDATE job_scores SET reason='Secret resume accomplishment' WHERE job_id=?", (ids[0],))
    requests = []

    def review(backend, prompt, schema):
        requests.append(backend)
        listed = json.loads(prompt.split("Finalists in local order\n")[1])
        assert [r["id"] for r in listed] == ids[:3]
        assert {"product metrics", "sql"} <= set(listed[0]["duties_mentioned"])
        assert not any(s in prompt for s in ("PRIVATE_SENTINEL", "Secret resume", "Candidate 0", "example.com"))
        return {"order": [ids[1], ids[2], ids[0]]}

    _enable_review(monkeypatch, review, fallback="claude_cli")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: select_daily(database, config, set(), now=NOW), range(2)))
    assert results[0] == results[1] and [p.job_id for p in results[0].picks] == [ids[1], ids[2], ids[0]]
    assert results[0].picks[-1].reason == "Secret resume accomplishment"
    assert read_daily_picks(database, config, now=NOW)[0] == results[0]
    assert results[0].ranking == "Finalists ranked by codex_cli."
    assert [p.job_id for p in select_daily(database, config, set(), now=NOW + timedelta(days=1)).picks] == [ids[3]]
    assert requests == ["codex_cli"]
    trace, = (database.parent / "traces").glob("*.jsonl")
    entry = json.loads(trace.read_text())
    assert entry["job_ids"] == ids[:3] and entry["output"]["order"] == [ids[1], ids[2], ids[0]]
    assert "Secret resume" not in trace.read_text() and "PRIVATE_SENTINEL" not in trace.read_text()


@pytest.mark.parametrize("secondary", [False, True])
def test_rate_limit_falls_back_to_chosen_provider_then_local(database, sample_data, add_score, monkeypatch, secondary):
    config = sample_data.parent / "config.yaml"
    ids = [add_score("Data Analyst One"), add_score("Data Analyst Two")]
    calls = []

    def review(backend, prompt, schema):
        calls.append(backend)
        if backend == "codex_cli":
            raise shortlist.ReviewFailure("rate limited")
        assert "Data Analyst One" in prompt and "Analyze activation funnels and product metrics." in prompt
        assert "The job involves product experimentation." not in prompt
        return {"order": ids[::-1]}

    _enable_review(monkeypatch, review, fallback="claude_cli" if secondary else "local")
    result = select_daily(database, config, set(), now=NOW)
    assert [p.job_id for p in result.picks] == (ids[::-1] if secondary else ids)
    assert "codex_cli rate limited" in result.ranking
    assert ("claude_cli" if secondary else "local ranking") in result.ranking
    select_daily(database, config, set(), now=NOW)
    assert calls == (["codex_cli", "claude_cli"] if secondary else ["codex_cli"])


def test_second_provider_uses_shared_real_day_allowance(database, sample_data, add_score, monkeypatch):
    config = json.loads((sample_data.parent / "config.yaml").read_text())
    config["providers"]["shortlist"]["daily_call_limit"] = 1
    path = database.parent / "config.yaml"
    path.write_text(json.dumps(config))
    calls = []

    def fail(backend, *args):
        calls.append(backend)
        raise shortlist.ReviewFailure("rate limited")

    _enable_review(monkeypatch, fail, fallback="claude_cli")
    for i, day in enumerate((NOW, NOW + timedelta(days=1))):
        ids = [add_score(f"Data Analyst Budget {i}-{n}") for n in range(2)]
        result = select_daily(database, path, set(), now=day)
        assert [p.job_id for p in result.picks] == ids
        assert "daily call limit reached" in result.ranking
    assert calls == ["codex_cli"]
    with connect_db(database) as db:
        assert db.execute("SELECT COUNT(call_day) FROM shortlist_reviews").fetchone() == (1,)


def test_both_providers_fail_and_existing_scores_still_deliver(database, sample_data, add_score, monkeypatch):
    config = sample_data.parent / "config.yaml"
    ids = [add_score("Data Analyst Both One"), add_score("Data Analyst Both Two")]

    def review(backend, prompt, schema):
        if backend == "codex_cli":
            raise shortlist.ReviewFailure("timed out")
        return {"order": [ids[0], ids[0]]}

    _enable_review(monkeypatch, review, fallback="claude_cli")
    result = select_daily(database, config, set(), now=NOW)
    assert [pick.job_id for pick in result.picks] == ids
    assert result.ranking == "Used local ranking (codex_cli timed out, claude_cli invalid response)."
    with connect_db(database) as conn:
        assert conn.execute("SELECT COUNT(call_day) FROM shortlist_reviews").fetchone() == (2,)


def test_feedback_during_review_invalidates_order_and_replaces_vacancy(database, sample_data, add_score, monkeypatch):
    config = sample_data.parent / "config.yaml"
    a, b, c, d = [add_score(f"Data Analyst Race {n}") for n in range(4)]

    def review(backend, prompt, schema):
        with connect_db(database) as conn:
            conn.execute("INSERT INTO feedback(job_id,action) VALUES(?,'skip')", (b,))
        return {"order": [c, b, a]}

    _enable_review(monkeypatch, review, fallback="claude_cli")
    result = select_daily(database, config, set(), now=NOW)
    assert [p.job_id for p in result.picks] == [a, c, d]
    assert "finalists changed" in result.ranking
    with connect_db(database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM shortlist_reviews").fetchone() == (1,)


def test_crash_after_reservation_never_spends_twice(database, sample_data, add_score, monkeypatch):
    config = sample_data.parent / "config.yaml"
    ids = [add_score("Data Analyst Crash One"), add_score("Data Analyst Crash Two")]
    calls = []

    def crash(backend, *args):
        calls.append(backend)
        raise KeyboardInterrupt()

    _enable_review(monkeypatch, crash)
    with pytest.raises(KeyboardInterrupt):
        select_daily(database, config, set(), now=NOW)
    result = select_daily(database, config, set(), now=NOW)
    assert "prior review interrupted" in result.ranking and calls == ["codex_cli"]
    assert [p.job_id for p in result.picks] == ids


def test_late_fill_keeps_existing_rank_and_never_reviews_a_singleton(database, sample_data, add_score, monkeypatch):
    config = sample_data.parent / "config.yaml"
    calls = []

    def reverse(backend, prompt, schema):
        ids = schema["properties"]["order"]["items"]["enum"]
        calls.append(ids)
        return {"order": ids[::-1]}

    _enable_review(monkeypatch, reverse)
    assert not select_daily(database, config, set(), now=NOW).picks
    first = add_score("Data Analyst First To Arrive")
    assert select_daily(database, config, set(), now=NOW).picks[0].job_id == first
    with connect_db(database) as conn:
        conn.execute("UPDATE picks SET delivered_at=? WHERE job_id=?", (NOW.isoformat(), first))
    second = add_score("Data Analyst Next")
    third = add_score("Data Analyst Last")
    result = select_daily(database, config, set(), now=NOW)
    assert calls == [[second, third]] and [p.job_id for p in result.picks] == [first, third, second]
    assert read_daily_picks(database, config, now=NOW)[1] == {first: NOW.isoformat()}


@pytest.mark.parametrize("limited", [True, False])
def test_scheduled_rank_reaches_delivery_and_health(database, sample_data, add_score, monkeypatch, limited):
    config = sample_data.parent / "config.yaml"
    ids = [add_score(f"Data Analyst Night {i}", posted=NOW.isoformat()) for i in range(3)]
    binary = database.parent / "codex"
    binary.write_text(f"""#!{sys.executable}
import sys
if sys.argv[1:] == ["login", "status"]:
    print("Logged in using ChatGPT", file=sys.stderr)
elif {limited}:
    print("HTTP 429 rate limit", file=sys.stderr)
    sys.exit(1)
else:
    print('{{"order": {ids[::-1]}}}')
""")
    binary.chmod(0o700)
    monkeypatch.delenv("JOBAGENT_SHORTLIST_PROVIDER")  # Exercise the shipped Codex-first configuration.
    monkeypatch.setenv("JOBAGENT_CODEX_BIN", str(binary))
    monkeypatch.setattr("jobagent.scheduler.fetch_sources", lambda db, feeds: [])
    pipeline = Pipeline(database, config, [], sample_data / "master_resume.yaml")
    deliveries = []

    async def deliver(as_of):
        saved, _ = read_daily_picks(database, config, now=as_of)
        deliveries.append([p.job_id for p in saved.picks])
        return len(saved.picks)

    report = AsyncMock(return_value="synthetic-message")
    for _ in range(2):
        assert asyncio.run(pipeline.tick(deliver, report, clock=lambda: NOW))
    assert deliveries == [ids if limited else ids[::-1]]
    stages = read_stages(database, pipeline.schedule.cycle(NOW))
    assert stages["fetch"].status == "succeeded" and "fallback" not in stages
    note = stages["select"].counts["ranking"]
    assert ("codex_cli rate limited" if limited else "ranked by codex_cli") in note
    assert note in report.await_args.args[1]
    with connect_db(database) as conn:
        assert conn.execute("SELECT COUNT(call_day) FROM shortlist_reviews").fetchone() == (1,)


def test_schema_eleven_upgrade_preserves_saved_rank_score_feedback_and_receipt(database, sample_data, add_score):
    from jobagent.db import initialize_db
    config = sample_data.parent / "config.yaml"
    one = add_score("Data Analyst Before Upgrade")
    select_daily(database, config, set(), now=NOW)
    with connect_db(database) as conn:
        conn.execute("UPDATE picks SET discord_message_id='321' WHERE job_id=?", (one,))
        conn.execute("INSERT INTO feedback(job_id,action) VALUES(?,'later')", (one,))
        conn.execute("DROP TABLE shortlist_reviews")
        conn.execute("PRAGMA user_version=11")
    initialize_db(database)
    saved, receipts = read_daily_picks(database, config, now=NOW)
    assert [p.job_id for p in saved.picks] == [one] and receipts == {one: saved.date}
    with connect_db(database) as conn:
        assert conn.execute("SELECT discord_message_id FROM picks WHERE job_id=?", (one,)).fetchone() == ("321",)
    assert saved.picks[0].fit == 8 and saved.ranking is None
    with connect_db(database) as conn:
        assert conn.execute("SELECT action FROM feedback WHERE job_id=?", (one,)).fetchone() == ("later",)
        assert conn.execute("SELECT COUNT(*) FROM shortlist_reviews").fetchone() == (0,)


def test_select_prioritizes_recency_then_breaks_ties_by_effort_and_target_without_track_quotas(database, sample_data, add_score):
    newest = add_score("Data Analyst Recent Workday", ats="workday", posted="2026-12-09T00:00:00Z", company="Other Target")
    add_score("Data Analyst Older Target", company="Target", posted="2026-12-05T00:00:00Z")
    unlisted = add_score("Data Analyst Unlisted")
    chosen = add_score("Data Analyst Tied Target", company="Target")

    result = select_daily(database, sample_data.parent / "config.yaml", {"Target", "Other Target"}, now=NOW)

    assert result.date == "2026-12-09"
    assert [pick.job_id for pick in result.picks] == [newest, chosen, unlisted]
    assert [pick.rank for pick in result.picks] == [1, 2, 3]
    assert {pick.track for pick in result.picks} == {"da"}
    assert database_counts(database)["picks"] == 3


def test_select_requires_both_score_floors_and_orders_by_average(database, sample_data, add_score):
    first = add_score("Data Scientist", track="ds", fit=9, alignment=7, ats="workday")
    second = add_score("Product Analyst", track="da", fit=8, alignment=8)
    third = add_score("Strategic Finance Associate", track="biz", fit=8, alignment=7)
    add_score("Poor Work Alignment", fit=9, alignment=5)
    add_score("Insufficient Resume Fit", fit=6, alignment=8)
    add_score("Outside Search Scope", track="other", fit=9, alignment=8)

    result = select_daily(database, sample_data.parent / "config.yaml", set(), now=NOW)

    assert [pick.job_id for pick in result.picks] == [first, second, third]
    assert (result.picks[2].work_alignment, result.picks[2].fit) == (7, 8)


@pytest.mark.parametrize("legacy", [False, True])
def test_underfilled_shortlist_counts_each_eligible_miss_once(database, sample_data, add_score, legacy):
    config = json.loads((sample_data.parent / "config.yaml").read_text())
    if legacy:
        config["selection"]["score_scale"] = 5
        config["selection"].update(minimum_work_alignment=3, minimum_resume_fit=4)
    local_config = database.parent / "config.yaml"
    local_config.write_text(json.dumps(config))
    chosen = add_score("Strategy Associate", fit=8, alignment=7)
    add_score("Senior Lead", fit=5, alignment=7)
    add_score("Near match", fit=7 if legacy else 6, alignment=9)
    add_score("Mostly reporting", fit=9, alignment=5)
    add_score("Weak on both", fit=6, alignment=4)
    add_score("Different track", track="other", fit=2, alignment=3)
    add_score("Outside the US", fit=6, alignment=4, location="London, UK")
    add_score("Expired score", fit=3, alignment=2, scored=NOW - timedelta(days=20))
    acted = add_score("Skipped earlier", fit=3, alignment=2)
    with connect_db(database) as connection:
        connection.execute("INSERT INTO feedback (job_id, action) VALUES (?, 'skip')", (acted,))

    for _ in range(2):
        result = select_daily(database, local_config, set(), now=NOW)
        assert [pick.job_id for pick in result.picks] == [chosen]
        counts = result.shortfall
        assert (counts.minimum_work_alignment, counts.minimum_resume_fit) == (7, 8 if legacy else 7)
        assert (counts.below_fit_only, counts.below_alignment_only, counts.below_both) == (2, 1, 1)
        assert counts.one_below_fit == 1


def test_delivery_explains_failed_links_separately_from_cutoffs(database, sample_data, add_score, monkeypatch):
    from jobagent.pipeline import availability
    from jobagent.pipeline.selection import delivery_picks

    add_score("Data Analyst Closed")
    add_score("Data Analyst Restricted")
    add_score("Data Analyst Near", fit=6, alignment=8)
    _record_review_gap(database)
    add_score("Data Analyst Below Work", fit=6, location="Dallas, TX", alignment=6)
    add_score("Data Analyst Wrong Track", track="other", fit=6)
    probed = []

    def probe(url, title, now):
        probed.append(title)
        return availability.Availability("closed" if "Closed" in title else "unverified", "fixture", url)

    monkeypatch.setattr(availability, "probe", probe)
    for _ in range(2):
        selection, linked = delivery_picks(database, sample_data.parent / "config.yaml", now=NOW, live_at=NOW)
        assert not selection.picks and not linked
        explanation = selection.shortfall.explain()
        assert "1 cleared work but missed fit (1 at 6/10, need 7/10)" not in explanation
        assert "1 missed both" in explanation and "1 closed · 1 unverified" in explanation
    assert sorted(probed) == ["Data Analyst Closed", "Data Analyst Near", "Data Analyst Restricted"]


def test_select_is_repeatable_and_remembers_prior_picks(database, sample_data, add_score):
    first = add_score("Data Analyst First", fit=8)
    config = sample_data.parent / "config.yaml"
    original = select_daily(database, config, set(), now=NOW)
    better = add_score("Data Analyst Better", fit=9)

    same_day = select_daily(database, config, set(), now=NOW + timedelta(hours=1))
    next_day = select_daily(database, config, set(), now=NOW + timedelta(days=1))

    assert original.picks[0].job_id == first
    assert same_day.picks[0].job_id == better
    assert same_day.picks[1] == replace(original.picks[0], rank=2)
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
    add_score("Data Scientist Toronto", fit=9, track="ds", location="Toronto, Canada")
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


def test_recheck_posting_without_changing_scores_or_deliveries(database, sample_data, add_score):
    cfg = sample_data.parent / "config.yaml"
    sent, pending = [add_score("Data Analyst " + name) for name in ("Cedar", "Maple")]
    initial = select_daily(database, cfg, set(), now=NOW)
    assert [p.job_id for p in initial.picks] == [sent, pending]
    degree, sponsored, held = [add_score("Data Analyst " + name) for name in ("Fir", "Pine", "Birch")]
    with connect_db(database) as db:
        db.execute("UPDATE picks SET delivered_at=? WHERE job_id=?", (NOW.isoformat(), sent))
        for job in (sent, pending, held):
            db.execute("UPDATE jobs SET raw_text='Clearance Required: Secret' WHERE id=?", (job,))
        for job, text, reason in [
            (degree, "A doctorate is required.", "Required doctorate or higher is undocumented."),
            (sponsored, "Secret clearance required, or ability to obtain one.", "Required security clearance is undocumented."),
        ]:
            db.execute("UPDATE jobs SET raw_text=? WHERE id=?", (text, job))
            block = dict(reason=reason, requirement=text)
            db.execute("UPDATE job_scores SET reason=?,assessment=? WHERE job_id=?",
                       (reason, json.dumps(dict(credential_block=block, match=.71)), job))
        before = db.execute("SELECT * FROM job_scores ORDER BY job_id").fetchall()
    for _ in range(2):
        result = select_daily(database, cfg, set(), now=NOW)
        assert {p.job_id for p in result.picks} == {sent, degree, sponsored}
        assert not any("undocumented" in p.reason for p in result.picks)
    with connect_db(database) as db:
        assert db.execute("SELECT * FROM job_scores ORDER BY job_id").fetchall() == before
        assert db.execute("SELECT rank, delivered_at FROM picks WHERE job_id=?", (sent,)).fetchone() == (1, NOW.isoformat())


def test_experience_limit_rechecks_cached_scores_and_unsent_picks(database, sample_data, add_score):
    config = sample_data.parent / "config.yaml"
    sent = add_score("Data Analyst Sent")
    pending = add_score("Data Analyst Reserved")
    assert len(select_daily(database, config, set(), now=NOW).picks) == 2
    cached = add_score("Data Analyst Cached", fit=10)
    unknown = add_score("Data Analyst No Minimum")
    five = add_score("Data Analyst Five Years")
    with connect_db(database) as db:
        db.execute("UPDATE picks SET delivered_at=? WHERE job_id=?", (NOW.isoformat(), sent))
        db.execute("UPDATE jobs SET raw_text='Qualifications\n7+ years of experience.' WHERE id IN (?,?)", (sent, pending))
        db.execute("UPDATE job_scores SET years_required=8 WHERE job_id=?", (cached,))
        db.execute("UPDATE jobs SET raw_text='Requirements\n5+ years of experience.' WHERE id=?", (five,))
    waiting, receipts = read_daily_picks(database, config, now=NOW)
    assert not waiting.picks and receipts == {sent: NOW.isoformat()}
    selected = select_daily(database, config, set(), now=NOW)
    assert [p.job_id for p in selected.picks] == [unknown, five]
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


def test_advisory_fit_challenge_shares_only_counts_and_preserves_daily_budget(
    database, sample_data, add_score, monkeypatch,
):
    config = sample_data.parent / "config.yaml"
    first, second = add_score("Data Analyst Alpha"), add_score("Data Analyst Beta")
    private = "private_marker"
    check = {"requirement": private, "type": "required", "support": "meets",
             "ids": [private], "retrieved": [private]}
    assessment = {"work_reason": private, "fit_reason": private, "checks": [check] * 4}
    with connect_db(database) as conn:
        conn.execute("UPDATE job_scores SET assessment=?, reason=? WHERE job_id=?",
                     (json.dumps(assessment), "Work: " + "duty " * 80 + " Fit: Local proof.", first))
    requests = []

    def review(backend, prompt, schema):
        requests.append(backend)
        assert private not in prompt and "Local proof" not in prompt
        assert schema["required"] == ["order", "verify"]
        assert schema["properties"]["verify"]["items"]["enum"] == [first]
        candidates = json.loads(prompt.split("Finalists in local order\n")[1])
        assert candidates[0]["evidence_counts"] == {
            "criteria": 4, "scope_confirmed": 4, "distinct_primary_facts": 1,
            "most_uses_of_one_primary_fact": 4, "criteria_with_retrieval_agreement": 4,
        }
        assert "evidence_counts" not in candidates[1]
        return {"order": [second, first], "verify": [first]}

    _enable_review(monkeypatch, review)
    result = select_daily(database, config, set(), now=NOW)
    assert [(p.job_id, p.fit, p.review_flag) for p in result.picks] == [(second, 8, False), (first, 8, True)]
    assert f"job {first}" in result.ranking
    assert "Fit: Local proof." in result.picks[1].reason and result.picks[1].review_flag
    reread = read_daily_picks(database, config, now=NOW)[0]
    repeated = select_daily(database, config, set(), now=NOW)
    assert reread.picks == repeated.picks == result.picks
    assert reread.ranking == repeated.ranking == result.ranking
    assert requests == ["codex_cli"]
    with connect_db(database) as conn:
        assert conn.execute("SELECT verify_ids FROM shortlist_reviews").fetchall() == [(json.dumps([first]),)]


def _record_review_gap(database):
    with connect_db(database) as db:
        db.execute("UPDATE job_scores SET assessment=? WHERE fit=6", (json.dumps({
            "distributions": {"fit": [0]*5 + [.6, .4, 0, 0, 0]}, "checks": [{"support": "partial", "gap": "scope", "type": "duty", "requirement": "Analyze activation funnels and product metrics."}],
        }),))


def test_reviewing_near_misses_only_probes_work_passes_until_one_verified(database, sample_data, add_score, monkeypatch):
    from jobagent.pipeline import availability
    from jobagent.pipeline.selection import verified_near_misses
    cfg = sample_data.parent / "config.yaml"
    keys = [add_score(f"Data Analyst {i}", fit=6, alignment=8, posted=f"2026-12-0{9-i}") for i in range(6)]
    add_score("Data Analyst low", fit=5, alignment=10)
    add_score("Data Analyst secondary", fit=6, alignment=7, location="Dallas, TX")
    add_score("Data Analyst elsewhere", fit=6, alignment=9, location="London, UK")
    add_score("Data Analyst stale", fit=6, posted="2026-07-01")
    acted = add_score("Data Analyst done", fit=6, alignment=9, posted="2026-12-09")
    _record_review_gap(database)
    with connect_db(database) as db:
        db.execute("INSERT INTO feedback(job_id,action) VALUES(?, 'skip')", (acted,))
        scores = db.execute("SELECT * FROM job_scores").fetchall()

    calls = []

    def probe(url, title, now):
        calls.append(title)
        status = ("unverified", "closed", "active")[len(calls) - 1]
        return availability.Availability(status, "fixture", "https://exampleworks.com/jobs/42")

    monkeypatch.setattr(availability, "probe", probe)
    assert select_daily(database, cfg, set(), now=NOW).picks == ()
    assert not calls
    blocked = []
    for _ in range(2):
        rows = verified_near_misses(database, cfg, now=NOW, blocked_links=blocked)
        assert [row["id"] for row in rows] == keys[2:3]
    assert calls == [f"Data Analyst {i}" for i in range(3)]
    assert blocked == [(keys[0], "unverified"), (keys[1], "closed")]
    with connect_db(database) as db:
        assert db.execute("SELECT * FROM job_scores").fetchall() == scores
        assert db.execute("SELECT * FROM picks").fetchall() == []
        assert db.execute("SELECT * FROM shortlist_reviews").fetchall() == []
        assert db.execute("SELECT job_id FROM feedback").fetchall() == [(acted,)]


def test_existing_qualified_job_or_saved_pick_allows_stretch_verification(database, sample_data, add_score, monkeypatch):
    from jobagent.pipeline import availability
    from jobagent.pipeline.selection import verified_near_misses
    cfg = sample_data.parent / "config.yaml"
    stretch = add_score("New Data Analyst", fit=6, alignment=8, posted="2026-12-09")
    chosen = add_score("Data Analyst", fit=8)
    calls = []
    _record_review_gap(database)

    def probe(url, title, now):
        calls.append(title)
        return availability.Availability("active", "fixture", url)
    monkeypatch.setattr(availability, "probe", probe)
    assert [r["id"] for r in verified_near_misses(database, cfg, now=NOW)] == [stretch]
    assert [p.job_id for p in select_daily(database, cfg, set(), now=NOW).picks] == [chosen]
    assert [r["id"] for r in verified_near_misses(database, cfg, now=NOW)] == [stretch]
    assert calls == ["New Data Analyst", "Data Analyst"]


def test_stretch_review_rechecks_feedback_after_network(database, sample_data, add_score, monkeypatch):
    from jobagent.pipeline import availability
    from jobagent.pipeline.selection import verified_near_misses
    cfg = sample_data.parent / "config.yaml"
    job = add_score("Data Analyst", fit=6, alignment=8)
    _record_review_gap(database)

    def probe(url, title, now):
        with connect_db(database) as db:
            db.execute("INSERT INTO feedback(job_id,action) VALUES(?,'applied')", (job,))
        return availability.Availability("active", "fixture", url)
    monkeypatch.setattr(availability, "probe", probe)
    assert verified_near_misses(database, cfg, now=NOW) == []


def test_stretches_apply_salary_experience_and_current_market_before_probing(database, sample_data, add_score, monkeypatch):
    from jobagent.pipeline import availability
    from jobagent.pipeline.selection import delivery_picks
    cfg = sample_data.parent / "config.yaml"
    below = add_score("Low pay Data Analyst", fit=6, alignment=8)
    senior = add_score("Experienced Data Analyst", fit=6, alignment=8)
    expired = add_score("Expired Data Analyst", fit=6, alignment=8)
    dallas = add_score("Dallas Data Analyst", fit=6, alignment=8, location="Dallas, TX")
    remote = add_score("Remote Data Analyst", fit=6, alignment=7, location="Remote - USA")
    _record_review_gap(database)
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET raw_text=raw_text || ? WHERE id=?", ("\nAnnual base pay range: $60,000–$70,000 USD", below))
        db.execute("UPDATE job_scores SET years_required=6 WHERE job_id=?", (senior,))
        db.execute("UPDATE jobs SET expires_at=? WHERE id=?", (NOW.timestamp(), expired))
    checked = []
    def probe(url, title, now):
        checked.append(title)
        return availability.Availability("active", "fixture", url)
    monkeypatch.setattr(availability, "probe", probe)
    selection, _ = delivery_picks(database, cfg, now=NOW, live_at=NOW)
    assert [p.job_id for p in selection.stretches] == [dallas]
    assert checked == ["Dallas Data Analyst"]


def test_stretches_can_be_disabled_and_never_post_for_historical_backfill(database, sample_data, add_score, monkeypatch):
    from jobagent.pipeline.selection import delivery_picks
    cfg = sample_data.parent / "config.yaml"
    add_score("Remote Data Analyst", fit=6, alignment=8)
    _record_review_gap(database)
    monkeypatch.setattr("jobagent.pipeline.availability.probe", lambda *a: pytest.fail("unwanted check"))
    assert not delivery_picks(database, cfg, now=NOW, live_at=NOW + timedelta(days=1))[0].stretches
    custom = database.parent / "config.yaml"
    conf = json.loads(cfg.read_text())
    conf["selection"]["stretch"]["max_daily"] = 0
    custom.write_text(json.dumps(conf))
    assert not delivery_picks(database, custom, now=NOW, live_at=NOW)[0].stretches


def test_review_cannot_promote_fallback_or_undated_above_fresh(database, sample_data, add_score, monkeypatch):
    ids = [add_score(f"Data Analyst {i}", posted=(NOW - timedelta(hours=h)).isoformat() if h else None)
           for i, h in enumerate((12, 66, 190, None, 721))]
    _enable_review(monkeypatch, lambda *args: {"order": ids[2::-1]})
    cfg = sample_data.parent / "config.yaml"
    result = select_daily(database, cfg, set(), now=NOW)
    assert [p.job_id for p in result.picks] == ids[:3]
    assert [p.outreach for p in result.picks] == [True, True, True]
    assert "≤24h" in result.picks[0].age_label and "over 7 days" in result.picks[-1].age_label
    tomorrow = select_daily(database, cfg, set(), now=NOW + timedelta(days=1))
    assert [p.job_id for p in tomorrow.picks] == [ids[3]]
    assert "unconfirmed" in tomorrow.picks[0].age_label and tomorrow.picks[0].outreach
    assert "application only" not in tomorrow.picks[0].age_label


@pytest.mark.parametrize("history", ["pick", "stretch", "skip", "applied", "linked"])
def test_same_opening_is_not_repeated_under_another_name(database, sample_data, add_score, history):
    cfg = sample_data.parent / "config.yaml"
    first = add_score("Data Analyst", company="River Orchard")
    add_score("DATA-analyst", company="Hills Staffing")
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET raw_text=raw_text || ' Forecast pear yields and optimize irrigation intervals.'")
        if history == "pick":
            db.execute("INSERT INTO picks(job_id,pick_date,rank,track,score_revision,delivered_at) VALUES(1,'2026-11-01',1,'da',5,'2026-11-01')")
        elif history == "stretch":
            db.execute("INSERT INTO stretch_picks VALUES(1,'2026-11-01',1,NULL,'2026-11-01')")
        elif history == "linked":
            db.execute("INSERT INTO application_links(link_key,url,job_id) SELECT 'fixture',url,id FROM jobs WHERE id=?", (first,))
        else:
            db.execute("INSERT INTO feedback(job_id,action) VALUES(?,?)", (first, history))
    assert not select_daily(database, cfg, set(), now=NOW).picks


def test_duplicate_prefers_direct_then_earlier_and_keeps_other_openings(database, sample_data, add_score):
    cfg = sample_data.parent / "config.yaml"
    board = add_score("Data Analyst", company="Staffing Outlet", posted="2026-12-04")
    later = add_score("Data--Analyst", posted="2026-12-08")
    earlier = add_score("DATA Analyst", posted="2026-12-06")
    different_city = add_score("DATA ANALYST", location="Dallas, TX")
    different_duties = add_score("Data analyst")
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET url='https://indeed.com/viewjob/1' WHERE id=?", (board,))
        db.execute("UPDATE jobs SET raw_text=raw_text||' Forecast pear yields and optimize irrigation intervals. "
                   "Analyze daily crop results with SQL. Improve the predictions for the next harvest.'")
        db.execute("UPDATE jobs SET raw_text=raw_text||' Apply today.' WHERE id=?", (later,))
        db.execute("UPDATE jobs SET raw_text='Responsibilities\nCalculate turbine efficiency and monitor wind speed.' WHERE id=?",
                   (different_duties,))
    result = select_daily(database, cfg, set(), now=NOW)
    assert {p.job_id for p in result.picks} == {earlier, different_city, different_duties}


@pytest.mark.parametrize("setting,value", [
    ("max_daily", 2), ("minimum_work_alignment", True), ("resume_fit", 7),
    ("minimum_fit_probability", 30), ("minimum_fit_probability", False), ("unknown", 1),
])
def test_stretch_configuration_validation(sample_data, tmp_path, setting, value):
    from jobagent.pipeline.selection import selection_rules
    cfg = json.loads((sample_data.parent / "config.yaml").read_text())
    cfg["selection"]["stretch"][setting] = value
    path = tmp_path / "bad-stretch.json"
    path.write_text(json.dumps(cfg))
    with pytest.raises(ValueError):
        selection_rules(path)


@pytest.mark.parametrize("seats", [0, 1, 2, 3])
def test_one_independent_stretch_with_probability_threshold(database, sample_data, add_score, seats):
    from jobagent import today
    from jobagent.pipeline.filters import load_filter_policy
    from jobagent.pipeline.selection import delivery_picks, save_delivery
    cfg = sample_data.parent / "config.yaml"
    for i in range(seats):
        add_score(f"Data Analyst {i}", fit=7, alignment=7, location="Dallas, TX")
    candidates = [
        (8, 6, .30, .25, "2026-12-09"),
        (9, 6, .29, .29, "2026-12-09"),
        (7, 6, .40, .40, "2026-12-09"),
        (8, 6, .40, .39, "2026-12-04"),
        (8, 6, .35, .24, "2026-12-09"),
        (8, 5, .40, .40, "2026-12-09"),
        (8, 6, .40, .40, "2026-12-09"),
    ]
    for i, (work, fit, prob, match, date) in enumerate(candidates):
        key = add_score(f"Data Analyst Stretch {i}", fit=fit, alignment=work, posted=date)
        assessment = {"match": match, "distributions": {"fit": [0]*5+[1-prob, prob, 0, 0, 0]}}
        with connect_db(database) as db:
            if i == 6:
                db.execute("UPDATE jobs SET raw_text='Active TS/SCI clearance' WHERE id=?", (key,))
            if i == 0:
                db.execute("UPDATE jobs SET raw_text='A doctorate is required.' WHERE id=?", (key,))
                assessment["credential_block"] = {"reason": "Required doctorate or higher is undocumented."}
            db.execute("UPDATE job_scores SET assessment=? WHERE job_id=?", (json.dumps(assessment), key))
    selection, _ = delivery_picks(database, cfg, now=NOW, live_at=NOW)
    assert len(selection.picks) == seats
    assert [p.job_id for p in selection.stretches] == [seats+4]
    with connect_db(database) as db:
        db.execute("INSERT INTO feedback(job_id,action) VALUES(?, 'skip')", (seats+4,))
    selection, _ = delivery_picks(database, cfg, now=NOW, live_at=NOW)
    assert [p.job_id for p in selection.stretches] == [seats+1]
    assert save_delivery(database, selection, NOW) == {"picks": seats, "stretches": 1}
    cards = today.respond(database, load_filter_policy(cfg), {"action": "list"}, now=NOW)["picks"]
    assert [c["id"] for c in cards if c["stretch"]] == [seats + 1]
    assert not delivery_picks(database, cfg, now=NOW, live_at=NOW)[0].stretches


@pytest.mark.parametrize("posted,source,match,allowed", [
    (71, "freehire", .75, True), (72, "freehire", .75, True), (73, "freehire", .99, False),
    (1, "freehire", .74, False), (1, "freehire", None, False),
    (None, "freehire", .96, False), (-1, "freehire", .96, False),
    ("2026-12-09", "freehire", .75, True), ("2026-12-09", "himalayas", .75, True),
    (1, "himalayas", .96, False),
])
def test_unconfirmed_freshness_and_odds(database, sample_data, add_score, monkeypatch, posted, source, match, allowed):
    if isinstance(posted, int):
        posted = (NOW - timedelta(hours=posted)).isoformat()
    add_score("Data Analyst", posted=posted, match=match)
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET source=?,first_seen_at=?", (source, NOW.isoformat()))
    monkeypatch.setattr(availability, "probe", lambda url, *a: availability.Availability("unverified", "HTTP 403", url))
    result = select_daily(database, sample_data.parent / "config.yaml", set(), now=NOW)
    assert bool(result.picks) is allowed
    assert result.shortfall.unverified == int(not allowed)


@pytest.mark.parametrize("reason", [
    "Himalayas posting changed", "Himalayas listing unconfirmed", "Ashby posting unconfirmed",
    "no unique employer application destination", "ATS record unconfirmed", "unexpected ATS response",
    "HTTP 404", "HTTP 410", "destination could not be verified", "unknown",
])
def test_unconfirmed_rejects_other_failures(database, sample_data, add_score, monkeypatch, reason):
    add_score("Data Analyst", posted=NOW.isoformat(), match=.95)
    monkeypatch.setattr(availability, "probe", lambda url, *a: availability.Availability("unverified", reason, url))
    assert not select_daily(database, sample_data.parent / "config.yaml", set(), now=NOW).picks


@pytest.mark.parametrize("options,allowed", [
    (None, False), ({}, True), ({"max_age_hours": 12}, False), ({"minimum_match": .9}, False),
])
def test_unconfirmed_settings(database, sample_data, add_score, monkeypatch, options, allowed):
    cfg = json.loads((sample_data.parent / "config.yaml").read_text())
    if options is None:
        del cfg["selection"]["unconfirmed"]
    else:
        cfg["selection"]["unconfirmed"] = options
    config = database.with_name("config.yaml")
    config.write_text(json.dumps(cfg))
    add_score("Data Analyst", posted=(NOW - timedelta(hours=15)).isoformat(), match=.8)
    monkeypatch.setattr(availability, "probe", lambda url, *a: availability.Availability("unverified", "HTTP 429", url))
    assert bool(select_daily(database, config, set(), now=NOW).picks) is allowed


@pytest.mark.parametrize("options", [True, {"max_age_hours": 0}, {"max_age_hours": True}, {"minimum_match": 75},
                                      {"minimum_match": False}, {"unknown": 1}])
def test_invalid_unconfirmed_settings(sample_data, tmp_path, options):
    cfg = json.loads((sample_data.parent / "config.yaml").read_text())
    cfg["selection"]["unconfirmed"] = options
    config = tmp_path / "config.yaml"
    config.write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match="selection.unconfirmed"):
        load_filter_policy(config)


def test_preview_and_ranking_keep_odds_but_prefer_confirmed_copy(database, sample_data, add_score, monkeypatch, capsys):
    now = datetime.now(UTC)
    cfg = sample_data.parent / "config.yaml"
    preferred = add_score("Data Analyst", posted=(now - timedelta(hours=4)).isoformat(), match=.99, scored=now)
    copy = add_score("DATA Analyst", posted=now.isoformat(), match=.8, company="Example Staffing", scored=now)
    strong = add_score("Data Analyst Fields", posted=now.isoformat(), match=.9, scored=now)
    older = add_score("Data Analyst Orchard", posted=(now - timedelta(hours=30)).isoformat(), match=.98, scored=now)
    calls = []

    def check(url, title, stamp):
        calls.append(title)
        if title == "DATA Analyst":
            return availability.Availability("active", "fixture", url)
        return availability.Availability("unverified", "HTTP 429", url)

    monkeypatch.setattr(availability, "probe", check)
    assert main(["--data-dir", str(database.parent), "verify-matches", "--config", str(cfg)]) == 0
    report = capsys.readouterr().out
    assert "3 jobs (2 unconfirmed)" in report and report.count("Opening unconfirmed") == 2
    assert "excluded" not in report and f"#{preferred} ·" not in report
    assert report.index(f"#{older} ·") < report.index(f"#{strong} ·") < report.index(f"#{copy} ·")
    assert [p.job_id for p in select_daily(database, cfg, set(), now=now).picks] == [older, strong, copy]
    assert len(calls) == 4


@pytest.mark.parametrize("status,reason,dest,keep", [
    ("unverified", "HTTP 403", "/details/42", True),
    ("active", "matching posting with application control", "/open/42", True),
    ("closed", "job destination HTTP 410", "/closed/42", False),
    ("unverified", "redirect or link to general careers page", "/careers", False),
    ("unverified", "HTTP 403", "/jobs", False),
    ("unverified", "access challenge", "/en-US/careers/jobs/", False),
])
def test_unconfirmed_morning_recheck_and_refill(database, sample_data, add_score, monkeypatch, status, reason, dest, keep):
    from jobagent import today

    cfg = sample_data.parent / "config.yaml"
    night = NOW.replace(hour=10)  # 02:00 Pacific
    morning = night + timedelta(hours=5)
    first = add_score("Data Analyst", posted=(night - timedelta(hours=71)).isoformat(), match=.95)
    others = [add_score(f"Data Analyst {i}", posted=(night - timedelta(hours=40)).isoformat(), match=.9-i*.05)
              for i in range(3)]
    calls = []

    def check(url, title, stamp):
        calls.append((title, stamp))
        if title != "Data Analyst":
            return availability.Availability("active", "fixture", url)
        if stamp == night.timestamp():
            return availability.Availability("unverified", "HTTP 429", "https://www.linkedin.com/jobs/view/42")
        return availability.Availability(status, reason, "https://careers.example" + dest)

    monkeypatch.setattr(availability, "probe", check)
    initial = select_daily(database, cfg, set(), now=night)
    assert [p.job_id for p in initial.picks] == [first, *others[:2]]
    assert read_daily_picks(database, cfg, now=night)[0].picks == initial.picks
    assert select_daily(database, cfg, set(), now=night + timedelta(minutes=59)).picks == initial.picks
    selected, _ = delivery_picks(database, cfg, now=night, live_at=morning)
    expected = [first, *others[:2]] if keep else others
    assert [p.job_id for p in selected.picks] == expected
    assert [stamp for title, stamp in calls if title == "Data Analyst"] == [night.timestamp(), morning.timestamp()]
    assert len(calls) == (6 if keep else 7)
    assert save_delivery(database, selected, morning) == {"picks": 3, "stretches": 0}
    policy = load_filter_policy(cfg)
    cards = today.respond(database, policy, dict(action="list"), now=morning)["picks"]
    assert [c["id"] for c in cards] == expected
    assert all(c["unconfirmed"] for c in cards)  # None of the board checks identifies the employer.
    later = morning + timedelta(days=5)
    saved, receipts = read_daily_picks(database, cfg, now=night, live_at=later)
    assert [p.job_id for p in saved.picks] == expected and set(receipts) == set(expected)
    earlier = today.respond(database, policy, dict(action="list"), now=later)["earlier"]
    assert [c["id"] for c in earlier] == expected


def test_first_block_at_delivery_uses_each_reservation_time(database, sample_data, add_score, monkeypatch):
    cfg = sample_data.parent / "config.yaml"
    night = NOW.replace(hour=10)
    posted = (night - timedelta(hours=71)).isoformat()
    early = add_score("Data Analyst", posted=posted, match=.8)
    assert [p.job_id for p in select_daily(database, cfg, set(), now=night).picks] == [early]
    late = add_score("Data Analyst Fields", posted=posted, match=.9)
    both = select_daily(database, cfg, set(), now=night + timedelta(hours=2))
    assert [p.job_id for p in both.picks] == [late, early]
    monkeypatch.setattr(availability, "probe", lambda url, *a: availability.Availability("unverified", "HTTP 403", url))
    selected, _ = delivery_picks(database, cfg, now=night, live_at=night + timedelta(hours=5))
    assert [p.job_id for p in selected.picks] == [early]


def test_unconfirmed_never_supplies_stretch_or_second_look(database, sample_data, add_score, monkeypatch):
    from jobagent.release import release_undecided

    cfg = sample_data.parent / "config.yaml"
    old = add_score("Data Analyst", posted=NOW.isoformat(), match=.95)
    stretch = add_score("Data Analyst Fields", posted=NOW.isoformat(), alignment=8, fit=6)
    _record_review_gap(database)
    with connect_db(database) as db:
        db.execute("UPDATE job_scores SET assessment=json_set(assessment,'$.match',0.9) WHERE job_id=?", (stretch,))
        db.execute("INSERT INTO picks VALUES(?,'2026-12-08','da',1,NULL,5,'2026-12-08')", (old,))
    assert release_undecided(database, yes=True) == 1
    monkeypatch.setattr(availability, "probe", lambda url, *a: availability.Availability("unverified", "HTTP 403", url))
    result, _ = delivery_picks(database, cfg, now=NOW, live_at=NOW)
    assert not result.picks and not result.stretches
    with connect_db(database) as db:
        db.execute("UPDATE job_availability SET status='active'")
    confirmed, _ = delivery_picks(database, cfg, now=NOW, live_at=NOW)
    assert [p.job_id for p in confirmed.picks] == [old]
    assert [p.job_id for p in confirmed.stretches] == [stretch]
    with connect_db(database) as db:
        db.execute("UPDATE job_availability SET status='unverified'")
    assert not select_daily(database, cfg, set(), now=NOW).picks


def test_title_rule_releases_pending_and_blocks_saved_scores_and_stretches(database, sample_data, add_score, monkeypatch):
    cfg = sample_data.parent / "config.yaml"
    old = json.loads(cfg.read_text())
    del old["selection"]["title_exclusions"]
    prior = database.parent / "prior.yaml"
    prior.write_text(json.dumps(old))
    pending = add_score("Corporate Development Associate", track="biz")
    assert select_daily(database, prior, set(), now=NOW).picks[0].job_id == pending
    add_score("Business Analyst, Investor Relations", company="Ash Kites")
    add_score("Finance Analyst, M&A", company="Blue Cairn", fit=6, alignment=8, track="biz")
    _record_review_gap(database)
    monkeypatch.setattr(availability, "cached_check", lambda *a: pytest.fail("probed excluded title"))
    selection, _ = delivery_picks(database, cfg, now=NOW, live_at=NOW)
    assert not selection.picks and not selection.stretches
    with connect_db(database) as db:
        assert not db.execute("SELECT * FROM picks").fetchall()
        assert db.execute("SELECT count(*) FROM job_scores").fetchone() == (3,)


def test_title_rule_keeps_delivery_application_archive_and_paste(database, sample_data, add_score):
    from jobagent import applications, today, tracking
    from jobagent.pipeline.audit import audit_picks

    cfg = sample_data.parent / "config.yaml"
    old = json.loads(cfg.read_text())
    del old["selection"]["title_exclusions"]
    prior = database.parent / "prior.yaml"
    prior.write_text(json.dumps(old))
    job = add_score("Corporate Development Associate", track="biz")
    save_delivery(database, select_daily(database, prior, set(), now=NOW), NOW)
    policy = load_filter_policy(cfg)
    assert read_daily_picks(database, cfg, now=NOW)[0].picks[0].job_id == job
    audit, = audit_picks(database, cfg, NOW.astimezone(policy.timezone).date(), None)
    assert audit["eligibility_on_pick_date"] == "eligible"
    assert today.respond(database, policy, dict(action="detail", id=job), now=NOW)["fit"] == 8
    today.respond(database, policy, dict(action="applied", id=job, receipt="a"*32), now=NOW)
    applied, = tracking.snapshot(database, NOW, policy.timezone)["jobs"]
    assert applied["state"] == "applied" and applied["method"] == "pick"
    tracking.respond(database, policy, dict(action="stage", ref=str(job), value="rejected",
                     receipt="b"*32, version=applied["version"]), now=NOW)
    pasted = add_score("Business Analyst M&A", company="Cloud Finch")
    with connect_db(database) as db:
        url, = db.execute("SELECT url FROM jobs WHERE id=?", (pasted,)).fetchone()
        applications.index_link(db, pasted, url)
    applications.log_links(database, url, now=NOW)
    jobs = {j["ref"]: j for j in tracking.snapshot(database, NOW, policy.timezone)["jobs"]}
    assert jobs[str(job)]["group"] == "archive"
    assert [event["state"] for event in jobs[str(job)]["history"]] == ["applied", "rejected"]
    assert jobs[str(pasted)]["method"] == "manual"
    assert len(applications.history(database)) == 2
