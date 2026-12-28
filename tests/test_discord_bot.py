import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from jobagent.db import card_job, connect_db, save_discord_feedback, save_job_score, save_jobs
from jobagent.discord_bot import DiscordSettings, JobAgentBot, PickActions, deliver_daily, deliver_health, load_discord_settings
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.selection import ScoreShortfall, read_daily_picks, save_delivery, select_daily
from jobagent.scheduler import Night, Result, discovery_summary, scoring_summary
from test_delivery import DailyChannel


NOW = datetime(2026, 12, 10, 3, tzinfo=UTC)
SETTINGS = DiscordSettings("fixture-token", owner_id=101, channel_id=102)
BOT_ID = 103


@pytest.fixture
def add_pick(database, postings, sample_data):
    config = sample_data.parent / "config.yaml"

    def add(track, *, key=None):
        key = key or track
        job = replace(
            Job(**postings[0]),
            company=f"Windmill {key}",
            title=f"Example Data Analyst {key} role @everyone",
            location="San Francisco, CA",
            url=f"https://example.com/{key}",
            dedupe_key=key,
        )
        assert save_jobs(database, [job]) == 1
        with connect_db(database) as connection:
            job_id, = connection.execute("SELECT id FROM jobs WHERE dedupe_key = ?", (key,)).fetchone()
        assert save_job_score(database, job_id, "fixture-model", {
            "track": track, "fit": 8, "work_alignment": 7, "years_required": None, "work_mode": "hybrid",
            "reason": "Experience in product experiments.",
            "evidence": ["Design controlled experiments", "Evaluate activation", "Work with product"],
            "flags": [],
        })
        select_daily(database, config, set(), now=NOW)
        return job_id

    return add


class FakeMessage:
    def __init__(self, message_id, embed, *, view=None, author=BOT_ID):
        self.id = message_id
        self.author = SimpleNamespace(id=author)
        self.embeds = [embed]
        self.view = view
        self.edits = 0

    @property
    def components(self):
        return [SimpleNamespace(children=self.view.children)] if self.view else []

    async def edit(self, *, embed, allowed_mentions, view=None):
        assert allowed_mentions.to_dict() == {"parse": []}
        self.embeds = [embed]
        if view is not None:
            self.view = view
        self.edits += 1


class FakeChannel:
    id = SETTINGS.channel_id

    def __init__(self):
        self.posts = []
        self.nonces = {}

    async def history(self, *, limit, after, oldest_first):
        assert limit is None and after.tzinfo is not None and not oldest_first
        for message in reversed(self.posts):
            yield message

    async def fetch_message(self, message_id):
        return next(message for message in self.posts if message.id == message_id)

    async def send(self, *, embed, nonce, allowed_mentions, view=None):
        assert len(nonce) <= 25
        assert allowed_mentions.to_dict() == {"parse": []}
        if nonce in self.nonces:
            return self.nonces[nonce]
        message = FakeMessage(1000 + len(self.posts), embed, view=view)
        self.nonces[nonce] = message
        self.posts.append(message)
        return message


class FakeInteraction:
    def __init__(self, interaction_id, message, *, user_id=SETTINGS.owner_id, channel_id=SETTINGS.channel_id):
        self.id = interaction_id
        self.message = message
        self.user = SimpleNamespace(id=user_id)
        self.channel_id = channel_id
        self.response = self
        self.reply = None
        self.view = None
        self.modal = None
        self.deferred = False

    async def send_message(self, content, *, ephemeral, view=None):
        assert ephemeral
        self.reply = content
        self.view = view

    async def send_modal(self, modal):
        self.modal = modal

    async def defer(self, *, ephemeral, thinking):
        assert ephemeral and thinking
        self.deferred = True

    async def edit_original_response(self, *, content=None, embed=None, view=None, allowed_mentions=None):
        assert self.deferred
        if embed is not None:
            assert allowed_mentions.to_dict() == {"parse": []}
            self.embed = embed
        self.view = view
        self.reply = content


def _legacy_card(database, job_id, *, stretch=False):
    table = "stretch_picks" if stretch else "picks"
    message_id = 1000 + job_id
    with connect_db(database) as db:
        assert db.execute(f"UPDATE {table} SET discord_message_id=?, delivered_at=pick_date WHERE job_id=?",
                          (str(message_id), job_id)).rowcount == 1
    return FakeMessage(message_id, None, view=PickActions(database, SETTINGS))


def _night(database):
    return Night(database, NOW.astimezone(SETTINGS.zone).date(), lambda: NOW)


async def _deliver(database, sample_data, channel):
    async def notify(now):
        return await deliver_daily(channel, database, SETTINGS, now, BOT_ID)
    return await _night(database).morning(sample_data.parent / "config.yaml", SETTINGS.zone, notify)


async def _click(view, label, interaction):
    if await view.interaction_check(interaction):
        button = next(item for item in view.children if item.label == label)
        await button.callback(interaction)


async def _choose(view, value, interaction):
    if await view.interaction_check(interaction):
        select = view.children[0]
        select._values = [value]
        await select.callback(interaction)


def _feedback(database):
    with connect_db(database, read_only=True) as connection:
        return connection.execute(
            "SELECT action, reason, note, discord_interaction_id FROM feedback ORDER BY id",
        ).fetchall()


def test_delivery_preserves_rank_and_evidence_locally_without_cards(database, sample_data, add_pick):
    channel = DailyChannel()
    first = add_pick("biz")
    second = add_pick("biz", key="second")
    for _ in range(2):
        assert asyncio.run(_deliver(database, sample_data, channel)).status == "succeeded"
    post, = channel.posts
    assert post.content == "<@101> 2 jobs are ready.\nhttp://127.0.0.1:8791/"
    saved, delivered = read_daily_picks(database, sample_data.parent / "config.yaml", now=NOW)
    assert delivered == {first: NOW.isoformat(), second: NOW.isoformat()}
    assert [(p.job_id, p.rank) for p in saved.picks] == [(first, 1), (second, 2)]
    pick = saved.picks[0]
    assert (pick.url, pick.track, pick.work_alignment, pick.fit) == ("https://example.com/biz", "biz", 7, 8)
    assert (pick.location, pick.work_mode, pick.effort) == ("Hybrid · San Francisco, CA", "hybrid", "low")
    assert pick.evidence == ("Design controlled experiments", "Evaluate activation", "Work with product")


def test_empty_day_posts_one_summary_on_reruns(database, sample_data):
    channel = DailyChannel()
    for _ in range(2):
        assert asyncio.run(_deliver(database, sample_data, channel)).status == "succeeded"
    notice, = channel.posts
    assert notice.content == "No matches today." and notice.mentions.to_dict() == {"parse": []}


def test_empty_digest_distinguishes_deferred_scores_and_keeps_one_message(database, sample_data):
    channel = DailyChannel()
    night = _night(database)
    night.save("local", Result(counts={"deferred_scores": {"1": "qualifications timeout"}}))
    night.save("fallback", Result(counts={"deferred_scores": {"2": "qualifications validation"}}))
    for _ in range(2):
        assert asyncio.run(_deliver(database, sample_data, channel)).status == "succeeded"
    notice, = channel.posts
    assert "No matches today." in notice.content and "2 postings" in notice.content
    assert "next nightly run" in notice.content


def test_empty_digest_separates_run_totals_from_unshown_pool_without_raw_errors(database, sample_data):
    channel = DailyChannel()
    night = _night(database)
    night.save("fallback", Result(counts={
        "providers": {"freehire": {"requests": 8, "imported": 3}, "headcount": {"error": "PRIVATE"}},
        "outcomes": {"saved": 3, "rechecked": 1, "work": 2, "both": 1},
        "deferred_scores": {"1": "PRIVATE"},
    }))
    night.save("fetch", Result(counts={"ok": 1, "sources": {"fixture": {"inserted": 5}}}))
    shortfall = ScoreShortfall(6, 8, 0, 12, 3, 8, 4, 0, 1)
    night.save("post", Result(counts={"picks": 0, "stretches": 0, "shortfall": shortfall.explain()}))
    for _ in range(2):
        assert asyncio.run(_deliver(database, sample_data, channel)).status == "succeeded"
    notice, = channel.posts
    message = notice.content
    assert "1/1 scheduled feeds, 5 added · FreeHire 8 requests, 3 added · Headcount unavailable" in discovery_summary(night.stages)
    assert "3 scores saved (1 rechecked) · 2 cleared work · 1 cleared both" in scoring_summary(night.stages)
    assert "Recent unshown jobs · 12 cleared work but missed fit (4 at 7/10, need 8/10)" in message
    assert "1 unverified" in message and "1 posting was deferred" in message and "PRIVATE" not in message


def test_upgrade_keeps_existing_cards_and_feedback_links(database, sample_data, add_pick):
    config = sample_data.parent / "config.yaml"
    retained, removed = add_pick("da"), add_pick("mle")

    async def run():
        original, superseded = _legacy_card(database, retained), _legacy_card(database, removed)
        with connect_db(database) as connection:
            connection.execute("UPDATE picks SET score_revision = 0")
            connection.execute("UPDATE job_scores SET score_revision = 0, fit = 4, work_alignment = 3")
        assert not save_job_score(database, retained, "fixture-model", {
            "track": "ds", "fit": 9, "work_alignment": 8, "years_required": None, "work_mode": "hybrid",
            "reason": "Designed product experiments.", "evidence": ["Design controlled experiments"], "flags": [],
        }, pick_date="2026-12-09")
        selected = select_daily(database, config, set(), now=NOW)
        assert [(p.job_id, p.rank, p.track, p.work_alignment, p.fit) for p in selected.picks] == []
        replacement = add_pick("biz")
        channel = DailyChannel()
        for item in (original, superseded):
            item.created_at, item.content = NOW, ""
            channel.posts.append(item)
        for _ in range(2):
            assert (await _deliver(database, sample_data, channel)).status == "succeeded"
        assert len(channel.posts) == 3 and original.edits == superseded.edits == 0
        saved, receipts = read_daily_picks(database, config, now=NOW)
        assert [(p.job_id, p.rank) for p in saved.picks] == [(replacement, 3)]
        assert receipts == {replacement: NOW.isoformat()}
        assert card_job(database, original.id) == retained

        click = FakeInteraction(210, superseded)
        await _click(superseded.view, "Later", click)
        assert click.reply == "Saved as Later."
        with connect_db(database, read_only=True) as connection:
            assert connection.execute("SELECT job_id, action FROM feedback").fetchall() == [(removed, "later")]

    asyncio.run(run())


def test_skip_button_menu_replay_records_one_feedback_row(database, sample_data, add_pick):
    job_id = add_pick("da")

    async def run():
        post = _legacy_card(database, job_id)
        reconnected = PickActions(database, SETTINGS)
        opened = FakeInteraction(201, post)
        await _click(reconnected, "Skip", opened)
        assert opened.reply == "Choose a skip reason."
        assert _feedback(database) == []
        menu_message = SimpleNamespace(id=9999)
        first = FakeInteraction(202, menu_message)
        await _choose(opened.view, "wrong_work", first)
        assert first.reply == "Saved as Skipped."
        for interaction_id in (202, 203):
            repeated = FakeInteraction(interaction_id, menu_message)
            await _choose(opened.view, "pay", repeated)
            assert repeated.reply == "Already recorded as Skipped."
        assert _feedback(database) == [("skip", "wrong_work", None, "202")]
        assert select_daily(database, sample_data.parent / "config.yaml", set(), now=NOW).picks == ()
        assert post.edits == 0 and card_job(database, post.id) == job_id

    asyncio.run(run())


def test_skip_other_checks_owner_and_saves_trimmed_note(database, sample_data, add_pick):
    job_id = add_pick("da")

    async def run():
        post = _legacy_card(database, job_id)
        opened = FakeInteraction(201, post)
        await _click(post.view, "Skip", opened)
        selected = FakeInteraction(202, None)
        await _choose(opened.view, "other", selected)
        modal = selected.modal
        assert modal is not None and _feedback(database) == []
        outsider = FakeInteraction(203, None, user_id=777)
        assert not await modal.interaction_check(outsider)
        assert _feedback(database) == []
        note = FakeInteraction(204, None)
        modal.note._value = "  Prefer deeper experiments.  "
        assert await modal.interaction_check(note)
        await modal.on_submit(note)
        assert note.reply == "Saved as Skipped."
        assert _feedback(database) == [("skip", "other", "Prefer deeper experiments.", "204")]

    asyncio.run(run())


def test_later_then_applied_and_reject_wrong_channel_or_message(database, sample_data, add_pick):
    job_id = add_pick("da")

    async def run():
        post = _legacy_card(database, job_id)
        for denied in (
            FakeInteraction(201, post, user_id=888),
            FakeInteraction(202, post, channel_id=888),
        ):
            await _click(post.view, "Applied", denied)
            assert "reserved" in denied.reply
        foreign = FakeInteraction(203, SimpleNamespace(id=888))
        await _click(post.view, "Later", foreign)
        assert "saved daily pick" in foreign.reply
        assert _feedback(database) == []

        for action, interaction_id, expected in (
            ("Later", 204, "Saved as Later."),
            ("Later", 205, "Already recorded as Later."),
            ("Applied", 206, "Saved as Applied."),
            ("Later", 207, "Already recorded as Applied."),
        ):
            interaction = FakeInteraction(interaction_id, post)
            await _click(post.view, action, interaction)
            assert interaction.reply == expected
        assert _feedback(database) == [("later", None, None, "204"), ("applied", None, None, "206")]

    asyncio.run(run())


def test_concurrent_feedback_only_writes_one_terminal_action(database, sample_data, add_pick):
    job_id = add_pick("da")
    asyncio.run(_deliver(database, sample_data, DailyChannel()))

    def skip(interaction_id):
        return save_discord_feedback(
            database, job_id=job_id, interaction_id=str(interaction_id),
            action="skip", reason="company",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(skip, (201, 202)))
    assert sorted(replies) == [("skip", False), ("skip", True)]
    assert len(_feedback(database)) == 1


def test_invalid_discord_id_and_token_redaction():
    environ = {
        "DISCORD_BOT_TOKEN": SETTINGS.token,
        "DISCORD_OWNER_ID": str(SETTINGS.owner_id),
        "DISCORD_DAILY_CHANNEL_ID": str(SETTINGS.channel_id),
    }
    assert load_discord_settings(environ) == SETTINGS
    assert SETTINGS.token not in repr(load_discord_settings(environ))
    with pytest.raises(ValueError, match="DISCORD_DAILY_CHANNEL_ID"):
        load_discord_settings({**environ, "DISCORD_DAILY_CHANNEL_ID": "#daily"})
    assert load_discord_settings({**environ, "DISCORD_BOARD_CHANNEL_ID": "104"}).board_channel_id == 104


def test_health_edits_the_same_report_after_an_outage_or_lost_message_link():
    async def run():
        channel = FakeChannel()
        stamp = NOW.date().isoformat()
        linked = await deliver_health(channel, stamp, "one board offline", None, BOT_ID)
        # Other traffic can push the original out of the most recent hundred.
        channel.posts.extend(FakeMessage(2000 + i, channel.posts[0].embeds[0], author=123) for i in range(110))
        recovered = await deliver_health(channel, stamp, "all boards checked", None, BOT_ID)
        assert recovered == linked and channel.posts[0].edits == 1
        assert await deliver_health(channel, stamp, "all boards checked", linked, BOT_ID) == linked
        assert len(channel.posts) == 111 and channel.posts[0].edits == 1

    asyncio.run(run())


def test_discord_login_serializes_buttons_and_deduplication_nonce(database, sample_data, add_pick, monkeypatch):
    job_id = add_pick("da")
    config = sample_data.parent / "config.yaml"
    author = {"id": str(BOT_ID), "username": "Fixture Bot", "discriminator": "0", "avatar": None, "bot": True}
    payloads = []

    async def run():
        bot = JobAgentBot(database, SETTINGS)
        monkeypatch.setattr(bot.http, "static_login", AsyncMock(return_value=author))
        monkeypatch.setattr(bot, "application_info", AsyncMock(return_value=SimpleNamespace(
            id=BOT_ID, flags=0, interactions_endpoint_url=None,
        )))
        monkeypatch.setattr(bot.http, "get_channel", AsyncMock(return_value={
            "id": str(SETTINGS.channel_id), "type": 0, "name": "daily", "guild_id": "104", "position": 0,
            "permission_overwrites": [],
        }))
        monkeypatch.setattr(bot.http, "logs_from", AsyncMock(return_value=[]))

        async def send(channel_id, *, params):
            assert channel_id == SETTINGS.channel_id
            payload = params.payload
            payloads.append(payload)
            return {
                "id": str(1000 + len(payloads)), "type": 0, "content": payload["content"], "author": author,
                "embeds": payload.get("embeds", []), "components": payload.get("components", []),
            }

        monkeypatch.setattr(bot.http, "send_message", send)
        async with bot:
            await bot.login(SETTINGS.token)
            assert bot.persistent_views and not bot.intents.message_content
            assert not payloads
            for _ in range(2):
                assert (await _night(database).morning(config, SETTINGS.zone, bot.send_daily)).status == "succeeded"
            notice, = payloads
            assert notice["enforce_nonce"] and notice["allowed_mentions"] == {"parse": [], "users": [101]}
            assert not notice.get("embeds") and not notice.get("components")
            assert notice["content"] == "<@101> 1 job is ready.\nhttp://127.0.0.1:8791/"
            view, = bot.persistent_views
            assert [b.custom_id for b in view.children if b.row == 0] == [
                "jobagent:applied", "jobagent:skip", "jobagent:later"]
            assert {b.custom_id for b in view.children if b.row == 1} == {
                "jobagent:log-links", "jobagent:history", "jobagent:rate", "jobagent:contact"}
            assert _night(database).stages["notify"].counts["message"] == "1001"
            assert read_daily_picks(database, config, now=NOW)[1] == {job_id: NOW.isoformat()}

    asyncio.run(run())


@pytest.fixture
def add_stretch(database, postings):
    def add(i, *, raw="Use SQL for product analysis.", line="Use SQL for product analysis.", gap="scope", fit=6):
        job = replace(Job(**postings[0]), company=f"Windmill {i}", title=f"Data Analyst {i}", posted_at=f"2026-12-0{9-i}",
                      raw_text="Responsibilities\n" + raw, url=f"https://example.org/j/{i}",
                      dedupe_key=f"stretch-{i}", location="San Francisco, CA")
        assert save_jobs(database, [job]) == 1
        with connect_db(database) as db:
            key, = db.execute("SELECT id FROM jobs WHERE dedupe_key=?", (job.dedupe_key,)).fetchone()
        assert save_job_score(database, key, "test", {
            "track": "da", "fit": fit, "work_alignment": 8, "years_required": None, "work_mode": "hybrid",
            "flags": [], "reason": "Private reason", "evidence": ["Private evidence"],
            "assessment": {"distributions": {"fit": [0]*5 + [.6, .4, 0, 0, 0]}, "criteria_version": 5, "checks": [
                {"type": "duty", "support": "partial", "gap": gap, "requirement": line, "resume_id": "private-id"}]},
        })
        with connect_db(database) as db:
            db.execute("UPDATE job_scores SET scored_at=? WHERE job_id=?", (NOW.isoformat(), key))
        return key
    return add


def test_stretches_separate_verified_limited_and_actionable(database, sample_data, add_stretch, monkeypatch):
    from datetime import timedelta
    from jobagent.db import read_stored_jobs
    from jobagent.pipeline import availability
    from jobagent.pipeline.selection import delivery_picks

    cfg = sample_data.parent / "config.yaml"
    channel = DailyChannel()
    ids = [add_stretch(i) for i in range(6)]
    checked = []
    def probe(url, title, now):
        checked.append(title)
        status = {"Data Analyst 0": "closed", "Data Analyst 1": "unverified"}.get(title, "active")
        return availability.Availability(status, "fixture", url)
    monkeypatch.setattr(availability, "probe", probe)
    first, linked = delivery_picks(database, cfg, now=NOW, live_at=NOW)
    assert not linked and not first.picks
    assert [p.job_id for p in first.stretches] == ids[2:3]
    assert checked == [f"Data Analyst {i}" for i in range(3)]
    assert first.stretches[0].reason == "Fit is one point below the cutoff."
    settings = json.loads(cfg.read_text())
    settings["selection"]["notes"] = "model"
    model_config = database.parent / "model-notes.yaml"
    model_config.write_text(json.dumps(settings))
    with_notes, _ = delivery_picks(database, model_config, now=NOW, live_at=NOW)
    model_pick, = with_notes.stretches
    assert model_pick.job_id == first.stretches[0].job_id
    assert "scope" in model_pick.reason and "Use SQL" in model_pick.reason and "private" not in model_pick.reason.lower()

    async def run():
        assert (await _deliver(database, sample_data, channel)).status == "succeeded"
        notice, = channel.posts
        assert "1 stretch" in notice.content and "private" not in notice.content.lower()
        for rank, pick in enumerate(first.stretches, 1):
            assert pick.rank == rank and pick.fit == 6 and not pick.outreach
        with connect_db(database) as db:
            assert db.execute("SELECT job_id FROM stretch_picks WHERE delivered_at IS NOT NULL ORDER BY rank").fetchall() == [
                (i,) for i in ids[2:3]]
        assert _feedback(database) == []
        msg = _legacy_card(database, ids[2], stretch=True)
        await _click(msg.view, "Applied", FakeInteraction(900, msg, user_id=777))
        assert _feedback(database) == []
        await _click(msg.view, "Applied", FakeInteraction(901, msg))
        assert _feedback(database)[0][0] == "applied"
        retry, saved = delivery_picks(database, cfg, now=NOW, live_at=NOW)
        assert not retry.stretches and not retry.picks and not saved
        assert (await _deliver(database, sample_data, channel)).status == "succeeded"
        assert len(channel.posts) == 1
        assert len(checked) == 3
        assert [j.id for j in read_stored_jobs(database, include_scored=True) if j.already_seen] == ids[2:3]
        with connect_db(database) as db:
            assert db.execute("SELECT * FROM picks").fetchall() == []
            assert db.execute("SELECT * FROM shortlist_reviews").fetchall() == []
            assert db.execute("SELECT DISTINCT fit FROM job_scores").fetchall() == [(6,)]
        tomorrow = NOW + timedelta(days=1)
        next_day, _ = delivery_picks(database, cfg, now=tomorrow, live_at=tomorrow)
        assert [p.job_id for p in next_day.stretches] == ids[3:4]
    asyncio.run(run())


def test_stretches_survive_missing_or_stale_gap_and_never_fill_main_vacancies(database, sample_data, add_stretch):
    from jobagent.pipeline.selection import delivery_picks
    cfg = sample_data.parent / "config.yaml"
    one = add_stretch(0, line="Untrusted private statement")
    old = "Our analysts own reporting and metrics. You build models."
    two = add_stretch(1, raw=old, line=old, gap="ownership")
    third = add_stretch(2)
    first, _ = delivery_picks(database, cfg, now=NOW, live_at=NOW)
    assert {p.job_id for p in first.stretches} == {one}
    assert all("Untrusted" not in p.reason for p in first.stretches)
    main = add_stretch(3, fit=8)
    second, _ = delivery_picks(database, cfg, now=NOW, live_at=NOW)
    assert [p.job_id for p in second.picks] == [main] and [p.job_id for p in second.stretches] == [one]


def test_stretch_receipts_survive_interruption_and_preserve_daily_limit(database, sample_data, add_stretch):
    from jobagent.pipeline.selection import delivery_picks
    cfg = sample_data.parent / "config.yaml"
    ids = [add_stretch(i) for i in range(4)]
    first, _ = delivery_picks(database, cfg, now=NOW, live_at=NOW)
    # Resume an earlier partial delivery with a legacy receipt for just rank one.
    save_delivery(database, replace(first, stretches=first.stretches[:1]), NOW)
    retry, _ = delivery_picks(database, cfg, now=NOW, live_at=NOW)
    assert [p.rank for p in retry.stretches] == []
    for _ in range(2):
        assert save_delivery(database, retry, NOW + timedelta(minutes=1))["stretches"] == 1
    with connect_db(database) as db:
        assert [r[0] for r in db.execute("SELECT job_id FROM stretch_picks ORDER BY rank")] == ids[:1]
        assert db.execute("SELECT delivered_at FROM stretch_picks WHERE rank=1").fetchone() == (NOW.isoformat(),)


def test_post_once_refreshes_local_jobs_without_a_second_notice_or_gateway(database, sample_data, add_stretch, monkeypatch):
    from jobagent import discord_bot
    from jobagent.cli import main

    cfg, channel = sample_data.parent / "config.yaml", DailyChannel()

    class FixedTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    async def send(self, now):
        return await deliver_daily(channel, self.db_path, self.settings, now, BOT_ID)

    monkeypatch.setattr(discord_bot, "datetime", FixedTime)
    monkeypatch.setattr(discord_bot, "load_discord_settings", lambda _: SETTINGS)
    login = AsyncMock()
    monkeypatch.setattr(JobAgentBot, "login", login)
    monkeypatch.setattr(JobAgentBot, "send_daily", send)
    monkeypatch.setattr(JobAgentBot, "connect", lambda *_: pytest.fail("second listener"))
    args = ["--data-dir", str(database.parent), "post", "--config", str(cfg), "--once"]
    assert main(args) == 0
    add_stretch(0)
    assert main(args) == main(args) == 0
    original, = channel.posts
    assert original.content == "No matches today."
    login.assert_awaited_once()
    assert _night(database).stages["post"].counts["stretches"] == 1


def test_tracker_forms_owner_history_and_separate_rating(database, sample_data, add_pick):
    from jobagent.applications import history

    async def run():
        summary = FakeMessage(999, None, view=PickActions(database, SETTINGS))
        assert summary.view.is_persistent()
        stranger = FakeInteraction(151, summary, user_id=32)
        await _click(summary.view, "Log links", stranger)
        assert stranger.modal is None
        click = FakeInteraction(152, summary)
        await _click(summary.view, "Log links", click)
        assert not await click.modal.interaction_check(FakeInteraction(153, summary, channel_id=93))
        click.modal.links._value = "\n".join(f"https://example.org/jobs/{i}" for i in range(7))
        submit = FakeInteraction(154, summary)
        assert await click.modal.interaction_check(submit)
        await click.modal.on_submit(submit)
        assert "7 new" in submit.reply and len(history(database)) == 7
        await click.modal.on_submit(submit)
        assert "7 already" in submit.reply
        await _click(summary.view, "History", submit)
        assert "1–5 of 7" in submit.reply and submit.view
        assert not await submit.view.interaction_check(stranger)
        submit.view.start = 5
        assert "6–7 of 7" in submit.view.page()
        card = _legacy_card(database, add_pick("biz"))
        score = FakeInteraction(155, card)
        await _click(card.view, "Rate", score)
        assert not await score.modal.interaction_check(stranger)
        score.modal.work._value, score.modal.fit._value = "8", "11"
        await score.modal.on_submit(score)
        assert "1 to 10" in score.reply
        score.modal.fit._value = "6"
        await score.modal.on_submit(score)
        assert "8/10" in score.reply and "6/10" in score.reply
        assert not _feedback(database)
        await _click(card.view, "Applied", FakeInteraction(156, card))
        assert len(history(database)) == 8
        assert _feedback(database) == [("applied", None, None, "156")]
        with connect_db(database) as db:
            saved = db.execute("SELECT work,fit,agent_work,agent_fit FROM card_ratings").fetchall()
            assert saved == [(8, 6, 7, 8)]

    asyncio.run(run())


def test_contact_on_old_and_fresh_main_picks_and_both_interactions_are_private(database, sample_data, add_pick, monkeypatch):
    from jobagent.pipeline import contacts

    fresh = add_pick("ds")
    old = add_pick("da")
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET posted_at=? WHERE id=?", (NOW.isoformat(), fresh))
        db.execute("UPDATE jobs SET posted_at='2026-12-01' WHERE id=?", (old,))
    async def run():
        first = _legacy_card(database, fresh)
        selection, _ = read_daily_picks(database, sample_data.parent / "config.yaml", now=NOW)
        new_pick, old_pick = selection.picks
        assert "≤24h" in new_pick.age_label and new_pick.outreach
        assert "over 7 days" in old_pick.age_label and old_pick.outreach
        accesses = []
        def request(path, ids, zone):
            accesses.append(ids)
            return [contacts.Contact("Possible team lead", "https://www.linkedin.com/in/fixture",
                                     "Fixture Person", "Manager", "work@example.com", "Discuss experiments.", "Monid")]
        monkeypatch.setattr(contacts, "research", request)
        monkeypatch.setattr(contacts, "mark_contacted", lambda *args: accesses.append(args[1]) or True)
        reconnection = PickActions(database, SETTINGS)
        for kwargs in ({"user_id": 303}, {"channel_id": 303}):
            await _click(reconnection, "Contact", FakeInteraction(10, first, **kwargs))
        assert not accesses
        private = FakeInteraction(11, first)
        await _click(reconnection, "Contact", private)
        assert private.deferred and "work@example.com" in private.reply
        assert not first.edits and "work@example.com" not in str(first.embeds)
        await _click(private.view, "Mark contacted", FakeInteraction(12, first, user_id=105))
        assert accesses == [[fresh]]
        record = FakeInteraction(13, first)
        await _click(private.view, "Mark contacted", record)
        assert "No message was sent" in record.reply and accesses[-1] == fresh
        assert not _feedback(database)
    asyncio.run(run())


def test_failed_contact_lookup_never_retries_delivery(database, sample_data, add_pick, monkeypatch):
    from jobagent.pipeline import contacts

    add_pick("ds")
    channel = DailyChannel()
    attempts = []

    def fail(*args):
        assert not channel.posts and _night(database).stages["post"].status == "succeeded"
        attempts.append(1)
        raise RuntimeError("provider failure")

    monkeypatch.setattr(contacts, "warm", fail)
    for _ in range(2):
        assert asyncio.run(_deliver(database, sample_data, channel)).status == "succeeded"
    assert len(channel.posts) == len(attempts) == 1
    assert _night(database).stages["contacts"].status == "partial"


@pytest.mark.parametrize("value,expected", [("", None), ("#reviews", None), ("102", None), ("104", None), ("105", 105)])
def test_review_channel_must_be_separate_and_misconfiguration_leaves_shortlist_enabled(value, expected):
    settings = load_discord_settings({
        "DISCORD_BOT_TOKEN": SETTINGS.token, "DISCORD_OWNER_ID": "101", "DISCORD_DAILY_CHANNEL_ID": "102",
        "DISCORD_BOARD_CHANNEL_ID": "104", "DISCORD_REVIEW_CHANNEL_ID": value,
    })
    assert settings.channel_id == 102 and settings.board_channel_id == 104
    assert settings.review_channel_id == expected


def test_blind_delivery_recovers_after_lost_receipt_and_persistent_owner_only_reviews(
        database, sample_data, postings, monkeypatch):
    from jobagent.discord_bot import ReviewActions, deliver_reviews
    from jobagent.pipeline import reviews

    config = sample_data.parent / "config.yaml"
    settings = replace(SETTINGS, review_channel_id=109)
    for i in range(5):
        job = replace(Job(**postings[0]), title=f"Data Analyst {i}", location="Seattle, WA",
                      url=f"https://example.org/post/{i}", posted_at=NOW.isoformat(), dedupe_key=f"role{i}",
                      raw_text="Responsibilities\n" + ("Analyze product growth. " * 200) + f"Final details {i}")
        save_jobs(database, [job])
        save_job_score(database, i+1, "secret-model", {
            "track": "da", "fit": 6, "work_alignment": 7, "work_mode": "onsite", "years_required": None,
            "reason": "Secret résumé reason", "evidence": ["Secret evidence"], "flags": [],
        })

    def items():
        return reviews.batch(database, config, now=NOW)

    async def run():
        channel = FakeChannel()
        with pytest.raises(ValueError, match="separate"):
            await deliver_reviews(channel, database, settings, items(), BOT_ID)
        channel.id = 109
        original = reviews.link
        def interrupt(*args):
            raise OSError("fixture failure after send")
        monkeypatch.setattr(reviews, "link", interrupt)
        with pytest.raises(OSError):
            await deliver_reviews(channel, database, settings, items(), BOT_ID)
        channel.nonces.clear()
        monkeypatch.setattr(reviews, "link", original)
        assert await deliver_reviews(channel, database, settings, items(), BOT_ID) == 4
        assert await deliver_reviews(channel, database, settings, items(), BOT_ID) == 0
        assert len(channel.posts) == 5
        assert all(m.view.is_persistent() for m in channel.posts)
        payload = str([m.embeds[0].to_dict() for m in channel.posts])
        assert "Practice" in payload and all(t not in payload for t in ("6/10", "7/10", "Secret", "secret-model"))
        message = channel.posts[0]
        view = ReviewActions(database, settings)
        assert [b.label for b in view.children] == [
            "Full posting", "Check live link", "Rate", "Resume", "Requirements", "Pending checks", "Keep going",
            "Can't judge"]
        impostor = FakeInteraction(200, message, user_id=700, channel_id=109)
        wrong = FakeInteraction(201, message)
        for denied in (impostor, wrong):
            await _click(view, "Rate", denied)
            assert not denied.modal and "owner" in denied.reply
        unknown = FakeInteraction(202, FakeMessage(1000099, message.embeds[0]), channel_id=109)
        await _click(view, "Rate", unknown)
        assert unknown.modal is None and "not linked" in unknown.reply
        read = FakeInteraction(203, message, channel_id=109)
        await _click(view, "Full posting", read)
        assert read.deferred and "Saved posting" in read.embed.footer.text
        pages = read.view
        assert len(pages.pages) > 1 and "Final details" in pages.pages[-1]
        assert not await pages.interaction_check(impostor)
        read.edit_message = AsyncMock()
        await _click(pages, "Next", read)
        assert pages.index == 1 and len(read.edit_message.await_args.kwargs["embed"].description) <= 4096
        await _click(pages, "Rate", read)
        assert read.modal.job_id == reviews.by_message(database, message.id).job_id

        owner = FakeInteraction(204, message, channel_id=109)
        await _click(view, "Rate", owner)
        modal = owner.modal
        assert not await modal.interaction_check(wrong)
        assert await modal.interaction_check(owner)
        modal.work._value, modal.fit._value = "12", "6"
        await modal.on_submit(owner)
        assert "whole numbers" in owner.reply
        assert message.edits == 0 and not message.view.rate.disabled
        modal.work._value, modal.note._value = "9", "Independent project only."
        await modal.on_submit(owner)
        assert "1/5 reviewed" in owner.reply
        assert message.edits == 1 and message.view.rate.disabled and message.view.rate.label == "Rated"
        assert message.view.is_persistent() and not message.view.requirements.disabled
        assert "Rated" in message.embeds[0].description
        assert all(t not in str(message.embeds[0].to_dict()) for t in ("9/10", "6/10", "Independent project"))
        assert not channel.posts[1].view.rate.disabled
        stale = FakeInteraction(206, message, channel_id=109)
        await _click(view, "Rate", stale)
        assert stale.modal is None and "Already rated" in stale.reply
        await _click(pages, "Rate", stale)
        assert stale.modal is None and "Already reviewed" in stale.reply
        read.modal.work._value, read.modal.fit._value = "4", "4"
        await read.modal.on_submit(stale)
        assert "unchanged" in stale.reply and message.edits == 1
        passed = FakeInteraction(205, channel.posts[-1], channel_id=109)
        await _click(view, "Can't judge", passed)
        assert "2/5 reviewed" in passed.reply
        assert passed.message.view.rate.disabled and passed.message.view.rate.label == "Passed"
        assert passed.message.view.requirements.disabled and not passed.message.view.pending_checks.disabled
        assert "Can't judge" not in {b.label for b in passed.message.view.children}
        assert not _feedback(database)
        assert card_job(database, message.id) is None
        assert not save_discord_feedback(database, job_id=modal.job_id, interaction_id="208", action="skip")
        exported = [*reviews.export(database, "train"), *reviews.export(database, "holdout")]
        assert len(exported) == 1 and exported[0]["note"] == "Independent project only."
        assert (exported[0]["work_alignment"], exported[0]["resume_fit"]) == (9, 6)

        # Corrections require an explicit action inside a newly opened owner-only posting.
        opened = FakeInteraction(207, message, channel_id=109)
        await _click(message.view, "Full posting", opened)
        private = opened.view
        await _click(private, "Edit rating", opened)
        edit = opened.modal
        assert (edit.work.default, edit.fit.default, edit.note.default) == ("9", "6", "Independent project only.")
        edit.work._value, edit.fit._value, edit.note._value = "8", "7", "Revised note"
        await edit.on_submit(opened)
        assert "2/5 reviewed" in opened.reply
        assert reviews.answer(database, edit.job_id) == (8, 7, "Revised note")
    asyncio.run(run())


def test_review_restart_marks_existing_ratings_and_resume_finds_oldest_unfinished(database, sample_data, postings):
    from jobagent.discord_bot import deliver_reviews
    from jobagent.pipeline import reviews

    settings = replace(SETTINGS, review_channel_id=109)
    config = sample_data.parent / "config.yaml"
    for i in range(8):
        save_jobs(database, [replace(Job(**postings[0]), title=f"Data Analyst {i}", location="Seattle, WA",
                                    url=f"https://example.org/post/{i}", posted_at=NOW.isoformat(),
                                    dedupe_key=f"role{i}", raw_text=f"Analyze growth in region {i}.")])

    async def run():
        channel = FakeChannel()
        channel.id = 109
        channel.get_partial_message = lambda mid: SimpleNamespace(jump_url=f"https://discord.com/channels/100/109/{mid}")
        for day in (NOW, NOW + timedelta(days=1)):
            items = reviews.batch(database, config, now=day)
            await deliver_reviews(channel, database, settings, items, BOT_ID)
        assert len(channel.posts) == 8
        for msg in channel.posts:
            # Simulate buttons delivered before the upgrade.
            msg.view.remove_item(msg.view.resume)
        def key(i):
            return reviews.by_message(database, channel.posts[i].id).job_id
        reviews.record(database, key(0), 7, 8, "owner note")
        reviews.record(database, key(2))
        reviews.record(database, key(5), 3, 4)

        async def resume(user_id=101):
            current = channel.posts[-1]
            click = FakeInteraction(410, current, user_id=user_id, channel_id=109)
            click.channel = channel
            await _click(current.view, "Resume", click)
            return click.reply

        for _ in range(2):
            async with JobAgentBot(database, settings) as bot:
                bot._connection.user = SimpleNamespace(id=BOT_ID)
                bot.text_channel = AsyncMock(return_value=channel)
                await bot.on_ready()
                await bot.sync_review_cards()
                bot.text_channel.assert_awaited_once_with(109)
                assert [m.edits for m in channel.posts] == [1]*8
                assert [m.view.rate.label for m in channel.posts[:4]] == ["Rated", "Rate", "Passed", "Rate"]
                assert all(m.view.resume in m.view.children and m.view.is_persistent() for m in channel.posts)
                assert "owner" in await resume(55)
                assert "5 unrated" in (jump := await resume())
                assert "Practice #2 · 2026-12-09" in jump and "/109/1001)" in jump
                assert len(channel.posts) == 8

        # A terminal rating while the bot is running closes the open card as well.
        async with JobAgentBot(database, settings) as bot:
            bot._connection.user = SimpleNamespace(id=BOT_ID)
            bot.text_channel = AsyncMock(return_value=channel)
            await bot.on_ready()
            reviews.record(database, key(1), 7, 8)
            await bot.sync_review_cards()
            assert channel.posts[1].view.rate.disabled and channel.posts[1].edits == 2
            assert "/109/1003)" in await resume()
            for i in (3, 4, 6, 7):
                reviews.record(database, key(i))
            assert "All posted cards reviewed" in await resume()
            assert reviews.answer(database, key(0)) == (7, 8, "owner note")

    asyncio.run(run())


def test_failed_completion_marker_keeps_receipt_and_retries_without_duplicate_posts(database, sample_data, postings):
    from jobagent.discord_bot import deliver_reviews
    from jobagent.pipeline import reviews

    settings = replace(SETTINGS, review_channel_id=109)
    save_jobs(database, [replace(Job(**postings[0]), title="Data Scientist", url="https://example.org/job/82",
                                location="Seattle, WA", posted_at=NOW.isoformat())])
    batch = reviews.batch(database, sample_data.parent / "config.yaml", now=NOW)

    async def run():
        channel = FakeChannel()
        channel.id = 109
        await deliver_reviews(channel, database, settings, batch, BOT_ID)
        msg, = channel.posts
        async with JobAgentBot(database, settings) as bot:
            bot._connection.user = SimpleNamespace(id=BOT_ID)
            bot.text_channel = AsyncMock(return_value=channel)
            bot.review_changed = AsyncMock()
            await bot.on_ready()
            edit = msg.edit
            msg.edit = AsyncMock(side_effect=OSError("offline"))
            click = FakeInteraction(501, msg, channel_id=109)
            click.client = bot
            await _click(msg.view, "Full posting", click)
            pages = click.view
            click.message = FakeMessage(2000, None)
            await _click(pages, "Rate", click)
            click.modal.work._value, click.modal.fit._value = "7", "8"
            await click.modal.on_submit(click)
            assert "1/1 reviewed" in click.reply and msg.edits == 0
            assert reviews.answer(database, batch[0].job_id) == (7, 8, "")
            bot.review_changed.assert_awaited_once()
            msg.edit = edit
            await bot.sync_review_cards()
            assert msg.edits == 1 and msg.view.rate.label == "Rated"
            assert click.message.edits == 0 and channel.posts == [msg]
    asyncio.run(run())


def test_discord_review_buttons_serialize_and_register_on_login(database, sample_data, postings, monkeypatch):
    import discord
    from jobagent.discord_bot import ReviewActions
    from jobagent.pipeline import reviews

    settings = replace(SETTINGS, review_channel_id=109)
    save_jobs(database, [replace(Job(**postings[0]), title="Data Scientist", url="https://example.org/job/41",
                                location="San Francisco, CA", posted_at=NOW.isoformat())])
    batch = reviews.batch(database, sample_data.parent / "config.yaml", now=NOW)
    author = {"id": str(BOT_ID), "username": "Fixture", "discriminator": "0", "avatar": None, "bot": True}
    async def run():
        bot = JobAgentBot(database, settings)
        monkeypatch.setattr(bot.http, "static_login", AsyncMock(return_value=author))
        monkeypatch.setattr(bot, "application_info", AsyncMock(return_value=SimpleNamespace(
            id=BOT_ID, flags=0, interactions_endpoint_url=None)))
        monkeypatch.setattr(bot.http, "get_channel", AsyncMock(return_value={
            "id": "109", "type": 0, "name": "practice", "guild_id": "120", "position": 0, "permission_overwrites": [],
        }))
        monkeypatch.setattr(bot.http, "logs_from", AsyncMock(return_value=[]))
        saved = {}
        async def send(channel_id, *, params):
            assert channel_id == 109
            payload = params.payload
            assert payload["enforce_nonce"] and payload["allowed_mentions"] == {"parse": []}
            assert [b["custom_id"] for b in payload["components"][0]["components"]] == [
                "jobagent:review:read", "jobagent:review:rate", "jobagent:review:resume", "jobagent:review:pass"]
            assert "jobagent:review:live" in [b["custom_id"] for b in payload["components"][1]["components"]]
            saved.update(id="1088", type=0, content="", author=author, embeds=payload["embeds"],
                         components=payload["components"])
            return saved
        async def edit(channel_id, message_id, *, params):
            assert (channel_id, message_id) == (109, 1088)
            payload = params.payload
            assert payload["allowed_mentions"] == {"parse": []}
            assert payload["embeds"][0]["footer"] == saved["embeds"][0]["footer"]
            assert "private answer" not in str(payload) and "Rated" in payload["embeds"][0]["description"]
            buttons = {b["label"]: b for row in payload["components"] for b in row["components"]}
            assert buttons["Rated"]["disabled"] and not buttons["Resume"]["disabled"]
            assert "Rate" not in buttons and "Can't judge" not in buttons
            return {**saved, **payload}
        monkeypatch.setattr(bot.http, "send_message", send)
        update = AsyncMock(side_effect=edit)
        monkeypatch.setattr(bot.http, "edit_message", update)
        async with bot:
            await bot.login(settings.token)
            assert any(isinstance(v, ReviewActions) for v in bot.persistent_views)
            assert await bot.send_reviews(batch) == 1
            assert reviews.by_message(database, 1088).job_id == batch[0].job_id
            view = ReviewActions(database, settings)
            channel = await bot.text_channel(109)
            card = discord.Message(state=bot._connection, channel=channel, data=saved)
            click = FakeInteraction(500, card, channel_id=109)
            click.client, click.channel = bot, channel
            await _click(view, "Resume", click)
            assert "/120/109/1088)" in click.reply
            await _click(view, "Rate", click)
            click.modal.work._value, click.modal.fit._value, click.modal.note._value = "8", "6", "private answer"
            await click.modal.on_submit(click)
            update.assert_awaited_once()
            await bot.sync_review_cards()
            bot.http.logs_from.assert_awaited_once()
    asyncio.run(run())


def test_owner_responses_refill_only_after_last_card_and_recover_mid_set(database, sample_data, postings):
    from jobagent.discord_bot import deliver_reviews
    from jobagent.scheduler import Schedule
    from jobagent.service import _daily_reviews

    config = sample_data.parent / "config.yaml"
    settings = replace(SETTINGS, review_channel_id=109)
    for i in range(12):
        job = replace(Job(**postings[0]), title=f"Data Analyst {i}", location="Seattle, WA",
                      url=f"https://example.org/post/{i}", posted_at=NOW.isoformat(), dedupe_key=f"role{i}",
                      raw_text=f"Analyze growth opportunities in territory {i}.")
        save_jobs(database, [job])
    pipeline = SimpleNamespace(db=database, config=config, schedule=Schedule.load(config))
    day = NOW.astimezone(pipeline.schedule.zone).date()
    Night(database, day, lambda: NOW).save("post", Result(counts={"sent": 1}))

    async def run():
        channel = FakeChannel()
        channel.id = 109
        async def send(items):
            return await deliver_reviews(channel, database, settings, items, BOT_ID)

        bot = SimpleNamespace(send_reviews=send)
        async def sync():
            return await _daily_reviews(pipeline, AsyncMock(return_value=bot), clock=lambda: NOW)
        bot.review_changed = sync
        await sync()
        assert len(channel.posts) == 5
        for i in range(10):
            before = len(channel.posts)
            message = channel.posts[i]
            owner = FakeInteraction(i, message, channel_id=109)
            owner.client = bot
            if i == 4:
                await _click(message.view, "Can't judge", owner)
            else:
                await _click(message.view, "Rate", owner)
                owner.modal.work._value, owner.modal.fit._value = "9", "6"
                await owner.modal.on_submit(owner)
            assert "Independent ratings" in owner.reply
            assert len(channel.posts) == {4: 10, 9: 12}.get(i, before)
            if i == 6:  # Simulate reconciliation after a restart partway through the second set.
                await sync()
                assert len(channel.posts) == 10
        assert len({m.embeds[0].footer.text for m in channel.posts}) == 12
        assert not _feedback(database)

    asyncio.run(run())
