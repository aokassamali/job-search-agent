import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
import sqlite3
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from jobagent import applications, discord_bot, outreach, tracking, review_web
from jobagent.cli import main
from jobagent.db import SCORE_REVISION, card_job, connect_db, initialize_db, save_job_score, save_jobs
from jobagent.discord_bot import DiscordSettings, JobAgentBot, deliver_daily
from jobagent.pipeline import contacts, reviews
from jobagent.pipeline.fetch import FetchResult
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.selection import save_delivery, select_daily
from jobagent.scheduler import Night, Pipeline, Result, read_stages
from jobagent.sources.boards import Board


NOW = datetime(2026, 12, 10, 3, tzinfo=UTC)  # Still December 9 in California.
SETTINGS = DiscordSettings("fixture-token", owner_id=101, channel_id=102)
DAY = NOW.astimezone(SETTINGS.zone).date()
BOT_ID = 103


class DailyChannel:
    id = SETTINGS.channel_id

    def __init__(self):
        self.posts = []
        self.now = NOW

    async def history(self, *, limit, after, oldest_first):
        assert limit is None and after.tzinfo and not oldest_first
        for message in reversed(self.posts):
            if message.created_at > after:
                yield message

    async def send(self, *, content, nonce, allowed_mentions):
        assert 0 < len(nonce) <= 25
        post = SimpleNamespace(id=1000 + len(self.posts), author=SimpleNamespace(id=BOT_ID),
                               content=content, created_at=self.now, nonce=nonce, mentions=allowed_mentions)
        self.posts.append(post)
        return post


@pytest.fixture
def morning(database, sample_data, monkeypatch):
    config = json.loads((sample_data.parent / "config.yaml").read_text())
    config["discovery_fallback"] = config["hiringcafe"] = config["himalayas"] = {"enabled": False}
    path = database.with_name("config.yaml")
    path.write_text(json.dumps(config))
    monkeypatch.setattr("jobagent.scheduler.fetch_sources", lambda db, boards: [FetchResult(b) for b in boards])
    channel = DailyChannel()

    def tick(now=NOW, *, offline=False):
        # A fresh pipeline each time. Only the database and remote messages survive.
        pipe = Pipeline(database, path, [Board("Fixture", "lever", "test")], sample_data / "master_resume.yaml")
        channel.now = now

        async def notify(stamp):
            if offline:
                raise OSError("Discord offline")
            return await deliver_daily(channel, database, SETTINGS, stamp, BOT_ID)

        return asyncio.run(pipe.tick(notify, clock=lambda: now))

    return tick, channel


@pytest.fixture
def add(database, postings):
    def opening(i=1, fit=8):
        line = f"Use SQL for product analysis in region {i}."
        job = replace(Job(**postings[0]), company=f"Private Company {i}", title=f"Data Analyst {i} @everyone",
                      posted_at=(NOW - timedelta(hours=1)).isoformat(), raw_text="Responsibilities\n" + line,
                      url=f"https://example.org/jobs/{i}", dedupe_key=str(i))
        assert save_jobs(database, [job]) == 1
        assert save_job_score(database, i, "fixture", {
            "track": "da", "fit": fit, "work_alignment": 8, "years_required": None, "work_mode": "remote",
            "reason": "Private reason", "evidence": [line], "flags": [],
            "assessment": {"distributions": {"fit": [0]*5 + [.6, .4, 0, 0, 0]}, "criteria_version": 6, "checks": [{"type": "duty", "support": "partial", "gap": "scope", "requirement": line}]},
        })
        with connect_db(database) as db:
            db.execute("UPDATE job_scores SET scored_at=? WHERE job_id=?", (NOW.isoformat(), i))
        return job
    return opening


def reminder(database, job):
    with connect_db(database) as db:
        link = outreach.suggest(db, job, f"https://www.linkedin.com/in/private-{job}", "peer", [], 1)
        db.execute("UPDATE contact_openings SET state='contacted',due=1 WHERE id=?", (link["id"],))


def test_one_plain_owner_notice_site_visible_no_repeats(database, morning, add):
    tick, channel = morning
    for i in range(1, 4):
        add(i)
    for i in (1, 2):
        reminder(database, i)
    database.with_suffix(".review-web.json").write_text(json.dumps({"port": 9898, "token": "K" * 43}))
    assert tick() and tick(NOW + timedelta(minutes=1))
    message, = channel.posts
    assert message.content == "<@101> 3 jobs are ready. 2 follow-ups due.\nhttp://127.0.0.1:9898/"
    assert message.mentions.to_dict() == {"parse": [], "users": [101]}
    assert not message.mentions.everyone and not message.mentions.roles and not message.mentions.replied_user
    stages = read_stages(database, DAY)
    assert all(stages[k].status == "succeeded" for k in ("post", "contacts", "notify"))
    assert stages["notify"].counts["message"] == str(message.id)
    with connect_db(database) as db:
        assert db.execute("SELECT delivered_at,discord_message_id FROM picks").fetchall() == [(NOW.isoformat(), None)] * 3
        db.execute("UPDATE contact_openings SET due=NULL")
    board = tracking.snapshot(database, NOW, SETTINGS.zone)
    assert len(board["jobs"]) == 3 and all(job["tier"] == "main" and job["method"] == "pick" for job in board["jobs"])
    assert board["stats"]["totals"]["Shown"] == 3
    assert tick(NOW + timedelta(days=1))
    assert len(channel.posts) == 2 and channel.posts[-1].content.startswith("No matches today.")
    assert message.nonce != channel.posts[-1].nonce
    with connect_db(database) as db:
        assert db.execute("SELECT DISTINCT pick_date FROM picks").fetchall() == [(str(DAY),)]


def test_manual_post_publishes_before_login_and_listens_for_existing_buttons(database, sample_data, add, monkeypatch):
    channel = DailyChannel()
    add()

    class FixedTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    async def login(bot, token):
        assert token == SETTINGS.token
        assert read_stages(database, DAY)["post"].status == "succeeded"
        bot._connection.user = SimpleNamespace(id=BOT_ID)
        await bot.setup_hook()

    async def connect(bot, *, reconnect):
        assert reconnect and bot.persistent_views and len(channel.posts) == 1

    monkeypatch.setattr(discord_bot, "datetime", FixedTime)
    monkeypatch.setattr(discord_bot, "load_discord_settings", lambda _: SETTINGS)
    monkeypatch.setattr(JobAgentBot, "login", login)
    monkeypatch.setattr(JobAgentBot, "text_channel", AsyncMock(return_value=channel))
    listener = AsyncMock(side_effect=connect)
    monkeypatch.setattr(JobAgentBot, "connect", lambda self, **kw: listener(self, **kw))
    args = ["--data-dir", str(database.parent), "post", "--config", str(sample_data.parent / "config.yaml")]
    assert main(args) == main([*args, "--once"]) == 0
    listener.assert_awaited_once()
    assert len(channel.posts) == 1


def test_overlapping_delivery_calls_share_one_receipt(database, sample_data, add):
    add()
    channel = DailyChannel()
    calls = []

    async def send(now):
        calls.append(now)
        return await deliver_daily(channel, database, SETTINGS, now, BOT_ID)

    async def run():
        nights = [Night(database, DAY, lambda: NOW) for _ in range(2)]
        return await asyncio.gather(*(night.morning(sample_data.parent / "config.yaml", SETTINGS.zone, send,
                                                    manual=i == 0) for i, night in enumerate(nights)))

    first, second = asyncio.run(run())
    assert first == second and first.counts == {"message": "1000"}
    assert calls == [NOW] and len(channel.posts) == 1


def test_crash_after_send_recovers_by_author_and_local_day(database, morning, add, monkeypatch):
    tick, channel = morning
    add()
    original = Night.save

    def crash(self, name, result):
        if name == "notify" and result.status == "succeeded":
            raise OSError("interrupted before receipt")
        return original(self, name, result)

    with monkeypatch.context() as patch:
        patch.setattr(Night, "save", crash)
        with pytest.raises(OSError, match="interrupted"):
            tick()
    post, = channel.posts
    assert post.content == f"<@101> 1 job is ready.\nhttp://127.0.0.1:{review_web.DEFAULT_PORT}/"
    del post.nonce
    channel.posts.append(SimpleNamespace(**{**vars(post), "id": 2000, "author": SimpleNamespace(id=99)}))
    reminder(database, 1)  # The current counts would produce different text.
    assert tick() and tick()
    assert len(channel.posts) == 2
    assert read_stages(database, DAY)["notify"].counts == {"message": str(post.id)}


def test_restart_recognizes_previous_release_plain_failure(database):
    channel = DailyChannel()
    previous = SimpleNamespace(id=104, author=SimpleNamespace(id=BOT_ID), created_at=NOW,
                               content="New jobs weren't scored last night because the model file is missing.")
    channel.posts.append(previous)
    assert asyncio.run(deliver_daily(channel, database, SETTINGS, NOW, BOT_ID)) == "104"
    assert channel.posts == [previous]


def test_discord_outage_retries_only_notice(database, add, morning, monkeypatch):
    tick, channel = morning
    add()
    assert not tick(offline=True)
    stages = read_stages(database, DAY)
    assert stages["post"].status == "succeeded" and stages["notify"].status == "failed"
    assert not channel.posts
    job, = tracking.snapshot(database, NOW, SETTINGS.zone)["jobs"]
    assert job["ref"] == "1" and job["tier"] == "main"
    monkeypatch.setattr("jobagent.scheduler.delivery_picks", lambda *a, **k: pytest.fail("reselected"))
    monkeypatch.setattr(contacts, "warm", lambda *a: pytest.fail("repeated contact lookup"))
    assert tick(NOW + timedelta(minutes=15))
    assert len(channel.posts) == 1 and "1 job is ready." in channel.posts[0].content
    assert read_stages(database, DAY)["post"] == stages["post"]


def test_empty_day_short_reason_no_mention(morning, add):
    tick, channel = morning
    add(fit=5)
    assert tick() and tick()
    post, = channel.posts
    assert post.content.startswith("No matches today.\nRecent unshown jobs · 1 cleared work but missed fit")
    assert post.mentions.to_dict() == {"parse": []} and "@" not in post.content


def test_follow_up_only_mentions_owner(database, morning, add):
    tick, channel = morning
    add(fit=5)
    reminder(database, 1)
    assert tick()
    post, = channel.posts
    assert post.content == "<@101> 1 follow-up due.\nhttp://127.0.0.1:8791/"
    assert post.mentions.to_dict() == {"parse": [], "users": [101]}


@pytest.mark.parametrize("case", ["stretch", "follow-up", "unverified"])
def test_failed_board_waits_only_when_nothing_can_go_out(database, morning, add, monkeypatch, case):
    tick, channel = morning
    add(fit=5 if case == "follow-up" else 6)
    if case == "follow-up":
        reminder(database, 1)
    if case == "unverified":
        from jobagent.pipeline import availability
        monkeypatch.setattr(availability, "probe", lambda url, *a: availability.Availability("unverified", "HTTP 403", url))
    def fetch(db, boards):
        return [FetchResult(Board("Healthy", "ashby", "good")), FetchResult(boards[0], error="HTTP 503")]
    monkeypatch.setattr("jobagent.scheduler.fetch_sources", fetch)
    seven = NOW.astimezone(SETTINGS.zone).replace(hour=7)
    assert not tick(seven - timedelta(hours=5)) and not channel.posts
    assert not tick(seven)
    stages = read_stages(database, DAY)
    assert "Fixture (HTTP 503)" in stages["health"].counts["summary"]
    if case == "unverified":
        assert not channel.posts and "post" not in stages
        return
    post, = channel.posts
    expected = "1 stretch is ready." if case == "stretch" else "1 follow-up due."
    assert post.content.startswith("<@101> " + expected)
    assert stages["post"].counts["stretches"] == (case == "stretch")
    assert not tick(NOW) and channel.posts == [post]


@pytest.mark.parametrize("fits, due, extra", [
    ([], False, ""),
    ([5], True, " 1 follow-up due."),
    ([8, 6], False, " 1 job and 1 stretch are ready."),
])
def test_scoring_failure_always_mentions_owner_once(database, morning, add, fits, due, extra):
    tick, channel = morning
    for i, fit in enumerate(fits, 1):
        add(i, fit=fit)
    if due:
        reminder(database, 1)
    reason = "the NVIDIA tool nvidia-smi was not found"
    Night(database, DAY, lambda: NOW).save("triage", Result("failed", {"startup_error": reason}))
    assert tick()
    post, = channel.posts
    assert post.content == (f"<@101> New jobs weren't scored last night because {reason}.{extra}\n"
                            f"http://127.0.0.1:{review_web.DEFAULT_PORT}/")
    assert post.mentions.to_dict() == {"parse": [], "users": [101]}
    assert not post.mentions.replied_user
    # Lose the receipt and Discord's nonce before restarting.
    del post.nonce
    with connect_db(database) as db:
        db.execute("DELETE FROM runs WHERE kind='notify'")
    assert tick() and channel.posts == [post]
    assert read_stages(database, DAY)["notify"].counts == {"message": str(post.id)}


@pytest.mark.parametrize("count", [1, 2])
def test_one_stretch_is_delivered_per_day(database, morning, add, count):
    tick, channel = morning
    for i in range(1, count + 1):
        add(i, fit=6)
    assert tick() and tick()
    post, = channel.posts
    assert post.content == "<@101> 1 stretch is ready.\nhttp://127.0.0.1:8791/"
    with connect_db(database) as db:
        assert db.execute("SELECT delivered_at,discord_message_id FROM stretch_picks").fetchall() == [
            (NOW.isoformat(), None)]
    assert tick(NOW + timedelta(days=1))
    assert channel.posts[-1].content.startswith("No matches today." if count == 1 else "<@101> 1 stretch")


def test_slow_contact_lookup_cannot_delay_send(database, add, morning, monkeypatch):
    tick, channel = morning
    add()
    started, sent, finished = Event(), Event(), Event()
    original = channel.send

    def slow(*args):
        with connect_db(database) as db:
            assert db.execute("SELECT delivered_at FROM picks").fetchone() == (NOW.isoformat(),)
        started.set()
        sent.wait(.4)
        finished.set()

    async def send(**kwargs):
        assert started.is_set() and not finished.is_set()
        sent.set()
        return await original(**kwargs)

    monkeypatch.setattr("jobagent.scheduler.CONTACT_WAIT", .04)
    monkeypatch.setattr(contacts, "warm", slow)
    monkeypatch.setattr(channel, "send", send)
    assert tick() and sent.is_set()
    assert "TimeoutError" in read_stages(database, DAY)["contacts"].error


def test_reserved_and_site_delivered_picks_are_excluded_from_blind_ratings(database, sample_data, add):
    config = sample_data.parent / "config.yaml"
    add()
    select_daily(database, config, set(), now=NOW)
    assert not reviews.batch(database, config, now=NOW)

    # These two are drawn before selection, but rated after reservation and delivery respectively.
    add(2)
    add(3)
    assert {item.job_id for item in reviews.batch(database, config, now=NOW)} == {2, 3}
    selection = select_daily(database, config, set(), now=NOW)
    with connect_db(database) as db:
        assert db.execute("SELECT delivered_at FROM picks WHERE job_id=2").fetchone() == (None,)
    assert reviews.next_example(database, config, now=NOW) is None
    assert not applications.rate_card(database, 2, 7, 6)
    assert "separately" in reviews.record(database, 2, 7, 6)

    save_delivery(database, selection, NOW)
    assert "separately" in reviews.record(database, 3, 7, 6)
    with connect_db(database) as db:
        assert db.execute("SELECT delivered_at,discord_message_id FROM picks WHERE job_id=3").fetchone() == (
            NOW.isoformat(), None)
        assert db.execute("SELECT job_id,independent FROM blind_reviews ORDER BY job_id").fetchall() == [(2, 0), (3, 0)]
    assert applications.rate_card(database, 3, 7, 6)


def legacy_database(database, postings, version):
    save_jobs(database, [Job(**job) for job in postings[:3]])
    applications.log_links(database, postings[0]["url"])
    with connect_db(database) as db:
        db.execute("ALTER TABLE picks DROP COLUMN delivered_at")
        db.execute("DROP TABLE stretch_picks")
        db.execute("""CREATE TABLE stretch_picks (
            job_id INTEGER PRIMARY KEY REFERENCES jobs(id), pick_date TEXT NOT NULL,
            rank INTEGER NOT NULL CHECK(rank BETWEEN 1 AND 3),
            discord_message_id TEXT NOT NULL UNIQUE, UNIQUE(pick_date,rank)) STRICT""")
        db.execute("INSERT INTO picks VALUES (1,?1,'da',1,'111',?2),(2,?1,'da',2,NULL,?2)", (str(DAY), SCORE_REVISION))
        db.execute("INSERT INTO stretch_picks VALUES (3,?,1,'333')", (str(DAY - timedelta(days=1)),))
        db.execute("INSERT INTO feedback(job_id,action,reason,discord_interaction_id) VALUES(3,'skip','pay','88')")
        db.execute("INSERT INTO contact_cache VALUES(1,100,200,'{}','profile',120)")
        if version == 24:
            for name in ("contact_coverage", "contact_feedback", "contact_events", "contact_openings",
                         "contact_people", "application_events"):
                db.execute("DROP TABLE " + name)
        else:
            link = outreach.suggest(db, 1, "profile", "peer", [], 100)
            db.execute("UPDATE contact_openings SET state='contacted' WHERE id=?", (link["id"],))
            db.execute("INSERT INTO contact_events(link,action,stamp,receipt) VALUES(?,'contacted',120,'abc')",
                       (link["id"],))
            db.execute("INSERT INTO application_events(ref,state,stamp,receipt) VALUES('1','interview',140,'def')")
        db.execute(f"PRAGMA user_version={version}")


@pytest.mark.parametrize("version", [24, 26])
def test_upgrade_keeps_delivery_and_owner_history(database, postings, version):
    legacy_database(database, postings, version)
    history = applications.history(database)
    initialize_db(database)
    initialize_db(database)
    assert applications.history(database) == history and len(history) == 1
    assert card_job(database, 111) == 1 and card_job(database, 333) == 3
    with connect_db(database) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (30,)
        assert db.execute("SELECT job_id,rank,delivered_at FROM picks ORDER BY rank").fetchall() == [
            (1, 1, str(DAY)), (2, 2, None)]
        assert db.execute("SELECT job_id,rank,delivered_at FROM stretch_picks").fetchall() == [
            (3, 1, str(DAY - timedelta(days=1)))]
        db.execute("INSERT INTO stretch_picks(job_id,pick_date,rank) VALUES(2,?,1)", (str(DAY),))
        assert db.execute("SELECT job_id,action,reason,discord_interaction_id FROM feedback ORDER BY id").fetchall() == [
            (1, "applied", None, None), (3, "skip", "pay", "88")]
        assert db.execute("SELECT * FROM contact_cache").fetchall() == [(1, 100, 200, "{}", "profile", 120)]
        assert db.execute("SELECT action,stamp FROM contact_events").fetchall() == [("contacted", 120)]
        if version == 26:
            assert db.execute("SELECT ref,state,stamp,receipt FROM application_events").fetchall() == [
                ("1", "interview", 140, "def")]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_failure_after_stretch_rebuild_rolls_back_everything(database, postings, monkeypatch):
    legacy_database(database, postings, 24)
    with connect_db(database) as db:
        before = list(db.iterdump())

    def fail(db):
        assert db.execute("SELECT delivered_at FROM stretch_picks").fetchone() == (str(DAY - timedelta(days=1)),)
        raise sqlite3.OperationalError("interrupted")

    monkeypatch.setattr(outreach, "upgrade", fail)
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        initialize_db(database)
    with connect_db(database) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (24,)
        assert list(db.iterdump()) == before


def test_notice_counts_three_picks_and_one_stretch_separately(morning, add):
    tick, channel = morning
    for i in range(1, 5):
        add(i, fit=6 if i == 4 else 7)
    assert tick()
    assert channel.posts[0].content.startswith("<@101> 3 jobs and 1 stretch are ready.")


def test_poster_email_finishes_and_saves_after_morning_notice(database, morning, add, monkeypatch):
    from jobagent import scheduler
    from jobagent.pipeline import availability
    from jobagent.providers.contacts import EMAIL

    assert scheduler.CONTACT_WAIT == 60
    monkeypatch.setattr(scheduler, "CONTACT_WAIT", .1)
    tick, channel = morning
    add()
    poster = dict(name="Mira Example", profile="https://www.linkedin.com/in/mira-example", role="")
    monkeypatch.setattr(availability, "probe", lambda url, *args:
                        availability.Availability("active", "test", url, poster=poster))
    started, sent = Event(), Event()
    original = channel.send

    def slow(self, kind, **kwargs):
        assert kind == EMAIL and kwargs == {"url": poster["profile"]}
        started.set()
        assert sent.wait(3)
        return {"verified": True, "workEmail": "mira@privatecompany1.example"}

    async def send(**kwargs):
        assert started.is_set()
        post = await original(**kwargs)
        sent.set()
        return post

    # The scheduler's clock and the contact worker's clock share this fictional morning.
    research = contacts.research
    monkeypatch.setattr(contacts, "research", lambda path, ids, zone: research(path, ids, zone, clock=lambda: NOW))
    monkeypatch.setattr(contacts.Directory, "read", slow)
    monkeypatch.setattr(channel, "send", send)
    assert tick() and sent.is_set()
    assert "TimeoutError" in read_stages(database, DAY)["contacts"].error
    with connect_db(database) as db:
        assert db.execute("SELECT json_extract(card,'$.email') FROM contact_openings").fetchone() == (
            "mira@privatecompany1.example",)
