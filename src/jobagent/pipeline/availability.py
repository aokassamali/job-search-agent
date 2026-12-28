"""Read public destinations for qualified finalists and owner-requested practice links."""

from concurrent.futures import Future
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
import ipaddress
import json
import re
import socket
from threading import Lock, Thread
import time
from urllib.request import getproxies, proxy_bypass
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit

import httpx

from jobagent.applications import index_link, public_link
from jobagent.pipeline import hiring_systems
from jobagent.pipeline.freshness import row_age
from jobagent.pipeline.identity import generic_link, safe_url
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.professional import clean, person_name, profile
from jobagent.pipeline.titles import words
from jobagent.sources import himalayas
from jobagent.sources.common import BoardFetchError, USER_AGENT, retry_after_timestamp


@dataclass(frozen=True)
class Availability:
    status: str
    reason: str
    destination: str
    retry_after: float = 0
    valid_until: float | None = None
    listing: Job | None = None
    poster: dict | None = None
    detail: tuple[str, hiring_systems.Listing] | None = None


_CLOSED = re.compile(
    r"\b(?:this|the) (?:job(?: (?:posting|opening|listing))?|position|vacancy|opportunity|requisition) "
    r"(?:(?:is|has been|was) (?:already )?(?:closed|filled|removed|expired)|(?:is )?no longer "
    r"(?:available|open|being offered|accepting applications)|has expired)\b|"
    r"\b(?:we are |we're )?no longer accepting applications(?: for this (?:job|position|role))?\b|"
    r"\bapplications (?:for this (?:job|position|role) )?(?:are|have) (?:now )?(?:closed|ended)\b",
    re.I,
)
_MAX_BYTES = 1_500_000
_LIST_BYTES = 8_000_000
_HOST_TIMES = {}
_HOST_RETRIES = {}
_HOST_LOCK = Lock()


def deadline(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip())
        if len(value.strip()) == 10:
            dt += timedelta(days=1)
        return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


_REQUEST_STOP = ContextVar("request_stop", default=None)


def run_until(stop, function, *args):
    """Bound the caller's wait even during DNS resolution. Keep SQLite on the caller thread."""
    if stop is None:
        return function(*args)
    if time.monotonic() >= stop:
        raise TimeoutError
    result = Future()

    def run():
        _REQUEST_STOP.set(stop)
        try:
            result.set_result(function(*args))
        except BaseException as exc:
            result.set_exception(exc)

    Thread(target=run, daemon=True).start()
    return result.result(timeout=max(0, stop - time.monotonic()))


def _get(client, url, *, payload=None, large=False, stop=None):
    """Pin the connection to a public address, including after each HTTP redirect."""
    parts = urlsplit(url)
    if not safe_url(url) or parts.port not in (None, 80, 443) or "%" in parts.hostname:
        raise ValueError("unsupported destination")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    end = stop if stop is not None else _REQUEST_STOP.get()
    with _HOST_LOCK:
        retry = _HOST_RETRIES.get(parts.hostname, 0) - time.time()
        if retry > 0:
            return 429, {"retry-after": str(int(retry) + 1)}, ""
        start = max(_HOST_TIMES.get(parts.hostname, 0), time.monotonic())
        if end is not None and start >= end:
            raise TimeoutError
        _HOST_TIMES[parts.hostname] = start + (1.05 if parts.hostname == "himalayas.app" else 0.5)
    time.sleep(max(0, start - time.monotonic()))
    request = httpx.URL(url)
    headers = {
        "Host": request.netloc.decode(),
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/json",
        "Accept-Encoding": "identity",
    }
    # A configured HTTPS proxy can resolve these fixed public services when local DNS cannot.
    # All other employer destinations use pinned public DNS, including every redirect.
    trusted = (
        parts.hostname
        in {
            "freehire.me",
            "www.dice.com",
            "boards-api.greenhouse.io",
            "api.lever.co",
            "api.eu.lever.co",
            "recruiting.ultipro.com",
        }
        or parts.hostname.endswith(".oraclecloud.com")
        and parts.path.startswith("/hcmRestApi/")
        or parts.hostname == "himalayas.app" and parts.path.startswith("/jobs/api/companies/")
        or parts.hostname in {"nextplay.so", "www.nextplay.so"}
        and re.fullmatch(r"/jobs/[\w-]+(?:/apply)?/?", parts.path)
        or parts.hostname == "jobs.ashbyhq.com"
        and re.fullmatch(r"/[\w.-]+/[\da-fA-F-]{36}(?:/application)?/?", parts.path)
    )
    if (
        trusted and stop is None
        and parts.scheme == "https"
        and port == 443
        and getproxies().get("https")
        and not proxy_bypass(parts.hostname)
    ):
        timeout = 12 if parts.hostname in {"himalayas.app", "jobs.ashbyhq.com", "nextplay.so", "www.nextplay.so"} else 6
        with httpx.Client(timeout=timeout, follow_redirects=False) as proxied:
            return _download(proxied, request, headers, {}, parts.hostname, stop=end)
    addrs = [
        ipaddress.ip_address(item[4][0])
        for item in socket.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)
    ]
    if not addrs or any(
        not a.is_global
        or a.is_multicast
        or (a.version == 6 and a.ipv4_mapped and not a.ipv4_mapped.is_global)
        for a in addrs
    ):
        raise ValueError("nonpublic destination")
    return _download(
        client,
        request.copy_with(host=str(addrs[0])),
        headers,
        {"sni_hostname": request.raw_host.decode()},
        parts.hostname, payload=payload, large=large, stop=end,
    )


def _download(client, request, headers, extensions, hostname, *, payload=None, large=False, stop=None):
    client.cookies.clear()
    end = time.monotonic() + 12
    if stop is not None:
        end = min(end, stop)
    if end <= time.monotonic():
        raise TimeoutError
    limit = _LIST_BYTES if large else _MAX_BYTES
    method = "GET" if payload is None else "POST"
    with client.stream(method, request, headers=headers, extensions=extensions, json=payload,
                       timeout=min(client.timeout.read or 12, end - time.monotonic())) as response:
        if response.status_code == 429:
            with _HOST_LOCK:
                _HOST_RETRIES[hostname] = retry_after_timestamp(response.headers.get("retry-after", ""))
        body = bytearray()
        if response.status_code == 200:
            for chunk in response.iter_bytes(chunk_size=32768):
                body.extend(chunk)
                if len(body) > limit:
                    raise ValueError("response exceeded the verification budget")
                if time.monotonic() > end:
                    raise TimeoutError
        return response.status_code, response.headers, body.decode("utf-8", errors="replace")


_VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())


class _PosterSection:
    """Collect only complete, unambiguous cards inside the recruiter section."""

    def __init__(self):
        self.stack = []
        self.card = None
        self.field = None
        self.failed = False
        self.person = None

    def start(self, tag, data):
        classes = (data.get("class") or "").split()
        if self.failed or (not self.stack and "message-the-recruiter" not in classes):
            return
        if self.field:
            # Markup inside a name must not turn into a plausible plain name.
            self.failed = True
            return
        if tag in _VOID:
            return
        self.stack.append(tag)
        if "base-main-card" in classes:
            if self.card is not None:
                self.failed = True
                return
            self.card = {}
            self.depth = len(self.stack)
        if self.card is None:
            if "base-card__full-link" in classes:
                self.failed = True
            return
        if tag == "a" and "base-card__full-link" in classes:
            href = data.get("href") or ""
            url = profile({"url": href})
            if ("profile" in self.card or not url.startswith("https://www.linkedin.com/in/")
                    or ".." in href):
                self.failed = True
            self.card["profile"] = url
        if tag == "h3" and "base-main-card__title" in classes:
            self.field = "name"
        if tag == "h4" and "base-main-card__subtitle" in classes:
            self.field = "role"
        if self.field:
            if self.field in self.card:
                self.failed = True
            self.card[self.field] = []

    def text(self, value):
        if self.field and not self.failed:
            self.card[self.field].append(value)

    def end(self, tag):
        if self.failed or not self.stack or tag in _VOID:
            return
        if tag != self.stack[-1]:
            self.failed = True
            return
        if self.field:
            self.card[self.field] = " ".join("".join(self.card[self.field]).split())
            self.field = None
        if self.card is not None and len(self.stack) == self.depth:
            name = person_name(self.card.get("name", ""))
            self.card["role"] = clean(self.card.get("role", ""), 150)
            if (" " not in name or not any(c.isalpha() for c in name) or not self.card.get("profile")
                    or self.person and self.person != self.card):
                self.failed = True
            self.person, self.card = self.card, None
        self.stack.pop()

    def result(self):
        return None if self.failed or self.stack else self.person


class _Page(HTMLParser):
    def __init__(self, *, review=False, headings=("title", "h1")):
        self.heading_tags = headings
        super().__init__()
        self.review = review
        self.poster = _PosterSection()
        self.text = []
        self.structured = []
        self.script = None
        self.hidden = False
        self.control = None
        self.href = None
        self.links = []
        self.heading = None
        self.headings = []
        self.apply = False

    def handle_starttag(self, tag, attrs):
        data = dict(attrs)
        self.poster.start(tag, data)
        if tag in ("script", "style"):
            self.hidden = True
            if (data.get("type") or "").lower() == "application/ld+json":
                self.script = []
        if tag in self.heading_tags:
            self.heading = []
        if tag in ("a", "button"):
            href = data.get("href") or ""
            usable = (
                tag == "button"
                or href.startswith(("/", "https://", "http://"))
                or bool(href and not href.startswith(("#", "javascript:", "mailto:")))
            )
            self.href = href
            self.control = (
                [] if usable and "disabled" not in data and data.get("aria-disabled") != "true" else None
            )
        if tag == "input" and data.get("type") == "submit" and "disabled" not in data:
            self.apply |= bool(
                re.fullmatch(
                    r"(?:submit (?:my |your )?application|apply(?: now)?)", data.get("value") or "", re.I
                )
            )

    def handle_data(self, data):
        self.poster.text(data)
        if self.script is not None:
            self.script.append(data)
        if not self.hidden and data.strip():
            self.text.append(data.strip())
            if self.heading is not None:
                self.heading.append(data.strip())
            if self.control is not None:
                self.control.append(data.strip())

    def handle_endtag(self, tag):
        self.poster.end(tag)
        if tag in ("script", "style"):
            if self.script is not None:
                try:
                    self.structured.append(json.loads("".join(self.script)))
                except (ValueError, RecursionError):
                    pass
            self.hidden, self.script = False, None
        if tag in self.heading_tags and self.heading is not None:
            self.headings.append(" ".join(self.heading))
            self.heading = None
        if tag in ("a", "button") and self.control is not None:
            label = words(" ".join(self.control))
            if re.fullmatch(
                r"apply(?: now| for (?:this|the) (?:job|role|position))?|submit (?:an |your )?application",
                label,
            ) or (self.review and re.fullmatch(
                    r"(?:view job|apply)(?: now)? (?:on|at) (?:the )?(?:company|employer)(?: s)? (?:site|website)", label)):
                self.apply = True
                if self.href:
                    self.links.append(self.href)
            self.control = None


def _job_nodes(value):
    if isinstance(value, list):
        for item in value:
            yield from _job_nodes(item)
    elif isinstance(value, dict):
        types = value.get("@type")
        if types == "JobPosting" or isinstance(types, list) and "JobPosting" in types:
            yield value
        if "@graph" in value:
            yield from _job_nodes(value["@graph"])


_CAREERS_INDEX = re.compile(
    r"(?:/[a-z]{2}(?:-[a-z]{2})?)?/(?:home|index(?:\.html)?|(?:careers/)?(?:jobs|openings)|careers)/?", re.I,
)


def _general_destination(url):
    parts = urlsplit(url)
    return (
        generic_link(url)
        or bool(
            re.search(
                r"/(?:login|signin|sign-in|search|search-jobs|job-search|jobsearch)(?:/|$)", parts.path, re.I
            )
        )
        or (
            (not parts.path.rstrip("/") or _CAREERS_INDEX.fullmatch(parts.path))
            and not any(
                key.casefold() in {"id", "jobid", "job_id", "gh_jid", "opportunityid", "requisitionid"}
                for key in parse_qs(parts.query)
            )
        )
    )


def unconfirmed_pick(row, policy, now, *, stretch=False):
    """Only a regular pick can use an inconclusive check. Age gates new reservations."""
    rule = policy and policy.unconfirmed
    if not rule or stretch or row["first_shown"] or row["availability_status"] != "unverified":
        return False
    reason = row["link_reason"]
    if reason not in ("access challenge", "timeout", "no job-specific acceptance signal") and not re.fullmatch(
            r"HTTP (?:401|403|429|999|5[0-9]{2})", reason):
        return False
    # On a redirect the check belongs to the original URL, but describes the last page.
    if not safe_url(row["destination"]) or _general_destination(row["destination"]):
        return False
    match = json.loads(row["assessment"] or "{}").get("match")
    if type(match) not in (int, float) or not rule.minimum_match <= match <= 1:
        return False
    at = datetime.fromisoformat(row["reserved_at"]) if row["reserved_at"] else now
    if at.tzinfo is None:  # Legacy deliveries can have only a local calendar day.
        at = at.replace(tzinfo=policy.timezone)
    age = row_age(row, at, policy.timezone)
    return age.tier != 4 and at.timestamp() - age.stamp <= rule.max_age_hours * 3600


def _same_key(value, key):
    return isinstance(value, str) and value.lower() == key.lower()


def _ashby_posting(body, url, title_key, node, now):
    """Ashby renders the application controls in JS. Check the public posting without executing it."""
    unknown = Availability("unverified", "Ashby posting unconfirmed", url)
    path = re.fullmatch(r"/([\w.-]+)/([\da-fA-F-]{36})(?:/application)?/?", urlsplit(url).path)
    identifier = node.get("identifier")
    marker = re.search(r"<script\b[^>]*>\s*window\.__appData\s*=\s*", body, re.I)
    if (not path or not isinstance(identifier, dict) or not _same_key(identifier.get("value"), path[2])
            or not marker):
        return unknown
    data, _ = json.JSONDecoder().raw_decode(body, marker.end())
    if not isinstance(data, dict) or data.get("maintenanceMode"):
        return unknown
    organization = data.get("organization")
    if not isinstance(organization, dict) or not _same_key(organization.get("hostedJobsPageSlug"), path[1]):
        return unknown
    job = data.get("posting")
    if (not isinstance(job, dict) or not _same_key(job.get("id"), path[2])
            or words(str(job.get("title", ""))) != title_key):
        return unknown
    end = deadline(job.get("applicationDeadline"))
    if job.get("applicationDeadline") and end is None:
        return unknown
    until = min((t for t in (end, deadline(node.get("validThrough"))) if t is not None), default=None)
    if until is not None and until <= now:
        return Availability("closed", "Ashby application deadline passed", url)
    if job.get("isListed") is not True or job.get("isConfidential") or job.get("isClosed"):
        return unknown
    return Availability("active", "Ashby lists the matching requisition", url, valid_until=until)


def _page_status(body, url, title, now, page=None):
    if page is None:
        page = _Page()
        page.feed(body)
    visible = " ".join(page.text)
    parts = urlsplit(url)
    if _general_destination(url):
        return Availability("unverified", "redirect or link to general careers page", url)
    challenge = re.search(
        r"verify (?:that )?you are human|checking your browser|access denied|captcha challenge", visible, re.I
    )
    if (
        parts.hostname
        and parts.hostname.endswith(".ultipro.com")
        and parts.path.lower().endswith("/opportunitydetail")
    ):
        key = parse_qs(parts.query).get("opportunityId", [None])[0]
        marker = re.search(r"new US\.Opportunity\.CandidateOpportunityDetail\(\s*", body)
        if marker and key:
            data, _ = json.JSONDecoder().raw_decode(body[marker.end() :])
            if isinstance(data, dict) and (
                data.get("Id") and data["Id"] != key or data.get("Title") and words(data["Title"]) != words(title)
            ):
                return Availability("unverified", "UKG posting changed", url)
            if isinstance(data, dict) and data.get("Id") == key:
                if data.get("OpportunityIsClosed") is True:
                    return Availability("closed", "employer marked the requisition closed", url)
                apply = re.search(r'opportunityApplyRedirectUrl:\s*"([^"]+)"', body)
                if (
                    data.get("OpportunityIsClosed") is False
                    and not challenge
                    and data.get("PublishingStatus") == 1
                    and apply
                    and key.lower() in unquote(apply[1]).lower()
                    and words(data.get("Title", "")) == words(title)
                ):
                    return Availability("active", "published UKG requisition with application link", url)
    main_text = re.split(
        r"\b(?:similar (?:jobs|openings)|related (?:jobs|positions)|other openings)\b",
        visible,
        maxsplit=1,
        flags=re.I,
    )[0]
    if _CLOSED.search(main_text) or re.search(
        r"^(?:job (?:expired|closed)|position filled)[.!]?$", visible.strip(), re.I
    ):
        return Availability("closed", "application destination explicitly closed", url)
    title_key = words(title)
    nodes = [node for obj in page.structured for node in _job_nodes(obj)]
    matches = [job for job in nodes if title_key and words(str(job.get("title", ""))) == title_key]
    for job in matches:
        until = deadline(job.get("validThrough"))
        if until is not None and until <= now:
            return Availability("closed", "posting deadline passed", url)
    if len(nodes) > 1:
        return Availability("unverified", "multiple postings on the destination", url)
    if nodes and nodes[0].get("title") and not matches:
        return Availability("unverified", "posting title changed", url)
    if challenge:
        return Availability("unverified", "access challenge", url)
    if (matches and parts.hostname == "jobs.ashbyhq.com" and parts.scheme == "https"
            and "window.__appData" in body):
        return _ashby_posting(body, url, title_key, matches[0], now)
    heading_match = any(
        words(part) == title_key
        for line in page.headings
        for part in re.split(r"\s+[|–—-]\s+|\s+at\s+", line, flags=re.I)
    )
    if title_key and (matches or heading_match) and page.apply:
        return Availability(
            "active",
            "matching posting with application control",
            url,
            valid_until=deadline(matches[0].get("validThrough")) if matches else None,
            poster=page.poster.result() if (parts.scheme == "https" and parts.netloc.lower() == "www.linkedin.com"
                                            and re.fullmatch(r"/jobs/view/[^/]+/?", parts.path)
                                            and ".." not in parts.path) else None,
        )
    if page.apply and page.headings and not heading_match:
        return Availability("unverified", "posting title changed", url)
    return Availability("unverified", "no job-specific acceptance signal", url)


def _ats_endpoint(url):
    parsed = urlsplit(url)
    path = parsed.path.strip("/")
    host = parsed.hostname
    site = hiring_systems.parse(url)
    if site and site.kind == "workday" and site.detail:
        return "workday", site.cxs + site.detail, site.detail
    if host in {"boards.greenhouse.io", "job-boards.greenhouse.io"} and (
        m := re.fullmatch(r"([\w-]+)/jobs/(\d+)(?:/apply)?", path)
    ):
        return "greenhouse", f"https://boards-api.greenhouse.io/v1/boards/{m[1]}/jobs/{m[2]}", m[2]
    if host in {"jobs.lever.co", "jobs.eu.lever.co"} and (
        m := re.fullmatch(r"([\w-]+)/([\da-fA-F-]{36})(?:/apply)?", path)
    ):
        api = "api.eu.lever.co" if host == "jobs.eu.lever.co" else "api.lever.co"
        return "lever", f"https://{api}/v0/postings/{m[1]}/{m[2]}?mode=json", m[2]
    if (
        host
        and host.endswith(".oraclecloud.com")
        and (m := re.search(r"/sites/([\w-]+)/job/(\d+)(?:/|$)", parsed.path))
    ):
        finder = quote(f"ById;Id={m[2]},siteNumber={m[1]}", safe="")
        return (
            "oracle",
            f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails?finder={finder}",
            m[2],
        )
    return None


def _ats_status(ats, body, url, key, now, title):
    data = json.loads(body)
    if not isinstance(data, dict):
        return Availability("unverified", "unexpected ATS response", url)
    if ats == "workday":
        job = data.get("jobPostingInfo")
        if isinstance(job, dict) and (job.get("canApply") is False or job.get("posted") is False):
            return Availability("closed", "Workday closed the posting", url)
        detail = hiring_systems.workday_detail(data, url)
        if words(detail[1].title) != words(title):
            return Availability("unverified", "posting title changed", url)
        return Availability("active", "published ATS requisition", detail[1].url, detail=detail)
    if ats == "oracle":
        items = data.get("items")
        row = (
            next((i for i in items if isinstance(i, dict) and str(i.get("Id")) == key), {})
            if isinstance(items, list)
            else {}
        )
        end = deadline(row.get("ExternalPostedEndDate"))
        if end is not None and end <= now:
            return Availability("closed", "ATS deadline passed", url)
        start = deadline(str(row.get("ExternalPostedStartDate", "")).split("T")[0] + "T00:00:00Z")
        published = bool(words(row.get("Title", "")) == words(title) and start and start <= now)
    else:
        end = None
        destination = safe_url(data.get("absolute_url") or data.get("applyUrl"))
        route = hiring_systems.parse(destination)
        published = (
            _same_key(str(data.get("id")), key)
            and words(data.get("title") or data.get("text") or "") == words(title)
            and bool(destination)
            and (not route or route.same_board(hiring_systems.parse(url)))
        )
    return Availability(
        "active" if published else "unverified",
        "published ATS requisition" if published else "ATS record unconfirmed",
        url,
        valid_until=end,
    )


def _himalayas_status(get, guid, title, now):
    """Himalayas documents this lookup for availability. The HTML page blocks bots."""
    endpoint = "https://himalayas.app/jobs/api" + urlsplit(guid).path
    code, headers, body = get(endpoint)
    if code == 410:
        return Availability("closed", "Himalayas marked the listing closed", endpoint)
    if code != 200:
        # A 404 means this path is unknown to the lookup, unlike a confirmed 410.
        retry = retry_after_timestamp(headers.get("retry-after", "")) if code == 429 else 0
        return Availability("unverified", f"HTTP {code}", endpoint, retry)
    unconfirmed = Availability("unverified", "Himalayas listing unconfirmed", endpoint)
    try:
        payload = json.loads(body)
        item = payload.get("job") if isinstance(payload, dict) else None
        if not isinstance(item, dict) or item.get("guid") != guid:
            return unconfirmed
        _, listing = himalayas._parse_job(item)
    except (BoardFetchError, ValueError, TypeError):
        return unconfirmed
    if not words(title) or words(listing.title) != words(title):
        return unconfirmed
    if listing.expires_at is not None and listing.expires_at <= now:
        return Availability("closed", "posting deadline passed", endpoint)
    if item.get("applicationLink") != listing.url or item["pubDate"] > now:
        return unconfirmed
    return Availability("active", "Himalayas reports open", listing.url,
                        valid_until=listing.expires_at, listing=listing)


_BOARDS = ("dice.com", "freehire.me", "hiring.cafe", "hiringcafe.com", "nextplay.so",
           "indeed.com", "linkedin.com", "ziprecruiter.com", "glassdoor.com", "builtin.com",
           "wellfound.com", "monster.com", "jobright.ai", "headcountlabs.com", "simplyhired.com")


def review_board(url):
    host = urlsplit(url).hostname or ""
    return any(host == domain or host.endswith("." + domain) for domain in _BOARDS)


def review_url(value):
    """Only navigate to public details. Never present a board homepage or an application form."""
    url = public_link(value)
    if not url or not url.startswith("https://") or _general_destination(url):
        return None
    p = urlsplit(url)
    if p.hostname == "himalayas.app" or p.hostname.endswith(".himalayas.app"):
        # The API confirms its own record and requires its own Apply link.
        return None
    if _CAREERS_INDEX.fullmatch(p.path) and not any(
            k.casefold() in {"jobid", "job_id", "gh_jid", "requisitionid"} for k in parse_qs(p.query)):
        return None
    if p.path.endswith("/apply") and (_ats_endpoint(url) or p.hostname.endswith(".myworkdayjobs.com")):
        return public_link(p._replace(path=p.path[:-6]).geturl())
    if re.search(r"/(?:apply|application|applications)(?:/|$)", p.path, re.I) and not review_board(url):
        return None
    # Keep a server's explicit slash redirect on custom employer domains.
    if urlsplit(value).path == p.path + "/" and p.path:
        return p._replace(path=p.path + "/").geturl()
    return url


def _matches_employer(page, url, company, title):
    """Require readable job details and employer identity, even for a matching title."""
    name = words(company)
    if not name:
        return False
    nodes = [node for obj in page.structured for node in _job_nodes(obj)]
    details = " ".join(page.text)
    structured = str(nodes[0].get("description") or "") if nodes else ""
    if not (len(structured.split()) >= 20 or len(details.split()) >= 20 and re.search(
            r"\b(?:responsibilities|duties|qualifications|requirements|about (?:this|the) role|"
            r"experience|you(?: will|['’]ll)|job description|what we(?:['’]re| are) looking for)\b", details, re.I)):
        return False
    if nodes:
        if words(str(nodes[0].get("title", ""))) != words(title):
            return False
        org = nodes[0].get("hiringOrganization")
        if isinstance(org, dict) and org.get("name"):
            return f" {name} " in f" {words(str(org['name']))} "
    p = urlsplit(url)
    keys = p.hostname.split(".")[:-1]
    if p.hostname in {"boards.greenhouse.io", "job-boards.greenhouse.io",
                      "jobs.lever.co", "jobs.eu.lever.co", "jobs.ashbyhq.com"}:
        keys = [p.path.strip("/").split("/")[0]]
    if any(words(part).replace(" ", "") == name.replace(" ", "") for part in keys):
        return True
    return any(f" {name} " in f" {words(line)} " for line in page.headings)


def probe(url: str, title: str, now: float, *, fetch=None, review_company=None) -> Availability:
    current, seen = url, set()
    review = review_company is not None
    stop = time.monotonic() + 9
    try:
        with httpx.Client(timeout=6, trust_env=False, follow_redirects=False) as client:
            get = fetch or (lambda u: _get(client, u))
            for _ in range(6):
                if review:
                    target = review_url(current)
                    if not target or time.monotonic() >= stop:
                        break
                    current = target
                if not safe_url(current) or current in seen:
                    break
                seen.add(current)
                if urlsplit(current).hostname == "himalayas.app":
                    guid = himalayas.listing_guid(current)
                    if not guid:
                        return Availability("unverified", "Himalayas listing unconfirmed", current)
                    return _himalayas_status(get, guid, title, now)
                # For a reader, test the actual browser route, including redirects.
                # An open requisition in an ATS API alone can't prove that route works.
                ats = None if review else _ats_endpoint(current)
                endpoint = ats[1] if ats else current
                code, headers, body = get(endpoint)
                if code in (301, 302, 303, 307, 308) and not ats:
                    current = urljoin(current, headers.get("location", ""))
                    continue
                if (urlsplit(current).hostname == "recruiting.paylocity.com"
                        and urlsplit(current).path.rstrip("/").lower() == "/recruiting/jobs/jobnotfound"):
                    return Availability("closed", "Paylocity job not found", current)
                if code in (404, 410) and (
                    ats or not _general_destination(current) and urlsplit(current).hostname != "freehire.me"
                ):
                    return Availability("closed", f"job destination HTTP {code}", current)
                if code != 200:
                    retry = retry_after_timestamp(headers.get("retry-after", "")) if code == 429 else 0
                    return Availability("unverified", f"HTTP {code}", current, retry)
                if ats:
                    return _ats_status(ats[0], body, current, ats[2], now, title)
                page = _Page(review=review)
                page.feed(body)
                result = _page_status(body, current, title, now, page)
                if review and result.status == "active" and not review_board(current):
                    if not _matches_employer(page, current, review_company, title):
                        return Availability("unverified", "employer or posting not confirmed", current)
                    return result
                if result.status == "active" and (review or urlsplit(current).hostname in {
                    "freehire.me",
                    "hiring.cafe",
                    "hiringcafe.com",
                    "nextplay.so",
                    "www.nextplay.so",
                }):
                    links = list(dict.fromkeys(urljoin(current, link) for link in page.links))
                    if len(links) != 1:
                        return Availability(
                            "unverified", "no unique employer application destination", current
                        )
                    current = links[0]
                    continue
                return result
    except (httpx.TimeoutException, TimeoutError):
        return Availability("unverified", "timeout", current)
    except (ValueError, TypeError, KeyError, AttributeError, OSError, httpx.HTTPError, RecursionError, AssertionError):
        pass
    return Availability("unverified", "destination could not be verified", current)


def obsolete_page_check(url, status, reason, destination):
    # A cached denial for the old web page says nothing about the public API.
    # Never retry an API denial, a redirected destination or a rate limit here.
    return (status == "unverified" and reason == "HTTP 403" and url == destination
            and himalayas.listing_guid(url) is not None)


def current_check(row, now):
    return (row["retry_after"] is not None and row["retry_after"] > now.timestamp()
            and not obsolete_page_check(row["url"], row["availability_status"], row["link_reason"], row["destination"]))


def cached_check(connection, row, now, *, stop=None):
    """No write transaction spans a network request. An exact URL owns its evidence."""
    stamp = now.timestamp()
    previous = connection.execute(
        "SELECT status,retry_after,reason,destination FROM job_availability WHERE job_id=? AND url=?",
        (row["id"], row["url"]),
    ).fetchone()
    if (previous and previous[1] > stamp
            and not obsolete_page_check(row["url"], previous[0], previous[2], previous[3])):
        return previous[0]
    if stop is not None and time.monotonic() >= stop:
        return None
    try:
        result = run_until(stop, probe, row["url"], row["title"], stamp)
    except TimeoutError:
        result = Availability("unverified", "timeout", row["url"])
    if result.detail:
        from jobagent.pipeline.company_sites import compatible
        # The Workday tenant may post under a subsidiary's legal name.
        _, job = result.detail
        if words(row["title"]) != words(job.title) or not compatible(row, job):
            result = Availability("unverified", "Workday details changed", result.destination)
    if result.listing and row["source"] == "himalayas":
        # A status check cannot carry over a score to a different job or new terms.
        listing = result.listing
        # pubDate is the last update. A newer timestamp alone must not refresh
        # the stored age or disqualify an otherwise identical posting.
        if (any(getattr(listing, key) != row[key] for key in ("company", "location", "raw_text"))
                or (row["posted_at"] and listing.posted_at < row["posted_at"])
                or listing.salary_bands not in (None, "[]", row["salary_bands"])):
            result = Availability("unverified", "Himalayas posting changed", result.destination)
    ttl = {"active": 2 * 3600, "closed": 7 * 86400, "unverified": 3600}[result.status]
    if result.listing:
        ttl = 15 * 60
    until = max(result.retry_after, stamp + ttl)
    if result.valid_until is not None and result.status == "active":
        until = min(until, result.valid_until)
    with connection:
        url = row["url"]
        if result.listing and row["source"] == "himalayas" and result.destination != url:
            # Upgrade old GUID-only rows with the exact applicationLink returned by
            # the source. Keep the ID, score, feedback and discovery checkpoint.
            changed = connection.execute("""
                UPDATE jobs SET url=? WHERE id=? AND url=? AND source='himalayas'
                AND NOT EXISTS (SELECT 1 FROM jobs WHERE url=?)
            """, (result.destination, row["id"], url, result.destination))
            if changed.rowcount == 1:
                url = result.destination
            else:
                result = Availability("unverified", "Himalayas listing unconfirmed", result.destination)
        poster = json.dumps(dict(result.poster, found_at=stamp)) if result.status == "active" and result.poster else None
        receipt = connection.execute(
            """
            INSERT INTO job_availability(job_id,url,status,reason,destination,checked_at,retry_after,poster)
            SELECT id,url,?,?,?,?,?,? FROM jobs WHERE id=? AND url=?
            ON CONFLICT(job_id) DO UPDATE SET url=excluded.url,status=excluded.status,reason=excluded.reason,
            destination=excluded.destination,checked_at=excluded.checked_at,retry_after=excluded.retry_after,
            poster=CASE WHEN job_availability.url=excluded.url AND excluded.status='unverified'
                             AND excluded.reason!='posting title changed'
                        THEN job_availability.poster ELSE excluded.poster END
            WHERE job_availability.url != excluded.url OR job_availability.checked_at <= excluded.checked_at
        """,
            (result.status, result.reason, result.destination, stamp, until, poster, row["id"], url),
        )
        if result.status == "active" and receipt.rowcount:
            index_link(connection, row["id"], result.destination)
    return result.status
