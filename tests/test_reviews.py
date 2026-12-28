import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from jobagent.cli import main
from jobagent.db import SCORE_REVISION, SCHEMA_VERSION, connect_db, initialize_db, save_job_score
from jobagent.pipeline import reviews
from jobagent.pipeline.selection import select_daily
from jobagent.scheduler import Night, Result, Schedule, read_stages
from jobagent.service import _daily_reviews, _tick


NOW = datetime(2026, 12, 18, 16, 15, tzinfo=UTC)
DAY = NOW.date()


@pytest.fixture
def config(sample_data):
    return sample_data.parent / "config.yaml"


@pytest.fixture
def add(database):
    def create(i, *, company=None, title="Data Analyst", raw=None, fit=None, work=8, track="da",
               age=2, location="San Francisco, CA", url=None, now=NOW):
        with connect_db(database) as db:
            db.execute("""INSERT INTO jobs(id,source,title,company,raw_text,location,posted_at,url,dedupe_key)
                        VALUES (?,'lever',?,?,?,?,?,?,?)""",
                       (i, title, company or f"Employer {i}",
                        raw if raw is not None else f"Responsibilities\nAnalyze weekly product usage in region {i}.",
                        location, (now-timedelta(days=age)).isoformat(), url or f"https://example.org/{i}", str(i)))
        if fit is not None:
            save_job_score(database, i, "never-display-model", {
                "track": track, "fit": fit, "work_alignment": work, "work_mode": None, "years_required": None,
                "reason": "NEVER_DISPLAY_REASON", "evidence": ["NEVER_DISPLAY_EVIDENCE"], "flags": [],
                "assessment": {"criteria_version": 6},
            })
            with connect_db(database) as db:
                db.execute("UPDATE job_scores SET scored_at=? WHERE job_id=?", (now.isoformat(), i))
    return create


def test_daily_draw_is_randomized_by_day_stratified_persistent_and_concurrent(database, add, config):
    for i in range(1, 31):
        add(i, fit=[6, 7, 4, 8, None][i % 5])
    with ThreadPoolExecutor(max_workers=3) as pool:
        batches = list(pool.map(lambda _: reviews.batch(database, config, now=NOW), range(3)))
    today = batches[0]
    assert today == batches[1] == batches[2] and len(today) == 5
    assert [r.slot for r in today] == [1, 2, 3, 4, 5]
    assert "NEVER_DISPLAY" not in repr(today) and "agent_fit" not in repr(today)
    with connect_db(database, read_only=True) as db:
        fits = [r[0] for r in db.execute("SELECT agent_fit FROM blind_reviews")]
        assert sum(f in {6, 7} for f in fits) >= 2 and 4 in fits and None in fits
        assert db.execute("SELECT count(*) FROM picks").fetchone() == (0,)
    add(40, fit=7)
    assert today == reviews.batch(database, config, now=NOW + timedelta(hours=14))
    tomorrow = reviews.batch(database, config, now=NOW + timedelta(hours=16))
    assert len(tomorrow) == 5 and tomorrow[0].day == "2026-12-19"
    assert {r.job_id for r in today}.isdisjoint(r.job_id for r in tomorrow)


def test_unshown_eligible_examples_only_no_repeat_or_extra_search(database, add, config, monkeypatch):
    for i in range(1, 9):
        add(i, fit=7)
    with connect_db(database) as db:
        db.execute("INSERT INTO picks VALUES(1,?1,'da',1,'77',?2,?1)", (DAY.isoformat(), SCORE_REVISION))
        db.execute("INSERT INTO stretch_picks VALUES(2,?1,1,'78',?1)", (DAY.isoformat(),))
        db.execute("INSERT INTO feedback(job_id,action) VALUES(3,'skip'),(4,'applied'),(5,'later')")
        db.execute("INSERT INTO card_ratings VALUES(6,9,5,'yesterday',8,6)")
        db.execute("INSERT INTO job_availability SELECT id,url,'closed','closed',url,1,2,NULL FROM jobs WHERE id=7")
        db.execute("UPDATE jobs SET expires_at=1 WHERE id=8")
    add(9, age=32)
    add(10, location="Toronto, Canada")
    add(11, raw="Minimum requirements\n9+ years of experience in analytics required.")
    add(12, raw="")
    add(13, raw="Annual base salary range: $43,000–$60,000 USD")
    add(14, url="https://example.org/post/14?token=not_public")
    add(15, company="Employer 1, LLC")
    add(16, fit=1, work=2, track="other")
    add(17, company="Example", raw="Design optimization experiments.")
    add(18, company="Example Inc.", raw="A variant in another location.", location="Palo Alto, CA")
    add(19, raw="Analyze weekly product usage.")
    add(20, raw="ANALYZE weekly   product usage.")
    monkeypatch.setattr("jobagent.pipeline.availability.probe", lambda *a: pytest.fail("unexpected availability call"))
    result = reviews.batch(database, config, now=NOW)
    assert len(result) == 3
    assert {r.job_id for r in result} <= {16, 17, 18, 19, 20}
    assert not reviews.batch(database, config, now=NOW+timedelta(days=1))
    with connect_db(database) as db:
        assert db.execute("SELECT agent_work,agent_fit FROM blind_reviews WHERE job_id=16").fetchone() == (2, None)


def test_snapshot_and_export_preserve_source_and_keep_evaluation_separate(database, add, config, capsys):
    for i, split in enumerate(("train", "holdout"), 1):
        company = next(f"Firm {n}" for n in range(100) if reviews._split(f"Firm {n}") == split)
        assert reviews._split(company + ", Inc.") == split
        add(i, company=company, fit=6, work=7)
    original = reviews.batch(database, config, now=NOW)
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET raw_text='changed description',title='changed role'")
        db.execute("UPDATE job_scores SET work_alignment=1,fit=1")
    assert reviews.batch(database, config, now=NOW) == original
    for i in (1, 2):
        assert "Saved" in reviews.record(database, i, 9, 8, "Relevant experiments")
    assert "2/2" in reviews.record(database, 1, 8, 8, editing=reviews.answer(database, 1))
    args = ["--data-dir", str(database.parent), "reviews"]
    assert main(args) == 0
    status = capsys.readouterr().out
    assert "1 training · 1 held out" in status and "error 2.00/10 (n=1, training" in status
    assert "error 1.00/10 (n=1, training" in status
    assert "1 missed by agent" in status
    for i, split in enumerate(("train", "holdout"), 1):
        assert main([*args, "--export", split]) == 0
        raw = capsys.readouterr().out
        data = json.loads(raw)
        assert data["job_id"] == i and data["resume_fit"] == 8
        assert data["work_alignment"] == (8 if i == 1 else 9)
        assert f"region {i}" in data["raw_text"] and data["title"] == "Data Analyst"
        assert all(t not in raw for t in ("changed", "agent_", "NEVER_DISPLAY", "model", "https:", "evidence"))
    assert main(["--data-dir", str(database.parent), "ratings"]) == 0
    assert not capsys.readouterr().out


def test_review_pass_and_label_never_change_production_or_mark_applied(database, add, config):
    for i in range(1, 4):
        add(i, fit=8, title=f"Data Analyst {i}")
    reviews.batch(database, config, now=NOW)
    assert "practice only" in reviews.record(database, 1)
    assert "Already passed" in reviews.record(database, 1, 9, 8)
    assert "Saved" in reviews.record(database, 2, 3, 1)
    assert "unchanged" in reviews.record(database, 2)
    with connect_db(database) as db:
        assert db.execute("SELECT count(*) FROM feedback").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM card_ratings").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM job_scores WHERE fit=8").fetchone() == (3,)
        assert db.execute("SELECT count(*) FROM picks").fetchone() == (0,)
    assert len(select_daily(database, config, set(), now=NOW).picks) == 3
    assert "original blind" in reviews.record(database, 2, 10, 10, editing=reviews.answer(database, 2))
    assert "separately" in reviews.record(database, 3, 8, 7)
    rows = list(reviews.export(database, "train")) + list(reviews.export(database, "holdout"))
    assert len(rows) == 1 and rows[0]["work_alignment"] == 3
    assert "exposed 1" in "\n".join(reviews.summary(database))


def test_first_rating_wins_even_if_multiple_forms_submit_together(database, add, config):
    add(1)
    reviews.batch(database, config, now=NOW)
    def submit(n):
        return reviews.record(database, 1, n, 10-n, f"note {n}")

    with ThreadPoolExecutor(max_workers=4) as pool:
        replies = list(pool.map(submit, range(1, 5)))
    assert sum("Already rated" in reply for reply in replies) == 3
    winner, = [i for i, reply in enumerate(replies, 1) if reply.startswith("Saved")]
    answer = reviews.answer(database, 1)
    assert answer == (winner, 10-winner, f"note {winner}")
    assert "Saved" in reviews.record(database, 1, 9, 8, "correction", editing=answer)
    assert "changed" in reviews.record(database, 1, 3, 3, "stale", editing=answer)
    assert reviews.answer(database, 1) == (9, 8, "correction")


@pytest.mark.parametrize("w,f", [(0, 1), (True, 3), (10, 11), (4, None), (4.5, 9), ("5", 3)])
def test_invalid_scores_are_never_training_rows(database, add, config, w, f):
    add(1)
    reviews.batch(database, config, now=NOW)
    with pytest.raises(ValueError):
        reviews.record(database, 1, w, f)
    assert "Pending 1" in "\n".join(reviews.summary(database))


def test_terminal_practice_is_blind_resumable_and_uses_same_queue(database, add, config, monkeypatch, capsys):
    now = datetime.now(UTC)
    for i in range(1, 4):
        add(i, now=now, fit=6, raw=f"Analyze product metrics {i} \x1b[41m")
    args = ["--data-dir", str(database.parent), "reviews", "--practice", "--config", str(config)]
    answers = iter(["9 12", "10 7 Role has a scope gap", "q", "p", "6 6"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    assert main(args) == 0
    first = capsys.readouterr().out
    assert "whole numbers" in first and "1/3 reviewed" in first
    assert "NEVER_DISPLAY" not in first and "\x1b" not in first
    assert main(args) == 0
    report = capsys.readouterr().out
    assert "3/3 reviewed" in report and "passed 1" in report
    assert len(reviews.batch(database, config, now=now)) == 3
    with connect_db(database) as db:
        assert db.execute("SELECT note FROM blind_reviews WHERE slot=1").fetchone() == ("Role has a scope gap",)


def test_schema_19_upgrades_without_altering_production(database, add):
    add(1, fit=7)
    with connect_db(database) as db:
        db.executescript("DROP TABLE blind_reviews; PRAGMA user_version=19;")
        db.execute("INSERT INTO card_ratings VALUES(1,6,9,'then',5,8)")
    initialize_db(database)
    initialize_db(database)
    with connect_db(database) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
        assert db.execute("SELECT work,fit FROM card_ratings").fetchone() == (6,9)
        assert db.execute("SELECT count(*) FROM blind_reviews").fetchone() == (0,)


def test_scheduler_catches_up_after_existing_post_retries_separately_and_avoids_replay(database, config, add):
    add(1, fit=6)
    pipeline = SimpleNamespace(db=database, config=config, schedule=Schedule.load(config))
    send = AsyncMock(side_effect=[ValueError("DO_NOT_LOG"), 1])
    bot = AsyncMock(return_value=SimpleNamespace(send_reviews=send))
    def tick(t):
        return asyncio.run(_daily_reviews(pipeline, bot, clock=lambda: t))
    assert tick(NOW) is None
    Night(database, DAY, lambda: NOW).save("post", Result(counts={"sent": 0}))
    assert tick(NOW - timedelta(hours=2)) is None
    assert tick(NOW).status == "failed"
    assert "DO_NOT_LOG" not in read_stages(database, DAY)["reviews"].error
    assert "check review channel permissions" in "\n".join(reviews.summary(database))
    assert tick(NOW + timedelta(minutes=14)).status == "failed"
    assert tick(NOW + timedelta(minutes=15)).status == "succeeded"
    assert tick(NOW + timedelta(hours=2)).status == "succeeded"
    assert send.await_count == 2 and send.await_args_list[0] == send.await_args_list[1]
    assert read_stages(database, DAY)["post"].counts == {"sent": 0}
    assert tick(NOW + timedelta(days=1)) is None
    pipeline.tick = AsyncMock(return_value=True)
    assert asyncio.run(_tick(pipeline, bot, False, False))
    assert bot.await_count == 2


def test_no_candidates_no_discord_login(database, config):
    pipeline = SimpleNamespace(db=database, config=config, schedule=Schedule.load(config))
    Night(database, DAY, lambda: NOW).save("post", Result())
    bot = AsyncMock(side_effect=AssertionError("unneeded login"))
    result = asyncio.run(_daily_reviews(pipeline, bot, clock=lambda: NOW))
    assert result.status == "succeeded" and result.counts["examples"] == 0
    bot.assert_not_awaited()


def test_service_with_configured_reviews_restarts_without_reposting_or_scoring(
        database, config, add, monkeypatch):
    from jobagent import service
    from jobagent.discord_bot import DiscordSettings
    from jobagent.scheduler import Pipeline

    add(1, fit=7)
    pipeline = Pipeline(database, config, [], database.parent / "no-profile")
    stages = Night(database, DAY, lambda: NOW)
    stages.save("local", Result(counts={"shortlist_full": True}))
    stages.save("select", Result(counts={"picks": 1}))
    stages.save("post", Result(counts={"picks": 1, "sent": 1}))
    stages.save("reviews", Result("failed", error="previous failure"))

    class FixedTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return (NOW + timedelta(minutes=16)).astimezone(tz)

    original = pipeline.tick
    monkeypatch.setattr(pipeline, "tick", lambda deliver, report: original(deliver, report, clock=lambda: FixedTime.now(UTC)))
    monkeypatch.setattr(service, "datetime", FixedTime)
    events = []
    async def send(self, items):
        events.append(items)
        return len(items)
    login = AsyncMock()
    main_send = AsyncMock(side_effect=AssertionError("replayed recommendations"))
    monkeypatch.setattr(service.JobAgentBot, "login", login)
    monkeypatch.setattr(service.JobAgentBot, "send_daily", main_send)
    monkeypatch.setattr(service.JobAgentBot, "send_reviews", send)
    settings = DiscordSettings("fixture", 100, 101, review_channel_id=102)
    for _ in range(2):
        assert asyncio.run(service._run(pipeline, settings, True))
    assert len(events) == 1 and len(events[0]) == 1
    main_send.assert_not_awaited()
    login.assert_awaited_once()
    assert "succeeded · 1 example" in "\n".join(reviews.summary(database))


def test_v20_preserves_labels_messages_and_finishes_an_existing_set(database, add, config):
    for i in range(1, 13):
        add(i)
    first = reviews.batch(database, config, now=NOW)
    for i, item in enumerate(first):
        reviews.link(database, item.job_id, i + 100)
        if i < 4:
            reviews.record(database, item.job_id, 8, 6, "Incomplete ownership.")
    with connect_db(database) as db:
        sql = db.execute("SELECT sql FROM sqlite_schema WHERE name='blind_reviews'").fetchone()[0]
        db.execute("ALTER TABLE blind_reviews RENAME TO staging")
        db.execute(sql.replace("slot >= 1", "slot BETWEEN 1 AND 5"))
        db.execute("INSERT INTO blind_reviews SELECT * FROM staging")
        db.execute("DROP TABLE staging")
        db.execute("PRAGMA user_version=20")
        before = db.execute("SELECT * FROM blind_reviews ORDER BY slot").fetchall()
    initialize_db(database)
    initialize_db(database)
    with connect_db(database) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert db.execute("SELECT * FROM blind_reviews ORDER BY slot").fetchall() == before
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert len(reviews.batch(database, config, now=NOW)) == 5
    assert reviews.by_message(database, 100).done
    reviews.record(database, first[-1].job_id, 9, 7)
    with ThreadPoolExecutor(max_workers=3) as pool:
        draws = list(pool.map(lambda _: reviews.batch(database, config, now=NOW), range(3)))
    assert draws[0] == draws[1] == draws[2]
    assert [r.slot for r in draws[0] if not r.done] == [6, 7, 8, 9, 10]
    assert all(r.receipt for r in draws[0][:5])


def test_seven_day_pace_replaces_passes_and_exposed_then_returns_to_five(database, add, config):
    for i in range(1, 431):
        add(i)
    seen = set()
    for d in range(7):
        now = NOW + timedelta(days=d)
        # One pass and one exposed recommendation must leave two additional slots.
        for size in [5]*(12 if d < 6 else 8) + [2]:
            pending = [r for r in reviews.batch(database, config, now=now) if not r.done]
            assert len(pending) == size
            for r in pending:
                assert r.job_id not in seen
                seen.add(r.job_id)
                if r.slot == 1:
                    reviews.record(database, r.job_id)
                    continue
                if r.slot == 2:
                    with connect_db(database) as db:
                        db.execute("INSERT INTO card_ratings VALUES(?,9,7,'then',8,6)", (r.job_id,))
                reviews.record(database, r.job_id, 9, 7)
        assert all(r.done for r in reviews.batch(database, config, now=now))
        assert f"{min((d+1)*60,400)} total" in " ".join(reviews.summary(database))
    train, test = (list(reviews.export(database, name)) for name in ("train", "holdout"))
    assert len(train) + len(test) == 400
    assert not {r["company"] for r in train} & {r["company"] for r in test}
    assert "passed 7 · exposed 7" in " ".join(reviews.summary(database))
    now = NOW + timedelta(days=7)
    day_eight = reviews.batch(database, config, now=now)
    assert len(day_eight) == 5
    for r in day_eight:
        reviews.record(database, r.job_id, 8, 9)
    assert len(reviews.batch(database, config, now=now)) == 5
    with connect_db(database) as db:
        for table in ("picks", "feedback", "stretch_picks", "job_scores", "runs"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)


def test_terminal_can_go_beyond_discord_target_and_stop_at_partial_goal(
        database, add, config, monkeypatch, capsys):
    now = datetime.now(UTC)
    for i in range(1, 78):
        add(i, now=now)
    monkeypatch.setattr(reviews, "GOAL", 67)
    args = ["--data-dir", str(database.parent), "reviews", "--config", str(config)]
    answers = iter(["9 8"] * 62 + ["q"] + ["6 5"] * 5)
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    assert main([*args, "--practice"]) == 0
    assert "62 total" in capsys.readouterr().out
    assert not any(not r.done for r in reviews.batch(database, config, now=now))
    assert not reviews.refill_due(database, reviews.load_filter_policy(config).pick_date(now), {"examples": 60})
    assert main([*args, "--practice"]) == 0
    status = capsys.readouterr().out
    assert "67 total" in status and "Initial dataset goal reached" in status
    with connect_db(database) as db:
        assert db.execute("SELECT count(*) FROM blind_reviews").fetchone() == (67,)


def test_inventory_is_read_only_counts_pending_unseen_and_shortfall(database, add, config, capsys):
    now = datetime.now(UTC)
    for i in range(1, 10):
        add(i, now=now)
    add(10, company="Employer 1 LLC", now=now)
    add(11, age=33, now=now)
    add(12, location="Toronto, Canada", now=now)
    items = reviews.batch(database, config, now=now)
    reviews.record(database, items[0].job_id, 7, 9)
    reviews.record(database, items[1].job_id)
    assert main(["--data-dir", str(database.parent), "reviews", "--inventory", "--config", str(config)]) == 0
    report = capsys.readouterr().out
    assert "3 pending today · 4 unseen eligible descriptions · 392 more needed" in report
    with connect_db(database) as db:
        assert db.execute("SELECT count(*) FROM blind_reviews").fetchone() == (5,)


def test_service_resumes_completed_v20_day_and_sleeps_after_exhaustion(database, add, config, monkeypatch):
    for i in range(1, 7):
        add(i)
    first = reviews.batch(database, config, now=NOW)
    for item in first:
        reviews.link(database, item.job_id, item.job_id)
        reviews.record(database, item.job_id, 7, 8)
    night = Night(database, DAY, lambda: NOW)
    night.save("post", Result(counts={"sent": 1}))
    night.save("reviews", Result(counts={"examples": 5, "new_messages": 5}))
    pipeline = SimpleNamespace(db=database, config=config, schedule=Schedule.load(config))
    sent = []

    async def send(items):
        for item in items:
            if not item.receipt and not item.done:
                sent.append(item)
                reviews.link(database, item.job_id, item.job_id)
        return 1

    bot = AsyncMock(return_value=SimpleNamespace(send_reviews=send))
    def sync():
        return asyncio.run(_daily_reviews(pipeline, bot, clock=lambda: NOW))
    assert sync().counts["examples"] == 6
    assert sync().counts["examples"] == 6
    assert len(sent) == 1
    reviews.record(database, sent[0].job_id, 8, 7)
    assert sync().counts["idle_at"] == 6
    with monkeypatch.context() as m:
        m.setattr(reviews, "batch", lambda *a, **kw: pytest.fail("rescanned exhausted pool"))
        assert sync().counts["idle_at"] == 6
    add(7)
    assert sync().counts["examples"] == 7
    assert len(sent) == 2 and sent[-1].job_id == 7
    assert read_stages(database, DAY)["post"].counts == {"sent": 1}
