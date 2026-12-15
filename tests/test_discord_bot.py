import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from jobagent.db import connect_db, save_discord_feedback, save_job_score, save_jobs
from jobagent.discord_bot import DiscordSettings, JobAgentBot, PickActions, deliver_daily, deliver_health, load_discord_settings
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.selection import ScoreShortfall, read_daily_picks, select_daily
from jobagent.scheduler import Night, Result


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

    async def edit(self, *, embed, allowed_mentions):
        assert allowed_mentions.to_dict() == {"parse": []}
        self.embeds = [embed]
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

    async def edit_original_response(self, *, content):
        assert self.deferred
        self.reply = content


async def _deliver(database, sample_data, channel):
    selection, delivered = read_daily_picks(database, sample_data.parent / "config.yaml", now=NOW)
    return await deliver_daily(channel, database, SETTINGS, selection, delivered, BOT_ID)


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


def test_delivery_links_ranked_picks_and_updates_an_empty_notice(database, sample_data, add_pick):
    channel = FakeChannel()

    async def run():
        assert await _deliver(database, sample_data, channel) == 0
        summary, = channel.posts
        picked = add_pick("biz")
        assert await _deliver(database, sample_data, channel) == 1
        post = channel.posts[1]
        embed = post.embeds[0]
        assert embed.url == "https://example.com/biz"
        assert "@everyone" not in embed.title
        for text in (
            "#1 · Business and Finance", "Work alignment 7/10 · Resume fit 8/10",
            "San Francisco, CA · Hybrid", "Low effort", "Design controlled experiments",
        ):
            assert text in embed.description
        assert "Work with product" not in embed.description
        assert [button.label for button in post.view.children] == ["Applied", "Skip", "Later"]
        assert post.view.is_persistent()
        assert summary.embeds[0].description == "Ranked picks today · 1"
        _, ids = read_daily_picks(database, sample_data.parent / "config.yaml", now=NOW)
        assert ids == {picked: str(post.id)}
        assert await _deliver(database, sample_data, channel) == 0
        assert len(channel.posts) == 2

        add_pick("biz", key="second")
        assert await _deliver(database, sample_data, channel) == 1
        assert len(channel.posts) == 3
        assert "#2 · Business and Finance" in channel.posts[2].embeds[0].description
        assert summary.embeds[0].description == "Ranked picks today · 2"

    asyncio.run(run())


def test_empty_day_posts_one_summary_on_reruns(database, sample_data):
    channel = FakeChannel()

    async def run():
        assert await _deliver(database, sample_data, channel) == 0
        assert await _deliver(database, sample_data, channel) == 0
        notice, = channel.posts
        assert notice.view is None
        assert notice.embeds[0].description == "No qualifying picks today."

    asyncio.run(run())


def test_empty_digest_distinguishes_deferred_scores_and_keeps_one_message(database, sample_data):
    channel = FakeChannel()
    selection, _ = read_daily_picks(database, sample_data.parent / "config.yaml", now=NOW)
    night = Night(database, date.fromisoformat(selection.date), lambda: NOW)
    night.save("local", Result(counts={"deferred_scores": {"1": "qualifications timeout"}}))
    night.save("fallback", Result(counts={"deferred_scores": {"2": "qualifications validation"}}))
    for _ in range(2):
        assert asyncio.run(_deliver(database, sample_data, channel)) == 0
    notice, = channel.posts
    description = notice.embeds[0].description
    assert "among scored jobs" in description and "2 postings" in description
    assert "next nightly run" in description


def test_empty_digest_separates_run_totals_from_unshown_pool_without_raw_errors(database, sample_data):
    channel = FakeChannel()
    selection, receipts = read_daily_picks(database, sample_data.parent / "config.yaml", now=NOW)
    night = Night(database, date.fromisoformat(selection.date), lambda: NOW)
    night.save("fallback", Result(counts={
        "providers": {"freehire": {"requests": 8, "imported": 3}, "headcount": {"error": "PRIVATE"}},
        "outcomes": {"saved": 3, "rechecked": 1, "work": 2, "both": 1},
        "deferred_scores": {"1": "PRIVATE"},
    }))
    night.save("fetch", Result(counts={"ok": 1, "sources": {"fixture": {"inserted": 5}}}))
    selection = replace(selection, shortfall=ScoreShortfall(6, 8, 0, 12, 3, 8, 4, 0, 1))
    for _ in range(2):
        assert asyncio.run(deliver_daily(channel, database, SETTINGS, selection, receipts, BOT_ID)) == 0
    notice, = channel.posts
    message = notice.embeds[0].description
    assert "1/1 scheduled feeds, 5 added · FreeHire 8 requests, 3 added · Headcount unavailable" in message
    assert "This run · 3 scores saved (1 rechecked) · 2 cleared work · 1 cleared both" in message
    assert "Recent unshown jobs · 12 cleared work but missed fit (4 at 7/10, need 8/10)" in message
    assert "1 unverified" in message and "1 posting was deferred" in message and "PRIVATE" not in message


def test_upgrade_edits_existing_cards_and_keeps_feedback_links(database, sample_data, add_pick):
    channel = FakeChannel()
    config = sample_data.parent / "config.yaml"
    retained = add_pick("da")
    removed = add_pick("mle")

    async def run():
        assert await _deliver(database, sample_data, channel) == 2
        original, superseded = channel.posts
        with connect_db(database) as connection:
            connection.execute("UPDATE picks SET score_revision = 0")
            connection.execute("UPDATE job_scores SET score_revision = 0, fit = 4, work_alignment = 3")
            connection.execute("UPDATE picks SET discord_message_id = NULL WHERE job_id = ?", (removed,))
        # The linked card falls outside recent history. The unlinked card can still be recovered there.
        channel.posts.extend(FakeMessage(4000 + n, original.embeds[0], author=999) for n in range(99))
        assert save_job_score(database, retained, "fixture-model", {
            "track": "ds", "fit": 9, "work_alignment": 8, "years_required": None, "work_mode": "hybrid",
            "reason": "Designed product experiments.", "evidence": ["Design controlled experiments"], "flags": [],
        }, pick_date="2026-12-09")
        assert [pick.job_id for pick in select_daily(database, config, set(), now=NOW).picks] == [retained]
        replacement = add_pick("biz")

        assert await _deliver(database, sample_data, channel) == 1
        assert "#1 · Data Scientist" in original.embeds[0].description
        assert "Work alignment 8/10 · Resume fit 9/10" in original.embeds[0].description
        assert "Removed from today's shortlist" in superseded.embeds[0].description
        new = channel.posts[-1]
        assert "#2 · Business and Finance" in new.embeds[0].description
        assert await _deliver(database, sample_data, channel) == 0
        assert (original.edits, superseded.edits, new.edits) == (1, 1, 0)
        assert len(channel.posts) == 102
        assert read_daily_picks(database, config, now=NOW)[1] == {retained: str(original.id), replacement: str(new.id)}

        click = FakeInteraction(210, superseded)
        await _click(superseded.view, "Later", click)
        assert click.reply == "Saved as Later."
        with connect_db(database, read_only=True) as connection:
            assert connection.execute("SELECT job_id, action FROM feedback").fetchall() == [(removed, "later")]

    asyncio.run(run())


def test_restart_recovers_message_sent_before_database_write(database, sample_data, add_pick, monkeypatch):
    job_id = add_pick("da")
    channel = FakeChannel()

    def interrupted(*_):
        raise OSError("Fixture interrupted after Discord accepted a message")

    async def run():
        with monkeypatch.context() as patch:
            patch.setattr("jobagent.discord_bot.link_pick_message", interrupted)
            with pytest.raises(OSError, match="interrupted"):
                await _deliver(database, sample_data, channel)
        posted, = channel.posts
        channel.posts.append(FakeMessage(9999, posted.embeds[0], author=999))
        assert await _deliver(database, sample_data, channel) == 0
        _, ids = read_daily_picks(database, sample_data.parent / "config.yaml", now=NOW)
        assert ids == {job_id: str(posted.id)}
        assert len(channel.posts) == 2

    asyncio.run(run())


def test_skip_button_menu_replay_records_one_feedback_row(database, sample_data, add_pick):
    add_pick("da")
    channel = FakeChannel()

    async def run():
        assert await _deliver(database, sample_data, channel) == 1
        post = channel.posts[0]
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
        assert await _deliver(database, sample_data, channel) == 0
        assert len(channel.posts) == 1

    asyncio.run(run())


def test_skip_other_checks_owner_and_saves_trimmed_note(database, sample_data, add_pick):
    add_pick("da")
    channel = FakeChannel()

    async def run():
        await _deliver(database, sample_data, channel)
        post = channel.posts[0]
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
    add_pick("da")
    channel = FakeChannel()

    async def run():
        await _deliver(database, sample_data, channel)
        post = channel.posts[0]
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
    add_pick("da")
    channel = FakeChannel()
    asyncio.run(_deliver(database, sample_data, channel))

    def skip(interaction_id):
        return save_discord_feedback(
            database, message_id=str(channel.posts[0].id), interaction_id=str(interaction_id),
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
    selection, delivered = read_daily_picks(database, config, now=NOW)
    author = {"id": str(BOT_ID), "username": "Fixture Bot", "discriminator": "0", "avatar": None, "bot": True}
    payloads = []

    async def run():
        bot = JobAgentBot(database, SETTINGS, selection, delivered)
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
                "id": str(1000 + len(payloads)), "type": 0, "content": "", "author": author,
                "embeds": payload["embeds"], "components": payload.get("components", []),
            }

        monkeypatch.setattr(bot.http, "send_message", send)
        async with bot:
            await bot.login(SETTINGS.token)
            assert bot.persistent_views and not bot.intents.message_content
            assert all(payload["enforce_nonce"] and payload["allowed_mentions"] == {"parse": []} for payload in payloads)
            pick, = payloads
            assert [button["custom_id"] for button in pick["components"][0]["components"]] == [
                "jobagent:applied", "jobagent:skip", "jobagent:later",
            ]
            _, ids = read_daily_picks(database, config, now=NOW)
            assert ids == {job_id: "1001"}

    asyncio.run(run())
