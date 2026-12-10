from dataclasses import dataclass
from datetime import UTC, datetime
import json
from unicodedata import normalize
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from jobagent.sources.boards import Board
from jobagent.sources.common import RawPosting


@dataclass(frozen=True)
class Job:
    source: str
    company: str
    title: str
    location: str | None
    url: str
    ats: str | None
    posted_at: str | None
    raw_text: str
    dedupe_key: str


def normalize_posting(board: Board, posting: RawPosting) -> Job | None:
    title = " ".join(posting.title.split())
    url = _canonical_url(posting.url)
    if not title or not url:
        return None

    locations: dict[str, str] = {}
    for location in posting.locations:
        cleaned = " ".join(location.split())
        if cleaned:
            locations.setdefault(_normalized_key(cleaned), cleaned)
    dedupe_key = json.dumps(
        [_normalized_key(board.name), _normalized_key(title), sorted(locations)],
        ensure_ascii=False,
    )
    return Job(
        source=board.ats,
        company=board.name,
        title=title,
        location="; ".join(locations.values()) or None,
        url=url,
        ats=board.ats,
        posted_at=_publication_date(posting.published_at),
        raw_text=posting.description,
        dedupe_key=dedupe_key,
    )


def _normalized_key(value: str) -> str:
    return " ".join(normalize("NFKC", value).casefold().split())


def _canonical_url(url: str) -> str | None:
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
            return None
    except ValueError:
        return None
    parameters = (
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in ("gh_src", "lever-source")
    )
    query = urlencode(sorted(parameters, key=lambda pair: pair[0]))
    return urlunsplit(
        (parts.scheme, parts.netloc.lower(), parts.path.rstrip("/") or "/", query, parts.fragment),
    )


def _publication_date(value: str) -> str | None:
    if not value:
        return None
    try:
        date = datetime.fromisoformat(value)
        if date.tzinfo is not None:
            return date.astimezone(UTC).isoformat().replace("+00:00", "Z")
    except (ValueError, OverflowError):
        return None
    return None
