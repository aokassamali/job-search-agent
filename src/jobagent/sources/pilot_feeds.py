"""Translate the same title alternatives to two different search languages."""
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import zip_longest
import json
from pathlib import Path
import re

from jobagent.pipeline.availability import deadline
from jobagent.pipeline.filters import TitleExclusions
from jobagent.pipeline.identity import native_alias, safe_url
from jobagent.pipeline.normalize import Job, normalize_job
from jobagent.pipeline.pay import annual_band, encode_bands
from jobagent.pipeline.titles import title_alternatives, words
from jobagent.sources.common import RawPosting, html_to_text, office_locations, remote_locations, text


def stamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class SearchPair:
    headcount: str
    freehire: str


def _fits_headcount(parts):
    expr = " OR ".join(parts)
    return len(expr) <= 200 and len(re.findall(r'\w+|[^\w\s]', expr)) <= 64


def priority_search(config: dict, day, source: str) -> str | None:
    """Complementary recent searches use only single-phrase alternatives already in the policy."""
    groups = config.get("discovery_fallback", {}).get("priority_titles", [])
    if not isinstance(groups, list):
        raise ValueError("discovery_fallback.priority_titles must be a list of title groups.")
    if not groups:
        return None
    allowed = {words(term[0]) for track in config["tracks"].values()
               for term in title_alternatives(track["title_query"]) if len(term) == 1}
    for group in groups:
        if (not isinstance(group, list) or not 1 <= len(group) <= 5
                or any(not isinstance(t, str) or not words(t) for t in group)
                or not _fits_headcount([f'"{words(t)}"' for t in group])):
            raise ValueError("Each priority group needs 1–5 phrases within the Headcount Boolean limits.")
    group = groups[(day.toordinal() + (source == "headcount")) % len(groups)]
    prefix = "title:" if source == "freehire" else ""
    excluded = TitleExclusions.load(config.get("selection", {}))
    terms = dict.fromkeys(words(t) for t in group if words(t) in allowed and not excluded.matches(t))
    return " OR ".join(f'{prefix}"{t}"' for t in terms) or None


def search_pairs(config: Path) -> list[SearchPair]:
    settings = json.loads(config.read_text())
    excluded = TitleExclusions.load(settings.get("selection", {}))
    tracks = settings["tracks"]
    groups = []
    for track in tracks.values():
        batches = []
        head, free = [], []
        for terms in dict.fromkeys(title_alternatives(track["title_query"])):
            if excluded.matches(" ".join(terms)):
                continue
            clause = " AND ".join('"' + term.replace('"', '""') + '"' for term in terms)
            if len(terms) > 1:
                clause = f"({clause})"
            # Counting words and punctuation separately is conservative for a quoted phrase.
            if not _fits_headcount([clause]):
                raise ValueError("One title alternative exceeds the Headcount Boolean limits.")
            if head and (len(head) == 5 or not _fits_headcount([*head, clause])):
                batches.append(SearchPair(" OR ".join(head), " OR ".join(free)))
                head, free = [], []
            head.append(clause)
            # FreeHire quotes require all words, in any order; local policy checks the real expression.
            free.append('title:"' + words(" ".join(terms)) + '"')
        if head:
            batches.append(SearchPair(" OR ".join(head), " OR ".join(free)))
        groups.append(batches)
    return list(dict.fromkeys(x for columns in zip_longest(*groups) for x in columns if x))


@dataclass(frozen=True)
class Record:
    external_id: str
    job: Job
    first_seen: str
    aliases: tuple[str, ...]


def _record(source, key, company, title, url, description, locations, posted, seen, ats, bands, aliases, expires=None, mode=""):
    if not text(key):
        raise ValueError(f"{source} returned a job without a stable ID.")
    title, company = text(title), text(company)
    # Preserve missing links in quality metrics even though normal ingestion requires one.
    raw = RawPosting(title or "(missing)", url or "https://invalid.example/", description, tuple(locations),
                     text(posted), encode_bands(bands), workplace_type=text(mode))
    job = normalize_job(source, company or "(missing)", ats or None, raw)
    if not job:
        raise ValueError(f"Invalid {source} record.")
    job = replace(job, title=job.title if title else "", company=job.company if company else "", url=job.url if url else "", expires_at=expires)
    return Record(key, job, text(seen), tuple(a for a in aliases if a))


def freehire_record(row: dict) -> Record:
    enrichment = row.get("enrichment") or {}
    pay = row.get("salary") or {}
    mode = row.get("work_mode") or enrichment.get("work_mode")
    country = ", ".join(row.get("countries") or [])
    loc = text(row.get("location"))
    locations = (loc,) if loc else ()
    if words(text(mode)) == "remote" or (words(text(mode)) in {"", "unknown"} and row.get("remote") is True):
        generic = words(loc) in {"", "remote", "worldwide", "united states", "usa", "us"}
        locations = remote_locations(() if generic else locations, country)
    else:
        locations = office_locations(locations, mode)
    description = html_to_text(text(row.get("description")))
    band = annual_band(pay.get("min", enrichment.get("salary_min")), pay.get("max", enrichment.get("salary_max")),
                       pay.get("currency") or enrichment.get("salary_currency"),
                       pay.get("period") or enrichment.get("salary_period"), work_schedule=description)
    ats, company = text(row.get("source")), text(row.get("company"))
    closed = text(row.get("closed_at"))
    expiry = deadline(closed + "T00:00:00Z" if len(closed) == 10 else closed) or deadline(row.get("expires_at"))
    if words(text(row.get("status"))) in {"closed", "expired", "no longer listed"}:
        expiry = 0
    return _record("freehire", row.get("public_slug"), company, row.get("title"),
                   safe_url(row.get("apply_url")) or safe_url(row.get("url")), description, locations,
                   row.get("posted_at"), row.get("created_at"), ats, [band],
                   [native_alias(ats, row.get("external_id"), company),
                    "" if safe_url(row.get("apply_url")) else "link:posting_only"],
                   expiry, mode)


def _known(obj, key, default=""):
    wrapped = obj.get(key)
    if isinstance(wrapped, dict) and wrapped.get("state") == "known" and wrapped.get("value") is not None:
        return wrapped["value"]
    return default


def _place(value):
    if not isinstance(value, dict):
        return ""
    region = text(value.get("state") or value.get("region")).removeprefix("US-")
    return ", ".join(x for x in (text(value.get("city")), region, text(value.get("country"))) if x)


def headcount_record(row: dict) -> Record:
    company, title = _known(row, "employer_name"), _known(row, "title")
    description = html_to_text(_known(row, "description"))
    arrangement = _known(row, "work_arrangement")
    posts = [p for p in row.get("postings", []) if p.get("posting_status") != "no_longer_listed"]
    # A grouped record can contain different applications for different offices. Qualify the actual link.
    links = [(safe_url(_known(post, "application_url")), safe_url(_known(post, "posting_url"))) for post in posts]
    chosen = next((apply for apply, _ in links if apply), "") or next((page for _, page in links if page), "")
    if chosen:
        posts = [post for post, pair in zip(posts, links) if chosen in pair]
    reported_locations = [_place(loc.get("value")) for loc in row.get("locations", []) if loc.get("state") == "known"]
    locations = []
    apply, listing, bands, aliases, dates = [], [], [], [], []
    for p in posts:
        loc = _known(p, "location", {})
        place = _place(loc)
        if place:
            locations.append(place)
        apply.append(safe_url(_known(p, "application_url")))
        listing.append(safe_url(_known(p, "posting_url")))
        aliases.append(native_alias(p.get("source"), p.get("source_posting_id"), company))
        pay = _known(p, "pay", {})
        for band in pay.get("ranges") or [pay]:
            bands.append(annual_band(band.get("min"), band.get("max"), band.get("currency"),
                                     band.get("interval"), place, work_schedule=description))
        if text(p.get("source_posted_at")):
            dates.append(p["source_posted_at"])
    locations = locations or reported_locations
    if arrangement == "remote":
        locations = remote_locations(locations)
    else:
        locations = office_locations(locations, arrangement)
    link = next((u for u in apply if u), "") or next((u for u in listing if u), "")
    aliases.extend("url:" + url for url in apply + listing if url)
    if not any(apply):
        aliases.append("link:posting_only")
    return _record("headcount", row.get("job_id"), company, title, link, description, locations,
                   min(dates, default=""), row.get("job_first_seen_at"),
                   text(posts[0].get("source")) if posts else "", bands, aliases,
                   0 if row.get("postings") and not posts else None, arrangement)
