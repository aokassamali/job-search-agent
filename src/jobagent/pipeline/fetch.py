from dataclasses import dataclass
from datetime import date
import json
from pathlib import Path

import httpx

from jobagent.db import connect_db, initialize_db, save_hiringcafe_job, save_jobs, serialized_stage
from jobagent.pipeline import exclusions
from jobagent.pipeline.filters import application_effort
from jobagent.pipeline.normalize import normalize_job, normalize_posting
from jobagent.sources import ashby, greenhouse, himalayas, lever, nextplay
from jobagent.sources.boards import Board
from jobagent.sources.common import BoardFetchError, PublicBoardClient
from jobagent.sources.hiringcafe_mcp import DetailBudgetReached, HiringCafeClient, HiringCafeFeed, RequestBudgetReached


_FETCHERS = {"greenhouse": greenhouse.fetch, "lever": lever.fetch, "ashby": ashby.fetch}
_FORMAT_ERRORS = (TypeError, ValueError, LookupError, AttributeError, OverflowError, RecursionError)


@dataclass(frozen=True)
class FetchResult:
    board: Board | HiringCafeFeed | himalayas.HimalayasFeed | nextplay.Feed
    fetched: int = 0
    inserted: int = 0
    malformed: int = 0
    error: str | None = None
    unavailable: int = 0

    searches: int = 0
    hits: int = 0
    distinct_ids: int = 0
    pending: int = 0
    requests_today: int = 0
    budget_deferred: bool = False
    first_seen_that_day: int = 0
    new_eligible: int = 0
    pages_added: int = 0

    @property
    def duplicates(self) -> int:
        return self.fetched - self.inserted - self.malformed - self.unavailable


def fetch_boards(db_path: Path, boards: list[Board]) -> list[FetchResult]:
    with httpx.Client(timeout=15.0) as client:
        return ingest_boards(db_path, boards, PublicBoardClient(client))


def boards_for_night(db_path: Path, boards: list[Board], limit: int | None, day: date) -> list[Board]:
    """Reuse this night's plan and take the least recently scheduled employers first."""
    rules = exclusions.load(db_path)
    boards = [board for board in boards if not rules.check(board.name).excluded]
    if limit is None or not boards:
        return boards
    initialize_db(db_path)
    with connect_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        stamp = day.isoformat()
        selected = {row[0] for row in conn.execute(
            "SELECT board_key FROM employer_board_plan WHERE run_date=?", (stamp,)
        )}
        slots = max(limit - len(selected), 0)
        if slots:
            history = dict(conn.execute(
                "SELECT board_key, MAX(run_date) FROM employer_board_plan WHERE run_date<? GROUP BY board_key", (stamp,)
            ))
            remaining = sorted((b for b in boards if b.key not in selected), key=lambda b: history.get(b.key, ""))
            fresh = [b.key for b in remaining[:slots]]
            conn.executemany("INSERT INTO employer_board_plan(run_date,board_key) VALUES (?,?)",
                             ((stamp, key) for key in fresh))
            selected.update(fresh)
    return [board for board in boards if board.key in selected]


def fetch_sources(db_path: Path, sources: list[Board | HiringCafeFeed | himalayas.HimalayasFeed | nextplay.Feed]) -> list[FetchResult]:
    boards = [source for source in sources if isinstance(source, Board)]
    feeds = [source for source in sources if isinstance(source, HiringCafeFeed)]
    initialize_db(db_path)
    results = fetch_boards(db_path, boards) if boards else []
    for feed in (source for source in sources if isinstance(source, himalayas.HimalayasFeed)):
        with httpx.Client(timeout=25) as http:
            pages = himalayas.collect(db_path, feed, PublicBoardClient(http))
            results.append(FetchResult(feed, pages.fetched, pages.inserted, error=pages.error,
                                       searches=pages.pages, budget_deferred=pages.deferred))
    for feed in feeds:
        with httpx.Client(timeout=25) as http:
            first = feed.searches[0]
            client = HiringCafeClient(http, db_path, first.day, first.timezone)
            results.append(ingest_hiringcafe(db_path, feed, client))
    for feed in (s for s in sources if isinstance(s, nextplay.Feed)):
        try:
            report = nextplay.collect_nextplay(db_path, feed)
        except Exception:
            # Isolate the optional client, including lock and report failures. Exceptions can include tokens.
            results.append(FetchResult(feed, error="Next Play could not complete optional discovery."))
            continue
        results.append(FetchResult(feed, report.fetched, report.inserted, report.malformed, report.error,
                                   report.unavailable, searches=report.pages, distinct_ids=report.ids,
                                   pending=report.pending, requests_today=report.requests, budget_deferred=report.deferred,
                                   first_seen_that_day=report.new_ids, new_eligible=report.eligible,
                                   pages_added=report.pages_added))
    return results


@serialized_stage
def ingest_hiringcafe(db_path: Path, feed: HiringCafeFeed, client: HiringCafeClient) -> FetchResult:
    seen = set()
    hits = completed = 0
    errors = []
    for search in client.least_recent_searches(feed.searches):
        try:
            ids = client.search(search)
            seen.update(ids)
            hits += len(ids)
            completed += 1
        except RequestBudgetReached:
            # Same-day cached searches can still be read after the HTTP allowance is spent.
            continue
        except BoardFetchError as error:
            # Cached sibling searches remain available even during a provider-wide cooldown.
            if len(errors) < 3:
                errors.append(f"{search.name} ({error})")

    inserted = failed = unavailable = fetched = 0
    pending = client.pending_details(feed.searches[0].age, feed.policy)
    for external_id in pending:
        if client.blocked:
            break
        try:
            detail = client.details(external_id)
            if detail is None:
                unavailable += 1
            else:
                company, posting = detail
                ats, _ = application_effort(posting.url)
                job = normalize_job("hiringcafe", company, None if ats == "unknown" else ats, posting)
                if job is None:
                    raise BoardFetchError("Incomplete HiringCafe posting")
                inserted += save_hiringcafe_job(db_path, external_id, job)
        except (DetailBudgetReached, RequestBudgetReached):
            break
        except BoardFetchError as issue:
            errors.append(f"{external_id} ({issue})")
            failed += 1
        fetched += 1
    with connect_db(db_path, read_only=True) as conn:
        waiting = conn.execute("SELECT COUNT(*) FROM hiringcafe_queue").fetchone()[0]
        new_ids = conn.execute("""SELECT COUNT(*) FROM hiringcafe_seen
            WHERE first_seen_on=? AND external_id IN (SELECT value FROM json_each(?))""",
                               (client.day, json.dumps(sorted(seen)))).fetchone()[0]
        usage = conn.execute("SELECT requests FROM hiringcafe_runs WHERE run_date=?", (client.request_day,)).fetchone()
    return FetchResult(feed, fetched, inserted, failed, "; ".join(errors[:3]) or None, unavailable,
                       completed, hits, len(seen), waiting, usage[0] if usage else 0,
                       isinstance(client.blocked, RequestBudgetReached), new_ids)


def ingest_boards(db_path: Path, boards: list[Board], client: PublicBoardClient) -> list[FetchResult]:
    initialize_db(db_path)
    results = []
    rules = exclusions.load(db_path)
    for board in boards:
        if rules.check(board.name).excluded:
            continue
        try:
            postings = _FETCHERS[board.ats](board, client)
            if not isinstance(postings, list):
                raise BoardFetchError("Unexpected job-list format")
        except BoardFetchError as error:
            results.append(FetchResult(board=board, error=str(error)))
            continue
        except _FORMAT_ERRORS:
            results.append(FetchResult(board=board, error="Unexpected board response format"))
            continue
        jobs = []
        for posting in postings:
            if posting is None:
                continue
            try:
                job = normalize_posting(board, posting)
                if job is None:
                    continue
                # JSON may contain unpaired surrogates that SQLite cannot store.
                for value in vars(job).values():
                    if isinstance(value, str):
                        value.encode("utf-8")
            except _FORMAT_ERRORS:
                continue
            jobs.append(job)
        inserted = save_jobs(db_path, jobs)
        error = "No usable postings in board response" if postings and not jobs else None
        results.append(FetchResult(board, len(postings), inserted, len(postings) - len(jobs), error))
    return results
