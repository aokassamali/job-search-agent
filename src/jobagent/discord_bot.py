import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from functools import partial
from hashlib import blake2s
import logging
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import discord

from jobagent import applications, outreach
from jobagent.db import (
    link_pick_message, link_stretch_message, save_discord_feedback, stretch_receipts, superseded_pick_deliveries,
)
from jobagent.pipeline import annotations, contacts, drafts, reviews
from jobagent.pipeline.filters import load_filter_policy
from jobagent.pipeline.selection import DailySelection, Pick, delivery_picks
from jobagent.review_reader import escape, posting_pages, posting_preview
from jobagent.scheduler import deferred_scores, discovery_summary, read_stages, scoring_summary


_TRACK_NAMES = {"da": "Data Analyst", "ds": "Data Scientist", "mle": "ML Engineer", "biz": "Business and Finance"}
_SKIP_REASONS = {
    "too_senior": "Too senior",
    "too_junior": "Too junior",
    "wrong_work": "Wrong kind of work",
    "company": "Company",
    "location": "Location",
    "pay": "Pay",
    "other": "Other",
}
_ACTION_LABELS = {"applied": "Applied", "skip": "Skipped", "later": "Later"}
_NO_MENTIONS = discord.AllowedMentions.none()
_SUPERSEDED_NOTICE = "Removed from today's shortlist after the scoring rules changed."
_CHECK_CLAIM = "jobagent:check:claimed"


@dataclass(frozen=True)
class DiscordSettings:
    token: str = field(repr=False)
    owner_id: int
    channel_id: int
    board_channel_id: int | None = None
    zone: ZoneInfo = ZoneInfo("America/Los_Angeles")
    review_channel_id: int | None = None


def load_discord_settings(environ: Mapping[str, str]) -> DiscordSettings:
    token = environ.get("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        raise ValueError("Set DISCORD_BOT_TOKEN in .env and run with uv run --env-file .env.")
    daily = _discord_id(environ, "DISCORD_DAILY_CHANNEL_ID")
    board = _discord_id(environ, "DISCORD_BOARD_CHANNEL_ID") if environ.get("DISCORD_BOARD_CHANNEL_ID", "").strip() else None
    if board == daily:
        raise ValueError("Use a separate status channel for DISCORD_BOARD_CHANNEL_ID or leave it empty.")
    review = None
    if environ.get("DISCORD_REVIEW_CHANNEL_ID", "").strip():
        try:
            review = _discord_id(environ, "DISCORD_REVIEW_CHANNEL_ID")
            if review in (daily, board):
                raise ValueError("Choose a separate channel.")
        except ValueError:
            # A typo in optional practice settings must never disable daily delivery.
            review = None
            logging.getLogger(__name__).warning("Blind reviews disabled. Set DISCORD_REVIEW_CHANNEL_ID to a separate channel ID.")
    return DiscordSettings(token, _discord_id(environ, "DISCORD_OWNER_ID"), daily, board, review_channel_id=review)


def _discord_id(environ: Mapping[str, str], key: str) -> int:
    value = environ.get(key, "").strip()
    if not re.fullmatch(r"[0-9]{1,20}", value) or not 0 < int(value) < 2**64:
        raise ValueError(f"Set {key} to the numeric ID copied from Discord.")
    return int(value)


def run_discord(db_path: Path, config_path: Path, *, once: bool = False) -> None:
    settings = replace(load_discord_settings(os.environ), zone=load_filter_policy(config_path).timezone)
    selection, delivered = delivery_picks(db_path, config_path)

    async def send_once():
        # The running service already handles persistent button interactions.
        async with JobAgentBot(db_path, settings) as bot:
            await bot.login(settings.token)
            return await bot.send_selection(selection, delivered)

    try:
        if once:
            sent = asyncio.run(send_once())
            print(f"Discord sent {sent} new job cards for {selection.date}.")
        else:
            JobAgentBot(db_path, settings, selection, delivered).run(settings.token)
    except discord.LoginFailure as error:
        raise ValueError("Discord rejected the bot token. Check DISCORD_BOT_TOKEN in .env.") from error
    except discord.Forbidden as error:
        raise ValueError(
            "Give the bot View Channel, Send Messages, Embed Links, and Read Message History in the daily channel.",
        ) from error
    except discord.NotFound as error:
        raise ValueError("Discord could not find the daily channel. Check DISCORD_DAILY_CHANNEL_ID.") from error
    except discord.DiscordException as error:
        raise ValueError(f"Discord connection or delivery failed. {error}") from error


class JobAgentBot(discord.Client):
    def __init__(
        self,
        db_path: Path,
        settings: DiscordSettings,
        selection: DailySelection | None = None,
        delivered: dict[int, str] | None = None,
    ) -> None:
        super().__init__(intents=discord.Intents(guilds=True), allowed_mentions=_NO_MENTIONS)
        self.db_path = db_path
        self.settings = settings
        self.review_changed = None
        self._review_synced = {}
        self._review_links = {}
        self._syncing_reviews = asyncio.Lock()
        self.selection = selection
        self.delivered = delivered or {}

    async def setup_hook(self) -> None:
        if self.application and self.application.interactions_endpoint_url:
            raise ValueError("Clear Interactions Endpoint URL in the Discord Developer Portal to receive button clicks.")
        self.add_view(PickActions(self.db_path, self.settings))
        if self.settings.review_channel_id:
            self.add_view(ReviewActions(self.db_path, self.settings))
        if self.selection is not None:
            sent = await self.send_selection(self.selection, self.delivered)
            print(f"Discord sent {sent} new job cards for {self.selection.date}. Keep this command running for feedback.", flush=True)

    async def text_channel(self, channel_id: int) -> discord.TextChannel:
        channel = await self.fetch_channel(channel_id)
        if not isinstance(channel, discord.TextChannel) or channel.type != discord.ChannelType.text:
            raise ValueError("Use a regular Discord server text channel for agent delivery.")
        return channel

    async def send_selection(self, selection: DailySelection, delivered: dict[int, str]) -> int:
        channel = await self.text_channel(self.settings.channel_id)
        if self.user is None:
            raise ValueError("Discord did not report the bot identity.")
        sent = await deliver_daily(channel, self.db_path, self.settings, selection, delivered, self.user.id)
        # The cards and receipts are durable before any optional provider work.
        try:
            await asyncio.to_thread(contacts.warm, self.db_path, selection.picks, self.settings.zone)
        except Exception:
            logging.getLogger(__name__).warning("Contact research unavailable. Retry privately from the job card.")
        return sent

    async def send_reviews(self, items):
        if not self.settings.review_channel_id or self.user is None:
            raise ValueError("A separate review channel and a logged-in bot are required.")
        channel = await self.text_channel(self.settings.review_channel_id)
        return await deliver_reviews(channel, self.db_path, self.settings, items, self.user.id, synced=self._review_synced)

    async def on_ready(self):
        # Upgrade existing messages even when the day's set is still unfinished.
        await self.sync_review_cards()

    async def on_interaction(self, interaction):
        """Give an expired private check a recovery path without replaying its answer."""
        if (interaction.type is not discord.InteractionType.component or not self.settings.review_channel_id
                or interaction.channel_id != self.settings.review_channel_id
                or interaction.user.id != self.settings.owner_id):
            return
        message = interaction.message
        if (not message or not message.flags.ephemeral or not self.user or message.author.id != self.user.id
                or not message.components):
            return
        # Older panels have random component IDs. Recognize only our private verdict row.
        labels = [getattr(b, "label", None) for b in getattr(message.components[0], "children", ())]
        if labels != ["Supported", "Partial", "Missing", "Skip", "Bad line"]:
            return
        # discord.py dispatches both the view and this event. Give the view first
        # claim, including while its HTTP acknowledgement is in flight.
        await asyncio.sleep(0)
        if interaction.extras.get(_CHECK_CLAIM) or interaction.response.is_done():
            return
        interaction.extras[_CHECK_CLAIM] = True
        await interaction.response.send_message(
            "This panel expired. Your job rating is saved. Open **Pending checks** on a practice card to resume.",
            ephemeral=True, allowed_mentions=_NO_MENTIONS)

    async def sync_review_cards(self):
        if not self.settings.review_channel_id or self.user is None or self._syncing_reviews.locked():
            return
        async with self._syncing_reviews:
            try:
                cards = await asyncio.to_thread(reviews.linked_cards, self.db_path)
                changed = {mid for mid, (_, _, done) in cards.items() if self._review_synced.get(mid) != done}
                if not changed:
                    return
                channel = await self.text_channel(self.settings.review_channel_id)
                async for msg in _history_since_day(channel, min(cards[mid][0] for mid in changed)):
                    if msg.id not in changed or msg.author.id != self.user.id:
                        continue
                    await _refresh_review_card(msg, self.db_path, self.settings, self._review_synced)
                    changed.remove(msg.id)
                    if not changed:
                        break
                # Deleted messages are never reposted. Avoid polling for them every minute.
                for mid in changed:
                    self._review_synced[mid] = cards[mid][2]
            except (discord.DiscordException, OSError, ValueError, sqlite3.Error) as error:
                logging.getLogger(__name__).warning("Review markers will retry (%s).", type(error).__name__)

    async def send_health(self, day, summary: str, linked: str | None) -> str:
        if self.settings.board_channel_id is None or self.user is None:
            raise ValueError("A status channel and a logged-in bot are required to report health.")
        channel = await self.text_channel(self.settings.board_channel_id)
        return await deliver_health(channel, day.isoformat(), summary, linked, self.user.id)


async def deliver_health(channel, day: str, summary: str, linked: str | None, bot_id: int) -> str:
    marker = f"Job Agent · {day} · Run health"
    embed = discord.Embed(description=summary[:4000]).set_footer(text=marker)

    def matches(message):
        return message.author.id == bot_id and message.embeds and message.embeds[0].footer.text == marker

    previous = None
    if linked:
        try:
            previous = await channel.fetch_message(int(linked))
        except discord.NotFound:
            pass
    if previous is None or not matches(previous):
        previous = None
        async for message in _history_since_day(channel, day):
            if matches(message):
                previous = message
                break
    if previous is None:
        previous = await channel.send(embed=embed, nonce=_nonce(channel.id, marker), allowed_mentions=_NO_MENTIONS)
    elif previous.embeds[0].description != embed.description:
        await previous.edit(embed=embed, allowed_mentions=_NO_MENTIONS)
    return str(previous.id)


def _history_since_day(channel, day: str):
    # Include every possible local midnight for this date. A crash can leave a sent
    # message's ID uncommitted beyond Discord's short nonce-deduplication window.
    start = datetime.combine(date.fromisoformat(day), time.min, UTC) - timedelta(days=1)
    return channel.history(limit=None, after=start, oldest_first=False)


def _empty_summary(stages, shortfall):
    """One daily notice. Keep run totals separate from the multi-day candidate pool."""
    deferred = len(deferred_scores(stages))
    lines = ["No qualifying picks among scored jobs." if deferred else "No qualifying picks today."]
    if sources := discovery_summary(stages):
        lines.append(sources)
    if summary := scoring_summary(stages):
        lines.append(f"This run · {summary}")
    if shortfall and (reason := shortfall.explain()):
        lines.append(reason)
    if deferred:
        label = "posting" if deferred == 1 else "postings"
        lines.append(f"Scoring for {deferred} {label} was deferred until the next nightly run.")
    return "\n".join(lines)


async def deliver_daily(
    channel: discord.TextChannel,
    db_path: Path,
    settings: DiscordSettings,
    selection: DailySelection,
    delivered: dict[int, str],
    bot_id: int,
) -> int:
    if channel.id != settings.channel_id:
        raise ValueError("Discord delivery requires the configured daily channel.")
    current = {
        f"Job Agent · {selection.date} · Job {pick.job_id}": pick
        for pick in selection.picks
    }
    shown = await asyncio.to_thread(stretch_receipts, db_path, selection.date)
    stretches = {
        f"Job Agent · {selection.date} · Stretch {p.job_id}": p
        for p in selection.stretches
        if not current and not delivered and p.fit == 7 and p.job_id not in shown and len(shown) < p.rank <= 3
    }
    current.update(stretches)
    superseded = {
        f"Job Agent · {selection.date} · Job {job_id}": (job_id, url, message_id)
        for job_id, url, message_id in await asyncio.to_thread(superseded_pick_deliveries, db_path, selection.date)
    }
    summary_key = f"Job Agent · {selection.date} · Daily slots"
    keys = {*current, *superseded, summary_key}
    recent = {}
    async for message in _history_since_day(channel, selection.date):
        if message.author.id == bot_id and message.embeds:
            marker = message.embeds[0].footer.text
            if marker in keys:
                recent.setdefault(marker, message)

    try:
        due = bool(await asyncio.to_thread(outreach.inbox, db_path))
    except (sqlite3.Error, OSError):
        due = False
    sent = 0
    for marker, pick in current.items():
        linked = delivered.get(pick.job_id)
        message = await _pick_message(channel, recent.get(marker), linked, marker, pick.url, bot_id)
        embed = _pick_embed(pick, marker, stretch=marker in stretches)
        show_contact = bool(pick.outreach and marker not in stretches and contacts.configured())
        view = PickActions(db_path, settings)
        if due:
            view.history.style = discord.ButtonStyle.primary
        if not show_contact:
            view.remove_item(view.contact)
        if message is None:
            if linked is not None:
                continue
            message = await channel.send(
                embed=embed,
                view=view,
                nonce=_nonce(channel.id, f"{marker} {pick.url}"),
                allowed_mentions=_NO_MENTIONS,
            )
            sent += 1
        elif (message.embeds[0].description != embed.description or message.embeds[0].title != embed.title
              or _needs_tracker(message, show_contact)):
            await message.edit(embed=embed, view=view, allowed_mentions=_NO_MENTIONS)
        if marker in stretches:
            await asyncio.to_thread(link_stretch_message, db_path, selection.date, pick.rank, pick.job_id, str(message.id))
            shown[pick.job_id] = str(message.id)
        elif linked is None:
            await asyncio.to_thread(link_pick_message, db_path, pick.job_id, str(message.id))

    for marker, (job_id, url, linked) in superseded.items():
        message = await _pick_message(channel, recent.get(marker), linked, marker, url, bot_id)
        if message is None:
            continue
        if message.embeds[0].description != _SUPERSEDED_NOTICE:
            embed = message.embeds[0].copy()
            embed.description = _SUPERSEDED_NOTICE
            await message.edit(embed=embed, allowed_mentions=_NO_MENTIONS)
        if linked is None:
            await asyncio.to_thread(link_pick_message, db_path, job_id, str(message.id))

    count = len(set(delivered) | {p.job_id for p in selection.picks})
    if count:
        summary_text = f"Ranked picks today · {count}"
    else:
        stages = await asyncio.to_thread(read_stages, db_path, date.fromisoformat(selection.date))
        summary_text = _empty_summary(stages, selection.shortfall)
        if shown:
            label = "stretch" if len(shown) == 1 else "stretches"
            summary_text = f"**{len(shown)} verified {label} shown separately · 7/10 fit**\n" + summary_text
    summary = discord.Embed(
        title=f"Daily shortlist · {selection.date}",
        description=summary_text,
    ).set_footer(text=summary_key)
    tracker = TrackerActions(db_path, settings)
    if due:
        tracker.history.style = discord.ButtonStyle.primary
    previous_summary = recent.get(summary_key)
    if previous_summary is not None:
        if previous_summary.embeds[0].description != summary.description or _needs_tracker(previous_summary):
            await previous_summary.edit(embed=summary, view=tracker, allowed_mentions=_NO_MENTIONS)
    elif not count:
        await channel.send(embed=summary, view=tracker,
                           nonce=_nonce(channel.id, summary_key), allowed_mentions=_NO_MENTIONS)
    return sent


async def _pick_message(
    channel: discord.TextChannel, recent: discord.Message | None, linked: str | None,
    marker: str, url: str, bot_id: int,
) -> discord.Message | None:
    message = recent
    if linked is not None and (message is None or str(message.id) != linked):
        try:
            message = await channel.fetch_message(int(linked))
        except discord.NotFound:
            return None
    if message is None or message.author.id != bot_id or not message.embeds:
        return None
    embed = message.embeds[0]
    return message if embed.footer.text == marker and embed.url == url else None


def _nonce(channel_id: int, marker: str) -> str:
    return blake2s(f"{channel_id} {marker}".encode(), digest_size=12).hexdigest()


def _pick_embed(pick: Pick, marker: str, *, stretch: bool = False) -> discord.Embed:
    mode = f" · {pick.work_mode.title()}" if pick.work_mode else ""
    work, separator, fit = pick.reason.partition(" Fit: ")
    reasons = [_display(work, 160), "Fit: " + _display(fit, 240)] if separator else [_display(pick.reason, 300)]
    quotes = [f"“{_display(quote, 250)}”" for quote in pick.evidence[:2]]
    if stretch:
        reasons = ["**Gap** · " + _display(pick.reason, 300)]
        quotes = []
    prefix = "Stretch " if stretch else ""
    scores = (
        f"Work alignment {pick.work_alignment}/10 · Resume fit {pick.fit}/10"
        if pick.work_alignment is not None else f"Saved fit {pick.fit}/10"
    )
    return discord.Embed(
        title=f"{_display(pick.company, 80)} · {_display(pick.title, 170)}",
        url=pick.url,
        description="\n".join([
            f"**{prefix}#{pick.rank} · {_TRACK_NAMES[pick.track]}**",
            scores,
            *([pick.age_label] if pick.age_label else []),
            *([pick.market_label] if pick.market_label else []),
            *([_display(pick.pay_label, 220)] if pick.pay_label else []),
            f"{_display(pick.location or 'Location unavailable', 250)}{mode}",
            f"{_display(pick.ats.title(), 40)} · {pick.effort.title()} effort",
            "",
            *reasons,
            *(["Double-check the résumé evidence for this role."] if pick.review_flag else []),
            *quotes,
            *(["Source: [Himalayas](https://himalayas.app) · The feed dates jobs by last update."]
              if pick.source == "himalayas" else []),
        ]),
    ).set_footer(text=marker)


def _display(value: str, limit: int) -> str:
    text = discord.utils.escape_markdown(discord.utils.escape_mentions(" ".join(value.split())))
    return text if len(text) <= limit else text[:limit - 1] + "…"


async def _owner_only(interaction: discord.Interaction, settings: DiscordSettings, *, review=False) -> bool:
    channel = settings.review_channel_id if review else settings.channel_id
    if channel and interaction.user.id == settings.owner_id and interaction.channel_id == channel:
        return True
    await interaction.response.send_message("This feedback is reserved for the job agent owner.", ephemeral=True)
    return False


def _needs_tracker(message, show_contact=False):
    rows = getattr(message, "components", None)
    if rows is None:
        return False
    controls = {getattr(b, "custom_id", None) for row in rows for b in getattr(row, "children", ())}
    return "jobagent:log-links" not in controls or ("jobagent:contact" in controls) != show_contact


class ApplicationForm(discord.ui.Modal, title="Log completed applications"):
    links = discord.ui.TextInput(label="Public job links, one per line", style=discord.TextStyle.paragraph,
                                 placeholder="https://…\nAvoid login and personal confirmation links.", max_length=4000)

    def __init__(self, path, settings):
        super().__init__(timeout=300)
        self.path, self.settings = path, settings

    async def interaction_check(self, interaction):
        return await _owner_only(interaction, self.settings)

    async def on_submit(self, interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            saved = await asyncio.to_thread(applications.log_links, self.path, self.links.value)
            reply = saved.summary()
        except ValueError as exc:
            reply = str(exc)
        except sqlite3.Error:
            reply = "Could not save your links. Please try again."
        await interaction.edit_original_response(content=reply)


class ScoreForm(discord.ui.Modal, title="Rate this job"):
    work = discord.ui.TextInput(label="Work alignment (1–10)", max_length=2)
    fit = discord.ui.TextInput(label="Documented résumé fit (1–10)", max_length=2)

    def __init__(self, path, settings, message_id):
        super().__init__(timeout=300)
        self.path, self.settings, self.message_id = path, settings, message_id

    async def interaction_check(self, interaction):
        return await _owner_only(interaction, self.settings)

    async def on_submit(self, interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            w, f = int(self.work.value), int(self.fit.value)
            saved = await asyncio.to_thread(applications.rate_card, self.path, self.message_id, w, f)
            reply = (f"Saved your scores · work {w}/10 · résumé fit {f}/10. Application status unchanged."
                     if saved else "This message is not linked to a saved job.")
        except ValueError:
            reply = "Use whole numbers from 1 to 10."
        except sqlite3.Error:
            reply = "Could not save your ratings. Please try again."
        await interaction.edit_original_response(content=reply)


class ApplicationHistory(discord.ui.View):
    def __init__(self, settings, entries):
        super().__init__(timeout=300)
        self.settings = settings
        self.entries = entries
        self.start = 0

    async def interaction_check(self, interaction):
        return await _owner_only(interaction, self.settings)

    def page(self):
        end = min(self.start + 5, len(self.entries))
        self.newer.disabled = self.start == 0
        self.older.disabled = end == len(self.entries)
        lines = [f"**Applications · {self.start+1}–{end} of {len(self.entries)}**"]
        for entry in self.entries[self.start:end]:
            name = entry.title or urlsplit(entry.url).path.rstrip("/").split("/")[-1]
            label = _display(f"{entry.company} · {name}", 95)
            if entry.url and len(entry.url) <= 245:
                label = f"[{label}](<{entry.url}>)"
            lines.append(f"{entry.date} · {label}")
        return "\n".join(lines)

    @discord.ui.button(label="Newer")
    async def newer(self, interaction, button):
        self.start = max(0, self.start - 5)
        await interaction.response.edit_message(content=self.page(), view=self)

    @discord.ui.button(label="Older")
    async def older(self, interaction, button):
        if self.start + 5 < len(self.entries):
            self.start += 5
        await interaction.response.edit_message(content=self.page(), view=self)


class FollowUps(discord.ui.View):
    def __init__(self, path, settings, due):
        super().__init__(timeout=600)
        self.path, self.settings, self.due = path, settings, due
        select = discord.ui.Select(placeholder="Update the first follow-up",
            options=[discord.SelectOption(label=name.capitalize(), value=name) for name in
                     ("snooze", "follow-up sent", "replied", "positive reply", "dismiss reminder", "closed")])
        select.callback = self.handle
        self.menu = select
        self.add_item(select)

    async def interaction_check(self, interaction):
        return await _owner_only(interaction, self.settings)

    def content(self):
        item = self.due[0]
        return (f"**Follow-ups due · {len(self.due)}**\n"
                f"{_display(item['company'], 80)} · {_display(item['title'], 100)}\n"
                f"<{item['profile']}>\nYou decide whether to send a follow-up.")

    async def handle(self, interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        item = self.due[0]
        try:
            saved = await asyncio.to_thread(outreach.update, self.path, item["id"], item["version"],
                                            self.menu.values[0], str(interaction.id), zone=self.settings.zone,
                                            reminder=True)
            note = "Updated. No message was sent." if saved else "Already changed. Reopen History."
        except (OSError, ValueError, sqlite3.Error):
            note = "Could not update the reminder. Reopen History."
        await interaction.edit_original_response(content=note, allowed_mentions=_NO_MENTIONS)


class TrackerActions(discord.ui.View):
    def __init__(self, db_path: Path, settings: DiscordSettings) -> None:
        super().__init__(timeout=None)
        self.db_path = db_path
        self.settings = settings

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not await _owner_only(interaction, self.settings):
            return False
        if interaction.message is not None:
            return True
        await interaction.response.send_message("Open the buttons on a saved pick message.", ephemeral=True)
        return False

    @discord.ui.button(label="Log links", custom_id="jobagent:log-links", row=1)
    async def log_links(self, interaction, button):
        await interaction.response.send_modal(ApplicationForm(self.db_path, self.settings))

    @discord.ui.button(label="History", custom_id="jobagent:history", row=1)
    async def history(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            entries = await asyncio.to_thread(applications.history, self.db_path)
        except sqlite3.Error:
            await interaction.edit_original_response(content="Could not load your application history.")
            return
        try:
            due = await asyncio.to_thread(outreach.inbox, self.db_path)
        except (sqlite3.Error, OSError):
            due = []
        if due:
            reminders = FollowUps(self.db_path, self.settings, due)
            if entries:
                history = ApplicationHistory(self.settings, entries)
                await interaction.edit_original_response(content=history.page(), view=history if len(entries) > 5 else None,
                                                         allowed_mentions=_NO_MENTIONS)
                await interaction.followup.send(reminders.content(), ephemeral=True, view=reminders,
                                                allowed_mentions=_NO_MENTIONS)
            else:
                await interaction.edit_original_response(content=reminders.content(), view=reminders,
                                                         allowed_mentions=_NO_MENTIONS)
            return
        if not entries:
            await interaction.edit_original_response(content="No applications yet. Use Applied or Log links after applying.")
            return
        view = ApplicationHistory(self.settings, entries)
        await interaction.edit_original_response(content=view.page(), view=view if len(entries) > 5 else None,
                                                 allowed_mentions=_NO_MENTIONS)


def _contact_text(lead, index=0):
    if not lead.profile:
        return (lead.note + ("\n" + lead.issues if lead.issues else ""))[:1900]
    lines = [f"**{'Alternative' if index else 'Primary'} · {_display(lead.name, 85)}**",
             _display(" · ".join(filter(None, (lead.role, lead.employer))), 250),
             _display(lead.note, 210), f"Profile ({lead.sources}) · <{lead.profile}>",
             f"Provider-verified work email · {lead.email}" if lead.email else "No verified work email."]
    if lead.shared:
        lines.append("Shared background · " + _display(", ".join(lead.shared), 120))
    for item in lead.evidence:
        if item["kind"] == "byline":
            lines.append(f"Byline · {_display(item['excerpt'], 95)} · <{item['url']}>")
            break
    lines.extend([_display(lead.angle, 180), "Awaiting outreach · check the profile and send any message yourself."])
    if lead.issues:
        lines.append(lead.issues[:220])
    return "\n".join(lines)[:1950]


class ContactReceipt(discord.ui.View):
    """Short-lived private controls. The persistent daily Contact button reopens saved state."""

    def __init__(self, db_path, settings, message_id, lead, index=0):
        super().__init__(timeout=600)
        self.db_path, self.settings, self.message_id = db_path, settings, message_id
        self.lead, self.index = lead, index
        self.profile = lead.choices()[index].profile
        if not lead.alternatives:
            self.remove_item(self.switch)
        elif index:
            self.switch.label = "Primary"
        menu = discord.ui.Select(placeholder="Correct, dismiss or give feedback", row=2,
                                 options=[discord.SelectOption(label=v.capitalize(), value=v) for v in outreach.FEEDBACK])
        menu.callback = self.feedback
        self.menu = menu
        self.add_item(menu)

    async def interaction_check(self, interaction):
        return await _owner_only(interaction, self.settings)

    async def finish(self, interaction, text, view=None):
        await interaction.edit_original_response(content=text[:1950], view=view, allowed_mentions=_NO_MENTIONS)

    @discord.ui.button(label="Mark contacted", style=discord.ButtonStyle.success, row=0)
    async def record(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            saved = await asyncio.to_thread(contacts.mark_contacted, self.db_path, self.message_id, self.profile)
            note = "Contact recorded. No message was sent." if saved else "Already marked or the suggestion changed."
        except (OSError, sqlite3.Error):
            note = "Could not save this contact."
        await self.finish(interaction, note)

    @discord.ui.button(label="Alternative", row=0)
    async def switch(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await _open_contact(interaction, self.db_path, self.settings, self.message_id,
                            self.lead.choices()[1-self.index].profile)

    async def feedback(self, interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        choice = self.menu.values[0]
        try:
            saved = await asyncio.to_thread(outreach.record, self.db_path, self.message_id, self.profile,
                                            choice, str(interaction.id))
            note = "Contact feedback saved." if saved else "Already saved or the suggestion changed."
            if saved and choice in outreach.REMOVE:
                note += " Open Contact again to check for a replacement."
        except (OSError, sqlite3.Error, ValueError):
            note = "Could not save contact feedback."
        await self.finish(interaction, note)

    async def draft(self, interaction, channel):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            data = await asyncio.to_thread(drafts.prepare, self.db_path, self.message_id, self.profile, self.settings.zone)
            subject = data["subject"] + "\n\n" if channel == "email" else ""
            fact = f" · résumé fact {_display(data['fact'], 64)}" if data["fact"] else ""
            body = _display(data[channel], 1500) if channel == "connection" else "\n".join(
                _display(line, 1200) for line in data[channel].splitlines())
            content = f"**Copy and edit · {data['status']}{fact}**\n{_display(subject, 80)}\n{body}"
        except (OSError, sqlite3.Error, ValueError):
            content = "No current draft available. Reopen Contact on the job card."
        await self.finish(interaction, content)

    @discord.ui.button(label="Connection", row=1)
    async def connection(self, interaction, button):
        await self.draft(interaction, "connection")

    @discord.ui.button(label="LinkedIn DM", row=1)
    async def message(self, interaction, button):
        await self.draft(interaction, "message")

    @discord.ui.button(label="Email draft", row=1)
    async def email(self, interaction, button):
        await self.draft(interaction, "email")


async def _open_contact(interaction, path, settings, mid, preferred=None):
    view = None
    try:
        lead, = await asyncio.to_thread(contacts.research, path, [mid], settings.zone)
        index = next((i for i, p in enumerate(lead.choices()) if p.profile == preferred), 0)
        if lead.profile:
            view = ContactReceipt(path, settings, mid, lead, index)
            person = lead.choices()[index]
            if person.category:
                await asyncio.to_thread(outreach.record, path, mid, person.profile, "reviewed", str(interaction.id))
            content = _contact_text(person, index)
        else:
            content = _contact_text(lead)
    except Exception:
        content, view = "Contact research unavailable. Your job and application status are unchanged.", None
    await interaction.edit_original_response(content=content, view=view, allowed_mentions=_NO_MENTIONS)


class PickActions(TrackerActions):
    @discord.ui.button(label="Contact", custom_id="jobagent:contact", row=1)
    async def contact(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await _open_contact(interaction, self.db_path, self.settings, interaction.message.id)

    @discord.ui.button(label="Applied", style=discord.ButtonStyle.success, custom_id="jobagent:applied", row=0)
    async def applied(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await _record(interaction, self.db_path, interaction.message.id, "applied")

    @discord.ui.button(label="Skip", style=discord.ButtonStyle.secondary, custom_id="jobagent:skip", row=0)
    async def skip(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            "Choose a skip reason.",
            view=SkipReasons(self.db_path, self.settings, interaction.message.id),
            ephemeral=True,
        )

    @discord.ui.button(label="Later", style=discord.ButtonStyle.primary, custom_id="jobagent:later", row=0)
    async def later(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await _record(interaction, self.db_path, interaction.message.id, "later")

    @discord.ui.button(label="Rate", custom_id="jobagent:rate", row=1)
    async def rate(self, interaction, button):
        await interaction.response.send_modal(ScoreForm(self.db_path, self.settings, interaction.message.id))


class SkipReasons(discord.ui.View):
    def __init__(self, db_path: Path, settings: DiscordSettings, message_id: int) -> None:
        super().__init__(timeout=180)
        self.db_path = db_path
        self.settings = settings
        self.message_id = message_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _owner_only(interaction, self.settings)

    @discord.ui.select(
        placeholder="Reason for skipping",
        options=[discord.SelectOption(label=label, value=key) for key, label in _SKIP_REASONS.items()],
    )
    async def choose(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        reason = select.values[0]
        if reason == "other":
            await interaction.response.send_modal(SkipNote(self.db_path, self.settings, self.message_id))
        elif reason in _SKIP_REASONS:
            await _record(interaction, self.db_path, self.message_id, "skip", reason=reason)
        else:
            await interaction.response.send_message("Choose one of the listed skip reasons.", ephemeral=True)


class SkipNote(discord.ui.Modal, title="Other skip reason"):
    note = discord.ui.TextInput(label="Reason", style=discord.TextStyle.paragraph, max_length=500)

    def __init__(self, db_path: Path, settings: DiscordSettings, message_id: int) -> None:
        super().__init__(timeout=180)
        self.db_path = db_path
        self.settings = settings
        self.message_id = message_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _owner_only(interaction, self.settings)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        note = self.note.value.strip()
        if not note:
            await interaction.response.send_message("Enter a reason to skip this pick.", ephemeral=True)
            return
        await _record(interaction, self.db_path, self.message_id, "skip", reason="other", note=note[:500])


async def _record(
    interaction: discord.Interaction,
    db_path: Path,
    message_id: int,
    action: str,
    *,
    reason: str | None = None,
    note: str | None = None,
) -> None:
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        result = await asyncio.to_thread(
            save_discord_feedback,
            db_path,
            message_id=str(message_id),
            interaction_id=str(interaction.id),
            action=action,
            reason=reason,
            note=note,
        )
    except sqlite3.Error:
        await interaction.edit_original_response(content="The job database could not save feedback. Please try again.")
        raise
    if result is None:
        reply = "This message is not linked to a saved daily pick."
    else:
        recorded, created = result
        label = _ACTION_LABELS[recorded]
        reply = f"Saved as {label}." if created else f"Already recorded as {label}."
    await interaction.edit_original_response(content=reply)


def _review_source(item):
    if urlsplit(item.url).hostname == "himalayas.app":
        return "Source · [Himalayas](https://himalayas.app)"
    return ""


def _review_embed(item):
    if item.done:
        color = discord.Color.light_grey() if item.passed else discord.Color.green()
        description = f"**{item.status}** · Practice #{item.slot}"
        if item.location.strip():
            description += f" · {_display(item.location, 180)}"
    else:
        color = discord.Color.blurple()
        description = "\n".join([
            f"**Practice #{item.slot}** · Unrated",
            _display(item.location, 180), "", posting_preview(item.raw_text), "",
            "**Full posting** opens the saved description here, even if the job closed.",
            "Rate the work and résumé fit separately. Ignore pay, location and whether you would apply.",
        ])
    if source := _review_source(item):
        description += "\n" + source
    return discord.Embed(
        title=f"{_display(item.company, 80)} · {_display(item.title, 170)}",
        description=description, color=color,
    ).set_footer(text=f"Job Agent · {item.day} · Blind review {item.job_id}")


async def _refresh_review_card(message, path, settings, synced):
    # Always resolve the original channel receipt, never the private posting or modal reply.
    item = await asyncio.to_thread(reviews.by_message, path, message.id)
    if not item or not message.embeds or not message.embeds[0]:
        return
    old, new = message.embeds[0], _review_embed(item)
    if old.footer.text != new.footer.text or old.url not in (None, item.url):
        return
    controls = {getattr(b, "custom_id", None) for row in message.components for b in getattr(row, "children", ())}
    if (old.url or old.description != new.description
            or not {"jobagent:review:live", "jobagent:review:resume"}.issubset(controls)):
        await message.edit(embed=new, view=ReviewActions(path, settings, item=item), allowed_mentions=_NO_MENTIONS)
    synced[message.id] = item.done


async def deliver_reviews(channel, path, settings, items, bot_id, *, synced=None):
    """Reconcile the day's blind cards independently of picks and their receipts."""
    if channel.id != settings.review_channel_id or channel.id in (settings.channel_id, settings.board_channel_id):
        raise ValueError("Use the configured separate review channel.")
    pending = [item for item in items if not item.receipt and not item.done]
    if not pending:
        return 0
    previous = {}
    async for msg in _history_since_day(channel, pending[0].day):
        if msg.author.id == bot_id and msg.embeds:
            previous[msg.embeds[0].footer.text] = msg

    sent = 0
    for item in pending:
        embed = _review_embed(item)
        marker = embed.footer.text
        msg = previous.get(marker)
        if msg is None or msg.embeds[0].url not in (None, item.url):
            msg = await channel.send(embed=embed, view=ReviewActions(path, settings),
                                     nonce=_nonce(channel.id, marker), allowed_mentions=_NO_MENTIONS)
            if synced is not None:
                synced[msg.id] = item.done
            sent += 1
        await asyncio.to_thread(reviews.link, path, item.job_id, msg.id)
        if msg.embeds[0].url:
            await _refresh_review_card(msg, path, settings, synced if synced is not None else {})
    return sent


async def _review_reply(interaction, result, view=None, *, card=None, path=None, settings=None):
    await interaction.edit_original_response(content=result, allowed_mentions=_NO_MENTIONS, view=view)
    client = getattr(interaction, "client", None)
    if card is not None:
        try:
            await _refresh_review_card(card, path, settings, getattr(client, "_review_synced", {}))
        except (discord.DiscordException, OSError, sqlite3.Error) as error:
            # The SQLite answer is durable. A cosmetic edit must never block the next set.
            logging.getLogger(__name__).warning("Review marker will retry (%s).", type(error).__name__)
    # In a persistent service reconcile just the review queue immediately. The
    # regular scheduled check still handles restarts and terminal ratings.
    refill = getattr(client, "review_changed", None)
    if refill is not None:
        await refill()


class RequirementPanel(discord.ui.View):
    """Ephemeral, owner-only. The persistent card reopens the next unanswered line."""

    def __init__(self, path, settings, check, *, options=None, page=0, selected=None):
        super().__init__(timeout=900)
        self.path, self.settings, self.check = path, settings, check
        self.selected = selected
        self.options, self.page = options, page
        if options:
            self.remove_item(self.show)
            choices = [discord.SelectOption(label=_display(key, 90), description=_display(text, 95),
                                            value=key_hash, default=key_hash == selected)
                       for key_hash, key, text in options[page*25:page*25+25]]
            select = discord.ui.Select(placeholder="Optional · pick the strongest bullet", options=choices, row=2)
            select.callback = self.choose
            self.add_item(select)
            self.picker = select
            self.previous.disabled = not page
            self.more.disabled = (page+1)*25 >= len(options)
        else:
            self.remove_item(self.previous)
            self.remove_item(self.more)
        if check["position"] <= 1:
            self.remove_item(self.back)

    async def interaction_check(self, interaction):
        if not await _owner_only(interaction, self.settings, review=True):
            return False
        if interaction.extras.get(_CHECK_CLAIM):
            return False
        interaction.extras[_CHECK_CLAIM] = True
        # Acknowledge the button before any SQLite or résumé work. A component
        # defer without thinking=True keeps the original private panel as the target.
        await interaction.response.defer()
        return True

    def content(self):
        c = self.check
        saved = f" · saved {c['answer']}" if c["answer"] else ""
        proof = " · bullet selected" if self.selected else ""
        return (f"**{_display(c['title'], 100)} · {c['kind'].title()} · check {c['position']}/{c['total']}**{saved}{proof}\n"
                f"“{_display(c['requirement'], 1400)}”\n"
                "How well does your résumé document this? Partial includes transferable experience. "
                "Missing means no evidence. Skip if unsure. Bad line removes an irrelevant prompt.")

    async def update(self, interaction, view=None, text=None):
        await interaction.edit_original_response(content=text or view.content(), view=view,
                                                  allowed_mentions=_NO_MENTIONS)

    def redraw(self, **kwargs):
        return RequirementPanel(self.path, self.settings, self.check, options=self.options, **kwargs)

    async def choose(self, interaction):
        await self.update(interaction, self.redraw(page=self.page, selected=self.picker.values[0]))

    async def save(self, interaction, verdict):
        try:
            evidence = self.selected if verdict in ("supported", "partial") else None
            await asyncio.to_thread(annotations.answer, self.path, self.check, verdict, evidence)
            current = await asyncio.to_thread(annotations.panel, self.path, self.check["job_id"])
            if (not current and verdict != "irrelevant" and self.check["answer"]
                    and self.check["position"] < self.check["total"]):
                current = await asyncio.to_thread(annotations.panel, self.path, self.check["job_id"],
                                                  position=self.check["position"] + 1)
        except (OSError, sqlite3.Error, ValueError) as exc:
            return await self.update(interaction, text=str(exc) if type(exc) is ValueError else
                                     "Could not confirm this check. Your job rating is saved. Reopen Pending checks.")
        if current:
            await self.update(interaction, RequirementPanel(self.path, self.settings, current))
        elif verdict == "irrelevant":
            await self.update(interaction, text="Line set aside. No remaining checks. Your job rating is unchanged.")
        else:
            await self.update(interaction, text="Checks saved. Use Requirements on the card to review or edit.")

    @discord.ui.button(label="Supported", style=discord.ButtonStyle.success, row=0)
    async def supported(self, interaction, button):
        await self.save(interaction, "supported")

    @discord.ui.button(label="Partial", style=discord.ButtonStyle.primary, row=0)
    async def partial(self, interaction, button):
        await self.save(interaction, "partial")

    @discord.ui.button(label="Missing", row=0)
    async def missing(self, interaction, button):
        await self.save(interaction, "missing")

    @discord.ui.button(label="Skip", row=0)
    async def skip(self, interaction, button):
        await self.save(interaction, "skip")

    @discord.ui.button(label="Bad line", row=0)
    async def irrelevant(self, interaction, button):
        await self.save(interaction, "irrelevant")

    @discord.ui.button(label="Show résumé excerpts", row=1)
    async def show(self, interaction, button):
        try:
            options = await asyncio.to_thread(annotations.options, self.path, self.check["requirement"])
        except (ValueError, OSError):
            await self.update(interaction, self.redraw(), text=(
                "Could not load résumé excerpts. You can still answer without linking.\n" + self.content()))
            return
        await self.update(interaction, RequirementPanel(self.path, self.settings, self.check, options=options))

    @discord.ui.button(label="Previous bullets", row=1)
    async def previous(self, interaction, button):
        await self.update(interaction, self.redraw(page=self.page-1))

    @discord.ui.button(label="More bullets", row=1)
    async def more(self, interaction, button):
        await self.update(interaction, self.redraw(page=self.page+1))

    @discord.ui.button(label="Back", row=1)
    async def back(self, interaction, button):
        try:
            c = await asyncio.to_thread(annotations.panel, self.path, self.check["job_id"],
                                        position=self.check["position"]-1)
        except sqlite3.Error:
            c = None
        if c:
            await self.update(interaction, RequirementPanel(self.path, self.settings, c))
        else:
            await self.update(interaction, text="Reopen Requirements on the original card.")



class ReviewScore(discord.ui.Modal, title="Rate this example"):
    work = discord.ui.TextInput(label="Interest in the work (1–10)", max_length=2)
    fit = discord.ui.TextInput(label="Documented résumé fit (1–10)", max_length=2)
    note = discord.ui.TextInput(label="Decisive evidence or gap (optional)", required=False, max_length=400,
                                placeholder="One sentence. Leave out private details.")

    def __init__(self, path, settings, job_id, card, *, editing=None):
        super().__init__(timeout=600)
        self.path, self.settings, self.job_id = path, settings, job_id
        self.card, self.editing = card, editing
        if editing is not None:
            self.title = "Edit saved rating"
            self.work.default, self.fit.default, self.note.default = map(str, editing)

    async def interaction_check(self, interaction):
        return await _owner_only(interaction, self.settings, review=True)

    async def on_submit(self, interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            result = await asyncio.to_thread(reviews.record, self.path, self.job_id,
                                             int(self.work.value), int(self.fit.value), self.note.value,
                                             editing=self.editing)
        except ValueError:
            result = "Use two whole numbers from 1 to 10."
        except sqlite3.Error:
            result = "Could not save this review. Please try again."
        view = None
        if result.startswith("Saved ·"):
            try:
                check = await asyncio.to_thread(annotations.panel, self.path, self.job_id)
                if check:
                    view = RequirementPanel(self.path, self.settings, check)
                    result += "\n\n" + view.content()
            except sqlite3.Error:
                result += " Reopen Requirements to continue."
        await _review_reply(interaction, result, view, card=self.card, path=self.path, settings=self.settings)


class FindPosting(discord.ui.Modal, title="Find in saved posting"):
    term = discord.ui.TextInput(label="Word or phrase", placeholder="e.g. Python", max_length=80)

    def __init__(self, reader):
        super().__init__(timeout=300)
        self.reader = reader

    async def interaction_check(self, interaction):
        return await self.reader.interaction_check(interaction)

    async def on_submit(self, interaction):
        term = escape(self.term.value.strip())
        if term:
            for i, page in enumerate(self.reader.tabs["All"]):
                match = re.search(re.escape(term), page, re.I)
                if match:
                    await self.reader.show(interaction, i, tab="All", match=match)
                    return
        await interaction.response.send_message("No match in the saved text. Try a shorter word.", ephemeral=True)


class PostingPages(discord.ui.View):
    """An owner-only copy of the complete stored text even if the original link expires."""
    def __init__(self, path, item, settings, card, *, notice="", destination=None):
        super().__init__(timeout=900)
        self.path, self.job_id = path, item.job_id
        self.settings = settings
        self.card, self.done = card, item.done
        if item.done:
            self.rate.label = "Passed" if item.passed else "Edit rating"
            self.rate.disabled = item.passed
            self.rate.style = discord.ButtonStyle.secondary
        self.title = f"{_display(item.company, 80)} · {_display(item.title, 170)}"
        self.source, self.notice = _review_source(item), notice
        self.pages, sections = posting_pages(item.raw_text)
        self.tabs = {"All": self.pages, **sections}
        self.tab = "All"
        self.index = 0
        if len(self.pages) == 1:
            self.remove_item(self.back)
            self.remove_item(self.forward)
        if sections:
            for name in self.tabs:
                button = discord.ui.Button(label=name, row=0)
                button.callback = partial(self.show, index=0, tab=name)
                self.add_item(button)
        if destination:
            self.add_item(discord.ui.Button(label="Open employer posting", url=destination, row=1))

    async def interaction_check(self, interaction):
        return await _owner_only(interaction, self.settings, review=True)

    def page(self, match=None):
        self.back.disabled = self.index == 0
        self.forward.disabled = self.index == len(self.pages) - 1
        for button in self.children:
            if button.label in self.tabs:
                button.style = (discord.ButtonStyle.primary if button.label == self.tab
                                else discord.ButtonStyle.secondary)
        body = self.pages[self.index]
        if match:
            body = body[:match.start()] + "**" + match.group() + "**" + body[match.end():]
        text = "\n\n".join(s for s in (self.notice, body, self.source) if s)
        return discord.Embed(title=self.title, description=text, color=discord.Color.blurple()).set_footer(
            text=f"Saved posting · {self.tab} · Page {self.index + 1} of {len(self.pages)}")

    async def show(self, interaction, index, *, tab=None, match=None):
        if tab:
            self.tab, self.pages = tab, self.tabs[tab]
        self.index = min(max(0, index), len(self.pages) - 1)
        await interaction.response.edit_message(embed=self.page(match), view=self, allowed_mentions=_NO_MENTIONS)

    @discord.ui.button(label="Find", row=0)
    async def find(self, interaction, button):
        await interaction.response.send_modal(FindPosting(self))

    @discord.ui.button(label="Previous", row=1)
    async def back(self, interaction, button):
        await self.show(interaction, self.index - 1)

    @discord.ui.button(label="Next", row=1)
    async def forward(self, interaction, button):
        await self.show(interaction, self.index + 1)

    @discord.ui.button(label="Rate", style=discord.ButtonStyle.primary, row=1)
    async def rate(self, interaction, button):
        current = await asyncio.to_thread(reviews.answer, self.path, self.job_id)
        if (current is not None) != self.done or (current is not None and current[0] is None):
            await interaction.response.send_message("Already reviewed. Reopen Full posting for the latest status.",
                                                    ephemeral=True)
            return
        await interaction.response.send_modal(ReviewScore(self.path, self.settings, self.job_id, self.card,
                                                          editing=current))


class ReviewActions(discord.ui.View):
    def __init__(self, path, settings, *, item=None):
        super().__init__(timeout=None)
        self.path, self.settings = path, settings
        if item and item.done:
            self.rate.disabled = True
            self.rate.label = item.status
            self.rate.style = discord.ButtonStyle.secondary if item.passed else discord.ButtonStyle.success
            self.remove_item(self.pass_review)
            self.requirements.disabled = item.passed

    async def interaction_check(self, interaction):
        if not await _owner_only(interaction, self.settings, review=True):
            return False
        return interaction.message is not None

    async def example(self, interaction, *, defer=False):
        if defer:
            await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            item = await asyncio.to_thread(reviews.by_message, self.path, interaction.message.id)
        except sqlite3.Error:
            error = "Could not open this example. Please retry in a moment."
            item = None
        else:
            error = "This example is not linked yet. Please retry later."
        if not item:
            if defer:
                await interaction.edit_original_response(content=error)
            else:
                await interaction.response.send_message(error, ephemeral=True)
        return item

    @discord.ui.button(label="Full posting", style=discord.ButtonStyle.primary, custom_id="jobagent:review:read", row=0)
    async def read(self, interaction, button):
        if item := await self.example(interaction, defer=True):
            view = PostingPages(self.path, item, self.settings, interaction.message)
            await interaction.edit_original_response(embed=view.page(), view=view, allowed_mentions=_NO_MENTIONS)

    @discord.ui.button(label="Check live link", custom_id="jobagent:review:live", row=1)
    async def live(self, interaction, button):
        if not (item := await self.example(interaction, defer=True)):
            return
        cache = getattr(getattr(interaction, "client", None), "_review_links", {})
        now = datetime.now(UTC).timestamp()
        until, result = cache.get(item.job_id, (0, None))
        if until <= now:
            try:
                result = await asyncio.wait_for(asyncio.to_thread(reviews.employer_page, self.path, item), timeout=10)
            except (sqlite3.Error, OSError, ValueError):
                result = None
            until = now + (600 if result and result.status == "active" else 60)
            if result and result.valid_until is not None:
                until = min(until, result.valid_until)
            cache[item.job_id] = until, result
        destination = None
        if result and result.status == "active" and until > datetime.now(UTC).timestamp():
            destination = result.destination
            notice = "Matching live page found. The text below is the saved copy for rating."
        elif result and result.status == "closed":
            notice = "The posting appears closed. You can still rate this saved copy."
        else:
            notice = "Couldn’t verify an employer page. You can rate this saved copy."
        view = PostingPages(self.path, item, self.settings, interaction.message,
                            notice=notice, destination=destination)
        await interaction.edit_original_response(embed=view.page(), view=view, allowed_mentions=_NO_MENTIONS)

    @discord.ui.button(label="Rate", style=discord.ButtonStyle.primary, custom_id="jobagent:review:rate", row=0)
    async def rate(self, interaction, button):
        if item := await self.example(interaction):
            if item.done:
                reply = "Already passed." if item.passed else "Already rated. Use Full posting to edit."
                await interaction.response.send_message(reply, ephemeral=True)
                return
            await interaction.response.send_modal(ReviewScore(self.path, self.settings, item.job_id,
                                                              interaction.message))

    @discord.ui.button(label="Resume", custom_id="jobagent:review:resume", row=0)
    async def resume(self, interaction, button):
        if not await self.example(interaction):
            return
        cards = await asyncio.to_thread(reviews.linked_cards, self.path)
        pending = [(mid, day, slot) for mid, (day, slot, done) in cards.items() if not done]
        if pending:
            mid, day, slot = pending[0]
            url = interaction.channel.get_partial_message(mid).jump_url
            reply = f"[Continue at Practice #{slot} · {day}]({url}) · {len(pending)} unrated"
        else:
            reply = "All posted cards reviewed. Use Pending checks for optional follow-ups."
        await interaction.response.send_message(reply, ephemeral=True)

    async def open_checks(self, interaction, *, pending):
        item = await self.example(interaction, defer=True)
        if not item:
            return
        try:
            if pending:
                check = await asyncio.to_thread(annotations.pending, self.path)
            else:
                check = await asyncio.to_thread(annotations.panel, self.path, item.job_id, manual=True)
        except (ValueError, sqlite3.Error) as exc:
            error = str(exc) if isinstance(exc, ValueError) else "Could not open checks. Please try again."
            await interaction.edit_original_response(content=error, allowed_mentions=_NO_MENTIONS)
            return
        if check:
            view = RequirementPanel(self.path, self.settings, check)
            await interaction.edit_original_response(content=view.content(), view=view, allowed_mentions=_NO_MENTIONS)
        else:
            await interaction.edit_original_response(content="No outstanding checks. Use Requirements to edit a card.")

    @discord.ui.button(label="Requirements", custom_id="jobagent:review:checks", row=1)
    async def requirements(self, interaction, button):
        await self.open_checks(interaction, pending=False)

    @discord.ui.button(label="Pending checks", custom_id="jobagent:review:pending", row=1)
    async def pending_checks(self, interaction, button):
        await self.open_checks(interaction, pending=True)

    @discord.ui.button(label="Keep going", custom_id="jobagent:review:more", row=1)
    async def extend_today(self, interaction, button):
        if not await self.example(interaction, defer=True):
            return
        day = datetime.now(self.settings.zone).date().isoformat()
        if await asyncio.to_thread(reviews.extend, self.path, day):
            await _review_reply(interaction, "More sets enabled for today. Finish the current five to continue.")
        else:
            await interaction.edit_original_response(content=(
                f"Sets refill automatically through {reviews.DAILY_TARGET} independent ratings today. "
                f"Use Keep going then to continue up to {reviews.GOAL} total."))

    @discord.ui.button(label="Can't judge", custom_id="jobagent:review:pass", row=0)
    async def pass_review(self, interaction, button):
        if item := await self.example(interaction, defer=True):
            try:
                result = await asyncio.to_thread(reviews.record, self.path, item.job_id)
            except sqlite3.Error:
                result = "Could not save your response. Please try again."
            await _review_reply(interaction, result, card=interaction.message, path=self.path, settings=self.settings)
