"""Use publication time for ordering and outreach statistics. A discovery or feed update isn't a posting date."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
import json
from urllib.parse import urlsplit

from jobagent.pipeline import hiring_systems
from jobagent.pipeline.filters import posting_timestamp
from jobagent.pipeline.normalize import display_label


@dataclass(frozen=True)
class Freshness:
    tier: int
    stamp: float
    label: str

    @property
    def newest_first(self):
        return -self.stamp if self.tier != 4 else float("inf")

    @property
    def outreach(self):
        return self.tier <= 2


def freshness(posted, seen, source, now, zone):
    published = posting_timestamp(posted, "")
    date_only = bool(published and len(posted) == 10)
    # Himalayas' pubDate is a feed update. A manual Open since correction
    # is a date-only value. Do not claim a precise publication hour for it.
    if date_only:
        published = published.replace(tzinfo=zone)
    if (not published or (source == "himalayas" and not date_only) or published > now):
        return Freshness(4, 0, "Posting date unconfirmed")
    elapsed = now.astimezone(UTC) - published.astimezone(UTC)
    tier = next((i for i, hours in enumerate((24, 72, 168)) if elapsed <= timedelta(hours=hours)), 3)
    if date_only:
        label = f"Posted {posted} · date only"
    else:
        label = f"Posted {published.astimezone(zone):%Y-%m-%d %H:%M %Z}"
    window = ("≤24h", "≤3 days", "≤7 days", "over 7 days")[tier]
    return Freshness(tier, published.timestamp(), f"{label} · {window}")


def row_age(row, now, zone):
    return freshness(row["posted_at"], row["first_seen_at"], row["source"], now, zone)


def _tenant(route):
    if route.key:
        host = "" if route.kind == "greenhouse" else route.host
        return route.kind, host, route.identity_key


# These hosts can carry the vendor's own vacancies alongside customer listings.
# A parsed tenant still takes precedence over the host.
_SHARED_DOMAINS = {
    "adp.com", "ashbyhq.com", "avature.net", "bamboohr.com", "dayforcehcm.com", "greenhouse.io", "himalayas.app",
    "icims.com", "jobvite.com", "joinhandshake.com", "lever.co", "myworkdayjobs.com", "myworkdaysite.com",
    "oraclecloud.com", "paycomonline.net", "paylocity.com", "rippling.com", "smartrecruiters.com",
    "successfactors.com", "taleo.net", "ultipro.com", "usajobs.gov", "workable.com",
}
_GENERIC = {
    "alumni", "and", "board", "career", "careers", "co", "college", "company", "employment", "global",
    "group", "health", "hiring", "holdings", "international", "job", "jobs", "of", "partners", "portal",
    "recruiting", "recruitment", "services", "solutions", "systems", "talent", "technologies", "the",
    "university", "www",
}


@lru_cache(maxsize=16384)
def _site(url):
    """Identify a tenant. A shared hiring host without its tenant proves nothing."""
    from jobagent.pipeline.availability import review_board

    if route := hiring_systems.parse(url):
        return _tenant(route)
    try:
        host = (urlsplit(url).hostname or "").rstrip(".")
    except ValueError:
        return None
    if "." not in host or review_board(url) or hiring_systems.supported_host(url):
        return None
    *prefix, slug, suffix = host.split(".")
    domain = f"{slug}.{suffix}"
    if domain in _SHARED_DOMAINS:
        return None
    if "alumni" in prefix or "portal" in prefix:
        return "shared", domain
    plain = len(prefix) == 1 and prefix[0] in ("careers", "jobs", "www")
    return "domain", domain, plain


def _domain_aliases(domain, employers, root):
    slug = domain.split(".")[0].replace("-", "")
    if slug in _GENERIC or len(employers) < 2:
        return
    owner = next((name for name in employers if name.replace(" ", "") == slug), None)
    if not owner or not set(owner.split()) - _GENERIC:
        return

    # Count names already linked by an identified tenant as one employer.
    words = defaultdict(set)
    plain = set()
    for name, on_plain_host in employers.items():
        tenant = root(name)
        words[tenant].update(w for w in name.split() if len(w) > 2 and w not in _GENERIC)
        if on_plain_host:
            plain.add(tenant)
    owner_words = words.pop(root(owner))
    # Even a jobs.* host can be a board. Require a name connection across
    # multiple tenants, either to the owner or to one another.
    if (len(words) > 1 and not all(owner_words & w for w in words.values())
            and not set.intersection(*words.values())):
        return
    for tenant, tokens in words.items():
        if tenant in plain or tokens & owner_words:
            yield owner, tenant


class Inventory:
    """One snapshot of employer aliases and unreliable import times, including rejected jobs."""

    def __init__(self, db):
        parents, sites, names = {}, {}, {}
        dates = []
        domains = defaultdict(dict)
        shared = set()

        def root(name):
            while name in parents:
                name = parents[name]
            return name

        def identify(name, site):
            if not site:
                return
            if site[0] == "shared":
                shared.add(site[1])
                return
            if site[0] == "domain":
                employers = domains[site[1]]
                employers[name] = site[2] or employers.get(name, False)
                return
            other = sites.setdefault(site, name)
            if root(other) != root(name):
                parents[root(name)] = root(other)

        for jid, company, source, posted, url, destination, posting in db.execute("""
                SELECT j.id,j.company,j.source,j.posted_at,j.url,a.destination,c.posting FROM jobs j
                LEFT JOIN job_availability a ON a.job_id=j.id AND a.url=j.url
                LEFT JOIN company_checks c ON c.job_id=j.id AND c.url=j.url"""):
            name = names[jid] = hiring_systems.employer_name(display_label(company))
            for link in (url, destination, posting):
                if link:
                    identify(name, _site(link))
            # Native employer feeds carry the company's publication date.
            if source in ("greenhouse", "ashby", "lever", "company", "workday"):
                continue
            stamp = posting_timestamp(posted, "")
            if stamp and stamp.time() != datetime.min.time():
                dates.append((jid, source, stamp.timestamp()))

        # Only identified boards count, never a guessed tenant or a shared board host.
        for name, encoded in db.execute("SELECT employer,sites FROM company_sites"):
            for kind, host, key, certain in json.loads(encoded):
                if certain and key:
                    identify(name, _tenant(hiring_systems.Site(kind, host, key)))
        for jid, alias in db.execute("SELECT job_id,alias FROM job_aliases WHERE alias LIKE 'url:%'"):
            identify(names[jid], _site("https://" + alias[4:]))
        # Decide all domain matches before applying any. A domain match is
        # never itself proof that two names share an identified tenant.
        aliases = [pair for domain, employers in domains.items() if domain not in shared
                   for pair in _domain_aliases(domain, employers, root)]
        for owner, name in aliases:
            if root(name) != root(owner):
                parents[root(name)] = root(owner)

        self.employer = {jid: root(name) for jid, name in names.items()}
        groups = defaultdict(list)
        for jid, source, stamp in dates:
            groups[source, self.employer[jid]].append((stamp, jid))
        self.bulk = set()
        for group in groups.values():
            if len(group) < 5:
                continue
            group.sort()
            for i in range(4, len(group)):
                if group[i][0] - group[i-4][0] <= 120:
                    self.bulk.update(jid for _, jid in group[i-4:i+1])

    def dated(self, row):
        """Mask only in memory, before any age, filter or display decision."""
        return {**row, "posted_at": None} if row["id"] in self.bulk else row
