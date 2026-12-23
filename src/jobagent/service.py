import asyncio
from dataclasses import replace
from datetime import UTC, datetime
import logging
import os

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from jobagent.discord_bot import JobAgentBot, load_discord_settings
from jobagent.db import connect_db
from jobagent.pipeline import reviews
from jobagent.scheduler import Night, Pipeline, Result, scheduler_lock


async def _daily_reviews(pipeline, get_bot, *, clock=lambda: datetime.now(UTC)):
    # Run after the main receipts exist. This also catches a restart after the
    # morning post without revisiting the shortlist or backfilling old days.
    now = clock()
    local = now.astimezone(pipeline.schedule.zone)
    if local.time() < pipeline.schedule.post:
        return
    night = Night(pipeline.db, local.date(), clock)
    post = night.stages.get("post")
    if not post or post.status != "succeeded":
        return

    async def send(previous):
        try:
            with connect_db(pipeline.db, read_only=True) as db:
                before = reviews.latest_job(db)
            items = await asyncio.to_thread(reviews.batch, pipeline.db, pipeline.config, now=now)
            counts = {"examples": len(items), "new_messages": 0}
            if any(not item.done and not item.receipt for item in items):
                bot = await get_bot()
                counts["new_messages"] = await bot.send_reviews(items)
            elif all(item.done for item in items):
                counts["idle_at"] = before
            return Result(counts=counts)
        except Exception as error:
            # Do not put a provider response, job text or a secret in run history.
            return Result("failed", error=f"Review delivery failed ({type(error).__name__}). Check the review channel.")

    previous = night.stages.get("reviews")
    refresh = (previous is not None and previous.status == "succeeded"
               and reviews.refill_due(pipeline.db, local.date().isoformat(), previous.counts))
    return await night.step("reviews", send, refresh=refresh)


async def _tick(pipeline, get_bot, board_enabled, review_enabled=False):
    async def notify(now):
        bot = await get_bot()
        return await bot.send_daily(now)

    async def report(day, summary, linked):
        bot = await get_bot()
        return await bot.send_health(day, summary, linked)

    result = await pipeline.tick(notify, report if board_enabled else None)
    if review_enabled:
        await _daily_reviews(pipeline, get_bot)
    return result


async def _run(pipeline: Pipeline, settings, once: bool) -> bool:
    board_enabled = settings.board_channel_id is not None
    review_enabled = settings.review_channel_id is not None
    if once:
        async with JobAgentBot(pipeline.db, settings) as bot:
            async def get_bot():
                if bot.user is None:
                    await bot.login(settings.token)
                return bot

            return await _tick(pipeline, get_bot, board_enabled, review_enabled)

    available = asyncio.Event()
    active = None
    review_lock = asyncio.Lock()

    async def get_bot():
        try:
            await asyncio.wait_for(available.wait(), timeout=10)
        except TimeoutError as error:
            raise ValueError("Discord is offline. Notification will retry.") from error
        if active is None:
            raise ValueError("Discord disconnected. Notification will retry.")
        return active

    async def refill():
        # An owner click can coincide with a scheduled check or another click.
        async with review_lock:
            return await _daily_reviews(pipeline, get_bot)

    async def scheduled():
        await _tick(pipeline, get_bot, board_enabled)
        if review_enabled:
            await refill()
            if active is not None:
                await active.sync_review_cards()

    scheduler = AsyncIOScheduler(timezone=pipeline.schedule.zone)
    # Reconcile the due local date immediately and after sleep, clock changes, or a restart.
    scheduler.add_job(scheduled, "interval", minutes=1,
                      next_run_time=datetime.now(UTC), coalesce=True, misfire_grace_time=None, max_instances=1)
    scheduler.start()
    try:
        while True:
            async with JobAgentBot(pipeline.db, settings) as bot:
                try:
                    await bot.login(settings.token)
                    if review_enabled:
                        bot.review_changed = refill
                    active = bot
                    available.set()
                    await bot.connect(reconnect=True)
                except Exception as error:
                    logging.getLogger(__name__).warning("Discord connection failed (%s). Retrying in one minute.", type(error).__name__)
                finally:
                    available.clear()
                    active = None
            await asyncio.sleep(60)
    finally:
        scheduler.shutdown(wait=False)


def run_service(pipeline: Pipeline, *, once: bool) -> bool:
    from jobagent.review_web import service_site
    from jobagent.pipeline.filters import load_filter_policy
    policy = load_filter_policy(pipeline.config)
    settings = replace(load_discord_settings(os.environ), zone=pipeline.schedule.zone,
                       void_after_days=policy.void_after_days)
    from jobagent.followups import catch_up
    with scheduler_lock(pipeline.db), service_site(pipeline.db, pipeline.config, once=once) as web_practice:
        catch_up(pipeline.db, policy, datetime.now(UTC))
        if web_practice:
            settings = replace(settings, review_channel_id=None)
        try:
            return asyncio.run(_run(pipeline, settings, once))
        except KeyboardInterrupt:
            return not once
