"""Public HiringCafe job discovery over its JSON Streamable HTTP MCP endpoint."""

from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from itertools import zip_longest
import json
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

import httpx

from jobagent.db import connect_db
from jobagent.pipeline.filters import load_filter_policy
from jobagent.pipeline.titles import title_alternatives
from jobagent.sources.common import BoardFetchError, RawPosting, USER_AGENT


ENDPOINT = "https://hiringcafe.com/api/mcp"
MAX_REQUESTS_PER_DAY = 240
MAX_DETAILS_PER_DAY = 40
_VERSION = "2025-06-18"
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_FIELD = re.compile(r"^- \*\*([^*\n]+):\*\*[ \t]*([^\n]*)$", re.MULTILINE)
_TITLE = re.compile(r"^# \[(.+)\]\((https?://[^\s]+)\)\s*\n\*\*(.+?)\*\*[ \t]*$", re.MULTILINE)


@dataclass(frozen=True)
class Search:
    day: date
    track: str
    phrase: str
    remote: bool
    age: int
    radius: float
    limit: int
    maximum_required_years: float | None = None

    @property
    def name(self) -> str:
        scope = "US remote" if self.remote else f"Fremont {self.radius:g} mi"
        experience = "" if self.maximum_required_years is None else f" · up to {self.maximum_required_years:g} years"
        return f"HiringCafe {self.track.upper()} · {self.phrase} · {scope}{experience}"

    def arguments(self) -> dict:
        scope = ({"location": "United States", "workplace_types": ["Remote"]} if self.remote
                 else {"location": "Fremont, CA", "radius_miles": self.radius})
        args = {"search": self.phrase, **scope, "posted_within_days": self.age, "limit": self.limit}
        if self.maximum_required_years is not None:
            args["max_years_experience"] = self.maximum_required_years
        return args

    @property
    def cache_key(self) -> str:
        return json.dumps(self.arguments(), sort_keys=True)


@dataclass(frozen=True)
class HiringCafeFeed:
    searches: tuple[Search, ...]
    name = "HiringCafe"
    key = "hiringcafe/discovery"


def searches_for(path: Path, day: date | None = None) -> list[Search]:
    config = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise ValueError(f"{path} must contain a configuration object.")
    settings = config.get("hiringcafe", {})
    if not isinstance(settings, dict) or type(settings.get("enabled", False)) is not bool:
        raise ValueError("Set hiringcafe.enabled to true or false.")
    if not settings.get("enabled"):
        return []
    limit = settings.get("results_per_search", settings.get("results_per_track", 25))
    if type(limit) is not int or not 1 <= limit <= 25:
        raise ValueError("Set hiringcafe.results_per_search to an integer from 1 to 25.")
    policy = load_filter_policy(path)
    day = day or datetime.now(policy.timezone).date()
    by_track = []
    for track in policy.tracks:
        rule = config["tracks"][track.name]
        extra = rule.get("discovery_phrases", [])
        if not isinstance(extra, list) or any(not isinstance(p, str) or not p.strip() for p in extra):
            raise ValueError(f"Set tracks.{track.name}.discovery_phrases to a list of plain search phrases.")
        phrases = [*extra, *(" ".join(group) for group in title_alternatives(rule["title_query"]))]
        by_track.append([(track.name, p) for p in phrases])
    planned = []
    seen = set()
    for row in zip_longest(*by_track):
        for entry in row:
            if entry is None:
                continue
            track, phrase = entry
            phrase = " ".join(phrase.split()).casefold()
            if phrase in seen:
                continue
            seen.add(phrase)
            for remote in (True, False):
                planned.append(Search(day, track, phrase, remote, policy.max_age_days, policy.radius_miles,
                                      limit, policy.maximum_required_years))

    # Keep room for the handshake and full descriptions. Give three quarters of the
    # search budget to the experience-filtered queries. The wider queries also find
    # employers with missing experience data, with each scope visited in turn.
    search_budget = MAX_REQUESTS_PER_DAY - MAX_DETAILS_PER_DAY - 2
    broad_budget = search_budget // 4

    def cohort(capacity: int) -> list[Search]:
        days = (len(planned) + capacity - 1) // capacity
        return planned[day.toordinal() % days::days] if planned else []

    filtered = cohort(search_budget - broad_budget)
    broad = [replace(s, maximum_required_years=None) for s in cohort(broad_budget)]
    return filtered + broad


def cafe_feeds(path: Path, day: date | None = None) -> list[HiringCafeFeed]:
    searches = searches_for(path, day)
    return [HiringCafeFeed(tuple(searches))] if searches else []


class _JobNotFound(BoardFetchError):
    """HiringCafe explicitly confirmed that this job ID is unavailable."""


class DetailBudgetReached(BoardFetchError):
    """The remaining IDs stay queued for a later day."""


class HiringCafeClient:
    def __init__(self, http: httpx.Client, db: Path, day: date, *, interval: float = 1.0):
        self.http, self.db, self.day = http, db, day.isoformat()
        self.interval, self.next_call = interval, 0.0
        self.headers = {"Accept": "application/json, text/event-stream", "User-Agent": USER_AGENT}
        self.sequence = 0
        self.ready = False
        self.blocked = ""

    def _reserve(self, detail: bool) -> None:
        if self.blocked:
            raise BoardFetchError(self.blocked)
        with connect_db(self.db) as conn:
            conn.execute("BEGIN IMMEDIATE")
            until = conn.execute("SELECT MAX(retry_after) FROM hiringcafe_runs").fetchone()[0]
            if until and until > time.time():
                self.blocked = f"HiringCafe rate limited until {datetime.fromtimestamp(until, UTC):%Y-%m-%d %H:%M:%S UTC}"
            else:
                conn.execute("INSERT OR IGNORE INTO hiringcafe_runs(run_date) VALUES (?)", (self.day,))
                if detail and conn.execute("SELECT details FROM hiringcafe_runs WHERE run_date=?", (self.day,)).fetchone()[0] >= MAX_DETAILS_PER_DAY:
                    raise DetailBudgetReached("Daily HiringCafe description budget reached")
                reserved = conn.execute("""UPDATE hiringcafe_runs SET requests=requests+1, details=details+?
                                           WHERE run_date=? AND requests < ?""", (int(detail), self.day, MAX_REQUESTS_PER_DAY))
                if not reserved.rowcount:
                    self.blocked = f"HiringCafe request budget reached for {self.day}"
        if self.blocked:
            raise BoardFetchError(self.blocked)

    def _rpc(self, method: str, params: dict, *, notify: bool = False) -> dict:
        delay = self.next_call - time.monotonic()
        if delay > 0 and not self.blocked:
            time.sleep(delay)
        self._reserve(method == "tools/call" and params.get("name") == "get_job_details")
        self.next_call = time.monotonic() + self.interval
        request = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            self.sequence += 1
            request["id"] = self.sequence
        try:
            response = self.http.post(ENDPOINT, json=request, headers=self.headers)
        except httpx.RequestError as error:
            raise BoardFetchError(f"{type(error).__name__} contacting HiringCafe") from error
        if response.status_code == 429:
            until = _retry_after(response.headers.get("Retry-After", ""))
            with connect_db(self.db) as conn:
                conn.execute("UPDATE hiringcafe_runs SET retry_after=MAX(retry_after, ?) WHERE run_date=?", (until, self.day))
            self.blocked = f"HiringCafe HTTP 429 · retry after {datetime.fromtimestamp(until, UTC):%Y-%m-%d %H:%M:%S UTC}"
            raise BoardFetchError(self.blocked)
        if not response.is_success:
            raise BoardFetchError(f"HTTP {response.status_code} from HiringCafe")
        if notify:
            return {}
        try:
            payload = response.json()
        except ValueError as error:
            raise BoardFetchError("Invalid JSON response from HiringCafe MCP") from error
        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0" or payload.get("id") != self.sequence:
            raise BoardFetchError("Unexpected HiringCafe MCP response envelope")
        if not isinstance(payload.get("result"), dict):
            raise BoardFetchError(f"HiringCafe MCP rejected {method}")
        if method == "initialize" and response.headers.get("Mcp-Session-Id"):
            self.headers["Mcp-Session-Id"] = response.headers["Mcp-Session-Id"]
        return payload["result"]

    def _call(self, name: str, arguments: dict) -> dict:
        if not self.ready:
            result = self._rpc("initialize", {"protocolVersion": _VERSION, "capabilities": {},
                                              "clientInfo": {"name": "jobagent", "version": "0.0.10"}})
            version = result.get("protocolVersion")
            if version not in (_VERSION, "2025-03-26"):
                raise BoardFetchError("Unsupported MCP version from HiringCafe")
            self.headers["MCP-Protocol-Version"] = version
            self._rpc("notifications/initialized", {}, notify=True)
            self.ready = True
        result = self._rpc("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            if name == "get_job_details" and _text(result).startswith(f'No HiringCafe job found with ID "{arguments["job_id"]}".'):
                raise _JobNotFound(arguments["job_id"])
            raise BoardFetchError(f"HiringCafe tool {name} returned an error")
        return result

    def search(self, search: Search) -> list[str]:
        args = search.arguments()
        key = search.cache_key
        with connect_db(self.db, read_only=True) as conn:
            row = conn.execute("SELECT searches FROM hiringcafe_runs WHERE run_date=?", (self.day,)).fetchone()
        if row and key in (cached := json.loads(row[0])):
            return cached[key]
        hits = search_hits(self._call("search_jobs", args), search.limit)
        with connect_db(self.db) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cached = json.loads(conn.execute("SELECT searches FROM hiringcafe_runs WHERE run_date=?", (self.day,)).fetchone()[0])
            if key in cached:
                return cached[key]
            ids = cached[key] = list(hits)
            conn.executemany("""
                INSERT INTO hiringcafe_queue(external_id, posted_on, first_seen_on)
                SELECT :id, :posted, :day WHERE NOT EXISTS (SELECT 1 FROM hiringcafe_jobs WHERE external_id=:id)
                  AND NOT EXISTS (SELECT 1 FROM hiringcafe_unavailable WHERE external_id=:id AND run_date=:day)
                ON CONFLICT(external_id) DO UPDATE SET posted_on=COALESCE(excluded.posted_on,posted_on)
            """, ({"id": i, "posted": posted, "day": self.day} for i, posted in hits.items()))
            conn.execute("UPDATE hiringcafe_runs SET searches=? WHERE run_date=?", (json.dumps(cached), self.day))
        return ids

    def least_recent_searches(self, searches: tuple[Search, ...]) -> list[Search]:
        cutoff = (date.fromisoformat(self.day) - timedelta(days=searches[0].age)).isoformat()
        with connect_db(self.db, read_only=True) as conn:
            previous = dict(conn.execute("""SELECT e.key, MAX(r.run_date) FROM hiringcafe_runs r, json_each(r.searches) e
                                            WHERE r.run_date BETWEEN ? AND ? GROUP BY e.key""", (cutoff, self.day)))
        return sorted(searches, key=lambda s: (s.maximum_required_years is None, previous.get(s.cache_key, "")))

    def pending_details(self, age: int) -> list[str]:
        cutoff = (date.fromisoformat(self.day) - timedelta(days=age)).isoformat()
        with connect_db(self.db) as conn:
            conn.execute("DELETE FROM hiringcafe_queue WHERE COALESCE(posted_on,first_seen_on) < ?", (cutoff,))
            used = conn.execute("SELECT details FROM hiringcafe_runs WHERE run_date=?", (self.day,)).fetchone()
            remaining = max(0, MAX_DETAILS_PER_DAY - (used[0] if used else 0))
            ids = conn.execute("""SELECT external_id FROM hiringcafe_queue
                                  ORDER BY COALESCE(posted_on,first_seen_on) DESC, first_seen_on, external_id
                                  LIMIT ?""", (remaining,)).fetchall()
        return [i for (i,) in ids]

    def details(self, external_id: str) -> tuple[str, RawPosting] | None:
        key = self.day, external_id
        with connect_db(self.db, read_only=True) as conn:
            if conn.execute("SELECT 1 FROM hiringcafe_unavailable WHERE run_date=? AND external_id=?", key).fetchone():
                return None
        try:
            result = self._call("get_job_details", {"job_id": external_id})
        except _JobNotFound:
            with connect_db(self.db) as conn:
                conn.execute("INSERT OR IGNORE INTO hiringcafe_unavailable(run_date,external_id) VALUES (?,?)", key)
                conn.execute("DELETE FROM hiringcafe_queue WHERE external_id=?", (external_id,))
            return None
        return detail_posting(result, external_id)


def _retry_after(value: str) -> float:
    now = time.time()
    if re.fullmatch(r"\d{1,9}", value):
        return now + int(value)
    try:
        return max(now, parsedate_to_datetime(value).timestamp())
    except (TypeError, ValueError, OverflowError):
        return now + 900


def _text(result: dict) -> str:
    content = result.get("content")
    if not isinstance(content, list):
        return ""
    return "\n".join(block["text"] for block in content if isinstance(block, dict)
                     and block.get("type") == "text" and isinstance(block.get("text"), str)).strip()


def search_hits(result: dict, limit: int) -> dict[str, str | None]:
    text = _text(result)
    if text.startswith("No jobs matched that search on HiringCafe."):
        return {}
    header = re.match(r"^## HiringCafe job results \(showing (\d+) of [\d,]+\+? match(?:es)?\)", text, re.I)
    hits = []
    for section in re.split(r"(?m)^### ", text)[1:]:
        fields = dict(_FIELD.findall(section.split("\n\n", 1)[0]))
        if _ID.fullmatch(fields.get("Job ID", "")):
            try:
                posted = date.fromisoformat(fields.get("Posted", "").strip()).isoformat()
            except ValueError:
                posted = None
            hits.append((fields["Job ID"], posted))
    if header and len(hits) >= min(limit, int(header[1])):
        return dict(hits[:limit])
    # Some clients receive structured cards. The displayed subset can be shorter
    # than the real result list, so only accept a complete bounded page here.
    meta = result.get("_meta")
    cards = meta.get("hiringcafe.com/job-cards") if isinstance(meta, dict) else None
    if isinstance(cards, dict) and isinstance(cards.get("jobs"), list) and type(cards.get("returned")) is int:
        count = min(cards["returned"], limit)
        entries = cards["jobs"][:count]
        expected = min(int(header[1]), limit) if header else count
        if count >= 0 and expected == count and len(entries) == count and all(isinstance(c, dict) and isinstance(c.get("id"), str)
                                                        and _ID.fullmatch(c["id"]) for c in entries):
            dates = dict(hits)
            return {c["id"]: dates.get(c["id"]) for c in entries}
    raise BoardFetchError("Unrecognized or incomplete HiringCafe search results")


def search_ids(result: dict, limit: int) -> list[str]:
    return list(search_hits(result, limit))


def detail_posting(result: dict, external_id: str) -> tuple[str, RawPosting]:
    sections = re.split(r"(?im)^## Full description[ \t]*\r?$", _text(result), maxsplit=1)
    if len(sections) != 2 or not sections[1].strip():
        raise BoardFetchError("HiringCafe did not provide a full job description")
    metadata = sections[0].split("\n## ", 1)[0]
    title = _TITLE.search(metadata)
    fields = dict(_FIELD.findall(metadata))
    if not title or fields.get("Job ID", "").strip() != external_id:
        raise BoardFetchError("HiringCafe detail did not identify the requested job")
    url = fields.get("View & apply", "").strip() or title[2]
    link = re.fullmatch(r"\[.+?\]\((https?://[^\s]+)\)", url)
    if link:
        url = link[1]
    try:
        target = urlsplit(url)
        valid = target.scheme in {"https", "http"} and target.hostname and target.username is None
    except ValueError:
        valid = False
    if not valid:
        raise BoardFetchError("Invalid application link from HiringCafe")
    location = fields.get("Location", "").strip()
    locations = [loc.strip() for loc in re.split(r"\s+or\s+|\s*;\s*", location) if loc.strip()]
    if fields.get("Workplace", "").strip().casefold() == "remote":
        locations = [f"Remote, {loc}" if not re.search(r"\bremote\b", loc, re.I) else loc for loc in locations] or ["Remote"]
    return title[3], RawPosting(title[1], url, sections[1].strip(), tuple(locations), fields.get("Posted", "").strip())
