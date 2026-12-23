"""Authenticated personal board. No discovery, scoring, messages or label collection."""
from collections import defaultdict
from datetime import UTC, datetime
import json
import re
import sqlite3
from urllib.parse import urlsplit

from jobagent import applications, outreach
from jobagent.db import SCORE_REVISION, connect_db
from jobagent.outreach_metrics import summary
from jobagent.pipeline import contacts, drafts
from jobagent.pipeline.contact_rank import Contact, opening_key
from jobagent.pipeline.freshness import row_age
from jobagent.pipeline.professional import profile


_JOBS = """
    WITH submitted AS (
        SELECT job_id,min(created_at) stamp FROM feedback WHERE action='applied' GROUP BY job_id
    ), tracked AS (
        SELECT job_id FROM picks WHERE delivered_at IS NOT NULL
        UNION SELECT job_id FROM stretch_picks WHERE delivered_at IS NOT NULL
        UNION SELECT job_id FROM submitted
        UNION SELECT job_id FROM contact_openings
    )
    SELECT j.id,j.company,j.title,j.url,j.source,j.expires_at,j.posted_at,j.first_seen_at,
           p.score_revision,p.pick_date,sp.pick_date stretch,
           coalesce(p.track,s.track,'unknown') family,s.work_alignment work,s.fit,
           sub.stamp submitted,a.status,a.retry_after,
           EXISTS(SELECT 1 FROM application_links WHERE job_id=j.id) pasted,
           EXISTS(SELECT 1 FROM feedback WHERE job_id=j.id AND action='skip') skipped
    FROM tracked t JOIN jobs j ON j.id=t.job_id
    LEFT JOIN picks p ON p.job_id=j.id AND p.delivered_at IS NOT NULL
    LEFT JOIN stretch_picks sp ON sp.job_id=j.id AND sp.delivered_at IS NOT NULL
    LEFT JOIN submitted sub ON sub.job_id=j.id
    LEFT JOIN job_availability a ON a.job_id=j.id AND a.url=j.url
    -- A job logged after its practice draw must stay blind, including in aggregate rates.
    LEFT JOIN job_scores s ON NOT EXISTS (
        SELECT 1 FROM blind_reviews b WHERE b.job_id=j.id AND b.rated_at IS NULL
    ) AND s.rowid=(SELECT x.rowid FROM job_scores x WHERE x.job_id=j.id
           AND (p.score_revision IS NULL OR x.score_revision=p.score_revision)
           ORDER BY julianday(x.scored_at) DESC,x.rowid DESC LIMIT 1)
"""
_AGE = ("0–24h", "24–72h", "3–7 days", "over 7 days", "unknown")


def _job(row, history, now, zone):
    ref = str(row["id"]) if "id" in row else row["link_key"]
    url = applications.public_link(row["url"]) or ""
    stamp = datetime.fromisoformat(row["submitted"]).astimezone(zone) if row.get("submitted") else None
    shown = row.get("pick_date") or row.get("stretch")
    tier = "main" if row.get("pick_date") else "stretch" if shown else "external"
    version = history[-1]["id"] if history else 0
    state = history[-1]["state"] if history else "recommended"
    if stamp:
        if not any(e["state"] == "applied" for e in history):
            history.insert(0, dict(state="applied", stamp=int(stamp.timestamp())))
        if state in ("recommended", "interested"):
            state = "applied"
    closed = row.get("status") == "closed" or bool(row.get("expires_at") and row["expires_at"] <= now.timestamp())
    timing, age, eligible, method = "unknown", "unknown", False, ""
    if "id" in row:
        if stamp:
            elapsed = row_age(row, stamp, zone)
            timing, eligible = _AGE[elapsed.tier], elapsed.outreach
        if shown:
            # Group by the local pick date, including legacy deliveries with no time of day.
            if row_age(row, now, zone).tier != 4:
                posted = datetime.fromtimestamp(row_age(row, now, zone).stamp, zone).date()
                days = (datetime.fromisoformat(shown).date() - posted).days
                age = "unknown" if days < 0 else "same day" if not days else "1–3d" if days <= 3 else "4–7d" if days <= 7 else "8+d"
        if (not closed and not row.get("skipped") and state not in outreach.TERMINAL
                and row_age(row, now, zone).outreach):
            if row.get("pick_date") and row["score_revision"] == SCORE_REVISION:
                method = "pick"
            elif row["pasted"] and stamp:
                method = "manual"
    return dict(ref=ref, version=version, title=row.get("title") or "Saved link",
                company=row.get("company") or urlsplit(url).hostname or "External", url=url,
                source=row.get("source", "external"), family=row.get("family", "unknown"), tier=tier,
                pasted=bool(row.get("pasted", True)), work=row.get("work"), fit=row.get("fit"),
                state=state, history=history, applied=str(stamp.date()) if stamp else None, shown=shown,
                timing=timing, age=age, eligibleAtApplication=eligible, method=method, closed=closed,
                active=bool(row.get("status") == "active" and row.get("retry_after", 0) > now.timestamp()),
                posted=row.get("posted_at"))


def _links(db, jobs, now):
    due = {r["id"] for r in outreach.reminders(db, now)}
    pending = {r["id"] for r in outreach.reminders(db, now, include_future=True)}
    histories, feedback = defaultdict(list), defaultdict(list)
    for link, action, stamp in db.execute("SELECT link,action,stamp FROM contact_events ORDER BY id"):
        histories[link].append(dict(action=action, stamp=stamp))
    for link, value in db.execute("SELECT link,value FROM contact_feedback ORDER BY id"):
        feedback[link].append(value)
    cached, slots = {}, {}
    for row in db.execute("""SELECT c.job_id,c.result,j.url,j.company,j.title,j.raw_text,j.posted_at
                            FROM contact_cache c JOIN jobs j ON c.job_id=j.id WHERE c.retry_after>?""",
                          (now.timestamp(),)):
        job = row["job_id"]
        key = opening_key(row)
        for i, lead in enumerate(Contact(**json.loads(row["result"])).choices()):
            if lead.opening_key != key:
                continue
            cached[job, lead.profile] = lead
            slots[job, lead.profile] = i
    result = []
    rows = db.execute("""SELECT o.*,p.profile FROM contact_openings o JOIN contact_people p
                       ON p.id=o.person ORDER BY o.id DESC""")
    for row in rows:
        item = dict(row)
        ident, job = row["id"], row["job_id"]
        record = jobs[str(job)]
        lead = cached.get((job, row["profile"]))
        available = bool(lead and record["method"] and record["active"]
                         and row["state"] in ("suggested", "reviewed")
                         and row["profile"] not in outreach.excluded(db, job))
        if row["state"] == "dismissed":
            lead = None
        item.update(history=histories[ident], feedback=feedback[ident], dueNow=ident in due,
                    due=row["due"] if ident in pending else None, available=available,
                    profile=profile({"url": row["profile"]}), shared=json.loads(row["shared"]))
        if lead:
            item["slot"] = slots[job, lead.profile]
            item.update(name=lead.name, role=lead.role, email=lead.email if available else "", note=lead.note,
                        angle=lead.angle, evidence=lead.evidence, breakdown=lead.breakdown, shared=lead.shared)
        result.append(item)
    return sorted(result, key=lambda p: (not p["dueNow"], p.get("slot", 2)))


def snapshot(path, now, zone):
    with connect_db(path, read_only=True) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        events = defaultdict(list)
        for row in db.execute("SELECT id,ref,state,stamp FROM application_events ORDER BY id"):
            events[row["ref"]].append(dict(row))
        jobs = {}
        for row in db.execute(_JOBS):
            ref = str(row["id"])
            jobs[ref] = _job(dict(row), events[ref], now, zone)
        for row in db.execute("""SELECT link_key,url,applied_at submitted FROM application_links WHERE job_id IS NULL"""):
            ref = row["link_key"]
            jobs[ref] = _job(dict(row), events[ref], now, zone)
        links = _links(db, jobs, now)
        for job, in db.execute("SELECT job_id FROM contact_coverage"):
            if str(job) in jobs:
                jobs[str(job)]["suggested"] = True
    ordered = sorted(jobs.values(), key=lambda j: j["applied"] or j["shown"] or "", reverse=True)
    return dict(jobs=ordered, contacts=links, stats=summary(ordered, links, now, zone),
                stages=outreach.STAGES, actions=outreach.ACTIONS, feedback=outreach.FEEDBACK,
                channels=outreach.CHANNELS, zone=str(zone), today=str(now.astimezone(zone).date()))


def _number(data, name):
    n = data.get(name)
    if type(n) is not int or n < 0 or n >= 2**63:
        raise ValueError("Invalid update. Refresh and try again.")
    return n


def respond(path, zone, data, *, now=None):
    now = now or datetime.now(UTC)
    if not isinstance(data, dict) or not isinstance(data.get("action"), str):
        raise ValueError("Invalid request.")
    action, notice = data["action"], ""
    ref = data.get("ref")
    if action == "log":
        if not isinstance(data.get("urls"), str):
            raise ValueError("Paste public job links.")
        notice = applications.log_links(path, data["urls"]).summary()
    elif action in ("outreach", "stage"):
        receipt = data.get("receipt")
        if not isinstance(receipt, str) or not re.fullmatch("[a-zA-Z0-9_-]{8,80}", receipt):
            raise ValueError("Missing action identifier.")
        value, version = data.get("value"), _number(data, "version")
        if action == "stage":
            saved = outreach.application(path, ref, version, value, receipt, now)
        else:
            saved = outreach.update(path, _number(data, "id"), version, value, receipt, now=now, zone=zone,
                                    channel=data.get("channel", "unspecified"))
        notice = "Saved." if saved else "Already recorded or changed elsewhere. Review the refreshed entry."
    elif action in ("research", "draft"):
        if not isinstance(ref, str) or not ref.isdecimal():
            raise ValueError("No linked opening.")
        current = snapshot(path, now, zone)
        job = next((j for j in current["jobs"] if j["ref"] == ref and j["method"]), None)
        if not job:
            raise ValueError("No recent, eligible opening. Check its date and status.")
        manual = job["method"] == "manual"
        key = int(ref)
        if action == "research":
            result = contacts.manual(path, key, zone) if manual else contacts.research(path, [key], zone)[0]
            notice = " · ".join(filter(None, ("Research complete" if result.profile else result.note, result.issues)))
        else:
            ident = _number(data, "id")
            lead = next((p for p in current["contacts"] if p["id"] == ident and str(p["job_id"]) == ref), None)
            if not lead:
                raise ValueError("Contact not available.")
            return drafts.prepare(path, key, lead["profile"], zone, manual=manual, now=now)
    elif action != "list":
        raise ValueError("Unknown board request.")
    return dict(snapshot(path, now, zone), notice=notice)
