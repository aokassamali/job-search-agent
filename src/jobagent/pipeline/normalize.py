from dataclasses import dataclass
from datetime import UTC, date, datetime
from html import unescape
import json
import re
from unicodedata import normalize
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from jobagent.pipeline.pay import encode_bands, text_bands
from jobagent.sources.boards import Board
from jobagent.sources.common import RawPosting


_ENTITY = re.compile(r"&(?:#[0-9]+|#[xX][\da-fA-F]+|[a-zA-Z][a-zA-Z0-9]+);")


def display_label(value):
    """Decode complete HTML references once. Keep literal ampersands in names."""
    return _ENTITY.sub(lambda m: unescape(m[0]), value) if value and "&" in value else value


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
    expires_at: int | None = None
    salary_bands: str | None = None


def normalize_posting(board: Board, posting: RawPosting) -> Job | None:
    return normalize_job(board.ats, board.name, board.ats, posting)


def normalize_job(source: str, company: str, ats: str | None, posting: RawPosting) -> Job | None:
    title = " ".join(posting.title.split())
    company = " ".join(company.split())
    url = _canonical_url(posting.url)
    if not title or not company or not url:
        return None

    locations: dict[str, str] = {}
    for location in posting.locations:
        cleaned = " ".join(location.split())
        if cleaned:
            locations.setdefault(_normalized_key(cleaned), cleaned)
    # Preserve the historic key derived from the original feed labels.
    dedupe_key = json.dumps(
        [_normalized_key(company), _normalized_key(title), sorted(locations)],
        ensure_ascii=False,
    )
    # The feed's work arrangement is display metadata, outside the identity key.
    labels = list(locations.values())
    if posting.workplace_type.casefold() == "hybrid":
        labels = [v if re.search(r"\bhybrid\b", v, re.I) else f"{v} (Hybrid)" for v in labels]
    pay = posting.salary_bands
    if pay is None:
        schedule = posting.employment_type + "\n" + posting.description if posting.employment_type else ""
        pay = encode_bands(text_bands(posting.description, schedule)) or "[]"
    return Job(
        source=source,
        company=display_label(company),
        title=display_label(title),
        location="; ".join(labels) or None,
        url=url,
        ats=ats,
        posted_at=_publication_date(posting.published_at),
        raw_text=posting.description,
        dedupe_key=dedupe_key,
        salary_bands=pay,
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
    # HiringCafe provides attributed job links for display. Its stable job ID handles replay.
    if parts.hostname == "hiringcafe.com" and parts.path.startswith("/job/"):
        return url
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
        if len(value) == 10:
            return date.fromisoformat(value).isoformat()
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is not None:
            return stamp.astimezone(UTC).isoformat().replace("+00:00", "Z")
    except (ValueError, OverflowError):
        return None
    return None
