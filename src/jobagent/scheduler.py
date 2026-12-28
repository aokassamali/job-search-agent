"""Reconcile the latest scheduled night against its durable SQLite checkpoints."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import ExitStack, asynccontextmanager, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
import json
from pathlib import Path
from time import monotonic
from zoneinfo import ZoneInfo

from jobagent import backups, outreach
from jobagent.backups import Settings as BackupSettings
from jobagent.db import SCORE_REVISION, connect_db, stage_lock
from jobagent.pipeline import company_sites, contacts
from jobagent.pipeline.discovery import excluded_count, fallback_settings, fetch_one_page, import_cached
from jobagent.pipeline.fetch import boards_for_night, fetch_sources
from jobagent.pipeline.filters import filter_session, load_filter_policy, schedule_timezone
from jobagent.pipeline.selection import (
    delivery_picks, save_delivery, select_daily, seat_tier, selection_pool, selection_rules, verified_near_misses, verify_finalists,
)
from jobagent.pipeline.ranking import ranking_note
from jobagent.pipeline.triage import RATING_OUTAGE, triage_database
from jobagent.providers import nemotron
from jobagent.pipeline import notes
from jobagent.sources import himalayas, nextplay
from jobagent.sources.boards import Board, nightly_board_limit
from jobagent.sources.hiringcafe_mcp import MAX_REQUESTS_PER_DAY, HiringCafeFeed, cafe_feeds


RETRY = timedelta(minutes=15)
CONTACT_WAIT = 60


@dataclass(frozen=True)
class Schedule:
    zone: ZoneInfo
    nightly: time
    post: time
    model_notes: bool = False
    backups: BackupSettings | None = None

    @classmethod
    def load(cls, path: Path):
        config = json.loads(path.read_text(encoding="utf-8"))
        zone = schedule_timezone(config)
        settings = config.get("schedule", {})
        try:
            nightly, post = (
                datetime.strptime(settings.get(key, default), "%H:%M").time()
                for key, default in (("nightly_at", "02:00"), ("post_at", "07:00"))
            )
        except (TypeError, ValueError) as error:
            raise ValueError("Use HH:MM for schedule.nightly_at and schedule.post_at.") from error
        if nightly >= post:
            raise ValueError("schedule.post_at must be later than schedule.nightly_at on the same day.")
        return cls(zone, nightly, post, config.get("selection", {}).get("notes") == "model", BackupSettings.load(config))

    def cycle(self, now: datetime) -> date:
        local = now.astimezone(self.zone)
        today = local.date()
        # Compare instants to keep a repeated local hour from going backwards.
        start = datetime.combine(today, self.nightly, self.zone).astimezone(UTC)
        return today if now.astimezone(UTC) >= start else today - timedelta(days=1)


@dataclass(frozen=True)
class Result:
    status: str = "succeeded"
    counts: dict = field(default_factory=dict)
    error: str | None = None


@dataclass(frozen=True)
class Stage(Result):
    started: str = ""
    finished: str | None = None

    def retry_due(self, now: datetime) -> bool:
        if self.status == "succeeded":
            return False
        return self.finished is None or now - datetime.fromisoformat(self.finished) >= RETRY


def read_stages(db: Path, day: date) -> dict[str, Stage]:
    with connect_db(db, read_only=True) as conn:
        rows = conn.execute(
            "SELECT kind, status, counts, error, started_at, finished_at FROM runs WHERE run_date = ? AND kind!='release-undecided'",
            (day.isoformat(),),
        )
        return {kind: Stage(status, json.loads(counts), error, start, end)
                for kind, status, counts, error, start, end in rows}


def scoring_failure(stages):
    for stage in stages.values():
        if reason := stage.counts.get("scoring_failure"):
            return f"New jobs weren't scored last night because {reason}."
    return ""


def empty_message(stages):
    """The same short delivery explanation on Discord and Today."""
    if failure := scoring_failure(stages):
        return failure
    timed_out = "rating timed out" in deferred_scores(stages).values()
    lines = ["Some ratings timed out." if timed_out else "No matches today."]
    if "post" in stages and (reason := stages["post"].counts.get("shortfall")):
        lines.append(reason)
    if deferred := sum(reason != "input too long" for reason in deferred_scores(stages).values()):
        label = "posting was" if deferred == 1 else "postings were"
        lines.append(f"{deferred} {label} deferred until the next nightly run.")
    return "\n".join(lines)


def deferred_scores(stages: dict[str, Stage]) -> dict[int, str]:
    """A posting that exhausted its attempts stays out of every remaining page this night."""
    return {
        int(job_id): reason
        for stage in stages.values()
        for job_id, reason in stage.counts.get("deferred_scores", {}).items()
    }


def discovery_summary(stages: dict[str, Stage]) -> str:
    """Report source activity without publishing API errors or source payloads."""
    sources = []
    if fetch := stages.get("fetch"):
        feeds = fetch.counts.get("sources", {})
        added = sum(item.get("inserted", 0) for item in feeds.values())
        sources.append(f"{fetch.counts.get('ok', 0)}/{len(feeds)} scheduled feeds, {added} added")
    if fallback := stages.get("fallback"):
        providers = fallback.counts.get("providers", {})
        for key, name in (("freehire", "FreeHire"), ("headcount", "Headcount")):
            if key in providers:
                detail = providers[key]
                requests = detail.get("requests", 0)
                if not requests and detail.get("error"):
                    sources.append(f"{name} unavailable (0 requests)")
                else:
                    sources.append(f"{name} {requests} requests, {detail.get('imported', 0)} added")
    return " · ".join(sources)


def scoring_summary(stages: dict[str, Stage]) -> str:
    """Count successful saves, including replacements that don't grow job_scores."""
    scoring = [stages[k].counts for k in ("local", "fallback", "triage") if k in stages]
    if not scoring:
        return ""
    if all("outcomes" in c for c in scoring):
        saved, rechecked, work, both = (sum(c["outcomes"][k] for c in scoring)
                                       for k in ("saved", "rechecked", "work", "both"))
        label = "score" if saved == 1 else "scores"
        return (f"{saved} {label} saved ({rechecked} rechecked) · {work} cleared work · "
                f"{both} cleared both cutoffs")
    # Older or partly upgraded runs recorded only the growth of the score table.
    snapshots = [c for c in scoring if "score_total" in c]
    scored = (max(c["score_total"] for c in snapshots) - min(c["baseline"] for c in snapshots)
              if snapshots else sum(c.get("scored", 0) for c in scoring))
    return f"{scored} newly scored"


@contextmanager
def scheduler_lock(db: Path, *, preview=False):
    # On WSL/Linux the kernel releases this lock even after SIGKILL.
    import fcntl
    import os

    path = db.with_suffix(".scheduler.lock")
    if path.is_symlink():
        raise ValueError("Unsafe scheduler lock.")
    if preview and not path.exists():
        yield
        return
    flags = os.O_RDONLY if preview else os.O_WRONLY | os.O_CREAT
    with os.fdopen(os.open(path, flags | os.O_NOFOLLOW, 0o600), "r" if preview else "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("The scheduler is already running for this database. Use jobagent status.") from error
        yield


class Night:
    def __init__(self, db: Path, day: date, clock: Callable[[], datetime]):
        self.db, self.day, self.clock = db, day, clock
        self.stages = read_stages(db, day)
        self.server = nemotron.worker
        self.timeouts = []
        self.retrying_timeout = any(s.counts.get("startup_error") == RATING_OUTAGE for s in self.stages.values())

    @asynccontextmanager
    async def reuse_server(self):
        """Start on the first real score. Release the GPU before the slower board fetch."""
        processes = ExitStack()
        original = self.server
        current = None

        def acquire(directory):
            nonlocal current
            if current is None:
                current = processes.enter_context(original(directory))
            return nullcontext(current)

        self.server = acquire
        try:
            yield
        finally:
            self.server = original
            await asyncio.to_thread(processes.close)

    def save(self, name: str, result: Result) -> Stage:
        old = self.stages.get(name)
        stamp = self.clock().astimezone(UTC).isoformat()
        stage = Stage(result.status, result.counts, result.error, old.started if old else stamp,
                      None if result.status == "running" else stamp)
        with connect_db(self.db) as conn:
            conn.execute("""
                INSERT INTO runs (kind, run_date, started_at, finished_at, status, counts, error)
                VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(kind, run_date) DO UPDATE SET
                    finished_at=excluded.finished_at, status=excluded.status, counts=excluded.counts, error=excluded.error
            """, (name, self.day.isoformat(), stage.started, stage.finished, stage.status,
                  json.dumps(stage.counts), stage.error))
        self.stages[name] = stage
        return stage

    async def step(self, name: str, action: Callable[[dict], Awaitable[Result]], *, refresh=False) -> Stage:
        old = self.stages.get(name)
        if old and not refresh and not old.retry_due(self.clock()):
            return old
        counts = old.counts if old else {}
        self.save(name, Result("running", counts))
        try:
            result = await action(counts)
        except Exception as error:
            # A failed external operation stays retryable. Process cancellation leaves "running".
            result = Result("failed", self.stages[name].counts, str(error) or type(error).__name__)
        return self.save(name, result)

    async def morning(self, config, zone, notify, *, target_companies=frozenset(), manual=False):
        """Share the same delivery and notification receipts with a concurrent manual post."""
        async def post(previous):
            now = self.clock()
            as_of = min(now, datetime.combine(self.day, time.max, zone))
            selection, _ = await asyncio.to_thread(delivery_picks, self.db, config, now=as_of, live_at=now,
                                                   target_companies=target_companies)
            counts = await asyncio.to_thread(save_delivery, self.db, selection, self.clock())
            return Result(counts=counts)

        async def prepare_contacts(previous):
            try:
                await asyncio.wait_for(asyncio.to_thread(contacts.warm, self.db, self.clock(), zone),
                                       timeout=CONTACT_WAIT)
            except Exception as error:
                return Result("partial", error=f"Contact lookup incomplete ({type(error).__name__}).")
            return Result()

        async def send(previous):
            message = await notify(self.clock())
            return Result(counts={"message": message})

        with ExitStack() as stack:
            await asyncio.to_thread(stack.enter_context, stage_lock(self.db, "delivery"))
            self.stages = read_stages(self.db, self.day)
            delivered = await self.step("post", post, refresh=manual)
            # A pre-27 post with a sent count already included Discord delivery.
            if delivered.status != "succeeded" or "sent" in delivered.counts:
                return delivered
            if notify is None or self.clock().astimezone(zone).date() != self.day:
                return delivered
            previous = self.stages.get("notify")
            if manual or not previous:
                await self.step("contacts", prepare_contacts, refresh=manual)
            if self.clock().astimezone(zone).date() != self.day:
                return delivered
            retry = manual and previous is not None and previous.status != "succeeded"
            return await self.step("notify", send, refresh=retry)


class Pipeline:
    def __init__(self, db: Path, config: Path, boards: list[Board], profile: Path, *,
                 enable_backups=False, board_file=None):
        self.db, self.config, self.boards, self.profile = db, config, boards, profile
        self.schedule = Schedule.load(config)
        self.backups = self.schedule.backups if enable_backups else None
        self.board_file = board_file
        self._archive_check = None
        self.local_first, self.request_limit = fallback_settings(config)
        self.policy, self.rules = load_filter_policy(config, db), selection_rules(config)

    async def fetch(self, counts: dict, day: date) -> Result:
        sources = {}
        pending = []
        boards = boards_for_night(self.db, self.boards, nightly_board_limit(self.config), day)
        feeds = [*boards, *cafe_feeds(self.config, day), *himalayas.feeds_for(self.config, day),
                 *nextplay.feeds_for(self.db, self.config)]
        for feed in feeds:
            saved = counts.get("sources", {}).get(feed.key)
            if saved and saved["ok"]:
                sources[feed.key] = saved
            else:
                pending.append(feed)
        for result in await asyncio.to_thread(fetch_sources, self.db, pending):
            feed = result.board
            previous = counts.get("sources", {}).get(feed.key, {})
            sources[feed.key] = {
                "name": feed.name, "ok": result.error is None, "fetched": result.fetched,
                "inserted": previous.get("inserted", 0) + result.inserted, "malformed": result.malformed,
                "unavailable": result.unavailable, "error": result.error,
            }
            if isinstance(feed, HiringCafeFeed):
                sources[feed.key].update(searches=result.searches, planned=len(feed.searches),
                                         distinct_ids=result.distinct_ids, pending=result.pending,
                                         requests_today=result.requests_today, request_limit=MAX_REQUESTS_PER_DAY,
                                         budget_deferred=result.budget_deferred, first_seen_that_day=result.first_seen_that_day)
            elif isinstance(feed, himalayas.HimalayasFeed):
                with connect_db(self.db, read_only=True) as conn:
                    pages, returned, inserted = conn.execute("""
                        SELECT COUNT(*), SUM(returned), SUM(inserted) FROM himalayas_pages
                        WHERE run_date=? AND phrase IN (SELECT value FROM json_each(?))
                    """, (day.isoformat(), json.dumps(feed.phrases))).fetchone()
                sources[feed.key].update(pages=pages, fetched=returned or 0, inserted=inserted or 0,
                                         budget_deferred=result.budget_deferred)
            elif isinstance(feed, nextplay.Feed):
                sources[feed.key].update(pages=result.searches, distinct_ids=result.distinct_ids,
                                         pending=result.pending, requests_today=result.requests_today,
                                         budget_deferred=result.budget_deferred, new_eligible=result.new_eligible)
        ok = sum(source["ok"] for source in sources.values())
        # An optional login or schema issue must never hold up the morning digest.
        required_failed = any(not v["ok"] for k, v in sources.items() if k != nextplay.Feed.key)
        status = "succeeded" if not required_failed else "partial" if ok else "failed"
        errors = [f"{s['name']} ({s['error']})" for s in sources.values() if not s["ok"]]
        return Result(status, {"sources": sources, "ok": ok}, ", ".join(errors) or None)

    def score_count(self) -> int:
        with connect_db(self.db, read_only=True) as conn:
            return conn.execute("SELECT COUNT(*) FROM job_scores WHERE score_revision=?", (SCORE_REVISION,)).fetchone()[0]

    def vacancies(self, as_of, *, fresh_only=False):
        policy = self.policy.for_database(self.db)
        with connect_db(self.db, read_only=True) as conn:
            ranks, qualified, _, _ = selection_pool(conn, policy, self.rules, as_of)
        if fresh_only:
            qualified = [r for r in qualified if seat_tier(r, as_of, self.policy.timezone) <= 0]
        return max(0, len(ranks) - len(qualified)), min(len(ranks), len(qualified))

    async def triage(self, night: Night, previous: dict, sources: int, inserted: int,
                     as_of: datetime, stage="triage") -> Result:
        baseline = previous.get("baseline")
        if baseline is None:
            baseline = self.score_count()
        counts = {**previous, "sources": sources, "inserted": inserted, "baseline": baseline}
        if "baseline" not in previous:
            counts["outcomes"] = dict(saved=0, rechecked=0, work=0, both=0)
        elif "outcomes" in previous:
            counts["outcomes"] = previous["outcomes"].copy()
        counts.pop("startup_error", None)
        night.save(stage, Result("running", counts))

        def record_score(rechecked, cleared_work, fit, conn):
            # Commit these counters with the score. An interrupted stage can resume
            # even when a replacement did not increase the size of job_scores.
            if "outcomes" in counts:
                outcomes = counts["outcomes"].copy()
                outcomes["saved"] += 1
                outcomes["rechecked"] += rechecked
                outcomes["work"] += cleared_work
                outcomes["both"] += cleared_work and fit >= self.rules.fit
                conn.execute("UPDATE runs SET counts=json_set(counts, '$.outcomes', json(?)) WHERE run_date=? AND kind=?",
                             (json.dumps(outcomes), night.day.isoformat(), stage))
                counts["outcomes"] = outcomes

        def record_deferred(job_id, reason):
            # The per-job progress checkpoint below includes this ID, even across restarts.
            counts.setdefault("deferred_scores", {})[str(job_id)] = reason

        prior_timeouts = len(night.timeouts)

        def record_calls(calls, invalid):
            counts.update(calls=previous.get("calls", 0) + calls, invalid=previous.get("invalid", 0) + invalid)
            if len(night.timeouts) > prior_timeouts:
                counts["timeouts"] = previous.get("timeouts", 0) + len(night.timeouts) - prior_timeouts
            night.save(stage, Result("running", counts))

        started = monotonic()
        fresh_only = self.local_first and stage in ("local", "fallback")
        try:
            run = await asyncio.to_thread(
                triage_database, self.db, self.config, self.profile, now=as_of, server=night.server, fresh_only=fresh_only,
                report_calls=record_calls, report_score=record_score,
                skip_ids=deferred_scores(night.stages), report_deferred=record_deferred, run_timeouts=night.timeouts,
            )
            # Give later sources a chance to supply work. An empty retry cannot prove recovery.
            if run.queued > len(night.timeouts) - prior_timeouts:
                night.retrying_timeout = False
            elif night.retrying_timeout and (stage == "triage" or run.capped):
                raise nemotron.Unavailable(RATING_OUTAGE)
        except nemotron.Unavailable as exc:
            counts.update(startup_error=str(exc), shortlist_full=False)
            return Result("failed", counts, str(exc))
        counts["scoring_ms"] = previous.get("scoring_ms", 0) + round((monotonic() - started) * 1000)
        total_scores = self.score_count()
        pending = len(run.failed)
        counts["capped"] = run.capped
        counts["overlong"] = previous.get("overlong", 0) + run.deferred
        counts.update(scored=total_scores - baseline, score_total=total_scores, pending=pending, shortlist_full=run.shortlist_full,
                      calls=previous.get("calls", 0) + run.calls, invalid=previous.get("invalid", 0) + run.invalid)
        if self.local_first and not run.capped:
            counts["shortlist_full"] = self.vacancies(as_of, fresh_only=fresh_only)[0] == 0
        retry = pending and not counts["shortlist_full"]
        return Result("partial" if retry else "succeeded", counts,
                      f"{pending} postings still need a score" if retry else None)

    async def cached_triage(self, night, previous, as_of, stage):
        added = await asyncio.to_thread(import_cached, self.db, self.config, as_of)
        counts = {**previous, "imported": previous.get("imported", 0) + added}
        return await self.triage(night, counts, 0, counts["imported"], as_of, stage)

    async def fill_shortlist(self, night, previous, as_of):
        # Recover a page saved before a stop, even if its provider already spent its daily budget.
        score = await self.cached_triage(night, previous, as_of, "fallback")
        counts = score.counts
        providers = counts.setdefault("providers", {})
        active = [p for p in ("freehire", "headcount") if not providers.get(p, {}).get("finished")]
        while active and score.status == "succeeded" and not counts["shortlist_full"] and not counts.get("capped"):
            source = active.pop(0)
            page = await asyncio.to_thread(fetch_one_page, self.db, self.config, source, night.day, self.request_limit)
            entry = providers.setdefault(source, {"rows": 0, "imported": 0})
            entry.update(requests=page.get("requests_tonight", entry.get("requests", 0)),
                         rows=entry["rows"] + page.get("rows_returned", 0))
            batches = page.get("batches", [])
            if page["status"] != "ok" or not batches:
                entry["finished"] = page["status"] in {"ok", "key needed"} or bool(page.get("deferred"))
                entry["error"] = page.get("error") or ("HEADCOUNT_LABS_API_KEY missing" if page["status"] == "key needed" else None)
                continue
            entry.update(error=None, finished=entry["requests"] + 2 > self.request_limit)
            ids = batches[0].get("ids", [])
            added = await asyncio.to_thread(import_cached, self.db, self.config, as_of, source, ids)
            entry["imported"] += added
            if batches[0].get("status") == "recent sample":
                entry.update(recent_rows=batches[0]["returned"], recent_imported=added,
                             recent_truncated=batches[0]["truncated"])
            counts["imported"] += added
            night.save("fallback", Result("running", counts))
            if ids:
                score = await self.triage(night, counts, 0, counts["imported"], as_of, "fallback")
                counts = score.counts
            if not entry["finished"]:
                active.append(source)
        if score.status != "succeeded":
            return score
        failures = [f"{name}: {entry['error']}" for name, entry in providers.items()
                    if entry.get("error") and not entry.get("finished")]
        if failures and not counts["shortlist_full"]:
            return Result("partial", counts, ", ".join(failures))
        return Result(counts=counts)

    async def prepare(self, night, as_of):
        supplemental = None
        if self.local_first and night.stages.get("select") and night.clock() >= datetime.combine(night.day, self.schedule.post, self.schedule.zone):
            await asyncio.to_thread(import_cached, self.db, self.config, as_of)
        await asyncio.to_thread(verify_finalists, self.db, self.policy, self.rules, as_of, fresh_only=self.local_first)
        if self.local_first:
            async with night.reuse_server():
                prior_local = night.stages.get("local")
                lost_local = bool(prior_local and prior_local.counts.get("shortlist_full") and self.vacancies(as_of, fresh_only=True)[0])
                local = await night.step("local", lambda prev: self.cached_triage(night, prev, as_of, "local"), refresh=lost_local)
                if local.counts.get("startup_error"):
                    return local, False
                if local.counts.get("capped") or self.vacancies(as_of, fresh_only=True)[0] == 0:
                    return local, True
                if local.status != "succeeded":
                    return local, False
                prior = night.stages.get("fallback")
                lost_matches = bool(prior and prior.counts.get("shortlist_full"))
                supplemental = await night.step("fallback", lambda prev: self.fill_shortlist(night, prev, as_of),
                                                refresh=lost_matches)
                if supplemental.counts.get("capped") or self.vacancies(as_of, fresh_only=True)[0] == 0:
                    return supplemental, True
                if supplemental.status == "failed" or supplemental.counts.get("pending"):
                    return supplemental, False

        fetch = await night.step("fetch", lambda counts: self.fetch(counts, night.day))
        sources = fetch.counts.get("ok", 0)
        inserted = sum(s["inserted"] for s in fetch.counts.get("sources", {}).values())
        scored = supplemental
        # Only after the scheduled discovery pass can older and undated
        # matches fill vacancies, even when the board refresh returned no rows.
        if sources or inserted or self.local_first:
            prior = night.stages.get("triage")
            new_work = prior and (sources > prior.counts.get("sources", 0) or inserted > prior.counts.get("inserted", 0))
            if prior and prior.counts.get("shortlist_full") and self.vacancies(as_of)[0]:
                new_work = True
            scored = await night.step("triage", lambda prev: self.triage(night, prev, sources, inserted, as_of),
                                      refresh=bool(new_work))
        complete = (fetch.status == "succeeded" and scored is not None and scored.status == "succeeded"
                    and (supplemental is None or supplemental.status == "succeeded"))
        return scored, complete

    async def select(self, as_of: datetime, complete: bool, now: datetime) -> Result:
        selection = await asyncio.to_thread(select_daily, self.db, self.config, {b.name for b in self.boards}, now=as_of)
        count = len(selection.picks)
        if not count and not complete:
            due = await asyncio.to_thread(outreach.inbox, self.db, now, zone=self.schedule.zone,
                                          void_after_days=self.policy.void_after_days)
            if not due and not await asyncio.to_thread(verified_near_misses, self.db, self.config, now=now):
                return Result("partial", {"picks": 0}, "Waiting for scheduled sources and triage before posting an empty day")
        counts = {"picks": count, "excluded_employer": await asyncio.to_thread(excluded_count, self.db, self.config, as_of)}
        if not count and selection.shortfall:
            counts["shortfall"] = selection.shortfall.explain()
        if selection.ranking:
            counts["ranking"] = selection.ranking
        return Result(counts=counts)

    async def _check_quiet_applications(self, now):
        local = now.astimezone(self.schedule.zone)
        if local.time() >= self.schedule.post and self._archive_check != local.date():
            from jobagent.followups import catch_up
            await asyncio.to_thread(catch_up, self.db, self.policy, now)
            self._archive_check = local.date()

    async def tick(self, notify, report=None, *, clock=lambda: datetime.now(UTC)) -> bool:
        now = clock()
        # Morning preparation, selection and delivery share the same wait.
        morning = datetime.combine(self.schedule.cycle(now), self.schedule.post, self.schedule.zone)
        with filter_session(), (company_sites.verification_pass() if now >= morning else nullcontext()):
            return await self._tick(notify, report, clock, now)

    async def _backup(self, night):
        prior = night.stages.get("backup")
        if not self.backups or prior and not prior.retry_due(night.clock()):
            return
        # Night.step would put a running receipt inside the snapshot.
        try:
            await asyncio.to_thread(backups.create, self.backups, self.db, night.day, self.profile, self.board_file)
            result = Result()
        except Exception as error:
            result = Result("failed", error=f"Backup failed ({type(error).__name__}).")
        try:
            night.save("backup", result)
        except Exception as error:
            print(f"Could not record backup ({type(error).__name__}).", flush=True)

    async def _tick(self, notify, report, clock, now):
        self.policy = self.policy.for_database(self.db)
        schedule = self.schedule
        day = schedule.cycle(now)
        night = Night(self.db, day, clock)
        await self._backup(night)
        await self._check_quiet_applications(now)
        recovered = await self.post_saved_before(day, report, clock)
        posted = night.stages.get("post", Stage("pending")).status == "succeeded"
        ready = posted and night.stages.get("notify", Stage("pending")).status != "succeeded"
        if not posted:
            # Before the next night starts, a pending digest retains its original local date.
            as_of = min(now, datetime.combine(day, time.max, schedule.zone).astimezone(UTC))
            morning = datetime.combine(day, schedule.post, schedule.zone).astimezone(UTC)
            cutoff = datetime.combine(day, time(6, 30), schedule.zone)
            failed = next((s for s in night.stages.values() if s.counts.get("startup_error")), None)
            if failed and clock() >= cutoff:
                triaged, complete = failed, False
            else:
                triaged, complete = await self.prepare(night, as_of)
            if triaged and (reason := triaged.counts.get("startup_error")):
                # A model outage must not cost a night of source inventory.
                await night.step("fetch", lambda counts: self.fetch(counts, night.day))
                if clock() < cutoff:
                    # Keep transient model errors out of Discord until the cutoff.
                    if "backup" in night.stages and (night.stages["backup"].status == "failed" or "health" in night.stages):
                        await update_health(night, schedule, None)
                    return False
                # Finalize once. A later tick must not undo a manual catch-up before delivery.
                if triaged.status != "succeeded":
                    name = next(k for k, s in night.stages.items() if s is triaged)
                    triaged = night.save(name, Result(counts={**triaged.counts, "scoring_failure": reason}))
                complete = True
            # An offline model must not strand already-scored fallback picks at delivery time.
            cached_fallback = (triaged and triaged.status == "failed" and clock() >= morning
                               and self.vacancies(as_of)[1] > 0)
            if (complete or cached_fallback or triaged and triaged.counts.get("shortlist_full") or
                    clock() >= morning and (triaged is None or triaged.status in {"partial", "succeeded"})):
                prior = night.stages.get("select")
                refresh = bool(prior and (complete and prior.status == "partial" or
                               self.local_first and prior.status == "succeeded" and self.vacancies(as_of)[1] > 0))
                selected = await night.step("select", lambda _: self.select(as_of, complete, clock()), refresh=refresh)
                if self.policy.notes == "model" and selected.status == "succeeded" and not scoring_failure(night.stages):
                    deadline = datetime.combine(day, time(6, 45), schedule.zone)
                    await asyncio.to_thread(notes.prepare, self.db, self.config, self.profile, clock, deadline)
                    night.stages["notes"] = read_stages(self.db, day)["notes"]
                ready = selected.status == "succeeded" and clock() >= morning and schedule.cycle(clock()) == day
        if ready:
            # Preparation can span the morning deadline.
            await self._check_quiet_applications(clock())
            await night.morning(self.config, schedule.zone, notify, target_companies={b.name for b in self.boards})

        await update_health(night, schedule, report)
        # A backup, contact lookup or practice review cannot fail a delivered shortlist.
        return recovered and all(stage.status == "succeeded" for name, stage in night.stages.items()
                                 if name not in ("reviews", "contacts", "backup"))

    async def post_saved_before(self, today, report, clock):
        # Reserving a daily rank excludes it from future selection. Recover real saved
        # picks under their own date even when the next night began during downtime.
        with connect_db(self.db, read_only=True) as conn:
            pending = conn.execute("""
                SELECT p.pick_date, COUNT(*) FROM picks AS p
                JOIN runs AS s ON s.run_date=p.pick_date AND s.kind='select'
                LEFT JOIN runs AS d ON d.run_date=p.pick_date AND d.kind='post'
                WHERE p.pick_date < ? AND p.score_revision=? AND COALESCE(d.status, '') != 'succeeded'
                GROUP BY p.pick_date ORDER BY p.pick_date
            """, (today.isoformat(), SCORE_REVISION)).fetchall()
        for stamp, count in pending:
            day = date.fromisoformat(stamp)
            night = Night(self.db, day, clock)
            if night.stages["select"].status != "succeeded":
                counts = {"picks": count}
                with connect_db(self.db, read_only=True) as conn:
                    if note := ranking_note(conn, stamp):
                        counts["ranking"] = note
                night.save("select", Result(counts=counts))

            result = await night.morning(self.config, self.schedule.zone, None,
                                         target_companies={b.name for b in self.boards})
            await update_health(night, self.schedule, report)
            if result.status != "succeeded":
                return False
        return True


def clear_scoring_failure(db: Path, schedule: Schedule, now: datetime):
    """Retire only a finalized nightly failure for the manual run's local pick date."""
    day = now.astimezone(schedule.zone).date()
    with connect_db(db) as conn:
        changed = conn.execute("""
            UPDATE runs SET counts=json_remove(json_set(counts, '$.original_scoring_failure',
                json_extract(counts, '$.scoring_failure')), '$.scoring_failure')
            WHERE run_date=? AND kind IN ('local','fallback','triage') AND status='succeeded'
                AND json_extract(counts, '$.scoring_failure') IS NOT NULL
        """, (day.isoformat(),)).rowcount
    if changed:
        night = Night(db, day, lambda: datetime.now(UTC))
        if "health" in night.stages:
            night.save("health", Result(counts={"summary": health_line(night, schedule)}))


async def update_health(night: Night, schedule: Schedule, report):
    summary = health_line(night, schedule)
    health = night.stages.get("health")
    changed = health is None or health.counts.get("summary") != summary
    if changed:
        night.save("health", Result(counts={"summary": summary}))
        print(summary, flush=True)
    if report is not None:
        async def board(previous):
            message = await report(night.day, summary, previous.get("message"))
            return Result(counts={"summary": summary, "message": message})

        prior = night.stages.get("board")
        # Recover if the process stopped between saving health and updating Discord.
        unsent = prior and prior.status == "succeeded" and prior.counts.get("summary") != summary
        await night.step("board", board, refresh=changed or unsent)


def health_line(night: Night, schedule: Schedule) -> str:
    stages = night.stages
    backup = stages.get("backup")
    note = " · Backup failed. Retrying in 15 minutes." if backup and backup.status == "failed" else ""
    if failure := scoring_failure(stages):
        if (notice := stages.get("notify")) and notice.status == "failed":
            failure += " Morning notice failed."
        return failure + note
    fetch = stages.get("fetch", Stage("pending"))
    sources = fetch.counts.get("sources", {})
    summary = [f"{night.day} · {fetch.counts.get('ok', 0)}/{len(sources)} sources"]
    if local := stages.get("local"):
        summary = [f"{night.day} · local inventory first · {local.counts.get('imported', 0)} cached jobs added"]
        if "fetch" in stages:
            summary.append(f"{fetch.counts.get('ok', 0)}/{len(sources)} scheduled sources")
        elif local.counts.get("shortlist_full"):
            summary.append("shortlist filled locally · 0 discovery requests")
    if fallback := stages.get("fallback"):
        for provider, detail in fallback.counts.get("providers", {}).items():
            line = f"{provider} {detail.get('requests', 0)} requests, {detail['imported']} new eligible jobs added"
            if "rows" in detail:
                line += f" from {detail['rows']} rows"
            if "recent_rows" in detail:
                line += f" (recent search contributed {detail['recent_imported']} from {detail['recent_rows']}"
                line += ", more available)" if detail["recent_truncated"] else ")"
            summary.append(line + (f" ({detail['error']})" if detail.get("error") else ""))
    if extra := sources.get(nextplay.Feed.key):
        summary.append(f"Next Play {extra['pages']} pages, {extra['distinct_ids']} distinct IDs, "
                       f"{extra['inserted']} added, {extra['new_eligible']} eligible, "
                       f"{extra['pending']} waiting for details, {extra['requests_today']} requests"
                       + (" · deferred" if extra["budget_deferred"] else ""))
    boards = [s for key, s in sources.items() if not key.startswith(("hiringcafe/", "himalayas/", "nextplay/"))]
    if boards:
        summary.append(f"{sum(s['fetched'] for s in boards)} company-board listings, {sum(s.get('inserted', 0) for s in boards)} added")
    remote = sources.get(himalayas.HimalayasFeed.key)
    if remote:
        summary.append(f"Himalayas {remote['pages']} pages, {remote['inserted']} new jobs, "
                       f"{remote['fetched'] - remote['inserted']} repeat listings")
        if remote.get("budget_deferred"):
            summary.append("further Himalayas pages deferred until the daily allowance resets")
    cafe = [s for key, s in sources.items() if key.startswith("hiringcafe/")]
    discovery = sources.get(HiringCafeFeed.key)
    if discovery:
        new_jobs = discovery['inserted']
        summary.append(f"HiringCafe {discovery['searches']}/{discovery['planned']} searches, "
                       f"{discovery['distinct_ids']} distinct IDs, {new_jobs} new {'job' if new_jobs == 1 else 'jobs'}, "
                       f"{discovery['pending']} waiting for descriptions")
        if "first_seen_that_day" in discovery:
            fresh = discovery["first_seen_that_day"]
            summary.append(f"HiringCafe IDs first seen this search day {fresh}, seen earlier {discovery['distinct_ids'] - fresh}")
        if "requests_today" in discovery:
            summary.append(f"HiringCafe HTTP requests {discovery['requests_today']} (daily limit {discovery['request_limit']})")
        if discovery.get("budget_deferred"):
            summary.append("further HiringCafe requests deferred for this search day")
    elif cafe:
        summary.append(f"HiringCafe {sum(s['inserted'] for s in cafe)} new from {sum(s['fetched'] for s in cafe)} results")
    scoring = [stages[name].counts for name in ("local", "triage", "fallback") if name in stages]
    if scoring:
        summary.append(scoring_summary(stages))
        if timeouts := sum(c.get("timeouts", 0) for c in scoring):
            summary.append("1 rating timeout" if timeouts == 1 else f"{timeouts} rating timeouts")
        invalid, calls = (sum(c.get(key, 0) for c in scoring) for key in ("invalid", "calls"))
        replies = calls - timeouts
        if invalid * 10 > replies:
            summary.append(f"{invalid}/{replies} model replies failed JSON validation")
    if overlong := sum(c.get("overlong", 0) for c in scoring):
        summary.append(f"{overlong} overlong postings set aside until their text changes")
    if any(c.get("capped") for c in scoring):
        summary.append("400-job nightly limit reached")
    deferred = {i: r for i, r in deferred_scores(stages).items() if r != "input too long"}
    if deferred:
        examples = ", ".join(f"#{key} {deferred[key]}" for key in sorted(deferred)[:3])
        label = "score" if len(deferred) == 1 else "scores"
        summary.append(f"{len(deferred)} {label} deferred until next night ({examples})")
    selected = stages.get("select")
    if selected and selected.status == "succeeded":
        if "excluded_employer" in selected.counts:
            summary.append(f"Employer exclusions {selected.counts['excluded_employer']}")
        count = selected.counts["picks"]
        if count:
            summary.append(f"{count} pick(s)")
        else:
            summary.append("no qualifying picks among scored jobs" if deferred else "no qualifying picks")
            if selected.counts.get("shortfall"):
                summary.append(selected.counts["shortfall"])
        if selected.counts.get("ranking"):
            summary.append(selected.counts["ranking"])
    for name in ("local", "fetch", "triage", "fallback", "select", "post", "notify"):
        stage = stages.get(name)
        if stage and stage.error:
            summary.append(f"{name} {stage.status} · {' '.join(stage.error.split())[:240]}")
    def zero_sources(sources):
        return {key for key, source in sources.items() if source["ok"] and not source.get("budget_deferred")
                and not source.get("distinct_ids", source["fetched"])}

    zero = zero_sources(sources)
    for offset in (1, 2):
        if not zero:
            break
        previous = read_stages(night.db, night.day - timedelta(days=offset)).get("fetch")
        history = previous.counts.get("sources", {}) if previous else {}
        zero &= zero_sources(history)
    if zero:
        summary.append("zero openings 3 days running at " + ", ".join(sources[key]["name"] for key in sorted(zero)))
    start = datetime.fromisoformat((stages.get("local") or stages.get("fetch") or stages["post"]).started)
    scheduled = datetime.combine(night.day, schedule.nightly, schedule.zone).astimezone(UTC)
    if start - scheduled >= RETRY:
        summary.append(f"missed nightly start · caught up at {start.astimezone(schedule.zone):%H:%M %Z}")
    with connect_db(night.db, read_only=True) as conn:
        summary.append(company_sites.summary(conn, night.day.isoformat()))
        previous_day = conn.execute("SELECT MAX(run_date) FROM runs WHERE kind IN ('local','fetch') AND run_date < ?",
                                    (night.day.isoformat(),)).fetchone()[0]
    if previous_day:
        missed = (night.day - date.fromisoformat(previous_day)).days - 1
        if missed:
            summary.append(f"{missed} earlier nightly start(s) missed")
    if stages.get("post", Stage("pending")).status == "succeeded":
        summary.append("daily delivered")
    result = " · ".join(summary) + note
    if schedule.model_notes and (notes_stage := stages.get("notes")) and (left := notes_stage.counts.get("left")):
        result += f"\nNotes pending for {left} {'job' if left == 1 else 'jobs'} · {notes_stage.counts['reason']}."
    return result
