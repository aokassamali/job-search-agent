"""Bounded FreeHire and Headcount retrieval shared by the benchmark and nightly fallback."""
from collections import Counter
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
import json
from math import ceil
from pathlib import Path
import time

import httpx

from jobagent.db import connect_db, serialized_stage
from jobagent.pipeline.filters import load_filter_policy
from jobagent.sources.common import USER_AGENT, retry_after_timestamp
from jobagent.sources.pilot_feeds import freehire_record, headcount_record, search_pairs, stamp
from jobagent.pipeline.source_report import benchmark


HEADCOUNT_CAP = 90_000
OVERLAP = timedelta(hours=6)
HOSTS = {"freehire": "https://freehire.me/api/v1", "headcount": "https://api.headcountlabs.com/v1"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    source TEXT, external_id TEXT, job TEXT NOT NULL, first_seen TEXT NOT NULL,
    aliases TEXT NOT NULL, observed TEXT NOT NULL, PRIMARY KEY (source, external_id)
);
CREATE TABLE IF NOT EXISTS nightly_usage (
    night TEXT, source TEXT, requests INTEGER NOT NULL, last_request REAL NOT NULL, PRIMARY KEY(night,source)
);
CREATE TABLE IF NOT EXISTS nightly_batches (
    night TEXT, source TEXT, query TEXT, PRIMARY KEY(night,source,query)
);
CREATE TABLE IF NOT EXISTS recent_samples (
    source TEXT, query TEXT, sampled_at TEXT NOT NULL, PRIMARY KEY(source,query)
);
CREATE TABLE IF NOT EXISTS sampled_sources (source TEXT PRIMARY KEY, last_observed TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS streams (
    source TEXT, query TEXT, through_at TEXT, window_start TEXT, window_end TEXT,
    cursor TEXT, page_size INTEGER, turn INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (source, query)
);
CREATE TABLE IF NOT EXISTS head_backfill (
    query TEXT PRIMARY KEY, oldest TEXT NOT NULL, remaining_until TEXT NOT NULL, advance_to TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS usage (month TEXT PRIMARY KEY, used INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS coverage_gaps (
    source TEXT, query TEXT, oldest TEXT, newest TEXT, PRIMARY KEY (source,query,oldest,newest)
);
CREATE TABLE IF NOT EXISTS backoff (source TEXT PRIMARY KEY, until_epoch REAL NOT NULL);
"""


def integer(value):
    return type(value) is int and value >= 0


class PilotError(ValueError):
    pass


class BudgetReached(PilotError):
    pass


class StaleCursor(PilotError):
    pass


class Api:
    def __init__(self, client, db, key, clock, *, pace=True, night=None, request_limit=8):
        self.client, self.db, self.key, self.clock = client, db, key, clock
        self.pace = pace
        self.night, self.request_limit = night, request_limit
        self.next_at = {}
        self.calls = Counter()

    def nightly_usage(self, source):
        row = self.db.execute("SELECT requests,last_request FROM nightly_usage WHERE night=? AND source=?",
                              (self.night, source)).fetchone()
        return row or (0, 0.0)

    def remaining(self, source):
        return self.request_limit - self.nightly_usage(source)[0] if self.night else 60 - self.calls[source]

    def get(self, source, path, params):
        blocked = self.db.execute("SELECT until_epoch FROM backoff WHERE source=?", (source,)).fetchone()
        if blocked and blocked[0] > self.clock().timestamp():
            raise PilotError(f"{source} asked us to wait until {stamp(datetime.fromtimestamp(blocked[0], UTC))}.")
        if self.pace:
            last = self.nightly_usage(source)[1] if self.night else 0
            time.sleep(max(0, self.next_at.get(source, 0) - time.monotonic(), last + 1.05 - time.time()))
            self.next_at[source] = time.monotonic() + 1.05
        if self.calls[source] >= 60:
            raise PilotError(f"{source} reached the 60-request pilot limit. Resume on a later run.")
        if self.night:
            with self.db:
                admitted = self.db.execute("""INSERT INTO nightly_usage VALUES (?,?,1,?)
                    ON CONFLICT(night,source) DO UPDATE SET requests=requests+1,last_request=excluded.last_request
                    WHERE requests < ?""", (self.night, source, time.time(), self.request_limit)).rowcount
            if not admitted:
                raise BudgetReached(f"{source} reached its nightly request budget.")
        self.calls[source] += 1
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if source == "headcount":
            headers["Authorization"] = f"Bearer {self.key}"
        try:
            response = self.client.get(HOSTS[source] + path, params=params, headers=headers, follow_redirects=False)
        except httpx.RequestError as exc:
            raise PilotError(f"{source} request failed ({type(exc).__name__}).") from exc
        if response.status_code == 429:
            until = retry_after_timestamp(response.headers.get("Retry-After", ""))
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO backoff VALUES (?,?)", (source, until))
            raise PilotError(f"{source} rate limit, retry after {stamp(datetime.fromtimestamp(until, UTC))}.")
        if response.status_code == 400 and source == "headcount" and params.get("cursor"):
            raise StaleCursor("Headcount rejected the saved cursor. The same window will restart next run.")
        if response.status_code != 200:
            raise PilotError(f"{source} returned HTTP {response.status_code} for {path}.")
        data = response.json()
        if not isinstance(data, dict) or (data.get("meta") or {}).get("ignored_params"):
            raise PilotError(f"{source} rejected a query parameter or returned an unexpected response.")
        return data, response.headers

    def reserve(self, limit, count_headers):
        used = count_headers.get("X-Data-Records-Used", "")
        total = count_headers.get("X-Data-Records-Limit", "")
        left = count_headers.get("X-Data-Records-Remaining", "")
        observations = [int(used)] if used.isdecimal() else []
        if total.isdecimal() and left.isdecimal() and int(left) <= int(total):
            observations.append(int(total) - int(left))
            if limit > int(left):
                raise BudgetReached("Headcount's remaining account allowance cannot cover this page.")
        if not observations:
            raise PilotError("Headcount count omitted account usage. Record retrieval paused.")
        now = self.clock().astimezone(UTC)
        month = now.strftime("%Y-%m")
        # Leave time for the request to finish under the same monthly allowance.
        if month != (now + timedelta(minutes=2)).strftime("%Y-%m"):
            raise PilotError("Headcount monthly reset is imminent. Retry in the new UTC month.")
        date_header = count_headers.get("Date")
        if date_header:
            if parsedate_to_datetime(date_header).astimezone(UTC).strftime("%Y-%m") != month:
                raise PilotError("Headcount quota headers are from another UTC month.")
        with self.db:
            previous = self.db.execute("SELECT used FROM usage WHERE month=?", (month,)).fetchone()
            before = max(*observations, previous[0] if previous else 0)
            if before + limit > HEADCOUNT_CAP:
                raise BudgetReached(f"Headcount monthly budget stopped the page ({before:,} used or reserved).")
            self.db.execute("INSERT OR REPLACE INTO usage VALUES (?,?)", (month, before + limit))
        return month, before

    def head_page(self, filters, cursor, limit, count_headers):
        if self.remaining("headcount") < 1:
            raise BudgetReached("Headcount reached its request budget before the next page.")
        month, before = self.reserve(limit, count_headers)
        args = {**filters, "limit": limit, "sort": "updated", "description_format": "text"}
        if cursor:
            args["cursor"] = cursor
        data, headers = self.get("headcount", "/jobs", args)
        rows = _rows(data, limit)
        used = headers.get("X-Data-Records-Used", "")
        charged = headers.get("X-Data-Records-Charged", "")
        if used.isdecimal() and charged.isdecimal() and int(charged) == len(rows):
            with self.db:
                self.db.execute("UPDATE usage SET used=? WHERE month=?",
                                (max(before + len(rows), int(used)), month))
        next_cursor = data.get("next_cursor")
        if "next_cursor" not in data or (next_cursor is not None and
                (not isinstance(next_cursor, str) or not next_cursor or next_cursor == cursor or not rows)):
            raise PilotError("Headcount returned invalid pagination. Window kept open.")
        return rows, next_cursor


def _rows(data, limit):
    rows = data.get("data")
    if not isinstance(rows, list) or len(rows) > limit or any(not isinstance(r, dict) for r in rows):
        raise PilotError("Unexpected jobs page. Window kept open.")
    return rows


def store_records(db, source, records, now):
    added = 0
    for r in records:
        values = (source, r.external_id, json.dumps(asdict(r.job)), r.first_seen,
                  json.dumps(r.aliases), now)
        inserted = db.execute("INSERT OR IGNORE INTO records VALUES (?,?,?,?,?,?)", values).rowcount
        if not inserted:
            db.execute("""UPDATE records SET job=?, first_seen=CASE WHEN ?='' THEN first_seen ELSE ? END,
                          aliases=?, observed=? WHERE source=? AND external_id=? AND observed<=?""",
                       (values[2], r.first_seen, r.first_seen, values[4], now, source, r.external_id, now))
        added += inserted
    return added


def _fetch_batch(api, source, query, state, days, now, budget, page_size, count_only, *, recent=False):
    db = api.db
    through, start, end, cursor, size = state
    lower = datetime.fromisoformat(through) - OVERLAP if through else now - timedelta(days=days)
    start, end = start or stamp(lower), end or stamp(now)
    limit = size or min(budget, page_size)
    if recent:
        # This is a separate, bounded first-page sample. Never move the
        # regular backfill window or reuse its offset for a new search.
        last = db.execute("SELECT sampled_at FROM recent_samples WHERE source=? AND query=?", (source, query)).fetchone()
        lower = now - timedelta(days=min(3, days))
        if last:
            lower = max(lower, datetime.fromisoformat(last[0]) - OVERLAP)
        start, end, cursor, limit = stamp(lower), stamp(now), None, min(budget, page_size)
    elif api.night and source == "freehire":
        # An offset is a row number, independent of the former ten-row page.
        limit = min(budget, page_size)
    plan = None
    if api.night and api.remaining(source) < 2:
        raise BudgetReached(f"{source} has insufficient nightly requests for a count and page.")
    if source == "headcount":
        if not recent:
            plan = db.execute("SELECT oldest,remaining_until,advance_to FROM head_backfill WHERE query=?", (query,)).fetchone()
        if plan and not state[1]:
            start, end = plan[:2]
        filters = {"country": "US", "currentness": "current", "title_advanced": query,
                   "first_seen_since": start, "first_seen_until": end}
        def count_window():
            data, headers = api.get(source, "/jobs/count", filters)
            watermark = data.get("snapshot_watermark")
            if not isinstance(watermark, str) or not datetime.fromisoformat(watermark).tzinfo:
                raise PilotError("Headcount count omitted its snapshot watermark.")
            if not integer(data.get("count")):
                raise PilotError("Headcount count missing. Skipping retrieval.")
            return data["count"], headers, datetime.fromisoformat(watermark)
        count, headers, water = count_window()
        full_count = count
        if not plan:
            plan = (start, end, min(end, stamp(water)))
        # Keep most pages in self-contained time windows. A new catalog snapshot can
        # invalidate an opaque cursor overnight, but it cannot invalidate a timestamp.
        for _ in range(2):
            span = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()
            if recent or count_only or cursor or count <= limit or span <= 1 or limit > budget or api.remaining(source) < 2:
                break
            width = max(1, int(min(span / 2, span * limit / count * 0.85)))
            start = stamp(datetime.fromisoformat(end) - timedelta(seconds=width))
            filters["first_seen_since"] = start
            count, headers, water = count_window()
        completed_to = min(plan[2], stamp(water))
    else:
        # FreeHire has a relative first-recorded filter. Sort on that clock for the local boundary.
        lookback = max(1, ceil((now - datetime.fromisoformat(start)).total_seconds() / 86400))
        filters = {"q": query, "countries": "US", "open_within_days": lookback}
        data, _ = api.get(source, "/jobs/facets", {**filters, "facets": "countries"})
        count = (data.get("data") or {}).get("total")
        completed_to = end
    if not integer(count):
        raise PilotError(f"{source} count missing. Skipping retrieval.")
    result = {"query": query, "count": full_count if source == "headcount" else count,
              "window_count": count, "returned": 0, "inserted": 0}
    if count_only:
        return result
    if not limit or limit > budget:
        result["status"] = "page exceeds remaining run budget"
        return result
    if count and source == "headcount" and not cursor:
        limit = min(limit, count)
    rows, next_cursor = [], None
    if count and source == "headcount":
        try:
            rows, next_cursor = api.head_page(filters, cursor, limit, headers)
        except StaleCursor:
            with db:
                db.execute("UPDATE streams SET cursor=NULL,page_size=NULL WHERE source=? AND query=?", (source, query))
            raise
        records = [headcount_record(row) for row in rows]
    elif count:
        offset = int(cursor or 0)
        limit = min(limit, 10_000 - offset)
        if limit <= 0:
            with db:
                db.execute("INSERT OR IGNORE INTO coverage_gaps VALUES (?,?,?,?)", (source, query, start, end))
                db.execute("""UPDATE streams SET through_at=?, window_start=NULL, window_end=NULL,
                              cursor=NULL,page_size=NULL,turn=(SELECT MAX(turn)+1 FROM streams)
                              WHERE source=? AND query=?""", (end, source, query))
            result["status"] = "10,000-result ceiling; historical gap recorded, next run resumes newer postings"
            return result
        data, _ = api.get(source, "/agent/jobs/search", {**filters, "sort": "created_at", "order": "desc",
                              "limit": limit, "offset": offset, "description_format": "text"})
        rows = _rows(data, limit)
        meta = data.get("meta") or {}
        if not integer(meta.get("total")) or meta.get("offset") != offset:
            raise PilotError("FreeHire returned invalid pagination.")
        if not rows and offset < meta["total"]:
            raise PilotError("FreeHire returned a short empty page before the end. Window kept open.")
        seen = [datetime.fromisoformat(r["created_at"]) for r in rows]
        if any(s.tzinfo is None for s in seen) or seen != sorted(seen, reverse=True):
            raise PilotError("FreeHire returned invalid first-seen order.")
        boundary = datetime.fromisoformat(start)
        records = [freehire_record(row) for row, ts in zip(rows, seen) if ts >= boundary and not row.get("closed_at")]
        if rows and offset + len(rows) < meta["total"] and seen[-1] >= boundary:
            next_cursor = str(offset + len(rows))
    else:
        records = []
    # A page and its progress commit together. A crash can repeat a paid read but cannot skip a page.
    with db:
        result["returned"] = len(rows)
        result["inserted"] = store_records(db, source, records, stamp(now))
        db.execute("INSERT OR REPLACE INTO sampled_sources VALUES (?,?)", (source, stamp(now)))
        if api.night:
            result["ids"] = [record.external_id for record in records]
            db.execute("INSERT OR IGNORE INTO nightly_batches VALUES (?,?,?)", (api.night, source, query))
        if recent:
            db.execute("INSERT OR REPLACE INTO recent_samples VALUES (?,?,?)", (source, query, completed_to))
            result.update(status="recent sample", first_seen_from=start, first_seen_to=end,
                          truncated=bool(next_cursor or count > len(rows)))
            return result
        turn = db.execute("SELECT COALESCE(MAX(turn),0)+1 FROM streams").fetchone()[0]
        more_history = bool(plan and not next_cursor and start > plan[0])
        if plan:
            if more_history or next_cursor:
                db.execute("INSERT OR REPLACE INTO head_backfill VALUES (?,?,?,?)",
                           (query, plan[0], start if more_history else plan[1], completed_to))
            else:
                db.execute("DELETE FROM head_backfill WHERE query=?", (query,))
        completed_to = max(through or "", completed_to)
        db.execute("INSERT OR REPLACE INTO streams VALUES (?,?,?,?,?,?,?,?)",
                   (source, query, through if next_cursor or more_history else completed_to, start if next_cursor else None,
                    end if next_cursor else None, next_cursor, limit if next_cursor else None, turn))
    result["status"] = "more pages" if next_cursor else "older windows remain" if more_history else "window complete"
    result["first_seen_from"], result["first_seen_to"] = start, end
    return result


@serialized_stage
def run_pilot(db_path: Path, config: Path, baselines, sources, key, *, max_records=200, page_size=10,
              count_only=False, client=None, clock=lambda: datetime.now(UTC), pace=True, night=None, request_limit=8,
              priority=None):
    """A scheduled call visits one query and charges its durable per-night request counter."""
    if not 1 <= page_size <= 100 or max_records < 1:
        raise ValueError("Use a page size of 1–100 and a positive per-source run budget.")
    if any(path.resolve() == db_path.resolve() for path in baselines):
        raise ValueError("Use separate benchmark and baseline databases.")
    pairs = search_pairs(config)
    policy = load_filter_policy(config, db_path)
    now = clock()
    result = {}
    with connect_db(db_path) as db, (httpx.Client(timeout=45) if client is None else client) as http:
        db.executescript(SCHEMA)
        api = Api(http, db, key, clock, pace=pace, night=night, request_limit=request_limit)
        for source in sources:
            if source == "headcount" and not key:
                result[source] = {"status": "key needed", "requests": 0}
                continue
            batches = []
            result[source] = {"status": "ok", "batches": batches}
            queries = list(dict.fromkeys(getattr(pair, source) for pair in pairs))
            states = {r[0]: r[1:] for r in db.execute("SELECT query,through_at,window_start,window_end,cursor,page_size,turn FROM streams WHERE source=?", (source,))}
            remaining = max_records
            walked = {r[0] for r in db.execute("SELECT query FROM nightly_batches WHERE night=? AND source=?",
                                               (night, source))} if night else set()
            ordered = sorted(queries, key=lambda q: states.get(q, (0,)*6)[-1])
            if night and priority and not walked and priority not in queries and request_limit >= 4:
                ordered.insert(0, priority)
            for query in ordered:
                if query in walked:
                    continue
                if remaining <= 0 and not count_only:
                    break
                state = states.get(query, (None,)*6)[:-1]
                try:
                    batch = _fetch_batch(api, source, query, state, policy.max_age_days, now,
                                         remaining, page_size, count_only, recent=query not in queries)
                except BudgetReached as exc:
                    result[source].update(status="partial", error=str(exc), deferred=True)
                    break
                except (ValueError, KeyError, TypeError) as exc:
                    result[source].update(status="partial", error=str(exc))
                    break
                batches.append(batch)
                remaining -= batch["returned"]
                if night:
                    break
            if night:
                result[source]["requests_tonight"] = api.nightly_usage(source)[0]
            result[source].update(requests=api.calls[source], total_batches=len(queries),
                                  rows_returned=max_records-remaining, new_ids=sum(b["inserted"] for b in batches))
        gaps = dict(db.execute("SELECT source,COUNT(*) FROM coverage_gaps GROUP BY source"))
        return {"as_of": stamp(now), "run": result, "historical_gaps": gaps,
                "benchmark": None if night else benchmark(db, baselines, policy, now)}
