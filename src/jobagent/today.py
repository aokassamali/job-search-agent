"""Authenticated reading and decisions on already delivered jobs. No provider calls."""

from dataclasses import asdict
from datetime import UTC, datetime
import json
import re
import sqlite3
from urllib.parse import urlsplit

from jobagent import applications, backups, contact_cards, outreach, followups
from jobagent.db import SCORE_REVISION, SKIP_REASONS, connect_db, reservation_time, save_feedback, today_since
from jobagent.pipeline import availability, notes
from jobagent.pipeline.freshness import Inventory, row_age
from jobagent.pipeline.gaps import GAPS, brief_requirement, posting_quote, unfinished_check, warnings
from jobagent.pipeline.matching import fact_excerpt, terms
from jobagent.pipeline.note_evidence import passage, skills
from jobagent.pipeline.professional import opening
from jobagent.pipeline.qualifications import selection_block
from jobagent.pipeline.review_sections import sections
from jobagent.pipeline.triage import load_profile
from jobagent.pipeline.us_locations import resolve_us
from jobagent.release import RELEASED
from jobagent.scheduler import empty_message, read_stages, scoring_failure


# Keep recovered deliveries under the original local pick date, including reopened skips from any date.
_JOBS = f"""
    WITH deliveries AS (
        SELECT job_id,pick_date,rank,score_revision,0 AS close,delivered_at FROM picks
        WHERE delivered_at IS NOT NULL AND (pick_date BETWEEN :since AND :day OR job_id=:recover
            OR job_id IN (SELECT job_id FROM latest_decisions WHERE reopened))
        UNION ALL
        SELECT job_id,pick_date,rank,NULL,1,delivered_at FROM stretch_picks
        WHERE delivered_at IS NOT NULL AND (pick_date BETWEEN :since AND :day OR job_id=:recover
            OR job_id IN (SELECT job_id FROM latest_decisions WHERE reopened))
        UNION ALL
        SELECT :job,NULL,NULL,NULL,0,NULL WHERE :tracked
            AND NOT EXISTS (SELECT 1 FROM picks WHERE job_id=:job AND delivered_at IS NOT NULL)
            AND NOT EXISTS (SELECT 1 FROM stretch_picks WHERE job_id=:job AND delivered_at IS NOT NULL)
    )
    SELECT j.id,display_label(j.company) company,display_label(j.title) title,j.location,j.posted_at,j.source,j.first_seen_at,j.url,
           j.expires_at,j.salary_bands,d.pick_date,d.close,d.rank,{reservation_time("d")},
           a.status AS availability_status,a.reason AS link_reason,a.destination,c.status AS site_status,c.posting AS company_url,
           j.raw_text, s.work_mode, (:job OR d.pick_date=:day OR d.close) AS summary,
           s.fit,s.work_alignment,s.assessment,s.evidence,s.track,s.score_revision AS scored_revision,
           julianday(s.scored_at) <= julianday(d.delivered_at) AS original_score,
           r.first_shown, CASE WHEN ld.id=r.later THEN NULL ELSE ld.action END decision,coalesce(ld.reopened,0) reopened,d.score_revision
    FROM deliveries d JOIN jobs j ON j.id=d.job_id
    LEFT JOIN {RELEASED} r ON r.job_id=j.id
    LEFT JOIN latest_decisions ld ON ld.job_id=j.id
    LEFT JOIN company_checks c ON c.job_id=j.id AND c.url=j.url
    LEFT JOIN job_availability a ON a.job_id=j.id AND a.url=j.url
    LEFT JOIN job_scores s ON NOT EXISTS (
        SELECT 1 FROM blind_reviews b WHERE b.job_id=j.id AND b.rated_at IS NULL
    ) AND s.rowid=(
        SELECT rowid FROM job_scores WHERE job_id=d.job_id
          AND (score_revision IN (d.score_revision,:revision) OR d.close OR d.pick_date IS NULL)
        ORDER BY score_revision=:revision DESC,julianday(scored_at) DESC,rowid DESC LIMIT 1
    )
    WHERE (:job IS NULL OR j.id=:job)
    ORDER BY d.pick_date DESC,d.close,d.rank
"""


def _jobs(db, now, day, job=None, *, policy=None, recover=None, tracked=False):
    args = dict(revision=SCORE_REVISION, since=today_since(day), day=str(day), job=job, recover=job if tracked else recover, tracked=tracked)
    inventory = Inventory(db)
    for record in db.execute(_JOBS, args):
        row = dict(inventory.dated(record))
        row["closed"] = (row["availability_status"] == "closed" and row["site_status"] != "confirmed") or (
            row["expires_at"] is not None and row["expires_at"] <= now.timestamp())
        blocked = row["availability_status"] == "unverified" and row["site_status"] != "confirmed"
        row["unconfirmed"] = not row["closed"] and (blocked or row["site_status"] == "unknown")
        if not tracked and row["id"] != recover and (row["pick_date"] != str(day) or row["reopened"]):
            if row["closed"] or row["decision"] in ("applied", "skip"):
                continue
            if blocked and not row["reopened"] and not availability.unconfirmed_pick(
                    row, policy, now, stretch=row["close"]):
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


def _model_warnings(assessment, body, quiet_tools):
    # Applied jobs are outside the nightly refresh. Hide stale tool notes before the three-note cap.
    def quiet(check):
        if check.get("gap") != "tool":
            return False
        target = check.get("note") or check.get("requirement") or ""
        return skills(target.removeprefix("Not on your resume: ")) & quiet_tools

    if quiet_tools:
        assessment = dict(assessment, checks=[c for c in assessment.get("checks", []) if not quiet(c)])
    return warnings(assessment, body)


def _card(row, policy, now):
    assessment = json.loads(row["assessment"] or "{}") if row["close"] else {}
    close = bool(row["close"] and (row["original_score"] or not selection_block(row["raw_text"], assessment)))
    if close and row["scored_revision"] == SCORE_REVISION and (row["fit"] or 0) >= policy.minimum_resume_fit:
        floor = policy.alignment_floor(row["location"], row["raw_text"], row["salary_bands"], policy.minimum_work_alignment)
        close = (row["work_alignment"] or 0) < floor
    card = dict(id=row["id"], company=row["company"], title=row["title"], day=row["pick_date"],
                secondLook=row["first_shown"] if row["pick_date"] and not row["close"] else None,
                close=close, stretch=bool(close and row["original_score"] and assessment.get("distributions")),
                reopened=bool(row["reopened"]), decision=row["decision"], closed=row["closed"], unconfirmed=row["unconfirmed"])
    card["location"] = policy.display_location(row["location"], row["raw_text"], row["work_mode"])
    if row["summary"]:
        _, pay = policy.salary(row["salary_bands"], row["raw_text"], row["location"], short=True)
        gap = None
        if close and row["assessment"] and policy.notes == "model":
            first = next(_model_warnings(assessment, " ".join(row["raw_text"].split()), policy.quiet_tools), None)
            if first:
                gap = brief_requirement(first[0])
        card.update(pay=pay, age=_age(row, now, policy.timezone),
                    work=row["work_alignment"], fit=row["fit"], gap=gap,
                    scorer=("Nemotron" if row["scored_revision"] == SCORE_REVISION else "Qwen") if row["fit"] else None)
    return card


def _reasons(row, resume_path, quiet_tools=frozenset()):
    """Show only verified posting quotes and facts cited for that requirement."""
    if not row["assessment"]:
        return [], [], []
    assessment = json.loads(row["assessment"])
    body = " ".join(row["raw_text"].split())
    facts, origins = None, {}

    def excerpt(check, line):
        nonlocal facts, origins
        if not check.get("ids"):
            return None
        if facts is None:
            try:
                profile = load_profile(resume_path)
                facts, origins = profile.facts, profile.origins
            except (OSError, ValueError):
                facts = {}
        if assessment.get("notes_version"):
            key = check["ids"][0]
            return passage(facts.get(key, ""), origins.get(key, ""), line)
        cited = [facts[key] for key in check["ids"] if key in facts]
        if not cited:
            return None
        query = terms(line).keys()
        closest = max(cited, key=lambda fact: len(query & terms(fact).keys()))
        return fact_excerpt(closest, line, width=95)

    matches, unfinished = {}, {}
    for check in assessment.get("checks", []):
        line = posting_quote(check.get("requirement"), body)
        if not line:
            continue
        if unfinished_check(check):
            unfinished[line] = excerpt(check, line)
        elif not check.get("gap") and check.get("support") in ("meets", "exceeds", "supported"):
            fact = excerpt(check, line)
            if fact or not assessment.get("notes_version"):
                matches[line] = fact
            else:
                unfinished[line] = None

    gaps = []
    for line, check in _model_warnings(assessment, body, quiet_tools):
        status = "Partial evidence of" if check["support"] == "partial" else "No clear evidence of"
        gaps.append(dict(line=brief_requirement(line), note=check.get("note") or f"{status} {GAPS[check['gap']].lower()}.",
                         excerpt=excerpt(check, line)))

    def pairs(group):
        return [dict(line=line, excerpt=fact) for line, fact in group.items()]

    return pairs(matches), gaps, pairs(unfinished)


def _apply(row):
    if row["closed"]:
        return None
    if row["site_status"] == "confirmed" and (posting := applications.public_link(row["company_url"])):
        return dict(url=posting, label="Apply on company site")
    dest = applications.public_link(row["destination"]) if row["availability_status"] == "active" else None
    if (row["site_status"] is None and dest and not availability.review_board(dest) and not availability._general_destination(dest)
            and not (urlsplit(dest).hostname or "").endswith("himalayas.app")):
        return dict(url=dest, label="Apply on company site")
    if url := applications.public_link(row["url"]):
        return dict(url=url, label="Open posting")


def _people(db, now, job):
    cards = [c for c in contact_cards.entries(db, now, job)
             if c.get("name") and (c["available"] or c["state"] not in ("suggested", "reviewed")
                                   or outreach.terminal(db, job))]
    return sorted(cards, key=lambda c: (c["category"] != "job poster", not c["added"], c["slot"]))


def _detail(db, row, policy, now, resume_path):
    ctx = opening(row)
    assessment = json.loads(row["assessment"] or "{}")
    rules = policy.notes == "rules"
    missing_profile = False
    pending = not rules and row["scored_revision"] == SCORE_REVISION and "checks" not in assessment
    if rules and row["fit"]:
        try:
            profile = load_profile(resume_path)
        except (OSError, ValueError):
            profile = None
            missing_profile = True
        why, gaps = notes.rules(row["raw_text"], profile, policy.quiet_tools)
        unfinished = []
    else:
        why, gaps, unfinished = _reasons(row, resume_path, policy.quiet_tools)
    employer = policy.excluded.check(row["company"], row["title"], row["raw_text"])
    reminders = []
    if policy.scope == "us" and (city := resolve_us(row["location"], row["raw_text"]).remote_city):
        reminders.append(dict(line=f"Listed as remote in {city}. Check whether you can live elsewhere."))
    if employer.mention:
        reminders.append(dict(line=f"This posting mentions {employer.mention}. Check whether the work is in an industry you exclude."))
    # Keep the clearance and unreadable-profile notices even when both reminders apply.
    gaps = (gaps + reminders)[:3] if missing_profile else gaps[:3 - len(reminders)] + reminders
    gaps = notes.posting_notes(row["company"], row["raw_text"], row["unconfirmed"], site=row["site_status"]) + gaps
    fields = ("id", "evidence", "version", "profile", "name", "role", "note", "shared", "email", "x",
              "emailAdded", "xAdded", "state", "available", "category", "angle")
    events = outreach.histories(db, row["id"])
    people = [dict({key: card[key] for key in fields}, history=events[card["id"]])
              for card in _people(db, now, row["id"])]
    ref = str(row["id"])
    history = followups.history(db, ref)
    submitted = db.execute("SELECT min(created_at) FROM feedback WHERE job_id=? AND action='applied'", (ref,)).fetchone()[0]
    if submitted and not any(e["state"] == "applied" for e in history):
        history.insert(0, dict(state="applied", stamp=int(datetime.fromisoformat(submitted).timestamp())))
    from jobagent import tracking
    method = None if employer.excluded else tracking.research_method(row, now, policy.timezone, submitted, outreach.terminal(db, ref),
                                      db.execute("SELECT 1 FROM application_links WHERE job_id=?", (ref,)).fetchone())
    return dict(**_card(row, policy, now), ref=ref, method=method, history=history, feedback=outreach.FEEDBACK, zone=str(policy.timezone),
                version=followups.revision(db, ref), why=why, gaps=gaps, unfinished=unfinished,
                apply=_apply(row), rules=rules, notesPending=pending,
                credential=None if rules else (selection_block(row["raw_text"], assessment) or {}).get("reason"),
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
    if db.execute(f"SELECT 1 FROM {RELEASED} WHERE job_id=? AND later=?", (job, saved["feedback_id"])).fetchone():
        return None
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
            for row in _jobs(db, now, day, policy=policy):
                card = _card(row, policy, now)
                card["version"] = followups.revision(db, str(row["id"]))
                (picks if row["pick_date"] == str(day) and not row["reopened"] else earlier).append(card)
            # A decision on an earlier job can remove it from the undecided list.
            # Keep a way to reopen that panel without sending its receipt on list.
            last = _undoable(db)
            previous = None
            if last and not any(j["id"] == last["job_id"] for j in picks + earlier):
                previous = dict(db.execute("SELECT id,display_label(company) company,display_label(title) title FROM jobs WHERE id=?",
                                           (last["job_id"],)).fetchone(), decision=last["action"])
            stages = read_stages(path, day)
            empty = empty_message(stages) if not picks else ""
            if not earlier and not any(not j["closed"] and not j["decision"] for j in picks):
                empty = scoring_failure(stages) or "New jobs arrive at 7:00 AM."
            backup = backups.today_note(db, day) if policy.backups_enabled and not demo else ""
            return dict(backupNote=backup, scoringFailure=scoring_failure(stages), day=str(day), picks=picks, earlier=earlier, previous=previous, reasons=SKIP_REASONS,
                        due=len(followups.pending(followups.plan(db, now, zone, policy.void_after_days))),
                        empty=empty)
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
        row = next(_jobs(db, now, day, job, policy=policy), None)
        if action == "detail":
            last = _undoable(db)
            undo = last["receipt"] if last and last["job_id"] == job else None
            recover = not row and bool(undo)
            if recover:
                row = next(_jobs(db, now, day, job, recover=job), None)
            if row:
                detail = _detail(db, row, policy.for_database(path), now, resume_path or path.parent / "master_resume.yaml")
                return dict(detail, undo=undo, undoOnly=recover)
        if "jobVersion" in data and data["jobVersion"] != followups.revision(db, str(job)):
            raise ValueError("This entry changed. Refresh and try again.")
        if not row:
            raise ValueError("Choose a delivered job from Today.")
        if action in _DECISIONS:
            return _decide(db, row, data, now, policy)
        return _contact(db, row, data, now, policy, demo)
