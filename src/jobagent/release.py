"""One reversible move of old deliveries. The private receipt also records prior exposure."""

from contextlib import nullcontext
from datetime import UTC, datetime
import json
import sqlite3


KIND = "release-undecided"
SECOND_LOOK = -2
# Use the saved delivery, not today's score, to decide which jobs the owner has seen.
RELEASED = f"""(
    SELECT json_extract(e.value,'$.row.job_id') job_id,
           json_extract(e.value,'$.row.pick_date') first_shown,
           json_extract(e.value,'$.row.discord_message_id') message_id,
           json_extract(e.value,'$.revision') revision,
           json_extract(e.value,'$.later') later
    FROM runs r, json_each(r.counts,'$.deliveries') e WHERE r.kind='{KIND}'
)"""
EXPOSED = f"""SELECT job_id FROM picks UNION SELECT job_id FROM stretch_picks
              UNION SELECT job_id FROM {RELEASED} UNION SELECT job_id FROM card_ratings"""


def untracked_application(identifier):
    # Contact history is separate from application tracking, even though both
    # use tracking_changes for Undo. Keep all contact links and reminders live.
    return f"""
        NOT EXISTS (SELECT 1 FROM application_links WHERE job_id={identifier})
        AND NOT EXISTS (SELECT 1 FROM older_applications WHERE ref=cast({identifier} AS TEXT))
        AND NOT EXISTS (SELECT 1 FROM application_events WHERE ref=cast({identifier} AS TEXT))
        AND NOT EXISTS (SELECT 1 FROM tracking_changes WHERE ref=cast({identifier} AS TEXT)
                        AND action NOT LIKE 'contact:%')
    """


def undecided(identifier):
    return f"""NOT EXISTS (SELECT 1 FROM feedback WHERE job_id={identifier} AND action IN ('skip','applied'))
               AND {untracked_application(identifier)}"""


def _eligible(db):
    for table in ("picks", "stretch_picks"):
        # Stretch receipts have no revision column. A later Today upgrade
        # must not turn a Qwen delivery into a Nemotron one. Legacy Discord
        # receipts can predate precise timestamps and even saved scores.
        revision = "p.score_revision" if table == "picks" else """
            coalesce((SELECT s.score_revision FROM job_scores s WHERE s.job_id=p.job_id
                      AND julianday(s.scored_at)<=julianday(p.delivered_at)
                      ORDER BY s.score_revision DESC,julianday(s.scored_at) DESC,s.rowid DESC LIMIT 1),
                     (SELECT min(score_revision) FROM job_scores WHERE job_id=p.job_id),
                     CASE WHEN p.discord_message_id IS NOT NULL THEN 0 END)"""
        for record in db.execute(f"""
            SELECT p.*, {revision} AS original_revision,
                   (SELECT max(id) FROM feedback WHERE job_id=p.job_id AND action='later') AS later
            FROM {table} p WHERE p.delivered_at IS NOT NULL AND {undecided("p.job_id")}
            ORDER BY p.pick_date,p.rank
        """):
            row = dict(record)
            rev, later = row.pop("original_revision"), row.pop("later")
            if rev is not None and rev < 6:
                yield dict(table=table, row=row, revision=rev, later=later)


def _restorable(db, entry):
    if entry["table"] not in ("picks", "stretch_picks"):
        raise ValueError("Invalid release receipt.")
    row = entry["row"]
    if not db.execute(f"""SELECT 1 WHERE {undecided("?1")}
            AND NOT EXISTS(SELECT 1 FROM picks WHERE job_id=?1)
            AND NOT EXISTS(SELECT 1 FROM stretch_picks WHERE job_id=?1)""", (row["job_id"],)).fetchone():
        return False
    # Never displace a different delivery occupying an old receipt's key.
    if entry["table"] == "stretch_picks":
        clash = "pick_date=:pick_date AND rank=:rank"
    else:
        clash = "pick_date=:pick_date AND rank=:rank AND score_revision=:score_revision"
    return not db.execute(f"""SELECT 1 FROM {entry['table']} WHERE ({clash})
                             OR discord_message_id=:discord_message_id""", row).fetchone()


def release_undecided(path, *, yes=False, undo=False):
    """Preview on a read-only connection. Recompute under the write lock on confirmation."""
    from jobagent.db import check_schema, connect_db, stage_lock

    with stage_lock(path, "delivery") if yes else nullcontext(), connect_db(path, read_only=not yes) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE" if yes else "BEGIN")
        check_schema(db)
        saved = db.execute("SELECT counts FROM runs WHERE kind=?", (KIND,)).fetchone()
        if undo:
            entries = json.loads(saved["counts"])["deliveries"] if saved else []
            restore = [entry for entry in entries if _restorable(db, entry)]
            if yes and restore:
                for entry in restore:
                    table = entry["table"]
                    fields = ("job_id", "pick_date", "rank", "discord_message_id", "delivered_at")
                    if table == "picks":
                        fields += ("track", "score_revision")
                    db.execute(f"INSERT INTO {table} ({','.join(fields)}) VALUES ({','.join(':'+k for k in fields)})",
                               entry["row"])
                remaining = [e for e in entries if e not in restore]
                db.execute("UPDATE runs SET counts=? WHERE kind=?", (json.dumps(dict(deliveries=remaining)), KIND))
            return len(restore)
        if saved:
            return 0
        entries = list(_eligible(db))
        if yes and entries:
            stamp = datetime.now(UTC).isoformat()
            db.execute("""INSERT INTO runs(kind,run_date,status,counts,finished_at)
                          VALUES(?,?,'succeeded',?,?)""",
                       (KIND, stamp[:10], json.dumps(dict(deliveries=entries)), stamp))
            for entry in entries:
                db.execute(f"DELETE FROM {entry['table']} WHERE job_id=?", (entry["row"]["job_id"],))
        return len(entries)
