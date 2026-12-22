"""Job/person links, append-only actions and separate contact feedback."""
from datetime import UTC, datetime, timedelta
import json
import os
import sqlite3
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("America/Los_Angeles")
FEEDBACK = ("correct person", "wrong person", "too senior", "wrong department", "incorrect employer",
            "outdated profile", "incorrect alumni", "good suggestion", "poor suggestion",
            "useful draft", "poor draft", "inaccurate information", "dismiss")
REMOVE = {"wrong person", "too senior", "wrong department", "incorrect employer", "outdated profile",
          "incorrect alumni", "inaccurate information", "dismiss"}
REPLIED = {"replied", "positive reply", "conversation scheduled", "referred", "declined"}
ACTIONS = ("reviewed", "contacted", "snooze", "follow-up sent", "dismiss reminder", "replied",
           "positive reply", "conversation scheduled", "referred", "declined", "closed")
CHANNELS = ("unspecified", "LinkedIn", "email", "other")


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
        suggested=excluded.suggested WHERE state IN ('suggested','reviewed')""",
               (job, category, json.dumps(buckets), stamp, profile))
    return link_for(db, job, profile)


def excluded(db, job):
    return {r[0] for r in db.execute("""SELECT p.profile FROM contact_people p
        JOIN contact_openings o ON p.id=o.person WHERE
        (o.job_id=? AND o.state='dismissed') OR EXISTS
        (SELECT 1 FROM contact_events WHERE link=o.id AND action IN ('contacted','declined','closed'))
        OR EXISTS (SELECT 1 FROM contact_feedback WHERE link=o.id
                   AND value IN ('wrong person','incorrect employer','outdated profile','dismiss'))""", (job,))}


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
        if action == "snooze" and stamp < due:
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
            else:
                db.execute("UPDATE contact_cache SET retry_after=0 WHERE job_id=?", (link["job_id"],))
    return True


def record(path, message, profile, action, receipt=None, channel="unspecified", zone=ZONE):
    from jobagent.db import connect_db, stage_lock

    with stage_lock(path, "contacts"), connect_db(path) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT job_id FROM picks WHERE discord_message_id=?", (str(message),)).fetchone()
        link = row and link_for(db, row[0], profile)
        if not link or profile in excluded(db, row[0]) or link["state"] not in ("suggested", "reviewed"):
            return False
        current = db.execute("SELECT result FROM contact_cache WHERE job_id=?", (row[0],)).fetchone()
        if not current:
            return False
        data = json.loads(current[0])
        if profile not in {p.get("profile") for p in [data, *data.get("alternatives", [])]}:
            return False
        return transition(db, link, action, datetime.now(UTC), receipt=receipt, channel=channel, zone=zone)


def prune(db):
    # Do not retain profile links indefinitely for untouched suggestions.
    db.execute("""DELETE FROM contact_openings WHERE state IN ('suggested','reviewed') AND suggested<unixepoch('now','-7 days')
                AND NOT EXISTS(SELECT 1 FROM contact_feedback WHERE link=contact_openings.id)""")
    db.execute("DELETE FROM contact_people WHERE NOT EXISTS(SELECT 1 FROM contact_openings WHERE person=contact_people.id)")

STAGES = ("interested", "applied", "recruiter screen", "interview", "rejected", "withdrawn", "offer", "accepted")
TERMINAL = {"rejected", "withdrawn", "accepted"}


def terminal(db, job):
    row = db.execute("SELECT state FROM application_events WHERE ref=? ORDER BY id DESC LIMIT 1",
                     (str(job),)).fetchone()
    return bool(row and row[0] in TERMINAL)


def reminders(db, now, *, include_future=False):
    """A durable inbox item, not a send attempt. Refreshes cannot append duplicate notices."""
    until = 2**62 if include_future else int(now.timestamp())
    result, shown = [], set()
    for row in db.execute("""SELECT o.id,o.job_id,o.person,o.version,o.due,j.company,j.title,p.profile
        FROM contact_openings o JOIN jobs j ON j.id=o.job_id JOIN contact_people p ON p.id=o.person
        LEFT JOIN job_availability a ON a.job_id=j.id AND a.url=j.url
        WHERE o.state='contacted' AND o.due<=? AND coalesce(a.status,'')!='closed'
        AND (j.expires_at IS NULL OR j.expires_at>?)
        AND NOT EXISTS(SELECT 1 FROM contact_feedback f WHERE f.link=o.id AND f.value='dismiss')
        AND NOT EXISTS(SELECT 1 FROM contact_openings other WHERE other.person=o.person
                       AND other.state IN ('replied','positive reply','conversation scheduled','referred','declined','closed'))
        ORDER BY o.due,o.id""", (until, int(now.timestamp()))):
        ident, job, person, version, due, company, title, profile = row
        if person in shown or terminal(db, job):
            continue
        shown.add(person)
        result.append(dict(id=ident, job=job, version=version, due=due, company=company, title=title, profile=profile))
    return result


def inbox(path, now=None):
    from jobagent.db import connect_db

    with connect_db(path, read_only=True) as db:
        return reminders(db, now or datetime.now(UTC))


def update(path, ident, version, action, receipt, *, now=None, channel="unspecified", zone=ZONE, reminder=False):
    from jobagent.db import connect_db, stage_lock

    now = now or datetime.now(UTC)
    with stage_lock(path, "contacts"), connect_db(path) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT o.*,p.profile FROM contact_openings o
                          JOIN contact_people p ON p.id=o.person WHERE o.id=?""", (ident,)).fetchone()
        if not row or row["version"] != version:
            return False
        if reminder and ident not in {r["id"] for r in reminders(db, now)}:
            return False
        if action == "contacted" and row["profile"] in excluded(db, row["job_id"]):
            return False
        return transition(db, row, action, now, channel=channel, receipt=receipt, zone=zone)


def application(path, ref, version, state, receipt, now):
    """Use existing applied facts. Additional outcomes never label job suitability."""
    from jobagent import applications
    from jobagent.db import connect_db

    if state not in STAGES or not isinstance(ref, str):
        raise ValueError("Unknown application action.")
    with connect_db(path) as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM application_events WHERE receipt=?", (receipt,)).fetchone():
            return False
        current = db.execute("SELECT id,state FROM application_events WHERE ref=? ORDER BY id DESC LIMIT 1",
                             (ref,)).fetchone()
        if (current[0] if current else 0) != version or current and current[1] == state:
            return False
        if ref.isdecimal() and len(ref) < 19:
            known = db.execute("""SELECT 1 FROM picks WHERE job_id=? AND discord_message_id IS NOT NULL
                UNION SELECT 1 FROM stretch_picks WHERE job_id=?
                UNION SELECT 1 FROM feedback WHERE job_id=? AND action='applied'""", (ref, ref, ref)).fetchone()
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
        db.execute("INSERT INTO application_events(ref,state,stamp,receipt) VALUES(?,?,?,?)",
                   (ref, state, int(now.timestamp()), receipt))
        if state in TERMINAL:
            db.execute("UPDATE contact_openings SET due=NULL,version=version+1 WHERE job_id=? AND due IS NOT NULL",
                       (ref,))
        return True
