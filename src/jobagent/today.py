"""Authenticated reading and decisions on already delivered jobs. No provider calls."""

from dataclasses import asdict
from datetime import UTC, datetime, timedelta
import json
import re
import sqlite3
from textwrap import shorten
from urllib.parse import urlsplit

from jobagent import applications, contact_cards, outreach, followups
from jobagent.db import SKIP_REASONS, connect_db, save_feedback
from jobagent.pipeline import availability
from jobagent.pipeline.freshness import row_age
from jobagent.pipeline.gaps import fit_limits
from jobagent.pipeline.matching import fact_excerpt
from jobagent.pipeline.pay import assess_salary
from jobagent.pipeline.professional import opening
from jobagent.pipeline.qualifications import misattributed_ownership
from jobagent.pipeline.review_sections import sections
from jobagent.pipeline.triage import load_profile
from jobagent.scheduler import empty_message, read_stages


# Keep recovered deliveries under the original local pick date, including reopened skips from any date.
_JOBS = """
    WITH deliveries AS (
        SELECT job_id,pick_date,rank,score_revision,0 AS close FROM picks
        WHERE delivered_at IS NOT NULL AND (pick_date BETWEEN :since AND :day OR job_id=:recover
            OR job_id IN (SELECT job_id FROM latest_decisions WHERE reopened))
        UNION ALL
        SELECT job_id,pick_date,rank,NULL,1 FROM stretch_picks
        WHERE delivered_at IS NOT NULL AND (pick_date BETWEEN :since AND :day OR job_id=:recover
            OR job_id IN (SELECT job_id FROM latest_decisions WHERE reopened))
        UNION ALL
        SELECT :job,NULL,NULL,NULL,0 WHERE :tracked
            AND NOT EXISTS (SELECT 1 FROM picks WHERE job_id=:job AND delivered_at IS NOT NULL)
            AND NOT EXISTS (SELECT 1 FROM stretch_picks WHERE job_id=:job AND delivered_at IS NOT NULL)
    )
    SELECT j.id,j.company,j.title,j.location,j.posted_at,j.source,j.first_seen_at,j.url,
           j.expires_at,j.salary_bands,d.pick_date,d.close,d.rank,a.status,a.destination,
           CASE WHEN :job OR d.pick_date=:day THEN j.raw_text END raw_text,
           s.fit,s.work_alignment,s.assessment,s.evidence,s.track,
           ld.action decision,coalesce(ld.reopened,0) reopened,d.score_revision
    FROM deliveries d JOIN jobs j ON j.id=d.job_id
    LEFT JOIN latest_decisions ld ON ld.job_id=j.id
    LEFT JOIN job_availability a ON a.job_id=j.id AND a.url=j.url
    LEFT JOIN job_scores s ON NOT EXISTS (
        SELECT 1 FROM blind_reviews b WHERE b.job_id=j.id AND b.rated_at IS NULL
    ) AND s.rowid=(
        SELECT rowid FROM job_scores WHERE job_id=d.job_id
          AND (score_revision=d.score_revision OR (d.close AND fit=7) OR d.pick_date IS NULL)
        ORDER BY julianday(scored_at) DESC,rowid DESC LIMIT 1
    )
    WHERE (:job IS NULL OR j.id=:job)
      AND NOT (d.close AND d.pick_date=:day AND d.job_id IS NOT :recover AND EXISTS(
          SELECT 1 FROM deliveries WHERE pick_date=:day AND close=0))
    ORDER BY d.pick_date DESC,d.close,d.rank
"""


def _jobs(db, now, day, job=None, *, recover=None, tracked=False):
    args = dict(since=str(day - timedelta(days=14)), day=str(day), job=job, recover=job if tracked else recover, tracked=tracked)
    for record in db.execute(_JOBS, args):
        row = dict(record)
        row["closed"] = row["status"] == "closed" or (
            row["expires_at"] is not None and row["expires_at"] <= now.timestamp())
        if not tracked and row["id"] != recover and (row["pick_date"] != str(day) or row["reopened"]) and (
                row["closed"] or (row["status"] == "unverified" and not row["reopened"]) or row["decision"] in ("applied", "skip")):
            continue
        yield row


def _age(row, now, zone):
    age = row_age(row, now, zone)
    if age.tier == 4:
        return "Posting date unconfirmed"
    if len(row["posted_at"]) == 10:
        return "Posted " + datetime.fromtimestamp(age.stamp, zone).strftime("%B %-d")
    hours = int((now.timestamp() - age.stamp) // 3600)
    if not hours:
        return "Posted less than an hour ago"
    value, unit = (hours, "hour") if hours < 24 else (hours // 24, "day")
    return f"Posted {value} {unit}{'s' if value != 1 else ''} ago"


def _card(row, policy, now):
    card = dict(id=row["id"], company=row["company"], title=row["title"], day=row["pick_date"],
                close=bool(row["close"]), reopened=bool(row["reopened"]), decision=row["decision"], closed=row["closed"])
    if row["raw_text"] is not None:
        _, pay = assess_salary(row["salary_bands"], row["raw_text"], policy.minimum_annual_base_usd,
                               policy.markets, row["location"] or "", short=True)
        gap = None
        if row["close"] and row["assessment"]:
            gap = next(iter(_gaps(json.loads(row["assessment"]), " ".join(row["raw_text"].split()))), None)
        card.update(location=row["location"], pay=pay, age=_age(row, now, policy.timezone),
                    work=row["work_alignment"], fit=row["fit"], gap=gap)
    return card


_GAP_NOTES = {
    "tenure": "Your resume doesn't show enough years of relevant experience.",
    "tool": "Your resume doesn't show how you've used this tool.",
    "scope": "Your resume doesn't show work of similar scope.",
    "ownership": "Your resume doesn't show that you led this work.",
    "method": "Your resume doesn't show how you've used this method.",
    "credential": "Your resume doesn't confirm this qualification.",
    "other": "Your resume doesn't show enough experience with this work.",
}
_LIMIT_NOTES = {
    "total tenure": "tenure", "specialist tenure": "tenure", "operating scope": "scope",
    "uncovered requirement": "other",
}


def _quote(text, body):
    line = " ".join(text.split()) if isinstance(text, str) else ""
    return line if line and line in body else ""


def _gaps(assessment, body):
    """Translate saved checks for Today only. Reports and Discord have their own wording."""
    if misattributed_ownership(assessment):
        return []
    lines = []
    for check in sorted(assessment.get("checks", []), key=lambda c: c.get("type") != "required"):
        category = check.get("gap")
        if not category and check.get("support") not in ("partial", "missing", "unverified"):
            continue
        if line := _quote(check.get("requirement"), body):
            note = _GAP_NOTES.get(category, _GAP_NOTES["other"])
            quote = shorten(line, width=200, placeholder="…")
            stop = "" if quote.endswith((".", "?", "!")) else "."
            lines.append(f"Asks for “{quote}”{stop} {note}")
    if lines:
        return list(dict.fromkeys(lines))

    # Older scores may have only a recognized limit or a count of matched skills.
    limits = fit_limits(assessment)
    for limit in sorted(limits):
        label = limit.removeprefix("v3 flagged ").removeprefix("required ").removeprefix("duty ")
        if note := _GAP_NOTES.get(_LIMIT_NOTES.get(label, label)):
            lines.append("Check the job requirements. " + note)
    if lines:
        return list(dict.fromkeys(lines))
    parts = assessment.get("components", {})
    matched, total = parts.get("matched"), parts.get("targets")
    if type(matched) is int and type(total) is int and 0 <= matched < total:
        return [f"Your resume shows {matched} of {total} skill groups. Check which other skills the job requires."]
    if "insufficient verified evidence" in limits:
        return ["Some requirements couldn't be checked. Compare them with your resume before applying."]
    if limits:
        return ["The match is uncertain. Check the requirements against your resume before applying."]
    return []


def _reasons(row, resume_path):
    """Show only verified posting lines and excerpts of facts cited by their saved checks."""
    if not row["assessment"]:
        return [], []
    assessment = json.loads(row["assessment"])
    body = " ".join(row["raw_text"].split())
    why = {}
    if duty := _quote(assessment.get("work_reason"), body):
        why[duty] = None
    checks = assessment.get("checks", [])
    facts = None
    for check in checks:
        if check.get("gap") or check.get("support") not in ("meets", "exceeds", "supported"):
            continue
        if not (line := _quote(check.get("requirement"), body)):
            continue
        why.setdefault(line, None)
        if not check.get("ids"):
            continue
        if facts is None:
            try:
                facts = load_profile(resume_path).facts
            except (OSError, ValueError):
                facts = {}
        for key in check["ids"]:
            if key in facts:
                why[line] = fact_excerpt(facts[key], line, width=95)
                break
    if not checks and not row["close"]:
        for entry in json.loads(row["evidence"]):
            if line := _quote(entry, body):
                why.setdefault(line, None)
    return [dict(line=line, excerpt=excerpt) for line, excerpt in why.items()], _gaps(assessment, body)


def _apply(row):
    if row["closed"]:
        return None
    dest = applications.public_link(row["destination"]) if row["status"] == "active" else None
    if (dest and not availability.review_board(dest) and not availability._general_destination(dest)
            and not (urlsplit(dest).hostname or "").endswith("himalayas.app")):
        return dict(url=dest, label="Apply on company site")
    if url := applications.public_link(row["url"]):
        return dict(url=url, label="Open posting")


def _people(db, now, job):
    cards = [c for c in contact_cards.entries(db, now, job)
             if c.get("name") and (c["available"] or c["state"] not in ("suggested", "reviewed")
                                   or outreach.terminal(db, job))]
    return sorted(cards, key=lambda c: (not c["added"], c["slot"]))


def _detail(db, row, policy, now, resume_path):
    ctx = opening(row)
    why, gaps = _reasons(row, resume_path)
    fields = ("id", "evidence", "version", "profile", "name", "role", "note", "shared", "email", "x",
              "emailAdded", "xAdded", "state", "available")
    events = outreach.histories(db, row["id"])
    people = [dict({key: card[key] for key in fields}, history=events[card["id"]])
              for card in _people(db, now, row["id"])]
    ref = str(row["id"])
    history = followups.history(db, ref)
    submitted = db.execute("SELECT min(created_at) FROM feedback WHERE job_id=? AND action='applied'", (ref,)).fetchone()[0]
    if submitted and not any(e["state"] == "applied" for e in history):
        history.insert(0, dict(state="applied", stamp=int(datetime.fromisoformat(submitted).timestamp())))
    from jobagent import tracking
    method = tracking.research_method(row, now, policy.timezone, submitted, outreach.terminal(db, ref),
                                      db.execute("SELECT 1 FROM application_links WHERE job_id=?", (ref,)).fetchone())
    return dict(**_card(row, policy, now), ref=ref, method=method, history=history, feedback=outreach.FEEDBACK, zone=str(policy.timezone),
                version=followups.revision(db, ref), why=why, gaps=gaps, apply=_apply(row),
                sections=[asdict(s) for s in sections(row["raw_text"])],
                team=ctx["team"] or ctx["department"] or ctx["discipline"] or row["title"],
                people=people, final=outreach.terminal(db, row["id"]))


def _receipt(data):
    key = data.get("receipt")
    if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{8,80}", key):
        raise ValueError("Missing action identifier.")
    return key


def _dependencies(db, job):
    # IDs distinguish events even if they landed within the same second.
    stage = db.execute("SELECT max(id) FROM application_events WHERE ref=?", (str(job),)).fetchone()[0]
    contact = db.execute("""SELECT max(e.id) FROM contact_events e JOIN contact_openings o ON o.id=e.link
                            WHERE o.job_id=? AND e.action!='reviewed'""", (job,)).fetchone()[0]
    return stage, contact


def _undoable(db):
    """Use the same eligibility check for a fresh detail view and the locked write."""
    saved = db.execute("SELECT * FROM today_decisions ORDER BY rowid DESC LIMIT 1").fetchone()
    if not saved or saved["undone"]:
        return None
    job = saved["job_id"]
    latest = db.execute("""SELECT id,discord_interaction_id FROM feedback
                           WHERE job_id=? ORDER BY id DESC LIMIT 1""", (job,)).fetchone()
    changed = db.execute("SELECT 1 FROM tracking_changes WHERE ref=? AND id>?", (str(job), saved["change_id"])).fetchone()
    if (not changed and latest and tuple(latest) == (saved["feedback_id"], "today:" + saved["receipt"])
            and _dependencies(db, job) == (saved["stage_id"], saved["contact_id"])
            and not db.execute("SELECT 1 FROM application_links WHERE job_id=?", (job,)).fetchone()):
        return saved


def _undo(db, job, receipt, saved):
    if not saved or saved["job_id"] != job:
        raise ValueError("Choose a decision made on Today.")
    if saved["undone"]:
        return dict(notice="Already undone.")
    if _undoable(db) != saved:
        raise ValueError("Can't undo this decision. A later change needs it.")
    if not db.execute("DELETE FROM feedback WHERE id=? AND job_id=? AND discord_interaction_id=?",
                      (saved["feedback_id"], job, "today:" + receipt)).rowcount:
        raise ValueError("This decision changed elsewhere.")
    # Keep the receipt. A delayed retry must never recreate the removed decision.
    db.execute("UPDATE today_decisions SET undone=1 WHERE receipt=?", (receipt,))
    return dict(notice="Decision undone.")


def _decide(db, row, data, now, policy):
    action, job, receipt = data["action"], row["id"], _receipt(data)
    reason, note = None, None
    if action == "skip":
        reason = data.get("reason")
        if not isinstance(reason, str) or reason not in SKIP_REASONS:
            raise ValueError("Choose a skip reason.")
        if reason == "other":
            raw = data.get("note")
            if not isinstance(raw, str) or not 1 <= len(raw.strip()) <= 500:
                raise ValueError("Enter a reason up to 500 characters.")
            note = raw.strip()
    saved = save_feedback(db, job, "today:" + receipt, action, reason, note, now.astimezone(UTC).isoformat())
    if not saved or not saved[1]:
        raise ValueError("Already decided. Refresh to see the latest decision.")
    ident = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    db.execute("""INSERT INTO today_decisions(receipt,job_id,action,feedback_id,stage_id,contact_id,change_id)
                  VALUES(?,?,?,?,?,?,(SELECT coalesce(max(id),0) FROM tracking_changes))""", (receipt, job, action, ident, *_dependencies(db, job)))
    notice = {"applied": "Moved to Applied.", "later": "Saved for later.", "skip": "Skipped."}[action]
    if action == "applied":
        info = followups.plan(db, now, policy.timezone, policy.void_after_days)[str(job)]
        if item := info["next"]:
            notice += f" Reminder set for {followups.reminder_date(item['due'], now, policy.timezone)}."
    return dict(undo=receipt, notice=notice)


def _contact(db, row, data, now, policy, demo):
    zone = policy.timezone
    if row["decision"] == "skip" or outreach.terminal(db, row["id"]):
        raise ValueError("This job is no longer open for outreach.")
    action = data["action"]
    if action == "add":
        contact_cards.add(db, row["id"], data, now, demo=demo)
        return dict(notice="Contact added.")
    cards = _people(db, now, row["id"])
    ident, version = data.get("contact"), data.get("version")
    card = next((c for c in cards if c["id"] == ident), None)
    if type(ident) is not int or type(version) is not int or not card or card["version"] != version:
        raise ValueError("This contact changed. Refresh to check the saved details.")
    if action == "edit":
        contact_cards.edit(db, card, data)
        return dict(notice="Saved.")
    channel = data.get("channel")
    if channel not in ("LinkedIn", "email", "X"):
        raise ValueError("Choose LinkedIn, Email or X.")
    ref = str(row["id"])
    before = followups.previous_contacts(db, ref)
    receipt = _receipt(data)
    if db.execute("SELECT 1 FROM tracking_changes WHERE receipt=?", (receipt,)).fetchone():
        raise ValueError("Already recorded or changed elsewhere.")
    if not card["available"] or not outreach.transition(db, card, "contacted", now, channel=channel,
                                                       receipt=receipt, zone=zone):
        raise ValueError("Already recorded or changed elsewhere.")
    followups.record(db, ref, "contact:contacted", receipt, now, before)
    item = followups.plan(db, now, zone, policy.void_after_days).get(ref, {}).get("next")
    due = item["due"] if item and item["id"] == ident else None
    notice = f" Follow-up set for {followups.reminder_date(due, now, zone)}." if due else ""
    return dict(notice="Saved." + notice, contactUndo=receipt)


_DECISIONS = ("applied", "later", "skip")
_ACTIONS = ("list", "detail", "undo", "add", "edit", "contacted", *_DECISIONS)


def respond(path, policy, data, *, now=None, demo=False, resume_path=None):
    if not isinstance(data, dict) or data.get("action") not in _ACTIONS:
        raise ValueError("Unknown Today request.")
    action = data["action"]
    now = now or datetime.now(UTC)
    zone = policy.timezone
    day = now.astimezone(zone).date()
    reading = action in ("list", "detail")
    with connect_db(path, read_only=reading) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN" if reading else "BEGIN IMMEDIATE")
        if action == "list":
            picks, earlier = [], []
            for row in _jobs(db, now, day):
                card = _card(row, policy, now)
                card["version"] = followups.revision(db, str(row["id"]))
                (picks if row["pick_date"] == str(day) and not row["reopened"] else earlier).append(card)
            # A decision on an earlier job can remove it from the undecided list.
            # Keep a way to reopen that panel without sending its receipt on list.
            last = _undoable(db)
            previous = None
            if last and not any(j["id"] == last["job_id"] for j in picks + earlier):
                previous = dict(db.execute("SELECT id,company,title FROM jobs WHERE id=?",
                                           (last["job_id"],)).fetchone(), decision=last["action"])
            return dict(day=str(day), picks=picks, earlier=earlier, previous=previous, reasons=SKIP_REASONS,
                        due=len(followups.pending(followups.plan(db, now, zone, policy.void_after_days))),
                        empty="" if picks else empty_message(read_stages(path, day)))
        job = data.get("id")
        if type(job) is not int or not 0 < job < 2**63:
            raise ValueError("Choose a delivered job.")
        if action in (*_DECISIONS, "undo"):
            receipt = _receipt(data)
            saved = db.execute("SELECT * FROM today_decisions WHERE receipt=?", (receipt,)).fetchone()
            if action == "undo":
                return _undo(db, job, receipt, saved)
            if saved:
                if saved["job_id"] != job or saved["action"] != action:
                    raise ValueError("This receipt was already used.")
                return dict(notice="Already undone." if saved["undone"] else "Already saved.",
                            undo=receipt if _undoable(db) == saved else None)
        row = next(_jobs(db, now, day, job), None)
        if action == "detail":
            last = _undoable(db)
            undo = last["receipt"] if last and last["job_id"] == job else None
            recover = not row and bool(undo)
            if recover:
                row = next(_jobs(db, now, day, job, recover=job), None)
            if row:
                detail = _detail(db, row, policy, now, resume_path or path.parent / "master_resume.yaml")
                return dict(detail, undo=undo, undoOnly=recover)
        if "jobVersion" in data and data["jobVersion"] != followups.revision(db, str(job)):
            raise ValueError("This entry changed. Refresh and try again.")
        if not row:
            raise ValueError("Choose a delivered job from Today.")
        if action in _DECISIONS:
            return _decide(db, row, data, now, policy)
        return _contact(db, row, data, now, policy, demo)
