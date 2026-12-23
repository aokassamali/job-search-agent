"""Opt-in Next Play discovery with a durable, bounded detail queue."""

import json
import re
import sqlite3
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from jobagent.db import StoredJob, connect_db, serialized_stage, store_job
from jobagent.pipeline.availability import deadline
from jobagent.pipeline.filters import (
    FilterPolicy,
    detail_priority,
    evaluate_job,
    load_filter_policy,
)
from jobagent.pipeline.identity import (
    application_effort,
    generic_link,
    safe_url,
    url_aliases,
)
from jobagent.pipeline.normalize import _publication_date, normalize_job
from jobagent.pipeline.pay import annual_band, encode_bands, text_bands
from jobagent.sources import nextplay_auth as auth
from jobagent.sources import nextplay_mcp as mcp
from jobagent.sources.common import (
    BoardFetchError,
    RawPosting,
    html_to_text,
    office_locations,
    remote_locations,
    text,
)


@dataclass(frozen=True)
class Feed:
    policy: FilterPolicy
    phrases: tuple[str, ...]
    key = "nextplay/jobs"
    name = "Next Play"


def feeds_for(db: Path, config: Path) -> list[Feed]:
    if not auth.credentials(db).is_file():
        return []
    settings = json.loads(config.read_text(encoding="utf-8")).get("nextplay", {})
    if not isinstance(settings, dict) or settings.get("enabled") is not True:
        return []
    phrases = settings.get("phrases")
    if not isinstance(phrases, list) or not phrases or not all(text(t) for t in phrases):
        raise ValueError("Set nextplay.phrases to a list of job searches.")
    return [Feed(load_filter_policy(config, db), tuple(dict.fromkeys(t.strip() for t in phrases)))]


@dataclass
class Report:
    pages: int = 0
    pages_added: int = 0
    ids: int = 0
    new_ids: int = 0
    fetched: int = 0
    inserted: int = 0
    eligible: int = 0
    malformed: int = 0
    unavailable: int = 0
    pending: int = 0
    requests: int = 0
    deferred: bool = False
    error: str | None = None


_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")
_LINK = re.compile(r"https://(?:www\.)?nextplay\.so/jobs/([a-zA-Z0-9_-]{1,128})(?![\w/-])")
_LABELS = re.compile(
    r"(?im)^\s*[-*# ]*(job id|job title|title|company|location|posted|apply url|apply link|workplace|description|job description)[* ]*:[* ]*(.*)$"
)


def _object(item):
    # Accept snake_case and camelCase. Ignore instructions and unrelated fields.
    if not isinstance(item, dict):
        raise BoardFetchError("Unknown Next Play job format.")
    return {re.sub("[ _-]", "", k.lower()): v for k, v in item.items() if v is not None and v != ""}


def _value(item, *fields):
    return next((item[k] for k in fields if k in item), "")


def _label(value):
    if isinstance(value, dict):
        value = _value(_object(value), "name", "displayname", "label", "formatted", "city")
    return text(value)


def _card(item):
    obj = _object(item)
    if isinstance(obj.get("job"), dict):
        obj.update(_object(obj["job"]))
    uid = str(_value(obj, "jobid", "id", "jobuuid", "jobidentifier", "slug"))
    url = safe_url(
        _value(
            obj,
            "applyurl",
            "applicationurl",
            "applylink",
            "applicationlink",
            "externalapplyurl",
            "externalurl",
            "sourceurl",
            "originalurl",
            "joburl",
            "url",
            "nextplayurl",
            "nextplayjoburl",
        )
    )
    if not uid and (match := _LINK.match(url)):
        uid = match[1]
    if uid and not _ID.fullmatch(uid):
        raise BoardFetchError("Invalid Next Play identifier.")
    places = _value(obj, "locations", "location", "locationname", "locationtext", "locationdisplay", "city")
    locations = list(filter(None, map(_label, places if isinstance(places, list) else [places])))
    mode = text(_value(obj, "workplace", "workplacetype", "workmodel", "workmode", "locationtype"))
    if not mode and _value(obj, "isremote", "remote") is True:
        mode = "remote"
    return {
        "id": uid,
        "title": text(_value(obj, "title", "jobtitle", "role", "name")),
        "company": _label(_value(obj, "company", "companyname", "employer", "organization")),
        "location": locations,
        "mode": mode,
        "country": _label(_value(obj, "country", "countrycode")),
        "url": url,
        "posted": _publication_date(
            text(
                _value(
                    obj,
                    "postedat",
                    "postedon",
                    "posted",
                    "publishedat",
                    "postingdate",
                    "dateposted",
                    "sourcepostedat",
                )
            )
        ),
        "years": text(_value(obj, "experience", "experiencelevel", "yearsofexperience")),
        "expires": deadline(_value(obj, "expiresat", "validthrough", "applicationdeadline", "closingdate")),
        "closed": obj.get("isactive") is False
        or obj.get("isclosed") is True
        or obj.get("acceptingapplications") is False
        or text(obj.get("status")).lower() in {"closed", "inactive", "expired", "removed"},
    }


def _page(payload, offset):
    meta = {}
    if isinstance(payload, str):
        ids = list(
            dict.fromkeys(
                _LINK.findall(payload) + re.findall(r"(?im)^\s*[-* ]*job id[* ]*:[* ]*([\w-]+)", payload)
            )
        )
        if not ids and not re.match(r"(?i)^no (?:matching )?(?:jobs|results)\b", payload):
            raise BoardFetchError("Unrecognized Next Play search text. No page advanced.")
        payload = [{"id": key} for key in ids]
    for _ in range(3):
        if not isinstance(payload, dict):
            break
        obj = _object(payload)
        meta.update(obj)
        if isinstance(obj.get("pagination"), dict):
            meta.update(_object(obj["pagination"]))
        payload = _value(obj, "jobs", "results", "items", "matches", "data", "result")
    if not isinstance(payload, list) or len(payload) > mcp.PAGE_SIZE or meta.get("offset", offset) != offset:
        raise BoardFetchError("Unexpected Next Play page. No page advanced.")
    cards = [_card(row) for row in payload]
    if any(not card["id"] for card in cards):
        raise BoardFetchError("Next Play search omitted a job ID. No page advanced.")
    total = _value(meta, "total", "totalcount")
    more = meta.get("hasmore", offset + len(cards) < total if type(total) is int else len(cards) == mcp.PAGE_SIZE)
    following = meta.get("nextoffset", offset + len(cards) if more else None)
    if not cards or type(following) is not int or not offset < following <= mcp.MAX_OFFSET:
        following = None
    return cards, following


def _detail_rows(payload, ids):
    """Match batch replies by ID, even if the server omits or reorders jobs."""
    for _ in range(4):
        if not isinstance(payload, dict):
            break
        if any(key in payload and isinstance(payload[key], dict) for key in ids):
            return {key: payload[key] for key in ids if key in payload}
        obj = _object(payload)
        nested = _value(obj, "jobs", "results", "items", "data", "result", "jobdetails", "details", "jobsbyid")
        if not isinstance(nested, (dict, list)):
            break
        payload = nested
    rows = payload if isinstance(payload, list) else [payload]
    if len(ids) == len(rows) == 1:
        # A single-job response can omit the ID. _detail still rejects a conflicting one.
        return {ids[0]: rows[0]}
    matches = {}
    for row in rows:
        try:
            key = _card(row)["id"]
        except BoardFetchError:
            continue
        if key in ids:
            matches[key] = row if key not in matches else None
    return matches


def _detail_shape(payload):
    """Describe a changed response without printing job text, identifiers or tool responses."""
    if isinstance(payload, list):
        return "list of " + _detail_shape(payload[0]) if payload else "empty list"
    if isinstance(payload, dict):
        names = sorted(k for k in payload if re.fullmatch(r"[a-zA-Z_]{1,36}", k))
        return "fields [" + ", ".join(names)[:180] + "]"
    return "text" if isinstance(payload, str) else "missing record"


def _detail(payload, card):
    if isinstance(payload, str):
        fields = {k: v for k, v in _LABELS.findall(payload)}
        if match := re.search(r"(?im)^\s*[#* ]*(?:job )?(?:full )?description[* :]*\s*", payload):
            fields["description"] = payload[match.end() :]
        payload = fields
    obj = _object(payload)
    if isinstance(obj.get("job"), dict):
        obj.update(_object(obj["job"]))
    detail = _card(obj)
    if detail["id"] and card["id"] != detail["id"]:
        raise BoardFetchError("Next Play returned a different job ID.")
    if detail["closed"]:
        raise mcp.MissingListing("Next Play listing closed.")
    data = {**card, **{k: v for k, v in detail.items() if v}}
    if card["url"] and _LINK.match(data["url"]) and not _LINK.match(card["url"]):
        data["url"] = card["url"]
    description = text(
        _value(
            obj,
            "descriptionplain",
            "fulldescription",
            "jobdescription",
            "description",
            "descriptionmarkdown",
            "jobdescriptionmarkdown",
            "descriptionhtml",
            "jobdescriptionhtml",
            "descriptiontext",
            "jobdescriptiontext",
        )
    )
    if re.search(r"<(?:p|div|ul|li|br|h[1-6])\b|&lt;p", description, re.IGNORECASE):
        description = html_to_text(description)
    if not description or obj.get("truncated") is True or obj.get("descriptiontruncated") is True:
        raise BoardFetchError("Next Play omitted the full job description.")
    for key in ("requirements", "qualifications", "responsibilities"):
        body = obj.get(key)
        if isinstance(body, list):
            body = "\n".join(text(v) for v in body)
        if text(body) and text(body) not in description:
            description += f"\n{key.title()}\n{text(body)}"
    locations = data["location"]
    if data["mode"].casefold() == "remote":
        locations = remote_locations(locations, data["country"])
    else:
        locations = office_locations(locations or ([data["country"]] if data["country"] else []), data["mode"])
    url = data["url"]
    if (link := _LINK.match(url)) and link[1] != card["id"]:
        raise BoardFetchError("Next Play application link points at another listing.")
    if not url or generic_link(url):
        url = f"https://nextplay.so/jobs/{card['id']}"
    if urlsplit(url).scheme != "https":
        raise BoardFetchError("Invalid Next Play application link.")
    bands = list(text_bands(description))
    if not bands and text(obj.get("basesalary")):
        bands = list(text_bands("Base salary: " + obj["basesalary"]))
    if not bands and isinstance(obj.get("basesalary"), dict):
        base = _object(obj["basesalary"])
        bands.append(annual_band(base.get("min"), base.get("max"), base.get("currency"), base.get("period")))
    posting = RawPosting(data["title"], url, description, tuple(locations), data["posted"], encode_bands(bands),
                         workplace_type=data["mode"])
    ats, _ = application_effort(url)
    job = normalize_job("nextplay", data["company"], None if ats == "unknown" else ats, posting)
    if job is None:
        raise BoardFetchError("Incomplete Next Play job details.")
    return replace(job, expires_at=int(data["expires"]) if data.get("expires") is not None else None)


def _plan(db, feed, day):
    """Recheck fresh results first, then walk one older page without resetting its cursor."""
    phrases = feed.phrases
    rotation = date.fromisoformat(day).toordinal()
    extras = phrases[2:]
    if extras:
        i = rotation % len(extras)
        extras = extras[i:] + extras[:i]
    with connect_db(db, read_only=True) as c:
        done = set(c.execute("SELECT phrase,start FROM nextplay_pages WHERE day=?", (day,)))
        for phrase in (*phrases[:2], *extras[:1]):
            if (phrase, 0) not in done:
                yield phrase, 0
        if any(start for _, start in done):
            return
        for phrase in phrases[:2] if rotation % 2 else phrases[:2][::-1]:
            first = c.execute(
                "SELECT next_offset FROM nextplay_pages WHERE day=? AND phrase=? AND start=0", (day, phrase)
            ).fetchone()
            if not first or not first[0]:
                continue
            last = c.execute(
                """SELECT next_offset FROM nextplay_pages WHERE phrase=? AND start>0
                                ORDER BY day DESC LIMIT 1""",
                (phrase,),
            ).fetchone()
            yield phrase, last[0] if last and last[0] else first[0]
            return
        if len(extras) > 1 and (extras[1], 0) not in done:
            yield extras[1], 0


def _save_page(db, day, phrase, offset, cards, following, now):
    ids = [card["id"] for card in cards]
    with connect_db(db) as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute(
            "INSERT INTO nextplay_pages VALUES(?,?,?,?,?,?)",
            (day, phrase, offset, following, len(ids), json.dumps(ids)),
        )
        for card in cards:
            if card["expires"] is not None and card["expires"] <= now.timestamp():
                card["closed"] = True
            if card["closed"]:
                # Close only this provider's record. An independent employer listing may remain active.
                c.execute("UPDATE nextplay_listings SET closed=1,preview=NULL WHERE external_id=?", (card["id"],))
            if card["closed"] or card["expires"] is not None:
                expiration = int(now.timestamp() if card["closed"] else card["expires"])
                c.execute(
                    """UPDATE jobs SET expires_at=? WHERE source='nextplay' AND id IN
                       (SELECT job_id FROM nextplay_listings WHERE external_id=?)
                       AND (expires_at IS NULL OR expires_at>?)""",
                    (expiration, card["id"], expiration),
                )
            keys = url_aliases(card["url"], card["company"])
            existing = (
                c.execute(
                    """SELECT DISTINCT j.id FROM job_aliases a JOIN jobs j ON j.id=a.job_id
                WHERE a.alias IN (SELECT value FROM json_each(?)) AND j.raw_text!='' LIMIT 2""",
                    (json.dumps(sorted(keys)),),
                ).fetchall()
                if keys
                else []
            )
            known = existing[0][0] if len(existing) == 1 else None
            c.execute(
                """INSERT OR IGNORE INTO nextplay_listings(external_id, first_seen, posted, preview, closed, job_id)
                         VALUES(?,?,?,?,?,?)""",
                (
                    card["id"],
                    now.isoformat(),
                    card["posted"],
                    None if known else json.dumps(card),
                    int(card["closed"]),
                    known,
                ),
            )


def _pending(db, feed, day):
    cutoff = (date.fromisoformat(day) - timedelta(days=feed.policy.max_age_days)).isoformat()
    with connect_db(db, read_only=True) as c:
        rows = c.execute(
            """SELECT first_seen, preview FROM nextplay_listings WHERE job_id IS NULL
            AND closed=0 AND tried IS NOT ? AND substr(COALESCE(posted, first_seen),1,10)>=?
            ORDER BY substr(COALESCE(posted, first_seen),1,10) DESC, tried, external_id""",
            (day, cutoff),
        )
        ready = [(seen, json.loads(preview)) for seen, preview in rows]

    def order(row):
        seen, card = row
        latest = date.fromisoformat((card["posted"] or seen)[:10])
        return -latest.toordinal(), detail_priority(
            card["title"], "; ".join(card["location"]), card["mode"], card["years"], feed.policy
        )

    return sorted((r for r in ready if not feed.policy.excluded.check(r[1]["company"]).excluded), key=order)


def _store_detail(db, card, first_seen, job, result, feed, now):
    with connect_db(db) as c:
        c.execute("BEGIN IMMEDIATE")
        identifier, added = store_job(c, job, external_id=card["id"], first_seen=first_seen)
        c.execute(
            "UPDATE nextplay_listings SET job_id=?, preview=NULL WHERE external_id=?", (identifier, card["id"])
        )
    result.inserted += added
    if added:
        cutoff = now - timedelta(days=feed.policy.max_age_days)
        result.eligible += evaluate_job(
            StoredJob(identifier, job, first_seen, False), feed.policy, cutoff=cutoff
        ).eligible


def _collect(db, feed, client, report, now):
    day = client.day
    used, searches, details = mcp.usage(db, day)
    if used >= mcp.MAX_REQUESTS:
        report.deferred = True
        return
    for phrase, offset in _plan(db, feed, day):
        if searches >= mcp.MAX_SEARCHES:
            report.deferred = True
            break
        if not client.tools:
            client.connect()
        cards, following = _page(client.search(phrase, offset), offset)
        _save_page(db, day, phrase, offset, cards, following, now)
        report.pages_added += 1
        searches += 1
    pending = _pending(db, feed, day)[: mcp.MAX_DETAILS - details]
    while pending:
        if not client.tools:
            client.connect()
        size = client.detail_batch_size
        batch, pending = pending[:size], pending[size:]
        ids = [card["id"] for _, card in batch]
        try:
            payload = client.detail(*ids)
            rows = _detail_rows(payload, ids)
        except mcp.MissingListing:
            if len(ids) != 1:
                raise BoardFetchError("Next Play could not resolve a batch. The IDs remain queued.") from None
            rows = {ids[0]: {"isClosed": True}}
        for first_seen, card in batch:
            report.fetched += 1
            try:
                job = _detail(rows.get(card["id"]), card)
                if job.expires_at is not None and job.expires_at <= now.timestamp():
                    raise mcp.MissingListing("Next Play application deadline passed.")
            except mcp.MissingListing:
                with connect_db(db) as c:
                    c.execute(
                        "UPDATE nextplay_listings SET closed=1,preview=NULL WHERE external_id=?", (card["id"],)
                    )
                report.unavailable += 1
            except (ValueError, TypeError, BoardFetchError):
                report.malformed += 1
                if report.malformed == 1:
                    shape = _detail_shape(rows.get(card["id"]) or payload)
                with connect_db(db) as c:
                    c.execute("UPDATE nextplay_listings SET tried=? WHERE external_id=?", (day, card["id"]))
            else:
                _store_detail(db, card, first_seen, job, report, feed, now)
        if report.malformed == report.fetched and report.fetched >= 2:
            break  # Preserve the rest of today's allowance if the response format has changed.
    if report.malformed and report.fetched == report.malformed:
        report.error = f"Next Play returned no usable full descriptions. Detail response {shape}."


@serialized_stage
def collect_nextplay(db: Path, feed: Feed, *, now=None, http=None, interval=0.65) -> Report:
    """Keep manual and scheduled fetches under the same lock and real local-day allowance."""
    report = Report()
    now = now or datetime.now(UTC)
    now = now.astimezone(feed.policy.timezone)
    day = feed.policy.pick_date(now)
    try:
        with auth.client() if http is None else nullcontext(http) as connection:
            _collect(db, feed, mcp.Client(db, day, connection, interval=interval), report, now)
    except mcp.AllowanceReached:
        report.deferred = True
    except BoardFetchError as exc:
        report.error = str(exc)
    except (
        httpx.HTTPError,
        OSError,
        sqlite3.Error,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        OverflowError,
        RecursionError,
    ):
        # Provider exceptions may include a body, a signed URL or authorization data.
        report.error = "Next Play unavailable or incompatible response. Check the connection."
    report.requests, _, details = mcp.usage(db, day)
    with connect_db(db, read_only=True) as c:
        report.pages = c.execute("SELECT COUNT(*) FROM nextplay_pages WHERE day=?", (day,)).fetchone()[0]
        report.ids, report.new_ids = c.execute(
            """SELECT COUNT(*),COALESCE(SUM(substr(first_seen,1,10)=?),0)
            FROM nextplay_listings WHERE external_id IN (
            SELECT v.value FROM nextplay_pages p, json_each(p.ids) v WHERE p.day=?)""",
            (day, day),
        ).fetchone()
    report.pending = len(_pending(db, feed, day))
    if details >= mcp.MAX_DETAILS and report.pending:
        report.deferred = True
    return report
