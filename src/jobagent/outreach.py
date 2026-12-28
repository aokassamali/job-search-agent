"""Job/person links, append-only actions and separate contact feedback."""
from collections import defaultdict
from datetime import UTC, datetime, timedelta
import json
import os
import sqlite3
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("America/Los_Angeles")
FEEDBACK = ("correct person", "wrong person", "too senior", "wrong department", "incorrect employer",
            "outdated profile", "incorrect alumni", "good suggestion", "poor suggestion",
            "inaccurate information", "dismiss")
REMOVE = {"wrong person", "too senior", "wrong department", "incorrect employer", "outdated profile",
          "incorrect alumni", "inaccurate information", "dismiss"}
CONVERSATION = {"replied", "positive reply", "conversation scheduled", "referred"}
REPLIED = CONVERSATION | {"declined"}
ACTIONS = ("reviewed", "contacted", "snooze", "follow-up sent", "dismiss reminder", "replied",
           "positive reply", "conversation scheduled", "referred", "declined", "closed")
CHANNELS = ("unspecified", "LinkedIn", "email", "X", "other")


def upgrade(db):
    # Called inside initialize_db's single transaction. No executescript implicit commit.
    db.execute("""CREATE TABLE IF NOT EXISTS contact_coverage (
        job_id INTEGER PRIMARY KEY REFERENCES jobs(id), first_suggested INTEGER NOT NULL
    ) STRICT""")
    db.execute("""CREATE TABLE IF NOT EXISTS contact_people (
        id INTEGER PRIMARY KEY, profile TEXT NOT NULL UNIQUE
    ) STRICT""")
    db.execute("""CREATE TABLE IF NOT EXISTS contact_openings (
        id INTEGER PRIMARY KEY AUTOINCREMENT, person INTEGER NOT NULL REFERENCES contact_people(id),
        job_id INTEGER NOT NULL REFERENCES jobs(id), category TEXT NOT NULL, shared TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'suggested', suggested INTEGER NOT NULL,
        channel TEXT NOT NULL DEFAULT 'unspecified', due INTEGER, version INTEGER NOT NULL DEFAULT 0,
        UNIQUE(person,job_id)
    ) STRICT""")
    db.execute("CREATE INDEX IF NOT EXISTS contact_jobs ON contact_openings(job_id)")
    db.execute("""CREATE TABLE IF NOT EXISTS contact_events (
        id INTEGER PRIMARY KEY, link INTEGER NOT NULL REFERENCES contact_openings(id) ON DELETE CASCADE,
        action TEXT NOT NULL, stamp INTEGER NOT NULL, receipt TEXT UNIQUE
    ) STRICT""")
    db.execute("CREATE INDEX IF NOT EXISTS contact_actions ON contact_events(link,action)")
    db.execute("""CREATE TABLE IF NOT EXISTS contact_feedback (
        id INTEGER PRIMARY KEY, link INTEGER NOT NULL REFERENCES contact_openings(id) ON DELETE CASCADE,
        value TEXT NOT NULL, stamp INTEGER NOT NULL, receipt TEXT UNIQUE
    ) STRICT""")
    db.execute("""CREATE TABLE IF NOT EXISTS application_events (
        id INTEGER PRIMARY KEY, ref TEXT NOT NULL, state TEXT NOT NULL, stamp INTEGER NOT NULL,
        receipt TEXT UNIQUE
    ) STRICT""")
    db.execute("CREATE INDEX IF NOT EXISTS application_history ON application_events(ref,id)")
    db.execute("""INSERT OR IGNORE INTO contact_coverage
                SELECT job_id,min(suggested) FROM contact_openings GROUP BY job_id""")
    for job, profile, stamp, contacted in db.execute(
            "SELECT job_id,profile,checked_at,contacted_at FROM contact_cache WHERE profile IS NOT NULL"):
        link = link_for(db, job, profile) or suggest(db, job, profile, "legacy", [], stamp)
        if contacted is not None and link["state"] == "suggested":
            # No retroactive reminders for older actions.
            db.execute("UPDATE contact_openings SET state='contacted',version=1 WHERE id=?", (link["id"],))
            db.execute("INSERT INTO contact_events(link,action,stamp) VALUES (?,'contacted',?)",
                       (link["id"], contacted))


def link_for(db, job, profile):
    cursor = db.execute("""SELECT o.* FROM contact_openings o JOIN contact_people p ON p.id=o.person
                           WHERE o.job_id=? AND p.profile=?""", (job, profile))
    row = cursor.fetchone()
    return dict(zip((x[0] for x in cursor.description), row)) if row else None


def suggest(db, job, profile, category, shared, stamp):
    db.execute("INSERT OR IGNORE INTO contact_coverage VALUES (?,?)", (job, stamp))
    db.execute("INSERT OR IGNORE INTO contact_people(profile) VALUES (?)", (profile,))
    buckets = sorted({s if s in ("Bain & Company", "UC Berkeley") else "other employer" for s in shared})
    db.execute("""INSERT INTO contact_openings(person,job_id,category,shared,suggested)
        SELECT id,?,?,?,? FROM contact_people WHERE profile=?
        ON CONFLICT(person,job_id) DO UPDATE SET category=excluded.category,shared=excluded.shared,
        suggested=excluded.suggested WHERE state IN ('suggested','reviewed') AND category!='owner'""",
               (job, category, json.dumps(buckets), stamp, profile))
    return link_for(db, job, profile)


def contacted_elsewhere(db, job, profile):
    return db.execute("""
        SELECT 1 FROM contact_openings o JOIN contact_people p ON p.id=o.person
        JOIN contact_events e ON e.link=o.id
        WHERE o.job_id!=?1 AND p.profile=?2 AND e.action='contacted'
          AND (e.receipt IS NULL OR e.receipt NOT IN (SELECT receipt FROM tracking_undos))
        UNION ALL SELECT 1 FROM contact_cache WHERE job_id!=?1 AND profile=?2 AND contacted_at IS NOT NULL
        LIMIT 1""", (job, profile)).fetchone() is not None


def excluded(db, job, *, poster=False):
    return {r[0] for r in db.execute("""SELECT p.profile FROM contact_people p
        JOIN contact_openings o ON p.id=o.person WHERE (?2=0 OR o.job_id=?1) AND (
        (o.job_id=?1 AND o.state='dismissed') OR EXISTS
        (SELECT 1 FROM contact_events WHERE link=o.id AND action IN ('contacted','declined','closed')
                    AND (receipt IS NULL OR receipt NOT IN (SELECT receipt FROM tracking_undos)))
        OR EXISTS (SELECT 1 FROM contact_feedback WHERE link=o.id
                   AND value IN ('wrong person','incorrect employer','outdated profile','dismiss')))""", (job, poster))}


def blocked(db, row):
    return row["profile"] in excluded(db, row["job_id"], poster=row["category"] == "job poster")


def after_business_days(now, days, zone=ZONE):
    local = now.astimezone(zone)
    while days:
        local += timedelta(days=1)
        if local.weekday() < 5:
            days -= 1
    return int(local.replace(hour=9, minute=0, second=0, microsecond=0).timestamp())


def delay():
    try:
        return max(0, min(60, int(os.getenv("JOBAGENT_FOLLOWUP_DAYS", "5"))))
    except ValueError:
        return 5


def transition(db, link, action, now, *, channel="unspecified", receipt=None, zone=ZONE):
    """Caller holds BEGIN IMMEDIATE. Versions guard stale panels and duplicate requests."""
    if channel not in CHANNELS or action not in ACTIONS + FEEDBACK:
        raise ValueError("Unknown outreach action.")
    ident, stamp = link["id"], int(now.timestamp())
    if receipt and db.execute("""SELECT 1 FROM contact_events WHERE receipt=?
                             UNION SELECT 1 FROM contact_feedback WHERE receipt=?""", (receipt, receipt)).fetchone():
        return False
    if action == "contacted" and terminal(db, link["job_id"]):
        return False
    state, due = link["state"], link["due"]
    if action in FEEDBACK:
        if state == "dismissed":
            return False
        if action in REMOVE and state in ("suggested", "reviewed"):
            state, due = "dismissed", None
        elif action in REMOVE:
            due = None
    elif action in ("reviewed", "contacted"):
        if state not in ("suggested", "reviewed") or state == action:
            return False
        state = action
        if state == "contacted" and delay():
            due = after_business_days(now, delay(), zone)
    elif action in ("snooze", "dismiss reminder", "follow-up sent"):
        if state != "contacted" or (not due and action != "follow-up sent"):
            return False
        due = after_business_days(now, 2, zone) if action == "snooze" else None
        if action == "follow-up sent":
            state = action
    else:
        if state in ("closed", "dismissed", "suggested", "reviewed", "declined") or action == state:
            return False
        state, due = action, None
    changed = db.execute("""UPDATE contact_openings SET state=?, due=?, version=version+1,
        channel=CASE WHEN ?='contacted' THEN ? ELSE channel END WHERE id=? AND version=?""",
                         (state, due, action, channel, ident, link["version"])).rowcount
    if not changed:
        return False
    if action in CONVERSATION:
        # News about this opening also cancels reminders for other people on it.
        db.execute("""UPDATE contact_openings SET due=NULL,version=version+1
                      WHERE job_id=? AND due IS NOT NULL""", (link["job_id"],))
    if action in FEEDBACK:
        db.execute("INSERT INTO contact_feedback(link,value,stamp,receipt) VALUES(?,?,?,?)",
                   (ident, action, stamp, receipt))
    else:
        db.execute("INSERT INTO contact_events(link,action,stamp,receipt) VALUES(?,?,?,?)",
                   (ident, action, stamp, receipt))
    if action in REMOVE:
        # Promote another already verified option without another paid-risk search.
        saved = db.execute("SELECT result FROM contact_cache WHERE job_id=?", (link["job_id"],)).fetchone()
        if saved:
            data = json.loads(saved[0])
            blocked = excluded(db, link["job_id"])
            remaining = [p for p in [data, *data.get("alternatives", [])]
                         if p.get("profile") and p["profile"] not in blocked]
            if remaining:
                kept = dict(remaining[0], alternatives=remaining[1:])
                db.execute("UPDATE contact_cache SET profile=?,result=? WHERE job_id=?",
                           (kept["profile"], json.dumps(kept), link["job_id"]))
                db.execute("""UPDATE contact_openings SET slot=0 WHERE job_id=? AND
                              person=(SELECT id FROM contact_people WHERE profile=?)""",
                           (link["job_id"], kept["profile"]))
            else:
                db.execute("UPDATE contact_cache SET retry_after=0 WHERE job_id=?", (link["job_id"],))
    return True


def record(path, job_id, profile, action, receipt=None, channel="unspecified", zone=ZONE):
    from jobagent.db import connect_db, stage_lock

    with stage_lock(path, "contacts"), connect_db(path) as db:
        db.execute("BEGIN IMMEDIATE")
        link = link_for(db, job_id, profile)
        if not link or link["state"] not in ("suggested", "reviewed"):
            return False
        if profile in excluded(db, job_id, poster=link["category"] == "job poster"):
            return False
        current = db.execute("""SELECT result FROM contact_cache JOIN picks USING(job_id)
                                WHERE job_id=? AND delivered_at IS NOT NULL""", (job_id,)).fetchone()
        if not current:
            return False
        data = json.loads(current[0])
        if profile not in {p.get("profile") for p in [data, *data.get("alternatives", [])]}:
            return False
        return transition(db, link, action, datetime.now(UTC), receipt=receipt, channel=channel, zone=zone)


STAGES = ("interested", "applied", "replied", "recruiter screen", "interview", "offer", "rejected",
          "withdrawn", "accepted")
TERMINAL = {"rejected", "withdrawn", "accepted"}
TALKING = {"replied", "recruiter screen", "interview", "offer"}


def terminal(db, job):
    from jobagent import followups

    row = followups.stage(db, str(job))
    return bool(row and row[1] in TERMINAL)


def histories(db, job=None):
    events = defaultdict(list)
    for link, action, stamp in db.execute("""
        SELECT e.link,e.action,e.stamp FROM contact_events e JOIN contact_openings o ON o.id=e.link
        WHERE (? IS NULL OR o.job_id=?)
        AND (e.receipt IS NULL OR e.receipt NOT IN (SELECT receipt FROM tracking_undos))
        ORDER BY e.id""", (job, job)):
        events[link].append(dict(action=action, stamp=stamp))
    return events


def reminders(db, now, *, include_future=False, zone=ZONE, void_after_days=14):
    from jobagent import followups

    return followups.inbox(db, now, zone, void_after_days, include_future=include_future)


def inbox(path, now=None, *, zone=ZONE, void_after_days=14):
    from jobagent.db import connect_db

    with connect_db(path, read_only=True) as db:
        db.execute("BEGIN")
        return reminders(db, now or datetime.now(UTC), zone=zone, void_after_days=void_after_days)


def update(path, ident, version, action, receipt, *, now=None, channel="unspecified", zone=ZONE, reminder=False,
           void_after_days=14):
    from jobagent.db import connect_db, stage_lock

    now = now or datetime.now(UTC)
    with stage_lock(path, "contacts"), connect_db(path) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT o.*,p.profile FROM contact_openings o
                          JOIN contact_people p ON p.id=o.person WHERE o.id=?""", (ident,)).fetchone()
        if not row or row["version"] != version:
            return False
        if (reminder or action == "snooze") and ident not in {r["id"] for r in reminders(db, now, zone=zone, void_after_days=void_after_days)}:
            return False
        if action == "contacted" and blocked(db, row):
            return False
        return transition(db, row, action, now, channel=channel, receipt=receipt, zone=zone)


def application(path, ref, version, state, receipt, now):
    """Use existing applied facts. Additional outcomes never label job suitability."""
    from jobagent import applications, followups
    from jobagent.db import connect_db

    if state not in STAGES or not isinstance(ref, str):
        raise ValueError("Unknown application action.")
    with connect_db(path) as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM application_events WHERE receipt=?", (receipt,)).fetchone():
            return False
        current = followups.stage(db, ref)
        if version not in (current[0] if current else 0, followups.revision(db, ref)):
            return False
        stage = followups.current_stage(followups.history(db, ref))
        if stage and stage["state"] == state and not followups.can_repeat(stage, now, ZONE):
            return False
        if stage and stage["state"] == "accepted" and state == "replied":
            return False
        if ref.isdecimal() and len(ref) < 19:
            from jobagent.release import RELEASED
            known = db.execute(f"""SELECT 1 FROM picks WHERE job_id=? AND delivered_at IS NOT NULL
                UNION SELECT 1 FROM stretch_picks WHERE job_id=? AND delivered_at IS NOT NULL
                UNION SELECT 1 FROM {RELEASED} WHERE job_id=?
                UNION SELECT 1 FROM feedback WHERE job_id=? AND action='applied'""", (ref, ref, int(ref), ref)).fetchone()
            applied = db.execute("SELECT 1 FROM feedback WHERE job_id=? AND action='applied'", (ref,)).fetchone()
            if not known:
                raise ValueError("Choose an existing recommendation or application.")
            if state == "applied" and not applied:
                applications._apply(db, int(ref), now.astimezone(UTC).isoformat())
        else:
            applied = db.execute("SELECT 1 FROM application_links WHERE link_key=? AND job_id IS NULL",
                                 (ref,)).fetchone()
            if not applied:
                raise ValueError("Refresh the application list.")
        if applied and state in ("interested", "applied"):
            return False
        if not applied and state not in ("interested", "applied"):
            raise ValueError("Record your application first.")
        followups.set_stage(db, ref, state, receipt, now, ZONE)
        return True
