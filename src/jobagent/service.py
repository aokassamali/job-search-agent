import asyncio
from dataclasses import replace
from datetime import UTC, datetime
import logging
import os

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from jobagent.discord_bot import JobAgentBot, load_discord_settings
from jobagent.pipeline.selection import delivery_picks
from jobagent.scheduler import Pipeline, scheduler_lock


async def _tick(pipeline, get_bot, board_enabled):
    async def deliver(now):
        bot = await get_bot()
        selection, linked = await asyncio.to_thread(delivery_picks, pipeline.db, pipeline.config, now=now,
                                                   target_companies={b.name for b in pipeline.boards})
        return await bot.send_selection(selection, linked)

    async def report(day, summary, linked):
        bot = await get_bot()
        return await bot.send_health(day, summary, linked)

    return await pipeline.tick(deliver, report if board_enabled else None)


async def _run(pipeline: Pipeline, settings, once: bool) -> bool:
    board_enabled = settings.board_channel_id is not None
    if once:
        async with JobAgentBot(pipeline.db, settings) as bot:
            async def get_bot():
                if bot.user is None:
                    await bot.login(settings.token)
                return bot

            return await _tick(pipeline, get_bot, board_enabled)

    available = asyncio.Event()
    active = None

    async def get_bot():
        try:
            await asyncio.wait_for(available.wait(), timeout=10)
        except TimeoutError as error:
            raise ValueError("Discord is offline. Delivery will retry.") from error
        if active is None:
            raise ValueError("Discord disconnected. Delivery will retry.")
        return active

    scheduler = AsyncIOScheduler(timezone=pipeline.schedule.zone)
    # Reconcile the due local date immediately and after sleep, clock changes, or a restart.
    scheduler.add_job(_tick, "interval", minutes=1, args=(pipeline, get_bot, board_enabled),
                      next_run_time=datetime.now(UTC), coalesce=True, misfire_grace_time=None, max_instances=1)
    scheduler.start()
    try:
        while True:
            async with JobAgentBot(pipeline.db, settings) as bot:
                try:
                    await bot.login(settings.token)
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
    settings = replace(load_discord_settings(os.environ), zone=pipeline.schedule.zone)
    with scheduler_lock(pipeline.db):
        try:
            return asyncio.run(_run(pipeline, settings, once))
        except KeyboardInterrupt:
            return not once
