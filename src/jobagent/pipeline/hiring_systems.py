"""Parse public hiring routes and bounded responses. Never execute page scripts."""

from dataclasses import dataclass, field
from html.parser import HTMLParser
import json
import re
from urllib.parse import quote, urljoin, urlsplit

import httpx

from jobagent.applications import public_link
from jobagent.pipeline.titles import words
from jobagent.sources.common import html_to_text

_SLUG = r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}"
_WORKDAY = re.compile(r"[a-z0-9][a-z0-9-]*\.wd[0-9]+\.myworkdayjobs\.com")
_ORACLE = re.compile(r"(?:[a-z0-9][a-z0-9-]*\.)+oraclecloud\.com")
_SYSTEMS = {
    "boards.greenhouse.io": "greenhouse", "job-boards.greenhouse.io": "greenhouse",
    "jobs.lever.co": "lever", "jobs.eu.lever.co": "lever", "jobs.ashbyhq.com": "ashby",
}


@dataclass(frozen=True)
class Site:
    kind: str
    host: str
    key: str = field(compare=False)
    detail: str = ""
    identity_key: str = field(init=False, repr=False)

    def __post_init__(self):
        # Keep the original spelling for requests. Saved aliases can be lowercase.
        folded = self.kind in {"workday", "greenhouse", "lever", "ashby"}
        object.__setattr__(self, "identity_key", self.key.lower() if folded else self.key)

    def same_board(self, other):
        # Greenhouse has two public hostnames for the same boards.
        return (other is not None and self.kind == other.kind and self.identity_key == other.identity_key
                and (self.host == other.host or self.kind == "greenhouse"))

    @property
    def root(self):
        return f"https://{self.host}/{self.key}"

    @property
    def cxs(self):
        return f"https://{self.host}/wday/cxs/{self.host.split('.')[0]}/{self.key}"


def _path(path):
    return (re.fullmatch(r"/job/(?:[a-zA-Z0-9_.,()+~-]|%[A-Fa-f0-9]{2}|/)+", path)
            and not re.search(r"\.\.|%(?:2e|2f|5c|25|0.)|//", path, re.I))


def supported_host(url):
    if not public_link(url):
        return False
    host = urlsplit(url).hostname
    return (host in _SYSTEMS or host == "recruiting.paylocity.com"
            or _WORKDAY.fullmatch(host) or _ORACLE.fullmatch(host))


def parse(url):
    # A Workday site can be named Careers. public_link normally drops
    # that index path because it is not a usable Apply destination.
    if not public_link(url) and not (isinstance(url, str) and re.fullmatch(
            r"https://[A-Za-z0-9.-]+/(?:careers|jobs)/?", url, re.I)):
        return None
    p = urlsplit(url)
    host, path = p.hostname, p.path.rstrip("/")
    if p.scheme != "https" or p.netloc.lower() != host:
        return None
    if kind := _SYSTEMS.get(host):
        role = r"/jobs/[0-9]+" if kind == "greenhouse" else r"/[A-Za-z0-9-]+"
        if m := re.fullmatch(rf"/({_SLUG})({role}(?:/apply|/application)?)?", path):
            return Site(kind, host, m[1], m[2] or "")
    if _WORKDAY.fullmatch(host) and (m := re.fullmatch(rf"/(?:[a-z]{{2}}-[A-Za-z]{{2}}/)?({_SLUG})(/job/.+)?", path)):
        detail = (m[2] or "").removesuffix("/apply")
        if not detail or _path(detail):
            return Site("workday", host, m[1], detail)
    if _ORACLE.fullmatch(host) and (m := re.search(rf"/sites/({_SLUG})(/job/[0-9]+)?$", path)):
        return Site("oracle", host, m[1], m[2] or "")
    if host == "recruiting.paylocity.com" and not re.search(r"\.\.|%(?:2e|2f|5c|25|0.)", path, re.I):
        if re.fullmatch(rf"/recruiting/jobs/all/{_SLUG}/[\w%.-]+", path, re.I):
            return Site("paylocity", host, path[1:])
        if re.fullmatch(r"/recruiting/jobs/details/[0-9]+(?:/[^/]+)?", path, re.I):
            return Site("paylocity", host, "", path)
    return None


class Links(HTMLParser):
    def __init__(self, url, body):
        super().__init__()
        self.url = url
        self.sites = set()
        self.feed(body)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "a" and (href := dict(attrs).get("href")):
            site = parse(urljoin(self.url, href))
            if site and site.key:
                self.sites.add(Site(site.kind, site.host, site.key))


_LEGAL_ENDINGS = {"inc", "corp", "llc", "ltd", "company", "co", "incorporated", "corporation", "lp", "llp", "plc", "limited"}
_DOTTED_ENDINGS = {tuple(s) for s in ("inc", "corp", "llc", "ltd", "co", "lp", "llp", "plc")}


def employer_name(value):
    """Drop only terminal legal designations. Keep business names distinct."""
    parts = words(value).split()
    while len(parts) > 1:
        if parts[-1] in _LEGAL_ENDINGS:
            parts.pop()
        else:
            # Punctuation in L.L.C. produces three separate words.
            for size in (2, 3, 4):
                if len(parts) > size and tuple(parts[-size:]) in _DOTTED_ENDINGS:
                    del parts[-size:]
                    break
            else:
                break
    return " ".join(parts)


class WrongEmployer(ValueError):
    pass


def label(value):
    if not isinstance(value, str):
        raise ValueError
    return text(re.sub(r"[ \t\u00a0]+", " ", value))


def _place(value):
    if value is None or isinstance(value, str) and not value.strip():
        return ""
    return label(value)


def text(value):
    if not isinstance(value, str) or not value.strip() or "\ufffd" in value or not value.strip().isprintable():
        raise ValueError
    return value.strip()


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError
    return data


def _json(body):
    return json.loads(body, object_pairs_hook=_unique)


def _count(value):
    if type(value) is not int or value < 0:
        raise ValueError
    return value


def _id(value):
    if type(value) not in (int, str) or not re.fullmatch("[0-9]+", str(value)):
        raise ValueError
    return str(value)


@dataclass(frozen=True)
class Listing:
    title: str
    location: str
    url: str
    description: str = ""
    country: str = ""


def workday_detail(data, url):
    job = data["jobPostingInfo"]
    if job["canApply"] is not True or job["posted"] is not True:
        raise ValueError
    if external := job.get("externalUrl"):
        saved, route = parse(url), parse(external)
        # A saved URL can have a fully lowercased job path too.
        if (not route or route.kind != "workday" or not route.detail or not route.same_board(saved)
                or saved.detail not in (route.detail, route.detail.lower())):
            raise ValueError
        url = public_link(external)
    org = label(data["hiringOrganization"]["name"])
    location = _place(job.get("location"))
    country = _place((job.get("country") or {}).get("descriptor"))
    if words(location) == "remote" and country:
        location += " " + country
    description = html_to_text(job["jobDescription"])
    if not description.strip():
        raise ValueError
    return org, Listing(label(job["title"]), location, url, description, country)


def _paginated(site, fetch, title):
    workday = site.kind == "workday"
    size = 20 if workday else 25
    total, offset, search = None, 0, ""
    while True:
        if workday:
            body = fetch(site.cxs + "/jobs", payload=dict(appliedFacets={}, limit=size, offset=offset, searchText=search))
            data = _json(body)
            count, page = _count(data["total"]), data["jobPostings"]
        else:
            query = f"siteNumber={site.key},limit={size},offset={offset}"
            if search:
                query += ",keyword=%22" + quote(search, safe="") + "%22"
            body = fetch(f"https://{site.host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
                         f"?onlyData=true&expand=requisitionList&finder=findReqs;{query}")
            data, = _json(body)["items"]
            count, page = _count(data["TotalJobsCount"]), data["requisitionList"]
        if not isinstance(page, list):
            raise ValueError
        if total is None:
            total = count
        if total > 200 and not search:
            # The initial page may already contain the match.
            yield page, False
            search, total = title, None
            continue
        consistent = (len(page) == min(size, total - offset)
                      and (count == total or workday and offset > 0 and count == 0))
        offset += len(page)
        yield page, consistent and offset == total and not search
        if not consistent or offset >= min(200, total):
            return


def _paylocity(body):
    marker, = re.finditer(r"<script\b[^>]*>\s*window\.pageData\s*=\s*", body, re.I)
    data, end = json.JSONDecoder(object_pairs_hook=_unique).raw_decode(body, marker.end())
    if not re.match(r"\s*(?:;|</script>)", body[end:], re.I) or "</script>" not in body[end:].lower():
        raise ValueError
    return data, data["Jobs"]


def _listing(site, item):
    if site.kind == "workday":
        path = text(item["externalPath"])
        if not _path(path):
            raise ValueError
        return Listing(label(item["title"]), _place(item.get("locationsText")), site.root + path)
    if site.kind == "oracle":
        url = f"https://{site.host}/hcmUI/CandidateExperience/en/sites/{site.key}/job/{_id(item['Id'])}"
        return Listing(label(item["Title"]), _place(item.get("PrimaryLocation")), url)
    if site.kind == "greenhouse":
        key = _id(item["id"])
        url = text(item["absolute_url"])
        route = parse(url)
        if not site.same_board(route) or route.detail != "/jobs/" + key:
            raise ValueError
        return Listing(label(item["title"]), _place((item.get("location") or {}).get("name")), url,
                       html_to_text(item["content"]) if "content" in item else "")
    if site.kind == "paylocity":
        url = f"https://{site.host}/Recruiting/Jobs/Details/{_id(item['JobId'])}"
        loc = item.get("JobLocation") or {}
        country = _place(loc.get("Country"))
        if item.get("IsRemote") is True:
            place = "Remote " + country if country else ""
        elif item.get("IsRemote") is False:
            place = ", ".join(filter(None, (_place(loc.get(k)) for k in ("City", "State", "Country"))))
            place = place or _place(item.get("LocationName"))
        else:
            place = ""
        return Listing(label(item["JobTitle"]), place, url, country=country)
    lever = site.kind == "lever"
    url = text(item.get("hostedUrl" if lever else "jobUrl") or item["applyUrl"])
    route = parse(url)
    if (not site.same_board(route) or not route.detail
            or item.get("isListed", True) is not True or item.get("isClosed", False) is not False):
        raise ValueError
    loc = _place((item.get("categories") or {}).get("location") if lever else item.get("location"))
    field = "description" if lever else "descriptionHtml"
    description = item.get("descriptionPlain") or item.get(field, "")
    if not isinstance(description, str):
        raise ValueError
    return Listing(label(item["text" if lever else "title"]), loc, url, html_to_text(description))


def _pages(site, fetch, company, title):
    if site.kind in ("workday", "oracle"):
        yield from _paginated(site, fetch, title)
        return
    if site.kind == "greenhouse":
        api = f"https://boards-api.greenhouse.io/v1/boards/{site.key}"
        if employer_name(label(_json(fetch(api))["name"])) != company:
            raise WrongEmployer
        data = _json(fetch(api + "/jobs", large=True))
        page = data["jobs"]
        complete = _count(data["meta"]["total"]) == len(page)
    elif site.kind == "paylocity":
        data, page = _paylocity(fetch(site.root))
        complete = True
    elif site.kind == "lever":
        data = {}
        page = _json(fetch(f"https://{site.host.replace('jobs.', 'api.')}/v0/postings/{site.key}?mode=json", large=True))
        complete = len(page) < 100
    else:
        data = _json(fetch(f"https://api.ashbyhq.com/posting-api/job-board/{site.key}", large=True))
        page = data["jobs"]
        complete = True
    if not isinstance(page, list):
        raise ValueError
    if any(data.get(key) for key in ("hasMore", "next", "nextPage", "truncated")):
        complete = False
    for key in ("total", "totalCount", "TotalJobsCount", "TotalJobs"):
        if key in data and _count(data[key]) != len(page):
            complete = False
    yield page, complete


_BAD_DATA = (ValueError, KeyError, TypeError, AttributeError, IndexError, OverflowError,
             RecursionError, AssertionError)
READ_ERRORS = _BAD_DATA + (OSError, httpx.HTTPError)


def listing_pages(site, fetch, company, title):
    """Yield usable rows now. Only a clean final page can establish absence."""
    seen = {}
    clean = True
    started = False
    try:
        for page, final in _pages(site, fetch, company, title):
            rows = []
            for item in page:
                try:
                    row = _listing(site, item)
                    url = public_link(row.url)
                    if not url:
                        raise ValueError
                except _BAD_DATA:
                    clean = False
                    continue
                if url in seen:
                    # A search may repeat an earlier URL with new details.
                    clean = False
                    if seen[url] == row:
                        continue
                seen[url] = row
                rows.append(row)
            started = True
            yield rows, final and clean
    except READ_ERRORS:
        # A failed later page leaves every page already yielded incomplete.
        if not started:
            raise


def listings(site, fetch, company, title):
    """Collect a whole list for callers that need all rows."""
    rows, complete = [], False
    for page, complete in listing_pages(site, fetch, company, title):
        rows.extend(page)
    return rows, complete
