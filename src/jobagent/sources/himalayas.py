"""Page through a few targeted US-remote searches and checkpoint each successful page."""
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
import json
from pathlib import Path
import re
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from jobagent.db import connect_db, serialized_stage, store_job
from jobagent.pipeline.filters import schedule_timezone
from jobagent.pipeline.normalize import Job, normalize_job
from jobagent.pipeline.pay import annual_band, encode_bands
from jobagent.sources.common import BoardFetchError, PublicBoardClient, RateLimited, RawPosting, html_to_text, posting_objects, text


ENDPOINT = "https://himalayas.app/jobs/api/search"
DAILY_REQUESTS = 4


@dataclass(frozen=True)
class HimalayasFeed:
    day: date
    zone: ZoneInfo
    phrases: tuple[str, ...]
    name = "Himalayas"
    key = "himalayas/us-remote"


def feeds_for(path: Path, day: date | None = None) -> list[HimalayasFeed]:
    config = json.loads(path.read_text(encoding="utf-8"))
    settings = config.get("himalayas", {})
    if not isinstance(settings, dict) or type(settings.get("enabled", False)) is not bool:
        raise ValueError("Set himalayas.enabled to true or false.")
    if not settings.get("enabled"):
        return []
    phrases = settings.get("phrases")
    if not isinstance(phrases, list) or not phrases or any(not isinstance(p, str) or not p.strip() for p in phrases):
        raise ValueError("Set himalayas.phrases to a nonempty list of search phrases.")
    phrases = list(dict.fromkeys(" ".join(p.casefold().split()) for p in phrases))
    zone = schedule_timezone(config)
    day = day or datetime.now(zone).date()
    selected = [phrases[0]]
    if len(phrases) > 1:
        selected.append(phrases[1 + day.toordinal() % (len(phrases) - 1)])
    return [HimalayasFeed(day, zone, tuple(selected))]


def next_page(conn, phrase: str, day: str) -> int:
    last = conn.execute("""SELECT page, returned FROM himalayas_pages
        WHERE phrase=? AND run_date<=? AND (page>1 OR returned=0)
        ORDER BY run_date DESC,page DESC LIMIT 1""", (phrase, day)).fetchone()
    return last[0] + 1 if last and last[1] else 2


def listing_guid(url: str) -> str | None:
    """Only build a status URL from a public listing path, never from its query."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    path = parts.path.removesuffix("/")
    if (parts.scheme != "https" or parts.netloc != "himalayas.app" or parts.fragment
            or not url.isprintable() or any(c.isspace() for c in url)
            or not re.fullmatch(r"/companies/[\w-][\w.-]*/jobs/[\w-][\w.-]*", path)):
        return None
    return "https://himalayas.app" + path


def record_opening(db_path: Path, url: str, opened: date) -> int:
    """Use an earlier 'Open since' date the owner checked on the exact listing.

    The API always gives a timestamp for the feed update. A date-only value
    records the actual opening day and uses the normal local cutoff policy.
    """
    guid = listing_guid(url)
    if not guid:
        raise ValueError("Supply the complete Himalayas listing URL.")
    with connect_db(db_path) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""
            SELECT j.id, j.url, j.posted_at FROM himalayas_listings h JOIN jobs j ON j.id=h.job_id
            WHERE h.guid=? AND j.source='himalayas'
        """, (guid,)).fetchone()
        if not row or listing_guid(row[1]) != guid:
            raise ValueError("No matching Himalayas listing in this inventory.")
        job_id, _, current = row
        if current == opened.isoformat():
            return job_id
        if not current or opened >= date.fromisoformat(current[:10]):
            raise ValueError("Only an earlier opening day can replace the stored date.")
        db.execute("UPDATE jobs SET posted_at=? WHERE id=?", (opened.isoformat(), job_id))
    return job_id


def _parse_job(item: dict) -> tuple[str, Job]:
    guid = text(item.get("guid"))
    if not guid or listing_guid(guid) != guid:
        raise BoardFetchError("Himalayas returned a job without a valid listing ID")
    countries, zones = item.get("locationRestrictions"), item.get("timezoneRestrictions")
    if not isinstance(countries, list) or not all(isinstance(v, str) for v in countries) or not isinstance(zones, list):
        raise BoardFetchError("Invalid Himalayas location restrictions")
    # The source uses standard UTC offsets for time-zone restrictions.
    if zones and -8 not in zones:
        locations = ("Remote (time zone restricted outside Pacific time)",)
    elif not countries or {c.casefold() for c in countries}.intersection({"us", "usa", "united states", "united states of america"}):
        locations = ("Remote, United States",)
    else:
        # Country codes here can overlap with state codes.
        locations = tuple(f"Remote, {c}" if len(c) != 2 else f"Remote, foreign country ({c})" for c in countries)
    published, expires = item.get("pubDate"), item.get("expiryDate")
    if type(published) is not int or (expires is not None and type(expires) is not int):
        raise BoardFetchError("Invalid Himalayas publication or expiry date")
    try:
        stamp = datetime.fromtimestamp(published, UTC).isoformat()
    except (OverflowError, OSError, ValueError) as error:
        raise BoardFetchError("Invalid Himalayas publication date") from error
    body = html_to_text(text(item.get("description")))
    if not body:
        raise BoardFetchError("Missing Himalayas full description")
    employment_type = text(item.get("employmentType"))
    schedule = employment_type + "\n" + body
    band = annual_band(item.get("minSalary"), item.get("maxSalary"), item.get("currency"),
                       item.get("salaryPeriod") or "annual", work_schedule=schedule)
    pay = encode_bands([band])
    raw = RawPosting(text(item.get("title")), guid, body, locations, stamp, pay, employment_type)
    job = normalize_job("himalayas", text(item.get("companyName")), None, raw)
    if not job:
        raise BoardFetchError("Incomplete Himalayas listing")
    # Keep the GUID as the identity even if attribution parameters change.
    # Older feed rows without an applicationLink can still be verified by GUID.
    link = text(item.get("applicationLink"))
    return guid, replace(job, url=link if listing_guid(link) == guid else guid,
                         expires_at=expires, dedupe_key=json.dumps(["himalayas", guid]))


@dataclass
class PageCounts:
    fetched: int = 0
    inserted: int = 0
    pages: int = 0
    deferred: bool = False
    error: str | None = None


def _reserve(db: Path, request_day: str) -> bool:
    with connect_db(db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        until = conn.execute("SELECT MAX(retry_after) FROM himalayas_usage").fetchone()[0]
        if until and until > time.time():
            raise BoardFetchError(f"Himalayas rate limited until {datetime.fromtimestamp(until, UTC):%Y-%m-%d %H:%M UTC}")
        conn.execute("INSERT OR IGNORE INTO himalayas_usage(request_day) VALUES (?)", (request_day,))
        return bool(conn.execute("UPDATE himalayas_usage SET requests=requests+1 WHERE request_day=? AND requests<?",
                                 (request_day, DAILY_REQUESTS)).rowcount)


def _store_page(db: Path, day: str, phrase: str, page: int, payload: object) -> tuple[int, int]:
    items = posting_objects(payload, wrapper="jobs")
    # Search uses one-based pages of 20. Never checkpoint a proxy or API that served page one again.
    if payload.get("limit") != 20 or payload.get("offset") != (page - 1) * 20 or len(items) > 20:
        raise BoardFetchError(f"Himalayas returned an unexpected offset or size for page {page}")
    total = payload.get("totalCount")
    jobs = [_parse_job(item) for item in items]
    with connect_db(db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        inserted = new_ids = 0
        for guid, job in jobs:
            known = conn.execute("SELECT job_id FROM himalayas_listings WHERE guid=?", (guid,)).fetchone()
            if known is None:
                job_id, added = store_job(conn, job)
                conn.execute("INSERT INTO himalayas_listings VALUES (?,?)", (guid, job_id))
                new_ids += 1
                inserted += added
            else:
                conn.execute("UPDATE jobs SET expires_at=?, salary_bands=? WHERE id=? AND source='himalayas' AND dedupe_key=?",
                             (job.expires_at, job.salary_bands, known[0], job.dedupe_key))
                if job.salary_bands and job.salary_bands != "[]":
                    conn.execute("UPDATE jobs SET salary_bands=? WHERE id=? AND COALESCE(salary_bands,'[]')='[]'",
                                 (job.salary_bands, known[0]))
            conn.execute("INSERT OR IGNORE INTO himalayas_hits VALUES (?,?)", (phrase, guid))
        conn.execute("""INSERT INTO himalayas_pages(run_date,phrase,page,returned,new_ids,estimated_total,inserted)
                        VALUES (?,?,?,?,?,?,?)""", (day, phrase, page, len(items), new_ids,
                                                  total if type(total) is int else None, inserted))
    return len(items), inserted


@serialized_stage
def collect(db_path: Path, feed: HimalayasFeed, client: PublicBoardClient, *, request_day: date | None = None) -> PageCounts:
    day = feed.day.isoformat()
    counts = PageCounts()
    for phrase in feed.phrases:
        with connect_db(db_path, read_only=True) as conn:
            completed = dict(conn.execute("SELECT page,returned FROM himalayas_pages WHERE run_date=? AND phrase=?",
                                          (day, phrase)))
            backfill = next_page(conn, phrase, day)
        for page in (1, backfill):
            if page == 1 and 1 in completed:
                if not completed[1]:
                    break
                continue
            if page > 1 and any(p > 1 for p in completed):
                break
            charged = (request_day or datetime.now(feed.zone).date()).isoformat()
            try:
                if not _reserve(db_path, charged):
                    counts.deferred = True
                    return counts
                payload = client.get_json(ENDPOINT, q=phrase, country="US", sort="recent", page=page)
                fetched, inserted = _store_page(db_path, day, phrase, page, payload)
            except RateLimited as error:
                with connect_db(db_path) as conn:
                    conn.execute("UPDATE himalayas_usage SET retry_after=MAX(retry_after,?) WHERE request_day=?",
                                 (error.retry_after, charged))
                counts.error = str(error)
                return counts
            except BoardFetchError as error:
                counts.error = f"{phrase} page {page} ({error})"
                break
            counts.fetched += fetched
            counts.inserted += inserted
            counts.pages += 1
            if not fetched:
                break
    return counts
