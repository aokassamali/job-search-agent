import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from hashlib import blake2s
import logging
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import discord

from jobagent import applications
from jobagent.db import (
    link_pick_message, link_stretch_message, save_discord_feedback, stretch_receipts, superseded_pick_deliveries,
)
from jobagent.pipeline import contacts
from jobagent.pipeline.filters import load_filter_policy
from jobagent.pipeline.selection import DailySelection, Pick, delivery_picks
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


@dataclass(frozen=True)
class DiscordSettings:
    token: str = field(repr=False)
    owner_id: int
    channel_id: int
    board_channel_id: int | None = None
    zone: ZoneInfo = ZoneInfo("America/Los_Angeles")


def load_discord_settings(environ: Mapping[str, str]) -> DiscordSettings:
    token = environ.get("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        raise ValueError("Set DISCORD_BOT_TOKEN in .env and run with uv run --env-file .env.")
    daily = _discord_id(environ, "DISCORD_DAILY_CHANNEL_ID")
    board = _discord_id(environ, "DISCORD_BOARD_CHANNEL_ID") if environ.get("DISCORD_BOARD_CHANNEL_ID", "").strip() else None
    if board == daily:
        raise ValueError("Use a separate status channel for DISCORD_BOARD_CHANNEL_ID or leave it empty.")
    return DiscordSettings(token, _discord_id(environ, "DISCORD_OWNER_ID"), daily, board)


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
        self.selection = selection
        self.delivered = delivered or {}

    async def setup_hook(self) -> None:
        if self.application and self.application.interactions_endpoint_url:
            raise ValueError("Clear Interactions Endpoint URL in the Discord Developer Portal to receive button clicks.")
        self.add_view(PickActions(self.db_path, self.settings))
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

    sent = 0
    for marker, pick in current.items():
        linked = delivered.get(pick.job_id)
        message = await _pick_message(channel, recent.get(marker), linked, marker, pick.url, bot_id)
        embed = _pick_embed(pick, marker, stretch=marker in stretches)
        show_contact = bool(pick.outreach and marker not in stretches and contacts.configured())
        view = PickActions(db_path, settings)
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
    previous_summary = recent.get(summary_key)
    if previous_summary is not None:
        if previous_summary.embeds[0].description != summary.description or _needs_tracker(previous_summary):
            await previous_summary.edit(embed=summary, view=TrackerActions(db_path, settings), allowed_mentions=_NO_MENTIONS)
    elif not count:
        await channel.send(embed=summary, view=TrackerActions(db_path, settings),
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


async def _owner_only(interaction: discord.Interaction, settings: DiscordSettings) -> bool:
    if interaction.user.id == settings.owner_id and interaction.channel_id == settings.channel_id:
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
        if not entries:
            await interaction.edit_original_response(content="No applications yet. Use Applied or Log links after applying.")
            return
        view = ApplicationHistory(self.settings, entries)
        await interaction.edit_original_response(content=view.page(), view=view if len(entries) > 5 else None,
                                                 allowed_mentions=_NO_MENTIONS)


class ContactReceipt(discord.ui.View):
    def __init__(self, db_path, settings, message_id, profile):
        super().__init__(timeout=600)
        self.db_path, self.settings, self.message_id, self.profile = db_path, settings, message_id, profile

    async def interaction_check(self, interaction):
        return await _owner_only(interaction, self.settings)

    @discord.ui.button(label="Mark contacted", style=discord.ButtonStyle.success)
    async def record(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            saved = await asyncio.to_thread(contacts.mark_contacted, self.db_path, self.message_id, self.profile)
            note = "Contact recorded. No message was sent." if saved else "Already marked or the suggestion changed."
        except OSError:
            note = "Could not lock the local database."
        except sqlite3.Error:
            note = "Could not save this contact."
        await interaction.edit_original_response(content=note, allowed_mentions=_NO_MENTIONS)


class PickActions(TrackerActions):
    @discord.ui.button(label="Contact", custom_id="jobagent:contact", row=1)
    async def contact(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        mid = interaction.message.id
        view = None
        try:
            lead, = await asyncio.to_thread(contacts.research, self.db_path, [mid], self.settings.zone)
            parts = [lead.note]
            if lead.profile:
                parts.extend([f"**{_display(lead.name, 85)}** · {_display(lead.role, 150)}",
                              f"Profile ({lead.sources}) · <{lead.profile}>",
                              f"Provider-verified work email · {lead.email}" if lead.email else "No verified work email.",
                              lead.angle, "Review the profile before contacting. You send any message yourself."])
                view = ContactReceipt(self.db_path, self.settings, mid, lead.profile)
            if lead.issues:
                parts.append(lead.issues)
            content = "\n".join(parts)
        except Exception:
            content = "Contact research unavailable. Your job and application status are unchanged."
        await interaction.edit_original_response(content=content, view=view, allowed_mentions=_NO_MENTIONS)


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
