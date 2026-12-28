"""Shared application, contact, archive and outcome views."""
from collections import defaultdict
from datetime import UTC, datetime
import sqlite3
from urllib.parse import urlsplit

from jobagent import applications, contact_cards, followups, outreach, today
from jobagent.release import RELEASED
from jobagent.db import SCORE_REVISION, connect_db
from jobagent.outreach_metrics import summary
from jobagent.pipeline import contacts
from jobagent.pipeline.freshness import Inventory, row_age


_JOBS = f"""
    WITH submitted AS (
        SELECT job_id,min(created_at) stamp FROM feedback WHERE action='applied' GROUP BY job_id
    ), tracked AS (
        SELECT job_id FROM picks WHERE delivered_at IS NOT NULL
        UNION SELECT job_id FROM stretch_picks WHERE delivered_at IS NOT NULL
        UNION SELECT job_id FROM submitted
        UNION SELECT job_id FROM latest_decisions WHERE action='skip'
            AND job_id IN (SELECT job_id FROM {RELEASED})
        UNION SELECT job_id FROM contact_openings
    )
    SELECT j.id,display_label(j.company) company,display_label(j.title) title,j.url,j.source,j.expires_at,j.posted_at,j.first_seen_at,
           p.score_revision,p.pick_date,sp.pick_date stretch,
           coalesce(p.track,s.track,'unknown') family,s.work_alignment work,s.fit,
           sub.stamp submitted,a.status,a.retry_after,c.status AS site_status,c.posting AS company_url,
           EXISTS(SELECT 1 FROM application_links WHERE job_id=j.id) pasted,
           d.action decision,d.created_at decided,d.reason,d.note
    FROM tracked t JOIN jobs j ON j.id=t.job_id
    LEFT JOIN latest_decisions d ON d.job_id=j.id
    LEFT JOIN picks p ON p.job_id=j.id AND p.delivered_at IS NOT NULL
    LEFT JOIN stretch_picks sp ON sp.job_id=j.id AND sp.delivered_at IS NOT NULL
    LEFT JOIN submitted sub ON sub.job_id=j.id
    LEFT JOIN company_checks c ON c.job_id=j.id AND c.url=j.url
    LEFT JOIN job_availability a ON a.job_id=j.id AND a.url=j.url
    -- A job logged after its practice draw must stay blind, including in aggregate rates.
    LEFT JOIN job_scores s ON NOT EXISTS (
        SELECT 1 FROM blind_reviews b WHERE b.job_id=j.id AND b.rated_at IS NULL
    ) AND s.rowid=(SELECT x.rowid FROM job_scores x WHERE x.job_id=j.id
           AND (p.score_revision IS NULL OR x.score_revision IN (p.score_revision,{SCORE_REVISION}))
           ORDER BY x.score_revision={SCORE_REVISION} DESC,julianday(x.scored_at) DESC,x.rowid DESC LIMIT 1)
"""
_AGE = ("0–24h", "24–72h", "3–7 days", "over 7 days", "unknown")


def research_method(row, now, zone, submitted, final, pasted):
    if row.get("closed") or row.get("decision") == "skip" or final:
        return ""
    if row.get("pick_date") and not row.get("close") and row["score_revision"] == SCORE_REVISION:
        active = row.get("availability_status", row.get("status")) == "active"
        return "pick" if active or row.get("site_status") == "confirmed" else ""
    return "manual" if pasted and submitted and row_age(row, now, zone).outreach else ""


def _job(row, history, now, zone):
    ref = str(row["id"]) if "id" in row else row["link_key"]
    url = applications.public_link(row.get("company_url") or row["url"]) or ""
    stamp = datetime.fromisoformat(row["submitted"]).astimezone(zone) if row.get("submitted") else None
    shown = row.get("pick_date") or row.get("stretch")
    tier = "main" if row.get("pick_date") else "stretch" if shown else "external"
    current = followups.current_stage(history)
    state = current["state"] if current else "recommended"
    if stamp:
        if not any(e["state"] == "applied" for e in history):
            history.insert(0, dict(state="applied", stamp=int(stamp.timestamp())))
        if state in ("recommended", "interested"):
            state = "applied"
    closed = (row.get("status") == "closed" and row.get("site_status") != "confirmed") or bool(row.get("expires_at") and row["expires_at"] <= now.timestamp())
    timing, age, eligible, method = "unknown", "unknown", False, ""
    if "id" in row:
        if stamp:
            elapsed = row_age(row, stamp, zone)
            timing, eligible = _AGE[elapsed.tier], elapsed.outreach
        if shown:
            # Group by the local pick date, including legacy deliveries with no time of day.
            publication = row_age(row, now, zone)
            if publication.tier != 4:
                posted = datetime.fromtimestamp(publication.stamp, zone).date()
                days = (datetime.fromisoformat(shown).date() - posted).days
                age = "unknown" if days < 0 else "same day" if not days else "1–3d" if days <= 3 else "4–7d" if days <= 7 else "8+d"
        method = research_method(dict(row, closed=closed), now, zone, stamp, state in outreach.TERMINAL, row["pasted"])
    skipped = row.get("decision") == "skip" and not stamp
    final = state in outreach.TERMINAL
    ended = (int(datetime.fromisoformat(row["decided"]).timestamp()) if skipped else
             history[-1]["stamp"] if final else None)
    reason = row.get("note") or today.SKIP_REASONS.get(row.get("reason"))
    return dict(ref=ref, final=final, ended=ended, reason=reason if skipped else None,
                title=row.get("title") or "Saved link",
                company=row.get("company") or urlsplit(url).hostname or "External", url=url,
                source=row.get("source", "external"), family=row.get("family", "unknown"), tier=tier,
                pasted=bool(row.get("pasted", True)), work=row.get("work"), fit=row.get("fit"),
                state=state, canRepeat=followups.can_repeat(current, now, zone),
                history=history, applied=str(stamp.date()) if stamp else None, shown=shown,
                timing=timing, age=age, eligibleAtApplication=eligible, method=method, closed=closed,
                skipped=skipped,
                active=bool(row.get("status") == "active" and row.get("retry_after", 0) > now.timestamp()),
                posted=row.get("posted_at"))


def _links(db, jobs, now, plans):
    reminders = {item["id"]: item for item in followups.pending(plans, include_future=True).values()
                 if item["kind"] == "person"}
    histories, feedback = outreach.histories(db), defaultdict(list)
    for link, value in db.execute("SELECT link,value FROM contact_feedback ORDER BY id"):
        feedback[link].append(value)
    result = []
    for item in contact_cards.entries(db, now):
        ident = item["id"]
        job = jobs[str(item["job_id"])]
        if job["skipped"] or job["final"]:
            item["available"] = False
        reminder = reminders.get(ident, {})
        item.update(history=histories[ident], feedback=feedback[ident], dueNow=reminder.get("dueNow", False),
                    due=reminder.get("due"))
        result.append(item)
    return sorted(result, key=lambda p: (not p["dueNow"], p.get("slot", 2)))


def _jobs(db, now, zone, plans):
    events = followups.histories(db)
    for history in events.values():
        for event in history:
            event.pop("cutoff", None)
    jobs = {}
    inventory = Inventory(db)
    for query in (_JOBS, "SELECT link_key,url,applied_at submitted FROM application_links WHERE job_id IS NULL"):
        for record in db.execute(query):
            row = dict(inventory.dated(record) if query == _JOBS else record)
            ref = str(row["id"]) if "id" in row else row["link_key"]
            job = jobs[ref] = _job(row, events.get(ref, []), now, zone)
            job.update(version=followups.revision(db, ref), **plans.get(ref, {}))
            if job["skipped"] or job["final"]:
                job["group"] = "archive"
            elif job.get("next") and job["next"]["dueNow"]:
                job["group"] = "due"
            elif job.get("talking"):
                job["group"] = "talking"
            elif job.get("void"):
                job["group"] = "void"
            else:
                job["group"] = "fresh"
    for job, in db.execute("SELECT job_id FROM contact_coverage"):
        if str(job) in jobs:
            jobs[str(job)]["suggested"] = True
    return jobs


def snapshot(path, now, zone, void_after_days=14, reject_after_days=90):
    with connect_db(path, read_only=True) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        plans = followups.plan(db, now, zone, void_after_days, reject_after_days)
        jobs = _jobs(db, now, zone, plans)
        links = _links(db, jobs, now, plans)
        latest = db.execute("""SELECT receipt,ref,guard FROM active_changes
                               WHERE automatic_days IS NULL ORDER BY id DESC LIMIT 1""").fetchone()
        undo = None
        if latest and latest["ref"] in jobs and latest["guard"] == jobs[latest["ref"]]["version"]:
            undo = dict(ref=latest["ref"], receipt=latest["receipt"])
    ordered = sorted(jobs.values(), key=lambda j: j["applied"] or j["shown"] or "", reverse=True)
    return dict(jobs=ordered, contacts=links, stats=summary(ordered, links, now, zone, reject_after_days),
                stages=outreach.STAGES, feedback=outreach.FEEDBACK, undo=undo,
                due=len(followups.pending(plans)), zone=str(zone), today=str(now.astimezone(zone).date()))


def _number(data, name):
    n = data.get(name)
    if type(n) is not int or not 0 <= n < 2**63:
        raise ValueError("Invalid update. Refresh and try again.")
    return n


def _outreach(db, data, receipt, now, policy):
    ident = _number(data, "id")
    row = db.execute("""SELECT o.*,p.profile FROM contact_openings o JOIN contact_people p ON p.id=o.person
                        WHERE o.id=?""", (ident,)).fetchone()
    if not row or row["version"] != _number(data, "version"):
        return None
    ref, action = str(row["job_id"]), data.get("value")
    if "jobVersion" in data and data["jobVersion"] != followups.revision(db, ref):
        return None
    if action in outreach.ACTIONS and outreach.terminal(db, ref):
        return None
    if action == "contacted" and outreach.blocked(db, row):
        return None
    if action == "snooze":
        item = followups.pending(followups.plan(db, now, policy.timezone, policy.void_after_days)).get(ref)
        if not item or item["id"] != ident:
            return None
    before = followups.previous_contacts(db, ref)
    if not outreach.transition(db, row, action, now, receipt=receipt, zone=policy.timezone,
                               channel=data.get("channel", "unspecified")):
        return None
    if action in outreach.ACTIONS:
        followups.record(db, ref, "contact:" + action, receipt, now, before)
    return dict(notice="Saved.")


def _change(db, policy, data, now, demo):
    action, ref = data["action"], data.get("ref")
    receipt = today._receipt(data)
    if action == "undo":
        if data.get("decision"):
            saved = db.execute("SELECT * FROM today_decisions WHERE receipt=?", (receipt,)).fetchone()
            return today._undo(db, saved["job_id"] if saved else None, receipt, saved)
        return dict(notice=followups.undo(db, receipt, now))
    if db.execute("""SELECT 1 FROM tracking_changes WHERE receipt=?1
                     UNION ALL SELECT 1 FROM today_decisions WHERE receipt=?1
                     UNION ALL SELECT 1 FROM contact_feedback WHERE receipt=?1""", (receipt,)).fetchone():
        return dict(notice="Already recorded.")
    if action == "outreach":
        return _outreach(db, data, receipt, now, policy)
    if not isinstance(ref, str) or _number(data, "version") != followups.revision(db, ref):
        return None
    zone = policy.timezone
    plans = followups.plan(db, now, zone, policy.void_after_days)
    job = _jobs(db, now, zone, plans).get(ref)
    if not job:
        return None
    if action in ("add", "edit", "contacted"):
        if not ref.isdecimal():
            raise ValueError("Choose an application with a saved posting.")
        row = next(today._jobs(db, now, now.astimezone(zone).date(), int(ref), tracked=True))
        return today._contact(db, row, dict(data, version=data.get("contactVersion")), now, policy, demo)
    if action == "reopen" and job["skipped"]:
        skip, = db.execute("SELECT id FROM latest_decisions WHERE job_id=?", (ref,)).fetchone()
        followups.record(db, ref, "unskip", receipt, now, [], skip_id=skip)
        return dict(notice="Skip removed." if job["closed"] else "Moved to Today.")
    if action == "stage" and data.get("value") == "applied" and job["shown"] and not job["applied"]:
        if job["skipped"]:
            return None
        result = today._decide(db, {"id": int(ref)}, dict(data, action="applied"), now, policy)
        return dict(notice=result["notice"], decisionUndo=result["undo"])
    if action == "stage" and data.get("value") == "interested" and job["shown"] and not job["applied"]:
        if job["skipped"] or job["state"] == "interested":
            return None
        followups.set_stage(db, ref, "interested", receipt, now, zone)
        return dict(notice="Saved.")
    if not job["applied"]:
        raise ValueError("Record your application first.")
    if action == "reopen":
        if not job["final"]:
            return None
        followups.set_stage(db, ref, "reopened", receipt, now, zone)
        return dict(notice="Moved to Applied.")
    if job["final"] and (job["state"] == "accepted" or action != "stage" or data.get("value") != "replied"):
        raise ValueError("Reopen this application first.")
    if action == "snooze":
        until = followups.snooze(db, ref, receipt, now, zone, policy.void_after_days)
        return dict(notice=f"Reminder set for {until}.")
    state = data.get("value")
    if state not in outreach.STAGES[2:] or state == job["state"] and not job["canRepeat"]:
        raise ValueError("Choose a different application status.")
    followups.set_stage(db, ref, state, receipt, now, zone)
    return dict(notice="Saved.")


_ACTIONS = ("list", "detail", "badge", "log", "stage", "outreach", "reopen", "undo", "snooze",
            "add", "edit", "contacted", "research")


def respond(path, policy, data, *, now=None, resume_path=None, demo=False):
    now = now or datetime.now(UTC)
    if not isinstance(data, dict) or data.get("action") not in _ACTIONS:
        raise ValueError("Unknown tracking request.")
    action, ref, zone = data["action"], data.get("ref"), policy.timezone
    result = {}
    if action == "log":
        if not isinstance(data.get("urls"), str):
            raise ValueError("Paste public job links.")
        logged = applications.log_links(path, data["urls"], now=now)
        result = dict(notice=f"Applications saved. {logged.added} new, {logged.duplicate} already recorded.")
    elif action in ("detail", "badge"):
        with connect_db(path, read_only=True) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            plans = followups.plan(db, now, zone, policy.void_after_days)
            if action == "badge":
                return dict(due=len(followups.pending(plans)))
            job = _jobs(db, now, zone, plans).get(ref) if isinstance(ref, str) else None
            if not job:
                raise ValueError("This entry changed. Refresh and try again.")
            if not ref.isdecimal():
                return dict(ref=ref, url=job["url"], history=job["history"], zone=str(zone))
            row = next(today._jobs(db, now, now.astimezone(zone).date(), int(ref), tracked=True))
            return today._detail(db, row, policy.for_database(path), now, resume_path or path.parent / "master_resume.yaml")
    elif action == "research":
        current = snapshot(path, now, zone, policy.void_after_days, policy.reject_after_days)
        job = next((j for j in current["jobs"] if j["ref"] == ref), None)
        if not job or not job["method"]:
            raise ValueError("This opening is ineligible for contact research.")
        if data.get("version", job["version"]) != job["version"]:
            result = None
        elif demo:
            names = [p["name"] for p in current["contacts"] if str(p["job_id"]) == ref and p["available"]]
            result = dict(notice="Demo research. " + (", ".join(names) or "No fictional contacts available."))
        else:
            key = int(ref)
            lead = contacts.manual(path, key, zone) if job["method"] == "manual" else contacts.research(path, [key], zone)[0]
            result = dict(notice=". ".join(filter(None, ("Research complete" if lead.profile else lead.note, lead.issues))))
    elif action != "list":
        with connect_db(path) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            result = _change(db, policy, data, now, demo)
    if result is None:
        result = dict(changed=True, notice="This entry changed. The latest details are shown.")
    return dict(snapshot(path, now, zone, policy.void_after_days, policy.reject_after_days), **result)
