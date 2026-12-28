"""Person-level validation takes precedence over the configurable ordering heuristic."""
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
import os
import re

from jobagent.pipeline.contact_fields import email as valid_email, handles
from jobagent.pipeline.professional import (BAIN, BERKELEY, affiliation_key, affiliation_names, areas,
                                            company, contains, opening, position, profile, rows, text, topics)
from jobagent.pipeline.recruiters import recruiter_evidence
from jobagent.providers.contacts import EMAIL, PROFILE, SEARCH

WEIGHTS = {"team": 30, "function": 20, "hiring": 15, "shared": 15, "evidence": 10, "question": 10}
LEAD = re.compile(r"\b(manager|director|leader)\b", re.I)
SENIOR = re.compile(r"\b(general manager|gm|[es]?vp|vice[ -]president|head|managing director|chief)\b", re.I)
PEER = re.compile(r"\b(senior|sr|lead|staff|principal)\b", re.I)
JUNIOR = re.compile(r"\b(junior|jr|entry[ -]level|associate|analyst|coordinator|specialist|intern|trainee)\b", re.I)
RECRUIT = re.compile(r"\b(recruit\w*|talent acquisition|talent partner)\b", re.I)
AGENCY_RECRUITER = re.compile(r"\b(?:recruiter|recruit(?:ment|ing) consultant)\b", re.I)
AGENCY_QUESTION = "Ask who the employer is and what they need first."
ABROAD = "May be based outside the US."
EXEC = re.compile(r"\b(founder|cofounder|ceo|chief executive|(?<!vice )(?<!vice-)president|owner)\b", re.I)
PERSONAL_MAIL = {"gmail", "icloud", "proton", "protonmail", "hotmail", "outlook",
                 "aol", "live", "yahoo", "mail", "fastmail", "gmx"}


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
    category: str = ""
    employer: str = ""
    shared: list = field(default_factory=list)
    evidence: list = field(default_factory=list)
    breakdown: dict = field(default_factory=dict)
    alternatives: list = field(default_factory=list)
    opening_key: str = ""
    x: str = ""

    def choices(self):
        return [replace(self, alternatives=[]), *(Contact(**x) for x in self.alternatives)] if self.profile else []


def opening_key(row):
    data = dict(row)
    fields = [str(data.get(k) or "") for k in ("url", "company", "title", "raw_text", "posted_at")]
    # Older direct-employer recommendations do not establish agency coverage.
    if recruiter_evidence(data.get("company") or "", data.get("raw_text") or "") is not None:
        fields.append("agency")
    return sha256("\0".join(fields).encode()).hexdigest()


def work_email(output, url, employer):
    records = rows(output)
    if len(records) > 1:
        records = [item for item in records if profile(item) == url]
    if len(records) != 1:
        return ""
    item = records[0]
    if any(k in item for k in ("url", "linkedin", "linkedinUrl", "linkedin_url", "profileUrl",
                                "profile_url", "linkedinProfileUrl")) and profile(item) != url:
        return ""
    work = text(item, "workEmail", "work_email")
    addr = work or text(item, "email")
    kind = text(item, "emailType", "email_type").lower()
    flags = [item[k] for k in ("verified", "emailVerified", "email_verified") if k in item]
    status = text(item, "emailStatus", "email_status", "status").lower()
    if any(x is not True for x in flags) or status not in ("", "verified") or not (flags or status):
        return ""
    org = text(item, "company", "companyName", "currentCompany")
    if kind in ("personal", "private") or (org and company(org) != company(employer)):
        return ""
    match = re.fullmatch(r"[a-z0-9][a-z0-9.+_-]{0,63}@([a-z0-9.-]+\.[a-z]{2,12})", addr.lower())
    if not match or not valid_email(addr):
        return ""
    domain = match[1]
    labels = domain.split(".")
    if PERSONAL_MAIL.intersection(labels[:-1]):
        return ""
    if ((work or kind in ("professional", "work", "business")) and len(labels) == 2
            and company(labels[0]) == company(employer)):
        return addr
    # Monid can attest a shorter domain explicitly for its generic email field.
    details = item.get("employer")
    if work or not flags or not isinstance(details, dict):
        return ""
    host = details.get("domain")
    if (isinstance(host, str) and host.isascii() and host.lower() == domain
            and company(text(details, "name")) == company(employer)):
        return addr
    return ""


def points(**fractions):
    result = {}
    for key, value in fractions.items():
        raw = os.getenv("JOBAGENT_RANK_" + key.upper(), "")
        weight = int(raw) if re.fullmatch(r"\d{1,2}", raw) else WEIGHTS[key]
        result[key] = round(value * weight)
    return result


def question(context):
    if context["agency"]:
        return AGENCY_QUESTION
    topic = next(iter(context["topics"]), context["discipline"]) or "the role"
    return f"Ask which {topic} problem the new hire would tackle first."


def evaluate(url, positions, context, affiliations, stamp, opening_url):
    """Never combine a name, employer and job from different incomplete records."""
    family = context["discipline"]
    names = {p.name.casefold() for p in positions if p.name}
    if len(names) > 1:
        return None, "conflicting identities"
    for p in positions:
        if p.reason:
            return None, p.reason
        if p.employer and company(p.employer) != company(context["company"]):
            return None, "employer mismatch"
    complete = [p for p in positions if " " in p.name and p.employer and p.role]
    if not complete:
        return None, "missing current employment evidence"
    best = max(complete, key=lambda x: (x.explicit, bool(x.team), len(x.role)))
    role, name = best.role, best.name
    manager = name.casefold() == context["manager"].casefold()
    countries = {p.country for p in positions}
    if "abroad" in countries and "us" not in countries and not manager:
        return None, "based outside the US"
    recruiter = bool(RECRUIT.search(role))
    title = context["title"]
    junior = JUNIOR.search(title) and not (PEER.search(title) or LEAD.search(title) or SENIOR.search(title))
    senior = any(SENIOR.search(p.role) or (junior and contains(p.role, "director")) for p in complete)
    if any(bool(RECRUIT.search(p.role)) != recruiter for p in complete) or (manager and recruiter):
        return None, "conflicting current roles"
    if EXEC.search(role) and not context["small"] and not manager:
        return None, "executive without opening evidence"
    focus = context["focus"]
    detail = " ".join(f"{p.role} {p.team}" for p in complete)
    precise = contains(detail, focus) or bool(focus == "experimentation" and focus in topics(detail))
    relevant = bool(family and family in areas(detail))
    if context["agency"] and (not relevant or not AGENCY_RECRUITER.search(role)):
        return None, "no specialist recruiter at the agency"
    specified = context["team"] or context["product"]
    if any(areas(p.role) and family not in areas(p.role) and not contains(p.team, family)
           and not (recruiter and precise) for p in complete):
        return None, "irrelevant function"
    if specified and any((p.team or topics(p.role)) and not contains(p.role+" "+p.team, focus)
                         and focus not in topics(p.role+" "+p.team) for p in complete):
        return None, "different team"
    if manager:
        category, hiring = "confirmed hiring manager", 1
    elif recruiter:
        specialist = relevant or precise or name.casefold() == context["recruiter"].casefold()
        category = "specialist recruiter" if specialist else "general recruiter"
        hiring = .8 if specialist else .35
    elif not relevant:
        return None, "irrelevant function"
    elif specified and not precise:
        return None, "insufficient team evidence"
    elif senior:
        category, hiring = "senior leader", .8
    elif LEAD.search(role) or (specified and contains(role, "lead")):
        category, hiring = "likely direct manager", .8
    elif precise or PEER.search(role):
        category, hiring = "relevant team member", .25
    else:
        return None, "insufficient team evidence"

    def evidence(kind, link, excerpt):
        return dict(kind=kind, url=link, at=stamp, excerpt=excerpt)

    evidence_rows = [evidence("current role", url, " · ".join(filter(None, (p.role, p.employer, p.team))))
                     for p in complete]
    for p in complete:
        if p.publication:
            evidence_rows.append(evidence("byline", *p.publication))
            break
    if context["title"]:
        evidence_rows.append(evidence("opening", opening_url, context["title"]))
    if manager:
        evidence_rows.append(evidence("opening", opening_url, "Hiring manager: " + context["manager"]))
    matches = {}
    for p in complete:
        for key, quote in p.excerpts:
            if label := affiliations.get(affiliation_key(key)):
                matches.setdefault(label, quote)
    shared = sorted(matches, key=lambda s: (s not in (BERKELEY, BAIN), s))
    for x in shared:
        evidence_rows.append(dict(evidence("degree" if x == BERKELEY else "past employer", url, matches[x]),
                                  institution=x))
    score = points(team=1 if precise or manager else .4 if relevant else 0,
                   function=1 if relevant else .45 if precise else 0,
                   hiring=hiring, shared=1 if {BERKELEY, BAIN}.intersection(shared) else .7 if shared else 0,
                   evidence=1 if len({p.source for p in complete}) > 1 else .8 if best.explicit else .55,
                   question=1 if precise else .6 if relevant else .25)
    why = ("Named in the opening" if manager else f"Profile overlaps {focus}" if precise else
           f"Current {family} role" if relevant else "Recruiting contact at the employer")
    note = f"{category.capitalize()} · {why}" + ("" if manager else " · hiring responsibility unconfirmed")
    if not specified and category == "relevant team member":
        note += " · Team unconfirmed."
    angle = question(context)
    return Contact(note, url, name, role, angle=angle, category=category, employer=context["company"],
                   sources=" + ".join(dict.fromkeys(p.source for p in complete)),
                   shared=shared, evidence=evidence_rows, breakdown=score), ""


def _poster_contact(directory, row, ctx, poster):
    url = poster["profile"]
    note = "Posted this job on LinkedIn."
    output = directory.read(EMAIL, url=url)
    records = rows(output)
    accounts = {handle for item in records for handle in handles(item, url)}
    if any(position(item, "Monid email").country == "abroad" for item in records
           if profile(item) == url or (len(records) == 1 and not profile(item))):
        note += " " + ABROAD
    return Contact(note, url, poster["name"], poster["role"], category="job poster",
                   sources="LinkedIn", employer=ctx["company"], angle=question(ctx),
                   email=work_email(output, url, ctx["company"]), opening_key=opening_key(row),
                   x=next(iter(accounts)) if len(accounts) == 1 else "")


def research(directory, row, blocked, *, poster=None):
    ctx = opening(row)
    if poster:
        return _poster_contact(directory, row, ctx, poster)
    employer, family = ctx["company"], ctx["discipline"]
    if not company(employer) or not re.fullmatch(r"[\w .,&'’()+-]{2,90}", employer):
        return Contact("Could not identify the employer.")
    if not family:
        return Contact("Could not establish the discipline.")
    # Avoid sending posting prose or owner details. Keep the SFT title filter broad.
    extras = [t for t in ctx["topics"] if t != family and not any(
        t != other and contains(other, t) for other in ctx["topics"])]
    query = " ".join(filter(None, [family, *extras[:2], ctx["place"]]))
    reasons, candidates, accounts = set(), {}, {}
    now = directory.clock()
    stamp = now.isoformat()
    affiliations = affiliation_names(getattr(directory, "affiliations", []))
    for source, result in (("Monid", directory.read(SEARCH, company=employer, topic=family)),
                           ("Exa", directory.read("exa", employer, query))):
        if not result or (isinstance(result, dict) and not rows(result)):
            reasons.add("no search results")
        elif not rows(result):
            reasons.add("unsupported provider schema")
        for person in rows(result):
            url = profile(person)
            if not url:
                reasons.add("unsupported provider schema")
                continue
            if url in blocked or url in candidates:
                reasons.add("duplicate or previously contacted")
            if url not in blocked:
                candidates.setdefault(url, []).append(position(person, source, now.date()))
                accounts.setdefault(url, set()).update(handles(person, url))

    def assess(url):
        return evaluate(url, candidates[url], ctx, affiliations, stamp, dict(row).get("url", ""))

    possible = []
    for url in candidates:
        choice, reason = assess(url)
        if reason == "missing current employment evidence" and not any(x.reason for x in candidates[url]):
            strength = max((family in areas(x.role), bool(x.employer), bool(x.name)) for x in candidates[url])
            if url.startswith("https://www.linkedin.com/in/"):
                possible.append((strength, url))
        # One promising search-only peer can benefit from employment & education verification.
        if (choice and choice.category in ("relevant team member", "likely direct manager", "senior leader")
                and not choice.shared and affiliations and len(candidates[url]) == 1
                and not candidates[url][0].explicit and url.startswith("https://www.linkedin.com/in/")):
            possible.append(((True, True, True), url))
    for _, url in sorted(possible, reverse=True)[:2]:
        found = rows(directory.read(PROFILE, url=url))
        if len(found) == 1:
            person = found[0]
            identified = any(k in person for k in ("url", "profileUrl", "linkedinUrl", "linkedin_url", "linkedin"))
            if not identified or profile(person) == url:
                candidates[url].append(position(person, "Monid profile", now.date()))
                accounts[url].update(handles(person, url))
            else:
                reasons.add("conflicting identities")
                del candidates[url]
    ranked = []
    key = opening_key(row)
    groups = {}
    for url in candidates:
        choice, reason = assess(url)
        if choice:
            warnings = []
            if choice.category == "senior leader":
                warnings.append("May be too senior for this role.")
            if any(p.country == "abroad" for p in candidates[url]):
                warnings.append(ABROAD)
            states = {p.state for p in candidates[url] if p.state}
            if ctx["state"] and len(states) == 1 and ctx["state"] not in states:
                warnings.append(f"Based in {states.pop()}. The job is in {ctx['state']}.")
            groups[url] = {"confirmed hiring manager": -1, "general recruiter": 4}.get(choice.category, len(warnings))
            note = " · ".join([choice.note, *warnings])
            ranked.append(replace(choice, note=note, opening_key=key))
        else:
            reasons.add(reason)
    ranked.sort(key=lambda c: (groups[c.profile], -sum(c.breakdown.values()), c.profile))
    if not ranked:
        reasons.add("no sufficiently supported contact")
        return Contact("No sufficiently supported current contact.", diagnostics=" · ".join(sorted(reasons)))
    primary = ranked[0]
    alternatives = [p for p in ranked[1:] if p.name.casefold() != primary.name.casefold()
                    and p.category != "general recruiter"
                    and (primary.category != p.category or set(p.shared) - set(primary.shared))]
    output = directory.read(EMAIL, url=primary.profile) if primary.profile.startswith("https://www.linkedin.com/in/") else []
    email = work_email(output, primary.profile, employer)
    reasons.add("verified contact found")
    reasons.add("verified professional email found" if email else
                "email found but unverified" if any(text(x, "email", "workEmail", "work_email") for x in rows(output))
                else "email unavailable")
    for item in rows(output):
        accounts[primary.profile].update(handles(item, primary.profile))

    def with_account(lead):
        names = accounts[lead.profile]
        return replace(lead, x=next(iter(names)) if len(names) == 1 else "")

    return replace(with_account(primary), email=email, diagnostics=" · ".join(sorted(reasons)),
                   alternatives=[asdict(with_account(p)) for p in alternatives[:1]])
