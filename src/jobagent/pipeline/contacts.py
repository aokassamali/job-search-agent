"""Find at most one relevant public professional profile for a delivered main pick."""

from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
import json
import re
import sqlite3

import httpx

from jobagent.db import SCORE_REVISION, connect_db, stage_lock
from jobagent.pipeline import availability
from jobagent.pipeline.freshness import row_age
from jobagent.providers.contacts import Directory, EMAIL, LIMITS, PROFILE, SEARCH, configured, limit


_AREAS = {
    "data science": r"data scien\w*|applied scien\w*",
    "analytics": r"analytics|data analys\w*|business intelligence|bi analyst",
    "machine learning": r"machine learning|ml|ai|artificial intelligence|research engineer\w*",
    "operations research": r"operations research|optimization|optimisation",
    "strategy": r"strateg\w*|bizops|business operations|corporate development|business analyst",
    "finance": r"financ\w*|fp&a",
    "sales": r"sales|revenue operations|gtm|go.to.market",
    "product": r"product",
    "growth": r"growth|marketing",
    "risk": r"risk|fraud|credit",
    "experimentation": r"experiment\w*|causal inference|a/b test\w*",
}
_DEFAULT = {"da": "analytics", "ds": "data science", "mle": "machine learning", "biz": "strategy"}
_LEAD = r"\b(head|manager|director|lead|leader|vp|vice president|chief)\b"
_RECRUIT = r"\b(recruit\w*|talent acquisition|talent partner)\b"
_URL = re.compile(r"https://(?:[a-z]{2,3}\.)?linkedin\.com/in/([\w%-]{2,140})/?(?:[?#].*)?", re.I)


@dataclass(frozen=True)
class Contact:
    note: str
    profile: str = ""
    name: str = ""
    role: str = ""
    email: str = ""
    angle: str = ""
    sources: str = ""
    issues: str = ""
    diagnostics: str = ""


def _areas(text):
    return [area for area, pattern in _AREAS.items() if re.search(rf"\b(?:{pattern})\b", text, re.I)]


def _text(row, *keys):
    for key in keys:
        val = row.get(key)
        if isinstance(val, dict):
            val = val.get("name")
        if isinstance(val, str) and val.strip():
            return " ".join(val.split())
    return ""


def _company(name):
    clean = re.sub(r"\b(incorporated|inc|llc|ltd|corp|corporation|co|plc)\.?$", "", name.lower())
    return re.sub(r"[\W_]+", "", clean)


def _rows(value):
    # Do not recurse into employment histories, related people or sidebar links.
    for _ in range(4):
        if isinstance(value, list):
            return [item for item in value[:12] if isinstance(item, dict)]
        if not isinstance(value, dict):
            break
        wrapper = next((k for k in ("results", "items", "people", "data", "profiles", "person", "profile")
                        if isinstance(value.get(k), (dict, list))), None)
        if not wrapper:
            return [value]
        value = value[wrapper]
    return []


def _profile(row):
    raw = _text(row, "linkedinUrl", "linkedin_url", "linkedinProfileUrl", "profileUrl", "profile_url", "url", "linkedin")
    match = _URL.fullmatch(raw)
    if match and not re.search(r"%(?![a-f0-9]{2})|%(?:2f|5c|2e)", match[1], re.I):
        return "https://www.linkedin.com/in/" + match[1].lower()
    return ""


def _position(row):
    """Prefer explicit work history, including explicit evidence of an ended role."""
    entities = [e for e in row.get("entities") or [] if isinstance(e, dict) and e.get("type") == "person"]
    person = (entities[0].get("properties") or {}) if entities else row
    name = _text(person, "name", "fullName", "full_name")
    if not name:
        name = (_text(person, "firstName", "first_name") + " " + _text(person, "lastName", "last_name")).strip()
    history = (person.get("workHistory") or person.get("work_history") or person.get("experience")
               or person.get("experiences") or person.get("positions") or [])
    for role in history if isinstance(history, list) else []:
        if not isinstance(role, dict):
            continue
        dates = role.get("dates") or {}
        if not isinstance(dates, dict):
            continue
        end = dates.get("end") or role.get("endDate") or role.get("end_date")
        if role.get("isCurrent") is False or (end and str(end).lower() not in ("present", "current", "now")):
            continue
        if not (dates.get("start") or role.get("startDate") or role.get("start_date") or role.get("isCurrent")
                or end or "end" in dates or "endDate" in role):
            continue
        return name, _text(role, "company", "companyName", "company_name"), _text(role, "title", "position", "jobTitle")
    if history:
        return name, "(no current employer)", ""
    employer = _text(person, "currentCompany", "current_company", "companyName", "company_name", "company")
    role = _text(person, "currentTitle", "jobTitle", "job_title", "title", "position", "headline")
    parts = re.fullmatch(r"(.+?) (?:at|@) (.+)", role, re.I)
    if parts:
        if employer and _company(employer) != _company(parts[2]):
            return name, "(conflicting employers)", ""
        role, employer = parts.groups()
    return name, employer, role


def _work_email(output, profile, company):
    for item in _rows(output):
        if _profile(item) and _profile(item) != profile:
            continue
        addr = _text(item, "workEmail", "work_email", "email")
        verified = (item.get("verified") is True or item.get("emailVerified") is True
                    or item.get("email_verified") is True
                    or _text(item, "status", "emailStatus", "email_status").lower() == "verified")
        match = re.fullmatch(r"[\w.+-]{1,65}@([a-z0-9-]+)\.[a-z]{2,12}", addr.lower())
        if (verified and match and _company(match[1]) == _company(company)
                and match[1] not in {"gmail", "icloud", "proton", "hotmail", "outlook", "yahoo"}):
            return addr
    return ""


def _research(directory, row, blocked):
    company = " ".join(row["company"].split())
    if not _company(company) or not re.fullmatch(r"[\w .,&'’()+-]{2,90}", company):
        return Contact("Could not identify the employer.")
    title_topics = _areas(row["title"]) or [_DEFAULT[row["track"]]]
    query = title_topics[0]
    by_profile = {}
    reasons = set()
    for source, result in (("Monid", directory.read(SEARCH, company=company, topic=query)),
                           ("Exa", directory.read("exa", company, " ".join(title_topics[:2])))):
        if not result:
            reasons.add("no search results")
        if result and not any(_profile(p) for p in _rows(result)):
            reasons.add("unsupported provider schema")
        for candidate in _rows(result):
            url = _profile(candidate)
            if url in blocked or url in by_profile:
                reasons.add("duplicate or previously contacted")
            if url and url not in blocked:
                by_profile.setdefault(url, {})[source] = _position(candidate)

    def relevant(role):
        if len(role) > 150 or re.search(r"\b(former|previously|retired|ex)\b|[@<>]|https?:", role, re.I):
            return False
        if not re.search(_RECRUIT + "|" + _LEAD, role, re.I):
            return False
        # For a technical posting, a broad shared word like "product" is insufficient.
        return title_topics[0] in _areas(role)

    def compatible(url):
        positions = by_profile[url].values()
        for _, org, role in positions:
            if not org or org == "(no current employer)":
                reasons.add("missing current employment evidence")
            elif _company(org) != _company(company):
                reasons.add("employer mismatch")
            elif role and not relevant(role):
                reasons.add("irrelevant function")
        if len({name.casefold() for name, _, _ in positions if name}) > 1:
            return False
        return all((not org or _company(org) == _company(company))
                   and (not role or relevant(role)) for _, org, role in positions)

    def rank(url):
        if not compatible(url):
            return None
        for name, org, role in by_profile[url].values():
            if (not re.fullmatch(r"[\w.'’ -]{2,85}", name) or " " not in name or not org or not role):
                continue
            common = [t for t in title_topics if t in _areas(role)]
            recruiter = re.search(_RECRUIT, role, re.I)
            return (not recruiter, len(common), len(by_profile[url])), url, name, role, common[0]
        return None

    # Only complete missing information. A second read must not erase a conflict.
    if not any(rank(url) for url in by_profile):
        incomplete = [url for url in by_profile if compatible(url)]
        for url in incomplete[:2]:
            for person in _rows(directory.read(PROFILE, url=url)):
                if not _profile(person) or _profile(person) == url:
                    by_profile[url]["Monid profile"] = _position(person)
                    break
            if rank(url):
                break
    choices = [match for url in by_profile if (match := rank(url))]
    if not choices:
        return Contact("No current team lead or specialist recruiter could be supported by the available profiles.",
                       diagnostics=" · ".join(sorted(reasons | {"no sufficiently supported contact"})))
    (leader, _, _), url, name, role, area = max(choices)
    output = directory.read(EMAIL, url=url)
    email = _work_email(output, url, company)
    reasons.add("verified contact found")
    reasons.add("verified professional email found" if email else
                "email found but unverified" if any(_text(x, "email", "workEmail", "work_email") for x in _rows(output))
                else "email unavailable")
    focus = next((t for t in _areas(row["raw_text"]) if t not in title_topics), None)
    angle = (f"Ask how the {area} team approaches {focus} in this role." if focus
             else f"Ask what the first project in {area} would look like.")
    kind = "team lead" if leader else "recruiter"
    return Contact(f"Possible {kind} · hiring responsibility unconfirmed", url, name, role, email,
                   angle, " + ".join(by_profile[url]), diagnostics=" · ".join(sorted(reasons)))


def _eligible(db, message_id, now, zone, *, refresh=False):
    db.row_factory = sqlite3.Row
    row = db.execute("""
        SELECT j.*,p.track,a.status,a.retry_after
        FROM picks p JOIN jobs j ON j.id=p.job_id
        JOIN job_availability a ON a.job_id=j.id AND a.url=j.url
        WHERE p.discord_message_id=? AND p.score_revision=? AND (j.expires_at IS NULL OR j.expires_at>?)
          AND NOT EXISTS (SELECT 1 FROM feedback WHERE job_id=j.id AND action='skip')
    """, (str(message_id), SCORE_REVISION, now.timestamp())).fetchone()
    if not row or not row_age(row, now, zone).outreach or row["status"] == "closed":
        return None
    if refresh and row["retry_after"] <= now.timestamp():
        return row if availability.cached_check(db, row, now) == "active" else None
    return row if row["status"] == "active" else None


def _lookup(path, message_id, directory, zone):
    now = directory.clock()
    with connect_db(path) as db:
        row = _eligible(db, message_id, now, zone, refresh=True)
        if row is None:
            return Contact("Contact research requires an active main pick posted within the last seven days.")
        saved = db.execute("SELECT * FROM contact_cache WHERE job_id=?", (row["id"],)).fetchone()
        contacted = {r[0] for r in db.execute("SELECT profile FROM contact_cache WHERE contacted_at IS NOT NULL")}
        if saved and saved["profile"] in contacted:
            return Contact("You already marked this person as contacted.")
        if saved and now.timestamp() < saved["retry_after"]:
            return Contact(**json.loads(saved["result"]))
        blocked = {r[0] for r in db.execute("""
            SELECT profile FROM contact_cache WHERE job_id!=? AND (contacted_at IS NOT NULL OR retry_after>?)
        """, (row["id"], now.timestamp()))}
    if not configured():
        return Contact("No contact provider configured in the service.")
    directory.notes.clear()
    try:
        result = _research(directory, row, blocked)
    except (ValueError, AttributeError, TypeError, KeyError, IndexError):
        result = Contact("Could not validate provider data.")
        directory.notes.append("unexpected response")
    if directory.notes:
        result = replace(result, issues=" · ".join(dict.fromkeys(directory.notes)))
    now = directory.clock()
    ttl = 86400 if result.profile else (3600 if result.issues else 21600)
    with connect_db(path) as db:
        db.execute("BEGIN IMMEDIATE")
        if not _eligible(db, message_id, now, zone):
            return Contact("This job is no longer eligible for outreach.")
        db.execute("""INSERT INTO contact_cache(job_id,checked_at,retry_after,result,profile) VALUES (?,?,?,?,?)
            ON CONFLICT(job_id) DO UPDATE SET checked_at=excluded.checked_at,retry_after=excluded.retry_after,
                result=excluded.result,profile=excluded.profile WHERE contacted_at IS NULL""",
                   (row["id"], int(now.timestamp()), int(now.timestamp()) + ttl, json.dumps(asdict(result)), result.profile or None))
    return result


def research(path, message_ids, zone, *, client=None, clock=lambda: datetime.now(UTC)):
    with (nullcontext(client) if client else httpx.Client(trust_env=False)) as http:
        directory = Directory(path, http, clock)
        output = []
        for message_id in message_ids[:3]:
            with stage_lock(path, "contacts"):
                output.append(_lookup(path, message_id, directory, zone))
        return output


def warm(path, picks, zone):
    ids = [p.job_id for p in picks if p.outreach][:3]
    with connect_db(path) as db:
        # Keep the contacted receipt for duplicate suppression, not old contact details.
        db.execute("""DELETE FROM contact_cache WHERE checked_at < unixepoch('now','-7 days') AND contacted_at IS NULL""")
        db.execute("""UPDATE contact_cache SET result='{"note":"Contact recorded."}'
                      WHERE checked_at < unixepoch('now','-7 days') AND contacted_at IS NOT NULL AND json_extract(result,'$.name') IS NOT NULL""")
        if not ids or not configured():
            return
        messages = [r[0] for job in ids for r in db.execute(
            "SELECT discord_message_id FROM picks WHERE job_id=? AND discord_message_id IS NOT NULL", (job,))]
    research(path, messages, zone)


def mark_contacted(path, message_id, profile):
    with stage_lock(path, "contacts"), connect_db(path) as db:
        return bool(db.execute("""
            UPDATE contact_cache SET contacted_at=unixepoch()
            WHERE profile=? AND contacted_at IS NULL AND job_id=(
                SELECT job_id FROM picks WHERE discord_message_id=?)
        """, (profile, str(message_id))).rowcount)


def status(path):
    yield "Configured in this process · " + (", ".join(configured()) or "no contact providers")
    day = datetime.now(UTC).date().isoformat()
    with connect_db(path, read_only=True) as db:
        counts = dict(db.execute("SELECT operation,calls FROM contact_usage WHERE day=?", (day,)))
        yield f"{day} UTC · " + " · ".join(f"{op} {counts.get(op, 0)}/{limit(op)}" for op in LIMITS)
        for job_id, raw, marked in db.execute(
            "SELECT job_id,result,contacted_at FROM contact_cache ORDER BY checked_at DESC, job_id DESC LIMIT 3"
        ):
            record = Contact(**json.loads(raw))
            label = "contacted" if marked else record.diagnostics or record.note
            yield f"#{job_id} · {label}" + (f" · {record.issues}" if record.issues else "")
