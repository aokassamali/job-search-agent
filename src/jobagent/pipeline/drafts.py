"""Private, deterministic composition. No model, remote service or delivery method."""
from datetime import UTC, datetime
import json
import re

from jobagent import outreach
from jobagent.db import connect_db
from jobagent.pipeline.contact_rank import Contact, opening_key
from jobagent.pipeline.professional import (BAIN, BERKELEY, clean, contains, opening, resume, text, topics)


def _fact(bullets, ctx):
    """Copy a complete supported sentence, preserving qualifiers and project context."""
    for item in bullets:
        sentence = clean(text(item, "text"), 155)
        if not sentence or not clean(text(item, "id"), 64) or not re.fullmatch(
                r"(?:Analyzed|Built|Designed|Developed|Evaluated|Compared|Modeled|Tested|Studied|Researched) [^.]+\.?",
                sentence):
            continue
        if not (set(topics(sentence)) & set(ctx["topics"]) or
                any(contains(sentence, t) for t in ctx["technologies"] if t != "R")):
            continue
        kind = " ".join(text(item, k) for k in ("kind", "section", "provenance", "role")).lower()
        if "independent" in kind or "personal" in kind:
            prefix = "In an independent project, I "
        else:
            prefix = "In a project, I " if "project" in kind else "I "
        return prefix + sentence[0].lower() + sentence[1:].rstrip(".") + ".", text(item, "id")
    return "", ""


def compose(lead, row, applied, approved, bullets):
    ctx = opening(row)
    if (not lead.category or lead.opening_key != opening_key(row) or not lead.evidence or ctx["company"] != lead.employer or not ctx["title"]
            or not any(x["kind"] == "current role" and x["url"] == lead.profile for x in lead.evidence)
            or not any(x["kind"] == "opening" and x["url"] == row["url"] and x["excerpt"] == ctx["title"]
                       for x in lead.evidence)):
        raise ValueError("The evidence has changed. Refresh the contact before drafting.")
    first = lead.name.split()[0][:25]
    title, company = ctx["title"], ctx["company"]
    shared = next((s for s in lead.shared if s in approved and any(
        x["kind"] in ("past employer", "degree") and x.get("institution") == s and x["url"] == lead.profile for x in lead.evidence)), "")
    intro = ""
    if shared:
        if shared == BERKELEY:
            intro = "I noticed we both studied at UC Berkeley. "
        elif shared == BAIN:
            intro = "I noticed we both spent time at Bain & Company. "
        else:
            intro = f"I noticed we both worked at {shared}. "
    topic = next(iter(ctx["topics"]), ctx["discipline"]) or "the work"
    fact, source = _fact(bullets, ctx)
    action = "I applied for" if applied else "I'm considering"
    subject = f"Question about {title}"[:76]
    if "recruiter" in lead.category:
        ask = f"Is there a particular kind of experience in {topic} the hiring team is looking for?"
        reason = "I wanted to ask someone in recruiting what would be most useful to highlight."
    elif "manager" in lead.category:
        ask = f"What would you want a new hire to understand about {topic} in the first month?"
        reason = "I'm trying to understand which decisions this person would help the team make."
    else:
        ask = f"How much of the day-to-day work involves {topic}?"
        reason = "I'd value a practitioner's view of how the team chooses problems to work on."
    connection = f"Hi {first}, {intro}{action} the {title} role at {company}. Would you be open to connecting?"
    if len(connection) > 190:
        connection = f"Hi {first}, I'm interested in the {topic} opening at {company}. Open to connecting?"
    if len(connection) > 190:
        connection = f"Hi {first}, I'd value your perspective on a role I'm exploring. Open to connecting?"
    line = f"{intro}{action} the {title} role at {company}."
    detail = f"{fact} " if fact else ""
    dm = f"Hi {first}, {line} {detail}{reason} {ask} A brief perspective would be really helpful."
    email = (f"Hi {first},\n\n{line}\n\n{detail}{reason} {ask}\n\n"
             "If you have a moment, even a sentence or two by email would help me understand the role. "
             "I'm also happy to work around your schedule for a short conversation.\n\nThanks for your time.")
    return dict(connection=connection, message=dm, email=email, subject=subject, fact=source,
                shared=shared, status="applied" if applied else "pre-application")


def cached(db, job, profile, now):
    row = db.execute("SELECT result,retry_after FROM contact_cache WHERE job_id=?", (job,)).fetchone()
    if row and row[1] > now.timestamp() and profile not in outreach.excluded(db, job):
        return next((p for p in Contact(**json.loads(row[0])).choices() if p.profile == profile), None)
    return None


def prepare(path, message, profile, zone, *, now=None, manual=False):
    from jobagent.pipeline.contacts import _eligible

    now = now or datetime.now(UTC)
    with connect_db(path) as db:
        row = _eligible(db, message, now, zone, refresh=True, manual=manual)
        lead = row is not None and cached(db, row["id"], profile, now)
        if not lead:
            raise ValueError("No current evidence for this opening. Refresh the contact first.")
        applied = db.execute("SELECT 1 FROM feedback WHERE job_id=? AND action='applied'", (row["id"],)).fetchone()
        return compose(lead, row, bool(applied), *resume(path))
