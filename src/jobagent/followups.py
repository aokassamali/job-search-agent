"""One calendar for the site and Discord. All times are interpreted in the owner's zone."""

from datetime import datetime, timedelta
import hashlib
import json
import logging
import secrets

from jobagent import outreach


SUBMITTED = """
    SELECT cast(job_id AS TEXT) ref,min(created_at) submitted FROM feedback
    WHERE action='applied' GROUP BY job_id
    UNION ALL SELECT link_key,applied_at FROM application_links WHERE job_id IS NULL
"""


def upgrade(db):
    """Called in the schema transaction. Membership is frozen, even for imported dates."""
    if not any(r[1] == "change_id" for r in db.execute("PRAGMA table_info(today_decisions)")):
        db.execute("ALTER TABLE today_decisions ADD COLUMN change_id INTEGER NOT NULL DEFAULT 0")
    db.execute("CREATE TABLE IF NOT EXISTS followup_upgrade (singleton INTEGER PRIMARY KEY, stamp INTEGER NOT NULL) STRICT")
    db.execute("CREATE TABLE IF NOT EXISTS older_applications (ref TEXT PRIMARY KEY) STRICT")
    db.execute("INSERT OR IGNORE INTO followup_upgrade VALUES (1, unixepoch())")
    db.execute(f"INSERT OR IGNORE INTO older_applications SELECT ref FROM ({SUBMITTED})")
    db.execute("""CREATE TABLE IF NOT EXISTS tracking_changes (
        id INTEGER PRIMARY KEY, receipt TEXT UNIQUE NOT NULL, ref TEXT NOT NULL, action TEXT NOT NULL,
        stamp INTEGER NOT NULL, due INTEGER, skip_id INTEGER, previous TEXT NOT NULL, guard INTEGER,
        automatic_days INTEGER, contact_cutoff INTEGER
    ) STRICT""")
    db.execute("CREATE INDEX IF NOT EXISTS changes_by_job ON tracking_changes(ref,id)")
    db.execute("CREATE INDEX IF NOT EXISTS decisions_by_opening ON today_decisions(job_id)")
    db.execute("""CREATE TABLE IF NOT EXISTS tracking_undos (
        receipt TEXT PRIMARY KEY REFERENCES tracking_changes(receipt), stamp INTEGER NOT NULL
    ) STRICT""")
    db.execute("""CREATE VIEW IF NOT EXISTS active_changes AS SELECT * FROM tracking_changes
                  WHERE receipt NOT IN (SELECT receipt FROM tracking_undos)""")
    db.execute("CREATE INDEX IF NOT EXISTS decisions_by_job ON feedback(job_id,id)")
    # Reopening does not fabricate a Later rating or remove the original skip.
    db.execute("""CREATE VIEW IF NOT EXISTS latest_decisions AS
        SELECT f.id,f.job_id,f.created_at,f.reason,f.note,
               CASE WHEN c.id IS NULL THEN f.action END action, c.id IS NOT NULL reopened
        FROM feedback f LEFT JOIN active_changes c ON c.skip_id=f.id AND c.ref=cast(f.job_id AS TEXT)
        WHERE f.id=(SELECT max(id) FROM feedback WHERE job_id=f.job_id)""")


def automatic_label(days):
    return "No reply for 3 months" if days == 90 else f"No reply for {days} days"


def reminder_date(stamp, now, zone):
    day = datetime.fromtimestamp(stamp, zone)
    return day.strftime("%B %-d" if day.year == now.astimezone(zone).year else "%B %-d, %Y")


def histories(db, ref=None):
    query = """SELECT e.ref,e.state,e.stamp,c.automatic_days,c.contact_cutoff
        FROM application_events e LEFT JOIN tracking_changes c ON e.receipt=c.receipt
        WHERE (e.receipt IS NULL OR e.receipt NOT IN (SELECT receipt FROM tracking_undos))
        AND (? IS NULL OR e.ref=?) ORDER BY e.id"""
    result = {}
    for key, state, stamp, automatic, cutoff in db.execute(query, (ref, ref)):
        event = dict(state=state, stamp=stamp)
        if automatic:
            event.update(automatic=True, label=automatic_label(automatic))
        if state == "reopened":
            event["cutoff"] = cutoff or 0
        result.setdefault(key, []).append(event)
    return result


def history(db, ref):
    events = histories(db, ref).get(ref, [])
    for event in events:
        event.pop("cutoff", None)
    return events


def current_stage(events):
    """Replies are news. Keep the current round or offer until another stage ends it."""
    if not events:
        return None
    latest = events[-1]
    if latest["state"] == "replied":
        for event in reversed(events):
            if event["state"] in ("recruiter screen", "interview", "offer"):
                return event
            if event["state"] != "replied":
                break
    return latest


def can_repeat(event, now, zone):
    if not event:
        return False
    if event["state"] == "replied":
        return True
    return (event["state"] in ("recruiter screen", "interview")
            and datetime.fromtimestamp(event["stamp"], zone).date() < now.astimezone(zone).date())


def revision(db, ref):
    """Opaque optimistic version including contact edits, decisions, timers and reversals."""
    row = db.execute("""SELECT
        (SELECT max(id) FROM feedback WHERE job_id=?1),
        (SELECT max(id) FROM application_events WHERE ref=?1),
        (SELECT max(id) FROM tracking_changes WHERE ref=?1),
        (SELECT count(*) FROM tracking_changes JOIN tracking_undos USING(receipt) WHERE ref=?1),
        (SELECT max(rowid) FROM application_links WHERE job_id=?1 OR link_key=?1),
        (SELECT json_group_array(json_array(id,version,state,due)) FROM
            (SELECT id,version,state,due FROM contact_openings WHERE job_id=?1 ORDER BY id)),
        (SELECT max(rowid) FROM today_decisions WHERE job_id=?1),
        (SELECT count(*) FROM today_decisions WHERE job_id=?1 AND undone=1)
    """, (ref,)).fetchone()
    # Six bytes fit in an exact JavaScript integer.
    return int.from_bytes(hashlib.sha256(json.dumps([ref, *row]).encode()).digest()[:6])


def plan(db, now, zone, void_after_days=14, reject_after_days=90):
    """Compute stages and a single upcoming or due action per job on local calendar days."""
    today = now.astimezone(zone).date()
    days = outreach.delay()

    def local(stamp):
        return datetime.fromtimestamp(stamp, zone)

    def reminder(kind, stamp, ident=None, version=None):
        day = local(stamp).date()
        return dict(kind=kind, due=stamp, date=str(day), dueNow=day <= today, id=ident, version=version)

    applied = {ref: datetime.fromisoformat(stamp).astimezone(zone) for ref, stamp in db.execute(SUBMITTED)}
    legacy = {r[0] for r in db.execute("SELECT ref FROM older_applications")}
    stages, reopened, postponed, news = {}, {}, {}, {}
    for ref, events in histories(db).items():
        stages[ref] = current_stage(events)["state"]
        for event in events:
            if event["state"] == "reopened":
                reopened[ref] = event
                news.pop(ref, None)
            if event["state"] in outreach.TALKING:
                news[ref] = max(news.get(ref, 0), event["stamp"])
    for ref, action, until in db.execute("SELECT ref,action,due FROM active_changes ORDER BY id"):
        if action == "reopen":
            postponed.pop(ref, None)
        elif action == "reach":
            postponed[ref] = until

    talking = set(news)
    sent, stopped, first_link = {}, set(), set()
    for job, person, state, action, stamp, ident in db.execute("""
        SELECT o.job_id,o.person,o.state,e.action,e.stamp,e.id FROM contact_openings o
        LEFT JOIN contact_events e ON e.link=o.id
          AND (e.receipt IS NULL OR e.receipt NOT IN (SELECT receipt FROM tracking_undos))
        ORDER BY e.id"""):
        ref = str(job)
        if state in outreach.REPLIED | {"closed", "follow-up sent"}:
            stopped.add(person)
        if action in ("contacted", "follow-up sent"):
            sent[ref] = max(stamp, sent.get(ref, stamp))
        if action in outreach.CONVERSATION and ident > reopened.get(ref, {}).get("cutoff", 0):
            # Closing a conversation ends it without erasing the date of a real reply.
            news[ref] = max(stamp, news.get(ref, stamp))
            if state in outreach.CONVERSATION:
                talking.add(ref)

    result = {}
    for ref in applied.keys() | news.keys() | sent.keys() | stages.keys():
        stage = stages.get(ref)
        info = result[ref] = dict(sent=sent.get(ref), news=news.get(ref), next=None)
        if stage in outreach.TERMINAL:
            continue
        if ref not in applied:
            info["talking"] = ref in talking
            continue
        start = local(reopened[ref]["stamp"]) if ref in reopened else applied[ref]
        quiet = max(start.date(), local(news[ref]).date()) if ref in news else start.date()
        enters = quiet + timedelta(days=void_after_days)
        silent = stage != "offer" and today >= enters
        info.update(quietSince=str(quiet), void=silent, talking=ref in talking and not silent,
                    rejectOn=str(enters + timedelta(days=reject_after_days)) if silent and reject_after_days else None)
        if days and not silent and ref not in legacy and ref not in news and ref not in sent:
            reach = max(outreach.after_business_days(start, days, zone), postponed.get(ref, 0))
            if local(reach).date() < enters:
                info["next"] = reminder("reach", reach)

    # Keep the first eligible reminder per person and per opening. A closed
    # posting matters only until the application has been submitted.
    if days:
        for ident, job, person, version, stamp, closed, skipped in db.execute("""
            SELECT o.id,o.job_id,o.person,o.version,o.due,
                   coalesce(a.status,'')='closed' OR j.expires_at<=?, d.action='skip'
            FROM contact_openings o JOIN jobs j ON j.id=o.job_id
            LEFT JOIN job_availability a ON a.job_id=j.id AND a.url=j.url
            LEFT JOIN latest_decisions d ON d.job_id=j.id
            WHERE o.state='contacted' AND o.due IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM contact_feedback f WHERE f.link=o.id AND f.value='dismiss')
            ORDER BY o.id""", (int(now.timestamp()),)):
            ref = str(job)
            info = result.setdefault(ref, dict(sent=None, news=None, next=None))
            if (person in first_link or person in stopped or skipped or closed and ref not in applied
                    or stages.get(ref) in outreach.TERMINAL or info.get("talking")
                    or ref in news and sent.get(ref, 0) <= news[ref]):
                continue
            first_link.add(person)
            if not info["next"] or info["next"]["kind"] == "reach" or stamp < info["next"]["due"]:
                info["next"] = reminder("person", stamp, ident, version)
    return result


def pending(plans, *, include_future=False):
    return {ref: info["next"] for ref, info in plans.items()
            if info["next"] and (include_future or info["next"]["dueNow"])}


def inbox(db, now, zone, void_after_days=14, *, include_future=False):
    """Small projection for the morning count and the private History view."""
    from urllib.parse import urlsplit

    items = pending(plan(db, now, zone, void_after_days), include_future=include_future)
    result = []
    for ref, item in items.items():
        job = db.execute("SELECT display_label(company),display_label(title) FROM jobs WHERE id=?", (ref,)).fetchone()
        if not job:
            url, = db.execute("SELECT url FROM application_links WHERE link_key=?", (ref,)).fetchone()
            job = (urlsplit(url).hostname, "Saved posting")
        contact = db.execute("""SELECT json_extract(o.card,'$.name'),p.profile
                            FROM contact_openings o JOIN contact_people p ON p.id=o.person WHERE o.id=?""",
                             (item["id"],)).fetchone()
        name, profile = contact or ("", "")
        result.append(dict(item, ref=ref, job=int(ref) if ref.isdecimal() else None, company=job[0],
                           title=job[1], name=name, profile=profile if profile.startswith("https://") else ""))
    return sorted(result, key=lambda x: (x["kind"] != "person", x["due"], x["ref"]))


def stage(db, ref):
    return db.execute("""SELECT id,state,stamp FROM application_events WHERE ref=?
        AND (receipt IS NULL OR receipt NOT IN (SELECT receipt FROM tracking_undos))
        ORDER BY id DESC LIMIT 1""", (ref,)).fetchone()


def previous_contacts(db, ref):
    return [tuple(r) for r in db.execute("""SELECT id,state,due,channel,version FROM contact_openings
                                           WHERE job_id=? ORDER BY id""", (ref,))]


def record(db, ref, action, receipt, now, previous, *, due=None, skip_id=None, automatic_days=None):
    db.execute("""INSERT INTO tracking_changes(ref,action,receipt,stamp,previous,due,skip_id,automatic_days,contact_cutoff)
                  VALUES(?,?,?,?,?,?,?,?,(SELECT coalesce(max(id),0) FROM contact_events))""",
               (ref, action, receipt, int(now.timestamp()), json.dumps(previous), due, skip_id, automatic_days))
    if automatic_days is None:
        db.execute("UPDATE tracking_changes SET guard=? WHERE receipt=?", (revision(db, ref), receipt))


def set_stage(db, ref, state, receipt, now, zone, *, automatic_days=None):
    """Append the stage and remember exactly which reminders it superseded."""
    before = previous_contacts(db, ref) if automatic_days is None else []
    db.execute("INSERT INTO application_events(ref,state,stamp,receipt) VALUES(?,?,?,?)",
               (ref, state, int(now.timestamp()), receipt))
    if state in outreach.TERMINAL | outreach.TALKING:
        db.execute("""UPDATE contact_openings SET due=NULL,version=version+1
                      WHERE job_id=? AND due IS NOT NULL""", (ref,))
    if state == "reopened" and outreach.delay():
        db.execute("""UPDATE contact_openings SET due=?,version=version+1
            WHERE job_id=? AND state='contacted'
            AND NOT EXISTS(SELECT 1 FROM contact_events WHERE link=contact_openings.id AND action='dismiss reminder'
                AND (receipt IS NULL OR receipt NOT IN (SELECT receipt FROM tracking_undos)))
            AND NOT EXISTS(SELECT 1 FROM contact_feedback WHERE link=contact_openings.id AND value IN
                ('wrong person','too senior','wrong department','incorrect employer','outdated profile',
                 'incorrect alumni','inaccurate information','dismiss'))""",
                   (outreach.after_business_days(now, outreach.delay(), zone), ref))
    record(db, ref, "reopen" if state == "reopened" else state, receipt, now, before, automatic_days=automatic_days)


def snooze(db, ref, receipt, now, zone, void_after_days):
    item = pending(plan(db, now, zone, void_after_days)).get(ref)
    if not item or item["kind"] != "reach":
        raise ValueError("This reminder changed. Refresh and try again.")
    until = outreach.after_business_days(now, 2, zone)
    record(db, ref, "reach", receipt, now, [], due=until)
    return reminder_date(until, now, zone)


def undo(db, receipt, now):
    """An append-only reversal hides the event from effective history and aggregates."""
    row = db.execute("""SELECT ref,guard,previous FROM active_changes
                        WHERE receipt=? AND automatic_days IS NULL""", (receipt,)).fetchone()
    if not row:
        if db.execute("SELECT 1 FROM tracking_undos WHERE receipt=?", (receipt,)).fetchone():
            return "Already undone."
        raise ValueError("Choose an update to undo.")
    ref, guard, previous = row
    if revision(db, ref) != guard:
        raise ValueError("Cannot undo. This entry changed after that update.")
    for ident, state, due, channel, version in json.loads(previous):
        db.execute("""UPDATE contact_openings SET state=?,due=?,channel=?,version=version+1
                      WHERE id=? AND version!=?""", (state, due, channel, ident, version))
    db.execute("INSERT INTO tracking_undos VALUES(?,?)", (receipt, int(now.timestamp())))
    return "Update undone."


def reject_silent(path, policy, now):
    """Read the current history under the same write lock used to append rejections."""
    from jobagent.db import connect_db

    if not policy.reject_after_days:
        return 0
    count = 0
    with connect_db(path) as db:
        db.execute("BEGIN IMMEDIATE")
        plans = plan(db, now, policy.timezone, policy.void_after_days, policy.reject_after_days)
        today = str(now.astimezone(policy.timezone).date())
        for ref, info in plans.items():
            if info.get("rejectOn") and info["rejectOn"] <= today:
                set_stage(db, ref, "rejected", "auto-" + secrets.token_hex(16), now, policy.timezone,
                          automatic_days=policy.reject_after_days)
                count += 1
    return count


def catch_up(path, policy, now):
    try:
        return reject_silent(path, policy, now)
    except Exception as exc:
        logging.getLogger(__name__).warning("Automatic archive check failed (%s).", type(exc).__name__)
