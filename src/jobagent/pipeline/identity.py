"""Application links and stable posting identities shared by discovery and the inventory."""
import json
import re
from typing import Literal
from urllib.parse import parse_qs, urlsplit

from jobagent.pipeline.normalize import Job, _canonical_url
from jobagent.pipeline.titles import words
from jobagent.sources.common import text


Effort = Literal["low", "high", "unknown"]
_LOW_EFFORT = frozenset({"greenhouse", "lever", "ashby"})
_ATS_DOMAINS = {
    "greenhouse": ("greenhouse.io",),
    "lever": ("lever.co",),
    "ashby": ("ashbyhq.com",),
    "workday": ("myworkdayjobs.com", "myworkdaysite.com"),
}


def application_effort(url: str, known_ats: str | None = None) -> tuple[str, Effort]:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".")
        params = parse_qs(parts.query)
    except ValueError:
        host = ""
        params = {}
    for ats, domains in _ATS_DOMAINS.items():
        if any(host == domain or host.endswith(f".{domain}") for domain in domains):
            return ats, "high" if ats == "workday" else "low"
    if params.get("gh_jid"):
        return "greenhouse", "low"
    if params.get("ashby_jid"):
        return "ashby", "low"
    if known_ats in _LOW_EFFORT:
        return known_ats, "low"
    if known_ats == "workday":
        return "workday", "high"
    return "unknown", "unknown"


def safe_url(value) -> str:
    value = text(value)
    try:
        url = urlsplit(value)
        if url.scheme in {"http", "https"} and url.hostname and url.username is None and url.password is None:
            return value
    except ValueError:
        pass
    return ""


def native_alias(ats, external_id, company) -> str:
    if not ats or not external_id or not company:
        return ""
    # Some ATS providers reuse numeric IDs between employers.
    ats = text(ats).casefold()
    value = str(external_id).strip().casefold()
    tail = value.rsplit(":", 1)[-1]
    if ats in {"greenhouse", "lever", "ashby", "icims", "smartrecruiters"} and re.fullmatch(r"[a-z0-9-]+", tail):
        value = tail
    return f"native:{words(company)}:{ats}:{value}"


def generic_link(url):
    parts = urlsplit(url)
    return not parts.query and parts.path.strip("/").lower() in {
        "", "careers", "jobs", "apply", "login", "signin", "register", "careers/login", "jobs/login",
    }


def url_aliases(url, company):
    if not safe_url(url) or generic_link(url):
        return set()
    p = urlsplit(_canonical_url(url) or url)
    host = p.hostname.lower()
    path = p.path.rstrip("/")
    keys = {f"url:{host}{path}?{p.query}"} if p.query else {f"url:{host}{path}"}
    ats, _ = application_effort(url)
    key = ""
    if ats == "greenhouse":
        match = re.search(r"/(?:jobs|embed/job_app)/(\d+)(?:/|$)", path)
        key = (parse_qs(p.query).get("gh_jid") or [match[1] if match else ""])[0]
    if ats in {"ashby", "lever"}:
        match = re.search(r"/([\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12})(?:/|$)", path, re.I)
        key = match[1] if match else ""
    if key:
        keys.add(native_alias(ats, key, company))
        if ats in {"ashby", "lever"}:
            keys.add(f"uuid:{ats}:{key.casefold()}")
    return keys


def posting_aliases(job: Job, aliases=()) -> set[str]:
    keys = url_aliases(job.url, job.company)
    # Preserve native ATS aliases stored before entity decoding was added.
    if job.dedupe_key.startswith('["') and "&" in job.dedupe_key:
        fields = json.loads(job.dedupe_key)
        if len(fields) == 3 and "&" in fields[0]:
            keys.update(url_aliases(job.url, fields[0]))
    for alias in aliases:
        if alias.startswith("url:"):
            keys.update(url_aliases(alias[4:], job.company))
        if alias.startswith("native:"):
            _, company, ats, external_id = alias.split(":", 3)
            keys.add(native_alias(ats, external_id, company))
    for key in list(keys):
        if match := re.fullmatch(r"native:.*:(lever|ashby):([\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12})", key):
            keys.add(f"uuid:{match[1]}:{match[2]}")
    return keys
