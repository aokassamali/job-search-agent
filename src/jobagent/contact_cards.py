"""Saved contact cards. Provider cache lifetimes govern requests, not owner history."""

from dataclasses import asdict, replace
from hashlib import sha256
import json
import secrets

from jobagent import outreach
from jobagent.pipeline.contact_fields import email, handle
from jobagent.pipeline.contact_rank import Contact, opening_key
from jobagent.pipeline.professional import profile
from jobagent.privacy import PHONE, contact_data


def upgrade(db):
    # Keep the job-specific evidence on the link and owner overrides on the person.
    for table, additions in (
        ("contact_people", {"owner_email": "TEXT", "owner_x": "TEXT"}),
        ("contact_openings", {"card": "TEXT CHECK(card IS NULL OR json_valid(card))",
                              "slot": "INTEGER", "edited": "INTEGER NOT NULL DEFAULT 0"}),
    ):
        existing = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        for name, kind in additions.items():
            if name not in existing:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
    for job, raw, stamp in db.execute("SELECT job_id,result,checked_at FROM contact_cache").fetchall():
        original = json.loads(raw)
        data = contact_data(original)
        if data != original:
            db.execute("UPDATE contact_cache SET result=? WHERE job_id=?", (json.dumps(data), job))
        if data.get("profile") and data.get("name"):
            lead = Contact(**data)
            for slot, choice in enumerate(lead.choices()):
                link = outreach.link_for(db, job, choice.profile)
                if not link:
                    link = outreach.suggest(db, job, choice.profile, choice.category, choice.shared, stamp)
                if not link["card"]:
                    _store(db, link["id"], choice, slot)


def _store(db, ident, lead, slot):
    db.execute("UPDATE contact_openings SET card=?,slot=? WHERE id=?",
               (json.dumps(asdict(lead)), slot, ident))


def remember(db, job, result, stamp):
    # A fresh search supersedes untouched suggestions. Keep records that have history.
    db.execute("UPDATE contact_openings SET slot=NULL WHERE job_id=?", (job,))
    for slot, lead in enumerate(result.choices()):
        link = outreach.suggest(db, job, lead.profile, lead.category, lead.shared, stamp)
        if link["category"] != "owner":
            _store(db, link["id"], lead, slot)


def _prior_contact(db, job, lead):
    if lead.category == "job poster" and outreach.contacted_elsewhere(db, job, lead.profile):
        return replace(lead, note=lead.note + " You already contacted this person about another job.")
    return lead


def overrides(db, job, result):
    """Apply the same overrides on old Discord cards, without polluting the provider cache."""
    choices = []
    for lead in result.choices():
        row = db.execute("SELECT owner_email,owner_x FROM contact_people WHERE profile=?", (lead.profile,)).fetchone()
        if row:
            lead = replace(lead, email=row[0] if row[0] is not None else lead.email,
                           x=row[1] if row[1] is not None else lead.x)
        choices.append(_prior_contact(db, job, lead))
    return replace(choices[0], alternatives=[asdict(p) for p in choices[1:]]) if choices else result


_LINKS = """
    SELECT o.*,p.profile,p.owner_email,p.owner_x,a.state stage,a.stamp final_at,
           EXISTS(SELECT 1 FROM feedback WHERE job_id=o.job_id AND action='applied') applied,
           EXISTS(SELECT 1 FROM contact_events WHERE link=o.id AND action='contacted'
                  AND (receipt IS NULL OR receipt NOT IN (SELECT receipt FROM tracking_undos))) messaged
    FROM contact_openings o JOIN contact_people p ON p.id=o.person
    LEFT JOIN application_events a ON a.id=(
        SELECT id FROM application_events WHERE ref=CAST(o.job_id AS TEXT)
        AND (receipt IS NULL OR receipt NOT IN (SELECT receipt FROM tracking_undos)) ORDER BY id DESC LIMIT 1)
"""


def _retained(row, now):
    if row["stage"] in outreach.TERMINAL:
        return row["final_at"] + 90 * 86400 > now.timestamp()
    return (row["edited"] or row["applied"] or row["messaged"]
            or row["suggested"] + 7 * 86400 > now.timestamp())


def _dismissed_key(person, url):
    # Match a later sighting without keeping the dismissed profile or a shared lookup key.
    return "expired:" + sha256(f"{person}\0{url}".encode()).hexdigest()


def dismissed_poster(db, job, url):
    rows = db.execute("""SELECT o.person,p.profile FROM contact_openings o JOIN contact_people p ON p.id=o.person
                         WHERE o.job_id=? AND o.state='dismissed'""", (job,))
    return any(saved == url or saved == _dismissed_key(person, url) for person, saved in rows)


def prune(db, now):
    """Scrub identifiers only after the last qualifying job. Preserve aggregate keys and events."""
    cursor = db.execute(_LINKS)
    names = [c[0] for c in cursor.description]
    rows = [dict(zip(names, r)) for r in cursor]
    keep = {r["person"] for r in rows if _retained(r, now)}
    dismissed = {r["person"] for r in rows if r["state"] == "dismissed"}
    for row in rows:
        if _retained(row, now) or row["profile"].startswith("expired:"):
            continue
        db.execute("DELETE FROM contact_cache WHERE job_id=? AND profile=?", (row["job_id"], row["profile"]))
        db.execute("""DELETE FROM contact_openings WHERE id=?1 AND state IN ('suggested','reviewed')
                      AND NOT EXISTS(SELECT 1 FROM contact_feedback WHERE link=?1)
                      AND NOT EXISTS(SELECT 1 FROM contact_events WHERE link=?1 AND action!='reviewed')""",
                   (row["id"],))
        db.execute("UPDATE contact_openings SET card=NULL,slot=NULL WHERE id=?", (row["id"],))
        person = row["person"]
        if person not in keep:
            key = _dismissed_key(person, row["profile"]) if person in dismissed else f"expired:{person}"
            db.execute("UPDATE contact_people SET profile=?,owner_email=NULL,owner_x=NULL WHERE id=?", (key, person))
    db.execute("DELETE FROM contact_people WHERE NOT EXISTS(SELECT 1 FROM contact_openings WHERE person=contact_people.id)")
    cutoff = int(now.timestamp()) - 7 * 86400
    db.execute("""UPDATE job_availability SET poster=NULL WHERE poster IS NOT NULL
                  AND coalesce(json_extract(poster,'$.found_at'),checked_at)<=?""", (cutoff,))
    db.execute("DELETE FROM contact_cache WHERE checked_at<=? AND contacted_at IS NULL", (cutoff,))
    db.execute("""UPDATE contact_cache SET result='{"note":"Contact recorded."}'
                  WHERE checked_at<=? AND contacted_at IS NOT NULL""", (cutoff,))


def entries(db, now, job=None):
    """Public projection shared by Today and application details. Never expose cache JSON or synthetic IDs."""
    query = _LINKS + (" WHERE o.job_id=?" if job is not None else "") + " ORDER BY o.id DESC"
    keys, blocked = {}, {}
    for row in db.execute(query, (job,) if job is not None else ()):
        jid = row["job_id"]
        item = {k: row[k] for k in ("id", "person", "job_id", "category", "version", "state", "channel", "due")}
        item.update(shared=json.loads(row["shared"]), profile="", available=False, slot=2)
        if row["state"] == "dismissed" or not _retained(row, now):
            yield item
            continue
        item["profile"] = profile({"url": row["profile"]})
        owner = row["category"] == "owner"
        durable = owner or row["edited"] or row["messaged"] or row["applied"]
        if not row["card"] or (row["slot"] is None and not durable):
            yield item
            continue
        lead = Contact(**json.loads(row["card"]))
        if not owner:
            if jid not in keys:
                keys[jid] = opening_key(db.execute(
                    "SELECT url,company,title,raw_text,posted_at FROM jobs WHERE id=?", (jid,)).fetchone())
            if lead.opening_key != keys[jid] and not durable:
                yield item
                continue
        poster = row["category"] == "job poster"
        if (jid, poster) not in blocked:
            blocked[jid, poster] = outreach.excluded(db, jid, poster=poster)
        lead = _prior_contact(db, jid, lead)
        available = (row["state"] in ("suggested", "reviewed") and row["profile"] not in blocked[jid, poster]
                     and row["stage"] not in outreach.TERMINAL)
        item.update(name=lead.name, role=lead.role, note=lead.note, angle=lead.angle, evidence=lead.evidence, shared=lead.shared,
                    breakdown=lead.breakdown, slot=row["slot"] or 0, available=available, added=owner)
        for key in ("email", "x"):
            value = row["owner_" + key]
            item[key] = getattr(lead, key) if value is None else value
            item[key + "Added"] = bool(value)
        yield item


def _field(data, key, limit):
    value = data.get(key, "")
    if (not isinstance(value, str) or len(value) > limit or not value.isprintable()
            or (key != "profile" and PHONE.search(value))):
        raise ValueError("Check the contact fields and try again.")
    return value.strip()


def _value(key, raw):
    if not raw:
        return ""
    if key == "email" and (addr := email(raw)):
        return addr
    if key == "x" and (name := handle(raw)):
        return name
    raise ValueError("Enter an email address." if key == "email" else "Enter an X handle or profile URL.")


def edit(db, card, data):
    key = data.get("field")
    if key not in ("email", "x") or "value" not in data:
        raise ValueError("Choose email or X.")
    _save_value(db, card, key, _value(key, _field(data, "value", 254)))


def _save_value(db, card, key, value):
    # Empty strings are intentional clears. NULL means the provider value still applies.
    db.execute(f"UPDATE contact_people SET owner_{key}=? WHERE id=?", (value, card["person"]))
    db.execute("UPDATE contact_openings SET version=version+1,edited=edited OR id=? WHERE person=?",
               (card["id"], card["person"]))


def add(db, job, data, now, *, demo=False):
    name, role = _field(data, "name", 100), _field(data, "role", 150)
    raw = _field(data, "profile", 400)
    url = profile({"url": raw})
    if not name:
        raise ValueError("Enter a name.")
    if raw and not url.startswith("https://www.linkedin.com/in/"):
        raise ValueError("Enter a LinkedIn profile URL.")
    if url and demo:
        url = "https://example.org/people/demo-" + sha256(url.encode()).hexdigest()[:16]
    identity = url or "owner:" + secrets.token_hex(16)
    if outreach.link_for(db, job, identity) or identity in outreach.excluded(db, job):
        raise ValueError("This person is already saved or dismissed.")
    values = {key: _value(key, _field(data, key, 254)) for key in ("email", "x")}
    for saved in entries(db, now, job):
        if not saved.get("name"):
            continue
        same_name = name.casefold().split() == saved["name"].casefold().split()
        if (same_name and not (url and saved["profile"])) or any(
                value and value.casefold() == saved[key].casefold() for key, value in values.items()):
            raise ValueError("This person is already saved for this opening.")
    link = outreach.suggest(db, job, identity, "owner", [], int(now.timestamp()))
    _store(db, link["id"], Contact("Added by you", name=name, role=role, profile=url, category="owner"), 0)
    db.execute("UPDATE contact_openings SET edited=1 WHERE id=?", (link["id"],))
    for key, value in values.items():
        if value:
            _save_value(db, link, key, value)
