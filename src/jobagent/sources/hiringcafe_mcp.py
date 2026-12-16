"""Public HiringCafe job discovery over its JSON Streamable HTTP MCP endpoint."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from itertools import groupby
import json
from pathlib import Path
import re
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx

from jobagent.db import connect_db
from jobagent.pipeline.filters import FilterPolicy, load_filter_policy
from jobagent.pipeline.locations import classify_location
from jobagent.pipeline.pay import encode_bands, text_bands
from jobagent.pipeline.markets import SEARCH_LOCATIONS
from jobagent.pipeline.titles import contains_denied_term, title_alternatives, words
from jobagent.sources.common import BoardFetchError, RawPosting, USER_AGENT, office_locations, retry_after_timestamp


ENDPOINT = "https://hiringcafe.com/api/mcp"
MAX_REQUESTS_PER_DAY = 20
MAX_DETAILS_PER_DAY = 10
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
    timezone: ZoneInfo = ZoneInfo("America/Los_Angeles")
    physical_search: str | None = None

    @property
    def name(self) -> str:
        scope = "US remote" if self.remote else self.physical_search or f"Fremont {self.radius:g} mi"
        experience = "" if self.maximum_required_years is None else f" · up to {self.maximum_required_years:g} years"
        return f"HiringCafe {self.track.upper()} · {self.phrase} · {scope}{experience}"

    def arguments(self) -> dict:
        scope = ({"location": "United States", "workplace_types": ["Remote"]} if self.remote
                 else {"location": "Fremont, CA", "radius_miles": self.radius})
        if not self.remote and self.physical_search:
            scope = {"location": self.physical_search, "workplace_types": ["Hybrid", "Onsite"]}
            if self.physical_search != "United States":
                scope["radius_miles"] = self.radius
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
    policy: FilterPolicy | None = None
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
    planned = []
    seen = set()
    for track_index, track in enumerate(policy.tracks):
        rule = config["tracks"][track.name]
        extra = rule.get("discovery_phrases", [])
        if not isinstance(extra, list) or any(not isinstance(p, str) or not p.strip() for p in extra):
            raise ValueError(f"Set tracks.{track.name}.discovery_phrases to a list of plain search phrases.")
        priority = list(dict.fromkeys(" ".join(p.split()).casefold() for p in extra))
        query_phrases = (" ".join(group) for group in title_alternatives(rule["title_query"]))
        titles = dict.fromkeys(" ".join(phrase.split()).casefold() for phrase in query_phrases)
        alternatives = [phrase for phrase in titles if phrase not in priority]
        phrase, visit = _nightly_phrase(priority, alternatives, day.toordinal() + track_index)
        if phrase in seen:
            continue
        seen.add(phrase)
        # Each location periodically gets a broader search for employers with missing metadata.
        broad_turn = (visit + track_index) % 4
        physical = None
        if policy.markets:
            # Give one physical slot to the whole US and advance the other tracks through metro centers.
            cycle, turn = divmod(day.toordinal() + track_index, len(policy.tracks))
            index = cycle * (len(policy.tracks) - 1) + turn - 1 + track_index * (len(policy.markets) // len(policy.tracks))
            physical = SEARCH_LOCATIONS[policy.markets[index % len(policy.markets)]] if turn else "United States"
        for remote in (True, False):
            omit_years = broad_turn == (0 if remote else 2)
            planned.append(Search(day, track.name, phrase, remote, policy.max_age_days, policy.radius_miles,
                                  limit, None if omit_years else policy.maximum_required_years, policy.timezone, None if remote else physical))
    return planned


def _nightly_phrase(priority: list[str], alternatives: list[str], day: int) -> tuple[str, int]:
    """Choose one title per track. Spend two turns on priority phrases for each turn on aliases."""
    if priority and alternatives:
        cycle, turn = divmod(day, 3)
        if turn == 2:
            pool, index = alternatives, cycle
        else:
            pool, index = priority, 2 * cycle + turn
    else:
        pool, index = priority or alternatives, day
    visit, position = divmod(index, len(pool))
    return pool[position], visit


def cafe_feeds(path: Path, day: date | None = None) -> list[HiringCafeFeed]:
    searches = searches_for(path, day)
    return [HiringCafeFeed(tuple(searches), load_filter_policy(path))] if searches else []


class _JobNotFound(BoardFetchError):
    """HiringCafe explicitly confirmed that this job ID is unavailable."""


class DetailBudgetReached(BoardFetchError):
    """The remaining IDs stay queued for a later day."""


class RequestBudgetReached(BoardFetchError):
    """Discovery pauses until the next search day. Cached results can still be used."""


class HiringCafeClient:
    def __init__(self, http: httpx.Client, db: Path, day: date, timezone: ZoneInfo | None = None, *, interval: float = 1.0):
        self.http, self.db, self.day = http, db, day.isoformat()
        self.timezone = timezone
        self.interval, self.next_call = interval, 0.0
        self.headers = {"Accept": "application/json, text/event-stream", "User-Agent": USER_AGENT}
        self.sequence = 0
        self.ready = False
        self.blocked: BoardFetchError | None = None

    @property
    def request_day(self) -> str:
        # The normal fetcher supplies the local timezone. Replays use a fixed day.
        return datetime.now(self.timezone).date().isoformat() if self.timezone else self.day

    def _reserve(self, detail: bool, *, minimum_remaining: int = 1) -> str:
        if self.blocked:
            raise self.blocked
        with connect_db(self.db) as conn:
            conn.execute("BEGIN IMMEDIATE")
            request_day = self.request_day
            until = conn.execute("SELECT MAX(retry_after) FROM hiringcafe_runs").fetchone()[0]
            if until and until > time.time():
                self.blocked = BoardFetchError(f"HiringCafe rate limited until {datetime.fromtimestamp(until, UTC):%Y-%m-%d %H:%M:%S UTC}")
            else:
                conn.execute("INSERT OR IGNORE INTO hiringcafe_runs(run_date) VALUES (?)", (self.day,))
                if request_day != self.day:
                    conn.execute("INSERT OR IGNORE INTO hiringcafe_runs(run_date) VALUES (?)", (request_day,))
                if detail and conn.execute("SELECT details FROM hiringcafe_runs WHERE run_date=?", (request_day,)).fetchone()[0] >= MAX_DETAILS_PER_DAY:
                    raise DetailBudgetReached("Daily HiringCafe description budget reached")
                reserved = conn.execute("""UPDATE hiringcafe_runs SET requests=requests+1, details=details+?
                                           WHERE run_date=? AND requests <= ?""",
                                        (int(detail), request_day, MAX_REQUESTS_PER_DAY - minimum_remaining))
                if not reserved.rowcount:
                    self.blocked = RequestBudgetReached(f"HiringCafe request budget reached for {request_day}")
        if self.blocked:
            raise self.blocked
        return request_day

    def _rpc(self, method: str, params: dict, *, notify: bool = False) -> dict:
        delay = self.next_call - time.monotonic()
        if delay > 0 and not self.blocked:
            time.sleep(delay)
        # Open a fresh session only if its two setup calls leave room for a tool call.
        request_day = self._reserve(method == "tools/call" and params.get("name") == "get_job_details",
                                    minimum_remaining=3 if method == "initialize" else 1)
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
            until = retry_after_timestamp(response.headers.get("Retry-After", ""))
            with connect_db(self.db) as conn:
                conn.execute("UPDATE hiringcafe_runs SET retry_after=MAX(retry_after, ?) WHERE run_date=?", (until, request_day))
            self.blocked = BoardFetchError(f"HiringCafe HTTP 429 · retry after {datetime.fromtimestamp(until, UTC):%Y-%m-%d %H:%M:%S UTC}")
            raise self.blocked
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
                                              "clientInfo": {"name": "jobagent", "version": "0.0.30"}})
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
        previews = {}
        hits = search_hits(self._call("search_jobs", args), search.limit, previews=previews)
        with connect_db(self.db) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cached = json.loads(conn.execute("SELECT searches FROM hiringcafe_runs WHERE run_date=?", (self.day,)).fetchone()[0])
            if key in cached:
                return cached[key]
            ids = cached[key] = list(hits)
            conn.executemany("""INSERT INTO hiringcafe_seen VALUES (?,?)
                                ON CONFLICT(external_id) DO UPDATE SET first_seen_on=MIN(first_seen_on,excluded.first_seen_on)""",
                             ((i, self.day) for i in ids))
            conn.executemany("""
                INSERT INTO hiringcafe_queue(external_id, posted_on, first_seen_on, preview)
                SELECT :id, :posted, :day, :preview WHERE NOT EXISTS (SELECT 1 FROM hiringcafe_jobs WHERE external_id=:id)
                  AND NOT EXISTS (SELECT 1 FROM hiringcafe_unavailable WHERE external_id=:id AND run_date=:day)
                ON CONFLICT(external_id) DO UPDATE SET posted_on=COALESCE(excluded.posted_on,posted_on),
                    preview=COALESCE(excluded.preview, preview)
            """, ({"id": i, "posted": posted, "day": self.day,
                   "preview": previews.get(i)} for i, posted in hits.items()))
            conn.execute("UPDATE hiringcafe_runs SET searches=? WHERE run_date=?", (json.dumps(cached), self.day))
        return ids

    def least_recent_searches(self, searches: tuple[Search, ...]) -> list[Search]:
        cutoff = (date.fromisoformat(self.day) - timedelta(days=searches[0].age)).isoformat()
        with connect_db(self.db, read_only=True) as conn:
            previous = dict(conn.execute("""SELECT e.key, MAX(r.run_date) FROM hiringcafe_runs r, json_each(r.searches) e
                                            WHERE r.run_date BETWEEN ? AND ? GROUP BY e.key""", (cutoff, self.day)))
        return sorted(searches, key=lambda s: (s.maximum_required_years is None, previous.get(s.cache_key, "")))

    def pending_details(self, age: int, policy: FilterPolicy | None = None) -> list[str]:
        cutoff = (date.fromisoformat(self.day) - timedelta(days=age)).isoformat()
        with connect_db(self.db) as conn:
            conn.execute("DELETE FROM hiringcafe_queue WHERE COALESCE(posted_on,first_seen_on) < ?", (cutoff,))
            used = conn.execute("SELECT details FROM hiringcafe_runs WHERE run_date=?", (self.request_day,)).fetchone()
            remaining = max(0, MAX_DETAILS_PER_DAY - (used[0] if used else 0))
            if not remaining:
                return []
            # Only read through the last tied date needed to spend today's allowance.
            rows = conn.execute("""SELECT external_id, COALESCE(posted_on,first_seen_on) AS freshness, preview
                                   FROM hiringcafe_queue ORDER BY freshness DESC, first_seen_on, external_id""")
            selected = []
            for _, tied in groupby(rows, key=lambda r: r[1]):
                ordered = sorted(tied, key=lambda r: _detail_priority(r[2], policy))
                selected.extend(r[0] for r in ordered[:remaining - len(selected)])
                if len(selected) == remaining:
                    break
        return selected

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


def _text(result: dict) -> str:
    content = result.get("content")
    if not isinstance(content, list):
        return ""
    return "\n".join(block["text"] for block in content if isinstance(block, dict)
                     and block.get("type") == "text" and isinstance(block.get("text"), str)).strip()


def _detail_priority(preview, policy):
    """Break date ties only. A card cannot reject a job or replace a full description."""
    if not preview or not policy:
        return 2
    title, location, mode, years = json.loads(preview)
    title = f" {words(title)} "
    matching = [t for t in policy.tracks if t.matches(title)]
    if matching and all(contains_denied_term(title, t.denied_terms) for t in matching):
        return 4
    floor = re.match(r"^(?:at least )?(\d+)\s*(?:\+|[-–]|years?\b)", years, re.I)
    if (floor and policy.maximum_required_years is not None
            and int(floor[1]) > policy.maximum_required_years and "preferred" not in years.lower()):
        return 4
    if location:
        where = f"Remote, {location}" if mode.lower() == "remote" else location
        if classify_location(where, "", policy.radius_miles, policy.markets) == "outside":
            return 4
    if not matching:
        return 2
    if re.search(r"\b(?:sr|senior|lead|manager|head|principal|director|staff)\b", title):
        return 3
    return 0 if any(t.name in {"da", "ds"} for t in matching) else 1


def search_hits(result: dict, limit: int, *, previews=None) -> dict[str, str | None]:
    text = _text(result)
    if text.startswith("No jobs matched that search on HiringCafe."):
        return {}
    header = re.match(r"^## HiringCafe job results \(showing (\d+) of [\d,]+\+? match(?:es)?\)", text, re.I)
    hits = []
    for section in re.split(r"(?m)^### ", text)[1:]:
        fields = dict(_FIELD.findall(section.split("\n\n", 1)[0]))
        if _ID.fullmatch(fields.get("Job ID", "")):
            heading = re.match(r"\[([^\n]{1,240})\]\(", section)
            if previews is not None and heading:
                previews[fields["Job ID"]] = json.dumps([
                    heading[1], fields.get("Location", "")[:300], fields.get("Workplace", "")[:32],
                    (fields.get("Experience") or fields.get("Years of experience", ""))[:120],
                ])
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
            if previews is not None:
                for card in entries:
                    if isinstance(card.get("title"), str) and card["title"]:
                        previews.setdefault(card["id"], json.dumps([card["title"][:240], "", "", ""]))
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
    pay_fields = {k.casefold(): v for k, v in fields.items()}
    pay = next((pay_fields[k] for k in ("base salary", "salary", "salary range", "pay", "pay range") if pay_fields.get(k)), "")
    employment_type = pay_fields.get("employment type", "")
    description = sections[1].strip()
    bands = ()
    if pay and not re.search(r"\b(?:estimated?|ote|on[- ]target earnings|total compensation)\b", pay, re.I):
        bands = text_bands(f"Base salary: {pay}", employment_type + "\n" + description)
    return title[3], RawPosting(title[1], url, description, office_locations(locations, fields.get("Workplace")), fields.get("Posted", "").strip(),
                                encode_bands(bands), employment_type)
