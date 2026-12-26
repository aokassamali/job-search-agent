from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
import re
import time
from urllib.parse import urlsplit

import httpx


USER_AGENT = "jobagent/0.0.44 (public career search)"


@dataclass(frozen=True)
class RawPosting:
    title: str
    url: str
    description: str
    locations: tuple[str, ...] = ()
    published_at: str = ""
    salary_bands: str | None = None
    employment_type: str = ""
    workplace_type: str = ""


class BoardFetchError(RuntimeError):
    """A public board request or response failed."""


def retry_after_timestamp(value: str) -> float:
    now = time.time()
    if re.fullmatch(r"\d{1,9}", value):
        return now + int(value)
    try:
        return max(now, parsedate_to_datetime(value).timestamp())
    except (TypeError, ValueError, OverflowError):
        return now + 900


class RateLimited(BoardFetchError):
    def __init__(self, host: str, retry_after: float):
        super().__init__(f"HTTP 429 from {host}")
        self.retry_after = retry_after


class PublicBoardClient:
    def __init__(self, client: httpx.Client, *, interval_seconds: float = 1.0):
        self.client = client
        self.interval_seconds = interval_seconds
        self.next_request: dict[str, float] = {}

    def get_json(self, url: str, **params: str | int) -> object:
        host = urlsplit(url).netloc
        delay = self.next_request.get(host, 0) - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self.next_request[host] = time.monotonic() + self.interval_seconds
        try:
            response = self.client.get(
                url,
                params=params,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            )
            if response.status_code == 429:
                raise RateLimited(host, retry_after_timestamp(response.headers.get("Retry-After", "")))
            response.raise_for_status()
        except httpx.HTTPStatusError as error:
            raise BoardFetchError(f"HTTP {error.response.status_code} from {host}") from error
        except httpx.RequestError as error:
            raise BoardFetchError(f"{type(error).__name__} contacting {host}") from error
        try:
            return response.json()
        except ValueError as error:
            raise BoardFetchError(f"Invalid JSON from {host}") from error


def posting_objects(payload: object, *, wrapper: str | None = None) -> list[dict]:
    if wrapper is not None:
        payload = payload.get(wrapper) if isinstance(payload, dict) else None
    if not isinstance(payload, list):
        raise BoardFetchError("Unexpected job-list format")
    # Preserve the row count for pagination and malformed-row reporting.
    return [item if isinstance(item, dict) else {} for item in payload]


def text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def office_locations(locations, mode):
    """Keep explicit hybrid/onsite source metadata when a location is ambiguous or contradictory."""
    mode = text(mode).strip().lower().replace("-", "")
    if mode not in {"onsite", "hybrid"}:
        return tuple(locations)
    labels = []
    for value in locations or ("",):
        value = text(value)
        bare = re.sub(r"\bremote\b", "", value, flags=re.I).strip(" ,–-")
        if bare != value or bare.casefold() in {"", "us", "usa", "united states", "worldwide"}:
            value = f"{mode} {bare}".strip()
        labels.append(value)
    return tuple(labels)


def remote_locations(locations, country="") -> tuple[str, ...]:
    country = {"us": "United States", "usa": "United States", "ca": "Canada", "gb": "United Kingdom"}.get(
        text(country).casefold(), text(country))
    labels = [text(v) for v in locations if text(v)]
    if not labels or all(v.casefold() in {"remote", "remote only", "worldwide"} for v in labels):
        return (f"Remote, {country}" if country else "Remote",)
    return tuple(v if re.search(r"\bremote\b", v, re.I) else f"Remote, {v}" for v in labels)


class _DescriptionParser(HTMLParser):
    _blocks = {
        "br", "div", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "li", "p", "section", "tr",
    }
    _hidden = {"script", "style"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = False

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in self._hidden:
            self.hidden = True
        elif tag in self._blocks and not self.hidden:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._hidden:
            self.hidden = False
        elif tag in self._blocks and not self.hidden:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)


def html_to_text(markup: str) -> str:
    if markup.startswith(("&lt;", "&#60;")):
        markup = unescape(markup)
    parser = _DescriptionParser()
    parser.feed(markup)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    return "\n".join(line for line in lines if line)
