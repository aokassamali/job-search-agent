"""Short, optional owner judgments on exact lines of the frozen job posting."""

from hashlib import sha256
import json
import sqlite3

from jobagent.db import connect_db
from jobagent.pipeline.review_criteria import candidates
from jobagent.pipeline.titles import words

TARGET = 120
ANSWERS = ("supported", "partial", "missing")


def signature(text):
    return sha256(" ".join(text.split()).encode()).hexdigest()


def questions(text, title="", *, exclude=()):
    rejected = {words(q) for q in exclude}
    return [(q, kind) for q, kind in candidates(text, title) if words(q) not in rejected][:3]


def _unused(db, key, row):
    post = json.loads(row[0])
    used = db.execute("""SELECT requirement FROM review_checks WHERE job_id=?1
                         UNION ALL SELECT requirement FROM retired_review_checks WHERE job_id=?1""", (key,))
    return questions(post["raw_text"], post["title"], exclude=(r[0] for r in used))


def _retire(db, key, position):
    """Archive first, keep valid judgments and never attach an old answer to a replacement."""
    db.execute("""INSERT INTO retired_review_checks
        SELECT job_id,position,requirement,kind,answer,fact_hash,revision,answered_at,'owner'
        FROM review_checks WHERE job_id=? AND position=?""", (key, position))
    db.execute("DELETE FROM review_checks WHERE job_id=? AND position=?", (key, position))
    kept = db.execute("SELECT position FROM review_checks WHERE job_id=? ORDER BY position", (key,)).fetchall()
    for i, (old,) in enumerate(kept, 1):
        if i != old:
            db.execute("UPDATE review_checks SET position=?,revision=revision+1 WHERE job_id=? AND position=?",
                       (i, key, old))
    row = _blind(db, key)
    if row:
        fresh = _unused(db, key, row)[:1]
        db.executemany("INSERT INTO review_checks(job_id,position,requirement,kind) VALUES(?,?,?,?)",
                       [(key, i, q, kind) for i, (q, kind) in enumerate(fresh, len(kept)+1)])


def repair_checks(db, version):
    """Rebuild only the check queue from the original snapshot in the migration transaction."""
    for key, raw in db.execute("""SELECT job_id,snapshot FROM blind_reviews
            WHERE job_id IN (SELECT job_id FROM old_review_checks)"""):
        post = json.loads(raw)
        valid = dict(candidates(post["raw_text"], post["title"]))
        kept = replace = 0
        for position, quote, kind, answer in db.execute("""SELECT position,requirement,kind,answer
                FROM old_review_checks WHERE job_id=? ORDER BY position""", (key,)):
            if kind != "duty" and quote in valid:
                kept += 1
                db.execute("""INSERT INTO review_checks
                    SELECT job_id,?,requirement,?,answer,fact_hash,revision+1,answered_at
                    FROM old_review_checks WHERE job_id=? AND position=?""", (kept, valid[quote], key, position))
            else:
                db.execute("""INSERT INTO retired_review_checks
                    SELECT *,'upgrade' FROM old_review_checks WHERE job_id=? AND position=?""", (key, position))
                # Retain v22's repair of junk prompts. Don't reopen finished v23 cards.
                if answer is None or version == 22:
                    replace += 1
        if replace and (row := _blind(db, key)):
            fresh = _unused(db, key, row)[:replace]
            if not kept and replace >= 2 and len(fresh) < 2:
                continue
            db.executemany("INSERT INTO review_checks(job_id,position,requirement,kind) VALUES(?,?,?,?)",
                           [(key, i, q, kind) for i, (q, kind) in enumerate(fresh, kept+1)])


def _blind(db, key):
    return db.execute("""SELECT snapshot FROM blind_reviews WHERE job_id=?1
        AND independent=1 AND passed=0 AND rated_at IS NOT NULL
        AND NOT EXISTS(SELECT 1 FROM picks WHERE job_id=?1
            UNION ALL SELECT 1 FROM stretch_picks WHERE job_id=?1
            UNION ALL SELECT 1 FROM card_ratings WHERE job_id=?1)""", (key,)).fetchone()


def offer(db, key, total=None):
    """Allocate ~3/10 independent ratings. Skip-only sets free up a future invitation."""
    if db.execute("SELECT 1 FROM review_checks WHERE job_id=?", (key,)).fetchone():
        return
    if total is not None:
        active = db.execute("""SELECT count(*) FROM (
            SELECT job_id FROM review_checks GROUP BY job_id
            HAVING sum(answer IS NULL OR answer!='skip')>=2)""").fetchone()[0]
        if active >= min(TARGET, (3*total+9)//10):
            return
    row = _blind(db, key)
    if not row:
        return
    prompts = _unused(db, key, row)
    if len(prompts) >= 2 or total is None:
        db.executemany("INSERT INTO review_checks(job_id,position,requirement,kind) VALUES(?,?,?,?)",
                       [(key, i, q, kind) for i, (q, kind) in enumerate(prompts, 1)])


def panel(path, key, *, manual=False, position=None):
    with connect_db(path) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE" if manual else "BEGIN")
        row = _blind(db, key)
        if not row:
            if manual:
                raise ValueError("Rate this card first. Only unexposed blind reviews can receive checks.")
            return
        if manual:
            offer(db, key)
        rows = db.execute("SELECT * FROM review_checks WHERE job_id=? ORDER BY position", (key,)).fetchall()
        if not rows:
            if manual:
                raise ValueError("No clear requirements in the saved posting. Your rating is safe.")
            return
        current = next((r for r in rows if r["position"] == position), None) if position else next(
            (r for r in rows if r["answer"] is None), rows[0] if manual else None)
        if current:
            return dict(current) | {"total": len(rows), "title": json.loads(row["snapshot"])["title"]}


def pending(path):
    """Recover invitations after private panels time out, including assignments from previous days."""
    with connect_db(path, read_only=True) as db:
        keys = db.execute("""SELECT DISTINCT job_id FROM review_checks JOIN blind_reviews USING(job_id)
            WHERE answer IS NULL AND independent=1 ORDER BY day,slot""").fetchall()
    for key, in keys:
        if check := panel(path, key):
            return check


def options(path, requirement):
    """Called only when the owner explicitly asks for private excerpts."""
    from jobagent.pipeline.matching import EvidenceIndex, fact_excerpt
    from jobagent.pipeline.triage import load_profile
    facts = load_profile(path.parent / "master_resume.yaml").facts
    hits = EvidenceIndex(facts).retrieve(requirement)
    keys = dict.fromkeys([*hits, *facts])
    unique = {}
    for key in keys:
        unique.setdefault(signature(facts[key]), key)
    return [(h, k, fact_excerpt(facts[k], requirement, width=95)) for h, k in unique.items()]


def answer(path, check, verdict, evidence=None):
    if verdict not in (*ANSWERS, "skip", "irrelevant"):
        raise ValueError("Unknown support judgment.")
    if evidence is not None and (verdict not in ("supported", "partial") or
            evidence not in {h for h, _, _ in options(path, check["requirement"])}):
        raise ValueError("This evidence no longer matches the résumé. Reopen Requirements.")
    key = check["job_id"]
    with connect_db(path) as db:
        db.execute("BEGIN IMMEDIATE")
        if not _blind(db, key):
            raise ValueError("This review is no longer blind. Earlier answers are safe.")
        if verdict == "irrelevant":
            if not db.execute("""SELECT 1 FROM review_checks WHERE job_id=? AND position=? AND revision=?
                    AND requirement=?""", (key, check["position"], check["revision"], check["requirement"])).fetchone():
                raise ValueError("Already updated. Reopen Requirements to edit.")
            _retire(db, key, check["position"])
            return
        if not db.execute("""UPDATE review_checks SET answer=?,fact_hash=?,revision=revision+1,
                answered_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
                WHERE job_id=? AND position=? AND revision=? AND requirement=?""",
                (verdict, evidence, key, check["position"], check["revision"], check["requirement"])).rowcount:
            raise ValueError("Already updated. Reopen Requirements to edit.")


def progress(db):
    jobs, marked, facts, open_count = db.execute("""SELECT coalesce(sum(n>=2),0),coalesce(sum(n),0),
        coalesce(sum(f),0),coalesce(sum(p),0) FROM (
        SELECT job_id,count(nullif(answer,'skip')) n,count(fact_hash) f,sum(answer IS NULL) p
        FROM review_checks JOIN blind_reviews USING(job_id) WHERE independent=1 GROUP BY job_id)""").fetchone()
    retired = db.execute("SELECT count(*) FROM retired_review_checks").fetchone()[0]
    return (f"Requirements · {jobs}/{TARGET} jobs with 2+ labels · {marked} judgments · "
            f"{facts} linked facts · {open_count} unanswered · {retired} lines set aside")


def frozen(db, job_id, body, facts, *, title=""):
    """Never silently attach a judgment to a changed résumé fact or different posting."""
    by_hash = {signature(text): k for k, text in facts.items()}
    valid = None
    for position, quote, kind, label, fact in db.execute("""SELECT position,requirement,kind,answer,fact_hash
            FROM review_checks WHERE job_id=? AND answer IS NOT NULL AND answer!='skip' ORDER BY position""",
            (job_id,)):
        # A read-only experiment may run against a pre-upgrade database.
        if valid is None:
            valid = dict(candidates(body, title))
        if kind == "duty" or quote not in valid:
            continue
        if quote not in " ".join(body.split()) or (fact and fact not in by_hash):
            raise ValueError(f"Job {job_id} has changed evidence. Check the profile or revisit Requirements.")
        yield {"job_id": job_id, "position": position, "quote": quote, "kind": valid[quote],
               "answer": label, "fact": by_hash.get(fact)}
