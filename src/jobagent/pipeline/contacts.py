"""Receipt, freshness, budget and cache boundaries for professional research."""

from contextlib import nullcontext
from dataclasses import asdict, replace
from datetime import UTC, datetime
import json
import sqlite3

import httpx

from jobagent import contact_cards, outreach
from jobagent.db import SCORE_REVISION, connect_db, stage_lock
from jobagent.pipeline import availability, exclusions
from jobagent.pipeline.freshness import Inventory, row_age
from jobagent.providers.contacts import Directory, LIMITS, configured, limit
from jobagent.pipeline.contact_rank import Contact, opening_key, research as _research, work_email as _work_email
from jobagent.pipeline.professional import resume


def _eligible(db, job_id, now, zone, *, refresh=False, manual=False, excluded=exclusions.EMPTY):
    db.row_factory = sqlite3.Row
    if manual:
        row = db.execute("""
            SELECT j.*,p.track,a.status,a.retry_after,a.poster,a.checked_at AS link_checked FROM jobs j
            LEFT JOIN picks p ON p.job_id=j.id
            LEFT JOIN job_availability a ON a.job_id=j.id AND a.url=j.url
            WHERE j.id=? AND EXISTS(SELECT 1 FROM application_links WHERE job_id=j.id)
              AND EXISTS(SELECT 1 FROM feedback WHERE job_id=j.id AND action='applied')
              AND NOT EXISTS(SELECT 1 FROM latest_decisions WHERE job_id=j.id AND action='skip')
              AND (j.expires_at IS NULL OR j.expires_at>?)
        """, (job_id, now.timestamp())).fetchone()
    else:
        row = db.execute("""
            SELECT j.*,p.track,CASE WHEN c.job_id IS NULL THEN a.status ELSE 'active' END AS status,
                   coalesce(c.expires,a.retry_after) AS retry_after,a.poster,a.checked_at AS link_checked
            FROM picks p JOIN jobs j ON j.id=p.job_id
            LEFT JOIN company_checks c ON c.job_id=j.id AND c.url=j.url AND c.status='confirmed' AND c.expires>?
            JOIN job_availability a ON a.job_id=j.id AND a.url=j.url
            WHERE p.job_id=? AND p.delivered_at IS NOT NULL AND p.score_revision=?
              AND (j.expires_at IS NULL OR j.expires_at>?)
              AND NOT EXISTS (SELECT 1 FROM latest_decisions WHERE job_id=j.id AND action='skip')
        """, (now.timestamp(), job_id, SCORE_REVISION, now.timestamp())).fetchone()
    if not row or row["status"] == "closed" or (manual and not row_age(Inventory(db).dated(row), now, zone).outreach):
        return None
    if excluded.check(row["company"], row["title"], row["raw_text"]).excluded or outreach.terminal(db, row["id"]):
        return None
    if refresh and (row["retry_after"] is None or row["retry_after"] <= now.timestamp()):
        if availability.cached_check(db, row, now) != "active":
            return None
        # Read the evidence saved by this check, including a newly visible poster.
        return _eligible(db, job_id, now, zone, manual=manual, excluded=excluded)
    return row if row["status"] == "active" else None


def _lookup(path, job_id, directory, zone):
    result = _provider_result(path, job_id, directory, zone)
    with connect_db(path, read_only=True) as db:
        return contact_cards.overrides(db, job_id, result)


def _poster(row, now):
    if not row["poster"]:
        return None
    person = json.loads(row["poster"])
    if person.get("found_at", row["link_checked"]) <= now.timestamp() - 7 * 86400:
        return None
    return person


def _search_plan(db, row, now, prior, dismissed):
    contacted = {r[0] for r in db.execute("SELECT profile FROM contact_cache WHERE contacted_at IS NOT NULL")}
    suppressed = contacted | outreach.excluded(db, row["id"])
    if dismissed:
        suppressed.add(dismissed)
    changed = False
    if prior and prior.category != "job poster":
        choices = [p for p in prior.choices() if p.profile not in suppressed]
        if not prior.profile:
            return prior, None, False
        if not choices:
            return Contact("You already reviewed or contacted these people."), None, False
        changed = any(p.opening_key != opening_key(row) for p in choices)
        if not changed:
            return replace(choices[0], alternatives=[asdict(p) for p in choices[1:]]), None, False
    # A correction may prompt a Monid replacement. It never buys another Exa search.
    correction = db.execute("""SELECT 1 FROM contact_feedback f JOIN contact_openings o ON o.id=f.link
        WHERE o.job_id=? AND o.state='dismissed' AND f.stamp>?""",
                            (row["id"], int(now.timestamp()) - 86400)).fetchone()
    blocked = suppressed | {r[0] for r in db.execute("""
        SELECT profile FROM contact_cache WHERE job_id!=? AND (contacted_at IS NOT NULL OR retry_after>?)
    """, (row["id"], now.timestamp()))}
    blocked.update(r[0] for r in db.execute("""SELECT p.profile FROM contact_openings o
        JOIN contact_people p ON o.person=p.id WHERE o.job_id!=? AND o.state='reviewed'
        AND o.suggested>?""", (row["id"], int(now.timestamp()) - 7*86400)))
    for raw, in db.execute("SELECT result FROM contact_cache WHERE job_id!=? AND retry_after>?",
                           (row["id"], now.timestamp())):
        blocked.update(p.profile for p in Contact(**json.loads(raw)).choices())
    return None, blocked, changed or bool(correction)


def _provider_result(path, job_id, directory, zone):
    now = directory.clock()
    excluded = exclusions.load(path)
    with connect_db(path) as db:
        row = _eligible(db, job_id, now, zone, refresh=True, manual=directory.manual, excluded=excluded)
        if row is None:
            return Contact("The opening must be confirmed active. Main picks have no age limit. Pasted jobs must be at most seven days old.")
        saved = db.execute("SELECT * FROM contact_cache WHERE job_id=?", (row["id"],)).fetchone()
        poster = _poster(row, now)
        dismissed = None
        if poster and contact_cards.dismissed_poster(db, job_id, poster["profile"]):
            dismissed, poster = poster["profile"], None
        if poster and poster["profile"] in outreach.excluded(db, job_id, poster=True):
            return Contact("You already reviewed or contacted this person.")
        if saved and saved["contacted_at"] is not None:
            return Contact("You already marked this person as contacted.")
        prior = Contact(**json.loads(saved["result"])) if saved and now.timestamp() < saved["retry_after"] else None
        if poster:
            if (prior and prior.category == "job poster" and prior.opening_key == opening_key(row)
                    and all(getattr(prior, key) == poster[key] for key in ("profile", "name", "role"))):
                return prior
            blocked = set()
        else:
            cached, blocked, directory.replacement = _search_plan(db, row, now, prior, dismissed)
            if cached:
                return cached
    if not poster and not configured():
        return Contact("No contact provider configured in the service.")
    directory.notes.clear()
    try:
        result = _research(directory, row, blocked, poster=poster)
    except (ValueError, AttributeError, TypeError, KeyError, IndexError):
        result = Contact("Could not validate provider data.")
        directory.notes.append("unexpected response")
    if directory.notes:
        result = replace(result, issues=" · ".join(dict.fromkeys(directory.notes)))
    now = directory.clock()
    ttl = 86400 if result.profile else (3600 if result.issues else 21600)
    with connect_db(path) as db:
        db.execute("BEGIN IMMEDIATE")
        checked = _eligible(db, job_id, now, zone, manual=directory.manual)
        if not checked or any(row[k] != checked[k] for k in ("url", "company", "title", "raw_text", "poster")):
            return Contact("This job is no longer eligible for outreach.")
        db.execute("""INSERT INTO contact_cache(job_id,checked_at,retry_after,result,profile) VALUES (?,?,?,?,?)
            ON CONFLICT(job_id) DO UPDATE SET checked_at=excluded.checked_at,retry_after=excluded.retry_after,
                result=excluded.result,profile=excluded.profile WHERE contacted_at IS NULL""",
                   (row["id"], int(now.timestamp()), int(now.timestamp()) + ttl, json.dumps(asdict(result)), result.profile or None))
        contact_cards.remember(db, job_id, result, int(now.timestamp()))
    return result


def research(path, job_ids, zone, *, client=None, clock=lambda: datetime.now(UTC)):
    with (nullcontext(client) if client else httpx.Client(trust_env=False)) as http:
        directory = Directory(path, http, clock)
        directory.affiliations, _ = resume(path, clock().date())
        output = []
        for job_id in job_ids[:3]:
            with stage_lock(path, "contacts"):
                output.append(_lookup(path, job_id, directory, zone))
        return output


def manual(path, job_id, zone, *, client=None, clock=lambda: datetime.now(UTC)):
    """Explicit owner request only. Never spend Exa credits on a pasted URL."""
    with (nullcontext(client) if client else httpx.Client(trust_env=False)) as http:
        directory = Directory(path, http, clock)
        directory.manual = True
        directory.affiliations, _ = resume(path, clock().date())
        with stage_lock(path, "contacts"):
            return _lookup(path, job_id, directory, zone)


def warm(path, now, zone):
    with connect_db(path) as db:
        db.execute("BEGIN IMMEDIATE")
        contact_cards.prune(db, now)
        db.row_factory = sqlite3.Row
        day = now.astimezone(zone).date().isoformat()
        ids = [row["id"] for row in db.execute("""
            SELECT p.job_id AS id FROM picks p
            WHERE p.pick_date=? AND p.delivered_at IS NOT NULL AND p.score_revision=?
              AND (? OR EXISTS(SELECT 1 FROM job_availability a JOIN jobs j ON a.job_id=j.id AND a.url=j.url
                               WHERE a.job_id=p.job_id AND a.poster IS NOT NULL))
            ORDER BY p.rank
        """, (day, SCORE_REVISION, bool(configured())))]
    if ids:
        research(path, ids, zone)


def mark_contacted(path, job_id, profile):
    return outreach.record(path, job_id, profile, "contacted")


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
            sent = db.execute("SELECT 1 FROM contact_openings o JOIN contact_events e ON e.link=o.id "
                              "WHERE o.job_id=? AND e.action='contacted' AND (e.receipt IS NULL OR "
                              "e.receipt NOT IN (SELECT receipt FROM tracking_undos))", (job_id,)).fetchone()
            label = ("contacted" if marked or sent else record.diagnostics or
                     ("profile cached" if record.profile else "no supported profile"))
            yield f"#{job_id} · {label}" + (f" · {record.issues}" if record.issues else "")
