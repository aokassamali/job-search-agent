import asyncio
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
import json
import multiprocessing
import os
import signal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest

from jobagent.cli import main
from jobagent.db import connect_db, database_counts, save_discord_feedback, save_job_score, save_jobs
from jobagent.discord_bot import DiscordSettings, deliver_daily
from jobagent.pipeline.fetch import FetchResult
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.triage import TriageRun
from jobagent.scheduler import Pipeline, Schedule, read_stages, scheduler_lock
from jobagent.sources.boards import Board
from jobagent.sources.hiringcafe_mcp import HiringCafeFeed
from jobagent.sources.himalayas import HimalayasFeed


ZONE = ZoneInfo("America/Los_Angeles")
DAY = date(2026, 12, 10)
BOARDS = [Board("Example A", "lever", "a"), Board("Example B", "ashby", "b")]


def at(hour, minute=0, day=DAY):
    return datetime.combine(day, time(hour, minute), ZONE).astimezone(UTC)


@pytest.fixture
def pipeline(database, sample_data):
    config = json.loads((sample_data.parent / "config.yaml").read_text())
    config["discovery_fallback"] = {"enabled": False}
    config["hiringcafe"] = config["himalayas"] = {"enabled": False}
    path = database.with_name("config.yaml")
    path.write_text(json.dumps(config))
    return Pipeline(database, path, BOARDS, sample_data / "master_resume.yaml")


def tick(pipeline, when, deliver, report=None):
    return asyncio.run(pipeline.tick(deliver, report, clock=lambda: when))


def test_night_morning_catchup_and_no_duplicate_empty_digest(pipeline, monkeypatch, capsys):
    batches = []

    def fetch(db, boards):
        batches.append(boards)
        return [FetchResult(b) for b in boards]

    monkeypatch.setattr("jobagent.scheduler.fetch_sources", fetch)
    monkeypatch.setenv("JOBAGENT_MODEL_PATH", "/unused/fixture.gguf")
    monkeypatch.setattr("jobagent.providers.server.subprocess.Popen", lambda *a, **k: pytest.fail("empty queue started a model"))
    deliver, report = AsyncMock(return_value=0), AsyncMock(return_value="123")
    assert tick(pipeline, at(2), deliver, report)
    deliver.assert_not_called()
    assert "no qualifying picks" in report.await_args.args[1]
    assert tick(pipeline, at(6, 59), deliver, report)
    assert report.await_count == 1
    assert tick(pipeline, at(11), deliver, report)
    assert tick(pipeline, at(12), deliver, report)
    assert deliver.await_count == 1 and len(batches) == 1
    assert report.await_count == 2 and report.await_args.args[2] == "123"
    assert main(["--data-dir", str(pipeline.db.parent), "status"]) == 0
    assert "daily delivered" in capsys.readouterr().out
    # Several nights offline coalesce to the latest due night.
    assert tick(pipeline, at(9, day=DAY + timedelta(days=4)), deliver, report)
    assert len(batches) == 2 and deliver.await_count == 2
    assert not read_stages(pipeline.db, DAY + timedelta(days=3))
    assert "missed nightly start" in report.await_args.args[1]
    assert "3 earlier nightly start(s) missed" in report.await_args.args[1]


def test_pending_previous_digest_before_next_night_keeps_its_date(pipeline, monkeypatch):
    monkeypatch.setattr("jobagent.scheduler.fetch_sources", lambda db, boards: [FetchResult(b) for b in boards])
    deliver = AsyncMock(return_value=0)
    assert tick(pipeline, at(3), deliver)
    assert tick(pipeline, at(1, day=DAY + timedelta(days=1)), deliver)
    deliver.assert_not_awaited()
    assert "notify" not in read_stages(pipeline.db, DAY)
    assert read_stages(pipeline.db, DAY)["post"].status == "succeeded"


def test_reserved_positive_picks_survive_multiday_outage_without_missing_ranks(pipeline, postings, monkeypatch):
    day = datetime.now(ZONE).date()
    save_jobs(pipeline.db, [Job(**postings[0])])
    save_job_score(pipeline.db, 1, "fixture", {
        "track": "da", "work_mode": "remote", "years_required": None, "fit": 8, "work_alignment": 7,
        "reason": "Product analysis", "evidence": ["Analyze metrics"], "flags": [],
    })
    monkeypatch.setattr("jobagent.scheduler.fetch_sources", lambda db, boards: [FetchResult(b) for b in boards])
    deliver = AsyncMock(return_value=1)
    assert tick(pipeline, at(2, day=day), deliver)
    assert read_stages(pipeline.db, day)["select"].counts["picks"] == 1
    later = day + timedelta(days=3)
    assert tick(pipeline, at(8, day=later), deliver)
    assert tick(pipeline, at(9, day=later), deliver)
    assert [call.args[0].astimezone(ZONE).date() for call in deliver.await_args_list] == [later]
    assert "notify" not in read_stages(pipeline.db, day)
    with connect_db(pipeline.db) as db:
        assert db.execute("SELECT pick_date,delivered_at FROM picks").fetchall() == [(str(day), at(8, day=later).isoformat())]
    assert "daily delivered" in read_stages(pipeline.db, day)["health"].counts["summary"]
    assert not read_stages(pipeline.db, day + timedelta(days=1))


def test_failed_feed_retries_only_that_feed_and_prevents_false_empty(pipeline, monkeypatch):
    batches = []

    def fetch(db, boards):
        batches.append(boards)
        return [FetchResult(b, error="HTTP 503" if b == BOARDS[1] and len(batches) == 1 else None) for b in boards]

    monkeypatch.setattr("jobagent.scheduler.fetch_sources", fetch)
    deliver = AsyncMock(return_value=0)
    assert not tick(pipeline, at(9), deliver)
    assert not tick(pipeline, at(9, 1), deliver)
    deliver.assert_not_called()
    assert "Example B (HTTP 503)" in read_stages(pipeline.db, DAY)["health"].counts["summary"]
    assert tick(pipeline, at(9, 15), deliver)
    assert batches == [BOARDS, BOARDS[1:]]
    assert deliver.await_count == 1


def test_scheduled_cafe_tracks_retry_only_failed_work_and_keep_partial_insert_counts(database, sample_data, monkeypatch):
    pipeline = Pipeline(database, sample_data.parent / "config.yaml", BOARDS, sample_data / "master_resume.yaml")
    pipeline.local_first = False
    batches = []

    def fetch(db, feeds):
        batches.append([feed.key for feed in feeds])
        results = []
        for feed in feeds:
            if isinstance(feed, HiringCafeFeed):
                assert all(s.day == DAY for s in feed.searches)
                error = "missing full description" if len(batches) == 1 else None
                results.append(FetchResult(feed, fetched=2, inserted=1, malformed=int(bool(error)), error=error, searches=len(feed.searches), distinct_ids=2))
            else:
                results.append(FetchResult(feed))
        return results

    monkeypatch.setattr("jobagent.scheduler.fetch_sources", fetch)
    deliver = AsyncMock(return_value=0)
    assert not tick(pipeline, at(9), deliver)
    stages = read_stages(database, DAY)
    assert stages["fetch"].status == "partial" and "2 distinct IDs, 1 new job," in stages["health"].counts["summary"]
    deliver.assert_not_awaited()
    assert tick(pipeline, at(9, 15), deliver)
    assert batches == [[*(b.key for b in BOARDS), HiringCafeFeed.key, HimalayasFeed.key], [HiringCafeFeed.key]]
    assert "2 distinct IDs, 2 new jobs" in read_stages(database, DAY)["health"].counts["summary"]
    deliver.assert_awaited_once()


def test_partial_sources_can_score_saved_details_before_any_feed_completes(database, sample_data, monkeypatch):
    pipeline = Pipeline(database, sample_data.parent / "config.yaml", [], sample_data / "master_resume.yaml")
    pipeline.local_first = False
    monkeypatch.setattr("jobagent.scheduler.fetch_sources", lambda db, feeds: [
        FetchResult(s, fetched=2, inserted=1, error="one detail unavailable") for s in feeds
    ])
    deliver = AsyncMock(return_value=0)
    for minute in (0, 15):
        assert not tick(pipeline, at(9, minute), deliver)
    stages = read_stages(database, DAY)
    assert stages["fetch"].counts["ok"] == 0 and stages["triage"].counts["inserted"] == 2
    assert stages["triage"].status == "succeeded"
    deliver.assert_not_awaited()


def test_full_shortlist_is_reserved_after_partial_fetch_and_delivered_at_seven(pipeline, postings, monkeypatch):
    base = Job(**postings[0])
    day = datetime.now(ZONE).date()
    for i in range(3):
        assert save_jobs(pipeline.db, [replace(base, company=f"River {i}", title=f"Data Analyst {i}", url=f"https://example.test/{i}", dedupe_key=str(i))]) == 1
        assert save_job_score(pipeline.db, i+1, "fixture", dict(track="da", fit=8, work_alignment=7, reason="Fixture",
                              evidence=[], flags=[], years_required=None, work_mode="remote"))
    monkeypatch.setattr("jobagent.scheduler.fetch_sources", lambda db, boards: [
        FetchResult(b, error="incomplete" if b == BOARDS[1] else None) for b in boards])
    deliver = AsyncMock(return_value=3)
    assert not tick(pipeline, at(2, day=day), deliver)
    assert read_stages(pipeline.db, day)["select"].counts["picks"] == 3
    deliver.assert_not_awaited()
    tick(pipeline, at(7, day=day), deliver)
    tick(pipeline, at(8, day=day), deliver)
    deliver.assert_awaited_once()


def test_all_sources_down_or_model_down_are_not_an_empty_digest(pipeline, postings, monkeypatch):
    attempts = []
    save_jobs(pipeline.db, [Job(**p) for p in postings[:2]])

    def fetch(db, boards):
        attempts.append(boards)
        return [FetchResult(b, error="HTTP 503" if len(attempts) == 1 else None) for b in boards]

    queued = iter([OSError("model unavailable"), TriageRun(2, 1, ((2, "invalid"),), 5, 2), TriageRun(1, 1, (), 2, 0)])

    def triage(*args, **kwargs):
        result = next(queued)
        if isinstance(result, Exception):
            raise result
        save_job_score(pipeline.db, 1 if result.failed else 2, "fixture", {
            "track": "da", "work_mode": None, "years_required": None, "fit": 5, "work_alignment": 7,
            "reason": "Missing experience", "evidence": ["Analyze metrics"], "flags": [],
        })
        return result

    monkeypatch.setattr("jobagent.scheduler.fetch_sources", fetch)
    monkeypatch.setattr("jobagent.scheduler.triage_database", triage)
    deliver = AsyncMock(return_value=0)
    for minute in (0, 15, 30):
        assert not tick(pipeline, at(8, minute), deliver)
        deliver.assert_not_called()
    assert "2/5 model replies failed JSON validation" in read_stages(pipeline.db, DAY)["health"].counts["summary"]
    assert tick(pipeline, at(8, 45), deliver)
    assert deliver.await_count == 1
    triage = read_stages(pipeline.db, DAY)["triage"]
    assert (triage.counts["scored"], triage.counts["calls"], triage.counts["invalid"]) == (2, 7, 2)


def test_unavailable_discord_preserves_completed_night_and_retries_health_separately(pipeline, monkeypatch):
    monkeypatch.setattr("jobagent.scheduler.fetch_sources", lambda db, boards: [FetchResult(b) for b in boards])
    deliver = AsyncMock(side_effect=[OSError("offline"), 0])
    report = AsyncMock(side_effect=[OSError("no access"), "123"])
    assert not tick(pipeline, at(8), deliver, report)
    assert not tick(pipeline, at(8, 1), deliver, report)
    assert tick(pipeline, at(8, 15), deliver, report)
    stages = read_stages(pipeline.db, DAY)
    assert stages["triage"].started == at(8).isoformat()
    assert stages["board"].counts["message"] == "123"
    assert deliver.await_count == report.await_count == 2


def test_health_reports_notify_failure_until_retry_and_omits_contact_errors(pipeline, monkeypatch):
    monkeypatch.setattr("jobagent.scheduler.fetch_sources", lambda db, boards: [FetchResult(b) for b in boards])
    monkeypatch.setattr("jobagent.scheduler.contacts.warm", Mock(side_effect=TimeoutError()))
    notify = AsyncMock(side_effect=[OSError("daily channel unavailable"), "123"])
    report = AsyncMock(return_value="456")
    assert not tick(pipeline, at(8), notify, report)
    stages = read_stages(pipeline.db, DAY)
    assert stages["post"].status == "succeeded" and stages["contacts"].status == "partial"
    summary = report.await_args.args[1]
    assert "notify failed · daily channel unavailable" in summary
    assert "contacts" not in summary and stages["contacts"].error not in summary

    assert tick(pipeline, at(8, 15), notify, report)
    assert report.await_count == 2 and report.await_args.args[2] == "456"
    assert "notify failed" not in report.await_args.args[1]


def test_zero_feed_alert_needs_three_consecutive_successful_days(pipeline, monkeypatch):
    monkeypatch.setattr("jobagent.scheduler.fetch_sources", lambda db, boards: [FetchResult(b, i) for i, b in enumerate(boards)])
    deliver = AsyncMock(return_value=0)
    for delta in (0, 2, 3, 4):
        day = DAY + timedelta(days=delta)
        assert tick(pipeline, at(2, day=day), deliver)
        summary = read_stages(pipeline.db, day)["health"].counts["summary"]
        assert ("zero openings 3 days running at Example A" in summary) == (delta == 4)
        assert "Example B" not in summary


def test_spring_gap_and_fall_repeated_hour_use_one_cycle(pipeline, monkeypatch):
    monkeypatch.setattr("jobagent.scheduler.fetch_sources", lambda db, boards: [FetchResult(b) for b in boards])
    deliver = AsyncMock(return_value=0)
    spring = date(2026, 3, 8)
    assert pipeline.schedule.cycle(at(1, 59, spring)) == spring - timedelta(days=1)
    assert pipeline.schedule.cycle(at(3, day=spring)) == spring
    assert tick(pipeline, at(3, day=spring), deliver)
    assert "missed nightly" not in read_stages(pipeline.db, spring)["health"].counts["summary"]
    fall = date(2026, 11, 1)
    pipeline.schedule = Schedule(ZONE, time(1, 30), time(7))
    for hour, minute in ((8, 30), (9, 0), (9, 30)):
        now = datetime(2026, 11, 1, hour, minute, tzinfo=UTC)
        assert pipeline.schedule.cycle(now) == fall
        assert tick(pipeline, now, deliver)
    assert read_stages(pipeline.db, fall)["fetch"].started == "2026-11-01T08:30:00+00:00"
    deliver.assert_not_called()


def test_scheduler_lock_excludes_overlapping_service_and_one_shot(pipeline):
    with scheduler_lock(pipeline.db):
        with pytest.raises(ValueError, match="already running"), scheduler_lock(pipeline.db):
            pytest.fail("overlapping owners")
    with scheduler_lock(pipeline.db):
        pass


@pytest.mark.parametrize("kill_stage", ["triage", "post", "notify"])
def test_sigkill_and_restart_keep_scores_delivery_one_notice_and_feedback(
    pipeline, postings, monkeypatch, tmp_path, kill_stage,
):
    # The date follows the SQLite clock used to timestamp newly saved scores.
    day = datetime.now(ZONE).date()
    now = at(9, day=day)
    records = [replace(Job(**p), posted_at=day.isoformat()) for p in postings[:2]]
    fetch_log, remote = tmp_path / "fetch-log", tmp_path / "discord.json"
    remote.write_text("[]")
    monkeypatch.delenv("JOBAGENT_MODEL_PATH", raising=False)

    def fetch(db, boards):
        with fetch_log.open("a") as stream:
            stream.write("fetch\n")
        save_jobs(db, records)
        return [FetchResult(b, 1) for b in boards]

    def score(model, candidate, profile, rubrics, progress=None):
        return {"track": "da", "fit": 9, "work_alignment": 8, "work_mode": "remote", "years_required": None,
                "reason": "Product metrics", "evidence": ["Analyze metrics"], "flags": []}

    monkeypatch.setattr("jobagent.scheduler.fetch_sources", fetch)
    monkeypatch.setattr("jobagent.scheduler.nemotron.worker", lambda _: nullcontext(object()))
    monkeypatch.setattr("jobagent.pipeline.triage._score_job", score)

    class Channel:
        id = 102

        def message(self, number, data):
            return SimpleNamespace(id=100 + number, author=SimpleNamespace(id=103), content=data, created_at=now)

        async def history(self, *, limit, after, oldest_first):
            for number, data in reversed(list(enumerate(json.loads(remote.read_text())))):
                yield self.message(number, data)

        async def send(self, *, content, **kwargs):
            inbox = json.loads(remote.read_text())
            inbox.append(content)
            remote.write_text(json.dumps(inbox))
            return self.message(len(inbox) - 1, inbox[-1])

    def worker(crash):
        if crash and kill_stage == "triage":
            def save_and_kill(*args, **kwargs):
                save_job_score(*args, **kwargs)
                os.kill(os.getpid(), signal.SIGKILL)
            monkeypatch.setattr("jobagent.pipeline.triage.save_job_score", save_and_kill)
        if crash and kill_stage in ("post", "notify"):
            from jobagent.scheduler import Night
            save = Night.save

            def interrupt(self, name, result):
                if name == kill_stage and result.status == "succeeded":
                    os.kill(os.getpid(), signal.SIGKILL)
                return save(self, name, result)

            monkeypatch.setattr(Night, "save", interrupt)

        async def deliver(stamp):
            return await deliver_daily(Channel(), pipeline.db, DiscordSettings("fixture", 101, 102), stamp, 103)

        with scheduler_lock(pipeline.db):
            assert tick(pipeline, now, deliver)

    child = multiprocessing.get_context("fork").Process(target=worker, args=(True,))
    child.start()
    child.join(10)
    if child.is_alive():
        child.kill()
        child.join()
        pytest.fail("scheduled worker did not reach the crash checkpoint")
    assert child.exitcode == -signal.SIGKILL
    assert read_stages(pipeline.db, day)[kill_stage].status == "running"
    if kill_stage == "triage":
        assert database_counts(pipeline.db)["job_scores"] == 1
    worker(False)
    assert json.loads(remote.read_text()) == ["<@101> 2 jobs are ready.\nhttp://127.0.0.1:8791/"]
    assert save_discord_feedback(pipeline.db, job_id=1, interaction_id="456", action="later") == ("later", True)
    worker(False)
    assert save_discord_feedback(pipeline.db, job_id=1, interaction_id="456", action="later") == ("later", False)
    assert fetch_log.read_text().splitlines() == ["fetch"]
    counts = database_counts(pipeline.db)
    assert [counts[k] for k in ("jobs", "job_scores", "picks", "feedback")] == [2, 2, 2, 1]
    triaged = read_stages(pipeline.db, day)["triage"].counts
    assert (triaged["scored"], triaged["calls"]) == (2, 4)
    assert triaged["outcomes"] == {"saved": 2, "rechecked": 0, "work": 2, "both": 2}
    with connect_db(pipeline.db) as conn:
        assert conn.execute("SELECT rank, delivered_at FROM picks ORDER BY rank").fetchall() == [
            (1, now.isoformat()), (2, now.isoformat())]
    assert read_stages(pipeline.db, day)["notify"].counts == {"message": "100"}
