"""Company evidence is separate from the availability of the original link."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from difflib import SequenceMatcher
import json
import re
import time
from urllib.parse import parse_qsl, urljoin, urlsplit

import httpx

from jobagent.applications import index_link, public_link
from jobagent.pipeline import availability, hiring_systems as systems
from jobagent.pipeline.descriptions import role_description
from jobagent.pipeline.locations import location_identity
from jobagent.pipeline.normalize import display_label
from jobagent.pipeline.recruiters import recruiter_evidence
from jobagent.pipeline.titles import words
from jobagent.pipeline.us_locations import us_site


UNKNOWN = ("unknown", None)
MISSING = ("not_listed", None)
_DAY = 86400
_WEEK = 7 * _DAY
_RETRY_AFTER = 30 * 60
_SUFFIXES = ("com", "org", "io")


@dataclass
class Verification:
    stop: float
    capped: bool = False


_pass = ContextVar("verification_pass", default=None)


@contextmanager
def verification_pass():
    """Share one deadline across nested selection, retries and stretch checks."""
    if _pass.get() is not None:
        yield
        return
    token = _pass.set(Verification(time.monotonic() + 300))
    try:
        yield
    finally:
        _pass.reset(token)


def expired():
    state = _pass.get()
    return state is not None and time.monotonic() >= state.stop


def limited():
    state = _pass.get()
    return state is not None and (state.capped or expired())


class NotFound(ValueError):
    pass


class Limit(Exception):
    pass


def reserve(db, day, employer, *, reserved=False):
    # Protect the morning refresh even when overnight discovery hits its limit.
    max_calls, max_employers = (300, 40) if reserved else (240, 34)
    with db:
        db.execute("BEGIN IMMEDIATE")
        count, calls, present = db.execute("""
            SELECT count(*),coalesce(sum(requests),0),max(employer=?)
            FROM company_usage WHERE day=?""", (employer, day)).fetchone()
        if calls >= max_calls or count >= max_employers and not present:
            raise Limit
        db.execute("""INSERT INTO company_usage VALUES(?,?,1)
                      ON CONFLICT(day,employer) DO UPDATE SET requests=requests+1""", (day, employer))


def _request(url, stop, **options):
    def send():
        with httpx.Client(trust_env=False, timeout=6, follow_redirects=False) as client:
            return availability._get(client, url, stop=stop, **options)
    return availability.run_until(stop, send)


@dataclass
class RequestState:
    interrupted: bool = False


def _reader(db, day, employer, stop, *, reserved=False, state=None):
    state = state or RequestState()

    def request(url, options):
        for attempt in range(2):
            if time.monotonic() >= stop:
                state.interrupted = True
                raise TimeoutError
            reserve(db, day, employer, reserved=reserved)
            try:
                response = _request(url, stop, **options)
                if time.monotonic() >= stop:
                    raise TimeoutError
            except (OSError, httpx.RequestError):
                if attempt or time.monotonic() >= stop:
                    state.interrupted = True
                    raise
                continue
            if not 500 <= response[0] < 600:
                return response
        state.interrupted = True
        raise ValueError("company site returned two server errors")

    def fetch(url, *, careers=None, **options):
        for _ in range(4):
            code, headers, body = request(url, options)
            if code == 200:
                if ("content-range" in headers or "\ufffd" in body
                        or len(body.encode()) > (availability._LIST_BYTES if options.get("large") else availability._MAX_BYTES)):
                    raise ValueError
                return (url, body) if careers else body
            if code == 404:
                raise NotFound
            if not careers or code not in (301, 302, 303, 307, 308):
                raise ValueError
            target = urljoin(url, headers["location"])
            p = urlsplit(target)
            allowed = {prefix + careers + "." + suffix for suffix in _SUFFIXES
                       for prefix in ("", "www.", "careers.")}
            if (p.scheme != "https" or p.netloc.lower() not in allowed or p.fragment or "\\" in target
                    or any(not re.fullmatch(r"utm(?:_\w+)?", key, re.I)
                           for key, _ in parse_qsl(p.query, keep_blank_values=True, max_num_fields=30))):
                raise ValueError
            url = p._replace(path=p.path or "/", query="").geturl()
        raise ValueError
    return fetch


def _slug(company):
    return systems.employer_name(company).replace(" ", "")


def direct(url, company):
    """A board's JobPosting markup can name the employer too. Require a hiring route or its domain."""
    if not public_link(url) or not url.startswith("https://") or availability._general_destination(url):
        return False
    route = systems.parse(url)
    if route and route.detail:
        return True
    parts = urlsplit(url)
    host = parts.hostname
    if host == "www.usajobs.gov":
        return bool(re.fullmatch(r"/job/[0-9]+/?", parts.path, re.I))
    if host.endswith(".avature.net") or host.endswith(".ultipro.com"):
        return True
    labels = host.split(".")
    return len(labels) >= 2 and labels[-2].replace("-", "") == _slug(company)


def _us_country(value):
    return words(value or "") in {"us", "u s", "usa", "u s a", "united states", "united states of america"}


def compatible(row, job):
    if _us_country(row["location"]):
        # Country codes such as CA can also be US state abbreviations.
        if (job.country and not _us_country(job.country)) or not us_site(job.location or ""):
            return False
    else:
        places = location_identity(row["location"]) & location_identity(job.location)
        if "remote us" not in places:
            a, b = us_site(row["location"] or ""), us_site(job.location)
            if not (a and a.city and a == b) and not any(
                    us_site(place) and us_site(place).city for place in places):
                return False
    if job.description:
        def terms(body):
            return {w for w in words(role_description(body) or body).split()
                    if len(w) > 3 and w not in {"with", "this", "your", "will", "role", "team", "from",
                                               "about", "responsibilities", "requirements", "experience"}}
        a, b = terms(row["raw_text"]), terms(job.description)
        if min(len(a), len(b)) >= 3 and len(a & b) < min(len(a), len(b)) * .1:
            return False
    return True


def _close(a, b):
    left, right = set(a.split()), set(b.split())
    return (len(left & right) * 2 >= min(len(left), len(right))
            or SequenceMatcher(None, a, b).ratio() >= .72)


def _known(db, company):
    sites, uncertain = set(), False
    name = systems.employer_name(company)
    # Use the company index to shortlist spellings. Read posting text only
    # for employers whose whole normalized name matches.
    prefix = re.match(r"[^\W_]+", company)
    pattern = prefix[0] + "%" if prefix else "%"
    names = [n for n, in db.execute("SELECT DISTINCT company COLLATE NOCASE FROM jobs WHERE company LIKE ?",
                                    (pattern,)) if systems.employer_name(n) == name]
    for key, url, body, dest, owner in db.execute("""
            SELECT j.id,j.url,j.raw_text,a.destination,j.company FROM jobs j
            LEFT JOIN job_availability a ON a.job_id=j.id AND a.url=j.url
            WHERE j.company COLLATE NOCASE IN (SELECT value FROM json_each(?))""", (json.dumps(names),)):
        aliases = [a for a, in db.execute("SELECT alias FROM job_aliases WHERE job_id=?", (key,))]
        links = {url, dest}
        incomplete = False
        for alias in aliases:
            if alias.startswith("native:") and ":workday:" in alias:
                employer, address = alias[7:].split(":workday:", 1)
                if systems.employer_name(employer) != name:
                    continue
                address = "https://" + address.split(":/job/", 1)[0]
                route = systems.parse(address)
                if route and route.kind == "workday":
                    links.add(address)
                else:
                    incomplete = True
            elif alias.startswith("url:"):
                links.add("https://" + alias[4:])
            elif alias.startswith("tracker:"):
                # A verified Workday redirect can outlive the link receipt.
                # Other trackers can come from guessed boards.
                address = "https://" + alias[8:]
                route = systems.parse(address)
                if route and route.kind == "workday":
                    links.add(address)
        routes = {site for link in links if (site := systems.parse(link))}
        other = incomplete or any(not systems.parse(link) and (systems.supported_host(link) or direct(link, company))
                                  for link in links)
        if not (routes or other) or recruiter_evidence(owner, body) is not None:
            continue
        for site in routes:
            sites.add(systems.Site(site.kind, site.host, site.key, site.detail if not site.key else ""))
        # A saved employer page outside the supported list systems may
        # contain the missing opening. Never infer its absence elsewhere.
        uncertain |= other
    return sites, uncertain


def _careers(company, slug, fetch):
    transient = False

    def identifies(segment):
        line = words(segment)
        # Strip one recognized heading phrase, then compare the whole employer.
        names = (line, re.sub(r"^(?:careers at|careers|jobs at) ", "", line),
                 re.sub(r" (?:careers|jobs)$", "", line))
        return any(systems.employer_name(name) == company for name in names)

    for suffix in _SUFFIXES:
        domain = f"{slug}.{suffix}"
        for url in (f"https://careers.{domain}/", f"https://www.{domain}/careers"):
            try:
                final, body = fetch(url, careers=slug)
                page = availability._Page(headings=("title", "h1", "h2", "h3", "h4", "h5", "h6"))
                page.feed(body)
                segments = (part for line in page.headings for part in [line, *re.split(r"[|–—·-]", line)])
                if not any(identifies(part) for part in segments if part.strip()):
                    continue
                if sites := systems.Links(final, body).sites:
                    return sites, transient
            except NotFound:
                continue
            except systems.READ_ERRORS:
                transient = True
    return set(), transient


def _remember(db, name, sites, certain, stamp, *, ttl=_WEEK):
    values = [[s.kind, s.host, s.key, certain] for s in sites]
    with db:
        db.execute("INSERT OR REPLACE INTO company_sites VALUES(?,?,?)",
                   (name, json.dumps(values), stamp + ttl))


def _check_site(site, fetch, name, title, row, *, trusted=False):
    target = words(title)
    uncertain = complete = False
    for jobs, complete in systems.listing_pages(site, fetch, name, title):
        for job in jobs:
            if (len(job.title) > 240 or re.search(r"[<>{}]|://", job.title)
                    or not (label := words(display_label(job.title)))):
                uncertain = True
                continue
            if label != target:
                uncertain |= _close(target, label)
                continue
            uncertain = True
            if not job.location:
                continue
            if site.kind == "workday":
                route = systems.parse(job.url)
                if not route:
                    continue
                try:
                    org, job = systems.workday_detail(json.loads(fetch(site.cxs + route.detail)), job.url)
                except systems.READ_ERRORS:
                    continue
                if words(job.title) != target or (not trusted and systems.employer_name(org) != name):
                    continue
            if compatible(row, job) and (posting := public_link(job.url)):
                return "confirmed", posting
    return MISSING if complete and not uncertain else UNKNOWN


def lookup(db, row, day, stamp, *, requests=None):
    name = systems.employer_name(row["company"])
    try:
        title = systems.label(display_label(row["title"]))
    except ValueError:
        return UNKNOWN
    slug = _slug(name)
    if (not name or not words(title) or len(title) > 240
            or re.search(r"[@<>{}\\]|://", title)):
        return UNKNOWN
    stop = time.monotonic() + 20
    if state := _pass.get():
        stop = min(stop, state.stop)
    reserved = db.execute("SELECT 1 FROM picks WHERE job_id=? AND delivered_at IS NULL",
                          (row["id"],)).fetchone() is not None
    requests = requests or RequestState()
    fetch = _reader(db, day, name, stop, reserved=reserved, state=requests)
    sites, uncertain = _known(db, row["company"])
    cached = db.execute("SELECT sites FROM company_sites WHERE employer=? AND expires>?", (name, stamp)).fetchone()
    trusted = set(sites)
    if cached:
        known = bool(sites)
        for kind, host, key, certain in json.loads(cached[0]):
            site = systems.Site(kind, host, key)
            if certain or not known:
                sites.add(site)
                uncertain |= not certain
                if certain:
                    trusted.add(site)
    for detail in list(sites):
        if detail.key:
            continue
        sites.remove(detail)
        try:
            url = f"https://{detail.host}{detail.detail}"
            found = {s for s in systems.Links(url, fetch(url)).sites if s.kind == "paylocity"}
            sites.update(found)
            uncertain |= not found
        except systems.READ_ERRORS:
            uncertain = True
    if not sites and not cached and re.fullmatch("[a-z][a-z0-9]{2,60}", slug):
        sites, transient = _careers(name, slug, fetch)
        trusted.update(sites)
        if not sites:
            guesses = []
            for host in ("job-boards.greenhouse.io", "jobs.lever.co", "jobs.ashbyhq.com"):
                guess = systems.parse(f"https://{host}/{slug}")
                try:
                    result = _check_site(guess, fetch, name, title, row)
                except (NotFound, systems.WrongEmployer):
                    continue
                except systems.READ_ERRORS:
                    transient = True
                    continue
                guesses.append(guess)
                if result[0] == "confirmed":
                    _remember(db, name, guesses, False, stamp)
                    return result
            # A cached failed search must not suppress the posting's next try.
            ttl = _DAY if transient or uncertain else _WEEK
            _remember(db, name, guesses, False, stamp, ttl=_RETRY_AFTER if requests.interrupted else ttl)
            return UNKNOWN
    if sites and not uncertain:
        _remember(db, name, sites, True, stamp)
    for site in sorted(sites, key=lambda s: s.root):
        try:
            result = _check_site(site, fetch, name, title, row, trusted=site in trusted)
            if result[0] == "confirmed":
                return result
            uncertain |= result == UNKNOWN
        except systems.READ_ERRORS:
            uncertain = True
    return MISSING if sites and not uncertain else UNKNOWN


def check(db, row, now, day):
    """Refresh link and employer evidence independently within the shared pass."""
    stamp = now.timestamp()
    state = _pass.get()
    if availability.cached_check(db, row, now, stop=state.stop if state else None) is None:
        return
    link = db.execute("""SELECT a.status,a.reason,a.destination,a.retry_after FROM job_availability a
                         JOIN jobs j ON j.id=a.job_id AND j.url=a.url WHERE j.id=? AND j.url=?""",
                      (row["id"], row["url"])).fetchone()
    if not link or recruiter_evidence(row["company"], row["raw_text"]) is not None:
        return
    status, reason, dest, until = link
    ttl = 4 * 3600
    if status == "active" and reason != "Himalayas reports open" and direct(dest, row["company"]):
        outcome, posting = "confirmed", public_link(dest)
    elif current(row, now):
        return
    else:
        requests = RequestState()
        try:
            outcome, posting = UNKNOWN if expired() else lookup(db, row, day, stamp, requests=requests)
            if outcome == "unknown" and requests.interrupted:
                ttl = _RETRY_AFTER
        except Limit:
            outcome, posting = UNKNOWN
            if state:
                state.capped = True
        except Exception:
            # Isolate a new response shape or a transport failure to this
            # employer. Never publish the exception or the response body.
            outcome, posting = UNKNOWN
    expiry = stamp + (_WEEK if outcome == "not_listed" else ttl)
    if posting == dest and status == "active":
        expiry = min(expiry, until)
    with db:
        receipt = db.execute("""INSERT INTO company_checks
            SELECT id,url,?,?,?,?,? FROM jobs
            WHERE id=? AND url=? AND company=? AND title=? AND location IS ? AND raw_text=?
            ON CONFLICT(job_id) DO UPDATE SET url=excluded.url,status=excluded.status,
                posting=excluded.posting,checked_at=excluded.checked_at,expires=excluded.expires,day=excluded.day
            WHERE company_checks.url!=excluded.url OR company_checks.checked_at<=excluded.checked_at""",
            (outcome, posting, stamp, expiry, day, row["id"], row["url"], row["company"],
             row["title"], row["location"], row["raw_text"]))
        if posting and receipt.rowcount:
            index_link(db, row["id"], posting)


def current(row, now):
    return row["site_expires"] is not None and row["site_expires"] > now.timestamp()


def summary(db, day=None):
    counts = dict(db.execute("""SELECT c.status,count(*) FROM company_checks c
        JOIN jobs j ON j.id=c.job_id AND j.url=c.url WHERE ? IS NULL OR c.day=? GROUP BY c.status""", (day, day)))
    return (f"Company sites · {counts.get('confirmed', 0)} confirmed · "
            f"{counts.get('not_listed', 0)} not listed · {counts.get('unknown', 0)} can't tell")
